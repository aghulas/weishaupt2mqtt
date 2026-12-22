"""The bridge with what the definitions 4.1.0 add to the metadata. Not published yet: the release candidate's document
is not in tests/data; these tests put its new parts into the metadata of 4.0.0-rc.2.

- `alternates`, a new top-level key: second paths to values the definitions establish otherwise (register reads of
  the oil automat's statistics, of the boilers' burner hours, the system manager's hot-water and circulation
  programs). Their lines carry the ebusd level `service`, which the add-on does not grant, and they are never in
  `messages`. The bridge neither reads nor publishes nor describes them, and leaves the key out of
  `bridge/metadata` (`data/alternates-4.1.0.json`: three entries of the candidate, as built).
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
from test_definitions_4_0 import BOTH, INSTALL, METADATA_40, Ebusd40
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt import hypotheses as hyp
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Model
from weishaupt2mqtt.report_core import crc

HERE = Path(__file__).resolve().parent
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[^\"]*")
ALTERNATES = json.loads((HERE / "data" / "alternates-4.1.0.json").read_text(encoding="utf-8"))["alternates"]


def _with_alternates(raw: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(raw))
    out["definitions"]["version"] = "4.1.0"
    out["alternates"] = ALTERNATES
    return out


class Alternates41Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw40 = json.loads(METADATA_40.read_text(encoding="utf-8"))
        cls.raw41 = _with_alternates(cls.raw40)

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
                             set(Model.from_dict(self.raw40, experimental=experimental).messages))

    async def test_nothing_published_differs(self) -> None:
        """Every message the bridge publishes is the same with `alternates` as without, but the version of the
        definitions; nothing is reported missing (`install_level_missing`, the hypotheses ebusd lists)."""
        for levels, more in ((INSTALL, {}), (BOTH, {"experimental_reads": True})):
            with self.subTest(levels=sorted(levels)):
                pub40, engine40 = await self._run(self.raw40, levels, **more)
                pub41, engine41 = await self._run(self.raw41, levels, **more)
                self.assertEqual(engine41.install_hidden, [])
                self.assertEqual(engine41.hypotheses_listed, engine40.hypotheses_listed)
                self.assertEqual(engine41.bridge_info()["install_level_missing"], False)

                def topics(pub: RawPublisher) -> list[tuple[str, Any]]:
                    # the time of each value is taken out: two runs may straddle a second
                    text = json.dumps([(t, p) for t, p, _ in pub.messages if not t.endswith("/bridge/info")])
                    return json.loads(TIME.sub("<time>", text.replace('"4.1.0"', '"4.0.0-rc.2"')))

                self.assertEqual(topics(pub41), topics(pub40))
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
