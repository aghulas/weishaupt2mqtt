"""What the bus fails to read is asked for again soon, and what the device may have changed is asked of the device
(0.6.9). No bus, no broker."""
from __future__ import annotations

import unittest
from collections import Counter

from test_definitions_4_0 import INSTALL
from test_definitions_4_8 import METADATA_48, RAW_48, Ebusd48
from test_kept_over_a_loss import FAULTS, SLOT, CutShort, LossCase
from test_oil_boiler import OIL_ALONE
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import EbusdError, EbusdInvalidValue, EbusdNoData, _raise_for
from weishaupt2mqtt.engine import REFUSALS_AT_MOST, WeishauptEngine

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


class Holding(CutShort):
    """An ebusd that holds every value it read for ever, as a real one does up to the age it is asked for: only a read from
    the device (`read -f`) shows what changed there."""

    def __init__(self) -> None:
        super().__init__()
        self.held: dict[str, tuple[str, ...]] = {}
        self.from_device: Counter[str] = Counter()

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        key = f"{circuit}/{name}"
        live = self.full.messages[key].reading_class in ("passive", "cyclic")
        # the pointer and the counters are read every hour: here they are always as the device has them
        mark = "Pointer" in name or self.full.messages[key].family == "fault_counter"
        if max_age and key in self.held and not live and not mark:
            return self.held[key]
        self.held[key] = await super().read(circuit, name, max_age)
        self.from_device[key] += 1
        return self.held[key]


class ANewFault(LossCase):
    """The entry a new fault is written to is one ebusd holds as it was before, for up to a day."""

    def _write(self, bus: Holding, slot: int, code: str) -> None:
        bus.fault(slot, code)
        bus.recorded["bc1/FaultHistoryPointer"] = ("0", str(0x0201 + 8 * slot))

    async def test_is_shown_at_the_next_hourly_pass(self) -> None:
        bus = Holding()
        self._write(bus, 2, "11")
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        first = pub.last(FAULTS)["history"][0]
        self.assertEqual((first["slot"], first["number"]), (2, 11))
        self._write(bus, 3, "57")
        await self._hourly(bus, bridge)
        first = pub.last(FAULTS)["history"][0]
        self.assertEqual((first["slot"], first["number"]), (3, 57))

    async def test_without_one_the_entries_are_not_asked_of_the_device_again(self) -> None:
        bus = Holding()
        _, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        self.assertEqual({bus.from_device[f"{SLOT}{n}"] for n in range(1, 7)}, {1})
        for _ in range(3):
            await self._hourly(bus, bridge)
        self.assertEqual({bus.from_device[f"{SLOT}{n}"] for n in range(1, 7)}, {1})

    async def test_a_counter_that_rose_says_it_too(self) -> None:
        """The pointer is back at the same entry, or could not be read."""
        bus = Holding()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        bus.fault(2, "57")
        bus.recorded["bc1/FaultCounters1"] = ("0", "9", *bus.recorded["bc1/FaultCounters1"][2:])
        await self._hourly(bus, bridge)
        self.assertIn((2, 57), {(e["slot"], e["number"]) for e in pub.last(FAULTS)["history"]})

    async def test_a_bridge_that_starts_asks_the_device(self) -> None:
        """ebusd was there before it, and may hold the entries of yesterday."""
        bus = Holding()
        bus.held = {f"{SLOT}{n}": bus.recorded[f"{SLOT}{n}"] for n in range(1, 7)}
        self._write(bus, 3, "57")
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        first = pub.last(FAULTS)["history"][0]
        self.assertEqual((first["slot"], first["number"]), (3, 57))

    async def test_an_entry_not_answered_at_first_is_asked_of_the_device_until_it_answers(self) -> None:
        bus = Holding()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        self._write(bus, 3, "57")
        bus.refused = {f"{SLOT}3"}
        bus.cache.clear()
        await self._hourly(bus, bridge)
        bus.refused.clear()
        await self._passes(bus, bridge, 1)
        first = pub.last(FAULTS)["history"][0]
        self.assertEqual((first["slot"], first["number"]), (3, 57))

    async def test_an_entry_that_stays_silent_is_left_out_not_shown_as_it_was(self) -> None:
        """What was read of it before is no longer there: it would be shown as the latest fault."""
        bus = Holding()
        self._write(bus, 2, "11")
        bus.fault(3, "12")
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        self._write(bus, 3, "57")
        bus.refused = {f"{SLOT}3"}
        bus.cache.clear()
        await self._hourly(bus, bridge, 6)
        shown = pub.last(FAULTS)["history"]
        self.assertEqual((shown[0]["slot"], shown[0]["number"]), (2, 11))
        self.assertNotIn(3, {entry["slot"] for entry in shown})
        self.assertEqual(engine.unread, set())
        bus.refused.clear()
        await self._hourly(bus, bridge)
        first = pub.last(FAULTS)["history"][0]
        self.assertEqual((first["slot"], first["number"]), (3, 57))

    async def test_no_entry_answered_the_history_stays_and_the_counters_are_shown(self) -> None:
        bus = Holding()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        before = pub.last(FAULTS)["history"]
        self.assertTrue(before)
        bus.recorded["bc1/FaultCounters1"] = ("0", "9", *bus.recorded["bc1/FaultCounters1"][2:])
        bus.refused = {f"{SLOT}{n}" for n in range(1, 7)}
        bus.cache.clear()
        await self._hourly(bus, bridge, 6)
        self.assertEqual(pub.last(FAULTS)["history"], before)
        self.assertIn(9, [counter["count"] for counter in pub.last(FAULTS)["counters"]])

    async def test_on_the_oil_boiler_with_both_messages_of_the_entry(self) -> None:
        bus = Ebusd48(RAW_48, OIL_ALONE, INSTALL)
        held: dict[str, tuple[str, ...]] = {}
        read = bus.read

        async def holding(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
            if max_age and name.startswith("FaultHistoryEntry") and name in held:
                return held[name]
            held[name] = await read(circuit, name, max_age)
            return held[name]

        bus.read = holding  # type: ignore[method-assign]
        for slot, code, load in ((4, "11", "40"), (5, "12", "55")):
            entry, more = f"ob/FaultHistoryEntry{slot}", f"ob/FaultHistoryEntry{slot}Values"
            for key, name, value in ((entry, "number", code), (entry, "load", load), (more, "supplytemp", load)):
                bus.recorded[key] = tuple(value if fld.name == name else recorded for fld, recorded in
                                          zip(bus.full.messages[key].fields, bus.recorded[key], strict=True))
            bus.recorded["ob/FaultHistoryPointer"] = ("0", str(slot))
            if slot == 4:
                engine = WeishauptEngine(Config(metadata_path=METADATA_48), client=bus)  # type: ignore[arg-type]
                await engine.start()
            await engine.poll_faults()
            first = engine.faults_state["ob"]["history"][0]
            self.assertEqual((first["slot"], first["number"], first["load"], first["supplytemp"]),
                             (slot, int(code), int(load), int(load)))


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
