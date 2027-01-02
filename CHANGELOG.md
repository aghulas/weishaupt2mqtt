# Changelog

What each version of the bridge changes for you, in a line or two. The versions up to 2027.1.0 in full: [docs/changelog-2026.md](docs/changelog-2026.md). The topics: [docs/mqtt-contract.md](docs/mqtt-contract.md).

From 2027.1.0 on, the number is the year, the month and a count, as in Home Assistant, and the add-on has the same one. **Do this first** marks what needs you.

## Not released

- New, off by default: P32 (flow switching difference) of a boiler WTC-GB 210 to 300, software 11.04, under a system manager can be written, and 29 more of its settings. 25 were changed and set back on a real boiler, five only on a simulated one. **Read "Settings of a boiler" in the README first.** Needs definitions that open it.

## 2027.1.0 (2026-12-31)

- New: compare a value with the display of the device. The bridge reads a few values twice, when you ask, and gives their bytes. The integration 2027.1.0 has a page for it, *Checks*.
- Definitions 4.11.0: outside sensor configured on the WTC-GB, burner hours and starts since the reset (I41, I40) on the WTC-A 03.15, ten readings of the WTC-A 02.16. A solar controller WCM-SOL 42.41 has its own circuit, `wcmsol`, and no longer gets the settings of a system manager.
- A room unit without an outside temperature no longer publishes -100 °C, nor false setpoints when the bridge starts.

**Do this first**: nothing, unless a script of yours compares `OutsideWeightedTemp` with -100: it gets `null` now. With a WCM-SOL, check any setting you wrote under `ka`: it is not the solar controller's own.

## 0.8 and before

- **0.8.2** (2026-12-30): a missing sensor is `null` in four more readings. Definitions 4.10.1.
- **0.8.1** (2026-12-30): the clock can be set without a system manager.
- **0.8.0** (2026-12-28): the minimum pump speed (P42) of a WTC-A 03.15 can be written, off by default. **Read the warning in the README before turning it on**: the boiler could lock. Definitions 4.10.0.
- **0.7.0** (2026-12-27): 97 more settings can be written. Definitions 4.9.0; the integration needs 2.17.0 to offer them.
- **0.6.9** (2026-12-26): what is shown after a failed read, a failed write or a new fault. Definitions 4.8.0.
- **0.6.1 to 0.6.8** (2026-12-23 to 2026-12-26): definitions 4.2.0 to 4.7.1, corrections at the start and when a connection is cut.
- **0.6.0** (2026-12-22), **breaking**: the topic `sol/state` is gone, use `wrsol/state`. Definitions 4.1.0.
- **0.5.x** (2026-12-20 to 2026-12-21): ready for the definitions 4.0.0. With them, some settings move between `<circuit>/set` and `<circuit>/installer/set`.
- **0.4.x** (2026-12-17 to 2026-12-19): definitions 3.2.1 to 3.9.0. From 0.4.1, writes turned on at run time are off again after a restart.
- **0.3.0** (2026-12-17): the installation report.
- **0.2.x** (2026-12-16): definitions 3.x. **Breaking** with them: names in `<circuit>/state` change.
- **0.1.x** (2026-11 to 2026-12-15): first versions.
