"""The regulation descriptor of `fs1` against the bridge itself (no bus, no broker).

The descriptor says where a value is read and where it is written. These tests take it at its word: every read
binding is looked up in the state the bridge publishes from a simulated bus, and every write binding is published
to the bridge, which must accept it on that topic and refuse it on the topic of the other level.

The format is `docs/regulation-descriptor.md`, its JSON Schema `docs/regulation-descriptor.schema.json`: the
document the bridge builds must validate it, and so must the examples of the specification.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path
from typing import Any

import jsonschema

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from test_bridge import FakeEbusdClient, FakePublisher, _hc1_slot_defs, _wcrc_def  # noqa: E402
from weishaupt2mqtt import descriptor  # noqa: E402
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


def _validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _schema_errors(document: dict[str, Any]) -> list[str]:
    return [f"{'/'.join(map(str, e.path))}: {e.message}" for e in _validator().iter_errors(document)]


def _published(message: Message) -> bool:
    """A message the reading loop puts in `<circuit>/state`."""
    return message.circuit == CIRCUIT and message.kind != "program_slot" and message.poll is not None


def _write_definitions(model: Model) -> list[Any]:
    """A write definition, as ebusd would have loaded it, for every setting of the circuit the metadata proves
    writable. The registers are made up: nothing here goes to a bus."""
    definitions = []
    for index, message in enumerate(m for m in model.messages.values() if m.circuit == CIRCUIT):
        fld = single_setting(message)
        if fld is None:
            continue
        if fld.values:
            divisor = ";".join(f"{raw}={name}" for raw, name in sorted(fld.values.items(), key=lambda i: int(i[0])))
        else:
            divisor = "" if (fld.divisor or 1) == 1 else str(fld.divisor)
        register = f"{0x40 + index % 0x80:02x}{0x20 + index // 0x80:02x}"
        definitions.append(_wcrc_def(CIRCUIT, message.name, "35", register, fld.type, divisor, fld.unit or ""))
    return definitions


class Bus(FakeEbusdClient):
    """The stand-in of `test_bridge`, which also keeps a written choice (value list) and a negative number."""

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
    async def _bridge(self, *, full: bool = True, **more: Any) -> tuple[Bus, FakePublisher, WeishauptEngine, MqttBridge]:
        """A bridge on a simulated bus. `full`: ebusd loaded the write definition of every provable setting of the
        circuit; otherwise only the few of `test_bridge`, as on an ebusd with older definitions."""
        config = Config(**{"base_topic": BASE, "writes_enabled": True, "installer_writes_enabled": True, **more})
        bus = Bus()
        if full:
            bus.defs[CIRCUIT] = [*_write_definitions(Model.load(config.metadata_path)), *_hc1_slot_defs()]
        engine = WeishauptEngine(config, client=bus)
        await engine.start()
        publisher = FakePublisher()
        return bus, publisher, engine, MqttBridge(config, engine, publisher)

    def _fill(self, bus: Bus, engine: WeishauptEngine, document: dict[str, Any]) -> dict[str, Any]:
        """Give the simulated bus a value for every message of the circuit, and return what each parameter must
        then read: a number of its own, or an entry of its value list. A writable setting starts at an end of its
        range (the upper one when another setting must stay below it), so that the write tests have room."""
        expected: dict[str, Any] = {}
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
            expected[message.key] = values if len(values) > 1 else next(iter(values.values()))
        return expected

    async def _result(self, bridge: MqttBridge, publisher: FakePublisher, topic: str, payload: dict[str, Any]) -> dict[str, Any]:
        before = len(publisher.all(f"{BASE}/{CIRCUIT}/result"))
        await bridge.handle_message(topic, json.dumps(payload))
        results = publisher.all(f"{BASE}/{CIRCUIT}/result")
        self.assertEqual(len(results), before + 1, f"one result expected for {topic}")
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
        # the schema does refuse a document that breaks the format
        for broken in ({"kind": "boiler"}, {"label": "Heating circuit 1"}):
            wrong = json.loads(json.dumps(document))
            wrong["regulations"][0].update(broken)
            self.assertTrue(_schema_errors(wrong), broken)
        wrong = json.loads(json.dumps(document))
        del wrong["parameters"]["fs1/RoomNormalTemp"]["write"]["key"]
        self.assertTrue(_schema_errors(wrong))

    async def test_examples_of_the_specification_are_valid_and_current(self) -> None:
        """Every whole document quoted in the specification validates the schema, and the one of this bridge is
        what the bridge builds: the same parameters and program, word for word."""
        blocks = re.findall(r"```json\n(.*?)\n```", SPECIFICATION.read_text(encoding="utf-8"), flags=re.S)
        documents = [d for d in map(json.loads, blocks) if "schema" in d]
        self.assertEqual([d["bridge"]["name"] for d in documents], ["weishaupt2mqtt", "example-modbus-bridge"])
        for document in documents:
            self.assertEqual(_schema_errors(document), [], document["bridge"]["name"])
            for regulation in document["regulations"]:  # an example names nothing it does not show
                named = [*filter(None, regulation["loop"].values()), *regulation.get("watch", []),
                         *regulation["parameters"]]
                self.assertLessEqual(set(named), set(document["parameters"]))
        _, _, engine, _ = await self._bridge(base_topic="weishaupt")
        built, quoted = json.loads(json.dumps(engine.descriptor())), documents[0]
        for section in ("schema", "bridge", "languages", "status", "devices"):
            self.assertEqual(quoted[section], built[section], section)
        self.assertGreater(len(quoted["parameters"]), 3)
        for key, parameter in quoted["parameters"].items():
            self.assertEqual(parameter, built["parameters"][key], key)
        for program in quoted["programs"]:
            self.assertIn(program, built["programs"])
        for group in quoted["groups"]:
            self.assertIn(group, built["groups"])

    async def test_head_of_the_document(self) -> None:
        _, _, engine, _ = await self._bridge(max_writes_per_hour=12)
        document = engine.descriptor()
        self.assertEqual(document["schema"], 1)
        raw = engine.raw_metadata["definitions"]
        self.assertEqual(document["bridge"], {
            "name": "weishaupt2mqtt",
            "content_version": raw["version"],
            "commit": raw["commit"],
            "sidecar_sha256": raw["sidecar_sha256"],
            "write_limit": {"max_per_hour": 12, "min_interval_s": MIN_INTERVAL},  # the limit in force, not the default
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
        devices = {d["id"] for d in document["devices"]}
        programs = {p["id"] for p in document["programs"]}
        groups = {g["id"]: g for g in document["groups"]}
        (regulation,) = document["regulations"]
        self.assertEqual((regulation["id"], regulation["kind"]), (REGULATION, "heating_circuit"))
        self.assertEqual(regulation["loop"], {"setpoint": "fs1/RoomNormalTemp", "measured": "fs1/RoomTemp",
                                              "actuator": None})
        self.assertIn(regulation["device"], devices)
        named = [regulation["loop"]["setpoint"], regulation["loop"]["measured"], *regulation["watch"],
                 *regulation["parameters"]]
        for key in named:
            self.assertIn(key, parameters)
        self.assertEqual(len(set(regulation["parameters"])), len(regulation["parameters"]))
        for program in regulation["programs"]:
            self.assertIn(program, programs)
        self.assertEqual(regulation["programs"], ["fs1/heating1", "fs1/heating2", "fs1/heating3"])
        self.assertEqual(regulation["faults"], [])  # the room unit has no fault memory the bridge publishes
        self.assertNotIn("faults", document)
        for key, parameter in parameters.items():
            self.assertIn(parameter["device"], devices, key)
            self.assertIn(parameter["group"], groups, key)  # every group named has a label
            self.assertEqual(set(groups[parameter["group"]]["label"]), set(document["languages"]), key)
            self.assertEqual(set(parameter["label"]), set(document["languages"]), key)
            self.assertEqual(parameter.get("regulation") == REGULATION, key in regulation["parameters"], key)
            for other in parameter.get("write", {}).get("linked_bounds", {}).values():
                self.assertIn(other, parameters, key)
        # every message of the circuit the reading loop publishes is described, and nothing else
        self.assertEqual(set(parameters), {m.key for m in engine.model.messages.values() if _published(m)})
        self.assertFalse([key for key in parameters if engine.model.messages[key].kind == "program_slot"])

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

    async def test_reading_period_is_the_one_of_the_reading_loop(self) -> None:
        for intervals in ({}, {"poll_passive_interval": 20.0, "poll_cyclic_interval": 50.0,
                               "poll_program_interval": 900.0}):
            _, _, engine, bridge = await self._bridge(**intervals)
            config, document = engine.config, engine.descriptor()

            def period(interval: float) -> float:
                """Seconds from one pass that reads this class to the next, counted on `MqttBridge._due`."""
                for tick in range(1, 100000):
                    bridge.tick = tick
                    if bridge._due(interval):
                        return tick * config.poll_passive_interval
                raise AssertionError("never due")

            by_class = {"passive": period(config.poll_passive_interval), "cyclic": period(config.poll_cyclic_interval),
                        "on_demand": period(config.poll_program_interval)}
            classes = set()
            for key, parameter in document["parameters"].items():
                poll = engine.model.messages[key].poll
                classes.add(poll)
                self.assertEqual(parameter["read"]["cadence_s"], by_class[poll], key)
            self.assertEqual(classes, {"passive", "cyclic", "on_demand"})
            (regulation,) = document["regulations"]
            measured = document["parameters"][regulation["loop"]["measured"]]
            self.assertEqual(regulation["cadence_s"], measured["read"]["cadence_s"])
        self.assertEqual(by_class, {"passive": 20.0, "cyclic": 40.0, "on_demand": 900.0})  # 50 s is two passes of 20 s

    # ---- read bindings --------------------------------------------------------------------------------------

    async def test_read_bindings_find_the_value_in_the_published_state(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        expected = self._fill(bus, engine, document)
        await bridge.poll_pass()  # the first pass reads every class
        self.assertEqual(set(expected), set(document["parameters"]))
        several = 0
        for key, parameter in document["parameters"].items():
            read = parameter["read"]
            self.assertEqual(read["topic"], f"{BASE}/{CIRCUIT}/state", key)
            state = publisher.last(read["topic"])
            self.assertIn(read["key"], state, key)
            value = state[read["key"]]
            self.assertEqual(value, expected[key], key)
            fields = parameter["fields"]
            if len(fields) == 1:
                self.assertNotIsInstance(value, dict, key)  # one field: the value itself
                values = {fields[0]["name"]: value}
            else:
                several += 1
                self.assertEqual(set(value), {f["name"] for f in fields}, key)  # several: one entry per field
                values = value
            for field in fields:
                if "value_labels" in field:
                    self.assertIn(values[field["name"]], field["value_labels"], key)
                else:
                    self.assertIsInstance(values[field["name"]], (int, float), key)
        self.assertEqual(several, 1)  # fs1/PowerDemand
        # every value of the circuit was told apart: no two numbers without a range are the same
        free = [expected[k] for k, p in document["parameters"].items()
                if len(p["fields"]) == 1 and "value_labels" not in p["fields"][0] and "min" not in p["fields"][0]]
        self.assertEqual(len(free), len(set(free)))
        # a sensor that is not fitted reads null, never the replacement value of the bus
        bus.values[(CIRCUIT, "OutsideMixedTemp")] = ("-100.0",)
        bridge.tick = 0
        await bridge.poll_pass()
        binding = document["parameters"]["fs1/OutsideMixedTemp"]["read"]
        self.assertIsNone(publisher.last(binding["topic"])[binding["key"]])

    async def test_program_bindings_read_and_write_the_week(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        for slot in (1, 2, 3):
            bus.values[(CIRCUIT, f"HCProgram1Tue{slot}")] = UNUSED_SLOT
        document = engine.descriptor()
        await bridge.poll_pass()
        programs = {p["id"]: p for p in document["programs"]}
        self.assertEqual(set(programs), {f"{CIRCUIT}/{g.id}" for g in engine.model.groups.values()
                                         if g.circuit == CIRCUIT and g.family == "program"})
        for key, program in programs.items():
            self.assertEqual(program["format"], "weekly_intervals", key)
            payload = publisher.last(program["read"]["topic"])
            self.assertEqual(list(payload["days"]), [str(day) for day in range(1, 8)], key)
            for day in payload["days"].values():
                self.assertTrue(all(INTERVAL.match(part) for part in day), key)
            self.assertEqual(payload["writable"], program["writable"], key)
            self.assertEqual(payload["shared_with"], program["shared_with"], key)
            self.assertEqual("write" in program, program["writable"], key)
            self.assertEqual(program.get("regulation") == REGULATION, not program["stored_only"], key)
        self.assertEqual(publisher.last(programs["fs1/heating1"]["read"]["topic"])["days"]["1"], ["06:30-18:00"])
        self.assertEqual({k for k, p in programs.items() if p["stored_only"]},
                         {"fs1/dhw_stored", "fs1/circulation_stored"})

        # writable: the week is written on `write.topic` and read back on `read.topic`
        program = programs["fs1/heating1"]
        self.assertEqual(program["write"]["mqtt_level"], "user")
        result = await self._result(bridge, publisher, program["write"]["topic"], {"days": {"2": ["07:00-09:00"]}})
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(publisher.last(program["read"]["topic"])["days"]["2"], ["07:00-09:00"])
        # and the constraints announced are those the bridge holds a day to
        limit, step = program["constraints"]["max_intervals_per_day"], program["constraints"]["step_minutes"]
        too_many = [f"{hour:02d}:00-{hour:02d}:30" for hour in range(6, 6 + limit + 1)]
        result = await self._result(bridge, publisher, program["write"]["topic"], {"days": {"3": too_many}})
        self.assertEqual((result["status"], result["reason"]), ("refused", "bad_day_too_many"))
        result = await self._result(bridge, publisher, program["write"]["topic"],
                                    {"days": {"3": [f"07:{step - 5:02d}-09:00"]}})
        self.assertEqual((result["status"], result["reason"]), ("refused", "bad_day_quarter"))

        # not writable (ebusd loaded no write definition of its slots): no write binding, and the bridge refuses
        closed = programs["fs1/heating2"]
        self.assertFalse(closed["writable"])
        writes = len(bus.writes)
        result = await self._result(bridge, publisher, closed["read"]["topic"] + "/set", {"days": {"1": []}})
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        self.assertEqual(len(bus.writes), writes)

    # ---- write bindings -------------------------------------------------------------------------------------

    async def test_write_bindings_are_what_the_bridge_accepts(self) -> None:
        bus, publisher, engine, bridge = await self._bridge()
        document = engine.descriptor()
        self._fill(bus, engine, document)
        await bridge.poll_pass()
        user_topic, installer_topic = f"{BASE}/{CIRCUIT}/set", f"{BASE}/{CIRCUIT}/installer/set"
        levels: dict[str, list[str]] = {"user": [], "installer": [], "readonly": [], "none": []}
        for key, parameter in document["parameters"].items():
            write = parameter.get("write")
            levels[write["mqtt_level"] if write else "none"].append(key)
            if write is None or write["mqtt_level"] == "readonly":
                continue
            field = parameter["fields"][0]
            state = publisher.last(parameter["read"]["topic"])
            if "value_labels" in field:
                target: Any = next(name for name in field["value_labels"] if name != state[parameter["read"]["key"]])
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

            # 1. on the topic of the other level: refused before anything goes to the bus
            other = user_topic if installer else installer_topic
            result = await self._result(bridge, publisher, other, {write["key"]: target, "confirm": True})
            self.assertEqual((result["status"], result["reason"]),
                             ("refused", "installer_topic_required" if installer else "wrong_level_topic"), key)
            # 2. on its own topic, a value past the range announced: refused
            if beyond is not None:
                result = await self._result(bridge, publisher, write["topic"], {write["key"]: beyond, "confirm": True})
                self.assertEqual((result["status"], result["reason"]), ("refused", "out_of_range"), key)
                result = await self._result(bridge, publisher, write["topic"],
                                            {write["key"]: target + field["step"] / 2, "confirm": True})
                self.assertEqual((result["status"], result["reason"]), ("refused", "invalid_step"), key)
            # 3. on its own topic without the confirmation it announces: nothing sent
            if write["confirm_required"]:
                result = await self._result(bridge, publisher, write["topic"], {write["key"]: target})
                self.assertEqual(result["status"], "confirmation_required", key)
            self.assertEqual(len(bus.writes), sent, key)
            # 4. on its own topic, as announced: written, and the read binding gives the new value
            payload = {write["key"]: target, **({"confirm": True} if write["confirm_required"] else {})}
            result = await self._result(bridge, publisher, write["topic"], payload)
            self.assertEqual(result["status"], "ok", (key, result))
            self.assertEqual(len(bus.writes), sent + 1, key)
            self.assertEqual(publisher.last(parameter["read"]["topic"])[parameter["read"]["key"]], target, key)

        self.assertEqual(levels["user"], ["fs1/RoomNormalTemp", "fs1/RoomSetbackTemp", "fs1/DHWSetpoint"])
        self.assertIn("fs1/GradientCurve", levels["installer"])
        self.assertIn("fs1/SupplyMaxTemp", levels["installer"])
        self.assertGreaterEqual(len(levels["installer"]), 10)
        # proven by the definitions but without a range: the bridge refuses them, the descriptor says so
        self.assertEqual(levels["readonly"], ["fs1/ControlVariation", "fs1/HolidayStartThird", "fs1/HolidayEndThird"])
        self.assertIn("fs1/RoomTemp", levels["none"])
        self.assertIn("fs1/HeatingCircuitType", levels["none"])  # a setting the definitions never open
        sent = len(bus.writes)
        for key in levels["readonly"] + levels["none"]:
            name = document["parameters"][key]["name"]
            for topic in (user_topic, installer_topic):
                result = await self._result(bridge, publisher, topic, {name: 1, "confirm": True})
                self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"), key)
        self.assertEqual(len(bus.writes), sent)

    async def test_write_level_follows_the_definitions_ebusd_loaded(self) -> None:
        """With an ebusd that loaded two write definitions only, the others are announced `readonly`, as the
        schema-1 metadata of `bridge/metadata` already does, and the bridge refuses them."""
        bus, publisher, engine, bridge = await self._bridge(full=False)
        document, metadata = engine.descriptor(), engine.filtered_metadata()
        for key, parameter in document["parameters"].items():
            level = parameter["write"]["mqtt_level"] if "write" in parameter else "readonly"
            self.assertEqual(level, metadata["messages"][key]["mqtt_level"], key)
            self.assertEqual("write" in parameter, engine.model.messages[key].write is not None, key)
        gradient = document["parameters"]["fs1/GradientCurve"]
        self.assertEqual(gradient["write"]["mqtt_level"], "readonly")
        self.assertEqual((gradient["fields"][0]["min"], gradient["fields"][0]["max"]), (2.5, 40))  # still documented
        result = await self._result(bridge, publisher, gradient["write"]["topic"],
                                    {gradient["write"]["key"]: 15.0, "confirm": True})
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        self.assertEqual(bus.writes, [])
        self.assertEqual(document["parameters"]["fs1/RoomNormalTemp"]["write"]["mqtt_level"], "user")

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
        write, read = parameter["write"], parameter["read"]
        self.assertEqual(publisher.last(read["topic"])[read["key"]], 0)
        result = await self._result(bridge, publisher, write["topic"], {write["key"]: 45, "confirm": True})
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(publisher.last(read["topic"])[read["key"]], 45)  # register value 3, published in minutes
        self.assertEqual(_schema_errors(document), [])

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
