"""The bridge with the metadata of the definitions 4.3.0 (`data/metadata-4.3.0.json`, the release's
`weishaupt-metadata-4.3.0.json`, checked below against the sum of its `sha256sums-4.3.0.txt`): 1395 messages, 334 of
them hypotheses, and 57 alternate paths.

- `InstallerParameters6` to `9` of the gas boilers are new, read only.
- ebusd holds `InstallerParameters9` under a condition: it lists and reads it only while `InstallerParameters8` gives no
  flue gas damper, some seconds after its start. The bridge leaves it out of the state until then, reports nothing
  missing, and publishes it at the first pass after ebusd offers it.

Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import INSTALL
from test_definitions_4_1 import Alternates41Case
from test_definitions_4_2 import RAW_42, Ebusd42, hypotheses
from test_oil_boiler import REFERENCE
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import Definition, EbusdNotFound
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Model, accepts

HERE = Path(__file__).resolve().parent
METADATA_43 = HERE / "data" / "metadata-4.3.0.json"
RAW_43 = json.loads(METADATA_43.read_text(encoding="utf-8"))
SHA256 = "12b1275c36c208ed3be66ad5fa507f5bc43edf348b2b7cfa0698580e63002752"
ADDED = {f"bc{boiler}/InstallerParameters{n}" for boiler in range(1, 5) for n in range(6, 10)}
CONDITIONAL = "InstallerParameters9"


class Ebusd43(Ebusd42):
    """Ebusd42 with an answer for the new messages (the first value of a list, else 0); `offered`: the boilers whose
    `InstallerParameters9` ebusd offers, those it found without a flue gas damper."""

    offered: frozenset[str] = frozenset()

    def __init__(self, raw: dict[str, Any], files: dict[str, str], levels: frozenset[str]) -> None:
        super().__init__(raw, files, levels)
        for key in ADDED & set(self.full.messages):
            self.recorded[key] = tuple(fld.values[min(fld.values, key=int)] if fld.values and fld.shown else "0"
                                       for fld in self.full.messages[key].fields)

    def _hidden(self, circuit: str, name: str) -> bool:
        return name == CONDITIONAL and circuit not in self.offered

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        return [d for d in await super().definitions(circuit, write) if not self._hidden(circuit, d.name)]

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if self._hidden(circuit, name):
            raise EbusdNotFound("element not found")
        return await super().read(circuit, name, max_age)


class Definitions43Case(Alternates41Case):
    """The cases of 4.1.0 are inherited with the metadata 4.3.0: its alternates change nothing published either."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.raw41 = RAW_43
        cls.bare = {key: value for key, value in RAW_43.items() if key != "alternates"}

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch("test_definitions_4_1.Ebusd40", Ebusd43)  # the bus `_run` starts the bridge on
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _start(self, ebusd: Ebusd42) -> tuple[RawPublisher, WeishauptEngine, MqttBridge]:
        path = self.tmp / "metadata.json"
        path.write_text(json.dumps(RAW_43), encoding="utf-8")
        config = Config(metadata_path=path, base_topic=BASE)
        engine = WeishauptEngine(config, client=ebusd)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine, bridge

    def test_accepted_and_counted(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_43.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_43["definitions"]["version"], RAW_43["definitions"]["commit"]), ("4.3.0", "3d4a03f"))
        self.assertTrue(accepts("4.3.0"))
        self.assertEqual((len(RAW_43["messages"]), len(hypotheses(RAW_43)), len(RAW_43["alternates"])), (1395, 334, 57))
        self.assertEqual(set(RAW_43["messages"]) - set(RAW_42["messages"]), ADDED)
        self.assertFalse(set(RAW_42["messages"]) - set(RAW_43["messages"]))
        writes = [{k: m["write"] for k, m in raw["messages"].items() if m.get("write")} for raw in (RAW_42, RAW_43)]
        self.assertEqual(*writes)
        messages = Model.from_dict(RAW_43).messages
        self.assertFalse([key for key in ADDED if messages[key].write is not None or messages[key].reading_class is None])

    async def test_a_message_ebusd_does_not_offer_is_left_out(self) -> None:
        """Boiler 1 without a damper, boiler 2 with one."""
        ebusd = Ebusd43(RAW_43, REFERENCE, INSTALL)
        ebusd.offered = frozenset({"bc1"})
        pub, engine, _ = await self._start(ebusd)
        with_it, without = (pub.last(f"{BASE}/{circuit}/state") for circuit in ("bc1", "bc2"))
        for n in (6, 7, 8):
            self.assertIn(f"InstallerParameters{n}", with_it)
            self.assertIn(f"InstallerParameters{n}", without)
        self.assertIn(CONDITIONAL, with_it)
        self.assertNotIn(CONDITIONAL, without)
        self.assertEqual(engine.install_hidden, [])
        self.assertEqual(engine.bridge_info()["install_level_missing"], False)

    async def test_it_is_published_once_ebusd_offers_it(self) -> None:
        ebusd = Ebusd43(RAW_43, REFERENCE, INSTALL)
        pub, engine, _ = await self._start(ebusd)
        self.assertNotIn(CONDITIONAL, pub.last(f"{BASE}/bc1/state"))
        ebusd.offered = frozenset({"bc1"})
        reading_class = engine.model.messages[f"bc1/{CONDITIONAL}"].reading_class
        assert reading_class is not None
        self.assertIn("bc1", await engine.poll_messages((reading_class,)))
        self.assertIn(CONDITIONAL, engine.states["bc1"])
        self.assertNotIn(CONDITIONAL, engine.states["bc2"])

    async def test_an_ebusd_still_on_4_2_does_not_stop_the_poll(self) -> None:
        pub, _, _ = await self._start(Ebusd42(RAW_42, REFERENCE, INSTALL))
        state = pub.last(f"{BASE}/bc1/state")
        self.assertIn("SupplyTemp", state)
        self.assertFalse({key.split("/")[1] for key in ADDED} & set(state))


del Alternates41Case  # inherited above; not run a second time here


if __name__ == "__main__":
    unittest.main()
