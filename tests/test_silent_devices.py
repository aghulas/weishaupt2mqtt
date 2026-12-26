"""A passive message no longer received is named in `_silent` of its circuit. No bus, no broker."""
from __future__ import annotations

import unittest

from test_bridge import FakeEbusdClient
from test_starting_devices import GOOD, STATUS
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import EbusdConnectionError, EbusdError, parse_last_heard
from weishaupt2mqtt.engine import SILENT_AFTER, WeishauptEngine

KEY = "ka/Boiler2Status"


class SilentDevices(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bus = FakeEbusdClient()
        self.engine = WeishauptEngine(Config(), client=self.bus)  # type: ignore[arg-type]
        self.now = 1000.0
        self.engine._monotonic = lambda: self.now
        await self.engine.start()
        self.bus.values[STATUS] = tuple(GOOD.split(";"))
        self.bus.heard = {KEY: "2026-12-25 13:12:00"}

    async def _pass(self, seconds: float = 0.0) -> list[str]:
        self.now += seconds
        return await self.engine.poll_messages(("passive",))

    async def test_a_silent_boiler_is_named_and_its_last_value_stays(self) -> None:
        self.assertEqual(await self._pass(), ["ka"])
        self.assertEqual(self.engine.states["ka"]["_silent"], {})
        before = self.engine.states["ka"]["Boiler2Status"]
        self.assertEqual(await self._pass(SILENT_AFTER), [])
        self.assertEqual(await self._pass(15), ["ka"])  # said once
        self.assertEqual(list(self.engine.states["ka"]["_silent"]), ["Boiler2Status"])
        self.assertEqual(self.engine.states["ka"]["Boiler2Status"], before)
        self.assertEqual(await self._pass(15), [])

        self.bus.heard[KEY] = "2026-12-25 13:40:00"  # heard again, with the same values
        self.assertEqual(await self._pass(15), ["ka"])
        self.assertEqual(self.engine.states["ka"]["_silent"], {})

    async def test_equal_values_that_keep_coming_are_not_silent(self) -> None:
        await self._pass()
        for minute in range(40):
            self.bus.heard[KEY] = f"2026-12-25 14:{minute:02d}:00"
            self.assertEqual(await self._pass(60), [])

    async def test_a_clock_of_ebusd_set_back_is_not_silence(self) -> None:
        await self._pass()
        self.bus.heard[KEY] = "2026-10-25 02:00:00"
        await self._pass(SILENT_AFTER)
        await self._pass(15)
        self.assertEqual(self.engine.states["ka"]["_silent"], {})

    async def test_a_restarted_ebusd_that_heard_nothing_does_not_reset_the_age(self) -> None:
        await self._pass()
        self.bus.heard = {}
        await self._pass(SILENT_AFTER + 1)
        self.assertEqual(list(self.engine.states["ka"]["_silent"]), ["Boiler2Status"])

    async def test_the_load_is_silent_with_the_status_of_its_boiler_only(self) -> None:
        self.bus.values[("ka", "Boiler2Power")] = ("25", "23", "100")
        self.bus.heard["ka/Boiler2Power"] = "2026-12-25 13:00:00"
        await self._pass()
        for minute in range(30):  # no heat asked: no load sent, the status goes on
            self.bus.heard[KEY] = f"2026-12-25 14:{minute:02d}:00"
            await self._pass(60)
        self.assertEqual(self.engine.states["ka"]["_silent"], {})
        await self._pass(SILENT_AFTER + 1)
        self.assertEqual(set(self.engine.states["ka"]["_silent"]), {"Boiler2Status", "Boiler2Power"})

    async def test_a_bus_without_a_signal_ages_the_values_too(self) -> None:
        await self._pass()
        self.engine.signal_lost = True
        await self._pass(SILENT_AFTER + 1)
        self.assertEqual(list(self.engine.states["ka"]["_silent"]), ["Boiler2Status"])
        self.engine.signal_lost = False
        self.bus.heard[KEY] = "2026-12-25 15:00:00"
        await self._pass(15)
        self.assertEqual(self.engine.states["ka"]["_silent"], {})

    async def test_an_ebusd_gone_and_restarted_within_the_time_is_not_silence(self) -> None:
        await self._pass()
        self.bus.down = True
        with self.assertRaises(EbusdConnectionError):
            await self._pass(300)
        self.bus.down = False
        self.bus.heard = {}  # it restarted
        await self._pass(15)
        self.assertEqual(self.engine.states["ka"]["_silent"], {})
        self.bus.heard = {KEY: "2026-12-25 13:18:00"}
        await self._pass(SILENT_AFTER)
        self.assertEqual(self.engine.states["ka"]["_silent"], {})

    async def test_an_ebusd_that_does_not_give_the_time_leaves_the_state_as_it_was(self) -> None:
        async def refused() -> dict[str, str]:
            raise EbusdError("find: refused")

        self.bus.last_heard = refused  # type: ignore[method-assign]
        await self._pass()
        await self._pass(SILENT_AFTER + 1)
        self.assertIn("Boiler2Status", self.engine.states["ka"])
        self.assertNotIn("_silent", self.engine.states["ka"])


class LastHeard(unittest.TestCase):
    def test_the_lines_of_find(self) -> None:
        self.assertEqual(parse_last_heard(
            "Ka Status = f1fe500a0d0100 /  [ZZ=fe, lastup=2026-12-26 14:07:01, passive read]\n"
            "em1 HcMode = 3050501407 / 09 [ZZ=50, lastup=2026-12-26 14:07:09, passive read]\n"
            "ka Boiler3Status = no data stored [ZZ=10, passive read]"),
            {"ka/Status": "2026-12-26 14:07:01", "em1/HcMode": "2026-12-26 14:07:09"})
