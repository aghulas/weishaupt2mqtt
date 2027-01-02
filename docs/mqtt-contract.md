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
2. **Functional payloads, not raw bus frames.** Values are decoded JSON with absent sensors (and
   values a device sends for none) mapped to `null` and invalid memory reads (`firstbyte != 0`)
   discarded. Weekly programs are exposed
   and written by day, not as raw slot telegrams.
3. **Circuit-keyed topics.** Topics are keyed by ebusd circuit (`ka`, `em1`, `em2`, `em3`, `fs1`,
   `fs2`, `fs3`, `bc1`, `bc2`, `ob`, `ga12`, `ga315`, `ga216`, `broadcast`…) so message names never collide (e.g. `ka/SupplyMaxTemp`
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
| `weishaupt/bridge/metadata` | pub | yes | Schema-1 metadata for the scanned devices (ranges, units, menus, risk classes); from 0.5.1 the index of its parts |
| `weishaupt/bridge/metadata/<circuit>/<n>` | pub | yes | From 0.5.1: part `n` of the full messages of one circuit (see below) |
| `weishaupt/bridge/descriptor` | pub | yes | Regulation descriptor: the control loops of every device on the bus, with where each value is read and written |
| `weishaupt/bridge/config/set` | sub | no | Runtime bridge controls (`writes_enabled`, `sync_clock`, `refresh`, `report`, `check`) |
| `weishaupt/bridge/result` | pub | no | Result of a `bridge/config/set` command |
| `weishaupt/bridge/journal` | pub | no | Audit event for every write attempt (success, refused, failed) |
| `weishaupt/<circuit>/state` | pub | yes | Latest decoded values of the circuit |
| `weishaupt/<circuit>/program/<program_id>` | pub | yes | Decoded weekly schedule (`1`–`7`) |
| `weishaupt/<circuit>/faults` | pub | yes | Ordered fault history and counters (`bc1`, `bc2`, `ob`) |
| `weishaupt/<circuit>/set` | sub | no | Write *End user level* settings on `<circuit>` |
| `weishaupt/<circuit>/program/<program_id>/set` | sub | no | Write one or more days of a weekly program (*End user level*) |
| `weishaupt/<circuit>/installer/set` | sub | no | Write *Heating engineer level* settings on `<circuit>` (requires `"confirm": true`) |
| `weishaupt/<circuit>/boiler/set` | sub | no | Write one setting of a boiler automat (from 0.8.0; requires `"expected"` and `"confirm": true`) |
| `weishaupt/bridge/boiler_write` | pub | yes | State of the boiler writes: `idle`, `writing` or `blocked` (from 0.8.0) |
| `weishaupt/<circuit>/result` | pub | no | Outcome of any `/set`, `/program/.../set`, `/installer/set` or `/boiler/set` command |

QoS 1 is recommended for all command (`/set`) and result (`/result`, `/journal`) topics.
One exception: a client that waits for the result of a command, and tells it as failed when none comes,
should send the command with QoS 0, and only while it is connected. With QoS 1 an MQTT library can keep a
command the broker has not acknowledged and send it after a reconnection: a write already told as failed
then reaches the bridge late.

Commands (`sub` above) are published **unretained**. A command the broker delivers as retained,
kept from before the bridge's connection, is not carried out: the bridge logs a warning and
clears it from the broker (an empty retained message on its topic), and answers nothing. An empty
message on a command topic is no command and gets no answer.

---

## Bridge topics

### `weishaupt/bridge/state` (retained)

Plain text. `online` while the bridge is connected to the broker **and values are being read**:
`ebusd` answers, it has a signal on the bus, and the reading loop works. `offline` in every other
case: published by the bridge when one of the three fails (the reason is `health` in
`bridge/info`), and by the broker as MQTT Last Will and Testament (LWT) when the bridge's
connection drops. The bridge publishes `online` again by itself when reading works again. From 0.6.9
it also publishes `offline` when it is stopped in order (Ctrl-C).

**Back from `offline` (from 0.6.9).** The bridge first publishes again every `<circuit>/state` it has read, changed or
not, with `_silent` as of that moment, then `bridge/info`, then `online`. The same on a new connection to the broker. When
ebusd is gone again at that moment, the state stays `offline`. Programs and fault memories are published again on a new
connection only.

**Which states still count (from 0.6.9).** Each start of the bridge has an identifier of its own: `run` in `bridge/info`, and
`_run` in every `<circuit>/state` it publishes. The two are only compared for equality.

- They are equal: the bridge holds this state, and its values are as good as its `_silent` says. This is so after a loss of
  ebusd, of the bus signal or of the broker, also when the state came before.
- They differ: the broker kept this state from before the bridge started again, and nobody watches the age of its values. A
  client takes a value a device sends by itself for silent when the present run has not given it 15 minutes after the bridge
  went.

It holds in whatever order the retained topics arrive: a client that connects again may get the states before `bridge/info`
and `bridge/state`. A state may lack a message the bridge has not received since it started: it is treated like one of an
earlier run.

**Whether the bridge is there.** `online` is retained. A broker that is killed sends no last will, and one that keeps its
messages on disk then gives an old `online` again, also when the bridge never comes back. The bridge is there when any
message of it other than `offline` arrives unretained: what the broker kept arrives retained. One such message is enough
until the client loses its own connection, since the broker that passed it on also sends the last will of the bridge. A
client that has none yet can ask: a JSON object on `bridge/config/set` with only a `correlation_id` (QoS 0, unretained)
is answered on `bridge/result` with `status: "ok"`, an empty `changed` and the same `correlation_id`, then with
`bridge/info`. It changes nothing, reads nothing from ebusd or the bus and counts for no write limit. Every version from
0.1.5 answers it. The bridge handles its commands one after another, so the answer can take a minute or more: ask again
rather than conclude at once. This does not hold behind a broker linked to another one, which can pass on what it kept as
if it were new.

A loss of the bus is seen at the next question to ebusd about its state (once a minute with the
default intervals), and ebusd itself takes some time to give its signal up.

### `weishaupt/bridge/info` (retained)

Published at startup and whenever any field changes (looked at after each reading pass and every
30 s).

```json
{
  "bridge_version": "0.2.0",
  "run": "5f0c1d9a7be24c1c8a53e0b9d2f4a617",
  "definitions_version": "3.0.1",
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
  "circuits_waiting": [],
  "boilers_without_definitions": [],
  "module_circuits": [],
  "manager_status": false,
  "mismatched_messages": [],
  "experimental_reads": {"enabled": false, "hypotheses": 23, "listed": 0},
  "install_level_missing": false,
  "writes": {
    "enabled": true,
    "installer_enabled": false,
    "boiler_enabled": false,
    "boiler_blocked": false,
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

- `run` (from 0.6.9): the identifier of this start of the bridge (see `bridge/state`). It stays the same over a loss of
  ebusd or of the broker.
- `definitions_version`: the release of the metadata the bridge reads. The bridge reads 0.6.0 up to, not
  including, 6.0.0 (from 0.7.0; 0.5.0 to 0.6.9: up to 5.0.0; 0.2.0 to 0.4.7: up to 4.0.0; 0.1.12 and earlier
  were made for up to 2.x); another version is logged at start.
- `mismatched_messages` (from 0.7.0): the messages (`<circuit>/<name>`, sorted) ebusd has with other fields than the
  metadata, because the two are not of the same release; `[]` when there are none. ebusd gives values without names, so
  the bridge would take them for others. It leaves such a message out instead:
  - It is not read. Its key is not in `<circuit>/state`, nor its entry in `bridge/metadata` and `bridge/descriptor`. A
    value kept from before is taken out. All the other messages are read as usual.
  - It is not written: a command is refused `read_only`, with the difference in `detail`. A setting held to it is refused
    `linked_unknown`. `refresh` answers `read_failed`.
  - A weekly program with one such slot is left out whole, and its retained topic is cleared. A fault memory is left out
    when all its entries differ.
  - The log names each message with the first value that differs. To correct it, give ebusd and the bridge the same
    release. The bridge looks again every minute, and reads the messages again once they match.

  A field with a former name (`renamed_from`), fields one of the two has more at the end, a hidden field with another
  name, and another number type are no difference. Nor is a message ebusd does not list. The definitions of ebusd are
  compared at start, after ebusd was away, every hour, and when an answer has another number of values than expected.
  That holds for the reads of a write too: a difference found there refuses the command before anything is sent, with
  `read_failed` (the setting or a slot itself) or `linked_unknown` (a setting it is held to).
- `experimental_reads` (from 0.5.0): the hypotheses of the definitions (4.0.0 and later, messages of
  `status: "hypothesis"` whose lines carry the ebusd level `NOT_YET_CONFIRMED`). `enabled`: the option
  `EXPERIMENTAL_READS` (add-on option `experimental_reads`); `hypotheses`: how many the definitions carry
  for the devices on this bus; `listed`: how many of those ebusd lists (only an ebusd granted the level
  does). Off, they are neither read nor published nor described, and left out of `bridge/metadata`. On,
  they are read with the settings (once an hour), published in `<circuit>/state` and named in its
  `_experimental`, described with `experimental`, marked `"experimental": true` (and `mqtt_level`
  `readonly`) in `bridge/metadata`, never written, and read once more in the installation report
  (section `hypotheses`, see "Installation report"). Only those ebusd lists are in `bridge/metadata`
  and the descriptor (from 0.5.1; 0.5.0 put in `bridge/metadata` every hypothesis of the circuits
  present, those of files ebusd did not load too, such as the remote controls' `Fb…` lines beside
  room units FS 2.0).
- `install_level_missing` (from 0.5.0): `true` when the definitions put the ebusd level `install` on
  the write line of installer settings (4.0.0 and later) and ebusd lists none of them while it lists
  other write lines: it was not granted the level (`--accesslevel=install`), and those settings stay
  read only. The add-on's own ebusd is granted it; an external one needs the option. Logged once.
  Judged on the circuits of `circuits`, thus once ebusd has loaded their files. Up to 0.6.6 it could be `true`, and the
  log advise the option, for a bridge started in the few seconds between the files of the first device and of the
  system manager, although ebusd was granted the level.
- `bus_signal`: ebusd answers and says it has a signal on the bus.
- `run_time_checksum`: whether ebusd computes the run-time checksum of a register write (`present`),
  compares it as written (`absent`), or `unknown`. Found without sending anything to the bus, from
  the write definitions ebusd loaded: `unknown` while it has loaded none (its scan of the devices has
  not succeeded yet), asked again each minute until known.
- `circuits`: the circuits the bridge reads, those of the devices whose definitions ebusd loaded.
  A device is there only when ebusd loaded the file of its circuit at its address (`info` names
  it): at `08` ebusd loads upstream's `08..hc` for an automat software the definitions have no file
  of, and no boiler of the metadata is then there, nor waited for.
  `circuits_waiting`: those of the devices ebusd lists on the bus but holds no definitions for yet
  (it answers their reads `ERR: element not found` until its scan of the device succeeds). They are
  not read; each minute the bridge asks ebusd again, and a circuit that becomes readable moves to
  `circuits` and is read in full at once (live values, settings, programs, fault memory).
  From 0.6.7 a circuit counts as held once ebusd lists a read line of it: `ka` waits for the file of the system manager.
  Its status broadcast alone, which ebusd holds from `broadcast.csv` as soon as the first device is loaded, made
  0.6.6 take it too early, with its settings missing and read only.
- A full read cut short (from 0.6.7): when ebusd restarts or stops answering during a full read (the first one after a
  start, that of a circuit just found, the hourly one of the settings, programs and fault memories), the bridge goes on
  with what it had not read once ebusd answers again. The live values and what was published before stay meanwhile.
  - Each circuit is read once ebusd holds its definitions again, looked at after each reading pass
    (`poll_passive_interval`): after a restart of ebusd, when its scan has loaded the file of the device. An hourly
    pass that comes before that, also after a restart the bridge did not notice, leaves the circuit for then.
  - A value ebusd answered for is not asked for again; only the program or fault memory at which ebusd stopped is read
    from its start again. An ebusd that keeps going away is thus never asked for everything again.
  - A setting, program or fault memory at which ebusd stops answering three times is left out until the next hourly
    pass, with a line in the log, and the rest is read.
  - From 0.6.9 a setting or weekly program the bus fails to read (a timeout, an answer cut short) is asked for again in
    the next reading passes, three times in all, then by the next hourly pass. Up to 0.6.8 one failed read left it missing,
    or as old as before, until that pass. That ebusd holds no value, does not know the message, or refuses the value of the
    device is an answer: it is not asked again.
  - Without a signal on the bus when a full read is due, nothing of it is read; it is read once the signal is back.
  - From 0.6.8 the same holds when the signal is lost during a full read, and when ebusd restarted during one without the
    bridge noticing (it waits while an installation report is read): the settings, programs and fault memories not read
    whole stay as published, and are read once there is a signal, or once ebusd has loaded the file of the device. Up to
    0.6.7 a weekly program could be published with the rest of the week empty, and a fault memory with an empty `history`,
    until the next hourly pass.
  - Up to 0.6.6 the settings, programs and fault memories not read yet were missing, or as old as before, until the
    next hourly pass, and an hourly pass before ebusd had loaded its files again published the weekly programs as empty.
- `boilers_without_definitions` (from 0.6.5): the boiler addresses (`08`, `18`, `38`, `78`, `f8`, in lower-case hex,
  sorted) that ebusd lists as slaves and holds no circuit of the definitions for, such as `["18"]`: another make, or
  an automat software the definitions have no file of. The bridge reads nothing there. A fault number of the system
  manager or of a room unit (`ka/ErrorStatus`, `em1/ErrorCode`, `fs1/ErrorCode`…) may then come from that boiler: a
  client must not give it the meaning it has for the boilers of `circuits`.
  - Listed: an address where ebusd named another file only (upstream's `08..hc`), one whose device answered the scan
    and got no file, and one the definitions in use have no circuit for (`f8` before 4.7.0). Any device answering at
    such an address counts, since what it is cannot be told.
  - Not listed: an address ebusd has not scanned yet. It may be a covered boiler: its circuits are in
    `circuits_waiting`, and a client treats the boiler as not known until then all the same. Except where `circuits`
    still holds a circuit read at that address before ebusd restarted: neither key shows it, and that circuit counts
    until the scan has answered.
  - From 0.6.6, an address whose device answered the scan and got no file is listed only when ebusd still has none ten
    seconds later: ebusd identifies a device some seconds before it loads its file, and 0.6.5 named a covered boiler
    for about a minute when it asked in between. The bridge asks again at the first reading pass after those ten
    seconds (within about 25 s by default), or during the pass when it is long, and publishes the change at once; while
    ebusd says that its scan is running, it waits up to a minute. Until then the address counts as not scanned yet, its
    circuits in `circuits_waiting`, also when the bridge has just started. A boiler without definitions is thus listed
    within two minutes of the first look that finds it identified, with the default intervals; later when ebusd stops
    answering meanwhile, which starts the wait anew, or while an installation report is read, which the looks wait for.
    An address listed stays so without a break while ebusd keeps the device identified. The other two cases (another
    file, no circuit in the definitions) are listed at the first look.
  - A covered boiler ebusd first identifies after it has given up its scan (`--scanretries`, some minutes after its
    start) is listed too: ebusd does not load its file any more, until it is restarted or told to `reload`.
  - The circuits of an address where the scan found no file stay in `circuits_waiting` too, as before 0.6.5.
  - `circuits` keeps a circuit until the bridge restarts. When another boiler takes the place of a covered one, its
    address is listed here while the former circuit is still in `circuits`: this key is then the one that holds.
  - Looked at again each minute between reading passes, from what ebusd knows: nothing goes to the bus. A bridge before
    0.6.5 has no key: not known, which is not the same as `[]`.
- `module_circuits` (from 0.6.2): circuits of `circuits` where a heating module answers at the room
  unit's address (definitions 4.5.0: `fs4`, at `1c`; from 0.6.3 and the definitions 4.7.0 also `fs5` to `fs8`,
  at `3c`, `7c`, `fc` and `24`). Such a circuit has a few messages only: the
  others are not in `bridge/metadata`, the descriptor or the state, and it has no program topic: from 0.6.9 the retained
  ones of a room unit that was there before are cleared (an empty retained message), and its values leave the state. A
  room unit there gives `[]`, and every message of the circuit.
- `manager_status` (from 0.4.0): `true` where a system manager and a boiler automat with a status
  of its own (WTC-OB, WTC-A 12.00 / 03.15) are both present and ebusd lists the manager's status
  `ka/Status` (definitions 3.2.0 and later): the bridge reads `ka/Status` and not the automat's
  `Status`. `false` on any other bus, and where ebusd runs files before 3.2.0 (neither is read
  there). See "Who decodes the status broadcast from f1". A bridge before 0.4.0 has no key.
- `health.ok`: what `bridge/state` shows as `online`. When `false`, `health.reason` is one of:

  | `reason` | Meaning |
  |---|---|
  | `ebusd_unreachable` | ebusd does not answer on its command port |
  | `no_bus_signal` | ebusd runs but hears nothing: adapter not reached, or bus down |
  | `reading_failed` | the last reading pass ended on an error; `health.detail` names the step and the error. The loop goes on and the next pass that works clears it |
  | `reading_stalled` | the reading loop did nothing for five minutes (from 0.6.9 not while an installation report is read) |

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

The top-level key `alternates` of the definitions 4.1.0 and later (second paths to established
values, lines at the ebusd level `service`) is not published (from 0.6.0): the bridge neither reads
nor describes those messages, and ebusd is not granted that level. They are never in `messages`.

The definitions 4.7.1 add the key `boiler_code_lists` to the fault numbers of the system manager and the room units: per
type of boiler, the list of `vendor_code_lists` the number is read in. The bridge passes it on as it is; a client applies
it to the boilers of `circuits` and to `boilers_without_definitions` (companion contract, "The list by type of boiler").
A client that carries a metadata file of its own can find in `circuits` one its file does not have (`ga216` with a file
before 4.8.0): it may be a boiler, and the client gives the number no meaning then.

**In parts, from 0.5.1.** A broker closes the connection of a client that sends a packet over its
limit (Mosquitto logs `oversize packet`). The document of the circuits present grew to 1.8 MB with
the definitions 4.0.0 and to 3.1 MB with the experimental reads: 0.5.0 then lost its connection a
second after each reconnection and published nothing (Mosquitto 2.1 takes about 2 MB by default). No
message of the bridge is now over `mqtt_max_payload` (`MQTT_MAX_PAYLOAD`, 1 900 000 bytes by
default; a message over it is logged and not sent: lower it for a broker that takes less, EMQX 1 MB
by default), and the document is cut into retained messages of 256 KiB at most (a quarter of
`mqtt_max_payload` when that is less):

- `weishaupt/bridge/metadata`: every part of the document but the full messages (`definitions`,
  `devices`, `menus`, `groups`, `curves`, `open`…), as before, and `messages` as an **index**: per key
  `circuit`, `name`, `kind`, `mqtt_level`, `experimental` (when set), `fields` reduced to `name`,
  `kind`, `skip`, `guard`, and `part`, the name of the part that holds the full entry. `split` gives
  `generation` (16 hex digits) and `parts`, the names of the parts in order (`bc1/1`, `fs2/1`,
  `fs2/2`…). A client that reads only `mqtt_level`, or the kind of each field, reads this message as
  before.
- `weishaupt/bridge/metadata/<circuit>/<n>` (n from 1): `{"schema": 1, "generation", "circuit",
  "part": n, "parts", "messages"}`, the full schema-1 entries of that part of the circuit's messages.

The whole document is the index with each entry of `messages` replaced by the one of its part, and
`split` taken out. The parts of one document carry the `generation` of its index; the bridge
publishes the parts that changed first, then the index, then clears (empty retained message) the
parts the new index no longer lists. It subscribes to `weishaupt/bridge/metadata/+/+` and clears a part
the broker delivers retained (at subscription) that its index does not list: one of an earlier run.
Its own parts come back to it unretained and are left. A client puts the document together
once it holds every part its index lists with the index's `generation`.

### `weishaupt/bridge/descriptor` (retained)

A second, smaller document beside `bridge/metadata`: the **regulation descriptor**. Where the
metadata lists every message of the definitions, the descriptor names a *regulation* (a control
loop: setpoint, measured value, actuator) and gives, for each of its parameters, where its value is
read and where it is written. A client can draw the view of a regulation and write a setting from
this document alone, without a table of topics of its own.

The format is specified in [`regulation-descriptor.md`](regulation-descriptor.md), with its JSON
Schema [`regulation-descriptor.schema.json`](regulation-descriptor.schema.json) and a trimmed
example of what this bridge builds. This section says what this bridge puts in it.

**Status: first version, published from 0.1.9 on.** The descriptor covers every device whose circuit
answers on the bus: room units, heating modules, system manager, boilers. Nothing of it is proven on a
live installation, no client reads it yet, and its fields may still change; `bridge/metadata` is
unchanged and stays the reference for the integration, which does not subscribe to this topic. The two documents have separate numbering: `"schema": 1` here is
version 1 of the descriptor format, unrelated to schema 1 of the metadata.

The descriptor informs clients, it is not a safety control: ranges, steps and levels are checked by
the bridge at every write, whatever the document says.

**Devices and parameters.** A device is described when one of its circuits answers; its parameters
are the messages the reading loop publishes in `<circuit>/state`, and no other. The slots of the
programs and of the fault memories are not parameters, and neither is the date and time broadcast,
which is written only. The values ebusd hears broadcast are those of the device `system`.

**Regulations.** One per control loop, from a table the bridge holds per type of device (which
value is a setpoint, a measured value or an actuator is not in the definitions). A loop point is a
parameter, or `<Message>#<field>` for one field of a message of several values; `actuators` is a
list of `{role, <point>}`, roles `open`/`close`/`pump`/`modulation`:

| Regulation | `kind` | `setpoint` (in force) | `setpoint_setting` | `measured` | `actuators` |
|---|---|---|---|---|---|
| `heating_circuit_<n>` | `heating_circuit` | `fs<n>/RoomSetpointTemp` | `fs<n>/RoomNormalTemp` | `fs<n>/RoomTemp` | from its module when `room_unit_modules` maps it; else `[]` |
| `module_circuit_<n>` | `heating_circuit` | `em<n>/SupplyHCSetTemp` | `null` | `em<n>/SupplyHCTemp` | pump/open/close → `em<n>/HcMode#…` |
| `manager_circuit` | `heating_circuit` | `em1/HcMode#supplyhcsettemp` | `null` | `em1/HcMode#supplyhctemp` | pump/open/close → `em1/HcMode#…` |
| `cascade` | `cascade` | `ka/HeatDemandTemp` | `null` | `ka/DeCoupleTemp` | modulation → `ka/ModulationStatus` |
| `dhw` | `dhw` | `ka/DHWSetValue` | `ka/DHWSetpoint` | `ka/DHWTemp` | pump → `ka/Boiler<n>Status#dhwpump` |
| `boiler_<n>` | `heat_generator` | `bc<n>/PowerDemand#heatdemandtemp` | `null` | `bc<n>/SupplyTemp` | modulation → `bc<n>/Operation#load` |

The pump and the two mixer outputs of a circuit, the burner load of a boiler, the flow temperature a
boiler is asked for and the hot water pump are each one field of a message of several values, so they
are field points (`em<n>/HcMode`, `bc<n>/Operation`, `bc<n>/PowerDemand`, `ka/Boiler<n>Status`). On a
room unit's circuit the pump and mixer come from its heating module, filled only when
`room_unit_modules` names it. The cascade follows the status and the load the manager reports
(`ka/Boiler1…`, `ka/Boiler2…`), and the flow and return temperatures of every gas boiler of the metadata
that answers (devices of type `boiler`: `bc1` to `bc4` from the definitions 3.3.0; before 0.4.2, `bc1`
and `bc2` only). `parameters` of a regulation are the live values, states and settings
of its loop; counters and diagnostics are in the document's `parameters` but in no regulation. A
value shown under two circuits carries `same_as` (`em1/RoomNormalTemp` ↔ `ka/RoomNormalTemp`); a
setting kept by another device carries `shared_with` and is `read_only` here.

Which heating module drives the circuit of a room unit is a fact of the installation, not of the
definitions: the bridge takes it from its option `room_unit_modules` (`fs2=em2,fs3=em3`; empty by
default). The heating circuit of that room unit then also follows the flow temperature and the
exchange of the module. The option changes the descriptor only.

**Reading a value.** Every `key` is a JSON Pointer (RFC 6901) into the payload of its topic.
`read.topic` is the retained state topic of the circuit and `read.key` is `/<MessageName>`. With
one entry in `fields` the value there is the value itself; with several (`ka/Boiler1Status`) each
field has its own `key`, `/Boiler1Status/load`, its label and its kind. A client that flattens a
state into dotted keys finds the same value at `Boiler1Status.load`: the pointer without its leading
`/`, the others turned into dots (no message or field name has a dot). `null` means no value: a sensor that is not fitted,
a value the device sent for none, or the replacement value of the bus. A pointer that leads nowhere means the message was never read.
Numbers are already scaled: `step`, where given, is their resolution, and there is no divisor to
apply. `fields[].value_labels` is keyed by the value as the state publishes it — the ebusd name of
the entry (`"Setback"`), not the raw register value that keys `value_labels` in `bridge/metadata`.

**`read.cadence_s` and `read.max_age_s`.** `cadence_s` is the period the reading loop reads the
message at, from the intervals of the configuration: 15 s for what ebusd hears, 60 s for the live
values it asks for, 3600 s for settings and programs. It is a period of reading, not of
publication: the state topic is published again only when a value changed (and once when the bridge
is back from `offline`), and a pass also lasts the time of its reads. `max_age_s` is the age up to which a read takes the value ebusd holds
instead of asking the device: 3600 s for what it heard, 60 s for live values, 3600 s for settings,
a day for programs. A setting changed on the controller itself shows at the next read that asks
the device, at worst `cadence_s + max_age_s` later; `refresh` reads it at once. The state carries the time of the last change of a circuit
(`_updated`), not the time each value was read, and a read that fails leaves the former value.

**Writing a setting.** `write_state` says whether a setting can be written, in principle, on this
installation:

| `write_state` | Meaning for this bridge |
|---|---|
| `open` | The definitions prove the write and ebusd loaded its write definition: the bridge accepts it on `write.topic`. |
| `closed_here` | The definitions prove the write, but the bridge refuses it on this installation: ebusd did not load its write definition, the setting has no range (`read_only`), a heating module answers in place of the room unit (`no_room_unit`), or ebusd does not compute the run-time checksum and `allow_stock_ebusd` is off (`stock_ebusd_not_allowed`). `write` is the binding it would take. |
| `unknown` | A setting without write conditions in the definitions: read-only by nature or never proven, they do not say. No `write`. Every setting of a boiler is one, also the one written on `<circuit>/boiler/set`, which `boiler_write` in `bridge/metadata` announces. |
| `read_only` | A setting the device reads from the store of another one (`shared_with` in the metadata): it is changed there. No `write`. |

A value that is not a setting has no `write_state`. An open setting is written by publishing an
object with the value at `write.key` (`{"RoomNormalTemp": 20.5}` for `/RoomNormalTemp`) to
`write.topic`, plus `"confirm": true` when `confirm_required` is true; the outcome comes on
`write.result_topic` (`<circuit>/result`). `mqtt_level` is `user` (`<circuit>/set`) or `installer`
(`<circuit>/installer/set`, confirmation required), and `bridge.access_levels` is `enforced`: a
write on the topic of the other level is refused. `min`, `max` and `step` of an open setting are
those the bridge enforces. `linked_bounds` names the settings the bridge reads before the write:
the value must stay at or above `above` and at or below `below`.

**The moment.** The descriptor does not change when a write switch is turned.
`bridge.write_switches` points at the values of `bridge/info` that tell whether writes are accepted
now: `/writes/enabled` for user writes, that one and `/writes/installer_enabled` for installer
writes. `bridge.write_limit` is the hourly write limit in force (the bridge option
`max_writes_per_hour`, 30 by default, shared by all settings, program slots and the clock
broadcast) and the least time between two writes of the same register; `write.target` is that
register.

**Programs.** `format: "weekly_intervals"` is the payload of `<circuit>/program/<program_id>`
described below (`days`, `"1"` to `"7"`, lists of `"HH:MM-HH:MM"`), read on `read.topic` and
written on `write.topic`. A program has a `write_state` as a setting has: `open` when ebusd loaded
the write definitions of its 21 slots and can send them, `closed_here` when the definitions prove
the slots and the bridge refuses the write all the same, `read_only` for a program kept by another
device (`shared_with`). The descriptor has no `writable`: that boolean stays in the payload of the
program topic, unchanged. A program with `stored_only: true` is kept by the device but not followed
by the installation; it belongs to no regulation, and the bridge accepts to write it when its
slots are open. These are the hot water and circulation programs of a room unit (`dhw_stored`,
`circulation_stored`) beside a system manager, which follows its own. Without a system manager they are
`stored_only: false` and belong to the room unit's heating circuit: such a unit can handle the hot water itself. From
0.6.9 the descriptor and the program topic say the same, and both follow a system manager found later. A manager counts
from when ebusd lists its address, 15. A solar controller WRSol answers there too: it does not count once ebusd has
scanned it once, also when the definitions have no file for its software and `ka` stays in `circuits_waiting`.
Up to 0.6.8 the program topic always said `false`, and the descriptor `true` even without a manager.
`stored_only` of the groups in `bridge/metadata` is that of the definitions, which do not make the
difference. The heating programs of a room unit are those of its heating circuit; the hot water
and circulation programs the manager keeps (`em1/dhw`, `em1/circulation`) are those of `dhw`.

**Faults.** Each boiler has a block of `faults`, named by its regulation's `faults`:
`{id, device, catalogue_ref, history}`. `history.topic` is the boiler's `<circuit>/faults`, whose
entries carry a code (`F<n>` / `W<n>`); `catalogue_ref` names an entry of `fault_catalogues`, a list
of `{code, label}` shared by the gas boilers. The oil boiler (`ob`, definitions 2.4.0 and later) has
a `catalogue` of its own in its block instead, `[]` while the definitions carry no list of its codes
(its codes are not those of the WTC-GB). There is no `active` block: the bridge publishes no live
fault state. The fault counters of a boiler stay parameters, read in `<circuit>/state`.

**Groups and codes.** `parameters[].group` names an entry of `groups`: a menu of the manual, with
its label and the page it comes from. `vendor_codes` is a list of the codes of the manuals for one
parameter or one field (`i35`, `P31`), each `{code, source}`: those the metadata lists (definitions
1.4.1 and later), else the one written at the end of a label, which is taken out of it and has no
source. It is `[]` where the definitions give none: with the definitions 1.3.1, everywhere but on the
boilers.

**Publication.** Published at startup and again when its structure changes, which happens when a
circuit answers the scan after the start (a regulation is described only once its circuit is
present, and the write state of a setting depends on the definitions ebusd loaded for it). If the
document cannot be built, the bridge logs the error, clears the retained topic (empty payload) and
goes on reading and writing.

### `weishaupt/bridge/config/set` (command)

Accepted keys (one or more per payload, optional `correlation_id`):

```json
{
  "writes_enabled": false,
  "correlation_id": "req-1"
}
```

- `writes_enabled` (`bool`): global write kill-switch for *End user level* writes. Turning it off
  also blocks *Heating engineer level* writes.
- `installer_writes_enabled` (`bool`): separate switch for *Heating engineer level* writes on
  `/installer/set` (`false` by default).
- `boiler_writes_enabled` (`false` only) and `boiler_unblock` (`true`), from 0.8.0: see "Settings of a boiler".
- Neither switch is kept over a restart: at each start both take the value of their option
  (`writes_enabled`, `installer_writes_enabled`, `false` by default), whatever was sent here before.
- `sync_clock` (`true`): broadcasts the date and time of the bridge's host at second `00` of the
  next minute, with the outside temperature of the clock master's last broadcast. Needs
  `writes_enabled` only, without a confirmation, although the definitions class the clock as a *Heating
  engineer level* setting, and counts as one write in the hourly budget. The result comes once the
  broadcast is out, up to a minute after the command; commands received meanwhile are handled
  after it. Nothing is sent, and the result is `refused`, when ebusd holds no broadcast of the
  clock master yet (`clock_unknown`), when ebusd's own address is not `31` (`source_not_own`),
  when ebusd has no write definition of the broadcast (`not_writable`), or when the connection to
  ebusd was not free within 2 s of second `00` (`clock_late`: a late broadcast would set the
  installation behind, so it is given up).
- none of them: answered `ok`, nothing done (see "Whether the bridge is there" under `bridge/state`).
- `refresh` (`"<circuit>/<message>"` or `["<circuit>/<message>", ...]`): forces an on-demand
  `read -f` of the listed message(s) and republishes `<circuit>/state`. From 0.6.9 a slot of a weekly
  program republishes `<circuit>/program/<program_id>`, and an entry of the fault memory
  `<circuit>/faults`; before, its raw value was put into `<circuit>/state`. A message the devices send
  by themselves (passive: boiler status, heat demand…) cannot be asked for: from 0.6.9 the last one
  ebusd heard is taken, at once rather than at the next reading pass; before, `refresh` of one always
  failed (`read_failed`). A message is read as the
  reading loop reads it: by its former name, or from the broadcast it was decoded as, when ebusd
  runs older definitions than the metadata. `changed.refreshed` lists the messages read (by their
  names of now); each item that was not read is in `not_refreshed`, as `{"item": <as sent>,
  "reason": …, "detail": …}`, with `reason` `invalid_payload` (not `"<circuit>/<message>"`),
  `unknown_message` (not a message of the metadata) or `read_failed` (ebusd or the device gave no
  valid value). `not_refreshed` is absent when every item was read.

- `report` (`true`, alone with an optional `correlation_id`): reads the installation report's fixed
  list once (`src/weishaupt2mqtt/report_core.py`, the same file as the companion's): read requests only
  (`07 04`, `50 22`, `50 00` in a read area, `50 03` display slots, `09 00` / `09 02`), to the devices
  of the scan each one is for, one every 2 s, 225 at most (201 on the largest installation the list
  targets: five boilers, a WRSol, eight room units, eight heating modules; past the cap, the device with the longest
  list gives up its last requests first). From 0.6.9 this is list 3: the boilers at `38`, `78` and `f8`, the room units
  or heating modules at `1c`, `3c`, `7c`, `fc` and `24`, and the modules at `54` to `57` are asked too, with the same
  requests as the others of their kind; list 2 (120 at most, 99 planned) asked them for their identification only. A request ebusd has a definition of is read
  through it (`read -f`, then the bytes of that telegram from `find -e -h -vvv`); any other goes out as
  `hex`, which the internal ebusd takes only with the add-on option `report_raw_reads` (it then starts
  with `--enablehex`; off by default). Nothing of the request but `true` is used: no bytes can be
  given. The read takes two to four minutes in the background on most installations, up to eight on the largest,
  and longer with the experimental reads on (below), 2 s for each: about twenty minutes when the largest has them all. A
  client must wait that long (the integration 2.15.0 waits ten minutes, 2.16.0 twenty-five, then says that the bridge did
  not answer). The answer is up to 70 kB, 750 kB with the experimental reads: over `mqtt_max_payload` it is not
  published. The reading loop waits meanwhile; from 0.6.9 `bridge/state` stays `online` while it does (before, a report of
  more than five minutes gave `reading_stalled`). When ebusd does not answer five requests in a row, or has no signal on
  the bus for five in a row, the report ends with `status: "error"`, `reason: "report_failed"`, and `bridge/state` turns
  `offline` as usual (from 0.6.9). Otherwise `bridge/result` carries
  `report`: `list_version`, `list_fingerprint` (a hash of the list, from list 2 on: the companion
  compares it with its own copy's: an integration with another list takes the report all the same, and its issue
  summary says that the two lists differ), `raw_reads` (`enabled`, `disabled` or `not needed`), `planned`, `sent`,
  `not_sent_over_cap` (`<address>:<id>` of each request left out), `devices` (the scan) and `requests` (per request: `id`, `label`, `address`,
  `telegram`, `via` `definition` or `hex`, `definition`, `sent`, `answer` = the slave's bytes `NN data`,
  `decoded`, `error`, `at`). Refused with `invalid_payload` for anything but `true` or with other keys,
  and `report_running` while one is being read. Bridges before 0.3.0 ignore the key.

  From 0.5.0, with definitions that carry hypotheses (4.0.0 and later), `report` has a section
  `hypotheses`, apart from the fixed list (report_core.py, the list and its fingerprint are
  unchanged). With the experimental reads off: `{"experimental_reads": false, "level":
  "NOT_YET_CONFIRMED", "available": [ids of the hypotheses for the devices on this bus]}`. On: after
  the list, each hypothesis of a device on the bus is read once through its loaded definition
  (`read -f`, then the bytes from `find -e -h -vvv`; a `50 22` register read, from 0.6.0 also of two
  registers in one telegram (definitions 4.1.0, h436 to h438), a `09 02` service read or a
  `50 00` memory read of the boiler automat, never `hex`), and the section has `experimental_reads` `true`, `level`, `label`, `versions`
  (`bridge`, `addon` when the add-on runs it, `definitions`, `ebusd`), `planned`, `read`, `answered`,
  `entries` (per hypothesis: `id` `h001`…, `key`, `address`, `device` = `manufacturer`, `ident`,
  `software`, `hardware` as ebusd's scan gives them, `register` or `memory` (`area`, `address`, `length`,
  `mask`, from 4.0.0 for the memory reads), `claim`, `expect`, `compare` = what
  to compare on the panel, `telegram`, `sent`, `answer`, `decoded`, `error`, `at`, and `panel`
  `null`, for the owner's reading), `issue_text` (one line per hypothesis read, `- h001 ka/OperatingMode @15: Standby
  [020b00]; panel <what>: ?`, long values and hints cut, the whole of them in the report) and `issue_url`, a link to a new issue of the installation-report form of
  aghulas/weishaupt-ebus with the field *Values on the displays* filled in with `issue_text` (6 000
  characters at most, shortened past that). Nothing is sent to GitHub: the owner opens the link,
  replaces each `?` by the panel's value and attaches the report. Nothing in the section names a
  site: no ebusd host, no name, no serial number.

- `check` (a list of 1 to 10 `"<circuit>/<message>"`, alone with an optional `correlation_id`; known to a bridge whose
  `bridge/info` has `field_checks` `true`): reads these messages now, twice, 5 s between the two rounds and 2 s between two requests,
  in place of the reading loop, to compare a value with the display. Names of messages the bridge reads on request, never bytes; a
  hypothesis only with the experimental reads on. `bridge/result` then carries `check`: `versions` (as in `hypotheses` above) and
  `entries`, per message `key`, `address`, `device` (`manufacturer`, `ident`, `software`, `hardware`), `telegram`, `error` (it was not
  sent) and `reads`, each with `at`, `decoded` (as ebusd gives it), `answer` = the slave's bytes, `error`. Refused with
  `invalid_payload`, `report_running` (an installation report or another check is being read) or `boiler_write_running`; `check_failed`
  when ebusd is lost meanwhile. The states are not published anew for it.

Outcome is published on `weishaupt/bridge/result`: `status` (`ok`, `refused` or `error`),
`changed` (the keys that were applied), for `refresh`, `not_refreshed` (above), and, for
`sync_clock`, `clock`: the journal entry below.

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
old one). With a clock master that sends no second (a WCM-FS), it is counted from second `00`,
exact to the minute only. A refused or failed one carries `reason` and `detail` instead of `late`.

An entry is sent once: one that the bridge cannot send because its MQTT connection fails is lost, as is the `result` of the
command. The value written is in `<circuit>/state` after the reconnection when the bridge had read it back before.

**A write sent and not confirmed** (result `error` or `not_taken`, or the MQTT connection lost before the read-back): the
device may hold the new value or the former one. From 0.6.9 the bridge asks the device again in the next reading passes,
three times at most, then once an hour, and publishes what it holds in `<circuit>/state` or
`<circuit>/program/<program_id>`. It never sends the write again. Up to 0.6.8 the topic showed the value of before, up to
two hours for a setting and a day for a weekly program.

---

## Circuit state topics (read)

`<circuit>/state`, `<circuit>/program/<program_id>` and `<circuit>/faults` are published when their content changed and,
from 0.6.8, once more on each new connection of the bridge to the broker, as last read, with the `_updated` of then: a
change made while the connection failed is not lost, and a broker that kept no retained message gets them back. Up to
0.6.7 a program, setting or fault memory not sent when the connection failed was published only once it changed again.

### `weishaupt/<circuit>/state` (retained)

Flat JSON object keyed by ebusd message name (excluding individual program slot messages, which
are aggregated under `/program/<program_id>`, and raw fault slots, which are aggregated under
`/faults`):

- Single-field message → scalar value (`number`, `string` for value lists, or `null`
  when the sensor is absent / replacement value). A value list is published by the ebusd name of the value
  (`"BurnerInOperation"`), a state of one bit too (`"on"`, `"off"`): never as a boolean. Up to 0.6.4 the key was missing until a value had been read once
  since the bridge started.
- `null` for a number the metadata marks as no value, on any field that carries the key:
  - `absent`: the value equals it, the number a device sends when the sensor is not fitted
    (-40.0 on the boilers, -100.0 on the system manager and the heating modules, and with the definitions 4.10.1 on
    the room units: `RoomTemp`, `OutsideTemp`). From 2027.1.0 also `OutsideWeightedTemp` of the room units, which the
    metadata marks from the definitions 4.11.0: with older ones the bridge does;
  - `absent_below` (definitions 3.0.2 and later): the value is strictly below it, a number the
    device sends for none that varies from telegram to telegram. A value equal to the threshold
    is a reading. First case: `roomtemp` of `HcMode` (`em1`–`em3`), -50.0: a room unit that
    sends no room temperature puts about -100 there (-99.3 to -99.9 seen). With the definitions 4.10.1 also
    `dhwtemp` in the fault history of an oil boiler, -39: -60, -50 and -40 stand for no value there.

  `absent` is checked first, then `absent_below`. With metadata that has no `absent_below`
  (before 3.0.2) such a value is published as the number.
- `LegionellaStartTime` is a time as text (`"22:00"`). Up to 0.6.8 midnight was published as `"-:-"`, the answer of
  ebusd; from 0.6.9 as `"00:00"`.
- Multi-field message → nested JSON object keyed by the field names of the definitions (excluding `skip: true` and `IGN`
  fields).
- Memory reads (`50 00`) with `firstbyte != 0` are discarded and never overwrite valid values. From 0.6.9 the device is
  asked once more at once: ebusd would hold the discarded answer for an hour.
- From 0.6.4, values a device sends while it starts are held back, the last good ones staying, until the first
  reading after three minutes: a status without operating phase, and the live values of a room unit that had an
  outside temperature and answers none, or whose read of it fails, until it has answered one in two passes in a row.
  From 2027.1.0 a unit counts as having had one also when the retained `<circuit>/state` of an earlier run holds one: its live
  values are then missing after a start of the bridge until they are taken. 0 for a setpoint is a number, never `null`.
  A `refresh` of them meanwhile is answered `read_failed`.
- Includes `"_updated"` (ISO-8601 timestamp of the last update).
- From 0.6.9 `"_run"`: the `run` of `bridge/info` at the time of publication. Another one than in `bridge/info` now: the state
  is from before the bridge started again (see `bridge/state`).
- **How often it is read.** Live values: every 15 s for what ebusd hears, every 60 s for what it asks for. Settings and
  counters: every hour. Weekly programs and the fault memory: from the devices once a day, the fault memory also
  after a new fault (see its "Age"). A setting changed on a
  controller itself therefore shows up to an hour later, two at worst; `refresh` reads it at once.
- From 0.6.9 `"_silent"`, on a circuit with messages the devices send by themselves (passive): the names of those not
  received for more than 15 minutes, each with the time the last one arrived, to one reading pass. That is at the earliest
  the start of the bridge: a message ebusd holds from before may be older, and the 15 minutes start again then. A time
  without MQTT, ebusd or signal does not start them again: what ebusd received meanwhile counts from when it came, by the
  times ebusd gives. `{}` while all of them come. Their last values
  stay published: a client shows them as old. The devices send them every 10 to 30 s. A boiler sends its load
  (`Boiler1Power` and so on) only while heat is asked of it: it is named with the status of that boiler, never alone.
  The cause does not matter: a device switched off, or a bus without a signal. `broadcast/Datetime`, read once an hour,
  is not concerned. Absent when ebusd does not give the time of receipt, and before 0.6.9: nothing is known then.
- From 0.6.9 `"_phase_fault"`: `{"Boiler1Status": 36}`, the messages whose operating phase is at the moment the number of a
  warning or a fault. A boiler puts it in place of the phase, with a bit that is the field `error` on a WTC-GB and is
  not published on a WTC-A (`Status` of `ga12` and `ga315`). Without that bit a number of 11 or more is a phase without a
  name, and is not listed. Absent until the first one, `{}` once it is over. The value of the phase itself stays the
  number, as before. Not for `ob/Status`, whose field of that bit is `cutoff`.
- A client that does not know a key starting with `_` ignores it.
- From 0.5.0, with the experimental reads on, `"_experimental"`: the names of the values of the
  circuit whose meaning is a hypothesis (`status: "hypothesis"` in the metadata). Not established:
  shown apart, never as a setting one can change.
- Published when a value changed, and from 0.6.9 when the bridge is back from `offline` (see `bridge/state`): the same
  values may come again, `"_updated"` then stays as it was. A device whose reads fail keeps the state retained before:
  nothing replaces it.
- A state an earlier run left retained, which the bridge has not published on this connection yet,
  is republished at once without the keys under a name the metadata no longer gives them: a
  message or a field a release renamed (`renamed_from`), the four fields of `ka/Status` that
  `broadcast/KaStatus` named otherwise (`flame`, `dhwpump`, `supplytemp`, `supplysettemp`), and
  `broadcast/KaStatus` where `ka/Status` or `ob/Status` takes it over (looked at again when a
  device becomes readable late). Every other key stays, a message the metadata no longer knows
  included. For this the bridge subscribes to `weishaupt/+/state` too; it never answers there, and
  leaves alone a state it published itself. Without read access to these topics nothing is taken
  out, and nothing else changes.
- Keys and field names are those of the metadata the bridge reads. A message or a field a release
  renamed (`renamed_from`) is published under its name of now only.

Example (`weishaupt/ka/state`, some of its values):

```json
{
  "OutsideTemp": 7.5,
  "DHWTemp": 54.2,
  "DHWSetpoint": 55.0,
  "BlockingTime": 5,
  "Boiler1Status": {
    "operatingphase": "BurnerInOperation",
    "flame": "on",
    "error": "off",
    "load": 42,
    "supplytemp": 61.5
  },
  "_updated": "2026-11-24T16:30:05+01:00"
}
```

#### With the definitions 3.0.0 and later

| Topic | Definitions 2.x | Definitions 3.x |
|---|---|---|
| `fs1`–`fs3/state` | `HolidayStartThird`, `HolidayEndThird` | `HolidayStartYear`, `HolidayEndYear` (same values, `renamed_from`) |
| `fs1`–`fs3/state` | `ControlVariation`: a number, 0 to 3 | `ControlVariation`: `"ConstantFlow"`, `"Outside"`, `"OutsideAndRoom"` or `"Room"` |
| `ka/state` | — | `Status`, under a system manager: the status the manager broadcasts (below) |
| `broadcast/state`, `ka/state` | `fan`, `burnerstatus` in `KaStatus`, `Boiler1Status`, `Boiler2Status` | `powerrequested`, `powerrequesttaken` (same bits, `renamed_from`; also in `ka/Status`) |
| `ob/state` | — | `Status`, on an oil boiler WTC-OB (below) |
| `broadcast/state` | `KaStatus` | `KaStatus` only where neither `ka` nor `ob` is on the bus; else it is not read, and a `KaStatus` retained by an earlier run is taken out of `broadcast/state` |

From the definitions 3.0.0 ebusd decodes the status broadcast (`50 0a`) as a message of the device
that sends it, and leaves `broadcast/KaStatus` empty on that installation. A gas boiler without a
system manager keeps `broadcast/KaStatus`, fields as before.

- **`ka/Status`** has the fields of `KaStatus`, four of them named for what the manager sends:
  `flame` → `boilerdemand` (the manager asks a boiler for power), `dhwpump` → `dhwload` (hot-water
  load of the manager), `supplytemp` → `decoupletemp` (sensor B22), `supplysettemp` →
  `heatdemandtemp` (heat demand of the circuits). No `renamed_from` says this (`KaStatus` stays for
  a boiler alone): the bridge holds it. With an ebusd still on definitions 2.x (external ebusd),
  which knows no `ka/Status`, the bridge reads the manager's status where that ebusd puts it,
  `broadcast/KaStatus`, and publishes it as `ka/Status` under these names.
- **`ob/Status`**: `operatingphase` from the oil automat's list (`BurnerOff`, `StandbyCheckFan`,
  `OilPreheating`, `PrepurgePreignition`, `SafetyTime`, `PostIgnition`, `FlameStabilisation`,
  `ControlRelease`, `PostPurge`, `ForcedVenting`, `Cutoff`), `flame`, `solenoidvalve1`,
  `solenoidvalve2`, `cutoff`, `heatingrelease`, `diverterheating`, `diverterdhw` (`on`/`off`),
  `load`, `supplytemp`, `fluegastemp`, `dhwtemp`, `outsidetemp`, `outsideweightedtemp`,
  `supplysettemp`, and `status1`. With an ebusd on 2.x the bridge reads nothing for it: that
  ebusd would decode the oil phases with the gas automat's names. Nor does it read
  `broadcast/KaStatus` there (a retained one is taken out): an oil boiler then has no status at
  all until ebusd is updated, where 0.1.12 published `KaStatus` under the gas automat's names.
- **The renamed status bits.** `fan` is `powerrequested` (bit 0x20) and `burnerstatus` is
  `powerrequesttaken` (bit 0x02) in `broadcast/KaStatus`, `ka/Boiler1Status` and
  `ka/Boiler2Status` (`renamed_from`), and in `ka/Status`. They are published under the new names
  only; an ebusd still on definitions 2.x, which has the former names, is read by position.

Example (`weishaupt/ka/state`, definitions 3.0.0, values of the fixtures):

```json
{
  "Status": {
    "status1": 1, "operatingphase": "BurnerOff", "boilerdemand": "off", "gasvalve1": "off",
    "gasvalve2": "off", "pump": "on", "error": "off", "manualstartup": "off",
    "powerrequesttaken": "off", "service": "off", "powerrequested": "off", "circpump": "off",
    "dhwload": "off",
    "load": null, "decoupletemp": 40, "fluegastemp": null, "dhwtemp": 25.5,
    "outsidetemp": 11.0, "outsideweightedtemp": 12.801, "heatdemandtemp": 36
  },
  "_updated": "2026-12-15T21:30:05+01:00"
}
```

#### With the definitions 3.1 and later

Byte 6 of the boiler status, `fluegastemp` up to 3.0.2, is `storagetemp` from 3.1: a storage tank
temperature in half degrees (°C, `null` when the boiler sends `ff`, which it does where no tank
sensor is fitted). It never carried the flue gas.

| Topic | Definitions 3.0.x | Definitions 3.1 |
|---|---|---|
| `ka/state` (`Status`, `Boiler1Status`, `Boiler2Status`), `broadcast/state` (`KaStatus`), `ob/state` (`Status`) | `fluegastemp`, whole degrees | `storagetemp`, half degrees |

- **No `renamed_from`**, on purpose: the value is not the flue gas, so a client retires what it
  showed of `fluegastemp` rather than carrying it over. The bridge holds no table for it either.
- **The flue gas of the boilers** keeps its name: `fluegastemp` of `Temperatures` on
  `bc1/state` and `bc2/state` (info value i31), and of the fault memory on `<circuit>/faults`.
- **A retained state of a run on 3.0.x** holding `fluegastemp` is not taken out at the start
  (it is no former name): the circuit's first state replaces it whole, without the key. A device
  whose reads fail keeps it, as it keeps any key the metadata no longer gives.
- **An ebusd still on 3.0.x with metadata 3.1** (external ebusd) has the same message names: the
  bridge reads by position and publishes byte 6, decoded in whole degrees, as `storagetemp`,
  twice the value. Update ebusd's definitions with the metadata.

**`DeCoupleMaxTemp` of the system manager is a setting** from 3.1.0, read-only before: 8 to 78 °C
in steps of 0.5, heating engineer level (`ka/installer/set`, `"confirm": true`), described with
its range and step in `bridge/descriptor`. Nothing in the bridge is particular to it.

**The gas boilers of the WTC-A series** (device `gas-boiler-a`, type `gas_boiler_a`, from 3.1).
A gas automat with software 12.00 or 03.15 at 08 gets the file `08.w.ga12.SW1200` or
`08.w.ga315.SW0315` (one of them; neither `bc1` nor `ob` is then on the bus).

| Topic | Definitions 3.0.x | Definitions 3.1 |
|---|---|---|
| `ga12/state` or `ga315/state` | — | `Status`, the status broadcast: `operatingphase` (with `GasValve1Check`, `GasValve2Check`), `flame`, `gasvalve1`, `gasvalve2`, `pump`, `burnerrunning`, `load`, `supplytemp`, `storagetemp`, `dhwtemp`, `outsidetemp`, `outsideweightedtemp`, `supplysettemp`, `status1`; `InstallerParameters` (12.00: P31, P32, P41, P42; 03.15: P42, P43); on 03.15 `SupplyMinTemp` (P30) and `OutsideTempCorrection` (P20) |
| `broadcast/state` | `KaStatus` | not read there (ebusd leaves it empty); a `KaStatus` retained by an earlier run is taken out |

- **Nothing is ever written to them**: `ga12` and `ga315` are boiler circuits, like `bc1`, `bc2`
  and `ob`, whatever type the metadata gives the device. Their settings are read only.
- In the descriptor: a regulation `gas_boiler_a` of kind `heat_generator`, measured value
  `/Status/supplytemp` of the loaded circuit, `Status` watched; no setpoint and no actuator yet.
- A device type the bridge does not know is read, published and described like any other, with
  no regulation.

**Who decodes the status broadcast from f1.** `ka/Status`, `ob/Status`, `ga12/Status` and
`ga315/Status` take the same telegram, and ebusd keeps one of them; `broadcast/KaStatus` gets it
only when none is loaded.

| Installation | Read and published | Not read, not described |
|---|---|---|
| System manager, boilers WTC-GB | `ka/Status` | `KaStatus` |
| No manager, WTC-A 12.00 / 03.15 or WTC-OB | `ga12/Status`, `ga315/Status` or `ob/Status` | `KaStatus` |
| No manager, another boiler | `KaStatus` | – |
| System manager and a WTC-A 12.00 / 03.15 or a WTC-OB | none | `ka/Status` (ebusd does not load it), the automat's `Status` (the manager's status with the boiler's meaning), `KaStatus` |

The last combination, with definitions before 3.2.0, is not established (no installation of that
kind is on record): the bridge logs a warning, reads no status broadcast there, and takes these
messages out of the states an earlier run left retained. The manager's other values and the
automat's other values are read.

#### With the definitions 3.2 and later

**The manager's status next to any automat.** From 3.2.0 `ka/Status` is defined in ebusd's
broadcast file, available where a Kromschröder device answered the scan at 15, and ebusd decodes
the manager's broadcast with it next to a WTC-OB or a WTC-A too (it prints its circuit `Ka`; its
commands take `-c ka`). From 0.4.0 the bridge asks ebusd (`find -f -c ka`) whether it lists
`ka/Status` there, and does not go by the version of the metadata: an external ebusd may run older
files.

| Installation | Read and published | Not read, not described |
|---|---|---|
| System manager and a WTC-A 12.00 / 03.15 or a WTC-OB, ebusd lists `ka/Status` (`manager_status` true) | `ka/Status` | the automat's `Status` (ebusd leaves it empty), `KaStatus` |
| The same, ebusd on files before 3.2.0 | none, as above | `ka/Status`, the automat's `Status`, `KaStatus` |

A retained `Status` of the automat is taken out at the start. The topic stays `ka/state`.

**Two names of the oil boiler WTC-OB change**, both with `renamed_from` (same registers, units and
values):

| Topic | Up to 3.1.2 | From 3.2.0 |
|---|---|---|
| `ob/state` | `SensorValues.systempressure` | `SensorValues.waterpressure` |
| `ob/state` | `SystemPressureMin` | `WaterPressureMin` |

A retained `ob/state` of an earlier run holding the former names is republished without them at
the start; the values come under the new names with the next reading. With an external ebusd still
on 3.1.x the bridge reads `SystemPressureMin` there and publishes it as `WaterPressureMin`, and reads
`SensorValues` by position. An MQTT client that names the former keys is to be edited.

**3.2.1**: `DeCoupleMinTemp` of the system manager is 8.0 to 78.0 °C (0 to 50 before), step 0.5,
heating engineer level, guarded and described with that range; `Inputs` and `Outputs` of `bc1` and
`bc2` (the input and output bits of the gas boiler: air pressure switch, flame; gas valves,
ignition, MFA1) are diagnostics polled `on_demand`, read as the other messages of that class (the
pass of the settings, and `refresh` of `bridge/config/set`). The other bits are `skip` and not
published.

#### With the definitions 3.4 and later

**The WRSol 2.0 solar controller** (device `solar`, type `solar`, circuit `sol` at 15, file
`tem/15..sol.SW2522`: manufacturer TEM, software 2522, any device ID). A system manager answers at
15 too; the file ebusd loaded there decides which device is present, and a bus has one or the other.

| Topic | Values | Read |
|---|---|---|
| `sol/state` | `BufferTopTemp`, `BufferBottomTemp`, `CollectorTemp`, `CollectorMaxTemp` (°C) | every minute (`cyclic`) |
| `sol/state` | `YieldPartial` (kWh), `YieldTotal` (MWh), `CollectorPumpHours` (h) | every hour: counters with no polling class, from 0.4.3 |

Nothing is written: no value has write conditions, a command on `sol/set` or `sol/installer/set`
is refused `read_only`, and the descriptor describes the device with no regulation and no write.
From 0.4.3 the boilers' `BurnerServiceHours` (a counter with no polling class too) is read every
hour and published on `bc1/state`, `bc2/state`…; up to 0.4.2 it was never read.

#### With the definitions 3.5 and later

**`HcMode` of the heating modules** (`em1`…`em8`, passive `50 14`): the room unit's part is read one
byte later. `supplyhcsettemp` is in whole degrees and 1/256 (three decimals, e.g. `49.301`),
`roomtemp` in signed whole degrees; a room unit without a sensor sends exactly -100, published as
`null` (`absent_below` -50 as before). Same keys in `<em>/state` as with 3.4. The bridge takes the
values in the order ebusd answers them: an ebusd running definitions before 3.5 beside later metadata
publishes its own decoding under these keys, so both must be of the same release. The names of the fields are the
same, so `mismatched_messages` does not show it.

**Two settings of the automat 03.15** (`ga315`, menu `specialist`), read with the settings and never
written: `InstallerParameters2` (`outsidetempcorrection`, K, P20) and `InstallerParameters3`
(`supplymintemp`, °C, P30), on `ga315/state`. A command is refused `read_only`.

#### With the definitions 3.7 and later

**The WRSol's circuit is `wrsol`** (files `tem/15..wrsol.SW2522`, and `tem/fc..wrsol.SW2422` for the
WRSol 2.40 at `fc`), and the two tank temperatures are renamed after the vendor's sensors TSO / TSU:

| Up to 3.6 (`sol/state`) | From 3.7 (`wrsol/state`) |
|---|---|
| `BufferTopTemp`, `BufferBottomTemp` | `StorageTopTemp`, `StorageBottomTemp` |
| `CollectorTemp`, `CollectorMaxTemp`, `YieldPartial`, `YieldTotal`, `CollectorPumpHours` | the same names |

Every message carries `renamed_from` in `bridge/metadata` (`sol/BufferTopTemp`…).

**Alias `sol` (0.4.5 to 0.5.x, removed in 0.6.0).** Up to 0.5.x, the bridge also published the WRSol's state on `sol/state` under the former names and listed `sol` in `bridge/info` `circuits`. From 0.6.0 only `wrsol/state` is published, and any retained `sol/state` from an earlier run is cleared. `refresh` of `sol/<former name>` still reads the message of now and answers its key of now. The bridge and ebusd must run the same release: a
bridge on 3.7 beside an ebusd on 3.6 or older finds no `wrsol` file and does not set the WRSol up.

**Five settings of the WTC-A automats**, menu `specialist`, read with the settings and never
written (a command is refused `read_only`): `ga12/InstallerParameters2` (`burnerblockingtime` min
P34, `gastype` P11, `pumploadmax` % P43), `ga12/InstallerParameters3` (`loadmin`, `loadmaxheating`,
`loadmaxdhw` %, P36 to P38), `ga315/InstallerParameters0` (`supplymaxtemp` °C, P31),
`ga315/InstallerParameters4` (`pumprunonheating` min, P41), `ga315/InstallerParameters5` (`loadmin`,
`loadmaxheating` %, P36 and P37); each with `firstbyte`, a diagnostic of the answer.

**Operating mode 20**: `OperatingMode` of the room units and heating modules may read
`BoilerStandby` (20).

#### With the definitions 4.8.0

- **A setting with a range that holds no value** (room temperatures, flow limits, hot-water setpoint, settings of the
  system manager…) is `null`, as the registers without a range are from 4.7.1. Before, ebusd refused the answer and the
  value was missing or stayed the last one. Such a setting is not written (`read_failed`).
- **`HolidayStartDay`, `HolidayStartMonth`, `HolidayEndDay`, `HolidayEndMonth`** are `0` when the date is not set (`off` of
  the field in the metadata). `0` is never written: a command is refused `out_of_range`.
- **The WTC-A with software 02.16** has its own circuit, `ga216` at 08 (device `gas-boiler-a-early`, type
  `gas_boiler_a_early`): `ga216/state` with `UserSettings`, and from the definitions 4.11.0 ten readings of the automat (`AutomatFlueGasTemp`,
  `AutomatIonisation`, `AutomatFanSpeed`…), read only. Its status broadcast stays `broadcast/KaStatus`. It
  has no regulation in the descriptor, and no `ga216/faults`.
- **More of the WTC-A is public**, read only: `UserSettings` of `ga12` and `ga315`; `AutomatFanSpeed`, `AutomatPumpSignal`
  and `AutomatPumpSignalRange` of `ga315` to `ga315_5`; `AutomatLoad` of `ga315_2` to `ga315_5`. On `ga315` itself the load is
  in `Status`, and `AutomatLoad` is no longer published with the experimental reads. `UserSettings` and `AutomatFanSpeed`
  have fewer fields than they had as experimental reads.
- **ebusd and the metadata must be of the same release**: 54 settings change their number type, and those are read only
  (`read_only`) while the two differ.

#### With the definitions 4.9.0

- **97 more settings can be written**: 184 in all, 56 at the user level and 128 at the installer level. None is lost, and
  what could be written before is written with the same bytes. An ebusd still on 4.8.0 leaves the 97 read only.
- **Eleven of them are of a kind that is new** (see "End user level settings"): `LegionellaStartTime` of `ka`, `fs1` and
  `fs3` is a time of day; `OperatingMode` of `ka`, `fs1`, `fs3`, `em2` and `em3`, and `DHWLoadingPriority`,
  `OutputMFA1Function` and `OutputVAFunction` of `ka` take only a part of the entries they may show.
- **`ka/InputH1Function`** has six entries, and two changed place: 2 is `BoilerStandby` (it was `SystemStandby`), 3 is
  `SystemStandby` (it was `SpecialLevel`), 4 `SpecialLevel`, 5 `BoilerLock`. A script that compares the text must be changed.
  The numbers are those of a WCM-KA 2.0 or 3.0; its `description` says how a first WCM-KA differs. An ebusd still on 4.8.0
  gives its own names, `SystemStandby` for 2 and `SpecialLevel` for 3, and they are published as they are: the bridge
  compares the names of the fields, not those of the values, so `mismatched_messages` does not list the setting.
- **Eleven more settings of `fs2` are kept by `fs1`** (`shared_with`): `LegionellaSolar`, `CircWithLegionella`,
  `DHWLegionellaDay`, `LegionellaCirculationTime`, `LegionellaSetpoint`, the four `SummerTime…`, `WTCDelay` and
  `InputH1Function`. A command on `fs2` is refused as `shared_with`; write them on `fs1`.
- **Experimental reads**: `AutomatDHWSetpoint` of `bc1` to `bc5` is gone from the states. On `bc1` to `bc4` it is now one of the
  `alternates`, which the bridge does not read. `wrsol/YieldTotalLow` is new.

#### With the definitions 5.0.0

Not released yet: this is what is planned, and what the bridge is ready for. The keys follow the metadata, not ebusd.

| State | Up to 4.x | From 5.0.0 |
|---|---|---|
| `Status` of `ga12` and `ga315` | `burnerrunning` | `burnerheating` (`renamed_from`), the same value |
| `Status` of `ga12` and `ga315` | `ukn2_8`, not published | `error` (`renamed_from`), published when the metadata does not hide it |
| `PowerDemand` | `ukn2`, not published | `action` (`renamed_from`), published when the metadata does not hide it |
| `Inputs` of `bc1`…`bc5` | `ukn4`, `ukn5`, not published | `inputh1`, `inputh2` (`renamed_from`), `on` / `off` |
| `Outputs` of `bc1`…`bc5` | `ukn5`, `ukn6`, not published | `mfa2`, `pump` (`renamed_from`), `on` / `off` |
| `HcMode` of `em1`…`em8` | no such field | `dhwsettemp` (°C), before `opmode`, published when the metadata does not hide it |
| `InstallerParameters1` to `3` of `ob` to `ob_5` | `fluegasdamper` (P11), `functionmfa1`, `functionmfa2`, `functionva1`, `functionh1`, `functionh2` (P13 to P17) and `pumpcontrolmode` (P46): numbers | the same fields, names of a list |

`HcMode` has a field more in the middle. While ebusd and the metadata are on either side of 5.0.0, it is in
`mismatched_messages` and not read. The renamed fields are read either way, under the names of the metadata; where an
ebusd of 4.x gives a number, the name the list of the metadata has for it is published (`on`, not `1`). This does not hold for the fields of
`InstallerParameters1` to `3`, which are not renamed: beside metadata of 5.0.0, the number of an ebusd of 4.x is published
as a text (`"1"`).

### `weishaupt/<circuit>/program/<program_id>` (retained)

Weekly schedule aggregated from the 21 slot registers (3 slots × 7 days, `"1"` = Monday … `"7"` =
Sunday). Each day is an ordered list of `"HH:MM-HH:MM"` intervals (quarter-hour steps; empty list
means off all day). An interval read from a device may have `start > end` (`"22:00-00:00"`): it is
published as the device holds it, and refused when it is sent back on `/set`. A slot whose end is its
start has no length and is left out (from 0.6.9). The end of the day is `24:00`.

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

`stored_only` is `true` for a program the installation does not follow (from 0.6.9; see "Programs" of the descriptor).

For a shared store (e.g. `weishaupt/fs2/program/heating1`), `"writable": false` and
`"shared_with": "fs1/heating1"`.

### `weishaupt/<circuit>/faults` (retained, `bc1` / `bc2` / `ob`)

The fault memory and the fault counters of a boiler, published again when one of them changed. The
measured values below are invented for the example:

```json
{
  "circuit": "bc1",
  "history": [
    {"slot": 3, "code": "W14", "number": 14, "operatingphase": "BurnerInOperation", "load": 42,
     "pumpspeed": 60, "boilertemp": 61.5, "fluegastemp": 58.0, "ionisation": 14.2, "returntemp": 47.0},
    {"slot": 2, "code": "F11", "number": 11, "operatingphase": "…", "load": 0, "pumpspeed": 0,
     "boilertemp": 96.0, "fluegastemp": 71.5, "ionisation": 0, "returntemp": 80.5}
  ],
  "counters": [
    {"number": 57, "count": 3, "key": "bc1/FaultCounters1",
     "text": {"en": "W57/F57: communication between the automat and its operating unit faulty",
              "fr": "…"}}
  ],
  "_updated": "2026-12-02T12:21:59+01:00"
}
```

- **`history`**: one entry per slot of the memory that holds a fault (six slots; an empty slot is
  left out), **the most recent first**. `slot` is the physical slot, 1 to 6. `code` is the code of
  the manual, `W<n>` for a warning and `F<n>` for a fault, from the kind the automat stored;
  `number` is that `<n>` alone. The other keys are the values the automat stored with the entry,
  by the field names of the definitions (`operatingphase`, `load`, `pumpspeed`, `boilertemp`,
  `fluegastemp`, `ionisation`, `returntemp`), scaled as in `<circuit>/state`. The automat stores no
  time with an entry.
- **An entry not answered.** From 0.6.8 the last good payload stays while the bridge reads the memory again, up to three
  times within the next reading passes. Then the entry is taken as it was last read, or is missing from `history` when it
  has not been read since the bridge started, or, from 0.6.9, when a new fault may have been written to it since; an
  hourly pass that reads it shows it. When it is the most recent one, `history[0]` is the one before it. A memory
  of which no entry was ever read is not published. Up to 0.6.7 `history` was `[]` as soon as one slot was not read.
- **Order.** The automat writes the slots as a ring and keeps a pointer to the last one written
  (`FaultHistoryPointer`, also a value of `<circuit>/state`). The bridge starts from that slot and
  goes back round the ring. When the pointer is not read, or does not name the end of a slot, the
  entries stay in slot order. Each entry keeps its `slot`: a client that sorts by `slot` gets the
  slot order whatever the pointer says.
- **`counters`**: one entry per fault counter of the automat, in the order of the definitions.
  `number` is the fault number, `count` its count (a number; `null` while the counter has not been
  read), `text` the line of the manual's fault list in the languages of the definitions (`null`
  when the definitions carry none), `key` the message of `<circuit>/state` the count is read in.
- **Age.** The pointer and the counters are read every hour, the slots asked of the device once a day
  (`faults_cache_age`). From 0.6.9 the pointer and the counters are read first: when one of them
  changed, and once after the bridge starts, all the slots are asked of the device at once. A new
  fault is therefore there an hour later, two at worst, with its own values. Up to 0.6.8 an older entry could
  come first for up to that cache age. Tested on a simulated bus only.
- **The oil boiler (`ob`, WTC-OB, definitions 2.4.0 and later).** The same payload, with sixteen
  entries instead of six. Each entry is read as two messages, `FaultHistoryEntry<n>` (number, kind,
  `operatingphase`, `load`, `burnerruntime`) and `FaultHistoryEntry<n>Values` (`part_of` the first:
  `combustionchamberpressure`, `divertervalve`, `solenoidvalves`, `supplytemp`, `fluegastemp`,
  `outsidetemp`, `dhwtemp`, `combustionairtemp`, `startssincelastfault`); their values make one
  entry. When the second message is not read, the entry is there without its values. `slot` is the
  entry's number, 1 to 16, and the pointer (`FaultHistoryPointer`) is the number of the most recent
  one. `operatingphase` takes the names of the oil automat's phase list (`ControlRelease`,
  `OilPreheating`…), not those of the gas automat. `counters` is `[]`: the oil boiler's counters of
  F12 and W12 are one message of `ob/state`, `FaultCounters12` (`{"fault": …, "warning": …}`).
- **Codes.** The descriptor (`bridge/descriptor`, `faults[].history.topic`) names this topic and
  gives the catalogue the codes belong to.

**Changed in 0.1.9.** Up to 0.1.5 `history` was always in slot order (the pointer was asked under a
name the definitions do not have, so it was never read) and every `count` was `null` (the counters
were looked for under another family name). The shape of the payload is the same; a client that
took `history[0]` for the last fault now gets the last fault, where it got slot 1.

---

## Write topics (command & result)

Writes are separated by access level so that both the bridge switches and MQTT broker ACLs
(e.g. Mosquitto) can enforce least privilege:

| Level | Weishaupt manual term | Topics | Bridge switch | Payload flag |
|---|---|---|---|---|
| **1 — User** | *End user level* / *Niveau Utilisateur* | `<circuit>/set`, `<circuit>/program/<id>/set` | `writes_enabled` | none |
| **2 — Installer (controllers)** | *Heating engineer level* / *Niveau Installateur* (`ka`, `em`, `fs`) | `<circuit>/installer/set` | `writes_enabled` + `installer_writes_enabled` | `"confirm": true` |
| **3 — Boiler automats** | *Heating engineer level — Parameter level* (`ga315`: the settings with `boiler_write` in `bridge/metadata`; every other setting and automat is read only) | `<circuit>/boiler/set` | the two above + the option `boiler_writes_enabled` | `"expected"` and `"confirm": true` |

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

A setting may be named by the name it had before a release renamed it (`renamed_from`):
`HolidayStartThird` is `HolidayStartYear` with the definitions 3.0.0. The command acts on the
setting of now, with its guards; the result's `target` is the name of now and `requested_as` the
name sent. The same holds for `refresh`.

A setting with a value list takes the ebusd name of an entry, as `<circuit>/state` publishes it:
`{"ControlVariation": "Outside", "confirm": true}` on `fs1/installer/set` (definitions 3.0.0 and
later; with 2.x it is a number, 0 to 3). The raw value of an entry, a whole number, is taken too.
A name that is not an entry is refused as `invalid_payload`, a number that is none as
`out_of_range`.

Some settings can show more entries than may be written (from 0.7.0, with the definitions 4.9.0): the operating
mode of a circuit, for example, reads `BoilerStandby`, which cannot be asked for. `write.values` of the message in `bridge/metadata` then lists the
entries that may be written; without it, all of them may. A request for one of the others, by name or raw value, is
refused as `not_writable` before any bus traffic, and `detail` names those that may be written. `<circuit>/state`,
`current` and `before` still give it when the device holds it, and the setting can be changed to an entry that may
be written.

A setting that is a time of day (field type `TTQ`, such as `LegionellaStartTime`; from 0.7.0, with the definitions
4.9.0) takes the text `<circuit>/state` publishes, `"HH:MM"`, from `"00:00"` to `"23:45"` in steps
of 15 minutes: `{"LegionellaStartTime": "22:15", "confirm": true}` on `ka/installer/set`. An hour of one digit is taken
too. Refused before any bus traffic: anything else than such a text (a number, `null`, `""`, `"-:-"`, seconds) as
`invalid_payload`, a time on no quarter of an hour (`"22:10"`) as `invalid_step`, never rounded, and `"24:00"` as
`out_of_range`. A device that holds 24:00 shows `"24:00"`, and can be given another time. There is no way to clear the
time.

A heating module can answer at the address of a room unit (a circuit without a room unit). Where `VersionMajor` of `fs1` to
`fs3`, read from the device, is 323 or 372 (modules 23.05 and 72.03), the bridge writes neither a setting nor a weekly program
there (from 0.7.0): `mqtt_level` is `readonly`, `write_state` in the descriptor `closed_here`, and a command is refused as
`no_room_unit`. The settings of the module are those of `em2` and `em3`. If the version was not read before, it is read before
the write; when the device does not answer it, the write goes on.

A setting whose write line in ebusd is not exactly what the metadata says (other entries, another type) is read only:
`mqtt_level` in `bridge/metadata` is `readonly`.

**`write_note`** (from 0.7.0) of a message in `bridge/metadata` is what a person should know before writing the setting, by
language: `{"en": "after Standby and back the years of the holiday dates are 0"}` on `OperatingMode` of a room unit, with
the definitions 4.9.0. The bridge takes it from the write line ebusd loaded, where the definitions say it: it is in the
language of those files, English with the image, and absent when the write line adds nothing to `description`, when the
setting is not writable, or when ebusd and the metadata describe the setting differently. **A client shows it before it sends
the write, and `description` too**: most of what a write does besides is said there, in every language of the metadata
(`HeatingCircuitType`: a change resets the slope and can change the maximum flow temperature). The
operating mode is at the user level, so the bridge asks for no confirmation. It is also `note` of the
`confirmation_required` result, and `write.note` in `bridge/descriptor`.

To keep the holiday dates of a room unit over Standby, a client reads `HolidayStartYear` and `HolidayEndYear` before, and
writes them again after the unit has left Standby, then checks that they are read back. The bridge does not do it by itself.

**What a write changes besides its setting** (from 0.7.0). After a write that was sent, the bridge reads again from the
device, in the first reading pass that starts 10 s or more after it, the same setting of a present device that shares it
(`shared_with`) and, when the setting is a value list, every other setting of the device, with those another device shares
with it. `<circuit>/state` follows then, not at once with the result. Nothing is copied: what is published is what the
device answered.

`NaN`, `Infinity` and `-Infinity` (some JSON parsers take them), and a whole number too large for
a float, are no value of any setting: they are refused as `out_of_range` before anything is sent.
`requested` (and `item` in `not_refreshed`) gives `NaN` and `Infinity` back as text (`"NaN"`), so
that the result stays strict JSON.

### Heating engineer level settings: `weishaupt/<circuit>/installer/set`

Payload: one or more *Heating engineer level* `<MessageName>: <value>` pairs (e.g.
`GradientCurve`, `SupplyMaxTemp`, `DeCoupleMinTemp`, from the definitions 3.1 `DeCoupleMaxTemp`,
cascade and legionella parameters) **with**
`"confirm": true`:

```json
{
  "SupplyMaxTemp": 75.0,
  "confirm": true,
  "correlation_id": "req-43"
}
```

- `SwitchOnRuntime` of the room units is in minutes from the definitions 2.0.0 (0 to 240, step 15), in `state`, `result` and
  the command: `45` sets register value 3. Up to 1.6.0 it was the raw number, 0 to 10: a client reads `step` and `max` from
  the metadata or the `confirmation_required` result.
- If `installer_writes_enabled` is `false`, nothing is sent (`status: "refused",
  reason: "installer_writes_disabled"`).
- If `"confirm": true` is omitted, nothing is sent and `result` returns
  `"status": "confirmation_required"` along with `current`, `requested`, `min`, `max`, and `unit`, and `note` when the
  setting has a `write_note` (from 0.7.0);
  for a setting with a value list, `values` (the names of the entries that may be written, in the order of
  their raw values) instead of `min` and `max`; for a time of day, `min` `"00:00"` and `max` `"23:45"`.
- Sending an *End user level* setting on `/installer/set` is refused
  (`status: "refused", reason: "wrong_level_topic"`).
- Boiler automat parameters (`bc1` to `bc5`, `ob`, `ga12`, `ga315`, `ga306`, `ga216`, and the automats at places 2 to 5 of
  a cascade, such as `ob_2`) are never written on this topic.

#### Execution sequence per setting

1. **Local checks** (no bus traffic): `writes.enabled` is true; setting exists and is writable
   (not read-only, not `shared_with`, not unmapped); build capability allows it; value is on step
   and within static range / value list; `"confirm": true` present if regulation class.
   The step is the one of the metadata (`step`, else 1 / divisor). A negative divisor `-N` is a
   multiplier: value = register x N, step N, whole numbers; a value off the step is refused as
   `invalid_step` (no new reason), whatever ebusd would do with it.
2. **Pre-read (`read -f`)**: read the target setting and any linked-bound siblings (`write.below` /
   `write.above`). Reject if out of narrowed bounds (`linked_bound`), or if a sibling gives no value
   (`linked_unknown`). A sibling counts also when the bridge may not write it (another access level, a value kept by
   another device); up to 0.6.9 its bound was then not applied. If `current == requested`, publish
   `status: "unchanged"` without writing.
3. **Rate limit**: check the hourly write budget (EEPROM wear protection) and the 10 s pause per register. From 0.6.9 a
   write that ended in `error` counts too, as the device may have taken it, also when the connection to ebusd or the bus
   signal was lost. Only one that surely was not sent is not counted: a setting ebusd does not know, a command it refuses,
   a clock broadcast that comes too late.
   Up to 0.6.8 it was not counted, and a client that repeated a failing command had no limit.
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
   not, write **nothing** and return `status: "refused", reason: "program_limit"` (`rate_limit` when a
   single slot was to be written).
5. Write each changed slot, read back, republish `<circuit>/program/<program_id>`, and publish
   `<circuit>/result` (with `slots_written`, `slots_unchanged`) and `bridge/journal`. The first slot that
   is not confirmed ends it: `not_taken`, or `error` when ebusd or the bus failed, with `failed_slot`, the
   message of that slot, and the counts of the slots written before it (with `error` from 0.6.9). The
   slots after it are not written.

### Settings of a boiler: `weishaupt/<circuit>/boiler/set` (from 0.8.0)

One setting per command. A boiler keeps its settings in one block of its memory with a check byte, and one that does not fit may
lock it with fault 51. Whether the boiler renews that byte after this write was not seen on a real one (`open`: `check-byte`). The write is therefore a sequence of about three minutes, with its own topic, switch and results.

```json
{"setting": "PumpSpeedMin", "value": 41, "expected": 40, "confirm": true, "correlation_id": "req-50"}
```

- **What can be written**: the messages with `boiler_write` in `bridge/metadata` (`min`, `max`, `step`, `unit` or `values`, and
  `below` / `above`, the settings that bound it further). Their `mqtt_level` stays `readonly`, so that a client that does
  not know this topic does not offer them. The key is there only when the option is on and ebusd is granted the level `boiler`.
- **On a WTC-GB** (`bc1`, `bc2`, not released yet) the setting is written in the EEPROM together with the check byte of the block, in one telegram
  (`50 01`, source `ff`). The bridge computes that byte from the block, so it reads the block a second time right before sending:
  `boiler_settings_moved` when anything changed in between. It needs a system manager, which receives the status of these boilers
  (`ka/Boiler<n>Status`); without one: `boiler_status_unknown`. The bounds set by other settings are computed from the block: `linked_bound`.
- **`expected`** is the value the user saw when confirming. Another value in the boiler: `refused`, `value_changed`, with the value in
  `current`; the state of the circuit is published again with it.
- Without `expected` or `"confirm": true`: `confirmation_required`, with `current` and the range. Nothing is sent.
- **The switch** is the option `boiler_writes_enabled` (`false` by default), beside `writes_enabled` and
  `installer_writes_enabled`. `{"boiler_writes_enabled": false}` on `bridge/config/set` turns it off until the next start;
  `true` is refused: a running bridge never turns it on.

Two results come, with the same `correlation_id`: `in_progress` at once, then the outcome.

1. Wait for a status of the boiler received after the command (up to 75 s): burner off, no flame, gas valves closed, no fault. No
   hot-water charge. Otherwise `refused`: the bridge does not wait for the burner to go off.
2. Read the setting, the whole block and its check byte. They must agree.
3. Save the state to the disk, publish `bridge/boiler_write` = `writing`, retained, then send the write once, right after a
   last look at the switches and at the status, which may be 40 s old at most. ebusd repeats the same telegram on the bus when
   the boiler does not acknowledge it.
4. Read all of it at once and again after two minutes. The second reading decides.
5. Look at the status of the boiler every five seconds from the telegram on, and between the reads (it sends one every 30 s), and wait for one more after the
   two minutes (up to 75 s). None may show a fault, and 75 s without a new readable one make the write doubtful, as do 25 s in which the bridge could not look: a status with a
   fault may have been replaced by the next one meanwhile. This is the fault bit of the status, whose operating phase is then the number of the fault: seen once on a boiler of
   software 03.15, with warning 33. How a boiler that locks with fault 51 says so was not seen, so a phase of 51 counts without the bit too.

The result covers these steps only. A fault that shows up after them, at the next start of the boiler for example, changes no result and
blocks nothing.

| `status` | Meaning |
|---|---|
| `ok` | The value is there, the check byte fits, no other setting changed, and the boiler reports no fault. `applied`: whether the boiler works with the value (`null`: not known) |
| `unchanged` | The boiler had the value already; nothing sent |
| `not_taken` | Nothing changed in the boiler, and it reports no fault |
| `doubtful` | Something else than the above (`reason`: `check_byte_wrong`, `value_wrong`, `other_bytes_changed` with the addresses in `changed`, `not_read_back`, `fault_after_write`, `status_lost` when no readable status came for 75 s or after the two minutes, or when one may have been missed, `internal_error`). `fault`: the number of the first fault the boiler reported since the telegram, whatever the reason. **Boiler writes are blocked**, and `restore` gives the setting and the value to set at the panel of the boiler |
| `error`, `not_sent` | ebusd or the broker failed before anything was sent |
| `refused` | Nothing sent: `boiler_writes_disabled`, `boiler_writes_blocked`, `boiler_state_unreadable`, `boiler_write_running`, `boiler_damper` (P13, P16 or P17 of a WTC-GB with a flue gas damper), `boiler_busy`, `boiler_fault`, `boiler_dhw`, `boiler_status_unknown` (also beside a system manager, whose status is the one on the bus), `boiler_check_byte`, `boiler_store_differs`, `value_changed`, or one of the reasons below. At most 6 an hour (`rate_limit`) |

`bridge/boiler_write` holds `state`, `write` (the write under way or the one that blocked, with its `correlation_id`), `last` (the last result),
`timestamp` and `run` (the run of the bridge it comes from). The bridge keeps the same in a file (`boiler_state_file`, `/data/boiler_write.json` by default), written to
the disk before the telegram. A bridge that starts and finds `writing` or `blocked` in either stays blocked: a write was not confirmed. After a check
at the panel, `{"boiler_unblock": true}` on `bridge/config/set` reads the block again and takes the block away if its
check byte fits and each setting that can be written is the one stored (else `refused`, `boiler_check_byte` or
`boiler_store_differs`), and if a new status, waited for up to 75 s, shows no fault (`boiler_fault`, `boiler_status_unknown`). It does not compare the value with the one to restore: that is for the user. The bridge repairs nothing by
itself. It needs a folder for the file that outlives a restart and a power cut, and an ACL that lets it read and write that
topic. `last` holds the last result of a command that got as far as `writing`.

### Result: `weishaupt/<circuit>/result` (non-retained)

Published for every command received on `/set`, `/installer/set`, `/boiler/set` or `/program/<program_id>/set`:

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
| `refused` | Blocked by a guard before any bus write (`writes_disabled`, `installer_writes_disabled`, `installer_topic_required`, `wrong_level_topic`, `read_only`, `shared_with`, `out_of_range`, `linked_bound`, `invalid_step`, `rate_limit`, `program_limit`, `stock_ebusd_not_allowed`, `invalid_payload`, and those below) |
| `not_taken` | Sent and acknowledged on the bus, but read-back returned a different value |
| `error` | Bus/ebusd error (no signal, timeout, connection lost): the write may have reached the device, see `bridge/journal`; or an error inside the bridge while it handled the command (`reason: "internal_error"`, logged by the bridge) |

Other reasons of `refused`: `no_room_unit` (from 0.7.0, a heating module answers in place of the room unit), `register_interval` (the same register written less than 10 s ago), `read_failed` (the setting
or slot could not be read before the write), `linked_unknown`, `source_not_own`, `capability_unknown`, `not_writable`,
`clock_unknown`, `clock_late`, and the `bad_day_…` family for a malformed day of a program. A message name the bridge does
not know is refused as `read_only`.

A payload that is not a JSON object gets a short result without `timestamp`, `circuit` or `target`.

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

## Where earlier versions differ from this contract

What each version did otherwise, with the version that corrected it. The text above is the interface of the present one.

### Where 0.8.2 and before differ from this contract

Corrected in 2027.1.0.

- **`OutsideWeightedTemp` of the room units** is published as -100.0, not `null`, when the unit has no value.
- **A room unit that has no outside temperature when the bridge starts** is not held back: its first answers are published, -100.0 (`null` for
  `OutsideTemp` in 0.8.2) outside and 0 or 45 °C for its setpoints, until the next pass.
- **`check` of `weishaupt/bridge/config/set`** is not known, and `weishaupt/bridge/info` has no `field_checks`.
- **A device the definitions only hear and never read** (`wcmsol`, definitions 4.11.0) stays in `circuits_waiting`, and nothing is published for it.

### Where 0.8.1 and before differ from this contract

Corrected in 0.8.2, by the definitions 4.10.1 it carries.

- **`RoomTemp` and `OutsideTemp` of the room units** are published as -100.0, not `null`, when the unit has no value; **`ob/DHWTemp`**
  as -40.0; `dhwtemp` in the fault history of an oil boiler as -60, -50 or -40.

### Where 0.8.0 and before differ from this contract

Corrected in 0.8.1.

- **`sync_clock`** is refused with `clock_unknown` where the clock master sends no second (a WCM-FS, without a system manager).

### Where 0.4.1 and before differ from this contract

Corrected in 0.4.2.

- **`bridge/metadata`** is the whole metadata document, not that of the circuits present. The document of the definitions
  3.3.0 is over 2 MB, the default packet limit of a Mosquitto 2.1 broker, which closes the connection of a client that
  publishes more.

### Where 0.4.0 and before differ from this contract

Corrected in 0.4.1 (2026-12-17).

- **The write switches were kept over a restart.** A switch changed on `bridge/config/set` was
  stored in the state file (`WEISHAUPT_STATE_FILE`, `/data/state.json` in the add-on) and won over
  the options at the next start: a write switch turned on once stayed on after a restart or an
  update, even with its option `false`. 0.4.1 takes the switches out of that file at start and
  never stores them again. 0.6.0 no longer reads the file at all: an installation updated from
  0.4.0 or earlier straight to 0.6.0 keeps it as it was, which matters only if it goes back to
  0.4.0 or earlier.
- **A retained command was carried out at each start.** A retained `{"writes_enabled": true}` on
  `bridge/config/set` (and any other retained command) was delivered by the broker at every
  connection and carried out, with the same effect. 0.4.1 refuses and clears retained commands. An
  empty message on a command topic was answered `invalid_payload`; it gets no answer now.

### Where 0.2.0 differs from this contract

Found when the definitions 3.0.2 added `absent_below` (2026-12-16). Corrected in 0.2.1.

- **A value below `absent_below`** is published as the number: `roomtemp` of `em1`–`em3/HcMode`
  reads about -100 when the room unit sends none. A client applies the threshold of the metadata
  itself. `absent` is mapped to `null`, as in this contract.

### Where 0.1.12 differs from this contract

Found while the bridge was made to read the definitions 3.0.0 (2026-12-15). Corrected in 0.2.0.

- **With the definitions 3.x**, which it was not made for (its add-on bundles 2.x): it publishes
  `ka/Status`, `ob/Status`, the holiday years and ControlVariation as the metadata names them, but
  reads and describes `broadcast/KaStatus` wherever it is defined, also where ebusd leaves it
  empty, reads nothing of a renamed message from an ebusd on older definitions, and keeps a value
  heard before its device was read.
- **A retained `<circuit>/state` of an earlier run is left whole.** Keys under former names stay
  next to the new ones until the circuit's next change, and a `broadcast/KaStatus` no longer read
  stays for good.
- **A former name** (`renamed_from`) on `/set`, `/installer/set` or `refresh` is refused as
  `read_only`, or skipped by `refresh`.
- **`refresh`** reads a message by its name only, and leaves an item it cannot read out of
  `changed.refreshed` without a word (no `not_refreshed`).
- **`NaN`, `Infinity` or a whole number too large for a float as the value of a setting** is
  answered `error` / `internal_error` (nothing is sent).
- **`confirmation_required` of a value-list setting** gives the raw bounds as `min` and `max`, and
  takes a fraction (`1.5`) as the entry of its whole part.

### Where 0.1.11 differs from this contract

Found on the bus of the test installation (2026-12-03). Corrected in 0.1.12.

- **`circuits_waiting` is asked again each minute only between reading passes.** During the first
  pass, which reads every setting, program and fault memory (up to a quarter of an hour on a noisy
  bus), a circuit ebusd becomes able to read stays in `circuits_waiting` until the pass ends.

### Where 0.1.5 and before differ from this contract

Up to 0.1.5 (the versions 0.1.6 to 0.1.8 of the Home Assistant add-on carry the bridge 0.1.5 with
later definitions): no `bridge/descriptor` and no option `room_unit_modules`; `<circuit>/faults`
gave its history in slot order and `null` for every count (see that topic).

Up to 0.1.3: `bridge/state` only followed the connection to the broker, `bridge/info` was not
republished when `bus_signal` changed and had no `health`, `sync_clock` failed inside the bridge,
the option `clock_sync_enabled` stopped the reading loop after its first pass, and settings and
counters were read every 5 minutes.
