"""The metadata file of a definitions release as devices, messages and entity descriptions.

No Home Assistant dependency: the platforms, the translation generator (`scripts/vendor_metadata.py`) and the tests
all build on this module, so that names, keys and translations cannot drift apart.

The metadata file is `weishaupt-metadata-<version>.json` of a release of the definitions
(https://github.com/aghulas/ebusd-configuration, format in `docs/companion-contract.md` of
https://github.com/aghulas/weishaupt-ebus). A message is identified by `<circuit>/<name>`; these are ebusd's names.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

SCHEMA = 1
METADATA_FILE = Path(__file__).parent / "metadata.json"
# Definitions releases this version of the integration accepts. The second number of a definitions version changes
# when a message or a field is renamed, removed or retyped; the third only adds. 0.5.0 renamed a message of the
# system manager, so 0.4.x and 0.5.x do not expose the same names. 0.5.1 and 0.5.2 added messages: an ebusd that
# runs 0.5.0 to 0.5.2 lacks some of the messages of this metadata (0.5.3 added five reads) and the comparison would
# name them. 0.5.4 differs from 0.5.3 only by the write lines of two settings of the system manager's own circuit:
# the read lines the comparison looks at are the same, and with 0.5.3 those two settings stay read-only (their write
# definition is not loaded). 0.5.5 changes only the metadata (write ranges, risk classes), which the integration
# ships itself: what ebusd loads from 0.5.3 on is the same for reads and writes. So the range starts at 0.5.3. A
# later 0.5.x only adds messages.
# 0.6 renamed fields of HcMode, retyped MixerPump and LegionellaStartTime, renamed DHWExceeded: the second number of
# the definitions changed. With ebusd still on 0.5.x the comparison names the messages that differ (see README).
# 0.7, 0.8 and 1.0 keep the same 669 metadata messages, field names and types (adding composite-read carriers and
# optional metadata keys: write.below/above, stored_only, pointer, and fs2 shared_with programs). From 1.0.0 on,
# breaking changes bump the first number.
# 2.0 scales one value: SwitchOnRuntime is in minutes with a negative divisor (-15: ebusd multiplies, value = raw x 15,
# see WriteSpec.multiplier); the schema stays 1 and nothing else changes.
# 3.0 keeps schema 1 and renames or retypes: ControlVariation of the room units becomes a value list (written by
# name), the holiday years become HolidayStartYear / HolidayEndYear (`renamed_from` on the message), and the status
# the boiler status broadcast (`broadcast/KaStatus`) carried is decoded as a message of its own device where one sends
# it: `ka/Status` under a system manager, with four fields renamed, and `ob/Status` on an oil boiler (`SUPERSEDED`).
# The bridge reads 2.x and 3.x metadata alike: what changes is in the metadata it is given.
# 4.0 puts ebusd access levels on the lines (`write.level` "install" on the write line of the settings of the
# panel's installer level, `level` "NOT_YET_CONFIRMED" on every line of a hypothesis, see `HYPOTHESIS_LEVEL`), moves
# the holiday dates and level to comfort and the manager's hot-water setpoint to regulation, and ships the
# hypotheses on the stable release. Schema 1 still: the keys are new, nothing is renamed.
ACCEPTED_DEFINITIONS = (0, 6), (5, 0)  # first version accepted, first version no longer accepted
# A broadcast message that the definitions decode as a message of a device on an installation where that device is
# there: ebusd then fills the device's message and leaves the broadcast one empty. Not a rename (`renamed_from`
# cannot say it: the broadcast message is still the one of a boiler without a system manager), so it is held here.
# Each entry: broadcast key -> the messages that take it over, each with its own fields. From the definitions 3.1 the
# gas automats of the WTC-A series (`ga12`, `ga315`, one of them loaded at 08) take it over too.
SUPERSEDED: dict[str, tuple[str, ...]] = {
    "broadcast/KaStatus": ("ka/Status", "ob/Status", "ga12/Status", "ga315/Status"),
}
# The fields of `broadcast/KaStatus` that `ka/Status` names otherwise (definitions 3.0.0): the same bits and bytes,
# named for what the system manager sends in them. The other fields keep their names. Under a system manager, an
# ebusd that runs definitions before 3.0.0 decodes the manager's status as `broadcast/KaStatus`: the bridge then
# reads it there for `ka/Status` (`Model.fallbacks`), field by field in this order, which this table vouches for.
KASTATUS_FIELDS_UNDER_MANAGER = {
    "flame": "boilerdemand",
    "dhwpump": "dhwload",
    "supplytemp": "decoupletemp",
    "supplysettemp": "heatdemandtemp",
}
TAKEN_OVER_UNDER_MANAGER = ("ka/Status", "broadcast/KaStatus", KASTATUS_FIELDS_UNDER_MANAGER)
# The status the system manager broadcasts from f1 (`ka/Status`) and the boiler automats whose file defines a status
# of its own for the same telegram (`ob/Status` from 2.4.0, `ga12/Status` and `ga315/Status` from 3.1). ebusd keeps
# one of them: on a bus with the manager and such an automat it loads the automat's file first and refuses
# `ka/Status` (the last message of `15.w.ka` from 3.1; up to 3.0.2 the manager's file stopped there). The manager's
# status then comes as the automat's message, with the boiler's meaning: neither is read (`Model.superseded`).
# From the definitions 3.2.0 `ka/Status` is a message of the broadcast file, which ebusd reads before any scan file,
# available where a Kromschroeder device answered the scan at 15 ("proposal B"): ebusd lists it next to the automat's
# `Status` and decodes the manager's broadcast with it, the automat's `Status` staying empty. The bridge knows which
# case it is from ebusd (`find -f -c ka` lists `Status` or not), not from the version of the metadata: an external
# ebusd may run older files than the metadata (`manager_status` of `Model.superseded`).
OWN_STATUS_UNDER_MANAGER = ("ka/Status", ("ob/Status", "ga12/Status", "ga315/Status"))

ON_OFF = {"0": "off", "1": "on"}
NAME_SEPARATOR = " – "
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


# The ebusd access level of the installer writes (`write.level`) and of the hypotheses (the message's `level`),
# definitions 4.0.0 and later. ebusd hides a line with a level from a client not granted it: the add-on grants
# `install` always (the bridge's installer switch is the gate) and `NOT_YET_CONFIRMED` with its experimental reads.
INSTALL_LEVEL = "install"
HYPOTHESIS_LEVEL = "NOT_YET_CONFIRMED"


def accepts(version: str) -> bool:
    """Whether this bridge reads the metadata of this definitions release (`ACCEPTED_DEFINITIONS`)."""
    try:
        parts = tuple(int(part) for part in version.split(".")[:2])
    except ValueError:
        return False
    first, beyond = ACCEPTED_DEFINITIONS
    return first <= parts < beyond


def slug(text: str) -> str:
    """`BurnerInOperation` -> `burner_in_operation`: a translation key for a value-list entry."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    return re.sub(r"[^a-z0-9]+", "_", words.lower()).strip("_")


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    index: int  # position in the answer of `read`
    kind: str
    label: dict[str, str] | None = None
    unit: str | None = None
    divisor: int | None = None
    values: dict[str, str] | None = None
    value_labels: dict[str, dict[str, str]] | None = None  # raw value -> label per language
    skip: bool = False
    guard: bool = False
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    description: dict[str, str] | None = None  # the translated comment of the definitions (shown by the panel)
    absent: float | None = None  # the value the device sends when the sensor is not fitted, when the metadata says
    renamed_from: str | None = None  # the field's former name, when a release renamed it (definitions 0.6.0 and later)
    # a value strictly below it means the device sent none (a value that varies, so `absent` cannot name it), when the
    # metadata says (definitions 3.0.2 and later: `roomtemp` of `HcMode`, -50.0)
    absent_below: float | None = None
    # the reading that means the function is off, outside min/max, when the metadata says (definitions 3.9.0 and
    # later: the room units' FrostProtectionLimitTemp, 1.0); published as the number, never written
    off: float | None = None

    @property
    def shown(self) -> bool:
        return not self.skip and not self.guard


@dataclass(frozen=True)
class WriteConditions:
    """`write` of a message in the metadata: present only when a lot proves the write."""

    source: str  # "ff" or "31"
    runtime_checksum: bool
    risk: str  # "comfort" or "regulation"
    proof: str
    open: tuple[str, ...] = ()
    # range of a setting whose field has none in the CSV (fractional bounds), from metadata 0.5.5 on
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    range_source: str | None = None
    # linked bounds on the same circuit (definitions 0.8.0 and later): this setting must stay at or below `below`,
    # and at or above `above`
    below: str | None = None
    above: str | None = None
    # the ebusd access level of the write line (definitions 4.0.0 and later): "install", or None for none
    level: str | None = None
    # whether the write is an installer write (installer switch, `installer/set` topic, confirmation): from
    # `level` when the document carries write levels (4.0.0 and later), from `risk` "regulation" before
    installer: bool = False


@dataclass(frozen=True)
class Message:
    key: str
    circuit: str
    name: str
    address: str
    device: str
    menu: str
    kind: str
    label: dict[str, str]
    passive: bool
    poll: str | None
    fields: tuple[Field, ...]
    compose: bool = False
    family: str | None = None
    group: str | None = None
    position: dict[str, int] | None = None
    same_as: str | None = None
    write: WriteConditions | None = None
    renamed_from: str | None = None  # key of the message in the releases before the rename
    read: bool = True  # False: a write-only message (the date and time broadcast), which no read compares
    description: dict[str, str] | None = None  # the translated comment of the definitions (shown by the panel)
    # key of the message on another device whose store this one reads (definitions 0.5.15 and later): a write here
    # is acknowledged and not kept; the value is changed there
    shared_with: str | None = None
    # key of the member of a family this message continues (definitions 2.4.0 and later): one entry of a fault
    # history read in two telegrams; the message is not in the group's members, its fields belong to that entry
    part_of: str | None = None
    # a hypothesis (metadata `status: "hypothesis"`, definitions 4.0.0 and later at the ebusd level
    # NOT_YET_CONFIRMED): its record (`hypothesis` of the message: id, claim, expect, compare, ...). Only in
    # `Model.messages` with the experimental reads, read only, read with the settings, published marked experimental
    hypothesis: dict[str, Any] | None = None

    @property
    def experimental(self) -> bool:
        return self.hypothesis is not None

    @property
    def writable(self) -> bool:
        return self.write is not None

    @property
    def reading_class(self) -> str | None:
        """How the reading loop reads the message: its `poll`, except a counter the definitions give no class
        (`poll` null: the boilers' service hours, from 3.4.0 the yields and pump hours of the WRSol), read with the
        settings, every `poll_program_interval`. Up to 0.4.2 such a counter was never read."""
        if self.poll is None and self.kind == "counter":
            return "on_demand"
        return self.poll

    @property
    def guard(self) -> Field | None:
        return next((f for f in self.fields if f.guard), None)

    def field(self, name: str) -> Field | None:
        return next((f for f in self.fields if f.name == name), None)


@dataclass(frozen=True)
class Menu:
    """A menu of a type of device, as the vendor's controllers and service tool organise their values."""

    id: str
    parent: str  # "" for a top menu
    label: dict[str, str]


@dataclass(frozen=True)
class Circuit:
    circuit: str
    address: str
    file: str


@dataclass(frozen=True)
class Device:
    id: str
    type: str
    label: dict[str, str]
    circuits: tuple[Circuit, ...]


@dataclass(frozen=True)
class FaultPointer:
    """How a fault-history group's pointer message maps to the most recent ring-buffer slot (definitions 0.8.0+)."""

    message: str
    field: str
    base: int
    step: int


@dataclass(frozen=True)
class Group:
    """Messages shown as one object: a weekly program, the fault history of a boiler."""

    key: str  # <circuit>/<id>
    family: str
    circuit: str
    device: str
    id: str
    label: dict[str, str]
    members: tuple[str, ...]
    stored_only: bool = False  # program stored by the device but not followed by the installation (0.8.0+)
    pointer: FaultPointer | None = None  # fault_history ring-buffer pointer (0.8.0+)


@dataclass(frozen=True)
class ValueEntity:
    """One value of one message, shown as a sensor or a binary sensor."""

    message: Message
    field: Field
    translation_key: str
    name: dict[str, str]

    @property
    def key(self) -> str:
        """Identity of the entity: circuit, message and field, never a label."""
        return f"{self.message.key}/{self.field.name}"

    @property
    def platform(self) -> str:
        return "binary_sensor" if self.field.values == ON_OFF else "sensor"

    @property
    def kind(self) -> str:
        return self.field.kind

    @property
    def options(self) -> dict[str, str] | None:
        """ebusd name of each value-list entry -> state key, for an enumeration sensor."""
        if self.field.values is None or self.platform != "sensor":
            return None
        return {name: slug(name) for name in self.field.values.values()}

    def option_labels(self, language: str) -> dict[str, str]:
        """State key -> label of the value-list entry, for the translations."""
        values, labels = self.field.values or {}, self.field.value_labels or {}
        return {slug(name): labels[raw][language] for raw, name in values.items()}

    @property
    def former_key(self) -> str | None:
        """Key the entity had before its message or its field was renamed, None when neither was."""
        return former_key(self.message, self.field)

    @property
    def diagnostic(self) -> bool:
        """Shown in the diagnostic section of the device: everything that is not a live value or a state.
        Settings are there too in a read-only version (a sensor cannot be in the configuration section)."""
        return self.kind not in ("live", "state")

    @property
    def enabled_default(self) -> bool:
        """Enabled when created: live values, states and the operating counters. Settings, diagnostics and the
        per-fault counters are created disabled; a disabled entity is never requested from the bus."""
        if self.message.family == "fault_counter":
            return False
        return self.kind in ("live", "state", "counter")


@dataclass(frozen=True)
class NumberDescription:
    """The entity of a writable setting: a number, or a select when its field has a value list. It has the name
    and translation key of the sensor that shows the same register, and writes through its own message."""

    message: Message
    field: Field
    translation_key: str
    name: dict[str, str]

    @property
    def key(self) -> str:
        return f"{self.message.key}/{self.field.name}"

    @property
    def former_key(self) -> str | None:
        return former_key(self.message, self.field)

    @property
    def platform(self) -> str:
        return "select" if self.field.values else "number"

    @property
    def options(self) -> dict[str, str]:
        """Option key (slug of the ebusd name) -> raw value, for a select."""
        return {slug(name): raw for raw, name in (self.field.values or {}).items()}

    def option_labels(self, language: str) -> dict[str, str]:
        values, labels = self.field.values or {}, self.field.value_labels or {}
        return {slug(name): labels[raw][language] for raw, name in values.items()}


@dataclass(frozen=True)
class GroupEntity:
    """One sensor for a group of messages."""

    group: Group
    translation_key: str
    name: dict[str, str]

    @property
    def key(self) -> str:
        return f"{self.group.circuit}/group/{self.group.id}"

    @property
    def enabled_default(self) -> bool:
        """The fault history of a boiler is enabled when created; the weekly programs are not."""
        return self.group.family == "fault_history"


@dataclass(frozen=True)
class Mismatch:
    """A message of the metadata that ebusd did not load, or loaded with another definition."""

    key: str
    reason: str  # "missing" or "differs"
    detail: str = ""


@dataclass(frozen=True)
class Hypothesis:
    """A message whose meaning is a hypothesis (metadata `status: "hypothesis"`): what the installation report needs to
    read it and to say what to compare (`hypothesis` of the message)."""
    key: str
    circuit: str
    name: str
    address: str
    device: str
    record: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.record.get("id") or "")


@dataclass
class Model:
    version: str
    commit: str
    languages: tuple[str, ...]
    devices: dict[str, Device]
    messages: dict[str, Message]
    groups: dict[str, Group]

    @cached_property
    def value_entities(self) -> tuple[ValueEntity, ...]:
        return _value_entities(self)

    @cached_property
    def group_entities(self) -> tuple[GroupEntity, ...]:
        return _group_entities(self)

    @cached_property
    def setting_entities(self) -> tuple[NumberDescription, ...]:
        return _setting_entities(self)

    @property
    def number_entities(self) -> tuple[NumberDescription, ...]:
        return tuple(d for d in self.setting_entities if d.platform == "number")

    @property
    def select_entities(self) -> tuple[NumberDescription, ...]:
        return tuple(d for d in self.setting_entities if d.platform == "select")

    @property
    def writable_programs(self) -> tuple[Group, ...]:
        """Programs whose 21 slots all have write conditions (proven on that device) and are kept by that device
        (not read from another device's store, `shared_with`)."""
        return tuple(g for g in self.groups.values() if g.family == "program"
                     and all(self.messages[k].write is not None and not self.messages[k].shared_with
                             for k in g.members))

    def shared_group(self, group: Group) -> Group | None:
        """The program of another device whose store this program reads (`shared_with` on its slots), if any."""
        other = self.messages[group.members[0]].shared_with
        if not other or other not in self.messages:
            return None
        key = f"{self.messages[other].circuit}/{self.messages[other].group}"
        return self.groups.get(key)
    _by_circuit: dict[str, Device] = field(default_factory=dict)
    menus: dict[str, tuple[Menu, ...]] = field(default_factory=dict)  # device type -> its menus, in order
    # the messages whose meaning is a hypothesis (`status: "hypothesis"`), always; in `messages` too only with the
    # experimental reads (`from_dict(experimental=True)`), else never polled, published, described or compared
    hypotheses: dict[str, Hypothesis] = field(default_factory=dict)
    experimental: bool = False  # the hypotheses are in `messages` (experimental reads on)
    # the document carries ebusd access levels on its write lines (`write.level`, definitions 4.0.0 and later): the
    # installer writes are those of level "install"; without, those of risk "regulation"
    write_levels: bool = False

    @classmethod
    def load(cls, path: Path = METADATA_FILE, experimental: bool = False) -> Model:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")), experimental)

    @classmethod
    def from_dict(cls, data: dict[str, Any], experimental: bool = False) -> Model:
        """`experimental`: the experimental reads are on, the hypotheses join the messages (read only, read with the
        settings). Off, they stay out: ebusd, not granted their level, does not list them."""
        if data.get("schema") != SCHEMA:
            raise ValueError(f"metadata schema {data.get('schema')!r}, this version reads schema {SCHEMA}")
        devices = {
            key: Device(key, d["type"], d["label"], tuple(Circuit(**c) for c in d["circuits"]))
            for key, d in data["devices"].items()}
        write_levels = any(isinstance(m.get("write"), dict) and m["write"].get("level")
                           for m in data["messages"].values())
        hypotheses = {key: Hypothesis(key, m["circuit"], m["name"], m["address"], m["device"],
                                      dict(m.get("hypothesis") or {}))
                      for key, m in data["messages"].items() if is_hypothesis(m)}
        messages = {key: _message(key, m, write_levels) for key, m in data["messages"].items()
                    if experimental or key not in hypotheses}
        groups = {
            f"{g['circuit']}/{g['id']}": Group(
                f"{g['circuit']}/{g['id']}", g["family"], g["circuit"], g["device"],
                g["id"], g["label"], tuple(g["members"]),
                bool(g.get("stored_only")),
                FaultPointer(**g["pointer"]) if g.get("pointer") else None)
            for g in data["groups"]}
        model = cls(data["definitions"]["version"], data["definitions"].get("commit", ""),
                    tuple(data["languages"]), devices, messages, groups)
        model._by_circuit = {c.circuit: d for d in devices.values() for c in d.circuits}
        model.hypotheses = hypotheses
        model.experimental = experimental
        model.write_levels = write_levels
        model.menus = {kind: tuple(Menu(m["id"], m.get("parent") or "", m["label"]) for m in items)
                       for kind, items in data.get("menus", {}).items()}
        return model

    def current_key(self, key: str) -> str | None:
        """The key of a message by its key now, or by the key it had before a release renamed it (`renamed_from`):
        `fs1/HolidayStartThird` is `fs1/HolidayStartYear` from 3.0.0 on. None for a key the metadata does not know.
        A key that names a message now is that message, whatever another one was called before."""
        if key in self.messages:
            return key
        return next((m.key for m in self.messages.values() if m.renamed_from == key), None)

    def superseded(self, circuits: set[str] | list[str], manager_status: bool = False) -> set[str]:
        """The status messages not read on this installation. The broadcast messages ebusd leaves empty
        (`SUPERSEDED`): those another message of the metadata takes over, on a circuit that is there. And under a
        system manager with a boiler automat that has a status of its own (`OWN_STATUS_UNDER_MANAGER`): with
        `manager_status` (ebusd lists `ka/Status` there, definitions 3.2.0 and later) the automat's status, which
        ebusd leaves empty; without it (definitions before 3.2.0) ebusd refuses `ka/Status` and gives the
        manager's status to the automat's message, decoded with the boiler's meaning, and neither is the state of
        its device. Empty with metadata before 3.0.0, which has none of these messages."""
        present = set(circuits)
        out = {key for key, takers in SUPERSEDED.items() if key in self.messages
               and any(t in self.messages and self.messages[t].circuit in present for t in takers)}
        both = self._own_status_under_manager(present)
        return out | (both - {OWN_STATUS_UNDER_MANAGER[0]} if manager_status else both)

    def status_not_established(self, circuits: set[str] | list[str], manager_status: bool = False) -> set[str]:
        """`ka/Status` and the status of a boiler automat (`OWN_STATUS_UNDER_MANAGER`) where both circuits are
        there and ebusd does not list `ka/Status` (`manager_status` false, definitions before 3.2.0): no
        installation of that kind is on record, and ebusd keeps one message for the telegram of both. Empty where
        ebusd lists `ka/Status`: it decodes the manager's broadcast as the manager's status."""
        return set() if manager_status else self._own_status_under_manager(set(circuits))

    def _own_status_under_manager(self, present: set[str]) -> set[str]:
        """`ka/Status` and the statuses of the boiler automats of `OWN_STATUS_UNDER_MANAGER` where the manager and
        such an automat are both there; empty otherwise."""
        manager, automats = OWN_STATUS_UNDER_MANAGER
        if manager not in self.messages or self.messages[manager].circuit not in present:
            return set()
        theirs = {k for k in automats if k in self.messages and self.messages[k].circuit in present}
        return theirs | {manager} if theirs else set()

    def circuit_aliases(self) -> dict[str, tuple[str, dict[str, str]]]:
        """Circuit now -> (former circuit, {name now: former name}) for a circuit a release renamed, which no message
        of this metadata still has (definitions 3.7.0: the WRSol's `sol` became `wrsol`, `BufferTopTemp` became
        `StorageTopTemp`), from the messages' `renamed_from`. The bridge also publishes the state of such a circuit
        under its former names for the clients of the earlier release (deprecated, `Bridge.publish_circuit_state`)."""
        circuits = {m.circuit for m in self.messages.values()}
        out: dict[str, tuple[str, dict[str, str]]] = {}
        for message in self.messages.values():
            former, _, name = (message.renamed_from or "").partition("/")
            if former and name and former != message.circuit and former not in circuits:
                out.setdefault(message.circuit, (former, {}))[1][message.name] = name
        return out

    def former_names(self, circuit: str, state: dict[str, Any], circuits: set[str] | list[str],
                     manager_status: bool = False) -> list[str]:
        """The keys of a `<circuit>/state` object (`Message`, or `Message.field`) that hold a value under a name the
        metadata no longer gives it: a message renamed (`renamed_from`), a field renamed (`renamed_from`, and the
        four `ka/Status` fields `KASTATUS_FIELDS_UNDER_MANAGER` names), a broadcast message another one takes over
        on this installation (`superseded`). Every other key is left alone, a message the metadata no longer knows
        included: only what this metadata publishes under another name is named."""
        out: list[str] = []
        superseded = self.superseded(circuits, manager_status)
        for name, value in state.items():
            key = f"{circuit}/{name}"
            if key in superseded or (key not in self.messages and self.current_key(key) is not None):
                out.append(name)
                continue
            message = self.messages.get(key)
            if message is None or not isinstance(value, dict):
                continue
            now = {f.name for f in message.fields}
            former = {f.renamed_from for f in message.fields if f.renamed_from}
            if key == TAKEN_OVER_UNDER_MANAGER[0]:
                former |= {old for old, new in TAKEN_OVER_UNDER_MANAGER[2].items() if new in now}
            out += [f"{name}.{f}" for f in value if f in former and f not in now]
        return out

    def fallbacks(self, message: Message) -> tuple[str, ...]:
        """Where else to read a message when ebusd does not know it (`ERR: element not found`): ebusd runs
        definitions older than the metadata. Its former key (`renamed_from`, same values), and for `ka/Status`
        the status broadcast an older ebusd decodes it as (`TAKEN_OVER_UNDER_MANAGER`), when its fields line up
        with those of `ka/Status`. Read by position, published under the names of the metadata."""
        out: list[str] = []
        if message.renamed_from and message.renamed_from not in self.messages:
            out.append(message.renamed_from)
        key, broadcast, renamed = TAKEN_OVER_UNDER_MANAGER
        if message.key == key and broadcast in self.messages:
            theirs = self.messages[broadcast].fields
            if len(theirs) == len(message.fields) and all(
                    renamed.get(t.name, t.name) == o.name and t.type == o.type and t.skip == o.skip
                    for t, o in zip(theirs, message.fields)):
                out.append(broadcast)
        return tuple(out)

    def device_of(self, message: Message) -> Device:
        return self.devices[message.device]

    def address_of(self, circuit: str) -> str | None:
        device = self._by_circuit.get(circuit)
        return next((c.address for c in device.circuits if c.circuit == circuit), None) if device else None

    def present_devices(self, slave_addresses: set[str],
                        loaded: dict[str, set[str]] | None = None) -> dict[str, Device]:
        """Devices with at least one circuit whose address answers on the bus. The device of the broadcast
        messages has no address of its own: it is present as soon as another device is.

        Two devices of the metadata may answer at one address (from 2.4.0 the gas boiler `bc1` and the oil boiler
        `ob`, both at `08`): ebusd loads the file of one of them, chosen by the identification the device gives.
        `loaded` maps an address to the circuits of the files ebusd loaded for it (`loaded_circuits`). Where ebusd
        names a file at an address, only the devices of the circuits of that file are present there: a device counts
        only when ebusd loaded the file of its circuit at its address. At `08` that file may be upstream's `hc`,
        which ebusd loads for an automat software the definitions have no file of: no device of the metadata is
        present there then. An address with no file named yet keeps every device that may answer at it; the
        engine then takes a circuit only once ebusd holds definitions of it (`find`)."""

        def answers(c: Circuit) -> bool:
            if c.address not in slave_addresses:
                return False
            here = (loaded or {}).get(c.address)
            return c.circuit in here if here else True

        present = {key: device for key, device in self.devices.items() if any(answers(c) for c in device.circuits)}
        if present:
            present.update({key: device for key, device in self.devices.items()
                            if all(c.address == "fe" for c in device.circuits)})
        return present

    def compare(self, circuits: set[str], loaded: dict[str, list]) -> list[Mismatch]:
        """Compare the messages of `circuits` with the definitions ebusd loaded (`loaded`: circuit -> list of
        ebusd.Definition). ebusd cannot tell which release it runs, so this is done message by message."""
        mismatches = []
        for message in self.messages.values():
            if message.circuit not in circuits or not (message.read or message.passive):
                continue
            candidates = [d for d in loaded.get(message.circuit, [])
                          if d.name == message.name and (d.is_passive if message.passive else d.is_read)]
            if not candidates:
                mismatches.append(Mismatch(message.key, "missing"))
                continue
            detail = _difference(message, candidates[0])
            if detail:
                mismatches.append(Mismatch(message.key, "differs", detail))
        return mismatches


def is_hypothesis(data: dict[str, Any]) -> bool:
    """A message of the metadata whose meaning is a hypothesis: `status` "hypothesis" (definitions 4.0.0, and the
    test channel before), or its lines at the level NOT_YET_CONFIRMED."""
    return data.get("status") == "hypothesis" or data.get("level") == HYPOTHESIS_LEVEL


def _message(key: str, data: dict[str, Any], write_levels: bool = False) -> Message:
    fields = tuple(
        Field(f["name"], f["type"], index, f.get("kind", data["kind"]), f.get("label"), f.get("unit"),
              f.get("divisor"), f.get("values"), f.get("value_labels"), bool(f.get("skip")), bool(f.get("guard")),
              f.get("min"), f.get("max"), f.get("step"), f.get("description"), f.get("absent"), f.get("renamed_from"),
              f.get("absent_below"), f.get("off"))
        for index, f in enumerate(data["fields"]))
    hypothesis = (dict(data.get("hypothesis") or {}) or {"id": ""}) if is_hypothesis(data) else None
    write = None if hypothesis is not None else data.get("write")  # a hypothesis is never written
    level = (write or {}).get("level") or None
    conditions = None if write is None else WriteConditions(
        write["source"], bool(write.get("runtime_checksum")), write["risk"], write.get("proof", ""),
        tuple(write.get("open", ())), write.get("min"), write.get("max"), write.get("step"), write.get("range_source"),
        write.get("below"), write.get("above"), level,
        level == INSTALL_LEVEL if write_levels else write["risk"] == "regulation")
    # a hypothesis is read with the settings, whatever its class: once an hour, from ebusd's cache in between
    poll = "on_demand" if hypothesis is not None else data.get("poll")
    return Message(key, data["circuit"], data["name"], data["address"], data["device"], data["menu"], data["kind"],
                   data["label"], bool(data["passive"]), poll, fields, bool(data.get("compose")),
                   data.get("family"), data.get("group"), data.get("position"), data.get("same_as"),
                   conditions, data.get("renamed_from"), bool(data.get("read", True)), data.get("description"),
                   data.get("shared_with"), data.get("part_of"), hypothesis)


def _base_type(name: str) -> str:
    """`BI0:1` of ebusd is the `BI0` of the metadata; other lengths (`BI0:7`, `HEX:2`) are written in both."""
    return name[:-2] if name.startswith("BI") and name.endswith(":1") else name


def former_key(message: Message, fld: Field) -> str | None:
    """`<message>/<field>` before a release renamed the message (`renamed_from` on the message) or the field
    (`renamed_from` on the field, definitions 0.6.0 and later); None when neither was renamed."""
    if not message.renamed_from and not fld.renamed_from:
        return None
    return f"{message.renamed_from or message.key}/{fld.renamed_from or fld.name}"


def _difference(message: Message, definition) -> str:
    """Empty when the definition ebusd loaded is the one the metadata describes. A field renamed by a later release
    (`renamed_from`) may still carry its former name in ebusd: the values are the same, read by position."""
    loaded = [f for f in definition.fields if not f.type.startswith("IGN")]
    names = [f.name for f in loaded]
    if len(names) != len(message.fields) or any(
            name not in (ours.name, ours.renamed_from) for name, ours in zip(names, message.fields)):
        return f"fields {','.join(f.name for f in loaded)}"
    for ours, theirs in zip(message.fields, loaded):
        if _base_type(theirs.type) != _base_type(ours.type):
            return f"{ours.name}: type {theirs.type}, expected {ours.type}"
        if ours.values is not None:
            expected = ";".join(f"{raw}={name}" for raw, name in sorted(ours.values.items(), key=lambda i: int(i[0])))
        else:
            expected = "" if ours.divisor is None else str(ours.divisor)
        if theirs.divisor_or_values != expected:
            return f"{ours.name}: divisor or values {theirs.divisor_or_values!r}, expected {expected!r}"
        if theirs.unit != (ours.unit or ""):
            return f"{ours.name}: unit {theirs.unit!r}, expected {ours.unit!r}"
    return ""


def _value_entities(model: Model) -> tuple[ValueEntity, ...]:
    """One entity per value that is not part of a group, with a name that is unique on its device.

    The translation key is `<device type>_<message>` (one value) or `<device type>_<message>_<field>`: devices of
    one type share their names. A message that reads the same register as another of its device is left out."""
    drafts = []
    for message in model.messages.values():
        if message.same_as or message.family in ("program", "fault_history"):
            continue
        # a hypothesis (experimental reads) is no entity of its own: its name may be that of an established value
        # of its device (`em2/MixerClosing` and the field `valveclosing` of `HcMode`, definitions 4.0.0)
        if message.experimental:
            continue
        if not (message.read or message.passive):  # write-only (the date and time broadcast): nothing to show
            continue
        shown = [f for f in message.fields if f.shown]
        for fld in shown:  # a time of day (TTQ, LegionellaStartTime from 0.6.0) is shown as its text, 08:30
            single = len(shown) == 1
            label = message.label if single or fld.label is None else fld.label
            composed = {lang: f"{message.label[lang]}{NAME_SEPARATOR}{text}" for lang, text in label.items()}
            name = label if single or not message.compose else composed
            drafts.append([message, fld, single, name, composed])
    device_type = {m.key: model.device_of(m).type for m in model.messages.values()}
    scope = _name_scopes(model)
    # a field whose name is already used on its device is prefixed with the label of its message
    for _ in range(2):
        used = Counter((scope[message.circuit], name["en"]) for message, _, _, name, _ in drafts)
        for draft in drafts:
            message, _, single, name, composed = draft
            if used[(scope[message.circuit], name["en"])] > 1 and not single:
                draft[3] = composed
    entities = []
    for message, fld, single, name, _ in drafts:
        key = f"{device_type[message.key]}_{message.name.lower()}" + ("" if single else f"_{fld.name.lower()}")
        entities.append(ValueEntity(message, fld, key, name))
    _check_unique(entities, scope)
    return tuple(entities)


def _name_scopes(model: Model) -> dict[str, str]:
    """Circuit -> where the names of its values must be unique: its device, or the circuit alone where another
    circuit of the device is at the same address. Those are files of which ebusd loads one (`gas_boiler_a`: `ga12`
    or `ga315` at 08, definitions 3.1), never on the bus together; the circuits of the system manager (`ka` at 15,
    `em1` at 50) are, and share one scope."""
    out: dict[str, str] = {}
    for device in model.devices.values():
        at = Counter(c.address for c in device.circuits)
        for c in device.circuits:
            out[c.circuit] = f"{device.id}/{c.circuit}" if at[c.address] > 1 else device.id
    return out


def single_setting(message: Message) -> Field | None:
    """The field of a writable setting of one value, None for anything else (program slots, the date and time
    broadcast: several fields, not exposed by this version)."""
    shown = [f for f in message.fields if f.shown]
    if not message.writable or message.kind != "setting" or message.family or len(shown) != 1:
        return None
    return shown[0]


def _setting_entities(model: Model) -> tuple[NumberDescription, ...]:
    """One entity per writable register of a device. A writable message that reads the same register as another
    message of its device (`same_as`, e.g. the system manager's own circuit `em1` and `ka`) gets none when the
    other one is writable too, and otherwise takes the name of the other one's sensor, which is the one shown."""
    shown = {e.message.key: e for e in model.value_entities}
    numbers = []
    for message in model.messages.values():
        if single_setting(message) is None:
            continue
        if message.same_as:
            if model.messages[message.same_as].writable:
                continue
            base = shown[message.same_as]
        else:
            base = shown[message.key]
        numbers.append(NumberDescription(message, base.field, base.translation_key, base.name))
    return tuple(numbers)


def _group_entities(model: Model) -> tuple[GroupEntity, ...]:
    entities = []
    for group in model.groups.values():
        if group.family == "fault_counter":  # its counters are value entities
            continue
        prefix = "program" if group.family == "program" else model.devices[group.device].type
        entities.append(GroupEntity(group, f"{prefix}_{group.id}", group.label))
    _check_unique(entities, _name_scopes(model))
    return tuple(entities)


def _check_unique(entities, scope: dict[str, str]) -> None:
    names: dict[str, dict[str, str]] = {}
    for entity in entities:
        known = names.setdefault(entity.translation_key, entity.name)
        if known != entity.name:
            raise ValueError(f"translation key {entity.translation_key}: {known} and {entity.name}")
    per_device = Counter(
        ((scope.get(e.message.circuit, e.message.device) if isinstance(e, ValueEntity)
          else scope.get(e.group.circuit, e.group.device)), e.name["en"]) for e in entities)
    twice = [key for key, count in per_device.items() if count > 1]
    if twice:
        raise ValueError(f"names used twice on a device: {twice}")


def loaded_circuits(files_by_address: dict[str, tuple[str, ...]]) -> dict[str, set[str]]:
    """Address -> the circuits of the files ebusd loaded for it, from the file names of `info`
    (`kromschroeder/08.w.bc1.SW1104.csv`: `ZZ.ID.CIRCUIT…`, the circuit is the third part)."""
    out: dict[str, set[str]] = {}
    for address, files in files_by_address.items():
        for name in files:
            parts = name.rsplit("/", 1)[-1].split(".")
            if len(parts) > 3:
                out.setdefault(address.lower(), set()).add(parts[2].lower())
    return out
