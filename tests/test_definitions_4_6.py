"""The bridge with the metadata of the definitions 4.6.0 (`data/metadata-4.6.0.json`, the release's
`weishaupt-metadata-4.6.0.json`, checked below against the sum of its `sha256sums-4.6.0.txt`): 1655 messages, 388 of
them hypotheses, and 57 alternate paths.

- 23 read lines are new: stored settings and total counters of the WTC-A, manufacturer settings and the burner hours at
  the last service of the WTC-GB. 14 were hypotheses: hot-water settings of the modules and room units.
- Six hypotheses change their name (`ManufacturerSettings` becomes two public messages, `AutomatPumpFlag` is
  `AutomatChangeoverValve`).
- A heating module at `1c` still has its eleven messages: the two promoted on `fs4` are for a room unit.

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
from test_definitions_4_0 import INSTALL, Ebusd40
from test_definitions_4_2 import hypotheses
from test_definitions_4_5 import FILES, MODULE, RAW_45, Module45
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Model, accepts

METADATA_46 = Path(__file__).resolve().parent / "data" / "metadata-4.6.0.json"
RAW_46 = json.loads(METADATA_46.read_text(encoding="utf-8"))
SHA256 = "0eb1f0eb845e6dafe7519645c026631de8f3fdc067ca0bd56f1da6f1c9615a7b"
GONE = {f"bc{n}/ManufacturerSettings" for n in range(1, 5)} | {"ga12/AutomatPumpFlag", "ga315/AutomatPumpFlag"}
ADDED = {
    *(f"bc{n}/{name}" for n in range(1, 5)
      for name in ("BurnerHoursAtService", "ManufacturerSettings1", "ManufacturerSettings2")),
    *(f"ga12/InstallerParameters{n}" for n in range(8, 12)),
    *(f"ga315/InstallerParameters{n}" for n in (15, 16)),
    *(f"ga306/InstallerParameters{n}" for n in (12, 13)),
    "ga306/TotalBurnerStarts", "ga306/TotalBurnerHours", "ga306/TotalOperatingHours",
}
PROMOTED = {
    *(f"em{n}/{name}" for n in (2, 3) for name in ("DHWSwitchDiff", "InputH1Function", "MaxDHWChargingTime")),
    *(f"fs{n}/{name}" for n in range(1, 5) for name in ("DHWSwitchDiff", "LegionellaStartTime")),
}


class Ebusd46(Ebusd40):
    """Ebusd40 with an answer for the messages 4.6.0 makes public (the first value of a list, else 0)."""

    def __init__(self, raw: dict[str, Any], files: dict[str, str], levels: frozenset[str]) -> None:
        super().__init__(raw, files, levels)
        for key in (ADDED | PROMOTED) & set(self.full.messages):
            self.recorded[key] = tuple(fld.values[min(fld.values, key=int)] if fld.values and fld.shown else "0"
                                       for fld in self.full.messages[key].fields)


class Definitions46(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _start(self, ebusd: Ebusd40) -> tuple[RawPublisher, WeishauptEngine]:
        config = Config(metadata_path=METADATA_46, base_topic=BASE)
        engine = WeishauptEngine(config, client=ebusd)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine

    def test_accepted_and_counted(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_46.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_46["definitions"]["version"], RAW_46["definitions"]["commit"]), ("4.6.0", "f081417"))
        self.assertTrue(accepts("4.6.0"))
        self.assertEqual((len(RAW_46["messages"]), len(hypotheses(RAW_46)), len(RAW_46["alternates"])), (1655, 388, 57))
        self.assertEqual(set(RAW_46["messages"]) - set(RAW_45["messages"]) - hypotheses(RAW_46), ADDED)
        self.assertEqual(set(RAW_45["messages"]) - set(RAW_46["messages"]), GONE)
        self.assertLessEqual(GONE, hypotheses(RAW_45))
        self.assertEqual(hypotheses(RAW_45) - hypotheses(RAW_46) - GONE, PROMOTED)
        writes = [{k: m["write"] for k, m in raw["messages"].items() if m.get("write")} for raw in (RAW_45, RAW_46)]
        self.assertEqual(*writes)

    def test_the_hypotheses_only_with_the_experimental_reads(self) -> None:
        new = hypotheses(RAW_46) - hypotheses(RAW_45)
        self.assertTrue(new)
        self.assertFalse(new & set(Model.from_dict(RAW_46).messages))
        self.assertLessEqual(new, set(Model.from_dict(RAW_46, experimental=True).messages))
        self.assertLessEqual(ADDED | PROMOTED, set(Model.from_dict(RAW_46).messages))

    async def test_the_reference_installation_publishes_them(self) -> None:
        pub, engine = await self._start(Ebusd46(RAW_46, REFERENCE, INSTALL))
        for key in sorted(ADDED | PROMOTED):
            circuit, name = key.split("/")
            if circuit in engine.present_circuits:
                self.assertIn(name, pub.last(f"{BASE}/{circuit}/state"), key)
        self.assertLessEqual({"bc1", "bc2", "em2", "em3", "fs1"}, set(engine.present_circuits))

    async def test_the_gas_boilers_wtc_a(self) -> None:
        for file, circuit in (("08.w.ga12.SW1200", "ga12"), ("08.w.ga315.SW0315", "ga315"),
                              ("08.w.ga306.SW0306", "ga306")):
            with self.subTest(circuit):
                pub, engine = await self._start(Ebusd46(RAW_46, {"08": file}, INSTALL))
                self.assertIn(circuit, engine.present_circuits)
                state = pub.last(f"{BASE}/{circuit}/state")
                for key in ADDED:
                    if key.startswith(f"{circuit}/"):
                        self.assertIn(key.split("/")[1], state)

    async def test_a_module_at_1c_keeps_its_eleven_messages(self) -> None:
        _, engine = await self._start(Module45(RAW_46, FILES, INSTALL))
        self.assertEqual(engine.module_circuits, ["fs4"])
        self.assertEqual({k for k in engine.model.messages if k.startswith("fs4/")}, MODULE)


if __name__ == "__main__":
    unittest.main()
