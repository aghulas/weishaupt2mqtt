"""A failed read is no reading (0.5.2): a slot of a weekly program that times out is not an empty slot. No bus, no
broker."""
from __future__ import annotations

import unittest
from pathlib import Path

from test_bridge import FakeEbusdClient
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import EbusdError
from weishaupt2mqtt.engine import WeishauptEngine

HERE = Path(__file__).resolve().parent

PROGRAM = ("fs1", "heating1")
MON1 = ("fs1", "HCProgram1Mon1")

class FlakyBus(FakeEbusdClient):
    """The fake bus, with the slots in `failing` answering `ERR: read timeout`."""

    def __init__(self) -> None:
        super().__init__()
        self.failing: set[tuple[str, str]] = set()
        self.asked: list[tuple[str, str]] = []

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        self.asked.append((circuit, name))
        if (circuit, name) in self.failing:
            raise EbusdError("read: read timeout")
        return await super().read(circuit, name, max_age)

class FailedProgramReads(unittest.IsolatedAsyncioTestCase):
    async def _engine(self) -> tuple[FlakyBus, WeishauptEngine]:
        bus = FlakyBus()
        engine = WeishauptEngine(Config(program_cache_age=0), client=bus)
        await engine.start()
        return bus, engine

    async def test_a_failed_slot_changes_nothing(self) -> None:
        bus, engine = await self._engine()
        self.assertIn(PROGRAM, await engine.poll_programs())
        good = dict(engine.programs_state["fs1"]["heating1"])
        self.assertEqual(good["days"]["1"], ["06:30-18:00"])

        bus.failing.add(MON1)
        self.assertEqual(await engine.poll_programs(), [])  # not published as a change ...
        self.assertEqual(engine.programs_state["fs1"]["heating1"], good)  # ... and the last good week stays

        bus.failing.clear()  # the bus answers again with the same week: still no change
        self.assertEqual(await engine.poll_programs(), [])
        # and a real change after a failed pass is published
        bus.values[MON1] = ("20:00", "Enabled", "08:00", "Enabled")
        self.assertIn(PROGRAM, await engine.poll_programs())
        self.assertEqual(engine.programs_state["fs1"]["heating1"]["days"]["1"], ["08:00-20:00"])

    async def test_the_slots_after_a_failed_one_are_still_read(self) -> None:
        """As in 0.5.2: a failed slot does not end the pass over the program. The slots after it are asked all the
        same, so that ebusd holds them and the next pass of a noisy bus needs only the slot that failed."""
        bus, engine = await self._engine()
        bus.failing.add(MON1)
        bus.asked.clear()
        self.assertNotIn(PROGRAM, await engine.poll_programs(["fs1"]))
        asked = bus.asked[bus.asked.index(MON1) + 1:]
        self.assertIn(("fs1", "HCProgram1Mon2"), asked)
        self.assertIn(("fs1", "HCProgram1Sun3"), asked)

    async def test_nothing_is_published_for_a_program_never_read(self) -> None:
        bus, engine = await self._engine()
        bus.failing.add(MON1)
        self.assertNotIn(PROGRAM, await engine.poll_programs())
        self.assertNotIn("heating1", engine.programs_state.get("fs1", {}))

    async def test_a_program_without_a_value_is_still_published(self) -> None:
        # no value stored (ebusd answers `no data stored`): an unused slot, not a failed read, as before
        bus, engine = await self._engine()
        del bus.values[("fs1", "HCProgram1Mon2")]
        self.assertIn(PROGRAM, await engine.poll_programs())

if __name__ == "__main__":
    unittest.main()
