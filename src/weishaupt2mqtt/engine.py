"""Core Weishaupt engine: ebusd polling, decoding, and guarded level-1/level-2 writes."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from . import __version__, clock, descriptor, faults, hypotheses, report_core
from .config import Config
from .ebusd import (
    EbusdClient,
    EbusdConnectionError,
    EbusdError,
    EbusdInfo,
    EbusdLate,
    EbusdNoData,
    EbusdNotFound,
)
from .guard import WriteGuard, WriteRefused
from .model import (
    ACCEPTED_DEFINITIONS,
    HYPOTHESIS_LEVEL,
    INSTALL_LEVEL,
    OWN_STATUS_UNDER_MANAGER,
    Field,
    Hypothesis,
    Message,
    Model,
    accepts,
    loaded_circuits,
)
from .programs import (
    DayError,
    Program,
    SlotSpec,
    _time,
    parse_day,
    program_specs,
    range_of_raw,
    raw_of_fields,
    raws_of_day,
)
from .writes import WriteSpec, capability, linked, write_specs

_LOGGER = logging.getLogger(__name__)
PROBE_SETTING = "ka/BlockingTime"
# Device types of the boiler automats (`devices[].type` of the metadata): nothing is ever written to them, whatever
# the definitions or ebusd allow. `boiler_circuits` of the engine are their circuits, and always these five: the gas
# boilers WTC-GB, the oil boiler WTC-OB, the gas automats of the WTC-A series (`gas_boiler_a`, definitions 3.1).
BOILER_TYPES = frozenset({"boiler", "oil_boiler", "gas_boiler_a"})
BOILER_CIRCUITS = frozenset({"bc1", "bc2", "ob", "ga12", "ga315"})
CLOCK_KEY = "broadcast/Datetime"
CLOCK_REGISTER = "fe:0700"  # key of the clock broadcast in the write guard
CLOCK_QUIET = 1.0  # seconds before second 00 during which the reading loop sends nothing to ebusd
REPORT_GAP = report_core.DEFAULT_GAP  # seconds between two requests of the installation report
STALL_AFTER = 300.0  # seconds without any reading activity after which the reading loop counts as stalled
# the write switches stored in the state file up to 0.4.0: taken out at start, never used (see `_clear_persisted_switches`)
SWITCH_KEYS = frozenset({"writes_enabled", "installer_writes_enabled"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _finite(number: int | float) -> bool:
    """Whether a number of a command is a finite float (a JSON integer may be too large for one)."""
    try:
        return math.isfinite(float(number))
    except OverflowError:
        return False


def _echo(value: Any) -> Any:
    """A value of a command as a result gives it back: NaN and Infinity, which json.loads takes but strict JSON
    has no number for, as the text that was sent (`"NaN"`, `"Infinity"`, `"-Infinity"`)."""
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    return value


def _parse_scalar(field: Field, raw_text: str) -> Any:
    """Convert one ebusd field string to a clean JSON scalar (None for absent/replacement)."""
    text = raw_text.strip()
    if not text or text == "-":
        return None
    if field.values is not None:
        # Boolean-like 0=off / 1=on stays string or bool? Keep ebusd value name for value lists
        # except pure on/off? Keep ebusd value name (matches metadata value_labels) — clean & unambiguous.
        return text
    try:
        num = float(text)
    except ValueError:
        return text
    # `absent` first (the value the device sends for no sensor), then `absent_below` (a value below it is none sent;
    # one equal to it is a reading)
    if field.absent is not None and abs(num - field.absent) < 1e-6:
        return None
    if field.absent_below is not None and num < field.absent_below:
        return None
    if num.is_integer() and (field.divisor is None or field.divisor == 1 or field.divisor < 0) and (field.step is None or field.step >= 1):
        return int(num)
    return num


def decode_message(message: Message, raw_values: tuple[str, ...]) -> tuple[bool, Any]:
    """Decode an ebusd reading for `message`.

    Returns `(valid, decoded)`. `valid` is False when a `guard` field (`firstbyte`) is non-zero
    (the caller must discard the reading and keep the previous value).
    """
    for field in message.fields:
        if field.guard and field.index < len(raw_values):
            val = raw_values[field.index].strip()
            if val not in ("0", "0.0"):
                return False, None

    usable = [f for f in message.fields if not f.skip and not f.guard]
    if not usable:
        return True, None
    if len(usable) == 1:
        f = usable[0]
        raw = raw_values[f.index] if f.index < len(raw_values) else ""
        return True, _parse_scalar(f, raw)

    out: dict[str, Any] = {}
    for f in usable:
        raw = raw_values[f.index] if f.index < len(raw_values) else ""
        out[f.name] = _parse_scalar(f, raw)
    return True, out


def _ranges_to_list(ranges: list[tuple[int, int]]) -> list[str]:
    return [f"{_time(s)}-{_time(e)}" for s, e in ranges]


class _ReportEbusd:
    """What report_core may ask of ebusd: reading commands, and `hex` for a read of its list only (the client
    refuses anything else before sending). An error comes back as ebusd's text."""

    def __init__(self, client: EbusdClient) -> None:
        self.client = client

    async def command(self, text: str) -> str:
        try:
            if text.startswith("hex "):
                return await self.client.report_hex(text.removeprefix("hex "))
            return await self.client.command(text)
        except EbusdError as err:
            return f"ERR: {err}"


class WeishauptEngine:
    """Stateful Weishaupt controller sitting between `EbusdClient` and the MQTT bridge."""

    def __init__(self, config: Config, client: EbusdClient | None = None) -> None:
        self.config = config
        self.client = client or EbusdClient(config.ebusd_host, config.ebusd_port, timeout=config.ebusd_timeout)
        self.raw_metadata: dict[str, Any] = json.loads(Path(config.metadata_path).read_text(encoding="utf-8"))
        # with the experimental reads, the hypotheses (definitions 4.0.0, level NOT_YET_CONFIRMED) join the messages:
        # read only, read with the settings, published and described marked experimental
        self.model: Model = Model.from_dict(self.raw_metadata, experimental=config.experimental_reads)
        if not accepts(self.model.version):
            (first, beyond) = ACCEPTED_DEFINITIONS
            _LOGGER.warning("The metadata is of the definitions %s; this bridge is made for %s to before %s",
                            self.model.version, ".".join(map(str, first)), ".".join(map(str, beyond)))
        self.boiler_circuits: frozenset[str] = BOILER_CIRCUITS | {
            c.circuit for d in self.model.devices.values() if d.type in BOILER_TYPES for c in d.circuits}

        self.guard = WriteGuard(
            writes_enabled=config.writes_enabled,
            installer_writes_enabled=config.installer_writes_enabled,
            max_per_hour=config.max_writes_per_hour,
        )
        self._clear_persisted_switches()  # the options decide at start, never a stored value

        self.info: EbusdInfo | None = None
        self.present_circuits: list[str] = []  # circuits ebusd can read (it holds their definitions)
        self.waiting_circuits: list[str] = []  # circuits ebusd lists but cannot read yet
        self._status_unread: list[str] = []  # status messages not read: a manager with an automat of its own status
        # ebusd lists `ka/Status` next to an automat with a status of its own (definitions 3.2.0 and later): the
        # manager's broadcast is decoded as the manager's status, the automat's stays empty (`Model.superseded`)
        self.manager_status = False
        self.own_address: str | None = None
        self.checksum_capability: str = "unknown"
        self.specs: dict[str, WriteSpec] = {}
        self.placeholders: dict[str, str] = {}
        self.programs: dict[str, Program] = {}
        self.slot_specs: dict[str, SlotSpec] = {}
        # what ebusd shows of the lines that carry an access level, on the present circuits (`_check_levels`):
        # installer settings whose write line it hides (not granted `install`), hypotheses it lists
        self.install_hidden: list[str] = []
        self.hypotheses_listed: list[str] = []

        # Latest decoded state per circuit / program / faults
        self.states: dict[str, dict[str, Any]] = {}
        self.programs_state: dict[str, dict[str, dict[str, Any]]] = {}
        self.faults_state: dict[str, dict[str, Any]] = {}
        self.last_clock: clock.Broadcast | None = None
        self.last_clock_sync: str | None = None
        self.clock_writable = False  # ebusd loaded the write definition of the date and time broadcast
        self._clock_attempt = time.monotonic()  # the periodic broadcast first comes one interval after the start
        # wall clock and sleep of the clock broadcast, replaced by the tests
        self._now: Callable[[], datetime] = datetime.now
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self._bus_free = asyncio.Event()  # cleared around second 00 of a clock broadcast
        self._bus_free.set()

        # Health of the reading side, shown in `bridge/info` and followed by `bridge/state`
        self.ebusd_reachable = False
        self.read_error: str | None = None  # the exception of the last reading pass, None when it went through
        self.last_activity = time.monotonic()  # last time the reading loop did something
        self._monotonic: Callable[[], float] = time.monotonic
        self._devices_asked = time.monotonic()  # last time ebusd was asked for its devices (`devices_due`)
        # Set by the reading loop for the length of a pass: awaited before each of its reads (see `_poll_read`)
        self.before_read: Callable[[], Awaitable[None]] | None = None
        # held while the installation report reads: the reading loop waits, so that the report's paced requests
        # are the only ones on the bus for those two to three minutes
        self._report_lock = asyncio.Lock()
        self._health_reason: str | None = None
        self._health_since = _now_iso()

        # Pre-index messages and program groups by circuit
        self._messages_by_circuit: dict[str, list[Message]] = {}
        for msg in self.model.messages.values():
            self._messages_by_circuit.setdefault(msg.circuit, []).append(msg)
        self._groups_by_circuit: dict[str, dict[str, Any]] = {}
        for group in self.model.groups.values():
            if group.family in ("program", "dhw_program", "circ_program"):
                self._groups_by_circuit.setdefault(group.circuit, {})[group.id] = group

    def _clear_persisted_switches(self) -> None:
        """Take the write switches out of the state file of an earlier version, without using them.

        Up to 0.4.0 a switch changed at run time was stored there and won over the options at the next
        start, so that a write switch turned on once stayed on over restarts and updates. The options
        decide at start now; the stored values are removed so that going back to 0.4.0 or before does
        not turn writes on again from the stale file.
        """
        path = self.config.state_file
        if path is None or not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or not (SWITCH_KEYS & data.keys()):
            return
        for key in sorted(SWITCH_KEYS & data.keys()):
            if data[key] is True and not getattr(self.guard, key):
                _LOGGER.warning("The state file %s held %s = true from an earlier run: ignored, the option "
                                "(false) is in force", path, key)
        rest = {k: v for k, v in data.items() if k not in SWITCH_KEYS}
        try:
            if rest:
                path.write_text(json.dumps(rest, indent=2), encoding="utf-8")
            else:
                path.unlink()
        except OSError as err:
            _LOGGER.warning("Could not take the write switches out of %s: %s", path, err)

    async def start(self, *, wait_for_slaves: bool = False) -> None:
        """Query ebusd info, load definitions for present circuits, and probe write capability."""
        self.info = await self.client.info()
        self.ebusd_reachable = True
        slave_addresses = {
            a.address for a in self.info.addresses.values() if a.role == "slave" and not a.own
        }
        if wait_for_slaves and 0 < len(slave_addresses) < 6:
            for _ in range(5):
                await asyncio.sleep(2.0)
                self.info = await self.client.info()
                new_slaves = {
                    a.address for a in self.info.addresses.values() if a.role == "slave" and not a.own
                }
                if len(new_slaves) >= 6 or len(new_slaves) == len(slave_addresses):
                    slave_addresses = new_slaves
                    break
                slave_addresses = new_slaves

        for addr in self.info.addresses.values():
            if addr.own and addr.role == "master":
                self.own_address = addr.address
                break

        self.present_circuits = []
        self._devices_asked = self._monotonic()
        await self._take_circuits()
        await self._load_definitions()

    def _listed_circuits(self) -> list[str]:
        """Circuits of the devices whose slave address ebusd lists, and the broadcasts. Listed is not readable:
        ebusd lists an address it saw on the bus before its scan of the device has loaded a file for it."""
        assert self.info is not None
        slaves = [a for a in self.info.addresses.values() if a.role == "slave" and not a.own]
        loaded = loaded_circuits({a.address: a.files for a in slaves})
        circuits: list[str] = []
        for dev in self.model.present_devices({a.address for a in slaves}, loaded).values():
            for c in dev.circuits:
                if c.circuit not in circuits:
                    circuits.append(c.circuit)
        if "broadcast" not in circuits and "broadcast" in {m.circuit for m in self.model.messages.values()}:
            circuits.append("broadcast")
        return circuits

    async def _readable(self, circuit: str) -> bool:
        """Whether ebusd holds read definitions of the circuit (`find -f -c`, nothing sent to the bus). Without
        them it answers every read of the circuit `ERR: element not found`, before sending anything."""
        try:
            return bool(await self.client.definitions(circuit))
        except EbusdConnectionError:
            raise
        except EbusdError as err:
            _LOGGER.debug("Could not list the definitions of %s: %s", circuit, err)
            return False

    async def _manager_status_listed(self) -> bool:
        """Whether ebusd lists the manager's status (`ka/Status`) where a system manager and a boiler automat with a
        status of its own are both present (`find -f -c ka`, nothing sent to the bus). From the definitions 3.2.0
        ebusd loads it from the broadcast file and prints its circuit `Ka`: only the name is compared. False on any
        other bus, and where ebusd cannot be asked (the earlier answer is kept then)."""
        manager = OWN_STATUS_UNDER_MANAGER[0]
        if not self.model._own_status_under_manager(set(self.present_circuits)):
            return False
        circuit, name = manager.split("/")
        try:
            return any(d.name == name for d in await self.client.definitions(circuit))
        except EbusdConnectionError:
            raise
        except EbusdError as err:
            _LOGGER.debug("Could not list the definitions of %s: %s", circuit, err)
            return self.manager_status

    async def _take_circuits(self) -> list[str]:
        """Add to `present_circuits` the listed circuits ebusd can now read; the others wait (`waiting_circuits`)
        and are asked again at each refresh of the devices. Returns the circuits added."""
        listed = self._listed_circuits()
        new: list[str] = []
        for circuit in listed:
            # the broadcasts are defined apart from any device (`broadcast.csv`) and read as before, unasked
            if circuit not in self.present_circuits and (circuit == "broadcast" or await self._readable(circuit)):
                self.present_circuits.append(circuit)
                new.append(circuit)
        # a circuit whose address another present circuit answers for (`bc1` and `ob` at `08`) is not waited for:
        # ebusd loaded the file of the other one
        taken = {self.model.address_of(circuit) for circuit in self.present_circuits}
        waiting = [circuit for circuit in listed
                   if circuit not in self.present_circuits and self.model.address_of(circuit) not in taken]
        self.manager_status = await self._manager_status_listed()
        unread = sorted(self.model.status_not_established(self.present_circuits, self.manager_status))
        if unread and unread != self._status_unread:
            _LOGGER.warning("A system manager and a boiler automat with a status of its own are on the bus: ebusd "
                            "decodes the manager's status broadcast with the boiler's meaning. This combination is not "
                            "established; %s not read", ", ".join(unread))
        self._status_unread = unread
        if waiting != self.waiting_circuits:
            if waiting:
                _LOGGER.info("ebusd lists %s but holds no definitions of them yet (its scan of the device has not "
                             "succeeded): not read until it does", waiting)
            self.waiting_circuits = waiting
        return new

    async def _load_definitions(self) -> None:
        """Take the write definitions ebusd loaded for the present circuits, then probe the checksum if it is not
        known yet (a known answer is kept: a probe that fails once must not refuse the writes)."""
        loaded: dict[str, list[Any]] = {}
        for circuit in self.present_circuits:
            try:
                loaded[circuit] = await self.client.definitions(circuit, write=True)
            except EbusdConnectionError:
                raise
            except EbusdError as err:
                _LOGGER.debug("Could not load write definitions for %s: %s", circuit, err)
                loaded[circuit] = []
        self._take_definitions(loaded)
        await self._check_levels(loaded)
        if self.checksum_capability == "unknown":
            await self._probe_checksum()

    def _hypotheses_here(self) -> list[Hypothesis]:
        present = set(self.present_circuits)
        return [h for h in self.model.hypotheses.values() if h.circuit in present]

    async def _check_levels(self, loaded: dict[str, list[Any]]) -> None:
        """Say when ebusd hides lines the bridge needs because it was not granted their access level (definitions
        4.0.0 and later), which it would otherwise do silently: the installer settings' write lines (`install`), and
        with the experimental reads the hypotheses (`NOT_YET_CONFIRMED`). Nothing is sent to the bus (`find -f`)."""
        listed = {(c, d.name) for c, found in loaded.items() for d in found if d.direction == "w"}
        leveled = [m for m in self.model.messages.values() if m.circuit in self.present_circuits
                   and m.write is not None and m.write.level == INSTALL_LEVEL]
        hidden = sorted(m.key for m in leveled if (m.circuit, m.name) not in listed)
        # none of them listed while ebusd lists other write lines (it has loaded the devices' files): not granted
        hidden = hidden if leveled and len(hidden) == len(leveled) and listed else []
        if hidden and hidden != self.install_hidden:
            _LOGGER.warning("ebusd lists no write line of the %d installer settings of level %s on this bus: it was "
                            "not granted that level, and they stay read only. Start ebusd with --accesslevel=%s "
                            "(the add-on's own ebusd has it)", len(hidden), INSTALL_LEVEL, INSTALL_LEVEL)
        self.install_hidden = hidden
        here = self._hypotheses_here()
        if not here:
            self.hypotheses_listed = []
            return
        if not self.model.experimental:
            _LOGGER.info("The definitions %s carry %d experimental reads (hypotheses, level %s) for the devices on "
                         "this bus; not read: the experimental reads are off", self.model.version, len(here),
                         HYPOTHESIS_LEVEL)
            self.hypotheses_listed = []
            return
        names: set[tuple[str, str]] = set()
        for circuit in sorted({h.circuit for h in here}):
            try:
                names |= {(circuit, d.name) for d in await self.client.definitions(circuit)}
            except EbusdConnectionError:
                raise
            except EbusdError as err:
                _LOGGER.debug("Could not list the definitions of %s: %s", circuit, err)
        self.hypotheses_listed = sorted(h.key for h in here if (h.circuit, h.name) in names)
        if not self.hypotheses_listed:
            _LOGGER.warning("Experimental reads are on, but ebusd lists none of the %d hypotheses for this bus: it was "
                            "not granted the level %s (--accesslevel=install;%s)", len(here), HYPOTHESIS_LEVEL,
                            HYPOTHESIS_LEVEL)
        else:
            _LOGGER.info("Experimental reads on: %d hypotheses read with the settings, read only, published as "
                         "experimental", len(self.hypotheses_listed))

    async def _probe_checksum(self) -> None:
        """Whether ebusd computes the run-time checksum, without writing to the bus. `unknown` while no write
        definition is loaded (ebusd has not scanned the devices yet): probed again at each refresh until known."""
        probe_spec = self.specs.get(PROBE_SETTING) or next(iter(self.specs.values()), None)
        if probe_spec is None or probe_spec.key not in self.placeholders:
            self.checksum_capability = "unknown"
            return
        try:
            val = probe_spec.minimum + probe_spec.step
            if val > probe_spec.maximum:
                val = probe_spec.minimum
            correct = await self.client.probe_write(probe_spec.telegram(val))
            placeholder = await self.client.probe_write(
                probe_spec.placeholder_telegram(val, self.placeholders[probe_spec.key])
            )
            self.checksum_capability = capability(correct, placeholder)
        except EbusdConnectionError:
            raise
        except EbusdError as err:
            _LOGGER.warning("Checksum capability probe failed: %s", err)
            self.checksum_capability = "unknown"

    def _take_definitions(self, loaded: dict[str, list[Any]]) -> None:
        self.specs, _not_writable, self.placeholders = write_specs(self.model, loaded)
        self.programs, self.slot_specs, _prog_issues = program_specs(self.model, loaded)
        message = self.model.messages.get(CLOCK_KEY)
        self.clock_writable = bool(
            message is not None and message.write is not None and message.write.source == "31"
            and any(d.name == "Datetime" and d.direction == "w" and d.zz.lower() == "fe" and d.pbsb == "0700"
                    for d in loaded.get("broadcast", [])))

    async def refresh_devices(self) -> list[str]:
        """Ask ebusd for its state (signal, devices) and load definitions if any new circuit appears."""
        self._devices_asked = self._monotonic()
        try:
            self.info = await self.client.info()
        except EbusdConnectionError as err:
            if self.ebusd_reachable:
                _LOGGER.warning("ebusd does not answer: %s", err)
            self.ebusd_reachable = False
            return []
        except EbusdError as err:
            _LOGGER.warning("ebusd answered `info` with an error: %s", err)
            return []
        if not self.ebusd_reachable:
            _LOGGER.info("ebusd answers again")
        self.ebusd_reachable = True
        try:
            new_circuits = await self._take_circuits()
            if new_circuits:
                await self._load_definitions()
                _LOGGER.info("Discovered new circuits: %s (total %s)", new_circuits, self.present_circuits)
            elif self.checksum_capability == "unknown":
                await self._probe_checksum()
        except EbusdConnectionError as err:
            _LOGGER.warning("ebusd does not answer: %s", err)
            self.ebusd_reachable = False
            return []
        return new_circuits

    def devices_due(self) -> bool:
        """Whether ebusd was last asked for its devices a minute ago or more (`poll_cyclic_interval`): what the
        reading loop goes by during a long pass, whose passes it does not count."""
        return self._monotonic() - self._devices_asked >= self.config.poll_cyclic_interval

    def touch(self) -> None:
        """The reading loop is alive (for `reading_stalled`)."""
        self.last_activity = self._monotonic()

    def health(self) -> dict[str, Any]:
        """Whether values are being read: `ok`, and when not, why (`reason`, `detail`), since when.

        Reasons: `ebusd_unreachable`, `no_bus_signal` (ebusd runs but hears nothing: adapter or bus), `reading_failed`
        (the last reading pass ended on an exception), `reading_stalled` (the reading loop did nothing for
        `STALL_AFTER` seconds)."""
        reason: str | None = None
        detail: str | None = None
        if not self.ebusd_reachable:
            reason = "ebusd_unreachable"
        elif self.info is None or not self.info.signal:
            reason = "no_bus_signal"
        elif self.read_error is not None:
            reason, detail = "reading_failed", self.read_error
        elif self._monotonic() - self.last_activity > STALL_AFTER:
            reason = "reading_stalled"
        if reason != self._health_reason:
            self._health_reason, self._health_since = reason, _now_iso()
        return {"ok": reason is None, "reason": reason, "detail": detail, "since": self._health_since}

    def alias_circuits(self) -> dict[str, str]:
        """Circuit present -> its former name, under which its state is also published (`Model.circuit_aliases`):
        `wrsol` -> `sol` from definitions 3.7.0, for the clients of 3.4 to 3.6 (the Home Assistant integration 2.4).
        Deprecated: kept through the bridge 0.5 series, removed in 0.6.0. Read only: nothing is written to it."""
        aliases = self.model.circuit_aliases()
        return {c: aliases[c][0] for c in self.present_circuits if c in aliases}

    def bridge_info(self) -> dict[str, Any]:
        """Payload for `weishaupt/bridge/info`."""
        return {
            "bridge_version": __version__,
            "definitions_version": self.model.version,
            # `preview`: the add-on runs its bundled pre-release of the definitions (option definitions_preview)
            "definitions_set": self.config.definitions_set or None,
            "ebusd_version": self.info.version if self.info else None,
            "run_time_checksum": self.checksum_capability,
            "bus_signal": bool(self.ebusd_reachable and self.info and self.info.signal),
            "health": self.health(),
            # with, for a circuit a release renamed, its former name (`alias_circuits`), read only
            "circuits": list(self.present_circuits) + [former for former in self.alias_circuits().values()],
            "circuits_waiting": list(self.waiting_circuits),
            "manager_status": self.manager_status,
            # the hypotheses of the definitions (4.0.0 and later): read and published marked experimental only when
            # on; `listed`: those ebusd holds (granted NOT_YET_CONFIRMED) on the devices of this bus
            "experimental_reads": {
                "enabled": self.model.experimental,
                "hypotheses": len(self._hypotheses_here()),
                "listed": len(self.hypotheses_listed),
            },
            # installer settings whose write line ebusd hides (not granted the level install): read only here
            "install_level_missing": bool(self.install_hidden),
            "writes": {
                "enabled": self.guard.writes_enabled,
                "installer_enabled": self.guard.installer_writes_enabled,
                "allow_stock_ebusd": self.config.allow_stock_ebusd,
                "used_last_hour": self.guard.used_last_hour,
                "max_per_hour": self.guard.max_per_hour,
            },
            "clock": {
                "writable": self.clock_writable and self.own_address == "31",
                "last_sync": self.last_clock_sync,
                "outside_temp": self.last_clock.outside if self.last_clock else None,
            },
        }

    def filtered_metadata(self) -> dict[str, Any]:
        """Schema-1 metadata of the circuits present (`present_circuits`), each message enriched with its write access
        level (`user` / `installer` / `readonly`). The messages and groups of the other circuits are left out: the
        whole document of the definitions 3.3.0 (958 messages) is over 2 MB, the default packet limit of a Mosquitto
        2.1 broker, which closes the connection of a client that sends more. Every other part is the document's."""
        present = set(self.present_circuits)
        meta = json.loads(json.dumps(self.raw_metadata))
        meta["messages"] = {key: msg for key, msg in meta.get("messages", {}).items() if msg.get("circuit") in present}
        if isinstance(meta.get("groups"), list):
            meta["groups"] = [group for group in meta["groups"] if group.get("circuit") in present]
        # the hypotheses stay out but for those ebusd lists with the experimental reads on (0.5.1: all those of the
        # circuits present were in, the remote controls' 210 program slots too, which ebusd loads for a WCM-FB only)
        unlisted = self.unlisted_hypotheses()
        meta["messages"] = {key: msg for key, msg in meta["messages"].items() if key not in unlisted}
        for key, msg in meta.get("messages", {}).items():
            if key in self.model.hypotheses:
                msg["mqtt_level"] = "readonly"
                msg["experimental"] = True
                continue
            spec = self.specs.get(key)
            if spec is not None:
                msg["mqtt_level"] = "installer" if spec.installer else "user"
            else:
                msg["mqtt_level"] = "readonly"
        return meta

    def unlisted_hypotheses(self) -> set[str]:
        """The hypotheses neither read nor published nor described: all of them with the experimental reads off,
        else those ebusd does not list (`hypotheses_listed`: a file it did not load, a level it was not granted)."""
        if not self.model.experimental:
            return set(self.model.hypotheses)
        return set(self.model.hypotheses) - set(self.hypotheses_listed)

    def _can_send(self, circuit: str) -> bool:
        """Whether a register write of this circuit can go out on this installation at all (`_telegram_for`): not
        to the boiler automats, and only through an ebusd that computes the run-time checksum, or a stock one the
        configuration allows."""
        if circuit in self.boiler_circuits:
            return False
        if self.checksum_capability == "present":
            return True
        return self.checksum_capability == "absent" and self.config.allow_stock_ebusd

    def descriptor(self) -> dict[str, Any]:
        """Payload for `weishaupt/bridge/descriptor`: the regulation descriptor of the devices whose circuits are
        present, with what this bridge accepts to write on this installation, the write switches and the hourly
        budget apart (see `descriptor.build`). A setting `write_setting` refuses for good is left out of the write specs given: one
        ebusd cannot send (`_can_send`), one that needs ebusd's own address 31 when it has another."""
        specs = {
            key: spec for key, spec in self.specs.items()
            if self._can_send(spec.circuit)
            and not (spec.ebusd_source is None and self.own_address and self.own_address != "31")
        }
        programs = {key: program for key, program in self.programs.items() if self._can_send(program.circuit)}
        return descriptor.build(
            self.model,
            self.raw_metadata,
            self.config,
            circuits=self.present_circuits,
            manager_status=self.manager_status,
            left_out=self.unlisted_hypotheses(),
            specs=specs,
            programs=programs,
            max_per_hour=self.guard.max_per_hour,
        )

    def _of_present(self, circuits: list[str] | None) -> list[str]:
        """The present circuits, or those of `circuits` that are present, in the order they were found."""
        if circuits is None:
            return list(self.present_circuits)
        return [circuit for circuit in self.present_circuits if circuit in circuits]

    async def _poll_read(self, circuit: str, name: str, max_age: int) -> tuple[str, ...]:
        """One read of the reading loop: not while a clock broadcast is about to go out. An ebusd that does not
        answer is marked unreachable and ends the pass (EbusdConnectionError). `before_read`, when the reading loop
        set it, comes first."""
        if self._report_lock.locked():
            async with self._report_lock:
                pass
        if self.before_read is not None:
            await self.before_read()
        await self._bus_free.wait()
        self.last_activity = self._monotonic()
        try:
            return await self.client.read(circuit, name, max_age=max_age)
        except EbusdConnectionError:
            self.ebusd_reachable = False
            raise

    async def _read_message(self, msg: Message, max_age: int) -> tuple[str, ...]:
        """A read of the reading loop for `msg` (`_with_fallbacks`)."""
        return await self._with_fallbacks(msg, lambda circuit, name: self._poll_read(circuit, name, max_age))

    async def _with_fallbacks(self, msg: Message, read: Any) -> tuple[str, ...]:
        """`read(circuit, name)` of `msg` by its name; when ebusd does not know that name (it runs older definitions
        than the metadata), where the message was read before (`Model.fallbacks`: its former name, or the broadcast
        it was decoded as). The values are taken by position under the names of the metadata. The reading loop
        and `refresh` read alike."""
        try:
            return await read(msg.circuit, msg.name)
        except EbusdNotFound:
            for key in self.model.fallbacks(msg):
                circuit, name = key.split("/", 1)
                try:
                    return await read(circuit, name)
                except EbusdNotFound:
                    continue
            raise

    async def poll_messages(self, poll_classes: tuple[str, ...], circuits: list[str] | None = None) -> list[str]:
        """Poll messages matching `poll_classes` across present circuits (or `circuits` of them). Returns changed
        circuits."""
        changed: list[str] = []
        superseded = self.model.superseded(self.present_circuits, self.manager_status)  # left empty here: not read
        for circuit in self._of_present(circuits):
            circuit_state = self.states.setdefault(circuit, {})
            circuit_changed = False
            for msg in self._messages_by_circuit.get(circuit, ()):
                if msg.key in superseded:
                    # read before the device that takes it over was there (ebusd had not loaded its file yet): the
                    # value stops here, it must not stay beside the message that replaces it
                    if circuit_state.pop(msg.name, None) is not None:
                        circuit_changed = True
                    continue
                if msg.kind == "program_slot" or msg.family == "fault_history":
                    continue
                if msg.reading_class not in poll_classes:
                    continue
                try:
                    if msg.passive:
                        max_age = 3600
                    elif msg.reading_class == "cyclic":
                        max_age = int(self.config.poll_cyclic_interval)
                    else:
                        max_age = int(self.config.poll_program_interval)
                    raw = await self._read_message(msg, max_age)
                except (EbusdNoData, EbusdNotFound):
                    continue
                except EbusdConnectionError:
                    raise
                except EbusdError as err:
                    _LOGGER.debug("Read %s failed: %s", msg.key, err)
                    continue
                if msg.reading_class == "on_demand":
                    await asyncio.sleep(0.05)
                valid, decoded = decode_message(msg, raw)
                if not valid:
                    continue
                if circuit_state.get(msg.name) != decoded:
                    circuit_state[msg.name] = decoded
                    circuit_changed = True
            if circuit_changed:
                # the values of hypotheses (experimental reads): named, so that a client can mark them
                experimental = sorted(name for name in circuit_state
                                      if f"{circuit}/{name}" in self.model.hypotheses and self.model.experimental)
                if experimental:
                    circuit_state["_experimental"] = experimental
                else:
                    circuit_state.pop("_experimental", None)
                circuit_state["_updated"] = _now_iso()
                changed.append(circuit)
        return changed

    async def poll_programs(self, circuits: list[str] | None = None) -> list[tuple[str, str]]:
        """Read weekly schedules for present circuits (or `circuits` of them). Returns changed
        `(circuit, program_id)` pairs."""
        changed: list[tuple[str, str]] = []
        for circuit in self._of_present(circuits):
            groups = self._groups_by_circuit.get(circuit, {})
            for prog_id, group in groups.items():
                days_map: dict[str, list[str]] = {}
                shared_with: str | None = None
                stored_only = False
                incomplete = False  # a slot read failed in this pass: the week read is not the week of the device
                for day in range(1, 8):
                    ranges: list[tuple[int, int]] = []
                    for slot in range(1, 4):
                        idx = (day - 1) * 3 + (slot - 1)
                        if idx >= len(group.members):
                            continue
                        key = group.members[idx]
                        msg = self.model.messages.get(key)
                        if msg is None:
                            continue
                        if msg.shared_with:
                            shared_with = msg.shared_with.rsplit("/", 1)[0] + "/" + prog_id
                        if msg.write and getattr(msg.write, "stored_only", False):
                            stored_only = True
                        try:
                            raw_fields = await self._poll_read(circuit, msg.name, self.config.program_cache_age)
                        except EbusdConnectionError:
                            raise
                        except (EbusdNoData, EbusdNotFound):
                            continue  # nothing to read there (a slot ebusd has no value or definition for)
                        except EbusdError as err:
                            _LOGGER.debug("Read %s/%s failed: %s", circuit, msg.name, err)
                            incomplete = True
                            continue
                        raw_val = raw_of_fields(raw_fields)
                        if raw_val is not None:
                            r = range_of_raw(raw_val)
                            if r is not None:
                                ranges.append(r)
                    ranges.sort()
                    days_map[str(day)] = _ranges_to_list(ranges)

                if incomplete:
                    # a failed read is not an empty slot: the last good week stays (nothing is published for
                    # a program that never had one), so that a bus timeout is not published as a schedule change
                    continue
                prog_key = f"{circuit}/{prog_id}"
                payload = {
                    "circuit": circuit,
                    "program": prog_id,
                    "writable": prog_key in self.programs and shared_with is None,
                    "shared_with": shared_with,
                    "stored_only": stored_only,
                    "days": days_map,
                }
                prev = self.programs_state.setdefault(circuit, {}).get(prog_id)
                prev_cmp = {k: v for k, v in prev.items() if k != "_updated"} if prev else None
                if prev_cmp != payload:
                    payload["_updated"] = _now_iso()
                    self.programs_state[circuit][prog_id] = payload
                    changed.append((circuit, prog_id))
        return changed

    async def poll_faults(self, circuits: list[str] | None = None) -> list[str]:
        """Read the fault memory and the fault counters of the present circuits that have one (the boilers: `bc1`,
        `bc2`, `ob`), or of those of `circuits`. Returns changed circuits."""
        changed: list[str] = []
        for circuit in self._of_present(circuits):
            hist_group = next(
                (g for g in self.model.groups.values() if g.circuit == circuit and g.family == "fault_history"),
                None,
            )
            if hist_group is None:
                continue
            # The pointer that says the last slot written is a message of its own (`FaultHistoryPointer` in these
            # definitions), named by the group; its key, not its value, is what `faults.history` reads.
            pointer_name = hist_group.pointer.message if hist_group and hist_group.pointer else None
            raw_map: dict[str, tuple[str, ...]] = {}
            for msg in self.model.messages.values():
                if msg.circuit != circuit:
                    continue
                if msg.family == "fault_history":  # the slots of the memory: asked of the device only now and then
                    max_age = int(self.config.faults_cache_age)
                elif msg.family == "fault_counter" or msg.name == pointer_name:
                    # the counters and the pointer are also values of `<circuit>/state`; read them at the age the
                    # reading loop uses, so ebusd answers from the same cache and the descriptor stays truthful
                    max_age = (3600 if msg.passive else int(self.config.poll_cyclic_interval)
                               if msg.poll == "cyclic" else int(self.config.poll_program_interval))
                else:
                    continue
                try:
                    raw_map[msg.key] = await self._poll_read(circuit, msg.name, max_age)
                except EbusdConnectionError:
                    raise
                except EbusdError:
                    continue

            pointer_key = f"{circuit}/{pointer_name}" if pointer_name else None
            history_list = faults.history(self.model, raw_map.get, hist_group, pointer_key) if hist_group else []
            counters_list = faults.counters(self.model, raw_map.get, circuit)

            payload = {
                "circuit": circuit,
                "history": history_list or [],
                "counters": counters_list,
            }
            prev = self.faults_state.get(circuit)
            prev_cmp = {k: v for k, v in prev.items() if k != "_updated"} if prev else None
            if prev_cmp != payload:
                payload["_updated"] = _now_iso()
                self.faults_state[circuit] = payload
                changed.append(circuit)
        return changed

    @staticmethod
    def _choices(spec: WriteSpec) -> dict[str, Any]:
        """What a setting takes, for a result: `values`, the ebusd names of its value list in the order of their raw
        values (`ConstantFlow`, `Outside`… from the definitions 3.0.0), or `min` and `max` for a number."""
        if spec.values is not None:
            return {"values": [spec.values[raw] for raw in sorted(spec.values)]}
        return {"min": spec.minimum, "max": spec.maximum}

    def _resolve_requested_value(self, spec: WriteSpec, value: Any) -> float:
        """Normalize a JSON value (number or value-list name) into the float expected by `WriteSpec`."""
        # NaN, Infinity (which json.loads takes) and a whole number too large for a float are no value of any
        # setting: refused before anything else
        if isinstance(value, (int, float)) and not isinstance(value, bool) and not _finite(value):
            ends = self._ends(spec) if spec.values is not None else {"minimum": spec.minimum, "maximum": spec.maximum}
            raise WriteRefused("out_of_range", value=_echo(value), **ends)
        if spec.values is not None:
            if isinstance(value, bool):
                target_name = "on" if value else "off"
                for raw, name in spec.values.items():
                    if name.lower() == target_name:
                        return float(raw)
                raise WriteRefused("out_of_range", value=value, **self._ends(spec))
            if isinstance(value, str):
                for raw, name in spec.values.items():
                    if name == value or name.lower() == value.lower():
                        return float(raw)
                raise WriteRefused("invalid_payload",
                                   reason=f"unknown value {value!r} for {spec.name}, one of {self._names(spec)}")
            # the raw value of an entry is still taken (a client of the definitions 2.x wrote ControlVariation so)
            if isinstance(value, (int, float)) and value == int(value) and int(value) in spec.values:
                return float(int(value))
            raise WriteRefused("out_of_range", value=value, **self._ends(spec))

        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise WriteRefused("invalid_payload", reason=f"expected number for {spec.name}, got {value!r}")
        return float(value)

    @staticmethod
    def _names(spec: WriteSpec) -> str:
        return ", ".join(spec.values[raw] for raw in sorted(spec.values or {}))

    @staticmethod
    def _ends(spec: WriteSpec) -> dict[str, str]:
        """The first and the last entry of a value list, by name, for the text of `out_of_range`."""
        raws = sorted(spec.values or {})
        return {"minimum": spec.values[raws[0]], "maximum": spec.values[raws[-1]]} if raws and spec.values else {}

    def _telegram_for(self, spec: WriteSpec, value: float) -> str:
        if self.checksum_capability == "present":
            return spec.telegram(value)
        if self.checksum_capability == "absent":
            if not self.config.allow_stock_ebusd or spec.circuit in self.boiler_circuits:
                raise WriteRefused("stock_ebusd_not_allowed")
            placeholder = self.placeholders.get(spec.key)
            if not placeholder:
                raise WriteRefused("capability_unknown", reason="missing placeholder checksum")
            return spec.placeholder_telegram(value, placeholder)
        raise WriteRefused("capability_unknown", reason="probe did not succeed")

    def _display_value(self, spec: WriteSpec, raw: int) -> Any:
        if spec.values is not None:
            return spec.values.get(raw, raw)
        val = spec.value_of(raw)
        return int(val) if spec.decimals == 0 else round(val, spec.decimals)

    async def write_setting(
        self,
        circuit: str,
        name: str,
        requested: Any,
        *,
        topic_level: Literal["user", "installer"],
        confirm: bool = False,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a guarded setting write according to docs/mqtt-contract.md. A setting named by the name it had
        before a release renamed it (`renamed_from`) is the setting of its name now: `target` gives that name, and
        `requested_as` the name of the command."""
        asked = name
        key = self.model.current_key(f"{circuit}/{name}") or f"{circuit}/{name}"
        if key.split("/", 1)[0] == circuit:
            name = key.split("/", 1)[1]
        else:
            key = f"{circuit}/{name}"
        base: dict[str, Any] = {
            "timestamp": _now_iso(),
            "correlation_id": correlation_id,
            "kind": "setting",
            "circuit": circuit,
            "target": name,
            "requested": _echo(requested),
        }
        if asked != name:
            base["requested_as"] = asked

        msg = self.model.messages.get(key)
        if msg is None:
            return {**base, "status": "refused", "reason": "read_only", "detail": f"unknown message {key}"}
        if msg.shared_with:
            return {
                **base,
                "status": "refused",
                "reason": "shared_with",
                "detail": f"stored on {msg.shared_with}",
            }
        spec = self.specs.get(key)
        if spec is None or circuit in self.boiler_circuits:
            return {**base, "status": "refused", "reason": "read_only"}

        is_installer = spec.installer
        try:
            # 1. Level-topic separation (Option B)
            if is_installer and topic_level != "installer":
                raise WriteRefused("installer_topic_required", setting=key)
            if not is_installer and topic_level != "user":
                raise WriteRefused("wrong_level_topic", setting=key)

            # 2. Switch check
            self.guard.check_level(is_installer=is_installer)

            # 3. Value parsing & static range/step
            num_val = self._resolve_requested_value(spec, requested)
            if not spec.on_step(num_val):
                raise WriteRefused("invalid_step", value=requested, step=spec.step, minimum=spec.minimum)
            if not (spec.minimum <= num_val <= spec.maximum):
                raise WriteRefused("out_of_range", value=requested, minimum=spec.minimum, maximum=spec.maximum)

            # 4. Installer confirmation flag
            if is_installer and not confirm:
                current_cached = self.states.get(circuit, {}).get(name)
                return {
                    **base,
                    "status": "confirmation_required",
                    "reason": "regulation_setting_requires_confirm",
                    "current": current_cached,
                    **self._choices(spec),
                    "unit": spec.unit,
                }

            # 5. Source address & checksum capability
            if spec.ebusd_source is None and self.own_address and self.own_address != "31":
                raise WriteRefused("source_not_own", setting=key, own=self.own_address)
            telegram = self._telegram_for(spec, num_val)

            # 6. Pre-read target & linked bounds
            try:
                before_vals = await self.client.read_from_bus(circuit, name)
            except EbusdError as err:
                raise WriteRefused("read_failed", setting=key, reason=str(err)) from err
            before_raw = spec.raw_of_values(before_vals)
            if before_raw is None:
                raise WriteRefused("read_failed", setting=key, reason=f"unparseable {before_vals!r}")
            before_display = self._display_value(spec, before_raw)

            low_bound, high_bound = spec.minimum, spec.maximum
            linked_used = False
            # linked() returns (must_stay_above, must_stay_below)
            must_stay_above, must_stay_below = linked(spec, self.specs)
            if must_stay_above is not None:
                try:
                    other_vals = await self.client.read_from_bus(must_stay_above.circuit, must_stay_above.name)
                    other_raw = must_stay_above.raw_of_values(other_vals)
                except EbusdError:
                    other_raw = None
                if other_raw is None:
                    raise WriteRefused("linked_unknown", other=must_stay_above.key)
                low_bound = max(low_bound, must_stay_above.value_of(other_raw))
                linked_used = True
            if must_stay_below is not None:
                try:
                    other_vals = await self.client.read_from_bus(must_stay_below.circuit, must_stay_below.name)
                    other_raw = must_stay_below.raw_of_values(other_vals)
                except EbusdError:
                    other_raw = None
                if other_raw is None:
                    raise WriteRefused("linked_unknown", other=must_stay_below.key)
                high_bound = min(high_bound, must_stay_below.value_of(other_raw))
                linked_used = True

            requested_raw = spec.raw(num_val)
            if before_raw == requested_raw:
                return {**base, "status": "unchanged", "before": before_display, "after": before_display}

            # 7. Guard check (bounds + rate limit)
            self.guard.check_register(
                spec.register_id,
                num_val,
                low_bound,
                high_bound,
                is_installer=is_installer,
                linked=linked_used,
            )

            # 8. Send write
            await self.client.write_register(circuit, telegram, spec.ebusd_source)
            self.guard.record(spec.register_id)

            # 9. Read-back verification
            try:
                after_vals = await self.client.read_from_bus(circuit, name)
                after_raw = spec.raw_of_values(after_vals)
            except EbusdError as err:
                return {
                    **base,
                    "source": spec.source,
                    "status": "error",
                    "reason": f"read_back_failed: {err}",
                    "before": before_display,
                }

            after_display = self._display_value(spec, after_raw) if after_raw is not None else None
            if after_raw == requested_raw:
                self.states.setdefault(circuit, {})[name] = after_display
                self.states[circuit]["_updated"] = _now_iso()
                return {
                    **base,
                    "source": spec.source,
                    "status": "ok",
                    "before": before_display,
                    "after": after_display,
                }
            return {
                **base,
                "source": spec.source,
                "status": "not_taken",
                "before": before_display,
                "after": after_display,
            }

        except WriteRefused as err:
            return {**base, "status": "refused", "reason": err.code, "detail": str(err)}
        except EbusdConnectionError as err:
            return {**base, "status": "error", "reason": "unavailable", "detail": str(err)}
        except EbusdError as err:
            return {**base, "status": "error", "reason": "ebusd_error", "detail": str(err)}

    async def write_program(
        self,
        circuit: str,
        program_id: str,
        days_payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Write one or more days of a weekly program with upfront budget check and minimal diff."""
        prog_key = f"{circuit}/{program_id}"
        base: dict[str, Any] = {
            "timestamp": _now_iso(),
            "correlation_id": correlation_id,
            "kind": "program",
            "circuit": circuit,
            "target": program_id,
        }

        prog = self.programs.get(prog_key)
        if prog is None:
            # Check if it's a shared store
            existing = self.programs_state.get(circuit, {}).get(program_id)
            if existing and existing.get("shared_with"):
                return {**base, "status": "refused", "reason": "shared_with", "detail": f"stored on {existing['shared_with']}"}
            return {**base, "status": "refused", "reason": "read_only"}

        try:
            self.guard.check_level(is_installer=False)
            if not isinstance(days_payload, dict) or not days_payload:
                raise WriteRefused("invalid_payload", reason="'days' must be a non-empty object")

            # 1. Validate all days upfront
            parsed_days: dict[int, list[int]] = {}
            for day_key, spec_val in days_payload.items():
                try:
                    day_num = int(day_key)
                except ValueError as err:
                    raise WriteRefused("invalid_payload", reason=f"invalid day {day_key!r}") from err
                if not 1 <= day_num <= 7:
                    raise WriteRefused("invalid_payload", reason=f"day must be 1..7, got {day_num}")
                if isinstance(spec_val, list):
                    text = ", ".join(str(item) for item in spec_val) if spec_val else "-"
                elif isinstance(spec_val, str):
                    text = spec_val
                else:
                    raise WriteRefused("invalid_payload", reason=f"day {day_num} must be list of ranges or string")
                try:
                    ranges = parse_day(text)
                except DayError as err:
                    raise WriteRefused(f"bad_day_{err.code}", day=day_num, part=err.part) from err
                parsed_days[day_num] = raws_of_day(ranges)

            # 2. Read current slots and build minimal diff
            to_write: list[tuple[SlotSpec, int]] = []
            unchanged_count = 0
            for day_num, target_raws in sorted(parsed_days.items()):
                day_slot_keys = prog.slots[day_num]
                for slot_key, target_raw in zip(day_slot_keys, target_raws):
                    slot_spec = self.slot_specs[slot_key]
                    try:
                        cur_vals = await self.client.read_from_bus(circuit, slot_spec.name)
                    except EbusdError as err:
                        raise WriteRefused("read_failed", setting=slot_spec.key, reason=str(err)) from err
                    cur_raw = slot_spec.raw_of_values(cur_vals)
                    if cur_raw == target_raw:
                        unchanged_count += 1
                    else:
                        to_write.append((slot_spec, target_raw))

            if not to_write:
                return {**base, "status": "unchanged", "slots_written": 0, "slots_unchanged": unchanged_count}

            # 3. All-or-nothing budget and per-register cooldown check
            self.guard.check_budget(len(to_write))
            for slot_spec, target_raw in to_write:
                self.guard.check_register(slot_spec.register_id, float(target_raw), 0.0, 65535.0, is_installer=False)

            # 4. Write each changed slot and read back
            written = 0
            for slot_spec, target_raw in to_write:
                telegram = self._telegram_for(slot_spec, float(target_raw))
                await self.client.write_register(circuit, telegram, slot_spec.ebusd_source)
                self.guard.record(slot_spec.register_id)
                after_vals = await self.client.read_from_bus(circuit, slot_spec.name)
                if slot_spec.raw_of_values(after_vals) != target_raw:
                    return {
                        **base,
                        "status": "not_taken",
                        "slots_written": written,
                        "slots_unchanged": unchanged_count,
                        "failed_slot": slot_spec.name,
                    }
                written += 1

            return {
                **base,
                "status": "ok",
                "slots_written": written,
                "slots_unchanged": unchanged_count,
            }

        except WriteRefused as err:
            return {**base, "status": "refused", "reason": err.code, "detail": str(err)}
        except EbusdError as err:
            return {**base, "status": "error", "reason": "ebusd_error", "detail": str(err)}

    async def installation_report(self) -> dict[str, Any]:
        """The installation report's fixed list (report_core.py), read once: through a loaded definition where ebusd
        has one, as `hex` otherwise (only an internal ebusd started with --enablehex, the option `report_raw_reads`,
        takes it). One request every REPORT_GAP seconds, the reading loop waiting meanwhile; nothing but reads.
        The raw part of the report the companion builds (`report` of `bridge/config/set`)."""
        async with self._report_lock:
            return await self._installation_report()

    async def _installation_report(self) -> dict[str, Any]:
        self.info = await self.client.info()
        slaves = [report_core.Slave(a.address, a.manufacturer, a.ident, a.software, a.hardware,
                                    tuple(report_core.circuit_of(f) for f in a.files))
                  for a in self.info.addresses.values() if a.role == "slave" and not a.own]
        ebusd = _ReportEbusd(self.client)
        definitions = report_core.parse_read_definitions(await ebusd.command("find -f"))
        last = [0.0]

        async def slot() -> None:
            wait = last[0] + REPORT_GAP - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            last[0] = time.monotonic()

        report = await report_core.collect(ebusd, slaves, definitions, slot)
        # the hypotheses of the definitions (4.0.0 and later): with the experimental reads, each of a device on this
        # bus read once after the list, for the owner to compare with the panel and send back; off, only how many
        if self.model.hypotheses:
            if self.model.experimental:
                versions = {"bridge": __version__, "addon": self.config.addon_version,
                            "definitions": self.model.version, "definitions_set": self.config.definitions_set,
                            "ebusd": self.info.version if self.info else None}
                report["hypotheses"] = await hypotheses.collect(
                    ebusd, self.model.hypotheses.values(), slaves, definitions, slot, versions)
            else:
                report["hypotheses"] = hypotheses.off(self.model.hypotheses.values(),
                                                      {c for s in slaves for c in s.circuits})
        return report

    async def handle_bridge_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle `weishaupt/bridge/config/set` commands."""
        corr = payload.get("correlation_id")
        base: dict[str, Any] = {
            "timestamp": _now_iso(),
            "correlation_id": corr,
            "kind": "bridge_config",
        }
        changed: dict[str, Any] = {}

        if "writes_enabled" in payload:
            if not isinstance(payload["writes_enabled"], bool):
                return {**base, "status": "refused", "reason": "invalid_payload", "detail": "writes_enabled must be bool"}
            self.guard.writes_enabled = payload["writes_enabled"]
            changed["writes_enabled"] = self.guard.writes_enabled

        if "installer_writes_enabled" in payload:
            if not isinstance(payload["installer_writes_enabled"], bool):
                return {**base, "status": "refused", "reason": "invalid_payload", "detail": "installer_writes_enabled must be bool"}
            self.guard.installer_writes_enabled = payload["installer_writes_enabled"]
            changed["installer_writes_enabled"] = self.guard.installer_writes_enabled

        if "refresh" in payload:
            targets = payload["refresh"]
            if isinstance(targets, str):
                targets = [targets]
            if not isinstance(targets, list):
                return {**base, "status": "refused", "reason": "invalid_payload", "detail": "refresh must be string or list"}
            refreshed: list[str] = []
            # each item that could not be read, with why: none is left out without a word
            not_refreshed: list[dict[str, Any]] = []
            for item in targets:
                if not isinstance(item, str) or "/" not in item:
                    not_refreshed.append({"item": _echo(item), "reason": "invalid_payload",
                                          "detail": "expected \"<circuit>/<message>\""})
                    continue
                key = self.model.current_key(item)  # a former name (`renamed_from`) is the message of now
                msg = self.model.messages.get(key) if key else None
                if msg is None:
                    not_refreshed.append({"item": item, "reason": "unknown_message",
                                          "detail": "not a message of the metadata"})
                    continue
                circuit, msg_name = msg.circuit, msg.name
                try:
                    raw = await self._with_fallbacks(msg, self.client.read_from_bus)
                except EbusdError as err:
                    not_refreshed.append({"item": item, "reason": "read_failed", "detail": str(err)})
                    continue
                valid, decoded = decode_message(msg, raw)
                if valid:
                    self.states.setdefault(circuit, {})[msg_name] = decoded
                    self.states[circuit]["_updated"] = _now_iso()
                    refreshed.append(f"{circuit}/{msg_name}")
                else:
                    not_refreshed.append({"item": item, "reason": "read_failed",
                                          "detail": "the device answered no valid value"})
            changed["refreshed"] = refreshed

        result: dict[str, Any] = {**base, "status": "ok", "changed": changed}
        if "refresh" in payload and not_refreshed:
            result["not_refreshed"] = not_refreshed
        if "sync_clock" in payload:
            if payload["sync_clock"] is not True:
                return {**base, "status": "refused", "reason": "invalid_payload", "detail": "sync_clock must be true",
                        "changed": changed}
            entry = await self.sync_clock(corr)
            result["clock"] = entry
            if entry["status"] == "ok":
                changed["sync_clock"] = self.last_clock_sync
            else:
                result.update(status=entry["status"], reason=entry["reason"], detail=entry.get("detail"))
        return result

    def clock_due(self) -> bool:
        """Whether the periodic clock broadcast (`clock_sync_enabled`) is due: one interval after the start, and
        one interval after each attempt, whatever its outcome."""
        return (self.config.clock_sync_enabled
                and self._monotonic() - self._clock_attempt >= self.config.clock_sync_interval)

    async def sync_clock(self, correlation_id: str | None = None, *, periodic: bool = False) -> dict[str, Any]:
        """Broadcast the date and time of this host at second 00 of the next minute, or nothing.

        Waits for that second (up to a minute), keeps the reading loop off ebusd for the last `CLOCK_QUIET`
        seconds, and gives the broadcast up if the connection to ebusd is not free within `clock.LATE` seconds of
        second 00: a late broadcast would set the whole installation behind. The outside temperature sent is the
        one the clock master last broadcast; with no broadcast held by ebusd yet, nothing is sent. Returns the
        journal entry (`kind: "clock"`); never raises for an ebusd or guard reason."""
        self._clock_attempt = self._monotonic()
        entry: dict[str, Any] = {
            "timestamp": _now_iso(),
            "correlation_id": correlation_id,
            "kind": "clock",
            "circuit": "broadcast",
            "target": "Datetime",
            "source": "31",
            "periodic": periodic,
        }
        try:
            self.guard.check_level(is_installer=False)
            if not self.clock_writable:
                raise WriteRefused("not_writable", setting=CLOCK_KEY,
                                   reason="ebusd loaded no write definition of the date and time broadcast")
            if self.own_address != "31":
                raise WriteRefused("source_not_own", setting=CLOCK_KEY, own=self.own_address or "-")
            try:
                held = clock.parse_find(await self.client.last_broadcast_of_clock())
            except (EbusdNoData, EbusdNotFound):
                held = None
            if held is None:
                raise WriteRefused("clock_unknown")
            self.last_clock = held
            offset = clock.offset(held, self.own_address, self._now())
            if offset is not None:
                entry["offset_before"] = offset
            self.guard.check_register(CLOCK_REGISTER, 0, 0, 0)

            target = clock.next_minute(self._now())
            telegram = clock.telegram(target, held.outside)
            entry["requested"] = target.isoformat(sep=" ")
            deadline = target + timedelta(seconds=clock.LATE)
            try:
                lead = (target - self._now()).total_seconds() - CLOCK_QUIET
                if lead > 0:
                    await self._sleep(lead)
                self._bus_free.clear()
                wait = (target - self._now()).total_seconds()
                if wait > 0:
                    await self._sleep(wait)
                await self.client.write_broadcast(telegram, lambda: self._now() <= deadline)
                self.guard.record(CLOCK_REGISTER)
                entry["late"] = round((self._now() - target).total_seconds(), 3)
            finally:
                self._bus_free.set()
                self.last_activity = self._monotonic()  # the wait is not a stall of the reading loop
        except WriteRefused as err:
            entry.update(status="refused", reason=err.code, detail=str(err))
        except EbusdLate as err:
            entry.update(status="refused", reason="clock_late",
                         detail=str(WriteRefused("clock_late", late=f"{clock.LATE:g}")))
            _LOGGER.warning("CLOCK %s given up: %s", entry.get("requested"), err)
        except EbusdConnectionError as err:
            entry.update(status="error", reason="unavailable", detail=str(err))
        except EbusdError as err:
            entry.update(status="error", reason="ebusd_error", detail=str(err))
        else:
            self.last_clock_sync = _now_iso()
            entry["status"] = "ok"
            _LOGGER.info("CLOCK %s sent (telegram %s from 31)", entry["requested"], telegram)
        if entry["status"] != "ok" and entry.get("reason") != "clock_late":
            _LOGGER.log(logging.WARNING if periodic else logging.INFO, "CLOCK not sent: %s (%s)",
                        entry["reason"], entry.get("detail"))
        return entry
