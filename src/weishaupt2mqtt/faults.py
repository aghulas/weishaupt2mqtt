"""The fault memory of the boilers, their fault counters and the fault log of the system manager, from the readings
of their messages. No Home Assistant dependency: the fault-history sensor and the panel build on it.

Boiler fault history: six slots of 8 bytes; the pointer is the address of the last byte written, slot n ends at
0x0201 + 8 n (evidence record `bc-fault-history` of the definitions). The automat stores no time with an entry.
Oil boiler (WTC-OB, definitions 2.4.0 and later): sixteen entries, each read as two messages (`part_of`); the
pointer is the number of the most recent entry. The group's `pointer` gives either mapping.
Fault counters: one field `code<n>` per fault number, whose description in the definitions is the text of the
manual's fault list ("W57/F57: …"); that text names the faults of the history too.
System manager: the fault log entry its operating unit has selected (`em1/Error*`), with its time. Selecting
another entry is a write: the panel shows the selected one only."""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from .model import Group, Message, Model

FAULT_SLOT_BASE, FAULT_SLOT_SIZE = 0x0201, 8
NOT_AVAILABLE = "-"
LOG_FIELDS = ("Id", "Code", "Type", "Device", "Minute", "Hour", "Day", "Month", "Year")
CATALOGUE_ID = "wtc-gb-faults"  # the WTC-GB boiler warning and fault list, shared by the boilers
_HISTORY_CODE = re.compile(r"[WF]\d+")  # a code the history uses, at the head of a counter description

Reading = Callable[[str], tuple[str, ...] | None]  # key -> values of its last reading, None when unread


def number(text: str | None) -> int | float | None:
    if text is None or text == NOT_AVAILABLE:
        return None
    try:
        return float(text) if "." in text else int(text)
    except ValueError:
        return None


def _fields(model: Model, reading: Reading, key: str) -> dict[str, str] | None:
    values = reading(key)
    if values is None:
        return None
    return {fld.name: values[fld.index] for fld in model.messages[key].fields if fld.index < len(values)}


def continuations(model: Model, group: Group) -> dict[str, list[Message]]:
    """Member key -> the messages that continue its entry (`part_of`, definitions 2.4.0 and later: an entry of the
    oil boiler's memory is read as two telegrams, `FaultHistoryEntry<n>` and `FaultHistoryEntry<n>Values`)."""
    out: dict[str, list[Message]] = {}
    for message in model.messages.values():
        if message.part_of and message.part_of in group.members:
            out.setdefault(message.part_of, []).append(message)
    return out


def history(model: Model, reading: Reading, group: Group, pointer: str | None) -> list[dict[str, Any]] | None:
    """The entries of a fault memory, most recent first when the pointer was read; None while a slot is unread.
    Each entry: slot, code (`F11`, `W12`), and the values the automat stored with it, those of the messages that
    continue the entry included when they were read (an unread continuation leaves its values out, it does not
    make the memory unread)."""
    more = continuations(model, group)
    slots = []
    for key in group.members:
        fields = _fields(model, reading, key)
        if fields is None:
            return None
        message = model.messages[key]
        value = number(fields.get("number"))
        entry: dict[str, Any] = {"slot": (message.position or {}).get("n")}
        if value:  # an empty slot reads 0
            entry["code"] = f"{'W' if fields.get('kind') == 'warning' else 'F'}{value}"
            entry["number"] = value
            for fld in message.fields:
                if fld.shown and fld.name not in ("number", "kind"):
                    text = fields[fld.name]
                    entry[fld.name] = text if fld.values else number(text)
            for other in more.get(key, ()):
                values = _fields(model, reading, other.key)
                if values is None:
                    continue
                for fld in other.fields:
                    if fld.shown and fld.name in values and fld.name not in entry:
                        text = values[fld.name]
                        entry[fld.name] = text if fld.values else number(text)
        slots.append(entry)
    newest = None
    base = group.pointer.base if group.pointer else FAULT_SLOT_BASE
    step = group.pointer.step if group.pointer else FAULT_SLOT_SIZE
    field_name = group.pointer.field if group.pointer else "value"
    if pointer and (found := _fields(model, reading, pointer)) is not None:
        position = number(found.get(field_name))
        if isinstance(position, int) and (position - base) % step == 0:
            newest = (position - base) // step
    if newest is not None and 1 <= newest <= len(slots):
        slots = [slots[(newest - 1 - i) % len(slots)] for i in range(len(slots))]
    return [entry for entry in slots if "code" in entry]


def counter_fields(model: Model, circuit: str) -> list[tuple[Message, int, int]]:
    """(message, index of the field, fault number) of each fault counter of a circuit, in the order of the
    definitions."""
    out = []
    for group in model.groups.values():
        if group.family != "fault_counter" or group.circuit != circuit:
            continue
        for key in group.members:
            message = model.messages[key]
            for fld in message.fields:
                if fld.shown and fld.name.startswith("code") and fld.name[4:].isdigit():
                    out.append((message, fld.index, int(fld.name[4:])))
    return out


def texts(model: Model, circuit: str) -> dict[int, dict[str, str]]:
    """Fault number -> the text of the manual's list, from the descriptions of the counters (empty when the
    definitions carry none)."""
    found = {}
    for message, index, value in counter_fields(model, circuit):
        description = message.fields[index].description
        if description:
            found[value] = description
    return found


def catalogue(model: Model, raw_metadata: dict[str, Any], circuits: list[str]) -> list[dict[str, Any]]:
    """The fault catalogue the boilers share, one entry per code (`F11`, `W57`) with its label. No `severity`:
    a boiler tells a warning from a fault in each entry of its history (the `W`/`F` of the code), not per code.
    Taken from the vendor code list `wtc-gb-faults` when the definitions carry it (2.0.0 and later), otherwise
    rebuilt from the descriptions of the fault counters, whose text names the codes of the history too."""
    out: dict[str, dict[str, Any]] = {}  # code -> entry, kept in the order first met
    vendor = (raw_metadata.get("vendor_code_lists") or {}).get(CATALOGUE_ID)
    if vendor:
        for entry in vendor.get("entries", {}).values():
            for code in entry.get("codes", ()):
                out.setdefault(code, {"code": code, "label": dict(entry["label"])})
    else:
        for circuit in circuits:
            for number, label in sorted(texts(model, circuit).items()):
                head = (label.get("en") or next(iter(label.values()), "")).split(":", 1)[0]
                for code in _HISTORY_CODE.findall(head):
                    out.setdefault(code, {"code": code, "label": dict(label)})
    return list(out.values())


def code_lists(raw_metadata: dict[str, Any], group: Group) -> list[str] | None:
    """The vendor code lists the fault number of a memory names (`code_lists` of the field `number` of its first
    member, definitions 1.6.0 and later); None when the metadata names none."""
    if not group.members:
        return None
    raw = (raw_metadata.get("messages") or {}).get(group.members[0]) or {}
    for fld in raw.get("fields") or ():
        if fld.get("name") == "number" and fld.get("code_lists"):
            return list(fld["code_lists"])
    return None


def shares_catalogue(model: Model, raw_metadata: dict[str, Any], group: Group) -> bool:
    """Whether the codes of this fault memory are those of the catalogue the gas boilers share (`CATALOGUE_ID`):
    its number names that list, or, in metadata that names no list, its circuit has the fault counters whose
    descriptions the catalogue is rebuilt from (`bc1`, `bc2`). The oil boiler (`ob`) has neither: its codes are
    not those of the WTC-GB."""
    named = code_lists(raw_metadata, group)
    if named is not None:
        return CATALOGUE_ID in named
    return any(g.family == "fault_counter" and g.circuit == group.circuit for g in model.groups.values())


def own_catalogue(raw_metadata: dict[str, Any], group: Group) -> list[dict[str, Any]]:
    """The catalogue of a fault memory that does not share the gas boilers' one: the entries of the vendor lists
    its number names, empty when it names none (the oil boiler with definitions 2.4.0)."""
    out: dict[str, dict[str, Any]] = {}
    lists = raw_metadata.get("vendor_code_lists") or {}
    for list_id in code_lists(raw_metadata, group) or ():
        for entry in (lists.get(list_id) or {}).get("entries", {}).values():
            for code in entry.get("codes", ()):
                out.setdefault(code, {"code": code, "label": dict(entry["label"])})
    return list(out.values())


def counters(model: Model, reading: Reading, circuit: str) -> list[dict[str, Any]]:
    """Each fault counter: number, count (None while unread), text."""
    known = texts(model, circuit)
    out = []
    for message, index, value in counter_fields(model, circuit):
        values = reading(message.key)
        count = number(values[index]) if values is not None and index < len(values) else None
        out.append({"number": value, "count": count, "text": known.get(value), "key": message.key})
    return out


def log_keys(model: Model, circuit: str) -> list[str]:
    return [key for name in LOG_FIELDS if (key := f"{circuit}/Error{name}") in model.messages]


def log_entry(model: Model, reading: Reading, circuit: str) -> dict[str, Any] | None:
    """The fault-log entry selected on the system manager: id, code, type, origin, time; None while unread or
    when the definitions have no fault log."""
    keys = log_keys(model, circuit)
    if not keys:
        return None
    values: dict[str, int | float | None] = {}
    for key in keys:
        found = reading(key)
        if found is None:
            return None
        values[key.split("/Error", 1)[1].lower()] = number(found[0]) if found else None
    day, month, year = values.get("day"), values.get("month"), values.get("year")
    hour, minute = values.get("hour"), values.get("minute")
    when = None
    if None not in (day, month, year, hour, minute):
        when = f"{int(year):04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}"  # type: ignore[arg-type]
    return {"id": values.get("id"), "code": values.get("code"), "type": values.get("type"),
            "device": values.get("device"), "time": when}
