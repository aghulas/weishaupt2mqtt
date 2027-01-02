"""The bridge ready for the definitions 5.0.0, which are not released: their metadata is made here from that of 4.9.0,
with the changes planned for them.

- `PowerDemand`: `ukn2` becomes `action`, a value list, hidden. `Status` of the WTC-A 12.00 and 03.15: `ukn2_8` becomes
  `error`, `burnerrunning` becomes `burnerheating`. Each names the field it was (`renamed_from`).
- `HcMode` of the heating modules gets `dhwsettemp`, before `opmode`: every later value moves by one place.

ebusd gives values without names. Where it runs a release before and the metadata is of the one after, or the reverse, the
bridge leaves `HcMode` out and says so; where both are of one release it names nothing. Nothing goes to a bus."""

from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import jsonschema

from test_bridge import _hc1_slot_defs
from test_definitions_3 import SCHEMA
from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import BOTH, INSTALL
from test_definitions_4_7 import CASCADE
from test_definitions_4_8 import EARLY_WTC_A, WTC_A
from test_definitions_4_9 import RAW_49, Ebusd49
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt import comparison
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.decoding import parse_scalar
from weishaupt2mqtt.ebusd import Definition, EbusdConnectionError, EbusdNotFound, FieldDefinition, parse_definitions
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Field, Model, accepts

WTC_A_STATUS = ("ga12/Status", "ga315/Status")
ACTIONS = {"3": "CirculationOff", "4": "CirculationOn", "5": "HeatingOff", "6": "HeatingOn"}
OFF_ON = {"0": "off", "1": "on"}
BITS_GB = {"Inputs": {"ukn4": "inputh1", "ukn5": "inputh2"}, "Outputs": {"ukn5": "mfa2", "ukn6": "pump"}}  # of bc1 to bc5
MODULES = ("em1/HcMode", "em2/HcMode", "em3/HcMode")  # of the reference installation
WTC_A_12 = {"08": "08.w.ga12.SW1200", "50": "50.w.em1", "35": "35.w.fs1"}
OIL = {"08": "08.w.ob.HW5103", "15": "15.w.ka", "51": "51.w.em2", "35": "35.w.fs1"}
HC_MODE = {"supplyhcsettemp": "45.000", "roomtemp": "20", "dhwsettemp": "50.0", "opmode": "11", "pump": "on",
           "valveclosing": "off", "valveopening": "off", "supplyhctemp": "38.80", "outsidetemp": "7.50",
           "boilermcboosttemp": "4.0", "supplyhcmaxtemp": "70.0", "supplyhcmintemp": "25.0", "heating": "on", "dhw": "off"}


def _rename(fields: list[dict[str, Any]], old: str, new: str, values: dict[str, str]) -> None:
    (fld,) = (f for f in fields if f["name"] == old)
    fld.update(name=new, renamed_from=old, values=dict(values))


def definitions_5(shown: bool = False) -> dict[str, Any]:
    """The metadata planned for 5.0.0. `shown`: the new field of `HcMode` is public."""
    raw = copy.deepcopy(RAW_49)
    raw["definitions"]["version"] = "5.0.0-rc.1"
    for key, message in raw["messages"].items():
        fields = message["fields"]
        if message["name"] == "PowerDemand":
            _rename(fields, "ukn2", "action", ACTIONS)
        elif message["name"] == "HcMode":
            at = [f["name"] for f in fields].index("opmode")
            fields.insert(at, {"name": "dhwsettemp", "type": "D1C", "unit": "°C", "kind": "live", "skip": not shown})
        elif key in WTC_A_STATUS:
            _rename(fields, "ukn2_8", "error", OFF_ON)
            _rename(fields, "burnerrunning", "burnerheating", OFF_ON)
        for old, new in BITS_GB.get(message["name"], {}).items():
            _rename(fields, old, new, OFF_ON)
    return raw


RAW_5 = definitions_5()


class Ebusd(Ebusd49):
    """An ebusd on the definitions `raw`: it lists their fields, and answers their values in their order."""

    def __init__(self, raw: dict[str, Any], files: dict[str, str], levels: frozenset[str] = INSTALL) -> None:
        super().__init__(raw, files, levels)
        self.raw = raw
        self.down = False
        for key, message in raw["messages"].items():
            names = [f["name"] for f in message["fields"]]
            if message["name"] == "HcMode":
                self.recorded[key] = tuple(HC_MODE.get(name, "0") for name in names)
            elif key in WTC_A_STATUS:
                self.recorded[key] = tuple("on" if name in ("burnerrunning", "burnerheating") else value
                                           for name, value in zip(names, self.recorded[key]))

    async def info(self) -> Any:
        if self.down:
            raise EbusdConnectionError("cannot connect to ebusd: refused")
        return await super().info()

    async def last_heard(self) -> dict[str, str]:
        if self.down:
            raise EbusdConnectionError("cannot connect to ebusd: refused")
        return {}


class Other(Ebusd):
    """An ebusd that has the messages of `other` with a field more, before the first."""

    other: tuple[str, ...] = ()

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        found = await super().definitions(circuit, write)
        if write:
            return found
        more = FieldDefinition("another", "s", "UCH", "", "")
        return [Definition(d.direction, d.circuit, d.name, d.comment, (more, *d.fields))
                if f"{circuit}/{d.name}" in self.other else d for d in found]


class Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    async def _start(self, raw: dict[str, Any], bus: Ebusd, **more: Any
                     ) -> tuple[RawPublisher, WeishauptEngine, MqttBridge]:
        path = self.folder / "metadata.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        engine = WeishauptEngine(Config(metadata_path=path, base_topic=BASE, **more), client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(engine.config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine, bridge

    def _described(self, pub: RawPublisher) -> set[str]:
        """The parameters of the descriptor, which follows its schema."""
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        return set(document["parameters"])


class OneRelease(Case):
    def test_versions(self) -> None:
        self.assertEqual([accepts(v) for v in ("4.9.0", "5.0.0-rc.1", "5.0.0", "5.12.3", "6.0.0-rc.1", "6.0.0")],
                         [True, True, True, True, False, False])

    async def test_no_release_differs_from_itself(self) -> None:
        for raw in (RAW_49, RAW_5, definitions_5(shown=True)):
            for files in (REFERENCE, CASCADE, WTC_A, WTC_A_12, EARLY_WTC_A, OIL):
                for levels, experimental in ((frozenset[str](), False), (INSTALL, False), (INSTALL, True), (BOTH, True)):
                    with self.subTest(raw["definitions"]["version"], files=files, levels=levels, experimental=experimental):
                        bus = Ebusd(raw, files, levels)
                        path = self.folder / "metadata.json"
                        path.write_text(json.dumps(raw), encoding="utf-8")
                        engine = WeishauptEngine(Config(metadata_path=path, experimental_reads=experimental), client=bus)  # type: ignore[arg-type]
                        await engine.start()
                        self.assertEqual(engine.mismatched, {})
                        self.assertEqual(engine._to_compare, set())
                        self.assertEqual(engine.bridge_info()["mismatched_messages"], [])

    async def test_nothing_of_4_9_0_is_published_otherwise(self) -> None:
        async def nothing(*_: Any) -> tuple[dict[str, str], set[str]]:
            return {}, set()

        def told(pub: RawPublisher) -> list[Any]:
            text = json.dumps(pub.messages, ensure_ascii=False)
            text = re.sub(r'"(_run|run|_updated|since|timestamp)": "[^"]*"', r'"\1": ""', text)
            return json.loads(text)

        for files in (REFERENCE, CASCADE, WTC_A):
            pub, _, _ = await self._start(RAW_49, Ebusd(RAW_49, files, BOTH), experimental_reads=True)
            with mock.patch.object(comparison, "compare", nothing):
                without, _, _ = await self._start(RAW_49, Ebusd(RAW_49, files, BOTH), experimental_reads=True)
            self.assertEqual(told(pub), told(without))

    async def test_5_0_0_is_read(self) -> None:
        pub, engine, _ = await self._start(definitions_5(shown=True), Ebusd(definitions_5(shown=True), WTC_A))
        mode = pub.last(f"{BASE}/em1/state")["HcMode"]
        self.assertEqual({k: mode[k] for k in ("dhwsettemp", "opmode", "pump", "supplyhctemp", "outsidetemp")},
                         {"dhwsettemp": 50, "opmode": 11, "pump": "on", "supplyhctemp": 38.8, "outsidetemp": 7.5})
        self.assertIn("em1/HcMode", self._described(pub))
        self.assertEqual(pub.last(f"{BASE}/bridge/info")["definitions_version"], "5.0.0-rc.1")

        pub, engine, _ = await self._start(RAW_5, Ebusd(RAW_5, WTC_A_12))
        status = pub.last(f"{BASE}/ga12/state")["Status"]
        self.assertEqual(status["burnerheating"], "on")
        self.assertNotIn("burnerrunning", status)
        self.assertNotIn("dhwsettemp", pub.last(f"{BASE}/em1/state")["HcMode"])

    async def test_the_fault_number_of_a_wtc_a(self) -> None:
        for raw in (RAW_49, RAW_5):
            message = Model.from_dict(raw).messages["ga315/Status"]
            values = ["0"] * len(message.fields)
            values[1] = "33"
            self.assertIsNone(WeishauptEngine._phase_fault(message, tuple(values)))
            values[9] = "on" if message.fields[9].values else "1"
            self.assertEqual(WeishauptEngine._phase_fault(message, tuple(values)), 33)


class TwoReleases(Case):
    async def test_hc_mode_is_left_out_and_named(self) -> None:
        for metadata, ebusd in ((RAW_5, RAW_49), (RAW_49, RAW_5), (definitions_5(shown=True), RAW_49)):
            with self.subTest(metadata["definitions"]["version"]):
                with self.assertLogs("weishaupt2mqtt.engine", "WARNING") as logs:
                    pub, engine, _ = await self._start(metadata, Ebusd(ebusd, REFERENCE))
                (line,) = [text for text in logs.output if "other fields" in text]
                for key in MODULES:
                    self.assertIn(f"{key}: value ", line)
                self.assertIn(metadata["definitions"]["version"], line)
                info = pub.last(f"{BASE}/bridge/info")
                self.assertEqual(info["mismatched_messages"], list(MODULES))
                self.assertTrue(info["health"]["ok"])
                for topic, payload, _ in pub.messages:
                    if topic.endswith("/state") and isinstance(payload, dict):
                        self.assertNotIn("HcMode", payload, topic)
                self.assertTrue(set(MODULES).isdisjoint(pub.metadata(BASE)["messages"]))
                self.assertTrue(set(MODULES).isdisjoint(self._described(pub)))
                self.assertIn("PowerDemand", pub.last(f"{BASE}/fs1/state"))
                self.assertIn("SupplyHCTemp", pub.last(f"{BASE}/em2/state"))

    async def test_a_renamed_field_is_read_either_way(self) -> None:
        for metadata, ebusd, name in ((RAW_5, RAW_49, "burnerheating"), (RAW_49, RAW_5, "burnerrunning")):
            for circuit, files in (("ga12", WTC_A_12), ("ga315", {"08": WTC_A["08"], "50": "50.w.em1"})):
                pub, engine, _ = await self._start(metadata, Ebusd(ebusd, files))
                self.assertEqual(set(engine.mismatched), {"em1/HcMode"})
                self.assertEqual(pub.last(f"{BASE}/{circuit}/state")["Status"][name], "on")

    async def test_a_renamed_field_has_the_names_of_its_list(self) -> None:
        """An ebusd before 5.0.0 gives the number of a field that had no list yet."""
        metadata = definitions_5(shown=True)
        for message in metadata["messages"].values():
            for fld in message["fields"]:
                if fld["name"] in ("action", "error"):
                    fld["skip"] = False
        for ebusd, action, error in ((RAW_49, "6", "1"), (metadata, "HeatingOn", "on")):
            with self.subTest(ebusd["definitions"]["version"]):
                bus = Ebusd(ebusd, WTC_A_12)
                for key, new, value in (("fs1/PowerDemand", "action", action), ("ga12/Status", "error", error)):
                    at = [f["name"] for f in metadata["messages"][key]["fields"]].index(new)
                    held = list(bus.recorded[key])
                    held[at] = value
                    bus.recorded[key] = tuple(held)
                pub, _, _ = await self._start(metadata, bus)
                self.assertEqual(pub.last(f"{BASE}/fs1/state")["PowerDemand"]["action"], "HeatingOn")
                self.assertEqual(pub.last(f"{BASE}/ga12/state")["Status"]["error"], "on")

    async def test_the_bits_of_a_wtc_gb_are_named_from_either_release(self) -> None:
        metadata = definitions_5()
        for name, bits in BITS_GB.items():
            for fld in metadata["messages"][f"bc1/{name}"]["fields"]:
                if fld["name"] in bits.values():
                    fld["skip"] = False
        for ebusd, off, on in ((RAW_49, "0", "1"), (metadata, "off", "on")):
            with self.subTest(ebusd["definitions"]["version"]):
                bus = Ebusd(ebusd, REFERENCE)
                for name, bits in BITS_GB.items():
                    names, held = [f["name"] for f in metadata["messages"][f"bc1/{name}"]["fields"]], list(bus.recorded[f"bc1/{name}"])
                    for new, value in zip(bits.values(), (on, off)):
                        held[names.index(new)] = value
                    bus.recorded[f"bc1/{name}"] = tuple(held)
                pub, engine, _ = await self._start(metadata, bus)
                self.assertFalse([key for key in engine.mismatched if key.startswith("bc1/")])
                state = pub.last(f"{BASE}/bc1/state")
                self.assertEqual({new: state[name][new] for name in BITS_GB for new in BITS_GB[name].values()},
                                 {"inputh1": "on", "inputh2": "off", "mfa2": "on", "pump": "off"})

    def test_which_numbers_are_named(self) -> None:
        def field(values: dict[str, str], renamed_from: str | None = "ukn2") -> Field:
            return Field("action", "UCH", 0, "live", values=values, renamed_from=renamed_from)

        self.assertEqual([parse_scalar(field(ACTIONS), text) for text in ("3", "HeatingOn", "2", "-", "")],
                         ["CirculationOff", "HeatingOn", "2", None, None])
        self.assertEqual(parse_scalar(field(ACTIONS, None), "3"), "3")
        # a name that is a number is the name, not the key of another
        self.assertEqual(parse_scalar(field({"1": "2", "2": "4"}), "2"), "2")

    async def test_back_once_both_are_of_one_release(self) -> None:
        bus = Ebusd(RAW_49, REFERENCE)
        pub, engine, bridge = await self._start(RAW_5, bus)
        self.assertEqual(set(engine.mismatched), set(MODULES))
        engine.client = Ebusd(RAW_5, REFERENCE)  # type: ignore[assignment]
        with self.assertLogs("weishaupt2mqtt.engine", "INFO") as logs:
            await bridge._refresh_devices()
        self.assertTrue(any("again: em1/HcMode, em2/HcMode, em3/HcMode" in text for text in logs.output))
        await bridge.poll_pass()
        self.assertEqual(pub.last(f"{BASE}/bridge/info")["mismatched_messages"], [])
        self.assertEqual(pub.last(f"{BASE}/em2/state")["HcMode"]["supplyhctemp"], 38.8)
        self.assertLessEqual(set(MODULES), set(pub.metadata(BASE)["messages"]))
        self.assertLessEqual(set(MODULES), self._described(pub))

    async def test_an_ebusd_restarted_unnoticed_with_another_release(self) -> None:
        """No loss of ebusd was seen: the number of the values says it, before one of them is taken."""
        for metadata, ebusd in ((RAW_5, RAW_49), (RAW_49, RAW_5)):
            pub, engine, bridge = await self._start(metadata, Ebusd(metadata, REFERENCE))
            self.assertIn("HcMode", pub.last(f"{BASE}/em1/state"))
            bridge.tick = 1  # a pass that does not look at the devices
            engine.client = Ebusd(ebusd, REFERENCE)  # type: ignore[assignment]
            pub.messages.clear()
            await bridge.poll_pass()
            self.assertEqual(set(engine.mismatched), set(MODULES))
            for topic, payload, _ in pub.messages:
                if re.fullmatch(rf"{BASE}/em\d/state", topic):
                    self.assertEqual((payload.get("HcMode") or {}).get("supplyhctemp", 38.8), 38.8)
            await bridge.poll_pass()
            self.assertNotIn("HcMode", pub.last(f"{BASE}/em1/state"))
            self.assertNotIn("HcMode", json.loads(pub.retained[f"{BASE}/em1/state"]))
            self.assertEqual(pub.last(f"{BASE}/bridge/info")["mismatched_messages"], list(MODULES))
            self.assertTrue(set(MODULES).isdisjoint(pub.metadata(BASE)["messages"]))
            self.assertTrue(set(MODULES).isdisjoint(self._described(pub)))

    async def test_an_ebusd_that_was_away_is_compared_again(self) -> None:
        bus = Ebusd(RAW_49, REFERENCE)
        _, engine, bridge = await self._start(RAW_49, bus)
        bus.down = True
        await engine.refresh_devices()
        self.assertFalse(engine.ebusd_reachable)
        engine.client = Ebusd(RAW_5, REFERENCE)  # type: ignore[assignment]
        await engine.refresh_devices()
        self.assertEqual(set(engine.mismatched), set(MODULES))

    async def test_a_file_not_loaded_yet_is_compared_once_it_is(self) -> None:
        bus = Ebusd(RAW_49, REFERENCE)
        _, engine, _ = await self._start(RAW_5, bus)
        listed, loaded = bus.definitions, False

        async def definitions(circuit: str, write: bool = False) -> list[Definition]:
            return await listed(circuit, write) if loaded or circuit != "em1" else []

        bus.definitions = definitions  # type: ignore[method-assign]
        engine.ebusd_reachable = False
        await engine.refresh_devices()
        self.assertEqual((set(engine.mismatched), engine._to_compare), (set(MODULES), {"em1"}))
        loaded = True
        await engine.refresh_devices()
        self.assertEqual((set(engine.mismatched), engine._to_compare), (set(MODULES), set()))

    async def test_a_state_of_an_earlier_run(self) -> None:
        pub, _, bridge = await self._start(RAW_5, Ebusd(RAW_49, REFERENCE))
        bridge._stated.discard("em1")
        await bridge.handle_message(f"{BASE}/em1/state", json.dumps({"HcMode": {"pump": "off"}, "OperatingMode": "x"}),
                                    retained=True)
        self.assertEqual(pub.last(f"{BASE}/em1/state"), {"OperatingMode": "x"})


class OtherMessages(Case):
    """What the plan of 5.0.0 does not touch is held to the same rule."""

    async def _with(self, *other: str, **more: Any) -> tuple[Other, RawPublisher, WeishauptEngine, MqttBridge]:
        bus = Other(RAW_49, REFERENCE)
        bus.other = other
        bus.lines = {**bus.lines, "fs1": bus.lines["fs1"] + _hc1_slot_defs()}
        return bus, *await self._start(RAW_49, bus, writes_enabled=True, installer_writes_enabled=True, **more)

    async def test_a_setting(self) -> None:
        bus, pub, engine, _ = await self._with("fs1/RoomNormalTemp")
        self.assertEqual(list(engine.mismatched), ["fs1/RoomNormalTemp"])
        self.assertNotIn("RoomNormalTemp", pub.last(f"{BASE}/fs1/state"))
        self.assertNotIn("fs1/RoomNormalTemp", self._described(pub))
        answer = await engine.write_setting("fs1", "RoomNormalTemp", 21.0, topic_level="user")
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_only"))
        self.assertIn("another", answer["detail"])
        # nor is a setting held to it written: the bound is not known
        answer = await engine.write_setting("fs1", "RoomSetbackTemp", 15.0, topic_level="user")
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "linked_unknown"))
        self.assertEqual(bus.writes, [])
        answer = await engine.handle_bridge_config({"refresh": ["fs1/RoomNormalTemp", "fs1/RoomSetbackTemp"]})
        self.assertEqual(answer["changed"]["refreshed"], ["fs1/RoomSetbackTemp"])
        self.assertEqual([(n["item"], n["reason"]) for n in answer["not_refreshed"]], [("fs1/RoomNormalTemp", "read_failed")])
        bus.other = ()
        await engine.refresh_devices()
        self.assertEqual((engine.mismatched, engine.unread), ({}, {"fs1/RoomNormalTemp"}))

    async def test_a_write_after_ebusd_restarted_unnoticed(self) -> None:
        """The write is the first to meet the other fields: the values before it are not taken from the wrong one."""
        for other, reason in (("fs1/RoomNormalTemp", "read_failed"), ("fs1/RoomSetbackTemp", "linked_unknown"),
                              ("fs1/HCProgram1Tue2", "read_failed")):
            with self.subTest(other):
                bus, _, engine, _ = await self._with()
                self.assertEqual(engine.mismatched, {})
                self.assertIn("fs1/heating1", engine.programs)
                bus.other = (other,)
                bus.recorded[other] = ("7", *bus.recorded[other])
                if "HCProgram" in other:
                    answer = await engine.write_program("fs1", "heating1", {"2": ["06:00-08:00", "10:00-12:00"]})
                else:
                    answer = await engine.write_setting("fs1", "RoomNormalTemp", 21.5, topic_level="user")
                self.assertEqual((answer["status"], answer["reason"]), ("refused", reason))
                self.assertEqual(bus.writes, [])
                self.assertEqual(list(engine.mismatched), [other])

    async def test_a_read_back_with_other_fields(self) -> None:
        bus, _, engine, _ = await self._with()
        write = bus.write_register

        async def restarted(circuit: str, telegram: str, source: str | None) -> str:
            answer = await write(circuit, telegram, source)
            bus.other = ("fs1/RoomNormalTemp",)
            bus.recorded["fs1/RoomNormalTemp"] = ("7", *bus.recorded["fs1/RoomNormalTemp"])
            return answer

        bus.write_register = restarted  # type: ignore[method-assign]
        answer = await engine.write_setting("fs1", "RoomNormalTemp", 21.5, topic_level="user")
        self.assertEqual(answer["status"], "error")
        self.assertIn("read_back_failed: ebusd has other fields", answer["reason"])
        self.assertEqual(len(bus.writes), 1)

    async def test_a_weekly_program(self) -> None:
        bus, pub, engine, bridge = await self._with("fs1/HCProgram1Tue2")
        topic = f"{BASE}/fs1/program/heating1"
        self.assertEqual(pub.retained.get(topic), None)
        self.assertIn((topic, "", True), pub.messages)  # that of an earlier run
        self.assertIn(f"{BASE}/fs1/program/heating2", pub.retained)
        self.assertEqual(engine.programs_left_out(), [("fs1", "heating1")])
        self._described(pub)
        self.assertNotIn("fs1/heating1", [p["id"] for p in pub.last(f"{BASE}/bridge/descriptor")["programs"]])
        self.assertNotIn(("fs1", "heating1"), [(g["circuit"], g["id"]) for g in pub.metadata(BASE)["groups"]])
        answer = await engine.write_program("fs1", "heating1", {"1": ["06:00-08:00"]})
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_only"))
        bus.other = ()
        await bridge._refresh_devices()
        await bridge.poll_pass()
        self.assertIn(topic, pub.retained)

    async def test_the_fault_memory(self) -> None:
        entries = next(g["members"] for g in RAW_49["groups"] if (g["circuit"], g["family"]) == ("bc1", "fault_history"))
        _, pub, engine, _ = await self._with(entries[0])
        self.assertIn("bc1", engine.faults_state)
        (group,) = [g for g in pub.metadata(BASE)["groups"] if (g["circuit"], g["family"]) == ("bc1", "fault_history")]
        self.assertEqual(group["members"], entries[1:])
        _, pub, engine, _ = await self._with(*entries)
        self.assertNotIn("bc1", engine.faults_state)  # not read is not empty
        self.assertIn("bc2", engine.faults_state)
        self.assertNotIn("bc1/faults", engine.unread)


# as ebusd 26.1 lists them (`find -f`), definitions 4.8.0, two comments shortened
LISTED = '''\
u,em1,HcMode,room-controller / heating-module exchange,30,50,5014,,ukn1_1,m,BI0:1,,,,heating,m,BI1:1,0=off;1=on,,,ukn1_3,m,BI2:1,,,,ukn1_4,m,BI3:1,,,,ukn1_5,m,BI4:1,,,,ukn1_6,m,BI5:1,,,,ukn1_7,m,BI6:1,,,,ukn1_8,m,BI7,,,,ign1,m,IGN:1,,,,supplyhcsettemp,m,SIR,256,°C,requested flow setpoint,roomtemp,m,SCH,,°C,"room temperature in whole degrees, -100 when the room unit sends none",ukn2_1,m,BI0:1,,,,ukn2_2,m,BI1:1,,,,ukn2_3,m,BI2:1,,,,dhw,m,BI3:1,0=off;1=on,,,ukn2_5,m,BI4:1,,,,ukn2_6,m,BI5:1,,,,ukn2_7,m,BI6:1,,,,ukn2_8,m,BI7,,,,ign2,m,IGN:1,,,,opmode,s,UCH,,,operating mode,pump,s,BI0:1,0=off;1=on,,,valveclosing,s,BI1:1,0=off;1=on,,,valveopening,s,BI2:1,0=off;1=on,,,ukn3_4,s,BI3:1,,,,ukn3_5,s,BI4:1,,,,ukn3_6,s,BI5:1,,,,ukn3_7,s,BI6:1,,,,supplyhctemp,s,D2B,,°C,actual flow temperature,outsidetemp,s,D2B,,°C,outside temperature,boilermcboosttemp,s,D1C,,K,boiler boost offset,supplyhcmaxtemp,s,D1C,,°C,maximum flow temperature,supplyhcmintemp,s,D1C,,°C,minimum flow temperature
'''


class Difference(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.old, self.new = Model.from_dict(RAW_49), Model.from_dict(RAW_5)

    def test_as_ebusd_lists_it(self) -> None:
        (definition,) = parse_definitions(LISTED)
        self.assertEqual(comparison.difference(self.old.messages["em1/HcMode"].fields, definition), "")
        self.assertEqual(comparison.difference(self.new.messages["em1/HcMode"].fields, definition),
                         "value 20 is pump, opmode in the metadata (31 values, 32 in the metadata)")
        # the byte is read, no longer ignored
        (definition,) = parse_definitions(LISTED.replace("ign2,m,IGN:1,,,", "dhwsettemp,m,D1C,,°C,"))
        self.assertEqual(comparison.difference(self.new.messages["em1/HcMode"].fields, definition), "")
        self.assertEqual(comparison.difference(self.old.messages["em1/HcMode"].fields, definition),
                         "value 19 is dhwsettemp, opmode in the metadata (32 values, 31 in the metadata)")

    def test_what_is_no_difference(self) -> None:
        def loaded(*names: str) -> Definition:
            return Definition("r", "x", "X", "", tuple(FieldDefinition(n, "s", "UCH", "", "") for n in names))

        fields = self.new.messages["ga315/InstallerParameters"].fields
        names = [f.name for f in fields]
        self.assertEqual(names[:3], ["firstbyte", "pumploadmin", "pumploadmax"])
        self.assertEqual(comparison.difference(fields, loaded()), "")  # ebusd names none
        self.assertEqual(comparison.difference(fields, loaded(*names, "more")), "")
        self.assertEqual(comparison.difference(fields, loaded(*names[:3])), "")  # as before 4.6.0
        self.assertNotEqual(comparison.difference(fields, loaded(*names[1:])), "")
        self.assertNotEqual(comparison.difference(fields, loaded(names[0], names[2], names[1], *names[3:])), "")

    async def _compared(self, model: Model, listed: dict[str, list[Definition]]) -> dict[str, str]:
        async def definitions(circuit: str) -> list[Definition]:
            if circuit not in listed:
                raise EbusdNotFound("element not found")
            return listed[circuit]

        client = mock.Mock(definitions=definitions)
        found, compared = await comparison.compare(client, model, ["ga12", "em1"])
        self.assertEqual(compared, {c for c in ("ga12", "em1") if c in listed})
        return found

    async def test_what_ebusd_lists_more_or_not(self) -> None:
        def line(circuit: str, name: str, *names: str, direction: str = "r") -> Definition:
            return Definition(direction, circuit, name, "", tuple(FieldDefinition(n, "s", "UCH", "", "") for n in names))

        (mode,) = parse_definitions(LISTED)
        # an alternate path, a hypothesis, another boiler's circuit, a write line: nothing to compare with
        others = [line("ga12", "Alternate", "x"), line("ga12", "AutomatNew", "x", "y"),
                  line("ga12_2", "UserSettings", "x"), line("ga12", "UserSettings", "x", direction="w"),
                  line("ga12", "Status", "x")]  # asked for, where the metadata's is heard
        self.assertEqual(await self._compared(self.old, {"ga12": others, "em1": [mode]}), {})
        self.assertEqual(await self._compared(self.old, {"em1": [mode]}), {})
        self.assertEqual(await self._compared(self.old, {}), {})
        self.assertEqual(set(await self._compared(self.new, {"ga12": others, "em1": [mode]})), {"em1/HcMode"})
        # two lines of one name: one with the fields of the metadata is enough
        self.assertEqual(await self._compared(self.old, {"em1": [line("em1", "HcMode", "x", "y", direction="u"), mode]}), {})

    async def test_a_message_read_under_its_former_name(self) -> None:
        """`ka/Status` with an ebusd before 3.0.0 is `broadcast/KaStatus`, whose fields are named otherwise."""
        def status(names: list[str]) -> dict[str, list[Definition]]:
            fields = tuple(FieldDefinition(n, "m", "UCH", "", "") for n in names)
            return {"ka": [Definition("r", "ka", "OutsideTemp", "", ())],
                    "broadcast": [Definition("u", "Broadcast", "KaStatus", "", fields)]}

        names = [f.name for f in self.old.messages["broadcast/KaStatus"].fields]
        for listed, found in ((status(names), set()), (status(names[1:]), {"ka/Status"})):
            async def definitions(circuit: str, listed: dict[str, list[Definition]] = listed) -> list[Definition]:
                return listed.get(circuit, [])

            different, _ = await comparison.compare(mock.Mock(definitions=definitions), self.old, ["ka"])
            self.assertEqual(set(different), found)
