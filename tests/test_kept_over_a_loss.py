"""What stays published, and when it is read again, when a read of the weekly programs and fault memories is cut short
(0.6.8). No bus, no broker."""
from __future__ import annotations

import dataclasses
import unittest
from collections import Counter

import test_ebusd_restart as restart
from weishaupt2mqtt.ebusd import EbusdError, EbusdInfo, EbusdNoSignal
from weishaupt2mqtt.engine import REFUSALS_AT_MOST

FAULTS = "weishaupt/bc1/faults"
SLOT = "bc1/FaultHistorySlot"


class CutShort(restart.RestartingEbusd):
    """An ebusd whose bus loses its signal, and a boiler that refuses an entry of its fault memory."""

    def __init__(self) -> None:
        super().__init__()
        self.signal = True
        self.signal_until: int | None = None  # the signal goes once that many more messages are read from the bus
        self.refused: set[str] = set()
        self.asked: Counter[str] = Counter()

    async def info(self) -> EbusdInfo:
        return dataclasses.replace(await super().info(), signal=self.signal)

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        key = f"{circuit}/{name}"
        self.asked[key] += 1
        if circuit in self.circuits and key not in self.cache and not self.full.messages[key].passive:
            if self.signal_until == 0:
                self.signal, self.signal_until = False, None
            if not self.signal:
                raise EbusdNoSignal("no signal")
            if self.signal_until is not None:
                self.signal_until -= 1
            if key in self.refused:
                raise EbusdError(f"read: {key}: NAK received")
        return await super().read(circuit, name, max_age)

    def fault(self, slot: int, code: str) -> None:
        message = self.full.messages[f"{SLOT}{slot}"]
        self.recorded[message.key] = tuple(
            code if fld.name == "number" else value
            for fld, value in zip(message.fields, self.recorded[message.key], strict=True))


class LossCase(restart.RestartCase):
    _published = staticmethod(restart.LostDuringAFullRead._published)
    _passes = restart.LostDuringAFullRead._passes

    async def _hourly(self, bus, bridge, passes: int = 1) -> None:
        bridge.tick = 240
        await self._passes(bus, bridge, passes)


class ASignalLost(LossCase):
    async def _reference(self):
        bus = CutShort()
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        whole, reads = self._published(pub), len(bus.on_bus)
        self.assertEqual(len(whole[FAULTS]["history"]), 6)
        return bus, pub, engine, bridge, whole, reads

    async def test_during_an_hourly_pass(self) -> None:
        _, _, _, _, _, reads = await self._reference()
        for cut in range(1, reads, reads // 15):
            with self.subTest(cut=cut):
                bus, pub, engine, bridge, whole, _ = await self._reference()
                bus.cache.clear()
                bus.recorded["fs1/RoomNormalTemp"] = ("23.5",)
                bus.fault(3, "57")
                bus.signal_until, sent = cut, len(pub.messages)
                await self._hourly(bus, bridge)
                self.assertFalse(bus.signal)
                for topic, payload, _ in pub.messages[sent:]:
                    if topic.endswith("/faults") or "/program/" in topic:
                        self.fail(f"published while not read whole: {topic} {payload}")
                await self._passes(bus, bridge, 6)
                self.assertEqual(pub.last("weishaupt/bridge/state"), "offline")
                self.assertTrue(engine.unread)

                bus.signal = True
                await self._passes(bus, bridge, 5)  # what the next look at ebusd's state takes, a minute at most
                after = self._published(pub)
                self.assertEqual(after["weishaupt/fs1/state"].pop("RoomNormalTemp"), 23.5)
                whole["weishaupt/fs1/state"].pop("RoomNormalTemp")
                codes = {entry["slot"]: entry["number"] for entry in after.pop(FAULTS)["history"]}
                self.assertEqual((len(codes), codes[3]), (6, 57))
                whole.pop(FAULTS)
                self.assertEqual(after, whole)
                self.assertEqual(engine.unread, set())

    async def test_for_a_moment(self) -> None:
        """Back before ebusd is asked for its state again: read at the next pass."""
        bus, pub, engine, bridge, whole, reads = await self._reference()
        bus.cache.clear()
        bus.signal_until = reads - 5
        await self._hourly(bus, bridge)
        self.assertTrue(engine.unread)
        bus.signal = True
        await self._passes(bus, bridge, 1)
        self.assertEqual(engine.unread, set())
        self.assertEqual(self._published(pub), whole)

    async def test_during_the_first_pass(self) -> None:
        _, _, _, _, whole, reads = await self._reference()
        for left in (3, 9, 40):
            with self.subTest(left=left):
                bus = CutShort()
                pub, _, bridge = await self._bridge(bus)
                bus.signal_until = reads - left
                await self._passes(bus, bridge, 3)
                self.assertNotIn(FAULTS, self._published(pub))  # nothing over what an earlier run left retained
                bus.signal = True
                await self._passes(bus, bridge, 8)
                self.assertEqual(self._published(pub), whole)


class AnEntryRefused(LossCase):
    async def test_the_last_reading_of_it_stands_in(self) -> None:
        bus = CutShort()
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        before = {entry["slot"]: entry for entry in pub.last(FAULTS)["history"]}
        bus.cache.clear()
        bus.refused = {f"{SLOT}2"}
        bus.fault(3, "57")
        bus.asked.clear()
        await self._hourly(bus, bridge, 20)
        after = {entry["slot"]: entry for entry in pub.last(FAULTS)["history"]}
        self.assertEqual(after.pop(3)["number"], 57)
        before.pop(3)
        self.assertEqual(after, before)
        self.assertEqual(bus.asked[f"{SLOT}2"], REFUSALS_AT_MOST)
        self.assertEqual(engine.unread, set())

    async def test_never_read_it_is_left_out(self) -> None:
        bus = CutShort()
        bus.refused = {f"{SLOT}2"}
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 20)
        self.assertEqual({entry["slot"] for entry in pub.last(FAULTS)["history"]}, {1, 3, 4, 5, 6})
        self.assertEqual(bus.asked[f"{SLOT}2"], REFUSALS_AT_MOST)
        self.assertEqual(engine.unread, set())

    async def test_refused_once_it_is_read_at_the_next_try(self) -> None:
        bus = CutShort()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        bus.cache.clear()
        bus.fault(2, "57")
        bus.refused = {f"{SLOT}2"}
        await self._hourly(bus, bridge)
        bus.refused.clear()
        await self._passes(bus, bridge, 1)
        self.assertIn((2, 57), {(entry["slot"], entry["number"]) for entry in pub.last(FAULTS)["history"]})

    async def test_all_of_them(self) -> None:
        bus = CutShort()
        bus.refused = {f"{SLOT}{n}" for n in range(1, 7)}
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 20)
        self.assertNotIn(FAULTS, self._published(pub))
        self.assertEqual(engine.unread, set())

    async def test_an_empty_memory_is_published_empty(self) -> None:
        bus = CutShort()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        bus.cache.clear()
        for n in range(1, 7):
            bus.fault(n, "0")
        await self._hourly(bus, bridge)
        self.assertEqual(pub.last(FAULTS)["history"], [])


if __name__ == "__main__":
    unittest.main()
