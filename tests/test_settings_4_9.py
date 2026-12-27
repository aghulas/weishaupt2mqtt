"""The 97 settings the definitions 4.9.0 make writable, 85 of a first batch and 12 of a second, each taken as the metadata
gives it: no name of a setting is known to the bridge.

The metadata and the write lines are those of the release (`test_definitions_4_9`); `SETTINGS` is what is expected of them.
Nothing goes to a bus."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import jsonschema

from test_bridge import FakePublisher
from test_definitions_4_9 import ADDED, LINES, RAW_49, SHARED, loaded
from test_descriptor import SCHEMA_FILE
from test_write_shapes import Bus, Shapes
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import BusAddress, EbusdError, EbusdInfo, EbusdInvalidArgument
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Message, Model
from weishaupt2mqtt.writes import write_note

ADDRESSES = {"ka": "15", "em1": "50", "em2": "51", "em3": "52", "fs1": "35", "fs2": "75", "fs3": "f5"}
MODES = "values=1,3,4,5,11,12,13"
# circuits, name, identifier of the write line, then its level, its range, what bounds it, the entries that may be written
FIRST = f"""
ka,fs1,fs3 LegionellaSolar 4bf113 install
ka DHWLoadingPriority d82300 install values=0,2
fs1,fs2,fs3 DHWLoadingPriority d82300 install
ka DHWExcessTemp 142d00 install min=10 max=30 step=0.5
ka ModulationDiffTemp 4de9fd install min=5 max=20 step=0.5
ka DeCoupleExcessTemp 11e8fd install min=1 max=10 step=0.5
ka CalorifierExcessTemp ade3fd install min=0 max=10 step=0.5
ka,fs1,fs3 SummerTimeStartDay 09defd install min=1 max=31
ka,fs1,fs3 SummerTimeStartMonth 55dffd install
ka,fs1,fs3 SummerTimeEndDay 49e0fd install min=1 max=31
ka,fs1,fs3 SummerTimeEndMonth 15e1fd install
ka DHWSetbackTemp 128a02 install min=8 max=80 step=0.5 below=DHWSetpoint
fs1,fs3 DHWSetbackTemp 128a02 min=8 max=85 step=0.5 below=DHWSetpoint
ka,fs1,fs3 LegionellaStartTime d5f4fd install
ka DHWMaxTemp ad8101 install min=8 max=65 step=0.5 above=DHWSetpoint
fs1,fs3 DHWMaxTemp ad8101 install min=8 max=80 step=0.5 above=DHWSetbackTemp
ka DHWMaxLoad aff213 install min=10 max=100 step=1
em2,em3 DHWSwitchDiff 794001 install min=-10 max=-1 step=0.5
em2,em3 MaxDHWChargingTime f18001 install min=0 max=180 step=10
em2,em3 MixerParameter 618f01 install min=1 max=24 step=1
em2,em3,fs1,fs3 OperatingMode 091201 {MODES}
em2,em3 FrostProtectionTemp 0a000a install min=-10 max=10 step=0.5
em2,em3 PumpSpeedMax ad2f01 install min=20 max=100 step=1 above=PumpSpeedMin
em2,em3 PumpSpeedMin 8d3001 install min=20 max=100 step=1 below=PumpSpeedMax
em2,em3 RoomThermostatFunction ce1c0a install min=-1 max=3 step=1
em2,em3 SolarSetpointReduction ac8100 min=0 max=10
em2,em3 RoomInfluenceP 910f01 install min=1 max=20 step=1
em2,em3 OutsideSensorCorrection 2c1f0c install min=-4 max=4 step=0.5
em2,em3 PumpSpeedVariant 6c210c install
em2,em3 CirculationReturnSetTemp cca904 install min=8 max=60 step=0.5
em2,em3 NormalSupplyTemp 392901 install min=8 max=85 step=0.5 below=SupplyMaxTemp above=SetbackSupplyTemp
em2 SetbackSupplyTemp dd2a01 install min=8 max=85 step=0.5 below=NormalSupplyTemp above=SupplyMinTemp
em3 SetbackSupplyTemp dd2a01 install min=8 max=80 step=0.5 below=NormalSupplyTemp above=SupplyMinTemp
em2,em3,fs1,fs3 ReducedOperation 353201 install
em2,em3 SolarYieldHC 06ae06 install
fs1 RoomSensorCorrection 050901 min=-5 max=5
fs1 SwitchOnAdvance 457209 min=0 max=270 step=5
fs1,fs3 WTCDelay 9a1406 install min=0 max=240 step=10
fs1,fs3 BuildingConstruction 652801 install
fs1,fs3 CircWithLegionella f3f313 install
fs1,fs3 DHWLegionellaDay 5d0101 install
fs1,fs3 LegionellaCirculationTime 29b109 install min=30 max=1200 step=15
fs1,fs3 LegionellaSetpoint 3d8705 install min=8 max=80 step=0.5 above=DHWSetbackTemp
"""
SECOND = """
ka OperatingMode 091201 install values=1,5,11
ka SequenceChange 61edfd install
ka OutputMFA1Function 1df3fd install values=0,1,2,3
ka OutputMFA2Function 1da4fd install
ka OutputVAFunction a5f1fd install values=0,1,2,3
ka InputH1Function d9effd install
ka InputN1Signal cdc2fd install
fs1,fs2,fs3 HeatingCircuitType 197309 install
fs1,fs3 InputH1Function 7e5b0a install
"""
NOTE = "after Standby and back the years of the holiday dates are 0"
NOTED = ("fs1/OperatingMode", "fs3/OperatingMode")


def settings(table: str) -> dict[str, dict[str, str]]:
    out = {}
    for line in table.strip().splitlines():
        circuits, name, ident, *rest = line.split()
        given = {key: value for key, _, value in (word.partition("=") for word in rest)}
        out.update({f"{circuit}/{name}": {"id": ident, **given} for circuit in circuits.split(",")})
    return out


SETTINGS = settings(FIRST) | settings(SECOND)


def metadata(change: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    messages = {key: json.loads(json.dumps(m)) for key, m in RAW_49["messages"].items() if m["circuit"] in ADDRESSES}
    if change is not None:
        change(messages)
    return {**RAW_49, "messages": messages, "groups": [g for g in RAW_49["groups"] if g["circuit"] in ADDRESSES]}


class Installation(Bus):
    """Every register of the settings of the metadata, on an installation with all of its devices."""

    def __init__(self, raw: dict[str, Any], lines: dict[str, str]) -> None:
        super().__init__(raw, lines)
        self.registers = {}
        for key, message in raw["messages"].items():
            shown = [f for f in message["fields"] if not f.get("skip")]
            if message["kind"] == "setting" and message.get("status") != "hypothesis" and len(shown) == 1:
                self.registers[key] = 34 if shown[0]["type"] == "TTQ" else int(next(iter(shown[0].get("values") or {"200": ""})))
        for circuit in ADDRESSES:  # what bounds other settings leaves them room
            for name, held in (("DHWSetpoint", 500), ("DHWSetbackTemp", 400), ("SupplyMaxTemp", 700), ("SupplyMinTemp", 200),
                               ("NormalSupplyTemp", 500), ("SetbackSupplyTemp", 300), ("PumpSpeedMax", 90), ("PumpSpeedMin", 40)):
                if f"{circuit}/{name}" in self.registers:
                    self.registers[f"{circuit}/{name}"] = held

    async def info(self) -> EbusdInfo:
        return EbusdInfo("ebusd 26.1.p20261029", True, {
            "31": BusAddress("31", "master", own=True),
            **{address: BusAddress(address, "slave", manufacturer="Kromschroeder", ident="W",
                                   files=(f"kromschroeder/{address}.w.{circuit}.csv",)) for circuit, address in ADDRESSES.items()}})

    def text(self, key: str) -> str:
        fld = next(f for f in self.metadata["messages"][key]["fields"] if not f.get("skip"))
        if fld["type"] == "TTQ" or fld.get("values"):
            return super().text(key)
        register, divisor = self.registers[key], fld.get("divisor") or 1
        register -= 0x10000 if register >= 0x8000 else 0
        return str(register * -divisor) if divisor < 0 else str(register / divisor) if divisor > 1 else str(register)


class Next(Shapes):
    async def start(self, *, change: Callable[[dict[str, Any]], None] | None = None,  # type: ignore[override]
                    lines: dict[str, str] | None = None, **more: Any) -> None:
        self.raw = metadata(change)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "metadata.json"
        path.write_text(json.dumps(self.raw), encoding="utf-8")
        config = Config(**{"metadata_path": path, "writes_enabled": True, "installer_writes_enabled": True, **more})
        self.bus, self.pub, self.now = Installation(self.raw, {**LINES, **(lines or {})}), FakePublisher(), 1000.0
        self.engine = WeishauptEngine(config, client=self.bus)  # type: ignore[arg-type]
        self.engine.guard._clock = lambda: self.now
        await self.engine.start()
        self.bridge = MqttBridge(config, self.engine, self.pub)
        await self.bridge.publish_startup()

    async def send(self, key: str, value: Any, **more: Any) -> dict[str, Any]:
        circuit, name = key.split("/")
        installer = "install" in SETTINGS.get(key, {})
        body = {name: value, **({"confirm": True} if installer else {}), **more}
        self.now += 3600
        await self.bridge.handle_message(f"weishaupt/{circuit}/{'installer/' if installer else ''}set", json.dumps(body))
        return self.pub.last(f"weishaupt/{circuit}/result")

    def field(self, key: str) -> dict[str, Any]:
        return self.raw["messages"][key]["fields"][0]


class EverySetting(Next):
    def test_the_release_is_what_is_expected(self) -> None:
        self.assertEqual((len(settings(FIRST)), len(settings(SECOND))), (85, 12))
        self.assertEqual(set(SETTINGS), ADDED)
        lines = {f"{d.circuit}/{d.name}": d for found in loaded().values() for d in found}
        for key, given in SETTINGS.items():
            message = RAW_49["messages"][key]
            (fld,), write = message["fields"], message["write"]
            self.assertEqual((lines[key].id, lines[key].zz), (given["id"], ADDRESSES[message["circuit"]]), key)
            self.assertEqual(write.get("level", ""), "install" if "install" in given else "", key)
            self.assertEqual([fld.get(name) for name in ("min", "max", "step")],
                             [float(given[name]) if name in given else None for name in ("min", "max", "step")], key)
            self.assertEqual([write.get(name) for name in ("below", "above")], [given.get(name) for name in ("below", "above")],
                             key)
            self.assertEqual(",".join(write["values"]) if "values" in write else None, given.get("values"), key)

    async def test_the_bridge_takes_each_at_its_level(self) -> None:
        await self.start()
        self.assertEqual(set(self.engine.specs), set(LINES))
        for key, given in SETTINGS.items():
            self.assertEqual(self.level(key), "installer" if "install" in given else "user", key)
        document = self.pub.last("weishaupt/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA_FILE.read_text(encoding="utf-8")))
        for key, given in SETTINGS.items():
            write = document["parameters"][key]["write"]
            self.assertEqual(document["parameters"][key]["write_state"], "open", key)
            self.assertEqual(write["confirm_required"], "install" in given, key)
            self.assertEqual(write.get("values"), list(self.raw["messages"][key]["write"]["values"].values())
                             if "values" in given else None, key)

    async def test_a_choice_takes_every_entry_that_may_be_written_and_no_other(self) -> None:
        await self.start()
        choices = [key for key in SETTINGS if self.field(key).get("values")]
        self.assertGreater(len(choices), 40)
        for key in choices:
            circuit, name = key.split("/")
            shown = self.field(key)["values"]
            offered = self.raw["messages"][key]["write"].get("values") or shown
            for raw, entry in shown.items():
                before, sent = self.bus.registers[key], len(self.bus.writes)
                result = await self.send(key, entry)
                if raw not in offered:
                    self.assertEqual((result["status"], result.get("reason")), ("refused", "not_writable"), (key, entry))
                    self.assertEqual(len(self.bus.writes), sent)
                    continue
                self.assertEqual((result["status"], result["after"]),
                                 ("unchanged" if before == int(raw) else "ok", entry), (key, result))
                self.assertEqual(self.bus.registers[key], int(raw))

    async def test_a_number_takes_its_range_and_steps(self) -> None:
        await self.start()
        numbers = [key for key, given in SETTINGS.items() if "min" in given]
        self.assertGreater(len(numbers), 40)
        for circuit in ("ka", "fs1", "fs3"):
            self.bus.registers.update({f"{circuit}/DHWMaxTemp": 550, f"{circuit}/LegionellaSetpoint": 550})
        for key in numbers:
            given, divisor = SETTINGS[key], self.field(key).get("divisor") or 1
            low, high, step = float(given["min"]), float(given["max"]), float(given.get("step", 1 / divisor))
            for value in (low - step, high + step):
                result = await self.send(key, value)
                self.assertEqual((result["status"], result["reason"]), ("refused", "out_of_range"), (key, value))
            result = await self.send(key, low + step / 3)
            self.assertEqual(result["reason"], "invalid_step", key)
            linked = "below" in given or "above" in given
            if linked:  # the neighbours leave it room for one step more
                held = self.engine.specs[key].value_of(self.bus.registers[key])
                self.assertEqual((await self.send(key, held + step))["status"], "ok", key)
            for value in (low, low + step, high):
                result = await self.send(key, value)
                if linked and result["status"] == "refused":  # a neighbour holds it
                    self.assertEqual(result["reason"], "linked_bound", key)
                    continue
                self.assertIn(result["status"], ("ok", "unchanged"), (key, value, result))
                self.assertEqual((result["after"], self.bus.registers[key]), (value, round(value * divisor) & 0xFFFF), key)

    async def test_a_time_is_taken_on_each_device_that_has_one(self) -> None:
        await self.start()
        times = [key for key in SETTINGS if self.field(key)["type"] == "TTQ"]
        self.assertEqual(times, ["ka/LegionellaStartTime", "fs1/LegionellaStartTime", "fs3/LegionellaStartTime"])
        for key in times:
            result = await self.send(key, "22:15")
            self.assertEqual((result["status"], result["before"], result["after"]), ("ok", "08:30", "22:15"), key)
            self.assertEqual((await self.send(key, "24:00"))["reason"], "out_of_range", key)

    async def test_an_installer_setting_wants_its_topic_and_a_confirmation(self) -> None:
        await self.start()
        for key in (k for k, given in SETTINGS.items() if "install" in given):
            circuit, name = key.split("/")
            entries = self.raw["messages"][key]["write"].get("values") or self.field(key).get("values")
            value = "22:15" if self.field(key)["type"] == "TTQ" else next(iter(entries.values())) if entries \
                else float(SETTINGS[key]["min"])
            result = await self.send(key, value, confirm=False)
            self.assertEqual(result["status"], "confirmation_required", key)
            if entries:
                self.assertEqual(result["values"], list(entries.values()), key)
            await self.bridge.handle_message(f"weishaupt/{circuit}/set", json.dumps({name: value}))
            self.assertEqual(self.pub.last(f"weishaupt/{circuit}/result")["reason"], "installer_topic_required", key)
        self.assertEqual(self.bus.writes, [])

    async def test_the_bytes_are_those_of_the_write_tests(self) -> None:
        """Telegrams the devices acknowledged and took (evidence write-tests-2 and -3-2026-12-27 of the definitions)."""
        await self.start()
        for key, held, value, telegram in (
                ("ka/OperatingMode", 11, "HolidaySummer", "155023055c12010500"),
                ("ka/SequenceChange", 2, "Sequence1", "15502305e8edfd0000"),
                ("ka/OutputMFA1Function", 3, "Fault", "1550230518f3fd0000"),
                ("ka/OutputMFA2Function", 2, "Fault", "1550230518a4fd0000"),
                ("ka/OutputVAFunction", 1, "Fault", "1550230508f1fd0000"),
                ("ka/InputN1Signal", 0, "Current4To20", "1550230590c2fd0100"),
                ("fs3/InputH1Function", 0, "SetbackLevel", "f5502305885b0a0100"),
                ("fs2/HeatingCircuitType", 3, "Universal", "755023052073090500"),
                ("fs1/CircWithLegionella", 0, "on", "35502305e8f3130100")):
            self.bus.registers[key] = held
            result = await self.send(key, value)
            self.assertEqual((result["status"], self.bus.writes[-1]), ("ok", (key.split("/")[0], telegram, "ff")), key)

    async def test_a_part_of_any_list_is_taken_from_the_metadata(self) -> None:
        def change(messages: dict[str, Any]) -> None:
            messages["fs3/HeatingCircuitType"]["write"]["values"] = {"1": "FloorHeating", "4": "Convector"}

        key = "fs3/HeatingCircuitType"
        line = LINES[key].replace("0=FloorBaseHeating;1=FloorHeating;2=Radiator60;3=Radiator70;4=Convector;5=Universal",
                                  "1=FloorHeating;4=Convector")
        self.assertNotEqual(line, LINES[key])
        await self.start(change=change, lines={key: line})
        self.assertEqual((await self.send("fs3/HeatingCircuitType", "Convector"))["status"], "ok")
        self.assertEqual((await self.send("fs3/HeatingCircuitType", "Universal"))["reason"], "not_writable")
        self.assertEqual((await self.send("fs1/HeatingCircuitType", "Universal"))["status"], "ok")


class Follow(Next):
    async def start(self, **more: Any) -> None:  # type: ignore[override]
        await super().start(**more)
        self.clock = 5000.0
        self.engine._monotonic = lambda: self.clock
        await self.engine.poll_messages(("on_demand",))
        self.engine.unread.clear()

    async def later(self, seconds: float = 10.0) -> None:
        self.clock += seconds
        self.bus.bus_reads.clear()
        await self.bridge._poll_unread()


class OneValueForTwo(Follow):
    async def test_it_is_refused_where_it_is_not_kept(self) -> None:
        await self.start()
        parameters = self.pub.last("weishaupt/bridge/descriptor")["parameters"]
        for name in SHARED:
            await self.bridge.handle_message("weishaupt/fs2/installer/set", json.dumps({name: 1, "confirm": True}))
            result = self.pub.last("weishaupt/fs2/result")
            self.assertEqual((result["status"], result["reason"], result["detail"]),
                             ("refused", "shared_with", f"stored on fs1/{name}"))
            self.assertEqual((parameters[f"fs2/{name}"]["write_state"], parameters[f"fs2/{name}"]["shared_with"]),
                             ("read_only", f"fs1/{name}"))
        self.assertEqual(self.bus.writes, [])

    async def test_written_on_one_it_is_read_again_on_the_other(self) -> None:
        await self.start()
        for key, value in (("fs1/LegionellaSetpoint", 65), ("fs1/InputH1Function", "NormalLevel")):
            other = key.replace("fs1", "fs2")
            name = key.split("/")[1]
            self.assertNotEqual(self.engine.states["fs2"][name], value)
            self.assertEqual((await self.send(key, value))["status"], "ok")
            self.bus.registers[other] = self.bus.registers[key]  # the unit has one register for both
            await self.later()
            self.assertIn(other, self.bus.bus_reads)
            self.assertEqual(self.pub.last("weishaupt/fs2/state")[name], value)
            self.assertEqual(self.engine.unread, set())

    async def test_a_value_the_other_does_not_follow_is_shown_as_read(self) -> None:
        await self.start()
        await self.send("fs1/LegionellaSetpoint", 65)
        await self.later()
        self.assertEqual(self.engine.states["fs2"]["LegionellaSetpoint"], 20.0)


class WhatAChoiceMoves(Follow):
    async def test_the_other_settings_of_the_device_are_read_again_once(self) -> None:
        """After another circuit type and back the slope and a flow limit had moved, after Standby and back the holiday years."""
        await self.start()
        for key, value, moved in (("fs1/HeatingCircuitType", "Universal", {"GradientCurve": 100, "SupplyMaxTemp": 650}),
                                  ("fs1/OperatingMode", "HeatingProgram1", {"HolidayStartYear": 0, "HolidayEndYear": 0})):
            self.assertEqual((await self.send(key, value))["status"], "ok")
            for name, register in moved.items():
                self.bus.registers[f"fs1/{name}"] = register
            await self.later()
            state = self.pub.last("weishaupt/fs1/state")
            for name in moved:
                self.assertEqual(state[name], float(self.bus.text(f"fs1/{name}")))
            self.assertLessEqual({k.split("/")[0] for k in self.bus.bus_reads}, {"fs1", "fs2"})  # fs2: what fs1 keeps
            self.assertEqual(self.engine.unread, set())
            await self.later()
            self.assertEqual(self.bus.bus_reads, [])

    async def test_a_value_the_device_moves_after_a_few_seconds_is_not_missed(self) -> None:
        await self.start()
        self.assertEqual((await self.send("fs1/HeatingCircuitType", "Universal"))["status"], "ok")
        await self.later(2)  # a pass that comes at once would take the old value for good
        self.assertEqual(self.bus.bus_reads, [])
        self.bus.registers["fs1/GradientCurve"] = 100
        await self.later(8)
        self.assertEqual(self.pub.last("weishaupt/fs1/state")["GradientCurve"], float(self.bus.text("fs1/GradientCurve")))

    async def test_what_the_other_device_keeps_for_this_one_is_read_too(self) -> None:
        await self.start()
        await self.send("fs2/HeatingCircuitType", "Universal")
        await self.later()
        read = set(self.bus.bus_reads)
        self.assertLessEqual({"fs2/GradientCurve", "fs2/HolidayStartYear", "fs1/HolidayStartYear"}, read)
        self.assertNotIn("fs1/GradientCurve", read)  # the unit's own for each circuit

    async def test_a_write_that_was_not_sent_moves_nothing(self) -> None:
        for error, moves in ((EbusdInvalidArgument("x"), False), (EbusdError("read timeout"), True)):
            await self.start()
            with mock.patch.object(self.bus, "write_register", side_effect=error):
                self.assertEqual((await self.send("fs1/HeatingCircuitType", "Universal"))["status"], "error")
            await self.later()
            self.assertIn("fs1/HeatingCircuitType", self.bus.bus_reads)
            self.assertEqual("fs1/GradientCurve" in self.bus.bus_reads, moves, error)

    async def test_a_number_moves_no_other(self) -> None:
        await self.start()
        await self.send("em3/MixerParameter", 12)
        await self.later()
        self.assertEqual(self.bus.bus_reads, [])

    async def test_an_unchanged_or_refused_choice_reads_nothing_again(self) -> None:
        await self.start()
        self.assertEqual((await self.send("fs1/OperatingMode", "Standby"))["status"], "unchanged")
        self.assertEqual((await self.send("fs1/OperatingMode", "BoilerStandby"))["status"], "refused")
        await self.later()
        self.assertEqual(self.bus.bus_reads, [])


class ModuleInPlaceOfARoomUnit(Next):
    """The contract of the definitions: a client offers no write on `fs2` or `fs3` where the version register of the device
    itself is that of a heating module, 323 (23.05) or 372 (72.03). 196 and 327 are room units."""

    async def test_it_is_not_written_and_not_offered(self) -> None:
        for version in (323, 372):
            await self.start()
            self.assertEqual(self.pub.last("weishaupt/bridge/descriptor")["parameters"]["fs3/OperatingMode"]["write_state"], "open")
            self.bus.registers["fs3/VersionMajor"], self.bus.registers["fs2/VersionMajor"] = version, 327
            await self.bridge.poll_pass()
            messages = self.pub.metadata("weishaupt")["messages"]
            self.assertEqual({m["mqtt_level"] for m in messages.values() if m["circuit"] == "fs3"}, {"readonly"})
            self.assertNotIn("write_note", messages["fs3/OperatingMode"])
            self.assertEqual((messages["fs2/HeatingCircuitType"]["mqtt_level"], messages["em3/OperatingMode"]["mqtt_level"]),
                             ("installer", "user"))
            parameters = self.pub.last("weishaupt/bridge/descriptor")["parameters"]
            self.assertEqual({p["write_state"] for k, p in parameters.items() if k in SETTINGS and k.startswith("fs3/")},
                             {"closed_here"})
            for key, value in (("fs3/OperatingMode", "Standby"), ("fs3/HeatingCircuitType", "Universal")):
                result = await self.send(key, value)
                self.assertEqual((result["status"], result["reason"]), ("refused", "no_room_unit"), key)
                self.assertIn(str(version), result["detail"])
            self.assertEqual(self.bus.writes, [])
            self.assertEqual((await self.send("fs2/HeatingCircuitType", "Universal"))["status"], "ok")
            self.assertEqual((await self.send("em3/OperatingMode", "HeatingProgram1"))["status"], "ok")
            # a room unit is put there again
            self.bus.registers["fs3/VersionMajor"] = 327
            await self.engine.poll_messages(("on_demand",))
            await self.bridge.poll_pass()
            self.assertEqual(self.pub.metadata("weishaupt")["messages"]["fs3/OperatingMode"]["mqtt_level"], "user")
            self.assertEqual((await self.send("fs3/OperatingMode", "HeatingProgram1"))["status"], "ok")

    async def test_the_version_is_read_before_the_first_write_if_it_was_not(self) -> None:
        await self.start()
        self.bus.registers["fs3/VersionMajor"] = 372
        result = await self.send("fs3/HeatingCircuitType", "Universal", confirm=False)
        self.assertEqual((result["status"], result["reason"]), ("refused", "no_room_unit"))
        self.assertEqual((self.bus.bus_reads, self.bus.writes), (["fs3/VersionMajor"], []))

    async def test_a_version_not_answered_refuses_nothing(self) -> None:
        await self.start()
        self.bus.answers["fs3/VersionMajor"] = EbusdError("read timeout")
        self.assertEqual((await self.send("fs3/HeatingCircuitType", "Universal"))["status"], "ok")

    async def test_a_program_read_before_the_version_is_corrected(self) -> None:
        """The version read by a later pass, or for a command: the topic then says `writable` as the refusal does."""
        for by_command in (False, True):
            await self.start()
            self.engine.programs.update({"fs1/heating1": mock.Mock(), "fs3/heating1": mock.Mock()})
            self.bus.registers["fs3/VersionMajor"] = 323
            self.bus.answers["fs3/VersionMajor"] = EbusdError("read timeout")
            await self.bridge.poll_pass()
            topic = "weishaupt/fs3/program/heating1"
            self.assertIs(self.pub.last(topic)["writable"], True)
            days = self.pub.last(topic)["days"]
            del self.bus.answers["fs3/VersionMajor"]
            if by_command:
                result = await self.engine.write_program("fs3", "heating1", {"1": ["06:00-22:00"]})
                self.assertEqual(result["reason"], "no_room_unit")
            await self.bridge.poll_pass()  # not an hourly one
            self.assertEqual((self.pub.last(topic)["writable"], self.pub.last(topic)["days"]), (False, days))
            self.assertIs(self.pub.last("weishaupt/fs1/program/heating1")["writable"], True)
            # a room unit is put there again
            self.bus.registers["fs3/VersionMajor"] = 327
            await self.engine.poll_messages(("on_demand",))
            await self.bridge.poll_pass()
            self.assertIs(self.pub.last(topic)["writable"], True)

    async def test_nor_is_a_weekly_program(self) -> None:
        await self.start()
        self.bus.registers["fs3/VersionMajor"] = 372
        self.engine.programs["fs3/hc1"] = mock.Mock()
        result = await self.engine.write_program("fs3", "hc1", {"1": ["06:00-22:00"]})
        self.assertEqual((result["status"], result["reason"]), ("refused", "no_room_unit"))
        self.assertEqual(self.bus.writes, [])


class Notes(Next):
    async def test_what_the_write_line_adds_is_given_to_the_clients(self) -> None:
        await self.start()
        parameters = self.pub.last("weishaupt/bridge/descriptor")["parameters"]
        self.assertEqual({key: p["write"]["note"] for key, p in parameters.items() if "note" in p.get("write", {})},
                         {key: {"en": NOTE} for key in NOTED})
        messages = self.pub.metadata("weishaupt")["messages"]
        self.assertEqual({key: m["write_note"] for key, m in messages.items() if "write_note" in m},
                         {key: {"en": NOTE} for key in NOTED})

    async def test_the_confirmation_gives_it(self) -> None:
        def change(messages: dict[str, Any]) -> None:
            for key in NOTED:
                messages[key]["write"]["level"] = "install"

        await self.start(change=change)
        await self.bridge.handle_message("weishaupt/fs1/installer/set", json.dumps({"OperatingMode": "Standby"}))
        result = self.pub.last("weishaupt/fs1/result")
        self.assertEqual((result["status"], result["note"]), ("confirmation_required", {"en": NOTE}))
        self.assertNotIn("note", await self.send("ka/OperatingMode", "Standby", confirm=False))

    def test_only_a_comment_that_goes_on_after_the_description_has_one(self) -> None:
        message: Message = Model.from_dict(RAW_49).messages["fs1/OperatingMode"]
        assert message.description is not None
        for comment, note in (("[WCRC] operating mode; mind the years", {"en": "mind the years"}),
                              ("[WCRC] mode de fonctionnement ; attention", {"fr": "attention"}),
                              ("[WCRC] operating mode", None), ("[WCRC] operating mode;", None), ("[WCRC]", None), ("", None),
                              ("[WCRC] operating modes; other", None), ("[WCRC] mode of the circuit; other", None)):
            self.assertEqual(write_note(message, comment), note, comment)


if __name__ == "__main__":
    unittest.main()
