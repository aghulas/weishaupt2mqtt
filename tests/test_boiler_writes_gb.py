"""The guarded write of a setting of a WTC-GB 11.04 in its EEPROM (`boiler_writes`), on a simulated automat. The telegram,
the answers to the reads and the block are those of a real one (records `bc-p32-memory-write-2027-01-01` and
`bc-parameter-block-check-byte` of the definitions); what the faults do is assumed."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from weishaupt2mqtt.boiler_writes import BLOCKS, BoilerWrites, boiler_specs, check_byte, master_of
from weishaupt2mqtt.ebusd import (
    MEMORY_SETTINGS, CommandRefused, Definition, EbusdClient, EbusdError, EbusdLate, FieldDefinition, check_memory_write,
)
from weishaupt2mqtt.guard import WriteGuard
from weishaupt2mqtt.model import Model

METADATA = Path(__file__).resolve().parent / "data" / "metadata-wtc-gb-trial.json"
FIRST, P32, CHECK = 0x1B, 0x1D, 0x51
STORED = bytes.fromhex("500844000c0a023c00285c25" "19e078780121171764323264" "62251428" "19013c1e500a1717"
                       "64640309080d21a14122a719" "c20215450c4bc8")
IDLE, BURNING, CHARGING = "01000700000000000000", "01060f30320000000000", "01000780000000000000"
REQUESTS = {"InstallerParameters1": ("dfb21b", 0x1B, 12), "InstallerParameters2": ("e3b227", 0x27, 12),
            "InstallerParameters3": ("f7b233", 0x33, 12), "InstallerParameters4": ("fbb23f", 0x3F, 12),
            "InstallerParameters5": ("ab624b02440237", 0x4B, 7)}
P32_TO_5 = "13500107" "8f021d4502513f"  # taken by a real boiler
WRITE = {"setting": "SupplySwitchDiff", "value": 5, "expected": 4, "confirm": True}

# The other settings: byte, value in STORED, another value, and the byte it gives (records `bc-installer-parameters`,
# `bc-packed-parameters` and `bc-packed-parameters-simulator-2026-12-24` of the definitions). No real boiler took them yet.
OTHERS: dict[str, tuple[int, Any, Any, int]] = {
    "SupplyMaxTemp": (0x1B, 80, 79, 0x4F), "SupplyMinTemp": (0x1C, 8, 9, 0x09), "SpecialLevelTemp": (0x22, 60, 59, 0x3B),
    "OutsideTempCorrection": (0x23, 0, -3, 0xFD), "ServiceInterval": (0x24, 4000, 4100, 0x29), "PumpLoadMin": (0x31, 50, 49, 0x31),
    "PumpLoadMax": (0x32, 100, 99, 0x63), "PumpControlInterval": (0x33, "4", "6", 0x63), "FlowReturnDiffTemp": (0x35, 20, 19, 0x13),
    "PumpContinuous": (0x38, "off", "on", 0x81), "PumpRunOnHeating": (0x38, 1, 2, 0x02), "DHWSwitchDiff": (0x3B, "-5", "-4", 0x40),
    "DHWBoostTemp": (0x3C, 10, 11, 0x0B), "PumpLoadDHW": (0x40, 100, 99, 0x63), "PumpRunOnDHW": (0x41, 3, 4, 0x04),
    "PumpControlMode": (0x4B, "PlateHeatExchanger", "LowLossHeader", 0x82),
    "PumpControlDiff": (0x4B, 2, 3, 0xC3), "BurnerBlockingTime": (0x1E, 0, 5, 0x05),
    "FunctionMFA2": (0x48, "FeedPump", "ContinuousVoltage", 0x82), "FunctionVA1": (0x49, "HeatingPumpByRoomUnit", "FeedPump", 0xA2),
    "FunctionH1": (0x47, "HeatingReducedNormal", "StandbyFrostProtection", 0x42),
    "FunctionH2": (0x47, "DHWRelease", "SpecialLevel", 0x51), "FunctionMFA1": (0x48, "FeedPump", "FaultSignal", 0x21),
    "FrostProtectionTemp": (0x42, "5", "-5", 0x1F), "LoadMin": (0x2D, 23, 24, 0x18), "LoadMaxHeating": (0x2F, 100, 99, 0x63),
    "LoadMaxDHW": (0x3F, 100, 99, 0x63), "LoadHeatingDelay": (0x2E, 23, 24, 0x18), "PumpLoadPrePurge": (0x30, 50, 51, 0x33)}
SHARED = {"PumpContinuous": "PumpRunOnHeating", "PumpControlDiff": "PumpControlMode", "FunctionH2": "FunctionH1", "FunctionMFA1": "FunctionMFA2"}
IMPOSED = {"FunctionH1", "FunctionH2", "FunctionMFA1"}  # with a flue gas damper, which the boiler of STORED has
NO_DAMPER = 0x41


def other_lines(circuit: str = "bc2") -> dict[str, list[Definition]]:
    """The write lines ebusd loads for them, without a flue gas damper. Of two settings in one byte one has a line."""
    return {circuit: [Definition("w", circuit, name, "", (), zz=master_of({"bc1": "08", "bc2": "18"}[circuit]), pbsb="5001", id=f"0002{at:02x}")
                      for name, (at, *_) in OTHERS.items() if name not in SHARED]}


def lines(circuit: str = "bc2", **changes: Any) -> dict[str, list[Definition]]:
    fields = tuple(FieldDefinition(n, "m", t, "", "") for n, t in
                   (("storedbyte", "UCH"), ("checkaddress", "HEX:2"), ("checkbyte", "UCH")))
    spec = {"zz": "13" if circuit == "bc2" else "03", "pbsb": "5001", "id": "00021d", **changes}
    return {circuit: [Definition("w", circuit, "SupplySwitchDiff", "", fields, **spec)]}


class Automat:
    """The part of the ebusd client the sequence uses, over a model of the boiler. `fault` names what goes wrong."""

    def __init__(self, fault: str = "") -> None:
        self.fault, self.now, self.sent = fault, 1000.0, []
        self.store = bytearray(STORED)
        self.status = IDLE
        self.later: list[tuple[float, Any]] = []
        self.reads = 0
        self.invalid = 0  # answers to come that hold no data
        self.unread = False
        self.mute = ""
        self.at_read: dict[int, Any] = {}  # what happens at the read of this number

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        for due, action in [x for x in self.later if x[0] <= self.now]:
            action()
        self.later = [x for x in self.later if x[0] > self.now]
        await asyncio.sleep(0)

    def set(self, address: int, value: int, seal: bool = True) -> None:
        self.store[address - FIRST] = value
        if seal:
            self.store[CHECK - FIRST] = check_byte(bytes(self.store[:CHECK - FIRST]))

    async def read_from_bus(self, circuit: str, name: str) -> tuple[str, ...]:
        if self.unread:
            raise EbusdError("read timeout")
        return ("0",)

    async def last_bytes(self, circuit: str, name: str) -> tuple[str, bytes]:
        self.reads += 1
        if action := self.at_read.pop(self.reads, None):
            action()
        request, first, size = REQUESTS[name]
        extra = b"\x01\x02" if name == "InstallerParameters5" else b""
        head = 0
        if self.invalid:
            self.invalid -= 1
            head = size + len(extra)
        address = {"bc1": "08", "bc2": "18"}[circuit]
        data = bytes((head,)) + bytes(self.store[first - FIRST:first - FIRST + size]) + extra
        return f"31{address}5000{len(request) // 2:02x}{request}", bytes((len(data),)) + data

    async def last_status(self, circuit: str, name: str = "Status") -> tuple[str, str]:
        assert (circuit, name) in (("ka", "Boiler2Status"), ("ka", "Boiler1Status"))
        source = {"Boiler1Status": "03", "Boiler2Status": "13"}[name]
        when = self.mute or f"turn {int(self.now // 15)}"
        return when, f"{source}10500a{len(self.status) // 2:02x}{self.status}"

    async def write_memory(self, circuit: str, telegram: str, status: tuple[str, str], ready: Any) -> str:
        check_memory_write(f"write -s ff -c {circuit} -h {telegram}")
        ready(*await self.last_status(*status))
        self.sent.append(telegram)
        groups = bytes.fromhex(telegram)[5:]
        fault = self.fault
        if fault == "not sent":
            raise EbusdLate("not sent")
        if fault in ("nak", "silent"):
            raise EbusdError("write failed")
        if fault == "falls silent":
            self.mute = (await self.last_status(*status))[0]
        if fault == "locks":
            self.later.append((self.now + 30, lambda: setattr(self, "status", "01338000000000000000")))
        if fault != "ignored":  # acknowledged, refused by 50 02, which nobody here hears
            for area, address, value in (groups[:3], groups[3:]):
                assert area == 2
                if not (fault == "value alone" and address == CHECK or fault == "check alone" and address != CHECK):
                    self.set(address, value, seal=False)
        if fault == "other byte":
            self.store[0x30 - FIRST] ^= 1
        if fault == "reverts":
            self.later.append((self.now + 60, lambda: self.set(P32, 0x44)))
        if fault == "deaf":
            self.unread = True
        if fault == "lost ack":
            raise EbusdError("write failed: ACK error")
        return "done"


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "boiler_write.json"

    def writer(self, fault: str = "", circuit: str = "bc2", **options: Any) -> tuple[Automat, BoilerWrites]:
        self.file.unlink(missing_ok=True)
        automat, model = Automat(fault), Model.load(METADATA)
        guard = WriteGuard(writes_enabled=options.get("writes", True), installer_writes_enabled=True)
        host = SimpleNamespace(client=automat, model=model, guard=guard, states={circuit: {}}, own_address="31", info=None,
                               present_circuits=options.get("circuits", ["ka", "bc1", "bc2"]))
        writer = BoilerWrites(host, options.get("enabled", True), self.file, automat.sleep, lambda: automat.now)  # type: ignore[arg-type]
        writer.specs = boiler_specs(model, lines(circuit))

        async def publish(state: dict[str, Any]) -> None:
            pass
        writer.publish_state = publish
        return automat, writer

    async def refused(self, automat: Automat, writer: BoilerWrites, reason: str, circuit: str = "bc2", **changes: Any) -> dict[str, Any]:
        result = await writer.write(circuit, {**WRITE, **changes})
        self.assertEqual((result["status"], result.get("reason")), ("refused", reason))
        self.assertEqual(automat.sent, [])
        self.assertIsNone(writer.blocked)
        return result


class Sequence(Case):
    def test_the_block_of_a_real_boiler(self) -> None:
        self.assertEqual(len(STORED), 55)
        self.assertEqual(check_byte(STORED[:-1]), STORED[-1])

    async def test_written_with_the_bytes_a_real_boiler_took(self) -> None:
        for fault in ("", "lost ack"):
            automat, writer = self.writer(fault)
            result = await writer.write("bc2", WRITE)
            self.assertEqual((result["status"], result["before"], result["after"]), ("ok", 4, 5), result)
            self.assertEqual(automat.sent, [P32_TO_5])
            self.assertEqual(automat.store, STORED[:2] + b"\x45" + STORED[3:-1] + b"\x3f")  # the other half of 0x1d kept
            self.assertIsNone(writer.blocked)

    async def test_and_back(self) -> None:
        automat, writer = self.writer()
        automat.set(P32, 0x45)
        self.assertEqual((await writer.write("bc2", {**WRITE, "value": 4, "expected": 5}))["status"], "ok")
        self.assertEqual(automat.sent, ["13500107" "70021d440251c8"])
        self.assertEqual(automat.store, STORED)

    async def test_the_first_boiler(self) -> None:
        automat, writer = self.writer(circuit="bc1")
        self.assertEqual((await writer.write("bc1", WRITE))["status"], "ok")
        self.assertEqual(automat.sent, ["03" + P32_TO_5[2:]])

    async def test_not_taken(self) -> None:
        for fault in ("nak", "silent", "ignored"):
            automat, writer = self.writer(fault)
            self.assertEqual((await writer.write("bc2", WRITE))["status"], "not_taken", fault)
            self.assertEqual(len(automat.sent), 1)
            self.assertIsNone(writer.blocked)

    async def test_doubtful_blocks_and_is_never_repaired(self) -> None:
        for fault, reason in {"value alone": "check_byte_wrong", "check alone": "check_byte_wrong", "other byte": None,
                              "reverts": "value_wrong", "deaf": "not_read_back", "locks": "fault_after_write",
                              "falls silent": "status_lost"}.items():
            with self.subTest(fault):
                automat, writer = self.writer(fault)
                result = await writer.write("bc2", WRITE)
                self.assertEqual(result["status"], "doubtful", result)
                if reason:
                    self.assertEqual(result["reason"], reason)
                self.assertEqual((result["restore"]["setting"], result["restore"]["value"]), ("SupplySwitchDiff", 4))
                self.assertEqual((await writer.write("bc2", WRITE))["reason"], "boiler_writes_blocked")
                self.assertEqual(len(automat.sent), 1)
                self.assertEqual(json.loads(self.file.read_text())["state"], "blocked")


class OtherSettings(Case):
    def other(self, circuit: str = "bc2") -> tuple[Automat, BoilerWrites]:
        automat, writer = self.writer(circuit=circuit)
        writer.specs = boiler_specs(writer.host.model, other_lines(circuit))
        self.assertEqual(set(writer.specs), {f"{circuit}/{name}" for name in OTHERS})
        automat.set(0x4E, NO_DAMPER)
        return automat, writer

    async def test_each_one_written_and_put_back(self) -> None:
        for circuit, head in (("bc2", "13"), ("bc1", "03")):
            for name, (at, old, new, byte) in OTHERS.items():
                with self.subTest(name, circuit=circuit):
                    automat, writer = self.other(circuit)
                    start = bytearray(automat.store)
                    ask = {"setting": name, "value": new, "expected": old, "confirm": True}
                    result = await writer.write(circuit, ask)
                    self.assertEqual((result["status"], result["before"], result["after"]), ("ok", old, new), result)
                    self.assertEqual([x for x in range(54) if automat.store[x] != start[x]], [at - FIRST])
                    self.assertEqual(automat.store[at - FIRST], byte)
                    self.assertEqual(automat.store[-1], check_byte(bytes(automat.store[:-1])))
                    self.assertRegex(automat.sent[0], f"^{head}500107..02{at:02x}{byte:02x}0251..$")
                    result = await writer.write(circuit, {**ask, "value": old, "expected": new})
                    self.assertEqual((result["status"], automat.store, len(automat.sent)), ("ok", start, 2), result)
                    self.assertIsNone(writer.blocked)

    async def test_two_settings_of_one_byte(self) -> None:
        automat, writer = self.other()
        automat.set(0x38, 0x81)  # the pump runs all the time, 1 min
        result = await writer.write("bc2", {"setting": "PumpRunOnHeating", "value": 60, "expected": 1, "confirm": True})
        self.assertEqual((result["status"], automat.store[0x38 - FIRST]), ("ok", 0x80 | 60))

    async def test_the_ends_of_each_range(self) -> None:
        """The last value that is taken and the first that is not, with the other settings as on a real boiler."""
        for name, good, bad in (
                ("SupplyMaxTemp", (60, 81), (59, 82)), ("SupplyMinTemp", (76,), (7, 77)), ("SpecialLevelTemp", (8, 80), (7, 81)),
                ("OutsideTempCorrection", (-4, 4), (-5, 5)), ("ServiceInterval", (1000, 5000), (900, 5100, 4050, 0)),
                ("PumpLoadMin", (20,), (19, 51)), ("PumpLoadMax", (50,), (49, 101)), ("PumpControlInterval", ("2", "62"), ("0", "5", "64", 6)),
                ("FlowReturnDiffTemp", (10, 22), (9, 23)), ("PumpContinuous", ("on",), ("1", 1, True)), ("PumpRunOnHeating", (60,), (0, 61)),
                ("DHWSwitchDiff", ("-3", "-10"), ("-2", "-11", "5", -4)), ("DHWBoostTemp", (30,), (9, 31)), ("PumpLoadDHW", (20,), (19, 101)),
                ("PumpRunOnDHW", (1, 10), (0, 11)), ("PumpControlMode", ("BurnerRating", "FlowReturnDifference"), ("4", 3)),
                ("PumpControlDiff", (1, 7), (0, 8)), ("BurnerBlockingTime", (1, 15), (-1, 16)),
                ("FunctionMFA2", ("OperationSignal", "HeatingPumpByRoomUnit"), ("CirculationPump", "9")),
                ("FunctionVA1", ("OperationSignal", "CirculationPumpByRoomUnit"), ("ContinuousVoltage", 7)),
                ("FunctionH1", ("HeatingRelease",), ("NotUsed", "3")), ("FunctionH2", ("BurnerLock",), ("7", "5")),
                ("FunctionMFA1", ("OperationSignal", "ContinuousVoltage"), ("9",)),
                ("FrostProtectionTemp", ("-10", "0", "10"), ("-11", "11", 5)), ("LoadMin", (24, 100), (21, 22, 101)),
                ("LoadMaxHeating", (23,), (22, 101)), ("LoadMaxDHW", (23,), (22, 101)),
                ("LoadHeatingDelay", (24, 100), (21, 22, 101)), ("PumpLoadPrePurge", (51, 100), (19, 49, 101))):
            for value in good + bad:
                with self.subTest(name, value=value):
                    automat, writer = self.other()
                    result = await writer.write("bc2", {"setting": name, "value": value, "expected": OTHERS[name][1], "confirm": True})
                    self.assertEqual(result["status"], "ok" if value in good else "refused", result)
                    self.assertEqual(len(automat.sent), int(value in good))

    async def test_taking_the_block_away_reads_each_boiler_once(self) -> None:
        automat, writer = self.other()
        writer.blocked, automat.reads = {"reason": "interrupted"}, 0
        await writer.unblock()
        self.assertEqual((writer.blocked, automat.reads), (None, 5))

    async def test_a_flue_gas_damper_imposes_three_settings(self) -> None:
        """Refused when the damper was set after ebusd offered them; not offered at all when it does not."""
        for name in sorted(IMPOSED):
            automat, writer = self.other()
            automat.set(0x4E, NO_DAMPER | 4)
            _, old, new, _ = OTHERS[name]
            await self.refused(automat, writer, "boiler_damper", setting=name, value=new, expected=old)
        automat, writer = self.other()
        automat.set(0x4E, NO_DAMPER | 4)
        result = await writer.write("bc2", {"setting": "FunctionMFA2", "value": "HeatingPump", "expected": "FeedPump", "confirm": True})
        self.assertEqual((result["status"], automat.store[0x48 - FIRST]), ("ok", 0x32))
        loaded = {"bc2": [d for d in other_lines()["bc2"] if d.name != "FunctionH1"]}
        self.assertEqual({f"bc2/{n}" for n in OTHERS} - set(boiler_specs(Model.load(METADATA), loaded)), {f"bc2/{n}" for n in IMPOSED})

    async def test_the_lowest_rating_is_that_of_the_model(self) -> None:
        """P36 from A14 on, which has the same lowest value, and from 26 % on whatever A14 is: 26 is that of the smallest."""
        for held, start, value, limit in ((23, 30, 22, 23), (23, 30, 23, None), (22, 30, 22, None), (60, 30, 25, 26), (60, 30, 26, None),
                                          (26, 30, 25, 26), (0, 30, 22, None), (0, 30, 21, 22)):
            with self.subTest(a14=held, value=value):
                automat, writer = self.other()
                automat.set(0x2E, held)
                automat.set(0x2D, start)
                ask = {"setting": "LoadMin", "value": value, "expected": start, "confirm": True}
                result = await writer.write("bc2", ask)
                self.assertEqual(result["status"], "refused" if limit else "ok", result)
                if limit:
                    self.assertIn(str(limit), result["detail"])
                    self.assertEqual(automat.sent, [])

    async def test_neither_of_the_two_lowers_the_other(self) -> None:
        """P36 and A14 both raised, 26 is the lowest left; one still at 23, the other may go back there and no lower."""
        for name, mine, other in (("LoadMin", 0x2D, 0x2E), ("LoadHeatingDelay", 0x2E, 0x2D)):
            for held, value, limit in ((23, 23, None), (23, 22, 23), (40, 25, 26), (40, 26, None)):
                with self.subTest(name, other=held, value=value):
                    automat, writer = self.other()
                    automat.set(mine, 30)
                    automat.set(other, held)
                    result = await writer.write("bc2", {"setting": name, "value": value, "expected": 30, "confirm": True})
                    self.assertEqual(result["status"], "refused" if limit else "ok", result)
                    self.assertEqual(len(automat.sent), 0 if limit else 1)
                    if limit:
                        self.assertIn(str(limit), result["detail"])

    async def test_the_three_ratings_bound_each_other(self) -> None:
        for name, value, held in (("LoadMin", 81, {0x2F: 80}), ("LoadMin", 81, {0x3F: 80}), ("LoadMaxHeating", 39, {0x2D: 40}),
                                  ("LoadMaxHeating", 39, {0x2E: 40}), ("LoadMaxDHW", 39, {0x2D: 40}), ("LoadHeatingDelay", 81, {0x2F: 80}),
                                  ("PumpLoadPrePurge", 59, {0x31: 60}), ("PumpLoadPrePurge", 81, {0x32: 80})):
            with self.subTest(name, held=held):
                automat, writer = self.other()
                for at, byte in held.items():
                    automat.set(at, byte)
                await self.refused(automat, writer, "linked_bound", setting=name, value=value, expected=OTHERS[name][1])

    def test_the_shared_line_is_needed(self) -> None:
        model = Model.load(METADATA)
        loaded = {"bc2": [d for d in other_lines()["bc2"] if d.name != "PumpRunOnHeating"]}
        self.assertEqual({f"bc2/{n}" for n in OTHERS} - set(boiler_specs(model, loaded)), {"bc2/PumpContinuous", "bc2/PumpRunOnHeating"})


class Refusals(Case):
    async def test_the_state_of_the_boiler(self) -> None:
        for status, reason in ((BURNING, "boiler_busy"), (CHARGING, "boiler_dhw"), ("01338000000000000000", "boiler_fault")):
            automat, writer = self.writer()
            automat.status = status
            await self.refused(automat, writer, reason)

    async def test_the_burner_starts_while_the_block_is_read(self) -> None:
        automat, writer = self.writer()
        automat.at_read[7] = lambda: setattr(automat, "status", BURNING)
        await self.refused(automat, writer, "boiler_busy")

    async def test_a_setting_moves_between_the_two_reads(self) -> None:
        """Somebody at the panel: the check byte computed from the first read would not hold any more."""
        automat, writer = self.writer()
        automat.at_read[6] = lambda: automat.set(0x1C, 0x0A)
        await self.refused(automat, writer, "boiler_settings_moved")

    async def test_a_block_that_does_not_add_up(self) -> None:
        automat, writer = self.writer()
        automat.set(0x30, 0x11, seal=False)
        await self.refused(automat, writer, "boiler_check_byte")

    async def test_the_expected_value(self) -> None:
        automat, writer = self.writer()
        await self.refused(automat, writer, "value_changed", expected=3)

    async def test_answers_without_data(self) -> None:
        automat, writer = self.writer()
        automat.at_read[11] = lambda: setattr(automat, "invalid", 1)  # after the telegram: read again
        self.assertEqual((await writer.write("bc2", WRITE))["status"], "ok")
        automat, writer = self.writer()
        automat.invalid = 1  # before it: nothing is sent
        await self.refused(automat, writer, "read_failed")

    async def test_the_range_and_the_other_flow_settings(self) -> None:
        for value in (0, 8, 4.5):
            automat, writer = self.writer()
            result = await writer.write("bc2", {**WRITE, "value": value})
            self.assertEqual((result["status"], automat.sent), ("refused", []))
        automat, writer = self.writer()
        automat.set(0x1C, 0x4C)  # P30 76, P31 80: 4 K at most
        result = await self.refused(automat, writer, "linked_bound")
        self.assertIn("4", json.dumps(result))
        automat, writer = self.writer()  # P31 80: 5 K at most, for 85 °C
        await self.refused(automat, writer, "linked_bound", value=6)

    async def test_without_a_system_manager(self) -> None:
        automat, writer = self.writer(circuits=["bc1", "bc2"])
        await self.refused(automat, writer, "boiler_status_unknown")

    async def test_closed(self) -> None:
        for options in ({"enabled": False}, {"writes": False}):
            automat, writer = self.writer(**options)
            self.assertEqual((await writer.write("bc2", WRITE))["status"], "refused")
            self.assertEqual(automat.sent, [])


class Definitions(unittest.TestCase):
    def test_only_the_expected_line(self) -> None:
        model = Model.load(METADATA)
        self.assertEqual(set(boiler_specs(model, lines() | lines("bc1"))), {"bc1/SupplySwitchDiff", "bc2/SupplySwitchDiff"})
        for changes in ({"zz": "18"}, {"zz": "03"}, {"pbsb": "5004"}, {"id": "00021c"}, {"id": "00011d"}, {"id": "1d"}):
            self.assertEqual(boiler_specs(model, lines(**changes)), {}, changes)

    def test_what_the_metadata_may_not_open(self) -> None:
        for stored in ({"address": 0x1D}, {"address": 0x1D, "shift": 4, "bits": 4}, {"address": 0x51}, {"address": 0x29}, {"address": 0x42}, {"address": 0x2E}):
            model = Model.load(METADATA)
            object.__setattr__(model.messages["bc2/SupplySwitchDiff"].write, "stored", stored)
            self.assertEqual(boiler_specs(model, lines(id=f"0002{stored['address']:02x}")), {}, stored)

    def test_the_bytes_that_may_be_written(self) -> None:
        block = BLOCKS["bc2"]
        self.assertTrue(all(block.first <= a <= block.last for a in MEMORY_SETTINGS))

    def test_the_client_sends_nothing_else(self) -> None:
        good = f"write -s ff -c bc2 -h {P32_TO_5}"
        check_memory_write(good)
        for bad in (good.replace("8f", "8e"), good.replace("-s ff ", ""), good.replace("bc2", "fs1"), good + "00",
                    good.replace("021d", "011d"), good.replace("0251", "0252"), "write -s ff -c bc2 -h 135001047002" "1d44",
                    good.replace("8f021d45", "00023045")):
            with self.assertRaises(CommandRefused, msg=bad):
                check_memory_write(bad)


class Client(unittest.IsolatedAsyncioTestCase):
    async def test_the_status_of_this_boiler_is_asked_for(self) -> None:
        client, sent = EbusdClient("127.0.0.1", 1), []

        async def exchange(text: str, ready: Any = None) -> str:
            sent.append(text)
            return "status" if text.startswith("find") else "done"
        client._exchange = exchange  # type: ignore[method-assign]
        client._status_of = lambda circuit, name, answer: ("then", answer)  # type: ignore[method-assign,assignment]
        await client.write_memory("bc2", P32_TO_5, ("ka", "Boiler2Status"), lambda *_: None)
        self.assertEqual(sent, ["find -e -p -d -h -vvv -c ka Boiler2Status", f"write -s ff -c bc2 -h {P32_TO_5}"])


if __name__ == "__main__":
    unittest.main()
