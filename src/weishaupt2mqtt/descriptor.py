"""The regulation descriptor: what the bridge can regulate, read and write, as one machine-readable document.

Published retained on `<base_topic>/bridge/descriptor`, beside the schema-1 metadata of `bridge/metadata`, which is
not changed. The descriptor has its own numbering (`schema: 1`); the topic tells the two documents apart. It names
the regulations (a control loop: setpoint, measured value, actuator), and for each parameter where its value is read
(`read.topic`, `read.key`) and where it is written (`write.topic`, `write.key`), so that a client needs no table of
its own. It describes a capability, never a value, and it is not a safety control: the bridge checks every write
whatever the descriptor says.

This version describes one regulation, the heating circuit of room unit 1 (`fs1`): the format is being proven on
one circuit before the others follow. No Home Assistant dependency.

What is built from what:

- the parameters, their units, ranges, value lists and menus: the metadata of the definitions release (`Model`);
- which message is the setpoint, the measured value and the actuator of a loop: `REGULATIONS` below, held by hand,
  because the metadata does not say it;
- the write level of a parameter: the write specs of the running bridge (`WriteSpec`), so that the descriptor
  announces a write only where the bridge accepts one (metadata conditions *and* a write definition ebusd loaded);
- the reading period: the intervals of the configuration, as the reading loop paces them.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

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
# A manual's code at the end of a label, `Flow temperature (i35)`: an info code `i<n>` or a parameter code `P<n>`.
_VENDOR_CODE = re.compile(r"\s*\(([iP]\d+)\)\s*$")


@dataclass(frozen=True)
class Regulation:
    """One control loop. The metadata knows circuits and menus, not loops: which message is the setpoint, which
    the measured value, is written here. `actuator` stays None until a message is verified to be the control
    element of the loop and is read by the bridge."""

    id: str
    circuit: str
    kind: str  # heating_circuit, cascade, room, ventilation, dhw, other
    label: dict[str, str]
    setpoint: str | None
    measured: str | None
    actuator: str | None
    watch: tuple[str, ...]


REGULATIONS: tuple[Regulation, ...] = (
    Regulation(
        id="heating_circuit_1",
        circuit="fs1",
        kind="heating_circuit",
        label={"en": "Heating circuit 1", "fr": "Circuit de chauffage 1"},
        setpoint="fs1/RoomNormalTemp",
        measured="fs1/RoomTemp",
        # No actuator: the room unit reports none, and the pump and mixer outputs of the modules are not read
        # (their reading class is open in the definitions).
        actuator=None,
        watch=("fs1/RoomSetpointTemp", "fs1/SupplyHCSetTemp", "fs1/OutsideTemp"),
    ),
)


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
    out: dict[str, Any] = {"name": fld.name, "type": fld.type}
    if not single:  # one of several values of a message: it has its own name and may have its own kind
        if fld.label:
            out["label"] = dict(fld.label)
        if fld.kind != message.kind:
            out["kind"] = fld.kind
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
    """The write binding of a setting the metadata proves writable. `mqtt_level` is `readonly` when the running
    bridge refuses it all the same (ebusd did not load its write definition, no range): closed, not read-only by
    nature. None for a message without write conditions, or of a kind this version does not write as a setting."""
    conditions = message.write
    if conditions is None or single_setting(message) is None:
        return None
    installer = conditions.risk == "regulation"
    out: dict[str, Any] = {
        "topic": f"{base}/{message.circuit}/installer/set" if installer else f"{base}/{message.circuit}/set",
        "key": message.name,
        "mqtt_level": "readonly" if spec is None else ("installer" if installer else "user"),
    }
    if conditions.risk in RISKS:
        out["risk"] = conditions.risk
    out["confirm_required"] = installer
    if conditions.proof:
        out["proof"] = conditions.proof
    if spec is not None:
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
    # One value: `key` holds it. Several: `key` holds an object, one entry per field, named as in `fields`.
    out["read"] = {"topic": f"{base}/{message.circuit}/state", "key": message.name}
    period = reading_period(config, message.poll)
    if period is not None:
        out["read"]["cadence_s"] = _number(period)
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


def _program(model: Model, group: Group, programs: dict[str, Program], base: str,
             regulation: str | None) -> dict[str, Any]:
    shared = model.shared_group(group)
    writable = group.key in programs and shared is None
    out: dict[str, Any] = {"id": group.key}
    if regulation:
        out["regulation"] = regulation
    out.update({
        "label": dict(group.label),
        "format": PROGRAM_FORMAT,
        "writable": writable,
        "shared_with": shared.key if shared else None,
        "stored_only": group.stored_only,
        "constraints": {"step_minutes": PROGRAM_STEP_MINUTES, "max_intervals_per_day": SLOTS},
        "read": {"topic": f"{base}/{group.circuit}/program/{group.id}"},
    })
    if writable:
        out["write"] = {"topic": f"{base}/{group.circuit}/program/{group.id}/set", "mqtt_level": "user"}
    return out


def build(model: Model, raw_metadata: dict[str, Any], config: Config, *, circuits: Iterable[str],
          specs: dict[str, WriteSpec], programs: dict[str, Program], max_per_hour: int) -> dict[str, Any]:
    """The descriptor of the running bridge. `circuits`: those present on the bus (a regulation is described only
    when its circuit answers); `specs` and `programs`: what the bridge accepts to write; `max_per_hour`: the hourly
    write limit in force. `raw_metadata` gives what `Model` does not keep (checksum, review status, menu sources)."""
    base = config.base_topic.strip("/")
    present = set(circuits)
    definitions = raw_metadata.get("definitions", {})
    bridge: dict[str, Any] = {"name": BRIDGE_NAME, "content_version": model.version}
    if model.commit:
        bridge["commit"] = model.commit
    if re.fullmatch(r"[0-9a-f]{64}", str(definitions.get("sidecar_sha256", ""))):
        bridge["sidecar_sha256"] = definitions["sidecar_sha256"]
    bridge["write_limit"] = {"max_per_hour": int(max_per_hour), "min_interval_s": _number(MIN_INTERVAL)}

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
            program_list.append(_program(model, group, programs, base, own))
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
            "loop": {"setpoint": known(regulation.setpoint), "measured": measured,
                     "actuator": known(regulation.actuator)},
        }
        cadence = parameters[measured]["read"].get("cadence_s") if measured else None
        if cadence is not None:
            entry["cadence_s"] = cadence  # the period of the measured value; a setpoint is read far less often
        entry["watch"] = [key for key in regulation.watch if key in parameters]
        entry["parameters"] = members
        entry["programs"] = followed
        entry["faults"] = []
        regulations.append(entry)

    cited = {p["group"] for p in parameters.values()}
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
