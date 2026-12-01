# Regulation descriptor — format, version 1

> **Status.** Version 1 of the format, formal schema in
> [`regulation-descriptor.schema.json`](regulation-descriptor.schema.json) (JSON Schema draft 2020-12).
> `weishaupt2mqtt` builds it for one heating circuit (`fs1`). Its read and write bindings are proven against the
> bridge without a bus (`tests/test_descriptor.py`); nothing is proven on a live installation yet, and no client
> reads the document yet.
>
> **The number stays 1 for now.** No released version of a bridge publishes the descriptor, so the format was
> revised in place: `schema` will change with the first incompatible change made after a release carries it.

## Purpose

The regulation descriptor is the **machine-readable document** a bridge publishes to say, of an equipment, **what
it regulates and what can be read and written**: its regulations (type of loop, setpoint, measured value, actuator,
reading period, write limit), their parameters (vendor code, label, group, unit, bounds, access level), their
programs and their faults. It describes a **structure, not the moment**: the values are in the state topics, and
so is what is open to writes right now; the descriptor says what exists, where to read it, where to write it and
within which bounds, on this installation.

It serves three uses:

1. **Drawing the view of an equipment** without the client carrying a table of parameters of its own.
2. **Motivating a proposed change of a setting**, from the bounds, codes and groups of the descriptor.
3. **Telling when a bridge is finished**: when its descriptor is complete (see "Conformance levels").

This document specifies **the format**. The write interface and its guards stay those of each bridge's MQTT
contract (here [`mqtt-contract.md`](mqtt-contract.md)).

The format is the one of the bridges that choose to publish it. It carries no brand, product or site name, in the
schema identifier, the topics or the field names. What links equipments to one another (a room, its circuit, its
boiler) is not in it: that is a model of the building, built on top of several descriptors.

## Transport

One document per bridge, **retained**, on a conventional topic under the base topic of the bridge:

```
<base_topic>/bridge/descriptor      (retained)   the descriptor
<base_topic>/bridge/info            (retained)   version, health, devices present
<base_topic>/bridge/state           (retained)   online / offline (LWT)
```

The descriptor gives the **read and write bindings** to the state and command topics of the bridge; it does not
define those topics. Each bridge keeps its own.

**The structure, not the moment.** The descriptor is built by the running bridge and says what is true of the
installation as long as its structure holds: which devices are there, which settings the bridge accepts to write
in principle. The bridge publishes it again when that structure changes (a device appears, other definitions are
loaded), and not otherwise. What changes from one minute to the next stays in the state of the bridge, which the
descriptor points at: `bridge.write_switches` names the values that tell whether writes are open now. A client
takes the retained document as the current one and follows its updates. A bridge that cannot build its descriptor
clears the topic (empty retained payload).

### Designating a value: JSON Pointer

Wherever the descriptor names a value inside the JSON payload of a topic — `key` of a `read`, of a `write`, of a
field — it does so with a **JSON Pointer** ([RFC 6901](https://www.rfc-editor.org/rfc/rfc6901)): `/RoomTemp`,
`/setpoints/comfort`, `/phases/0/current`. A pointer starts with `/`, each `/` goes one level down, a number
indexes an array, `~1` and `~0` stand for `/` and `~` inside a key. The empty string is the whole payload.

- A pointer that **leads nowhere** in the payload means the **value is unknown**: the bridge has not read it yet,
  or does not have it. It is not an error.
- **An index is allowed only in a list whose order the bridge guarantees** (the three phases of a meter, the
  slots of a memory). A list that may be reordered, grow in the middle or lose an entry — rooms, devices — is not
  pointed into: an index would then read another entry without any error. The bridge publishes such objects **by
  key** (`/office/setpoint`, not `/rooms/0/setpoint`). No field declares the guarantee: a pointer with an index is
  the bridge's statement that the order holds for as long as the descriptor does.

## Structure of the document

A UTF-8 JSON document with one root. Top-level sections:

| Section | Role | Status |
|---|---|---|
| `schema` | **version of the format** (integer). | required |
| `bridge` | identity of the bridge and what holds for all of it: name, version, how access levels are applied, write limit, write switches. | required |
| `languages` | languages of the labels (`["fr"]`, `["en", "fr"]`). | required |
| `devices` | the devices covered: identifier, label, model, where they are on the bus. A device need not have a regulation. | required |
| `regulations` | **the regulations**, the first-class object. | required |
| `parameters` | the parameters, named by the regulations. | required |
| `programs` | the time programs, as whole objects. | if the equipment has any |
| `faults`, `fault_catalogues` | where faults are read, and their catalogues. | if the equipment has any |
| `groups` | display groups (menus of the manual). | recommended |
| `status` | dated state of the human review of labels and values. | recommended |

Every text shown to a user is an object by language, `{"fr": "…"}`, even when the bridge has one language.
Identifiers (`id` of a device, a regulation, a program, a block of faults, a group; keys of `parameters`) are
**opaque**, unique in their section, and a client never splits them.

### The bridge (`bridge`)

| Field | Meaning | Required |
|---|---|---|
| `name` | name of the bridge. | yes |
| `version` | version of the bridge software. | yes |
| `content_version`, `commit`, `sidecar_sha256` | version and provenance of the definitions the bridge runs with, when they have a life of their own. A client must accept a `content_version` other than a copy it ships, and prefer the descriptor it receives. | optional |
| `access_levels` | `enforced` or `advisory`: how `write.mqtt_level` is applied (see "Writing"). | yes |
| `write_limit` | the write limit, when it holds for the whole bridge. | level 2 |
| `write_switches` | where the state of the moment is read: for each access level, a list of `{topic, key}` whose values are booleans; writes of that level are accepted now when **all** are true. | optional |

### The regulation (`regulations[]`)

A **regulation** is **one control loop of an equipment**: a heating circuit and its heating curve, a cascade of
boilers, a radiator valve, an air handling unit. It is the unit a view shows.

```json
{
  "id": "heating_circuit_1",
  "device": "room1",
  "kind": "heating_circuit",
  "label": {"en": "Heating circuit 1", "fr": "Circuit de chauffage 1"},
  "loop": {
    "setpoint": "fs1/RoomSetpointTemp",
    "setpoint_setting": "fs1/RoomNormalTemp",
    "measured": "fs1/RoomTemp",
    "actuator": null
  },
  "cadence_s": 60,
  "watch": ["fs1/SupplyHCSetTemp", "fs1/OutsideTemp"],
  "parameters": ["fs1/RoomTemp", "fs1/RoomSetpointTemp", "fs1/RoomNormalTemp", "fs1/GradientCurve"],
  "programs": ["fs1/heating1"],
  "faults": []
}
```

- `device`: **one device per regulation**. The parameters its `loop` and `watch` name may belong to other devices
  (each parameter has its own `device`): the mixer of a circuit may sit on another module than its setpoint. A room
  heated by several valves is several regulations, one per valve; that a write on one reaches the others is said by
  the scope of the write (see `write.scope`).
  **A device may have no regulation at all** and still carry parameters: the room those valves share is a device
  of `devices`, with its label and its own values (its temperature, its name), no loop of its own, and the valves
  name it as the target of their writes (`write.target`).
- `kind`: the **type of loop**, from a closed list: `heating_circuit`, `cascade`, `room`, `ventilation`, `dhw`,
  `other`. The label of a type is the client's; the regulation has its own `label`. The list grows with a new
  version of the format.
- `loop`: the parameters that draw and steer the loop. Each **may be `null`**.
  - `setpoint`: the **setpoint in force**, the one the loop follows now and the one to draw against the measured
    value.
  - `setpoint_setting`: the **setting one changes** to move the setpoint. It may be the same parameter as
    `setpoint`; it differs when a program or a mode chooses between several settings.
  - `measured`: the measured value. `actuator`: the control element (a valve opening, a burner load).
- `cadence_s`: the **reading period of the measured value** of the loop, in seconds (see `read.cadence_s`). It
  tells whether the loop can be judged: seeing a hunting loop takes a period not every path gives.
- `write_limit`: the **write limit** the bridge applies, `{max_per_hour, min_interval_s}`, on the regulation, or on
  `bridge` when it holds for the whole bridge. It is the limit **in force** (it may be an option of the bridge).
  `max_per_hour` counts every write of its scope together. `min_interval_s` is the least time between two writes of
  the same **write target** (a register, a room: see `write.target`).
- `watch`: the **other parameters to follow** to judge the regulation: the flow setpoint and the outside
  temperature of a circuit, the flow and return temperatures of a cascade.
- `parameters`: keys of the section `parameters`. `programs` and `faults`: identifiers of entries of the sections
  of those names.

Which parameters belong to a regulation, and which is its setpoint, is the bridge's to say. A bridge may hold that
in a table of its own when the definitions of the equipment do not carry it.

### The parameter (`parameters`)

| Field | Meaning | Required |
|---|---|---|
| `name` | the bridge's own name of the parameter. | yes |
| `vendor_code` | **code of the vendor's manual** (`P35`, `i35`) or the vendor's variable name; a field of its own, not part of the label. `null` when unknown. | level 3 |
| `address` | bus addressing of this parameter, proper to the protocol (`{table, register}` for Modbus), when the bridge knows one per parameter. | optional |
| `device` | the device the parameter belongs to. | yes |
| `regulation` | the regulation it belongs to; absent for a parameter of no regulation (a counter, a software version). | optional |
| `group` | display group: an `id` of `groups`. | level 2 |
| `label`, `description` | by language. | `label`: yes |
| `kind` | `live`, `setting`, `diagnostic`, `counter`, `state`, `program_slot`. | yes |
| `read` | where the value is read: `{topic, key, cadence_s, max_age_s}`. | yes |
| `write_state` | whether it can be written, in principle, on this installation. | on every `setting` |
| `write` | where and how it is written. | when `write_state` is `open` |
| `fields[]` | one object per value of the parameter. | yes |

#### Reading

`read.topic` is a retained state topic whose payload is JSON, and `read.key` a JSON Pointer into it.

- With **one** entry in `fields`, `read.key` points at the value.
- With **several**, each field has its own `key`, a pointer into the same payload; `read.key` points at the object
  that holds them.
- `null` means **no value**: a sensor that is not fitted, a replacement value of the bus. A client never sees the
  raw replacement value.
- A pointer that leads nowhere means the value is unknown (see "Designating a value").

`read.cadence_s` is the **reading period**: how often the bridge reads the value **at its source**. It is not a
period of publication. A bridge may publish a state again only when a value changed, so an unchanged value is not
repeated; `<base_topic>/bridge/state` tells whether reading goes on.

`read.max_age_s` is the **freshness**, for a bridge that reads through an intermediary that keeps values (a
daemon on the bus, a cloud). It has three states, and a client must tell the second from the third:

| `max_age_s` | Meaning |
|---|---|
| absent | the bridge reads the value **at its source**: nothing stands between. |
| a number | no value the bridge takes is older than that many seconds. A value in the state may then be as old as `cadence_s + max_age_s` when the loop is judged. |
| `null` | the bridge reads through an intermediary and **cannot bound the age**: a fresh message may repeat an old measure. |

**Bridges are invited to publish, in the state, the time each value was read**: without it a client cannot tell a
value that did not change from one that could not be read.

A **field** (`fields[]`) describes one value **as the state publishes it**:

| Field | Meaning |
|---|---|
| `name` | name of the field; `value` by convention when the parameter has one. |
| `key` | where the value of the field is, as a JSON Pointer into the payload of `read.topic`. Required with several fields. |
| `label`, `kind` | label of the field, and its kind when it differs from that of the parameter, for a parameter of several fields. |
| `vendor_code` | code of the manual for this field, when each field of a parameter has its own (`P30`, `P31`…). |
| `type` | data type of the bridge (`UIN`, `SIN`, `uint16`, `boolean`…); informative. |
| `unit` | unit (`°C`, `%`, `min`…). **The empty string says a number has no dimension** (a count, a ratio): it is not the same as no `unit`. |
| `min` / `max` | bounds. For a setting the bridge accepts to write, **those the bridge enforces**. They depend on the bridge that describes the device: two bridges may hold the same setting to different ranges. |
| `step` | step of a setting; resolution of a value that is only read. |
| `value_labels` | value list: `{"<value>": {"<lang>": "<label>"}}`. **The keys are the values as the state publishes them**, a code or a name; a JSON boolean is keyed `"true"` and `"false"`. A write takes the same values. |
| `factory_value`, `factory_source` | factory value and where it comes from; documentary, not read from the bus. |

Values are published **already scaled**: there is no divisor in the descriptor, and none to apply. A value that
its value list does not know is shown as it is.

#### Writing

`write_state` says whether a parameter can be written **in principle, on this installation**. It is required on
every parameter of kind `setting`, and on every program; on a parameter of another kind it may be left out, and
then no write is offered.

| `write_state` | Meaning | `write` |
|---|---|---|
| `open` | the bridge accepts the write. | required |
| `closed_here` | the write is proven for this equipment, but **this bridge refuses it**: on this installation (a definition is not loaded, an option is off) or on all of them (the bridge has no command for it). | kept when the bridge has a topic to give, as the binding the write would take; absent when it has none |
| `unproven` | the value could be written; no one proved that it is safe, so the bridge offers nothing. | absent |
| `read_only` | read-only by nature. | absent |
| `unknown` | the bridge cannot tell `unproven` from `read_only`. | absent |

Neither the presence of `write` nor `mqtt_level` tells whether a write is open: only `write_state` does. And
`open` is a matter of structure. Whether the bridge takes the write **right now** also depends on the switches of
the bridge for its level (`bridge.write_switches`), on the switches of the parameter itself when it has some
(`write.switches`), and on the write limit: a write is accepted now when all those booleans are true.

A parameter is written by publishing to `write.topic` a JSON object with the value at the pointer `write.key`
(`/RoomNormalTemp` gives `{"RoomNormalTemp": 20.5}`), and `"confirm": true` at the root of that object when
`confirm_required` is true. Every token of `write.key` is a key of an object: a write does not index an array.

| Field | Meaning |
|---|---|
| `topic` | command topic. |
| `key` | where the value goes in the object published, as a JSON Pointer. |
| `mqtt_level` | **who may write**: `user` or `installer`. |
| `risk` | **what the write touches**: `comfort` or `regulation`. |
| `confirm_required` | an explicit confirmation is required. |
| `result_topic` | topic the bridge answers on, not retained, when it answers. A bridge that does not answer leaves it out; the payload is that of the bridge's contract. |
| `switches` | the state of the moment proper to this parameter: a list of `{topic, key}` whose values are booleans, **all** true when the write is accepted now. They come on top of `bridge.write_switches`. |
| `target` | opaque identifier of **what the write changes** (a register, a room). Two parameters with the same target share `min_interval_s`. When what it changes is itself described, it is a device of `devices` and `target` is its `id`. Absent: the parameter is its own target. |
| `scope`, `siblings` | `scope: "siblings"`: the write also reaches the regulations listed in `siblings` (the other valves of a room). `scope: "regulation"`, or nothing: this parameter only. |
| `linked_bounds` | bounds held to other parameters: `{above, below}`, keys of `parameters`. |
| `proof` | how the write was proven (`change-observed`…). |
| `evidence` | free: names of the records that prove it. |

`mqtt_level` says **who** may write, `risk` **what the write changes**; a setting may be of installer level and of
comfort risk, or the reverse. Whether the level is a control is said once, by `bridge.access_levels`:

- `enforced`: the bridge applies it (a topic per level, a switch, a confirmation): a write at the wrong level is
  refused;
- `advisory`: the bridge has one way in and accepts the write whoever sends it. The level tells a client what to
  show to whom; it protects nothing.

**A write that reaches siblings.** In each regulation of `siblings`, the setting the write changes is **the
parameter of the same `name`**; a regulation that has none is not changed. The bound in force is **the strictest
among them**: the highest `min`, the lowest `max`, linked bounds included. A client shows that range, and the
bridge holds the write to it.

**Linked bounds.** `linked_bounds.below` names a parameter whose value the setting must stay **at or below**;
`linked_bounds.above` one it must stay **at or above**. The bound in force is the stricter of the fixed bound
(`min`, `max`) and the linked one: a setback temperature with `max` 21.5 and `below` a normal temperature that
reads 18 is held to 18.

#### Vendor code and address

- `vendor_code` is **what the heating engineer reads in the manual**: a parameter code (`P35`, `i35`) or, failing
  that, the vendor's variable name. It is for display and search, not a technical address. It sits on the
  parameter, or on each field when the fields of one parameter have a code each.
- `address` is the **bus addressing** of one parameter. A bare register number is not a `vendor_code`: without its
  table it is ambiguous, and it points to nothing in the manual. The address of the device itself is in
  `devices[].bus`.

### Programs (`programs`)

Whole objects, never raw slots, **published on a retained topic**: a program is not read by a request and its
answer.

```json
{
  "id": "fs1/heating1",
  "regulation": "heating_circuit_1",
  "label": {"en": "Heating program 1", "fr": "Programme de chauffe 1"},
  "format": "weekly_intervals",
  "shared_with": null,
  "stored_only": false,
  "constraints": {"step_minutes": 15, "max_intervals_per_day": 3},
  "read": {"topic": "<base>/fs1/program/heating1", "cadence_s": 3600, "max_age_s": 86400},
  "write_state": "open",
  "write": {"topic": "<base>/fs1/program/heating1/set", "mqtt_level": "user", "result_topic": "<base>/fs1/result"}
}
```

`format` names the **shape of the payload** read on `read.topic` and written on `write.topic`. A client that does
not know a `format` does not show the program.

| `format` | Payload |
|---|---|
| `weekly_intervals` | an object `days` whose keys `"1"` (Monday) to `"7"` (Sunday) each hold an ordered list of `"HH:MM-HH:MM"` ranges; an empty list is off all day. |
| `weekly_intervals_setpoints` | the same `days`, and an object `setpoints` with two numbers: `inside`, the setpoint during the ranges, and `outside`, the setpoint the rest of the time. |

A write may carry some days only; the others are left as they are. In a write of `weekly_intervals_setpoints`,
`setpoints` may be left out: only the ranges change.

`constraints`: `step_minutes`; `max_intervals_per_day`, the most ranges in a day; `max_transitions_per_day`, the
most changes of setpoint in a day — one where a range starts and one where it ends, none where a range starts as
another ends. A bridge gives the ones it holds a day to.

`read` has no `key`: the format says the shape. It may carry `cadence_s` and `max_age_s` as a parameter does.
`write_state` says whether the program can be written, with the values and the meaning it has on a setting
(see "Writing"): `write` is required when it is `open`, and stays for `closed_here`, as the binding the write
would take, when the bridge has a topic to give. The `write` of a program may carry `target`, `scope`,
`siblings` and `switches` as that of a setting does: a schedule written for a room reaches every valve of it. `shared_with` is the `id` of the program of another device this one reads its store from: it is
written there, and `read_only` here. `stored_only: true` marks a program the device stores but the installation
does not follow; it belongs to no regulation, whatever its write state.

### Faults (`faults`, `fault_catalogues`)

A block of `faults` says, for **one device**, where its faults are read and which catalogue names them.
`regulations[].faults` names the `id` of a block.

```json
{
  "faults": [
    {
      "id": "valve_1/faults",
      "device": "valve_1",
      "catalogue_ref": "TRV-X",
      "active": {"topic": "<base>/valve_1", "key": "/faults"}
    },
    {
      "id": "boiler1",
      "device": "boiler1",
      "catalogue": [{"code": "F11", "label": {"en": "<text of the manual>"}}],
      "history": {"topic": "<base>/bc1/faults"}
    }
  ],
  "fault_catalogues": {
    "TRV-X": [
      {"code": "E1", "label": {"en": "<text of the manual>"}, "severity": "fault", "action": {"en": "<action>"}}
    ]
  }
}
```

- A block has **`active`, `history`, or both**.
  - `active`: `{topic, key}`; the value there is an array, **empty when no fault is active**, of codes or of
    objects with a `code`.
  - `history`: `{topic}`; the payload has at least an array `history`, **most recent first**, whose entries have a
    `code`. Empty slots are left out.
- The **catalogue** is either in the block (`catalogue`) or shared: `catalogue_ref` names an entry of
  `fault_catalogues`, typically one per model of device, so that a hundred valves do not repeat it.
- A catalogue entry has a `code` and a `label`; **`severity`** (`fault`, `warning`, `info`) and **`action`** are
  optional. An equipment that tells a warning from a fault in each entry of its history, not per code, leaves
  `severity` out.

### Groups (`groups`)

`parameters[].group` names the `id` of a group: `{id, label, parent, source}`. A group is typically a menu of the
vendor's manual; `source` says where it comes from (a manual and its page), `parent` nests it in another group. A
client that finds no group for an identifier falls back to the identifier.

## Safety note (normative)

**The descriptor informs clients; the bridge enforces the guards.** The bounds, levels and steps of the descriptor
are there to build an interface and to motivate a proposal; **they are never the safety control**. Validation
(bounds, step, allow-list, read-back after a write, rate limit, confirmation) is done by the bridge, at the write,
whatever a client showed. A client that ignores the bounds of the descriptor cannot write out of bounds for all
that: the bridge refuses. Where `bridge.access_levels` is `advisory`, the access level is not one of those guards.

## Conformance levels

So that "a bridge is finished when its descriptor is complete" can be tested:

| Level | Requirements | What it allows |
|---|---|---|
| **1 — Readable** | The document validates the JSON Schema: `schema`, `bridge` (`name`, `version`, `access_levels`), `languages`, `devices`, `regulations` (with `loop` filled where the loop exists), `parameters` with `name`, `label`, `kind`, `read` (`topic`, `key`), `fields`; a `key` on each field of a parameter of several fields; `write_state` on every setting and every program; `write` with `topic`, `key` and `mqtt_level` on every `open` setting, with `topic` and `mqtt_level` on every `open` program. **Every reference leads somewhere and no identifier is used twice.** `unit` on every field of kind `live` that is a number; the empty string says it has no dimension. | Drawing the view, reading, writing under the guards of the bridge. |
| **2 — Complete** | Level 1 + bounds (`min`/`max`/`step`) on the settings **the bridge accepts to write** (`write_state: "open"`, value lists apart), `group` on every parameter **and `groups[]` with a `label` for every group named**, `programs` and `faults` filled where the equipment has them, `risk` on writes, `cadence_s` on every regulation that has a measured value, `write_limit` (regulation or bridge) as soon as something is writable. | A complete view; one knows whether the loop can be judged and how many writes are allowed. |
| **3 — Traced** | Level 2 + `vendor_code` on settings (on the parameter or on each of its fields), `factory_value` and its source where the manual gives it, provenance (`bridge.commit`, `bridge.sidecar_sha256`, the `source` of each group, `write.proof`), a dated `status`. `evidence` is not required. | The heating engineer finds every setting in the manual. |

The references of level 1: `device` and `regulation` of a parameter, of a program, of a block of faults;
everything a regulation names (`device`, `loop`, `watch`, `parameters`, `programs`, `faults`); `linked_bounds`
and `siblings` of a write, of a setting or of a program; `parent` of a group; `shared_with` of a program;
`catalogue_ref`. `write.target` is opaque and is not one of them, even when it is the `id` of a device. Whether
the order of a list is guaranteed cannot be read from a descriptor: a pointer that looks indexed is at most a
remark.

**The group of a parameter is a label, not a reference.** A parameter whose `group` has no entry in `groups` is
still readable: a level-1 client shows the identifier, and the missing entry fails level 2 only. The rule on
references that lead nowhere holds for everything else.

The JSON Schema checks what a schema can; references, unique identifiers and levels 2 and 3 are checked beside it
(`level_problems` in `tests/test_descriptor.py` does it for this bridge).

## How `weishaupt2mqtt` fills it

The bridge builds the descriptor from the metadata of its definitions release (the schema-1 document of
`bridge/metadata`, which is unchanged and has its own numbering), from its configuration and from what the running
bridge accepts to write. Today it describes **one regulation**, the heating circuit of room unit 1 (`fs1`): 51
parameters, 5 programs, 4 groups.

| Schema-1 metadata, or the bridge | Descriptor | Note |
|---|---|---|
| the version of the bridge | `bridge.version` | |
| `definitions.version` / `.commit` / `.sidecar_sha256` | `bridge.content_version` / `.commit` / `.sidecar_sha256` | |
| *(the bridge)* | `bridge.access_levels: "enforced"` | a topic per level, a switch for installer writes, a confirmation. |
| `writes.max_per_hour` of `bridge/info`, the 10 s per register of the write guard | `bridge.write_limit` | the limit in force (option `max_writes_per_hour`). |
| `writes.enabled`, `writes.installer_enabled` of `bridge/info` | `bridge.write_switches` | an installer write needs both. |
| `devices`, `messages[].address` | `devices[]`, `devices[].bus` | `address` of a message is the address of its device. |
| *(a table held by the bridge)* | `regulations[].loop`, `.watch` | the metadata knows circuits and menus, not which message is a setpoint. |
| messages of the circuit with a reading class, but program and fault slots | `parameters` | the live values and settings are those of the regulation; the diagnostics belong to none. |
| the name of the message, of its fields | `read.key` (`/RoomTemp`), `fields[].key` (`/PowerDemand/status`), `write.key` | the state is one object per circuit, keyed by message name. |
| `messages[].menu` + `menus[<device type>]` | `parameters[].group` + `groups[]` | group `id` is `<device type>/<menu>`: two types of device use the same menu names. |
| a manual's code at the end of a label, `(i35)` | `vendor_code` of the parameter, or of the field | taken out of the label. |
| `messages[].poll` (`passive`, `cyclic`, `on_demand`) | `read.cadence_s` | 15 s, 60 s, 3600 s by default; a whole number of reading passes. |
| the age the reading loop gives ebusd (`read -m`) | `read.max_age_s` | ebusd keeps what it read: 3600 s for what it heard, 60 s for live values, 3600 s for settings; 86400 s for programs. |
| `fields[].values` (raw → name) + `fields[].value_labels` (raw → labels) | `fields[].value_labels` (name → labels) | the state publishes the ebusd name of an entry. |
| `fields[].divisor`, `fields[].absent` | *(not carried)* | the state is scaled and gives `null`; `step` is 1 / divisor for a 16-bit number without a step. |
| `fields[].min/max/step`, else `write.min/max/step` | `fields[].min/max/step` | for a writable setting, those of its write spec. |
| write conditions and a write spec | `write_state: "open"` | |
| write conditions, no write spec, or a write ebusd cannot send | `write_state: "closed_here"` | ebusd loaded no write definition, the setting has no range, or ebusd has no run-time checksum and the configuration does not allow a stock one. |
| a setting without write conditions | `write_state: "unknown"` | the definitions give an unproven setting and a read-only one the same absence. |
| `messages[].write.risk`, `.proof` | `write.mqtt_level`, `.risk`, `.proof` | `regulation` is installer level, `comfort` user level. |
| `<circuit>/result` | `write.result_topic` | |
| the register of the write definition ebusd loaded | `write.target` | `<address>:<register>`; the 10 s are per register. |
| `messages[].write.above` / `.below` | `write.linked_bounds` | as full keys; only the links the bridge holds the write to. |
| `messages[].write.source`, `.runtime_checksum`, `.open` | *(not carried)* | internal to the bridge. |
| `groups[]` of family `program` | `programs[]` | `write_state`: `open` when the bridge accepts to write the 21 slots, `closed_here` when the definitions prove them and it does not, `read_only` for a program kept by another device; `stored_only` from the group. |
| `groups[]` of the fault families | *(not yet)* | the boilers are not described yet. |

It reaches **level 2**. Level 3 lacks `vendor_code` on its 30 settings (the definitions give the range of codes of
a menu, in `groups[].source`, not the code of each setting of `fs1`) and `factory_value`.

Of the five values of `write_state`, this bridge gives three to the settings of `fs1`: 16 `open`, 3 `closed_here`,
11 `unknown` (with every write definition loaded). It never says `unproven` or `read_only` of a setting: its
definitions do not tell them apart. The five programs of `fs1` are `open` or `closed_here`, each after the write
definitions ebusd loaded for its slots.

## Examples

Both documents below validate the schema, and every reference in them leads somewhere; the test suite checks it.

### A heating circuit, as `weishaupt2mqtt` builds it (trimmed)

Seven of the 51 parameters and one of the five programs; `watch` and `parameters` of the regulation are cut down to
them. It comes from the simulated bus of the test suite: the registers in `write.target` are made up, but those of
the two room temperatures.

```json
{
  "schema": 1,
  "bridge": {
    "name": "weishaupt2mqtt",
    "version": "0.1.5",
    "content_version": "1.3.1",
    "commit": "84fe069",
    "sidecar_sha256": "b09e8dc81abf74a06124b5d67c27108cc921a5b92fbb1fe2f8650e9bb77d3782",
    "access_levels": "enforced",
    "write_limit": {"max_per_hour": 30, "min_interval_s": 10},
    "write_switches": {
      "user": [{"topic": "weishaupt/bridge/info", "key": "/writes/enabled"}],
      "installer": [
        {"topic": "weishaupt/bridge/info", "key": "/writes/enabled"},
        {"topic": "weishaupt/bridge/info", "key": "/writes/installer_enabled"}
      ]
    }
  },
  "languages": ["en", "fr"],
  "status": {"menus": "accepted", "labels": "accepted", "values": "accepted", "date": "2026-11-18"},
  "devices": [
    {
      "id": "room1",
      "label": {"en": "Room unit 1", "fr": "Commande à distance 1"},
      "bus": {
        "protocol": "ebus",
        "circuits": [{"circuit": "fs1", "address": "35"}]
      }
    }
  ],
  "regulations": [
    {
      "id": "heating_circuit_1",
      "device": "room1",
      "kind": "heating_circuit",
      "label": {"en": "Heating circuit 1", "fr": "Circuit de chauffage 1"},
      "loop": {
        "setpoint": "fs1/RoomSetpointTemp",
        "setpoint_setting": "fs1/RoomNormalTemp",
        "measured": "fs1/RoomTemp",
        "actuator": null
      },
      "cadence_s": 60,
      "watch": [],
      "parameters": [
        "fs1/PowerDemand",
        "fs1/RoomTemp",
        "fs1/RoomSetpointTemp",
        "fs1/RoomNormalTemp",
        "fs1/RoomSetbackTemp",
        "fs1/GradientCurve",
        "fs1/HolidayTempLevel"
      ],
      "programs": ["fs1/heating1"],
      "faults": []
    }
  ],
  "groups": [
    {
      "id": "room/info",
      "label": {"en": "Heating circuit info", "fr": "Info circuit de chauffage"},
      "source": "room unit and module manual 83277504, menus of parameters P331 to P341 and P521 to P527, p. 36 and 39"
    },
    {
      "id": "room/settings",
      "label": {"en": "Settings", "fr": "Réglage"},
      "source": "room unit and module manual 83277504, menu of parameters P111 to P119, p. 32"
    }
  ],
  "parameters": {
    "fs1/PowerDemand": {
      "name": "PowerDemand",
      "vendor_code": null,
      "device": "room1",
      "regulation": "heating_circuit_1",
      "group": "room/info",
      "label": {"en": "Heat demand to the cascade manager", "fr": "Demande de chaleur au manager de cascade"},
      "description": {
        "en": "heat demand of the room unit to the cascade manager",
        "fr": "demande de chaleur de la commande à distance au manager de cascade"
      },
      "kind": "live",
      "read": {"topic": "weishaupt/fs1/state", "key": "/PowerDemand", "cadence_s": 15, "max_age_s": 3600},
      "fields": [
        {
          "name": "status",
          "key": "/PowerDemand/status",
          "label": {"en": "Request state", "fr": "État de la demande"},
          "kind": "diagnostic",
          "type": "UCH"
        },
        {
          "name": "heatdemandtemp",
          "key": "/PowerDemand/heatdemandtemp",
          "label": {"en": "Requested flow temperature (sent)", "fr": "Température de départ demandée (envoyée)"},
          "type": "D2C",
          "unit": "°C"
        }
      ]
    },
    "fs1/RoomTemp": {
      "name": "RoomTemp",
      "vendor_code": null,
      "device": "room1",
      "regulation": "heating_circuit_1",
      "group": "room/info",
      "label": {"en": "Room temperature", "fr": "Température ambiante"},
      "description": {"en": "room temperature", "fr": "température ambiante"},
      "kind": "live",
      "read": {"topic": "weishaupt/fs1/state", "key": "/RoomTemp", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "SIN", "unit": "°C", "step": 0.1}]
    },
    "fs1/RoomSetpointTemp": {
      "name": "RoomSetpointTemp",
      "vendor_code": null,
      "device": "room1",
      "regulation": "heating_circuit_1",
      "group": "room/info",
      "label": {"en": "Room setpoint in effect", "fr": "Consigne d'ambiance en vigueur"},
      "description": {"en": "room setpoint in effect", "fr": "consigne d'ambiance en vigueur"},
      "kind": "live",
      "read": {"topic": "weishaupt/fs1/state", "key": "/RoomSetpointTemp", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "SIN", "unit": "°C", "step": 0.1}]
    },
    "fs1/RoomNormalTemp": {
      "name": "RoomNormalTemp",
      "vendor_code": null,
      "device": "room1",
      "regulation": "heating_circuit_1",
      "group": "room/settings",
      "label": {"en": "Normal room temperature", "fr": "Température ambiante normale"},
      "description": {"en": "normal room temperature setpoint", "fr": "consigne de température ambiante normale"},
      "kind": "setting",
      "read": {"topic": "weishaupt/fs1/state", "key": "/RoomNormalTemp", "cadence_s": 3600, "max_age_s": 3600},
      "write_state": "open",
      "write": {
        "topic": "weishaupt/fs1/set",
        "key": "/RoomNormalTemp",
        "mqtt_level": "user",
        "risk": "comfort",
        "confirm_required": false,
        "result_topic": "weishaupt/fs1/result",
        "proof": "change-observed",
        "target": "35:0102",
        "linked_bounds": {"above": "fs1/RoomSetbackTemp"}
      },
      "fields": [{"name": "value", "type": "UIN", "unit": "°C", "min": 16, "max": 35, "step": 0.5}]
    },
    "fs1/RoomSetbackTemp": {
      "name": "RoomSetbackTemp",
      "vendor_code": null,
      "device": "room1",
      "regulation": "heating_circuit_1",
      "group": "room/settings",
      "label": {"en": "Setback room temperature", "fr": "Température ambiante réduite"},
      "description": {"en": "setback room temperature setpoint", "fr": "consigne de température ambiante réduite"},
      "kind": "setting",
      "read": {"topic": "weishaupt/fs1/state", "key": "/RoomSetbackTemp", "cadence_s": 3600, "max_age_s": 3600},
      "write_state": "open",
      "write": {
        "topic": "weishaupt/fs1/set",
        "key": "/RoomSetbackTemp",
        "mqtt_level": "user",
        "risk": "comfort",
        "confirm_required": false,
        "result_topic": "weishaupt/fs1/result",
        "proof": "change-observed",
        "target": "35:0202",
        "linked_bounds": {"below": "fs1/RoomNormalTemp"}
      },
      "fields": [{"name": "value", "type": "UIN", "unit": "°C", "min": 10, "max": 21.5, "step": 0.5}]
    },
    "fs1/GradientCurve": {
      "name": "GradientCurve",
      "vendor_code": null,
      "device": "room1",
      "regulation": "heating_circuit_1",
      "group": "room/settings",
      "label": {"en": "Heating curve gradient", "fr": "Pente de la courbe de chauffe"},
      "description": {"en": "steepness of the heating curve", "fr": "pente de la courbe de chauffe"},
      "kind": "setting",
      "read": {"topic": "weishaupt/fs1/state", "key": "/GradientCurve", "cadence_s": 3600, "max_age_s": 3600},
      "write_state": "open",
      "write": {
        "topic": "weishaupt/fs1/installer/set",
        "key": "/GradientCurve",
        "mqtt_level": "installer",
        "risk": "regulation",
        "confirm_required": true,
        "result_topic": "weishaupt/fs1/result",
        "proof": "change-observed",
        "target": "35:6320"
      },
      "fields": [{"name": "value", "type": "UIN", "min": 2.5, "max": 40, "step": 0.5}]
    },
    "fs1/HolidayTempLevel": {
      "name": "HolidayTempLevel",
      "vendor_code": null,
      "device": "room1",
      "regulation": "heating_circuit_1",
      "group": "room/settings",
      "label": {"en": "Holiday temperature level", "fr": "Niveau de température pendant les vacances"},
      "description": {"en": "temperature level during a holiday period", "fr": "niveau de température pendant les vacances"},
      "kind": "setting",
      "read": {"topic": "weishaupt/fs1/state", "key": "/HolidayTempLevel", "cadence_s": 3600, "max_age_s": 3600},
      "write_state": "open",
      "write": {
        "topic": "weishaupt/fs1/installer/set",
        "key": "/HolidayTempLevel",
        "mqtt_level": "installer",
        "risk": "regulation",
        "confirm_required": true,
        "result_topic": "weishaupt/fs1/result",
        "proof": "change-observed",
        "target": "35:6820"
      },
      "fields": [
        {
          "name": "value",
          "type": "UIN",
          "value_labels": {
            "Antifreeze": {"en": "Antifreeze", "fr": "Hors-gel"},
            "Setback": {"en": "Setback", "fr": "Réduit"}
          }
        }
      ]
    }
  },
  "programs": [
    {
      "id": "fs1/heating1",
      "regulation": "heating_circuit_1",
      "label": {"en": "Heating program 1", "fr": "Programme de chauffe 1"},
      "format": "weekly_intervals",
      "shared_with": null,
      "stored_only": false,
      "constraints": {"step_minutes": 15, "max_intervals_per_day": 3},
      "read": {"topic": "weishaupt/fs1/program/heating1", "cadence_s": 3600, "max_age_s": 86400},
      "write_state": "open",
      "write": {
        "topic": "weishaupt/fs1/program/heating1/set",
        "mqtt_level": "user",
        "result_topic": "weishaupt/fs1/result"
      }
    }
  ]
}
```

### What that bridge has no use for: a room of two radiator valves

**No bridge publishes this document**: the topics, the model and the codes are made up. It shows the parts of the
format the heating circuit does not use: a regulation per valve with a write that reaches its sibling; the room
they share, a device without a regulation that carries its own values and is the target of their writes; an
advisory access level; a switch per valve; a least time between writes per room; a nested value; an age that is
not bounded; a number without a dimension; a boolean; a setting closed here for want of a command; a program
with two setpoints, a limit in transitions and a write that reaches both valves; active faults without a history;
a catalogue shared by a model.

```json
{
  "schema": 1,
  "bridge": {
    "name": "example-valve-bridge",
    "version": "0.3.0",
    "access_levels": "advisory",
    "write_limit": {"min_interval_s": 300}
  },
  "languages": ["en"],
  "devices": [
    {"id": "office", "label": {"en": "Office"}},
    {"id": "valve_1", "label": {"en": "Office, window side"}, "model": "TRV-X"},
    {"id": "valve_2", "label": {"en": "Office, door side"}, "model": "TRV-X"}
  ],
  "regulations": [
    {
      "id": "valve_1",
      "device": "valve_1",
      "kind": "room",
      "label": {"en": "Office, window side"},
      "loop": {
        "setpoint": "valve_1/setpoint",
        "setpoint_setting": "valve_1/setpoint",
        "measured": "valve_1/temperature",
        "actuator": "valve_1/opening"
      },
      "cadence_s": 60,
      "watch": ["valve_1/window_open", "office/temperature"],
      "parameters": [
        "valve_1/setpoint",
        "valve_1/temperature",
        "valve_1/opening",
        "valve_1/window_open",
        "valve_1/child_lock"
      ],
      "programs": ["office/schedule"],
      "faults": ["valve_1/faults"]
    },
    {
      "id": "valve_2",
      "device": "valve_2",
      "kind": "room",
      "label": {"en": "Office, door side"},
      "loop": {
        "setpoint": "valve_2/setpoint",
        "setpoint_setting": "valve_2/setpoint",
        "measured": null,
        "actuator": null
      },
      "parameters": ["valve_2/setpoint"],
      "programs": ["office/schedule"],
      "faults": []
    }
  ],
  "parameters": {
    "office/temperature": {
      "name": "temperature",
      "device": "office",
      "label": {"en": "Room temperature"},
      "kind": "live",
      "read": {"topic": "<base>/bridge/rooms", "key": "/office/temperature", "cadence_s": 60, "max_age_s": null},
      "fields": [{"name": "value", "type": "float", "unit": "°C"}]
    },
    "office/open_windows": {
      "name": "open_windows",
      "device": "office",
      "label": {"en": "Open windows"},
      "kind": "live",
      "read": {"topic": "<base>/bridge/rooms", "key": "/office/open_windows", "cadence_s": 60, "max_age_s": null},
      "fields": [{"name": "value", "type": "uint8", "unit": ""}]
    },
    "valve_1/setpoint": {
      "name": "setpoint",
      "device": "valve_1",
      "regulation": "valve_1",
      "label": {"en": "Setpoint"},
      "kind": "setting",
      "read": {"topic": "<base>/valve_1", "key": "/setpoints/comfort", "cadence_s": 60, "max_age_s": null},
      "write_state": "open",
      "write": {
        "topic": "<base>/valve_1/set",
        "key": "/setpoint",
        "mqtt_level": "user",
        "risk": "comfort",
        "confirm_required": false,
        "target": "office",
        "scope": "siblings",
        "siblings": ["valve_2"],
        "switches": [{"topic": "<base>/valve_1", "key": "/writable/setpoint"}]
      },
      "fields": [{"name": "value", "type": "float", "unit": "°C", "min": 5, "max": 35, "step": 0.5}]
    },
    "valve_1/temperature": {
      "name": "temperature",
      "device": "valve_1",
      "regulation": "valve_1",
      "label": {"en": "Temperature at the valve"},
      "kind": "live",
      "read": {"topic": "<base>/valve_1", "key": "/temperature", "cadence_s": 60, "max_age_s": null},
      "fields": [{"name": "value", "type": "float", "unit": "°C"}]
    },
    "valve_1/opening": {
      "name": "opening",
      "device": "valve_1",
      "regulation": "valve_1",
      "label": {"en": "Valve opening"},
      "kind": "live",
      "read": {"topic": "<base>/valve_1", "key": "/opening", "cadence_s": 60, "max_age_s": null},
      "fields": [{"name": "value", "type": "uint8", "unit": "%"}]
    },
    "valve_1/window_open": {
      "name": "window_open",
      "device": "valve_1",
      "regulation": "valve_1",
      "label": {"en": "Open window detected"},
      "kind": "state",
      "read": {"topic": "<base>/valve_1", "key": "/window_open", "cadence_s": 60, "max_age_s": null},
      "fields": [
        {
          "name": "value",
          "type": "boolean",
          "value_labels": {"true": {"en": "open"}, "false": {"en": "closed"}}
        }
      ]
    },
    "valve_1/child_lock": {
      "name": "child_lock",
      "device": "valve_1",
      "regulation": "valve_1",
      "label": {"en": "Child lock"},
      "kind": "setting",
      "read": {"topic": "<base>/valve_1", "key": "/child_lock", "cadence_s": 60, "max_age_s": null},
      "write_state": "closed_here",
      "fields": [
        {
          "name": "value",
          "type": "boolean",
          "value_labels": {"true": {"en": "locked"}, "false": {"en": "unlocked"}}
        }
      ]
    },
    "valve_2/setpoint": {
      "name": "setpoint",
      "device": "valve_2",
      "regulation": "valve_2",
      "label": {"en": "Setpoint"},
      "kind": "setting",
      "read": {"topic": "<base>/valve_2", "key": "/setpoints/comfort", "cadence_s": 60, "max_age_s": null},
      "write_state": "open",
      "write": {
        "topic": "<base>/valve_2/set",
        "key": "/setpoint",
        "mqtt_level": "user",
        "risk": "comfort",
        "confirm_required": false,
        "target": "office",
        "scope": "siblings",
        "siblings": ["valve_1"],
        "switches": [{"topic": "<base>/valve_2", "key": "/writable/setpoint"}]
      },
      "fields": [{"name": "value", "type": "float", "unit": "°C", "min": 5, "max": 30, "step": 0.5}]
    }
  },
  "programs": [
    {
      "id": "office/schedule",
      "label": {"en": "Weekly schedule of the office"},
      "format": "weekly_intervals_setpoints",
      "shared_with": null,
      "constraints": {"step_minutes": 1, "max_transitions_per_day": 6},
      "read": {"topic": "<base>/bridge/schedules/office"},
      "write_state": "open",
      "write": {
        "topic": "<base>/bridge/schedules/office/set",
        "mqtt_level": "user",
        "target": "office",
        "scope": "siblings",
        "siblings": ["valve_1", "valve_2"]
      }
    }
  ],
  "faults": [
    {
      "id": "valve_1/faults",
      "device": "valve_1",
      "catalogue_ref": "TRV-X",
      "active": {"topic": "<base>/valve_1", "key": "/faults"}
    }
  ],
  "fault_catalogues": {
    "TRV-X": [
      {"code": "E1", "label": {"en": "temperature sensor fault"}},
      {
        "code": "E9",
        "label": {"en": "battery low"},
        "severity": "warning",
        "action": {"en": "replace the batteries"}
      }
    ]
  }
}
```

A setpoint written on either valve reaches the other: it is held to 5 to 30 °C, the strictest of their two
ranges, and to one write per five minutes for the room.

The program payload of that example, in the format `weekly_intervals_setpoints`:

```json
{
  "setpoints": {"inside": 21.0, "outside": 17.0},
  "days": {
    "1": ["08:30-17:30"],
    "2": ["08:30-12:00", "13:30-17:30"],
    "3": [],
    "4": ["08:30-17:30"],
    "5": ["08:30-17:30"],
    "6": [],
    "7": []
  }
}
```

## Bridges that do not publish this format

Not every bridge will publish a descriptor: Zigbee2MQTT keeps its own format. A consumer that reads both keeps a
model of its own and a small adapter per source format; nothing is asked of the other bridge. Field names here are
close to Zigbee2MQTT's `exposes` where that was possible:

| `exposes` (Zigbee2MQTT) | descriptor |
|---|---|
| `property` | `name`; `read.key` and `write.key` are `/<property>` |
| `label`, `description` | `label`, `description` (in one language) |
| `unit` | `unit` |
| `value_min` / `value_max` / `value_step` | `min` / `max` / `step` |
| `values` (enum) | `value_labels` |
| `access` (the write flag) | `write_state` |

`exposes` says whether a setting can be changed, not who may change it: `mqtt_level` is the adapter's to decide,
and it is `advisory`.

## What changed in version 1 before any release

The format was drafted before a bridge built it, then revised twice: once when `weishaupt2mqtt` built it for a
heating circuit, once after it was held against a bridge of radiator valves read through a cloud.

- **`read.key`, `write.key` and `fields[].key` are JSON Pointers.** A field of a parameter of several fields has
  its own.
- **`write_state`** says whether a setting can be written; `mqtt_level` lost its value `readonly`, and the
  presence of `write` no longer means anything.
- **`loop.setpoint` is the setpoint in force**; `loop.setpoint_setting` is the setting one changes.
- **`cadence_s` is a reading period**, not a period of publication; `read.max_age_s` adds the freshness, and
  `null` there says the age is not bounded.
- **The descriptor says the structure**; `bridge.write_switches`, and `write.switches` for one parameter, point at
  the state of the moment.
- **An index in a pointer** is allowed only in a list whose order the bridge guarantees.
- **A device may have no regulation** and carry parameters; a write may name it as its target.
- **`closed_here`** also covers a write the bridge refuses everywhere, and then has no `write`.
- **A write that reaches siblings** changes their parameter of the same `name`, within the strictest of their
  bounds; a program write may have a target and a scope.
- **`unit: ""`** says a number has no dimension.
- **`bridge.version`** is required, `content_version` optional; **`bridge.access_levels`** says whether the level
  is enforced.
- **Writes**: `write.result_topic`, `write.target` (the least time between writes is per target), `write.scope`
  and `write.siblings`; the meaning of `linked_bounds` is written.
- **Programs**: `write_state` in place of the boolean `writable`; the format `weekly_intervals_setpoints`, the
  constraint `max_transitions_per_day`, `stored_only`; `cadence_s` and `max_age_s` on `read`; always a retained
  topic; a write may be partial.
- **Faults**: `history` optional, `active`, `catalogue_ref` and `fault_catalogues`, `severity` and `action`
  optional.
- **Fields**: `divisor` and `absent` left (the state is scaled and gives `null`); `label`, `kind` and
  `vendor_code` on a field.
- **`devices[].label`** and **`groups[].parent`** were added; the address of a device moved to `devices[].bus`.
- **Levels**: a reference that leads nowhere and an identifier used twice fail level 1; bounds are asked of the
  settings the bridge writes only; `evidence` is not asked.

## Open points

Found on the first bridge, and not solved by version 1:

- **No actuator on the heating circuit.** The format can name one on another device, but this bridge does not read
  the pump and mixer outputs of the heating modules (their reading class is open in the definitions), and nothing
  says which module serves the circuit of a room unit. `loop.actuator` is `null`.
- **Several settings behind one setpoint.** The setpoint in force of the circuit is the normal, the setback or the
  frost-protection temperature, after the program. `loop.setpoint_setting` names one of them, the normal one.
- **The loop is held by hand.** Which message is the setpoint or the measured value, and which settings of a
  circuit belong to its loop, is a table in the bridge: the room unit also carries hot-water settings, summer-time
  dates and a fault log, and the bridge takes every live value and setting of the circuit. It belongs in the
  definitions of the equipment. That `fs1` is "heating circuit 1" is an assumption about the installation.
- **No time of reading in the state.** The state of this bridge carries the time of the last change of a circuit
  (`_updated`), not the time each value was read, and a read that fails leaves the former value in place.
- **Eleven settings of unknown write state**, until the definitions tell a read-only setting from an unproven one.
- **The payload of a result** is each bridge's; the format names the topic only.
- **A program the installation does not follow can be open.** The bridge accepts to write a `stored_only`
  program as soon as ebusd loaded the write definitions of its slots; `stored_only` is what tells a client the
  write changes nothing in the heating.
- **Faults.** This bridge builds no block yet; its boilers have a history and counters, not active faults.
