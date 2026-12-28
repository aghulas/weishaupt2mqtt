"""Settings of a boiler automat (risk class `boiler` of the definitions): one value, written by one guarded sequence.

A boiler keeps its settings in one block of its EEPROM with a check byte; a block whose check byte does not fit may stop
the boiler with fault F51. So nothing here is a plain write:

1. refuse unless the switches are on, the value is confirmed against the one the user saw, and the burner is off in a
   status the boiler sent after the command;
2. read the setting, the whole block and its check byte, and refuse when they do not agree;
3. give ebusd one write (`50 04`, slot and value, to the master address of the automat), never a second one. ebusd itself
   repeats the same telegram on the bus when the boiler does not acknowledge it (three times with its default options, six
   when it is refused): the same value again, so the reads that follow judge it all the same;
4. read all of it again at once and after two minutes, and follow the status of the boiler meanwhile. Written means: the
   value is right, the check byte fits, no other byte changed, no status since the telegram showed a fault, and the
   boiler still sent one after the two minutes. Anything else blocks every boiler write, and names the value to set at
   the panel.

Memory is never written directly and nothing is repaired. The place of a setting comes from the metadata
(`write.stored`); the block and its check byte are those of an automat software, in `BLOCKS`: a software that is not
there is never written. The state is kept in a file, written to the disk before the telegram, and in a retained topic: a
bridge that stops between the telegram and the last read finds it at its next start and stays blocked. The file is the
one that counts (a broker saves its retained messages now and then only, and may deny a topic without saying so); the
topic is for the clients, and a second copy.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .ebusd import (
    CommandRefused, Definition, EbusdClient, EbusdError, EbusdInfo, EbusdInvalidArgument, EbusdLate, EbusdNoData,
    EbusdNotFound,
)
from .guard import WriteGuard, WriteRefused
from .model import Field, Message, Model

_LOGGER = logging.getLogger(__name__)
RISK = LEVEL = "boiler"  # the risk class of the metadata and the ebusd access level of the write line
STATE_TOPIC = "bridge/boiler_write"  # retained
MAX_PER_HOUR = 6
SETTLE = 120.0  # seconds between the telegram and the read that decides
STATUS_WAIT = 75.0  # the boiler sends its status every 30 s: two of them and a margin
STATUS_LOOK = 2.0  # seconds between two looks at the last status
WATCH = 5.0  # seconds between two looks during the two minutes; ebusd keeps the last status, one comes every 30 s
UNSEEN = 25.0  # seconds without a look that succeeds, after which a status may have come and been replaced by the next one
INVALID_SETTINGS = 51  # the fault number of settings that are not valid
STATUS_AGE = 40.0  # the oldest status a telegram may rely on, once it is its turn on the connection to ebusd
READ_TRIES, READ_PAUSE = 3, 5.0  # a read of the block that fails is tried again: reading changes nothing
NOT_SENT = (EbusdNotFound, EbusdInvalidArgument, CommandRefused)  # errors of a write that surely was not sent


@dataclass(frozen=True)
class Block:
    """The stored settings of one automat software: the messages that read them (name, first address, bytes), the bytes
    the check byte covers, and its address."""

    reads: tuple[tuple[str, int, int], ...]
    first: int
    last: int
    check: int
    hot_water: tuple[tuple[str, str], ...]  # messages and fields that are `on` during a hot-water charge


# By circuit, which ebusd loads by the software of the automat. ga315: WTC-A 03.15, at 08 only.
BLOCKS = {
    "ga315": Block((("InstallerParameters0", 0x17, 4), ("InstallerParameters", 0x1B, 12),
                    ("InstallerParameters2", 0x27, 12), ("InstallerParameters3", 0x33, 12)), 0x17, 0x3B, 0x3C,
                   (("AutomatDemandBits", "dhwdemand"), ("AutomatChangeoverValve", "changeovervalvedhw"))),
}


def check_byte(data: bytes) -> int:
    """The check byte of a block of settings (evidence of the definitions, `bc-parameter-block-check-byte`)."""
    value = 0
    for byte in data:
        value *= 2
        if value > 0xFF:
            value = (value - 0x100) ^ 0x21
        value ^= byte
    return 0xFF - value


def master_of(slave: str) -> str:
    """The master address of a slave address, both in hex."""
    return f"{(int(slave, 16) - 5) & 0xFF:02x}"


def fault_of(status: bytes) -> int | None:
    """The number of the fault a status shows, None without one. The phase is that number while the fault bit is set (seen
    with 33 on a 03.15). Without the bit a phase above 9 is no fault by itself; 51 is taken for one all the same, as nobody
    has seen how a boiler that locks with it says so."""
    return status[1] if status[2] & 0x80 or status[1] == INVALID_SETTINGS else None


@dataclass
class Watch:
    """What the status of the boiler said since the telegram: when the last one came as ebusd says it, and on the clock of
    the bridge the moment it came at the earliest; when the bridge last read a status, new or not; the first fault;
    and whether something may have been missed: none came for longer than STATUS_WAIT, or none could be read for longer
    than UNSEEN."""

    when: str
    heard: float
    seen: float
    fault: int | None = None
    lost: bool = False


@dataclass(frozen=True)
class BoilerSpec:
    """A setting of a boiler ebusd loaded the write line of."""

    message: Message
    field: Field
    slot: int
    address: int  # in the block
    shift: int
    bits: int
    minimum: float
    maximum: float
    step: float
    copy: tuple[str, str] | None  # message and field that read the value the automat works with

    @property
    def mask(self) -> int:
        return ((1 << self.bits) - 1) << self.shift

    @property
    def signed(self) -> bool:
        return self.field.type == "SCH"

    def raw(self, value: Any) -> int:
        """The byte of a requested value; WriteRefused when it is none."""
        names = {name.lower(): int(raw) for raw, name in (self.field.values or {}).items()}
        if names:
            if not isinstance(value, str) or value.lower() not in names:
                raise WriteRefused("invalid_payload", reason=f"expected one of {', '.join(names)}, got {value!r}")
            return names[value.lower()]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise WriteRefused("invalid_payload", reason=f"expected a number for {self.message.name}, got {value!r}")
        if not self.minimum <= value <= self.maximum:  # also refuses NaN
            raise WriteRefused("out_of_range", value=value, minimum=self.minimum, maximum=self.maximum)
        steps = (value - self.minimum) / self.step
        if abs(steps - round(steps)) > 1e-6:
            raise WriteRefused("invalid_step", value=value, step=self.step, minimum=self.minimum)
        raw = round(value * (self.field.divisor or 1)) & 0xFF
        if abs(self.value(raw) - value) > 1e-6:  # a step finer than the register: not the value that was confirmed
            raise WriteRefused("invalid_step", value=value, step=self.step, minimum=self.minimum)
        return raw

    def value(self, raw: int) -> Any:
        if self.field.values:
            return self.field.values.get(str(raw), raw)
        number = raw - 0x100 if self.signed and raw > 0x7F else raw
        divisor = self.field.divisor or 1
        return number if divisor == 1 else number / divisor

    def stored(self, block: dict[int, int]) -> int:
        """The value in the block, as the byte the slot would show (of a signed part of a byte: its bits only)."""
        return (block[self.address] & self.mask) >> self.shift

    def same(self, raw: int, block: dict[int, int]) -> bool:
        return self.stored(block) == raw & ((1 << self.bits) - 1)


def _fits_in(bits: int, field: Field, minimum: float | None, maximum: float | None) -> bool:
    """Whether every value that may be asked for has a place in `bits` bits. A list on a signed field never has."""
    if field.values:
        return field.type != "SCH" and all(raw.isdigit() and int(raw) < 1 << bits for raw in field.values)
    low, high = (-(1 << bits - 1), (1 << bits - 1) - 1) if field.type == "SCH" else (0, (1 << bits) - 1)
    return all(low <= bound * (field.divisor or 1) <= high for bound in (minimum, maximum) if bound is not None)


def boiler_specs(model: Model, loaded: dict[str, list[Definition]]) -> dict[str, BoilerSpec]:
    """The settings of a boiler that can be written: those of risk class boiler, on an automat of `BLOCKS`, with a place in
    the block and a range, whose write line ebusd loaded as expected. ebusd lists that line only when it is granted
    the level boiler."""
    specs = {}
    for key, message in model.messages.items():
        write, block = message.write, BLOCKS.get(message.circuit)
        if write is None or write.risk != RISK or block is None:
            continue
        reason = ""
        fields = [f for f in message.fields if not f.type.startswith("IGN")]
        stored = write.stored or {}
        line = next((d for d in loaded.get(message.circuit, []) if d.name == message.name and d.direction == "w"), None)
        if line is None:
            continue  # the level boiler is not granted
        address, shift, bits = stored.get("address"), stored.get("shift", 0), stored.get("bits", 8)
        if write.level != LEVEL or write.source != "31":
            reason = "level or source"
        elif len(fields) != 1 or fields[0].type not in ("UCH", "SCH") or (fields[0].divisor or 1) < 1:
            reason = "not one byte"
        elif not isinstance(address, int) or not block.first <= address <= block.last or not (
                0 <= shift and 1 <= bits and shift + bits <= 8):
            reason = "no place in the block"
        elif not fields[0].values and (write.minimum is None or write.maximum is None):
            reason = "no range"
        elif not _fits_in(bits, fields[0], write.minimum, write.maximum):
            reason = "a range or a list beyond its bits"
        elif line.pbsb.lower() != "5004" or line.zz.lower() != master_of(message.address) or len(line.id) != 2:
            reason = "ebusd loaded another write line"
        if reason:
            _LOGGER.warning("%s is not writable: %s", key, reason)
            continue
        assert line is not None and isinstance(address, int)
        copy = (stored["copy"], stored["copy_field"]) if "copy" in stored and "copy_field" in stored else None
        specs[key] = BoilerSpec(message, fields[0], int(line.id, 16), address, shift, bits,
                                float(write.minimum or 0), float(write.maximum or 0), float(write.step or 1), copy)
    return specs


@dataclass(frozen=True)
class Snapshot:
    """What the automat holds: the slot of the setting and the block with its check byte, by address."""

    slot: int
    block: dict[int, int]

    def fits(self, block: Block) -> bool:
        return self.block[block.check] == check_byte(bytes(self.block[a] for a in range(block.first, block.last + 1)))

    def others(self, block: Block, spec: BoilerSpec, before: Snapshot) -> list[str]:
        """The addresses of the covered bytes that changed besides the setting itself."""
        return [f"{a:02x}" for a in range(block.first, block.last + 1)
                if (self.block[a] ^ before.block[a]) & (~spec.mask if a == spec.address else 0xFF)]

    def unchanged(self, block: Block, before: Snapshot) -> bool:
        return self.slot == before.slot and all(
            self.block[a] == before.block[a] for a in (*range(block.first, block.last + 1), block.check))


class Host(Protocol):
    """What the sequence needs of the engine."""

    client: EbusdClient
    model: Model
    guard: WriteGuard
    own_address: str | None
    info: EbusdInfo | None
    present_circuits: list[str]
    states: dict[str, dict[str, Any]]


async def _no_broker(*_: Any) -> None:
    raise ConnectionError("not connected to the broker")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class BoilerWrites:
    """The one writer of boiler settings. `enabled` is the option; `switched_off` the switch of a running bridge, which
    can only take the permission away."""

    def __init__(self, host: Host, enabled: bool, state_file: Path, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.host, self.enabled, self._sleep, self._clock = host, enabled, sleep, clock
        self.state_file = state_file
        self.switched_off = False
        self.specs: dict[str, BoilerSpec] = {}
        self._warned = False  # the start says once what was not seen on a real boiler
        self.blocked: dict[str, Any] | None = None  # why, and what to restore
        self.running: dict[str, Any] | None = None  # the write under way
        self.last: dict[str, Any] | None = None  # the last result
        self.task: asyncio.Task[None] | None = None
        # set by the bridge at each connection to the broker: a write outlives the connection it was asked on
        self.publish_state: Callable[[dict[str, Any]], Awaitable[None]] = _no_broker
        self.publish_result: Callable[[str, dict[str, Any]], Awaitable[None]] = _no_broker
        self._unblocked = False  # by the user, in this run
        self.published = False  # the retained topic holds a state of this run, not of an earlier one
        self.state_readable = True  # the broker let the bridge subscribe to the retained topic
        self.run_id = secrets.token_hex(8)  # in every state: one of this run that comes back says nothing new
        self._on_bus = False  # the telegram of the write under way may have gone out
        self._unblocking = asyncio.Lock()
        self._sent_at = ""  # when the status it relied on came
        self._announced = False  # the write under way was given to the file and the broker
        self._idle_seen = 0.0  # when the status that lets a write go was the last one at the earliest
        self._sent: deque[float] = deque()
        if enabled:
            self._load()

    def _load(self) -> None:
        """What an earlier run left on the disk; what cannot be read blocks."""
        try:
            text = self.state_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, ValueError) as err:
            _LOGGER.error("The state of the boiler writes cannot be read: %s", err)
            text = ""
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        self._take(payload)

    def _save(self) -> None:
        """The state on the disk before this returns, whole or not at all. OSError when it cannot be."""
        new = self.state_file.with_name(self.state_file.name + ".new")
        with open(new, "w", encoding="utf-8") as file:
            json.dump(self.state(), file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(new, self.state_file)
        folder = os.open(self.state_file.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    @property
    def on(self) -> bool:
        return self.enabled and not self.switched_off

    def state(self) -> dict[str, Any]:
        """The payload of `STATE_TOPIC`."""
        under_way = self.running if self._announced else None  # before that, nothing is sent and it may be refused
        return {"state": "blocked" if self.blocked else "writing" if under_way else "idle",
                "write": self.blocked or under_way, "last": self.last, "timestamp": _now(), "run": self.run_id}

    @property
    def has_state(self) -> bool:
        """Whether this run has something to say in `STATE_TOPIC`. Before, it would cover what an earlier run left."""
        return bool(self.blocked or self._unblocked or self.last or (self.running and self._announced))

    def take_specs(self, specs: dict[str, BoilerSpec]) -> None:
        """The settings that can be written. What was not seen on a real boiler is said once in the log."""
        unseen = sorted(k for k, s in specs.items() if s.message.write and "check-byte" in s.message.write.open)
        if unseen and not self._warned:
            self._warned = True
            _LOGGER.warning("The option boiler_writes_enabled is on (%s). Whether the boiler renews the check byte of its stored settings after "
                            "such a write was not seen on a real one: it may lock with fault 51. Note its settings first, "
                            "and stay at the boiler", ", ".join(unseen))
        self.specs = specs

    def take_retained(self, payload: Any) -> bool:
        """The state an earlier run left in the broker: a block goes to the file too. Returns whether it blocked this run."""
        if not self._take(payload):
            return False
        if self.enabled:
            try:
                self._save()
            except OSError:
                _LOGGER.exception("The block of the boiler writes was not saved: it is in the broker only")
        return True

    def _take(self, payload: Any) -> bool:
        """A write that was not finished, or a block, blocks this run. Returns whether it did."""
        if self.published or self.blocked is not None:
            return False  # what the broker holds is of this run
        if isinstance(payload, dict) and payload.get("run") == self.run_id:
            return False  # delivered, though the broker's answer to it was lost
        state = payload.get("state") if isinstance(payload, dict) else None
        if state == "idle":
            return False  # anything else, also what cannot be understood, blocks
        write = payload.get("write") if isinstance(payload, dict) else None
        self.blocked = {**(write if isinstance(write, dict) else {}),
                        "reason": "interrupted" if state == "writing" else "blocked_before"}
        _LOGGER.error("Boiler writes are blocked: an earlier write was not confirmed: %s", self.blocked)
        return True

    # ---- the reads --------------------------------------------------------------------------------------------------

    async def _bytes(self, circuit: str, name: str, command: str, size: int) -> bytes:
        """The data bytes a message is answered with, asked of the device now. `command`: service and data of its request."""
        await self.host.client.read_from_bus(circuit, name)
        sent, answer = await self.host.client.last_bytes(circuit, name)
        address = self.host.model.messages[f"{circuit}/{name}"].address.lower()
        if not sent[2:].startswith(address + command) or len(answer) != size + 1 or answer[0] != size:
            raise EbusdError(f"{circuit}/{name}: unexpected telegram {sent} / {answer.hex()}")
        return answer[1:]

    async def _snapshot(self, spec: BoilerSpec, watch: Watch | None = None) -> Snapshot:
        """`watch`: the status is looked at after each read, as the reads may take long on a busy bus."""
        circuit = spec.message.circuit
        slot = await self._bytes(circuit, spec.message.name, f"500301{spec.slot:02x}", 6)
        if watch is not None:
            await self._look(circuit, watch)
        held: dict[int, int] = {}
        for name, first, count in BLOCKS[circuit].reads:
            data = await self._memory(circuit, name, first, count)
            held.update(enumerate(data, first))
            if watch is not None:
                await self._look(circuit, watch)
        return Snapshot(slot[1], held)

    async def _memory(self, circuit: str, name: str, first: int, count: int) -> bytes:
        await self.host.client.read_from_bus(circuit, name)
        sent, answer = await self.host.client.last_bytes(circuit, name)
        address = self.host.model.messages[f"{circuit}/{name}"].address.lower()
        # 50 00, three bytes: check byte, count - 1 and area 2 (EEPROM), first address
        if (sent[2:10] != f"{address}500003" or sent[12:] != f"{count - 1:x}2{first:02x}"
                or len(answer) != count + 2 or answer[0] != count + 1):
            raise EbusdError(f"{circuit}/{name}: unexpected telegram {sent} / {answer.hex()}")
        return answer[2:]

    async def _snapshot_again(self, spec: BoilerSpec, watch: Watch) -> Snapshot | None:
        """A snapshot after the telegram went out; None when it cannot be read."""
        for left in range(READ_TRIES - 1, -1, -1):
            try:
                return await self._snapshot(spec, watch)
            except EbusdError as err:
                _LOGGER.warning("Boiler settings not read after a write: %s", err)
            await self._look(spec.message.circuit, watch)
            if left:
                await self._sleep(READ_PAUSE)
        return None

    async def _status(self, circuit: str) -> tuple[str, bytes]:
        """When ebusd last received the status of the boiler, and its data bytes."""
        when, sent = await self.host.client.last_status(circuit)
        return when, self._status_bytes(circuit, sent)

    @staticmethod
    def _status_bytes(circuit: str, sent: str) -> bytes:
        raw = bytes.fromhex(sent)
        if raw[:4] != b"\xf1\xfe\x50\x0a" or len(raw) < 10 or len(raw) != 5 + raw[4]:
            raise EbusdError(f"{circuit}/Status: unexpected telegram {sent}")
        return raw[5:]

    @staticmethod
    def _refuse_busy(status: bytes) -> None:
        """Only an automat in phase 0 (burner off), without flame, gas valve or fault bit, and without load, is written."""
        phase, bits, load = status[1], status[2], status[4]
        if fault_of(status) is not None:
            raise WriteRefused("boiler_fault")
        if phase or bits & 0x38 or load:
            raise WriteRefused("boiler_busy")

    async def _look(self, circuit: str, watch: Watch) -> str | None:
        """When the last status came, None when it cannot be read. Keeps the first fault one shows, and whether the
        boiler was not heard, or not looked at, for too long: what it said meanwhile is not known. The time between two
        statuses is taken at its longest: from the last look that did not show the earlier one yet to now."""
        began, when = self._clock(), None
        try:
            when, status = await self._status(circuit)
        except EbusdError as err:
            _LOGGER.debug("No status of %s: %s", circuit, err)
        now = self._clock()
        watch.lost = watch.lost or now - watch.heard > STATUS_WAIT or now - watch.seen > UNSEEN
        if when is not None:
            if watch.fault is None:  # whatever its time says: two statuses may come within one second
                watch.fault = fault_of(status)
            if when != watch.when:
                watch.when, watch.heard = when, watch.seen
            watch.seen = began
        return when

    async def _settle(self, circuit: str, watch: Watch) -> str | None:
        """The two minutes before the read that decides, with an eye on the status: a fault may come and go. When the last
        one came, as read at their end."""
        until, when = self._clock() + SETTLE, None
        while (left := until - self._clock()) > 0:
            await self._sleep(min(WATCH, left))
            when = await self._look(circuit, watch)
        return when

    async def _still_heard(self, circuit: str, watch: Watch, known: str | None) -> bool:
        """Whether the boiler sends another status than the `known` one, the last of the two minutes. When that could not be
        read, the first one read here takes its place: it may be older."""
        until = self._clock() + STATUS_WAIT
        while self._clock() < until:
            when = await self._look(circuit, watch)
            if known is None:
                known = when
            elif when is not None and when != known:
                return True
            await self._sleep(STATUS_LOOK)
        return False

    async def _wait_for_idle(self, circuit: str) -> None:
        self._refuse_busy(await self._new_status(circuit))

    async def _new_status(self, circuit: str) -> bytes:
        """Wait for a status received after the command. Its time is only compared with the one before: ebusd's host may
        have another clock."""
        async def look() -> tuple[str, bytes]:
            try:
                return await self._status(circuit)
            except (EbusdNotFound, EbusdNoData):
                return "", b""  # none received since ebusd started

        try:
            before, _ = await look()
            until = self._clock() + STATUS_WAIT
            while self._clock() < until:
                looked = self._clock()
                await self._sleep(STATUS_LOOK)
                when, status = await look()
                if status and when != before:
                    self._idle_seen = looked
                    return status
        except EbusdError as err:
            raise WriteRefused("boiler_status_unknown", reason=str(err)) from err
        raise WriteRefused("boiler_status_unknown", reason="no new status of the boiler")

    def _ready(self, spec: BoilerSpec) -> Callable[[str, str], None]:
        """The last look, once the connection to ebusd is this write's: raises when nothing may be sent any more."""
        def ready(when: str, sent: str) -> None:
            self._check_open()
            try:
                self._refuse_busy(self._status_bytes(spec.message.circuit, sent))
            except EbusdError as err:
                raise WriteRefused("boiler_status_unknown", reason=str(err)) from err
            if self._clock() - self._idle_seen > STATUS_AGE:
                raise WriteRefused("boiler_status_unknown", reason=f"its last status, of {when}, is too old")
            self._on_bus = True
            self._sent_at = when
            self._sent.append(self._clock())
            self.host.guard.record(f"{spec.message.circuit}/slot{spec.slot:02x}")
        return ready

    async def _shown(self, circuit: str, name: str, field: str) -> str:
        """A field of a message, asked of the device now, as ebusd shows it."""
        message = self.host.model.messages.get(f"{circuit}/{name}")
        values = await self.host.client.read_from_bus(circuit, name)
        fields = [f.name for f in message.fields if not f.type.startswith("IGN")] if message else []
        if field not in fields or len(values) <= fields.index(field):
            raise EbusdError(f"{circuit}/{name}: no field {field}")
        return values[fields.index(field)]

    async def _refuse_hot_water(self, circuit: str) -> None:
        """During a hot-water charge the burner may be off for a moment only."""
        for name, field in BLOCKS[circuit].hot_water:
            try:
                shown = await self._shown(circuit, name, field)
            except EbusdError as err:
                raise WriteRefused("boiler_status_unknown", reason=str(err)) from err
            if shown == "on":
                raise WriteRefused("boiler_dhw")
            if shown != "off":
                raise WriteRefused("boiler_status_unknown", reason=f"{circuit}/{name}: {shown}")

    def _refuse_manager(self) -> None:
        """Beside a system manager the status on the bus is the manager's, and may be read as the boiler's."""
        info = self.host.info
        if info is not None and info.slave("15") is not None and "wrsol" not in self.host.present_circuits:
            raise WriteRefused("boiler_status_unknown", reason="a system manager gives the status on this bus")

    # ---- the sequence -----------------------------------------------------------------------------------------------

    def _check_open(self) -> None:
        self.host.guard.check_level(is_installer=True)
        if not self.on:
            raise WriteRefused("boiler_writes_disabled")
        if self.blocked is not None:
            raise WriteRefused("boiler_writes_blocked")
        if not self.state_readable or not self.state_file.parent.is_dir():
            raise WriteRefused("boiler_state_unreadable")
        now = self._clock()
        while self._sent and now - self._sent[0] > 3600.0:
            self._sent.popleft()
        if len(self._sent) >= MAX_PER_HOUR:
            raise WriteRefused("rate_limit", limit=MAX_PER_HOUR)
        self.host.guard.check_budget()

    def request(self, circuit: str, payload: dict[str, Any]) -> tuple[BoilerSpec, int, int] | dict[str, Any]:
        """Check a command without any traffic. The spec with the bytes expected and requested, or a result to give."""
        base = self.base(circuit, payload)
        try:
            unknown = set(payload) - {"setting", "value", "expected", "confirm", "correlation_id"}
            if unknown or not isinstance(payload.get("setting"), str) or "value" not in payload:
                raise WriteRefused("invalid_payload", reason="setting, value, expected and confirm, nothing else")
            self._check_open()
            self._refuse_manager()
            if self.running is not None:
                raise WriteRefused("boiler_write_running")
            spec = self.specs.get(f"{circuit}/{payload['setting']}")
            if spec is None:
                raise WriteRefused("read_only", setting=f"{circuit}/{payload['setting']}")
            if self.host.own_address != "31":
                raise WriteRefused("source_not_own", setting=spec.message.key, own=self.host.own_address)
            requested = spec.raw(payload["value"])
            if payload.get("confirm") is not True or "expected" not in payload:
                return {**base, "status": "confirmation_required", "reason": "boiler_setting_requires_confirm",
                        "current": self.host.states.get(circuit, {}).get(spec.message.name), **self.offer(spec)}
            return spec, spec.raw(payload["expected"]), requested
        except WriteRefused as err:
            return self._refused(base, err)

    @staticmethod
    def offer(spec: BoilerSpec) -> dict[str, Any]:
        """What a client shows before it asks: the range or the choices, and the settings that bound it further."""
        write = spec.message.write
        assert write is not None
        out: dict[str, Any] = {"unit": spec.field.unit}
        if spec.field.values:
            out["values"] = [spec.field.values[raw] for raw in sorted(spec.field.values, key=int)]
        else:
            out.update(min=spec.minimum, max=spec.maximum, step=spec.step)
        return {**out, **{k: v for k, v in (("above", write.above), ("below", write.below)) if v}}

    @staticmethod
    def base(circuit: str, payload: dict[str, Any]) -> dict[str, Any]:
        def shown(value: Any) -> Any:
            # a lone surrogate is valid JSON, and cannot be written to the file nor to the broker
            return value if isinstance(value, (int, float)) else str(value)[:64].encode(errors="replace").decode()

        cid = payload.get("correlation_id")
        return {"timestamp": _now(), "correlation_id": None if cid is None else shown(cid), "kind": "boiler_setting",
                "circuit": circuit, "target": shown(payload.get("setting")), "requested": shown(payload.get("value"))}

    @staticmethod
    def _refused(base: dict[str, Any], err: WriteRefused) -> dict[str, Any]:
        return {**base, "status": "refused", "reason": err.code, "detail": str(err)}

    async def _refuse_linked(self, spec: BoilerSpec, requested: int) -> None:
        """Refuse a value beyond the setting that bounds it (`below`, `above`), as the automat holds that one now."""
        write = spec.message.write
        assert write is not None
        if spec.field.values:
            return
        value = spec.value(requested)
        for name, sign in ((write.above, 1), (write.below, -1)):
            if not name:
                continue
            try:
                bound = float((await self.host.client.read_from_bus(spec.message.circuit, name))[0])
            except (EbusdError, ValueError, IndexError) as err:
                raise WriteRefused("linked_unknown", other=f"{spec.message.circuit}/{name}") from err
            if not (value - bound) * sign >= 0:
                raise WriteRefused("linked_bound", value=value, minimum=bound if sign > 0 else spec.minimum,
                                   maximum=bound if sign < 0 else spec.maximum)

    async def run(self, circuit: str, payload: dict[str, Any]) -> None:
        """A write asked by a command: says that it began, does it, gives the result."""
        await self._tell(circuit, {**self.base(circuit, payload), "status": "in_progress"})
        await self._tell(circuit, await self.write(circuit, payload))

    async def _tell(self, circuit: str, result: dict[str, Any]) -> None:
        try:
            await self.publish_result(circuit, result)
        except Exception:  # noqa: BLE001 - the retained state holds the last result: the next connection publishes it
            _LOGGER.warning("The result of a boiler write was not published: %s", result)

    async def write(self, circuit: str, payload: dict[str, Any]) -> dict[str, Any]:
        """The whole sequence, some three minutes. Nothing is sent before the broker has the state in the retained topic.
        Returns the result."""
        base = self.base(circuit, payload)
        checked = self.request(circuit, payload)
        if isinstance(checked, dict):
            return checked
        spec, expected, requested = checked
        self.running = {"circuit": circuit, "setting": spec.message.name, "label": spec.message.label,
                        "before": spec.value(expected), "requested": spec.value(requested), "since": _now(),
                        "correlation_id": base["correlation_id"]}
        self._on_bus = self._announced = False
        try:
            result = await self._sequence(spec, expected, requested, base)
        except WriteRefused as err:
            result = self._refused(base, err)
        except Exception as err:  # noqa: BLE001 - an error of the bridge or of the broker, never one of ebusd
            _LOGGER.exception("A boiler write failed")
            detail = f"{type(err).__name__}: {err}"
            result = {**base, "before": spec.value(expected), "status": "error", "reason": "not_sent", "detail": detail}
            if self._on_bus:
                result = self._block({**result, "detail": detail}, spec, "internal_error")
        except asyncio.CancelledError:
            # The bridge stops. The retained state still says "writing" once it was published: the next run is blocked.
            _LOGGER.error("A boiler write was cut short: %s", self.running)
            raise
        self.running = None
        if not self._announced:
            return result  # nothing was sent: what the file and the broker hold is still what counts
        self.last = result
        try:
            self._save()
        except (OSError, ValueError):  # the file says "writing": the next start is blocked
            _LOGGER.exception("The state of the boiler writes was not saved")
        try:
            await self.publish_state(self.state())
            self.published = True
        except Exception:  # noqa: BLE001 - the write is over; the next connection publishes the state again
            _LOGGER.warning("The state of the boiler writes was not published")
        return result

    async def _sequence(self, spec: BoilerSpec, expected: int, requested: int,
                        base: dict[str, Any]) -> dict[str, Any]:
        circuit, client = spec.message.circuit, self.host.client
        block = BLOCKS[circuit]
        await self._wait_for_idle(circuit)
        await self._refuse_hot_water(circuit)
        try:
            before = await self._snapshot(spec)
        except EbusdError as err:
            raise WriteRefused("read_failed", setting=spec.message.key, reason=str(err)) from err
        if not before.fits(block):
            raise WriteRefused("boiler_check_byte")
        if not spec.same(before.slot, before.block):
            raise WriteRefused("boiler_store_differs", setting=spec.message.key)
        shown = {"before": spec.value(before.slot)}
        self.host.states.setdefault(circuit, {})[spec.message.name] = shown["before"]
        if before.slot != expected:
            refusal = WriteRefused("value_changed", setting=spec.message.key, current=shown["before"])
            return {**self._refused(base, refusal), "current": shown["before"]}
        if requested == before.slot:
            return {**base, **shown, "status": "unchanged", "after": shown["before"]}
        await self._refuse_linked(spec, requested)
        await self._refuse_hot_water(circuit)  # again: a charge may have begun during the reads
        self._check_open()  # an earlier run's state may have arrived: it must not be covered
        self._announced = True
        self._save()  # an error here or on the next line ends the command: nothing was sent
        await self.publish_state(self.state())
        self.published = True

        sent_with = None
        _LOGGER.warning("Boiler write: %s from %s to %s", spec.message.key, shown["before"], spec.value(requested))
        try:
            await client.write_slot(circuit, f"{master_of(spec.message.address)}500402{spec.slot:02x}{requested:02x}",
                                    self._ready(spec))
        except EbusdLate as err:
            raise WriteRefused("boiler_status_unknown", reason=str(err)) from err
        except NOT_SENT as err:
            self._on_bus = False
            return {**base, **shown, "status": "error", "reason": "not_sent", "detail": str(err)}
        except EbusdError as err:
            if not self._on_bus:  # no connection to ebusd
                return {**base, **shown, "status": "error", "reason": "not_sent", "detail": str(err)}
            # it may have reached the boiler all the same: the reads tell
            sent_with = str(err)

        given = self._sent[-1]  # when the telegram was given to ebusd
        watch = Watch(self._sent_at, heard=given, seen=given)
        at_once = await self._snapshot_again(spec, watch)
        known = await self._settle(circuit, watch)
        after = await self._snapshot_again(spec, watch)
        result = {**base, **shown, **({"bus_error": sent_with} if sent_with else {})}
        result = self._verdict(spec, requested, before, at_once, after, result)
        if result["status"] != "doubtful":  # the stored settings are right, or as before: the boiler has to be well too
            heard = await self._still_heard(circuit, watch, known)
            if watch.fault is not None or watch.lost or not heard:
                result = {**result, "status": "doubtful",
                          "reason": "status_lost" if watch.fault is None else "fault_after_write"}
        if watch.fault is not None:
            result["fault"] = watch.fault
        if result["status"] == "doubtful":
            return self._block(result, spec, result["reason"])
        if result["status"] == "ok":
            result["applied"] = await self._applied(spec, requested)
        return result

    def _verdict(self, spec: BoilerSpec, requested: int, before: Snapshot, at_once: Snapshot | None,
                 after: Snapshot | None, result: dict[str, Any]) -> dict[str, Any]:
        """What the stored settings say: `ok`, `not_taken`, or `doubtful` with its reason."""
        circuit, block = spec.message.circuit, BLOCKS[spec.message.circuit]
        if after is None:
            return {**result, "status": "doubtful", "reason": "not_read_back"}
        result["after"] = spec.value(after.slot)
        self.host.states.setdefault(circuit, {})[spec.message.name] = result["after"]
        if after.unchanged(block, before) and (at_once is None or at_once.unchanged(block, before)):
            return {**result, "status": "not_taken"}
        others = after.others(block, spec, before)
        if others:
            return {**result, "status": "doubtful", "reason": "other_bytes_changed", "changed": others}
        if not after.fits(block):
            return {**result, "status": "doubtful", "reason": "check_byte_wrong"}
        if after.slot != requested or not spec.same(requested, after.block):
            return {**result, "status": "doubtful", "reason": "value_wrong"}
        return {**result, "status": "ok"}

    async def _applied(self, spec: BoilerSpec, requested: int) -> bool | None:
        """Whether the automat works with the value; None when that cannot be read. For the user, not for the verdict."""
        if spec.copy is None:
            return None
        try:
            return float(await self._shown(spec.message.circuit, *spec.copy)) == float(spec.value(requested))
        except (EbusdError, ValueError):
            return None

    def _block(self, result: dict[str, Any], spec: BoilerSpec, reason: str) -> dict[str, Any]:
        restore = {"setting": spec.message.name, "label": spec.message.label, "value": result["before"]}
        fault = {"fault": result["fault"]} if "fault" in result else {}
        self.blocked = {**(self.running or {}), "reason": reason, **fault, "restore": restore}
        _LOGGER.error("Boiler writes are blocked (%s). Set %s to %s at the panel of the boiler", reason,
                      spec.message.label.get("en", spec.message.name), result["before"])
        return {**result, "status": "doubtful", "reason": reason, "restore": restore}

    async def unblock(self) -> None:
        """Take the block away, on the user's command, once a new status shows no fault, every setting written here is the one
        stored, and the check byte fits. Whether the value is the one to restore is for the user to say: another may be
        wanted. A second command waits for the first."""
        async with self._unblocking:
            await self._unblock()

    async def _unblock(self) -> None:
        if self.running is not None:
            raise WriteRefused("boiler_write_running")
        if self.blocked is None:
            return
        if not self.specs:
            raise WriteRefused("read_failed", setting="boiler settings", reason="no boiler setting can be written here")
        for circuit in sorted({spec.message.circuit for spec in self.specs.values()}):
            if fault_of(await self._new_status(circuit)) is not None:
                raise WriteRefused("boiler_fault")
        for key, spec in self.specs.items():
            try:
                now = await self._snapshot(spec)
            except EbusdError as err:
                raise WriteRefused("read_failed", setting=key, reason=str(err)) from err
            if not now.fits(BLOCKS[spec.message.circuit]):
                raise WriteRefused("boiler_check_byte")
            if not spec.same(now.slot, now.block):
                raise WriteRefused("boiler_store_differs", setting=key)
            self.host.states.setdefault(spec.message.circuit, {})[spec.message.name] = spec.value(now.slot)
        for circuit in sorted({spec.message.circuit for spec in self.specs.values()}):  # it may have changed during the reads
            try:
                _, status = await self._status(circuit)
            except EbusdError as err:
                raise WriteRefused("boiler_status_unknown", reason=str(err)) from err
            if fault_of(status) is not None:
                raise WriteRefused("boiler_fault")
        blocked, self.blocked = self.blocked, None
        try:
            self._save()
        except OSError as err:
            self.blocked = blocked
            try:
                self._save()  # the file may say "idle" already
            except OSError:
                _LOGGER.exception("The state of the boiler writes was not saved")
            raise WriteRefused("boiler_state_unreadable") from err
        self._unblocked = True
