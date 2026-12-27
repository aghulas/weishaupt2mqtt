"""What may be written, and the bytes of a write. No Home Assistant dependency.

A setting is writable only when the metadata of the definitions release gives it write conditions (a lot proves
the write, an evidence record names it) and ebusd loaded its write definition as the release has it. Structural
settings never have write conditions; anything else in the metadata stays read-only.

The telegram of a write is built here, byte for byte, and sent with `write -c <circuit> -h <bytes>`: ebusd sends it
only when the bytes match the write definition it loaded for that circuit, the run-time checksum included on a
build that has it (john30/ebusd#1825). A register write is `ZZ 50 23 05 <crc> <addr> <sub> <low> <high>`: one 16-bit
register per telegram, value low byte first, `<crc>` a CRC-8 (polynomial 0x5C) over the four bytes after it
(`evidence/register-write-crc.md` of the definitions).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace

from .ebusd import Definition
from .model import Field, Message, Model, WriteConditions, single_setting

PBSB = "5023"
WCRC_MARKER = "[WCRC]"

# Linked bounds, which no record of the definitions states yet (the contract, docs/companion-contract.md of the
# workbench, says so; the ranges are those of evidence/settings-writes.md): on one circuit the setback room
# temperature stays at or below the normal one, the minimum flow temperature at or below the maximum. (lower,
# upper) message names. Held here for this beta: when the metadata carries linked bounds, they replace these.
LINKED: tuple[tuple[str, str], ...] = (
    ("RoomSetbackTemp", "RoomNormalTemp"),
    ("SupplyMinTemp", "SupplyMaxTemp"),
)
TYPES = {"UIN": (0, 0xFFFE), "SIN": (-0x7FFF, 0x7FFF)}  # 0xffff and 0x8000 are the replacement values
# A time of day: one byte of quarters of an hour (the low byte of the register, the high one is 0), "HH:MM" everywhere
# else. The device answers up to 24:00; what is written goes from 00:00 to 23:45.
TIME = "TTQ"
LAST_QUARTER = 95
_TIME_OF_DAY = re.compile(r"([0-9]{1,2}):([0-9]{2})")
RISKS = ("comfort", "regulation")  # structural settings are never in the metadata's write conditions


def crc(data: bytes) -> int:
    """CRC-8, polynomial 0x5C, initial value the first byte, over all the bytes given."""
    value = data[0]
    for byte in data[1:]:
        for _ in range(8):
            value = ((value << 1) ^ 0x5C) & 0xFF if value & 0x80 else (value << 1) & 0xFF
        value ^= byte
    return value


def round_half_away(value: float) -> int:
    """How ebusd turns a value times its divisor into an integer."""
    return int(math.floor(abs(value) + 0.5)) * (1 if value >= 0 else -1)


def quarters(hours: int, minutes: int) -> int | None:
    """Quarters of an hour from midnight to a time from 00:00 to 24:00, None for a time on no quarter or beyond."""
    if minutes % 15 or minutes > 45 or hours > 24 or (hours == 24 and minutes):
        return None
    return hours * 4 + minutes // 15


def time_text(quarter: int) -> str:
    return f"{quarter // 4:02d}:{quarter % 4 * 15:02d}"


def hours_minutes(text: str) -> tuple[int, int] | None:
    """`22:15` or `7:00` as two numbers, on a quarter of an hour or not; None for what is no time."""
    match = _TIME_OF_DAY.fullmatch(text)
    if match is None or int(match[2]) > 59:
        return None
    return int(match[1]), int(match[2])


def slot_time(text: str) -> str:
    """A time as ebusd answers it. TTQ keeps the byte 00 for "no value" and answers `-:-`; in a slot of a program it
    is an enabled midnight (a disabled one is 80), and in `LegionellaStartTime` midnight as well."""
    return "00:00" if text == "-:-" else text


@dataclass(frozen=True)
class WriteSpec:
    """A writable setting, as the metadata describes it and ebusd loaded it."""

    key: str  # <circuit>/<name>
    circuit: str
    name: str
    zz: str  # target address
    register: str  # address and sub-address, 4 hex digits ("2500")
    type: str  # "UIN", "SIN" or "TTQ" (a time of day, whose value is the number of quarters of an hour)
    divisor: int
    minimum: float
    maximum: float
    step: float
    unit: str | None
    source: str  # "ff" or "31"
    risk: str  # "comfort" or "regulation"
    proof: str
    open: tuple[str, ...]
    bounds_from: str  # "definitions": the range of the field (CSV); "metadata": the range of the write conditions
    range_source: str | None = None  # where the metadata took a range of the write conditions from
    values: dict[int, str] | None = None  # the entries that may be written: raw value -> ebusd name, None for a number
    value_labels: dict[int, dict[str, str]] | None = None  # raw value -> label per language
    below: str | None = None  # sibling message on the same circuit this setting must stay at or below (0.8.0+)
    above: str | None = None  # sibling message on the same circuit this setting must stay at or above (0.8.0+)
    # an installer write (installer switch, `installer/set`, confirmation): `WriteConditions.installer`, from the
    # write line's ebusd level "install" (definitions 4.0.0 and later), from the risk class "regulation" before
    installer: bool = False
    level: str | None = None  # the ebusd access level of the write line, when the metadata gives one
    # every entry a read may give, when they are more than `values`: they decode and name what the device holds, and are
    # never sent
    read_values: dict[int, str] | None = None
    # what the write line says beyond the description of the setting, for whoever is about to write it (`write_note`)
    note: dict[str, str] | None = None

    @property
    def names(self) -> dict[int, str] | None:
        """The value list that decodes a read: raw value -> ebusd name. None for a number."""
        return self.values if self.read_values is None else self.read_values

    @property
    def is_time(self) -> bool:
        """A time of day: a number of quarters of an hour here, "HH:MM" in a command, a result and the state."""
        return self.type == TIME

    @property
    def decimals(self) -> int:
        """Decimals of a value of this setting: those of its step (0.5 -> 1, 1 or 10 -> 0)."""
        text = f"{self.step:g}"
        return len(text.split(".")[1]) if "." in text else 0

    @property
    def ebusd_source(self) -> str | None:
        """The `-s` of the write command: "ff" for a setting proven from the address of the vendor service tool,
        None (ebusd's own address) for one proven from 31. Taken from the metadata, never decided here."""
        return "ff" if self.source == "ff" else None

    @property
    def register_id(self) -> str:
        """Key of the rate limit: the device register, whatever circuit name it is reached through."""
        return f"{self.zz}:{self.register}"

    @property
    def multiplier(self) -> int:
        """N of a negative divisor -N (ebusd multiplies by N: value = raw x N); 1 for a divisor of 1 or more."""
        return -self.divisor if self.divisor < 0 else 1

    def _to_raw(self, value: float) -> int:
        """The register value of `value` (a multiple of N for a multiplier: ebusd would round any other value
        silently, so it is refused here, before anything is sent)."""
        if self.divisor < 0:
            raw = round_half_away(value / self.multiplier)
            if abs(raw * self.multiplier - value) > 1e-6:
                raise ValueError(f"{value} is not a multiple of {self.multiplier}")
            return raw
        return round_half_away(value * self.divisor)

    def raw(self, value: float) -> int:
        """Register value for `value` (the value times the divisor, rounded as ebusd does; the value divided by N
        for a negative divisor -N)."""
        raw = self._to_raw(value)
        low, high = (0, LAST_QUARTER) if self.is_time else TYPES[self.type]
        if not low <= raw <= high:
            raise ValueError(f"{value} does not fit the type {self.type}")
        return raw

    def value_of(self, raw: int) -> float:
        if self.divisor < 0:
            return float(raw * self.multiplier)
        return raw / self.divisor if self.divisor > 1 else float(raw)

    def raw_of_text(self, text: str) -> int | None:
        """Register value of what ebusd answers to a read of the setting (a number, the ebusd name of an entry of the
        value list, or a time), None when it is none of them."""
        if self.is_time:
            time = hours_minutes(slot_time(text))
            return None if time is None else quarters(*time)
        if self.names is not None:
            return next((raw for raw, name in self.names.items() if name == text), None)
        try:
            number = float(text)
        except ValueError:
            return None
        # a read is taken as ebusd gives it: no step is demanded of what the device already holds
        return round_half_away(number / self.multiplier) if self.divisor < 0 else round_half_away(number * self.divisor)

    def raw_of_values(self, values: tuple[str, ...]) -> int | None:
        """Register value from all the fields ebusd answers (one, for a setting)."""
        return self.raw_of_text(values[0]) if values else None

    def on_step(self, value: float) -> bool:
        if self.values is not None:
            return value == int(value) and int(value) in self.values
        steps = (value - self.minimum) / self.step
        return abs(steps - round(steps)) < 1e-6

    def telegram(self, value: float) -> str:
        """Target, command, length and data in hex, as `write -h` takes them: `15502305282500` + `0100`."""
        raw = self.raw(value) & 0xFFFF
        body = bytes.fromhex(self.register) + raw.to_bytes(2, "little")
        return f"{self.zz}{PBSB}05{crc(body):02x}{body.hex()}"

    def placeholder_telegram(self, value: float, placeholder: str) -> str:
        """The same telegram with the checksum byte of the definition (the checksum of the address alone)."""
        telegram = self.telegram(value)
        return telegram[:8] + placeholder + telegram[10:]


def write_note(message: Message, comment: str) -> dict[str, str] | None:
    """What the comment of the write line ebusd loaded adds to the description of the setting, by its language: "after
    Standby and back the years of the holiday dates are 0" from `operating mode; after Standby…`. The metadata gives the
    comment of the read line alone. None when the comment does not go on after the description: it says the same, or it is
    of another release and says what the metadata cannot be compared with."""
    text = comment.replace(WCRC_MARKER, "", 1).strip()
    for language, description in (message.description or {}).items():
        rest = text[len(description):] if description and text.startswith(description) else ""
        note = rest.lstrip()
        if note.startswith(";") and (note := note[1:].strip()):
            return {language: note}
    return None


@dataclass(frozen=True)
class NotWritable:
    key: str
    reason: str
    exposed: bool = True  # False: a kind of write this version does not offer (program slots, date and time)


def write_specs(model: Model, loaded: dict[str, list[Definition]]) -> tuple[dict[str, WriteSpec],
                                                                             list[NotWritable], dict[str, str]]:
    """Specs of the settings the metadata marks writable and ebusd loaded as expected (`loaded`: circuit -> the
    write definitions of `find -f -w`), the settings left read-only with the reason, and the checksum byte of
    each definition (the placeholder ebusd replaces when it has the run-time checksum)."""
    specs, refused, placeholders = {}, [], {}
    for message in model.messages.values():
        if message.write is None:
            continue
        if message.shared_with:
            # this device reads the value from another one's store: a write here is acknowledged and not kept
            refused.append(NotWritable(message.key, f"kept by {message.shared_with}: changed there"))
            continue
        if single_setting(message) is None:
            refused.append(NotWritable(message.key, "not offered by this version (several fields)", False))
            continue
        definition = next((d for d in loaded.get(message.circuit, []) if d.name == message.name and d.direction == "w"),
                          None)
        spec, reason, placeholder = _spec(message, definition)
        if spec is None or definition is None:
            refused.append(NotWritable(message.key, reason))
        else:
            specs[message.key] = replace(spec, note=write_note(message, definition.comment))
            placeholders[message.key] = placeholder
    return specs, refused, placeholders


def _spec(message: Message, definition: Definition | None) -> tuple[WriteSpec | None, str, str]:
    conditions = message.write
    assert conditions is not None
    if conditions.risk not in RISKS:
        return None, f"risk class {conditions.risk!r}", ""
    if conditions.source not in ("ff", "31"):
        return None, f"source {conditions.source!r}", ""
    fields = [f for f in message.fields if f.shown]
    if len(fields) != 1 or fields[0].type not in (*TYPES, TIME):
        return None, "not one 16-bit number", ""
    fld = fields[0]
    if definition is None:
        return None, "ebusd did not load its write definition", ""
    if fld.type == TIME:
        return _time_spec(message, conditions, fld, definition)
    loaded_fields = [f for f in definition.fields if not f.type.startswith("IGN")]
    divisor = fld.divisor or 1
    writable = fld.values
    if conditions.values is not None:  # fewer entries may be written than a read may show
        writable = conditions.values
        if not writable or not writable.items() <= (fld.values or {}).items():
            return None, "its write list is not a part of its value list", ""
    if writable:
        expected = ";".join(f"{raw}={name}" for raw, name in sorted(writable.items(), key=lambda i: int(i[0])))
    else:
        expected = "" if divisor == 1 else str(divisor)
    if (definition.pbsb.lower() != PBSB or definition.zz.lower() != message.address.lower()
            or len(definition.id) != 6 or WCRC_MARKER not in definition.comment
            or len(loaded_fields) != 1 or loaded_fields[0].type != fld.type
            or loaded_fields[0].divisor_or_values != expected):
        return None, "ebusd loaded another write definition", ""
    if fld.values and writable:  # a choice: the list of what may be written is its range
        values = {int(raw): name for raw, name in writable.items()}
        read_values = {int(raw): name for raw, name in fld.values.items()}
        labels = {int(raw): label for raw, label in (fld.value_labels or {}).items()}
        spec = WriteSpec(message.key, message.circuit, message.name, message.address.lower(),
                         definition.id[2:].lower(), fld.type, 1, float(min(values)), float(max(values)), 1.0, None,
                         conditions.source, conditions.risk, conditions.proof, tuple(conditions.open), "definitions",
                         None, values, labels, installer=conditions.installer, level=conditions.level,
                         read_values=read_values if read_values != values else None)
        return spec, "", definition.id[:2].lower()
    # The range of the field (the CSV of the definitions); where the CSV cannot hold one (fractional bounds),
    # the range of the write conditions (metadata from 0.5.5 on). No range: not writable. Nothing here supplies one.
    minimum, maximum, step, bounds_from = fld.minimum, fld.maximum, fld.step, "definitions"
    if minimum is None or maximum is None:
        if conditions.minimum is None or conditions.maximum is None:
            return None, "no range", ""
        minimum, maximum, step, bounds_from = conditions.minimum, conditions.maximum, conditions.step, "metadata"
    if step is None:
        step = float(-divisor) if divisor < 0 else (1.0 if divisor == 1 else 1.0 / divisor)
    spec = WriteSpec(message.key, message.circuit, message.name, message.address.lower(), definition.id[2:].lower(),
                     fld.type, divisor, float(minimum), float(maximum), float(step), fld.unit, conditions.source,
                     conditions.risk, conditions.proof, tuple(conditions.open), bounds_from,
                     conditions.range_source if bounds_from == "metadata" else None,
                     below=conditions.below, above=conditions.above, installer=conditions.installer,
                     level=conditions.level)
    return spec, "", definition.id[:2].lower()


def _time_spec(message: Message, conditions: WriteConditions, fld: Field,
               definition: Definition) -> tuple[WriteSpec | None, str, str]:
    """A time of day: its range is that of the day, neither the metadata nor the write line gives one."""
    if (definition.pbsb.lower() != PBSB or definition.zz.lower() != message.address.lower()
            or len(definition.id) != 6 or WCRC_MARKER not in definition.comment
            or [f.type for f in definition.fields] != [TIME, "IGN:1"] or definition.fields[0].divisor_or_values):
        return None, "ebusd loaded another write definition", ""
    limits = (fld.values, fld.divisor, fld.minimum, fld.maximum, fld.step, conditions.values, conditions.minimum,
              conditions.maximum, conditions.step, conditions.below, conditions.above)
    if any(limit is not None for limit in limits):
        return None, "a time of day with limits this version does not know", ""
    spec = WriteSpec(message.key, message.circuit, message.name, message.address.lower(), definition.id[2:].lower(),
                     TIME, 1, 0.0, float(LAST_QUARTER), 1.0, None, conditions.source, conditions.risk, conditions.proof,
                     tuple(conditions.open), "definitions", installer=conditions.installer, level=conditions.level)
    return spec, "", definition.id[:2].lower()


@dataclass(frozen=True)
class LinkedSetting:
    """A setting another one is held to. It is only read, so it comes from the metadata: whether this program may write
    it (its level, a write line ebusd does not list, a value kept by another device) does not matter."""

    key: str  # <circuit>/<name>
    circuit: str
    name: str
    message: Message | None  # None: the metadata names it and does not have it

    def value(self, values: tuple[str, ...]) -> float | None:
        """The number ebusd answers to a read, None when there is none: the bound is not known then."""
        shown = [f for f in self.message.fields if f.shown] if self.message is not None else []
        if len(shown) != 1 or shown[0].type not in TYPES or shown[0].values or not values:
            return None
        try:
            number = float(values[0])
        except ValueError:
            return None
        return number if math.isfinite(number) else None


def linked(spec: WriteSpec, model: Model) -> tuple[LinkedSetting | None, LinkedSetting | None]:
    """(setting this one must stay at or above, setting it must stay at or below), on the same circuit.
    Uses `above` / `below` from the metadata (0.8.0+) when present, falling back to `LINKED` for older metadata, for the
    settings it has."""
    def setting(name: str) -> LinkedSetting:
        key = f"{spec.circuit}/{name}"
        return LinkedSetting(key, spec.circuit, name, model.messages.get(key))

    if spec.above is not None or spec.below is not None:
        return setting(spec.above) if spec.above else None, setting(spec.below) if spec.below else None
    below = above = None
    for lower, upper in LINKED:
        if spec.name == upper:
            below = setting(lower)
        if spec.name == lower:
            above = setting(upper)
    return (below if below is not None and below.message is not None else None,
            above if above is not None and above.message is not None else None)


def capability(matched_correct: str, matched_placeholder: str) -> str:
    """Whether ebusd computes the run-time checksum, from its answers to two probes of one write telegram that
    differ only in the checksum byte (`EbusdClient.probe_write`): the correct checksum and the placeholder of the
    definition. Neither probe is sent to the bus.

    - "present": the correct checksum matched, the placeholder did not (the fork's build);
    - "absent": the placeholder matched, the correct one did not (a stock ebusd compares the byte as written);
    - "unknown": anything else."""
    if matched_correct == "matched" and matched_placeholder == "not found":
        return "present"
    if matched_correct == "not found" and matched_placeholder == "matched":
        return "absent"
    return "unknown"
