# weishaupt2mqtt

An MQTT bridge for Weishaupt WTC condensing boilers and their Kromschröder WCM controllers
(system manager, heating modules, room units). It reads the heating system over eBUS and publishes
decoded values, weekly programs and fault memory as JSON on MQTT; it accepts guarded write commands
on MQTT and nothing else writes to the bus.

One container holds everything:

- **ebusd** (the build [aghulas/ebusd v26.1-weishaupt.2](https://github.com/aghulas/ebusd/releases/tag/v26.1-weishaupt.2)),
  bound to the loopback interface of the container: no ebusd port is published, ebusd's own MQTT
  is off;
- the **Weishaupt definitions** [weishaupt-4.11.0](https://github.com/aghulas/ebusd-configuration/releases/tag/weishaupt-4.11.0)
  and their metadata (labels, ranges, write conditions);
- the **bridge** itself (Python), with the write guards.

Unofficial: not made or endorsed by Weishaupt, Kromschröder or the ebusd project. The Weishaupt name and
logo are trademarks of their owner, used here only to say which heating systems the app is for. MQTT topics and
payloads are specified in [docs/mqtt-contract.md](docs/mqtt-contract.md).

**What it is not.** It does not create Home Assistant entities by itself (no MQTT discovery): the
entities come from the integration [ha-weishaupt](https://github.com/aghulas/ha-weishaupt), or from
MQTT sensors you declare yourself. It does not write to the boiler
automats, except some of their settings when you turn that on ([Settings of a boiler](#settings-of-a-boiler)). It is not a
general ebusd-to-MQTT gateway: it knows only the devices of these definitions.

**Checked on one installation:** two Weishaupt WTC-GB 250 condensing boilers in cascade (automat
software 11.04), a WCM-KA 3.0 system manager, two WCM-EM heating modules and two WCM-FS room units,
three heating circuits; a network eBUS adapter (ebusd device string `ens:<address>:9999`); Home
Assistant OS on a 64-bit ARM board with the Mosquitto broker add-on. The image also builds and
starts on 64-bit ARM Docker without a bus (the start-up and the refusals below were reproduced that
way). The `amd64` image was not run. Other equipment may answer differently.

**Your responsibility.** Reading changes nothing. Writing changes the settings of a gas heating
appliance: do it only if you understand the setting, note its value first, and expect no help from
the manufacturer for an installation changed this way. Writes are off until you switch them on.

## What you need

- An eBUS adapter on the bus of the WCM controllers, on the network or, from the add-on 0.5.0, on
  USB (a USB adapter was not tried on a bus; see [Known limits](#known-limits)).
- An MQTT broker (in Home Assistant: the **Mosquitto broker** add-on and the MQTT integration).
- No other ebusd on the same adapter: stop an ebusd add-on or service that uses it. Running two
  was not tried.
- For entities in Home Assistant, the integration ha-weishaupt **1.5.0 or later** (see
  [Use it from Home Assistant](#use-it-from-home-assistant)); earlier versions cannot create
  their entry with the bridge alone. For MQTT alone (your own sensors, another tool) the bridge is
  all you need.

## Install as a Home Assistant add-on

The add-on is published from the branch `weishaupt` of
[aghulas/ha-addons](https://github.com/aghulas/ha-addons/tree/weishaupt), folder `weishaupt2mqtt`
(a copy of this repository's `src/` and `pyproject.toml`, from the tag of the bridge's version).
That folder is where the add-on is made: its `config.yaml`, `DOCS.md`, `CHANGELOG.md` and
translations live only there. The `Dockerfile` and `docker/` of this repository are copies of the
add-on's, for [Install with Docker](#install-with-docker). The add-on's version can differ from the
bridge's: the add-on 0.6.1 bundles the bridge 0.5.0 and the definitions 3.9.0, and beside them the release
candidate 4.0.0-rc.2 of the definitions, which runs instead only with the option `definitions_preview`.

1. *Settings → Add-ons → Add-on store → ⋮ → Repositories*, add
   `https://github.com/aghulas/ha-addons#weishaupt`. The `#weishaupt` selects the branch and is for
   the store only: in a browser that address opens the default branch, which does not hold this
   add-on.
2. Reload the store and install **Weishaupt2MQTT**. There is no prebuilt image: it is built on your
   machine, which downloads the ebusd executable and the definitions from their GitHub releases
   (each checked against a SHA-256) and takes several minutes.
3. On the **Configuration** tab set `ebus_device` to your adapter, as ebusd writes a device
   (`ens:<address>:9999` for an enhanced-protocol network adapter, `enh:/dev/serial/by-id/…` for
   an enhanced USB adapter), or pick a USB adapter in `ebus_usb_device` (enhanced protocol by
   default, `ebus_usb_protocol`). Leave the
   rest as it is for a first start: with the Mosquitto add-on, the broker address and credentials
   are found by themselves. Turn the add-on's **Watchdog** on: from 0.5.0 the add-on exits when
   ebusd or the bridge does, and the watchdog starts it again.
4. Start the add-on and open its **Log** tab. See [First start](#first-start).

### Options

| Option | Default | Meaning |
|---|---|---|
| `ebus_device` | *(empty)* | The adapter, in ebusd's `--device` form (network, or USB with its protocol: `enh:/dev/serial/by-id/…`). Wins over `ebus_usb_device` when both are set. With both empty, ebusd looks for an adapter by mDNS, which most likely finds nothing from the add-on's network: from 0.5.0 the add-on tries again every minute (up to 0.4.5 it stopped with `ERROR: EBUS_DEVICE is required unless EBUSD_EXTERNAL=true`). |
| `ebus_usb_device` | *(none)* | Add-on 0.5.0 and later: a USB or serial adapter picked from the list, used when `ebus_device` is empty. The add-on waits up to 60 s for it at start and uses its `/dev/serial/by-id/` name when it has one. Home Assistant refuses to start the add-on while the picked device is missing: for an adapter that appears late after a boot, write its path in `ebus_device` instead. |
| `ebus_usb_protocol` | `enhanced` | Add-on 0.5.0 and later: `enhanced` (passed as `enh:<path>`) or `standard` (the bare path, ebusd's plain protocol). |
| `ebusd_address` | `31` | ebusd's own bus address. Keep `31`: the settings proven from ebusd's own address are refused from another (`source_not_own`). |
| `ebusd_external` | `false` | `true`: do not start the bundled ebusd; use the one at `ebusd_host`:`ebusd_port`, which must have these definitions loaded (`--scanconfig --configpath=…`). |
| `ebusd_host`, `ebusd_port` | `127.0.0.1`, `8888` | Where ebusd answers. Leave as is with the bundled ebusd. |
| `mqtt_host`, `mqtt_port` | `core-mosquitto`, `1883` | The broker. No TLS. |
| `mqtt_username`, `mqtt_password` | *(empty)* | Empty under Home Assistant: the credentials (and the address, if left at its default) of the broker add-on are asked of the Supervisor. |
| `base_topic` | `weishaupt` | First level of every topic. |
| `writes_enabled` | `false` | Start value of the user-level write switch. See [Writing](#writing). |
| `installer_writes_enabled` | `false` | Start value of the installer-level write switch. It only acts when `writes_enabled` is on too. |
| `boiler_writes_enabled` | `false` | **25 settings tried by this project on one real boiler, the others never: read [Settings of a boiler](#settings-of-a-boiler) first.** Allows the writes to a boiler automat, on top of the two switches above. Only this option turns them on. With `ebusd_external`, grant the level to that ebusd yourself (`--accesslevel=install;boiler`). |
| `allow_stock_ebusd` | `false` | Only for `ebusd_external` with an official ebusd, which does not compute the write checksum: allow writes to the system manager, heating modules and room units with the placeholder checksum of the definitions. No effect with the bundled ebusd. |
| `max_writes_per_hour` | `30` | Hourly write budget, 1 to 200. |
| `clock_sync_enabled` | `false` | `true`: the bridge sets the date and time of the installation from its own clock every 30 minutes (first time 30 minutes after the start). It is a write: it also needs `writes_enabled`. See [Set the date and time](#set-the-date-and-time) before switching it on. |
| `report_raw_reads` | `false` | `true`: the internal ebusd starts with `--enablehex`, so that the installation report (`report` of `bridge/config/set`, asked by the companion's *Prepare an installation report*) can also read, as raw bytes, the requests of its fixed list that no definition covers yet. Reads only; the bridge sends nothing else as `hex`, but any other program on the add-on's loopback could. Without it the report keeps the reads through definitions and says the others were not possible. |
| `experimental_reads` | `false` | Bridge 0.5.0 and add-on 0.6.0 and later, with definitions 4.0.0 and later (no effect before: they carry no hypothesis). `true`: the internal ebusd is also granted the level `NOT_YET_CONFIRMED`, at which the definitions ship their **hypotheses**: values whose meaning comes from the vendor's software and is not established. The bridge reads them with the settings, publishes them marked experimental (`_experimental` in `<circuit>/state`, `experimental` in the descriptor and `bridge/metadata`), never writes them, and adds them to the installation report with what to compare on the panel and a link to a prefilled issue, so that your panel values can confirm or refute them. The hypotheses on program slots (210 in 4.0.0-rc.2, the remote controls' weekly programs) are not polled, published in `<circuit>/state` or described: they are listed in `bridge/metadata` and read in the installation report only. Only the hypotheses ebusd lists are published and described (from bridge 0.5.1: beside room units FS 2.0, ebusd does not load the remote controls' lines). Reads only. With `ebusd_external`, grant the level to that ebusd yourself (`--accesslevel=install;NOT_YET_CONFIRMED`). |
| `definitions_preview` | `false` | Add-on 0.6.0 and later (0.6.1: the release candidate 4.0.0-rc.2). `true`: the bundled ebusd and the bridge run the pre-release of the definitions the add-on bundles instead of the stable set; the first lines of the log, `bridge/info` (`definitions_set`) and the installation report say which set and version run. No effect when the build bundles no pre-release newer than the stable set, or with `ebusd_external` (the log says so). Combines with `experimental_reads`. For testing before a release. |
| `room_unit_modules` | *(empty)* | For the regulation descriptor only: which heating module drives the circuit of each room unit, by ebusd circuit, `fs2=em2,fs3=em3`. Empty: each device is described on its own. It changes neither reads nor writes. |
| `log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`, for the bridge (ebusd logs at `notice`). |

The two write switches can also be changed while the bridge runs (see [Writing](#writing)), until
the next start: **at each start these two options decide**, whatever was switched at run time
(before 0.4.1 a switch changed at run time was stored and won over the options). `bridge/info`
shows what is in force.

## Install with Docker

Outside Home Assistant the same image is built from this repository. Built and started on 64-bit
ARM; there is no published image.

```bash
git clone https://github.com/aghulas/weishaupt2mqtt && cd weishaupt2mqtt
docker build -t weishaupt2mqtt .
docker run -d --name weishaupt2mqtt --restart unless-stopped -e EBUS_DEVICE=ens:<adapter-address>:9999 -e MQTT_HOST=<broker-address> weishaupt2mqtt
```

Each add-on option is an environment variable here: `EBUS_DEVICE`, `EBUS_USB_DEVICE`,
`EBUS_USB_PROTOCOL`, `EBUSD_ADDRESS`,
`EBUSD_EXTERNAL`, `EBUSD_HOST`, `EBUSD_PORT`, `MQTT_HOST` (default `127.0.0.1`), `MQTT_PORT`,
`MQTT_USERNAME`, `MQTT_PASSWORD`, `WEISHAUPT_BASE_TOPIC`, `WRITES_ENABLED`,
`INSTALLER_WRITES_ENABLED`, `ALLOW_STOCK_EBUSD`, `MAX_WRITES_PER_HOUR`, `CLOCK_SYNC_ENABLED`,
`ROOM_UNIT_MODULES`, `REPORT_RAW_READS`, `EXPERIMENTAL_READS`, `DEFINITIONS_PREVIEW`, `SCAN_ADDRESSES` (default `08`), `LOG_LEVEL`. Only as environment variables, in seconds: `POLL_PASSIVE_INTERVAL` (15),
`POLL_CYCLIC_INTERVAL` (60), `POLL_PROGRAM_INTERVAL` (3600: settings, counters and programs),
`POLL_FAULTS_INTERVAL` (3600: fault memory), `CLOCK_SYNC_INTERVAL` (1800). In bytes, from 0.5.1: `MQTT_MAX_PAYLOAD` (1900000, under Mosquitto 2.1's default limit of about 2 MB), the largest message the bridge sends; lower it for a broker that takes less (EMQX: 1 MB by default). Give `-e MQTT_USERNAME=… -e MQTT_PASSWORD=…` where the broker asks for a login.
Differences from the add-on:

- `WEISHAUPT_STATE_FILE` was removed in 0.6.0 (used up to 0.4.0 for persisted write switches, and cleaned up at startup from 0.4.1 to 0.5.x).
- A serial adapter can be passed with Docker's `--device` and named in `EBUS_DEVICE`
  (`enh:/dev/ttyUSB0` for the enhanced protocol); that was not tried.
- The container exits when ebusd or the bridge does; `--restart unless-stopped` starts it again.
  Its Docker health check asks the bundled ebusd for `info` every minute once the bridge runs.
- `DEFINITIONS_PREVIEW=true` is the add-on's option `definitions_preview`: the bundled ebusd and the bridge run
  the pre-release of the definitions the image bundles (4.0.0-rc.2 by default) instead of the stable set; the
  first lines of the log say which set runs. No effect with `EBUSD_EXTERNAL=true`. The build arg
  `DEFS_PREVIEW_VERSION` (with `DEFS_PREVIEW_SHA256` and `DEFS_PREVIEW_METADATA_SHA256`, from that release's
  `sha256sums-<version>.txt`) picks another pre-release; empty, none is bundled.
- A container runs in UTC unless told otherwise: give `-e TZ=<your time zone>` (for example
  `Europe/Paris`) **before any use of the clock**, or the installation would be set to UTC.

Without a container, against an ebusd you run yourself with the definitions loaded (Python 3.11 or
later; the install must be the editable one, `-e`, for the bridge to find its metadata file):

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e .
EBUSD_HOST=<ebusd-address> MQTT_HOST=<broker-address> \
  WEISHAUPT_METADATA_PATH=<path>/weishaupt-metadata-<version>.json python3 -m weishaupt2mqtt
```

`weishaupt-metadata-<version>.json` is a file of the release of the definitions that ebusd has loaded: take the same version.
Without `WEISHAUPT_METADATA_PATH` the bridge takes `data/metadata.json` of this repository, which is that of the definitions
1.3.1: with it, what later definitions added is neither read nor written.

## First start

The log of a start, here without a bus (ebusd's lines carry milliseconds and a `[bus …]` tag, the
bridge's lines `weishaupt2mqtt.bridge`):

```text
Waiting for internal ebusd on 127.0.0.1:8888...
2026-11-27 11:40:46,377 INFO weishaupt2mqtt.bridge: Connected to ebusd (26.1.p20261120), definitions 1.3.1, circuits=['broadcast'], checksum=unknown
```

- The `Connected to ebusd` line comes about **half a minute** after the start (the bridge waits for
  ebusd's scan of the bus) and names the device codes found (ebusd and the topics call them
  *circuits*; see [Words used here](#words-used-here)). With the devices answering, `circuits=`
  lists them and the line ends with `checksum=present`. A device found later by the scan is added
  by itself (`Discovered new circuits`), read in full at once, and the checksum probed again. A
  device ebusd lists but has loaded no definitions for (its scan failed, on a noisy bus) is not
  read: the bridge logs `ebusd lists [...] but holds no definitions of them yet` and shows it under
  `circuits_waiting` in `bridge/info` until ebusd's scan gets through. A boiler the definitions do not cover is not read
  either: its address is under `boilers_without_definitions`.
- `circuits=['broadcast']` alone and `checksum=unknown`, as above, mean ebusd found no device.
  Lines `[bus error] unable to open <address>:9999` repeated every few seconds mean ebusd does not
  reach the adapter: check `ebus_device` and that nothing else holds the adapter. The bridge then
  publishes `offline` on `weishaupt/bridge/state`, and `online` by itself once ebusd has a signal.
- `Bridge state offline: <reason>` and `Bridge state online: reading again` mark each change of
  `weishaupt/bridge/state` after the start (reasons under [Check that it works](#check-that-it-works)).
- `Reading pass <n>, step <name> failed`, followed by a Python traceback, is an error inside the
  bridge: reading goes on with the next step, and the error is worth a report (see
  [Report a problem](#report-a-problem)).
- `MQTT connection error (…); reconnecting in 5 s` means the broker refuses or is not reached.
- With `ebusd_external` and no ebusd answering, the bridge stops at once with
  `EbusdConnectionError: cannot connect to ebusd`.

Under Home Assistant the log starts with `Supervisor token detected, checking for MQTT service...`.

## Check that it works

Subscribe to everything under the base topic. In Home Assistant: *Settings → Devices & services →
MQTT → Configure → Listen to a topic*, `weishaupt/#`. With the Mosquitto tools:

```bash
mosquitto_sub -h <broker-address> -u <user> -P <password> -t 'weishaupt/#' -v
```

The commands of this README leave `-u <user> -P <password>` out: add them where the broker asks for
a login (the Mosquitto broker add-on does). To publish from Home Assistant instead of a shell:
*Developer tools → Actions → `mqtt.publish`*, with the topic and the payload of the command.

What must appear, all retained (they are there at once for a new subscriber):

| Topic | Content |
|---|---|
| `weishaupt/bridge/state` | `online` while values are being read, `offline` otherwise |
| `weishaupt/bridge/info` | versions, `"bus_signal"`, `"health"`, `"circuits"`, the write switches and the budget |
| `weishaupt/bridge/metadata` | the metadata of the definitions, for the circuits present: from 0.5.1 the index of its parts, the full messages in `weishaupt/bridge/metadata/<circuit>/<n>` (see the contract) |
| `weishaupt/bridge/descriptor` | the regulation descriptor: the control loops of every device on the bus (heating circuits, cascade, hot water, boilers), and where each value is read and written (first version, see the contract) |
| `weishaupt/<circuit>/state` | one JSON object per device code, keyed by message name, with `"_updated"` |
| `weishaupt/<circuit>/program/<id>` | one per weekly program, by day |
| `weishaupt/bc1/faults`, `weishaupt/bc2/faults`, `weishaupt/ob/faults` | fault memory of the boilers, the most recent fault first, and their fault counters |

`bridge/info` with the bus connected (versions and checksum as read on the test installation;
`"circuits"` holds the device codes found on yours):

```json
{"bridge_version": "0.1.9", "definitions_version": "1.3.1", "ebusd_version": "26.1.p20261120",
 "run_time_checksum": "present", "bus_signal": true,
 "health": {"ok": true, "reason": null, "detail": null, "since": "2026-11-27T11:41:02+01:00"},
 "circuits": ["bc1", "bc2", "ka", "em1", "em2", "em3", "fs1", "fs2", "fs3", "broadcast"],
 "writes": {"enabled": false, "installer_enabled": false, "allow_stock_ebusd": false,
            "used_last_hour": 0, "max_per_hour": 30},
 "clock": {"writable": true, "last_sync": null, "outside_temp": null}}
```

The first pass reads every setting, the programs and the fault memory from the devices and is
slow: on the test installation it took about a quarter of an hour before all topics were there.
After it: live values are refreshed every 15 s from what
ebusd hears and every 60 s for the values it must ask for, settings and counters every hour,
programs and fault memory from the devices once a day, the fault memory also when its pointer or a
counter says there is a new fault. A setting changed on a controller itself
can therefore take an hour to show; `{"refresh": "<circuit>/<message>"}` on
`weishaupt/bridge/config/set` reads one at once.

**What `online` means.** `bridge/state` is `online` while the bridge is connected to the broker,
ebusd answers, ebusd has a signal on the bus and the reading loop works; otherwise `offline`.
`"health"` in `bridge/info` gives the reason and since when:

| `"reason"` | Meaning | Look at |
|---|---|---|
| `ebusd_unreachable` | ebusd does not answer | the log: did ebusd stop? |
| `no_bus_signal` | ebusd runs but hears nothing | the adapter (power, network, `ebus_device`), another program holding it, the bus |
| `reading_failed` | the last reading pass ended on an error, named in `"detail"` | the log; report it |
| `reading_stalled` | the reading loop did nothing for five minutes | the log; restart the bridge; report it |

A lost bus is noticed within about a minute, plus the time ebusd takes to give its signal up.
`bridge/info` is published again whenever one of its fields changes. For one device, `"_updated"`
in its `state` topic still carries the time of the last change of any of its values.

## Use it from Home Assistant

**With the integration [ha-weishaupt](https://github.com/aghulas/ha-weishaupt)**: it builds the
devices, entities, the panel and the confirmations from these topics, through Home Assistant's
MQTT integration.

- **A new installation (integration 1.5.0 or later):** with the bridge running and
  `weishaupt/bridge/state` at `online`, *Settings → Devices & services → Add integration →
  Weishaupt → Weishaupt2MQTT (MQTT bridge)*, and give the base topic (`weishaupt`). No ebusd
  add-on is needed. Run in the integration's tests; not yet done on a real Home Assistant.
- **An existing entry in the ebusd mode (1.4.0 or later):** stop the ebusd add-on, start the
  bridge, then on the entry *⋮ → Reconfigure → Weishaupt2MQTT (MQTT bridge)*, give the base topic,
  submit. Devices, entities and history are kept. That is the path taken on the test
  installation.
- Versions 1.4.0 and 1.4.1 cannot create an entry with the bridge alone: update the integration
  first.

The integration's README, *With Weishaupt2MQTT (MQTT)*, says what differs in this mode.

**Without it**, declare MQTT sensors yourself, for example:

```yaml
mqtt:
  sensor:
    - name: "Outside temperature"
      state_topic: "weishaupt/ka/state"
      value_template: "{{ value_json.OutsideTemp }}"
      unit_of_measurement: "°C"
      availability_topic: "weishaupt/bridge/state"
```

Message names are those of the definitions (the release notice of the definitions lists the
writable ones; `bridge/metadata` describes them all, with labels in English and French, and from the
definitions 3.0.1 in German and Dutch too).

## The regulation descriptor

From 0.1.9 on the bridge publishes one more retained document, `weishaupt/bridge/descriptor`. For
every device that answers, it names the control loops (each heating circuit, the boiler cascade, hot
water, each boiler: setpoint, measured value, actuators) and gives, for each value, the topic and
the JSON Pointer it is read at, its unit, its bounds and where it is written. A client can draw a
regulation and write a setting from this document alone, without a table of topics of its own.

```bash
mosquitto_sub -h <broker-address> -t weishaupt/bridge/descriptor -C 1
```

- **It informs clients; it controls nothing.** The bridge does not read it back, the write guards do
  not depend on it, and `bridge/metadata` is unchanged. The integration ha-weishaupt does not
  subscribe to it.
- The format is specified in [docs/regulation-descriptor.md](docs/regulation-descriptor.md), with
  its JSON Schema beside it; what this bridge puts in the document is in
  [docs/mqtt-contract.md](docs/mqtt-contract.md).
- **`room_unit_modules`.** Which heating module drives the circuit of each room unit is a fact of
  your installation that the definitions do not hold. Give it as `fs2=em2,fs3=em3` and the heating
  circuit of a room unit also names the pump and the mixer of its module. It changes the descriptor
  only, neither reads nor writes.
- **Units.** A unit is the one of the definitions. With definitions older than 2.2.0 three live
  values of each boiler have none (ionisation signal, set and actual fan speed) and carry
  `"unit": null`.
- **First version, not checked on a bus.** It was built and tested against a simulated bus only.
  Which value is the setpoint, the measured value or the actuator of the cascade, of a boiler, of
  hot water and of the system manager's own circuit is read from the manuals. The fields may still
  change.
- If the document cannot be built, the bridge logs the error, clears the retained topic and goes on
  reading and writing.

## Writing

Nothing is written unless a command arrives on a `set` topic **and** the matching switch is on.

| Level | Settings | Topic | Needs |
|---|---|---|---|
| 1, user | room temperatures (normal, setback, frost protection), slope, summer/winter changeover, holiday settings, hot-water setpoints of the room units, operating mode of the heating circuits… (56 settings with the definitions 4.10.0), weekly programs | `weishaupt/<circuit>/set`, `weishaupt/<circuit>/program/<id>/set` | `writes_enabled` |
| 2, installer | every other writable setting of the system manager, heating modules and room units (flow limits, control variation, legionella, cascade, circuit type, inputs and outputs…: 130 settings with the definitions 4.10.0) | `weishaupt/<circuit>/installer/set` | `writes_enabled` and `installer_writes_enabled`, and `"confirm": true` in the payload |
| 3, boiler | minimum pump speed (P42) of a WTC-A with software 03.15 at address 08 (`ga315`) | `weishaupt/ga315/boiler/set` | both of the above and the option `boiler_writes_enabled`; `"expected"` and `"confirm": true` in the payload |
| other boilers and their other settings | `bc1` to `bc5`, `ob`, `ga12`, `ga306`, `ga216`, and the automats at places 2 to 5 (`ob_2`, `ga12_3`…) | none | read only, always |

The field `"mqtt_level"` of each message in `bridge/metadata` says `user`, `installer` or
`readonly`. With definitions before 4.0.0 fewer settings are at the user level (room normal and setback
temperature, hot-water setpoint). The years of the holiday dates (`HolidayStartYear`, `HolidayEndYear`)
are writable from the definitions 3.9.0; before, they had no established range and were read only. The
holiday dates of room unit 2 are those of room unit 1, and are written on `fs1`.
`ControlVariation` of the room units is a value list from the definitions 3.0.0, written by name at the
installer level:

```bash
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/fs1/installer/set -m '{"ControlVariation": "OutsideAndRoom", "confirm": true}'
```

The names are `ConstantFlow`, `Outside`, `OutsideAndRoom` and `Room`; the raw value 0 to 3 is
taken too. It changes how the circuit is regulated (constant flow, weather-compensated, with the
room temperature): note the value first. A setting named by the name it had before a release
renamed it (`HolidayStartThird`) is the setting of its name now; the result says `requested_as`.

The definitions 4.9.0 make 97 more settings writable. Which ones, at which level and with which values is what the
definitions say (`mqtt_level` and `write` of each message in `bridge/metadata`). To change them from Home Assistant, use the
integration ha-weishaupt 2.17.0 or later; 2.16.0 and earlier only show them. Two kinds are new, from the bridge 0.7.0:

- **A list that is only partly writable**, such as the operating mode of a circuit (`OperatingMode`, user level; that of the
  system manager `ka`, which acts on every circuit, is at the installer level). It takes
  only the entries the definitions allow (`write.values`). The others, `BoilerStandby` for example, are still shown when
  the device holds them; asking for one is refused with `not_writable`.
- **A time of day**, such as the start of the legionella protection (`LegionellaStartTime`, installer level): quarters of
  an hour, `"00:00"` to `"23:45"`.

```bash
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/fs1/set -m '{"OperatingMode": "HeatingProgram1"}'
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/ka/installer/set -m '{"LegionellaStartTime": "22:15", "confirm": true}'
```

**Before you set a room unit to `Standby`, note the years of its holiday dates** (`HolidayStartYear`, `HolidayEndYear`).
After Standby and back they are 0. Write them again once the room unit is back in its mode, and check that they are read
back. This was seen on room units with software 27.26; the day and the month were kept.

**Read the `description` of a setting in `bridge/metadata` before you change it.** It says what else the write does. Another
heating circuit type (`HeatingCircuitType`), for example, resets the slope and can change the maximum flow temperature: note
both before, check both after. The function of an output (`OutputMFA1Function`…) must match what is connected to it.

A setting that `fs2` shares with `fs1` is written on `fs1`; on `fs2` it is refused with `shared_with`, and `detail` says
where it is kept.

### Switch writes on and off

```bash
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/bridge/config/set -m '{"writes_enabled": true}'
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/bridge/config/set -m '{"installer_writes_enabled": true}'
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/bridge/config/set -m '{"writes_enabled": false}'
```

The answer comes on `weishaupt/bridge/result` (`"status": "ok", "changed": {…}`) and
`bridge/info` shows the new state under `"writes"`. With the integration, its **Writes** switch
sends the first and the third of these; switching it off also switches the installer level off,
and nothing in the integration switches the installer level on: send the second command yourself
before changing an installer-level setting from the integration, and again after each time its
**Writes** switch was off. A switch changed this way lasts until the bridge restarts: then the
options `writes_enabled` and `installer_writes_enabled` are in force again.

### Settings of a boiler

The minimum pump speed (P42) of a WTC-A with software 03.15, and, with definitions that open them, thirty settings of a WTC-GB with
software 11.04 under a system manager.

**P32 of a WTC-GB** (`bc1`, `bc2`, setting `SupplySwitchDiff`, 1 to 7 K) is written in the memory of the boiler: the bridge reads all the
stored settings twice, computes their check byte with the new value and sends both in one telegram. On one
boiler, its burner off, this code wrote 5 K in place of 4 K and put 4 K back; both writes were confirmed and no other setting moved. Whether the
boiler then works with the new value was not seen. The bridge also refuses a value the other flow settings do not allow: P30 + P32 above P31, P31 + P32 above 85 °C.

**Twenty-four more settings of a WTC-GB** go the same way: P14, P15, P18, P20, P23, P30, P31, P34, P36 to P38, P40 to P51 and P70. Each was
written on one real boiler by one step, its burner off, and put back. The boiler was not seen running with the new values. Limits that
depend on another setting are computed from the boiler: P18 not above P31, P44 not above A33, P45 not below A33. "Off" of P42 and P70 is not offered, as its
stored value is not known. P48 works only with the pump mode P43 that uses it, P18 only when an input calls for it.

**Five were never written on a real boiler**: A14, A33 and, on a boiler without a flue gas
damper, P13, P16 and P17. With a damper the boiler imposes these three: they are not offered, and a write is refused.

**What to know of some of them.** P34 goes from 0 to 15 min, 0 is off; P47 from 1 to 7 K. P13 to P17 say what is
wired to the outputs and inputs: a wrong choice stops or starts a pump. P23 (frost protection, -10 to 10 °C): a lower value starts the
protection later, and pipes may freeze. P36, P37 and P38 (burner rating, %): P36 not above P37 nor P38, P37 not below A14, and P36 not below
the lowest rating of the boiler, which depends on its model (26, 23 or 22 %). The bridge does not know the model: it takes
the lower of P36 and A14, which have the same lowest value, or 26 % when both are higher. A14 (rating during the heating delay, not above P37)
and A33 (pump output during pre-purge, from P44 to P45) are not in the menus of the boiler: if their write fails, only the service tool of
the vendor can put the value back, not the panel. The log names the five settings at the start.

What follows holds for both boilers, but for the check byte: the warning is about P42 of the WTC-A.

> **Before you turn this on.** This write is not proven like the others. One owner of a WTC 25-A with software 03.15 reports writing P42
> this way and reading it back; the raw answers were not given. Whether the boiler then renews the check byte of its stored
> settings was not seen on a real boiler, and this bridge wrote P42 to a simulated boiler only. If the byte is not renewed, the
> boiler may lock with fault 51 (settings not valid), at once or at its next start: no heating and no hot water until its settings
> are entered again. Do it only when you can stand at the boiler, and note all its settings (P10 to P72) first.

```bash
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/ga315/boiler/set -m '{"setting": "PumpSpeedMin", "value": 41, "expected": 40, "confirm": true}'
```

`expected` is the value the boiler has now. The write takes about three minutes: the bridge waits for the next status of the
boiler, refuses when the burner is on or hot water is being heated (try again later), reads the stored settings and their check
byte, sends the value, and reads everything again after two minutes. A fault the boiler reports meanwhile, or a boiler that
sends no status any more, makes the write `doubtful` too. It refuses beside a system manager and while the boiler reports a fault. If the result is
`doubtful`, do not switch the boiler off. Set the value it names under `restore` at the panel of the boiler (shown already: change it and
set it back), check that the boiler runs, and then send
`{"boiler_unblock": true}` on `weishaupt/bridge/config/set`. Until then the bridge writes to no boiler, also after a restart
or a power cut: it keeps this in `/data/boiler_write.json` (`BOILER_STATE_FILE`). Outside Home Assistant, mount a folder there
that outlives the container; without the folder it writes to no boiler.

**`ok` covers the three minutes of the write, no more.** A fault that shows up only after the check, at the next start of the
boiler for example, is not seen: the bridge says nothing and blocks nothing. Watch the boiler through its next start.

Details: [docs/mqtt-contract.md](docs/mqtt-contract.md), "Settings of a boiler".

### Write a setting

Subscribe to the results first, then publish:

```bash
mosquitto_sub -h <broker-address> -t 'weishaupt/+/result' -t weishaupt/bridge/journal -v
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/fs1/set -m '{"RoomNormalTemp": 20.5, "correlation_id": "a1"}'
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/fs1/installer/set -m '{"SupplyMaxTemp": 75.0, "confirm": true}'
```

**Which copy to write.** A room unit (`fs1`–`fs3`) and the heating module of the same circuit
(`em1`–`em3`) each hold a copy of the circuit settings (curve, flow limits, room setpoints). On
the test installation the regulation follows the room unit's copy; changing the heating module's
copy did not move the flow setpoint. Write the `fs` one unless you know your installation differs
(notice of the definitions, *Known limits*).

**Values scaled by a multiplier (definitions 2.0.0).** A negative divisor `-N` in the definitions means
ebusd multiplies: the value is the register value x N, and the bridge writes value / N. The only such setting
is `SwitchOnRuntime` (`fs1`, `fs2`, `fs3`, installer level): since 2.0.0 it is in **minutes**, 0 to 240 in steps
of 15 (`15` writes register value 1); until 1.6.0 it was the raw number, 0 to 10, in `min`. A value that is not a
multiple of the step (3 or 50, say) is refused with `invalid_step` before anything is sent: ebusd itself would
round it silently. The values published on `weishaupt/<circuit>/state` and in a result are whole numbers of
minutes. The bridge accepts definitions 0.6.0 up to, not including, 6.0.0 (0.5.0 to 0.6.9: up to 5.0.0; 0.2.0 to 0.4.7: up to 4.0.0; 0.1.12
and earlier were made for up to 2.x). For another release than the default one, build the image with
`--build-arg DEFS_VERSION=<version> --build-arg DEFS_SHA256=<sha256 of weishaupt-ebusd-config-<version>.tar.gz> --build-arg DEFS_METADATA_SHA256=<sha256 of weishaupt-metadata-<version>.json>`,
the two SHA-256 taken from `sha256sums-<version>.txt` of that release (the image bundles the metadata of the
default version; the build stops when it does not match `DEFS_VERSION`). See
[Definitions 3.x](#definitions-3x) for what changes with 3.x.

For each setting the bridge: checks level, topic, step and range without touching the bus; reads
the present value from the device (and the linked setting: setback stays at or below normal, flow
minimum at or below maximum); writes; reads back from the device. The result, on
`weishaupt/<circuit>/result` and on `weishaupt/bridge/journal`:

```json
{"timestamp": "…", "correlation_id": "a1", "kind": "setting", "circuit": "fs1",
 "target": "RoomNormalTemp", "requested": 20.5, "source": "ff", "status": "ok",
 "before": 21.0, "after": 20.5}
```

| `status` | Meaning |
|---|---|
| `ok` | written, and read back with the requested value |
| `unchanged` | the device already held the value; nothing sent |
| `confirmation_required` | installer-level setting without `"confirm": true`; nothing sent; the answer carries `current`, `min`, `max`, `unit` (`values` instead of `min` and `max` for a value list), and `note` where the definitions say what to know before the write |
| `refused` | blocked before any write; `reason` and `detail` say why |
| `not_taken` | sent and acknowledged, but the read-back shows another value |
| `error` | ebusd or the bus failed |

Refusals you will meet: `writes_disabled`, `installer_writes_disabled`,
`installer_topic_required` (an installer-level setting sent to `/set`), `wrong_level_topic` (a
user-level setting sent to `/installer/set`), `out_of_range`, `invalid_step`, `linked_bound`,
`rate_limit`, `register_interval`, `read_only` (also the answer for a name the bridge does not
know, and for any setting while the device was not found), `shared_with` (the value is kept by
another device: write it there), `no_room_unit` (a heating module, `VersionMajor` 323 or 372, answers at the address of
the room unit `fs1`, `fs2` or `fs3`: use the settings of `em2` or `em3`), `not_writable` (a value that is only read), `invalid_payload`.

Results and the journal are **not retained**: a subscriber that connects later does not see them.
Publish commands unretained (no `-r` with `mosquitto_pub`): from 0.4.1 a command the broker keeps
retained is not carried out when the bridge connects; it is cleared from the broker, with a
warning in the log.

### Write a weekly program

Program ids: `heating1`, `heating2`, `heating3`, `dhw_stored`, `circulation_stored` on the room
units; `dhw`, `circulation` on `em1`. The number in `heating1`–`heating3` is the number of the
program in the room unit, which holds three heating programs to choose from; it is not a heating
circuit (the circuit is the `fs1`–`fs3` of the topic). On the test installation hot water and
circulation follow the programs of `em1`; the `…_stored` ones of the room units are kept there
and not used (notice of the definitions). The retained topic `weishaupt/<circuit>/program/<id>` shows
each one with `"writable"`; on the test installation the programs of `fs2` are kept by `fs1`
(`"shared_with"`) and written there.

```bash
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/fs1/program/heating1/set -m '{"days": {"1": ["06:30-18:00"], "6": []}}'
```

Days are `"1"` (Monday) to `"7"`; a day is a list of at most three `HH:MM-HH:MM` periods on
quarter hours, not overlapping; `[]` is off all day; days not named are left alone. Only the slots
that differ are written, and none is written if they do not all fit in the hourly budget
(`program_limit`).

### Set the date and time

The system manager, or the room unit where there is none, broadcasts the date and time once a minute
and takes over the time of any such broadcast it hears. The bridge can send one, carrying the clock of
the machine it runs on:

```bash
mosquitto_pub -h <broker-address> -q 1 -t weishaupt/bridge/config/set -m '{"sync_clock": true}'
```

- **Check the bridge's clock and time zone first**: the whole installation takes them, programs
  included. Home Assistant gives its time zone to its add-ons; with Docker, see
  [Install with Docker](#install-with-docker). Either way, compare `"requested"` in the first
  answer with your own clock.
- It needs `writes_enabled` and counts as one write of the hourly budget. `"clock"` in
  `bridge/info` must show `"writable": true` (ebusd loaded the write line of the broadcast, which
  it does once it has found the devices).
- The broadcast goes out at second 00 of the next minute, so the answer on
  `weishaupt/bridge/result` (and the entry on `weishaupt/bridge/journal`, `"kind": "clock"`) comes
  up to a minute after the command. Other commands wait meanwhile.
- Nothing is sent, and the answer is `refused`, when ebusd has not heard such a broadcast yet
  (`clock_unknown`: wait a minute after a start), or when the broadcast could not go out within 2 s of second 00 (`clock_late`: sent late it would set the installation behind; ask
  again).
- The option `clock_sync_enabled` does the same every 30 minutes, the first time 30 minutes after
  the start. With writes off each attempt is refused (`writes_disabled`) and nothing else happens.
- To undo: there is nothing to restore; set the time again, here or on the system manager.

**Checked on two installations without a system manager**, each with one WCM-FS room unit as the clock
master (software 96.34 and 27.30): with `clock_sync_enabled`, both took over the date and time the
bridge sent. Beside a system manager, the bridge's own sending was only run against a simulated ebusd;
the telegram and the timing are those the integration
[ha-weishaupt](https://github.com/aghulas/ha-weishaupt) uses for its *set clock* button, which was
checked on the test installation. Watch the time shown on a room unit after the first use.

### The guards, in one place

- Two switches, both off by default; the installer level needs both, and a `"confirm": true`.
- Boiler automats are not written, except the one of [Settings of a boiler](#settings-of-a-boiler), with a switch and a
  sequence of its own. Nor is a setting the definitions give no write conditions (the order of the boilers
  in the cascade, for example).
- Range, step and linked bounds are checked against the device's present values.
- Every write is read back from the device; `ok` means the device holds the value.
- At most `max_writes_per_hour` writes in any hour (default 30), and at least 10 s between two
  writes of the same register. The count is kept in memory: a restart clears it.
- ebusd accepts from the bridge only reads and two forms of write (one 16-bit register, the clock
  broadcast), each matched against a write line of the definitions before it is sent.
- **Do not write while the vendor's service tool is connected to the bus**: both use the address
  `ff`.

## Undo, and going back

- **A setting:** write the old value the same way. It is the `"before"` of the result; note it,
  because results are not retained. The present value is also in the retained
  `weishaupt/<circuit>/state` before you write.
- **A program:** note the retained `weishaupt/<circuit>/program/<id>` before you write, and send
  its `"days"` back.
- **Stop all writing:** `{"writes_enabled": false}` on `weishaupt/bridge/config/set`, then check
  `"writes"` in `bridge/info`. Set the add-on option to `false` as well, so that writes stay off
  after the next start (the options decide at each start; before 0.4.1 a stored value won).
- **Stop the bridge:** stop the add-on or the container. Nothing stays on the heating system: the
  controllers go on by themselves with the settings they hold. The retained topics stay in the
  broker with their last values and `bridge/state` turns `offline`.
- **Remove the bridge:** stop and uninstall the add-on (or remove the container and its volume);
  that also deletes its data folder. To clear the retained topics from the broker:
  `mosquitto_sub -h <broker-address> -t 'weishaupt/#' --remove-retained -W 5` (it clears every
  retained message it receives during five seconds; the option exists in the Mosquitto 2 tools,
  and was not run against the test installation). The add-on repository can then be removed from
  the store.
- **Back to a plain ebusd:** stop the bridge, start your ebusd add-on again; in the integration,
  *⋮ → Reconfigure → ebusd (the list, and which one to use)*.
- **Back to an earlier version of the add-on:** the store offers only the latest. Make a backup of
  the add-on (Home Assistant backup) before an update and restore it.

## Definitions 4.0: access levels and hypotheses

The bridge 0.5.0 and later reads the definitions 0.6.0 up to, not including, 5.0.0 (from 0.7.0: 6.0.0). From 4.0.0
the definitions put ebusd
**access levels** on some lines, and ebusd neither lists nor writes nor reads a line whose level its client was not
granted:

- `install` on the write line of the settings the panel shows on its installer level (41 write lines with 4.0.0, 128 with 4.9.0, 130 with 4.10.0; at first every
  setting of the system manager, the supply bounds of the modules and room units, and the boost, control variation,
  frost limit and switch-on runtime of the room units). The add-on's ebusd is started with `--accesslevel=install` always: the bridge's own
  installer switch (`installer_writes_enabled`) stays the gate. An external ebusd needs that option, or the bridge
  says `install_level_missing` in `bridge/info` and those settings stay read only.
- The bridge takes its installer level from that line: with 4.0.0 a write of level `install` is an installer write,
  a write without a level a user write, whatever its risk class. The slope, the frost room temperature and the
  summer/winter changeover of the modules and room units (on the panel's user level) become user writes
  (`<circuit>/set`, no confirmation), the holiday dates too, and the system manager's hot-water setpoint an
  installer write. A script that wrote one of them on the other topic is refused (`installer_topic_required`
  or the reverse). With metadata before 4.0.0 the risk class decides, as before.
- `NOT_YET_CONFIRMED` on every line of a **hypothesis**: see the option `experimental_reads`.
- `service`, from 4.1.0, on the **alternate paths**: second reads of values the definitions establish otherwise
  (register reads of the oil automat's statistics and of the boilers' burner hours, the system manager's hot-water
  and circulation programs), for checking those values on a test bench. They are under the metadata's key
  `alternates`, never in `messages`. The add-on does not grant `service`, an external ebusd needs no such option,
  and the bridge neither reads nor describes them nor publishes the key (0.6.0 and later).

With an **external ebusd**, keep its definitions and the metadata of the bridge on the same release. The bridge writes a
setting only when ebusd loaded the write line the metadata describes: until both match, those that differ are read only.
4.8.0 changes the number type of 54 settings (setpoints, flow limits, holiday dates, most settings of the system
manager), 4.7.1 that of 19 others (legionella, slope, setback temperature, holiday level, control variation). With an ebusd
still on 4.8.0, the 97 settings 4.9.0 adds are read only; still on 4.9.0, the hot-water switching differential of the room units
`fs1` and `fs3` is, and no boiler is written.

## Definitions 3.x

The bridge reads the definitions 2.x and 3.x, 3.9.0 included from 0.4.7 (0.2.1: up to 3.1.x). Of 3.x, load 3.0.1 or later:
3.0.0 is a pre-release with the same ebusd files, and 3.0.1 adds German and Dutch to the labels (`languages`
`en`, `fr`, `de`, `nl`). The names the bridge gives the regulations of the descriptor have the same
four languages, and from 0.6.9 Italian and Polish too. 3.0.1 also describes the heating curve of the room units (`curve_formulas`,
`curves`): the bridge passes it on `bridge/metadata` as it is, and does not evaluate it. What a
client sees change with 3.x (the contract has the detail, *With the definitions 3.0.0 and later*):

- `fs1`–`fs3/state`: `HolidayStartYear` and `HolidayEndYear` in place of `HolidayStartThird` and
  `HolidayEndThird`; `ControlVariation` is a name (`"Outside"`), no longer a number.
- `ka/state`, under a system manager: `Status`, the status the manager broadcasts, with
  `boilerdemand`, `dhwload`, `decoupletemp` and `heatdemandtemp` where `broadcast/KaStatus` had
  `flame`, `dhwpump`, `supplytemp` and `supplysettemp`.
- `ob/state`, on an oil boiler WTC-OB: `Status`, with the oil automat's operating phases, flame,
  solenoid valves, cutoff, heating release and diverter valve.
- The boiler status bits `fan` and `burnerstatus` are `powerrequested` and `powerrequesttaken`
  (`broadcast/KaStatus`, `ka/Boiler1Status`, `ka/Boiler2Status`, and `ka/Status`).
- `broadcast/state`: no `KaStatus` where a system manager or an oil boiler is on the bus. A gas
  boiler without a manager keeps it.
- `bridge/descriptor`: `ka/Status` and `ob/Status` are parameters, watched by the cascade and by
  the oil boiler; `broadcast/KaStatus` and then the device `system` are left out where superseded.

With 3.1.0 byte 6 of the boiler status is `storagetemp`, a storage tank temperature, in place of
`fluegastemp`; the gas boilers WTC-A (`ga12`, `ga315`) are read, never written; `ka/DeCoupleMaxTemp`
is a heating engineer level setting (the contract has the detail, *With the definitions 3.1 and
later*).

With 3.2.0 two names of the oil boiler WTC-OB change: `SensorValues.systempressure` is
`SensorValues.waterpressure`, `SystemPressureMin` is `WaterPressureMin` (on `ob/state`). And under a
system manager with a WTC-OB or a WTC-A, ebusd decodes the manager's status as `ka/Status` from
3.2.0: the bridge 0.4.0 reads it there (`manager_status` of `bridge/info`) and not the automat's
`Status`. With 3.2.1 `ka/DeCoupleMinTemp` is 8 to 78 °C, and the gas boilers' `Inputs` and
`Outputs` are read on demand (the contract has the detail, *With the definitions 3.2 and later*).
A bridge before 0.4.0 must not be given the metadata 3.2: it names neither case.

With 3.3.0 a cascade has up to four gas boilers (`bc3` at 38 and `bc4` at 78, the file of `bc1` and
`bc2`) and up to eight heating circuits (modules `em4` to `em8` at 53 to 57, settings read only).
The bridge reads them by their device type, as the others: `boiler3`, `boiler4`, `module4` to
`module8` in the descriptor, never a write to `bc3` or `bc4`. From 0.4.2 the cascade of the
descriptor watches the flow and return temperatures of every boiler that answers; the manager
itself reports the status and load of the first two only (`ka/Boiler1…`, `ka/Boiler2…`).

With 3.4.0 the WRSol 2.0 solar controller is read (file `tem/15..sol.SW2522`, circuit `sol` at 15,
device `solar`): buffer top and bottom, collector and its daily maximum every minute, partial and
total yield and the collector pump hours every hour, on `weishaupt/sol/state`. It has no write and
no regulation in the descriptor. A system manager is at 15 too: the file ebusd loaded there decides
which device is present. From 0.4.3 a counter the definitions give no polling class (these three,
and the boilers' `BurnerServiceHours`) is read with the settings; up to 0.4.2 it was never read. A state without a polling class (`MixerPump`, `H1Status`, the outputs of the
system manager) is read every minute; up to 0.6.0 it was never read.

With 3.5.0 the heating modules' `HcMode` is read with its corrected layout: `supplyhcsettemp` in
whole degrees and 1/256, `roomtemp` in whole degrees (-100, published as `null`, when the room unit
has no sensor). The keys are the same; the values shift slightly. Run the bridge with the
definitions it ships with: it takes the values in the order ebusd answers them. From 0.7.0 it compares the names of
the fields, and leaves out a message that differs (`mismatched_messages` of `bridge/info`, and the log); this change of
3.5.0 kept the names, so it does not show there. 3.5.0 also adds two
read-only settings of the automat 03.15, `ga315/InstallerParameters2` (P20) and
`InstallerParameters3` (P30).

With 3.7.0 the WRSol's circuit is `wrsol` (on `weishaupt/wrsol/state`), and its tank temperatures are
`StorageTopTemp` and `StorageBottomTemp` (sensors TSO / TSU) where 3.4 to 3.6 had `BufferTopTemp` and
`BufferBottomTemp`; the other five keep their names. From 0.6.0 the deprecated `sol/state` alias is removed and any retained `sol/state` from an earlier run is cleared. 3.7.0 also adds five read-only settings of the WTC-A automats
(`ga12/InstallerParameters2` and `3`, `ga315/InstallerParameters0`, `4` and `5`), and the operating
mode `BoilerStandby` (20) of the room units and heating modules.

3.8.0 adds the WRSol's solar pump speed (`CollectorPumpSpeed`, %, on `wrsol/state`) and the oil
automat's own warning and fault list (`wtc-ob-faults`): the descriptor's fault block of the oil boiler
carries its codes and labels in `catalogue`, as the history's `number` names them.

3.9.0 adds 25 read-only settings the vendor tool reads on its screens (system manager, heating
modules `em2` / `em3`, room units), none of them writable before the definitions 4.9.0, which open 20 of them. It gives the room units' holiday years
`HolidayStartYear` and `HolidayEndYear` the range 0 to 99 (the year on two digits, 0 = no period):
with it the bridge offers the six for writing, at the installer level; without a range it refused
them ("no range"). And it limits `ka/CalorifierSwitchDiff` to 1–7 K (1–20 before), the vendor
tool's own range: the bridge refuses 7.5 K and above.

A retained `<circuit>/state` left by an earlier version is republished at start without the keys
under former names (the oil boiler's two pressures of 3.2.0, the holiday years, the four fields of the manager's status, `broadcast/KaStatus`
where it is taken over); every other key stays, and a device that does not answer keeps its state as
it was. With the Home Assistant integration, use a version that reads the definitions 3.x (2.0.0 or
later; for 3.2, 2.3.0 or later) together with this bridge and these definitions.

An external ebusd still on 2.x definitions keeps working for reads: the bridge reads a renamed
message by its former name, and the manager's status from `broadcast/KaStatus`. **On an oil boiler
WTC-OB it gives no boiler status at all** until that ebusd is updated: `ob/Status` stays empty,
and `broadcast/KaStatus` is no longer read (a retained one is taken out), where 0.1.12 published
`KaStatus`. This is on purpose: such an ebusd decodes the oil boiler's broadcast with the gas
automat's names, so its operating phases would be published under the wrong names.

## Known limits

- **One installation checked** (see the top).
- **Clock: sending not checked on a bus in 0.1.4** (see
  [Set the date and time](#set-the-date-and-time)). It is written from the user-level switch and
  without a confirmation, although the definitions class it as an installer-level setting. Up to
  0.1.3 the option `clock_sync_enabled` stopped all reading after the first pass and the command
  `sync_clock` failed: do not use the clock with those versions.
- **Regulation descriptor and fault memory: not checked on a bus in 0.1.9.** The document on
  `bridge/descriptor`, the order of the fault memory on `<circuit>/faults` (most recent first, from
  the automat's pointer) and the counts of its counters were run against a simulated bus only. A new
  fault shows at the next hourly pass (up to 0.6.8 an older entry could come first for up to a day).
  Up to 0.1.5 the memory came in slot order and every count was `null`.
- **Health follows ebusd's word.** `bridge/state` turns `offline` when ebusd says it has no
  signal, about a minute after ebusd noticed. A device that stops answering while the bus is up
  does not change it. From 0.6.9 `"_silent"` in `<circuit>/state` names the values a device sends by itself
  and has not sent for more than 15 minutes; the values the bridge asks for simply stop moving (`"_updated"`).
- **Settings are read once an hour** (every 5 minutes up to 0.1.3, by mistake): a change made on a
  controller shows late unless you ask for a `refresh`.
- **USB adapters not tried on a bus.** The add-on 0.5.0 passes the serial devices to the
  container and has `ebus_usb_device`; it was run with a simulated network adapter only. mDNS
  discovery (both device options empty) most likely finds nothing from the add-on's network.
- No TLS to the broker; no MQTT discovery.
- **Integration:** versions before 1.5.0 cannot create their entry with the bridge alone.
- **Room unit 2, two copies of each circuit setting, absent sensors, the vendor's service tool:**
  the limits of the definitions apply as their release notice gives them.
- `docs/automation-school-holidays.yaml` (holiday periods from a Home Assistant calendar) was tried with Home
  Assistant 2026.12 on a simulated bus only. It needs the definitions 4.0.0 or later. The example published before
  2026-12-25 must not be used: it stops with an error after switching the writes on, and leaves them on; it also
  leaves out the years, without which a room unit can go into frost protection at once.
- **Other Weishaupt hardware & topic compatibility:** only eBUS WTC / WCM controllers are in
  scope. Newer WTC-B systems (`WEM-SG` / `CanApiJson`), Biblock / WWP heat pumps (Modbus TCP),
  and older Siemens-regulated WTG boilers (BSB) do not use this eBUS protocol. The bridge uses its
  own `weishaupt/…` topic contract and does not mirror `WcmToMqtt` topics.

## Words used here

- **Circuit**, in topics, options and logs: the code ebusd gives a device, not a heating circuit.
  `bc1`, `bc2`: the boiler automats (the burner control units of boilers 1 and 2). `ob`: the
  automat of an oil boiler WTC-OB (definitions 2.4.0 and later), which answers at the address of
  `bc1`, `08`: ebusd loads the file of one or the other by what the device reports, and the bridge
  reads the circuit of the file ebusd loaded. `ka`: the
  system manager (WCM-KA, also called cascade manager). `em1`: heating circuit 1, the system
  manager's own direct circuit; `em2`, `em3`: the heating modules (WCM-EM) of circuits 2 and 3.
  `fs1`–`fs3`: the room units (WCM-FS) by the circuit they are addressed for. `broadcast`: messages
  sent to all, such as the date and time. An installation with two heating modules therefore shows
  `em1`, `em2` and `em3`.
- **User / installer level.** The same split under three names: *user* here is *comfort* in the
  integration and *End user level* in the contract and the vendor's manuals; *installer* is
  *regulation*, and *Heating engineer level*.
- **`ebus_device`, `ens:`** : how ebusd names its adapter (`--device`). `ens:<address>:<port>` is
  a network adapter speaking ebusd's enhanced protocol at high speed; your adapter's documentation
  gives its form, and <https://github.com/john30/ebusd/wiki/2.-Run> lists them all.
- **`"source"`** in a result: the bus address the write was sent from, `ff` (the address of the
  vendor's service tool, from which the controllers take most settings) or `31` (ebusd's own). The
  bridge chooses it from the definitions.
- **Checksum (`checksum=present`, `"run_time_checksum"`).** A write telegram to these controllers
  carries a checksum; the bundled ebusd computes it (`present`). An official ebusd does not
  (`absent`) and sends the fixed byte of the definitions, the *placeholder*, which the system
  manager, heating modules and room units accept: that is what `allow_stock_ebusd` permits.
- **Linked bound:** a limit that depends on another setting (setback at or below normal).
  **`shared_with`:** the value is kept by another device and written there. **`stored_only`:** a
  program the device keeps but the installation does not use: the hot-water and circulation programs of a room
  unit where a system manager has its own.
- **`correlation_id`:** any text you choose; the result carries it back, to match answers to
  commands. **`-q 1`:** MQTT quality of service 1, delivery acknowledged by the broker.
- **Retained:** the broker keeps the last message of the topic and gives it to every new
  subscriber.

## Report a problem

With the experimental reads on, the installation report (button *Prepare an installation report* of the
integration, or `{"report": true}` on `weishaupt/bridge/config/set`) has a section `hypotheses`: what each
hypothesis read on your devices, and what to compare on the panel. Its `issue_url` opens a new issue with those
lines filled in: replace each `?` by what the panel shows, and attach the report. Nothing is sent by the bridge.

To compare a single value with the display, publish its name on the same topic, for example
`{"check": ["ka/OutsideTemp"]}` (up to 10 names): the bridge reads it twice at once, five seconds apart, and answers on
`weishaupt/bridge/result` with the value and its bytes. Only a message the bridge reads itself can be named, and a hypothesis only with
the experimental reads on. The page *Checks* of the integration does this for you.

On <https://github.com/aghulas/weishaupt-ebus/issues>, with the bridge version, the payload of
`weishaupt/bridge/info`, the lines of the log around the problem, what you published and the
result you got. Replace the adapter's and the broker's addresses.

## Development

```bash
python3 -m unittest discover -s tests -v
```

The tests run against the bundled metadata, without a bus and without a broker.

## License

GPL-3.0, like ebusd and the Weishaupt definitions the container bundles. See `LICENSE`.
