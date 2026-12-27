"""Settings whose write line is not simply the read line of a list or a number: a list that may be written only in part
(`write.values` of the metadata after 4.8.0), and a time of day.

The metadata is that of the definitions 4.8.0 with the write conditions the next ones give (`WRITES`); the write lines are
those ebusd lists for them (`find -f -w`). Nothing goes to a bus."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import jsonschema
from test_bridge import FakeEbusdClient, FakePublisher
from test_definitions_4_8 import RAW_48
from test_descriptor import SCHEMA_FILE, level_problems
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import Definition, EbusdConnectionError, EbusdError, parse_definitions
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.guard import MIN_INTERVAL
from weishaupt2mqtt.model import Model
from weishaupt2mqtt.writes import write_specs

MODES = {"1": "Standby", "3": "HeatingOperation", "4": "SetbackOperation", "5": "HolidaySummer", "11": "HeatingProgram1",
         "12": "HeatingProgram2", "13": "HeatingProgram3"}
BASIC = {"source": "ff", "runtime_checksum": True, "risk": "regulation", "proof": "change-observed", "open": []}
WRITES: dict[str, dict[str, Any]] = {
    "ka/DHWLoadingPriority": {**BASIC, "level": "install", "values": {"0": "Priority", "2": "Parallel"}},
    "fs1/OperatingMode": {**BASIC, "values": MODES},
    "em2/OperatingMode": {**BASIC, "values": MODES},
    "ka/LegionellaStartTime": {**BASIC, "level": "install"},
    "fs1/LegionellaStartTime": {**BASIC, "level": "install"},
}
MODE_LIST = ";".join(f"{raw}={name}" for raw, name in MODES.items())
LINES = {
    "ka/DHWLoadingPriority": "w,ka,DHWLoadingPriority,[WCRC] priority,,15,5023,d82300,value,m,SIN,0=Priority;2=Parallel,,",
    "fs1/OperatingMode": f"w,fs1,OperatingMode,[WCRC] operating mode,,35,5023,091201,value,m,SIN,{MODE_LIST},,",
    "ka/LegionellaStartTime": "w,ka,LegionellaStartTime,[WCRC] start,,15,5023,d5f4fd,value,m,TTQ,,,,ign,m,IGN:1,,,",
    "fs1/LegionellaStartTime": "w,fs1,LegionellaStartTime,[WCRC] start,,35,5023,d5f4fd,value,m,TTQ,,,,ign,m,IGN:1,,,",
    "em2/OperatingMode": f"w,em2,OperatingMode,[WCRC] operating mode,,51,5023,091201,value,m,SIN,{MODE_LIST},,",
}
TIMES = ("ka/LegionellaStartTime", "fs1/LegionellaStartTime")
CIRCUITS = ("ka", "fs1", "em2")


def metadata(change: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """The metadata of three circuits, with the write conditions of `WRITES`; `change` alters the messages."""
    messages = {key: dict(m) for key, m in RAW_48["messages"].items() if m["circuit"] in CIRCUITS}
    for key, write in WRITES.items():
        messages[key]["write"] = dict(write)
    if change is not None:
        change(messages)
    return {**RAW_48, "messages": messages, "groups": [g for g in RAW_48["groups"] if g["circuit"] in CIRCUITS]}


def loaded(lines: dict[str, str] | None = None) -> dict[str, list[Definition]]:
    out: dict[str, list[Definition]] = {circuit: [] for circuit in CIRCUITS}
    for definition in parse_definitions("\n".join((lines or LINES).values())):
        out[definition.circuit].append(definition)
    return out


class Bus(FakeEbusdClient):
    """Registers that ebusd reads through the lists of the metadata, or as a time (`-:-` for the byte 00). `answers`: what a read answers instead."""

    def __init__(self, raw: dict[str, Any], lines: dict[str, str] | None = None) -> None:
        super().__init__()
        self.defs = loaded(lines)
        self.metadata = raw
        self.registers = {"ka/DHWLoadingPriority": 0, "fs1/OperatingMode": 4, "em2/OperatingMode": 12,
                          "ka/LegionellaStartTime": 34, "fs1/LegionellaStartTime": 88}
        self.answers: dict[str, str | EbusdError] = {}
        self.kept = True  # the device takes what is written
        self.bus_reads: list[str] = []

    def text(self, key: str) -> str:
        fld, register = self.metadata["messages"][key]["fields"][0], self.registers[key]
        if fld["type"] == "TTQ":
            quarter = register & 0xFF
            return f"{quarter // 4:02d}:{quarter % 4 * 15:02d}" if quarter else "-:-"
        if not fld.get("values"):
            return f"{register / fld['divisor']:.1f}"
        return fld["values"].get(str(register), str(register))

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        key = f"{circuit}/{name}"
        if key not in self.registers and key not in self.answers:
            return await super().read(circuit, name, max_age)
        if max_age == 0:
            self.bus_reads.append(key)
        answer = self.answers[key] if key in self.answers else self.text(key)
        if isinstance(answer, EbusdError):
            raise answer
        return (answer,)

    async def write_register(self, circuit: str, telegram: str, source: str | None) -> str:
        self.writes.append((circuit, telegram, source))
        name = next(d.name for d in self.defs[circuit] if d.id[2:] == telegram[10:14])
        if self.kept:
            self.registers[f"{circuit}/{name}"] = int.from_bytes(bytes.fromhex(telegram[14:18]), "little")
        return "00"


class Shapes(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def start(self, *, lines: dict[str, str] | None = None,
                    change: Callable[[dict[str, Any]], None] | None = None, **more: Any) -> None:
        raw = metadata(change)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "metadata.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        config = Config(**{"metadata_path": path, "writes_enabled": True, "installer_writes_enabled": True, **more})
        self.bus, self.pub, self.now = Bus(raw, lines), FakePublisher(), 1000.0
        self.engine = WeishauptEngine(config, client=self.bus)  # type: ignore[arg-type]
        self.engine.guard._clock = lambda: self.now
        await self.engine.start()
        self.bridge = MqttBridge(config, self.engine, self.pub)
        await self.bridge.publish_startup()

    async def send(self, key: str, value: Any, **more: Any) -> dict[str, Any]:
        """Publish a write on the topic of the setting, confirmed at the installer level; its result."""
        circuit, name = key.split("/")
        installer = WRITES.get(key, {}).get("level") == "install"
        body = {name: value, **({"confirm": True} if installer else {}), **more}
        await self.bridge.handle_message(f"weishaupt/{circuit}/{'installer/' if installer else ''}set", json.dumps(body))
        return self.pub.last(f"weishaupt/{circuit}/result")

    async def refused(self, key: str, value: Any, reason: str) -> dict[str, Any]:
        """A request refused before anything is read or written."""
        self.bus.bus_reads.clear()
        result = await self.send(key, value)
        self.assertEqual((result["status"], result.get("reason")), ("refused", reason), (key, value))
        self.assertEqual((self.bus.bus_reads, self.bus.writes, self.engine.guard.used_last_hour), ([], [], 0), (key, value))
        return result

    def level(self, key: str) -> str:
        return self.engine.filtered_metadata()["messages"][key]["mqtt_level"]


class PartOfAList(Shapes):
    async def test_an_entry_that_is_only_read_is_refused_with_what_can_be_written(self) -> None:
        await self.start()
        for key, name, raw, first in (("ka/DHWLoadingPriority", "Sliding", 1, "Priority, Parallel"),
                                      ("fs1/OperatingMode", "BoilerStandby", 20, "Standby, HeatingOperation"),
                                      ("em2/OperatingMode", "BoilerStandby", 20, "Standby, HeatingOperation")):
            for value in (name, name.lower(), raw, float(raw)):
                result = await self.refused(key, value, "not_writable")
                self.assertIn(f"{key} is not writable: the value {name} is only read, one of {first}", result["detail"])

    async def test_what_is_no_entry_is_refused_as_before(self) -> None:
        await self.start()
        await self.refused("fs1/OperatingMode", "Nothing", "invalid_payload")
        for value in (2, 20.5, True):
            await self.refused("fs1/OperatingMode", value, "out_of_range")

    async def test_it_is_shown_and_can_be_changed_to_an_entry_that_is_written(self) -> None:
        await self.start()
        for key, held, wanted, telegram in (
                # as sent on the bus by the write test that proved them
                ("fs1/OperatingMode", 20, "Standby", "355023057012010100"),
                ("em2/OperatingMode", 20, "SetbackOperation", "515023050012010400"),
                ("ka/DHWLoadingPriority", 1, "Parallel", "15502305fc23000200")):
            circuit, name = key.split("/")
            self.bus.registers[key] = held
            shown = self.bus.text(key)
            await self.engine.poll_messages(("on_demand",))
            self.assertEqual(self.engine.states[circuit][name], shown)
            result = await self.send(key, wanted)
            self.assertEqual((result["status"], result["before"], result["after"]), ("ok", shown, wanted), result)
            self.assertEqual(self.bus.writes[-1], (circuit, telegram, "ff"))
            self.assertEqual(self.engine.states[circuit][name], wanted)

    async def test_the_device_may_come_back_to_it(self) -> None:
        await self.start()
        self.bus.registers["fs1/OperatingMode"], self.bus.kept = 20, False
        result = await self.send("fs1/OperatingMode", "Standby")
        self.assertEqual((result["status"], result["before"], result["after"]),
                         ("not_taken", "BoilerStandby", "BoilerStandby"))

    async def test_a_raw_value_of_no_list_is_not_written_over(self) -> None:
        await self.start()
        self.bus.registers["fs1/OperatingMode"] = 7
        self.assertEqual((await self.send("fs1/OperatingMode", "Standby"))["reason"], "read_failed")
        self.assertEqual(self.bus.writes, [])

    async def test_the_confirmation_lists_what_can_be_written(self) -> None:
        await self.start()
        self.bus.registers["ka/DHWLoadingPriority"] = 1
        await self.engine.poll_messages(("on_demand",))
        result = await self.send("ka/DHWLoadingPriority", "Parallel", confirm=False)
        self.assertEqual((result["status"], result["current"], result["values"]),
                         ("confirmation_required", "Sliding", ["Priority", "Parallel"]))
        self.assertEqual(self.bus.writes, [])

    async def test_the_levels_are_published(self) -> None:
        await self.start()
        self.assertEqual({key: self.level(key) for key in ("ka/DHWLoadingPriority", "fs1/OperatingMode", "em2/OperatingMode")},
                         {"ka/DHWLoadingPriority": "installer", "fs1/OperatingMode": "user", "em2/OperatingMode": "user"})
        entry = self.pub.metadata("weishaupt")["messages"]["fs1/OperatingMode"]
        self.assertEqual(entry["write"]["values"], MODES)
        self.assertEqual(entry["fields"][0]["values"]["20"], "BoilerStandby")

    async def test_the_line_ebusd_loaded_must_be_the_write_list(self) -> None:
        """Longer, shorter or renamed, it leaves the setting read only."""
        key = "ka/DHWLoadingPriority"
        for values in ("0=Priority;1=Sliding;2=Parallel", "0=Priority", "0=Priority;2=Sliding", ""):
            lines = {**LINES, key: LINES[key].replace("0=Priority;2=Parallel", values)}
            specs, refused, _ = write_specs(Model.from_dict(metadata()), loaded(lines))
            self.assertNotIn(key, specs)
            self.assertIn((key, "ebusd loaded another write definition"), [(r.key, r.reason) for r in refused])

    def test_a_shorter_line_the_metadata_does_not_announce_is_refused(self) -> None:
        def change(messages: dict[str, Any]) -> None:
            for key in WRITES:
                messages[key]["write"].pop("values", None)

        specs, _, _ = write_specs(Model.from_dict(metadata(change)), loaded())
        for key in ("ka/DHWLoadingPriority", "fs1/OperatingMode", "em2/OperatingMode"):
            self.assertNotIn(key, specs)

    def test_a_write_list_that_is_no_part_of_the_read_list_is_refused(self) -> None:
        key = "ka/DHWLoadingPriority"
        for values in ({}, {"0": "Priority", "3": "Other"}, {"0": "Sliding"}):
            def change(messages: dict[str, Any], values: dict[str, str] = values) -> None:
                messages[key]["write"]["values"] = values

            text = ";".join(f"{raw}={name}" for raw, name in values.items())
            lines = {**LINES, key: LINES[key].replace("0=Priority;2=Parallel", text)}
            specs, refused, _ = write_specs(Model.from_dict(metadata(change)), loaded(lines))
            self.assertNotIn(key, specs)
            self.assertIn((key, "its write list is not a part of its value list"), [(r.key, r.reason) for r in refused])

    async def test_the_guards_hold(self) -> None:
        await self.start(max_writes_per_hour=2)
        key = "fs1/OperatingMode"
        self.assertEqual((await self.send(key, "Standby"))["status"], "ok")
        self.assertEqual((await self.send(key, "HeatingOperation"))["reason"], "register_interval")
        self.now += MIN_INTERVAL
        self.assertEqual((await self.send(key, "HeatingOperation"))["status"], "ok")
        self.now += MIN_INTERVAL
        self.assertEqual((await self.send(key, "Standby"))["reason"], "rate_limit")
        self.assertEqual(len(self.bus.writes), 2)


class TimeOfDay(Shapes):
    async def test_a_time_is_written_in_quarters_of_an_hour_and_read_back(self) -> None:
        await self.start()
        for key, before, wanted, after, telegram in (
                # the first of each as sent on the bus by the write test that proved them
                ("ka/LegionellaStartTime", "08:30", "08:45", "08:45", "15502305f8f4fd2300"),
                ("fs1/LegionellaStartTime", "22:00", "21:45", "21:45", "3550230520f4fd5700"),
                ("fs1/LegionellaStartTime", "21:45", "22:15", "22:15", None),
                ("fs1/LegionellaStartTime", "22:15", "00:00", "00:00", None),
                ("fs1/LegionellaStartTime", "00:00", "23:45", "23:45", None),
                ("fs1/LegionellaStartTime", "23:45", "7:00", "07:00", None)):
            circuit, name = key.split("/")
            result = await self.send(key, wanted)
            self.assertEqual((result["status"], result["before"], result["after"], result["requested"]),
                             ("ok", before, after, wanted), result)
            hours, minutes = after.split(":")
            sent = self.bus.writes[-1]
            self.assertEqual((sent[0], sent[1][:8], sent[1][10:], sent[2]),
                             (circuit, f"{'15' if circuit == 'ka' else '35'}502305",
                              f"f4fd{int(hours) * 4 + int(minutes) // 15:02x}00", "ff"))
            if telegram is not None:
                self.assertEqual(sent[1], telegram)
            self.assertEqual(self.engine.states[circuit][name], after)
            self.now += MIN_INTERVAL

    async def test_what_is_no_quarter_of_an_hour_of_the_day_is_refused(self) -> None:
        await self.start()
        for key in TIMES:
            for value in (88, 22.25, 0, None, True, "", "-", "-:-", "88", "22:15:00", " 22:15", "22:15\n", "22h15", "22:60",
                          "2215", "22:5", ["22:15"], {"h": 22}):
                result = await self.refused(key, value, "invalid_payload")
                self.assertIn('expected a time "HH:MM"', result["detail"])
            for value in ("22:10", "00:01", "23:59"):
                result = await self.refused(key, value, "invalid_step")
                self.assertEqual(result["detail"], f"{value} is not on a step of 15 minutes from 00:00")
            for value in ("24:00", "24:15", "99:00"):
                result = await self.refused(key, value, "out_of_range")
                self.assertEqual(result["detail"], f"{value} is outside [00:00, 23:45]")

    async def test_not_a_number_is_out_of_range_as_on_every_setting(self) -> None:
        await self.start()
        result = await self.refused("ka/LegionellaStartTime", float("nan"), "out_of_range")
        self.assertEqual(result["requested"], "NaN")

    async def test_the_time_the_device_holds_is_unchanged(self) -> None:
        await self.start()
        result = await self.send("fs1/LegionellaStartTime", "22:00")
        self.assertEqual((result["status"], result["after"], self.bus.writes), ("unchanged", "22:00", []))
        self.bus.registers["fs1/LegionellaStartTime"] = 0
        result = await self.send("fs1/LegionellaStartTime", "00:00")
        self.assertEqual((result["status"], result["after"], self.bus.writes), ("unchanged", "00:00", []))

    async def test_24_00_held_by_the_device_can_be_changed(self) -> None:
        await self.start()
        self.bus.registers["fs1/LegionellaStartTime"] = 96
        result = await self.send("fs1/LegionellaStartTime", "22:15")
        self.assertEqual((result["status"], result["before"], result["after"]), ("ok", "24:00", "22:15"))

    async def test_without_a_time_read_before_nothing_is_written(self) -> None:
        await self.start()
        for answer in ("-", "", "24:15", "22:10", EbusdError("ERR: read timeout")):
            self.bus.answers["fs1/LegionellaStartTime"] = answer
            result = await self.send("fs1/LegionellaStartTime", "22:15")
            self.assertEqual((result["status"], result["reason"]), ("refused", "read_failed"), answer)
        self.assertEqual((self.bus.writes, self.engine.guard.used_last_hour), ([], 0))

    async def test_a_time_the_device_does_not_keep_is_not_taken(self) -> None:
        await self.start()
        self.bus.kept = False
        result = await self.send("fs1/LegionellaStartTime", "22:15")
        self.assertEqual((result["status"], result["before"], result["after"]), ("not_taken", "22:00", "22:00"))
        self.assertEqual(self.engine.guard.used_last_hour, 1)

    async def test_it_is_an_installer_write_that_wants_a_confirmation(self) -> None:
        await self.start()
        for key in TIMES:
            self.assertEqual(self.level(key), "installer")
            circuit, name = key.split("/")
            await self.engine.poll_messages(("on_demand",))
            result = await self.send(key, "22:15", confirm=False)
            self.assertEqual((result["status"], result["current"], result["min"], result["max"]),
                             ("confirmation_required", self.bus.text(key), "00:00", "23:45"))
            await self.bridge.handle_message(f"weishaupt/{circuit}/set", json.dumps({name: "22:15"}))
            self.assertEqual(self.pub.last(f"weishaupt/{circuit}/result")["reason"], "installer_topic_required")
        await self.start(installer_writes_enabled=False)
        await self.refused("ka/LegionellaStartTime", "22:15", "installer_writes_disabled")
        self.assertEqual(self.bus.writes, [])

    async def test_a_write_whose_answer_is_lost_is_an_error_that_counts(self) -> None:
        await self.start()
        with mock.patch.object(self.bus, "write_register", side_effect=EbusdConnectionError("no answer from ebusd: cut")):
            result = await self.send("fs1/LegionellaStartTime", "22:15")
        self.assertEqual((result["status"], result["reason"], result["requested"]), ("error", "unavailable", "22:15"))
        self.assertEqual(self.engine.guard.used_last_hour, 1)  # the device may have taken it

    async def test_the_guards_hold(self) -> None:
        await self.start(max_writes_per_hour=2)
        key = "ka/LegionellaStartTime"
        self.assertEqual((await self.send(key, "22:15"))["status"], "ok")
        self.assertEqual((await self.send(key, "22:30"))["reason"], "register_interval")
        self.now += MIN_INTERVAL
        self.assertEqual((await self.send(key, "22:30"))["status"], "ok")
        self.now += MIN_INTERVAL
        self.assertEqual((await self.send(key, "22:45"))["reason"], "rate_limit")
        self.assertEqual(len(self.bus.writes), 2)

    async def test_the_checksum_is_probed_with_a_time_only(self) -> None:
        only = {key: line for key, line in LINES.items() if key == "ka/LegionellaStartTime"}
        await self.start(lines=only)
        self.assertEqual(list(self.engine.specs), ["ka/LegionellaStartTime"])
        self.assertEqual(self.engine.checksum_capability, "present")

    def test_any_other_write_line_leaves_it_read_only(self) -> None:
        key = "ka/LegionellaStartTime"
        for shape in ("TTQ,,,", "TTQ,,,,ign,m,IGN:2,,,", "TTQ,,,,ign,m,IGN:1,,,,more,m,UCH,,,", "UCH,,,,ign,m,IGN:1,,,",
                      "TTQ,,,,high,m,UCH,,,", "TTQ,4,,,ign,m,IGN:1,,,", "UIN,,,"):
            lines = {**LINES, key: LINES[key].replace("TTQ,,,,ign,m,IGN:1,,,", shape)}
            specs, refused, _ = write_specs(Model.from_dict(metadata()), loaded(lines))
            self.assertNotIn(key, specs, shape)
            self.assertIn((key, "ebusd loaded another write definition"), [(r.key, r.reason) for r in refused])
            self.assertIn("fs1/LegionellaStartTime", specs)

    def test_limits_a_time_has_not_leave_it_read_only(self) -> None:
        key = "ka/LegionellaStartTime"
        for name, value in (("min", 6), ("max", 20), ("step", 2), ("below", "Other"), ("above", "Other"),
                            ("values", {"0": "midnight"})):
            def change(messages: dict[str, Any], name: str = name, value: Any = value) -> None:
                messages[key]["write"][name] = value

            specs, _, _ = write_specs(Model.from_dict(metadata(change)), loaded())
            self.assertNotIn(key, specs, name)


NORMAL, SETBACK = "em2/NormalSupplyTemp", "em2/SetbackSupplyTemp"


class BoundsOfSettingsOnlyRead(Shapes):
    """An ebusd not granted the level `install` lists no write line of SupplyMaxTemp and SupplyMinTemp of em2: they bound
    the two flow temperature setpoints all the same."""

    async def start(self, **more: Any) -> None:
        lines = {key: f"w,em2,{key[4:]},[WCRC] flow setpoint,,51,5023,{register},value,m,SIN,10,°C,"
                 for key, register in ((NORMAL, "392901"), (SETBACK, "dd2a01"))}
        further = more.pop("change", None)

        def change(messages: dict[str, Any]) -> None:
            limits = {**BASIC, "min": 8, "max": 85, "step": 0.5}
            messages[NORMAL]["write"] = {**limits, "above": "SetbackSupplyTemp", "below": "SupplyMaxTemp"}
            messages[SETBACK]["write"] = {**limits, "above": "SupplyMinTemp", "below": "NormalSupplyTemp"}
            if further is not None:
                further(messages)

        await super().start(lines=lines, change=change, **more)
        self.bus.registers.update({NORMAL: 500, SETBACK: 300})
        self.bus.answers.update({"em2/SupplyMaxTemp": "60.0", "em2/SupplyMinTemp": "20.0"})

    async def test_they_hold_the_write(self) -> None:
        await self.start()
        self.assertEqual(set(self.engine.specs), {NORMAL, SETBACK})
        for key, value, limits in ((NORMAL, 85, "[30.0, 60.0]"), (NORMAL, 29.5, "[30.0, 60.0]"),
                                   (SETBACK, 8, "[20.0, 50.0]"), (SETBACK, 50.5, "[20.0, 50.0]")):
            result = await self.send(key, value)
            self.assertEqual((result["status"], result["reason"]), ("refused", "linked_bound"), (key, value))
            self.assertIn(limits, result["detail"])
        self.assertEqual((self.bus.writes, self.engine.guard.used_last_hour), ([], 0))
        self.assertEqual((await self.send(NORMAL, 60))["status"], "ok")
        self.assertEqual((await self.send(SETBACK, 20))["status"], "ok")
        self.assertEqual(len(self.bus.writes), 2)

    async def test_without_their_value_nothing_is_written(self) -> None:
        await self.start()
        for answer in ("-", "", "nan", EbusdError("ERR: read timeout"), EbusdConnectionError("no answer from ebusd: cut")):
            self.bus.answers["em2/SupplyMaxTemp"] = answer
            result = await self.send(NORMAL, 55)
            self.assertEqual((result["status"], result["reason"]), ("refused", "linked_unknown"), answer)
            self.assertIn("em2/SupplyMaxTemp", result["detail"])
        self.assertEqual((self.bus.writes, self.engine.guard.used_last_hour), ([], 0))

    async def test_one_the_metadata_does_not_have_is_not_known(self) -> None:
        def change(messages: dict[str, Any]) -> None:
            messages[NORMAL]["write"]["below"] = "NotThere"

        await self.start(change=change)
        self.assertEqual((await self.send(NORMAL, 55))["reason"], "linked_unknown")
        self.assertEqual(self.bus.writes, [])

    async def test_the_descriptor_names_them(self) -> None:
        await self.start()
        parameters = self.pub.last("weishaupt/bridge/descriptor")["parameters"]
        self.assertEqual(parameters[NORMAL]["write"]["linked_bounds"],
                         {"above": SETBACK, "below": "em2/SupplyMaxTemp"})
        self.assertNotEqual(parameters["em2/SupplyMaxTemp"]["write_state"], "open")


class Descriptor(Shapes):
    async def parameters(self, **start: Any) -> dict[str, Any]:
        await self.start(**start)
        document = self.pub.last("weishaupt/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA_FILE.read_text(encoding="utf-8")))
        problems = level_problems(document)
        self.assertEqual([p for level in (1, 2) for p in problems[level] if "LegionellaStartTime" in p], [])
        return document["parameters"]

    async def test_a_part_of_a_list_is_given_beside_every_label(self) -> None:
        parameters = await self.parameters()
        for key, values in (("ka/DHWLoadingPriority", ["Priority", "Parallel"]), ("fs1/OperatingMode", list(MODES.values())),
                            ("em2/OperatingMode", list(MODES.values()))):
            self.assertEqual((parameters[key]["write_state"], parameters[key]["write"]["values"]), ("open", values))
            self.assertEqual(list(parameters[key]["fields"][0]["value_labels"]),
                             list(RAW_48["messages"][key]["fields"][0]["values"].values()))
            self.assertNotIn("format", parameters[key]["write"])

    async def test_a_time_has_a_format_and_no_numeric_bounds(self) -> None:
        parameters = await self.parameters()
        for key in TIMES:
            self.assertEqual((parameters[key]["write_state"], parameters[key]["write"]["format"]), ("open", "time_of_day"))
            self.assertNotIn("values", parameters[key]["write"])
            self.assertEqual(parameters[key]["fields"], [{"name": "value", "type": "TTQ"}])

    async def test_no_other_write_carries_them(self) -> None:
        def change(messages: dict[str, Any]) -> None:
            messages["ka/DHWLoadingPriority"]["write"].pop("values")

        parameters = await self.parameters(change=change)
        carrying = {key for key, p in parameters.items() if {"values", "format"} & set(p.get("write", {}))}
        self.assertEqual(carrying, set(WRITES) - {"ka/DHWLoadingPriority"})
        self.assertEqual(parameters["ka/DHWLoadingPriority"]["write_state"], "closed_here")
