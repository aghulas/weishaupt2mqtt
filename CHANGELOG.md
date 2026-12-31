# Changelog

Release history of the bridge `weishaupt2mqtt`. The text of a version is also the notice of its GitHub
release. What a published version does differently from the contract is kept in
[docs/mqtt-contract.md](docs/mqtt-contract.md), "Where earlier versions differ from this contract".

## 2027.1.0 (2026-12-31)

Two cases in which a room unit without an outside temperature for a moment had its answers published as measurements. Why it loses
it is not known. With the definitions 4.11.0 (4.10.1 before), which add readings of three
boilers and a solar controller.

**What you may have to do**: nothing, unless a script of yours compares `OutsideWeightedTemp` with -100: it gets `null` now. If you have a solar
controller WCM-SOL and wrote a setting under `ka`: check it at the controller, that setting is not its own.

From this version on the number is the year, the month and a counter, as Home Assistant's; it follows 0.8.2. It no longer says whether
something breaks: what you have to do stands here first.

- **`check` of `weishaupt/bridge/config/set`** (new): up to 10 messages of the metadata read twice at once, with their bytes, answered on
  `weishaupt/bridge/result`, to compare a value with the display. Reads only; names, never bytes. One at a time, not beside an
  installation report or a write to a boiler. `field_checks: true` in `weishaupt/bridge/info` says that the bridge knows it.
- `OutsideWeightedTemp` of the room units: `null` for -100.0, as `OutsideTemp` since 0.8.2. A unit without an outside temperature
  answers -100.0 for both. The definitions say so from 4.11.0; with older ones the bridge adds it.
- **A room unit that has no outside temperature when the bridge starts** is held back too. Until now the bridge held back only a
  unit that had answered an outside temperature since its own start: on its first pass it published what the unit answers without one, -100.0 outside and
  0 or 45 °C for the setpoints (`HeatDemandTemp`, `SupplyHCSetTemp`, `RoomSetpointTemp`). It now takes from the state the broker
  kept that the unit has an outside temperature. Its live values are missing from `<circuit>/state` meanwhile, for about three minutes at most.
- `HeatDemandTemp` is not made `null` for 0: without an outside temperature the same unit answers 45 at one time and 0 at another, so nothing
  shows that 0 is a replacement value. A unit that goes on without an outside temperature is shown with it after three minutes, as before.
- Without a state kept by the broker (first start, a broker that keeps nothing), the first answers are published as before.
- **Solar controller WCM-SOL** (software 42.41): a circuit of its own, `wcmsol`, with the status the boiler sends to it. The definitions
  before 4.11.0 took it for a system manager, with settings that are not its own. The bridge now also shows a device that is only
  heard and never read; it would have stayed in `circuits_waiting`. Run on a simulated bus only.
- **Gas boilers WTC-GB** (`bc1`, `bc2`): `OutsideSensorConfigured` (P10), read only.
- **Gas boiler WTC-A 03.15** (`ga315`): `Counters`, the burner hours and starts since a reset (I41, I40).
- **Gas boiler WTC-A 02.16** (`ga216`): ten more readings, from the definitions: flue gas temperature, ionisation, fan and pump signals and others.
- **Oil boiler WTC-OB**: the labels of `ParameterA17` to `ParameterA43` say what they are. The values do not change.
- With the option `experimental_reads` only: `AutomatEventCounters` of a WTC-A 12.00 or 02.16 is now `Counters` too, its `burnerhourstoday` `burnerhours` and its
  `ignitionstoday` `burnerstarts`: they count since a reset, not over a day.
- No option changes and no write is added.

## 0.8.2 (2026-12-30)

A missing sensor is published as `null`, no longer as a temperature, in four more readings, with the definitions 4.10.1 (4.10.0 before).
Seen on two oil boilers by [raedically](https://github.com/raedically) (aghulas/weishaupt-ebus#23).

**What you may have to do**: nothing, unless a script of yours compares one of these values with -100 or -40: it gets `null` now.

- `RoomTemp` and `OutsideTemp` of the room units: `null` for -100.0.
- `DHWTemp` of an oil boiler WTC-OB: `null` for -40.0; `dhwtemp` in the entries of its fault history: `null` for -60, -50 and -40.
- A room unit that loses its outside temperature for a moment is held back as before: its last good values stay for up to three minutes.
- The files ebusd loads are those of 4.10.0. No topic, no option and no write changes.

## 0.8.1 (2026-12-30)

The clock can be set on an installation without a system manager. There the room unit (WCM-FS) broadcasts the date and time
without a second; the bridge took that for no broadcast, and answered `clock_unknown` each time. Found, corrected and checked
on two installations by [raedically](https://github.com/raedically) (#25).

**What you may have to do**: nothing. If the options `clock_sync_enabled` and `writes_enabled` are on and a room unit is your
clock master, the bridge now does set the clock, 30 minutes after its start and then every 30 minutes: make sure that the
machine it runs on has the right time and time zone.

- Of such a clock master `offset_before` is counted from second `00`: it is exact to the minute only.
- With a system manager nothing changes.
- The definitions stay 4.10.0. No topic and no option changes.

## 0.8.0 (2026-12-28)

The first setting of a boiler can be written: the minimum pump speed (P42) of a WTC-A with software 03.15, with the
definitions 4.10.0. **Off by default**, with a switch of its own.

> **Before you turn this on.** This write is not proven like the others. One owner of a WTC 25-A with software 03.15 reports writing P42
> this way and reading it back; the raw answers were not given. Whether the boiler then renews the check byte of its stored
> settings was not seen on a real boiler, and this bridge wrote to a simulated boiler only. If the byte is not renewed, the
> boiler may lock with fault 51 (settings not valid), at once or at its next start: no heating and no hot water until its settings
> are entered again. Do it only when you can stand at the boiler, and note all its settings (P10 to P72) first.

**What you may have to do**: nothing, if you do not write to a boiler. To do so, turn on the option `boiler_writes_enabled` in
addition to `writes_enabled` and `installer_writes_enabled`, and restart. Read "Settings of a boiler" in the README first.

- New topic `<circuit>/boiler/set`: one setting per command, with the value the user saw (`expected`) and `"confirm": true`.
- The bridge writes only while the burner is off, not during a hot-water charge nor beside a system manager. It checks the
  stored settings and their check byte before and two minutes after, and says `ok` only when the value and the check byte
  are right, nothing else changed, and the boiler reports no fault and still sends its status. A fault that shows up during
  the write (`fault_after_write`, with its number in `fault`) or a status that stops (`status_lost`) makes it doubtful.
- After a doubtful write it blocks every boiler write, also over a restart or a power cut (kept in
  `/data/boiler_write.json`, shown in `bridge/boiler_write`), and names the value to set at the panel. It never writes the
  memory of a boiler directly and repairs nothing.
- **Limit**: a fault that shows up only after the check, at the next start of the boiler for example, is not seen, and blocks nothing.
  Watch the boiler through its next start.
- When a boiler does not acknowledge the write, ebusd itself repeats the telegram (on the simulator: 3 times without an
  answer, 6 times when it is refused). The bridge sends it once.
- All other boilers and settings stay read only.

**Definitions 4.10.0**, also in the image (4.9.0 before)

- With installer writes on, two more settings can be written: the hot-water switching differential (`DHWSwitchDiff`) of the room
  units `fs1` and `fs3`. 186 settings in all, and the one of the boiler.
- Six more settings of `fs2` are those of `fs1`: they are read there and written on `fs1` (`LegionellaStartTime`,
  `SwitchOnAdvance`, `DHWSetbackTemp`, `DHWMaxTemp`, `ReducedOperation`, `DHWSwitchDiff`).
- A gas boiler WTC-A 03.15 gives three readings without the experimental reads: `AutomatCycleLock`, `AutomatChangeoverValve`
  and `AutomatDemandBits`.
- **Your own ebusd instead of the one in the image**: update its definitions to 4.10.0 together with the metadata of the bridge. To
  write to the boiler, start it with `--accesslevel=install;boiler`.

## 0.7.0 (2026-12-27)

The bridge for the definitions 4.9.0: 97 more settings of the system manager, the heating modules and the room units can be
written. Writes stay off by default. The bridge is also ready for the definitions 5.0.0, which are not released yet.

**What you may have to do**

- **To change the new settings from Home Assistant, update the integration `ha-weishaupt` to 2.17.0 or later.** 2.16.0 and
  older work as before with this bridge: they show the 97 settings and do not offer to change them. One text is lost there:
  the function of input H1 of the system manager is "unknown" when it is `BoilerStandby` or `BoilerLock`.
- **Your own ebusd instead of the one in the image**: update its definitions to 4.9.0 together with the metadata of the
  bridge. While it is on 4.8.0, the 97 settings are read only, and `ka/InputH1Function` is shown under the names of 4.8.0,
  two of which mean another choice in 4.9.0 (next point); nothing signals that. It must be started with
  `--accesslevel=install`, as before. A bridge that runs without a container takes the metadata from the file you give it
  in `WEISHAUPT_METADATA_PATH`; the one in the repository is that of the definitions 1.3.1.
- **An automation that compares the text of `ka/InputH1Function`** must be changed: 2 is now `BoilerStandby` (it was
  `SystemStandby`), 3 `SystemStandby` (it was `SpecialLevel`), 4 `SpecialLevel`, 5 `BoilerLock`. These are the choices of a
  WCM-KA 2.0 or 3.0 (5 on the 3.0 only). **On a first WCM-KA**, 2 is the standby of the system and 3 the special level:
  there `BoilerStandby` is shown for the one and sets it, `SystemStandby` for the other. ebusd does not tell the managers
  apart.
- **With `experimental_reads` on**: `AutomatDHWSetpoint` of the gas boilers WTC-GB (`bc1` to `bc5`) is no longer published.
  On `bc1` to `bc4` it is established, and a second path to a value of `PowerDemand`, which the bridge reads. New:
  `wrsol/YieldTotalLow`.

**Definitions 4.9.0**, also in the image

- 184 settings can be written, 87 before. None is lost, and those of before are written with the same bytes.
- 10 of the new ones are at the user level: the operating mode of `fs1`, `fs3`, `em2` and `em3`, the reduced hot-water
  setpoint of `fs1` and `fs3`, `RoomSensorCorrection` and `SwitchOnAdvance` of `fs1`, `SolarSetpointReduction` of `em2` and `em3`.
- The 87 others are at the installer level, with its own switch and a confirmation: among them the operating mode of the
  system manager, the type of a heating circuit, the functions of inputs and outputs, the sequence change of the cascade.
- **Read the `description` of a setting before you change it.** Another heating circuit type resets the slope and can change
  the maximum flow temperature. `HolidaySummer` on the system manager stops the heating of all circuits. The function of an
  output must match what is connected to it.
- Eleven more settings of `fs2` are kept by `fs1` and written there (`shared_with`).

**Writes**

- **A list may be writable in part** (`write.values` in `bridge/metadata`), such as the operating mode of a circuit or the hot
  water loading priority of the system manager. The other entries (`BoilerStandby`, `Sliding`) are still shown, and can
  be changed from; asking for one is refused with `not_writable`.
- **A time of day**, such as the start time of the legionella protection, is written as `"HH:MM"`, on a quarter of an hour,
  `"00:00"` to `"23:45"`.
- **What to know before a write is passed on** when the definitions say it on the write line: `write_note` of the message in
  `bridge/metadata`, `write.note` in `bridge/descriptor`, `note` in the `confirmation_required` result. With 4.9.0 there is
  one, on the operating mode of `fs1` and `fs3`: after Standby and back, the years of the holiday dates are 0. In
  English with the image. The other warnings are in `description`.
- **After a write, what it may have changed besides the setting is read again** in the first reading pass 10 s or more after
  it, instead of up to an hour later: the same setting of a room unit that shares it (`shared_with`), and, after a write of a
  value list, the other settings of the device.
- **A heating module that answers at the address of a room unit is no longer written there** (a circuit without a room
  unit). It is told by its own version register: `VersionMajor` 323 or 372 on `fs1` to `fs3`. Its settings and weekly programs
  are shown as read only, and a command is refused with `no_room_unit`. Use the settings of `em2` or `em3`. No such
  installation was at hand: tested with a simulated one only.
- A setting is held to the settings linked to it also when the bridge may only read those. Before, such a bound was not
  applied: the normal room temperature of `fs2` can no longer go below its setback temperature, which `fs1` keeps.
- A write whose answer is lost, because ebusd closed the connection, is reported as failed (`unavailable`), and counts for
  the write limits as before. Until now only a read refused an answer cut short.
- `bridge/descriptor`: `write.values` (the entries that may be written, when fewer than those shown), `write.format`
  (`time_of_day`) and `write.note`.

**Ready for the definitions 5.0.0**

- The bridge accepts the definitions up to, not including, 6.0.0. A field they rename and give a list of values is published
  with the names of the list, also while ebusd still gives the number.
- **A message ebusd reads with other fields than the metadata is left out and named, instead of being read shifted.** This
  is for an ebusd and a bridge on different releases of the definitions; with the image, which holds both, there is nothing
  to do. In 5.0.0 `HcMode` of the heating modules gets a field in the middle: with only one of the two updated, its later
  values would have been taken for others.
  - `bridge/info` lists these messages in `mismatched_messages` (new, `[]` when there are none), and the log says what
    differs. Everything else is read as before. They are not written either. A write that is the first to
    meet the difference, because ebusd restarted unnoticed, is refused before anything is sent.
  - Give ebusd and the bridge the same release: the messages are read again within minutes, without a restart.

**Connection**

- After a restart of the broker the bridge always connects again. Rarely, it stayed away until the next value changed,
  because its reading loop went on although it had been told to stop.
- A device that stopped sending could be named silent too late, by as long as ebusd had been away: an answer of ebusd cut
  short was taken as an answer.
- Contract only: how a client tells a living bridge from an `online` that a broker killed and started again had kept
  (`bridge/state`, "Whether the bridge is there"). The bridge itself is unchanged.

## 0.6.9 (2026-12-26)

The bridge for the definitions 4.8.0. It also corrects what is shown after a failed read or write, after a new fault of a
boiler, and when a device goes silent. A write that failed now counts for the write limits.

**What you may have to do**

- **Gas boiler WTC-A with software 02.16** (circuit `ga216`, new): update the integration `ha-weishaupt` to 2.16.0 or later
  too. 2.15.0 shows no device for it, and beside another boiler it can give a fault number the wrong meaning.
- **Your own ebusd instead of the one in the image**: update its definitions to 4.8.0 together with the metadata of the
  bridge. While the two differ, 54 settings are read only (setpoints, flow limits, holiday dates, most settings of the
  system manager).
- **Experimental reads on a WTC-A**: `ga315/AutomatLoad` is gone (the load is in `ga315/Status`), and `UserSettings` and
  `AutomatFanSpeed` have fewer fields. What was not confirmed was taken out.

**Definitions 4.8.0**, also in the image. Every allowed value is written with the same bytes as before.

- The WTC-A with software 02.16 is read: its user settings. Like every boiler, it is never written to.
- WTC-A 03.15 and 12.00: `UserSettings` is published without the experimental reads. On 03.15 the fan speed and the signal
  to the heating pump are too.
- A setting without a value (a flow limit of a room unit, for example) is `null`. Before, it was missing or kept its last
  value. Such a setting cannot be written.
- A holiday day or month that is not set is `0`. It cannot be written as `0`.

**Writes**

- **A write that ended in `error` counts** for the hourly limit and for the pause of 10 s per setting, as the device may
  have taken it, also when ebusd or the bus signal was lost. Only one that surely was not sent does not count. Before, an
  automation that repeated a failing write had no limit. The same holds for the date and time broadcast.
- **After a write that was not confirmed, the value of the device is shown.** The former value could stay for two hours, or
  a day for a weekly program. The bridge now reads the device again, three times at most, then once an hour. It never
  repeats the write. For a weekly program, `error` also gives `slots_written` and `failed_slot`.
- **A weekly program written while the bridge reads it is shown as written.** The former week could come back on the topic
  for up to a day. The device always held the right one.

**Faults**

- **A new fault of a boiler is shown by the next hourly pass, with its own values.** An old fault could stand first in
  `history` for up to a day. If the boiler does not answer for the new entry, the entry is left out until it does.
- **A fault number that a boiler sends in place of its operating phase** is given in `_phase_fault` of `<circuit>/state`,
  also on the WTC-A.

**Reading**

- **A device that no longer sends is named.** `_silent` in `<circuit>/state` lists the values a device sends by itself and
  has not sent for more than 15 minutes, with the time of the last one. The values stay as they were.
- **States are published again after `offline`.** When the bridge is back, it publishes every `<circuit>/state` again, also when
  nothing changed. An automation triggered by this topic gets it once more.
- **A client can tell which states are still valid.** `run` in `bridge/info` and `_run` in `<circuit>/state` name the start of the
  bridge. A state with another `_run` is one the broker kept from before.
- **`offline` when the bridge is stopped with Ctrl-C.** `bridge/state` stayed `online` before. The add-on was not concerned.
- **One failed read no longer leaves a setting or weekly program missing for an hour.** It is tried again in the next
  passes, three times in all. A wrong answer of a boiler is asked for again at once.
- **Midnight is read.** A program slot starting at 00:00 was missing, and `LegionellaStartTime` was `-:-`. A slot that starts
  and ends at the same time is left out.
- **`refresh`** of a program slot or a fault entry publishes the weekly program or the fault memory, no longer the raw slot in
  `<circuit>/state`. `refresh` of a value a device sends by itself gives the last one heard; it always failed before.
- **`stored_only`** is the same in the program topic and in `bridge/descriptor`. It is `true` for the hot-water and circulation
  programs of a room unit beside a system manager, and `false` without one. A solar controller WRSol is no system manager.
- **A heating module in place of a room unit**: the weekly programs and values of the former room unit are removed from the
  broker.

**Installation report**

- It reads the boilers 3 to 5, the room units 4 to 8 and the heating modules 5 to 8 as fully as the others. Most reports still
  take two to four minutes, the largest about eight. The integration 2.15.0 takes it, and notes that the lists differ.
- The bridge no longer shows itself `offline` during a long report. When ebusd or the bus signal is gone, the report ends with
  an error and the bridge shows `offline`.

**Texts**: names of the regulations in Italian and Polish; corrections in the README and the contract.

## 0.6.8 (2026-12-26)

Corrections of what stays published when a read or the MQTT connection is cut short. Writes and their guards do not change,
nor what is asked on the bus while nothing fails.

- **Bus signal lost while the fault memory is read** (the hourly pass): `<circuit>/faults` was published with an empty
  `history`, and counters without a count, over the good ones, until the next hourly pass. The last good fault memory now
  stays. Reading resumes within about a minute of the signal: first the settings and weekly programs not read either, then
  the fault memory, which can take some minutes.
- **One entry of the fault memory not answered**: the whole `history` was published empty. The memory is now read again up to
  three times within the next passes, then published with the last reading of that entry, or without it when it has not
  been read since the bridge started. A fault memory really empty is published empty as before.
- **ebusd restarted without the bridge noticing**, while the bridge waited to read on (an installation report being read):
  a weekly program half read was published with the rest of the week empty, over the good one, until the next hourly
  pass; a fault memory was published empty. The last good ones now stay, and they are read whole once ebusd has loaded
  the file of the device again, with the settings that were to follow.
- **MQTT connection lost while changes are published**: the weekly programs, fault memories and settings not sent yet were
  not published until they changed again or the bridge restarted. On each new connection the bridge now publishes every
  state, weekly program and fault memory it has read. A broker that restarted without its retained messages gets them
  back too.

## 0.6.7 (2026-12-26)

Corrections of what the bridge does while ebusd starts or restarts. Writes and their guards do not change.

- **ebusd restarted, or away for a moment, during a full read** (the first minutes after a start, a device just found, the
  hourly pass): the bridge goes on where it stopped once ebusd answers again and has loaded the file of the device. The
  settings, weekly programs and fault memories not read yet were missing until the next hourly pass. What was published
  before stays, and nothing ebusd answered for is asked again but the program or fault memory at which it stopped, however
  often it goes away. A program read just before is published too. A read at which ebusd stops answering three times is
  left out until the next hourly pass, with a line in the log, and the rest is read.
- **ebusd restarted shortly before an hourly pass**: the weekly programs of a device whose file was not loaded again yet
  were published as empty weeks, and its settings not read, until the next hourly pass. They are read once the file is
  loaded, and a program ebusd holds no definitions of is no longer published as an empty week.
- **No signal on the bus when a full read is due**: the settings, weekly programs and fault memories wait, and are read once
  the signal is back, not at the next hourly pass.
- `bridge/state` is `online` again as soon as ebusd answers, not at the end of the reading pass that follows.
- A read during which ebusd closes the connection no longer publishes `null` for that value.
- **The level `install` is no longer reported missing by mistake.** A bridge started in the few seconds in which ebusd had
  loaded the file of the first device and not yet that of the system manager logged that ebusd "was not granted that
  level" and advised `--accesslevel=install`, with `install_level_missing` `true`, although ebusd had the level. A level
  really missing is reported as before, once the files are loaded.
- **The system manager is taken once its own file is loaded**, not on its status broadcast alone, which ebusd knows
  earlier: `ka` is in `circuits_waiting` until then, a few seconds as a rule, and its status is published from then on.
  Taken too early, its settings could be missing until the next hourly pass, and be read only until another device
  appeared or the bridge restarted.

## 0.6.6 (2026-12-26)

A correction of `boilers_without_definitions`. Values, writes and what is asked on the bus do not change.

- **A covered boiler is no longer named in `boilers_without_definitions`** while ebusd loads its file. ebusd identifies
  a device up to a few seconds before it loads the file: asked in between, 0.6.5 named the boiler, and the log said that
  there were no definitions for it, until the next look about a minute later. A boiler identified without a file is now
  named only when ebusd still has none ten seconds later, or up to a minute later while ebusd says that its scan is
  running. The bridge looks again for it then, without waiting for `poll_cyclic_interval`, also while it reads in full
  the circuits just found, and publishes the change at once.
- A boiler the definitions do not cover is named a little later than with 0.6.5: about 10 to 25 seconds with the default
  intervals when ebusd's scan is over, also after a start of the bridge. Its circuits are in `circuits_waiting`
  meanwhile. One for which ebusd loaded another file is named at once, as before.

## 0.6.5 (2026-12-26)

The bridge for the definitions 4.7.1, and what it says of the boilers it cannot read. Writes and their guards do not
change: every allowed value is written with the same bytes.

- **Boilers without definitions are named**: the new key `boilers_without_definitions` of `bridge/info` lists the boiler
  addresses (`08`, `18`, `38`, `78`, `f8`) where ebusd sees a device and holds no file of the definitions: another make,
  or an automat software they do not cover. A fault number of the system manager or of a room unit may come from that
  boiler; a client can now show the number alone instead of the meaning it has for the other boilers. An address ebusd
  has not scanned yet is not listed: its circuits are in `circuits_waiting`, as before. The key follows a boiler that
  appears, is scanned late or goes.
- **A WTC-A at `08` that ebusd has not scanned yet** was taken as read when another WTC-A of the same software answered
  at `18`, `38`, `78` or `f8`: asked for `ga12`, ebusd also lists `ga12_2`. It now waits for its own file.
- **A value a device has not** is published as `null` from its first reading, as the contract says. The key was missing
  from `<circuit>/state` until a value had been read once.
- **ebusd lost while the bridge takes a new device**: the next look, a minute later, now loads what ebusd holds of that
  device and reads it in full. Its settings stayed read only until another device appeared or the bridge restarted.
- **Definitions 4.7.1**, in the image too:
  - A register of the system manager, a heating module or a room unit that holds no value is `null`, where the bridge
    published `32768` or `3276.8`. A setting without a value is not written: the answer is `read_failed`.
  - WTC-A 03.15 (`ga315`): `AutomatFlueGasTemp`, `AutomatIonisation` and `TotalCounters` (burner starts, burner hours,
    operating hours) are published without the experimental reads. An answer with wrong counters is refused by ebusd,
    and the last good counters stay.
  - WTC-A 03.15 at the places 2 to 5 of a cascade (`ga315_2` to `ga315_5`): the same three, and `AutomatSupplyTemp`,
    `AutomatDHWTemp` and `AutomatOutsideTemp`, are published without the experimental reads.
  - With the experimental reads on, two things change in what was published. `AutomatSupplyTemp`, `AutomatDHWTemp` and
    `AutomatOutsideTemp` are gone from `ga315/state`: without a system manager `ga315/Status` has them; beside one,
    the flow temperature of the boiler is no longer published. `DHWSetpointEnable` of the room units is the raw number,
    no longer `off` or `on`.
  - `bridge/metadata` carries the fault codes of the WTC-A (`wtc-a-faults`) and, on the fault numbers of the system
    manager and the room units, the list to use per type of boiler (`boiler_code_lists`).
- **With an external ebusd**, update its definitions together with the metadata of the bridge: 19 settings change their
  number type with 4.7.1 (legionella, slope, setback temperature, holiday level, control variation) and are read only
  while the two differ.

## 0.6.4 (2026-12-25)

Values only: writes and their guards do not change, nor what is asked on the bus.

- **A boiler that starts**: its first status telegram carries no operating phase and temperatures it has not measured
  (100 °C flow, 124 °C outside). It is no longer published; the last good status stays until the next telegram.
- **A room unit that loses its outside temperature for a moment** answers setpoints worked out without it (45 °C for
  12.9 °C). Its live values are not published until it has answered one in two passes in a row, those of before
  stay; the same when the read of the outside temperature fails.
- In both cases until the first reading after three minutes: a device that goes on answering so is shown as it
  answers. A `refresh` of such a value meanwhile is answered `read_failed`.
- **After a restart, the broadcast values** (`HcMode` of the heating modules: heating, pump, mixer; the status of the
  boilers) are published within `poll_passive_interval` (and one read) of ebusd hearing them. They were missing until
  the end of the first reading pass, several minutes, while Home Assistant showed those of before the restart. They
  also stay up to date during the hourly pass of the settings.
- **Values read just before ebusd stops answering** are published once it answers again, no longer only when they
  change once more.

## 0.6.3 (2026-12-25)

The bridge for the definitions 4.7.0. Writes and their guards do not change: nothing is written to a new circuit.

- **New circuits, read only**: heating circuits 5 to 8 (`fs5` to `fs8`, at `3c`, `7c`, `fc` and `24`), a fifth boiler
  (`bc5`, at `f8`), and the automats of the WTC-A and the WTC-OB at the places 2 to 5 of a cascade (`ga12_2` to
  `ga12_5`, `ga315_2` to `ga315_5`, `ob_2` to `ob_5`). Each has its own topics, `weishaupt/<circuit>/…`.
- **A heating module answering at the address of circuits 5 to 8** is told from a room unit as at `1c`: the bridge
  reads and describes the eleven messages it has, publishes no week program for it, and names the circuit in
  `module_circuits`.
- **The third and the fourth boiler as the system manager reports them** (`ka/Boiler3Status`, `ka/Boiler3Power`,
  `ka/Boiler4Status`, `ka/Boiler4Power`) are described only where a boiler answers at `38` or `78`.
- **Regulation descriptor**: a WTC-OB or a WTC-A at the places 2 to 5 is the regulation `boiler_<n>`; several of them
  would have shared one identifier. The cascade follows the flow and return temperatures of every boiler that answers.
- **Definitions 4.7.0**: published without the experimental reads: the mixer opening and closing of the heating modules
  2 and 3 (`em2`, `em3`), the short-cycle lock P34 of the boilers 1 and 2, solar recovery and circulation during the
  legionella protection. Hypotheses again, as no device confirmed them there: `ManufacturerSettings1` and
  `ManufacturerSettings2` of `bc3` and `bc4`, `DHWSwitchDiff` and `LegionellaStartTime` of `fs4`; their topics are no
  longer refreshed unless `experimental_reads` is on.
  `SummerWinterChangeOverTemp` set to off is published as `-40.0`, its value for off; its range for writing is the same.
- **Dockerfile**: the definitions 4.7.0 (it kept 3.9.0 so far).

## 0.6.2 (2026-12-24)

The bridge for the definitions 4.5.0. The add-on that bundles both is 0.12.0. Writes and their guards do not change.

- **Heating circuit 4 (`fs4`, a room unit's address `1c`), read only**, is read, published and described like the
  other circuits, on `weishaupt/fs4/…`.
- **A heating module answering at `1c`** has eleven of its messages only. The bridge now takes this from what ebusd
  lists: it reads, publishes and describes no other message of `fs4`, publishes no week program for it (0.6.1 would
  have published empty ones), and names the circuit in the new key `module_circuits` of `bridge/info`.
- **Definitions 4.5.0**: `CollectorPower` of a WRSol 2.40 (software 2422) is published without the experimental reads;
  the hypothesis `CollectorPowerRaw` is gone.

## 0.6.1 (2026-12-23)

The bridge for the definitions 4.2.0. The add-on that bundles both is 0.9.0. Topics, writes and their guards do not
change.

- **States without a polling class are read.** A state the definitions give no class (`poll` null) was described but
  never read: `MixerPump` and `H1Status` of the heating modules, `PumpStatus` and `ErrorStatus` of the oil boiler
  (`ob`), and, from the definitions 4.2.0, `OutputMFA1State` and `OutputVAState` of the system manager and
  `ScreedDryingDay` of the heating modules 2 and 3. They are now read with the live values, every
  `poll_cyclic_interval`, as the Home Assistant integration does with ebusd; its entities for them had no value
  through the bridge.
- **Definitions 4.2.0**: 42 hypotheses of 4.1.0 are ordinary read-only messages, published without the experimental
  reads and no longer named in `_experimental`; the three grouped reads of the oil automat are alternates, left alone
  as the others. An ebusd still on 4.1.0 is fine: it hides the 42, and the rest is read as before.

## 0.6.0 (2026-12-22)

The bridge for the definitions 4.1.0, and the end of what the 0.5 series kept for earlier releases. The add-on
that bundles this version is 0.8.0, with the definitions 4.1.0 and ebusd v26.1-weishaupt.3. The
reading, the writes and their guards, the topics and their payloads do not change otherwise: the code was
reorganised (`decoding.py` and `discovery.py` taken out of `engine.py`, the long methods of `bridge.py`,
`engine.py` and `descriptor.py` split). On the simulated buses of the tests (definitions 4.0.0-rc.2, 4.1.0 and 3.7.0,
writes that succeed and writes refused), it publishes the same messages as 0.5.2 but for `sol/state` and the
`sol` of `bridge/info` (below); with 4.1.0, `bridge/metadata` also leaves out `alternates`.

**Breaking**

- **No more `sol/state`.** The WRSol's state is published on `wrsol/state` only (since 0.4.5 and the
  definitions 3.7.0, where the circuit `sol` became `wrsol`); the copy under the former circuit and names
  is gone, `bridge/info` `circuits` no longer lists `sol`, and a retained `sol/state` of an earlier run is
  cleared at start. The Home Assistant integration reads `wrsol` from 2.5.0 (the add-on 0.7.0 and later
  already need 2.7.0); a dashboard, automation or other client that still reads `weishaupt/sol/state`
  must read `weishaupt/wrsol/state`, where `BufferTopTemp` and `BufferBottomTemp` are `StorageTopTemp`
  and `StorageBottomTemp`.
- **`WEISHAUPT_STATE_FILE` (`state_file`) is no longer read.** Up to 0.4.0 the write switches changed at
  run time were kept there; 0.4.1 to 0.5.2 took them out of the file at start. An installation updated
  from 0.4.0 or earlier straight to 0.6.0 keeps the file as it was, which matters only if it goes back
  to 0.4.0 or earlier. The options decide the switches at start, as since 0.4.1.

**Definitions 4.1.0**

- **`alternates` left out of `bridge/metadata`.** 4.1.0 adds a top-level key `alternates`: second paths
  to values the definitions establish otherwise (register reads of the oil automat's statistics, of the
  boilers' burner hours, the system manager's hot-water and circulation programs), whose lines carry the
  ebusd level `service`. They are never in `messages`, ebusd is not granted that level, and the bridge
  neither reads nor describes them nor reports them missing. It no longer publishes the key in the
  retained `bridge/metadata` index (54 entries, about 120 kB, for every installation), as it leaves out
  the messages of the circuits absent.
- **Grouped reads in the installation report.** Three hypotheses of 4.1.0 (h436 to h438, the oil
  automat's burner starts, burner hours and oil consumption) are one `50 22` read of two registers. The
  report's section `hypotheses` refused them ("not one register read of a slave"); it now reads them
  like a single register. Three registers or more are still refused.
- The bridge reads the definitions 0.6.0 up to, not including, 5.0.0, as 0.5.x.

## 0.5.2 (2026-12-21)

Failed slot reads are no longer published as schedule changes. A consumer of the weekly programs counted
154 schedule changes in five days on the pilot site: days went to `[]` and back in bursts, during bus
timeouts. The add-on that bundles this version is 0.7.1, with ebusd v26.1-weishaupt.3.

- **A program whose slot read failed is not published.** `poll_programs` skipped a slot whose read failed
  (`read timeout` and any other ebusd error but "no data stored" and "element not found") and published
  the day with the slots left, `[]` when all had failed; the next pass published the true week as a
  second change. Now a program with a failed slot read in a pass keeps its last published week (the
  retained `<circuit>/program/<id>` is not touched, no `_updated` moves), and one that has not been read
  completely yet is not published at all; the next complete pass publishes it. Writes were never based
  on that state: `write_program` reads each slot from the bus before it writes. Payload format, topics
  and the contract do not change.

## 0.5.1 (2026-12-21)

With the experimental reads on, `bridge/metadata` outgrew the broker's packet limit: the bridge lost
its connection a second after each reconnection and published nothing. Field test of 2026-12-21
(definitions 4.0.0-rc.2, two boilers, system manager, three modules, three room units FS 2.0):
Mosquitto logged `oversize packet` about every 15 s from the option's start to its end. The bridge
had published `bridge/metadata` at 0.6 MB once, at start, while only the boilers and the system
manager could be read; with every circuit it was 3.1 MB (1.8 MB with the option off). The add-on
that bundles this version is 0.6.2.

- **`bridge/metadata` in parts.** The document is cut into retained messages of 256 KiB at most
  (a quarter of `mqtt_max_payload` when that is less): `bridge/metadata` keeps every part of the document but the full
  messages, and its `messages` become an index (per key `circuit`, `name`, `kind`, `mqtt_level`,
  `experimental`, the `fields` reduced to `name`, `kind`, `skip`, `guard`, and `part`); the full
  entries are in `bridge/metadata/<circuit>/<n>`. `split` in the index lists the parts and their
  `generation`. The parts go first and the index last; parts the index no longer lists, of this run
  or of an earlier one (the bridge subscribes to `bridge/metadata/+/+`), are cleared. A client that
  reads `mqtt_level` from `bridge/metadata` (the Home Assistant integration) reads it as before;
  one that needs the full entries puts the document together from the parts (see the contract).
  Rc.2, the reference installation: index 272 kB, 13 parts of 261 kB at most (284 kB and 13
  parts with the experimental reads beside room units FS 2.0; 358 kB and 17 parts with every
  hypothesis listed).
- **No message over the broker's limit.** New setting `mqtt_max_payload` (`MQTT_MAX_PAYLOAD`,
  1900000 bytes by default, under Mosquitto 2.1's default limit of about 2 MB; at least 16384;
  lower it for a broker that takes less). A message over it is logged as an error and not sent,
  instead of making the broker close the connection at each reconnection; a descriptor over it
  clears the retained one. `bridge/descriptor` is published in compact JSON (rc.2, reference
  installation: 544 kB, 583 kB before; 943 kB with seven modules, four boilers and every
  hypothesis listed).
- **Only the hypotheses ebusd lists.** With the experimental reads on, `bridge/metadata` and the
  descriptor carry the hypotheses ebusd lists (`listed` of `bridge/info`), no longer every
  hypothesis of the circuits present: beside room units FS 2.0 ebusd does not load the remote
  controls' files (`35.w.fs1.HW0000`, `75.w.fs2.HW0000`), whose 240 `Fb…` lines were in
  `bridge/metadata` all the same (51 listed of 291 on the reference installation). Both are
  published again when ebusd lists other hypotheses.
- Also in this version: a write command's `confirm` counts only as JSON `true`; the per-register
  cooldown applies to weekly-program writes, and a program is read again after a partly written
  one; an installation report still running is stopped on reconnection; the intervals and the ebusd timeout must be above 0;
  tests run on every push and pull request.

## 0.5.0 (2026-12-20)

Ready for the definitions 4.0.0 (access levels, hypotheses on the stable release); the image built from
this repository still bundles 3.9.0, with which nothing below changes what the bridge reads or writes.

- **Definitions up to 5.0.0.** The bridge reads 0.6.0 up to, not including, 5.0.0 (4.0.0 before).
- **Installer level from the ebusd access level.** From 4.0.0 the write line of a setting the panel
  shows only on its installer level carries the ebusd level `install` (`write.level` in the metadata,
  41 settings). When the metadata carries write levels, the bridge's installer level (installer switch,
  `<circuit>/installer/set`, confirmation) is that level; a write without a level is a user write
  whatever its risk class. With 4.0.0 the slope, the frost room temperature and the summer/winter
  changeover of the modules and room units (risk `regulation`, on the panel's user level) and the
  holiday dates (now `comfort`) become user writes on `<circuit>/set`; the system manager's hot-water
  setpoint becomes an installer write. A command on the other topic is refused, as before. Metadata
  without write levels (3.9.0 and before) keeps the risk class. The descriptor's `write` passes the
  `level`.
- **ebusd not granted `install`.** ebusd hides a write line whose level its client was not granted:
  the bridge would lose the installer settings without a word. It now says so once in the log and in
  `bridge/info` (`install_level_missing`). The add-on's ebusd and the image's `docker/run.sh` grant
  it (`--accesslevel=install`); an external ebusd needs the option.
- **Experimental reads** (option `EXPERIMENTAL_READS` / `experimental_reads`, off by default). The
  hypotheses of 4.0.0 (`status: "hypothesis"`, every line at the ebusd level `NOT_YET_CONFIRMED`) are
  kept out of the messages: never polled, published, described, compared, nor in `bridge/metadata`.
  With the option on (and an ebusd granted `NOT_YET_CONFIRMED`, which `docker/run.sh` adds then) they
  are read with the settings, published in `<circuit>/state` and named in its `_experimental`,
  described with `experimental` (`id`, `claim`, `compare`) and in no regulation, marked
  `"experimental": true` and `readonly` in `bridge/metadata`, and never written. `bridge/info` gives
  `experimental_reads` (`enabled`, `hypotheses`, `listed`), and the log says when ebusd lists none.
- **The hypotheses in the installation report.** With definitions that carry hypotheses, `report`
  has a section `hypotheses`: off, the ids available on this bus; on, each hypothesis of a device on
  the bus read once through its definition (`50 22`, `09 02` or the boiler automat's memory read
  `50 00`, never `hex`; a hypothesis carries `register` or `memory`; a register whose bytes
  ebusd escapes, a9 / aa, is read too), with the request, raw answer, decoded value, the device's
  software and hardware version, the claim, what to compare on the panel, the versions (bridge,
  add-on, definitions, ebusd), and `issue_url`: a new issue of the installation-report form of
  aghulas/weishaupt-ebus, its problem field prefilled ("Experimental reads report") and its panel-values
  field filled in, one line per hypothesis with `?` for the
  panel value. Nothing is sent to GitHub. `report_core.py` (the companion's copy) and its list are
  unchanged: the section is built by `hypotheses.py`.
- **Pre-releases of the definitions.** A version like `4.0.0-rc.1` (a GitHub pre-release of the
  definitions) is read as its release: accepted up to, not including, 5.0.0. The add-on's option
  `definitions_preview` runs its bundled pre-release and tells the bridge so
  (`WEISHAUPT_DEFINITIONS_SET=preview`): `bridge/info` gives `definitions_set` (`stable` or `preview`, absent
  outside the add-on), and the report's hypotheses section adds it to its versions and its issue lines.
  The image built from this repository bundles the same pre-release as the add-on 0.6.1, 4.0.0-rc.2
  (build args `DEFS_PREVIEW_VERSION`, `DEFS_PREVIEW_SHA256`, `DEFS_PREVIEW_METADATA_SHA256`), run with
  `-e DEFINITIONS_PREVIEW=true`; without it the stable 3.9.0 runs, as before.
- Hypotheses on program slots (210 in 4.0.0-rc.2, the remote controls' weekly programs) are not
  polled, published in `<circuit>/state` or described: they are listed in `bridge/metadata` and read
  in the installation report only.
- Test data: the release candidate's metadata (`tests/data/metadata-4.0.0-rc.2.json`, the release's
  `weishaupt-metadata-4.0.0-rc.2.json`, SHA-256 as in its `sha256sums-4.0.0-rc.2.txt`).

## 0.4.7 (2026-12-19)

Ready for the definitions 3.9.0. The image built from this repository bundles 3.9.0.

- **Definitions 3.9.0** (compatible with 3.8.0, one rename): 25 read-only settings, never written; the
  room units' holiday years `HolidayStartYear` and `HolidayEndYear` get the range 0 to 99, so the
  bridge offers the six for writing (installer level; before, "no range" kept them read only);
  `ka/CalorifierSwitchDiff` stops at 7 K (20 before): the bridge refuses 7.5 K and above. The bridge
  takes both ranges from the definitions; no guard of its own changes. `ErrorId` of `em1` and
  `fs1`–`fs3` (register 2970, the vendor tool's history selector) is `HistorySelector`: the bridge
  follows `renamed_from` as for the renames of 3.7.0. The WRSol adds `CollectorPumpAverageSpeed` (%)
  and `CollectorPower` (kW) on `wrsol/state`. Tests on the release's metadata and fixtures.
- **`off` in the descriptor.** A field of the metadata may carry `off` (from the definitions 3.9.0:
  the room units' `FrostProtectionLimitTemp`, 1.0): the reading that means the function is off. The
  bridge passes it in the field of the descriptor (`docs/regulation-descriptor.md`) and publishes the
  reading as the number; `min` / `max` stay the write range (-20 to 0), so a write of 1.0 is refused
  (`out_of_range`). Before 3.9.0 ebusd refused that reading altogether.

## 0.4.6 (2026-12-18)

Ready for the definitions 3.8.0; no change to the bridge's code. The image built from this repository
bundles 3.8.0.

- **Definitions 3.8.0** (compatible with 3.7.0): the WRSol's solar pump speed `CollectorPumpSpeed` on
  `wrsol/state`, and the oil automat's warning and fault list `wtc-ob-faults`, which the descriptor's
  fault block of the oil boiler now carries in `catalogue` (F30 is the flow sensor there, not what the
  gas boilers' list says). Tests on the release's metadata and fixtures.
- **Packaging in line with the add-on 0.5.x** (aghulas/ha-addons, branch `weishaupt`, folder
  `weishaupt2mqtt`, which is where the add-on is made):

  - `Dockerfile`: the definitions and their metadata, checked by SHA-256 (it still bundled
    1.3.1); a Docker health check (`docker/healthcheck.sh`).
  - `docker/run.sh`: the start-up scan of `SCAN_ADDRESSES` (add-on 0.4.2), `EBUS_USB_DEVICE` and
    `EBUS_USB_PROTOCOL` (`enhanced` by default; the `/dev/serial/by-id/` name preferred; a wait of up
    to 60 s for a late adapter), no device = mDNS retried every minute instead of an error, and the
    container exits when ebusd or the bridge does.
  - The folder `addon/`, an add-on configuration left at 0.1.0, is removed.

## 0.4.5 (2026-12-18)

Ready for the definitions 3.7.0, and the installation report's list 2. The add-on bundles 3.7.0 with
it.

- **The WRSol under its new circuit.** The definitions 3.7.0 name the WRSol's circuit `wrsol` (files
  `tem/15..wrsol.SW2522`, and `tem/fc..wrsol.SW2422` for the WRSol 2.40 at `fc`), and its tank
  temperatures `StorageTopTemp` / `StorageBottomTemp` (sensors TSO / TSU) where 3.4 to 3.6 had
  `BufferTopTemp` / `BufferBottomTemp`. The values move from `sol/state` to `wrsol/state`; the
  other five keep their names. Every message carries `renamed_from`, which the Home Assistant
  integration follows: its entities keep their history. Run the bridge with the definitions it
  ships with: beside an ebusd still on 3.6 or older the WRSol is not set up.
- **`sol/state` kept as an alias (deprecated).** For the clients of 3.4 to 3.6 (the Home Assistant
  integration 2.4, which reads `sol`), the bridge also publishes the WRSol's state on `sol/state`
  under the former names (`BufferTopTemp`…), with the same retain flag and QoS, and `bridge/info`
  lists `sol` after the circuits present. The alias is read only: nothing of it is in the
  descriptor, a command to `sol/set` is refused, a refresh of `sol/<former name>` reads the message
  of now. The integration 2.5 reads `wrsol` and ignores the alias. It is kept through the 0.5
  series and removed in 0.6.0.
- **Five settings of the WTC-A automats, read only.** `ga12/InstallerParameters2` (P34, P11,
  P43) and `InstallerParameters3` (P36 to P38), `ga315/InstallerParameters0` (P31),
  `InstallerParameters4` (P41) and `InstallerParameters5` (P36, P37): read with the settings,
  published on `ga12/state` / `ga315/state`, refused `read_only`.
- **Operating mode 20.** `OperatingMode` of the room units and heating modules may read
  `BoilerStandby`.
- **Installation report, list 2: the WRSol 2.0 reads.** The report's list (`report_core.py`, the
  same file as the companion's) asks a WRSol 2.0 at 15 for 26 memory reads instead of 4: the seven
  registers of its file (read through the definitions), the values still being identified (pump
  speed and average speed, collector power, the low part of the total yield, flow rate, the clock,
  the fault area) and nine 12-byte blocks. All but the seven need the option `report_raw_reads`.
- **No report is cut short silently.** At most 120 requests (80 before); the largest installation
  the list targets plans 99. Past the cap, the device with the longest list gives up its last
  requests first, never a whole device, and `not_sent_over_cap` names them. One request every 2 s,
  once, on demand: two to four minutes, while the reading loop waits.
- **`list_fingerprint`** in the report: a hash of the list, which the companion compares with its
  own copy's. Both repositories pin it for each list version in their tests.
- Tests on the metadata and fixtures of weishaupt-3.7.0 (checked against `sha256sums-3.7.0.txt`),
  among them the upgrade from 3.5.0 on the bench installation with a WRSol: the values of
  `sol/state` are on `wrsol/state` under the new names and on the alias `sol/state` under the
  former ones, the other circuits keep their topics.

## 0.4.4 (2026-12-18)

Ready for the definitions 3.5.0. The add-on bundles 3.5.0 with it. No change to the bridge's code.

- **The heating modules' `HcMode` with its corrected layout.** The definitions 3.5.0 read the
  room unit's part of `em1`…`em8/HcMode` one byte later: `supplyhcsettemp` (the requested flow
  setpoint) in whole degrees and 1/256, `roomtemp` in signed whole degrees. The field names are
  the same, so `<em>/state` keeps its keys; the values shift slightly: the setpoint gains a
  fraction (49.301 where 3.4 gave 49), the room temperature becomes a whole number (27). A room
  unit without a sensor now sends exactly -100, still published as `null` (`absent_below`).
  The bridge does not compare the definitions ebusd loaded with its metadata: it publishes the
  values in the order ebusd answers them, under the field names of its metadata. Run it with the
  definitions it ships with, as the add-on does; an external ebusd (`ebusd_external`) must have
  the same release loaded.
- **Two more settings of the WTC 25-A automat 03.15, read only.** `ga315/InstallerParameters2`
  (P20, outside sensor correction) and `ga315/InstallerParameters3` (P30, minimum flow
  temperature), read from the automat's EEPROM with the other settings (every hour by default)
  and published on `ga315/state`. The definitions give them no write: a command is refused
  `read_only` and the descriptor opens no write path.
- `bridge/metadata`: 1.71 MB on the largest installation (four boilers under a system manager),
  1.37 MB on the reference one, 0.67 MB with the WRSol, on 3.5.0.
- Tests on the metadata and fixtures of weishaupt-3.5.0 (checked against `sha256sums-3.5.0.txt`).

## 0.4.3 (2026-12-18)

Ready for the definitions 3.4.0: **the WRSol 2.0 solar controller**. The add-on bundles 3.4.0 with it.

- **The solar controller is read.** The definitions 3.4.0 add the file `tem/15..sol.SW2522`
  (manufacturer TEM, software 2522), circuit `sol` at address 15, device `solar`: buffer top and
  bottom, collector and collector maximum (every minute), partial yield (kWh), total yield (MWh)
  and collector pump hours (every hour). The bridge publishes them on `weishaupt/sol/state` and
  describes the device in `bridge/descriptor`, with no regulation. Nothing new in the reading
  itself: the device comes from the metadata, and the file ebusd loaded at 15 tells it from the
  system manager, which has the same address.
- **Nothing is written to it.** The definitions give its values no write: a command on
  `sol/set` or `sol/installer/set` is refused `read_only` whatever the switches, and no write
  path opens in the descriptor.
- **Counters with no polling class are read.** The metadata leaves `poll` null on counters no
  record gives a class to: the yields and pump hours of the WRSol, and the boilers'
  `BurnerServiceHours`. The bridge read only the classes passive, cyclic and on_demand, so these
  were never read, published or described. A counter with no class is now read with the
  settings, every `poll_program_interval` (one hour by default), as the integration reads its
  counters. `bc1/state` and `bc2/state` therefore gain `BurnerServiceHours`. Other messages with
  no class (the heating modules' `MixerPump`, `H1Status`) are still not read.
- `bridge/metadata` on an installation with the WRSol (WTC 25-A, WRSol, a heating module, two
  room units): 0.67 MB. The largest installation is still four boilers under a system manager,
  1.71 MB on 3.4.0: the WRSol and a system manager never share a bus.
- Tests on the metadata and fixtures of weishaupt-3.4.0 (checked against `sha256sums-3.4.0.txt`).

## 0.4.2 (2026-12-17)

Ready for the definitions 3.3.0: **cascades of up to four boilers and eight heating circuits**.
The add-on bundles 3.3.0 with it.

- **Boilers C and D, heating modules 4 to 8.** The definitions 3.3.0 add `bc3` (address 38) and
  `bc4` (78), the file of `bc1` and `bc2`, and the heating modules `em4` to `em8` (53 to 57),
  their settings read only. The bridge reads and publishes them as the others
  (`weishaupt/bc3/state`, `weishaupt/em5/state`…) and describes them (`boiler3`, `boiler4`,
  `module4` to `module8`). Nothing new in the reading itself: the devices come from the metadata.
- **Nothing is written to `bc3` or `bc4`.** The boilers are read only by their device type
  (`boiler`, `oil_boiler`, `gas_boiler_a`), not by a list of circuits: a write to them is refused
  `read_only` whatever the switches, the definitions or ebusd allow. Tests on the metadata 3.3.0
  hold it for both, and for a setting of `em5` (no write conditions: refused).
- **The cascade follows every boiler.** The regulation `cascade` of `bridge/descriptor` watched the
  flow and return temperatures of `bc1` and `bc2` only. It now watches those of every gas boiler
  of the metadata, in its order, and names only those that answer. The status and load the
  manager reports stay those of the first two boilers (`ka/Boiler1…`, `ka/Boiler2…`): the
  definitions have no message for a third or fourth.
- **`bridge/metadata` holds the circuits present, in compact JSON.** Published whole as up to
  0.4.1, the metadata of 3.3.0 with the write levels is 2.13 MB: over the default packet limit of
  a Mosquitto 2.1 broker (2 000 000 bytes), which closes the connection of a client that publishes
  more, so the bridge never came online (seen on the bench with Mosquitto 2.1.4). Its `messages`
  and `groups` are now those of the circuits present, as the contract always said, and the
  document is published again when a circuit appears; every other part is the whole document's.
  1.71 MB on four boilers and eight heating circuits, 1.37 MB on two boilers. A broker with a
  lower limit (1 MB) still refuses it. The integration ha-weishaupt does not read this topic.
- Tests on the metadata and fixtures of weishaupt-3.3.0 (checked against `sha256sums-3.3.0.txt`).
  The fixtures hold no reading of the new circuits; the tests answer them with those of the same
  file at its first address.

## 0.4.1 (2026-12-17)

A safety correction: **writes turned on at run time no longer come back on after a restart**, neither from the state file nor from a retained command.

- **The impact up to 0.4.0.** A write switch turned on while the bridge ran (the integration's
  **Writes** switch, or `{"writes_enabled": true}` on `bridge/config/set`) was stored in the state
  file (`/data/state.json` in the add-on) and **won over the options at every later start**. A
  bridge restarted or updated with the option `writes_enabled: false` could therefore come up with
  writes **on** (`bridge/info` `writes.enabled: true`), and stay so until switched off by hand. The
  same held for `installer_writes_enabled`. This was the documented behaviour, but it let an
  operator believe writes were off when they were not. Seen on an installation updated to 0.3.0.
- **Now the options always decide at start.** Both switches start from their option, `false` by
  default; a change at run time lasts until the next restart and is never stored. That also
  holds the other way: with the option `true`, a switch turned off at run time is on again after
  a restart.
- **The stale file is cleared.** At start the bridge takes `writes_enabled` and
  `installer_writes_enabled` out of the state file without using them (the file goes when nothing
  else is left in it), with a warning in the log when a stored `true` is ignored. Going back to
  0.4.0 or before therefore does not turn writes on again from the old file.
- **A retained command is no longer carried out.** A command published retained (for example
  `mosquitto_pub -r … bridge/config/set -m '{"writes_enabled": true}'`) was kept by the broker,
  delivered again at every connection of the bridge, and carried out each time: writes on after
  every restart, the same effect as the state file. Commands are published unretained (the
  contract always said so). Now the bridge does not carry out a command the broker delivers as
  retained, on any command topic (`bridge/config/set`, `/set`, `/installer/set`,
  `/program/<id>/set`): it logs a warning and clears it from the broker. An empty message on a
  command topic gets no answer (it was answered `invalid_payload`).
- **What to check after updating:** `bridge/info` → `writes.enabled` and `writes.installer_enabled`
  read what the options say. Nothing else changes; the definitions stay at 3.2.1.

## 0.4.0 (2026-12-17)

Ready for the definitions 3.2.1: the manager's status next to a WTC-OB or a WTC-A, and the two
renamed names of the oil boiler. The add-on bundles 3.2.1 with it.

- **The manager's status next to any automat.** From the definitions 3.2.0, ebusd decodes the
  status broadcast of a system manager as `ka/Status` also next to a WTC-OB or a WTC-A 12.00 /
  03.15 ("proposal B" of the definitions), where up to 3.1.x it refused `ka/Status` and the bridge
  read neither status (logged as not established). The bridge asks ebusd whether it lists
  `ka/Status` there (`find -f -c ka`; ebusd prints its circuit `Ka`), and then reads it and
  describes it, and no longer reads the automat's `Status`, which ebusd leaves empty (a retained
  one is taken out). With an ebusd on files before 3.2.0 nothing changes. New key
  `manager_status` of `bridge/info`, for the clients (the Home Assistant integration 2.3.0 reads
  it).
- **The oil boiler's water pressure**, renamed by 3.2.0 with `renamed_from`:
  `SensorValues.waterpressure` and `WaterPressureMin` on `ob/state`, in place of
  `SensorValues.systempressure` and `SystemPressureMin`. Nothing particular in the bridge: a
  retained `ob/state` with the former names is republished without them, and an external ebusd
  still on 3.1.x is read under the former message name. Tested on the release's metadata and
  fixtures.
- **3.2.1**: `DeCoupleMinTemp` of the manager is guarded and described with 8.0 to 78.0 °C (0 to
  50 before), from the metadata; `Inputs` and `Outputs` of `bc1` and `bc2` are read as diagnostics
  polled on demand. No change of code for either.

Give the bridge 0.4.0 the metadata 3.2.x together with ebusd's files of the same release (the
add-on does). With the Home Assistant integration, update the add-on first or with the
integration 2.3.0, not after it.

## 0.3.0 (2026-12-17)

The installation report: on `{"report": true}` (`bridge/config/set`), the bridge reads a fixed list of
read requests once and answers the raw bytes next to the decoded values, for the companion's
*Prepare an installation report*.

- **`report` of `bridge/config/set`**: the list of `report_core.py` (identification, register,
  memory, display-slot and memory-server reads, per device of the scan), one request every 2 s,
  80 at most, in the background; the answer on `bridge/result` (see the contract). No bytes can be
  sent with it.
- **Option `report_raw_reads`** (off by default): starts the internal ebusd with `--enablehex`, for
  the requests no definition covers. Without it those are reported as not possible.

## 0.2.1 (2026-12-16)

A value a device sends for none, below the threshold the definitions 3.0.2 give, is `null`. Ready
for the definitions 3.1.0: the storage tank temperature of the boiler status, the gas boilers of
the WTC-A series, and the setting `DeCoupleMaxTemp`.

- **A value below a field's `absent_below` is published as `null`**, as one equal to `absent` is.
  The definitions 3.0.2 add the key; it is set on `roomtemp` of `HcMode` (`em1`–`em3`) at -50.0: a
  room unit that sends no room temperature puts about -100 there (-99.3 to -99.9), which 0.2.0
  published as the number. `absent` is checked first, then `absent_below`; a value equal to the
  threshold is a reading. With metadata before 3.0.2 (no key) the number is published, as in
  0.2.0. The descriptor carries neither key.
- **Ready for the definitions 3.1**, which rename byte 6 of the boiler status: `storagetemp`, a
  storage tank temperature in half degrees, instead of `fluegastemp`, in `Status`, `Boiler1Status`
  and `Boiler2Status` of `ka/state`, `KaStatus` of `broadcast/state` and `Status` of `ob/state`.
  The bridge publishes it as the metadata names it, with no change of its own. There is no
  `renamed_from`: a retained `fluegastemp` of an earlier run is not taken out at the start, and
  goes with the circuit's first state. The flue gas of `bc1`/`bc2` (`Temperatures`, fault
  memory) keeps its name. An external ebusd still on 3.0.x with the metadata 3.1 gives that byte
  in whole degrees, published as `storagetemp` at twice the value. See the contract, *With the
  definitions 3.1 and later*.
- **Ready for the gas boilers of the WTC-A series** of the definitions 3.1 (device type
  `gas_boiler_a`, circuits `ga12` and `ga315` at 08, of which ebusd loads one). Their status is
  `Status` in `ga12/state` or `ga315/state`; `broadcast/KaStatus`, which ebusd leaves empty there,
  is not read and a retained one is taken out. Nothing is ever written to `ga12` or `ga315`. The
  descriptor gives them a regulation `gas_boiler_a` (`heat_generator`, flow temperature of the
  status). 0.2.0 refused the metadata 3.1 at startup: the two files of that one device have the
  same names ("names used twice on a device"); names are now unique per file where a device's
  files are at the same address. A device type the bridge does not know is read and described,
  with no regulation.
- **A device is there only where ebusd loaded its file.** At `08` ebusd loads upstream's `08..hc`
  for a boiler automat the definitions have no file of: 0.2.0 then listed `bc1` and `ob` as
  waiting for ever; no boiler of the metadata is there now.
- **The status broadcast under a system manager with a WTC-A or a WTC-OB** is not read: ebusd has
  no `ka/Status` there and decodes the manager's status as `ob/Status` or `ga12`/`ga315/Status`,
  with the boiler's meaning (0.2.0 published it as the oil boiler's status). The combination is
  not established; the bridge logs it, describes none of these messages and takes them out of
  retained states.
- **`DeCoupleMaxTemp` of the system manager is a setting** with the definitions 3.1.0 (8 to 78 °C,
  step 0.5, heating engineer level, on `ka/installer/set` with `"confirm": true`). The bridge
  takes it from the metadata with no change of its own.
- Tested on a simulated ebusd answering from the fixtures of the definitions 3.1.0 (the assets of
  the release weishaupt-3.1.0) and of 2.4.0; what 3.1 changes from 3.0.2 is checked against the
  metadata of 3.0.2. Not run on a bus with 3.x.

**Home Assistant add-on.** The definitions 3.1.0 go into the add-on with this version:
`DEFS_VERSION=3.1.0`, `DEFS_SHA256=53501c77891810557c152d5b09329f30701219919937d1eb2a250e6455bfbc97`
(`weishaupt-ebusd-config-3.1.0.tar.gz`) and
`DEFS_METADATA_SHA256=e206ba5d2bc7a005239096a7b32def3019eb4b48d8ac264bf27a2e9f7da00734`
(`weishaupt-metadata-3.1.0.json`), from the release's `sha256sums-3.1.0.txt`. The default of the
Dockerfile here is unchanged.

## 0.2.0 (2026-12-16)

Reads the definitions 3.x (load 3.0.1 or later; 3.0.0 is a pre-release with the same ebusd files),
and keeps reading 2.x. A minor version: with the definitions 3.x the payloads of `<circuit>/state`
change (keys renamed, a number becomes a name, the status broadcast moves), and before 1.0 such a
change takes the second number. With the definitions 2.x the topics and payloads are those of
0.1.12, but for the results of a value-list setting, of `refresh`, and of `NaN` or `Infinity` given
as a value (below).

- **Definitions 3.x accepted** (0.6.0 up to, not including, 4.0.0). What a client sees change with
  them is in the contract, *With the definitions 3.0.0 and later*:
  - `fs1`–`fs3/state`: `HolidayStartYear` and `HolidayEndYear` instead of `HolidayStartThird` and
    `HolidayEndThird`; `ControlVariation` is the name of an entry (`ConstantFlow`, `Outside`,
    `OutsideAndRoom`, `Room`), not 0 to 3.
  - `ka/state`, under a system manager: `Status`, the status the manager broadcasts, with
    `boilerdemand`, `dhwload`, `decoupletemp`, `heatdemandtemp` where `broadcast/KaStatus` had
    `flame`, `dhwpump`, `supplytemp`, `supplysettemp`.
  - `ob/state`, on an oil boiler WTC-OB: `Status`, with the phases of the oil automat.
  - The boiler status bits `fan` and `burnerstatus` become `powerrequested` and
    `powerrequesttaken` in `broadcast/KaStatus`, `ka/Boiler1Status` and `ka/Boiler2Status`, and
    `ka/Status` has those names.
  - `broadcast/KaStatus` is no longer read nor described where a manager or an oil boiler is on
    the bus: ebusd leaves it empty there. A gas boiler without a manager keeps it.
  - On an oil boiler WTC-OB with an external ebusd still on 2.x definitions there is no boiler
    status at all until that ebusd is updated: `ob/Status` stays empty and `broadcast/KaStatus`
    is not read (a retained one is taken out), where 0.1.12 published `KaStatus`. That ebusd
    decodes the oil phases with the gas automat's names, which the bridge does not publish.
  - `bridge/descriptor`: `ka/Status` in the cascade and its watch list, `ob/Status` in the oil
    boiler's; `ControlVariation` offers its four names (`value_labels`), no bounds.
- **`ControlVariation` is written by name** at the installer level
  (`{"ControlVariation": "Outside", "confirm": true}`); the raw value 0 to 3 is taken too. The
  write guards are unchanged.
- **Renamed messages and fields are followed** (`renamed_from` of the metadata): a setting or a
  `refresh` named by its former name acts on the setting of now (`requested_as` in the result);
  an external ebusd still on older definitions is read by the former name, and the manager's
  status from `broadcast/KaStatus`; a loop of the descriptor keeps a point a release renames.
- **A retained `<circuit>/state` of an earlier run loses its former names.** The bridge also
  subscribes to `<base_topic>/+/state`: a state the broker kept, which this connection has not
  published yet, is republished at once without the keys under a name the metadata no longer
  gives them (`HolidayStartThird`, `HolidayEndThird`, the four former fields of the manager's
  status, `fan` and `burnerstatus`, `broadcast/KaStatus` where `ka/Status` or `ob/Status` takes it over). Every other key
  stays, and a device whose reads fail keeps its retained state, as in 0.1.12.
- **`refresh` reads as the reading loop does**, by a former name where ebusd runs older
  definitions, and names each item it could not read in `not_refreshed` (`invalid_payload`,
  `unknown_message`, `read_failed`) instead of leaving it out without a word.
- **`NaN`, `Infinity` and a whole number too large for a float as the value of a setting** are
  refused as `out_of_range`, with `NaN` and `Infinity` given back as text in the result; 0.1.12
  answered `internal_error` (nothing was sent either way).
- **Results of a value-list setting:** `confirmation_required` gives `values` (the names) instead
  of `min` and `max`; a fraction is no longer taken as the entry of its whole part.
- Tested on a simulated ebusd answering from the fixtures of the definitions 3.0.1 (the assets of
  the release weishaupt-3.0.1) and of 2.4.0: German and Dutch labels taken as they are; the heating
  curves, `curve_formulas` and `curves`, passed on `bridge/metadata` as they are; the room
  temperature of a heating module (`HcMode` `roomtemp`), about -100 when the room unit sends none,
  without bounds in the descriptor and published as it is. Not run on a bus with 3.x.
- **The names of the regulations in the descriptor**, the only labels the bridge writes itself, have
  German and Dutch beside English and French, with the terms of the definitions (`Heizkreis`,
  `Stookkring`, `Kaskadenmanager`, `Cascademanager`…). Each is given in every language the metadata
  declares, in English for a language the bridge does not know.

**Home Assistant add-on.** The definitions 3.0.1 go into the add-on together with this version
only: `DEFS_VERSION=3.0.1` and the SHA-256 of its archive and metadata, from the release's
`sha256sums-3.0.1.txt`. The default of the Dockerfile here is unchanged.

## 0.1.12 (2026-12-15)

A circuit that becomes readable during a long reading pass, and the oil boiler WTC-OB of the
definitions 2.4.0.

- **A circuit ebusd becomes able to read during a long reading pass is taken within a minute**, in
  the middle of that pass, and read in full at once. 0.1.11 asked ebusd again about the circuits in
  `circuits_waiting` only between passes, and the first pass reads every setting, program and fault
  memory: up to a quarter of an hour on a noisy bus. On the test installation (03/12/2026) ebusd
  had loaded the files of `em1`, `em2` and `em3` ten seconds after the start, and the bridge took
  them two minutes later, when its first pass ended. While circuits wait, the reading loop now asks
  ebusd again once a minute before its next read, as the contract already says: `info` and `find`,
  answered by ebusd itself, nothing sent to the bus. The pass then goes on where it was.
- **The oil boiler WTC-OB is read, as circuit `ob`, like the gas boilers, and never written.**
  The definitions 2.4.0 add the oil automat WTC-OB (device type `oil_boiler`) at address `08`, the
  address of the first gas boiler; ebusd loads the file of one or the other by what the device
  reports. The bridge now reads the circuit of the file ebusd loaded at a shared address: an oil
  boiler is read as `ob`, not `bc1`, and an installation of gas boilers no longer lists `ob` under
  `circuits_waiting` (the bridge 0.1.11 did with the definitions 2.4.0, as the add-on 0.1.12 bundles
  them).
  - `ob/faults`: the fault memory of the oil boiler, sixteen entries read as two messages each
    (`FaultHistoryEntry<n>` and `FaultHistoryEntry<n>Values`), the most recent first by its pointer.
    An entry whose second message is not read is there without its values. `counters` is `[]`: the
    counters of F12 and W12 are one message of `ob/state`, `FaultCounters12`.
  - Descriptor: an `oil_boiler` regulation (flow temperature measured, return watched) with a block
    of faults whose catalogue is its own, `[]` while the definitions carry no list of the oil
    boiler's codes.
  - Writes: the boiler circuits are those of the device types `boiler` and `oil_boiler`, `bc1`,
    `bc2` and `ob`; nothing is sent to them, whatever the switches.
  - Tested on a simulated ebusd answering from the fixtures of the definitions 2.4.0 (the oil
    boiler's are reads of a third-party installation), and on the test installation (gas boilers)
    with the same metadata. Not run against an oil boiler on a bus.

## 0.1.11 (2026-12-03)

Reading after a restart into a noisy bus. Found on the bus of the test installation with 0.1.9
(02/12/2026); 0.1.5 does the same on that bus, and the fix is not specific to 0.1.9.

- **A device is read once ebusd holds its definitions, not as soon as ebusd lists its address.**
  ebusd lists an address it sees on the bus before its scan of the device has loaded a file for it,
  and answers every read of that circuit `ERR: element not found`. The bridge counted such a device
  as present, read nothing of it without a word, and kept it so. It now asks ebusd whether it holds
  definitions of the circuit; a circuit ebusd lists but cannot read yet is on the new field
  `circuits_waiting` of `bridge/info`, logged once, and asked again each minute.
- **The run-time checksum is probed again** each minute while it is `unknown`, and when a device
  becomes readable its write definitions are taken. Until now both happened once at start-up: a
  start before ebusd's scan had got through left `run_time_checksum: unknown`, and so no write,
  until the next restart.
- **A device that becomes readable after the start is read in full at once:** its settings,
  programs and fault memory, instead of at the next hourly pass (up to an hour later).
- A device whose reads fail on the bus (`SYN received`, `read timeout`) holds back no other: this
  was already so, and a test now keeps it.

There is no bridge 0.1.10: that number went to an add-on that brought back the content of 0.1.8.

## 0.1.9 (2026-12-02)

Regulation descriptor on `bridge/descriptor`, boiler fault memory most recent first.

**The number.** The Home Assistant add-on has moved on by itself since 0.1.5: its versions 0.1.6,
0.1.7 and 0.1.8 carry the bridge 0.1.5 with the definitions 2.0.1, 2.1.0 and 2.1.1, and the store
offers an update only for a higher number. This version takes the next number free on both sides,
so the bridge and its add-on are the same version again. There is no bridge 0.1.6, 0.1.7 or 0.1.8.

- **New retained topic `<base_topic>/bridge/descriptor`: the regulation descriptor.** One document
  for every device that answers on the bus. It names the control loops (a heating circuit per room
  unit, the circuit of each heating module, the system manager's own circuit, the boiler cascade,
  hot water, each boiler) with their setpoint, measured value and actuators, and gives for each value
  the topic and the JSON Pointer it is read at, its unit, its bounds, its write state and where it
  is written; the weekly programs; a block of faults per boiler with the catalogue of its codes.
  Published at start-up and again when a device answers the scan later. Format:
  [docs/regulation-descriptor.md](docs/regulation-descriptor.md) and its JSON Schema, `"schema": 1`;
  what this bridge puts in it: the contract, section `bridge/descriptor`. The document informs
  clients and controls nothing: the bridge does not read it back and the write guards do not depend
  on it. If it cannot be built, the bridge logs the error, clears the topic and goes on.
- **New option `room_unit_modules`** (`ROOM_UNIT_MODULES`; empty by default): which heating module
  drives the circuit of each room unit, `fs2=em2,fs3=em3`. A fact of the installation that the
  definitions do not hold. It changes the descriptor only: the heating circuit of a room unit then
  names the pump and the mixer of its module. Neither reads nor writes change.
- **Changed payload: `<circuit>/faults` (`bc1`, `bc2`) gives the fault memory most recent first,
  and real counts.** Up to 0.1.5 the history was always in slot order and every `count` of
  `counters` was `null`: the bridge asked for the pointer of the memory and for the counters under
  names the definitions do not have. `history` now starts at the slot the automat wrote last and
  goes back round the ring; it stays in slot order when the pointer is not read or does not name
  the end of a slot. Each entry keeps its `slot`, and the keys of the payload are the same. **For
  whom:** a client that took `history[0]` for the last fault now gets it (it got slot 1); a client
  that sorts by `slot` sees no change; a client that reads `count` gets a number. The integration
  ha-weishaupt does not subscribe to this topic. For up to a day after a new fault an older entry
  may come first: the pointer is read with the state, the slots once a day.
- **Unchanged:** `bridge/metadata`, `bridge/info` but for the version, the `state`, `program`,
  `result` and write topics, the guards, the accepted definitions (`>=0.6.0, <3.0`), the default
  `DEFS_VERSION` of the Dockerfile (1.3.1) and the bundled metadata.
- **Units of the boilers (definitions 2.2.0).** The descriptor takes each unit from the metadata of
  the definitions. Up to definitions 2.1.1 three live values of each boiler have none
  (`Operation.ionisation`, `FanOperation.fanspeedset`, `FanOperation.fanspeedactual`): they carry
  `"unit": null` and keep the boilers below level 2 of the format. Definitions 2.2.0 (released
  2026-12-02) give them `µA` and `1/s`; no code changes for it, the image only has to be built with
  that release (`DEFS_VERSION`, `DEFS_SHA256`, `DEFS_METADATA_SHA256`).

**Home Assistant add-on.** This is the bridge's source. The add-on of
[aghulas/ha-addons](https://github.com/aghulas/ha-addons) (branch `weishaupt`) is not changed by it.
Its add-on 0.1.9, not published with this release, will bring to an installation, in one update: the new topic, the changed payload
of `<circuit>/faults`, and the definitions it is built with. An integration ha-weishaupt in the
ebusd mode compares the units of its metadata with those ebusd loaded: there, the metadata file of
the same definitions release goes beside the configuration at the same time as the CSV. With the
bridge (MQTT mode) it compares nothing.

**Checked:** 81 tests against a simulated bus (`python3 -m pytest -q`), definitions 1.3.1, 2.0.0 and
2.2.0; with the metadata file of the release 2.2.0 the descriptor misses nothing at levels 1 and 2.
**Not checked:** anything on a real bus — the document, the order of the fault memory, the counts;
an image built from this version.

## 0.1.5 (2026-11-29)

Definitions 2.0.0 are accepted and a negative divisor is a multiplier. Notice:
<https://github.com/aghulas/weishaupt2mqtt/releases/tag/v0.1.5>.

## 0.1.4 and earlier

Not tagged. The contract lists what 0.1.4 and 0.1.3 did differently ("Where 0.1.4 differs from this
contract").
