"""The regulation descriptor: what the bridge can regulate, read and write, as one machine-readable document.

Published retained on `<base_topic>/bridge/descriptor`, beside the schema-1 metadata of `bridge/metadata`, which is
not changed. The descriptor has its own numbering (`schema: 1`); the topic tells the two documents apart. It names
the regulations (a control loop: setpoint, measured value, actuator), and for each parameter where its value is read
(`read.topic`, `read.key`) and where it is written (`write.topic`, `write.key`), so that a client needs no table of
its own. It says what can be written in principle on this installation, not what is open at the moment (the write
switches are in `bridge/info`, which it points at), and it is not a safety control: the bridge checks every write
whatever the descriptor says. The format is `docs/regulation-descriptor.md`.

This version describes one regulation, the heating circuit of room unit 1 (`fs1`): the format is being proven on
one circuit before the others follow. No Home Assistant dependency.

What is built from what:

- the parameters, their units, ranges, value lists and menus: the metadata of the definitions release (`Model`);
- which message is the setpoint, the measured value and the actuator of a loop: `REGULATIONS` below, held by hand,
  because the metadata does not say it;
- whether a setting is open to writes: the write specs of the running bridge (`WriteSpec`), so that the descriptor
  announces a write as open only where the bridge accepts one (metadata conditions *and* a write definition ebusd
  loaded);
- the reading period and the age of what is read: the intervals of the configuration, as the reading loop uses them.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from . import __version__
from .config import Config
from .guard import MIN_INTERVAL
from .model import Field, Group, Message, Model, single_setting
from .programs import SLOTS, Program
from .writes import RISKS, TYPES, WriteSpec, linked

SCHEMA = 1
BRIDGE_NAME = "weishaupt2mqtt"
TOPIC = "bridge/descriptor"
PROGRAM_FORMAT = "weekly_intervals"
PROGRAM_STEP_MINUTES = 15
# The reading class of a message (`poll` in the metadata) and the interval of the configuration it is read at.
INTERVALS = {"passive": "poll_passive_interval", "cyclic": "poll_cyclic_interval", "on_demand": "poll_program_interval"}
PASSIVE_MAX_AGE = 3600  # the age up to which the reading loop takes what ebusd heard (`WeishauptEngine.poll_messages`)
# A manual's code at the end of a label, `Flow temperature (i35)`: an info code `i<n>` or a parameter code `P<n>`.
_VENDOR_CODE = re.compile(r"\s*\(([iP]\d+)\)\s*$")


@dataclass(frozen=True)
class Regulation:
    """One control loop. The metadata knows circuits and menus, not loops: which message is the setpoint, which
    the measured value, is written here. `setpoint` is the setpoint in force, `setpoint_setting` the setting a
    user changes to move it. `actuator` stays None until a message is verified to be the control element of the
    loop and is read by the bridge."""

    id: str
    circuit: str
    kind: str  # heating_circuit, cascade, room, ventilation, dhw, other
    label: dict[str, str]
    setpoint: str | None
    setpoint_setting: str | None
    measured: str | None
    actuator: str | None
    watch: tuple[str, ...]


REGULATIONS: tuple[Regulation, ...] = (
    Regulation(
        id="heating_circuit_1",
        circuit="fs1",
        kind="heating_circuit",
        label={"en": "Heating circuit 1", "fr": "Circuit de chauffage 1"},
        setpoint="fs1/RoomSetpointTemp",  # normal, setback or frost protection, as the program has it now
        setpoint_setting="fs1/RoomNormalTemp",
        measured="fs1/RoomTemp",
        # No actuator: the room unit reports none, and the pump and mixer outputs of the modules are not read
        # (their reading class is open in the definitions).
        actuator=None,
        watch=("fs1/SupplyHCSetTemp", "fs1/OutsideTemp"),
    ),
)


def pointer(*tokens: str) -> str:
    """The JSON Pointer (RFC 6901) of a value under these keys: `/PowerDemand/status`."""
    return "".join("/" + token.replace("~", "~0").replace("/", "~1") for token in tokens)


def split_vendor_code(label: dict[str, str]) -> tuple[str | None, dict[str, str]]:
    """(`i35`, the label without it) when every language of the label ends with the same code of the manual in
    brackets; (None, the label as it is) otherwise."""
    found = {lang: _VENDOR_CODE.search(text) for lang, text in label.items()}
    codes = {match.group(1) for match in found.values() if match}
    if not label or len(codes) != 1 or not all(found.values()):
        return None, dict(label)
    return codes.pop(), {lang: text[: found[lang].start()] for lang, text in label.items()}


def reading_period(config: Config, poll: str | None) -> float | None:
    """Seconds between two reads of a message of this reading class, as the reading loop paces them: a whole
    number of passes, one pass every `poll_passive_interval` (`MqttBridge._due`). None for a message the bridge
    never reads. A pass also lasts the time of its reads, so the real period is a little longer; and the state
    topic is published again only when a value changed."""
    name = INTERVALS.get(poll or "")
    if name is None:
        return None
    passes = max(1, int(getattr(config, name) / max(1.0, config.poll_passive_interval)))
    period = passes * config.poll_passive_interval
    return period if period > 0 else None


def max_age(config: Config, poll: str | None) -> int | None:
    """Seconds: the age up to which a read of this class takes the value ebusd holds instead of asking the device
    (`read -m`, as `WeishauptEngine.poll_messages` sets it). ebusd is a cache between the bridge and the bus."""
    if poll == "passive":
        return PASSIVE_MAX_AGE
    name = INTERVALS.get(poll or "")
    return None if name is None else int(getattr(config, name))


def write_state(message: Message, spec: WriteSpec | None) -> str | None:
    """`open`: the bridge accepts the write. `closed_here`: the definitions prove it, this bridge refuses it (ebusd
    loaded no write definition or cannot send it, the setting has no range, or it is of a kind this version does
    not write).
    `unknown`: a setting without write conditions, which the definitions do not tell read-only by nature from
    never proven. None for a value that is not a setting and has no write conditions: nothing is said."""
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


def _field(message: Message, fld: Field, spec: WriteSpec | None, single: bool) -> dict[str, Any]:
    out: dict[str, Any] = {"name": fld.name}
    if not single:  # one of several values of a message: its own place in the state, name, kind and manual code
        out["key"] = pointer(message.name, fld.name)
        if fld.label:
            code, label = split_vendor_code(fld.label)
            out["label"] = label
            if code:
                out["vendor_code"] = code
        if fld.kind != message.kind:
            out["kind"] = fld.kind
    out["type"] = fld.type
    if fld.unit:
        out["unit"] = fld.unit
    if fld.values:
        # keyed by what the state publishes (the ebusd name of the entry), not by the raw value of the register
        labels = fld.value_labels or {}
        out["value_labels"] = {name: dict(labels.get(raw) or {lang: name for lang in message.label})
                               for raw, name in fld.values.items()}
        return out
    if spec is not None and single and spec.values is None:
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
    return out


def _write(message: Message, spec: WriteSpec | None, specs: dict[str, WriteSpec], base: str) -> dict[str, Any] | None:
    """The write binding of a setting the metadata proves writable: where the write goes, at which level, and what
    it is held to. It is there for a setting the running bridge refuses all the same (`write_state` says so): the
    topic and the level are those the write would take. None for a message without write conditions, or of a kind
    this version does not write as a setting."""
    conditions = message.write
    if conditions is None or single_setting(message) is None:
        return None
    installer = conditions.risk == "regulation"
    out: dict[str, Any] = {
        "topic": f"{base}/{message.circuit}/installer/set" if installer else f"{base}/{message.circuit}/set",
        "key": pointer(message.name),
        "mqtt_level": "installer" if installer else "user",
    }
    if conditions.risk in RISKS:
        out["risk"] = conditions.risk
    out["confirm_required"] = installer
    out["result_topic"] = f"{base}/{message.circuit}/result"
    if conditions.proof:
        out["proof"] = conditions.proof
    if spec is not None:
        out["target"] = spec.register_id  # the least time between two writes is per register
        above, below = linked(spec, specs)  # the settings the bridge reads before the write, and holds it to
        bounds = {name: other.key for name, other in (("above", above), ("below", below)) if other is not None}
        if bounds:
            out["linked_bounds"] = bounds
    return out


def _parameter(model: Model, message: Message, config: Config, specs: dict[str, WriteSpec], base: str,
               regulation: str | None) -> dict[str, Any]:
    spec = specs.get(message.key)
    code, label = split_vendor_code(message.label)
    shown = [fld for fld in message.fields if fld.shown]
    out: dict[str, Any] = {
        "name": message.name,
        "vendor_code": code,
        "device": message.device,
    }
    if regulation:
        out["regulation"] = regulation
    out["group"] = _group_id(model, message)
    out["label"] = label
    if message.description:
        out["description"] = dict(message.description)
    out["kind"] = message.kind
    # One value: `key` points at it. Several: `key` points at the object that holds them, each field at its own.
    out["read"] = {"topic": f"{base}/{message.circuit}/state", "key": pointer(message.name)}
    period, age = reading_period(config, message.poll), max_age(config, message.poll)
    if period is not None:
        out["read"]["cadence_s"] = _number(period)
    if age is not None:
        out["read"]["max_age_s"] = age
    state = write_state(message, spec)
    if state is not None:
        out["write_state"] = state
    write = _write(message, spec, specs, base)
    if write is not None:
        out["write"] = write
    out["fields"] = [_field(message, fld, spec, len(shown) == 1) for fld in shown]
    return out


def _group_id(model: Model, message: Message) -> str:
    """Menus belong to a type of device (`room`, `manager`), and two types use the same menu names."""
    return f"{model.device_of(message).type}/{message.menu}"


def _published(message: Message) -> bool:
    """Whether the reading loop publishes the message in `<circuit>/state` (`WeishauptEngine.poll_messages`): not
    the slots of a program, not the slots of a fault memory, and only a message with a reading class."""
    return (message.kind != "program_slot" and message.family != "fault_history"
            and message.poll in INTERVALS and any(fld.shown for fld in message.fields))


def _program(model: Model, group: Group, programs: dict[str, Program], config: Config, base: str,
             regulation: str | None) -> dict[str, Any]:
    shared = model.shared_group(group)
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
        "stored_only": group.stored_only,
        "constraints": {"step_minutes": PROGRAM_STEP_MINUTES, "max_intervals_per_day": SLOTS},
        "read": read,
        "write_state": state,
    })
    if state in ("open", "closed_here"):  # closed here: the binding the write would take
        out["write"] = {"topic": f"{base}/{group.circuit}/program/{group.id}/set", "mqtt_level": "user",
                        "result_topic": f"{base}/{group.circuit}/result"}
    return out


def build(model: Model, raw_metadata: dict[str, Any], config: Config, *, circuits: Iterable[str],
          specs: dict[str, WriteSpec], programs: dict[str, Program], max_per_hour: int) -> dict[str, Any]:
    """The descriptor of the running bridge. `circuits`: those present on the bus (a regulation is described only
    when its circuit answers); `specs` and `programs`: what the bridge accepts to write; `max_per_hour`: the hourly
    write limit in force. `raw_metadata` gives what `Model` does not keep (checksum, review status, menu sources).
    Nothing of the moment goes in: not the write switches, not the writes left within the hour."""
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

    devices: dict[str, dict[str, Any]] = {}
    regulations: list[dict[str, Any]] = []
    parameters: dict[str, dict[str, Any]] = {}
    program_list: list[dict[str, Any]] = []
    for regulation in REGULATIONS:
        if regulation.circuit not in present:
            continue
        messages = [m for m in model.messages.values() if m.circuit == regulation.circuit and _published(m)]
        if not messages:
            continue
        # Of the loop: the live values and the settings of the circuit. Its diagnostics (software version, selected
        # entry of the fault log) are parameters of the device and of no regulation.
        members = [m.key for m in messages if m.kind in ("live", "setting", "state")]
        for message in messages:
            parameters[message.key] = _parameter(model, message, config, specs, base,
                                                 regulation.id if message.key in members else None)
            device = model.device_of(message)
            devices.setdefault(device.id, {
                "id": device.id,
                "label": dict(device.label),
                "bus": {"protocol": "ebus",
                        "circuits": [{"circuit": c.circuit, "address": c.address} for c in device.circuits]},
            })
        followed = []
        for group in model.groups.values():
            if group.family != "program" or group.circuit != regulation.circuit:
                continue
            # a program the device stores without following it is listed, and is not a program of the loop
            own = None if group.stored_only else regulation.id
            program_list.append(_program(model, group, programs, config, base, own))
            if own:
                followed.append(group.key)

        def known(key: str | None) -> str | None:
            return key if key in parameters else None

        measured = known(regulation.measured)
        entry: dict[str, Any] = {
            "id": regulation.id,
            "device": model.device_of(messages[0]).id,
            "kind": regulation.kind,
            "label": dict(regulation.label),
            "loop": {"setpoint": known(regulation.setpoint),
                     "setpoint_setting": known(regulation.setpoint_setting),
                     "measured": measured,
                     "actuator": known(regulation.actuator)},
        }
        cadence = parameters[measured]["read"].get("cadence_s") if measured else None
        if cadence is not None:
            entry["cadence_s"] = cadence  # the period of the measured value; a setting is read far less often
        entry["watch"] = [key for key in regulation.watch if key in parameters]
        entry["parameters"] = members
        entry["programs"] = followed
        entry["faults"] = []
        regulations.append(entry)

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

    out: dict[str, Any] = {"schema": SCHEMA, "bridge": bridge, "languages": list(model.languages)}
    if isinstance(raw_metadata.get("status"), dict):
        out["status"] = dict(raw_metadata["status"])
    out.update(devices=list(devices.values()), regulations=regulations, groups=groups, parameters=parameters)
    if program_list:
        out["programs"] = program_list
    return out
