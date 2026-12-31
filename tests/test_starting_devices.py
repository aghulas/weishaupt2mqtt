"""What a device answers while it starts is not shown, and what ebusd hears is taken during a long pass (0.6.4). No bus,
no broker. The answers are those of the test installation, 2026-12-25."""
from __future__ import annotations

import json
import unittest
from typing import Any

from test_bridge import FakeEbusdClient, FakePublisher
from test_noisy_bus import SITE, SimulatedEbusd, TimedPublisher
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import DEFAULT_METADATA_PATH, Config
from weishaupt2mqtt.ebusd import EbusdConnectionError
from weishaupt2mqtt.engine import SETTLE, WeishauptEngine
from weishaupt2mqtt.model import Model

GOOD = "1;BurnerOff;1;1;1;off;off;off;off;off;off;off;0;off;0;off;off;off;0;56.0;-;-;-;-31.820;8"
FIRST = "1;-;1;1;1;off;off;off;off;off;off;off;0;off;0;off;off;off;-;100.0;-;100.0;124.000;9.680;8"
STATUS = ("ka", "Boiler2Status")
UNIT = {"SupplyHCSetTemp": "12.9", "HeatDemandTemp": "14.9", "OutsideTemp": "9.0", "OutsideMixedTemp": "8.8"}
LOST = {"SupplyHCSetTemp": "45.0", "HeatDemandTemp": "45.0", "OutsideTemp": "-100.0", "OutsideMixedTemp": "0.0"}


class StartingDevices(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bus = FakeEbusdClient()
        self.engine = WeishauptEngine(Config(), client=self.bus)  # type: ignore[arg-type]
        self.now = 1000.0
        self.engine._monotonic = lambda: self.now
        await self.engine.start()

    def _unit(self, values: dict[str, str]) -> None:
        self.bus.values.update({("fs1", name): (value,) for name, value in values.items()})

    async def test_the_first_status_of_a_boiler_is_held_back(self) -> None:
        self.bus.values[STATUS] = tuple(GOOD.split(";"))
        await self.engine.poll_messages(("passive",))
        before = self.engine.states["ka"]["Boiler2Status"]
        self.assertEqual((before["operatingphase"], before["supplytemp"]), ("BurnerOff", 56))

        self.bus.values[STATUS] = tuple(FIRST.split(";"))
        for _ in range(2):
            self.now += 15
            self.assertEqual(await self.engine.poll_messages(("passive",)), [])
        self.assertEqual(self.engine.states["ka"]["Boiler2Status"], before)

        self.bus.values[STATUS] = tuple(GOOD.replace("56.0", "57.0").split(";"))
        self.assertEqual(await self.engine.poll_messages(("passive",)), ["ka"])
        self.assertEqual(self.engine.states["ka"]["Boiler2Status"]["supplytemp"], 57)

    async def test_nothing_is_published_of_a_first_status_with_none_before(self) -> None:
        self.bus.values[STATUS] = tuple(FIRST.split(";"))
        await self.engine.poll_messages(("passive",))
        self.assertNotIn("Boiler2Status", self.engine.states["ka"])

    async def test_a_status_that_stays_without_phase_is_shown_in_the_end(self) -> None:
        self.bus.values[STATUS] = tuple(FIRST.split(";"))
        await self.engine.poll_messages(("passive",))
        self.now += SETTLE
        await self.engine.poll_messages(("passive",))
        self.assertIsNone(self.engine.states["ka"]["Boiler2Status"]["operatingphase"])

    async def test_a_room_unit_that_loses_its_outside_temperature_keeps_its_values(self) -> None:
        self._unit(UNIT)
        await self.engine.poll_messages(("cyclic",))
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 12.9)
        self._unit(LOST)
        self.now += 60
        self.assertNotIn("fs1", await self.engine.poll_messages(("cyclic",)))
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 12.9)
        self.assertEqual(self.engine.states["fs1"]["OutsideTemp"], 9.0)

        # the outside temperature is back: the setpoints, read before it, are taken from the next pass on
        self._unit({**UNIT, "SupplyHCSetTemp": "45.0"})
        self.now += 60
        self.assertNotIn("fs1", await self.engine.poll_messages(("cyclic",)))
        self._unit({**UNIT, "SupplyHCSetTemp": "13.0"})
        self.now += 60
        self.assertIn("fs1", await self.engine.poll_messages(("cyclic",)))
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 13.0)

        # a second loss is held back for its own three minutes, then shown: the sensor is gone
        self._unit(LOST)
        for seconds, shown in ((60, 13.0), (60, 13.0), (60, 13.0), (60, 45)):
            self.now += seconds
            await self.engine.poll_messages(("cyclic",))
            self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], shown)
        self.now += 60
        self._unit({"SupplyHCSetTemp": "46.0"})
        await self.engine.poll_messages(("cyclic",))
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 46)

    async def test_a_pass_that_misses_the_outside_temperature_is_held_back(self) -> None:
        self._unit(UNIT)
        await self.engine.poll_messages(("cyclic",))
        self._unit(LOST)
        del self.bus.values[("fs1", "OutsideTemp")]  # its read fails
        self.now += 60
        await self.engine.poll_messages(("cyclic",))
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 12.9)

    async def test_a_unit_that_answers_every_other_time_is_not_held_for_ever(self) -> None:
        self._unit(UNIT)
        await self.engine.poll_messages(("cyclic",))
        taken = []
        for minute in range(20):
            self._unit({**(LOST if minute % 2 else UNIT), "SupplyHCSetTemp": str(50 + minute)})
            self.now += 60
            if "fs1" in await self.engine.poll_messages(("cyclic",)):
                taken.append(minute)
        self.assertTrue(taken)
        self.assertLessEqual(max(b - a for a, b in zip([0, *taken], [*taken, 20])), 5)

    async def test_a_refresh_that_sees_the_loss_holds_back_the_next_ones(self) -> None:
        self._unit(UNIT)
        await self.engine.poll_messages(("cyclic",))
        self._unit(LOST)
        done, _ = await self.engine._refresh_messages(["fs1/OutsideTemp", "fs1/SupplyHCSetTemp"])
        self.assertEqual((done, self.engine.states["fs1"]["SupplyHCSetTemp"]), ([], 12.9))

    async def test_a_unit_silent_for_long_is_held_back_again_when_it_returns(self) -> None:
        self._unit(UNIT)
        await self.engine.poll_messages(("cyclic",))
        self._unit(LOST)
        await self.engine.poll_messages(("cyclic",))
        silent = {key: self.bus.values.pop(key) for key in list(self.bus.values) if key[0] == "fs1"}
        self.now += 600
        await self.engine.poll_messages(("cyclic",))
        self.bus.values.update(silent)
        self.now += 60
        await self.engine.poll_messages(("passive",))
        await self.engine.poll_messages(("cyclic",))
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 12.9)

    async def test_a_refresh_does_not_take_what_is_held_back(self) -> None:
        self._unit(UNIT)
        await self.engine.poll_messages(("cyclic",))
        self._unit(LOST)
        for _ in range(2):  # before a pass saw it, then while the values are held back
            done, refused = await self.engine._refresh_messages(["fs1/OutsideTemp"])
            self.assertEqual((done, refused[0]["reason"]), ([], "read_failed"))
            await self.engine.poll_messages(("cyclic",))
        done, _ = await self.engine._refresh_messages(["fs1/SupplyHCSetTemp"])
        self.assertEqual(done, [])
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 12.9)
        self.now += SETTLE
        done, _ = await self.engine._refresh_messages(["fs1/SupplyHCSetTemp"])
        self.assertEqual(done, ["fs1/SupplyHCSetTemp"])

    async def test_values_read_before_ebusd_went_down_are_reported_later(self) -> None:
        self.bus.values[STATUS] = tuple(GOOD.split(";"))
        read = self.bus.read

        async def down(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
            if circuit not in ("bc1", "ka"):
                raise EbusdConnectionError("cannot connect to ebusd: refused")
            return await read(circuit, name, max_age)

        self.bus.read = down  # type: ignore[method-assign]
        with self.assertRaises(EbusdConnectionError):
            await self.engine.poll_messages(("cyclic", "passive"))
        self.assertIn("Boiler2Status", self.engine.states["ka"])
        self.bus.read = read  # type: ignore[method-assign]
        self.assertIn("ka", await self.engine.poll_messages(("cyclic", "passive")))
        self.assertNotIn("ka", await self.engine.poll_messages(("cyclic", "passive")))

    async def test_a_room_unit_without_an_outside_sensor_is_shown_at_once(self) -> None:
        self._unit(LOST)
        await self.engine.poll_messages(("cyclic",))
        self.assertEqual(self.engine.states["fs1"]["SupplyHCSetTemp"], 45)


class NoOutsideAtTheStart(unittest.IsolatedAsyncioTestCase):
    """The bridge starts while a room unit has no outside temperature (2026-12-27 and 28, fs2, three times): it answers -100.0 outside and
    setpoints of 0 from the first pass on, and the bridge has not read it before. The state the broker kept tells it."""

    BAD = {"SupplyHCSetTemp": "0.0", "HeatDemandTemp": "0.0", "OutsideTemp": "-100.0", "OutsideWeightedTemp": "-100.0",
           "OutsideMixedTemp": "0.0"}
    GOOD = {"SupplyHCSetTemp": "12.4", "HeatDemandTemp": "14.4", "OutsideTemp": "9.0", "OutsideWeightedTemp": "9.1",
            "OutsideMixedTemp": "9.0"}

    async def _started(self, retained: dict[str, Any] | None) -> None:
        self.bus = FakeEbusdClient()
        self.engine = WeishauptEngine(Config(), client=self.bus)  # type: ignore[arg-type]
        self.now = 1000.0
        self.engine._monotonic = lambda: self.now
        await self.engine.start()
        bridge = MqttBridge(self.engine.config, self.engine, FakePublisher())
        await bridge.publish_startup()
        if retained is not None:  # handed over by the broker on subscription, before the first pass
            await bridge.handle_message("weishaupt/fs1/state", json.dumps(retained), retained=True)

    async def _pass(self, values: dict[str, str]) -> dict[str, Any]:
        self.now += 60
        self.bus.values.update({("fs1", name): (value,) for name, value in values.items()})
        await self.engine.poll_messages(("cyclic",))
        return {name: self.engine.states["fs1"].get(name, "not published") for name in values}

    async def test_nothing_of_the_first_pass_is_published(self) -> None:
        await self._started({"OutsideTemp": 9.0, "HeatDemandTemp": 14.4})
        nothing = dict.fromkeys(self.BAD, "not published")
        self.assertEqual(await self._pass(self.BAD), nothing)
        self.assertEqual(await self._pass(self.GOOD), nothing)
        self.assertEqual(await self._pass(self.GOOD), {name: float(value) for name, value in self.GOOD.items()})

    async def test_a_loss_that_lasts_is_shown_without_the_replacement_value(self) -> None:
        await self._started({"OutsideTemp": 9.0})
        for _ in range(3):
            await self._pass(self.BAD)
        shown = await self._pass(self.BAD)
        self.assertIsNone(shown["OutsideWeightedTemp"])
        self.assertEqual((shown["HeatDemandTemp"], shown["SupplyHCSetTemp"]), (0, 0))  # numbers, not replacement values

    async def test_a_unit_without_a_known_sensor_is_shown_at_once(self) -> None:
        for retained in (None, {}, {"OutsideTemp": None}, {"OutsideTemp": -100}):
            with self.subTest(retained=retained):
                await self._started(retained)
                self.assertEqual((await self._pass(self.BAD))["HeatDemandTemp"], 0)


class Hearing(SimulatedEbusd):
    """A bus on which the broadcast of the second heating module is heard `after` seconds after the start of ebusd."""

    after = 20.0
    heard = 0

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if (circuit, name) == ("em2", "HcMode") and self.clock() - self.start >= self.after:
            self.heard += 1
            count = max(f.index for f in self.model.messages["em2/HcMode"].fields) + 1
            return tuple("0" for _ in range(count))
        return await super().read(circuit, name, max_age)


class HeardDuringAPass(unittest.IsolatedAsyncioTestCase):
    async def _first_pass(self, **bus: Any) -> tuple[Hearing, TimedPublisher, MqttBridge]:
        model = Model.from_dict(json.loads(DEFAULT_METADATA_PATH.read_text(encoding="utf-8")))
        sim = Hearing(model, listed=set(SITE), read_cost=1.0, **(bus or {"loaded": set(SITE)}))
        engine = WeishauptEngine(Config(), client=sim)  # type: ignore[arg-type]
        engine._monotonic = sim.clock
        await engine.start()
        pub = TimedPublisher(sim)
        bridge = MqttBridge(engine.config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        return sim, pub, bridge

    async def test_a_broadcast_heard_during_the_first_pass_is_published_at_once(self) -> None:
        sim, pub, bridge = await self._first_pass()
        end = sim.clock() - sim.start
        self.assertGreater(end, 5 * 60)  # the first pass is long
        shown = pub.first("weishaupt/em2/state", lambda payload: "HcMode" in payload)
        self.assertLessEqual(shown, Hearing.after + bridge.config.poll_passive_interval + 2)
        # at its own interval, not before each read
        self.assertLessEqual(sim.heard, end / bridge.config.poll_passive_interval + 2)
        # nothing more on the bus
        self.assertEqual(len(sim.on_bus), len(set(sim.on_bus)))
        self.assertTrue(pub.last("weishaupt/bridge/info")["health"]["ok"])

    async def test_also_when_ebusd_finds_most_devices_late(self) -> None:
        sim, pub, bridge = await self._first_pass(loaded={"15"}, scans=((30.0, set(SITE)),))
        while len(bridge.engine.present_circuits) < len(SITE):  # the pass that takes them, and reads them in full
            sim.now += bridge.config.poll_passive_interval
            await bridge.poll_pass()
        taken = pub.first("weishaupt/bridge/info", lambda payload: "em2" in payload["circuits"])
        self.assertGreater(sim.clock() - sim.start, taken + 5 * 60)  # which is long
        shown = pub.first("weishaupt/em2/state", lambda payload: "HcMode" in payload)
        self.assertLessEqual(shown, taken + bridge.config.poll_passive_interval + 5)

    async def test_a_command_read_during_a_pass_does_not_start_it(self) -> None:
        bus = FakeEbusdClient()
        engine = WeishauptEngine(Config(), client=bus)  # type: ignore[arg-type]
        await engine.start()
        bridge = MqttBridge(engine.config, engine, FakePublisher())
        await bridge.poll_pass()
        self.assertIsNone(engine.before_read)
        self.assertFalse(bridge._hearing)


if __name__ == "__main__":
    unittest.main()
