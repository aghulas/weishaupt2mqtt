# Changelog

Release history of the bridge `weishaupt2mqtt`. The text of a version is also the notice of its GitHub
release. What a published version does differently from the contract is kept in
[docs/mqtt-contract.md](docs/mqtt-contract.md), "Where … differs from this contract".

## Unreleased (0.1.9 proposed)

Not released: no tag, no GitHub release, no add-on. The version number and the release are the
owner's.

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
  `"unit": null` and keep the boilers below level 2 of the format. Definitions 2.2.0 give them `µA`
  and `1/s`; no code changes for it, the image only has to be built with that release
  (`DEFS_VERSION`, `DEFS_SHA256`, `DEFS_METADATA_SHA256`).

**Home Assistant add-on.** This is the bridge's source. The add-on of
[aghulas/ha-addons](https://github.com/aghulas/ha-addons) (branch `weishaupt`) is not changed by it.
An add-on 0.1.9 would bring to an installation, in one update: the new topic, the changed payload
of `<circuit>/faults`, and the definitions it is built with. An integration ha-weishaupt in the
ebusd mode compares the units of its metadata with those ebusd loaded: there, the metadata file of
the same definitions release goes beside the configuration at the same time as the CSV. With the
bridge (MQTT mode) it compares nothing.

**Checked:** 80 tests against a simulated bus (`python3 -m pytest -q`), definitions 1.3.1 and 2.0.0;
one of them builds the descriptor from the 2.0.0 metadata carrying the six units of 2.2.0 and finds
nothing missing at level 2. **Not checked:** anything on a real bus — the document, the order of the
fault memory, the counts; the metadata file of the release 2.2.0 itself, which is not published (the
test uses a stand-in, to replace by the file: `tests/test_descriptor.py`, `_metadata_with_boiler_units`);
an image built from this version.

## 0.1.5 (2026-11-29)

Definitions 2.0.0 are accepted and a negative divisor is a multiplier. Notice:
<https://github.com/aghulas/weishaupt2mqtt/releases/tag/v0.1.5>.

## 0.1.4 and earlier

Not tagged. The contract lists what 0.1.4 and 0.1.3 did differently ("Where 0.1.4 differs from this
contract").
