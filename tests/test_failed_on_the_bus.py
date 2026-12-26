"""What the bus fails to read is asked for again soon, and what the device may have changed is asked of the device
(0.6.9). No bus, no broker."""
from __future__ import annotations

import unittest

from test_kept_over_a_loss import CutShort, LossCase
from weishaupt2mqtt.ebusd import EbusdError, EbusdInvalidValue, EbusdNoData, _raise_for
from weishaupt2mqtt.engine import REFUSALS_AT_MOST

SETTING = "fs1/RoomNormalTemp"
WEEK = "weishaupt/fs1/program/heating1"
MON1 = "fs1/HCProgram1Mon1"


class Noisy(CutShort):
    """An ebusd that answers a read of the keys of `errors` with that error, `times` times."""

    def __init__(self) -> None:
        super().__init__()
        self.errors: dict[str, EbusdError] = {}
        self.times = 1000

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        key = f"{circuit}/{name}"
        if key in self.errors and self.times:
            self.asked[key] += 1
            self.times -= 1
            raise self.errors[key]
        return await super().read(circuit, name, max_age)


class AFailedRead(LossCase):
    async def test_once_it_is_read_at_the_next_pass(self) -> None:
        for key, topic in ((SETTING, "weishaupt/fs1/state"), (MON1, WEEK)):
            with self.subTest(key=key):
                bus = Noisy()
                bus.errors, bus.times = {key: EbusdError("read: read timeout")}, 1
                pub, engine, bridge = await self._bridge(bus)
                await self._passes(bus, bridge, 2)
                self.assertEqual((bus.times, engine.unread), (0, set()))
                if key == SETTING:
                    self.assertIn("RoomNormalTemp", pub.last(topic))
                else:
                    self.assertTrue(pub.last(topic)["days"]["1"])

    async def test_always_it_is_left_to_the_hourly_pass_after_three_tries(self) -> None:
        for key in (SETTING, MON1):
            with self.subTest(key=key):
                bus = Noisy()
                bus.errors = {key: EbusdError("read: read timeout")}
                pub, engine, bridge = await self._bridge(bus)
                await self._passes(bus, bridge, 20)
                self.assertEqual(bus.asked[key], REFUSALS_AT_MOST)
                self.assertEqual(engine.unread, set())
                self.assertNotIn("RoomNormalTemp" if key == SETTING else "_", pub.last("weishaupt/fs1/state"))
                bus.errors.clear()
                await self._hourly(bus, bridge)
                self.assertIn("RoomNormalTemp", pub.last("weishaupt/fs1/state"))
                self.assertTrue(pub.last(WEEK)["days"]["1"])

    async def test_an_answer_is_not_asked_again(self) -> None:
        for key in (SETTING, MON1):
            for error in (EbusdNoData("no data stored"), EbusdInvalidValue("argument value out of valid range")):
                with self.subTest(key=key, error=error):
                    bus = Noisy()
                    bus.errors = {key: error}
                    _, engine, bridge = await self._bridge(bus)
                    await self._passes(bus, bridge, 20)
                    self.assertEqual(bus.asked[key], 1)
                    self.assertEqual(engine.unread, set())

    def test_what_ebusd_says(self) -> None:
        for answer, kind in (("ERR: argument value out of valid range", EbusdInvalidValue),
                             ("ERR: invalid position in decode", EbusdInvalidValue),
                             ("ERR: read timeout", EbusdError), ("ERR: NAK received", EbusdError)):
            with self.assertRaises(EbusdError) as caught:
                _raise_for(answer, "read")
            self.assertIs(type(caught.exception), kind, answer)


if __name__ == "__main__":
    unittest.main()
