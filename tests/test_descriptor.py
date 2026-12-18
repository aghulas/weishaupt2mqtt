"""The regulation descriptor against the bridge itself (no bus, no broker), for a whole installation.

The descriptor says where a value is read and where it is written. These tests take it at its word: every read
binding is looked up in the state the bridge publishes from a simulated bus, and every write binding is published
to the bridge, which must accept it on that topic and refuse it on the topic of the other level. They do so with
every device on the bus (two boilers, the system manager and its own circuit, two heating modules, three room
units), with some of them, and with none.

The format is `docs/regulation-descriptor.md`, its JSON Schema `docs/regulation-descriptor.schema.json`: the
document the bridge builds must validate it, and so must the examples of the specification. What a schema cannot
say of the conformance levels (references, bounds, groups) is checked by `level_problems` below.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import Any
from unittest import mock

import jsonschema

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from test_bridge import FakeEbusdClient, FakePublisher, _hc1_slot_defs, _slot_def, _wcrc_def  # noqa: E402
from weishaupt2mqtt import __version__, descriptor, faults  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import BusAddress, EbusdInfo  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.guard import MAX_PER_HOUR, MIN_INTERVAL  # noqa: E402
from weishaupt2mqtt.model import Message, Model, single_setting  # noqa: E402

DOCS = HERE.parent / "docs"
SCHEMA_FILE = DOCS / "regulation-descriptor.schema.json"
SPECIFICATION = DOCS / "regulation-descriptor.md"
METADATA_2 = HERE / "data" / "metadata-2.0.0.json"
METADATA_2_2 = HERE / "data" / "metadata-2.2.0.json"  # the metadata file of the release weishaupt-2.2.0
METADATA_3_4 = HERE / "data" / "metadata-3.4.0.json"  # the metadata file of the release weishaupt-3.4.0
# The settings of the nine circuits below that the definitions 3.4.0 give no manual code and do not list in
# `open.vendor_codes` either: no menu of the manuals numbers them (evidence `vendor-codes.md` of the definitions,
# "No number in any menu" and "Left open"). The direct circuit of the system manager has no mixer, so no boost;
# `HcMode` is the mode telegram of a module, whose fields of kind `setting` are the flow limits and the boost it
# reports, not a setting of its own.
NO_MANUAL_NUMBER = ("em1/BoilerMCBoostTemp", "em1/HcMode", "em2/HcMode", "em3/HcMode")
# The circuits of the definitions and the address their device answers at.
ADDRESSES = {"bc1": "08", "bc2": "18", "ka": "15", "em1": "50", "em2": "51", "em3": "52",
             "fs1": "35", "fs2": "75", "fs3": "f5"}
ALL = tuple(ADDRESSES)
CIRCUIT = "fs1"
REGULATION = "heating_circuit_1"
BASE = "plant/heat"  # not the default: no topic of the descriptor may be written with `weishaupt` in it
INTERVAL = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")
UNUSED_SLOT = ("00:00", "Disabled", "00:00", "Disabled")
TEXTS = {"TTQ": "08:30", "HEX:2": "01 02"}  # what ebusd answers for a value that is not a number
MISSING = object()
# The measured values the definitions give no unit, on the boilers only and up to definitions 2.1.1: the
# descriptor carries `unit: null` ("unit unknown"), which passes level 1 and fails level 2 (decision Q5, fourth
# round). Definitions 2.2.0 give the six fields their unit (decision D2, fifth round): nothing is then missing at
# level 2. `no_unit(document)` is what a document must miss, by the definitions it was built from.
BOILER_UNITS = {("Operation", "ionisation"): "µA", ("FanOperation", "fanspeedset"): "1/s",
                ("FanOperation", "fanspeedactual"): "1/s"}
BOILER_UNITS_SINCE = (2, 2, 0)
NO_UNIT = [f"{circuit}/{message}: no unit on the measured value {field}" for circuit in ("bc1", "bc2")
           for message, field in BOILER_UNITS]


def no_unit(document: dict[str, Any]) -> list[str]:
    """The level-2 problems expected of the boilers of `document`: the six of `NO_UNIT` while its definitions are
    older than 2.2.0, none from 2.2.0 on."""
    version = tuple(int(part) for part in document["bridge"]["content_version"].split("."))
    return [] if version >= BOILER_UNITS_SINCE else list(NO_UNIT)


def _validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _schema_errors(document: dict[str, Any]) -> list[str]:
    return [f"{'/'.join(map(str, e.path))}: {e.message}" for e in _validator().iter_errors(document)]


def resolve(payload: Any, pointer: str) -> Any:
    """The value a JSON Pointer (RFC 6901) designates in a payload; `MISSING` when it leads nowhere. Written here
    on its own, as a client would, not taken from the bridge."""
    if pointer == "":
        return payload
    assert pointer.startswith("/"), pointer
    value = payload
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and token.isdigit() and int(token) < len(value):
            value = value[int(token)]
        else:
            return MISSING
    return value


def place(pointer: str, value: Any, **beside: Any) -> dict[str, Any]:
    """The JSON object to publish for a write: `value` where the pointer says, `beside` at the root."""
    payload: dict[str, Any] = dict(beside)
    tokens = [token.replace("~1", "/").replace("~0", "~") for token in pointer[1:].split("/")]
    inner = payload
    for token in tokens[:-1]:
        inner = inner.setdefault(token, {})
    inner[tokens[-1]] = value
    return payload


def flatten(payload: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """A state as a collector that flattens messages keeps it: one dotted key per value, `Boiler1Status.load`."""
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, dict):
            out.update(flatten(value, f"{prefix}{key}."))
        else:
            out[f"{prefix}{key}"] = value
    return out


def dotted(pointer: str) -> str:
    """The dotted key of a pointer: the leading `/` dropped, the others turned into dots."""
    return ".".join(token.replace("~1", "/").replace("~0", "~") for token in pointer[1:].split("/"))


def _is_number(value: Any) -> bool:
    """A JSON number: `true` and `false` are not."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def level_problems(document: dict[str, Any]) -> dict[int, list[str]]:
    """What keeps a descriptor from each conformance level, beyond the schema (the table of the specification)."""
    out: dict[int, list[str]] = {1: [], 2: [], 3: []}
    parameters = document["parameters"]
    sections = {name: [entry["id"] for entry in document.get(name, [])]
                for name in ("devices", "regulations", "programs", "faults", "groups")}
    for name, ids in sections.items():
        out[1] += [f"{name}: identifier {key} used twice" for key, count in Counter(ids).items() if count > 1]

    def refer(where: str, value: Any, known: Any) -> None:
        if value is not None and value not in known:
            out[1].append(f"{where}: {value} leads nowhere")

    def refer_point(where: str, value: Any) -> None:
        """A point: a key of parameters, or {parameter, field} with a field the parameter shows."""
        if value is None:
            return
        if isinstance(value, dict):
            parameter = parameters.get(value["parameter"])
            if parameter is None:
                out[1].append(f"{where}: {value['parameter']} leads nowhere")
            elif not any(f["name"] == value["field"] for f in parameter["fields"]):
                out[1].append(f"{where}: field {value['parameter']}#{value['field']} leads nowhere")
        elif value not in parameters:
            out[1].append(f"{where}: {value} leads nowhere")

    for regulation in document["regulations"]:
        where = f"regulation {regulation['id']}"
        refer(where, regulation["device"], sections["devices"])
        loop = regulation.get("loop", {})
        refer_point(where, loop.get("setpoint"))
        refer(where, loop.get("setpoint_setting"), parameters)  # a whole parameter, never a field
        refer_point(where, loop.get("measured"))
        for actuator in loop.get("actuators", []):
            refer_point(where, {k: actuator[k] for k in ("parameter", "field") if k in actuator}
                        if "field" in actuator else actuator["parameter"])
        for value in [*regulation.get("watch", []), *regulation["parameters"]]:
            refer_point(where, value)
        for key in regulation.get("programs", []):
            refer(where, key, sections["programs"])
        for key in regulation.get("faults", []):
            refer(where, key, sections["faults"])
        if loop.get("measured") and "cadence_s" not in regulation:
            out[2].append(f"{where}: no cadence_s")
    writable = False
    for key, parameter in parameters.items():
        refer(key, parameter["device"], sections["devices"])
        refer(key, parameter.get("regulation"), sections["regulations"])
        refer_point(key, parameter.get("same_as"))
        refer_point(key, parameter.get("shared_with"))
        write, state = parameter.get("write"), parameter.get("write_state")
        if write:
            for other in write.get("linked_bounds", {}).values():
                refer(key, other, parameters)
            for other in write.get("siblings", []):
                refer(key, other, sections["regulations"])
            if "risk" not in write:
                out[2].append(f"{key}: no risk on its write")
            if "proof" not in write:
                out[3].append(f"{key}: no proof of its write")
        writable = writable or state == "open"
        if "group" not in parameter:
            out[2].append(f"{key}: no group")
        elif parameter["group"] not in sections["groups"]:
            out[2].append(f"{key}: group {parameter['group']} has no label")
        setting = parameter["kind"] == "setting"
        for field in parameter["fields"]:
            refer_point(key, field.get("same_as"))
            refer_point(key, field.get("shared_with"))
            numeric = "value_labels" not in field
            if field.get("kind", parameter["kind"]) == "live" and numeric and "unit" not in field:
                out[1].append(f"{key}: no unit on the measured value {field['name']}")
            if field.get("kind", parameter["kind"]) == "live" and numeric and field.get("unit") is None \
                    and "unit" in field:
                out[2].append(f"{key}: no unit on the measured value {field['name']}")  # null: unit unknown
            if setting and state == "open" and numeric and not {"min", "max", "step"} <= set(field):
                out[2].append(f"{key}: no bounds on a setting the bridge writes")
        # a setting: a parameter of that kind, or one that has a field of that kind (the limits a module reports)
        settings = [f for f in parameter["fields"] if f.get("kind", parameter["kind"]) == "setting"]
        if settings and not parameter.get("vendor_codes") and not all(f.get("vendor_codes") for f in settings):
            out[3].append(f"{key}: no vendor_code")
    for group in document.get("groups", []):
        refer(f"group {group['id']}", group.get("parent"), sections["groups"])
        if "source" not in group:
            out[3].append(f"group {group['id']}: no source")
    for program in document.get("programs", []):
        refer(f"program {program['id']}", program.get("regulation"), sections["regulations"])
        refer(f"program {program['id']}", program.get("shared_with"), sections["programs"])
        for other in program.get("write", {}).get("siblings", []):
            refer(f"program {program['id']}", other, sections["regulations"])
        writable = writable or program["write_state"] == "open"
    catalogues = document.get("fault_catalogues", {})
    by_number: dict[str, tuple[list[dict[str, Any]], list[Any]]] = {}  # catalogue -> its entries, the no-fault values
    for block in document.get("faults", []):
        refer(f"faults {block['id']}", block["device"], sections["devices"])
        refer(f"faults {block['id']}", block.get("catalogue_ref"), catalogues)
        none = block.get("active", {}).get("no_fault_value")
        if not _is_number(none):
            continue  # an array of codes, or one value the descriptor does not say is a number
        if "catalogue" in block:
            name, entries = f"faults {block['id']}", block["catalogue"]
        elif block.get("catalogue_ref") in catalogues:
            name, entries = f"fault_catalogues {block['catalogue_ref']}", catalogues[block["catalogue_ref"]]
        else:
            continue  # leads nowhere: said above
        nones = by_number.setdefault(name, (entries, []))[1]
        if none not in nones:
            nones.append(none)
    # A pending fault given as a number names its catalogue entry by `value`: a reference like another. A shared
    # catalogue is reported once, whatever the number of blocks that read it.
    for name, (entries, nones) in by_number.items():
        codes: dict[Any, list[str]] = {}
        for entry in entries:
            if _is_number(entry.get("value")):
                codes.setdefault(entry["value"], []).append(entry["code"])
            else:
                out[1].append(f"{name}: no value on the fault {entry['code']}, read as a number")
        for value, named in codes.items():
            if len(named) > 1:
                out[1].append(f"{name}: value {value:g} used twice ({', '.join(named)})")
            if value in nones:
                out[1].append(f"{name}: the fault {named[0]} has the no-fault value {value:g}")
    limited = "write_limit" in document["bridge"] or all("write_limit" in r for r in document["regulations"])
    if writable and not limited:
        out[2].append("no write_limit")
    out[3] += [f"bridge: no {name}" for name in ("commit", "sidecar_sha256") if name not in document["bridge"]]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(document.get("status", {}).get("date", ""))):
        out[3].append("no dated status")
    return out


def _published(message: Message, circuits: Any) -> bool:
    """A message the reading loop puts in `<circuit>/state`: one ebusd reads or hears, at some period, that is
    neither a slot of a program nor a slot of a fault memory."""
    return (message.circuit in circuits and message.kind != "program_slot" and message.family != "fault_history"
            and message.reading_class is not None and (message.read or message.passive))


def setting_values(parameters: dict[str, Any], circuits: Any = None) -> list[tuple[str, str]]:
    """(parameter, field) of every value of kind `setting` a descriptor carries: its own kind, or that of its
    parameter."""
    return [(key, field["name"]) for key, parameter in parameters.items() for field in parameter["fields"]
            if field.get("kind", parameter["kind"]) == "setting"
            and (circuits is None or key.split("/", 1)[0] in circuits)]


def _definitions(model: Model, circuits: Any, slots: bool = False) -> dict[str, list[Any]]:
    """The write definitions ebusd would have loaded for these circuits: one for every setting the metadata
    proves writable, and, with `slots`, one for every slot of every program (otherwise those of the first
    heating program of `fs1`, as on an ebusd with older definitions). The registers are made up, but for the two
    of `test_bridge`: nothing here goes to a bus."""
    known = {d.name: d.id[2:6] for d in FakeEbusdClient().defs[CIRCUIT] if not d.name.startswith("HCProgram")}
    out: dict[str, list[Any]] = {"broadcast": FakeEbusdClient().defs["broadcast"]}
    for circuit in circuits:
        definitions = []
        for index, message in enumerate(m for m in model.messages.values() if m.circuit == circuit):
            register = f"{0x40 + index % 0x80:02x}{0x20 + index // 0x80:02x}"
            fld = single_setting(message)
            if fld is None:
                if slots and message.kind == "program_slot":
                    definitions.append(_slot_def(circuit, message.name, ADDRESSES[circuit], register))
                continue
            if fld.values:
                divisor = ";".join(f"{raw}={name}" for raw, name in sorted(fld.values.items(), key=lambda i: int(i[0])))
            else:
                divisor = "" if (fld.divisor or 1) == 1 else str(fld.divisor)
            if circuit == CIRCUIT:
                register = known.get(message.name, register)
            definitions.append(_wcrc_def(circuit, message.name, ADDRESSES[circuit], register, fld.type, divisor,
                                         fld.unit or ""))
        if circuit == CIRCUIT and not slots:
            definitions += _hc1_slot_defs()
        out[circuit] = definitions
    return out


class Bus(FakeEbusdClient):
    """The stand-in of `test_bridge` with the devices of `circuits` on the bus. It also keeps a written choice
    (value list), a negative number and a slot of any program, and notes the age up to which each read took a
    stored value (`read -m`)."""

    def __init__(self, circuits: Any = ALL, **more: Any) -> None:
        super().__init__(**more)
        self.circuits = tuple(circuits)
        self.ages: dict[tuple[str, str], int] = {}

    async def info(self) -> EbusdInfo:
        info = await super().info()
        addresses = {"31": BusAddress("31", "master", own=True)}
        for circuit in self.circuits:
            addresses[ADDRESSES[circuit]] = BusAddress(ADDRESSES[circuit], "slave", manufacturer="Kromschroeder",
                                                       ident="W")
        return EbusdInfo(version=info.version, signal=info.signal, addresses=addresses)

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if max_age:  # not the reads from the bus around a write
            self.ages[(circuit, name)] = max_age
        return await super().read(circuit, name, max_age)

    async def write_register(self, circuit: str, telegram: str, source: str | None) -> str:
        register = telegram[10:14]
        raw = int.from_bytes(bytes.fromhex(telegram[14:18]), "little")
        found = next((d for d in self.defs.get(circuit, []) if d.id[2:6] == register), None)
        if found is None or found.name.startswith("HCProgram"):
            return await super().write_register(circuit, telegram, source)
        self.writes.append((circuit, telegram, source))
        if len(found.fields) == 4:  # a slot of a program: end and start, a flag in bit 7 of each
            end, start = raw & 0xFF, raw >> 8
            self.values[(circuit, found.name)] = tuple(
                part for byte in (end, start)
                for part in (f"{(byte & 0x7F) // 4:02d}:{(byte & 0x7F) % 4 * 15:02d}",
                             "Disabled" if byte & 0x80 else "Enabled"))
            return "00"
        fld = found.fields[0]
        if "=" in fld.divisor_or_values:
            text = dict(pair.split("=", 1) for pair in fld.divisor_or_values.split(";"))[str(raw)]
        else:
            if fld.type == "SIN" and raw >= 0x8000:
                raw -= 0x10000
            divisor = int(fld.divisor_or_values or "1")
            text = f"{raw * -divisor if divisor < 0 else raw / divisor if divisor > 1 else raw:g}"
        self.values[(circuit, found.name)] = (text,)
        return "00"


async def _no_pause(delay: float, result: Any = None) -> Any:
    return result


class DescriptorCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        # The reading loop leaves the bus 50 ms after each read of a setting: some 600 of them on a whole
        # installation. Nothing here goes to a bus.
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _bridge(self, circuits: Any = ALL, *, full: bool = True, slots: bool = False,
                      stock_ebusd: bool = False,
                      **more: Any) -> tuple[Bus, FakePublisher, WeishauptEngine, MqttBridge]:
        """A bridge on a simulated bus where the devices of `circuits` answer. `full`: ebusd loaded the write
        definition of every provable setting of those circuits (and, with `slots`, of every slot of every
        program); otherwise only the few of `test_bridge`, as on an ebusd with older definitions.
        `stock_ebusd`: an ebusd that does not compute the run-time checksum."""
        config = Config(**{"base_topic": BASE, "writes_enabled": True, "installer_writes_enabled": True, **more})
        bus = Bus(circuits, stock_ebusd=stock_ebusd)
        if full:
            bus.defs = _definitions(Model.load(config.metadata_path), circuits, slots)
        engine = WeishauptEngine(config, client=bus)
        await engine.start()
        publisher = FakePublisher()
        return bus, publisher, engine, MqttBridge(config, engine, publisher)

    def _fill(self, bus: Bus, engine: WeishauptEngine, document: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Give the simulated bus a value for every message the reading loop publishes, and return what each
        field of each parameter must then read: a number of its own, an entry of its value list, or a text for a
        time. A writable setting starts at an end of its range (the upper one when another setting must stay
        below it), so that the write tests have room."""
        expected: dict[str, dict[str, Any]] = {}
        count = 0
        for message in engine.model.messages.values():
            if not _published(message, engine.present_circuits):
                continue
            parameter = document["parameters"][message.key]
            described = {f["name"]: f for f in parameter["fields"]}
            texts, values = [], {}
            for fld in message.fields:
                if not fld.shown:
                    texts.append("0")
                    continue
                field = described[fld.name]
                count += 1
                if fld.values:
                    value: Any = list(fld.values.values())[-1]
                    text = value
                elif fld.type in TEXTS:
                    value = text = TEXTS[fld.type]
                elif "min" in field and "max" in field:
                    upper = "above" in parameter.get("write", {}).get("linked_bounds", {})
                    value = field["max"] if upper else field["min"]
                    text = f"{value:g}"
                else:
                    value = 11 + count + (0.5 if (fld.divisor or 1) > 1 or fld.type == "D2C" else 0)
                    text = f"{value:g}"
                texts.append(text)
                values[fld.name] = value
            bus.values[(message.circuit, message.name)] = tuple(texts)
            expected[message.key] = values
        return expected

    def _value(self, publisher: FakePublisher, parameter: dict[str, Any]) -> Any:
        """The value of a parameter of one field, read as the descriptor says."""
        return resolve(publisher.last(parameter["read"]["topic"]), parameter["read"]["key"])

    async def _result(self, bridge: MqttBridge, publisher: FakePublisher, topic: str, payload: dict[str, Any],
                      result_topic: str = f"{BASE}/{CIRCUIT}/result") -> dict[str, Any]:
        before = len(publisher.all(result_topic))
        await bridge.handle_message(topic, json.dumps(payload))
        results = publisher.all(result_topic)
        self.assertEqual(len(results), before + 1, f"one result expected on {result_topic} for {topic}")
        return results[-1]

    # ---- the document ---------------------------------------------------------------------------------------

    async def test_descriptor_validates_the_json_schema(self) -> None:
        """With every device on the bus, with some of them only, and with none; with every write definition
        loaded and with a few."""
        cases = (ALL, (CIRCUIT,), ("ka", "bc1"), ("fs2", "em3"), ("bc2",), ("em2", "fs3", "bc1"))
        for circuits in cases:
            for full in (True, False):
                _, _, engine, _ = await self._bridge(circuits, full=full)
                document = json.loads(json.dumps(engine.descriptor()))  # as a client receives it
                self.assertEqual(_schema_errors(document), [], (circuits, full))
                self.assertEqual(level_problems(document)[1], [], (circuits, full))  # every reference leads somewhere
                self.assertEqual(level_problems(document)[2], [p for p in no_unit(document) if p.split("/")[0] in circuits],
                                 (circuits, full))  # the boilers' unitless values fail level 2 only
                engine.present_circuits.clear()  # and the document of a bus where nothing answers
                empty = engine.descriptor()
                self.assertEqual(_schema_errors(empty), [])
                self.assertEqual((empty["devices"], empty["regulations"], empty["parameters"]), ([], [], {}))
        _, _, engine, _ = await self._bridge()
        document = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual(len(document["regulations"]), 10)
        first = next(i for i, p in enumerate(document["programs"]) if p["id"] == "fs1/heating1")

        def broken(change: Any) -> list[str]:
            wrong = json.loads(json.dumps(document))
            change(wrong)
            return _schema_errors(wrong)

        # the schema does refuse a document that breaks the format
        setting, several = "fs1/RoomNormalTemp", "ka/Boiler1Status"
        self.assertTrue(broken(lambda d: d["regulations"][0].update(kind="boiler")))
        self.assertTrue(broken(lambda d: d["regulations"][0].update(label="Heating circuit 1")))
        self.assertTrue(broken(lambda d: d["bridge"].pop("version")))
        self.assertTrue(broken(lambda d: d["bridge"].pop("access_levels")))
        self.assertTrue(broken(lambda d: d["parameters"][setting]["write"].pop("key")))
        self.assertTrue(broken(lambda d: d["parameters"][setting]["read"].update(key="RoomNormalTemp")))  # no pointer
        self.assertTrue(broken(lambda d: d["parameters"][setting].pop("write_state")))  # a setting says its state
        self.assertTrue(broken(lambda d: d["parameters"][setting].pop("write")))  # an open one says where to write
        self.assertTrue(broken(lambda d: d["parameters"][setting]["write"].update(mqtt_level="readonly")))
        self.assertTrue(broken(lambda d: d["parameters"][several]["fields"][0].pop("key")))  # several fields: a key each
        self.assertTrue(broken(lambda d: d["parameters"]["fs1/HeatingCircuitType"].update(
            write=d["parameters"][setting]["write"])))  # a write binding on a setting of unknown state
        self.assertFalse(broken(lambda d: d["bridge"].pop("content_version")))  # optional
        # the age of what is read: a number, or null when it is not bounded; never a negative number or a text
        self.assertFalse(broken(lambda d: d["parameters"][setting]["read"].update(max_age_s=None)))
        self.assertFalse(broken(lambda d: d["parameters"][setting]["read"].pop("max_age_s")))
        self.assertTrue(broken(lambda d: d["parameters"][setting]["read"].update(max_age_s=-1)))
        self.assertTrue(broken(lambda d: d["parameters"][setting]["read"].update(max_age_s="unknown")))
        # a switch of its own, a scope: on a setting as on a program
        switch = [{"topic": "t", "key": "/writable"}]
        self.assertFalse(broken(lambda d: d["parameters"][setting]["write"].update(switches=switch)))
        self.assertTrue(broken(lambda d: d["parameters"][setting]["write"].update(switches=[{"topic": "t"}])))
        self.assertFalse(broken(lambda d: d["programs"][first]["write"].update(
            target="room", scope="siblings", siblings=[REGULATION], switches=switch)))
        self.assertTrue(broken(lambda d: d["programs"][first]["write"].update(scope="siblings")))  # which ones?
        self.assertTrue(broken(lambda d: d["parameters"][setting]["write"].update(scope="siblings")))
        # closed here without a command: no write binding to give
        self.assertFalse(broken(lambda d: d["parameters"]["fs1/ControlVariation"].pop("write")))
        self.assertFalse(broken(lambda d: d["parameters"]["fs1/RoomTemp"]["fields"][0].update(unit="")))
        # the shapes of the fourth round of decisions
        cascade = next(i for i, r in enumerate(document["regulations"]) if r["id"] == "cascade")
        manager = next(i for i, r in enumerate(document["regulations"]) if r["id"] == "manager_circuit")
        self.assertFalse(broken(lambda d: d["parameters"][several]["fields"][0].update(unit=None)))  # unit unknown
        self.assertTrue(broken(lambda d: d["parameters"][several]["fields"][0].update(unit=1)))  # a number is not
        # a point is a key or {parameter, field}; a bare string that is not a key is still allowed (a reference,
        # checked beside the schema), but an actuator needs a role, and setpoint_setting is never a field
        self.assertTrue(broken(lambda d: d["regulations"][manager]["loop"]["actuators"][0].pop("role")))
        self.assertFalse(broken(lambda d: d["regulations"][cascade]["loop"].update(
            setpoint={"parameter": "ka/HeatDemandTemp", "field": "value"})))
        self.assertTrue(broken(lambda d: d["regulations"][cascade]["loop"].update(
            setpoint_setting={"parameter": "ka/DHWSetpoint", "field": "value"})))  # Q8: a setting is a parameter
        # vendor_codes is a list of objects with a code; a bare string is refused
        self.assertTrue(broken(lambda d: d["parameters"][setting].update(vendor_codes="P112")))
        self.assertFalse(broken(lambda d: d["parameters"][setting].update(vendor_codes=[{"code": "P112"}])))
        # same_as and shared_with are points; heat_generator is a kind
        self.assertFalse(broken(lambda d: d["parameters"][setting].update(same_as="ka/RoomNormalTemp")))
        self.assertFalse(broken(lambda d: d["regulations"][0].update(kind="heat_generator")))
        self.assertTrue(broken(lambda d: d["regulations"][cascade]["loop"]["actuators"][0].update(role="valve")))
        # a fault block's active link may carry a no-fault value
        catalogue = [{"code": "F11", "label": {"en": "x"}}]
        active = {"topic": "t", "key": "/ErrorStatus", "no_fault_value": 0}
        self.assertFalse(broken(lambda d: d.update(
            faults=[{"id": "b", "device": "boiler1", "catalogue": catalogue, "active": active}])))
        # a catalogue entry may carry the number the equipment gives for its fault: a number, never a text
        for value, refused in ((11, False), (11.5, False), ("11", True), (None, True), (True, True)):
            numbered = [{"code": "F11", "value": value, "label": {"en": "x"}}]
            self.assertEqual(bool(broken(lambda d: d.update(
                faults=[{"id": "b", "device": "boiler1", "catalogue": numbered, "active": active}]))), refused, value)
            self.assertEqual(bool(broken(lambda d: d["fault_catalogues"]["wtc-gb-faults"][0].update(value=value))),
                             refused, value)

    async def test_examples_of_the_specification_are_valid_and_current(self) -> None:
        """Every whole document quoted in the specification validates the schema and names nothing it does not
        show, and the one of this bridge is what the bridge builds: the same devices, regulations, parameters
        and programs, word for word."""
        blocks = re.findall(r"```json\n(.*?)\n```", SPECIFICATION.read_text(encoding="utf-8"), flags=re.S)
        documents = [d for d in map(json.loads, blocks) if "schema" in d]
        self.assertEqual([d["bridge"]["name"] for d in documents], ["weishaupt2mqtt", "example-valve-bridge"])
        for document in documents:
            self.assertEqual(_schema_errors(document), [], document["bridge"]["name"])
            self.assertEqual(level_problems(document)[1], [], document["bridge"]["name"])
        _, _, engine, _ = await self._bridge(base_topic="weishaupt")
        built, quoted = json.loads(json.dumps(engine.descriptor())), documents[0]
        self.assertRegex(quoted["bridge"].pop("version"), r"^\d+\.\d+\.\d+$")  # that of the day it was quoted
        self.assertEqual(built["bridge"].pop("version"), __version__)
        for section in ("schema", "bridge", "languages", "status"):
            self.assertEqual(quoted[section], built[section], section)
        regulations = {r["id"]: r for r in built["regulations"]}
        self.assertGreater(len(quoted["regulations"]), 3)
        for regulation in quoted["regulations"]:  # trimmed to the parameters shown: the rest is the bridge's
            whole = regulations[regulation["id"]]
            for name, value in regulation.items():
                if name in ("watch", "parameters", "programs"):
                    self.assertLessEqual(set(value), set(whole[name]), (regulation["id"], name))
                else:
                    self.assertEqual(value, whole[name], (regulation["id"], name))
        self.assertGreater(len(quoted["parameters"]), 8)
        for key, parameter in quoted["parameters"].items():
            self.assertEqual(parameter, built["parameters"][key], key)
        for section in ("devices", "programs", "groups", "faults"):
            self.assertTrue(quoted[section], section)
            for entry in quoted[section]:
                self.assertIn(entry, built[section], section)
        for entry in quoted["fault_catalogues"]["wtc-gb-faults"]:  # the quoted catalogue is a trim of the built one
            self.assertIn(entry, built["fault_catalogues"]["wtc-gb-faults"])
        # the other example shows what this bridge has no use for
        other = documents[1]
        self.assertEqual(other["bridge"]["access_levels"], "advisory")
        self.assertEqual(other["programs"][0]["format"], "weekly_intervals_setpoints")
        self.assertIn("active", other["faults"][0])
        self.assertIn(other["faults"][0]["catalogue_ref"], other["fault_catalogues"])
        self.assertTrue(any(p.get("write", {}).get("scope") == "siblings" for p in other["parameters"].values()))
        # the room: a device without a regulation, with values of its own, that the writes name as their target
        owners = {r["device"] for r in other["regulations"]}
        room = next(d["id"] for d in other["devices"] if d["id"] not in owners)
        own = [p for p in other["parameters"].values() if p["device"] == room]
        self.assertTrue(own)
        self.assertFalse([p for p in own if "regulation" in p])
        writes = [p["write"] for p in other["parameters"].values() if "write" in p] + [other["programs"][0]["write"]]
        self.assertEqual({w["target"] for w in writes}, {room})
        self.assertEqual(other["programs"][0]["write"]["siblings"], [r["id"] for r in other["regulations"]])
        self.assertTrue(all("switches" in p["write"] for p in other["parameters"].values() if "write" in p))
        # a setting closed here for want of a command has no write binding
        self.assertTrue([p for p in other["parameters"].values()
                         if p.get("write_state") == "closed_here" and "write" not in p])
        # an age that is not bounded, a number without a dimension
        self.assertTrue(all(p["read"]["max_age_s"] is None for p in other["parameters"].values()))
        self.assertEqual(other["parameters"][f"{room}/open_windows"]["fields"][0]["unit"], "")
        # a write that reaches siblings names, in each of them, a parameter of the same name
        by_regulation = {r["id"]: {other["parameters"][k]["name"] for k in r["parameters"]}
                         for r in other["regulations"]}
        for parameter in other["parameters"].values():
            for sibling in parameter.get("write", {}).get("siblings", []):
                self.assertIn(parameter["name"], by_regulation[sibling])
        # no pointer of either example, nor of the whole document the bridge builds, indexes a list
        for document in (*documents, built):
            keys = [p["read"]["key"] for p in document["parameters"].values()]
            keys += [f["key"] for p in document["parameters"].values() for f in p["fields"] if "key" in f]
            self.assertFalse([key for key in keys if any(token.isdigit() for token in key.split("/"))])

    async def test_head_of_the_document(self) -> None:
        _, _, engine, _ = await self._bridge(max_writes_per_hour=12)
        document = engine.descriptor()
        self.assertEqual(document["schema"], 1)
        raw = engine.raw_metadata["definitions"]
        info = f"{BASE}/bridge/info"
        self.assertEqual(document["bridge"], {
            "name": "weishaupt2mqtt",
            "version": __version__,
            "content_version": raw["version"],
            "commit": raw["commit"],
            "sidecar_sha256": raw["sidecar_sha256"],
            "access_levels": "enforced",
            "write_limit": {"max_per_hour": 12, "min_interval_s": MIN_INTERVAL},  # the limit in force, not the default
            "write_switches": {
                "user": [{"topic": info, "key": "/writes/enabled"}],
                "installer": [{"topic": info, "key": "/writes/enabled"},
                              {"topic": info, "key": "/writes/installer_enabled"}],
            },
        })
        self.assertEqual(document["languages"], ["en", "fr"])
        devices = {d["id"]: d for d in document["devices"]}
        self.assertEqual(list(devices), ["boiler1", "boiler2", "manager", "module2", "module3", "room1", "room2",
                                         "room3", "system"])
        self.assertEqual(devices["room1"]["bus"]["circuits"], [{"circuit": CIRCUIT, "address": "35"}])
        self.assertEqual(devices["manager"]["bus"]["circuits"], [{"circuit": "ka", "address": "15"},
                                                                 {"circuit": "em1", "address": "50"}])
        for device in devices.values():
            self.assertEqual(set(device["label"]), {"en", "fr"}, device["id"])
            for circuit in device["bus"]["circuits"]:
                self.assertEqual(circuit["address"], {**ADDRESSES, "broadcast": "fe"}[circuit["circuit"]])
        _, _, engine, _ = await self._bridge((CIRCUIT,))
        document = engine.descriptor()
        self.assertEqual(document["bridge"]["write_limit"]["max_per_hour"], MAX_PER_HOUR)
        # a device is described only when its circuit answers; the broadcasts are heard as soon as one does
        self.assertEqual([d["id"] for d in document["devices"]], ["room1", "system"])

    async def test_regulations_and_what_they_name(self) -> None:
        _, _, engine, _ = await self._bridge()
        document = engine.descriptor()
        parameters = document["parameters"]
        groups = {g["id"]: g for g in document["groups"]}
        regulations = {r["id"]: r for r in document["regulations"]}
        self.assertEqual({key: (r["kind"], r["device"]) for key, r in regulations.items()}, {
            "boiler_1": ("heat_generator", "boiler1"), "boiler_2": ("heat_generator", "boiler2"),
            "cascade": ("cascade", "manager"), "dhw": ("dhw", "manager"),
            "manager_circuit": ("heating_circuit", "manager"),
            "module_circuit_2": ("heating_circuit", "module2"), "module_circuit_3": ("heating_circuit", "module3"),
            "heating_circuit_1": ("heating_circuit", "room1"), "heating_circuit_2": ("heating_circuit", "room2"),
            "heating_circuit_3": ("heating_circuit", "room3")})
        # a heating circuit, by its room unit: the setpoint in force is drawn, the normal room temperature is the
        # setting one changes; no module is mapped, so it steers nothing of its own
        for number in ("1", "2", "3"):
            regulation, fs = regulations[f"heating_circuit_{number}"], f"fs{number}"
            self.assertEqual(regulation["label"], {"en": f"Heating circuit {number}",
                                                   "fr": f"Circuit de chauffage {number}"})
            self.assertEqual(regulation["loop"], {"setpoint": f"{fs}/RoomSetpointTemp",
                                                  "setpoint_setting": f"{fs}/RoomNormalTemp",
                                                  "measured": f"{fs}/RoomTemp", "actuators": []})
            self.assertEqual(regulation["watch"], [f"{fs}/SupplyHCSetTemp", f"{fs}/HeatDemandTemp", f"{fs}/OutsideTemp"])
            self.assertEqual(regulation["programs"], [f"{fs}/heating1", f"{fs}/heating2", f"{fs}/heating3"])
            self.assertEqual(parameters[f"{fs}/RoomSetpointTemp"]["kind"], "live")
            self.assertEqual(len(regulation["parameters"]), 40 if number == "1" else 38)
        self.assertEqual(parameters["fs1/RoomNormalTemp"]["write_state"], "open")
        # the circuit a heating module drives: flow setpoint against flow temperature, both fields of the exchange
        # with the room unit; the pump and the two mixer outputs are its actuators, fields of the same exchange
        for number in ("2", "3"):
            regulation, em = regulations[f"module_circuit_{number}"], f"em{number}"
            self.assertEqual(regulation["loop"], {
                "setpoint": f"{em}/SupplyHCSetTemp", "setpoint_setting": None,  # direct reads of the module (cyclic)
                "measured": f"{em}/SupplyHCTemp",
                "actuators": [{"role": "pump", "parameter": f"{em}/HcMode", "field": "pump"},
                              {"role": "open", "parameter": f"{em}/HcMode", "field": "valveopening"},
                              {"role": "close", "parameter": f"{em}/HcMode", "field": "valveclosing"}]})
            self.assertEqual(regulation["watch"], [f"{em}/HcMode"])
            self.assertEqual(parameters[f"{em}/SupplyHCTemp"]["read"]["max_age_s"], 60)  # fresh, not the passive 3600
        # the manager's own circuit gives every point of its loop as a field of that exchange too
        own = regulations["manager_circuit"]
        self.assertEqual(own["loop"]["measured"], {"parameter": "em1/HcMode", "field": "supplyhctemp"})
        self.assertEqual(own["loop"]["setpoint"], {"parameter": "em1/HcMode", "field": "supplyhcsettemp"})
        self.assertEqual([a["role"] for a in own["loop"]["actuators"]], ["pump", "open", "close"])
        self.assertEqual(own["watch"], ["em1/HcMode"])
        self.assertIn("cadence_s", own)  # its measured value is a field of a message that is read
        self.assertEqual({key.split("/")[0] for key in own["parameters"]}, {"em1", "ka"})
        self.assertIn("ka/SupplyMaxTemp", own["parameters"])
        # the cascade: system setpoint against the de-couple sensor, by the modulation it asks of the burners;
        # it follows the status and the load of each boiler, and their flow and return temperatures
        cascade = regulations["cascade"]
        self.assertEqual(cascade["loop"], {"setpoint": "ka/HeatDemandTemp", "setpoint_setting": None,
                                           "measured": "ka/DeCoupleTemp",
                                           "actuators": [{"role": "modulation", "parameter": "ka/ModulationStatus"}]})
        self.assertEqual(cascade["watch"], ["ka/Boiler1Status", "ka/Boiler1Power", "ka/Boiler2Status",
                                            "ka/Boiler2Power", "ka/ErrorStatus", "ka/OutsideTemp", "bc1/SupplyTemp",
                                            "bc1/ReturnTemp", "bc2/SupplyTemp", "bc2/ReturnTemp"])
        self.assertEqual(parameters["bc1/SupplyTemp"]["device"], "boiler1")  # a value of another device
        self.assertIn("ka/BlockingTime", cascade["parameters"])
        # hot water is a loop: the setpoint in force, the setpoint one changes, the sensor; the pump of each
        # boiler is an actuator (its field `dhwpump`); its two programs
        dhw = regulations["dhw"]
        self.assertEqual(dhw["loop"], {"setpoint": "ka/DHWSetValue", "setpoint_setting": "ka/DHWSetpoint",
                                       "measured": "ka/DHWTemp",
                                       "actuators": [{"role": "pump", "parameter": "ka/Boiler1Status", "field": "dhwpump"},
                                                     {"role": "pump", "parameter": "ka/Boiler2Status", "field": "dhwpump"}]})
        self.assertEqual(dhw["watch"], ["ka/Boiler1Status", "ka/Boiler2Status"])
        self.assertEqual(dhw["programs"], ["em1/circulation", "em1/dhw"])
        self.assertEqual((parameters["ka/DHWSetpoint"]["write_state"], parameters["ka/DHWSetpoint"]["write"]["mqtt_level"]),
                         ("open", "user"))
        self.assertTrue(all(key.startswith("ka/") for key in dhw["parameters"]))
        # a boiler: its flow temperature, the flow temperature the manager asks of it (a field), and its burner
        # load as the modulation it is driven to (a field)
        for number in ("1", "2"):
            regulation, bc = regulations[f"boiler_{number}"], f"bc{number}"
            self.assertEqual(regulation["loop"], {
                "setpoint": {"parameter": f"{bc}/PowerDemand", "field": "heatdemandtemp"}, "setpoint_setting": None,
                "measured": f"{bc}/SupplyTemp",
                "actuators": [{"role": "modulation", "parameter": f"{bc}/Operation", "field": "load"}]})
            self.assertEqual(regulation["watch"], [f"{bc}/ReturnTemp", f"{bc}/PowerDemand", f"{bc}/Operation"])
            self.assertEqual(regulation["programs"], [])
        # the links between two names of one value, and to where a value is kept and changed
        self.assertEqual(parameters["em1/RoomNormalTemp"]["same_as"], "ka/RoomNormalTemp")
        self.assertEqual(parameters["em1/SupplyMaxTemp"]["same_as"], "ka/SupplyMaxTemp")
        self.assertNotIn("same_as", parameters["ka/RoomNormalTemp"])  # named on one side, the link holds both ways
        self.assertEqual(parameters["fs2/RoomSetbackTemp"]["shared_with"], "fs1/RoomSetbackTemp")
        self.assertEqual(parameters["fs2/RoomSetbackTemp"]["write_state"], "read_only")
        self.assertNotIn("same_as", parameters["fs1/RoomTemp"])  # a value named nowhere else has no link
        for key, regulation in regulations.items():
            self.assertEqual(len(set(regulation["parameters"])), len(regulation["parameters"]), key)
            self.assertEqual(regulation["faults"],
                             [f"{regulation['device']}/faults"] if regulation["device"].startswith("boiler")
                             else [], key)
            self.assertEqual("cadence_s" in regulation, regulation["loop"]["measured"] is not None, key)
            self.assertEqual({parameters[k]["device"] for k in regulation["parameters"]}, {regulation["device"]}, key)
            self.assertEqual(set(regulation["label"]), {"en", "fr"}, key)
        # each boiler names a block of faults; the block and its shared catalogue lead somewhere, and the bridge
        # publishes no active faults
        blocks = {b["id"]: b for b in document["faults"]}
        self.assertEqual(set(blocks), {"boiler1/faults", "boiler2/faults"})
        for number in ("1", "2"):
            block = blocks[f"boiler{number}/faults"]
            self.assertEqual((block["device"], block["catalogue_ref"]), (f"boiler{number}", "wtc-gb-faults"))
            self.assertEqual(block["history"], {"topic": f"{BASE}/bc{number}/faults"})
            self.assertNotIn("active", block)
        self.assertIn("wtc-gb-faults", document["fault_catalogues"])
        for key, parameter in parameters.items():
            self.assertEqual(set(groups[parameter["group"]]["label"]), set(document["languages"]), key)
            self.assertEqual(set(parameter["label"]), set(document["languages"]), key)
            owners = [r["id"] for r in regulations.values() if key in r["parameters"]]
            self.assertEqual(owners, [parameter["regulation"]] if "regulation" in parameter else [], key)
            self.assertEqual(parameter["device"], engine.model.messages[key].device, key)
        # every message the reading loop publishes is described, and nothing else
        self.assertEqual(set(parameters),
                         {m.key for m in engine.model.messages.values() if _published(m, engine.present_circuits)})
        self.assertFalse([key for key in parameters if engine.model.messages[key].kind == "program_slot"])
        self.assertNotIn("broadcast/Datetime", parameters)  # written only: it is in no state
        self.assertNotIn("regulation", parameters["broadcast/KaStatus"])
        # of no regulation: the counters and diagnostics of a device, and the settings of the manager that are of
        # no loop (the summer-time dates)
        free = [key for key, p in parameters.items() if "regulation" not in p]
        self.assertEqual(Counter(parameters[key]["kind"] for key in free),
                         {"diagnostic": 62, "counter": 20, "setting": 4, "state": 1})
        self.assertEqual([key for key in free if parameters[key]["kind"] == "setting"],
                         ["ka/SummerTimeStartDay", "ka/SummerTimeStartMonth", "ka/SummerTimeEndDay",
                          "ka/SummerTimeEndMonth"])

    async def test_a_regulation_follows_only_what_is_there(self) -> None:
        """With some devices only: a loop names no value of a device that does not answer, a program names no
        program of one, and a device without any circuit on the bus is not described."""
        _, _, engine, _ = await self._bridge(("ka", "bc2"))
        document = engine.descriptor()
        self.assertEqual([d["id"] for d in document["devices"]], ["boiler2", "manager", "system"])
        cascade = next(r for r in document["regulations"] if r["id"] == "cascade")
        self.assertEqual(cascade["watch"][-2:], ["bc2/SupplyTemp", "bc2/ReturnTemp"])
        self.assertFalse([key for key in cascade["watch"] if key.startswith("bc1/")])
        self.assertEqual([r["id"] for r in document["regulations"]], ["boiler_2", "cascade", "dhw", "manager_circuit"])
        # a loop none of whose circuits is read is not described, and its programs are those of no regulation
        engine.present_circuits.remove("ka")
        document = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual([r["id"] for r in document["regulations"]], ["boiler_2", "manager_circuit"])
        self.assertEqual([(p["id"], "regulation" in p) for p in document["programs"]],
                         [("em1/circulation", False), ("em1/dhw", False)])
        self.assertEqual((_schema_errors(document), level_problems(document)[1], level_problems(document)[2]),
                         ([], [], [p for p in no_unit(document) if p.startswith("bc2/")]))
        # room unit 2 reads its programs from the store of room unit 1: named when it is there, not otherwise
        _, _, engine, _ = await self._bridge(("fs2", "em3"))
        document = engine.descriptor()
        self.assertEqual([r["id"] for r in document["regulations"]], ["module_circuit_3", "heating_circuit_2"])
        programs = {p["id"]: p for p in document["programs"]}
        self.assertEqual({(p["write_state"], p["shared_with"]) for p in programs.values()}, {("read_only", None)})
        self.assertEqual(level_problems(document)[1], [])
        _, _, engine, _ = await self._bridge(("fs1", "fs2"))
        programs = {p["id"]: p for p in engine.descriptor()["programs"]}
        self.assertEqual(programs["fs2/heating1"]["shared_with"], "fs1/heating1")
        self.assertNotIn("write", programs["fs2/heating1"])

    async def test_module_of_a_room_unit_comes_from_the_configuration(self) -> None:
        """Which heating module drives the circuit of a room unit is a fact of the installation: the bridge
        assumes none, and takes it from its option `room_unit_modules`."""
        _, _, engine, _ = await self._bridge()
        plain = engine.descriptor()
        self.assertFalse([key for r in plain["regulations"] if r["id"].startswith("heating_circuit_")
                          for key in r["watch"] if not key.startswith("fs")])
        self.assertFalse([r for r in plain["regulations"] if r["id"].startswith("heating_circuit_")
                          and r["loop"]["actuators"]])  # no module mapped: the room unit steers nothing of its own
        _, _, engine, _ = await self._bridge(room_unit_modules={"fs1": "em1", "fs2": "em2"})
        document = json.loads(json.dumps(engine.descriptor()))
        regulations = {r["id"]: r for r in document["regulations"]}
        self.assertEqual(regulations["heating_circuit_2"]["watch"],
                         ["fs2/SupplyHCSetTemp", "fs2/HeatDemandTemp", "fs2/OutsideTemp", "em2/SupplyHCTemp",
                          "em2/HcMode"])
        # the circuit is now steered by the pump and the mixer of its module, fields of em2/HcMode
        self.assertEqual(regulations["heating_circuit_2"]["loop"]["actuators"],
                         [{"role": "pump", "parameter": "em2/HcMode", "field": "pump"},
                          {"role": "open", "parameter": "em2/HcMode", "field": "valveopening"},
                          {"role": "close", "parameter": "em2/HcMode", "field": "valveclosing"}])
        # the manager's own circuit module (em1) has no separate flow-temperature message to name
        self.assertEqual(regulations["heating_circuit_1"]["watch"][3:], ["em1/HcMode"])
        self.assertEqual(regulations["heating_circuit_1"]["loop"]["actuators"][0]["parameter"], "em1/HcMode")
        self.assertEqual(regulations["heating_circuit_3"]["watch"], next(
            r["watch"] for r in plain["regulations"] if r["id"] == "heating_circuit_3"))
        self.assertEqual(regulations["heating_circuit_3"]["loop"]["actuators"], [])  # fs3 not mapped
        self.assertEqual(document["parameters"]["em2/HcMode"]["device"], "module2")  # of another device
        self.assertEqual(_schema_errors(document), [])
        self.assertEqual((level_problems(document)[1], level_problems(document)[2]), ([], no_unit(document)))
        # nothing else of a heating circuit changes: only its watch and its actuators
        for other in (plain, document):
            for regulation in other["regulations"]:
                regulation.pop("watch")
                regulation["loop"].pop("actuators")
        self.assertEqual(plain, document)
        # a module that does not answer is not followed
        _, _, engine, _ = await self._bridge(("fs2",), room_unit_modules={"fs2": "em2"})
        only = engine.descriptor()["regulations"][0]
        self.assertEqual(only["watch"], ["fs2/SupplyHCSetTemp", "fs2/HeatDemandTemp", "fs2/OutsideTemp"])
        self.assertEqual(only["loop"]["actuators"], [])
        # the proposed site mapping: every heating circuit then steers a pump and a mixer, and the levels hold
        _, _, engine, _ = await self._bridge(room_unit_modules={"fs1": "em1", "fs2": "em2", "fs3": "em3"})
        document = json.loads(json.dumps(engine.descriptor()))
        heating = [r for r in document["regulations"] if r["id"].startswith("heating_circuit_")]
        self.assertEqual(len(heating), 3)
        for regulation in heating:
            self.assertEqual([a["role"] for a in regulation["loop"]["actuators"]], ["pump", "open", "close"])
        self.assertEqual((_schema_errors(document), level_problems(document)[1], level_problems(document)[2]),
                         ([], [], no_unit(document)))
        # the format cannot say two regulations are one circuit: the module and the room unit of fs2 both claim
        # the same em2/HcMode pump
        module2 = next(r for r in document["regulations"] if r["id"] == "module_circuit_2")
        pumps = [a for r in (module2, heating[1]) for a in r["loop"]["actuators"] if a["role"] == "pump"]
        self.assertEqual({(a["parameter"], a["field"]) for a in pumps}, {("em2/HcMode", "pump")})
        # the option, as the add-on and the environment give it
        self.assertEqual(Config().room_unit_modules, {})
        with tempfile.TemporaryDirectory() as folder:
            options = Path(folder) / "options.json"
            options.write_text(json.dumps({"room_unit_modules": "fs1=em1, fs2 = em2,,fs3"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(Config.from_sources(options).room_unit_modules, {"fs1": "em1", "fs2": "em2"})
            with mock.patch.dict(os.environ, {"ROOM_UNIT_MODULES": "fs3=em3"}, clear=True):
                self.assertEqual(Config.from_sources(options).room_unit_modules, {"fs3": "em3"})

    async def test_conformance_level(self) -> None:
        """Level 1 everywhere. Level 2 but for six values of the boilers the definitions give no unit (`unit:
        null`, unknown); without the boilers, level 2. Level 3 lacks the manual's code of most settings, and
        nothing else."""
        for full in (True, False):
            _, _, engine, _ = await self._bridge(full=full)
            document = json.loads(json.dumps(engine.descriptor()))
            if full:
                every = engine  # every device present: its `bridge/metadata` holds every message
            problems = level_problems(document)
            self.assertEqual(problems[1], [], full)
            self.assertEqual(problems[2], no_unit(document), full)
            settings = [key for key, p in document["parameters"].items() if p["kind"] == "setting"]
            self.assertEqual(len(settings), 162)
            coded = [key for key in settings if key.split("/")[1].startswith("InstallerParameters")]
            self.assertEqual(len(coded), 10)  # the parameters of the boilers: a code on each field
            reported = [key for key, p in document["parameters"].items() if p["kind"] != "setting"
                        and any(f.get("kind") == "setting" for f in p["fields"])]
            self.assertEqual(reported, ["em1/HcMode", "em2/HcMode", "em3/HcMode"])  # the limits a module reports
            self.assertEqual(problems[3], [f"{key}: no vendor_code" for key in document["parameters"]
                                           if key in settings + reported and key not in coded], full)
            self.assertEqual(len(problems[3]), 155)
        for circuits in ((CIRCUIT,), ("ka", "em2", "em3", "fs1", "fs2", "fs3")):
            _, _, engine, _ = await self._bridge(circuits)
            problems = level_problems(json.loads(json.dumps(engine.descriptor())))
            self.assertEqual((problems[1], problems[2]), ([], []), circuits)
        # the values of kind `setting`: those of the metadata the bridge publishes with `bridge/metadata`, but the
        # three fields of the date and time broadcast, which is written only and is in no state
        values = setting_values(document["parameters"])
        metadata = [(key, f["name"]) for key, m in every.filtered_metadata()["messages"].items()
                    if m["kind"] != "program_slot" for f in m["fields"]
                    if not f.get("skip") and not f.get("guard") and f.get("kind", m["kind"]) == "setting"]
        self.assertEqual((len(values), len(metadata)), (195, 198))
        self.assertEqual(sorted(set(metadata) - set(values)),
                         [("broadcast/Datetime", "date"), ("broadcast/Datetime", "outsidetemp"),
                          ("broadcast/Datetime", "time")])
        self.assertEqual(set(values) - set(metadata), set())
        self.assertEqual(Counter(key.split("/")[0] for key, _ in values),
                         {"bc1": 17, "bc2": 17, "ka": 34, "em1": 11, "em2": 13, "em3": 13, "fs1": 30, "fs2": 30,
                          "fs3": 30})
        # the check does see what breaks a level: a reference that leads nowhere, an identifier used twice,
        # a writable setting without bounds, a group without a label
        _, _, engine, _ = await self._bridge((CIRCUIT,))
        document = json.loads(json.dumps(engine.descriptor()))
        document["regulations"][0]["watch"].append("fs1/NoSuchValue")
        document["devices"].append(dict(document["devices"][0]))
        document["parameters"]["fs1/RoomNormalTemp"]["fields"][0].pop("max")
        document["groups"] = [g for g in document["groups"] if g["id"] != "room/info"]
        problems = level_problems(document)
        self.assertEqual(problems[1], ["devices: identifier room1 used twice",
                                       "regulation heating_circuit_1: fs1/NoSuchValue leads nowhere"])
        self.assertIn("fs1/RoomNormalTemp: no bounds on a setting the bridge writes", problems[2])
        self.assertIn("fs1/RoomTemp: group room/info has no label", problems[2])
        # a measured number says its unit, three ways: a unit, "" (no dimension, level 2 too), null (unknown,
        # level 2 fails), and no key at all fails level 1
        measured = {key: field for key, p in document["parameters"].items() if key.startswith("fs1/")
                    for field in p["fields"] if field.get("kind", p["kind"]) == "live" and "value_labels" not in field}
        self.assertEqual(len(measured), 10)
        self.assertEqual({field["unit"] for field in measured.values()}, {"°C"})
        outside = document["parameters"]["fs1/OutsideTemp"]["fields"][0]
        problem = "fs1/OutsideTemp: no unit on the measured value value"
        outside["unit"] = ""
        self.assertNotIn(problem, level_problems(document)[1] + level_problems(document)[2])
        outside["unit"] = None  # unknown: passes level 1, fails level 2
        self.assertNotIn(problem, level_problems(document)[1])
        self.assertIn(problem, level_problems(document)[2])
        del outside["unit"]
        self.assertIn(problem, level_problems(document)[1])
        outside["unit"] = "°C"
        # the nine settings of the room unit without bounds are none the bridge writes
        unbounded = [key for key, p in document["parameters"].items() if p["kind"] == "setting"
                     and "value_labels" not in p["fields"][0] and "max" not in p["fields"][0]
                     and key != "fs1/RoomNormalTemp"]
        self.assertEqual(len(unbounded), 9)
        self.assertFalse([key for key in unbounded if document["parameters"][key]["write_state"] == "open"])

    async def test_value_labels_are_keyed_by_what_the_state_publishes(self) -> None:
        _, _, engine, _ = await self._bridge()
        document = engine.descriptor()
        seen = 0
        for key, parameter in document["parameters"].items():
            message = engine.model.messages[key]
            for field in parameter["fields"]:
                source = message.field(field["name"])
                if not source.values:
                    self.assertNotIn("value_labels", field, key)
                    continue
                seen += 1
                self.assertEqual(list(field["value_labels"]), list(source.values.values()), key)  # ebusd names
                self.assertFalse(set(field["value_labels"]) & set(source.values), key)  # never the raw codes
                for raw, name in source.values.items():
                    self.assertEqual(field["value_labels"][name], source.value_labels[raw], key)
        self.assertGreater(seen, 80)
        # a pump is published `on` or `off`, not as a JSON boolean
        pump = next(f for f in document["parameters"]["ka/Boiler1Status"]["fields"] if f["name"] == "dhwpump")
        self.assertEqual(list(pump["value_labels"]), ["off", "on"])

    async def test_vendor_code_is_taken_out_of_the_label(self) -> None:
        model = Model.load(Config().metadata_path)
        code, label = descriptor.split_vendor_code(model.messages["bc1/SupplyTemp"].label)
        self.assertEqual(code, "i35")
        self.assertEqual(label["fr"], "Température de départ")
        self.assertFalse(any(text.endswith(")") for text in label.values()))
        plain = {"en": "Normal room temperature", "fr": "Température ambiante normale"}
        self.assertEqual(descriptor.split_vendor_code(plain), (None, plain))
        mixed = {"en": "Flow temperature (i35)", "fr": "Température de départ"}  # a code in one language only
        self.assertEqual(descriptor.split_vendor_code(mixed), (None, mixed))
        _, _, engine, _ = await self._bridge()
        parameters = engine.descriptor()["parameters"]
        for key, parameter in parameters.items():
            self.assertIn("vendor_codes", parameter, key)  # a list, empty when none is known
            for label in (parameter["label"], *(f["label"] for f in parameter["fields"] if "label" in f)):
                self.assertFalse(any(re.search(r"\([iP]\d+\)$", text) for text in label.values()), key)
        # a code written in a label is taken out of it, carried as one entry without a source
        self.assertEqual(parameters["bc1/SupplyTemp"]["vendor_codes"], [{"code": "i35"}])
        self.assertEqual(parameters["bc2/ReturnTemp"]["label"]["en"], "Return temperature")
        # a parameter of several fields has a code per field
        several = parameters["bc1/InstallerParameters1"]
        self.assertEqual(several["vendor_codes"], [])
        field = next(f for f in several["fields"] if f["name"] == "supplymaxtemp")
        self.assertEqual(field, {"name": "supplymaxtemp", "key": "/InstallerParameters1/supplymaxtemp",
                                 "label": {"en": "Maximum flow temperature", "fr": "Température de départ maximale"},
                                 "vendor_codes": [{"code": "P31"}], "type": "UCH", "unit": "°C"})
        self.assertEqual([f["vendor_codes"] for f in several["fields"]],
                         [[{"code": c}] for c in ("P31", "P30", "P18", "P70", "P35")])
        # a message of one value besides its check byte: the code of that value is the code of the parameter
        self.assertEqual(parameters["bc1/InstallerParameters5"]["vendor_codes"], [{"code": "P12"}])
        self.assertEqual(parameters["bc1/InstallerParameters5"]["fields"], [{"name": "boileraddress", "type": "UCH"}])

    async def test_vendor_codes_of_the_metadata_are_carried(self) -> None:
        """From definitions 1.4.1 on the metadata gives the code of the manual of most values, each with its
        source: the descriptor carries them, on the parameter or on the field, and level 3 is then short of a few
        settings only. A value named in two manuals carries both codes."""
        _, _, engine, _ = await self._bridge(metadata_path=METADATA_2)
        document = json.loads(json.dumps(engine.descriptor()))
        parameters = document["parameters"]
        normal = parameters["fs1/RoomNormalTemp"]["vendor_codes"]
        self.assertEqual([c["code"] for c in normal], ["P112"])
        self.assertTrue(all("source" in c for c in normal))  # the metadata codes carry their source
        self.assertEqual([c["code"] for c in parameters["ka/BlockingTime"]["vendor_codes"]],
                         [c["code"] for c in engine.raw_metadata["messages"]["ka/BlockingTime"]["vendor_codes"]])
        # named in the manual of the manager and on the display of a room unit: both codes, in that order
        self.assertEqual(len(engine.raw_metadata["messages"]["ka/HeatDemandTemp"]["vendor_codes"]), 2)
        self.assertEqual([c["code"] for c in parameters["ka/HeatDemandTemp"]["vendor_codes"]], ["602", "P337"])
        load = next(f for f in parameters["bc1/Operation"]["fields"] if f["name"] == "load")
        self.assertEqual([c["code"] for c in load["vendor_codes"]], ["i11"])
        self.assertEqual(_schema_errors(document), [])
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], no_unit(document)))
        values = setting_values(parameters)
        coded = [(key, name) for key, name in values if parameters[key]["vendor_codes"] or next(
            f for f in parameters[key]["fields"] if f["name"] == name).get("vendor_codes")]
        self.assertEqual((len(values), len(coded)), (200, 171))
        self.assertEqual(len(problems[3]), 23)
        self.assertTrue(all(problem.endswith(": no vendor_code") for problem in problems[3]))

    async def test_level_3_lacks_only_what_the_definitions_leave_open(self) -> None:
        """With the definitions 3.4.0 and every device of a cascade with three heating circuits on the bus, level 3
        lacks the code of 23 settings, and of no other value. The bridge takes every code from the metadata and
        adds none: 19 of the 23 are listed in `open.vendor_codes` of the metadata (a code is expected, not
        established: a screen was not read, or the manual's number does not fit), the 4 others are numbered in no
        menu of the manuals (`NO_MANUAL_NUMBER`). A release of the definitions that settles one of them is what
        moves this list."""
        _, _, engine, _ = await self._bridge(metadata_path=METADATA_3_4)
        document = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual(document["bridge"]["content_version"], "3.4.0")
        problems = level_problems(document)
        self.assertEqual((_schema_errors(document), problems[1], problems[2]), ([], [], []))
        lacking = [problem.removesuffix(": no vendor_code") for problem in problems[3]]
        self.assertEqual(len(lacking), 23)
        self.assertTrue(all(problem.endswith(": no vendor_code") for problem in problems[3]))
        left_open = set(engine.raw_metadata["open"]["vendor_codes"])
        self.assertEqual(sorted(key for key in lacking if key not in left_open), sorted(NO_MANUAL_NUMBER))
        self.assertEqual(len([key for key in lacking if key in left_open]), 19)
        # the circuits of the 23: the manager, its own circuit, the two modules and the three room units
        self.assertEqual(Counter(key.split("/")[0] for key in lacking),
                         {"ka": 1, "em1": 2, "em2": 4, "em3": 4, "fs1": 4, "fs2": 4, "fs3": 4})
        # every code the metadata gives a published parameter is carried as it is (a message the metadata gives no
        # code may still carry the one written at the end of its label, `(P12)`)
        messages = engine.raw_metadata["messages"]
        for key, parameter in document["parameters"].items():
            if messages.get(key, {}).get("vendor_codes"):
                self.assertEqual([c["code"] for c in parameter["vendor_codes"]],
                                 [c["code"] for c in messages[key]["vendor_codes"]], key)

    def _metadata_with_boiler_units(self) -> Path:
        """The 2.0.0 metadata carrying the six boiler units as the definitions 2.2.0 write them (`BOILER_UNITS`),
        under the version 2.2.0: the six units alone, on a document that otherwise does not move. The file of the
        release itself (`METADATA_2_2`) also carries what 2.1.x added; the next test reads it."""
        raw = json.loads(METADATA_2.read_text(encoding="utf-8"))
        raw["definitions"]["version"] = ".".join(map(str, BOILER_UNITS_SINCE))
        for circuit in ("bc1", "bc2"):
            for (message, name), unit in BOILER_UNITS.items():
                field = next(f for f in raw["messages"][f"{circuit}/{message}"]["fields"] if f["name"] == name)
                self.assertNotIn("unit", field)  # the stand-in adds a unit, it replaces none
                field["unit"] = unit
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "metadata-with-boiler-units.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return path

    async def test_the_boilers_reach_level_2_once_the_definitions_give_their_units(self) -> None:
        """Definitions 2.2.0 give a unit to the ionisation signal (µA) and to the two fan speeds (1/s) of each
        boiler. The descriptor has no table of units: it takes each one from the metadata, so `unit: null` becomes
        the unit, the boilers miss nothing at level 2 any more, and nothing else of the document moves."""
        _, _, engine, _ = await self._bridge(metadata_path=METADATA_2)
        before = json.loads(json.dumps(engine.descriptor()))
        _, _, engine, _ = await self._bridge(metadata_path=self._metadata_with_boiler_units())
        after = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual((level_problems(before)[1], level_problems(before)[2]), ([], NO_UNIT))
        self.assertEqual((no_unit(before), no_unit(after)), (NO_UNIT, []))
        self.assertEqual((_schema_errors(after), level_problems(after)[1], level_problems(after)[2]), ([], [], []))
        # level 3 misses what it missed before, and none of it is on a boiler
        self.assertEqual(level_problems(after)[3], level_problems(before)[3])
        self.assertFalse([problem for problem in level_problems(after)[3] if problem.startswith(("bc1/", "bc2/"))])
        for document, units in ((before, dict.fromkeys(BOILER_UNITS)), (after, BOILER_UNITS)):
            for circuit in ("bc1", "bc2"):
                for (message, name), unit in units.items():
                    field = next(f for f in document["parameters"][f"{circuit}/{message}"]["fields"]
                                 if f["name"] == name)
                    self.assertEqual(field["unit"], unit, (circuit, message, name))
                    field["unit"] = None
            document["bridge"]["content_version"] = None
        self.assertEqual(before, after)  # the six units and the version of the definitions apart, the same document

    async def test_the_metadata_of_the_release_2_2_0(self) -> None:
        """The metadata file of the release weishaupt-2.2.0 as published: the document validates the schema, misses
        nothing at levels 1 and 2, gives the six boiler fields their unit, and misses nothing on a boiler at level 3."""
        _, _, engine, _ = await self._bridge(metadata_path=METADATA_2_2)
        document = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual(document["bridge"]["content_version"], "2.2.0")
        self.assertEqual(no_unit(document), [])
        problems = level_problems(document)
        self.assertEqual((_schema_errors(document), problems[1], problems[2]), ([], [], []))
        self.assertFalse([problem for problem in problems[3] if problem.startswith(("bc1/", "bc2/"))])
        for circuit in ("bc1", "bc2"):
            for (message, name), unit in BOILER_UNITS.items():
                field = next(f for f in document["parameters"][f"{circuit}/{message}"]["fields"] if f["name"] == name)
                self.assertEqual(field["unit"], unit, (circuit, message, name))

    async def test_reading_period_and_age_are_those_of_the_reading_loop(self) -> None:
        for intervals in ({}, {"poll_passive_interval": 20.0, "poll_cyclic_interval": 50.0,
                               "poll_program_interval": 900.0, "program_cache_age": 7200}):
            bus, _, engine, bridge = await self._bridge(**intervals)
            config, document = engine.config, engine.descriptor()
            self._fill(bus, engine, document)

            def period(interval: float) -> float:
                """Seconds from one pass that reads this class to the next, counted on `MqttBridge._due`."""
                for tick in range(1, 100000):
                    bridge.tick = tick
                    if bridge._due(interval):
                        return tick * config.poll_passive_interval
                raise AssertionError("never due")

            by_class = {"passive": period(config.poll_passive_interval), "cyclic": period(config.poll_cyclic_interval),
                        "on_demand": period(config.poll_program_interval)}
            bridge.tick = 0
            await bridge.poll_pass()  # every class is read: the bus notes the age each read accepted
            classes = Counter()
            for key, parameter in document["parameters"].items():
                poll = engine.model.messages[key].reading_class
                classes[poll] += 1
                circuit = key.split("/")[0]
                self.assertEqual(parameter["read"]["cadence_s"], by_class[poll], key)
                self.assertEqual(parameter["read"]["max_age_s"], bus.ages[(circuit, parameter["name"])], key)
            self.assertEqual(set(classes), {"passive", "cyclic", "on_demand"})
            self.assertEqual(classes["passive"], 13)  # what ebusd hears: the status of the boilers, the exchanges
            for regulation in document["regulations"]:
                spot = regulation["loop"]["measured"]  # a parameter key, or {parameter, field}
                if spot:
                    key = spot["parameter"] if isinstance(spot, dict) else spot
                    measured = document["parameters"][key]
                    self.assertEqual(regulation["cadence_s"], measured["read"]["cadence_s"], regulation["id"])
                    # the manager's own circuit reads its measured value from the passive exchange; every other
                    # loop reads it directly, at the cyclic period
                    expected = by_class["passive"] if regulation["id"] == "manager_circuit" else by_class["cyclic"]
                    self.assertEqual(regulation["cadence_s"], expected, regulation["id"])
            for program in document["programs"]:
                circuit = program["id"].split("/")[0]
                self.assertEqual(program["read"]["cadence_s"], by_class["on_demand"], program["id"])
                slot = engine.model.groups[program["id"]].members[0].split("/", 1)[1]
                self.assertEqual(program["read"]["max_age_s"], bus.ages[(circuit, slot)], program["id"])
        self.assertEqual(by_class, {"passive": 20.0, "cyclic": 40.0, "on_demand": 900.0})  # 50 s is two passes of 20 s
        self.assertEqual(document["parameters"]["fs1/RoomTemp"]["read"],
                         {"topic": f"{BASE}/fs1/state", "key": "/RoomTemp", "cadence_s": 40, "max_age_s": 50})
        self.assertEqual(document["parameters"]["ka/Boiler1Status"]["read"],
                         {"topic": f"{BASE}/ka/state", "key": "/Boiler1Status", "cadence_s": 20, "max_age_s": 3600})
        self.assertEqual(document["programs"][0]["read"]["max_age_s"], 7200)

    # ---- read bindings --------------------------------------------------------------------------------------

    async def test_read_bindings_find_the_value_in_the_published_state(self) -> None:
        """Every parameter of every device, and every field of a message of several values, at its pointer."""
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        expected = self._fill(bus, engine, document)
        await bridge.poll_pass()  # the first pass reads every class
        self.assertEqual(set(expected), set(document["parameters"]))
        several, fields_read = 0, 0
        for key, parameter in document["parameters"].items():
            read, fields = parameter["read"], parameter["fields"]
            self.assertEqual(read["topic"], f"{BASE}/{key.split('/')[0]}/state", key)
            state = publisher.last(read["topic"])
            whole = resolve(state, read["key"])
            self.assertIsNot(whole, MISSING, key)
            if len(fields) == 1:
                self.assertNotIn("key", fields[0], key)
                self.assertNotIsInstance(whole, dict, key)  # one field: the pointer of the parameter is the value
                values = {fields[0]["name"]: whole}
            else:
                several += 1
                self.assertEqual(len({field["key"] for field in fields}), len(fields), key)
                values = {field["name"]: resolve(state, field["key"]) for field in fields}  # each at its own pointer
                self.assertEqual(whole, values, key)  # and the pointer of the parameter is the object that holds them
            self.assertEqual(values, expected[key], key)
            for field in fields:
                fields_read += 1
                if "value_labels" in field:
                    self.assertIn(values[field["name"]], field["value_labels"], key)
                elif field["type"] in TEXTS:
                    self.assertIsInstance(values[field["name"]], str, key)
                else:
                    self.assertIsInstance(values[field["name"]], (int, float), key)
        self.assertEqual((len(document["parameters"]), several, fields_read), (313, 45, 521))  # 0.4.3: bc1/bc2 BurnerServiceHours (counter, no class) read hourly
        # nothing is published in a state that the descriptor does not describe, but the time of the last change
        # and the date and time broadcast, should ebusd answer a read of it
        for circuit in engine.present_circuits:
            described = {p["name"] for key, p in document["parameters"].items() if key.split("/")[0] == circuit}
            self.assertEqual(set(publisher.last(f"{BASE}/{circuit}/state")) - described - {"_updated", "Datetime"},
                             set(), circuit)
        # what a client of the cascade and of the boilers reads: the load and the state of each boiler, the hot
        # water pump, the flow and return temperatures; the pump, the mixer and the flow temperature of a module
        status = {f["name"]: f for f in document["parameters"]["ka/Boiler2Status"]["fields"]}
        self.assertEqual((status["load"]["key"], status["load"]["unit"], status["load"].get("kind")),
                         ("/Boiler2Status/load", "%", "live"))
        self.assertEqual(status["dhwpump"]["key"], "/Boiler2Status/dhwpump")
        self.assertEqual(resolve(publisher.last(f"{BASE}/ka/state"), status["dhwpump"]["key"]), "on")
        self.assertEqual(status["operatingphase"]["label"]["en"], "Operating phase")
        self.assertEqual(status["status1"]["kind"], "diagnostic")
        for key in ("bc1/SupplyTemp", "bc1/ReturnTemp", "bc2/SupplyTemp", "bc2/ReturnTemp", "em2/SupplyHCTemp"):
            self.assertEqual((document["parameters"][key]["kind"], document["parameters"][key]["fields"][0]["unit"]),
                             ("live", "°C"), key)
        exchange = {f["name"]: f for f in document["parameters"]["em3/HcMode"]["fields"]}
        self.assertEqual([exchange[name]["key"] for name in ("pump", "valveopening", "valveclosing", "supplyhctemp")],
                         ["/HcMode/pump", "/HcMode/valveopening", "/HcMode/valveclosing", "/HcMode/supplyhctemp"])
        self.assertEqual(exchange["supplyhcmaxtemp"]["kind"], "setting")  # a setting the module reports, read-only
        self.assertNotIn("write_state", document["parameters"]["em3/HcMode"])
        # every value was told apart: no two numbers without a range are the same
        free = [value for key, values in expected.items() for name, value in values.items()
                if not isinstance(value, str) and not any(f["name"] == name and "min" in f
                                                          for f in document["parameters"][key]["fields"])]
        self.assertEqual(len(free), len(set(free)))
        self.assertGreater(len(free), 300)
        # a sensor that is not fitted reads null, never the replacement value of the bus: alone, or as a field
        bus.values[(CIRCUIT, "OutsideMixedTemp")] = ("-100.0",)
        answer = list(bus.values[("em2", "HcMode")])
        answer[next(f.index for f in engine.model.messages["em2/HcMode"].fields if f.name == "outsidetemp")] = "-100.0"
        bus.values[("em2", "HcMode")] = tuple(answer)
        bridge.tick = 0
        await bridge.poll_pass()
        self.assertIsNone(self._value(publisher, document["parameters"]["fs1/OutsideMixedTemp"]))
        outside = next(f for f in document["parameters"]["em2/HcMode"]["fields"] if f["name"] == "outsidetemp")
        self.assertIsNone(resolve(publisher.last(f"{BASE}/em2/state"), outside["key"]))
        # and a value the bus never gave has no key in the state: the pointer leads nowhere, the value is unknown
        del bus.values[(CIRCUIT, "RoomTemp")]
        del bus.values[("ka", "Boiler1Status")]
        publisher = FakePublisher()
        bridge = MqttBridge(engine.config, engine, publisher)
        engine.states.clear()
        await bridge.poll_pass()
        self.assertIs(self._value(publisher, document["parameters"]["fs1/RoomTemp"]), MISSING)
        load = next(f for f in document["parameters"]["ka/Boiler1Status"]["fields"] if f["name"] == "load")
        self.assertIs(resolve(publisher.last(f"{BASE}/ka/state"), load["key"]), MISSING)

    async def test_a_pointer_is_the_dotted_key_of_a_flattened_state(self) -> None:
        """A collector that flattens the messages of a state into dotted keys (`Boiler1Status.load`) finds the
        value of a field at its pointer without the leading `/` and with dots for the others. That holds because
        no message or field name of the definitions has a dot, a slash or a tilde, and no value is a list."""
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        expected = self._fill(bus, engine, document)
        await bridge.poll_pass()
        flat = {circuit: flatten(publisher.last(f"{BASE}/{circuit}/state")) for circuit in engine.present_circuits}
        keys = 0
        for key, parameter in document["parameters"].items():
            circuit = key.split("/")[0]
            self.assertEqual(parameter["read"]["topic"], f"{BASE}/{circuit}/state")
            for field in parameter["fields"]:
                pointer = field.get("key", parameter["read"]["key"])
                self.assertNotRegex(pointer, r"[.~]", key)  # nothing to escape, and no dot to mistake for a level
                self.assertNotIn("/", parameter["name"] + field["name"], key)
                self.assertEqual(flat[circuit][dotted(pointer)], expected[key][field["name"]], (key, pointer))
                keys += 1
        self.assertEqual(dotted("/Boiler1Status/load"), "Boiler1Status.load")
        self.assertEqual(dotted("/RoomTemp"), "RoomTemp")
        self.assertEqual(keys, 521)
        # and every key such a collector keeps is one the descriptor describes, but the time of the last change
        for circuit, state in flat.items():
            described = {dotted(f.get("key", p["read"]["key"])) for key, p in document["parameters"].items()
                         if key.split("/")[0] == circuit for f in p["fields"]}
            self.assertEqual({k for k in state if not k.startswith("Datetime.")} - described, {"_updated"}, circuit)
        self.assertFalse([value for state in flat.values() for value in state.values() if isinstance(value, list)])

    async def test_program_bindings_read_and_write_the_week(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        for slot in (1, 2, 3):
            bus.values[(CIRCUIT, f"HCProgram1Tue{slot}")] = UNUSED_SLOT
        document = engine.descriptor()
        await bridge.poll_pass()
        programs = {p["id"]: p for p in document["programs"]}
        self.assertEqual(set(programs), {g.key for g in engine.model.groups.values() if g.family == "program"})
        self.assertEqual(len(programs), 17)
        regulations = {r["id"]: r for r in document["regulations"]}
        retained = {topic: retain for topic, _, retain in publisher.messages}
        for key, program in programs.items():
            circuit, name = key.split("/")
            self.assertEqual(program["read"]["topic"], f"{BASE}/{circuit}/program/{name}", key)
            self.assertEqual(program["format"], "weekly_intervals", key)
            self.assertTrue(retained[program["read"]["topic"]], key)  # a retained topic, not a request and its answer
            self.assertNotIn("key", program["read"], key)
            payload = publisher.last(program["read"]["topic"])
            self.assertEqual(list(payload["days"]), [str(day) for day in range(1, 8)], key)
            for day in payload["days"].values():
                self.assertTrue(all(INTERVAL.match(part) for part in day), key)
            self.assertNotIn("writable", program, key)  # the boolean stays in the payload of the program topic
            self.assertEqual(payload["writable"], program["write_state"] == "open", key)
            self.assertEqual(payload["shared_with"], program["shared_with"], key)
            # open, or closed here with the binding the write would take; none for one kept by another device
            self.assertEqual("write" in program, program["write_state"] != "read_only", key)
            self.assertEqual("regulation" in program, not program["stored_only"], key)
            if "regulation" in program:
                self.assertIn(key, regulations[program["regulation"]]["programs"], key)
        self.assertEqual({k: p["regulation"] for k, p in programs.items() if "regulation" in p}, {
            **{f"fs{n}/heating{i}": f"heating_circuit_{n}" for n in (1, 2, 3) for i in (1, 2, 3)},
            "em1/dhw": "dhw", "em1/circulation": "dhw"})
        self.assertEqual(publisher.last(programs["fs1/heating1"]["read"]["topic"])["days"]["1"], ["06:30-18:00"])
        self.assertEqual({k for k, p in programs.items() if p["stored_only"]},
                         {f"fs{n}/{name}" for n in (1, 2, 3) for name in ("dhw_stored", "circulation_stored")})
        # ebusd loaded the write definitions of the slots of one program; room unit 2 reads its five from the
        # store of room unit 1
        self.assertEqual({k: p["write_state"] for k, p in programs.items() if p["write_state"] != "closed_here"},
                         {"fs1/heating1": "open", **{k: "read_only" for k in programs if k.startswith("fs2/")}})
        self.assertEqual({k: p["shared_with"] for k, p in programs.items() if p["shared_with"]},
                         {k: k.replace("fs2/", "fs1/") for k in programs if k.startswith("fs2/")})

        # open: the week is written on `write.topic`, answered on `result_topic`, read back on `read.topic`
        program = programs["fs1/heating1"]
        write = program["write"]
        self.assertEqual(write["mqtt_level"], "user")
        result = await self._result(bridge, publisher, write["topic"], {"days": {"2": ["07:00-09:00"]}},
                                    write["result_topic"])
        self.assertEqual(result["status"], "ok", result)
        days = publisher.last(program["read"]["topic"])["days"]
        self.assertEqual(days["2"], ["07:00-09:00"])
        self.assertEqual(days["1"], ["06:30-18:00"])  # a day that was not sent is left as it was
        # and the constraints announced are those the bridge holds a day to
        limit, step = program["constraints"]["max_intervals_per_day"], program["constraints"]["step_minutes"]
        too_many = [f"{hour:02d}:00-{hour:02d}:30" for hour in range(6, 6 + limit + 1)]
        result = await self._result(bridge, publisher, write["topic"], {"days": {"3": too_many}})
        self.assertEqual((result["status"], result["reason"]), ("refused", "bad_day_too_many"))
        result = await self._result(bridge, publisher, write["topic"], {"days": {"3": [f"07:{step - 5:02d}-09:00"]}})
        self.assertEqual((result["status"], result["reason"]), ("refused", "bad_day_quarter"))

        # closed here (ebusd loaded no write definition of its slots): on the topic its write would take, refused
        writes = len(bus.writes)
        for key in ("fs1/heating2", "fs3/heating1", "em1/dhw"):
            closed = programs[key]
            self.assertEqual(closed["write"]["topic"], closed["read"]["topic"] + "/set")
            result = await self._result(bridge, publisher, closed["write"]["topic"], {"days": {"1": []}},
                                        closed["write"]["result_topic"])
            self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"), key)
        # read-only: it has no binding, and the topic a write would guess is refused
        result = await self._result(bridge, publisher, f"{BASE}/fs2/program/heating1/set", {"days": {"1": []}},
                                    f"{BASE}/fs2/result")
        self.assertEqual((result["status"], result["reason"]), ("refused", "shared_with"))
        self.assertEqual(len(bus.writes), writes)

    async def test_write_state_of_programs(self) -> None:
        """Every slot definition loaded: every program a device keeps itself is open, the ones the installation
        does not follow too, and each is written on its topic."""
        bus, publisher, engine, bridge = await self._bridge(slots=True)
        document = json.loads(json.dumps(engine.descriptor()))
        programs = {p["id"]: p for p in document["programs"]}
        self.assertEqual(Counter(p["write_state"] for p in programs.values()), {"open": 12, "read_only": 5})
        self.assertEqual([key for key, p in programs.items() if p["stored_only"] and p["write_state"] == "open"],
                         ["fs1/dhw_stored", "fs1/circulation_stored", "fs3/dhw_stored", "fs3/circulation_stored"])
        self.assertEqual(_schema_errors(document), [])
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], no_unit(document)))
        for group in engine.model.groups.values():
            if group.family == "program":
                for slot in group.members:
                    bus.values.setdefault(tuple(slot.split("/", 1)), UNUSED_SLOT)
        await bridge.poll_pass()
        for key, program in programs.items():
            if program["write_state"] != "open":
                continue
            write = program["write"]
            self.assertEqual(write["result_topic"], f"{BASE}/{key.split('/')[0]}/result", key)
            result = await self._result(bridge, publisher, write["topic"], {"days": {"4": ["05:15-07:45"]}},
                                        write["result_topic"])
            self.assertEqual(result["status"], "ok", (key, result))
            self.assertEqual(publisher.last(program["read"]["topic"])["days"]["4"], ["05:15-07:45"], key)
        # a program kept by another device is read-only here, whatever ebusd loaded; one proven and not loaded
        # is closed here
        _, _, engine, _ = await self._bridge()
        model, state = engine.model, descriptor.program_write_state
        self.assertEqual(state(model, model.groups["fs2/heating1"], engine.programs), "read_only")
        self.assertEqual(model.shared_group(model.groups["fs2/heating1"]).key, "fs1/heating1")
        self.assertEqual(state(model, model.groups["fs3/heating1"], engine.programs), "closed_here")
        self.assertEqual(state(model, model.groups["fs1/heating1"], engine.programs), "open")
        # the schema holds a program to its state as it holds a setting
        first = next(i for i, p in enumerate(document["programs"]) if p["id"] == "fs1/heating1")
        wrong = json.loads(json.dumps(document))
        wrong["programs"][first].pop("write_state")
        self.assertTrue(_schema_errors(wrong))
        wrong = json.loads(json.dumps(document))
        wrong["programs"][first].pop("write")
        self.assertTrue(_schema_errors(wrong))  # open without a write binding
        wrong["programs"][first]["write_state"] = "read_only"
        self.assertEqual(_schema_errors(wrong), [])
        wrong = json.loads(json.dumps(document))
        wrong["programs"][first]["write_state"] = "unknown"
        self.assertTrue(_schema_errors(wrong))  # a write binding on a program of unknown state

    # ---- write bindings -------------------------------------------------------------------------------------

    async def test_write_bindings_are_what_the_bridge_accepts(self) -> None:
        """Every setting announced open, on every device: refused on the topic of the other level, written on its
        own. And nothing else is taken, on either topic."""
        bus, publisher, engine, bridge = await self._bridge(max_writes_per_hour=200)
        document = engine.descriptor()
        self._fill(bus, engine, document)
        await bridge.poll_pass()
        states: dict[Any, list[str]] = {}
        levels: dict[str, list[str]] = {"user": [], "installer": []}
        for key, parameter in document["parameters"].items():
            state = parameter.get("write_state")
            states.setdefault(state, []).append(key)
            if state != "open":
                continue
            circuit = key.split("/")[0]
            user_topic, installer_topic = f"{BASE}/{circuit}/set", f"{BASE}/{circuit}/installer/set"
            (field,), write = parameter["fields"], parameter["write"]
            levels[write["mqtt_level"]].append(key)
            if "value_labels" in field:
                target: Any = next(name for name in field["value_labels"] if name != self._value(publisher, parameter))
                beyond = None
            else:
                upper = "above" in write.get("linked_bounds", {})
                target = field["max"] - field["step"] if upper else field["min"] + field["step"]
                beyond = field["max"] + field["step"]
            installer = write["mqtt_level"] == "installer"
            self.assertEqual(write["topic"], installer_topic if installer else user_topic, key)
            self.assertEqual(write["key"], parameter["read"]["key"], key)
            self.assertEqual(write["result_topic"], f"{BASE}/{circuit}/result", key)
            self.assertEqual(write["confirm_required"], installer, key)
            self.assertEqual(write["risk"], "regulation" if installer else "comfort", key)
            sent = len(bus.writes)

            async def send(topic: str, value: Any, confirm: bool = True) -> dict[str, Any]:
                payload = place(write["key"], value, **({"confirm": True} if confirm else {}))
                return await self._result(bridge, publisher, topic, payload, write["result_topic"])

            # 1. on the topic of the other level: refused before anything goes to the bus (the level is enforced)
            result = await send(user_topic if installer else installer_topic, target)
            self.assertEqual((result["status"], result["reason"]),
                             ("refused", "installer_topic_required" if installer else "wrong_level_topic"), key)
            # 2. on its own topic, a value past the range or off the step announced: refused
            if beyond is not None:
                result = await send(write["topic"], beyond)
                self.assertEqual((result["status"], result["reason"]), ("refused", "out_of_range"), key)
                result = await send(write["topic"], target + field["step"] / 2)
                self.assertEqual((result["status"], result["reason"]), ("refused", "invalid_step"), key)
            # 3. on its own topic without the confirmation it announces: nothing sent
            if write["confirm_required"]:
                result = await send(write["topic"], target, confirm=False)
                self.assertEqual(result["status"], "confirmation_required", key)
            self.assertEqual(len(bus.writes), sent, key)
            # 4. on its own topic, as announced: written, and the read binding gives the new value
            result = await send(write["topic"], target, confirm=write["confirm_required"])
            self.assertEqual(result["status"], "ok", (key, result))
            self.assertEqual(len(bus.writes), sent + 1, key)
            self.assertEqual(self._value(publisher, parameter), target, key)

        def per_circuit(keys: list[str]) -> dict[str, int]:
            return dict(Counter(key.split("/")[0] for key in keys))

        self.assertEqual(per_circuit(states["open"]),
                         {"ka": 16, "fs1": 16, "em1": 7, "em2": 7, "em3": 7, "fs2": 14, "fs3": 16})
        self.assertEqual(per_circuit(levels["user"]), {"ka": 1, "fs1": 3, "em1": 2, "em2": 2, "em3": 2, "fs2": 2, "fs3": 3})
        self.assertEqual([key for key in levels["user"] if key.startswith("fs1/")],
                         ["fs1/RoomNormalTemp", "fs1/RoomSetbackTemp", "fs1/DHWSetpoint"])
        self.assertIn("fs1/GradientCurve", levels["installer"])
        self.assertIn("em2/SupplyMaxTemp", levels["installer"])  # written from ebusd's own address
        self.assertIn("ka/BlockingTime", levels["installer"])
        self.assertEqual(len(bus.writes), 83)
        # proven by the definitions but without a range: the bridge refuses them, the descriptor says closed here
        self.assertEqual(states["closed_here"], [f"{fs}/{name}" for fs in ("fs1", "fs2", "fs3") for name in (
            "ControlVariation", "HolidayStartThird", "HolidayEndThird")])
        # settings the definitions give no write conditions: read-only by nature or never proven, they do not say.
        # Every setting of a boiler is one of them: the bridge writes nothing to a boiler.
        self.assertEqual(per_circuit(states["unknown"]),
                         {"bc1": 5, "ka": 18, "bc2": 5, "fs1": 11, "em1": 1, "em2": 3, "em3": 3, "fs2": 11, "fs3": 11})
        self.assertIn("fs1/HeatingCircuitType", states["unknown"])
        self.assertTrue(all(document["parameters"][key]["kind"] == "setting" for key in states["unknown"]))
        # kept by another device: changed there
        self.assertEqual(states["read_only"], ["fs2/RoomSetbackTemp", "fs2/RoomFrostProtectionTemp"])
        # values that are not settings: no state, no write
        self.assertEqual(len(states[None]), 151)
        self.assertIn("fs1/RoomTemp", states[None])
        self.assertNotIn("unproven", states)
        self.assertEqual(sum(len(keys) for keys in states.values()), len(document["parameters"]))
        sent = len(bus.writes)
        for state in ("closed_here", "unknown", "read_only", None):
            for key in states[state]:
                parameter, circuit = document["parameters"][key], key.split("/")[0]
                self.assertEqual("write" in parameter, state == "closed_here", key)
                for topic in (f"{BASE}/{circuit}/set", f"{BASE}/{circuit}/installer/set"):
                    result = await self._result(bridge, publisher, topic,
                                                place(parameter["read"]["key"], 1, confirm=True),
                                                f"{BASE}/{circuit}/result")
                    self.assertEqual((result["status"], result["reason"]),
                                     ("refused", "shared_with" if state == "read_only" else "read_only"), key)
        self.assertEqual(len(bus.writes), sent)
        for key in states["closed_here"]:  # their binding is the one the write would take
            write = document["parameters"][key]["write"]
            self.assertEqual((write["topic"], write["mqtt_level"]),
                             (f"{BASE}/{key.split('/')[0]}/installer/set", "installer"), key)
            self.assertNotIn("target", write, key)

    async def test_write_state_follows_the_definitions_ebusd_loaded(self) -> None:
        """With an ebusd that loaded a few write definitions only, the other proven settings are closed here, where
        the schema-1 metadata of `bridge/metadata` says `readonly`, and the bridge refuses them."""
        bus, publisher, engine, bridge = await self._bridge(full=False)
        document, metadata = engine.descriptor(), engine.filtered_metadata()
        for key, parameter in document["parameters"].items():
            level = parameter["write"]["mqtt_level"] if parameter.get("write_state") == "open" else "readonly"
            self.assertEqual(level, metadata["messages"][key]["mqtt_level"], key)
            message = engine.model.messages[key]
            self.assertEqual("write" in parameter, message.write is not None and single_setting(message) is not None, key)
        self.assertEqual([key for key, p in document["parameters"].items() if p.get("write_state") == "open"],
                         ["em2/SupplyMaxTemp", "em2/SupplyMinTemp", "fs1/RoomNormalTemp", "fs1/RoomSetbackTemp"])
        self.assertEqual(Counter(p.get("write_state") for p in document["parameters"].values()),
                         {"open": 4, "closed_here": 88, "unknown": 68, "read_only": 2, None: 151})
        # a write definition ebusd loaded with another divisor than the release has is not the one it proves
        self.assertEqual(document["parameters"]["ka/BlockingTime"]["write_state"], "closed_here")
        gradient = document["parameters"]["fs1/GradientCurve"]
        self.assertEqual(gradient["write_state"], "closed_here")
        self.assertEqual((gradient["fields"][0]["min"], gradient["fields"][0]["max"]), (2.5, 40))  # still documented
        result = await self._result(bridge, publisher, gradient["write"]["topic"],
                                    place(gradient["write"]["key"], 15.0, confirm=True))
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        self.assertEqual(bus.writes, [])

    async def test_write_state_is_closed_where_ebusd_cannot_send_the_write(self) -> None:
        """An ebusd without the run-time checksum sends no write unless the configuration allows it: that holds
        for the installation, so the descriptor says it, where `bridge/metadata` still gives the level."""
        bus, publisher, engine, bridge = await self._bridge(stock_ebusd=True)
        self.assertEqual(engine.checksum_capability, "absent")
        document = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual(Counter(p.get("write_state") for p in document["parameters"].values()),
                         {"closed_here": 92, "unknown": 68, "read_only": 2, None: 151})
        self.assertEqual(Counter(p["write_state"] for p in document["programs"]), {"closed_here": 12, "read_only": 5})
        self.assertEqual(_schema_errors(document), [])
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], no_unit(document)))
        self._fill(bus, engine, document)
        setting = document["parameters"]["fs1/RoomNormalTemp"]
        result = await self._result(bridge, publisher, setting["write"]["topic"], place(setting["write"]["key"], 20.0))
        self.assertEqual((result["status"], result["reason"]), ("refused", "stock_ebusd_not_allowed"))
        self.assertEqual(bus.writes, [])
        self.assertEqual(engine.filtered_metadata()["messages"]["fs1/RoomNormalTemp"]["mqtt_level"], "user")
        # allowed by the configuration: open again, and the write goes out
        bus, publisher, engine, bridge = await self._bridge(stock_ebusd=True, allow_stock_ebusd=True)
        document = engine.descriptor()
        self.assertEqual(Counter(p.get("write_state") for p in document["parameters"].values())["open"], 83)
        self._fill(bus, engine, document)
        setting = document["parameters"]["fs1/RoomNormalTemp"]
        result = await self._result(bridge, publisher, setting["write"]["topic"], place(setting["write"]["key"], 20.0))
        self.assertEqual(result["status"], "ok", result)
        # a setting that needs ebusd's own address 31 is closed when ebusd has another: the flow limits of the
        # two heating modules
        bus, publisher, engine, bridge = await self._bridge()
        engine.own_address = "01"
        document = engine.descriptor()
        own = [key for key, spec in engine.specs.items() if spec.ebusd_source is None]
        self.assertEqual(own, ["em2/SupplyMaxTemp", "em2/SupplyMinTemp", "em3/SupplyMaxTemp", "em3/SupplyMinTemp"])
        self.assertEqual({document["parameters"][key]["write_state"] for key in own}, {"closed_here"})
        self.assertEqual(Counter(p.get("write_state") for p in document["parameters"].values())["open"], 79)
        self._fill(bus, engine, document)
        limit = document["parameters"]["em2/SupplyMaxTemp"]
        result = await self._result(bridge, publisher, limit["write"]["topic"],
                                    place(limit["write"]["key"], 60.0, confirm=True), limit["write"]["result_topic"])
        self.assertEqual((result["status"], result["reason"]), ("refused", "source_not_own"))
        self.assertEqual([p["id"] for p in document["programs"] if p["write_state"] == "open"], ["fs1/heating1"])

    async def test_descriptor_says_the_structure_and_points_at_the_state_of_the_moment(self) -> None:
        """Turning a write switch changes what the bridge accepts now, not the descriptor: it is not published
        again, and the values it points at in `bridge/info` tell whether a level is open."""
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        self._fill(bus, engine, document)
        await bridge.publish_startup()
        await bridge.poll_pass()
        switches = document["bridge"]["write_switches"]
        user = document["parameters"]["ka/DHWSetpoint"]
        installer = document["parameters"]["em3/SupplyMaxTemp"]

        def is_open(level: str) -> bool:
            values = [resolve(publisher.last(binding["topic"]), binding["key"]) for binding in switches[level]]
            self.assertTrue(all(isinstance(value, bool) for value in values), values)
            return all(values)

        async def write(parameter: dict[str, Any], value: float) -> dict[str, Any]:
            binding = parameter["write"]
            return await self._result(bridge, publisher, binding["topic"], place(binding["key"], value, confirm=True),
                                      binding["result_topic"])

        self.assertEqual((is_open("user"), is_open("installer")), (True, True))
        await bridge.handle_message(f"{BASE}/bridge/config/set", json.dumps({"installer_writes_enabled": False}))
        self.assertEqual((is_open("user"), is_open("installer")), (True, False))
        result = await write(installer, 60.0)
        self.assertEqual((result["status"], result["reason"]), ("refused", "installer_writes_disabled"))
        self.assertEqual((await write(user, 45.0))["status"], "ok")
        # the user switch closes both levels: an installer write needs the two values it points at
        await bridge.handle_message(f"{BASE}/bridge/config/set",
                                    json.dumps({"writes_enabled": False, "installer_writes_enabled": True}))
        self.assertEqual((is_open("user"), is_open("installer")), (False, False))
        for parameter in (user, installer):
            result = await write(parameter, 50.0)
            self.assertEqual((result["status"], result["reason"]), ("refused", "writes_disabled"))
        self.assertEqual(engine.descriptor(), document)
        await bridge.publish_descriptor()
        self.assertEqual(len(publisher.all(f"{BASE}/bridge/descriptor")), 1)

    async def test_least_time_between_two_writes_is_per_target(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        self._fill(bus, engine, document)
        await bridge.poll_pass()
        opened = {key: p for key, p in document["parameters"].items() if p.get("write_state") == "open"}
        targets = [p["write"]["target"] for p in opened.values()]
        self.assertEqual(len(set(targets)), len(targets))  # every setting has a register of its own
        self.assertEqual(opened["fs1/RoomNormalTemp"]["write"]["target"], "35:0102")
        for key, parameter in opened.items():  # the address of its device, and a register
            self.assertRegex(parameter["write"]["target"], rf"^{ADDRESSES[key.split('/')[0]]}:[0-9a-f]{{4}}$", key)
        first, second = (document["parameters"][key] for key in ("fs1/RoomNormalTemp", "fs1/DHWSetpoint"))

        async def write(parameter: dict[str, Any], value: float) -> dict[str, Any]:
            binding = parameter["write"]
            return await self._result(bridge, publisher, binding["topic"], place(binding["key"], value))

        self.assertEqual((await write(first, 20.0))["status"], "ok")
        self.assertGreater(document["bridge"]["write_limit"]["min_interval_s"], 1)
        result = await write(first, 21.0)  # the same target again at once
        self.assertEqual((result["status"], result["reason"]), ("refused", "register_interval"))
        self.assertIn(f"{document['bridge']['write_limit']['min_interval_s']} s", result["detail"])
        self.assertEqual((await write(second, 45.0))["status"], "ok")  # another target is not held back

    async def test_ranges_are_those_of_the_write_specs(self) -> None:
        _, _, engine, _ = await self._bridge()
        document = engine.descriptor()
        checked = 0
        for key, spec in engine.specs.items():
            if spec.values is not None:
                continue
            field = document["parameters"][key]["fields"][0]
            self.assertEqual((field["min"], field["max"], field["step"]), (spec.minimum, spec.maximum, spec.step), key)
            self.assertEqual(field.get("unit"), spec.unit, key)
            checked += 1
        self.assertGreater(checked, 60)
        setback = document["parameters"]["fs1/RoomSetbackTemp"]  # its range is in the write conditions only
        self.assertEqual((setback["fields"][0]["min"], setback["fields"][0]["max"]), (10, 21.5))
        self.assertEqual(setback["write"]["linked_bounds"], {"below": "fs1/RoomNormalTemp"})
        self.assertEqual(document["parameters"]["fs1/RoomNormalTemp"]["write"]["linked_bounds"],
                         {"above": "fs1/RoomSetbackTemp"})
        # a linked bound names a setting of the same circuit
        linked = {key: p["write"]["linked_bounds"] for key, p in document["parameters"].items()
                  if "linked_bounds" in p.get("write", {})}
        self.assertEqual(linked["ka/ModulationMin"], {"below": "ka/ModulationMax"})
        self.assertEqual(linked["em3/SupplyMaxTemp"], {"above": "em3/SupplyMinTemp"})
        for key, bounds in linked.items():
            self.assertEqual({other.split("/")[0] for other in bounds.values()}, {key.split("/")[0]}, key)

    async def test_linked_bound_is_the_stricter_one(self) -> None:
        """`below`: at most the value of the other setting, even inside the fixed range."""
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        self._fill(bus, engine, document)
        bus.values[(CIRCUIT, "RoomNormalTemp")] = ("18",)
        await bridge.poll_pass()
        setback = document["parameters"]["fs1/RoomSetbackTemp"]
        self.assertEqual(setback["write"]["linked_bounds"]["below"], "fs1/RoomNormalTemp")
        self.assertLess(18.5, setback["fields"][0]["max"])
        write = setback["write"]
        result = await self._result(bridge, publisher, write["topic"], place(write["key"], 18.5))
        self.assertEqual((result["status"], result["reason"]), ("refused", "linked_bound"))
        result = await self._result(bridge, publisher, write["topic"], place(write["key"], 18.0))
        self.assertEqual(result["status"], "ok", result)

    async def test_built_from_the_2_0_0_metadata_too(self) -> None:
        """The metadata the bridge runs with is the one of its definitions release: here 2.0.0, where
        `SwitchOnRuntime` is in minutes (a multiplier of 15)."""
        bus, publisher, engine, bridge = await self._bridge(metadata_path=METADATA_2)
        document = engine.descriptor()
        self.assertEqual(document["bridge"]["content_version"], "2.0.0")
        parameter = document["parameters"]["fs1/SwitchOnRuntime"]
        self.assertEqual(parameter["fields"], [{"name": "value", "type": "UIN", "unit": "min", "min": 0, "max": 240,
                                                "step": 15}])
        expected = self._fill(bus, engine, document)
        await bridge.poll_pass()
        for key, values in expected.items():  # every read binding, with these definitions too
            state = publisher.last(document["parameters"][key]["read"]["topic"])
            for field in document["parameters"][key]["fields"]:
                pointer = field.get("key", document["parameters"][key]["read"]["key"])
                self.assertEqual(resolve(state, pointer), values[field["name"]], (key, pointer))
        write = parameter["write"]
        self.assertEqual(self._value(publisher, parameter), 0)
        result = await self._result(bridge, publisher, write["topic"], place(write["key"], 45, confirm=True))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self._value(publisher, parameter), 45)  # register value 3, published in minutes
        self.assertEqual(_schema_errors(document), [])
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], no_unit(document)))

    # ---- the fault memory -----------------------------------------------------------------------------------

    def _load_fault_history(self, bus: Bus, engine: WeishauptEngine, entries: list[dict[str, Any]],
                            newest: int | None, pointer_value: str | None = None) -> None:
        """Put `entries` (a `{code}` each, or `{}` for an empty slot) in the slots of the memory of `bc1`, and the
        pointer at slot `newest` (or at `pointer_value`, or leave it unread). The code's `W`/`F` sets `kind`."""
        history = engine.model.groups["bc1/fault_history"]
        idx = {f.name: f.index for f in engine.model.messages[history.members[0]].fields}
        for position, key in enumerate(history.members, start=1):
            entry = entries[position - 1]
            answer = ["0"] * len(engine.model.messages[key].fields)
            if entry:
                answer[idx["number"]] = re.sub(r"\D", "", entry["code"])
                answer[idx["kind"]] = "warning" if entry["code"].startswith("W") else "fault"
            bus.values[("bc1", key.split("/")[1])] = tuple(answer)
        if newest is not None:
            value = history.pointer.base + history.pointer.step * newest
            bus.values[("bc1", history.pointer.message)] = ("0", str(value))
        elif pointer_value is not None:
            bus.values[("bc1", history.pointer.message)] = ("0", pointer_value)

    async def test_boiler_faults_are_described_and_the_history_is_ordered(self) -> None:
        """Each boiler present is a block of `faults`: its history on `<circuit>/faults`, and a catalogue of codes
        shared by the boilers (`fault_catalogues`), from the vendor code list `wtc-gb-faults` when the definitions
        carry it, else from the descriptions of the fault counters. The reading loop reads the memory's pointer and
        publishes the history most recent first, the ring wrapped round; the counts of the counters are real. Built
        from the 1.3.1 definitions (counter texts) and from the 2.0.0 ones (the vendor code list)."""
        for metadata in (None, METADATA_2):
            more = {"metadata_path": metadata} if metadata else {}
            bus, publisher, engine, bridge = await self._bridge(("bc1", "bc2"), **more)
            document = engine.descriptor()
            self.assertEqual(_schema_errors(document), [], metadata)
            references = [p for p in level_problems(document)[1] if "leads nowhere" in p or "used twice" in p]
            self.assertEqual(references, [], metadata)  # every reference of the faults leads somewhere
            catalogue = {e["code"]: e for e in document["fault_catalogues"]["wtc-gb-faults"]}
            self.assertFalse([e for e in catalogue.values() if "severity" in e])  # the code's W/F carries it
            # the codes are those of the vendor list (2.0.0) or those named by the counter descriptions (1.3.1)
            raw = engine.raw_metadata
            vendor = raw.get("vendor_code_lists", {}).get("wtc-gb-faults")
            if vendor:
                expected = {code for e in vendor["entries"].values() for code in e["codes"]}
            else:
                expected = {code for circuit in ("bc1", "bc2") for text in faults.texts(engine.model, circuit).values()
                            for code in re.findall(r"[WF]\d+", text["en"].split(":", 1)[0])}
            self.assertEqual(set(catalogue), expected, metadata)
            self.assertEqual({r["id"]: r["faults"] for r in document["regulations"] if r["device"].startswith("boiler")},
                             {"boiler_1": ["boiler1/faults"], "boiler_2": ["boiler2/faults"]})
            for number in ("1", "2"):
                block = next(b for b in document["faults"] if b["id"] == f"boiler{number}/faults")
                self.assertEqual((block["device"], block["catalogue_ref"], block.get("active")),
                                 (f"boiler{number}", "wtc-gb-faults", None))
                self.assertEqual(block["history"], {"topic": f"{BASE}/bc{number}/faults"})
            # the slots of the memory are not parameters; the counters and the pointer are, in the state
            self.assertFalse([key for key in document["parameters"] if "FaultHistorySlot" in key])
            self.assertEqual(document["parameters"]["bc1/FaultCounters1"]["read"]["topic"], f"{BASE}/bc1/state")
            self.assertIn("bc1/FaultHistoryPointer", document["parameters"])

            # six real codes, warnings and faults as the catalogue has them, newest at slot 3: most recent first
            self._fill(bus, engine, document)
            chosen = list(catalogue.values())[:6]
            self._load_fault_history(bus, engine, chosen, newest=3)
            await bridge.poll_pass()
            published = publisher.last(f"{BASE}/bc1/faults")
            order = [3, 2, 1, 6, 5, 4]  # the ring wrapped round from slot 3
            self.assertEqual([entry["slot"] for entry in published["history"]], order, metadata)
            self.assertEqual([entry["code"] for entry in published["history"]],
                             [chosen[slot - 1]["code"] for slot in order], metadata)
            for entry in published["history"]:  # every code of the history is named by the catalogue
                self.assertIn(entry["code"], catalogue, (metadata, entry["code"]))
            self.assertNotIn(None, {counter["count"] for counter in published["counters"]})  # real counts now
            self.assertIsInstance(self._value(publisher, document["parameters"]["bc1/FaultHistoryPointer"]), int)

        # with no boiler present, no block of faults, and the document still validates the schema
        _, _, engine, _ = await self._bridge(("fs1",))
        without = engine.descriptor()
        self.assertEqual(_schema_errors(without), [])
        self.assertNotIn("faults", without)
        self.assertNotIn("fault_catalogues", without)
        self.assertEqual({tuple(r["faults"]) for r in without["regulations"]}, {()})

    async def test_a_pending_fault_given_as_a_number_names_a_catalogue_entry_by_its_value(self) -> None:
        """The fifth round. Where `active.no_fault_value` is a number, every entry of the catalogue the block reads
        carries a `value`, each number once and none the no-fault value: otherwise level 1 fails, as for a
        reference that leads nowhere or an identifier used twice. Nothing is asked of a catalogue no such block
        reads. This bridge publishes neither an `active` link nor a `value`: no pending-fault value was seen on a
        real bus."""
        _, _, engine, _ = await self._bridge(("ka", "bc1", "bc2"), metadata_path=METADATA_2)
        document = json.loads(json.dumps(engine.descriptor()))
        shared = document["fault_catalogues"]["wtc-gb-faults"]
        self.assertFalse([block for block in document["faults"] if "active" in block])
        self.assertFalse([entry for entry in shared if "value" in entry])
        self.assertEqual(document["parameters"]["ka/ErrorStatus"]["kind"], "state")  # followed, not a block
        self.assertEqual(level_problems(document)[1], [])

        def problems(change: Any) -> list[str]:
            changed = json.loads(json.dumps(document))
            change(changed)
            self.assertEqual(_schema_errors(changed), [])  # the schema cannot say it: it is checked beside
            return level_problems(changed)[1]

        def pending(catalogue: Any, none: Any = 0, **more: Any) -> Any:
            """Adds a block that reads the pending fault of the manager as one value, with its own catalogue."""
            block = {"id": "manager/faults", "device": "manager", "catalogue": catalogue,
                     "active": {"topic": f"{BASE}/ka/state", "key": "/ErrorStatus", "no_fault_value": none}, **more}
            return lambda d: d["faults"].append(block)

        def entry(code: str, value: Any = MISSING) -> dict[str, Any]:
            return {"code": code, "label": {"en": code}, **({} if value is MISSING else {"value": value})}

        where = "faults manager/faults"
        self.assertEqual(problems(pending([entry("F11", 11), entry("130", 130)])), [])
        self.assertEqual(problems(pending([entry("F11"), entry("130", 130)])),
                         [f"{where}: no value on the fault F11, read as a number"])
        self.assertEqual(problems(pending([entry("W15", 15), entry("F15", 15), entry("130", 130)])),
                         [f"{where}: value 15 used twice (W15, F15)"])
        self.assertEqual(problems(pending([entry("W15", 15), entry("F15", 15.0)])),  # one number, written two ways
                         [f"{where}: value 15 used twice (W15, F15)"])
        self.assertEqual(problems(pending([entry("F11", 11), entry("none", 0)])),
                         [f"{where}: the fault none has the no-fault value 0"])
        self.assertEqual(problems(pending([entry("F11", 11), entry("none", 0)], none=255)), [])
        # not a number: the descriptor does not say the value is one, and nothing is asked
        for none in ("", None, False):
            self.assertEqual(problems(pending([entry("F11"), entry("W15", 15), entry("F15", 15)], none=none)), [], none)
        # nor of a block that gives its active faults as an array of codes
        self.assertEqual(problems(lambda d: d["faults"].append(
            {"id": "manager/faults", "device": "manager", "catalogue": [entry("F11")],
             "active": {"topic": f"{BASE}/ka/state", "key": "/faults"}})), [])

        # A shared catalogue is held to it as soon as one such block reads it, and is reported once. That of the
        # boilers has no `value`; given the number of each code, five numbers are a warning and a fault both.
        def read_shared(changed: dict[str, Any]) -> None:
            for block in changed["faults"]:
                block["active"] = {"topic": f"{BASE}/ka/state", "key": "/ErrorStatus", "no_fault_value": 0}

        self.assertEqual(problems(read_shared),
                         [f"fault_catalogues wtc-gb-faults: no value on the fault {e['code']}, read as a number"
                          for e in shared])

        def numbered(changed: dict[str, Any]) -> None:
            read_shared(changed)
            for each in changed["fault_catalogues"]["wtc-gb-faults"]:
                each["value"] = int(each["code"][1:])

        twice = problems(numbered)
        self.assertEqual(len(twice), 5)
        self.assertIn("fault_catalogues wtc-gb-faults: value 15 used twice (W15, F15)", twice)
        # with the numbers and no block that reads them, nothing: a history gives codes
        self.assertEqual(problems(lambda d: [e.update(value=int(e["code"][1:]))
                                             for e in d["fault_catalogues"]["wtc-gb-faults"]]), [])
        # a catalogue_ref that leads nowhere is said once, as a reference
        self.assertEqual(problems(lambda d: d["faults"].append(
            {"id": "manager/faults", "device": "manager", "catalogue_ref": "none-such",
             "active": {"topic": "t", "key": "/ErrorStatus", "no_fault_value": 0}})),
            ["faults manager/faults: none-such leads nowhere"])

        # the example of the specification (section Faults) holds the rule it shows
        texts = re.findall(r"```json\n(.*?)\n```", SPECIFICATION.read_text(encoding="utf-8"), flags=re.S)
        example = next(d for d in map(json.loads, texts) if "schema" not in d and "fault_catalogues" in d)
        by_number = [b for b in example["faults"] if "no_fault_value" in b.get("active", {})]
        self.assertEqual(len(by_number), 1)
        self.assertTrue(all("value" in e for e in by_number[0]["catalogue"]))

        def quoted(changed: dict[str, Any]) -> None:
            changed["devices"] += [{"id": b["device"]} for b in example["faults"]
                                   if b["device"] not in [d["id"] for d in changed["devices"]]]
            changed["faults"] += example["faults"]
            changed["fault_catalogues"].update(example["fault_catalogues"])

        self.assertEqual(problems(quoted), [])
        by_number[0]["catalogue"][0].pop("value")
        self.assertEqual(problems(quoted), ["faults burner/faults: no value on the fault F15, read as a number"])

    async def test_fault_history_keeps_slot_order_without_a_usable_pointer(self) -> None:
        """When the pointer is unread, or does not point at a slot boundary, the history stays in slot order."""
        numbers = (11, 12, 14, 15, 16, 18)
        for newest, pointer_value in ((None, None), (None, "500")):  # unread, then not on a boundary
            bus, publisher, engine, bridge = await self._bridge(("bc1",))
            document = engine.descriptor()
            self._fill(bus, engine, document)
            entries = [{"code": f"F{n}", "severity": "fault"} for n in numbers]
            self._load_fault_history(bus, engine, entries, newest=newest, pointer_value=pointer_value)
            await bridge.poll_pass()
            faults = publisher.last(f"{BASE}/bc1/faults")
            self.assertEqual([entry["slot"] for entry in faults["history"]], [1, 2, 3, 4, 5, 6], pointer_value)

    # ---- publication ----------------------------------------------------------------------------------------

    async def test_published_retained_beside_the_unchanged_metadata(self) -> None:
        _, publisher, engine, bridge = await self._bridge()
        await bridge.publish_startup()
        retained = {topic: retain for topic, _, retain in publisher.messages}
        self.assertTrue(retained[f"{BASE}/bridge/descriptor"])
        self.assertEqual(publisher.last(f"{BASE}/bridge/descriptor"), json.loads(json.dumps(engine.descriptor())))
        # `bridge/metadata` is the schema-1 document it was: the file, and a level on each message
        metadata = publisher.last(f"{BASE}/bridge/metadata")
        self.assertEqual(metadata, engine.filtered_metadata())
        self.assertEqual(set(metadata), set(engine.raw_metadata))
        for key, message in metadata["messages"].items():
            level = message.pop("mqtt_level")
            self.assertIn(level, ("user", "installer", "readonly"), key)
        self.assertEqual(metadata, engine.raw_metadata)
        # published once: a pass that changes nothing does not publish it again
        await bridge.poll_pass()
        await bridge.publish_descriptor()
        self.assertEqual(len(publisher.all(f"{BASE}/bridge/descriptor")), 1)

    async def test_republished_when_a_circuit_appears(self) -> None:
        _, publisher, engine, bridge = await self._bridge()
        for circuit in ("fs1", "bc2"):
            engine.present_circuits.remove(circuit)  # they have not answered the scan yet
        await bridge.publish_startup()
        first = publisher.last(f"{BASE}/bridge/descriptor")
        self.assertEqual(len(first["regulations"]), 8)
        self.assertFalse({"room1", "boiler2"} & {d["id"] for d in first["devices"]})
        self.assertFalse([key for key in first["parameters"] if key.split("/")[0] in ("fs1", "bc2")])
        # room unit 2 reads its programs from the store of room unit 1, which is not there yet
        self.assertEqual({p["shared_with"] for p in first["programs"] if p["id"].startswith("fs2/")}, {None})
        await bridge.poll_pass()  # the pass asks ebusd for its devices: the circuits are there now
        second = publisher.last(f"{BASE}/bridge/descriptor")
        self.assertEqual(second, json.loads(json.dumps(engine.descriptor())))
        self.assertEqual(len(second["regulations"]), 10)
        self.assertLessEqual({"heating_circuit_1", "boiler_2"}, {r["id"] for r in second["regulations"]})
        self.assertEqual(len(publisher.all(f"{BASE}/bridge/descriptor")), 2)
        # no device answers at all: the bridge still listens to the broadcasts, and describes nothing else
        _, publisher, engine, bridge = await self._bridge(())
        await bridge.publish_startup()
        first = publisher.last(f"{BASE}/bridge/descriptor")
        self.assertEqual((first["regulations"], list(first["parameters"]), [d["id"] for d in first["devices"]]),
                         ([], ["broadcast/KaStatus"], ["system"]))
        self.assertNotIn("programs", first)
        self.assertEqual(_schema_errors(first), [])

    async def test_a_descriptor_that_cannot_be_built_does_not_stop_the_bridge(self) -> None:
        _, publisher, engine, bridge = await self._bridge()

        def broken() -> dict[str, Any]:
            raise KeyError("fs1/RoomTemp")

        engine.descriptor = broken  # type: ignore[method-assign]
        with self.assertLogs("weishaupt2mqtt.bridge", level="ERROR"):
            await bridge.publish_startup()
        self.assertEqual(publisher.last(f"{BASE}/bridge/descriptor"), "")  # the retained document is cleared
        self.assertEqual(publisher.last(f"{BASE}/bridge/state"), "online")
        self.assertIn("messages", publisher.last(f"{BASE}/bridge/metadata"))
        await bridge.poll_pass()
        self.assertEqual(publisher.last(f"{BASE}/bridge/state"), "online")


if __name__ == "__main__":
    unittest.main()
