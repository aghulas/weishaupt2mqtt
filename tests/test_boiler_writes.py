"""The guarded write of a boiler setting (`boiler_writes`) on a simulated automat WTC-A 03.15, with every fault it is
built to stop at. The automat is a model: what it does after a write is assumed, not observed (record
`wtc-a-slot-writes` of the definitions)."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from test_bridge import FakePublisher
from weishaupt2mqtt import boiler_writes, descriptor
from weishaupt2mqtt.boiler_writes import BLOCKS, BoilerWrites, boiler_specs, check_byte, master_of
from weishaupt2mqtt.bridge import MqttBridge, run_forever
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import (
    EbusdConnectionError,
    BusAddress, CommandRefused, Definition, EbusdClient, EbusdError, EbusdLate, EbusdNotFound, FieldDefinition, check_command,
    check_slot_write,
)
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.discovery import take_definitions
from weishaupt2mqtt.guard import WriteGuard, WriteRefused
from weishaupt2mqtt.model import Model

DATA = Path(__file__).resolve().parent / "data"
METADATA = DATA / "metadata-boiler-trial.json"  # circuit ga315 of a trial build: P43 is written too, for the bounds and the lists
RELEASE = DATA / "metadata-4.10.0-ga315.json"  # circuit ga315 of the release: P42 alone
FIRST = 0x17
# the stored settings of a WTC 25-A 03.15, P42 40 and P43 70, with the check byte the automat had (0x3c)
STORED = bytes.fromhex("4604e56e" "4e5151e50328466214e5ff00" "323704440f1c190096202960" "3c0978d1082df0f114293c1e")
IDLE, BURNING = bytes.fromhex("0100000200"), bytes.fromhex("01067f5222")
MIN = {"setting": "PumpSpeedMin", "value": 41, "expected": 40, "confirm": True}


def line(name: str, slot: str, **changes: Any) -> Definition:
    spec = {"zz": "03", "pbsb": "5004", "id": slot, **changes}
    return Definition("w", "ga315", name, "", (FieldDefinition("value", "m", "UCH", "", "%"),), **spec)


LINES = {"ga315": [line("PumpSpeedMin", "2a"), line("PumpSpeedMax", "2b")]}


# what the status shows after the telegram, by fault: seconds, bytes
SHOWN = {"locks at once": [(0, "0133800000")], "locks after a minute": [(60, "0133800000")],
         "locks, without the bit": [(0, "0133000000")], "shows a fault for a while": [(20, "0121800000"), (65, "0100000000")],
         "locks at the end": [(119, "0133800000")], "locks, nothing stored": [(0, "0133800000")],
         "burns": [(20, "01067f5222")], "a phase above 9": [(20, "010e000000")]}


class Automat:
    """The part of the ebusd client the sequence uses, over a model of the automat. `fault` names what goes wrong."""

    def __init__(self, fault: str = "") -> None:
        self.fault, self.now, self.sent = fault, 1000.0, []
        self.store = bytearray(STORED)
        self.working = bytearray(self.store[0x20 - FIRST:0x22 - FIRST])
        self.status = IDLE
        self.next_status: list[bytes] = []
        self.later: list[tuple[float, Any]] = []
        self.unread = 0  # reads that fail
        self.water: dict[str, str] = {}  # what a hot-water message shows instead of off
        self.mute = ""  # when the last status came, once the boiler sends none any more
        self.busy = 0.0  # seconds the connection to ebusd is taken when the write comes
        self.then: Any = None  # called while the connection to ebusd is taken
        self.bytes: dict[str, tuple[str, bytes]] = {}  # telegrams given instead of the right ones

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        for due, action in [x for x in self.later if x[0] <= self.now]:
            action()
        self.later = [x for x in self.later if x[0] > self.now]
        await asyncio.sleep(0)

    def seal(self) -> None:
        self.store[0x3C - FIRST] = check_byte(bytes(self.store[:0x3C - FIRST]))

    async def read_from_bus(self, circuit: str, name: str) -> tuple[str, ...]:
        if self.unread:
            self.unread -= 1
            raise EbusdError("read timeout")
        if name in ("AutomatDemandBits", "AutomatChangeoverValve"):
            return ("0", self.water.get(name, "off"))
        return {"PumpSpeedMin": (str(self.working[0]),), "PumpSpeedMax": (str(self.working[1]),),
                "AutomatPumpSignalRange": ("0", str(self.working[0]), str(self.working[1]))}.get(name, ("0",))

    async def last_bytes(self, circuit: str, name: str) -> tuple[str, bytes]:
        low, high = self.working
        if name in self.bytes:
            return self.bytes[name]
        if name == "PumpSpeedMin":
            return "31085003012a", bytes((6, 0x35, low, 0x29, 0x2B, 0x14, 0x14))
        if name == "PumpSpeedMax":
            return "31085003012b", bytes((6, 0x35, high, 0x2A, 0x2D, low, low))
        request, first, size = {"InstallerParameters0": ("233217", 0x17, 4), "InstallerParameters": ("dfb21b", 0x1B, 12),
                                "InstallerParameters2": ("e3b227", 0x27, 12),
                                "InstallerParameters3": ("f7b233", 0x33, 12)}[name]
        return f"3108500003{request}", bytes((size + 1, 0)) + bytes(self.store[first - FIRST:first - FIRST + size])

    async def last_heard(self) -> dict[str, str]:
        return {}

    async def last_status(self, circuit: str) -> tuple[str, str]:
        if self.fault == "just started" and self.now < 1020:
            raise EbusdNotFound("element not found")
        if self.mute:  # the last one stays in the memory of ebusd
            return self.mute, "f1fe500a05" + IDLE.hex()
        if self.fault == "no status":
            return "2026-12-28 10:00:00", "f1fe500a05" + self.status.hex()
        turn = int(self.now // 30)
        status = self.status
        if self.next_status and turn > 33:
            status = self.next_status[0]
        return f"turn {turn}", f"f1fe500a{len(status):02x}" + status.hex()

    async def write_slot(self, circuit: str, telegram: str, ready: Any) -> str:
        check_slot_write(f"write -c {circuit} -h {telegram}")
        self.now += self.busy
        if self.then:
            self.then()
        if self.fault == "status gone":
            raise EbusdLate("not sent, no status")
        ready(*await self.last_status(circuit))
        self.sent.append(telegram)
        fault, slot, value = self.fault, int(telegram[8:10], 16) - 0x2A, int(telegram[10:12], 16)
        if fault in SHOWN:
            for after, status in SHOWN[fault]:
                self.later.append((self.now + after, lambda status=status: setattr(self, "status", bytes.fromhex(status))))
        if fault == "falls silent":
            self.mute = (await self.last_status(circuit))[0]
        if fault == "locks, nothing stored":
            return "done"
        if fault == "not found":
            raise EbusdNotFound("element not found")
        if fault in ("nak", "silent"):
            raise EbusdError(f"write failed: {'NAK received' if fault == 'nak' else 'read timeout'}")
        if fault == "ignored":
            return "done"
        self.working[slot] = value
        if fault != "ram only":
            self.store[0x20 - FIRST + slot] = value
        if fault == "other byte":
            self.store[0x30 - FIRST] ^= 1
        if fault == "stored, not shown":
            self.working[slot] = value - 1
        if fault == "wrong value":
            self.working[slot] = self.store[0x20 - FIRST + slot] = value + 1
        if fault == "late":
            self.later.append((self.now + 60, self.seal))
        elif fault != "stale":
            self.seal()
        if fault == "reverts":
            def back() -> None:
                self.working[slot] = self.store[0x20 - FIRST + slot] = 40
                self.seal()
            self.later.append((self.now + 60, back))
        if fault == "deaf":
            self.unread = 10**6
        if fault == "lost ack":
            raise EbusdError("write failed: ACK error")
        return "done"


class BoilerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "boiler_write.json"

    def kept(self) -> str:
        return str(json.loads(self.file.read_text())["state"])

    def writer(self, fault: str = "", **options: Any) -> tuple[Automat, BoilerWrites, list[dict[str, Any]]]:
        if not options.get("kept"):
            self.file.unlink(missing_ok=True)
        automat = Automat(fault)
        model = Model.load(METADATA)
        guard = WriteGuard(writes_enabled=options.get("writes", True), installer_writes_enabled=options.get("installer", True))
        host = SimpleNamespace(client=automat, model=model, guard=guard, states={"ga315": {"PumpSpeedMin": 40}}, own_address=options.get("own", "31"),
                               info=options.get("info"), present_circuits=options.get("circuits", ["ga315"]))
        writer = BoilerWrites(host, options.get("enabled", True), options.get("file", self.file), automat.sleep, lambda: automat.now)  # type: ignore[arg-type]
        writer.specs = boiler_specs(model, LINES)
        states: list[dict[str, Any]] = []

        async def publish(state: dict[str, Any]) -> None:
            states.append(state)
        writer.publish_state = publish
        return automat, writer, states

    async def write(self, writer: BoilerWrites, **changes: Any) -> dict[str, Any]:
        return await writer.write("ga315", {**MIN, **changes})


class Sequence(BoilerCase):
    async def test_written(self) -> None:
        for fault in ("", "late", "lost ack", "just started"):
            with self.subTest(fault):
                automat, writer, states = self.writer(fault)
                result = await self.write(writer)
                self.assertEqual((result["status"], result["before"], result["after"], result["applied"]), ("ok", 40, 41, True))
                self.assertEqual(automat.sent, ["03500402" "2a29"])
                self.assertEqual("bus_error" in result, fault == "lost ack")
                self.assertEqual([s["state"] for s in states], ["writing", "idle"])  # the first before the telegram
                self.assertEqual(automat.store[0x3C - FIRST], 0xF2)
                self.assertIsNone(writer.blocked)
                self.assertEqual(self.kept(), "idle")
                self.assertEqual(writer.host.states["ga315"]["PumpSpeedMin"], 41)  # what the next `expected` is taken from

    async def test_not_taken(self) -> None:
        for fault in ("nak", "silent", "ignored"):
            with self.subTest(fault):
                automat, writer, _ = self.writer(fault)
                self.assertEqual((await self.write(writer))["status"], "not_taken")
                self.assertEqual(len(automat.sent), 1)  # never sent again
                self.assertIsNone(writer.blocked)

    async def test_doubtful_blocks(self) -> None:
        reasons = {"stale": "check_byte_wrong", "ram only": "value_wrong", "other byte": "other_bytes_changed",
                   "wrong value": "value_wrong", "stored, not shown": "value_wrong", "deaf": "not_read_back", "reverts": "value_wrong"}
        for fault, reason in reasons.items():
            with self.subTest(fault):
                automat, writer, states = self.writer(fault)
                result = await self.write(writer)
                self.assertEqual((result["status"], result["reason"]), ("doubtful", reason))
                self.assertEqual((result["restore"]["setting"], result["restore"]["value"]), ("PumpSpeedMin", 40))
                self.assertEqual((states[-1]["state"], self.kept()), ("blocked", "blocked"))
                again = await self.write(writer)
                self.assertEqual((again["status"], again["reason"]), ("refused", "boiler_writes_blocked"))
                self.assertEqual(len(automat.sent), 1)

    async def test_a_fault_after_the_telegram_blocks(self) -> None:
        """The stored settings are right (or as before), and the boiler is not well: never a success."""
        for fault, number in (("locks at once", 51), ("locks after a minute", 51), ("locks, without the bit", 51),
                              ("shows a fault for a while", 33), ("locks at the end", 51), ("locks, nothing stored", 51)):
            with self.subTest(fault):
                automat, writer, states = self.writer(fault)
                result = await self.write(writer)
                self.assertEqual((result["status"], result["reason"], result["fault"]), ("doubtful", "fault_after_write", number))
                self.assertNotIn("applied", result)
                self.assertEqual(result["restore"]["value"], 40)
                self.assertEqual((states[-1]["state"], states[-1]["write"]["fault"], self.kept()), ("blocked", number, "blocked"))
                self.assertEqual((await self.write(writer))["reason"], "boiler_writes_blocked")
                self.assertEqual(len(automat.sent), 1)

    async def test_no_status_after_the_telegram_blocks(self) -> None:
        automat, writer, _ = self.writer("falls silent")
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"], self.kept()), ("doubtful", "status_lost", "blocked"))
        self.assertNotIn("fault", result)

    async def test_a_status_that_cannot_be_read_blocks(self) -> None:
        for given in ("1015500a050100000200", "f1fe500a0401000000"):
            automat, writer, _ = self.writer()
            last = automat.last_status

            async def last_status(circuit: str, automat: Automat = automat, last: Any = last, given: str = given) -> tuple[str, str]:
                when, sent = await last(circuit)
                return when, given if automat.sent else sent
            automat.last_status = last_status  # type: ignore[method-assign]
            self.assertEqual((await self.write(writer))["reason"], "status_lost")

    async def test_the_fault_is_told_beside_wrong_settings(self) -> None:
        automat, writer, _ = self.writer("stale")
        automat.then = lambda: automat.later.append(
            (automat.now + 60, lambda: setattr(automat, "status", bytes.fromhex("0133800000"))))
        result = await self.write(writer)
        self.assertEqual((result["reason"], result["fault"]), ("check_byte_wrong", 51))

    async def test_what_is_no_fault(self) -> None:
        """The burner may start during the two minutes, and a phase above 9 was seen without a fault."""
        for fault in ("burns", "a phase above 9"):
            _, writer, _ = self.writer(fault)
            self.assertEqual((await self.write(writer))["status"], "ok", fault)

    async def test_no_unblock_while_a_fault_shows(self) -> None:
        automat, writer, _ = self.writer("locks at once")
        await self.write(writer)
        with self.assertRaisesRegex(Exception, "reports a fault"):
            await writer.unblock()
        self.assertEqual((writer.blocked is None, self.kept()), (False, "blocked"))
        automat.status = IDLE
        await writer.unblock()
        self.assertIsNone(writer.blocked)

    async def test_no_unblock_on_an_old_status(self) -> None:
        """The last status before the silence was a good one."""
        automat, writer, _ = self.writer("falls silent")
        await self.write(writer)
        automat.now += 3600
        with self.assertRaisesRegex(Exception, "no new status"):
            await writer.unblock()
        self.assertEqual(self.kept(), "blocked")
        automat.mute = ""
        await asyncio.gather(writer.unblock(), writer.unblock())
        self.assertEqual(self.kept(), "idle")

    async def test_a_gap_in_the_status_blocks(self) -> None:
        """A fault may have come and gone while no status could be read."""
        automat, writer, _ = self.writer()
        last = automat.last_status

        async def last_status(circuit: str) -> tuple[str, str]:
            if automat.sent and automat.now < sent_at[0] + 115:
                raise EbusdError("ebusd does not answer")
            return await last(circuit)
        sent_at = [0.0]
        automat.then = lambda: sent_at.__setitem__(0, automat.now)
        automat.last_status = last_status  # type: ignore[method-assign]
        self.assertEqual((await self.write(writer))["reason"], "status_lost")

    def bus(self, *statuses: tuple[float, str], read: float = 0.0, late: tuple[float, float] = (0.0, 0.0),
            fails: tuple[float, float] = (0.0, 0.0)) -> BoilerWrites:
        """A writer on a bus where statuses come at given seconds after the telegram. `read`: seconds each read of the settings
        takes; `late`: a look after the first number of seconds is answered so much later, once; `fails`: from, to."""
        automat, writer, _ = self.writer()
        last, reads, sent_at, slow = automat.last_status, automat.read_from_bus, [0.0], [late]

        async def last_status(circuit: str) -> tuple[str, str]:
            if not automat.sent:
                return await last(circuit)
            after = automat.now - sent_at[0]
            if slow[0][1] and after >= slow[0][0]:
                automat.now += slow[0][1]
                slow[0] = (0.0, 0.0)
            after = automat.now - sent_at[0]
            if fails[0] <= after < fails[1]:
                raise EbusdError("ebusd does not answer")
            come = [(when, what) for when, what in statuses if when <= after]
            return (f"after {int(come[-1][0])}", f"f1fe500a05{come[-1][1]}") if come else (first[0], "f1fe500a05" + IDLE.hex())

        async def read_from_bus(circuit: str, name: str) -> tuple[str, ...]:
            automat.now += read if automat.sent else 0.0
            return await reads(circuit, name)

        def given() -> None:
            sent_at[0], first[0] = automat.now, f"turn {int(automat.now // 30)}"
        first = [""]
        automat.then, automat.last_status, automat.read_from_bus = given, last_status, read_from_bus  # type: ignore[method-assign]
        return writer

    async def test_what_the_bridge_may_have_missed(self) -> None:
        """`ok` needs every status since the telegram to have been seen, on a slow bus too."""
        good, bad = "0100000000", "0133800000"
        every = [(float(t), good) for t in range(5, 500, 30)]
        after = [(t, s) for t, s in every if t > 120]
        fault = [(5.0, bad), *every[1:]]
        for name, statuses, options, expected in (
                ("every 30 s", every, {}, "ok"),
                ("one is missing", [x for x in every if x[0] != 65], {}, "ok"),
                ("reads of 3 s", every, {"read": 3.0}, "ok"),
                ("84 s apart", [(11.0, good), (95.0, good), *after], {}, "status_lost"),
                ("77 s apart", [(11.0, good), (88.0, good), *after], {}, "status_lost"),
                ("a look answered late", [(1.0, good), (82.0, good), (110.0, good), *after], {"late": (65.0, 19.0)}, "status_lost"),
                ("a fault while a look waits", [(10.0, bad), (40.0, good), (70.0, good), (100.0, good), *after],
                 {"late": (5.0, 36.0)}, "status_lost"),
                ("a fault during slow reads", fault, {"read": 8.0}, "fault_after_write"),
                ("a fault during the last reads", [(float(t), bad if t == 170 else good) for t in range(20, 500, 30)],
                 {"read": 8.0}, "fault_after_write"),
                ("a read longer than a status lasts", fault, {"read": 40.0}, "status_lost"),
                ("a fault within the same second", [(5.0, good), (5.5, bad), *every[1:]], {"read": 1.0}, "fault_after_write"),
                ("a fault while looks fail", fault, {"fails": (4.0, 36.0)}, "status_lost"),
                ("looks fail for a moment", every, {"fails": (4.0, 16.0)}, "ok"),
                ("silent after the last look", [*every[:4], (119.0, good)], {}, "status_lost"),
                ("the look at 120 s fails, then silence", [*every[:4], (119.0, good)], {"fails": (118.0, 121.0)}, "status_lost")):
            with self.subTest(name):
                result = await self.write(self.bus(*statuses, **options))
                self.assertEqual(result.get("reason", result["status"]), expected)

    async def test_no_unblock_on_a_fault_during_its_reads(self) -> None:
        automat, writer, _ = self.writer("stale")
        await self.write(writer)
        automat.seal()
        read = automat.read_from_bus

        async def read_from_bus(circuit: str, name: str) -> tuple[str, ...]:
            automat.status = bytes.fromhex("0133800000")
            return await read(circuit, name)
        automat.read_from_bus = read_from_bus  # type: ignore[method-assign]
        with self.assertRaisesRegex(Exception, "reports a fault"):
            await writer.unblock()
        self.assertEqual(self.kept(), "blocked")

    async def test_not_sent(self) -> None:
        automat, writer, _ = self.writer("not found")
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"]), ("error", "not_sent"))
        self.assertIsNone(writer.blocked)

    async def test_nothing_sent_without_the_broker(self) -> None:
        automat, writer, _ = self.writer()

        async def lost(_: dict[str, Any]) -> None:
            raise ConnectionError("broker gone")
        writer.publish_state = lost
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"], automat.sent), ("error", "not_sent", []))
        self.assertIsNone(writer.blocked)

    async def test_refused_before_sending(self) -> None:
        def broken(automat: Automat) -> None:
            automat.store[0x3C - FIRST] ^= 1

        def differs(automat: Automat) -> None:
            automat.working[0] = 45

        def changed(automat: Automat) -> None:
            automat.working[0] = automat.store[0x20 - FIRST] = 45
            automat.seal()

        def burning(automat: Automat) -> None:
            automat.status = BURNING

        def starts(automat: Automat) -> None:
            automat.next_status = [BURNING]

        def faulty(automat: Automat) -> None:
            automat.status = bytes.fromhex("0121800200")

        def mute(automat: Automat) -> None:
            automat.unread = 1

        def silent(automat: Automat) -> None:
            automat.fault = "no status"

        def gone(automat: Automat) -> None:
            automat.fault = "status gone"

        def gas1(automat: Automat) -> None:
            automat.status = bytes.fromhex("0100100000")

        def gas2(automat: Automat) -> None:
            automat.status = bytes.fromhex("0100200000")

        def other_slot(automat: Automat) -> None:
            automat.bytes["PumpSpeedMin"] = ("31085003012b", bytes((6, 0x35, 40, 0x29, 0x2B, 0x14, 0x14)))

        def frame(given: str) -> Any:
            def change(automat: Automat) -> None:
                last = automat.last_status

                async def last_status(circuit: str) -> tuple[str, str]:
                    return (await last(circuit))[0], given
                automat.last_status = last_status  # type: ignore[method-assign]
            change.__name__ = given
            return change

        def changes_over(automat: Automat) -> None:
            automat.water["AutomatChangeoverValve"] = "on"

        def wants_water(automat: Automat) -> None:
            automat.water["AutomatDemandBits"] = "on"

        def odd(automat: Automat) -> None:
            automat.water["AutomatDemandBits"] = "-"

        def slow(automat: Automat) -> None:
            automat.busy = 41

        def short(automat: Automat) -> None:
            automat.status = bytes(4)

        def phase(automat: Automat) -> None:
            automat.status = bytes.fromhex("0106000000")

        def flame(automat: Automat) -> None:
            automat.status = bytes.fromhex("0100080000")

        def load(automat: Automat) -> None:
            automat.status = bytes.fromhex("0100000020")

        def cut(automat: Automat) -> None:
            automat.bytes["InstallerParameters2"] = ("3108500003e3b227", bytes(13))

        def elsewhere(automat: Automat) -> None:
            automat.bytes["InstallerParameters2"] = ("3108500003e3b228", bytes((13, 0)) + bytes(12))
        for change, reason in ((gone, "boiler_status_unknown"), (gas1, "boiler_busy"), (gas2, "boiler_busy"),
                               (other_slot, "read_failed"),
                               (frame("1015500a050100000200"), "boiler_status_unknown"),  # the manager's
                               (frame("f1fe500b050100000200"), "boiler_status_unknown"),
                               (frame("f1fe500a060100000200"), "boiler_status_unknown"),
                               (changes_over, "boiler_dhw"), (wants_water, "boiler_dhw"), (odd, "boiler_status_unknown"),
                               (slow, "boiler_status_unknown"), (short, "boiler_status_unknown"), (phase, "boiler_busy"),
                               (flame, "boiler_busy"), (load, "boiler_busy"), (cut, "read_failed"), (elsewhere, "read_failed"),
                               (broken, "boiler_check_byte"), (differs, "boiler_store_differs"), (changed, "value_changed"),
                               (burning, "boiler_busy"), (starts, "boiler_busy"), (faulty, "boiler_fault"),
                               (mute, "boiler_status_unknown"), (silent, "boiler_status_unknown")):
            with self.subTest(change.__name__):
                automat, writer, _ = self.writer()
                change(automat)
                result = await self.write(writer)
                self.assertEqual((result["status"], result["reason"], automat.sent), ("refused", reason, []))
                self.assertIsNone(writer.blocked)
                self.assertIn(self.kept() if self.file.exists() else "idle", ("idle",))

    async def test_burner_that_starts_during_the_reads(self) -> None:
        """Seen idle first, then burning in the last look before the telegram."""
        automat, writer, _ = self.writer()
        memory = automat.last_bytes

        async def last_bytes(circuit: str, name: str) -> tuple[str, bytes]:
            automat.status = BURNING
            return await memory(circuit, name)
        automat.last_bytes = last_bytes  # type: ignore[method-assign]
        self.assertEqual(((await self.write(writer))["reason"], automat.sent), ("boiler_busy", []))

    async def test_hot_water_wanted_during_the_reads(self) -> None:
        automat, writer, _ = self.writer()
        memory = automat.last_bytes

        async def last_bytes(circuit: str, name: str) -> tuple[str, bytes]:
            automat.water["AutomatDemandBits"] = "on"
            return await memory(circuit, name)
        automat.last_bytes = last_bytes  # type: ignore[method-assign]
        self.assertEqual(((await self.write(writer))["reason"], automat.sent), ("boiler_dhw", []))

    async def test_while_the_connection_to_ebusd_is_taken(self) -> None:
        def off(automat: Automat, writer: BoilerWrites) -> None:
            writer.switched_off = True

        def all_off(automat: Automat, writer: BoilerWrites) -> None:
            writer.host.guard.writes_enabled = False

        def burns(automat: Automat, writer: BoilerWrites) -> None:
            automat.status = BURNING

        def blocked(automat: Automat, writer: BoilerWrites) -> None:
            writer.blocked = {"reason": "blocked_before"}
        for change, reason in ((off, "boiler_writes_disabled"), (all_off, "writes_disabled"), (burns, "boiler_busy"),
                               (blocked, "boiler_writes_blocked")):
            with self.subTest(change.__name__):
                automat, writer, _ = self.writer()
                automat.then = lambda change=change, automat=automat, writer=writer: change(automat, writer)
                self.assertEqual(((await self.write(writer))["reason"], automat.sent), (reason, []))
                self.assertEqual(len(writer.host.guard._writes), 0)

    async def test_age_of_the_status(self) -> None:
        """Up to 40 s, counted from the last moment it was not there."""
        for busy, sent in ((37.0, 1), (39.0, 0)):
            automat, writer, _ = self.writer()
            automat.busy = busy
            await self.write(writer)
            self.assertEqual(len(automat.sent), sent, busy)

    async def test_status_lost_while_waiting(self) -> None:
        automat, writer, _ = self.writer()
        last, asked = automat.last_status, []

        async def last_status(circuit: str) -> tuple[str, str]:
            asked.append(circuit)
            if len(asked) > 1:
                raise EbusdNotFound("element not found")
            return await last(circuit)
        automat.last_status = last_status  # type: ignore[method-assign]
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"], automat.sent), ("refused", "boiler_status_unknown", []))

    async def test_another_value_is_told(self) -> None:
        automat, writer, _ = self.writer()
        automat.working[0] = automat.store[0x20 - FIRST] = 45
        automat.seal()
        result = await self.write(writer)
        self.assertEqual((result["reason"], result["current"], writer.host.states["ga315"]["PumpSpeedMin"]), ("value_changed", 45, 45))

    async def test_on_the_disk_before_the_broker_and_the_bus(self) -> None:
        automat, writer, _ = self.writer()
        order: list[str] = []
        fsync = os.fsync

        async def publish(state: dict[str, Any]) -> None:
            order.append(f"broker {state['state']}")
        writer.publish_state = publish
        automat.then = lambda: order.append("bus")
        with mock.patch("weishaupt2mqtt.boiler_writes.os.fsync", lambda fd: (order.append("disk"), fsync(fd))[1]):
            await self.write(writer)
        self.assertEqual(order, ["disk", "disk", "broker writing", "bus", "disk", "disk", "broker idle"])

    async def test_turned_off_during_the_reads(self) -> None:
        for when in ("reads", "publishing"):
            automat, writer, _ = self.writer()
            memory = automat.last_bytes

            async def last_bytes(circuit: str, name: str) -> tuple[str, bytes]:
                writer.switched_off = True
                return await memory(circuit, name)

            async def publish(_: dict[str, Any]) -> None:
                writer.switched_off = True
            if when == "reads":
                automat.last_bytes = last_bytes  # type: ignore[method-assign]
            else:
                writer.publish_state = publish
            self.assertEqual(((await self.write(writer))["reason"], automat.sent), ("boiler_writes_disabled", []))

    async def test_an_error_of_the_bridge_after_the_telegram_blocks(self) -> None:
        automat, writer, _ = self.writer()

        async def broken(*_: Any) -> None:
            raise RuntimeError("bug")
        writer._snapshot_again = broken  # type: ignore[method-assign,assignment]
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"], len(automat.sent)), ("doubtful", "internal_error", 1))
        self.assertEqual(self.kept(), "blocked")

    async def test_bound_of_the_other_setting(self) -> None:
        automat, writer, _ = self.writer()
        for changes, reason in (({"value": 71}, "linked_bound"),
                                ({"setting": "PumpSpeedMax", "value": 39, "expected": 70}, "linked_bound")):
            result = await self.write(writer, **changes)
            self.assertEqual((result["status"], result["reason"], automat.sent), ("refused", reason, []))
        self.assertEqual((await self.write(writer, value=70))["status"], "ok")

    async def test_unchanged(self) -> None:
        automat, writer, _ = self.writer()
        self.assertEqual((await self.write(writer, value=40))["status"], "unchanged")
        self.assertEqual(automat.sent, [])

    async def test_six_in_an_hour(self) -> None:
        automat, writer, _ = self.writer()
        for n in range(6):
            self.assertEqual((await self.write(writer, value=41 - n % 2, expected=40 + n % 2))["status"], "ok")
        self.assertEqual((await self.write(writer))["reason"], "rate_limit")
        automat.now += 3600
        self.assertEqual((await self.write(writer))["status"], "ok")

    async def test_the_limit_of_all_writes_counts(self) -> None:
        automat, writer, _ = self.writer()
        self.assertEqual((await self.write(writer))["status"], "ok")
        self.assertEqual(len(writer.host.guard._writes), 1)
        writer.host.guard.max_per_hour = 1
        self.assertEqual(((await self.write(writer, value=40, expected=41))["reason"], len(automat.sent)), ("rate_limit", 1))


class Request(BoilerCase):
    async def test_switches(self) -> None:
        for options, reason in (({"writes": False}, "writes_disabled"), ({"installer": False}, "installer_writes_disabled"),
                                ({"enabled": False}, "boiler_writes_disabled"), ({"own": "ff"}, "source_not_own")):
            with self.subTest(reason):
                automat, writer, _ = self.writer(**options)
                self.assertEqual((await self.write(writer))["reason"], reason)
                self.assertEqual(automat.sent, [])

    async def test_beside_a_manager(self) -> None:
        found = SimpleNamespace(slave=lambda address: BusAddress(address, "slave") if address == "15" else None)
        for circuits, reason in ((["ga315"], "boiler_status_unknown"), (["ga315", "wrsol"], None)):
            automat, writer, _ = self.writer(info=found, circuits=circuits)
            self.assertEqual((await self.write(writer)).get("reason"), reason)

    async def test_one_at_a_time(self) -> None:
        automat, writer, _ = self.writer()
        first = asyncio.create_task(self.write(writer))
        await asyncio.sleep(0)
        self.assertEqual((await self.write(writer))["reason"], "boiler_write_running")
        self.assertEqual((await first)["status"], "ok")

    async def test_long_correlation_id(self) -> None:
        _, writer, _ = self.writer()
        self.assertEqual(len((await self.write(writer, correlation_id="x" * 20000))["correlation_id"]), 64)

    async def test_confirmation(self) -> None:
        _, writer, _ = self.writer()
        for given in ({k: v for k, v in MIN.items() if k != "confirm"}, {k: v for k, v in MIN.items() if k != "expected"},
                      {**MIN, "confirm": 1}):
            result = writer.request("ga315", given)
            assert isinstance(result, dict)
            self.assertEqual((result["status"], result["current"], result["min"], result["max"], result["below"]),
                             ("confirmation_required", 40, 20.0, 99.0, "PumpSpeedMax"))

    async def test_payload(self) -> None:
        _, writer, _ = self.writer()
        for changes, reason in (({"value": 19}, "out_of_range"), ({"value": 100}, "out_of_range"), ({"value": 40.5}, "invalid_step"),
                                ({"value": "41"}, "invalid_payload"), ({"value": True}, "invalid_payload"),
                                ({"value": float("nan")}, "out_of_range"), ({"other": 1}, "invalid_payload"),
                                ({"setting": "InstallerParameters"}, "read_only")):
            with self.subTest(changes):
                result = writer.request("ga315", {**MIN, **changes})
                assert isinstance(result, dict)
                self.assertEqual((result["status"], result["reason"]), ("refused", reason))
        result = writer.request("ga12", MIN)
        assert isinstance(result, dict)
        self.assertEqual(result["reason"], "read_only")


class Restart(BoilerCase):
    async def test_an_unfinished_write_blocks_the_next_run(self) -> None:
        automat, writer, states = self.writer()
        task = asyncio.create_task(self.write(writer))
        while not automat.sent:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        left = json.loads(json.dumps(states[-1]))
        self.assertEqual(self.kept(), "writing")
        self.assertEqual(left["state"], "writing")
        _, from_broker, _ = self.writer(file=self.file.with_name("lost.json"), kept=True)
        self.assertTrue(from_broker.take_retained(left))
        _, from_disk, _ = self.writer(kept=True)  # the broker lost its copy, or denies it without a word
        for later in (from_broker, from_disk):
            self.assertEqual((await self.write(later))["reason"], "boiler_writes_blocked")
            assert later.blocked is not None
            self.assertEqual((later.blocked["reason"], later.blocked["before"]), ("interrupted", 40))

    async def test_a_file_that_cannot_be_read_blocks(self) -> None:
        self.file.mkdir()
        _, writer, _ = self.writer(kept=True, file=self.file)
        self.assertIsNotNone(writer.blocked)

    async def test_a_block_of_the_broker_goes_to_the_file(self) -> None:
        _, writer, _ = self.writer()
        self.assertTrue(writer.take_retained({"state": "blocked", "write": {"before": 50}}))
        self.assertEqual(self.kept(), "blocked")
        self.assertFalse(writer.take_retained({"state": "blocked", "write": {"before": 60}}))
        assert writer.blocked is not None
        self.assertEqual(writer.blocked["before"], 50)

    async def test_the_state_came_through_and_its_answer_did_not(self) -> None:
        automat, writer, _ = self.writer()
        given: list[dict[str, Any]] = []

        async def lost(state: dict[str, Any]) -> None:
            given.append(json.loads(json.dumps(state)))
            raise ConnectionError("no answer")
        writer.publish_state = lost
        self.assertEqual(((await self.write(writer))["reason"], automat.sent), ("not_sent", []))
        self.assertEqual(given[0]["state"], "writing")
        self.assertFalse(writer.take_retained(given[0]))

    async def test_the_file(self) -> None:
        for text, blocks in (('{"state": "idle"}', False), ('{"state": "blocked"}', True), ("", True), ('{"sta', True)):
            self.file.write_text(text)
            _, writer, _ = self.writer(kept=True)
            self.assertEqual(writer.blocked is not None, blocks)
        _, off, _ = self.writer(enabled=False, kept=True)
        self.assertIsNone(off.blocked)
        automat, writer, _ = self.writer(file=self.file.parent / "missing" / "state.json")
        self.assertEqual(((await self.write(writer))["reason"], automat.sent), ("boiler_state_unreadable", []))
        automat, writer, _ = self.writer(file=self.file.parent)  # cannot be written
        writer.blocked = None
        self.assertEqual(((await self.write(writer))["reason"], automat.sent), ("not_sent", []))

    async def test_a_refusal_leaves_what_the_broker_holds(self) -> None:
        automat, writer, states = self.writer()
        automat.status = BURNING
        self.assertEqual((await self.write(writer))["reason"], "boiler_busy")
        self.assertEqual((states, writer.published), ([], False))
        self.assertTrue(writer.take_retained({"state": "blocked", "write": {}}))

    async def test_what_is_kept(self) -> None:
        for payload, blocks in (({"state": "idle"}, False), ({"state": "blocked", "write": {}}, True), (None, True), ({}, True)):
            _, writer, _ = self.writer()
            self.assertEqual(writer.take_retained(payload), blocks)

    async def test_own_state_given_again(self) -> None:
        _, writer, states = self.writer()
        await self.write(writer)
        self.assertFalse(writer.take_retained(states[0]))

    async def test_state_that_arrives_while_a_write_waits(self) -> None:
        automat, writer, states = self.writer()
        task = asyncio.create_task(self.write(writer))
        await asyncio.sleep(0)
        self.assertTrue(writer.take_retained({"state": "writing", "write": {"before": 50}}))
        self.assertEqual((await task)["reason"], "boiler_writes_blocked")
        assert writer.blocked is not None
        self.assertEqual((automat.sent, states, writer.blocked["before"]), ([], [], 50))

    async def test_broker_that_refuses_the_topic(self) -> None:
        _, writer, _ = self.writer()
        writer.state_readable = False
        self.assertEqual((await self.write(writer))["reason"], "boiler_state_unreadable")

    async def test_unblock_not_saved(self) -> None:
        automat, writer, _ = self.writer("stale")
        await self.write(writer)
        automat.seal()
        fsync, asked = os.fsync, []

        def fails(fd: int) -> None:
            asked.append(fd)
            if len(asked) == 2:  # the folder, once the file says idle
                raise OSError("io")
            fsync(fd)
        with mock.patch("weishaupt2mqtt.boiler_writes.os.fsync", fails), self.assertRaisesRegex(Exception, "cannot keep"):
            await writer.unblock()
        self.assertEqual((writer.blocked is not None, self.kept()), (True, "blocked"))

    async def test_no_connection_for_the_telegram(self) -> None:
        automat, writer, _ = self.writer()

        async def write_slot(*_: Any) -> str:
            raise EbusdConnectionError("cannot connect")
        automat.write_slot = write_slot  # type: ignore[method-assign,assignment]
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"], writer.blocked, self.kept()), ("error", "not_sent", None, "idle"))

    async def test_a_correlation_id_that_cannot_be_encoded(self) -> None:
        automat, writer, states = self.writer()
        result = await self.write(writer, correlation_id="a\ud800")
        self.assertEqual((result["status"], result["correlation_id"], self.kept()), ("ok", "a?", "idle"))
        json.dumps(states, ensure_ascii=False).encode()
        self.assertEqual(states[0]["write"]["correlation_id"], "a?")

    async def test_an_unblock_is_published_again(self) -> None:
        _, writer, _ = self.writer()
        self.assertFalse(writer.has_state)
        writer.blocked = {"reason": "interrupted"}  # by an earlier run
        await writer.unblock()
        self.assertTrue(writer.has_state)

    async def test_unblock_refused(self) -> None:
        _, writer, _ = self.writer()
        writer.blocked, specs, writer.specs = {}, writer.specs, {}
        with self.assertRaisesRegex(Exception, "no boiler setting"):
            await writer.unblock()
        writer.specs, writer.running = specs, {}
        with self.assertRaisesRegex(Exception, "is being written"):
            await writer.unblock()
        self.assertIsNotNone(writer.blocked)

    async def test_unblock(self) -> None:
        automat, writer, _ = self.writer("stale")
        await self.write(writer)
        with self.assertRaisesRegex(Exception, "check byte"):
            await writer.unblock()
        self.assertIsNotNone(writer.blocked)
        automat.working[0] = automat.store[0x20 - FIRST] = 40  # set at the panel
        automat.seal()
        automat.working[0] = 41  # the automat works with another value than it stores
        with self.assertRaisesRegex(Exception, "another value"):
            await writer.unblock()
        automat.working[0] = 40
        self.assertEqual(self.kept(), "blocked")
        await writer.unblock()
        self.assertIsNone(writer.blocked)
        self.assertEqual((self.kept(), writer.host.states["ga315"]["PumpSpeedMin"]), ("idle", 40))


class Definitions(BoilerCase):
    def test_check_byte(self) -> None:
        block = BLOCKS["ga315"]
        self.assertEqual(check_byte(STORED[:block.last + 1 - FIRST]), STORED[block.check - FIRST])
        self.assertEqual(master_of("08"), "03")

    async def test_the_release_opens_one_setting(self) -> None:
        model = Model.load(RELEASE)
        specs = boiler_specs(model, LINES)  # ebusd with a write line of P43 too: the metadata decides
        self.assertEqual((model.version, list(specs)), ("4.10.0", ["ga315/PumpSpeedMin"]))
        automat, writer, _ = self.writer()
        writer.host.model, writer.specs = model, specs
        self.assertEqual((await self.write(writer))["status"], "ok")
        self.assertEqual((await self.write(writer, setting="PumpSpeedMax", value=71, expected=70))["status"], "refused")
        self.assertEqual(automat.sent, ["035004022a29"])
        automat, writer, _ = self.writer()
        writer.host.model, writer.specs = model, specs
        self.assertEqual((await self.write(writer, value=71))["reason"], "linked_bound")  # above P43
        self.assertEqual(automat.sent, [])

    def test_the_descriptor_does_not_call_the_write_proven(self) -> None:
        """`closed_here` and `write` would say that the write of the other settings is the way, and that it is proven."""
        model = Model.load(METADATA)
        message = model.messages["ga315/PumpSpeedMin"]
        self.assertIsNotNone(message.write)
        self.assertEqual(descriptor.write_state(message, None), "unknown")
        self.assertIsNone(descriptor._write(model, message, None, "weishaupt"))

    def test_what_was_not_seen_on_a_real_boiler_is_logged_once(self) -> None:
        document = json.loads(METADATA.read_text(encoding="utf-8"))
        document["messages"]["ga315/PumpSpeedMin"]["write"] |= {"proof": "reported", "open": ["check-byte"]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "metadata.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            specs = boiler_specs(Model.load(path), LINES)
        self.assertEqual(set(specs), {"ga315/PumpSpeedMin", "ga315/PumpSpeedMax"})
        _, writer, _ = self.writer()
        writer.specs = {}
        with self.assertLogs("weishaupt2mqtt.boiler_writes", "WARNING") as log:
            writer.take_specs(specs)
            writer.take_specs({})  # a read of the definitions that failed
            writer.take_specs(specs)
        self.assertEqual(len(log.output), 1)
        self.assertIn("ga315/PumpSpeedMin", log.output[0])

    def test_only_the_expected_line(self) -> None:
        model = Model.load(METADATA)
        self.assertEqual(set(boiler_specs(model, LINES)), {"ga315/PumpSpeedMin", "ga315/PumpSpeedMax"})
        self.assertEqual(boiler_specs(model, {"ga315": []}), {})  # the level is not granted
        for changes in ({"zz": "08"}, {"pbsb": "5001"}, {"id": "2a00"}):
            self.assertEqual(boiler_specs(model, {"ga315": [line("PumpSpeedMin", "2a", **changes)]}), {})

    def test_what_the_metadata_must_say(self) -> None:
        for where, changes in (("write", {"maximum": 300}), ("write", {"minimum": None}), ("write", {"level": "install"}),
                               ("write", {"source": "ff"}), ("write", {"stored": {}}), ("write", {"stored": {"address": 0x3C}}),
                               ("write", {"stored": {"address": 0x20, "bits": 4}}),
                               ("write", {"stored": {"address": 0x20, "shift": 4}}), ("field", {"type": "UIN"}),
                               ("field", {"values": {"0": "off", "256": "on"}}), ("field", {"type": "SCH", "values": {"0": "off"}}),
                               ("field", {"type": "SCH", "divisor": 2})):
            with self.subTest(changes):
                model = Model.load(METADATA)
                message = model.messages["ga315/PumpSpeedMin"]
                for name, value in changes.items():
                    object.__setattr__(message.write if where == "write" else message.fields[-1], name, value)
                self.assertEqual(set(boiler_specs(model, LINES)), {"ga315/PumpSpeedMax"})

    def test_a_step_finer_than_the_register(self) -> None:
        spec = boiler_specs(Model.load(METADATA), LINES)["ga315/PumpSpeedMin"]
        object.__setattr__(spec, "step", 0.5)
        self.assertEqual(spec.raw(41), 41)
        with self.assertRaisesRegex(Exception, "step"):
            spec.raw(40.5)

    def test_not_among_the_other_settings(self) -> None:
        taken = take_definitions(Model.load(METADATA), LINES)
        self.assertEqual([key for part in taken[:4] for key in part if key.startswith("ga315/")], [])

    async def test_the_status_and_the_write_on_one_hold_of_the_connection(self) -> None:
        with self.assertRaises(EbusdLate):  # no ebusd
            await EbusdClient("127.0.0.1", 1).write_slot("ga315", "035004022a29", lambda *_: None)
        client, sent = EbusdClient("127.0.0.1", 1), []

        async def exchange(text: str, ready: Any = None) -> str:
            self.assertTrue(client._lock.locked())
            if ready is not None:
                ready()
            sent.append(text.split()[0])
            return "status" if text.startswith("find") else "done"

        def no(when: str, status: str) -> None:
            raise EbusdError(f"{when} {status}")
        client._exchange = exchange  # type: ignore[method-assign]
        client._status_of = lambda circuit, name, answer: ("then", answer)  # type: ignore[method-assign,assignment]
        self.assertEqual(await client.write_slot("ga315", "035004022a29", lambda *_: None), "done")
        with self.assertRaisesRegex(EbusdError, "then status"):
            await client.write_slot("ga315", "035004022a29", no)
        self.assertEqual(sent, ["find", "write", "find"])

    async def test_the_last_look_comes_after_the_connection(self) -> None:
        events: list[str] = []

        async def ebusd(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            events.append("connected")
            if text := (await reader.read(200)).decode().strip():
                events.append(text.split()[0])
                writer.write(b"done\n\n")
            writer.close()
        server = await asyncio.start_server(ebusd, "127.0.0.1", 0)
        async with server:
            client = EbusdClient("127.0.0.1", server.sockets[0].getsockname()[1])
            self.assertEqual(await client._exchange("write x", lambda: events.append("ready")), "done")
            self.assertLess(events.index("ready"), events.index("write"))
            events.clear()

            def no() -> None:
                raise WriteRefused("boiler_busy")
            with self.assertRaises(WriteRefused):
                await client._exchange("write x", no)
            await asyncio.sleep(0.05)
            self.assertNotIn("write", events)
        with self.assertRaises(EbusdConnectionError):  # no connection: not even looked at
            await EbusdClient("127.0.0.1", 1)._exchange("write x", lambda: self.fail("ready"))

    def test_commands(self) -> None:
        check_slot_write("write -c ga315 -h 035004022a29")
        for command in ("write -c ga315 -h 035001022a29", "write -c ga315 -h 035004022a2900", "write -s 10 -c ga315 -h 035004022a29",
                        "write -c ga315 PumpSpeedMin 41", "hex 035004022a29", "write -c ga315 -h 035004022a29\nread x"):
            with self.assertRaises(CommandRefused):
                check_slot_write(command)
        with self.assertRaises(CommandRefused):  # the way of the other settings does not carry it
            check_command("write -c ga315 -h 035004022a29")


class Bridge(BoilerCase):
    async def test_commands_and_topics(self) -> None:
        config = Config(metadata_path=METADATA, base_topic="w", writes_enabled=True, installer_writes_enabled=True,
                        boiler_writes_enabled=True, boiler_state_file=self.file)
        automat = Automat()
        engine = WeishauptEngine(config, client=automat)  # type: ignore[arg-type]
        engine.own_address = "31"
        writer = engine.boiler_writes
        writer._sleep, writer._clock = automat.sleep, lambda: automat.now
        writer.specs = boiler_specs(engine.model, LINES)
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        writer.publish_state, writer.publish_result = bridge.publish_boiler_state, bridge._boiler_result
        self.assertIn("w/+/boiler/set", bridge.subscriptions())
        self.assertEqual(bridge.subscriptions()[0], "w/bridge/boiler_write")  # before any command

        async def send(payload: dict[str, Any], topic: str = "w/ga315/boiler/set", **how: Any) -> None:
            await bridge.handle_message(topic, json.dumps(payload), **how)
        await send(MIN, retained=True)
        self.assertEqual(automat.sent, [])
        await send({**MIN, "correlation_id": "a"})
        await send({**MIN, "correlation_id": "b"})  # while the first is under way
        assert writer.task is not None
        await writer.task
        results = {(r["correlation_id"], r["status"]) for r in pub.all("w/ga315/result")}
        self.assertEqual(results, {("a", "in_progress"), ("b", "refused"), ("a", "ok")})
        self.assertEqual(json.loads(pub.retained["w/bridge/boiler_write"])["state"], "idle")
        self.assertEqual(len(automat.sent), 1)
        self.assertEqual(json.loads(pub.retained["w/ga315/state"])["PumpSpeedMin"], 41)
        # given again on a new connection
        again = FakePublisher()
        await MqttBridge(config, engine, again).publish_startup()
        self.assertEqual(json.loads(again.retained["w/bridge/boiler_write"])["last"]["after"], 41)
        # the ways of the other settings do not reach a boiler
        for topic, payload in (("w/ga315/set", {"PumpSpeedMin": 45}), ("w/ga315/installer/set", {"PumpSpeedMin": 45, "confirm": True})):
            await send(payload, topic)
            self.assertEqual(pub.last("w/ga315/result")["status"], "refused")
        # a running bridge turns them off, not on
        await send({"boiler_writes_enabled": False}, "w/bridge/config/set")
        self.assertEqual(pub.last("w/bridge/result")["changed"], {"boiler_writes_enabled": False})
        await send({"boiler_writes_enabled": True}, "w/bridge/config/set")
        self.assertEqual(pub.last("w/bridge/result")["reason"], "boiler_writes_disabled")
        await send({**MIN, "expected": 41, "value": 42})
        self.assertEqual(pub.last("w/ga315/result")["reason"], "boiler_writes_disabled")
        self.assertEqual(len(automat.sent), 1)

    async def test_reconnection_during_a_write_that_is_refused(self) -> None:
        """Nothing was announced: the new connection is told nothing, during it and after it."""
        config = Config(metadata_path=METADATA, base_topic="w", writes_enabled=True, installer_writes_enabled=True,
                        boiler_writes_enabled=True, boiler_state_file=self.file)
        automat = Automat()
        automat.status = BURNING
        engine = WeishauptEngine(config, client=automat)  # type: ignore[arg-type]
        engine.own_address = "31"
        writer = engine.boiler_writes
        writer.specs = boiler_specs(engine.model, LINES)
        go = asyncio.Event()

        async def sleep(seconds: float) -> None:
            await go.wait()
            await automat.sleep(seconds)
        writer._sleep, writer._clock = sleep, lambda: automat.now
        task = asyncio.create_task(self.write(writer))
        await asyncio.sleep(0)
        self.assertIsNotNone(writer.running)
        for _ in range(2):
            pub = FakePublisher()
            await MqttBridge(config, engine, pub).publish_startup()
            self.assertNotIn("w/bridge/boiler_write", pub.retained)
            go.set()
            self.assertEqual((await task)["reason"], "boiler_busy")

    async def test_unblock_command(self) -> None:
        config = Config(metadata_path=METADATA, base_topic="w", writes_enabled=True, installer_writes_enabled=True,
                        boiler_writes_enabled=True, boiler_state_file=self.file)
        self.file.write_text('{"state": "blocked"}')
        engine = WeishauptEngine(config, client=Automat())  # type: ignore[arg-type]
        engine.boiler_writes.specs = boiler_specs(engine.model, LINES)
        pub = FakePublisher()
        engine.boiler_writes._sleep, engine.boiler_writes._clock = engine.client.sleep, lambda: engine.client.now  # type: ignore
        bridge = MqttBridge(config, engine, pub)
        await bridge.handle_message("w/bridge/config/set", '{"boiler_unblock": true}')
        self.assertEqual(json.loads(self.file.read_text())["state"], "blocked")  # the other commands do not wait for it
        await asyncio.gather(*bridge._unblocks)
        self.assertEqual(json.loads(pub.retained["w/bridge/boiler_write"])["state"], "idle")
        self.assertEqual(json.loads(pub.retained["w/ga315/state"])["PumpSpeedMin"], 40)

    async def test_the_broker_refuses_the_state_topic(self) -> None:
        for code, readable in ((1, True), (0x80, False)):
            ready = asyncio.Event()

            class Client:
                def __init__(self, **_: object) -> None:
                    self.messages = self._none()

                async def _none(self) -> Any:
                    ready.set()
                    await asyncio.Event().wait()
                    yield

                async def __aenter__(self) -> Any:
                    return self

                async def __aexit__(self, *_: object) -> None:
                    return None

                async def subscribe(self, topic: str, **_: object) -> list[int]:
                    return [code if topic == "w/bridge/boiler_write" else 1]  # noqa: B023

                async def publish(self, *_: object, **__: object) -> None:
                    return None
            config = Config(metadata_path=METADATA, base_topic="w", boiler_writes_enabled=True, boiler_state_file=self.file)
            engine = WeishauptEngine(config, client=Automat())  # type: ignore[arg-type]
            engine.start = mock.AsyncMock()  # type: ignore[method-assign]
            with (mock.patch("aiomqtt.Client", Client), mock.patch("weishaupt2mqtt.bridge.WeishauptEngine", return_value=engine)):
                task = asyncio.create_task(run_forever(config))
                await asyncio.wait_for(ready.wait(), 5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            self.assertEqual(engine.boiler_writes.state_readable, readable)

    async def test_state_of_an_earlier_run(self) -> None:
        config = Config(metadata_path=METADATA, base_topic="w", boiler_writes_enabled=True, boiler_state_file=self.file)
        engine = WeishauptEngine(config, client=Automat())  # type: ignore[arg-type]
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        topic = f"w/{boiler_writes.STATE_TOPIC}"
        await bridge.handle_message(topic, json.dumps({"state": "writing"}))  # its own message coming back
        self.assertIsNone(engine.boiler_writes.blocked)
        await bridge.handle_message(topic, json.dumps({"state": "writing", "write": {"setting": "X"}}), retained=True)
        self.assertIsNotNone(engine.boiler_writes.blocked)
        self.assertEqual(json.loads(pub.retained[topic])["state"], "blocked")


if __name__ == "__main__":
    unittest.main()
