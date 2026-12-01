# MQTT contract — `weishaupt2mqtt`

Specification of the functional MQTT interface exposed by `weishaupt2mqtt` — the single bridge
that bundles `ebusd` (internal, `127.0.0.1:8888`, native ebusd MQTT disabled), the compiled
Weishaupt definitions, `weishaupt-metadata.json`, and all write guards.

Every consumer — the Home Assistant companion (`ha-weishaupt`), automations, scripts, or external
supervision tools — operates the heating installation exclusively through this contract.

## Principles

1. **One interface, one safety boundary.** All reads, writes, guards (global write switch, hourly
   write budget, linked bounds, read-back verification, shared stores, clock broadcast) live in
   `weishaupt2mqtt`. No client talks directly to `ebusd`.
2. **Functional payloads, not raw bus frames.** Values are decoded JSON with absent sensors mapped
   to `null` and invalid memory reads (`firstbyte != 0`) discarded. Weekly programs are exposed
   and written by day, not as raw slot telegrams.
3. **Circuit-keyed topics.** Topics are keyed by ebusd circuit (`ka`, `em1`, `em2`, `em3`, `fs1`,
   `fs2`, `fs3`, `bc1`, `bc2`, `broadcast`) so message names never collide (e.g. `ka/SupplyMaxTemp`
   vs `em1/SupplyMaxTemp`). Device grouping (`manager` → `ka` + `em1`) is published in
   `bridge/metadata`.
4. **Configurable base topic.** Default is `weishaupt` (configurable via `base_topic`). Every
   topic below is prefixed with `<base_topic>/` (shown as `weishaupt/`).
5. **UTF-8 JSON everywhere**, except `bridge/state` which is plain `online` / `offline` (LWT).

## Topic map

| Topic | Direction | Retain | Purpose |
|---|---|---|---|
| `weishaupt/bridge/state` | pub | yes | Availability: `online` while values are being read, `offline` otherwise (also the LWT) |
| `weishaupt/bridge/info` | pub | yes | Bridge health, bus signal, write budget, versions |
| `weishaupt/bridge/metadata` | pub | yes | Schema-1 metadata for the scanned devices (ranges, units, menus, risk classes) |
| `weishaupt/bridge/descriptor` | pub | yes | Regulation descriptor: the control loop of one heating circuit (`fs1`), with where each value is read and written |
| `weishaupt/bridge/config/set` | sub | no | Runtime bridge controls (`writes_enabled`, `sync_clock`, `refresh`) |
| `weishaupt/bridge/result` | pub | no | Result of a `bridge/config/set` command |
| `weishaupt/bridge/journal` | pub | no | Audit event for every write attempt (success, refused, failed) |
| `weishaupt/<circuit>/state` | pub | yes | Latest decoded values of the circuit |
| `weishaupt/<circuit>/program/<program_id>` | pub | yes | Decoded weekly schedule (`1`–`7`) |
| `weishaupt/<circuit>/faults` | pub | yes | Ordered fault history and counters (`bc1`, `bc2`) |
| `weishaupt/<circuit>/set` | sub | no | Write *End user level* settings on `<circuit>` |
| `weishaupt/<circuit>/program/<program_id>/set` | sub | no | Write one or more days of a weekly program (*End user level*) |
| `weishaupt/<circuit>/installer/set` | sub | no | Write *Heating engineer level* settings on `<circuit>` (requires `"confirm": true`) |
| `weishaupt/<circuit>/result` | pub | no | Outcome of any `/set`, `/program/.../set`, or `/installer/set` command |

QoS 1 is recommended for all command (`/set`) and result (`/result`, `/journal`) topics.

---

## Bridge topics

### `weishaupt/bridge/state` (retained)

Plain text. `online` while the bridge is connected to the broker **and values are being read**:
`ebusd` answers, it has a signal on the bus, and the reading loop works. `offline` in every other
case: published by the bridge when one of the three fails (the reason is `health` in
`bridge/info`), and by the broker as MQTT Last Will and Testament (LWT) when the bridge's
connection drops. The bridge publishes `online` again by itself when reading works again.

A loss of the bus is seen at the next question to ebusd about its state (once a minute with the
default intervals), and ebusd itself takes some time to give its signal up.

### `weishaupt/bridge/info` (retained)

Published at startup and whenever any field changes (looked at after each reading pass and every
30 s).

```json
{
  "bridge_version": "0.1.5",
  "definitions_version": "1.3.1",
  "ebusd_version": "26.1.p20261120",
  "run_time_checksum": "present",
  "bus_signal": true,
  "health": {
    "ok": true,
    "reason": null,
    "detail": null,
    "since": "2026-11-24T15:58:10+01:00"
  },
  "circuits": ["bc1", "bc2", "ka", "em1", "em2", "em3", "fs1", "fs2", "fs3"],
  "writes": {
    "enabled": true,
    "installer_enabled": false,
    "allow_stock_ebusd": false,
    "used_last_hour": 2,
    "max_per_hour": 30
  },
  "clock": {
    "writable": true,
    "last_sync": "2026-11-24T16:00:00+01:00",
    "outside_temp": 7.5
  }
}
```

- `bus_signal`: ebusd answers and says it has a signal on the bus.
- `health.ok`: what `bridge/state` shows as `online`. When `false`, `health.reason` is one of:

  | `reason` | Meaning |
  |---|---|
  | `ebusd_unreachable` | ebusd does not answer on its command port |
  | `no_bus_signal` | ebusd runs but hears nothing: adapter not reached, or bus down |
  | `reading_failed` | the last reading pass ended on an error; `health.detail` names the step and the error. The loop goes on and the next pass that works clears it |
  | `reading_stalled` | the reading loop did nothing for five minutes |

  `health.since` is the time of the last change of `reason`.
- `clock.writable`: ebusd loaded the write definition of the date and time broadcast and has
  the address `31`, so a broadcast can be sent (the write switch is `writes.enabled`).
  `clock.last_sync`: the last date and time broadcast the bridge sent (`null`: none since it
  started); `clock.outside_temp`: the outside temperature of the clock master's broadcast it read
  for it.

### `weishaupt/bridge/metadata` (retained)

Publishes the `weishaupt-metadata-<version>.json` document (see `docs/companion-contract.md`,
schema 1), filtered to the devices present on the bus (or the full document plus `present_circuits`
in `bridge/info`). Clients such as `ha-weishaupt` use it to build entities, labels (EN/FR), menus,
linked bounds, `shared_with`, `stored_only` and risk classes without bundling a separate copy.

### `weishaupt/bridge/descriptor` (retained)

A second, smaller document beside `bridge/metadata`: the **regulation descriptor**. Where the
metadata lists every message of the definitions, the descriptor names a *regulation* (a control
loop: setpoint, measured value, actuator) and gives, for each of its parameters, the topic and JSON
key its value is read at and the topic it is written to. A client can draw the view of a regulation
and write a setting from this document alone, without a table of topics of its own.

**Status: first version, one circuit.** The descriptor covers the heating circuit of room unit 1
(`fs1`) only, to prove the format before the other circuits follow. No client reads it yet, and its
fields may still change; `bridge/metadata` is unchanged and stays the reference for the
integration. The two documents have separate numbering: `"schema": 1` here is version 1 of the
descriptor format, unrelated to schema 1 of the metadata. The format is specified in
[`regulation-descriptor.md`](regulation-descriptor.md), with its JSON Schema
[`regulation-descriptor.schema.json`](regulation-descriptor.schema.json); what this bridge puts
in it is described below.

The descriptor informs clients, it is not a safety control: ranges, steps and levels are checked by
the bridge at every write, whatever the document says.

```json
{
  "schema": 1,
  "bridge": {
    "name": "weishaupt2mqtt",
    "content_version": "1.3.1",
    "commit": "84fe069",
    "sidecar_sha256": "b09e…3782",
    "write_limit": {"max_per_hour": 30, "min_interval_s": 10}
  },
  "languages": ["en", "fr"],
  "status": {"menus": "accepted", "labels": "accepted", "values": "accepted", "date": "2026-11-18"},
  "devices": [
    {"id": "room1", "label": {"en": "Room unit 1", "fr": "Commande à distance 1"},
     "bus": {"protocol": "ebus", "circuits": [{"circuit": "fs1", "address": "35"}]}}
  ],
  "regulations": [
    {
      "id": "heating_circuit_1",
      "device": "room1",
      "kind": "heating_circuit",
      "label": {"en": "Heating circuit 1", "fr": "Circuit de chauffage 1"},
      "loop": {"setpoint": "fs1/RoomNormalTemp", "measured": "fs1/RoomTemp", "actuator": null},
      "cadence_s": 60,
      "watch": ["fs1/RoomSetpointTemp", "fs1/SupplyHCSetTemp", "fs1/OutsideTemp"],
      "parameters": ["fs1/PowerDemand", "fs1/RoomTemp", "fs1/RoomNormalTemp", "fs1/GradientCurve", "…"],
      "programs": ["fs1/heating1", "fs1/heating2", "fs1/heating3"],
      "faults": []
    }
  ],
  "groups": [
    {"id": "room/settings", "label": {"en": "Settings", "fr": "Réglage"},
     "source": "room unit and module manual 83277504, menu of parameters P111 to P119, p. 32"}
  ],
  "parameters": {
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

**Regulation.** `loop` names the parameters that draw the loop; a point that does not exist is
`null`. `actuator` is `null` for this circuit: the room unit reports no control element, and the
pump and mixer outputs of the modules are not read by the bridge. The setpoint is the *normal room
temperature* setting; the setpoint in force at the moment (normal, setback or frost protection,
after the program) is `fs1/RoomSetpointTemp`, first entry of `watch`. `parameters` are the live
values and settings of the circuit; its diagnostics (software version, selected entry of the fault
log) are in the document's `parameters` but in no regulation. Which message is a setpoint or a
measured value is not in the definitions: the bridge holds that table itself.

**Keys are opaque.** A key of `parameters` (`fs1/GradientCurve`) is an identifier: read the
circuit and the name from `read`, `write` and `name`, do not split the key.

**Reading a value.** `read.topic` is the retained state topic of the circuit and `read.key` the
key in its JSON object. With one entry in `fields` the value under that key is the value itself;
with several (`fs1/PowerDemand`) it is an object with one entry per field, named by
`fields[].name`. `null` means no value: a sensor that is not fitted, or the replacement value of
the bus. A key is missing from the state as long as its message was never read. Numbers are
already scaled: `step`, where given, is their resolution, and there is no divisor to apply.

**Value lists.** `fields[].value_labels` is keyed by the value as the state publishes it — the
ebusd name of the entry (`"Setback"`), not the raw register value that keys `value_labels` in
`bridge/metadata`. The same name is what a write takes.

**`read.cadence_s`** is the period the reading loop reads the message at, from the intervals of
the configuration: 15 s for what ebusd hears, 60 s for the live values it asks for, 3600 s for
settings. It is a period of reading, not of publication: the state topic is published again only
when a value changed, and a pass also lasts the time of its reads, so the real period is somewhat
longer. `regulations[].cadence_s` is the period of the measured value of the loop; the setpoint, a
setting, is read once an hour (and at once after a write through the bridge).

**Writing a setting.** A parameter with a `write` object is written by publishing
`{"<write.key>": <value>}` to `write.topic`, plus `"confirm": true` when `confirm_required` is
true; the outcome comes on `<circuit>/result` as for any write. `mqtt_level` is:

| `mqtt_level` | Meaning |
|---|---|
| `user` | *End user level*: `write.topic` is `<circuit>/set` |
| `installer` | *Heating engineer level*: `write.topic` is `<circuit>/installer/set`, confirmation required |
| `readonly` | The definitions prove the write, but this bridge refuses it now (`read_only`): ebusd did not load its write definition, or the setting has no range |

A parameter without `write` has no write conditions in the definitions: either it is read-only by
nature or its write was never proven; the definitions do not tell the two apart. `min`, `max` and
`step` of a writable setting are those the bridge enforces. `linked_bounds` names the settings the
bridge reads before the write: the value must stay at or above `above` and at or below `below`.
`bridge.write_limit` is the hourly write limit in force (the bridge option `max_writes_per_hour`,
30 by default, shared by all settings, program slots and the clock broadcast) and the minimum time
between two writes of the same register.

**Programs.** `format: "weekly_intervals"` is the payload of `<circuit>/program/<program_id>`
described below (`days`, `"1"` to `"7"`, lists of `"HH:MM-HH:MM"`), read on `read.topic` and
written on `write.topic`. `write` is present only when `writable` is true. A program with
`stored_only: true` is kept by the device but not followed by the installation; it belongs to no
regulation.

**Groups.** `parameters[].group` names an entry of `groups`: a menu of the manual, with its label
and the page it comes from. `vendor_code` is the code of the manual for one parameter (`i35`,
`P31`), taken out of the label when the definitions carry it there; it is `null` for every
parameter of `fs1`, where the definitions give the range of codes of a menu (`groups[].source`)
but not the code of each setting.

**Publication.** Published at startup and again when it changes, which happens when a circuit
answers the scan after the start (a regulation is described only once its circuit is present, and
write levels depend on the definitions ebusd loaded for it). If the document cannot be built, the
bridge logs the error, clears the retained topic (empty payload) and goes on reading and writing.

### `weishaupt/bridge/config/set` (command)

Accepted keys (one or more per payload, optional `correlation_id`):

```json
{
  "writes_enabled": false,
  "correlation_id": "req-1"
}
```

- `writes_enabled` (`bool`): global write kill-switch for *End user level* writes (persisted by
  the bridge). Turning it off also blocks *Heating engineer level* writes.
- `installer_writes_enabled` (`bool`): separate switch for *Heating engineer level* writes on
  `/installer/set` (`false` by default, persisted by the bridge).
- `sync_clock` (`true`): broadcasts the date and time of the bridge's host at second `00` of the
  next minute, with the outside temperature of the clock master's last broadcast. Needs
  `writes_enabled`, and counts as one write in the hourly budget. The result comes once the
  broadcast is out, up to a minute after the command; commands received meanwhile are handled
  after it. Nothing is sent, and the result is `refused`, when ebusd holds no broadcast of the
  clock master yet (`clock_unknown`), when ebusd's own address is not `31` (`source_not_own`),
  when ebusd has no write definition of the broadcast (`not_writable`), or when the connection to
  ebusd was not free within 2 s of second `00` (`clock_late`: a late broadcast would set the
  installation behind, so it is given up).
- `refresh` (`"<circuit>/<message>"` or `["<circuit>/<message>", ...]`): forces an on-demand
  `read -f` of the listed message(s) and republishes `<circuit>/state`.

Outcome is published on `weishaupt/bridge/result`: `status` (`ok`, `refused` or `error`),
`changed` (the keys that were applied) and, for `sync_clock`, `clock`: the journal entry below.

The bridge option `clock_sync_enabled` sends the same broadcast by itself, one
`clock_sync_interval` (30 minutes) after the start and then at that interval, under the same
conditions; each attempt is an entry of `bridge/journal` with `"periodic": true`.

### `weishaupt/bridge/journal` (non-retained)

Emitted for every write attempt (setting, program, or clock), whether accepted, refused, or failed:

```json
{
  "timestamp": "2026-11-24T16:35:12+01:00",
  "correlation_id": "req-42",
  "kind": "setting",
  "circuit": "fs1",
  "target": "RoomNormalTemp",
  "source": "ff",
  "status": "ok",
  "before": 20.0,
  "requested": 20.5,
  "after": 20.5
}
```

A clock broadcast (`"kind": "clock"`):

```json
{
  "timestamp": "2026-11-24T16:35:12+01:00",
  "correlation_id": "req-44",
  "kind": "clock",
  "circuit": "broadcast",
  "target": "Datetime",
  "source": "31",
  "periodic": false,
  "offset_before": -42.0,
  "requested": "2026-11-24 16:36:00",
  "late": 0.004,
  "status": "ok"
}
```

`requested` is the local date and time the broadcast carries, `late` the seconds after second `00`
at which it was handed to ebusd, `offset_before` the seconds the clock master was ahead of the
bridge's host (absent when it cannot be told: the last broadcast held was the bridge's own, or an
old one). A refused or failed one carries `reason` and `detail` instead of `late`.

---

## Circuit state topics (read)

### `weishaupt/<circuit>/state` (retained)

Flat JSON object keyed by ebusd message name (excluding individual program slot messages, which
are aggregated under `/program/<program_id>`, and raw fault slots, which are aggregated under
`/faults`):

- Single-field message → scalar value (`number`, `string` for value lists, `boolean`, or `null`
  when the sensor is absent / replacement value).
- Multi-field message → nested JSON object keyed by field name (excluding `skip: true` and `IGN`
  fields).
- Memory reads (`50 00`) with `firstbyte != 0` are discarded and never overwrite valid values.
- Includes `"_updated"` (ISO-8601 timestamp of the last update).

Example (`weishaupt/ka/state`):

```json
{
  "OutsideTemp": 7.5,
  "DHWTemp": 54.2,
  "DHWSetpoint": 55.0,
  "BlockingTime": 5,
  "Boiler1Status": {
    "phase": "BurnerInOperation",
    "flame": true,
    "load": 42,
    "supplytemp": 61.5,
    "error": 0
  },
  "_updated": "2026-11-24T16:30:05+01:00"
}
```

### `weishaupt/<circuit>/program/<program_id>` (retained)

Weekly schedule aggregated from the 21 slot registers (3 slots × 7 days, `"1"` = Monday … `"7"` =
Sunday). Each day is an ordered list of `"HH:MM-HH:MM"` intervals (quarter-hour steps; empty list
means off all day).

Example (`weishaupt/fs1/program/heating1`):

```json
{
  "circuit": "fs1",
  "program": "heating1",
  "writable": true,
  "shared_with": null,
  "stored_only": false,
  "days": {
    "1": ["06:30-18:00"],
    "2": ["06:30-18:00"],
    "3": ["06:30-12:00", "14:00-18:00"],
    "4": ["06:30-18:00"],
    "5": ["06:30-18:00"],
    "6": [],
    "7": []
  },
  "_updated": "2026-11-24T16:30:05+01:00"
}
```

For a shared store (e.g. `weishaupt/fs2/program/heating1`), `"writable": false` and
`"shared_with": "fs1/heating1"`.

### `weishaupt/<circuit>/faults` (retained, `bc1` / `bc2`)

Resolved fault history (ordered most-recent first using the boiler's fault pointer) and fault
counters, omitting empty slots.

---

## Write topics (command & result)

Writes are separated by access level so that both the bridge switches and MQTT broker ACLs
(e.g. Mosquitto) can enforce least privilege:

| Level | Weishaupt manual term | Topics | Bridge switch | Payload flag |
|---|---|---|---|---|
| **1 — User** | *End user level* / *Niveau Utilisateur* | `<circuit>/set`, `<circuit>/program/<id>/set` | `writes_enabled` | none |
| **2 — Installer (controllers)** | *Heating engineer level* / *Niveau Installateur* (`ka`, `em`, `fs`) | `<circuit>/installer/set` | `writes_enabled` + `installer_writes_enabled` | `"confirm": true` |
| **3 — Boiler automats** | *Heating engineer level — Parameter level* (`bc1`, `bc2`) | *(none — read-only)* | — | — |

### End user level settings: `weishaupt/<circuit>/set`

Payload: one or more *End user level* `<MessageName>: <value>` pairs, plus optional
`correlation_id`:

```json
{
  "RoomNormalTemp": 20.5,
  "correlation_id": "req-42"
}
```

Sending a *Heating engineer level* setting on `/set` is refused before any bus traffic
(`status: "refused", reason: "installer_topic_required"`).

### Heating engineer level settings: `weishaupt/<circuit>/installer/set`

Payload: one or more *Heating engineer level* `<MessageName>: <value>` pairs (e.g.
`GradientCurve`, `SupplyMaxTemp`, `DeCoupleMinTemp`, cascade and legionella parameters) **with**
`"confirm": true`:

```json
{
  "SupplyMaxTemp": 75.0,
  "confirm": true,
  "correlation_id": "req-43"
}
```

- If `installer_writes_enabled` is `false`, nothing is sent (`status: "refused",
  reason: "installer_writes_disabled"`).
- If `"confirm": true` is omitted, nothing is sent and `result` returns
  `"status": "confirmation_required"` along with `current`, `requested`, `min`, `max`, and `unit`.
- Sending an *End user level* setting on `/installer/set` is refused
  (`status: "refused", reason: "wrong_level_topic"`).
- Boiler automat parameters (`bc1`, `bc2`) are always read-only.

#### Execution sequence per setting

1. **Local checks** (no bus traffic): `writes.enabled` is true; setting exists and is writable
   (not read-only, not `shared_with`, not unmapped); build capability allows it; value is on step
   and within static range / value list; `"confirm": true` present if regulation class.
   The step is the one of the metadata (`step`, else 1 / divisor). A negative divisor `-N` is a
   multiplier: value = register x N, step N, whole numbers; a value off the step is refused as
   `invalid_step` (no new reason), whatever ebusd would do with it.
2. **Pre-read (`read -f`)**: read the target setting and any linked-bound siblings (`write.below` /
   `write.above`). Reject if out of narrowed bounds. If `current == requested`, publish
   `status: "unchanged"` without writing.
3. **Rate limit**: check the hourly write budget (EEPROM wear protection).
4. **Write**: send `write [-s ff] -c <circuit> -h <bytes>` to internal `ebusd` (do not connect
   the vendor service tool while writes are enabled).
5. **Read-back (`read -f`)**: verify the device now holds the requested value. Update
   `<circuit>/state`, publish `<circuit>/result` and `bridge/journal`.

### Weekly programs: `weishaupt/<circuit>/program/<program_id>/set`

Payload: partial or full `days` map (`"1"`–`"7"`), optional `correlation_id`. Days not listed are
left untouched.

```json
{
  "days": {
    "1": ["06:30-18:00"],
    "3": ["06:30-12:00", "14:00-18:00"]
  },
  "correlation_id": "prog-7"
}
```

#### Execution sequence

1. Validate all provided days first (quarter-hour steps, `start < end`, non-overlapping, at most 3
   intervals per day, program writable and not `shared_with`).
2. Read the current slots of the listed days from the device (`read -f`).
3. Compute the minimal diff (only slots whose raw bytes actually change).
4. Check upfront that the number of changed slots fits in the remaining hourly write budget; if
   not, write **nothing** and return `status: "refused", reason: "rate_limit"`.
5. Write each changed slot, read back, republish `<circuit>/program/<program_id>`, and publish
   `<circuit>/result` (with `slots_written`, `slots_unchanged`) and `bridge/journal`.

### Result: `weishaupt/<circuit>/result` (non-retained)

Published for every command received on `/set` or `/program/<program_id>/set`:

```json
{
  "timestamp": "2026-11-24T16:35:12+01:00",
  "correlation_id": "req-43",
  "circuit": "em2",
  "target": "SupplyMaxTemp",
  "status": "confirmation_required",
  "reason": "regulation_setting_requires_confirm",
  "current": 70.0,
  "requested": 75.0,
  "min": 8.0,
  "max": 82.0,
  "unit": "°C"
}
```

Standard `status` values:

| `status` | Meaning |
|---|---|
| `ok` | Written on the bus and verified by read-back |
| `unchanged` | Device already held the requested value; nothing sent |
| `confirmation_required` | Regulation setting sent without `"confirm": true`; nothing sent |
| `refused` | Blocked by a guard before any bus write (`writes_disabled`, `installer_writes_disabled`, `installer_topic_required`, `wrong_level_topic`, `read_only`, `shared_with`, `out_of_range`, `linked_bound`, `invalid_step`, `rate_limit`, `stock_ebusd_not_allowed`, `invalid_payload`) |
| `not_taken` | Sent and acknowledged on the bus, but read-back returned a different value |
| `error` | Bus/ebusd error (no signal, timeout, connection lost), or an error inside the bridge while it handled the command (`reason: "internal_error"`, logged by the bridge) |

---

## How clients use this contract

- **Home Assistant companion (`ha-weishaupt`)**: subscribes to `weishaupt/bridge/#`,
  `weishaupt/+/state`, `weishaupt/+/program/+`, `weishaupt/+/faults`, and `weishaupt/+/result`.
  For *End user level* settings it publishes to `/set`; for *Heating engineer level* settings it
  keeps its two-screen confirmation UI and publishes `{"<Setting>": <value>, "confirm": true}` on
  `/installer/set` once the user confirms.
- **External scripts / automations**:
  - User setpoint (ACL limited to `weishaupt/+/set` and `weishaupt/+/program/+/set`):
    `weishaupt/fs1/set` → `{"RoomNormalTemp": 20.5}`
  - Program update:
    `weishaupt/fs1/program/heating1/set` → `{"days": {"1": ["06:30-18:00"]}}`
  - Installer setting (requires ACL on `weishaupt/+/installer/set` + `installer_writes_enabled`):
    `weishaupt/em2/installer/set` → `{"SupplyMaxTemp": 75.0, "confirm": true}`

---

## Where 0.1.4 differs from this contract

Found by reading the code and by running it without a bus (2026-11-27). The text above is the
intended interface; until one side is changed, clients should expect the following.

- **`bridge/metadata`** is the whole metadata document, not filtered to the devices present, with
  one field added to each message: `"mqtt_level"` (`user`, `installer` or `readonly`). The devices
  present are `"circuits"` in `bridge/info`; there is no `present_circuits`.
- **Clock.** The date and time broadcast is written from the *End user level* switch
  (`writes_enabled`) and without a confirmation, although the definitions class it as a
  *Heating engineer level* setting. This version's broadcast was tested without a bus only.
- **`<circuit>/result`** is also published for `/installer/set`. A payload that is not a JSON
  object gets a short result without `timestamp`, `circuit` or `target`.
- **Refusal reasons** in use beyond the list above: `program_limit` (a program whose changed slots
  do not fit the remaining hourly budget; `rate_limit` is the answer for a single setting),
  `register_interval` (the same register written less than 10 s ago), `read_failed`,
  `linked_unknown`, `source_not_own`, `capability_unknown`, `not_writable`, `clock_unknown`,
  `clock_late`, and the `bad_day_…` family for a malformed day of a program. A message name the
  bridge does not know is refused as `read_only`.
- **Units of `SwitchOnRuntime` (definitions 2.0.0).** `fs1`/`fs2`/`fs3` `SwitchOnRuntime` is in
  minutes (`UIN`, divisor `-15`, 0 to 240, step 15) in `state`, `result` (`before`, `after`, `min`,
  `max`) and `/set`: `45` sets register value 3. With definitions up to 1.6.0 the same field was
  the raw number (0 to 10), so a client must read `step`/`max` from the metadata or the
  `confirmation_required` result rather than assume a range.
- **Polling.** Live values: every 15 s for what ebusd hears, every 60 s for what it asks for.
  Settings and counters: every hour. Programs and the fault memory: from the devices once a day.
  A setting changed on a controller itself therefore shows up to an hour later; `refresh` reads
  it at once.

Up to 0.1.3: `bridge/state` only followed the connection to the broker, `bridge/info` was not
republished when `bus_signal` changed and had no `health`, `sync_clock` failed inside the bridge,
the option `clock_sync_enabled` stopped the reading loop after its first pass, and settings and
counters were read every 5 minutes.
