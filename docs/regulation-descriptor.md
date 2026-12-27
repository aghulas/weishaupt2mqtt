# Regulation descriptor — format, version 1

> **Status.** Version 1 of the format, formal schema in
> [`regulation-descriptor.schema.json`](regulation-descriptor.schema.json) (JSON Schema draft 2020-12).
> `weishaupt2mqtt` builds it for every device that answers on the bus: room units, heating modules, system
> manager, boilers. Its read and write bindings are proven against the bridge without a bus
> (`tests/test_descriptor.py`); nothing is proven on a live installation yet, and no client reads the document yet.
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
    "actuators": [{"role": "pump", "parameter": "em1/HcMode", "field": "pump"}]
  },
  "cadence_s": 60,
  "watch": ["fs1/SupplyHCSetTemp", "fs1/HeatDemandTemp", "fs1/OutsideTemp"],
  "parameters": ["fs1/RoomTemp", "fs1/RoomSetpointTemp", "fs1/RoomNormalTemp", "fs1/GradientCurve"],
  "programs": ["fs1/heating1"],
  "faults": []
}
```

(The actuator above is shown as `weishaupt2mqtt` fills it only once its `room_unit_modules` names the module of
room unit 1; with no mapping, `actuators` is `[]`.)

- `device`: **one device per regulation**. The parameters its `loop` and `watch` name may belong to other devices
  (each parameter has its own `device`): the mixer of a circuit may sit on another module than its setpoint. A room
  heated by several valves is several regulations, one per valve; that a write on one reaches the others is said by
  the scope of the write (see `write.scope`).
  **A device may have no regulation at all** and still carry parameters: the room those valves share is a device
  of `devices`, with its label and its own values (its temperature, its name), no loop of its own, and the valves
  name it as the target of their writes (`write.target`).
- `kind`: the **type of loop**, from a closed list: `heating_circuit`, `cascade`, `heat_generator`, `room`,
  `ventilation`, `dhw`, `other`. `heat_generator` is a boiler or a heat pump. The label of a type is the client's;
  the regulation has its own `label`. The list grows with a new version of the format.
- `loop`: the values that draw and steer the loop. A **point** is one value: a key of `parameters` for a parameter
  of one field, or `{"parameter": "<key>", "field": "<name>"}` for one field of a parameter of several (the mixer
  of a circuit, the burner load, are fields of a message of several values). `setpoint`, `measured` and each
  actuator are points, and `setpoint`/`measured` **may be `null`**.
  - `setpoint`: the **setpoint in force**, the one the loop follows now and the one to draw against the measured
    value.
  - `setpoint_setting`: the **setting one changes** to move the setpoint, **a key of `parameters`, never a field**
    (a field of a parameter of another kind is read-only, see "Writing"). It may be the same parameter as
    `setpoint`; it differs when a program or a mode chooses between several settings. `null` when the setpoint is
    computed and no setting moves it (a flow setpoint sent by another device).
  - `measured`: the measured value.
  - `actuators`: the **control elements** of the loop, a list, each `{role, <point>}`. `role` is from a closed
    list: `open` and `close` (the two outputs of a mixer), `pump`, `modulation` (a continuous control value: a
    burner load, a valve opening, a fan speed). One element is a list of one; `[]` says the bridge reads none.
- `cadence_s`: the **reading period of the measured value** of the loop, in seconds (see `read.cadence_s`). It
  tells whether the loop can be judged: seeing a hunting loop takes a period not every path gives.
- `write_limit`: the **write limit** the bridge applies, `{max_per_hour, min_interval_s}`, on the regulation, or on
  `bridge` when it holds for the whole bridge. It is the limit **in force** (it may be an option of the bridge).
  `max_per_hour` counts every write of its scope together. `min_interval_s` is the least time between two writes of
  the same **write target** (a register, a room: see `write.target`).
- `watch`: the **other values to follow** to judge the regulation, each a point (a parameter or a field): the flow
  setpoint and the outside temperature of a circuit, the status of each boiler of a cascade.
- `parameters`: keys of the section `parameters`. `programs` and `faults`: identifiers of entries of the sections
  of those names.

Which values belong to a regulation, and which is its setpoint or its actuator, is the bridge's to say. A bridge
may hold that in a table of its own when the definitions of the equipment do not carry it.

### The parameter (`parameters`)

| Field | Meaning | Required |
|---|---|---|
| `name` | the bridge's own name of the parameter. | yes |
| `vendor_codes` | **codes of the vendor's manuals** (`P35`, `i35`) or the vendor's variable name, a list, one entry `{code, source}` per manual that names the value; a field of its own, not part of the label. Absent or `[]` when none is known. | level 3 |
| `address` | bus addressing of this parameter, proper to the protocol (`{table, register}` for Modbus), when the bridge knows one per parameter. | optional |
| `device` | the device the parameter belongs to. | yes |
| `regulation` | the regulation it belongs to; absent for a parameter of no regulation (a counter, a software version). | optional |
| `same_as` | a **point** (a parameter, or a field) that is the **same value** of the equipment under another name — one register reached through two devices or circuits. The link holds both ways. | optional |
| `shared_with` | a **point** where this value is **kept and changed**: the device reads it from there, and the parameter is then `read_only`. | optional |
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
| `label`, `kind` | label of the field, and its kind when it differs from that of the parameter, for a parameter of several fields. A field of kind `setting` in a parameter of another kind is **only read** here; no write is offered on it (a module reports its own flow limits this way). |
| `vendor_codes` | codes of the manuals for this field, a list `{code, source}`, when each field of a parameter has its own (`P30`, `P31`…). |
| `type` | data type of the bridge (`UIN`, `SIN`, `uint16`, `boolean`…); informative. |
| `unit` | unit, **three cases**: a unit (`°C`, `%`, `min`…); **the empty string**, a number with **no dimension** (a count, a ratio); **`null`**, a number whose unit the bridge **does not know**. No `unit` key at all says nothing. |
| `same_as`, `shared_with` | as on a parameter, when it is one field of a message that is the same value, or kept, elsewhere. |
| `min` / `max` | bounds. For a setting the bridge accepts to write, **those the bridge enforces**. They depend on the bridge that describes the device: two bridges may hold the same setting to different ranges. |
| `step` | step of a setting; resolution of a value that is only read. |
| `off` | the reading that means the function is **off**, outside `min` / `max` (from the definitions 3.9.0: `FrostProtectionLimitTemp` of the room units, `1.0`). The state publishes the number; a client shows "off" for it. It is not a setting: the bridge refuses to write it (out of range). |
| `value_labels` | value list: `{"<value>": {"<lang>": "<label>"}}`. **The keys are the values as the state publishes them**, a code or a name; a JSON boolean is keyed `"true"` and `"false"`. A write takes the same values, or only those of `write.values` when it is there. |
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
| `read_only` | read-only by nature, or a value this device reads from the store of another one (`shared_with`), where it is changed. | absent |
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
| `level` | the access level the daemon on the bus asks of a client before it lists or sends this write (ebusd's `install`, definitions 4.0.0 and later). Information: the bridge's own `mqtt_level` is what a client deals with. |
| `values` | the values that may be written, a list, when they are **fewer** than the keys of the field's `value_labels`. The others are only read: a client shows them and does not offer them. Absent: a write takes every value of `value_labels`. |
| `format` | the form of the value when it is neither a number nor a value list. `time_of_day`: the text `"HH:MM"`, from `"00:00"` to `"23:45"` in steps of 15 minutes, as the state publishes it. The field then has no `min`, `max` or `step`, which are numbers. The state may give a time that cannot be written (`"24:00"`). |
| `note` | what a person should know before this write, a text per language. A client shows it before it sends the write, whether `confirm_required` or not. Absent: nothing is said beyond the `description` of the parameter, which can itself warn of what a write does. |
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
reads 18 is held to 18. The parameter it names may be one the bridge only reads (`write_state` other than `open`).

#### Vendor codes and address

- `vendor_codes` is **what the heating engineer reads in the manual**: a list, one entry `{code, source}` per
  manual that names the value, the code a parameter code (`P35`, `i35`) or the vendor's variable name, the
  `source` the manual and page or the display it was read on. A value named in two manuals carries both codes,
  the device's own manual first. It is for display and search, not a technical address. It sits on the parameter,
  or on each field when the fields of one parameter have codes each. `source` is not required at level 3: a code
  taken from a label carries none.
- `address` is the **bus addressing** of one parameter. A bare register number is not a vendor code: without its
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
    },
    {
      "id": "burner/faults",
      "device": "burner",
      "catalogue": [
        {"code": "F15", "value": 15, "label": {"en": "<text of the manual>"}},
        {"code": "A3", "value": 131, "label": {"en": "<text of the manual>"}}
      ],
      "active": {"topic": "<base>/burner", "key": "/fault", "no_fault_value": 0}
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
    objects with a `code`. An equipment that gives the pending fault as **one value**, not a list, adds
    `no_fault_value`: the value is then a single one, equal to `no_fault_value` when no fault is active.
    Otherwise it names an entry of the catalogue, **by its JSON type: a string is the `code` of an entry, a
    number is the `value` of an entry.** A number is never held against a `code`: `15` is not `"15"`, and it is
    `W15` or `F15` only if an entry says so.
  - `history`: `{topic}`; the payload has at least an array `history`, **most recent first**, whose entries have a
    `code`. Empty slots are left out.
- The **catalogue** is either in the block (`catalogue`) or shared: `catalogue_ref` names an entry of
  `fault_catalogues`, typically one per model of device, so that a hundred valves do not repeat it.
- A catalogue entry has a `code` and a `label`; **`severity`** (`fault`, `warning`, `info`) and **`action`** are
  optional. An equipment that tells a warning from a fault in each entry of its history, not per code, leaves
  `severity` out.
- A catalogue entry may also have a **`value`**: the number the equipment gives for that fault, as the state
  publishes it. `code` stays what the manuals and the display show; `value` is what is read at `active` while the
  fault is pending, and the two need not look alike (`A3` and `131`). It is a number, and it is optional — but
  for a catalogue that a block with a **numeric `no_fault_value`** reads: there every entry has one, and no two
  entries the same ([level 1](#conformance-levels)), so that a client has nothing to guess.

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
| **1 — Readable** | The document validates the JSON Schema: `schema`, `bridge` (`name`, `version`, `access_levels`), `languages`, `devices`, `regulations` (with `loop` filled where the loop exists), `parameters` with `name`, `label`, `kind`, `read` (`topic`, `key`), `fields`; a `key` on each field of a parameter of several fields; `write_state` on every setting and every program; `write` with `topic`, `key` and `mqtt_level` on every `open` setting, with `topic` and `mqtt_level` on every `open` program. **Every reference leads somewhere and no identifier is used twice** (a reference includes a field point: its parameter, and a field the parameter shows). A `unit` **key** on every field of kind `live` that is a number — a unit, the empty string (no dimension), or `null` (unknown). Where a block of faults gives the pending fault as a number (`active.no_fault_value` is a number), a **`value` on every entry of its catalogue, each number once**. | Drawing the view, reading, writing under the guards of the bridge. |
| **2 — Complete** | Level 1 + bounds (`min`/`max`/`step`) on the settings **the bridge accepts to write** (`write_state: "open"`, value lists and `write.format` apart), a **known `unit`** on every live number (not `null`), `group` on every parameter **and `groups[]` with a `label` for every group named**, `programs` and `faults` filled where the equipment has them, `risk` on writes, `cadence_s` on every regulation that has a measured value, `write_limit` (regulation or bridge) as soon as something is writable. | A complete view; one knows whether the loop can be judged and how many writes are allowed. |
| **3 — Traced** | Level 2 + `vendor_codes` (at least one code) on settings (on the parameter or on each of its fields), `factory_value` and its source where the manual gives it, provenance (`bridge.commit`, `bridge.sidecar_sha256`, the `source` of each group, `write.proof`), a dated `status`. `evidence`, and a `source` on each vendor code, are not required. | The heating engineer finds every setting in the manual. |

The references of level 1: `device` and `regulation` of a parameter, of a program, of a block of faults;
`same_as` and `shared_with` of a parameter or of a field; everything a regulation names (`device`, `loop` —
`setpoint`, `setpoint_setting`, `measured`, each `actuators[]` —, `watch`, `parameters`, `programs`, `faults`);
`linked_bounds` and `siblings` of a write, of a setting or of a program; `parent` of a group; `shared_with` of a
program; `catalogue_ref`. **A point references both its parameter and, for a field point, a field that parameter
shows.** `write.target` is opaque and is not one of them, even when it is the `id` of a device. Whether the order
of a list is guaranteed cannot be read from a descriptor: a pointer that looks indexed is at most a remark.

**The group of a parameter is a label, not a reference.** A parameter whose `group` has no entry in `groups` is
still readable: a level-1 client shows the identifier, and the missing entry fails level 2 only. The rule on
references that lead nowhere holds for everything else.

**A pending fault given as a number is a reference into its catalogue**, and is held to the same rule. For a
block whose `active.no_fault_value` is a number, the catalogue it reads — its own `catalogue`, or the one
`catalogue_ref` names — fails level 1:

- when an entry has **no `value`**: a fault the link can never name, a reference that leads nowhere;
- when **two entries have the same `value`**: an identifier used twice — the client could only guess which of
  the two is pending, and the check names both codes;
- when the `value` of an entry **is the `no_fault_value`** of the block: that fault could not be told from none.

A shared catalogue is held to it as soon as one such block reads it, and is reported once, not per block. A
catalogue no such block reads is asked nothing: it may carry `value` on some entries, on none, or the same on
two, since nothing reads it by number (a history gives codes). With a `no_fault_value` that is not a number (a
string, `null`), the descriptor does not say the value is a number and nothing is asked either: a bridge whose
pending fault is a number says so by a numeric `no_fault_value`.

The JSON Schema checks what a schema can; references, unique identifiers and levels 2 and 3 are checked beside it
(`level_problems` in `tests/test_descriptor.py` does it for this bridge).

## How `weishaupt2mqtt` fills it

The bridge builds the descriptor from the metadata of its definitions release (the schema-1 document of
`bridge/metadata`, which is unchanged and has its own numbering), from its configuration and from what the running
bridge accepts to write. It describes **every device whose circuit answers on the bus**, with every value the
reading loop publishes in a `<circuit>/state` topic. With the two boilers, the system manager, two heating modules
and three room units of the definitions: 9 devices, 10 regulations, 311 parameters (519 values), 17 programs, 27
groups.

**The regulations.** A table of the bridge, per type of device, says which loops a device has and which value is
which point. A point is a parameter, or a field of a message of several values (`<Message>#<field>` below).

| Device (circuit) | Regulation, `kind` | `setpoint` | `setpoint_setting` | `measured` | `actuators` (role → point) | `watch` |
|---|---|---|---|---|---|---|
| room unit *n* (`fs<n>`) | `heating_circuit_<n>`, `heating_circuit` | `RoomSetpointTemp` | `RoomNormalTemp` | `RoomTemp` | from its module when mapped: pump/open/close → `em<m>/HcMode#…` | `SupplyHCSetTemp`, `HeatDemandTemp`, `OutsideTemp` |
| heating module *n* (`em<n>`) | `module_circuit_<n>`, `heating_circuit` | `SupplyHCSetTemp` | — | `SupplyHCTemp` | pump/open/close → `HcMode#pump`/`valveopening`/`valveclosing` | `HcMode` |
| system manager (`em1`, its own circuit) | `manager_circuit`, `heating_circuit` | `em1/HcMode#supplyhcsettemp` | — | `em1/HcMode#supplyhctemp` | pump/open/close → `em1/HcMode#…` | `em1/HcMode` |
| system manager (`ka`) | `cascade`, `cascade` | `HeatDemandTemp` | — | `DeCoupleTemp` | modulation → `ModulationStatus` | `Boiler<n>Status`, `Boiler<n>Power`, `ErrorStatus`, `OutsideTemp`, `SupplyTemp` and `ReturnTemp` of each boiler of the cascade that answers (`bc1` to `bc5`, `ob_2` to `ob_5`), `Status` (definitions 3.0.0 and later) |
| system manager (`ka`) | `dhw`, `dhw` | `DHWSetValue` | `DHWSetpoint` | `DHWTemp` | pump → `Boiler<n>Status#dhwpump` (per boiler) | `Boiler<n>Status` |
| boiler *n* (`bc<n>`) | `boiler_<n>`, `heat_generator` | `PowerDemand#heatdemandtemp` | — | `SupplyTemp` | modulation → `Operation#load` | `ReturnTemp`, `PowerDemand`, `Operation` |

- **What the bridge reads of a heating circuit.** The pump and the two mixer outputs (opening, closing), the flow
  temperature and the flow setpoint of a circuit are fields of `HcMode`, the exchange between a room unit and its
  module that ebusd hears: `/HcMode/pump`, `/HcMode/valveopening`, `/HcMode/valveclosing`, `/HcMode/supplyhctemp`,
  `/HcMode/supplyhcsettemp`, on `<base>/em<n>/state`. Heating modules 2 and 3 also answer a read of the flow
  temperature and of the flow setpoint (`SupplyHCTemp`, `SupplyHCSetTemp`); the manager's own circuit does not.
  The pump and the two mixer outputs are the loop's `actuators` (roles `pump`, `open`, `close`); on a room unit's
  circuit they are filled only when `room_unit_modules` names its module. The registers `MixerPump` and `H1Status`
  of a module, whose reading class is open in the definitions, are read each minute from 0.6.1 (not read before):
  parameters of the module, not actuators of the loop. **Not read:** a mixer position (the device gives two on/off
  outputs, no opening).
- **What it reads of the cascade and of the boilers.** `ka/Boiler<n>Status`, heard from each boiler: operating
  phase, flame, pump, fault, circulation pump, hot water pump (`on` / `off`), burner load, boiler flow temperature
  and setpoint, each a field with its pointer (`/Boiler1Status/load`, `/Boiler1Status/dhwpump`).
  `ka/Boiler<n>Power`: current, minimum and maximum load. From each boiler itself: flow, return, flue gas and hot
  water temperatures, burner load, ionisation and pump speed (`Operation`), the fan, the counters, the parameters
  of the heating engineer (`InstallerParameters1` to `5`, a code of the manual on each field).
  Nothing of a boiler is written. Its fault memory is a block of `faults` (`history` on
  `<circuit>/faults`), with a catalogue shared by the gas boilers.
- **The oil boiler WTC-OB** (`ob`, device type `oil_boiler`, definitions 2.4.0 and later) is a regulation
  `oil_boiler` of kind `heat_generator`: measured value `ob/SupplyTemp`, `ob/ReturnTemp` watched, no setpoint and
  no actuator (none is read from it yet: à valider). From the definitions 3.0.0 its status broadcast `ob/Status`
  (operating phase of the oil automat, flame, solenoid valves, cutoff, heating release, diverter valve, load, flow
  setpoint) is a parameter of the regulation and is watched; its `supplysettemp` and `load` are not made the
  setpoint and the actuator until they are compared with the boiler's display. Nothing of it is written. Its fault memory is a block of
  `faults` with a `catalogue` of its own, empty while the definitions carry no list of its codes: the codes of
  the WTC-GB do not name its faults.
- **The gas boilers of the WTC-A series** (`ga12` or `ga315`, device type `gas_boiler_a`, definitions 3.1 and
  later; one device, of which ebusd loads one file at 08) are a regulation `gas_boiler_a` of kind
  `heat_generator`, on the circuit that is there: measured value `/Status/supplytemp`, `Status` watched, no
  setpoint and no actuator until its `supplysettemp` and `load` are compared with a boiler's display. Nothing of
  it is written. No fault memory is read from these automats. `broadcast/KaStatus`, empty there, is no parameter.
- **An automat of these two series at the place 2 to 5 of a cascade** (`ob_2`, `ga12_3`, definitions 4.7.0) is the
  regulation `boiler_<n>` of its number, as a WTC-GB at that place. It has no status of its own: `ka/Boiler<n>Status`,
  which the manager holds for the boilers 1 to 4, is watched; the measured value is `SupplyTemp` of a WTC-OB, the field
  `supplytemp` of that status for a WTC-A. No setpoint and no actuator, as above. Nothing of it is written.
- **A device of a type the bridge does not know** is described with its parameters and no regulation.
- **Hot water is a loop of the manager**: the setpoint in force (`DHWSetValue`), the setpoint one changes
  (`DHWSetpoint`, installer level from the definitions 4.0.0 on), the sensor (`DHWTemp`), and the two programs the manager keeps on its own circuit
  (`em1/dhw`, `em1/circulation`). Its pump is a field of the status of each boiler.
- **Which values belong to a regulation.** The live values, states and settings of the circuit, for a device of
  one loop. The manager has three: the menus of its type of device tell them apart (`dhw`; `process`, `boilers`,
  `cascade`, `separator`, `buffer`; `circuit`, `settings`, `flow`). Counters and diagnostics belong to their
  device and to no regulation, and so do the summer-time dates of the manager. The values ebusd hears broadcast
  (`broadcast/KaStatus`) are those of a device of their own, `system`, which has no regulation. From the
  definitions 3.0.0 ebusd decodes that broadcast as `ka/Status` under a system manager (a parameter of the
  cascade, four fields named for the manager: `boilerdemand`, `dhwload`, `decoupletemp`, `heatdemandtemp`) and as
  `ob/Status` on an oil boiler, and leaves `broadcast/KaStatus` empty there: it is then not described, and the
  device `system`, with nothing left, is not listed. A boiler without a manager keeps it. From the definitions
  3.1 a WTC-A automat (`ga12`, `ga315`) takes it too. Under a system manager with a WTC-A or a WTC-OB, ebusd
  has no `ka/Status` and decodes the manager's status as the automat's `Status`, with the boiler's meaning: none
  of the three is described, so the cascade watches no status and the automat's regulation has no value from it.
- **Which module drives the circuit of a room unit is not assumed.** It is a fact of the installation: the option
  `room_unit_modules` of the bridge (`fs2=em2,fs3=em3`, empty by default) gives it, and the heating circuit of the
  room unit then also follows the flow temperature and the exchange of that module. Nothing else changes: the
  module keeps its own regulation.
- **Not described.** The date and time broadcast (`broadcast/Datetime`): it is written only, through
  `bridge/config/set`, and is in no state. The slots of the programs and of the fault memories, which the bridge
  publishes as whole objects.

| Schema-1 metadata, or the bridge | Descriptor | Note |
|---|---|---|
| the version of the bridge | `bridge.version` | |
| `definitions.version` / `.commit` / `.sidecar_sha256` | `bridge.content_version` / `.commit` / `.sidecar_sha256` | |
| *(the bridge)* | `bridge.access_levels: "enforced"` | a topic per level, a switch for installer writes, a confirmation. |
| `writes.max_per_hour` of `bridge/info`, the 10 s per register of the write guard | `bridge.write_limit` | the limit in force (option `max_writes_per_hour`). |
| `writes.enabled`, `writes.installer_enabled` of `bridge/info` | `bridge.write_switches` | an installer write needs both. |
| `devices`, `messages[].address` | `devices[]`, `devices[].bus` | `address` of a message is the address of its device. |
| *(a table held by the bridge, per type of device)* | `regulations[]`, `.loop`, `.watch` | the metadata knows devices, circuits and menus, not which message is a setpoint. |
| *(the option `room_unit_modules`)* | more `watch` on the heating circuit of a room unit | the module of a room unit is a fact of the installation. |
| messages with a reading class that ebusd reads or hears, but program and fault slots | `parameters` | the live values, states and settings are those of a regulation; counters and diagnostics belong to none. |
| the name of the message, of its fields | `read.key` (`/RoomTemp`), `fields[].key` (`/PowerDemand/status`), `write.key` | the state is one object per circuit, keyed by message name. |
| `messages[].menu` + `menus[<device type>]` | `parameters[].group` + `groups[]` | group `id` is `<device type>/<menu>`: two types of device use the same menu names. |
| *(a table of the bridge, per type of device)* | `regulations[].loop.setpoint`/`measured`/`actuators`, `.watch` | a point is a message, or `message#field` for a value given only as a field (pump, mixer, burner load, hot water pump). |
| `messages[].vendor_codes`, `fields[].vendor_codes` (definitions 1.4.1 and later); else a manual's code at the end of a label, `(i35)` | `vendor_codes` of the parameter, or of the field | a list `{code, source}`, every code the metadata lists; a code written in a label is taken out of it, with no source. |
| `messages[].same_as`, `.shared_with` | `same_as`, `shared_with` of the parameter | named when the target is a described parameter. |
| `messages[].poll` (`passive`, `cyclic`, `on_demand`) | `read.cadence_s` | 15 s, 60 s, 3600 s by default; a whole number of reading passes. A counter with `poll` null (the boilers' service hours, the WRSol's yields and pump hours) is read as `on_demand` from 0.4.3; a state with `poll` null (a pump, an H1 release, an output of the system manager) is read as `cyclic` from 0.6.1, and was not read before. |
| the age the reading loop gives ebusd (`read -m`) | `read.max_age_s` | ebusd keeps what it read: 3600 s for what it heard, 60 s for live values, 3600 s for settings; 86400 s for programs. |
| `fields[].values` (raw → name) + `fields[].value_labels` (raw → labels) | `fields[].value_labels` (name → labels) | the state publishes the ebusd name of an entry. |
| `fields[].divisor`, `fields[].absent`, `fields[].absent_below` | *(not carried)* | the state is scaled and gives `null` (from 0.2.1 also below `absent_below`); `step` is 1 / divisor for a 16-bit number without a step. |
| `fields[].min/max/step`, else `write.min/max/step` | `fields[].min/max/step` | for a writable setting, those of its write spec. |
| write conditions and a write spec | `write_state: "open"` | |
| write conditions, no write spec, or a write ebusd cannot send | `write_state: "closed_here"` | ebusd loaded no write definition, the setting has no range, a heating module answers in place of the room unit, or ebusd has no run-time checksum and the configuration does not allow a stock one. |
| a setting without write conditions | `write_state: "unknown"` | the definitions give an unproven setting and a read-only one the same absence. Every setting of a boiler is one. |
| a setting with `shared_with` | `write_state: "read_only"` | the device reads it from the store of another one: it is changed there. |
| `messages[].write.risk`, `.proof` | `write.mqtt_level`, `.risk`, `.proof` | Before 0.5.0, and from 0.5.0 with metadata that carries no write level (definitions before 4.0.0): `regulation` is installer level, `comfort` user level. |
| `messages[].write.level` (definitions 4.0.0 and later) | `write.mqtt_level`, `write.level` | from 0.5.0, when the document carries write levels: `install` is installer level, a write without a level user level, whatever its risk (the slope, the frost room temperature and the changeover of the modules and room units, on the panel's user level, are `regulation` and `user`). |
| `messages[].status: "hypothesis"`, `.hypothesis` (definitions 4.0.0 and later) | `experimental` (`id`, `claim`, `compare`) | only with the experimental reads on (bridge 0.5.0, `EXPERIMENTAL_READS`): the parameter is read only, never in a regulation, its meaning not established. Off, the parameter is not described. |
| `messages[].write.values` (definitions 4.9.0 and later) | `write.values` | the names only, in the order of their raw values. |
| `fields[].type` `TTQ` of a setting that is written | `write.format: "time_of_day"` | |
| the comment of the write definition ebusd loaded, where it goes on after `messages[].description` | `write.note` | in the language of the files ebusd loaded, English with the image. |
| `<circuit>/result` | `write.result_topic` | |
| the register of the write definition ebusd loaded | `write.target` | `<address>:<register>`; the 10 s are per register. |
| `messages[].write.above` / `.below` | `write.linked_bounds` | as full keys; only the links the bridge holds the write to. |
| `messages[].write.source`, `.runtime_checksum`, `.open` | *(not carried)* | internal to the bridge. |
| `groups[]` of family `program` | `programs[]` | `write_state`: `open` when the bridge accepts to write the 21 slots, `closed_here` when the definitions prove them and it does not, `read_only` for a program kept by another device; `stored_only` of the group where a system manager is on the bus, `false` without one. |
| `groups[]` of family `fault_counter` | `parameters` of kind `counter` | the counters are values of `<circuit>/state`, a field per fault number. |
| `groups[]` of family `fault_history` | `faults[]` + `fault_catalogues` | a block per boiler (`history` on `<circuit>/faults`), named by its regulation; the catalogue is `vendor_code_lists["wtc-gb-faults"]` when the definitions have it, else rebuilt from the counter descriptions (codes `F<n>`/`W<n>`). Its entries carry no `value`: no block of this bridge has an `active` link. |

**Level.** The document validates the schema and every reference in it leads somewhere, whatever devices answer,
so it holds **level 1** always. It holds every other requirement of **level 2**, but for six measured numbers of
the boilers the definitions give no unit (`Operation.ionisation`, `FanOperation.fanspeedset` and `.fanspeedactual`
of each boiler): the bridge carries `unit: null` (unknown) rather than make one up or claim `""` (no dimension),
and `null` fails level 2. Without the boilers the document reaches level 2. Level 3 lacks `vendor_codes` on the
settings the definitions give no code: 155 parameters with the definitions 1.3.1, where only the parameters of the
boilers carry theirs (152 of the 162 of kind `setting`, and the three `HcMode`, for the limits a module reports);
23 with the definitions 2.0.0. `factory_value` is given nowhere.

**Settings.** With the definitions 1.3.1, the descriptor carries 195 values of kind `setting` (162 parameters, and the fields of kind
`setting` of the parameters of several values). `bridge/metadata` has 198: the three more are the fields of the
date and time broadcast. Of the five values of `write_state`, with every write definition loaded: 83 `open`, 9
`closed_here`, 68 `unknown`, 2 `read_only`; never `unproven`, which the definitions do not tell from read-only by
nature. With the definitions 4.9.0, on the same devices: 184 `open`, 51 `unknown`, 19 `read_only`, no `closed_here`.
A field of kind `setting` in a parameter of another kind (the flow limits a module reports in `HcMode`)
has no `write_state`: it is read there, and written as the setting of its own. Of the 17 programs, the 5 of room
unit 2 are `read_only` (kept by room unit 1); the 12 others are `open` or `closed_here`, each after the write
definitions ebusd loaded for its slots.

**From a pointer to a dotted key.** A client that flattens the payload of a state into dotted keys
(`Boiler1Status.load`) finds the value of a parameter or of a field at its pointer with the leading `/` dropped
and the other `/` turned into dots; the topic gives the circuit, its last level but one
(`<base>/ka/state`, `/Boiler1Status/load` → circuit `ka`, key `Boiler1Status.load`). This holds for every pointer
this bridge publishes, because no message or field name of the definitions has a `.`, a `/` or a `~`, and no
pointer indexes a list. It does not hold for a program or for a fault memory (other topics, whose payloads have
lists and no pointer in the descriptor), for `_updated` (in every state, described nowhere), nor in general for
another bridge: a name with a dot would be mistaken for two levels, `~0` and `~1` must be unescaped first, and an
index in a list is a number a flattening may or may not write.

## Examples

Both documents below validate the schema, and every reference in them leads somewhere; the test suite checks it.

### A heating installation, as `weishaupt2mqtt` builds it (trimmed)

Four of the ten regulations, four of the nine devices, 16 of the 311 parameters and one of the 17 programs;
`watch`, `parameters` and `programs` of each regulation are cut down to them. It shows a heating circuit by its
room unit, the circuit of a heating module (its pump and mixer actuators are fields of the module exchange),
the cascade and a boiler (`heat_generator`, its setpoint and burner-load actuator fields); values of several
fields with a
pointer each, and a code of the manual on a field. It comes from the simulated bus of the test suite: the registers
in `write.target` are made up, but those of the two room temperatures.

```json
{
  "schema": 1,
  "bridge": {
    "name": "weishaupt2mqtt",
    "version": "0.1.9",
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
      "id": "boiler1",
      "label": {"en": "Boiler 1", "fr": "Chaudière 1"},
      "bus": {"protocol": "ebus", "circuits": [{"circuit": "bc1", "address": "08"}]}
    },
    {
      "id": "manager",
      "label": {"en": "System manager", "fr": "Manager de cascade"},
      "bus": {"protocol": "ebus", "circuits": [{"circuit": "ka", "address": "15"}, {"circuit": "em1", "address": "50"}]}
    },
    {
      "id": "module2",
      "label": {"en": "Heating module 2", "fr": "Module d'extension 2"},
      "bus": {"protocol": "ebus", "circuits": [{"circuit": "em2", "address": "51"}]}
    },
    {
      "id": "room1",
      "label": {"en": "Room unit 1", "fr": "Commande à distance 1"},
      "bus": {"protocol": "ebus", "circuits": [{"circuit": "fs1", "address": "35"}]}
    }
  ],
  "regulations": [
    {
      "id": "boiler_1",
      "device": "boiler1",
      "kind": "heat_generator",
      "label": {"en": "Boiler 1", "fr": "Chaudière 1"},
      "loop": {
        "setpoint": {"parameter": "bc1/PowerDemand", "field": "heatdemandtemp"},
        "setpoint_setting": null,
        "measured": "bc1/SupplyTemp",
        "actuators": [{"role": "modulation", "parameter": "bc1/Operation", "field": "load"}]
      },
      "cadence_s": 60,
      "watch": ["bc1/PowerDemand", "bc1/Operation"],
      "parameters": ["bc1/PowerDemand", "bc1/SupplyTemp", "bc1/Operation", "bc1/InstallerParameters3"],
      "programs": [],
      "faults": ["boiler1/faults"]
    },
    {
      "id": "cascade",
      "device": "manager",
      "kind": "cascade",
      "label": {"en": "Boiler cascade", "fr": "Cascade de chaudières"},
      "loop": {
        "setpoint": "ka/HeatDemandTemp",
        "setpoint_setting": null,
        "measured": "ka/DeCoupleTemp",
        "actuators": [{"role": "modulation", "parameter": "ka/ModulationStatus"}]
      },
      "cadence_s": 60,
      "watch": ["bc1/SupplyTemp"],
      "parameters": ["ka/HeatDemandTemp", "ka/DeCoupleTemp", "ka/ModulationStatus"],
      "programs": [],
      "faults": []
    },
    {
      "id": "module_circuit_2",
      "device": "module2",
      "kind": "heating_circuit",
      "label": {"en": "Heating circuit of heating module 2", "fr": "Circuit de chauffage du module d'extension 2"},
      "loop": {
        "setpoint": "em2/SupplyHCSetTemp",
        "setpoint_setting": null,
        "measured": "em2/SupplyHCTemp",
        "actuators": [
          {"role": "pump", "parameter": "em2/HcMode", "field": "pump"},
          {"role": "open", "parameter": "em2/HcMode", "field": "valveopening"},
          {"role": "close", "parameter": "em2/HcMode", "field": "valveclosing"}
        ]
      },
      "cadence_s": 60,
      "watch": ["em2/HcMode"],
      "parameters": ["em2/HcMode", "em2/SupplyHCSetTemp", "em2/SupplyHCTemp"],
      "programs": [],
      "faults": []
    },
    {
      "id": "heating_circuit_1",
      "device": "room1",
      "kind": "heating_circuit",
      "label": {"en": "Heating circuit 1", "fr": "Circuit de chauffage 1"},
      "loop": {
        "setpoint": "fs1/RoomSetpointTemp",
        "setpoint_setting": "fs1/RoomNormalTemp",
        "measured": "fs1/RoomTemp",
        "actuators": []
      },
      "cadence_s": 60,
      "watch": [],
      "parameters": [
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
      "id": "boiler/info",
      "label": {"en": "Info", "fr": "Info"},
      "source": "boiler manual 83251704, Info menu, p. 46-47"
    },
    {
      "id": "boiler/info_sensors",
      "label": {"en": "Sensors", "fr": "Sondes"},
      "parent": "boiler/info",
      "source": "boiler manual 83251704, Info menu, values i30 to i39, p. 46-47"
    },
    {
      "id": "boiler/process",
      "label": {"en": "Process values", "fr": "Valeurs instantanées"},
      "source": "service tool, tab 'Process values WTC' and data logger"
    },
    {
      "id": "boiler/specialist",
      "label": {"en": "Heating specialist parameters", "fr": "Paramètres chauffagiste"},
      "source": "boiler manual 83251704, parameter list P10 to P71, p. 48-51; service tool, tab 'Heating specialist'"
    },
    {
      "id": "manager/process",
      "label": {"en": "Process values", "fr": "Valeurs instantanées"},
      "source": "service tool, tab 'Process values' of the system manager"
    },
    {
      "id": "module/info",
      "label": {"en": "Heating circuit info", "fr": "Info circuit de chauffage"},
      "source": "room unit and module manual 83277504, menu of parameters P521 to P527, p. 39"
    },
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
    "bc1/PowerDemand": {
      "name": "PowerDemand",
      "vendor_codes": [],
      "device": "boiler1",
      "regulation": "boiler_1",
      "group": "boiler/process",
      "label": {"en": "Heat demand of the cascade manager", "fr": "Demande de chaleur du manager de cascade"},
      "description": {
        "en": "heat demand of the cascade manager to the first boiler",
        "fr": "demande de chaleur du manager de cascade à la première chaudière"
      },
      "kind": "live",
      "read": {"topic": "weishaupt/bc1/state", "key": "/PowerDemand", "cadence_s": 15, "max_age_s": 3600},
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
          "label": {"en": "Requested flow temperature", "fr": "Température de départ demandée"},
          "type": "D2C",
          "unit": "°C"
        },
        {
          "name": "modulation",
          "key": "/PowerDemand/modulation",
          "label": {"en": "Modulation demand", "fr": "Demande de modulation"},
          "type": "D1C",
          "unit": "%"
        },
        {
          "name": "dhwsettemp",
          "key": "/PowerDemand/dhwsettemp",
          "label": {"en": "Hot water setpoint", "fr": "Consigne de température ECS"},
          "type": "D1C",
          "unit": "°C"
        }
      ]
    },
    "bc1/SupplyTemp": {
      "name": "SupplyTemp",
      "vendor_codes": [{"code": "i35"}],
      "device": "boiler1",
      "regulation": "boiler_1",
      "group": "boiler/info_sensors",
      "label": {"en": "Flow temperature", "fr": "Température de départ"},
      "description": {"en": "flow temperature (info value i35)", "fr": "température de départ (valeur d'information i35)"},
      "kind": "live",
      "read": {"topic": "weishaupt/bc1/state", "key": "/SupplyTemp", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "SIN", "unit": "°C", "step": 0.1}]
    },
    "bc1/Operation": {
      "name": "Operation",
      "vendor_codes": [],
      "device": "boiler1",
      "regulation": "boiler_1",
      "group": "boiler/process",
      "label": {"en": "Burner operation", "fr": "Fonctionnement du brûleur"},
      "description": {
        "en": "burner load, ionisation signal and pump speed",
        "fr": "puissance du brûleur, signal d'ionisation et vitesse du circulateur"
      },
      "kind": "live",
      "read": {"topic": "weishaupt/bc1/state", "key": "/Operation", "cadence_s": 60, "max_age_s": 60},
      "fields": [
        {
          "name": "load",
          "key": "/Operation/load",
          "label": {"en": "Burner load", "fr": "Puissance du brûleur"},
          "type": "UCH",
          "unit": "%"
        },
        {
          "name": "ionisation",
          "key": "/Operation/ionisation",
          "label": {"en": "Ionisation signal", "fr": "Signal d'ionisation"},
          "type": "UCH",
          "unit": null
        },
        {
          "name": "pumpspeed",
          "key": "/Operation/pumpspeed",
          "label": {"en": "Pump speed", "fr": "Vitesse du circulateur"},
          "type": "UCH",
          "unit": "%"
        }
      ]
    },
    "bc1/InstallerParameters3": {
      "name": "InstallerParameters3",
      "vendor_codes": [],
      "device": "boiler1",
      "regulation": "boiler_1",
      "group": "boiler/specialist",
      "label": {
        "en": "Flow to return difference, run-on, hot-water excess",
        "fr": "Écart départ-retour, post-fonctionnement, surélévation ECS"
      },
      "description": {
        "en": "heating-specialist parameters: flow to return difference, pump run-on after heating, hot-water excess",
        "fr": "paramètres du niveau chauffagiste : écart départ-retour, post-fonctionnement du circulateur après chauffage, surélévation ECS"
      },
      "kind": "setting",
      "read": {"topic": "weishaupt/bc1/state", "key": "/InstallerParameters3", "cadence_s": 3600, "max_age_s": 3600},
      "write_state": "unknown",
      "fields": [
        {
          "name": "flowreturndifftemp",
          "key": "/InstallerParameters3/flowreturndifftemp",
          "label": {"en": "Flow to return difference", "fr": "Écart départ-retour"},
          "vendor_codes": [{"code": "P48"}],
          "type": "UCH",
          "unit": "K"
        },
        {
          "name": "pumprunonheating",
          "key": "/InstallerParameters3/pumprunonheating",
          "label": {"en": "Pump run-on, heating", "fr": "Post-fonctionnement circulateur, chauffage"},
          "vendor_codes": [{"code": "P41"}],
          "type": "UCH",
          "unit": "min"
        },
        {
          "name": "dhwboosttemp",
          "key": "/InstallerParameters3/dhwboosttemp",
          "label": {"en": "Hot-water excess", "fr": "Surélévation ECS"},
          "vendor_codes": [{"code": "P50"}],
          "type": "UCH",
          "unit": "K"
        }
      ]
    },
    "ka/HeatDemandTemp": {
      "name": "HeatDemandTemp",
      "vendor_codes": [],
      "device": "manager",
      "regulation": "cascade",
      "group": "manager/process",
      "label": {"en": "Heat demand", "fr": "Demande de chaleur"},
      "description": {"en": "heat demand of the heating circuit", "fr": "demande de chaleur du circuit de chauffage"},
      "kind": "live",
      "read": {"topic": "weishaupt/ka/state", "key": "/HeatDemandTemp", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "UIN", "unit": "°C", "step": 0.1}]
    },
    "ka/DeCoupleTemp": {
      "name": "DeCoupleTemp",
      "vendor_codes": [],
      "device": "manager",
      "regulation": "cascade",
      "group": "manager/process",
      "label": {"en": "De-couple sensor B22", "fr": "Sonde de bouteille casse-pression B22"},
      "description": {
        "en": "de-couple sensor B22 (hydraulic separator or plate exchanger, secondary side)",
        "fr": "sonde B22 (bouteille casse-pression ou échangeur à plaques, côté secondaire)"
      },
      "kind": "live",
      "read": {"topic": "weishaupt/ka/state", "key": "/DeCoupleTemp", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "SIN", "unit": "°C", "step": 0.1}]
    },
    "ka/ModulationStatus": {
      "name": "ModulationStatus",
      "vendor_codes": [],
      "device": "manager",
      "regulation": "cascade",
      "group": "manager/process",
      "label": {"en": "Burner modulation", "fr": "Degré de modulation"},
      "description": {"en": "current burner modulation", "fr": "degré de modulation instantané du brûleur"},
      "kind": "live",
      "read": {"topic": "weishaupt/ka/state", "key": "/ModulationStatus", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "UIN", "unit": "%", "step": 1}]
    },
    "em2/HcMode": {
      "name": "HcMode",
      "vendor_codes": [],
      "device": "module2",
      "regulation": "module_circuit_2",
      "group": "module/info",
      "label": {"en": "Room unit / module exchange", "fr": "Échange commande à distance / module d'extension"},
      "description": {
        "en": "room-controller / heating-module exchange",
        "fr": "échange entre commande à distance et module d'extension"
      },
      "kind": "state",
      "read": {"topic": "weishaupt/em2/state", "key": "/HcMode", "cadence_s": 15, "max_age_s": 3600},
      "fields": [
        {
          "name": "heating",
          "key": "/HcMode/heating",
          "label": {"en": "Heating", "fr": "Chauffage"},
          "type": "BI1",
          "value_labels": {"off": {"en": "Off", "fr": "Arrêt"}, "on": {"en": "On", "fr": "Marche"}}
        },
        {
          "name": "supplyhcsettemp",
          "key": "/HcMode/supplyhcsettemp",
          "label": {"en": "Requested flow setpoint", "fr": "Consigne de température départ demandée"},
          "kind": "live",
          "type": "D2B",
          "unit": "°C",
          "min": -50,
          "max": 127,
          "step": 0.5
        },
        {
          "name": "roomtemp",
          "key": "/HcMode/roomtemp",
          "label": {"en": "Room temperature", "fr": "Température ambiante"},
          "kind": "live",
          "type": "D2B",
          "unit": "°C",
          "min": -50,
          "max": 127,
          "step": 0.5
        },
        {
          "name": "dhw",
          "key": "/HcMode/dhw",
          "label": {"en": "Hot water", "fr": "ECS"},
          "type": "BI3",
          "value_labels": {"off": {"en": "Off", "fr": "Arrêt"}, "on": {"en": "On", "fr": "Marche"}}
        },
        {
          "name": "opmode",
          "key": "/HcMode/opmode",
          "label": {"en": "Operating mode", "fr": "Mode de fonctionnement"},
          "type": "UCH"
        },
        {
          "name": "pump",
          "key": "/HcMode/pump",
          "label": {"en": "Pump", "fr": "Pompe"},
          "type": "BI0",
          "value_labels": {"off": {"en": "Off", "fr": "Arrêt"}, "on": {"en": "On", "fr": "Marche"}}
        },
        {
          "name": "valveclosing",
          "key": "/HcMode/valveclosing",
          "label": {"en": "Mixer closing", "fr": "Vanne mélangeuse, fermeture"},
          "type": "BI1",
          "value_labels": {"off": {"en": "Off", "fr": "Arrêt"}, "on": {"en": "On", "fr": "Marche"}}
        },
        {
          "name": "valveopening",
          "key": "/HcMode/valveopening",
          "label": {"en": "Mixer opening", "fr": "Vanne mélangeuse, ouverture"},
          "type": "BI2",
          "value_labels": {"off": {"en": "Off", "fr": "Arrêt"}, "on": {"en": "On", "fr": "Marche"}}
        },
        {
          "name": "supplyhctemp",
          "key": "/HcMode/supplyhctemp",
          "label": {"en": "Flow temperature", "fr": "Température de départ"},
          "kind": "live",
          "type": "D2B",
          "unit": "°C",
          "min": -50,
          "max": 127,
          "step": 0.5
        },
        {
          "name": "outsidetemp",
          "key": "/HcMode/outsidetemp",
          "label": {"en": "Outside temperature", "fr": "Température extérieure"},
          "kind": "live",
          "type": "D2B",
          "unit": "°C"
        },
        {
          "name": "boilermcboosttemp",
          "key": "/HcMode/boilermcboosttemp",
          "label": {"en": "Boiler boost offset", "fr": "Surélévation de température chaudière"},
          "kind": "setting",
          "type": "D1C",
          "unit": "K"
        },
        {
          "name": "supplyhcmaxtemp",
          "key": "/HcMode/supplyhcmaxtemp",
          "label": {"en": "Maximum flow temperature", "fr": "Température de départ maximale"},
          "kind": "setting",
          "type": "D1C",
          "unit": "°C"
        },
        {
          "name": "supplyhcmintemp",
          "key": "/HcMode/supplyhcmintemp",
          "label": {"en": "Minimum flow temperature", "fr": "Température de départ minimale"},
          "kind": "setting",
          "type": "D1C",
          "unit": "°C"
        }
      ]
    },
    "em2/SupplyHCSetTemp": {
      "name": "SupplyHCSetTemp",
      "vendor_codes": [],
      "device": "module2",
      "regulation": "module_circuit_2",
      "group": "module/info",
      "label": {"en": "Flow setpoint", "fr": "Consigne de température départ"},
      "description": {"en": "flow setpoint of the heating circuit", "fr": "consigne de température départ du circuit de chauffage"},
      "kind": "live",
      "read": {"topic": "weishaupt/em2/state", "key": "/SupplyHCSetTemp", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "SIN", "unit": "°C", "step": 0.1}]
    },
    "em2/SupplyHCTemp": {
      "name": "SupplyHCTemp",
      "vendor_codes": [],
      "device": "module2",
      "regulation": "module_circuit_2",
      "group": "module/info",
      "label": {"en": "Flow temperature", "fr": "Température de départ"},
      "description": {"en": "flow temperature of the heating circuit", "fr": "température de départ du circuit de chauffage"},
      "kind": "live",
      "read": {"topic": "weishaupt/em2/state", "key": "/SupplyHCTemp", "cadence_s": 60, "max_age_s": 60},
      "fields": [{"name": "value", "type": "SIN", "unit": "°C", "step": 0.1}]
    },
    "fs1/RoomTemp": {
      "name": "RoomTemp",
      "vendor_codes": [],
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
      "vendor_codes": [],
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
      "vendor_codes": [],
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
      "vendor_codes": [],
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
      "vendor_codes": [],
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
      "vendor_codes": [],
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
          "value_labels": {"Antifreeze": {"en": "Antifreeze", "fr": "Hors-gel"}, "Setback": {"en": "Setback", "fr": "Réduit"}}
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
      "write": {"topic": "weishaupt/fs1/program/heating1/set", "mqtt_level": "user", "result_topic": "weishaupt/fs1/result"}
    }
  ],
  "faults": [
    {"id": "boiler1/faults", "device": "boiler1", "catalogue_ref": "wtc-gb-faults", "history": {"topic": "weishaupt/bc1/faults"}}
  ],
  "fault_catalogues": {
    "wtc-gb-faults": [
      {"code": "F11", "label": {"en": "F11: temperature at the safety limiter above 105 °C", "fr": "F11 : température au thermostat de sécurité supérieure à 105 °C"}},
      {"code": "W15", "label": {"en": "W15/F15: difference between flow and return temperature too large", "fr": "W15/F15 : différence trop élevée entre les températures départ et retour"}}
    ]
  }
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
        "actuators": [{"role": "modulation", "parameter": "valve_1/opening"}]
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
        "actuators": []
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

The format was drafted before a bridge built it, then revised: once when `weishaupt2mqtt` built it for a heating
circuit, once after it was held against a bridge of radiator valves read through a cloud, once when it was
extended to a whole heating installation (the fourth round below), and once to say how a pending fault given as
a number names its catalogue entry (the fifth). `schema` stays 1: no released bridge carries the descriptor, so
it is revised in place.

The fifth round (a pending fault given as a number):

- **A catalogue entry may carry `value`**, the number the equipment gives for the fault as the state publishes
  it, beside the `code` that is shown. A single value read at `active` names an entry by its type: a string by
  `code`, a number by `value`. *The name:* it is the value read at `active`, as `no_fault_value` is the one read
  there when there is no fault, and as the keys of `value_labels` are the values the state publishes. `number`
  was not taken: the history of `weishaupt2mqtt` already has a `number` per entry, the code with its `W`/`F`
  dropped — the very number two codes can share. Nor `raw_value` or `bus_value`: the state is already scaled, and
  a client never sees a raw value.
- **Level 1 asks for it** where `active.no_fault_value` is a number: a `value` on every entry of the catalogue
  the block reads, each number once, none equal to the no-fault value.
- **Why `schema` stays 1.** The field is optional and nothing changes shape: every document that validated the
  schema still does. The level-1 rule is new only for a block with a numeric `no_fault_value`, which no bridge
  publishes — and no released bridge publishes a descriptor at all.

The fourth round (a whole installation: boilers, cascade, heating modules, the system manager's own circuit):

- **A loop point may be a field.** `loop.setpoint`, `loop.measured`, each `watch` entry and each actuator is a
  **point**: a parameter key, or `{parameter, field}` for one field of a message of several values (the mixer of
  a circuit, the burner load). `loop.setpoint_setting` stays a parameter key (a field of another kind is
  read-only).
- **`loop.actuator` became `loop.actuators`**, a list of `{role, <point>}`; `role` is `open`, `close`, `pump` or
  `modulation`. One element is a list of one, `[]` none. *(Breaks the shape of `loop.actuator`.)*
- **`heat_generator`** was added to the closed list of `kind` (a boiler, a heat pump).
- **A fault's `active` link may carry `no_fault_value`**, for an equipment that gives the pending fault as one
  value, not a list.
- **`unit` has three cases**: a unit, `""` (no dimension), `null` (unknown). `null` passes level 1 and fails
  level 2; a live number with no `unit` key fails level 1.
- **`vendor_code` became `vendor_codes`**, a list of `{code, source}`, on a parameter as on a field. *(Breaks the
  shape of `vendor_code`.)*
- **`same_as` and `shared_with` on a parameter or a field**: the same value under another name, and where a value
  is kept and changed.

Before that, from the first three rounds:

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
  vendor codes on a field.
- **`devices[].label`** and **`groups[].parent`** were added; the address of a device moved to `devices[].bus`.
- **Levels**: a reference that leads nowhere and an identifier used twice fail level 1; bounds are asked of the
  settings the bridge writes only; `evidence` is not asked.

## Open points

The fourth round solved eight points found on the whole installation; they are recorded here as **solved**, with
what the bridge now fills. The rest are still open: the format, or this bridge, cannot yet say them, and each is
left out, not worked around.

Solved by the fifth round:

- **How a fault given as one number names its catalogue entry**: by the `value` of an entry, never by its `code`
  (a string names a `code`). Where `no_fault_value` is a number, a missing `value`, a number used twice, or the
  no-fault value used by a fault fails level 1. What this bridge does with it is under "Still open".

Solved by the fourth round:

- **A loop point may now be a field.** The pump and the two mixer outputs of a heating circuit (`HcMode`), the
  burner load of a boiler (`Operation`), the flow temperature the manager asks of a boiler (`PowerDemand`), the
  hot water pump (`Boiler<n>Status`), and every point of the manager's own circuit are `{parameter, field}`
  points. The module's actuators reach a room unit's circuit only when `room_unit_modules` maps the module.
- **A control element may be two outputs.** `loop.actuators` is a list with roles: a mixer is `open` and `close`.
- **`heat_generator`** is the kind of the boilers.
- **A fault code as one value** is allowed by `active.no_fault_value`; how a number matches the catalogue was
  left open, and is solved by the fifth round above.
- **A measured number of unknown unit** carries `unit: null`: the ionisation signal and the two fan speeds of a
  boiler (six fields the definitions give no unit). The document holds level 1 and fails level 2 by them; the
  fix is a unit in the definitions.
- **Two codes of the manual per value** fit in `vendor_codes` (`ka/HeatDemandTemp`: `602` in the manager's
  manual, `P337` on a room unit's display).
- **Two parameters, one register, and a value kept elsewhere** use `same_as` and `shared_with` on the parameter:
  `em1/RoomNormalTemp` `same_as` `ka/RoomNormalTemp`; `fs2/RoomSetbackTemp` `shared_with` `fs1/RoomSetbackTemp`.
- **A setting inside another value**: a field of kind `setting` in a parameter of another kind (the flow limits a
  module reports in `HcMode`) is read-only, by the rule; if it is set elsewhere, `shared_with` on the field says
  where.

Still open:

- **No `active` block for the pending fault of the manager — left to decide.** `ka/ErrorStatus` (`0` for none)
  could now be one, with `no_fault_value: 0` and a catalogue whose entries carry `value`. The bridge does not
  publish it, and keeps `ErrorStatus` a `state` the cascade follows, because **no pending-fault value has been
  seen on a real bus**. The definitions name two code lists for that value, from 2.0.0 only: `wtc-gb-faults`,
  where five numbers are a warning and a fault both (`W15`, `F15`), and `wcm-faults`, whose codes are the numbers
  themselves. Which of them a number read there belongs to is not known, and filling `value` from a guess is what
  the field is there to avoid. The rule already tells one thing: the catalogue the boilers share could not be
  read by that link as it is, since `W15` and `F15` would carry the same number and fail level 1 — an `active`
  block would need a catalogue of its own, one entry per number.
- **Several settings behind one setpoint.** The setpoint in force of a heating circuit is the normal, the setback
  or the frost-protection temperature, after the program; that of hot water the normal, the reduced or the
  legionella one. `loop.setpoint_setting` names one of them, the normal one. The flow setpoint of a module and the
  system setpoint of the cascade are computed: no setting moves them, `setpoint_setting` is `null`.
- **The loops are held by hand.** Which message is the setpoint or the measured value, and which values of a
  device belong to which loop, is a table in the bridge, per type of device. It belongs in the definitions of the
  equipment. Its choices for the cascade (system setpoint against the de-couple sensor, by the burner modulation)
  are read from the manuals and are not proven on a bus. A room unit also carries hot-water settings the
  installation does not follow and summer-time dates, and the bridge takes every live value and setting of its
  circuit.
- **Which module serves a room unit** is an option of the bridge, empty by default: the descriptor then describes
  the two as regulations that do not name each other.
- **No time of reading in the state.** The state of this bridge carries the time of the last change of a circuit
  (`_updated`), not the time each value was read, and a read that fails leaves the former value in place.
- **Settings of unknown write state** (68 with the definitions 1.3.1, 51 with 4.9.0), until the definitions tell a read-only setting from an unproven one.
- **The payload of a result** is each bridge's; the format names the topic only.
- **A program the installation does not follow can be open.** The bridge accepts to write a `stored_only`
  program as soon as ebusd loaded the write definitions of its slots; `stored_only` is what tells a client the
  write changes nothing in the heating.
