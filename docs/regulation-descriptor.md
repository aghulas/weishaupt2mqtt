# Regulation descriptor — format, version 1

> **Status.** Version 1 of the format, formal schema in
> [`regulation-descriptor.schema.json`](regulation-descriptor.schema.json) (JSON Schema draft 2020-12).
> `weishaupt2mqtt` publishes it for one heating circuit (`fs1`). Its read and write bindings are proven against the
> bridge without a bus (`tests/test_descriptor.py`); nothing is proven on a live installation yet, no client reads
> the document yet, and the format may still change. What the first bridge changed in the format, and what it left
> open, is at the end of this document.

## Purpose

The regulation descriptor is the **machine-readable document** a bridge publishes to say, of an equipment, **what
it regulates and what can be read and written**: its regulations (type of loop, setpoint, measured value, actuator,
reading period, write limit), their parameters (vendor code, label, group, unit, bounds, access level), their
programs and their faults. It describes a **capability, not values**: the values of the moment are in the state
topics; the descriptor says what exists, where to read it, where to write it and within which bounds.

It serves three uses:

1. **Drawing the view of an equipment** without the client carrying a table of parameters of its own.
2. **Motivating a proposed change of a setting**, from the bounds, codes and groups of the descriptor.
3. **Telling when a bridge is finished**: when its descriptor is complete (see "Conformance levels").

This document specifies **the format**. The write interface and its guards stay those of each bridge's MQTT
contract (here [`mqtt-contract.md`](mqtt-contract.md)).

The format is the one of the bridges that choose to publish it. It carries no brand, product or site name, in the
schema identifier, the topics or the field names. What links equipments to one another (a room, its radiator
valves, its circuit, its boiler) is not in it: that is a model of the building, built on top of several
descriptors.

## Transport

One document per bridge, **retained**, on a conventional topic under the base topic of the bridge:

```
<base_topic>/bridge/descriptor      (retained)   the descriptor
<base_topic>/bridge/info            (retained)   version, health, devices present
<base_topic>/bridge/state           (retained)   online / offline (LWT)
```

The descriptor gives the **read and write bindings** to the state and command topics of the bridge; it does not
define those topics. Each bridge keeps its own.

**The descriptor depends on the installation.** It is built by the running bridge: a regulation is described once
its device is present, and the access level of a setting may depend on what the bridge found (for `weishaupt2mqtt`,
on the write definitions ebusd loaded). The bridge publishes the document again when it changes. A client takes
the retained document as the current one and follows its updates. A bridge that cannot build its descriptor clears
the topic (empty retained payload).

## Structure of the document

A UTF-8 JSON document with one root. Top-level sections:

| Section | Role | Status |
|---|---|---|
| `schema` | **version of the format** (integer), independent of the version of the content. | required |
| `bridge` | identity and provenance of the bridge: name, version of the content (`content_version`), commit, sha256 of the definitions; `write_limit` when the write limit holds for the whole bridge. | required |
| `languages` | languages of the labels (`["fr"]`, `["en", "fr"]`). | required |
| `devices` | the devices covered: identifier, label, where they are on the bus. | required |
| `regulations` | **the regulations**, the first-class object. | required |
| `parameters` | the parameters, named by the regulations. | required |
| `programs` | the time programs, as whole objects. | if the equipment has any |
| `faults` | the catalogue of faults. | if the equipment has any |
| `groups` | display groups (menus of the manual). | recommended |
| `status` | dated state of the human review of labels and values. | recommended |

`schema` is the version of the **format** (this document). `bridge.content_version` is the version of the
**definitions** of a bridge. A client must accept a descriptor whose `content_version` differs from a copy it
ships, and prefer the descriptor it receives.

Every text shown to a user is an object by language, `{"fr": "…"}`, even when the bridge has one language.

### The regulation (`regulations[]`)

A **regulation** is **one control loop of an equipment**: a heating circuit and its heating curve, a cascade of
boilers, a room and its valves, an air handling unit. It is the unit a view shows. A regulation names the
parameters that let one **judge the loop**, and lists its members:

```json
{
  "id": "heating_circuit_1",
  "device": "room1",
  "kind": "heating_circuit",
  "label": {"en": "Heating circuit 1", "fr": "Circuit de chauffage 1"},
  "loop": {"setpoint": "fs1/RoomNormalTemp", "measured": "fs1/RoomTemp", "actuator": null},
  "cadence_s": 60,
  "watch": ["fs1/RoomSetpointTemp", "fs1/SupplyHCSetTemp", "fs1/OutsideTemp"],
  "parameters": ["fs1/RoomTemp", "fs1/RoomNormalTemp", "fs1/GradientCurve"],
  "programs": ["fs1/heating1"],
  "faults": []
}
```

- `kind`: the **type of loop**, from a closed list: `heating_circuit`, `cascade`, `room`, `ventilation`, `dhw`,
  `other`. The label of a type is the client's; the regulation has its own `label`. The list grows with a new
  version of the format.
- `loop`: the parameters that draw the curves "setpoint / measured value / actuator". Each **may be `null`**: a
  cascade has no room temperature, and an actuator is not always exposed. Without a setpoint and a measured value
  a client cannot draw the loop.
- `cadence_s`: the **reading period of the measured value** of the loop, in seconds (see `read.cadence_s`
  below). It tells whether the loop can be judged: seeing a hunting loop takes a period not every path gives. The
  other points of the loop may be read at another period: each parameter carries its own.
- `write_limit`: the **write limit** the bridge applies, `{max_per_hour, min_interval_s}`, on the regulation, or on
  `bridge` when it holds for the whole bridge. It is the limit **in force** (it may be an option of the bridge).
  `max_per_hour` counts every write of its scope together; `min_interval_s` is the least time between two writes of
  the same register. A client that writes on a schedule must fit in it.
- `watch`: the **other parameters to follow** to judge the regulation. It makes a regulation without a room loop
  readable: a cascade is judged on the flow and return temperatures of its boilers and on the outside temperature.
  The parameters named may belong to another device and need not be in `parameters` of the regulation.
- `parameters`: keys of the section `parameters`. `programs` and `faults`: identifiers (`id`) of entries of the
  sections of those names.

### The parameter (`parameters`)

The **key is opaque**: an identifier unique in the document, chosen by the bridge (`fs1/GradientCurve`,
`ahu/mode`), that a client never splits. The device and the name are read from `device` and `name`, the topics
from `read` and `write`.

| Field | Meaning | Required |
|---|---|---|
| `name` | the bridge's own name of the parameter. | yes |
| `vendor_code` | **code of the vendor's manual** (`P35`, `i35`) or the vendor's variable name; a field of its own, not part of the label. `null` when unknown. | recommended |
| `address` | bus addressing of this parameter, proper to the protocol (`{table, register}` for Modbus), when the bridge knows one per parameter. | optional |
| `device` | the device the parameter belongs to. | yes |
| `regulation` | the regulation it belongs to; absent for a parameter of no regulation (a counter, a software version). | optional |
| `group` | display group: an `id` of `groups`. | recommended |
| `label`, `description` | by language. | `label`: yes |
| `kind` | `live`, `setting`, `diagnostic`, `counter`, `state`, `program_slot`. | yes |
| `read` | where the value is read: `{topic, key, cadence_s}`. | yes |
| `write` | where and how it is written; **absent: no write is offered**. | if writable |
| `fields[]` | one object per value of the parameter. | yes |

**Reading.** `read.topic` is a state topic whose payload is a JSON object, and `read.key` a key of that object.

- With **one** entry in `fields`, the value under the key is the value itself.
- With **several**, it is an object with one entry per field, named by `fields[].name`.
- `null` means **no value**: a sensor that is not fitted, a replacement value of the bus. A client never sees the
  raw replacement value.
- The key may be **missing** from the state as long as the bridge never read the value.

`read.cadence_s` is a **reading period**: how often the bridge reads the value from the equipment. It is not a
period of publication. A bridge may publish a state again only when a value changed, so an unchanged value is not
repeated and its age cannot be told from the state topic alone: the availability topic of the bridge
(`bridge/state`) tells whether reading goes on. A change shows in the state at the latest one period after it
happened, plus the time a reading pass takes.

A **field** (`fields[]`) describes one value **as the state publishes it**:

| Field | Meaning |
|---|---|
| `name` | name of the field; `value` by convention when the parameter has one. |
| `label`, `kind` | label of the field, and its kind when it differs from that of the parameter, for a parameter of several fields. |
| `type` | data type of the bridge (`UIN`, `SIN`, `uint16`…); informative. |
| `unit` | unit (`°C`, `%`, `min`…). |
| `min` / `max` | bounds. For a setting the bridge accepts to write, **those the bridge enforces**. |
| `step` | step of a setting; resolution of a value that is only read. |
| `value_labels` | value list: `{"<value>": {"<lang>": "<label>"}}`. **The keys are the values as the state publishes them**, a code or a name: a client always translates through this table, and a write takes the same values. |
| `factory_value`, `factory_source` | factory value and where it comes from; documentary, not read from the bus. |

Values are published **already scaled**: there is no divisor in the descriptor, and none to apply. A value of a
value list that the list does not know is published as the bridge got it; a client shows it as it is.

**Writing.** A parameter with a `write` object is written by publishing the JSON object `{"<key>": <value>}` to
`write.topic`, with `"confirm": true` beside it when `confirm_required` is true.

| Field | Meaning |
|---|---|
| `topic` | command topic. |
| `key` | key of the value in the object published. |
| `mqtt_level` | **who may write**: `user`, `installer`, or `readonly` (see below). |
| `risk` | **what the write touches**: `comfort` or `regulation`. |
| `confirm_required` | an explicit confirmation is required. |
| `proof` | how the write was proven (`change-observed`…). |
| `linked_bounds` | bounds held to other parameters: the value must stay at or above `above`, at or below `below`. |

`mqtt_level` says **who** may write, `risk` **what the write changes**; a setting may be of installer level and of
comfort risk, or the reverse. The three states of a parameter:

| In the descriptor | Meaning |
|---|---|
| `write` with `mqtt_level` `user` or `installer` | the bridge accepts the write on `topic`, at that level. |
| `write` with `mqtt_level: "readonly"` | the write is proven for this equipment, but the bridge **refuses it on this installation for now**; `topic` is the one it would take. |
| no `write` | no write is offered: the value is read-only by nature, or its write was never proven. The format does not tell these two apart. |

#### Vendor code and address

- `vendor_code` is **what the heating engineer reads in the manual**: a parameter code (`P35`, `i35`) or, failing
  that, the vendor's variable name (`A_UnitMode`). It is for display and search, not a technical address.
- `address` is the **bus addressing** of one parameter. A bare register number is not a `vendor_code`: without its
  table it is ambiguous, and it points to nothing in the manual. The address of the device itself is in
  `devices[].bus`.

### Programs (`programs`)

Whole objects, never raw slots:

```json
{
  "id": "fs1/heating1",
  "regulation": "heating_circuit_1",
  "label": {"en": "Heating program 1", "fr": "Programme de chauffe 1"},
  "format": "weekly_intervals",
  "writable": true,
  "shared_with": null,
  "stored_only": false,
  "constraints": {"step_minutes": 15, "max_intervals_per_day": 3},
  "read": {"topic": "<base>/fs1/program/heating1"},
  "write": {"topic": "<base>/fs1/program/heating1/set", "mqtt_level": "user"}
}
```

`format` names the **shape of the payload** read on `read.topic` and written on `write.topic`. One value today,
`weekly_intervals`: an object `days` whose keys `"1"` (Monday) to `"7"` (Sunday) each hold an ordered list of
`"HH:MM-HH:MM"` ranges; an empty list is off all day. A write may carry some days only; the others are left as they
are. A client that does not know a `format` does not show the program.

`write` is present only when `writable` is true. `shared_with` is the `id` of the program of another device this
one reads its store from: it is written there. `stored_only: true` marks a program the device stores but the
installation does not follow; it belongs to no regulation.

### Faults (`faults`)

A **catalogue** (the faults that can occur) and the topic the history is published on. Each block has an `id`,
which `regulations[].faults` names:

```json
{
  "id": "boiler1",
  "device": "boiler1",
  "catalogue": [
    {"code": "<Fxx>", "label": {"en": "<text of the manual>"}, "severity": "fault", "action": {"en": "<action>"}}
  ],
  "history": {"topic": "<base>/bc1/faults"}
}
```

The payload of `history.topic` has at least an array `history`, **most recent first**, whose entries have a `code`
of the catalogue; empty slots are left out. **No bridge publishes this section yet** (see "Open points").

### Groups (`groups`)

`parameters[].group` names the `id` of a group: `{id, label, parent, source}`. A group is typically a menu of the
vendor's manual; `source` says where it comes from (a manual and its page), `parent` nests it in another group. An
`id` is opaque. A client that finds no group for an identifier falls back to the identifier.

## Safety note (normative)

**The descriptor informs clients; the bridge enforces the guards.** The bounds, levels and steps of the descriptor
are there to build an interface and to motivate a proposal; **they are never the safety control**. Validation
(bounds, step, allow-list, read-back after a write, rate limit, confirmation) is done by the bridge, at the write,
whatever a client showed. A client that ignores the bounds of the descriptor cannot write out of bounds for all
that: the bridge refuses.

## Conformance levels

So that "a bridge is finished when its descriptor is complete" can be tested:

| Level | Requirements | What it allows |
|---|---|---|
| **1 — Readable** | `schema`, `bridge`, `languages`, `devices`, `regulations` (with `loop` filled where the loop exists), `parameters` with `name`, `label`, `kind`, `read`, `fields` (a unit on measured values). `write` with `topic`, `key` and `mqtt_level` on every writable parameter. | Drawing the view, reading, writing under the guards of the bridge. |
| **2 — Complete** | Level 1 + bounds (`min`/`max`/`step`) on settings, `group` on every parameter **and `groups[]` with a `label` for every group named**, `programs` and `faults` filled, `risk` on writes, `cadence_s` on every regulation that has a loop, `write_limit` (regulation or bridge) as soon as a parameter is writable. | A complete view; one knows whether the loop can be judged and how many writes are allowed. |
| **3 — Traced** | Level 2 + `vendor_code` on settings, `factory_value` and its source where the manual gives it, provenance (`bridge.commit`, `bridge.sidecar_sha256`, the source of each group, `write.proof`), a dated `status`. | The heating engineer finds every setting in the manual. |

The JSON Schema checks level 1. Levels 2 and 3 need checks a schema expresses badly ("every group named has a
label"); a small tool is to check them and list what is missing.

## How `weishaupt2mqtt` fills it

The bridge builds the descriptor from the metadata of its definitions release (the schema-1 document of
`bridge/metadata`, which is unchanged and has its own numbering), from its configuration and from what the running
bridge accepts to write. Today it describes **one regulation**, the heating circuit of room unit 1 (`fs1`): 51
parameters, 5 programs, 4 groups.

| Schema-1 metadata, or the bridge | Descriptor | Note |
|---|---|---|
| `definitions.version` / `.commit` / `.sidecar_sha256` | `bridge.content_version` / `.commit` / `.sidecar_sha256` | |
| `writes.max_per_hour` of `bridge/info`, the 10 s per register of the write guard | `bridge.write_limit` | the limit in force (option `max_writes_per_hour`). |
| `devices`, `messages[].address` | `devices[]`, `devices[].bus` | `address` of a message is the address of its device, the same for all its messages; the register of a setting is not in the metadata. |
| *(nothing: a table held by the bridge)* | `regulations[].loop`, `.watch` | the metadata knows circuits and menus, not which message is a setpoint. |
| messages of the circuit with a reading class, but program and fault slots | `parameters` | the live values and settings are those of the regulation; the diagnostics belong to none. |
| `messages[].menu` + `menus[<device type>]` | `parameters[].group` + `groups[]` | group `id` is `<device type>/<menu>`: two types of device use the same menu names. |
| a manual's code at the end of a label, `(i35)` | `parameters[].vendor_code` | taken out of the label. |
| `messages[].poll` (`passive`, `cyclic`, `on_demand`) | `read.cadence_s` | 15 s, 60 s, 3600 s by default; a whole number of reading passes. |
| `fields[].values` (raw → name) + `fields[].value_labels` (raw → labels) | `fields[].value_labels` (name → labels) | the state publishes the ebusd name of an entry. |
| `fields[].divisor`, `fields[].absent` | *(not carried)* | the state is scaled and gives `null`; `step` is 1 / divisor for a 16-bit number without a step. |
| `fields[].min/max/step`, else `write.min/max/step` | `fields[].min/max/step` | for a writable setting, those of its write spec. |
| `messages[].write.risk`, `.proof` | `write.risk`, `.proof` | |
| `mqtt_level` (computed at run time) | `write.mqtt_level` | `readonly` when the metadata has write conditions and the bridge has no write spec (ebusd loaded no write definition, or the setting has no range). |
| `messages[].write.above` / `.below` | `write.linked_bounds` | as full keys; only the links the bridge holds the write to. |
| `messages[].write.source`, `.runtime_checksum`, `.open` | *(not carried)* | internal to the bridge. |
| `groups[]` of family `program` | `programs[]` | `writable` as the bridge accepts it; `stored_only` from the group. |
| `groups[]` of the fault families | *(not yet)* | see "Open points". |

It reaches **level 1**. Level 2 lacks the bounds of nine read-only settings, which the definitions do not have.
Level 3 lacks `vendor_code` (the definitions give the range of codes of a menu, in `groups[].source`, not the code
of each setting of `fs1`) and `factory_value`.

## Examples

Both documents below validate the schema; the test suite checks it.

### A heating circuit, as `weishaupt2mqtt` publishes it (trimmed)

Six of the 51 parameters and one of the five programs; `watch` and `parameters` of the regulation are cut down to
them.

```json
{
  "schema": 1,
  "bridge": {
    "name": "weishaupt2mqtt",
    "content_version": "1.3.1",
    "commit": "84fe069",
    "sidecar_sha256": "b09e8dc81abf74a06124b5d67c27108cc921a5b92fbb1fe2f8650e9bb77d3782",
    "write_limit": {"max_per_hour": 30, "min_interval_s": 10}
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
      "loop": {"setpoint": "fs1/RoomNormalTemp", "measured": "fs1/RoomTemp", "actuator": null},
      "cadence_s": 60,
      "watch": ["fs1/RoomSetpointTemp"],
      "parameters": [
        "fs1/PowerDemand",
        "fs1/RoomTemp",
        "fs1/RoomSetpointTemp",
        "fs1/RoomNormalTemp",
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
      "read": {"topic": "weishaupt/fs1/state", "key": "PowerDemand", "cadence_s": 15},
      "fields": [
        {
          "name": "status",
          "type": "UCH",
          "label": {"en": "Request state", "fr": "État de la demande"},
          "kind": "diagnostic"
        },
        {
          "name": "heatdemandtemp",
          "type": "D2C",
          "label": {"en": "Requested flow temperature (sent)", "fr": "Température de départ demandée (envoyée)"},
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
      "read": {"topic": "weishaupt/fs1/state", "key": "RoomTemp", "cadence_s": 60},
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
      "read": {"topic": "weishaupt/fs1/state", "key": "RoomSetpointTemp", "cadence_s": 60},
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
      "read": {"topic": "weishaupt/fs1/state", "key": "RoomNormalTemp", "cadence_s": 3600},
      "write": {
        "topic": "weishaupt/fs1/set",
        "key": "RoomNormalTemp",
        "mqtt_level": "user",
        "risk": "comfort",
        "confirm_required": false,
        "proof": "change-observed",
        "linked_bounds": {"above": "fs1/RoomSetbackTemp"}
      },
      "fields": [{"name": "value", "type": "UIN", "unit": "°C", "min": 16, "max": 35, "step": 0.5}]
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
      "read": {"topic": "weishaupt/fs1/state", "key": "GradientCurve", "cadence_s": 3600},
      "write": {
        "topic": "weishaupt/fs1/installer/set",
        "key": "GradientCurve",
        "mqtt_level": "installer",
        "risk": "regulation",
        "confirm_required": true,
        "proof": "change-observed"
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
      "read": {"topic": "weishaupt/fs1/state", "key": "HolidayTempLevel", "cadence_s": 3600},
      "write": {
        "topic": "weishaupt/fs1/installer/set",
        "key": "HolidayTempLevel",
        "mqtt_level": "installer",
        "risk": "regulation",
        "confirm_required": true,
        "proof": "change-observed"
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
      "writable": true,
      "shared_with": null,
      "stored_only": false,
      "constraints": {"step_minutes": 15, "max_intervals_per_day": 3},
      "read": {"topic": "weishaupt/fs1/program/heating1"},
      "write": {"topic": "weishaupt/fs1/program/heating1/set", "mqtt_level": "user"}
    }
  ]
}
```

### A lean case: a read-only value list, one language

A point of an air handling unit read over Modbus. **No bridge publishes it**: the topics are hypothetical, and the
value list is an excerpt. It shows the format with fewer fields: one language, no `write` (read-only by nature),
no bounds (a value list has none), the vendor's variable name as `vendor_code` and the register in `address`.

```json
{
  "schema": 1,
  "bridge": {"name": "example-modbus-bridge", "content_version": "0.1.0"},
  "languages": ["fr"],
  "devices": [{"id": "ahu", "label": {"fr": "Centrale de traitement d'air"}}],
  "regulations": [
    {
      "id": "ventilation",
      "device": "ahu",
      "kind": "ventilation",
      "label": {"fr": "Centrale de traitement d'air"},
      "loop": {"setpoint": null, "measured": null, "actuator": null},
      "parameters": ["ahu/mode"],
      "programs": [],
      "faults": []
    }
  ],
  "parameters": {
    "ahu/mode": {
      "name": "mode",
      "vendor_code": "A_UnitMode",
      "address": {"table": "input", "register": 396},
      "device": "ahu",
      "regulation": "ventilation",
      "group": "etat",
      "label": {"fr": "Mode"},
      "kind": "state",
      "read": {"topic": "<base>/ahu/state", "key": "mode"},
      "fields": [
        {
          "name": "value",
          "type": "uint16",
          "value_labels": {
            "0": {"fr": "arrêt"},
            "2": {"fr": "petite vitesse"},
            "3": {"fr": "vitesse normale"},
            "4": {"fr": "grande vitesse"}
          }
        }
      ]
    }
  }
}
```

## Bridges that do not publish this format

Not every bridge will publish a descriptor: Zigbee2MQTT keeps its own format. A consumer that reads both keeps a
model of its own and a small adapter per source format; nothing is asked of the other bridge. Field names here are
close to Zigbee2MQTT's `exposes` where that was possible:

| `exposes` (Zigbee2MQTT) | descriptor |
|---|---|
| `property` | `name`, `read.key`, `write.key` |
| `label`, `description` | `label`, `description` (in one language) |
| `unit` | `unit` |
| `value_min` / `value_max` / `value_step` | `min` / `max` / `step` |
| `values` (enum) | `value_labels` |
| `access` (the write flag) | presence of `write` |

`exposes` says whether a setting can be changed, not who may change it: `mqtt_level` is the adapter's to decide.

## What the first bridge changed

The format was drafted before any bridge published it. Publishing it from `weishaupt2mqtt` changed these points:

- **`cadence_s` is a reading period**, not "the period after which a new value is published at the latest": the
  bridge publishes a state again only when a value changed. On the regulation it is the period of the measured
  value; every parameter carries its own.
- **`write_limit` is the limit in force**, an option of the bridge, shared by all its writes; `min_interval_s` is
  per register.
- **The descriptor depends on the installation** and is published again when it changes; it is not a static
  capability of a model of equipment.
- **Three states of a parameter**, not two: writable, `readonly` (proven, closed on this installation), no `write`.
  "No `write` means read-only by nature" could not be kept: the definitions give an unproven setting no write block
  at all.
- **`write.key`** was added, and the shape of the payload written is stated.
- **How a parameter of several fields is read** is stated; a field may have its own `label` and `kind`.
- **`divisor` and `absent` left the field**: they describe the bus, and the state publishes scaled values and
  `null`.
- **`address` is per parameter only**; the address of a device moved to `devices[].bus`.
- **`devices[].label`**, **`groups[].parent`** and **`programs[].stored_only`** were added. A program write may be
  partial.

## Open points

Found on the first bridge, and not solved by version 1:

- **No actuator.** The room unit reports none; the pump and mixer outputs are on the heating modules, another
  device, and the bridge does not read them (their reading class is open in the definitions). `loop.actuator` is
  `null`, and a regulation has one `device` where a real circuit spans two.
- **Two setpoints.** `loop.setpoint` is the setting a user writes (`fs1/RoomNormalTemp`). The setpoint in force
  (normal, setback or frost protection, after the program) is another parameter (`fs1/RoomSetpointTemp`), which is
  the one to draw against the measured value; today it is the first entry of `watch`.
- **Membership.** Nothing in the definitions says which message is the setpoint or the measured value of a loop,
  nor which settings of a circuit belong to its loop: the room unit also carries hot-water settings, summer-time
  dates and a fault log. The bridge holds the loop in a table of its own and takes every live value and setting of
  the circuit. That `fs1` is "heating circuit 1" is an assumption about the installation.
- **The result of a write** (`<circuit>/result` for this bridge) is not in the descriptor.
- **Vendor codes of fields.** A parameter of several fields may have one manual code per field (the boiler
  parameters `P18`, `P30`, `P31`…); `vendor_code` exists on the parameter only.
- **Faults.** No bridge publishes the section. `weishaupt2mqtt` publishes a history and counters for the boilers,
  without a severity per code (warning or fault is told per entry of the history) and without an action text.
- **Programs** have no reading period and no proof in the descriptor.
- **The version of the bridge software** has no field under `bridge`.
