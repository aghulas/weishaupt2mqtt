"""The bridge with the metadata of the definitions 4.1.0 (`data/metadata-4.1.0.json`, the release's
`weishaupt-metadata-4.1.0.json`, SHA-256 d1a7a3b7…ce8c as in its `sha256sums-4.1.0.txt`): 1376 messages, 373 of them
hypotheses (level NOT_YET_CONFIRMED), and 54 alternate paths.

- `alternates`, a new top-level key: second paths to values the definitions establish otherwise (register reads of
  the oil automat's statistics, of the boilers' burner hours, the system manager's hot-water and circulation
  programs). Their lines carry the ebusd level `service`, which the add-on does not grant, and they are never in
  `messages`. The bridge neither reads nor publishes nor describes them, and leaves the key out of
  `bridge/metadata`: the bridge publishes the same with them as without them.
- Hypotheses of a grouped register read (h436 to h438): one `50 22` telegram that asks two registers of the oil
  automat. The installation report reads them as it reads a single register.

Nothing goes to a bus."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import BOTH, INSTALL, Ebusd40
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt import hypotheses as hyp
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import HYPOTHESIS_LEVEL, Model, accepts
from weishaupt2mqtt.report_core import crc

HERE = Path(__file__).resolve().parent
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[^\"]*")
RUN = re.compile(r"\b[0-9a-f]{32}\b")  # `run`, `_run`
METADATA_41 = HERE / "data" / "metadata-4.1.0.json"
RAW_41 = json.loads(METADATA_41.read_text(encoding="utf-8"))
ALTERNATES = RAW_41["alternates"]
SERVICE = "service"  # the ebusd level of the alternate paths, which the add-on never grants


class Definitions41(unittest.TestCase):
    def test_accepted_and_counted(self) -> None:
        self.assertEqual(RAW_41["definitions"]["version"], "4.1.0")
        self.assertEqual(RAW_41["definitions"]["commit"], "3210b52")
        self.assertTrue(accepts("4.1.0"))
        self.assertEqual(len(RAW_41["messages"]), 1376)
        self.assertEqual(sum(m.get("level") == HYPOTHESIS_LEVEL for m in RAW_41["messages"].values()), 373)
        self.assertEqual(len(ALTERNATES), 54)
        self.assertEqual({m["level"] for m in ALTERNATES.values()}, {SERVICE})
        self.assertFalse(set(ALTERNATES) & set(RAW_41["messages"]))
        self.assertFalse(any(m.get("level") == SERVICE for m in RAW_41["messages"].values()))
        model = Model.from_dict(RAW_41, experimental=True)
        self.assertEqual(len(model.hypotheses), 373)
        grouped = sorted(h.key for h in model.hypotheses.values() if "registers" in h.record)
        self.assertEqual(grouped, ["ob/BurnerHoursPair", "ob/BurnerStartsPair", "ob/OilConsumptionPair"])


class Alternates41Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw41 = RAW_41
        cls.bare = {key: value for key, value in RAW_41.items() if key != "alternates"}  # the same, without them

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))

    async def _run(self, raw: dict[str, Any], levels: frozenset[str], **more: Any
                   ) -> tuple[RawPublisher, WeishauptEngine]:
        path = self.tmp / f"metadata-{len(list(self.tmp.iterdir()))}.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        config = Config(metadata_path=path, base_topic=BASE, **more)
        engine = WeishauptEngine(config, client=Ebusd40(raw, REFERENCE, levels))  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine

    def test_never_messages_of_the_model(self) -> None:
        self.assertTrue(ALTERNATES)
        for experimental in (False, True):
            model = Model.from_dict(self.raw41, experimental=experimental)
            self.assertFalse(set(ALTERNATES) & set(model.messages), experimental)
            self.assertFalse(set(ALTERNATES) & set(model.hypotheses), experimental)
            self.assertEqual(set(model.messages),
                             set(Model.from_dict(self.bare, experimental=experimental).messages))

    async def test_nothing_published_differs(self) -> None:
        """Every message the bridge publishes is the same with `alternates` as without; nothing is reported missing
        (`install_level_missing`, the hypotheses ebusd lists)."""
        for levels, more in ((INSTALL, {}), (BOTH, {"experimental_reads": True})):
            with self.subTest(levels=sorted(levels)):
                pub_bare, engine_bare = await self._run(self.bare, levels, **more)
                pub41, engine41 = await self._run(self.raw41, levels, **more)
                self.assertEqual(engine41.install_hidden, [])
                self.assertEqual(engine41.hypotheses_listed, engine_bare.hypotheses_listed)
                self.assertEqual(engine41.bridge_info()["install_level_missing"], False)

                def topics(pub: RawPublisher) -> list[tuple[str, Any]]:
                    # the time of each value and the run of the bridge are taken out: there are two runs, and they may
                    # straddle a second
                    text = json.dumps([(t, p) for t, p, _ in pub.messages if not t.endswith("/bridge/info")])
                    return json.loads(RUN.sub("<run>", TIME.sub("<time>", text)))

                self.assertEqual(topics(pub41), topics(pub_bare))
                metadata = pub41.metadata(BASE)
                self.assertNotIn("alternates", metadata)
                self.assertNotIn("alternates", json.loads(pub41.retained[f"{BASE}/bridge/metadata"]))
                descriptor = pub41.last(f"{BASE}/bridge/descriptor")
                self.assertFalse(set(ALTERNATES) & set(descriptor["parameters"]))
                for circuit in engine41.present_circuits:
                    names = {f"{circuit}/{name}" for name in engine41.states.get(circuit, {})}
                    self.assertFalse(names & set(ALTERNATES), circuit)


class GroupedHypothesisRead(unittest.TestCase):
    """h436 to h438: one `50 22` read of two registers of the oil automat (`a4 7e 0c 7f 0c`: registers 3198 and
    3199 with their check byte). Read once in the installation report like a single register."""

    def test_two_registers_in_one_read(self) -> None:
        registers = bytes.fromhex("7e0c7f0c")
        self.assertEqual(f"08502205{crc(registers):02x}{registers.hex()}", "08502205a47e0c7f0c")
        # the three of the candidate's CSV: burner starts h436, burner hours h437, oil consumption h438
        for ident in ("0c7c0c7d0c", "a47e0c7f0c", "82d00ed10e"):
            with self.subTest(ident=ident):
                hyp.check_read(f"08502205{ident}")

    def test_still_refused(self) -> None:
        for telegram, why in (
            ("08502205a57e0c7f0c", "wrong check byte"),
            ("085022047e0c7f0c", "registers without their check byte"),
            ("08502204a47e0c7f", "a register cut"),
            (f"08502207{crc(bytes.fromhex('7e0c7f0c800c')):02x}7e0c7f0c800c", "three registers"),
            ("fe502205a47e0c7f0c", "broadcast"),
            ("08502305a47e0c7f0c", "another service"),
        ):
            with self.subTest(why=why), self.assertRaises(hyp.NotARead):
                hyp.check_read(telegram)


if __name__ == "__main__":
    unittest.main()
