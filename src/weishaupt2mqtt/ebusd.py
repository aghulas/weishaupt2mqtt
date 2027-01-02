"""Client of the ebusd TCP command port, without Home Assistant dependencies.

Generic: nothing here knows a manufacturer. It sends the three commands that read (`info`, `find`, `read`), and
one narrow form of `write`: a register write given as bytes and checked by ebusd against a write definition it
loaded (`write [-s QQ] -c <circuit> -h <ZZ PB SB NN data>`, see `REGISTER_WRITE`). Every other command is refused
before anything is sent: no `write` by name, no `-def`, no other length or command bytes, and `hex` only through
`report_hex`, for a read of the installation report's fixed list (`report_core.allowed`). One connection per command,
one command at a time.

Formats as answered by ebusd 26.1 (recorded in tests/data/ebusd-golden.json):

- `info`: `version: ebusd 26.1…`, `signal: acquired`, then one line per address, for example
  `address 08: slave #11, scanned "MF=Kromschroeder;ID=W;SW=1104;HW=0102", loaded "kromschroeder/08.w.bc1.csv"`;
- `find -f -c <circuit>`: the definitions as CSV, `type,circuit,name,comment,qq,zz,pbsb,id` followed by six columns
  per field (`name,part,type,divisor/values,unit,comment`);
- `read -m <age> -c <circuit> <name>`: the values of all fields but the ignored ones, separated by `;`;
- `write -c <circuit> -h <bytes>`: ebusd looks for a loaded write definition whose bytes match (with the run-time
  checksum of the fork, john30/ebusd#1825: the checksum byte too), refuses the command when none matches
  (`ERR: element not found`) or when it belongs to another circuit (`ERR: invalid argument`), and otherwise sends
  the telegram and answers the bytes of the acknowledgement (`00`);
- an error is a line starting with `ERR: `;
- a blank line ends every answer, also one after which ebusd closes the connection. Only the `ERR: shutdown` of an
  ebusd that stops has none: it did not carry out the command.
"""
from __future__ import annotations

import asyncio
import csv
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from . import report_core

DEFAULT_PORT = 8888
PROBE_CIRCUIT = "weishaupt-probe"  # a circuit name no definition uses
READ_VERBS = frozenset({"info", "find", "read"})
# Options of `read` that send something else than the read of a loaded definition: a raw telegram (-h), a
# definition given on the command line (-def), another source or destination address (-s, -d), input data (-i).
FORBIDDEN_READ_OPTIONS = frozenset({"-h", "-def", "-s", "-d", "-i"})
# The only write: one 16-bit register (command 50 23, five data bytes: checksum, address, sub-address, value low,
# value high), from the address of the vendor service tool (ff) or ebusd's own, matched by ebusd to a write
# definition of the named circuit.
REGISTER_WRITE = re.compile(r"^write (?:-s ff )?-c [a-z0-9_-]+ -h [0-9a-f]{2}502305[0-9a-f]{10}$")
# The one broadcast: the date and time (fe 07 00, nine data bytes), from ebusd's own address, matched by ebusd to the
# write definition of the circuit `Broadcast` (ebusd compares the circuit name as written).
CLOCK_WRITE = re.compile(r"^write -c Broadcast -h fe070009[0-9a-f]{18}$")

# The one write to a boiler automat: a display slot (50 04, slot and value), from ebusd's own address to a master address,
# matched by ebusd to a write definition of the circuit. Sent only by `write_slot`, for the sequence of `boiler_writes`.
SLOT_WRITE = re.compile(r"^write -c [a-z0-9_]+ -h [0-9a-f]{2}500402[0-9a-f]{4}$")
# The write of a setting of a WTC-GB in its EEPROM (50 01): in one telegram the byte of the setting and the check byte of its
# block, from the address of the vendor service tool to a master address. Sent only by `write_memory`, for the same sequence.
MEMORY_WRITE = re.compile(r"^write -s ff -c bc[0-9]+ -h [0-9a-f]{2}500107([0-9a-f]{2})(02([0-9a-f]{2})[0-9a-f]{2}0251[0-9a-f]{2})$")
# The bytes that may be written there, with the bits that are a setting: P31, P30, P32, P18, P20, P70, P44, P45, P49, P48, P41 and
# P40, P51, P50, P46, P42, P43 and P47, P34, P16 and P17, P14 and P13, P15, P23, P36, A14,
# P37, A33, P38 (evidence of the definitions, `bc-installer-parameters` and `bc-packed-parameters`). Never
# the gas and the flue gas, the speed of the fan, the address, the supply of the bus,
# nor anything outside the block. Which of them is open is for the definitions to say.
MEMORY_SETTINGS = {0x1B: 0xFF, 0x1C: 0xFF, 0x1D: 0x0F, 0x1E: 0xFF, 0x22: 0xFF, 0x23: 0xFF, 0x24: 0xFF, 0x2D: 0xFF, 0x2E: 0xFF,
                   0x2F: 0xFF, 0x30: 0xFF, 0x31: 0xFF, 0x32: 0xFF, 0x33: 0x1F,
                   0x35: 0xFF, 0x38: 0xFF, 0x3B: 0xF0, 0x3C: 0xFF, 0x3F: 0xFF, 0x40: 0xFF, 0x41: 0xFF, 0x42: 0x1F,
                   0x47: 0xFF, 0x48: 0xFF, 0x49: 0x0F, 0x4B: 0xC7}
_LAST_BYTES = re.compile(r"= ([0-9a-f]+)(?: / ([0-9a-f]*))?")


class EbusdError(Exception):
    """ebusd answered an error, or the command could not be sent."""


class EbusdConnectionError(EbusdError):
    """ebusd cannot be reached, or did not answer in time."""


class EbusdNoSignal(EbusdError):
    """ebusd has no signal on the bus (adapter unplugged, bus down)."""


class EbusdNoData(EbusdError):
    """No value stored for a passive message: its telegram has not been seen yet."""


class EbusdNotFound(EbusdError):
    """ebusd has no message of that circuit and name."""


class EbusdNotLoaded(EbusdNotFound):
    """ebusd holds no definitions of a circuit it could read before: it restarted, and has not scanned the device again
    (told by the engine, which asks ebusd what it holds)."""


class EbusdOtherFields(EbusdError):
    """ebusd has other fields for the message than the metadata: its values are not read (told by the engine, `comparison`)."""


class EbusdInvalidArgument(EbusdError):
    """ebusd refused the arguments (for `write -h`: a definition matched, of another circuit)."""


class EbusdInvalidValue(EbusdError):
    """The device answered, and ebusd refuses the value: outside the range of its definition, or not decodable. ebusd
    keeps the refused answer as long as a value: only `read -f` asks the device again."""


class EbusdLate(EbusdError):
    """A command that had to go out by a deadline was not sent: the deadline had passed."""


class CommandRefused(EbusdError):
    """The command is not one the client may send: it was not sent."""


def check_command(command: str) -> None:
    """Raise CommandRefused unless the command reads through loaded definitions or is the one register write."""
    if command.startswith("write ") and (REGISTER_WRITE.match(command) or CLOCK_WRITE.match(command)):
        return
    check_read_only(command)


def check_report_hex(command: str) -> None:
    """Raise CommandRefused unless the command is `hex` with a read of the report's list (`report_core.allowed`)."""
    verb, _, telegram = command.partition(" ")
    if verb != "hex" or not report_core.allowed(telegram):
        raise CommandRefused(f"refused, not a read of the report's list: {command!r}")


def check_slot_write(command: str) -> None:
    """Raise CommandRefused unless the command writes one display slot of a boiler automat."""
    if not SLOT_WRITE.match(command):
        raise CommandRefused(f"refused, not a write of a display slot: {command!r}")


def check_memory_write(command: str) -> None:
    """Raise CommandRefused unless the command writes one setting of a WTC-GB with the check byte of its block."""
    match = MEMORY_WRITE.match(command)
    if match is None or int(match[3], 16) not in MEMORY_SETTINGS or int(match[1], 16) != report_core.crc(bytes.fromhex(match[2])):
        raise CommandRefused(f"refused, not a write of a boiler setting: {command!r}")


def check_read_only(command: str) -> None:
    """Raise CommandRefused unless the command only reads through loaded definitions."""
    tokens = command.split()
    if not tokens or tokens[0] not in READ_VERBS:
        raise CommandRefused(f"refused, not a reading command: {command!r}")
    if tokens[0] == "read" and FORBIDDEN_READ_OPTIONS.intersection(tokens[1:]):
        raise CommandRefused(f"refused, raw or redirected read: {command!r}")


@dataclass(frozen=True)
class BusAddress:
    """One `address` line of `info`."""

    address: str
    role: str  # "master" or "slave"
    own: bool = False  # ebusd itself
    manufacturer: str | None = None
    ident: str | None = None
    software: str | None = None
    hardware: str | None = None
    files: tuple[str, ...] = ()

    @property
    def scanned(self) -> bool:
        return self.manufacturer is not None or self.ident is not None


@dataclass(frozen=True)
class EbusdInfo:
    version: str
    signal: bool
    addresses: dict[str, BusAddress] = field(default_factory=dict)
    values: dict[str, str] = field(default_factory=dict)  # the other "key: value" lines

    def slave(self, address: str) -> BusAddress | None:
        found = self.addresses.get(address.lower())
        return found if found is not None and found.role == "slave" and not found.own else None


_ADDRESS = re.compile(r"^address ([0-9a-f]{2}): (master|slave)([^\"]*)(.*)$")
_SCANNED = re.compile(r'scanned "([^"]*)"')
_LOADED = re.compile(r'loaded ((?:"[^"]*"(?:, )?)+)')


def parse_info(text: str) -> EbusdInfo:
    version, signal, addresses, values = "", False, {}, {}
    for line in text.splitlines():
        match = _ADDRESS.match(line.strip())
        if match is None:
            key, _, value = line.partition(":")
            if value:
                values[key.strip()] = value.strip()
            continue
        address, role, plain, quoted = match.groups()
        scanned, files_match = _SCANNED.search(line), _LOADED.search(line)
        parts = scanned.group(1).split(";") if scanned else []
        ident = dict(part.split("=", 1) for part in parts if "=" in part)
        files = tuple(re.findall(r'"([^"]*)"', files_match.group(1))) if files_match else ()
        addresses[address] = BusAddress(
            address, role, own=plain.rstrip().endswith("ebusd"), manufacturer=ident.get("MF"), ident=ident.get("ID"),
            software=ident.get("SW"), hardware=ident.get("HW"), files=files)
    version = values.pop("version", "").removeprefix("ebusd ").strip()
    signal = values.get("signal", "") == "acquired"
    return EbusdInfo(version, signal, addresses, values)


@dataclass(frozen=True)
class FieldDefinition:
    name: str
    part: str  # "m" master data, "s" slave data
    type: str
    divisor_or_values: str
    unit: str


@dataclass(frozen=True)
class Definition:
    """One line of `find -f`."""

    direction: str  # "r", "r1".."r9", "w", "u", "uw"
    circuit: str
    name: str
    comment: str
    fields: tuple[FieldDefinition, ...]
    zz: str = ""  # target address
    pbsb: str = ""  # command bytes
    id: str = ""  # further ID bytes, in hex

    @property
    def is_read(self) -> bool:
        return self.direction.startswith("r")

    @property
    def is_passive(self) -> bool:
        return self.direction.startswith("u")


def parse_definitions(text: str) -> list[Definition]:
    definitions = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 8 or not row[0] or row[0].startswith(("#", "ERR")):
            continue
        cells = row[8:]
        fields = tuple(
            FieldDefinition(*(cells[i:i + 5] + [""] * 5)[:5])
            for i in range(0, len(cells), 6) if cells[i:i + 1] and cells[i])
        definitions.append(Definition(row[0], row[1], row[2], row[3], fields, row[5], row[6], row[7]))
    return definitions


_HEARD = re.compile(r"^(\S+) (\S+) = .*\blastup=(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", re.MULTILINE)


def parse_last_heard(text: str) -> dict[str, str]:
    """`circuit/name` -> `lastup` of the lines of `find -p -d -h -vvv`."""
    return {f"{circuit.lower()}/{name}": when for circuit, name, when in _HEARD.findall(text)}


def _raise_for(answer: str, command: str) -> None:
    if not answer.startswith("ERR"):
        return
    reason = answer.partition(":")[2].strip() or answer
    for text, error in (("no signal", EbusdNoSignal), ("no data stored", EbusdNoData),
                        ("element not found", EbusdNotFound), ("invalid argument", EbusdInvalidArgument)):
        if text in reason:
            raise error(reason)
    if "out of valid range" in reason or " in decode" in reason:
        raise EbusdInvalidValue(f"{command}: {reason}")
    raise EbusdError(f"{command}: {reason}")


class EbusdClient:
    """Client of ebusd: reads, and the one register write. `requests` counts the commands sent, by verb."""

    def __init__(self, host: str, port: int = DEFAULT_PORT, timeout: float = 10.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self._lock = asyncio.Lock()
        self.requests: dict[str, int] = dict.fromkeys(sorted(READ_VERBS | {"write", "hex"}), 0)

    async def _command(self, text: str, in_time: Callable[[], bool] | None = None,
                       check: Callable[[str], None] = check_command) -> str:
        check(text)
        async with self._lock:
            if in_time is not None and not in_time():
                raise EbusdLate(f"not sent, too late: {text}")
            return await self._exchange(text)

    async def _exchange(self, text: str, ready: Callable[[], None] | None = None) -> str:
        """One checked command and its answer. The caller holds the lock. `ready` is called once connected, right before
        the command: what it raises ends the exchange, and nothing was sent."""
        try:
            # not `wait_for`: on Python 3.11 it swallows a cancellation that comes together with the answer
            async with asyncio.timeout(self.timeout):
                reader, writer = await asyncio.open_connection(self.host, self.port)
        except (OSError, TimeoutError) as err:
            raise EbusdConnectionError(f"cannot connect to ebusd: {err or type(err).__name__}") from err
        try:
            if ready is not None:
                ready()
            writer.write(text.encode() + b"\n")
            await writer.drain()
            buf = b""
            while b"\n\n" not in buf:
                async with asyncio.timeout(self.timeout):
                    chunk = await reader.read(65536)
                if not chunk:  # ebusd went away: what came before is no answer, nor is nothing at all
                    raise ConnectionResetError("connection closed before the end of the answer")
                buf += chunk
        except (OSError, TimeoutError) as err:
            raise EbusdConnectionError(f"no answer from ebusd: {err or type(err).__name__}") from err
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        self.requests[text.split()[0]] += 1
        answer = buf.split(b"\n\n", 1)[0].decode(errors="replace").strip()
        _raise_for(answer, text)
        return answer

    async def info(self) -> EbusdInfo:
        info = parse_info(await self._command("info"))
        if not info.version:
            raise EbusdError("the answer to `info` has no version: is this ebusd?")
        return info

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        """Definitions ebusd loaded for a circuit (read and passive ones, or the write ones); empty when none."""
        try:
            return parse_definitions(await self._command(f"find -f {'-w ' if write else ''}-c {circuit}"))
        except EbusdNotFound:
            return []

    async def read_from_bus(self, circuit: str, name: str) -> tuple[str, ...]:
        """Field values of a message, asked of the device whatever ebusd holds in its cache (`read -f`)."""
        return tuple(value.strip() for value in (await self._command(f"read -f -c {circuit} {name}")).split(";"))

    async def write_register(self, circuit: str, telegram: str, source: str | None) -> str:
        """Send a register write, `telegram` = target, command, length and data in hex. ebusd sends it only when it
        matches a write definition of `circuit` it loaded. `source`: "ff", or None for ebusd's own address."""
        prefix = f"-s {source} " if source else ""
        return await self._command(f"write {prefix}-c {circuit} -h {telegram}")

    async def write_slot(self, circuit: str, telegram: str, ready: Callable[[str, str], None]) -> str:
        """Send the write of a display slot of a boiler automat. Once connected for it, `ready` gets the last status
        of the boiler (as `last_status` gives it) and raises when nothing may be sent; nothing comes between the two.
        EbusdLate when that status cannot be had: nothing sent. Only `boiler_writes` may call it: the
        telegram alone proves nothing."""
        text = f"write -c {circuit} -h {telegram}"
        check_slot_write(text)
        return await self._write_boiler(text, circuit, "Status", ready)

    async def write_memory(self, circuit: str, telegram: str, status: tuple[str, str], ready: Callable[[str, str], None]) -> str:
        """Send the write of a setting of a WTC-GB in its EEPROM, as `write_slot` does. `status`: circuit and name of the
        message that carries the status of this boiler."""
        text = f"write -s ff -c {circuit} -h {telegram}"
        check_memory_write(text)
        return await self._write_boiler(text, *status, ready)

    async def _write_boiler(self, text: str, circuit: str, name: str, ready: Callable[[str, str], None]) -> str:
        async with self._lock:
            try:
                status = self._status_of(circuit, name, await self._exchange(self._status_command(circuit, name)))
            except EbusdError as err:
                raise EbusdLate(f"not sent, no status: {err}") from err
            return await self._exchange(text, lambda: ready(*status))

    async def last_bytes(self, circuit: str, name: str) -> tuple[str, bytes]:
        """The bytes of the last telegram of a message ebusd reads: what was sent, in hex with the source, and the answer
        with its length. From its cache: the caller has just read it."""
        match = _LAST_BYTES.search(await self._command(f"find -e -h -vvv -c {circuit} {name}"))
        if match is None or match[2] is None:
            raise EbusdError(f"ebusd gave no bytes for {circuit}/{name}")
        return match[1], bytes.fromhex(match[2])

    async def last_status(self, circuit: str, name: str = "Status") -> tuple[str, str]:
        """When ebusd last received the status of a boiler, and its bytes in hex, from its memory."""
        return self._status_of(circuit, name, await self._command(self._status_command(circuit, name)))

    @staticmethod
    def _status_command(circuit: str, name: str) -> str:
        return f"find -e -p -d -h -vvv -c {circuit} {name}"

    @staticmethod
    def _status_of(circuit: str, name: str, answer: str) -> tuple[str, str]:
        heard, match = parse_last_heard(answer).get(f"{circuit}/{name}"), _LAST_BYTES.search(answer)
        if heard is None or match is None:
            raise EbusdError(f"ebusd holds no {circuit}/{name}")
        return heard, match[1]

    async def write_broadcast(self, telegram: str, in_time: Callable[[], bool]) -> str:
        """Send the date and time broadcast, from ebusd's own address, if `in_time()` still holds once the
        connection is free (EbusdLate otherwise, nothing sent)."""
        return await self._command(f"write -c Broadcast -h {telegram}", in_time)

    async def last_broadcast_of_clock(self) -> str:
        """What ebusd holds of the last date and time broadcast: source, data, time of receipt. From its cache."""
        return await self._command("find -p -h -vvv -c broadcast Datetime")

    async def last_heard(self) -> dict[str, str]:
        """When ebusd last received each passive message it holds, by `circuit/name` (the circuit in lower case), as
        ebusd writes the time (the local time of its host). From its memory: `read` answers a passive value however
        old it is, and does not say how old."""
        try:
            return parse_last_heard(await self._command("find -p -d -h -vvv"))
        except EbusdNotFound:  # nothing heard yet
            return {}

    async def probe_write(self, telegram: str) -> str:
        """Ask ebusd to match a write telegram against its definitions under a circuit name no message has: it
        answers `ERR: invalid argument` when a definition matched (refused before sending), `ERR: element not
        found` when none did. Nothing is sent to the bus either way."""
        try:
            return await self._command(f"write -c {PROBE_CIRCUIT} -h {telegram}")
        except EbusdInvalidArgument:
            return "matched"
        except EbusdNotFound:
            return "not found"

    async def report_hex(self, telegram: str) -> str:
        """A read of the installation report's list sent as raw bytes (`hex`): ebusd answers the slave's bytes, or
        an error when it was started without `--enablehex`. Any other telegram is refused before anything is
        sent."""
        return await self._command(f"hex {telegram}", check=check_report_hex)

    async def command(self, text: str) -> str:
        """A reading command (`check_read_only`) as text, its answer as text."""
        return await self._command(text, check=check_read_only)

    async def read(self, circuit: str, name: str, max_age: int) -> tuple[str, ...]:
        """Field values of a message. ebusd answers from its cache when its value is younger than `max_age`
        seconds, and asks the device otherwise (a passive message is never asked for)."""
        return tuple(value.strip() for value in
                     (await self._command(f"read -m {int(max_age)} -c {circuit} {name}")).split(";"))
