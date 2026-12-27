"""Settings whose write line is not simply the read line of a list or a number: a list that may be written only in part
(`write.values` of the metadata after 4.8.0).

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

from test_bridge import FakeEbusdClient, FakePublisher
from test_definitions_4_8 import RAW_48
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import Definition, EbusdError, parse_definitions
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
}
MODE_LIST = ";".join(f"{raw}={name}" for raw, name in MODES.items())
LINES = {
    "ka/DHWLoadingPriority": "w,ka,DHWLoadingPriority,[WCRC] priority,,15,5023,d82300,value,m,SIN,0=Priority;2=Parallel,,",
    "fs1/OperatingMode": f"w,fs1,OperatingMode,[WCRC] operating mode,,35,5023,091201,value,m,SIN,{MODE_LIST},,",
    "em2/OperatingMode": f"w,em2,OperatingMode,[WCRC] operating mode,,51,5023,091201,value,m,SIN,{MODE_LIST},,",
}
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
    """Registers that ebusd reads through the lists of the metadata. `answers`: what a read answers instead."""

    def __init__(self, raw: dict[str, Any], lines: dict[str, str] | None = None) -> None:
        super().__init__()
        self.defs = loaded(lines)
        self.metadata = raw
        self.registers = {"ka/DHWLoadingPriority": 0, "fs1/OperatingMode": 4, "em2/OperatingMode": 12}
        self.answers: dict[str, str | EbusdError] = {}
        self.kept = True  # the device takes what is written
        self.bus_reads: list[str] = []

    def text(self, key: str) -> str:
        fld, register = self.metadata["messages"][key]["fields"][0], self.registers[key]
        return fld["values"].get(str(register), str(register))

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        key = f"{circuit}/{name}"
        if key not in self.registers:
            return await super().read(circuit, name, max_age)
        if max_age == 0:
            self.bus_reads.append(key)
        answer = self.answers.get(key, self.text(key))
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
        installer = WRITES[key].get("level") == "install"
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
