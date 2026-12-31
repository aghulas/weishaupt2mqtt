"""What a device gives for a sensor that is not fitted, with the metadata of the definitions 4.10.1: `null`, never a
temperature. The metadata is a part of the release (eleven messages). No bus, no broker."""
from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

import test_starting_devices
from test_bridge import FakeEbusdClient
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.decoding import decode_message
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Model

METADATA = Path(__file__).parent / "data" / "metadata-4.10.1-sensors.json"


class NoSensor(unittest.TestCase):
    version = "4.10.1"

    def setUp(self) -> None:
        self.model = Model.load(METADATA)

    def _value(self, key: str, text: str) -> Any:
        valid, value = decode_message(self.model.messages[key], tuple(text.split(";")))
        self.assertTrue(valid)
        return value

    def test_readings_of_one_value(self) -> None:
        self.assertEqual(self.model.version, self.version)
        for key, none in (("fs1/RoomTemp", "-100.0"), ("fs1/OutsideTemp", "-100.0"), ("ob/DHWTemp", "-40.0")):
            self.assertIsNone(self._value(key, none), key)
            self.assertEqual(self._value(key, "-12.5"), -12.5, key)
            self.assertEqual(self._value(key, "0.0"), 0, key)
        # not marked by the definitions 4.10.1, and answered with the other one: the bridge marks it
        self.assertIsNone(self._value("fs1/OutsideWeightedTemp", "-100.0"))
        for text, shown in (("-12.5", -12.5), ("-99.9", -99.9), ("0.0", 0), ("8.3", 8.3)):
            self.assertEqual(self._value("fs1/OutsideWeightedTemp", text), shown)
        # a setpoint of 0 is a number: a unit without an outside temperature answers 0 or 45 for it
        self.assertEqual(self._value("fs1/HeatDemandTemp", "0.0"), 0)
        # not marked: nobody has seen what it reads without a sensor
        self.assertEqual(self._value("ob/OutsideTemp", "-40.0"), -40)

    def test_hot_water_in_the_fault_history(self) -> None:
        message = self.model.messages["ob/FaultHistoryEntry1Values"]
        index = next(f.index for f in message.fields if f.name == "dhwtemp")
        for text, shown in (("-60", None), ("-50", None), ("-40", None), ("-39", -39), ("0", 0), ("51", 51)):
            raw = ["0"] * (max(f.index for f in message.fields) + 1)
            raw[index] = text
            valid, decoded = decode_message(message, tuple(raw))
            self.assertTrue(valid)
            self.assertEqual(decoded["dhwtemp"], shown, text)


class StartingDevices(test_starting_devices.StartingDevices):
    """A room unit that loses its outside temperature for a moment is held back as before, now that the -100.0 it answers
    meanwhile is `null` for the bridge: every test of that class again, with this metadata."""

    async def asyncSetUp(self) -> None:
        self.bus = FakeEbusdClient()
        self.engine = WeishauptEngine(Config(metadata_path=METADATA), client=self.bus)  # type: ignore[arg-type]
        self.now = 1000.0
        self.engine._monotonic = lambda: self.now
        await self.engine.start()

    async def test_no_outside_temperature_for_good_is_null(self) -> None:
        self._unit(test_starting_devices.LOST)
        await self.engine.poll_messages(("cyclic",))
        self.assertIsNone(self.engine.states["fs1"]["OutsideTemp"])


if __name__ == "__main__":
    unittest.main()
