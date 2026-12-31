"""The bridge with the metadata of the definitions 4.11.0 (a part of the release: fourteen messages). No bus, no broker.

- `OutsideWeightedTemp` of the room units carries `absent` itself: before, the bridge added it.
- The solar controller WCM-SOL has a file of its own at 15, the address of a system manager, with one message the boiler
  sends to it and no read. It is on the bus all the same, and it is no system manager."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_no_sensor_4_10_1 as before
from test_bridge import FakeEbusdClient, FakePublisher
from test_definitions_4_0 import INSTALL
from test_definitions_4_8 import RAW_48, Ebusd48
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Model, accepts

METADATA = Path(__file__).parent / "data" / "metadata-4.11.0-sensors.json"
RAW = json.loads(METADATA.read_text(encoding="utf-8"))
WITHOUT = {"08": "08.w.ga315.SW0315", "35": "35.w.fs1"}
SOLAR = {**WITHOUT, "15": "15.w.wcmsol.SW4241"}


class NoSensor(before.NoSensor):
    """Every test of 4.10.1 again."""

    version = "4.11.0"

    def setUp(self) -> None:
        self.model = Model.load(METADATA)

    def test_marked_by_the_definitions(self) -> None:
        self.assertTrue(accepts("4.11.0"))
        self.assertEqual([f.get("absent") for f in RAW["messages"]["fs1/OutsideWeightedTemp"]["fields"]], [-100.0])

    def test_new_readings_of_the_boilers(self) -> None:
        self.assertEqual(self._value("bc1/OutsideSensorConfigured", "on"), "on")
        self.assertEqual(self._value("ga315/Counters", "0;1234;560"), {"burnerhours": 1234, "burnerstarts": 560})
        for key in ("bc1/OutsideSensorConfigured", "ga315/Counters", "wcmsol/Boiler1Status"):
            self.assertFalse(self.model.messages[key].writable, key)


class StartingDevices(before.StartingDevices):
    """The hold on a room unit without an outside temperature, with this metadata."""

    async def asyncSetUp(self) -> None:
        self.bus = FakeEbusdClient()
        self.engine = WeishauptEngine(Config(metadata_path=METADATA), client=self.bus)  # type: ignore[arg-type]
        self.now = 1000.0
        self.engine._monotonic = lambda: self.now
        await self.engine.start()


class SolarController(unittest.IsolatedAsyncioTestCase):
    """The rest of the installation has the metadata of 4.8.0."""

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.raw = {**RAW_48, "devices": {**RAW_48["devices"], "solar-module": RAW["devices"]["solar-module"]},
                    "messages": {**RAW_48["messages"], "wcmsol/Boiler1Status": RAW["messages"]["wcmsol/Boiler1Status"]}}
        self.path = Path(folder.name) / "metadata.json"
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")

    async def _run(self, files: dict[str, str]) -> tuple[FakePublisher, WeishauptEngine]:
        config = Config(metadata_path=self.path)
        engine = WeishauptEngine(config, client=Ebusd48(self.raw, files, INSTALL))  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        return pub, engine

    async def test_heard_only_and_published(self) -> None:
        pub, engine = await self._run(SOLAR)
        info = pub.last("weishaupt/bridge/info")
        self.assertIn("wcmsol", info["circuits"])
        self.assertEqual(info["circuits_waiting"], [])
        self.assertIn("operatingphase", pub.last("weishaupt/wcmsol/state")["Boiler1Status"])

    async def test_no_system_manager(self) -> None:
        for files, manager in ((SOLAR, False), ({**WITHOUT, "15": "15.w.ka", "50": "50.w.em1"}, True)):
            with self.subTest(files=files):
                pub, engine = await self._run(files)
                self.assertIs(engine.system_manager, manager)
                self.assertIs(pub.last("weishaupt/fs1/program/dhw_stored")["stored_only"], manager)


if __name__ == "__main__":
    unittest.main()
