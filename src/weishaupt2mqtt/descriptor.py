"""The regulation descriptor: what the bridge can regulate, read and write, as one machine-readable document.

Published retained on `<base_topic>/bridge/descriptor`, beside the schema-1 metadata of `bridge/metadata`, which is
not changed. The descriptor has its own numbering (`schema: 1`); the topic tells the two documents apart. It names
the regulations (a control loop: setpoint, measured value, actuator), and for each parameter where its value is read
(`read.topic`, `read.key`) and where it is written (`write.topic`, `write.key`), so that a client needs no table of
its own. It says what can be written in principle on this installation, not what is open at the moment (the write
switches are in `bridge/info`, which it points at), and it is not a safety control: the bridge checks every write
whatever the descriptor says. The format is `docs/regulation-descriptor.md`.

It describes every device whose circuit answers on the bus: the room units, the heating modules, the system
manager and the boilers, with every value the reading loop publishes in a `<circuit>/state` topic, and their weekly
programs. No Home Assistant dependency.

What is built from what:

- the parameters, their units, ranges, value lists, menus and manual codes: the metadata of the definitions
  release (`Model`, and the raw document for what `Model` does not keep);
- which message is the setpoint, the measured value and the actuator of a loop, and which values belong to it:
  `LOOPS` below, held by hand per type of device, because the metadata does not say it;
- which heating module drives the circuit of a room unit: the option `room_unit_modules` of the configuration,
  empty by default, because that is a fact of the installation;
- whether a setting is open to writes: the write specs of the running bridge (`WriteSpec`), so that the descriptor
  announces a write as open only where the bridge accepts one (metadata conditions *and* a write definition ebusd
  loaded);
- the reading period and the age of what is read: the intervals of the configuration, as the reading loop uses them.

The fault memory of a boiler is a block of `faults`: a `history` read on `<circuit>/faults` (most recent first,
the reading loop puts it in order from the memory's pointer), and a catalogue of the codes shared by the gas boilers
(`fault_catalogues`, from the vendor code list `wtc-gb-faults` or the descriptions of the fault counters); the oil
boiler (`ob`) has a catalogue of its own in its block, from the lists its history names (none in 2.4.0). The fault
counters are also values of `<circuit>/state`, and are described there as well. No block has an `active` link, so
no catalogue entry carries a `value`: the pending fault of the manager (`ka/ErrorStatus`) stays a `state`, until a
pending-fault value has been seen on a real bus (open point of the spec).
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from . import __version__, faults
from .config import Config
from .guard import MIN_INTERVAL
from .model import Device, Field, Group, Message, Model, single_setting
from .programs import SLOTS, Program
from .writes import RISKS, TIME, TYPES, WriteSpec, linked

SCHEMA = 1
BRIDGE_NAME = "weishaupt2mqtt"
TOPIC = "bridge/descriptor"
PROGRAM_FORMAT = "weekly_intervals"
PROGRAM_STEP_MINUTES = 15
TIME_FORMAT = "time_of_day"
# The reading class of a message (`poll` in the metadata) and the interval of the configuration it is read at.
INTERVALS = {"passive": "poll_passive_interval", "cyclic": "poll_cyclic_interval", "on_demand": "poll_program_interval"}
PASSIVE_MAX_AGE = 3600  # the age up to which the reading loop takes what ebusd heard (`WeishauptEngine.poll_messages`)
# A manual's code at the end of a label, `Flow temperature (i35)`: an info code `i<n>` or a parameter code `P<n>`.
_VENDOR_CODE = re.compile(r"\s*\(([iP]\d+)\)\s*$")


@dataclass(frozen=True)
class Loop:
    """One control loop of a type of device. The metadata knows devices, circuits and menus, not loops: which
    message is the setpoint, which the measured value, which values belong to the loop and which outputs steer
    it, is written here.

    A loop point (`setpoint`, `measured`, a `watch` entry, an actuator) is one value: a message of one field, or
    one field of a message of several, written `<circuit>/<Message>#<field>` here. `setpoint_setting` is always a
    whole message: a field of another kind is read-only (decision Q8). An actuator is a `(role, point)` pair.

    In the texts, `{c}` is the circuit of a device that has one, `{n}` the number at the end of the identifier of
    the device (`room2`: 2), `{m}` the circuit of the heating module the configuration gives a room unit, `{b}` (in
    `watch` only) each gas boiler of the cascade (`loops_of`)."""

    id: str
    kind: str  # heating_circuit, cascade, heat_generator, room, ventilation, dhw, other
    label: dict[str, str]
    setpoint: str | None = None  # the setpoint in force (a point)
    setpoint_setting: str | None = None  # the setting one changes to move it (a message, never a field)
    measured: str | None = None  # a point
    actuators: tuple[tuple[str, str], ...] = ()  # (role, point)
    watch: tuple[str, ...] = ()  # points
    # Followed, and steered, only when the configuration names the module of the room unit.
    linked_watch: tuple[str, ...] = ()
    linked_actuators: tuple[tuple[str, str], ...] = ()
    # Which live values, states and settings are those of the loop: the ones of these circuits, of these menus
    # only when the device has several loops, and the messages named whatever their menu.
    circuits: tuple[str, ...] = ("{c}",)
    menus: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    programs: tuple[str, ...] = ()  # the circuits whose programs, when the installation follows them, are its own


# Per type of device (`devices[].type` of the metadata). The circuit names of the system manager (`ka`, its own
# heating circuit `em1`) and of the boilers the cascade follows are those of the definitions. Nothing here names an
# installation: which module serves which room unit is the option `room_unit_modules`. Which value is a setpoint,
# a measured value or an actuator is read from the manuals and is marked "to validate" in the spec.
LOOPS: dict[str, tuple[Loop, ...]] = {
    "room": (
        Loop(
            id="heating_circuit_{n}",
            kind="heating_circuit",
            label={"en": "Heating circuit {n}", "fr": "Circuit de chauffage {n}", "de": "Heizkreis {n}",
                   "nl": "Stookkring {n}", "it": "Circuito di riscaldamento {n}", "pl": "Obieg grzewczy {n}"},
            setpoint="{c}/RoomSetpointTemp",  # normal, setback or frost protection, as the program has it now
            setpoint_setting="{c}/RoomNormalTemp",
            measured="{c}/RoomTemp",
            # The pump and the mixer are outputs of the module that drives this circuit: steered only when the
            # configuration names it (`room_unit_modules`); the room unit reports none of its own.
            watch=("{c}/SupplyHCSetTemp", "{c}/HeatDemandTemp", "{c}/OutsideTemp"),
            linked_watch=("{m}/SupplyHCTemp", "{m}/HcMode"),
            linked_actuators=(("pump", "{m}/HcMode#pump"), ("open", "{m}/HcMode#valveopening"),
                              ("close", "{m}/HcMode#valveclosing")),
            programs=("{c}",),
        ),
    ),
    "module": (
        Loop(
            id="module_circuit_{n}",
            kind="heating_circuit",
            label={"en": "Heating circuit of heating module {n}", "fr": "Circuit de chauffage du module d'extension {n}",
                   "de": "Heizkreis des Erweiterungsmoduls {n}", "nl": "Stookkring van uitbreidingsmodule {n}",
                   "it": "Circuito di riscaldamento del modulo di espansione {n}",
                   "pl": "Obieg grzewczy modułu rozszerzającego {n}"},
            setpoint="{c}/SupplyHCSetTemp",  # computed by the room unit: no setting; a direct read of the module
            measured="{c}/SupplyHCTemp",
            # The pump and the two mixer outputs are fields of the exchange with the room unit (à valider).
            actuators=(("pump", "{c}/HcMode#pump"), ("open", "{c}/HcMode#valveopening"),
                       ("close", "{c}/HcMode#valveclosing")),
            watch=("{c}/HcMode",),
        ),
    ),
    "manager": (
        Loop(
            id="cascade",
            kind="cascade",
            label={"en": "Boiler cascade", "fr": "Cascade de chaudières", "de": "Kaskade", "nl": "Cascade",
                   "it": "Cascata di caldaie", "pl": "Kaskada kotłów"},
            setpoint="ka/HeatDemandTemp",  # the system setpoint, from the demands of the circuits: no setting
            measured="ka/DeCoupleTemp",  # sensor B22, hydraulic separator or secondary side of the exchanger
            actuators=(("modulation", "ka/ModulationStatus"),),  # the burner modulation the manager asks for (à valider)
            # `ka/Status`: the status the manager broadcasts (definitions 3.0.0 and later; before, `broadcast/KaStatus`)
            # `{b}`: each gas boiler of the metadata (type `boiler`: `bc1` to `bc4` from the definitions 3.3.0), in
            # its order, and each automat of another series at a further place (`ob_2`, definitions 4.7.0); a boiler that
            # does not answer is left out with its values. The manager reports the status and the load of the first
            # two (`ka/Boiler1…`, `ka/Boiler2…`), and of the third and the fourth from the definitions 4.7.0.
            watch=("ka/Boiler1Status", "ka/Boiler1Power", "ka/Boiler2Status", "ka/Boiler2Power", "ka/Boiler3Status",
                   "ka/Boiler3Power", "ka/Boiler4Status", "ka/Boiler4Power", "ka/ErrorStatus",
                   "ka/OutsideTemp", "{b}/SupplyTemp", "{b}/ReturnTemp", "ka/Status"),
            circuits=("ka",),
            menus=("process", "boilers", "cascade", "separator", "buffer"),
        ),
        Loop(
            id="dhw",
            kind="dhw",
            label={"en": "Domestic hot water", "fr": "Eau chaude sanitaire", "de": "Warmwasser", "nl": "Warm water",
                   "it": "Acqua calda sanitaria", "pl": "Ciepła woda użytkowa"},
            setpoint="ka/DHWSetValue",  # normal, reduced or legionella protection, as the program has it now
            setpoint_setting="ka/DHWSetpoint",
            measured="ka/DHWTemp",  # sensor B3
            # The hot water pump is the field `dhwpump` of the status each boiler sends the manager (à valider:
            # that this bit is the cylinder loading pump).
            actuators=tuple(("pump", f"ka/Boiler{n}Status#dhwpump") for n in range(1, 5)),
            watch=tuple(f"ka/Boiler{n}Status" for n in range(1, 5)),
            circuits=("ka",),
            menus=("dhw",),
            names=("ka/DHWSetValue", "ka/DHWTemp"),
            programs=("em1",),  # the hot water and circulation programs of the manager
        ),
        Loop(
            id="manager_circuit",
            kind="heating_circuit",
            label={"en": "Heating circuit of the system manager", "fr": "Circuit de chauffage du manager de cascade",
                   "de": "Heizkreis des Kaskadenmanagers", "nl": "Stookkring van de cascademanager",
                   "it": "Circuito di riscaldamento del gestore di sistema",
                   "pl": "Obieg grzewczy menedżera systemu"},
            # Flow setpoint, flow temperature, pump and mixer are all fields of the exchange with the room unit:
            # the manager's own circuit has no direct read of its own (à valider; em1 may send "no sensor" there).
            setpoint="em1/HcMode#supplyhcsettemp",
            measured="em1/HcMode#supplyhctemp",
            actuators=(("pump", "em1/HcMode#pump"), ("open", "em1/HcMode#valveopening"),
                       ("close", "em1/HcMode#valveclosing")),
            watch=("em1/HcMode",),
            circuits=("em1", "ka"),
            menus=("circuit", "settings", "flow"),
        ),
    ),
    "boiler": (
        Loop(
            id="boiler_{n}",
            kind="heat_generator",
            label={"en": "Boiler {n}", "fr": "Chaudière {n}", "de": "Kessel {n}", "nl": "Ketel {n}",
                   "it": "Caldaia {n}", "pl": "Kocioł {n}"},
            setpoint="{c}/PowerDemand#heatdemandtemp",  # the flow temperature the manager asks of this boiler (à valider)
            measured="{c}/SupplyTemp",
            actuators=(("modulation", "{c}/Operation#load"),),  # the burner load (à valider)
            watch=("{c}/ReturnTemp", "{c}/PowerDemand", "{c}/Operation"),
        ),
    ),
    # The oil boiler WTC-OB (definitions 2.4.0 and later) reads its flow and return temperatures; no setpoint and no
    # burner output are read from it yet (à valider: which register holds the flow setpoint it follows). From the
    # definitions 3.0.0 its status broadcast is `{c}/Status` (operating phase, flame, solenoid valves, cutoff, load,
    # flow setpoint), followed here; its `supplysettemp` and `load` are not taken as setpoint and actuator until
    # they are compared with the boiler's own display.
    "oil_boiler": (
        Loop(
            id="oil_boiler",
            kind="heat_generator",
            label={"en": "Oil boiler", "fr": "Chaudière fioul", "de": "Öl-Brennwertkessel",
                   "nl": "Stookoliecondensatieketel", "it": "Caldaia a gasolio",
                   "pl": "Olejowy kocioł kondensacyjny"},
            measured="{c}/SupplyTemp",
            watch=("{c}/ReturnTemp", "{c}/Status"),
        ),
    ),
    # The gas boilers of the WTC-A series (`gas_boiler_a`, definitions 3.1): one device for two files, of which a
    # scan loads one (`ga12` or `ga315`, both at 08). Only their status broadcast is read continuously: the flow
    # temperature is its `supplytemp`. Its `supplysettemp` and `load` are not taken as setpoint and actuator, as on
    # the oil boiler, until they are compared with a boiler's own display.
    "gas_boiler_a": (
        Loop(
            id="gas_boiler_a",
            kind="heat_generator",
            label={"en": "Gas boiler", "fr": "Chaudière gaz", "de": "Gas-Brennwertkessel", "nl": "Gascondensatieketel",
                   "it": "Caldaia a gas", "pl": "Gazowy kocioł kondensacyjny"},
            measured="{c}/Status#supplytemp",
            watch=("{c}/Status",),
        ),
    ),
}
# An automat of those two series at the place 2 to 5 of a cascade (definitions 4.7.0: `oil-boiler-2`, circuit `ob_2`) is
# the boiler of that number. It has no status of its own: the manager reports it (`ka/Boiler<n>Status`). As for the
# automat that runs alone, no setpoint and no actuator are taken until they are compared with a boiler's display.
CASCADE_LOOPS: dict[str, Loop] = {
    kind: replace(LOOPS[kind][0], id="boiler_{n}", label=LOOPS["boiler"][0].label,
                  measured="{c}/SupplyTemp" if kind == "oil_boiler" else "ka/Boiler{n}Status#supplytemp",
                  watch=("{c}/ReturnTemp", "{c}/PowerDemand", "ka/Boiler{n}Status"))
    for kind in ("oil_boiler", "gas_boiler_a")}
MEMBER_KINDS = ("live", "setting", "state")  # of a loop; counters and diagnostics belong to the device only


def loops_of(device: Device, modules: dict[str, str], present: set[str] | frozenset[str] = frozenset(),
             boilers: tuple[str, ...] = ()) -> list[Loop]:
    """The loops of a device, their texts filled in. `modules`: room unit circuit -> circuit of the heating module
    that drives its circuit (the option `room_unit_modules`); a loop follows and steers `linked_*` only for a
    circuit in it. `{c}` is the device's first circuit that is `present`, else its first: a device of two files
    of which ebusd loads one (`gas_boiler_a`: `ga12` or `ga315`) is described under the one there. A run of watch
    points with `{b}` is repeated for each circuit of `boilers`, in that order (`boiler_circuits`)."""
    circuit = next((c.circuit for c in device.circuits if c.circuit in present), device.circuits[0].circuit)
    number = re.search(r"\d+$", device.id)
    words = {"c": circuit, "n": number.group() if number else "", "m": modules.get(circuit, "")}

    def text(value: str | None) -> str | None:
        return None if value is None else value.format(**words)

    def texts(values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(value.format(**words) for value in values)

    def roles(values: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
        return tuple((role, point.format(**words)) for role, point in values)

    def per_boiler(values: tuple[str, ...]) -> tuple[str, ...]:
        out: list[str] = []
        run: list[str] = []
        for value in values + ("",):
            if "{b}" in value:
                run.append(value)
                continue
            out += [entry.replace("{b}", boiler) for boiler in boilers for entry in run]
            run = []
            if value:
                out.append(value)
        return tuple(out)

    out = []
    loops = LOOPS.get(device.type, ())
    if number and device.type in CASCADE_LOOPS:
        loops = (CASCADE_LOOPS[device.type],)
    for loop in loops:
        watch = texts(per_boiler(loop.watch)) + (texts(loop.linked_watch) if words["m"] else ())
        actuators = roles(loop.actuators) + (roles(loop.linked_actuators) if words["m"] else ())
        out.append(replace(
            loop, id=text(loop.id) or loop.id,
            label={lang: text(value) or "" for lang, value in loop.label.items()},
            setpoint=text(loop.setpoint), setpoint_setting=text(loop.setpoint_setting),
            measured=text(loop.measured), actuators=actuators, watch=tuple(dict.fromkeys(watch)),
            linked_watch=(), linked_actuators=(), circuits=texts(loop.circuits),
            names=texts(loop.names), programs=texts(loop.programs)))
    return out


def boiler_circuits(model: Model) -> tuple[str, ...]:
    """The circuits of the boilers of a cascade, in the order of the metadata: `bc1` and `bc2` (devices of type
    `boiler`), `bc3` and `bc4` from the definitions 3.3.0, `bc5` and the automats of other series at the places 2 to 5
    (`ob_2`, `ga12_2`) from 4.7.0. Not the automats that run alone (`ob`, `ga12`, `ga315`)."""
    return tuple(c.circuit for d in model.devices.values()
                 if d.type == "boiler" or d.type in CASCADE_LOOPS and re.search(r"\d+$", d.id) for c in d.circuits)


def localized(label: dict[str, str], languages: tuple[str, ...]) -> dict[str, str]:
    """A label the bridge writes itself (the name of a regulation), in every language the metadata declares: the
    bridge's own text where it has one, its English text for a language it does not know."""
    return {lang: label.get(lang, label["en"]) for lang in languages or tuple(label)}


def owner(message: Message, loops: list[Loop]) -> Loop | None:
    """The loop a message belongs to: one that names it, else the first whose circuits and menus hold it. None
    for a counter or a diagnostic (software version, selected entry of a fault log), and for a value of no loop
    (the summer-time dates of the manager)."""
    if message.kind not in MEMBER_KINDS:
        return None
    for loop in loops:
        if message.key in loop.names:
            return loop
    for loop in loops:
        if message.circuit in loop.circuits and (not loop.menus or message.menu in loop.menus):
            return loop
    return None


def pointer(*tokens: str) -> str:
    """The JSON Pointer (RFC 6901) of a value under these keys: `/PowerDemand/status`."""
    return "".join("/" + token.replace("~", "~0").replace("/", "~1") for token in tokens)


def point(key: str, parameters: dict[str, dict[str, Any]], model: Model | None = None) -> str | dict[str, str] | None:
    """A loop or watch point from a resolved text: `<circuit>/<Message>` is a whole parameter (a key of
    `parameters`), `<circuit>/<Message>#<field>` one of its fields. Returns the JSON the format takes (a string,
    or `{parameter, field}`) when the value is described, None otherwise: the parameter must be there, and a
    field must be one the parameter shows. With `model`, a point written with a name a release renamed
    (`renamed_from` on the message or on the field) is the value of its name now: `LOOPS` does not lose it."""
    parameter, _, field = key.partition("#")
    if model is not None and parameter not in parameters:
        parameter = model.current_key(parameter) or parameter
    described = parameters.get(parameter)
    if described is None:
        return None
    if not field:
        return parameter
    names = {f["name"] for f in described["fields"]}
    if field not in names and model is not None and parameter in model.messages:
        field = next((f.name for f in model.messages[parameter].fields if f.renamed_from == field), field)
    return {"parameter": parameter, "field": field} if field in names else None


def split_vendor_code(label: dict[str, str]) -> tuple[str | None, dict[str, str]]:
    """(`i35`, the label without it) when every language of the label ends with the same code of the manual in
    brackets; (None, the label as it is) otherwise."""
    found = {lang: _VENDOR_CODE.search(text) for lang, text in label.items()}
    codes = {match.group(1) for match in found.values() if match}
    if not label or len(codes) != 1 or not all(found.values()):
        return None, dict(label)
    return codes.pop(), {lang: text[: m.start()] for lang, text in label.items() if (m := found[lang]) is not None}


def vendor_codes(raw: dict[str, Any] | None, label: dict[str, str] | None) -> tuple[list[dict[str, str]], dict[str, str]]:
    """(the codes of the manuals, the label without a code written in it) of a message or of a field. The codes
    are those of `vendor_codes` in the metadata (definitions 1.4.1 and later), each with the manual it comes from
    (`source`): a value named in two manuals carries both. Before those definitions, and for a value they give no
    code, it is the code written at the end of the label, when there is one, with no source."""
    written, plain = split_vendor_code(label or {})
    codes: list[dict[str, str]] = []
    for entry in (raw or {}).get("vendor_codes") or []:
        if isinstance(entry, dict) and entry.get("code"):
            code: dict[str, str] = {"code": entry["code"]}
            if entry.get("source"):
                code["source"] = entry["source"]
            codes.append(code)
    if not codes and written:
        codes = [{"code": written}]
    return codes, plain


def reading_period(config: Config, poll: str | None) -> float | None:
    """Seconds between two reads of a message of this reading class, as the reading loop paces them: a whole
    number of passes, one pass every `poll_passive_interval` (`MqttBridge._due`). None for a message the bridge
    never reads. A pass also lasts the time of its reads, so the real period is a little longer; and the state
    topic is published again only when a value changed."""
    name = INTERVALS.get(poll or "")
    if name is None:
        return None
    period = config.poll_passes(getattr(config, name)) * config.poll_passive_interval
    return period if period > 0 else None


def max_age(config: Config, poll: str | None) -> int | None:
    """Seconds: the age up to which a read of this class takes the value ebusd holds instead of asking the device
    (`read -m`, as `WeishauptEngine.poll_messages` sets it). ebusd is a cache between the bridge and the bus."""
    if poll not in INTERVALS:
        return None
    return config.max_age_for(poll)


def write_state(message: Message, spec: WriteSpec | None) -> str | None:
    """`open`: the bridge accepts the write. `closed_here`: the definitions prove it, this bridge refuses it (ebusd
    loaded no write definition or cannot send it, the setting has no range, or it is of a kind this version does
    not write).
    `read_only`: a setting this device reads from the store of another one (`shared_with`): it is changed there,
    and a write here would be acknowledged and not kept.
    `unknown`: a setting without write conditions, which the definitions do not tell read-only by nature from
    never proven. None for a value that is not a setting and has no write conditions: nothing is said."""
    if message.shared_with and message.kind == "setting":
        return "read_only"
    if message.write is not None and message.write.risk == "boiler":
        return "unknown"  # not the way of the other settings: `boiler_write` in `bridge/metadata` says how it is written
    if message.write is not None:
        return "open" if spec is not None else "closed_here"
    return "unknown" if message.kind == "setting" else None


def program_write_state(model: Model, group: Group, programs: dict[str, Program]) -> str:
    """The write state of a weekly program, in the words of a setting. `read_only`: the device reads the program
    from the store of another one (`shared_with`), where it is written. `open`: the bridge accepts to write it.
    `closed_here`: the definitions prove the write of its 21 slots, this bridge refuses it (ebusd loaded no write
    definition of a slot, or cannot send it). `unproven`: a slot has no write conditions, and a program is a
    setting by nature."""
    members = [model.messages[key] for key in group.members]
    if any(m.shared_with for m in members):
        return "read_only"
    if group.key in programs:
        return "open"
    return "closed_here" if all(m.write is not None for m in members) else "unproven"


def _number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else float(value)


def _resolution(fld: Field) -> float | None:
    """The smallest step of a 16-bit number, from its divisor (a negative divisor -N is a multiplier). None for the
    other types: their resolution is that of the ebusd type, not of a divisor."""
    if fld.type not in TYPES:
        return None
    divisor = fld.divisor or 1
    return float(-divisor) if divisor < 0 else 1.0 / divisor


def _field(message: Message, fld: Field, spec: WriteSpec | None, single: bool,
           raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """`raw`: the field as the metadata document has it, for what `Field` does not keep (its manual codes)."""
    out: dict[str, Any] = {"name": fld.name}
    if not single:  # one of several values of a message: its own place in the state, name, kind and manual code
        out["key"] = pointer(message.name, fld.name)
        codes, label = vendor_codes(raw, fld.label)
        if label:
            out["label"] = label
        if codes:
            out["vendor_codes"] = codes
        if fld.kind != message.kind:
            out["kind"] = fld.kind
    out["type"] = fld.type
    if fld.unit:
        out["unit"] = fld.unit
    elif fld.kind == "live" and not fld.values:
        out["unit"] = None  # a measured number the definitions give no unit; never "" (that says no dimension)
    if fld.values:
        # keyed by what the state publishes (the ebusd name of the entry), not by the raw value of the register
        labels = fld.value_labels or {}
        out["value_labels"] = {name: dict(labels.get(raw) or {lang: name for lang in message.label})
                               for raw, name in fld.values.items()}
        return out
    minimum: float | None
    maximum: float | None
    step: float | None
    if spec is not None and single and spec.values is None and not spec.is_time:
        minimum, maximum, step = spec.minimum, spec.maximum, spec.step  # what the bridge enforces
    else:
        minimum, maximum, step = fld.minimum, fld.maximum, fld.step
        conditions = message.write
        if (minimum is None or maximum is None) and conditions is not None \
                and conditions.minimum is not None and conditions.maximum is not None:
            minimum, maximum, step = conditions.minimum, conditions.maximum, conditions.step
        if step is None:
            step = _resolution(fld)
    for name, value in (("min", minimum), ("max", maximum), ("step", step)):
        if value is not None:
            out[name] = _number(value)
    if fld.off is not None:
        out["off"] = _number(fld.off)
    return out


def _write(model: Model, message: Message, spec: WriteSpec | None, base: str) -> dict[str, Any] | None:
    """The write binding of a setting the metadata proves writable: where the write goes, at which level, and what
    it is held to. It is there for a setting the running bridge refuses all the same (`write_state` says so): the
    topic and the level are those the write would take. None for a message without write conditions, or of a kind
    this version does not write as a setting."""
    conditions, setting = message.write, single_setting(message)
    if conditions is None or setting is None or message.shared_with or conditions.risk == "boiler":
        return None
    installer = conditions.installer  # the write line's ebusd level "install" (4.0.0), the risk class before
    out: dict[str, Any] = {
        "topic": f"{base}/{message.circuit}/installer/set" if installer else f"{base}/{message.circuit}/set",
        "key": pointer(message.name),
        "mqtt_level": "installer" if installer else "user",
    }
    if conditions.risk in RISKS:
        out["risk"] = conditions.risk
    if conditions.level:
        out["level"] = conditions.level
    if conditions.values and conditions.values != setting.values:  # fewer entries than the state may show
        out["values"] = [conditions.values[raw] for raw in sorted(conditions.values, key=int)]
    if setting.type == TIME:
        out["format"] = TIME_FORMAT
    out["confirm_required"] = installer
    out["result_topic"] = f"{base}/{message.circuit}/result"
    if conditions.proof:
        out["proof"] = conditions.proof
    if spec is not None:
        if spec.note:
            out["note"] = dict(spec.note)
        out["target"] = spec.register_id  # the least time between two writes is per register
        above, below = linked(spec, model)  # the settings the bridge reads before the write, and holds it to
        bounds = {name: other.key for name, other in (("above", above), ("below", below))
                  if other is not None and other.message is not None}
        if bounds:
            out["linked_bounds"] = bounds
    return out


def _parameter(model: Model, message: Message, config: Config, specs: dict[str, WriteSpec], base: str,
               regulation: str | None, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """`raw`: the message as the metadata document has it, for its manual codes and those of its fields."""
    spec = specs.get(message.key)
    codes, label = vendor_codes(raw, message.label)
    shown = [fld for fld in message.fields if fld.shown]
    raw_fields = {entry.get("name"): entry for entry in (raw or {}).get("fields", [])}
    if not codes and len(shown) == 1:  # one value: the manual may give its code on the field
        codes = vendor_codes(raw_fields.get(shown[0].name), shown[0].label)[0]
    out: dict[str, Any] = {
        "name": message.name,
        "vendor_codes": codes,
        "device": message.device,
    }
    if regulation:
        out["regulation"] = regulation
    out["group"] = _group_id(model, message)
    out["label"] = label
    if message.description:
        out["description"] = dict(message.description)
    out["kind"] = message.kind
    if message.hypothesis is not None:
        # a hypothesis (experimental reads): read only, its meaning not established; what to compare on the panel
        record = message.hypothesis
        out["experimental"] = {key: record[key] for key in ("id", "claim", "compare") if record.get(key)}
    # One value: `key` points at it. Several: `key` points at the object that holds them, each field at its own.
    out["read"] = {"topic": f"{base}/{message.circuit}/state", "key": pointer(message.name)}
    period, age = reading_period(config, message.reading_class), max_age(config, message.reading_class)
    if period is not None:
        out["read"]["cadence_s"] = _number(period)
    if age is not None:
        out["read"]["max_age_s"] = age
    state = write_state(message, spec)
    if state is not None:
        out["write_state"] = state
    write = _write(model, message, spec, base)
    if write is not None:
        out["write"] = write
    out["fields"] = [_field(message, fld, spec, len(shown) == 1, raw_fields.get(fld.name)) for fld in shown]
    return out


def _group_id(model: Model, message: Message) -> str:
    """Menus belong to a type of device (`room`, `manager`), and two types use the same menu names."""
    return f"{model.device_of(message).type}/{message.menu}"


def _published(message: Message) -> bool:
    """Whether the reading loop publishes the message in `<circuit>/state` (`WeishauptEngine.poll_messages`): not
    the slots of a program, not the slots of a fault memory, and only a message with a reading class that ebusd
    can read or hear (the date and time broadcast is written only)."""
    return (message.kind != "program_slot" and message.family != "fault_history"
            and message.reading_class in INTERVALS and (message.read or message.passive)
            and any(fld.shown for fld in message.fields))


def _program(model: Model, group: Group, programs: dict[str, Program], config: Config, base: str,
             regulation: str | None, described: set[str], stored_only: bool) -> dict[str, Any]:
    """`described`: the circuits the document describes. A program kept by a device that is not there is
    read-only all the same, and names no other program. `stored_only`: the installation does not follow it."""
    shared = model.shared_group(group)
    if shared is not None and shared.circuit not in described:
        shared = None
    state = program_write_state(model, group, programs)
    read: dict[str, Any] = {"topic": f"{base}/{group.circuit}/program/{group.id}"}
    period = reading_period(config, "on_demand")  # the programs are read in the pass of the settings
    if period is not None:
        read["cadence_s"] = _number(period)
    read["max_age_s"] = int(config.program_cache_age)
    out: dict[str, Any] = {"id": group.key}
    if regulation:
        out["regulation"] = regulation
    out.update({
        "label": dict(group.label),
        "format": PROGRAM_FORMAT,
        "shared_with": shared.key if shared else None,
        "stored_only": stored_only,
        "constraints": {"step_minutes": PROGRAM_STEP_MINUTES, "max_intervals_per_day": SLOTS},
        "read": read,
        "write_state": state,
    })
    if state in ("open", "closed_here"):  # closed here: the binding the write would take
        out["write"] = {"topic": f"{base}/{group.circuit}/program/{group.id}/set", "mqtt_level": "user",
                        "result_topic": f"{base}/{group.circuit}/result"}
    return out


def _build_menu_groups(model: Model, raw_metadata: dict[str, Any], parameters: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    cited = {p["group"] for p in parameters.values()}
    parents = {f"{kind}/{menu.id}": f"{kind}/{menu.parent}" for kind, menus in model.menus.items()
               for menu in menus if menu.parent}
    for group_id in list(cited):  # a group named brings the groups it is nested in
        while group_id in parents and parents[group_id] not in cited:
            group_id = parents[group_id]
            cited.add(group_id)
    sources = {(kind, menu.get("id")): menu.get("source") for kind, menus in raw_metadata.get("menus", {}).items()
               for menu in menus}
    groups: list[dict[str, Any]] = []
    for kind, menus in model.menus.items():
        for menu in menus:
            if f"{kind}/{menu.id}" not in cited:
                continue
            group: dict[str, Any] = {"id": f"{kind}/{menu.id}", "label": dict(menu.label)}
            if menu.parent:
                group["parent"] = f"{kind}/{menu.parent}"
            if sources.get((kind, menu.id)):
                group["source"] = sources[(kind, menu.id)]
            groups.append(group)
    return groups


def _fault_block_for(
    device_id: str,
    circuit: str,
    base: str,
    raw_metadata: dict[str, Any],
    history_groups: dict[str, Group],
    shared_circuits: set[str],
    fault_catalogue: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if circuit in shared_circuits and fault_catalogue:
        return {
            "id": f"{device_id}/faults",
            "device": device_id,
            "catalogue_ref": faults.CATALOGUE_ID,
            "history": {"topic": f"{base}/{circuit}/faults"},
        }
    if circuit in history_groups and circuit not in shared_circuits:
        return {
            "id": f"{device_id}/faults",
            "device": device_id,
            "catalogue": faults.own_catalogue(raw_metadata, history_groups[circuit]),
            "history": {"topic": f"{base}/{circuit}/faults"},
        }
    return None


def build(model: Model, raw_metadata: dict[str, Any], config: Config, *, circuits: Iterable[str],
          specs: dict[str, WriteSpec], programs: dict[str, Program], max_per_hour: int,
          system_manager: bool, manager_status: bool = False, left_out: Iterable[str] = ()) -> dict[str, Any]:
    """The descriptor of the running bridge. `circuits`: those present on the bus (a device, and a regulation, is
    described only when its circuit answers); `specs` and `programs`: what the bridge accepts to write;
    `max_per_hour`: the hourly write limit in force; `manager_status`: ebusd lists the manager's status next to an
    automat with a status of its own (`Model.superseded`). `raw_metadata` gives what `Model` does not keep (checksum,
    review status, menu sources, manual codes). Nothing of the moment goes in: not the write switches, not the
    writes left within the hour. `left_out`: keys of messages not described (the hypotheses ebusd does not list,
    the messages it has with other fields).
    `system_manager`: whether one is on the bus. Without, no program of a room unit is stored only."""
    base = config.base_topic.strip("/")
    present = set(circuits)
    definitions = raw_metadata.get("definitions", {})
    bridge: dict[str, Any] = {"name": BRIDGE_NAME, "version": __version__, "content_version": model.version}
    if model.commit:
        bridge["commit"] = model.commit
    if re.fullmatch(r"[0-9a-f]{64}", str(definitions.get("sidecar_sha256", ""))):
        bridge["sidecar_sha256"] = definitions["sidecar_sha256"]
    # a write on the topic of the other level is refused, and an installer write needs its switch and a confirmation
    bridge["access_levels"] = "enforced"
    bridge["write_limit"] = {"max_per_hour": int(max_per_hour), "min_interval_s": _number(MIN_INTERVAL)}
    info = f"{base}/bridge/info"
    enabled = {"topic": info, "key": pointer("writes", "enabled")}
    bridge["write_switches"] = {
        "user": [enabled],
        "installer": [enabled, {"topic": info, "key": pointer("writes", "installer_enabled")}],
    }

    raw_messages = raw_metadata.get("messages", {})
    devices: list[dict[str, Any]] = []
    parameters: dict[str, dict[str, Any]] = {}
    program_list: list[dict[str, Any]] = []
    loops: list[tuple[Device, Loop, list[str], list[str]]] = []  # device, loop, its parameters, its programs
    # A device is described when one of its circuits answers and the reading loop publishes one of its values.
    # Its parameters come first, for all the devices: a loop may follow a value of another device. A broadcast
    # message ebusd leaves empty here (`broadcast/KaStatus` beside a system manager or an oil boiler, definitions
    # 3.0.0) is not read, and not described: the message that takes it over is, on its device.
    left_out = set(left_out)
    superseded = model.superseded(present, manager_status) | left_out
    for device in model.devices.values():
        circuits = {c.circuit for c in device.circuits} & present
        messages = [m for m in model.messages.values()
                    if m.circuit in circuits and _published(m) and m.key not in superseded]
        if not messages:
            continue
        devices.append({
            "id": device.id,
            "label": dict(device.label),
            "bus": {"protocol": "ebus",
                    "circuits": [{"circuit": c.circuit, "address": c.address} for c in device.circuits]},
        })
        own = loops_of(device, config.room_unit_modules, circuits, boiler_circuits(model))
        members: dict[str, list[str]] = {loop.id: [] for loop in own}
        for message in messages:
            loop = None if message.experimental else owner(message, own)  # a hypothesis regulates nothing
            if loop is not None:
                members[loop.id].append(message.key)
            parameters[message.key] = _parameter(model, message, config, specs, base, loop.id if loop else None,
                                                 raw_messages.get(message.key))
        followed: dict[str, list[str]] = {loop.id: [] for loop in own}
        for group in model.groups.values():
            if group.family != "program" or group.circuit not in circuits or not left_out.isdisjoint(group.members):
                continue
            # a program the device stores without following it is listed, and is not a program of a loop; nor is
            # one whose loop is not described, none of its values being read
            stored_only = group.stored_only and system_manager
            loop = None if stored_only else next(
                (o for o in own if group.circuit in o.programs and members[o.id]), None)
            program_list.append(_program(model, group, programs, config, base, loop.id if loop else None, present,
                                         stored_only))
            if loop is not None:
                followed[loop.id].append(group.key)
        loops += [(device, loop, members[loop.id], followed[loop.id]) for loop in own]

    def known(key: str | None) -> str | dict[str, str] | None:
        return point(key, parameters, model) if key is not None else None

    # The links between two names of one value, and to where a value is kept: named only when the target is
    # described (the parameter is read on the bus). `same_as` on `em1/…` points at the manager's own `ka/…`.
    for key, parameter in parameters.items():
        message = model.messages[key]
        if message.same_as and message.same_as in parameters:
            parameter["same_as"] = message.same_as
        if message.shared_with and message.shared_with in parameters:
            parameter["shared_with"] = message.shared_with

    def cadence_of(spot: str | dict[str, str] | None) -> int | float | None:
        key = spot["parameter"] if isinstance(spot, dict) else spot
        return parameters[key]["read"].get("cadence_s") if key else None

    # The fault memory: a block per present device whose circuit has a fault-history group (the boilers). The gas
    # boilers share one catalogue of codes, given when it could be read, so `catalogue_ref` leads somewhere; the
    # oil boiler has a catalogue of its own in its block (empty while the definitions carry no list of its codes).
    # The reading loop publishes `<circuit>/faults` for these same circuits.
    history_groups = {g.circuit: g for g in model.groups.values() if g.family == "fault_history" and g.circuit in present}
    shared_circuits = {c for c, g in history_groups.items() if faults.shares_catalogue(model, raw_metadata, g)}
    fault_catalogue = (faults.catalogue(model, raw_metadata, sorted(shared_circuits))
                       if shared_circuits else [])
    fault_blocks: list[dict[str, Any]] = []

    regulations: list[dict[str, Any]] = []
    for device, loop, loop_members, loop_followed in loops:
        if not loop_members:  # none of its circuits answers
            continue
        measured = known(loop.measured)
        actuators = [{"role": role, **(spot if isinstance(spot, dict) else {"parameter": spot})}
                     for role, raw in loop.actuators if (spot := point(raw, parameters, model)) is not None]
        entry: dict[str, Any] = {
            "id": loop.id,
            "device": device.id,
            "kind": loop.kind,
            "label": localized(loop.label, model.languages),
            "loop": {"setpoint": known(loop.setpoint),
                     "setpoint_setting": known(loop.setpoint_setting),  # always a whole message (Q8), so a string
                     "measured": measured,
                     "actuators": actuators},
        }
        cadence = cadence_of(measured)
        if cadence is not None:
            entry["cadence_s"] = cadence  # the period of the measured value; a setting is read far less often
        watch = [spot for raw in loop.watch if (spot := point(raw, parameters, model)) is not None]
        entry["watch"] = watch  # the points of a device that is there
        entry["parameters"] = loop_members
        entry["programs"] = loop_followed
        entry["faults"] = []
        circuit = device.circuits[0].circuit
        block = _fault_block_for(
            device.id, circuit, base, raw_metadata, history_groups, shared_circuits, fault_catalogue
        )
        if block is not None:
            fault_blocks.append(block)
            entry["faults"] = [block["id"]]
        regulations.append(entry)

    groups = _build_menu_groups(model, raw_metadata, parameters)

    out: dict[str, Any] = {"schema": SCHEMA, "bridge": bridge, "languages": list(model.languages)}
    if isinstance(raw_metadata.get("status"), dict):
        out["status"] = dict(raw_metadata["status"])
    out.update(devices=devices, regulations=regulations, groups=groups, parameters=parameters)
    if program_list:
        out["programs"] = program_list
    if fault_blocks:
        out["faults"] = fault_blocks
        if any("catalogue_ref" in block for block in fault_blocks):
            out["fault_catalogues"] = {faults.CATALOGUE_ID: fault_catalogue}
    return out
