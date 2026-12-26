"""What stays published, and when it is read again, when a read of the weekly programs and fault memories is cut short
(0.6.8). No bus, no broker."""
from __future__ import annotations

import dataclasses
import unittest
from collections import Counter

import test_ebusd_restart as restart
from weishaupt2mqtt.ebusd import EbusdError, EbusdInfo, EbusdNoSignal, EbusdNotFound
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


class ARestartNotNoticed(LossCase):
    """ebusd restarts while the reading loop waits between two reads (an installation report is being read): the reads
    before were answered, those after are answered `element not found` until the device is scanned again."""

    async def _restarted_at(self, key: str, loaded: tuple[str, ...]):
        bus = CutShort()
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        whole = self._published(pub)
        bus.cache.clear()
        bus.recorded["fs1/RoomNormalTemp"] = ("23.5",)
        read = bus.read

        async def then_restart(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
            values = await read(circuit, name, max_age)
            if f"{circuit}/{name}" == key:
                bus.read = read  # type: ignore[method-assign]
                bus.restart(*loaded)
            return values

        bus.read = then_restart  # type: ignore[method-assign]
        sent = len(pub.messages)
        await self._hourly(bus, bridge, 3)
        self.assertEqual([t for t, _, _ in pub.messages[sent:] if t.endswith("/faults") or "/program/" in t], [])
        self.assertTrue(engine.unread)
        self.assertEqual(pub.last("weishaupt/bridge/state"), "online")
        start = len(bus.on_bus)
        bus.load(*restart.FILES)
        await self._passes(bus, bridge, 1)
        self.assertEqual(engine.unread, set())
        after = self._published(pub)
        self.assertEqual(after["weishaupt/fs1/state"].pop("RoomNormalTemp"), 23.5)
        whole["weishaupt/fs1/state"].pop("RoomNormalTemp")
        self.assertEqual(after, whole)
        return Counter(bus.on_bus[start:])

    async def test_in_the_middle_of_a_week(self) -> None:
        week = CutShort().full.groups["fs1/heating1"].members
        for loaded in (("08",), ("08", "15"), ()):
            for slot in (0, 4, 19):
                with self.subTest(loaded=loaded, slot=slot):
                    read = await self._restarted_at(week[slot], loaded)
                    self.assertEqual({read[key] for key in week}, {1})  # once more, and once only

    async def test_in_the_middle_of_the_settings(self) -> None:
        settings = [m.key for m in CutShort().full.messages.values()
                    if m.circuit == "bc1" and restart.WeishauptEngine._is_setting(m)]
        await self._restarted_at(settings[1], ("15",))

    async def test_in_the_middle_of_the_fault_memory(self) -> None:
        await self._restarted_at(f"{SLOT}3", ("15", "35", "50"))

    async def test_a_line_ebusd_never_had_does_not_hold_the_week(self) -> None:
        """An ebusd with older definitions: it holds the file, not that slot."""
        bus = CutShort()
        slot = bus.full.groups["fs1/heating1"].members[2]
        read = bus.read

        async def without(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
            if f"{circuit}/{name}" == slot:
                raise EbusdNotFound("element not found")
            return await read(circuit, name, max_age)

        bus.read = without  # type: ignore[method-assign]
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        self.assertIn("weishaupt/fs1/program/heating1", self._published(pub))
        self.assertEqual(engine.unread, set())

    async def test_a_live_value_ebusd_never_had_asks_nothing_more(self) -> None:
        """The four lines of boilers 3 and 4 on an installation without them, asked for every minute."""
        bus = CutShort()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        read, listed, missing = bus.read, bus.definitions, Counter[str]()
        lists: list[str] = []

        async def without(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
            if circuit == "ka" and name.startswith(("Boiler3", "Boiler4")):
                missing[name] += 1
                raise EbusdNotFound("element not found")
            return await read(circuit, name, max_age)

        async def definitions(circuit: str, write: bool = False) -> Any:
            lists.append(circuit)
            return await listed(circuit, write)

        bus.read, bus.definitions = without, definitions  # type: ignore[method-assign]
        await self._passes(bus, bridge, 20)
        self.assertGreaterEqual(missing["Boiler3Status"], 4)
        self.assertEqual(lists, [])

    async def test_an_empty_week_is_published_empty(self) -> None:
        bus = CutShort()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        self.assertTrue(any(pub.last("weishaupt/fs1/program/heating1")["days"].values()))
        bus.cache.clear()
        for key in bus.full.groups["fs1/heating1"].members:
            bus.recorded[key] = bus.recorded[bus.full.groups["fs1/heating1"].members[2]]  # an unused slot
        await self._hourly(bus, bridge)
        self.assertEqual(pub.last("weishaupt/fs1/program/heating1")["days"], {str(day): [] for day in range(1, 8)})


if __name__ == "__main__":
    unittest.main()
