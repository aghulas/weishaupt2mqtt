"""Core Weishaupt engine: ebusd polling, decoding, and guarded level-1/level-2 writes."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from . import __version__, check_core, clock, comparison, descriptor, discovery, faults, hypotheses, report_core
from .config import Config
from .decoding import (
    decode_message,
    echo_json as _echo,
    finite_number as _finite,
    now_iso as _now_iso,
    parse_scalar as _parse_scalar,  # noqa: F401
    ranges_to_list as _ranges_to_list,
)
from .ebusd import (
    CommandRefused,
    EbusdClient,
    EbusdConnectionError,
    EbusdError,
    EbusdInfo,
    EbusdInvalidArgument,
    EbusdInvalidValue,
    EbusdLate,
    EbusdNoData,
    EbusdNoSignal,
    EbusdNotFound,
    EbusdNotLoaded,
    EbusdOtherFields,
)
from .boiler_writes import BoilerWrites, boiler_specs
from .guard import WriteGuard, WriteRefused
from .model import (
    ACCEPTED_DEFINITIONS,
    MODULE_ANSWERS,
    NEEDS_DEVICE_AT,
    NO_OUTSIDE,
    Group,
    Hypothesis,
    Message,
    Model,
    accepts,
    is_module,
    without_module_messages,
)
from .programs import (
    DayError,
    Program,
    SlotSpec,
    parse_day,
    range_of_raw,
    raw_of_fields,
    raws_of_day,
)
from .writes import LinkedSetting, WriteSpec, hours_minutes, linked, quarters, time_text

_LOGGER = logging.getLogger(__name__)
# Device types of the boiler automats (`devices[].type` of the metadata): nothing is ever written to them, whatever
# the definitions or ebusd allow. `boiler_circuits` of the engine are their circuits, and always these five: the gas
# boilers WTC-GB, the oil boiler WTC-OB, the gas automats of the WTC-A series (`gas_boiler_a`, definitions 3.1; the
# software 02.16 is a type of its own from 4.8.0, `gas_boiler_a_early`, circuit `ga216`).
BOILER_TYPES = frozenset({"boiler", "oil_boiler", "gas_boiler_a", "gas_boiler_a_early"})
BOILER_CIRCUITS = frozenset({"bc1", "bc2", "ob", "ga12", "ga315"})
PROGRAM_FAMILIES = ("program", "dhw_program", "circ_program")  # of the groups that are weekly programs
MANAGER_CIRCUIT = "ka"  # the system manager
# `VersionMajor` of the heating modules 23.05 and 72.03: one that answers it at the address of a room unit is no room unit,
# and is not written there (contract of the definitions, "A client offers no write"; the metadata does not carry it). The
# scan is no proof: ebusd may file that of the module under the address of a real room unit.
MODULE_VERSIONS = frozenset({323, 372})
VERSION = "VersionMajor"
MANAGER_MAKER = "Kromschroeder"  # as ebusd names it in the scan of the device
CLOCK_KEY = "broadcast/Datetime"
CLOCK_REGISTER = "fe:0700"  # key of the clock broadcast in the write guard
CLOCK_QUIET = 1.0  # seconds before second 00 during which the reading loop sends nothing to ebusd
REPORT_GAP = report_core.DEFAULT_GAP  # seconds between two requests of the installation report
CHECK_PAUSE = check_core.PAUSE  # seconds between the two reads of a field check
# Seconds for which the values of a device that is starting are held back (`WeishauptEngine._starting`)
SETTLE = 180.0
# Seconds without a passive message after which it is named silent (`_silent`). The devices send them every 10 to 30 s
# (measured 2026-12-26), the longest gap on record between two statuses of a boiler being 6 minutes.
SILENT_AFTER = 900.0
_LOAD = re.compile(r"(/Boiler\d+)Power$")
# Seconds after which a boiler identified without a file is named, when ebusd still has none for it: it identifies a
# device before it loads its file. While ebusd says its scan is running, up to `NO_FILE_AT_MOST`.
NO_FILE_AFTER = 10.0
NO_FILE_AT_MOST = 60.0
LOSSES_AT_MOST = 3  # times ebusd may stop answering at the same setting, program or fault memory of a full read
# times in a row a setting or weekly program the bus fails to read is asked for before the next hourly pass, and a fault
# memory with an entry not answered before it is taken without it
REFUSALS_AT_MOST = 3
# seconds after a write before what it may have changed besides its setting is read: the write tests of 2026-12-27 read it
# 10 s after the write; how much sooner a device has moved it is not on record
FOLLOW_AFTER = 10.0
# errors of a write that say for sure that nothing went out. `no signal` does not: ebusd tries again by itself, and may
# have sent the first time
_NOT_SENT = (EbusdNotFound, EbusdInvalidArgument, CommandRefused, EbusdLate)
# errors that are an answer, not a failure of the bus: asking again at once changes nothing
_ANSWERS = (EbusdNoData, EbusdNotFound, EbusdOtherFields, EbusdInvalidArgument, EbusdInvalidValue, CommandRefused)
# requests in a row of the installation report without an answer of ebusd, or without a signal, after which it is given up
REPORT_LOSSES_AT_MOST = 5
STALL_AFTER = 300.0  # seconds without any reading activity after which the reading loop counts as stalled


def _paced() -> Callable[[], Awaitable[None]]:
    """Waits, before each request, until REPORT_GAP seconds after the one before."""
    last = [0.0]

    async def slot() -> None:
        wait = last[0] + REPORT_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        last[0] = time.monotonic()

    return slot


class _ReportEbusd:
    """What report_core may ask of ebusd: reading commands, and `hex` for a read of its list only (the client
    refuses anything else before sending). An error comes back as ebusd's text. When ebusd, or the signal on the bus, is
    gone for `REPORT_LOSSES_AT_MOST` requests in a row, the report ends with that error and the engine knows of it:
    the reading loop, which waits for the report, does not see it."""

    def __init__(self, engine: WeishauptEngine) -> None:
        self.engine, self.client = engine, engine.client
        self.lost = 0

    async def command(self, text: str) -> str:
        try:
            if text.startswith("hex "):
                answer = await self.client.report_hex(text.removeprefix("hex "))
            else:
                answer = await self.client.command(text)
        except (EbusdConnectionError, EbusdNoSignal) as err:
            self.lost += 1
            if self.lost >= REPORT_LOSSES_AT_MOST:
                if isinstance(err, EbusdNoSignal):
                    self.engine.signal_lost = True
                else:
                    self.engine.ebusd_reachable = False
                raise
            return f"ERR: {err}"
        except EbusdError as err:
            answer = f"ERR: {err}"
        self.engine.touch()  # the reading loop waits for the report, up to eight minutes and more: that is no stall
        if not text.startswith("find "):  # answered from ebusd's memory, also without a signal
            self.lost = 0
        return answer


@dataclass
class _Heard:
    """What is known of the receipt of a passive message."""

    when: str  # the time ebusd gives, as it writes it
    since: str  # when it was, by the bridge's clock (ISO), `_received_at`
    at: float  # the same, monotonic


def _received_at(known: _Heard | None, when: str, before: float, now: float) -> float:
    """The monotonic time of a receipt ebusd gives as `when`, first seen `now` and not yet `before`: as long after the
    one before as ebusd says. After a time without ebusd or without MQTT it may be long past. Never earlier than it was:
    a clock of ebusd set meanwhile, or no receipt known before, gives `now`."""
    if known is None:
        return now
    try:
        later = (datetime.fromisoformat(when) - datetime.fromisoformat(known.when)).total_seconds()
    except ValueError:
        return now
    return now if later < 0 else min(now, max(before, known.at + later))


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
        self.boiler_writes = BoilerWrites(self, config.boiler_writes_enabled, config.boiler_state_file)

        self.info: EbusdInfo | None = None
        self.present_circuits: list[str] = []  # circuits ebusd can read (it holds their definitions)
        self.waiting_circuits: list[str] = []  # circuits ebusd lists but cannot read yet
        # circuits taken whose definitions are not loaded yet: ebusd may be lost in between (`refresh_devices`)
        self._new_circuits: list[str] = []
        # boiler addresses ebusd lists and holds no circuit of the definitions for
        self.boilers_without_definitions: list[str] = []
        # those not named yet, their file may be about to load: address -> when first seen so (`_confirmed`)
        self._no_file_since: dict[str, float] = {}
        self._status_unread: list[str] = []  # status messages not read: a manager with an automat of its own status
        # ebusd lists `ka/Status` next to an automat with a status of its own (definitions 3.2.0 and later): the
        # manager's broadcast is decoded as the manager's status, the automat's stays empty (`Model.superseded`)
        self.manager_status = False
        # maker of the device at the manager's address in the last scan of it, None before the first (`system_manager`)
        self._maker_at_15: str | None = None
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

        # messages ebusd has with other fields than the metadata -> the difference (`comparison`): not read, not described
        self.mismatched: dict[str, str] = {}
        self._to_compare: set[str] = set()  # circuits to compare at the next look at the devices
        self._compared_at = 0.0  # when all of them were last to be compared (monotonic)
        # message -> number of values of an answer, not that of its fields, found to be in order all the same (`_in_order`)
        self._sizes: dict[str, int] = {}

        self._heard: dict[str, _Heard] = {}  # passive message -> when ebusd last received it
        self._heard_taken = 0.0  # when ebusd was last asked for that (monotonic)
        self._starting_since: dict[str, float] = {}  # what `_starting` holds back, and since when
        # the room units that have answered an outside temperature, in this run or in an earlier one (`take_retained_state`)
        self._outside_seen: set[str] = set()
        self._outside_back: set[str] = set()  # of those held back, the ones that answered one again in the last pass
        # what changed in a pass ebusd's loss cut short, named by the next pass that reads it: circuits,
        # `<circuit>/<program>`, `<circuit>/faults`
        self._unreported: set[str] = set()
        # what the full read at work has not read yet, left there when ebusd stops answering (`begin_full_read`):
        # settings by message key, `<circuit>/<program>`, `<circuit>/faults`
        self.unread: set[str] = set()
        self._losses: dict[str, int] = {}  # of `unread`: how often ebusd stopped answering at it (`_lost_at`)
        # one of `unread` -> how often the bus failed to read it (`_failed_at`); circuit -> how often its fault memory was
        # read with an entry missing
        self._refusals: dict[str, int] = {}
        # messages of which the device may hold another value than ebusd's memory: read from the device, whatever ebusd
        # holds, until it has answered (`_read_guarded`)
        self._stale: set[str] = set()
        # settings a write may have changed besides its own -> when they are due to be read (monotonic, `take_followers`)
        self._followers: dict[str, float] = {}
        # setting, weekly program or `<circuit>/faults` -> how often `_read_again` was asked for it, or `refresh` read a
        # part of it: another number after a read than before says that a write or a refresh came during the read
        self._written: Counter[str] = Counter()
        self._fault_reads: dict[str, tuple[str, ...]] = {}  # last answer of each message of the fault memories
        # last value of the pointer and of the counters of the fault memories: another one says that there is a new fault
        self._fault_marks: dict[str, Any] = {}
        self.signal_lost = False  # a read found no signal on the bus since ebusd was last asked for its state

        # Of this run: in `bridge/info` and in each `<circuit>/state`. A client tells by it a state the bridge still holds from
        # one the broker kept of an earlier run. No time: a host without a clock may start twice at the same one.
        self.run = uuid.uuid4().hex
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

        # circuits whose room-unit address a heating module answers at (`model.MODULE_ANSWERS`): their other messages
        # leave the metadata the engine works from
        self.module_circuits: list[str] = []
        self._full_metadata = self.raw_metadata
        self._index()

    def _index(self) -> None:
        """Pre-index messages and program groups by circuit."""
        self._messages_by_circuit: dict[str, list[Message]] = {}
        for msg in self.model.messages.values():
            self._messages_by_circuit.setdefault(msg.circuit, []).append(msg)
        self._room_units = {c.circuit for d in self.model.devices.values() if d.type == "room" for c in d.circuits}
        self._groups_by_circuit: dict[str, dict[str, Any]] = {}
        for group in self.model.groups.values():
            if group.family in PROGRAM_FAMILIES:
                self._groups_by_circuit.setdefault(group.circuit, {})[group.id] = group

    async def _take_modules(self) -> None:
        """Find the present circuits a module answers at, by what ebusd lists of them, and work from the metadata
        without the messages such a module does not have."""
        modules = []
        for circuit in self.present_circuits:
            if circuit not in MODULE_ANSWERS:
                continue
            try:
                listed = [d.name for d in await self.client.definitions(circuit)]
            except EbusdConnectionError:
                raise
            except EbusdError as err:
                _LOGGER.debug("Could not load definitions for %s: %s", circuit, err)
                listed = []
            if is_module(circuit, listed) or (not listed and circuit in self.module_circuits):
                modules.append(circuit)
        if modules == self.module_circuits:
            return
        self.module_circuits = modules
        self.raw_metadata = without_module_messages(self._full_metadata, modules)
        self.model = Model.from_dict(self.raw_metadata, experimental=self.config.experimental_reads)
        self._index()
        self.unread = {key for key in self.unread
                       if key in self.model.messages or key in self.model.groups or key.endswith("/faults")}
        for circuit in modules:  # what the room unit that was there had, and the module has not
            for prog_id in self.programs_state.pop(circuit, {}):
                self._unreported.discard(f"{circuit}/{prog_id}")
            state = self.states.get(circuit, {})
            gone = [name for name in state if not name.startswith("_") and f"{circuit}/{name}" not in self.model.messages]
            for name in gone:
                del state[name]
            if gone:
                self._unreported.add(circuit)
        _LOGGER.info("A heating module answers at the room unit address of %s: only what it has is read", modules)

    def programs_of_modules(self) -> list[tuple[str, str]]:
        """`(circuit, program)` of the weekly programs a room unit has where a heating module answers now: their topics may
        still be retained."""
        return [(group["circuit"], group["id"]) for group in self._full_metadata.get("groups") or ()
                if group["circuit"] in self.module_circuits and group["family"] in PROGRAM_FAMILIES]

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
        self._new_circuits = []
        self._no_file_since = {}
        self._devices_asked = self._monotonic()
        await self._take_circuits()
        await self._load_definitions()
        self._new_circuits = []

    async def _take_circuits(self) -> None:
        """Add to `present_circuits` and `_new_circuits` the listed circuits ebusd can now read; update
        `waiting_circuits` and `boilers_without_definitions`."""
        assert self.info is not None
        at_15 = self.info.slave(self.model.address_of(MANAGER_CIRCUIT) or "")
        if at_15 is not None and at_15.scanned:
            self._maker_at_15 = at_15.manufacturer or ""
        listed = discovery.listed_circuits(self.model, self.info)
        for circuit in listed:
            if circuit not in self.present_circuits and (
                circuit == "broadcast" or await discovery.circuit_readable(self.client, circuit, self.model)
            ):
                self.present_circuits.append(circuit)
                self._new_circuits.append(circuit)
        taken = {self.model.address_of(circuit) for circuit in self.present_circuits}
        waiting = [
            circuit
            for circuit in listed
            if circuit not in self.present_circuits and self.model.address_of(circuit) not in taken
        ]
        self.manager_status = await discovery.manager_status_listed(
            self.client, self.model, self.present_circuits, self.manager_status
        )
        unread = sorted(self.model.status_not_established(self.present_circuits, self.manager_status))
        if unread and unread != self._status_unread:
            _LOGGER.warning(
                "A system manager and a boiler automat with a status of its own are on the bus: ebusd "
                "decodes the manager's status broadcast with the boiler's meaning. This combination is not "
                "established; %s not read",
                ", ".join(unread),
            )
        self._status_unread = unread
        if waiting != self.waiting_circuits:
            if waiting:
                _LOGGER.info(
                    "ebusd lists %s but holds no definitions of them yet (its scan of the device has not "
                    "succeeded): not read until it does",
                    waiting,
                )
            self.waiting_circuits = waiting
        standing, no_file = await discovery.boilers_without_definitions(self.client, self.model, self.info)
        unknown = sorted(standing + self._confirmed(no_file))
        if unknown != self.boilers_without_definitions:
            _LOGGER.info("Boiler addresses ebusd has no definitions of this release for: %s", unknown or "none any more")
            self.boilers_without_definitions = unknown

    def _confirmed(self, no_file: list[str]) -> list[str]:
        """Of the boilers identified without a file, those named already or seen so for long enough. The others wait
        in `_no_file_since` for the next look (`boilers_due`)."""
        assert self.info is not None
        now = self._monotonic()
        named = self.boilers_without_definitions
        since = {a: self._no_file_since.get(a, now) for a in no_file if a not in named}
        scanning = self.info.values.get("scan", "finished") != "finished"
        wait = NO_FILE_AT_MOST if scanning else NO_FILE_AFTER
        self._no_file_since = {a: first for a, first in since.items() if now - first < wait}
        return [a for a in no_file if a not in self._no_file_since]

    async def _load_definitions(self) -> None:
        """Take the write definitions ebusd loaded for the present circuits, then probe the checksum if unknown."""
        await self._take_modules()
        self._to_compare, self._compared_at = set(self.present_circuits), self._monotonic()
        await self._compare(self.present_circuits)
        loaded: dict[str, list[Any]] = {}
        for circuit in self.present_circuits:
            try:
                loaded[circuit] = await self.client.definitions(circuit, write=True)
            except EbusdConnectionError:
                raise
            except EbusdError as err:
                _LOGGER.debug("Could not load write definitions for %s: %s", circuit, err)
                loaded[circuit] = []
        (
            self.specs,
            self.placeholders,
            self.programs,
            self.slot_specs,
            self.clock_writable,
        ) = discovery.take_definitions(self.model, loaded)
        self.boiler_writes.take_specs(boiler_specs(self.model, loaded) if self.config.boiler_writes_enabled else {})
        self.install_hidden, self.hypotheses_listed = await discovery.check_access_levels(
            self.client,
            self.model,
            self.present_circuits,
            loaded,
            self.install_hidden,
            self._hypotheses_here(),
            logger=_LOGGER,
        )
        if self.checksum_capability == "unknown":
            self.checksum_capability = await discovery.probe_checksum(self.client, self.specs, self.placeholders)

    async def _compare(self, circuits: Iterable[str]) -> None:
        """Compare what ebusd reads of these circuits with the metadata, and take out the values of the messages that
        differ (`mismatched`). A circuit ebusd lists nothing of keeps what was found before, and is looked at again."""
        found, compared = await comparison.compare(self.client, self.model, list(circuits))
        self._to_compare -= compared
        self._sizes = {key: n for key, n in self._sizes.items() if key.split("/", 1)[0] not in compared}
        before, self.mismatched = self.mismatched, found | {
            key: why for key, why in self.mismatched.items()
            if key.split("/", 1)[0] not in compared and key in self.model.messages}
        new, over = self.mismatched.keys() - before.keys(), before.keys() - self.mismatched.keys()
        if new:
            _LOGGER.warning(
                "ebusd has other fields than the metadata of the definitions %s for %d messages: not read, their values "
                "would be taken for others. Give ebusd and the bridge the same release of the definitions. %s",
                self.model.version, len(new), "; ".join(f"{key}: {self.mismatched[key]}" for key in sorted(new)))
        if over:
            _LOGGER.info("ebusd has the fields of the metadata again, read again: %s", ", ".join(sorted(over)))
        for key in new:
            circuit, name = key.split("/", 1)
            state = self.states.get(circuit, {})
            if name in state:
                del state[name]
                for about in ("_phase_fault", "_silent"):
                    if name in state.get(about, {}):
                        state[about] = {k: v for k, v in state[about].items() if k != name}
                self._unreported.add(circuit)
        for circuit, prog_id in self.programs_left_out():
            self.programs_state.get(circuit, {}).pop(prog_id, None)
            self._unreported.discard(f"{circuit}/{prog_id}")
        for message in [self.model.messages[key] for key in over if key in self.model.messages]:
            if message.kind == "program_slot":
                self.unread.add(f"{message.circuit}/{message.group}")
            elif message.family in ("fault_history", "fault_counter"):
                self.unread.add(f"{message.circuit}/faults")
            elif self._is_setting(message):
                self.unread.add(message.key)

    def programs_left_out(self) -> list[tuple[str, str]]:
        """`(circuit, program)` of the weekly programs with a slot of `mismatched`: not read, not described."""
        return [(circuit, prog_id) for circuit, groups in self._groups_by_circuit.items()
                for prog_id, group in groups.items() if not self.mismatched.keys().isdisjoint(group.members)]

    async def _in_order(self, msg: Message, raw: tuple[str, ...]) -> tuple[str, ...]:
        """`raw`, the values ebusd gave for `msg`, once sure that they are in the order of its fields. Another number of
        values than fields may be an ebusd that restarted unnoticed with other definitions: they are compared at once."""
        if len(raw) == len(msg.fields) or self._sizes.get(msg.key) == len(raw):
            return raw
        self._to_compare.add(msg.circuit)
        try:
            await self._compare([msg.circuit])
        except EbusdConnectionError:
            self.ebusd_reachable = False
            raise
        self._refuse_mismatched(msg.key)
        if msg.circuit not in self._to_compare:  # it was compared: not asked for again while the number stays
            self._sizes[msg.key] = len(raw)
        return raw

    async def _read_for_write(self, circuit: str, name: str) -> tuple[str, ...]:
        """A read from the device before or after a write, its values in the order of the metadata (`_in_order`)."""
        raw = await self.client.read_from_bus(circuit, name)
        msg = self.model.messages.get(f"{circuit}/{name}")
        return raw if msg is None else await self._in_order(msg, raw)

    def _refuse_mismatched(self, key: str) -> None:
        if key in self.mismatched:
            raise EbusdOtherFields(f"ebusd has other fields than the metadata: {self.mismatched[key]}")

    def _hypotheses_here(self) -> list[Hypothesis]:
        present = set(self.present_circuits)
        return [h for h in self.model.hypotheses.values() if h.circuit in present]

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
            self._no_file_since = {}  # it may have restarted, and scan anew
            self._to_compare = set(self.present_circuits)  # or run other definitions
        self.ebusd_reachable = True
        self.signal_lost = False  # `info` says whether there is one now
        try:
            await self._take_circuits()
            self._correct_programs()
            new_circuits = list(self._new_circuits)
            if new_circuits:
                await self._load_definitions()
                self._new_circuits = []
                _LOGGER.info("Discovered new circuits: %s (total %s)", new_circuits, self.present_circuits)
            elif self.checksum_capability == "unknown":
                self.checksum_capability = await discovery.probe_checksum(self.client, self.specs, self.placeholders)
            if self._monotonic() - self._compared_at >= self.config.poll_program_interval:
                # a restart of ebusd the bridge did not notice, with other names for as many values
                self._to_compare, self._compared_at = set(self.present_circuits), self._monotonic()
            to_compare = self._to_compare | {key.split("/", 1)[0] for key in self.mismatched}
            if to_compare and not new_circuits:
                await self._compare(self._of_present(sorted(to_compare)))
        except EbusdConnectionError as err:
            _LOGGER.warning("ebusd does not answer: %s", err)
            self.ebusd_reachable = False
            return []
        return new_circuits

    def devices_due(self) -> bool:
        """Whether ebusd was last asked for its devices a minute ago or more (`poll_cyclic_interval`): what the
        reading loop goes by during a long pass, whose passes it does not count."""
        return self._monotonic() - self._devices_asked >= self.config.poll_cyclic_interval

    def boilers_due(self) -> bool:
        """Whether a boiler not named yet is to be looked at again (`NO_FILE_AFTER` after the last look)."""
        return bool(self._no_file_since) and self._monotonic() - self._devices_asked >= NO_FILE_AFTER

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

    def bridge_info(self) -> dict[str, Any]:
        """Payload for `weishaupt/bridge/info`."""
        return {
            "bridge_version": __version__,
            "run": self.run,
            "definitions_version": self.model.version,
            # `preview`: the add-on runs its bundled pre-release of the definitions (option definitions_preview)
            "definitions_set": self.config.definitions_set or None,
            "ebusd_version": self.info.version if self.info else None,
            "run_time_checksum": self.checksum_capability,
            "bus_signal": bool(self.ebusd_reachable and self.info and self.info.signal),
            "health": self.health(),
            "circuits": list(self.present_circuits),
            "circuits_waiting": list(self.waiting_circuits),
            "boilers_without_definitions": list(self.boilers_without_definitions),
            # circuits where a heating module answers at the room unit's address: the few messages it has only
            "module_circuits": list(self.module_circuits),
            "manager_status": self.manager_status,
            # ebusd has other fields for them than the metadata (another release): not read
            "mismatched_messages": sorted(self.mismatched),
            # the hypotheses of the definitions (4.0.0 and later): read and published marked experimental only when
            # on; `listed`: those ebusd holds (granted NOT_YET_CONFIRMED) on the devices of this bus
            "experimental_reads": {
                "enabled": self.model.experimental,
                "hypotheses": len(self._hypotheses_here()),
                "listed": len(self.hypotheses_listed),
            },
            # `check` of `bridge/config/set` is known: a few messages read at once, with their bytes
            "field_checks": True,
            # installer settings whose write line ebusd hides (not granted the level install): read only here
            "install_level_missing": bool(self.install_hidden),
            "writes": {
                "enabled": self.guard.writes_enabled,
                "installer_enabled": self.guard.installer_writes_enabled,
                "boiler_enabled": self.boiler_writes.on,
                "boiler_blocked": self.boiler_writes.blocked is not None,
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
        2.1 broker, which closes the connection of a client that sends more. `alternates` (definitions 4.1.0: second
        paths to established values, at the ebusd level `service` the bridge is not given) is left out too: the bridge
        reads none of them. So are the messages of `mismatched`, with the groups that need them. Every other part is the
        document's."""
        present = set(self.present_circuits)
        unlisted = self.unlisted_hypotheses() | self.without_their_device() | self.mismatched.keys()
        messages: dict[str, Any] = {}
        no_unit = self.not_room_units()
        for key, msg in self.raw_metadata.get("messages", {}).items():
            if msg.get("circuit") not in present or key in unlisted:
                continue
            entry = dict(msg)
            if key in self.model.hypotheses:
                entry["mqtt_level"] = "readonly"
                entry["experimental"] = True
            else:
                spec = self.specs.get(key) if msg.get("circuit") not in no_unit else None
                entry["mqtt_level"] = ("installer" if spec.installer else "user") if spec is not None else "readonly"
                if spec is not None and spec.note:
                    entry["write_note"] = dict(spec.note)
            if key in self.boiler_writes.specs:  # `mqtt_level` stays readonly: a client that does not know this key writes none
                entry["boiler_write"] = self.boiler_writes.offer(self.boiler_writes.specs[key])
            messages[key] = entry
        meta = {key: value for key, value in self.raw_metadata.items() if key != "alternates"}
        meta["messages"] = messages
        if isinstance(self.raw_metadata.get("groups"), list):
            meta["groups"] = [group for group in self.raw_metadata["groups"] if group.get("circuit") in present]
            if self.mismatched:
                programs = {f"{circuit}/{prog_id}" for circuit, prog_id in self.programs_left_out()}
                members = {id(group): [key for key in group["members"] if key not in self.mismatched]
                           for group in meta["groups"]}
                meta["groups"] = [{**group, "members": members[id(group)]} for group in meta["groups"]
                                  if members[id(group)] and f"{group['circuit']}/{group['id']}" not in programs]
        return meta

    def unlisted_hypotheses(self) -> set[str]:
        """The hypotheses neither read nor published nor described: all of them with the experimental reads off,
        else those ebusd does not list (`hypotheses_listed`: a file it did not load, a level it was not granted)."""
        if not self.model.experimental:
            return set(self.model.hypotheses)
        return set(self.model.hypotheses) - set(self.hypotheses_listed)

    def without_their_device(self) -> set[str]:
        """The messages of `NEEDS_DEVICE_AT` ebusd does not hold here: nothing answers at the address they need."""
        slaves = {a.address for a in self.info.addresses.values() if a.role == "slave"} if self.info else set()
        return {key for key, address in NEEDS_DEVICE_AT.items() if address not in slaves}

    def not_room_units(self) -> set[str]:
        """The circuits of room units where a heating module answers, by the version register of the device itself
        (`MODULE_VERSIONS`). One not read yet, or not answered, says nothing: the circuit is taken for a room unit."""
        return {circuit for circuit in self._room_units
                if self.states.get(circuit, {}).get(VERSION) in MODULE_VERSIONS}

    async def _refuse_module(self, circuit: str) -> None:
        """Refuse a write to a room unit that is a heating module. Its version is read now if it was not before."""
        msg = self.model.messages.get(f"{circuit}/{VERSION}")
        if circuit in self._room_units and msg is not None and VERSION not in self.states.get(circuit, {}):
            try:
                raw = await self._read_for_write(circuit, VERSION)
            except EbusdConnectionError:
                raise
            except EbusdError as err:
                _LOGGER.debug("%s not read before a write: %s", msg.key, err)
            else:
                valid, decoded = decode_message(msg, raw)
                if valid and decoded is not None:
                    self.states.setdefault(circuit, {})
                    self._take_value(msg, raw, decoded)
                    self._unreported.add(circuit)
        if circuit in self.not_room_units():
            raise WriteRefused("no_room_unit", circuit=circuit, version=self.states[circuit][VERSION])

    def _can_send(self, circuit: str) -> bool:
        """Whether a register write of this circuit can go out on this installation at all (`_telegram_for`): not
        to the boiler automats or a heating module in place of a room unit, and only through an ebusd that computes the
        run-time checksum, or a stock one the configuration allows."""
        if circuit in self.boiler_circuits or circuit in self.not_room_units():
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
        left_out = self.unlisted_hypotheses() | self.without_their_device() | self.mismatched.keys()
        return descriptor.build(
            self.model,
            self.raw_metadata,
            self.config,
            circuits=self.present_circuits,
            manager_status=self.manager_status,
            left_out=left_out,
            specs=specs,
            programs=programs,
            max_per_hour=self.guard.max_per_hour,
            system_manager=self.system_manager,
        )

    def _of_present(self, circuits: list[str] | None) -> list[str]:
        """The present circuits, or those of `circuits` that are present, in the order they were found."""
        if circuits is None:
            return list(self.present_circuits)
        return [circuit for circuit in self.present_circuits if circuit in circuits]

    def begin_full_read(self, circuits: list[str] | None = None, *, settings: bool = True, faults: bool = True) -> None:
        """Note what a full read of the present circuits (or `circuits` of them) is to read: the settings and the
        programs, the fault memory. Each is taken out of `unread` once ebusd has answered for it (a value, that it holds
        none, or that it refuses the one of the device), once the bus has failed to read it `REFUSALS_AT_MOST` times, or
        once ebusd has stopped answering at it `LOSSES_AT_MOST` times; not because the bus has no signal, or because its
        file is not loaded."""
        for circuit in self._of_present(circuits):
            if settings:
                self.unread |= {m.key for m in self._messages_by_circuit.get(circuit, ()) if self._is_setting(m)}
                self.unread |= {f"{circuit}/{prog_id}" for prog_id in self._groups_by_circuit.get(circuit, {})}
            if faults:
                self.unread.add(f"{circuit}/faults")

    def _answered(self, key: str) -> None:
        self.unread.discard(key)
        self._losses.pop(key, None)
        self._refusals.pop(key, None)

    def _failed_at(self, key: str) -> None:
        """The bus failed to read this one of `unread` (a timeout, an answer cut short): asked for again in the next
        passes, `REFUSALS_AT_MOST` times in all, then by the next hourly one."""
        if key not in self.unread:
            return
        self._refusals[key] = self._refusals.get(key, 0) + 1
        if self._refusals[key] >= REFUSALS_AT_MOST:
            _LOGGER.debug("%s not read %d times in a row: left to the next hourly pass", key, REFUSALS_AT_MOST)
            self._answered(key)

    def _read_again(self, key: str, *messages: str) -> None:
        """Read this setting or weekly program again in the next pass, `messages` of it from the device: something was sent
        there, and the bridge does not know what it holds now. Nothing is written again. The failures of before do not
        count: it gets all its tries."""
        self._answered(key)
        self.unread.add(key)
        self._stale.update(messages)
        self._written[key] += 1

    def _may_follow(self, spec: WriteSpec) -> list[str]:
        """The settings a write of `spec` may have changed besides it. Those of present devices that answer from its store
        (`shared_with`). For a choice, also every other setting of the device, and those of the other device that are one
        value with them, whichever of the two keeps it: a mode or a type can move values of its own accord, and the
        metadata does not say which (seen: the holiday years after Standby and back, the slope of the heating curve and the
        maximum flow temperature after another circuit type and back). They are read, nothing is taken for granted."""
        moved = {spec.key}
        if spec.values is not None:
            settings = [m for m in self._messages_by_circuit.get(spec.circuit, ()) if m.kind == "setting"]
            moved |= {m.key for m in settings} | {m.shared_with for m in settings if m.shared_with}
        return [m.key for circuit in self.present_circuits for m in self._messages_by_circuit.get(circuit, ())
                if m.key != spec.key and (m.key in moved or m.shared_with in moved) and m.kind == "setting"
                and self._is_setting(m) and not m.experimental and m.key not in self.mismatched]

    def take_followers(self) -> None:
        """Put what earlier writes may have changed, once it is due, with what is to be read from the device. Read at once,
        the old value would be taken, and stay until the next hourly pass."""
        now = self._monotonic()
        for key in [key for key, due in self._followers.items() if due <= now]:
            del self._followers[key]
            if key in self.model.messages:  # not one a room unit had and the module in its place has not
                self._read_again(key, key)

    def _lost_at(self, key: str) -> None:
        """ebusd stopped answering at this one of `unread`. Tried again and again, a read it never answers in time, or
        that makes it stop, would end every pass and keep the rest from being read: given up until the next full one."""
        if key not in self.unread:
            return
        self._losses[key] = self._losses.get(key, 0) + 1
        if self._losses[key] >= LOSSES_AT_MOST:
            _LOGGER.warning("ebusd stopped answering %d times at the read of %s: not read before the next hourly pass",
                            self._losses[key], key)
            self._answered(key)

    @staticmethod
    def _is_setting(msg: Message) -> bool:
        return msg.reading_class == "on_demand" and msg.kind != "program_slot" and msg.family != "fault_history"

    async def unread_circuits(self) -> list[str]:
        """The circuits with something in `unread`, or read and not reported yet, that ebusd can read: after a restart it
        holds the definitions of a device only once it has scanned it again. Nothing goes to the bus."""
        if self.info is None or not self.info.signal or self.signal_lost:
            return []
        left = {key.split("/", 1)[0] for key in self.unread | self._unreported}
        try:
            return [circuit for circuit in self._of_present(sorted(left))
                    if circuit == "broadcast" or await discovery.circuit_readable(self.client, circuit, self.model)]
        except EbusdConnectionError as err:
            _LOGGER.warning("ebusd does not answer: %s", err)
            self.ebusd_reachable = False
            return []

    async def _poll_read(self, circuit: str, name: str, max_age: int | None, *, full: bool = False) -> tuple[str, ...]:
        """One read of the reading loop: not while a clock broadcast is about to go out. `max_age` `None`: from the device,
        whatever ebusd holds. An ebusd that does not
        answer is marked unreachable and ends the pass (EbusdConnectionError). In a full read (`full`), one that
        restarted unnoticed, and has not loaded the file of the device again, is told from one that never had the
        message (EbusdNotLoaded); a live value is read again a minute later anyway. `before_read`, when the reading
        loop set it, comes first."""
        if self._report_lock.locked():
            async with self._report_lock:
                pass
        if self.before_read is not None:
            await self.before_read()
        await self._bus_free.wait()
        self.last_activity = self._monotonic()
        try:
            try:
                if max_age is None:
                    return await self.client.read_from_bus(circuit, name)
                return await self.client.read(circuit, name, max_age=max_age)
            except EbusdNotFound as err:
                if (full and circuit != "broadcast" and circuit in self.present_circuits
                        and not await discovery.circuit_readable(self.client, circuit, self.model)):
                    raise EbusdNotLoaded(str(err)) from err
                raise
        except EbusdConnectionError:
            self.ebusd_reachable = False
            raise
        except EbusdNoSignal:
            self.signal_lost = True
            raise

    async def _read_guarded(self, msg: Message, max_age: int | None) -> tuple[str, ...]:
        """A read of a full read for `msg` (`_with_fallbacks`). An answer whose first byte is not 0 (`guard` in the metadata)
        is no reading, and ebusd holds it as long as one: the device is asked once more, at once. EbusdInvalidValue when
        it answers so again. A message of `_stale` is read from the device in any case, also when a write not confirmed
        makes it one during the read."""
        async def read(age: int | None) -> tuple[str, ...]:
            written = self._written[msg.key]
            raw = await self._with_fallbacks(msg, lambda circuit, name: self._poll_read(circuit, name, age, full=True))
            if not decode_message(msg, raw)[0]:
                raise EbusdInvalidValue(f"{msg.key}: the first byte of the answer is not 0")
            if self._written[msg.key] != written:
                return await read(None)
            self._stale.discard(msg.key)
            return raw

        if msg.key in self._stale:
            max_age = None
        try:
            return await read(max_age)
        except EbusdInvalidValue:
            if msg.guard is None:
                raise
            return await read(None)

    async def _read_message(self, msg: Message, max_age: int) -> tuple[str, ...]:
        """A read of the reading loop for `msg`. Answered, it is no longer `unread`."""
        try:
            if self._is_setting(msg):
                raw = await self._read_guarded(msg, max_age)
            else:  # a live value: read again within a minute anyway
                raw = await self._with_fallbacks(msg, lambda circuit, name: self._poll_read(circuit, name, max_age))
        except EbusdConnectionError:
            self._lost_at(msg.key)
            raise
        except (EbusdNoSignal, EbusdNotLoaded):
            raise
        except _ANSWERS:
            self._answered(msg.key)
            raise
        except EbusdError:
            self._failed_at(msg.key)
            raise
        self._answered(msg.key)
        return raw

    async def _with_fallbacks(self, msg: Message, read: Any) -> tuple[str, ...]:
        """`read(circuit, name)` of `msg` by its name; when ebusd does not know that name (it runs older definitions
        than the metadata), where the message was read before (`Model.fallbacks`: its former name, or the broadcast
        it was decoded as). The values are taken by position under the names of the metadata. The reading loop
        and `refresh` read alike. EbusdOtherFields for a message of `mismatched`."""
        self._refuse_mismatched(msg.key)
        try:
            return await self._in_order(msg, await read(msg.circuit, msg.name))
        except EbusdNotFound:
            for key in self.model.fallbacks(msg):
                circuit, name = key.split("/", 1)
                try:
                    return await self._in_order(msg, await read(circuit, name))
                except EbusdNotFound:
                    continue
            raise

    def _starting(self, what: str, sign: bool) -> bool:
        """Whether values are held back: `sign` says that the device answers as it does while it starts. The last good
        values stay meanwhile. After `SETTLE` seconds the values are taken as they are: a device that goes on
        answering so is not starting, and what it sends is shown."""
        if not sign:
            self._starting_since.pop(what, None)
            return False
        now = self._monotonic()
        if what not in self._starting_since:
            self._starting_since[what] = now
            _LOGGER.info("%s: first values of a device that starts, held back for up to %.0f s", what, SETTLE)
        return now - self._starting_since[what] < SETTLE

    @staticmethod
    def _status_without_phase(msg: Message, decoded: Any) -> bool:
        """The first status a boiler sends after it is switched on: no operating phase, and 100 °C, 124 °C for
        temperatures it has not measured (automat 11.04, 2026-12-25, one telegram, the next one 30 s later good)."""
        return (msg.passive and isinstance(decoded, dict) and "operatingphase" in decoded
                and decoded["operatingphase"] is None)

    @staticmethod
    def _outside_known(value: Any) -> bool:
        return isinstance(value, (int, float)) and value > NO_OUTSIDE

    def take_retained_state(self, circuit: str, state: dict[str, Any]) -> None:
        """What the broker kept of `<circuit>/state` from an earlier run: a room unit that had an outside temperature there
        has a sensor. Without this a unit that has none when the bridge starts would pass for one that never had any, and
        its first answers (-100.0 outside, setpoints of 0 or 45 °C) would be published."""
        if circuit in self._room_units and self._outside_known(state.get("OutsideTemp")):
            self._outside_seen.add(circuit)

    def _unit_held(self, circuit: str, read: dict[str, Any]) -> bool:
        """Whether the live values a pass `read` of a room unit are held back. A unit that had an outside temperature
        and answers none works out its setpoints without it (45 °C for 12.9 °C, WCM-FS 27.26, 2026-12-25, over within a
        minute). One that never had any is not concerned."""
        if not read:  # nothing answered: whatever it does when it comes back counts from then
            self._starting_since.pop(circuit, None)
            self._outside_back.discard(circuit)
            return False
        if self._outside_known(read.get("OutsideTemp")):
            self._outside_seen.add(circuit)
            # the setpoints are read before the outside temperature: they may date from before it came back, so the
            # values are taken from the second good pass on. The hold counts from its start until values are taken: a
            # unit that answers it every other time is not held for ever.
            if (circuit in self._starting_since and circuit not in self._outside_back
                    and self._starting(circuit, True)):
                self._outside_back.add(circuit)
                return True
            self._starting_since.pop(circuit, None)
            self._outside_back.discard(circuit)
            return False
        # no outside temperature, or its read failed: the setpoints of this pass cannot be told right from wrong
        self._outside_back.discard(circuit)
        return self._starting(circuit, circuit in self._outside_seen)

    def _refresh_held(self, msg: Message, decoded: Any) -> bool:
        """The same for one value read on demand (`_refresh_messages`)."""
        if self._status_without_phase(msg, decoded):
            return self._starting(msg.key, True)
        if msg.circuit not in self._room_units or msg.reading_class != "cyclic":
            return False
        lost = (msg.name == "OutsideTemp" and msg.circuit in self._outside_seen
                and not self._outside_known(decoded))
        return (lost or msg.circuit in self._starting_since) and self._starting(msg.circuit, True)

    async def _take_last_heard(self) -> None:
        """Note which passive messages ebusd received since the last pass: it answers a passive value however old it is. The
        time ebusd gives is only compared with the one before, never with the bridge's clock: ebusd's host may run
        another time zone, and change to summer time. A message already silent when the bridge starts counts from the
        start. EbusdConnectionError when ebusd is gone."""
        try:
            heard = await self.client.last_heard()
        except EbusdConnectionError:
            self.ebusd_reachable = False
            raise
        except EbusdError as err:
            _LOGGER.debug("Time of receipt of the passive messages not read: %s", err)
            return
        before, self._heard_taken = self._heard_taken, self._monotonic()
        for msg in self.model.messages.values():
            if not msg.passive:
                continue
            when = next((heard[key] for key in (msg.key, *self.model.fallbacks(msg)) if key in heard), None)
            known = self._heard.get(msg.key)
            # None: ebusd restarted and heard nothing since, which is no news of the device
            if when is not None and (known is None or known.when != when):
                at = _received_at(known, when, before, self._heard_taken)
                since = datetime.now().astimezone() - timedelta(seconds=self._heard_taken - at)
                self._heard[msg.key] = _Heard(when, since.isoformat(timespec="seconds"), at)

    def _silent(self, circuit: str, state: dict[str, Any]) -> dict[str, str]:
        """The passive messages of `state` no longer received, with the time they were last seen to be. As of when ebusd was
        asked: an installation report can make the pass wait a quarter of an hour after that."""
        found = {}
        for msg in self._messages_by_circuit.get(circuit, ()):
            if not msg.passive or msg.name not in state or msg.key not in self._heard:
                continue
            # a boiler sends its load only while heat is asked of it: it is silent when its status is
            judged = self._heard.get(_LOAD.sub(r"\1Status", msg.key))
            if judged is not None and self._heard_taken - judged.at > SILENT_AFTER:
                found[msg.name] = self._heard[msg.key].since
        return found

    def _judge_silent(self, circuit: str) -> bool:
        """Put `_silent` into the state of `circuit`. Returns whether it changed: once when a silence starts, once when it
        ends."""
        state = self.states[circuit]
        if not any(m.key in self._heard and m.name in state for m in self._messages_by_circuit.get(circuit, ())):
            return False
        silent = self._silent(circuit, state)
        if state.get("_silent") == silent:
            return False
        state["_silent"] = silent
        return True

    async def judge_states(self) -> None:
        """Bring `_silent` of every state up to now, before the states are given again: it dates from the last pass, which may
        be long past. From ebusd's memory, nothing is sent to the bus. EbusdConnectionError when ebusd is gone."""
        if not self.states:
            return
        await self._take_last_heard()
        for circuit, state in self.states.items():
            # `_unreported`: values of a pass cut short, given with it
            if (self._judge_silent(circuit) or circuit in self._unreported) and "_updated" in state:
                state["_updated"] = _now_iso()

    @staticmethod
    def _phase_fault(msg: Message, raw: tuple[str, ...]) -> int | None:
        """The number of a warning or a fault a boiler sends in place of its operating phase: 11 or more, and only while
        the bit `80` of the byte after the phase is set (`error`, still `ukn2_8` on the WTC-A: seen for 33 on a 03.15,
        `evidence/broadcast-kastatus.md` of the definitions). Without the bit such a number is a phase without a name.
        Not on the oil boiler, where that bit is `cutoff`."""
        values = {fld.name: value for fld, value in zip(msg.fields, raw)}
        number = values.get("operatingphase", "")
        if not msg.passive or not number.isdecimal() or int(number) < 11:
            return None
        return int(number) if values.get("error", values.get("ukn2_8")) in ("on", "1") else None

    def _take_value(self, msg: Message, raw: tuple[str, ...], decoded: Any) -> bool:
        """Put a value read into the state of its circuit, `_phase_fault` with it. Returns whether the state changed."""
        state = self.states.setdefault(msg.circuit, {})
        changed = False
        if (fault := self._phase_fault(msg, raw)) != state.get("_phase_fault", {}).get(msg.name):
            faults_now = {k: v for k, v in state.get("_phase_fault", {}).items() if k != msg.name}
            if fault is not None:
                faults_now[msg.name] = fault
            state["_phase_fault"] = faults_now
            changed = True
        if msg.name not in state or state[msg.name] != decoded:  # a first `null` counts
            state[msg.name] = decoded
            changed = True
            if msg.name == VERSION and msg.circuit in self._room_units:
                self._correct_programs()
        return changed

    async def poll_messages(self, poll_classes: tuple[str, ...], circuits: list[str] | None = None, *,
                            unread: bool = False) -> list[str]:
        """Poll messages matching `poll_classes` across present circuits (or `circuits` of them), with `unread` only
        those of `self.unread`. Returns changed circuits."""
        changed: list[str] = []
        superseded = self.model.superseded(self.present_circuits, self.manager_status)  # left empty here: not read
        if "passive" in poll_classes:
            await self._take_last_heard()
        for circuit in self._of_present(circuits):
            circuit_state = self.states.setdefault(circuit, {})
            circuit_changed = circuit in self._unreported
            # the live values of a room unit are taken together, once its outside temperature is read (`_unit_held`)
            unit: dict[str, Any] | None = {} if circuit in self._room_units else None
            for msg in self._messages_by_circuit.get(circuit, ()):
                if msg.key in superseded:
                    # read before the device that takes it over was there (ebusd had not loaded its file yet): the
                    # value stops here, it must not stay beside the message that replaces it
                    if circuit_state.pop(msg.name, None) is not None:
                        circuit_state.get("_phase_fault", {}).pop(msg.name, None)
                        circuit_changed = True
                        self._unreported.add(circuit)
                    self.unread.discard(msg.key)
                    continue
                if msg.kind == "program_slot" or msg.family == "fault_history":
                    continue
                if msg.reading_class not in poll_classes or (unread and msg.key not in self.unread):
                    continue
                try:
                    max_age = self.config.max_age_for("passive" if msg.passive else msg.reading_class)
                    assert max_age is not None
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
                if not valid or self._starting(msg.key, self._status_without_phase(msg, decoded)):
                    continue
                if unit is not None and msg.reading_class == "cyclic":
                    unit[msg.name] = decoded
                    continue
                if self._take_value(msg, raw, decoded):
                    circuit_changed = True
                    self._unreported.add(circuit)
            if unit is not None and "cyclic" in poll_classes and not self._unit_held(circuit, unit):
                for name, decoded in unit.items():
                    if f"{circuit}/{name}" not in self.model.messages:  # a module was found meanwhile in its place
                        continue
                    if f"{circuit}/{name}" in self.mismatched:  # found so after it was read
                        continue
                    if name not in circuit_state or circuit_state[name] != decoded:
                        circuit_state[name] = decoded
                        circuit_changed = True
                        self._unreported.add(circuit)
            if "passive" in poll_classes and self._judge_silent(circuit):
                circuit_changed = True
                self._unreported.add(circuit)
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
        self._unreported.difference_update(changed)
        return changed

    async def _poll_single_program(self, circuit: str, prog_id: str, group: Any) -> bool:
        """Read one weekly program across 7 days; return True if its state changed. An EbusdError when the week is not read
        whole and is to be read again soon, the last good one staying: the bus has no signal, ebusd restarted
        (EbusdNotLoaded), or the bus failed to read a slot. A week written, or refreshed, while it was read is read once
        more: its first slots may be those of before."""
        prog_key = f"{circuit}/{prog_id}"
        written = self._written[prog_key]
        days_map: dict[str, list[str]] = {}
        shared_with: str | None = None
        incomplete = False  # a slot read failed in this pass: the week read is not the week of the device
        failed: EbusdError | None = None  # it failed on the bus
        held = False  # ebusd holds a line of the program
        for day in range(1, 8):
            ranges: list[tuple[int, int]] = []
            for slot in range(1, 4):
                idx = (day - 1) * 3 + (slot - 1)
                if idx >= len(group.members):
                    continue
                msg = self.model.messages.get(group.members[idx])
                if msg is None:
                    continue
                if msg.shared_with:
                    shared_with = msg.shared_with.rsplit("/", 1)[0] + "/" + prog_id
                max_age = None if msg.key in self._stale else self.config.program_cache_age
                try:
                    raw_fields = await self._poll_read(circuit, msg.name, max_age, full=True)
                    if self._written[prog_key] == written:
                        self._stale.discard(msg.key)
                except (EbusdConnectionError, EbusdNoSignal, EbusdNotLoaded):
                    raise
                except EbusdNotFound:
                    continue
                except EbusdNoData:
                    held = True
                    continue
                except EbusdError as err:
                    _LOGGER.debug("Read %s/%s failed: %s", circuit, msg.name, err)
                    # the other slots are still read, so that ebusd holds them for the next pass
                    incomplete = True
                    if not isinstance(err, _ANSWERS):
                        failed = err
                    continue
                held = True
                raw_val = raw_of_fields(raw_fields)
                if raw_val is not None:
                    r = range_of_raw(raw_val)
                    if r is not None:
                        ranges.append(r)
            ranges.sort()
            days_map[str(day)] = _ranges_to_list(ranges)

        if self._written[prog_key] != written:
            return await self._poll_single_program(circuit, prog_id, group)
        if failed is not None:
            raise failed
        if incomplete:
            # a failed read is not an empty slot: the last good week stays (nothing is published for a program that
            # never had one), so that a bus timeout is not published as a schedule change
            return False
        if not held:  # nor is a program ebusd has no line of
            return False
        if prog_id not in self._groups_by_circuit.get(circuit, {}):  # a module was found meanwhile in place of the unit
            return False
        if (circuit, prog_id) in self.programs_left_out():  # found so while it was read
            return False
        payload = {
            "circuit": circuit,
            "program": prog_id,
            "writable": self._program_writable(circuit, prog_id, shared_with),
            "shared_with": shared_with,
            "stored_only": self.stored_only(group),
            "days": days_map,
        }
        prev = self.programs_state.setdefault(circuit, {}).get(prog_id)
        prev_cmp = {k: v for k, v in prev.items() if k != "_updated"} if prev else None
        if prev_cmp == payload:
            return False
        payload["_updated"] = _now_iso()
        self.programs_state[circuit][prog_id] = payload
        return True

    @property
    def system_manager(self) -> bool:
        """Whether a system manager is on the bus, its file loaded or not yet. Not whether something answers at its address,
        15: the solar controller WRSol does too. With a software the definitions have no file of, that one leaves every
        circuit of the address waiting: once ebusd has scanned the device, its maker counts, also while ebusd scans it
        again after a restart."""
        if MANAGER_CIRCUIT in self.present_circuits:
            return True
        if MANAGER_CIRCUIT not in self.waiting_circuits:
            return False
        return self._maker_at_15 in (None, MANAGER_MAKER)

    def stored_only(self, group: Group) -> bool:
        """Whether a weekly program is kept by the device and not followed by the installation: the hot water and
        circulation programs of a room unit (`stored_only` of the metadata) beside a system manager, which follows its
        own. Without one, the unit may handle the hot water itself."""
        return group.stored_only and self.system_manager

    def _program_writable(self, circuit: str, prog_id: str, shared_with: str | None) -> bool:
        """`writable` of a weekly program: ebusd holds its write lines, no other device keeps it, and no heating module
        answers in place of the room unit."""
        return f"{circuit}/{prog_id}" in self.programs and shared_with is None and circuit not in self.not_room_units()

    def _correct_programs(self) -> None:
        """`stored_only` and `writable` of the programs already read, when a system manager, or the version of a device at
        the address of a room unit, is found after them. They are then published with what is left to report."""
        for circuit, programs in self.programs_state.items():
            for prog_id, payload in programs.items():
                group = self._groups_by_circuit.get(circuit, {}).get(prog_id)
                if group is None:  # read while a module was found in place of the room unit (`_take_modules`)
                    continue
                now = {"stored_only": self.stored_only(group),
                       "writable": self._program_writable(circuit, prog_id, payload["shared_with"])}
                if any(payload[key] != value for key, value in now.items()):
                    payload.update({**now, "_updated": _now_iso()})
                    self._unreported.add(f"{circuit}/{prog_id}")

    async def poll_programs(self, circuits: list[str] | None = None, *, unread: bool = False) -> list[tuple[str, str]]:
        """Read weekly schedules for present circuits (or `circuits` of them), with `unread` only those of
        `self.unread`. Returns changed `(circuit, program_id)` pairs."""
        changed: list[tuple[str, str]] = []
        for circuit in self._of_present(circuits):
            for prog_id, group in self._groups_by_circuit.get(circuit, {}).items():
                key = f"{circuit}/{prog_id}"
                if (circuit, prog_id) in self.programs_left_out():
                    self._answered(key)
                    continue
                if not unread or key in self.unread:
                    try:
                        if await self._poll_single_program(circuit, prog_id, group):
                            self._unreported.add(key)
                    except EbusdConnectionError:
                        self._lost_at(key)
                        raise
                    except (EbusdNoSignal, EbusdNotLoaded):
                        pass  # it stays `unread`
                    except EbusdError:
                        self._failed_at(key)
                    else:
                        self._answered(key)
                if key in self._unreported:
                    changed.append((circuit, prog_id))
        self._unreported.difference_update(f"{circuit}/{prog_id}" for circuit, prog_id in changed)
        return changed

    async def _poll_circuit_faults(self, circuit: str) -> bool:
        """Read fault memory and counters for one circuit; return True if its faults state changed. An EbusdError when
        it is to be read again soon, the last good history staying: without a signal on the bus, when ebusd
        restarted, or, up to `REFUSALS_AT_MOST` times, when an entry is not answered. Such an entry is then taken as last
        read, or left out when it was never read or may have changed since (`_stale`), so that it does not keep the others
        from being shown.

        The pointer and the counters are read first. One that is not what it was, or was not read yet, says that there may
        be a new fault: ebusd then still holds the entry as it was before, for up to a day, so the entries are read from
        the device."""
        hist_group = next(
            (g for g in self.model.groups.values() if g.circuit == circuit and g.family == "fault_history"),
            None,
        )
        if hist_group is None:
            return False
        pointer_name = hist_group.pointer.message if hist_group.pointer else None
        raw_map: dict[str, tuple[str, ...]] = {}
        refused: EbusdError | None = None
        none_read = False
        refreshed = self._written[f"{circuit}/faults"]
        messages = self._messages_by_circuit.get(circuit, ())
        entries = [m for m in messages if m.family == "fault_history"]
        marks = [m for m in messages if m.family == "fault_counter" or m.name == pointer_name]
        for msg in marks + entries:
            if msg.family == "fault_history":
                max_age = int(self.config.faults_cache_age)
            else:
                resolved_age = self.config.max_age_for("passive" if msg.passive else (msg.poll or "on_demand"))
                assert resolved_age is not None
                max_age = resolved_age
            try:
                raw_map[msg.key] = self._fault_reads[msg.key] = await self._read_guarded(msg, max_age)
                if msg.family != "fault_history" and self._fault_marks.get(msg.key) != raw_map[msg.key]:
                    self._fault_marks[msg.key] = raw_map[msg.key]
                    self._stale.update(entry.key for entry in entries)
            except (EbusdConnectionError, EbusdNoSignal, EbusdNotLoaded):
                raise
            except (EbusdNoData, EbusdNotFound, EbusdOtherFields):
                continue
            except EbusdError as err:
                _LOGGER.debug("Read %s failed: %s", msg.key, err)
                refused = err
                if msg.key in self._fault_reads and msg.key not in self._stale:
                    raw_map[msg.key] = self._fault_reads[msg.key]
        if self._written[f"{circuit}/faults"] != refreshed:  # an entry read before may be the former one
            return await self._poll_circuit_faults(circuit)
        if self.mismatched.keys() >= {entry.key for entry in entries}:  # nothing of the memory is read: it is not empty
            return False
        if refused is None:
            self._refusals.pop(circuit, None)
        else:
            self._refusals[circuit] = self._refusals.get(circuit, 0) + 1
            if self._refusals[circuit] < REFUSALS_AT_MOST:
                raise refused
            del self._refusals[circuit]
            if raw_map.keys().isdisjoint(hist_group.members):  # no entry read: that is no empty memory
                if circuit not in self.faults_state:
                    return False
                none_read = True

        pointer_key = f"{circuit}/{pointer_name}" if pointer_name else None
        history_list = (self.faults_state[circuit]["history"] if none_read
                        else faults.history(self.model, raw_map.get, hist_group, pointer_key))
        counters_list = faults.counters(self.model, raw_map.get, circuit)
        payload = {"circuit": circuit, "history": history_list, "counters": counters_list}
        prev = self.faults_state.get(circuit)
        prev_cmp = {k: v for k, v in prev.items() if k != "_updated"} if prev else None
        if prev_cmp == payload:
            return False
        payload["_updated"] = _now_iso()
        self.faults_state[circuit] = payload
        return True

    async def poll_faults(self, circuits: list[str] | None = None, *, unread: bool = False) -> list[str]:
        """Read the fault memory and the fault counters of the present circuits that have one (the boilers: `bc1`,
        `bc2`, `ob`), or of those of `circuits`, with `unread` only those of `self.unread`. Returns changed circuits."""
        changed: list[str] = []
        for circuit in self._of_present(circuits):
            key = f"{circuit}/faults"
            if not unread or key in self.unread:
                try:
                    if await self._poll_circuit_faults(circuit):
                        self._unreported.add(key)
                except EbusdConnectionError:
                    self._lost_at(key)
                    raise
                except EbusdError:
                    pass  # it stays `unread`
                else:
                    self._answered(key)
            if key in self._unreported:
                changed.append(circuit)
        self._unreported.difference_update(f"{circuit}/faults" for circuit in changed)
        return changed

    @staticmethod
    def _choices(spec: WriteSpec) -> dict[str, Any]:
        """What a setting takes, for a result: `values`, the ebusd names it may be given in the order of their raw
        values (`ConstantFlow`, `Outside`… from the definitions 3.0.0), or `min` and `max` for a number or a time."""
        if spec.values is not None:
            return {"values": [spec.values[raw] for raw in sorted(spec.values)]}
        if spec.is_time:
            return {"min": time_text(int(spec.minimum)), "max": time_text(int(spec.maximum))}
        return {"min": spec.minimum, "max": spec.maximum}

    def _resolve_requested_value(self, spec: WriteSpec, value: Any) -> float:
        """Normalize a JSON value (number, value-list name or time) into the float expected by `WriteSpec`."""
        # NaN, Infinity (which json.loads takes) and a whole number too large for a float are no value of any
        # setting: refused before anything else
        if isinstance(value, (int, float)) and not isinstance(value, bool) and not _finite(value):
            ends = self._ends(spec) if spec.values is not None or spec.is_time else {
                "minimum": spec.minimum, "maximum": spec.maximum}
            raise WriteRefused("out_of_range", value=_echo(value), **ends)
        if spec.is_time:
            return self._requested_time(spec, value)
        if spec.values is not None:
            if isinstance(value, bool):
                target_name = "on" if value else "off"
                for raw, name in spec.values.items():
                    if name.lower() == target_name:
                        return float(raw)
                self._refuse_read_only_entry(spec, target_name)
                raise WriteRefused("out_of_range", value=value, **self._ends(spec))
            if isinstance(value, str):
                for raw, name in spec.values.items():
                    if name == value or name.lower() == value.lower():
                        return float(raw)
                self._refuse_read_only_entry(spec, value)
                raise WriteRefused("invalid_payload",
                                   reason=f"unknown value {value!r} for {spec.name}, one of {self._names(spec)}")
            # the raw value of an entry is still taken (a client of the definitions 2.x wrote ControlVariation so)
            if isinstance(value, (int, float)) and value == int(value) and int(value) in spec.values:
                return float(int(value))
            self._refuse_read_only_entry(spec, value)
            raise WriteRefused("out_of_range", value=value, **self._ends(spec))

        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise WriteRefused("invalid_payload", reason=f"expected number for {spec.name}, got {value!r}")
        return float(value)

    def _requested_time(self, spec: WriteSpec, value: Any) -> float:
        """The quarters of an hour of a requested time, "HH:MM" from 00:00 to 23:45."""
        time = hours_minutes(value) if isinstance(value, str) else None
        if time is None:
            raise WriteRefused("invalid_payload", reason=f'expected a time "HH:MM" for {spec.name}, got {value!r}')
        if time[0] > 23:
            raise WriteRefused("out_of_range", value=value, **self._ends(spec))
        quarter = quarters(*time)
        if quarter is None:
            raise WriteRefused("invalid_step", value=value, step="15 minutes", minimum=time_text(int(spec.minimum)))
        return float(quarter)

    def _refuse_read_only_entry(self, spec: WriteSpec, value: str | float) -> None:
        """Refuse an entry, by name or raw value, that a read may give and that may not be written."""
        for raw, name in (spec.read_values or {}).items():
            if name.lower() == value.lower() if isinstance(value, str) else raw == value:
                raise WriteRefused("not_writable", setting=spec.key,
                                   reason=f"the value {name} is only read, one of {self._names(spec)} can be written")

    @staticmethod
    def _names(spec: WriteSpec) -> str:
        values = spec.values or {}
        return ", ".join(values[raw] for raw in sorted(values))

    @staticmethod
    def _ends(spec: WriteSpec) -> dict[str, str]:
        """The first and the last entry that may be written, by name, or the first and the last time, for the text of
        `out_of_range`."""
        if spec.is_time:
            return {"minimum": time_text(int(spec.minimum)), "maximum": time_text(int(spec.maximum))}
        if not spec.values:
            return {}
        raws = sorted(spec.values)
        return {"minimum": spec.values[raws[0]], "maximum": spec.values[raws[-1]]}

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
        if spec.names is not None:
            return spec.names.get(raw, raw)
        if spec.is_time:
            return time_text(raw)
        val = spec.value_of(raw)
        return int(val) if spec.decimals == 0 else round(val, spec.decimals)

    async def _read_linked_bound(self, other: LinkedSetting) -> float:
        """Read a sibling setting from the bus and return its current value, or raise WriteRefused('linked_unknown')."""
        if other.key in self.mismatched:
            raise WriteRefused("linked_unknown", other=other.key)
        try:
            other_vals = await self._read_for_write(other.circuit, other.name)
        except EbusdError:
            other_vals = ()
        bound = other.value(other_vals)
        if bound is None:
            raise WriteRefused("linked_unknown", other=other.key)
        return bound

    def _validate_setting_request(
        self,
        circuit: str,
        name: str,
        requested: Any,
        *,
        topic_level: Literal["user", "installer"],
        confirm: bool,
        base: dict[str, Any],
    ) -> tuple[WriteSpec, float, str] | dict[str, Any]:
        """Validate setting writability, access level, value bounds, confirmation and source/checksum."""
        key = f"{circuit}/{name}"
        msg = self.model.messages.get(key)
        if msg is None:
            return {**base, "status": "refused", "reason": "read_only", "detail": f"unknown message {key}"}
        if msg.shared_with:
            return {**base, "status": "refused", "reason": "shared_with", "detail": f"stored on {msg.shared_with}"}
        spec = self.specs.get(key)
        if spec is None or circuit in self.boiler_circuits:
            return {**base, "status": "refused", "reason": "read_only"}
        if key in self.mismatched:  # what it holds before and after the write could not be read
            return {**base, "status": "refused", "reason": "read_only",
                    "detail": f"ebusd has other fields than the metadata: {self.mismatched[key]}"}

        is_installer = spec.installer
        if is_installer and topic_level != "installer":
            raise WriteRefused("installer_topic_required", setting=key)
        if not is_installer and topic_level != "user":
            raise WriteRefused("wrong_level_topic", setting=key)
        self.guard.check_level(is_installer=is_installer)

        num_val = self._resolve_requested_value(spec, requested)
        if not spec.on_step(num_val):
            raise WriteRefused("invalid_step", value=requested, step=spec.step, minimum=spec.minimum)
        if not (spec.minimum <= num_val <= spec.maximum):
            raise WriteRefused("out_of_range", value=requested, minimum=spec.minimum, maximum=spec.maximum)

        if is_installer and not confirm:
            return {
                **base,
                "status": "confirmation_required",
                "reason": "regulation_setting_requires_confirm",
                "current": self.states.get(circuit, {}).get(name),
                **self._choices(spec),
                "unit": spec.unit,
                **({"note": dict(spec.note)} if spec.note else {}),
            }

        if spec.ebusd_source is None and self.own_address and self.own_address != "31":
            raise WriteRefused("source_not_own", setting=key, own=self.own_address)
        return spec, num_val, self._telegram_for(spec, num_val)

    async def _read_setting_and_bounds(
        self, spec: WriteSpec
    ) -> tuple[int, Any, float, float, bool]:
        """Read current value of `spec` and any linked bounds from the bus."""
        try:
            before_vals = await self._read_for_write(spec.circuit, spec.name)
        except EbusdError as err:
            raise WriteRefused("read_failed", setting=spec.key, reason=str(err)) from err
        before_raw = spec.raw_of_values(before_vals)
        if before_raw is None:
            raise WriteRefused("read_failed", setting=spec.key, reason=f"unparseable {before_vals!r}")
        before_display = self._display_value(spec, before_raw)

        low_bound, high_bound = spec.minimum, spec.maximum
        linked_used = False
        must_stay_above, must_stay_below = linked(spec, self.model)
        if must_stay_above is not None:
            low_bound = max(low_bound, await self._read_linked_bound(must_stay_above))
            linked_used = True
        if must_stay_below is not None:
            high_bound = min(high_bound, await self._read_linked_bound(must_stay_below))
            linked_used = True
        return before_raw, before_display, low_bound, high_bound, linked_used

    async def _counted(self, register_id: str, write: Awaitable[str]) -> None:
        """Await a write and count it for the guard (hourly limit, pause per register), also one that failed or was cut
        short: the device may have taken it. Only one that surely was not sent (`_NOT_SENT`) does not count."""
        sent = True
        try:
            await write
        except _NOT_SENT:
            sent = False
            raise
        finally:
            if sent:
                self.guard.record(register_id)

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

        try:
            if key in self.specs and self.guard.writes_enabled:
                await self._refuse_module(circuit)
            validated = self._validate_setting_request(
                circuit, name, requested, topic_level=topic_level, confirm=confirm, base=base
            )
            if isinstance(validated, dict):
                return validated
            spec, num_val, telegram = validated

            before_raw, before_display, low_bound, high_bound, linked_used = (
                await self._read_setting_and_bounds(spec)
            )
            requested_raw = spec.raw(num_val)
            if before_raw == requested_raw:
                return {**base, "status": "unchanged", "before": before_display, "after": before_display}

            self.guard.check_register(
                spec.register_id,
                num_val,
                low_bound,
                high_bound,
                is_installer=spec.installer,
                linked=linked_used,
            )
            confirmed, sent = False, True
            try:
                await self._counted(spec.register_id,
                                    self.client.write_register(circuit, telegram, spec.ebusd_source))

                try:
                    after_vals = await self._read_for_write(circuit, name)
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
                    status = "ok"
                    confirmed = True
                else:
                    status = "not_taken"
            except _NOT_SENT:
                sent = False
                raise
            finally:  # also when the command is cut short: the MQTT connection was lost meanwhile
                if not confirmed:
                    self._read_again(spec.key, spec.key)
                if sent:
                    due = self._monotonic() + FOLLOW_AFTER
                    self._followers.update(dict.fromkeys(self._may_follow(spec), due))
            return {
                **base,
                "source": spec.source,
                "status": status,
                "before": before_display,
                "after": after_display,
            }

        except WriteRefused as err:
            return {**base, "status": "refused", "reason": err.code, "detail": str(err)}
        except EbusdConnectionError as err:
            return {**base, "status": "error", "reason": "unavailable", "detail": str(err)}
        except EbusdError as err:
            return {**base, "status": "error", "reason": "ebusd_error", "detail": str(err)}

    @staticmethod
    def _parse_program_days(days_payload: dict[str, Any]) -> dict[int, list[int]]:
        if not isinstance(days_payload, dict) or not days_payload:
            raise WriteRefused("invalid_payload", reason="'days' must be a non-empty object")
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
        return parsed_days

    async def _diff_program_slots(
        self, circuit: str, prog: Program, parsed_days: dict[int, list[int]]
    ) -> tuple[list[tuple[SlotSpec, int]], int]:
        to_write: list[tuple[SlotSpec, int]] = []
        unchanged_count = 0
        for day_num, target_raws in sorted(parsed_days.items()):
            for slot_key, target_raw in zip(prog.slots[day_num], target_raws):
                slot_spec = self.slot_specs[slot_key]
                try:
                    cur_vals = await self._read_for_write(circuit, slot_spec.name)
                except EbusdError as err:
                    raise WriteRefused("read_failed", setting=slot_spec.key, reason=str(err)) from err
                if slot_spec.raw_of_values(cur_vals) == target_raw:
                    unchanged_count += 1
                else:
                    to_write.append((slot_spec, target_raw))
        return to_write, unchanged_count

    async def write_program(
        self,
        circuit: str,
        program_id: str,
        days_payload: Any,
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
        if prog is None or (circuit, program_id) in self.programs_left_out():
            existing = self.programs_state.get(circuit, {}).get(program_id)
            if existing and existing.get("shared_with"):
                return {**base, "status": "refused", "reason": "shared_with", "detail": f"stored on {existing['shared_with']}"}
            return {**base, "status": "refused", "reason": "read_only"}

        try:
            self.guard.check_level(is_installer=False)
            parsed_days = self._parse_program_days(days_payload)
            await self._refuse_module(circuit)
            to_write, unchanged_count = await self._diff_program_slots(circuit, prog, parsed_days)
            if not to_write:
                return {**base, "status": "unchanged", "slots_written": 0, "slots_unchanged": unchanged_count}

            self.guard.check_budget(len(to_write))
            for slot_spec, target_raw in to_write:
                self.guard.check_register(slot_spec.register_id, float(target_raw), 0.0, 65535.0, is_installer=False)

            written = 0
            unsure: str | None = None  # the slot sent and not confirmed
            try:
                for slot_spec, target_raw in to_write:
                    telegram = self._telegram_for(slot_spec, float(target_raw))
                    unsure = slot_spec.key
                    await self._counted(slot_spec.register_id,
                                        self.client.write_register(circuit, telegram, slot_spec.ebusd_source))
                    after_vals = await self._read_for_write(circuit, slot_spec.name)
                    if slot_spec.raw_of_values(after_vals) != target_raw:
                        return {
                            **base,
                            "status": "not_taken",
                            "slots_written": written,
                            "slots_unchanged": unchanged_count,
                            "failed_slot": slot_spec.name,
                        }
                    unsure = None
                    written += 1
            except EbusdError as err:
                return {
                    **base,
                    "status": "error",
                    "reason": "ebusd_error",
                    "detail": str(err),
                    "slots_written": written,
                    "slots_unchanged": unchanged_count,
                    "failed_slot": slot_spec.name,
                }
            finally:  # the week is not what is published: read in the next pass, if not before (`_handle_program_cmd`)
                self._read_again(prog_key, *((unsure,) if unsure else ()))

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

    def _report_slaves(self) -> list[report_core.Slave]:
        return [report_core.Slave(a.address, a.manufacturer, a.ident, a.software, a.hardware,
                                  tuple(report_core.circuit_of(f) for f in a.files))
                for a in (self.info.addresses.values() if self.info else ()) if a.role == "slave" and not a.own]

    def _report_versions(self) -> dict[str, Any]:
        return {"bridge": __version__, "addon": self.config.addon_version, "definitions": self.model.version,
                "definitions_set": self.config.definitions_set, "ebusd": self.info.version if self.info else None}

    async def _installation_report(self) -> dict[str, Any]:
        self.info = await self.client.info()
        slaves = self._report_slaves()
        ebusd = _ReportEbusd(self)
        definitions = report_core.parse_read_definitions(await ebusd.command("find -f"))
        slot = _paced()
        report = await report_core.collect(ebusd, slaves, definitions, slot)
        # the hypotheses of the definitions (4.0.0 and later): with the experimental reads, each of a device on this
        # bus read once after the list, for the owner to compare with the panel and send back; off, only how many
        if self.model.hypotheses:
            if self.model.experimental:
                report["hypotheses"] = await hypotheses.collect(
                    ebusd, self.model.hypotheses.values(), slaves, definitions, slot, self._report_versions())
            else:
                report["hypotheses"] = hypotheses.off(self.model.hypotheses.values(),
                                                      {c for s in slaves for c in s.circuits})
        return report

    def check_keys(self, items: Any) -> list[str]:
        """The messages of a field check (`check` of `bridge/config/set`): names of the loaded metadata, never bytes.
        ValueError for anything else, and for a message whose fields ebusd has otherwise."""
        if not isinstance(items, list) or not 1 <= len(items) <= check_core.MAX_MESSAGES:
            raise ValueError(f"check must be a list of 1 to {check_core.MAX_MESSAGES} \"<circuit>/<message>\"")
        keys = []
        for item in items:
            key = self.model.current_key(item) if isinstance(item, str) else None
            message = self.model.messages.get(key) if key else None
            hypothesis = self.model.hypotheses.get(item) if isinstance(item, str) else None
            if hypothesis is not None and not self.model.experimental:
                raise ValueError(f"{item}: a hypothesis, read with the experimental reads only")
            if hypothesis is None and (message is None or message.passive or message.key in self.mismatched):
                raise ValueError(f"{_echo(item)}: not a message read on request here")
            keys.append(message.key if message is not None else item)
        return keys

    async def field_check(self, keys: list[str]) -> dict[str, Any]:
        """Read the messages of a field check now, twice, with their bytes (check_core.py), at the pace of the
        installation report and like it in place of the reading loop."""
        async with self._report_lock:
            self.info = await self.client.info()
            ebusd = _ReportEbusd(self)
            definitions = report_core.parse_read_definitions(await ebusd.command("find -f"))

            async def pause() -> None:
                await asyncio.sleep(CHECK_PAUSE)

            entries = await check_core.collect(ebusd, keys, self._report_slaves(), definitions, _paced(), pause)
        return {"entries": entries, "versions": self._report_versions()}

    async def _refresh_messages(self, targets: list[Any]) -> tuple[list[str], list[dict[str, Any]]]:
        """Read each `<circuit>/<message>` in `targets` directly from the bus and update `self.states`. A slot of a weekly
        program or an entry of a fault memory is no value of the state: its program or fault memory is built again
        (`programs_state`, `faults_state`). A message the device sends by itself cannot be asked for (`read -f` of ebusd
        does not find it): what ebusd last heard is taken, as in the reading loop."""
        refreshed: list[str] = []
        not_refreshed: list[dict[str, Any]] = []
        parts: dict[str, list[str]] = {}  # `<circuit>/<program>` or `<circuit>/faults` -> what was read of it here
        for item in targets:
            if not isinstance(item, str) or "/" not in item:
                not_refreshed.append({"item": _echo(item), "reason": "invalid_payload",
                                      "detail": "expected \"<circuit>/<message>\""})
                continue
            key = self.model.current_key(item)
            msg = self.model.messages.get(key) if key else None
            if msg is None:
                not_refreshed.append({"item": item, "reason": "unknown_message",
                                      "detail": "not a message of the metadata"})
                continue
            circuit, msg_name = msg.circuit, msg.name
            part = None
            if msg.kind == "program_slot":
                if msg.group not in self._groups_by_circuit.get(circuit, {}) \
                        or (circuit, msg.group) in self.programs_left_out():
                    not_refreshed.append({"item": item, "reason": "read_failed",
                                          "detail": "a slot of a weekly program that is not published"})
                    continue
                part = f"{circuit}/{msg.group}"
            elif msg.family == "fault_history":
                part = f"{circuit}/faults"
            heard = self.config.max_age_for("passive") or 0
            try:
                raw = await self._with_fallbacks(
                    msg, (lambda c, n: self.client.read(c, n, max_age=heard)) if msg.passive else self.client.read_from_bus)
            except EbusdError as err:
                not_refreshed.append({"item": item, "reason": "read_failed", "detail": str(err)})
                continue
            valid, decoded = decode_message(msg, raw)
            if valid and self._refresh_held(msg, decoded):
                not_refreshed.append({"item": item, "reason": "read_failed",
                                      "detail": "the device is starting: its first values are not taken"})
            elif valid and part is not None:
                self._stale.discard(msg.key)
                self._written[part] += 1  # the reading loop may have read the former one, and be about to publish it
                parts.setdefault(part, []).append(msg.key)
            elif valid:
                self._stale.discard(msg.key)
                self._take_value(msg, raw, decoded)
                self.states[circuit]["_updated"] = _now_iso()
                refreshed.append(f"{circuit}/{msg_name}")
            else:
                not_refreshed.append({"item": item, "reason": "read_failed",
                                      "detail": "the device answered no valid value"})
        for part, keys in parts.items():
            circuit, name = part.split("/", 1)
            try:
                if name == "faults":
                    await self._poll_circuit_faults(circuit)
                else:
                    await self._poll_single_program(circuit, name, self._groups_by_circuit[circuit][name])
            except EbusdError as err:
                self.unread.add(part)  # the rest of it is read in the next passes
                not_refreshed += [{"item": key, "reason": "read_failed", "detail": str(err)} for key in keys]
            else:
                refreshed += keys
        return refreshed, not_refreshed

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

        if "boiler_writes_enabled" in payload:
            wanted = payload["boiler_writes_enabled"]
            if not isinstance(wanted, bool):
                return {**base, "status": "refused", "reason": "invalid_payload", "detail": "boiler_writes_enabled must be bool"}
            if wanted and not self.boiler_writes.on:
                return {**base, "status": "refused", "reason": "boiler_writes_disabled", "changed": changed,
                        "detail": "only the option boiler_writes_enabled and a start of the bridge turn the writes to the boilers on"}
            self.boiler_writes.switched_off = self.boiler_writes.switched_off or not wanted
            changed["boiler_writes_enabled"] = self.boiler_writes.on

        if "boiler_unblock" in payload:
            if payload["boiler_unblock"] is not True:
                return {**base, "status": "refused", "reason": "invalid_payload", "detail": "boiler_unblock must be true"}
            try:
                await self.boiler_writes.unblock()
            except WriteRefused as err:
                return {**base, "status": "refused", "reason": err.code, "detail": str(err), "changed": changed}
            changed["boiler_unblock"] = True

        not_refreshed: list[dict[str, Any]] = []
        if "refresh" in payload:
            targets = payload["refresh"]
            if isinstance(targets, str):
                targets = [targets]
            if not isinstance(targets, list):
                return {**base, "status": "refused", "reason": "invalid_payload", "detail": "refresh must be string or list"}
            changed["refreshed"], not_refreshed = await self._refresh_messages(targets)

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
                await self._counted(CLOCK_REGISTER,
                                    self.client.write_broadcast(telegram, lambda: self._now() <= deadline))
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
