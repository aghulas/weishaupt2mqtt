"""The regulation descriptor of `fs1` against the bridge itself (no bus, no broker).

The descriptor says where a value is read and where it is written. These tests take it at its word: every read
binding is looked up in the state the bridge publishes from a simulated bus, and every write binding is published
to the bridge, which must accept it on that topic and refuse it on the topic of the other level.

The format is `docs/regulation-descriptor.md`, its JSON Schema `docs/regulation-descriptor.schema.json`: the
document the bridge builds must validate it, and so must the examples of the specification. What a schema cannot
say of the conformance levels (references, bounds, groups) is checked by `level_problems` below.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from collections import Counter
from pathlib import Path
from typing import Any

import jsonschema

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from test_bridge import FakeEbusdClient, FakePublisher, _hc1_slot_defs, _slot_def, _wcrc_def  # noqa: E402
from weishaupt2mqtt import __version__, descriptor  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.guard import MAX_PER_HOUR, MIN_INTERVAL  # noqa: E402
from weishaupt2mqtt.model import Message, Model, single_setting  # noqa: E402

DOCS = HERE.parent / "docs"
SCHEMA_FILE = DOCS / "regulation-descriptor.schema.json"
SPECIFICATION = DOCS / "regulation-descriptor.md"
CIRCUIT = "fs1"
REGULATION = "heating_circuit_1"
BASE = "plant/heat"  # not the default: no topic of the descriptor may be written with `weishaupt` in it
INTERVAL = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")
UNUSED_SLOT = ("00:00", "Disabled", "00:00", "Disabled")
MISSING = object()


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

    for regulation in document["regulations"]:
        where = f"regulation {regulation['id']}"
        refer(where, regulation["device"], sections["devices"])
        loop = regulation.get("loop", {})
        for key in [*loop.values(), *regulation.get("watch", []), *regulation["parameters"]]:
            refer(where, key, parameters)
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
            numeric = "value_labels" not in field
            if field.get("kind", parameter["kind"]) == "live" and numeric and "unit" not in field:
                out[1].append(f"{key}: no unit on the measured value {field['name']}")
            if setting and state == "open" and numeric and not {"min", "max", "step"} <= set(field):
                out[2].append(f"{key}: no bounds on a setting the bridge writes")
        if setting and not parameter.get("vendor_code") and not all(f.get("vendor_code") for f in parameter["fields"]):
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
    for block in document.get("faults", []):
        refer(f"faults {block['id']}", block["device"], sections["devices"])
        refer(f"faults {block['id']}", block.get("catalogue_ref"), document.get("fault_catalogues", {}))
    limited = "write_limit" in document["bridge"] or all("write_limit" in r for r in document["regulations"])
    if writable and not limited:
        out[2].append("no write_limit")
    out[3] += [f"bridge: no {name}" for name in ("commit", "sidecar_sha256") if name not in document["bridge"]]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(document.get("status", {}).get("date", ""))):
        out[3].append("no dated status")
    return out


def _published(message: Message) -> bool:
    """A message the reading loop puts in `<circuit>/state`."""
    return message.circuit == CIRCUIT and message.kind != "program_slot" and message.poll is not None


def _write_definitions(model: Model) -> list[Any]:
    """A write definition, as ebusd would have loaded it, for every setting of the circuit the metadata proves
    writable. The registers are made up, but for the two of `test_bridge`: nothing here goes to a bus."""
    known = {d.name: d.id[2:6] for d in FakeEbusdClient().defs[CIRCUIT] if not d.name.startswith("HCProgram")}
    definitions = []
    for index, message in enumerate(m for m in model.messages.values() if m.circuit == CIRCUIT):
        fld = single_setting(message)
        if fld is None:
            continue
        if fld.values:
            divisor = ";".join(f"{raw}={name}" for raw, name in sorted(fld.values.items(), key=lambda i: int(i[0])))
        else:
            divisor = "" if (fld.divisor or 1) == 1 else str(fld.divisor)
        register = known.get(message.name, f"{0x40 + index % 0x80:02x}{0x20 + index // 0x80:02x}")
        definitions.append(_wcrc_def(CIRCUIT, message.name, "35", register, fld.type, divisor, fld.unit or ""))
    return definitions


class Bus(FakeEbusdClient):
    """The stand-in of `test_bridge`, which also keeps a written choice (value list) and a negative number, and
    notes the age up to which each read took a stored value (`read -m`)."""

    def __init__(self, **more: Any) -> None:
        super().__init__(**more)
        self.ages: dict[tuple[str, str], int] = {}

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


class DescriptorCase(unittest.IsolatedAsyncioTestCase):
    async def _bridge(self, *, full: bool = True, stock_ebusd: bool = False,
                      **more: Any) -> tuple[Bus, FakePublisher, WeishauptEngine, MqttBridge]:
        """A bridge on a simulated bus. `full`: ebusd loaded the write definition of every provable setting of the
        circuit; otherwise only the few of `test_bridge`, as on an ebusd with older definitions. `stock_ebusd`: an
        ebusd that does not compute the run-time checksum."""
        config = Config(**{"base_topic": BASE, "writes_enabled": True, "installer_writes_enabled": True, **more})
        bus = Bus(stock_ebusd=stock_ebusd)
        if full:
            bus.defs[CIRCUIT] = [*_write_definitions(Model.load(config.metadata_path)), *_hc1_slot_defs()]
        engine = WeishauptEngine(config, client=bus)
        await engine.start()
        publisher = FakePublisher()
        return bus, publisher, engine, MqttBridge(config, engine, publisher)

    def _fill(self, bus: Bus, engine: WeishauptEngine, document: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Give the simulated bus a value for every message of the circuit, and return what each field of each
        parameter must then read: a number of its own, or an entry of its value list. A writable setting starts at
        an end of its range (the upper one when another setting must stay below it), so that the write tests have
        room."""
        expected: dict[str, dict[str, Any]] = {}
        for index, message in enumerate(m for m in engine.model.messages.values() if _published(m)):
            parameter = document["parameters"][message.key]
            described = {f["name"]: f for f in parameter["fields"]}
            texts, values = [], {}
            for fld in message.fields:
                if not fld.shown:
                    texts.append("0")
                    continue
                field = described[fld.name]
                if fld.values:
                    value: Any = list(fld.values.values())[-1]
                    text = value
                elif "min" in field and "max" in field:
                    upper = "above" in parameter.get("write", {}).get("linked_bounds", {})
                    value = field["max"] if upper else field["min"]
                    text = f"{value:g}"
                else:
                    value = 11 + index + (0.5 if (fld.divisor or 1) > 1 or fld.type == "D2C" else 0)
                    text = f"{value:g}"
                texts.append(text)
                values[fld.name] = value
            bus.values[(CIRCUIT, message.name)] = tuple(texts)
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
        for full in (True, False):
            _, _, engine, _ = await self._bridge(full=full)
            document = json.loads(json.dumps(engine.descriptor()))  # as a client receives it
            self.assertEqual(len(document["regulations"]), 1)
            self.assertEqual(_schema_errors(document), [])
            engine.present_circuits.remove(CIRCUIT)  # and the document of a bus without the circuit
            self.assertEqual(_schema_errors(engine.descriptor()), [])

        def broken(change: Any) -> list[str]:
            wrong = json.loads(json.dumps(document))
            change(wrong)
            return _schema_errors(wrong)

        # the schema does refuse a document that breaks the format
        setting, several = "fs1/RoomNormalTemp", "fs1/PowerDemand"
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
        self.assertFalse(broken(lambda d: d["programs"][0]["write"].update(
            target="room", scope="siblings", siblings=[REGULATION], switches=switch)))
        self.assertTrue(broken(lambda d: d["programs"][0]["write"].update(scope="siblings")))  # which ones?
        self.assertTrue(broken(lambda d: d["parameters"][setting]["write"].update(scope="siblings")))
        # closed here without a command: no write binding to give
        self.assertFalse(broken(lambda d: d["parameters"]["fs1/ControlVariation"].pop("write")))
        self.assertFalse(broken(lambda d: d["parameters"]["fs1/RoomTemp"]["fields"][0].update(unit="")))

    async def test_examples_of_the_specification_are_valid_and_current(self) -> None:
        """Every whole document quoted in the specification validates the schema and names nothing it does not
        show, and the one of this bridge is what the bridge builds: the same parameters and program, word for
        word."""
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
        for section in ("schema", "bridge", "languages", "status", "devices"):
            self.assertEqual(quoted[section], built[section], section)
        self.assertEqual(quoted["regulations"][0]["loop"], built["regulations"][0]["loop"])
        self.assertGreater(len(quoted["parameters"]), 3)
        for key, parameter in quoted["parameters"].items():
            self.assertEqual(parameter, built["parameters"][key], key)
        for program in quoted["programs"]:
            self.assertIn(program, built["programs"])
        for group in quoted["groups"]:
            self.assertIn(group, built["groups"])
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
        # no pointer of either example indexes a list
        for document in documents:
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
        self.assertEqual([d["id"] for d in document["devices"]], ["room1"])
        self.assertEqual(document["devices"][0]["bus"]["circuits"], [{"circuit": CIRCUIT, "address": "35"}])
        _, _, engine, _ = await self._bridge()
        self.assertEqual(engine.descriptor()["bridge"]["write_limit"]["max_per_hour"], MAX_PER_HOUR)

    async def test_every_key_the_regulation_names_exists(self) -> None:
        _, _, engine, _ = await self._bridge()
        document = engine.descriptor()
        parameters = document["parameters"]
        groups = {g["id"]: g for g in document["groups"]}
        (regulation,) = document["regulations"]
        self.assertEqual((regulation["id"], regulation["kind"]), (REGULATION, "heating_circuit"))
        # the setpoint in force is drawn, the normal room temperature is the setting one changes
        self.assertEqual(regulation["loop"], {"setpoint": "fs1/RoomSetpointTemp",
                                              "setpoint_setting": "fs1/RoomNormalTemp",
                                              "measured": "fs1/RoomTemp", "actuator": None})
        self.assertEqual(parameters["fs1/RoomSetpointTemp"]["kind"], "live")
        self.assertEqual(parameters["fs1/RoomNormalTemp"]["write_state"], "open")
        self.assertEqual(regulation["watch"], ["fs1/SupplyHCSetTemp", "fs1/OutsideTemp"])
        self.assertEqual(len(set(regulation["parameters"])), len(regulation["parameters"]))
        self.assertEqual(regulation["programs"], ["fs1/heating1", "fs1/heating2", "fs1/heating3"])
        self.assertEqual(regulation["faults"], [])  # the room unit has no fault memory the bridge publishes
        self.assertNotIn("faults", document)
        for key, parameter in parameters.items():
            self.assertEqual(set(groups[parameter["group"]]["label"]), set(document["languages"]), key)
            self.assertEqual(set(parameter["label"]), set(document["languages"]), key)
            self.assertEqual(parameter.get("regulation") == REGULATION, key in regulation["parameters"], key)
        # every message of the circuit the reading loop publishes is described, and nothing else
        self.assertEqual(set(parameters), {m.key for m in engine.model.messages.values() if _published(m)})
        self.assertFalse([key for key in parameters if engine.model.messages[key].kind == "program_slot"])

    async def test_conformance_level(self) -> None:
        """Level 1 and level 2 are reached, with every write definition loaded and with two only; level 3 lacks
        the manual's code of each setting, and nothing else."""
        for full in (True, False):
            _, _, engine, _ = await self._bridge(full=full)
            document = json.loads(json.dumps(engine.descriptor()))
            problems = level_problems(document)
            self.assertEqual(problems[1], [], full)
            self.assertEqual(problems[2], [], full)
            settings = [key for key, p in document["parameters"].items() if p["kind"] == "setting"]
            self.assertEqual(problems[3], [f"{key}: no vendor_code" for key in settings], full)
            self.assertEqual(len(settings), 30)
        # the check does see what breaks a level: a reference that leads nowhere, an identifier used twice,
        # a writable setting without bounds, a group without a label
        document["regulations"][0]["watch"].append("fs1/NoSuchValue")
        document["devices"].append(dict(document["devices"][0]))
        document["parameters"]["fs1/RoomNormalTemp"]["fields"][0].pop("max")
        document["groups"].pop(0)
        problems = level_problems(document)
        self.assertEqual(problems[1], ["devices: identifier room1 used twice",
                                       "regulation heating_circuit_1: fs1/NoSuchValue leads nowhere"])
        self.assertIn("fs1/RoomNormalTemp: no bounds on a setting the bridge writes", problems[2])
        self.assertIn("fs1/RoomTemp: group room/info has no label", problems[2])
        # a measured number says its unit; the empty string is one, for a number without a dimension
        measured = {key: field for key, p in document["parameters"].items() for field in p["fields"]
                    if field.get("kind", p["kind"]) == "live" and "value_labels" not in field}
        self.assertEqual(len(measured), 10)
        self.assertEqual({field["unit"] for field in measured.values()}, {"°C"})
        document["parameters"]["fs1/OutsideTemp"]["fields"][0]["unit"] = ""
        self.assertNotIn("fs1/OutsideTemp: no unit on the measured value value", level_problems(document)[1])
        del document["parameters"]["fs1/OutsideTemp"]["fields"][0]["unit"]
        self.assertIn("fs1/OutsideTemp: no unit on the measured value value", level_problems(document)[1])
        document["parameters"]["fs1/OutsideTemp"]["fields"][0]["unit"] = "°C"
        # the nine settings without bounds are none the bridge writes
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
        self.assertGreater(seen, 5)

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
        for key, parameter in engine.descriptor()["parameters"].items():
            self.assertIn("vendor_code", parameter, key)
            self.assertFalse(any(re.search(r"\([iP]\d+\)$", text) for text in parameter["label"].values()), key)
        # a parameter of several fields may have a code per field: the boiler parameters, not described yet
        message = model.messages["bc1/InstallerParameters1"]
        field = descriptor._field(message, message.field("supplymaxtemp"), None, False)
        self.assertEqual(field["vendor_code"], "P31")
        self.assertEqual(field["label"], {"en": "Maximum flow temperature", "fr": "Température de départ maximale"})
        self.assertEqual(field["key"], "/InstallerParameters1/supplymaxtemp")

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
            classes = set()
            for key, parameter in document["parameters"].items():
                poll = engine.model.messages[key].poll
                classes.add(poll)
                self.assertEqual(parameter["read"]["cadence_s"], by_class[poll], key)
                self.assertEqual(parameter["read"]["max_age_s"], bus.ages[(CIRCUIT, parameter["name"])], key)
            self.assertEqual(classes, {"passive", "cyclic", "on_demand"})
            (regulation,) = document["regulations"]
            measured = document["parameters"][regulation["loop"]["measured"]]
            self.assertEqual(regulation["cadence_s"], measured["read"]["cadence_s"])
            for program in document["programs"]:
                self.assertEqual(program["read"]["cadence_s"], by_class["on_demand"], program["id"])
                slot = engine.model.groups[program["id"]].members[0].split("/", 1)[1]
                self.assertEqual(program["read"]["max_age_s"], bus.ages[(CIRCUIT, slot)], program["id"])
        self.assertEqual(by_class, {"passive": 20.0, "cyclic": 40.0, "on_demand": 900.0})  # 50 s is two passes of 20 s
        self.assertEqual(measured["read"], {"topic": f"{BASE}/fs1/state", "key": "/RoomTemp", "cadence_s": 40,
                                            "max_age_s": 50})
        self.assertEqual(document["programs"][0]["read"]["max_age_s"], 7200)

    # ---- read bindings --------------------------------------------------------------------------------------

    async def test_read_bindings_find_the_value_in_the_published_state(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        expected = self._fill(bus, engine, document)
        await bridge.poll_pass()  # the first pass reads every class
        self.assertEqual(set(expected), set(document["parameters"]))
        several = 0
        for key, parameter in document["parameters"].items():
            read, fields = parameter["read"], parameter["fields"]
            self.assertEqual(read["topic"], f"{BASE}/{CIRCUIT}/state", key)
            state = publisher.last(read["topic"])
            whole = resolve(state, read["key"])
            self.assertIsNot(whole, MISSING, key)
            if len(fields) == 1:
                self.assertNotIn("key", fields[0], key)
                self.assertNotIsInstance(whole, dict, key)  # one field: the pointer of the parameter is the value
                values = {fields[0]["name"]: whole}
            else:
                several += 1
                values = {field["name"]: resolve(state, field["key"]) for field in fields}  # each at its own pointer
                self.assertEqual(whole, values, key)  # and the pointer of the parameter is the object that holds them
            self.assertEqual(values, expected[key], key)
            for field in fields:
                if "value_labels" in field:
                    self.assertIn(values[field["name"]], field["value_labels"], key)
                else:
                    self.assertIsInstance(values[field["name"]], (int, float), key)
        self.assertEqual(several, 1)  # fs1/PowerDemand
        demand = document["parameters"]["fs1/PowerDemand"]
        self.assertEqual([f["key"] for f in demand["fields"]], ["/PowerDemand/status", "/PowerDemand/heatdemandtemp"])
        # every value of the circuit was told apart: no two numbers without a range are the same
        free = [value for key, values in expected.items() for name, value in values.items()
                if not any(f["name"] == name and ("value_labels" in f or "min" in f)
                           for f in document["parameters"][key]["fields"])]
        self.assertEqual(len(free), len(set(free)))
        self.assertGreater(len(free), 20)
        # a sensor that is not fitted reads null, never the replacement value of the bus
        bus.values[(CIRCUIT, "OutsideMixedTemp")] = ("-100.0",)
        bridge.tick = 0
        await bridge.poll_pass()
        self.assertIsNone(self._value(publisher, document["parameters"]["fs1/OutsideMixedTemp"]))
        # and a value the bus never gave has no key in the state: the pointer leads nowhere, the value is unknown
        del bus.values[(CIRCUIT, "RoomTemp")]
        publisher = FakePublisher()
        bridge = MqttBridge(engine.config, engine, publisher)
        engine.states.clear()
        await bridge.poll_pass()
        self.assertIs(self._value(publisher, document["parameters"]["fs1/RoomTemp"]), MISSING)

    async def test_program_bindings_read_and_write_the_week(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        for slot in (1, 2, 3):
            bus.values[(CIRCUIT, f"HCProgram1Tue{slot}")] = UNUSED_SLOT
        document = engine.descriptor()
        await bridge.poll_pass()
        programs = {p["id"]: p for p in document["programs"]}
        self.assertEqual(set(programs), {f"{CIRCUIT}/{g.id}" for g in engine.model.groups.values()
                                         if g.circuit == CIRCUIT and g.family == "program"})
        retained = {topic: retain for topic, _, retain in publisher.messages}
        for key, program in programs.items():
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
            self.assertIn("write", program, key)  # open, or closed here with the binding the write would take
            self.assertEqual(program.get("regulation") == REGULATION, not program["stored_only"], key)
        self.assertEqual(publisher.last(programs["fs1/heating1"]["read"]["topic"])["days"]["1"], ["06:30-18:00"])
        self.assertEqual({k for k, p in programs.items() if p["stored_only"]},
                         {"fs1/dhw_stored", "fs1/circulation_stored"})
        # ebusd loaded the write definitions of the slots of one program
        self.assertEqual({k: p["write_state"] for k, p in programs.items()}, {
            "fs1/heating1": "open", "fs1/heating2": "closed_here", "fs1/heating3": "closed_here",
            "fs1/dhw_stored": "closed_here", "fs1/circulation_stored": "closed_here"})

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
        closed = programs["fs1/heating2"]
        self.assertEqual(closed["write"]["topic"], closed["read"]["topic"] + "/set")
        writes = len(bus.writes)
        result = await self._result(bridge, publisher, closed["write"]["topic"], {"days": {"1": []}})
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        self.assertEqual(len(bus.writes), writes)

    async def test_write_state_of_programs(self) -> None:
        """Every slot definition loaded: the five programs are open, the two the installation does not follow
        too. And the states this circuit does not show, on the programs of the other room units."""
        config = Config(base_topic=BASE, writes_enabled=True)
        model = Model.load(config.metadata_path)
        bus = Bus()
        slots = [key for group in model.groups.values() if group.circuit == CIRCUIT and group.family == "program"
                 for key in group.members]
        bus.defs[CIRCUIT] = [_slot_def(CIRCUIT, key.split("/", 1)[1], "35", f"{index // 256 + 0x30:02x}{index % 256:02x}")
                             for index, key in enumerate(slots)]
        engine = WeishauptEngine(config, client=bus)
        await engine.start()
        document = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual(Counter(p["write_state"] for p in document["programs"]), {"open": 5})
        self.assertEqual([p["id"] for p in document["programs"] if p["stored_only"] and p["write_state"] == "open"],
                         ["fs1/dhw_stored", "fs1/circulation_stored"])
        self.assertEqual(_schema_errors(document), [])
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], []))
        # a program kept by another device is read-only here, whatever ebusd loaded; one proven and not loaded
        # is closed here
        state = descriptor.program_write_state
        self.assertEqual(state(model, model.groups["fs2/heating1"], engine.programs), "read_only")
        self.assertEqual(model.shared_group(model.groups["fs2/heating1"]).key, "fs1/heating1")
        self.assertEqual(state(model, model.groups["fs3/heating1"], engine.programs), "closed_here")
        self.assertEqual(state(model, model.groups["fs1/heating1"], engine.programs), "open")
        # the schema holds a program to its state as it holds a setting
        wrong = json.loads(json.dumps(document))
        wrong["programs"][0].pop("write_state")
        self.assertTrue(_schema_errors(wrong))
        wrong = json.loads(json.dumps(document))
        wrong["programs"][0].pop("write")
        self.assertTrue(_schema_errors(wrong))  # open without a write binding
        wrong["programs"][0]["write_state"] = "read_only"
        self.assertEqual(_schema_errors(wrong), [])
        wrong = json.loads(json.dumps(document))
        wrong["programs"][0]["write_state"] = "unknown"
        self.assertTrue(_schema_errors(wrong))  # a write binding on a program of unknown state

    # ---- write bindings -------------------------------------------------------------------------------------

    async def test_write_bindings_are_what_the_bridge_accepts(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        self._fill(bus, engine, document)
        await bridge.poll_pass()
        user_topic, installer_topic = f"{BASE}/{CIRCUIT}/set", f"{BASE}/{CIRCUIT}/installer/set"
        states: dict[Any, list[str]] = {}
        levels: dict[str, list[str]] = {"user": [], "installer": []}
        for key, parameter in document["parameters"].items():
            state = parameter.get("write_state")
            states.setdefault(state, []).append(key)
            if state != "open":
                continue
            write, field = parameter["write"], parameter["fields"][0]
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

        self.assertEqual(levels["user"], ["fs1/RoomNormalTemp", "fs1/RoomSetbackTemp", "fs1/DHWSetpoint"])
        self.assertIn("fs1/GradientCurve", levels["installer"])
        self.assertIn("fs1/SupplyMaxTemp", levels["installer"])
        self.assertEqual(len(levels["installer"]), 13)
        # proven by the definitions but without a range: the bridge refuses them, the descriptor says closed here
        self.assertEqual(states["closed_here"],
                         ["fs1/ControlVariation", "fs1/HolidayStartThird", "fs1/HolidayEndThird"])
        # settings the definitions give no write conditions: read-only by nature or never proven, they do not say
        self.assertEqual(len(states["unknown"]), 11)
        self.assertIn("fs1/HeatingCircuitType", states["unknown"])
        self.assertTrue(all(document["parameters"][key]["kind"] == "setting" for key in states["unknown"]))
        # values that are not settings: no state, no write
        self.assertEqual(len(states[None]), 21)
        self.assertIn("fs1/RoomTemp", states[None])
        self.assertNotIn("read_only", states)
        self.assertNotIn("unproven", states)
        sent = len(bus.writes)
        for key in states["closed_here"] + states["unknown"] + states[None]:
            parameter = document["parameters"][key]
            self.assertEqual("write" in parameter, key in states["closed_here"], key)
            for topic in (user_topic, installer_topic):
                result = await self._result(bridge, publisher, topic, place(parameter["read"]["key"], 1, confirm=True))
                self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"), key)
        self.assertEqual(len(bus.writes), sent)
        for key in states["closed_here"]:  # their binding is the one the write would take
            write = document["parameters"][key]["write"]
            self.assertEqual((write["topic"], write["mqtt_level"]), (installer_topic, "installer"), key)
            self.assertNotIn("target", write, key)

    async def test_write_state_follows_the_definitions_ebusd_loaded(self) -> None:
        """With an ebusd that loaded two write definitions only, the other proven settings are closed here, where
        the schema-1 metadata of `bridge/metadata` says `readonly`, and the bridge refuses them."""
        bus, publisher, engine, bridge = await self._bridge(full=False)
        document, metadata = engine.descriptor(), engine.filtered_metadata()
        for key, parameter in document["parameters"].items():
            level = parameter["write"]["mqtt_level"] if parameter.get("write_state") == "open" else "readonly"
            self.assertEqual(level, metadata["messages"][key]["mqtt_level"], key)
            self.assertEqual("write" in parameter, engine.model.messages[key].write is not None, key)
        self.assertEqual(Counter(p.get("write_state") for p in document["parameters"].values()),
                         {"open": 2, "closed_here": 17, "unknown": 11, None: 21})
        gradient = document["parameters"]["fs1/GradientCurve"]
        self.assertEqual(gradient["write_state"], "closed_here")
        self.assertEqual((gradient["fields"][0]["min"], gradient["fields"][0]["max"]), (2.5, 40))  # still documented
        result = await self._result(bridge, publisher, gradient["write"]["topic"],
                                    place(gradient["write"]["key"], 15.0, confirm=True))
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        self.assertEqual(bus.writes, [])
        self.assertEqual(document["parameters"]["fs1/RoomNormalTemp"]["write_state"], "open")

    async def test_write_state_is_closed_where_ebusd_cannot_send_the_write(self) -> None:
        """An ebusd without the run-time checksum sends no write unless the configuration allows it: that holds
        for the installation, so the descriptor says it, where `bridge/metadata` still gives the level."""
        bus, publisher, engine, bridge = await self._bridge(stock_ebusd=True)
        self.assertEqual(engine.checksum_capability, "absent")
        document = json.loads(json.dumps(engine.descriptor()))
        self.assertEqual(Counter(p.get("write_state") for p in document["parameters"].values()),
                         {"closed_here": 19, "unknown": 11, None: 21})
        self.assertEqual(Counter(p["write_state"] for p in document["programs"]), {"closed_here": 5})
        self.assertEqual(_schema_errors(document), [])
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], []))
        self._fill(bus, engine, document)
        setting = document["parameters"]["fs1/RoomNormalTemp"]
        result = await self._result(bridge, publisher, setting["write"]["topic"], place(setting["write"]["key"], 20.0))
        self.assertEqual((result["status"], result["reason"]), ("refused", "stock_ebusd_not_allowed"))
        self.assertEqual(bus.writes, [])
        self.assertEqual(engine.filtered_metadata()["messages"]["fs1/RoomNormalTemp"]["mqtt_level"], "user")
        # allowed by the configuration: open again, and the write goes out
        bus, publisher, engine, bridge = await self._bridge(stock_ebusd=True, allow_stock_ebusd=True)
        document = engine.descriptor()
        self.assertEqual(Counter(p.get("write_state") for p in document["parameters"].values())["open"], 16)
        self._fill(bus, engine, document)
        setting = document["parameters"]["fs1/RoomNormalTemp"]
        result = await self._result(bridge, publisher, setting["write"]["topic"], place(setting["write"]["key"], 20.0))
        self.assertEqual(result["status"], "ok", result)
        # a setting that needs ebusd's own address 31 is closed when ebusd has another: none on this circuit
        _, _, engine, _ = await self._bridge()
        engine.own_address = "01"
        self.assertEqual(Counter(p.get("write_state") for p in engine.descriptor()["parameters"].values())["open"], 16)
        self.assertTrue(all(spec.ebusd_source == "ff" for spec in engine.specs.values() if spec.circuit == CIRCUIT))
        self.assertEqual([p["id"] for p in engine.descriptor()["programs"] if p["write_state"] == "open"],
                         ["fs1/heating1"])

    async def test_descriptor_says_the_structure_and_points_at_the_state_of_the_moment(self) -> None:
        """Turning a write switch changes what the bridge accepts now, not the descriptor: it is not published
        again, and the values it points at in `bridge/info` tell whether a level is open."""
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        self._fill(bus, engine, document)
        await bridge.publish_startup()
        await bridge.poll_pass()
        switches = document["bridge"]["write_switches"]
        user = document["parameters"]["fs1/DHWSetpoint"]
        installer = document["parameters"]["fs1/SupplyMaxTemp"]

        def is_open(level: str) -> bool:
            values = [resolve(publisher.last(binding["topic"]), binding["key"]) for binding in switches[level]]
            self.assertTrue(all(isinstance(value, bool) for value in values), values)
            return all(values)

        async def write(parameter: dict[str, Any], value: float) -> dict[str, Any]:
            binding = parameter["write"]
            return await self._result(bridge, publisher, binding["topic"], place(binding["key"], value, confirm=True))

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
        opened = [p for p in document["parameters"].values() if p.get("write_state") == "open"]
        targets = [p["write"]["target"] for p in opened]
        self.assertEqual(len(set(targets)), len(targets))  # on this circuit every setting has a register of its own
        self.assertEqual(targets[0], "35:0102")  # fs1/RoomNormalTemp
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
            if spec.circuit != CIRCUIT or spec.values is not None:
                continue
            field = document["parameters"][key]["fields"][0]
            self.assertEqual((field["min"], field["max"], field["step"]), (spec.minimum, spec.maximum, spec.step), key)
            self.assertEqual(field.get("unit"), spec.unit, key)
            checked += 1
        self.assertGreater(checked, 10)
        setback = document["parameters"]["fs1/RoomSetbackTemp"]  # its range is in the write conditions only
        self.assertEqual((setback["fields"][0]["min"], setback["fields"][0]["max"]), (10, 21.5))
        self.assertEqual(setback["write"]["linked_bounds"], {"below": "fs1/RoomNormalTemp"})
        self.assertEqual(document["parameters"]["fs1/RoomNormalTemp"]["write"]["linked_bounds"],
                         {"above": "fs1/RoomSetbackTemp"})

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
        bus, publisher, engine, bridge = await self._bridge(metadata_path=HERE / "data" / "metadata-2.0.0.json")
        document = engine.descriptor()
        self.assertEqual(document["bridge"]["content_version"], "2.0.0")
        parameter = document["parameters"]["fs1/SwitchOnRuntime"]
        self.assertEqual(parameter["fields"], [{"name": "value", "type": "UIN", "unit": "min", "min": 0, "max": 240,
                                                "step": 15}])
        self._fill(bus, engine, document)
        await bridge.poll_pass()
        write = parameter["write"]
        self.assertEqual(self._value(publisher, parameter), 0)
        result = await self._result(bridge, publisher, write["topic"], place(write["key"], 45, confirm=True))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self._value(publisher, parameter), 45)  # register value 3, published in minutes
        self.assertEqual(_schema_errors(document), [])
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], []))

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

    async def test_republished_when_the_circuit_appears(self) -> None:
        _, publisher, engine, bridge = await self._bridge()
        engine.present_circuits.remove(CIRCUIT)  # the room unit has not answered the scan yet
        await bridge.publish_startup()
        first = publisher.last(f"{BASE}/bridge/descriptor")
        self.assertEqual((first["regulations"], first["parameters"], first["devices"]), ([], {}, []))
        self.assertNotIn("programs", first)
        await bridge.poll_pass()  # the pass asks ebusd for its devices: the circuit is there now
        second = publisher.last(f"{BASE}/bridge/descriptor")
        self.assertEqual([r["id"] for r in second["regulations"]], [REGULATION])
        self.assertEqual(len(publisher.all(f"{BASE}/bridge/descriptor")), 2)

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
