"""Installation report: a fixed list of read requests, sent once on demand, with the raw bytes and the decoded value.

Plain Python, no Home Assistant import: the same file is the integration's collector (`report.py`), the copy the
Weishaupt2MQTT bridge runs, and a script for an ebusd without the companion:

    python3 report_core.py [--host 127.0.0.1] [--port 8888] [--gap 2] [--output report.json]

What is sent, and how:

- Only the requests of REQUESTS, each to the addresses of its target as `info` lists them (manufacturer and
  address). Nothing else can be asked: no free bytes from a user, an option or a message. `check_read` admits only
  reads (identification `07 04`, register `50 22`, memory `50 00` in a read area, display slot `50 03`, memory
  server `09 00` / `09 02`), with the length byte equal to the data and the check byte of `50 22` / `50 00` right;
  `allowed()` admits a telegram only if the list produces it for that address. tests/test_report_requests.py
  checks both, and that every request of the list passes.
- When ebusd loaded a definition whose bytes are exactly those of a request, it is read through it: `read -f`
  (asked of the device), then `find -e -h -vvv` gives the bytes of that very telegram from ebusd's cache. Raw and
  decoded come from the same answer; this works with any ebusd, without `--enablehex`.
- Otherwise the request goes out as `hex <ZZ PB SB NN data>`, which ebusd answers only when started with
  `--enablehex`. Without it, the report says so (`raw_reads`), sends no other `hex`, and keeps the rest.
- One request every `gap` seconds at least (2 by default), MAX_REQUESTS at most: two to four minutes on most
  installations, up to eight on the largest. Run once, when the user asks. MAX_REQUESTS is above what the list plans for the largest
  installation its targets allow (every address of every target, the WRSol at 15) with two dozen other slaves; past
  it, `cap()` leaves out the last requests of the device that has the most, never a whole device, and the report
  lists what it left out (`not_sent_over_cap`).

Nothing in the report identifies a site: ebusd's address is not written in it; the identification answers
(manufacturer, device id, software, hardware) carry no serial number.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

LIST_VERSION = 3  # raise with every change of REQUESTS or TARGETS; the bridge's copy must carry the same
MAX_REQUESTS = 225  # 201 for the largest installation the targets allow, one identification per other slave
DEFAULT_GAP = 2.0  # seconds between two requests that go to the bus
MASTER_ADDRESSES = frozenset({0x00, 0x10, 0x30, 0x70, 0xf0, 0x01, 0x11, 0x31, 0x71, 0xf1, 0x03, 0x13, 0x33, 0x73,
                              0xf3, 0x07, 0x17, 0x37, 0x77, 0xf7, 0x0f, 0x1f, 0x3f, 0x7f, 0xff})
SYN, ESC, BROADCAST = 0xaa, 0xa9, 0xfe
MEMORY_READ_AREAS = frozenset({1, 2, 3, 4, 5})  # RAM, EEPROM, XRAM, and the two other read areas of the tool
PAGE_ITEM = 0x06  # `06 <high byte>`: the page of the next item (evidence/wtc-ob-xram-reads.md)
NO_HEX = "not sent: ebusd does not take raw reads (started without --enablehex)"
HEX_DISABLED = ("hex command not enabled", "command not enabled")


class NotARead(ValueError):
    """The telegram is not one of the reads the report may send."""


def crc(data: bytes) -> int:
    """Check byte of a `50 22` / `50 00` ID: CRC-8, polynomial 0x5c, initial value the first byte
    (evidence/register-crc.md)."""
    value = data[0]
    for byte in data[1:]:
        for _ in range(8):
            value = ((value << 1) ^ 0x5c) & 0xff if value & 0x80 else (value << 1) & 0xff
        value ^= byte
    return value


def _memory_items(items: bytes) -> None:
    """The items of a `50 00` read after the check byte: `06 <page>` or `<code> <low address>`, where the low nibble
    of the code is a read area and the high nibble the count less one."""
    if not items:
        raise NotARead("50 00 without an item")
    position, answer = 0, 0
    while position < len(items):
        if position + 1 >= len(items):
            raise NotARead("50 00: an item without its address byte")
        code = items[position]
        if code == PAGE_ITEM:
            position += 2
            continue
        if code & 0x0f not in MEMORY_READ_AREAS:
            raise NotARead(f"50 00: area {code & 0x0f} is not a read area")
        answer += (code >> 4) + 1
        position += 2
    if items[-2] == PAGE_ITEM:
        raise NotARead("50 00: a page item with no item after it")
    if answer > 16:
        raise NotARead("50 00: more than 16 bytes asked")


def check_read(telegram: str) -> bytes:
    """The bytes of `telegram` (`ZZ PB SB NN data` in hex, no spaces) if it is one of the reads the report may send;
    NotARead otherwise. Structure only: whether the list holds it is `allowed()`."""
    if not re.fullmatch(r"(?:[0-9a-f]{2})+", telegram or ""):
        raise NotARead(f"not lower-case hex bytes: {telegram!r}")
    raw = bytes.fromhex(telegram)
    if len(raw) < 4:
        raise NotARead("shorter than ZZ PB SB NN")
    zz, pb, sb, nn, data = raw[0], raw[1], raw[2], raw[3], raw[4:]
    if zz in MASTER_ADDRESSES or zz in (SYN, ESC, BROADCAST):
        raise NotARead(f"{zz:02x} is not a slave address")
    if nn != len(data):
        raise NotARead(f"length byte {nn:02x} but {len(data)} data bytes")
    if SYN in raw or ESC in raw:
        raise NotARead("a SYN or escape byte")  # ebusd would escape them; no read of the list has one
    if (pb, sb) == (0x07, 0x04):
        if data:
            raise NotARead("07 04 takes no data")
    elif (pb, sb) == (0x50, 0x22):
        if nn != 3 or data[0] != crc(data[1:]):
            raise NotARead("50 22: one register, check byte then address low and high")
    elif (pb, sb) == (0x50, 0x00):
        if nn < 3 or data[0] != crc(data[1:]):
            raise NotARead("50 00: check byte, then items")
        _memory_items(data[1:])
    elif (pb, sb) == (0x50, 0x03):
        if nn != 2 or data[0] != 0x01:
            raise NotARead("50 03: display slot, 01 then the slot")
    elif (pb, sb) in ((0x09, 0x00), (0x09, 0x02)):
        if nn != 3 or not 1 <= data[2] <= 16:
            raise NotARead("09 00 / 09 02: address low and high, then 1 to 16 bytes")
    else:
        raise NotARead(f"{pb:02x} {sb:02x} is not a read the report sends")
    return raw


@dataclass(frozen=True)
class Target:
    """Which slaves of the scan a request goes to: their address, the manufacturer they answer, and optionally the
    circuits ebusd loaded there or the hardware they answer (one of either suffices)."""

    addresses: frozenset[str]  # empty: every slave
    manufacturers: frozenset[str] = frozenset()  # empty: any; compared without case
    circuits: frozenset[str] = frozenset()
    hardware: frozenset[str] = frozenset()

    def admits(self, slave: Slave) -> bool:
        if self.addresses and slave.address not in self.addresses:
            return False
        if self.manufacturers and (slave.manufacturer or "").lower() not in self.manufacturers:
            return False
        if self.circuits or self.hardware:
            return bool(self.circuits & set(slave.circuits)) or (slave.hardware or "") in self.hardware
        return True


KROMSCHROEDER = frozenset({"kromschroeder", "kromschröder"})
TARGETS = {
    "any": Target(frozenset()),
    "boiler": Target(frozenset({"08", "18", "38", "78", "f8"}), KROMSCHROEDER),
    "oil_boiler": Target(frozenset({"08"}), KROMSCHROEDER, circuits=frozenset({"ob"}), hardware=frozenset({"5103"})),
    "manager": Target(frozenset({"15"}), KROMSCHROEDER),
    "wrsol": Target(frozenset({"15"}), frozenset({"tem"})),
    # a room unit or a heating module: both answer the reads of a room unit
    "room": Target(frozenset({"35", "75", "f5", "1c", "3c", "7c", "fc", "24"}), KROMSCHROEDER),
    "module": Target(frozenset({"50", "51", "52", "53", "54", "55", "56", "57"}), KROMSCHROEDER),
}


@dataclass(frozen=True)
class Request:
    id: str
    target: str  # a key of TARGETS
    body: str  # PB SB NN data, in hex: the telegram without its target address
    label: str  # what it reads, as the vendor's display or manual names it

    def telegram(self, address: str) -> str:
        return address + self.body


# The requests. Each one was asked of an owner by hand before (workbench issues and evidence/); `label` says what it
# is compared with. Two requests the WTC-OB record would add (`50 00 96 06 fd 13 ba`, `50 00 e5 06 e2 03 45`) wait
# until the first XRAM read has been matched against the display: they are not here.
REQUESTS: tuple[Request, ...] = (
    Request("identification", "any", "070400", "identification (07 04)"),
    # boiler automats, any variant: the register reads asked of the oil and the 3.15 boilers
    Request("i11", "boiler", "502203d85010", "i11 load"),
    Request("i12", "boiler", "5022037e0c0a", "i12 weighted outside temperature"),
    Request("i13", "boiler", "502203b80200", "i13 heat demand temperature"),
    Request("i31", "boiler", "502203094501", "i31 flue gas temperature"),
    Request("i33", "boiler", "502203740c00", "i33 outside temperature"),
    Request("i34", "boiler", "502203cc0e00", "i34 hot water temperature"),
    Request("register_466", "boiler", "50220381d201", "register 466 pump status"),
    Request("register_1", "boiler", "5022035c0100", "register 1 fault status"),
    Request("p31", "boiler", "502203f42700", "P31 maximum flow temperature"),
    # boiler automats: the parameter block in EEPROM and three display slots (software 3.15 and others)
    Request("eeprom_1b", "boiler", "500003dfb21b", "EEPROM 0x1b-0x26 (P42, P43)"),
    Request("eeprom_27", "boiler", "500003e3b227", "EEPROM 0x27-0x32"),
    Request("eeprom_33", "boiler", "500003f7b233", "EEPROM 0x33-0x3e"),
    Request("eeprom_3f", "boiler", "500003fbb23f", "EEPROM 0x3f-0x4a"),
    Request("slot_p30", "boiler", "500302011e", "display slot 1e (P30)"),
    Request("slot_p20", "boiler", "5003020114", "display slot 14 (P20)"),
    Request("slot_flue_gas", "boiler", "500302019f", "display slot 9f (flue gas)"),
    # oil boiler WTC-OB: XRAM 0xe316-0xe31c (flow, flue gas, return, combustion air, water pocket, i19, i16)
    Request("xram_e316", "oil_boiler", "5000054e06e36316", "XRAM 0xe316-0xe31c (i19 water pressure)"),
    # system manager WCM-KA: the de-couple limits
    Request("decouple_max", "manager", "502203dde6fd", "register 0xfde6 de-couple maximum (553)"),
    Request("decouple_min", "manager", "50220381e7fd", "register 0xfde7 de-couple minimum"),
    # solar controller WRSol (answers as TEM): the buffer top, both memory services, both candidate addresses
    Request("wrsol_f48a_09_02", "wrsol", "0902038af402", "09 02 at 0xf48a (buffer top?)"),
    Request("wrsol_f48a_09_00", "wrsol", "0900038af402", "09 00 at 0xf48a (buffer top?)"),
    Request("wrsol_f484_09_02", "wrsol", "09020384f402", "09 02 at 0xf484"),
    Request("wrsol_f484_09_00", "wrsol", "09000384f402", "09 00 at 0xf484"),
    # WRSol 2.0, software 2522: the other registers of the WRSol file (definitions 3.4.0 and later), byte for byte as
    # the file sends them, so that they go through the definition (no --enablehex needed). No message name here:
    # the entry names the definition ebusd matched (`definition`), so a renamed circuit or message follows.
    Request("wrsol_f48e", "wrsol", "0900038ef402", "09 00 at 0xf48e (tank bottom)"),
    Request("wrsol_f528", "wrsol", "09000328f502", "09 00 at 0xf528 (collector temperature)"),
    Request("wrsol_f546", "wrsol", "09000346f502", "09 00 at 0xf546 (yield, partial counter)"),
    Request("wrsol_f54a", "wrsol", "0900034af502", "09 00 at 0xf54a (yield, total)"),
    Request("wrsol_f54c", "wrsol", "0900034cf502", "09 00 at 0xf54c (solar pump hours)"),
    Request("wrsol_f596", "wrsol", "09000396f502", "09 00 at 0xf596 (collector maximum)"),
    # WRSol 2.0: candidates still open, the vendor's RAM map (v2.40) shifted by +0x0c; compare with the panel
    Request("wrsol_f53c", "wrsol", "0900033cf502", "09 00 at 0xf53c (solar pump speed?)"),
    Request("wrsol_f53e", "wrsol", "0900033ef502", "09 00 at 0xf53e (solar pump average speed?)"),
    Request("wrsol_f542", "wrsol", "09000342f502", "09 00 at 0xf542 (collector power?)"),
    Request("wrsol_f548", "wrsol", "09000348f502", "09 00 at 0xf548 (total yield, low part?)"),
    Request("wrsol_f598", "wrsol", "09000398f502", "09 00 at 0xf598 (flow rate?)"),
    Request("wrsol_fc00", "wrsol", "09000300fc04", "09 00 at 0xfc00, 4 bytes (clock and weekday?)"),
    Request("wrsol_f430", "wrsol", "09000330f40c", "09 00 at 0xf430, 12 bytes (fault bits?)"),
    # WRSol 2.0: 12-byte blocks around the registers and candidates, for what is not yet identified
    Request("wrsol_block_f480", "wrsol", "09000380f40c", "09 00 at 0xf480, 12 bytes (tank top, 0xf48a)"),
    Request("wrsol_block_f48c", "wrsol", "0900038cf40c", "09 00 at 0xf48c, 12 bytes (tank bottom, 0xf48e)"),
    Request("wrsol_block_f4f0", "wrsol", "090003f0f40c", "09 00 at 0xf4f0, 12 bytes (buffer TPO/TPU unshifted?)"),
    Request("wrsol_block_f534", "wrsol", "09000334f50c", "09 00 at 0xf534, 12 bytes (pump speed, power?)"),
    Request("wrsol_block_f540", "wrsol", "09000340f50c", "09 00 at 0xf540, 12 bytes (yields)"),
    Request("wrsol_block_f574", "wrsol", "09000374f50c", "09 00 at 0xf574, 12 bytes (collector flow/return?)"),
    Request("wrsol_block_f594", "wrsol", "09000394f50c", "09 00 at 0xf594, 12 bytes (collector maximum, flow?)"),
    Request("wrsol_block_f5b8", "wrsol", "090003b8f50c", "09 00 at 0xf5b8, 12 bytes (heat source lock?)"),
    Request("wrsol_block_f5d0", "wrsol", "090003d0f50c", "09 00 at 0xf5d0, 12 bytes"),
    # room units WCM-FS
    Request("room_temp", "room", "502203ec1100", "room temperature"),
    Request("room_setpoint", "room", "502203081200", "room setpoint"),
    Request("program_selector", "room", "502203091201", "program selector"),
    Request("normal_setpoint", "room", "502203700500", "normal room setpoint"),
    Request("curve_slope", "room", "502203cd0e01", "heating curve slope"),
    Request("room_temp_09_02", "room", "090203110002", "09 02 at 0x0011 (room temperature?)"),
    # mixer modules WCM-EM, with or without a file
    Request("flow_temp", "module", "502203900f00", "flow temperature"),
    Request("flow_setpoint", "module", "5022032c0400", "flow setpoint"),
    Request("module_program_selector", "module", "502203091201", "program selector"),
)


def list_fingerprint() -> str:
    """A short hash of the list (requests, targets, cap). The integration and the bridge carry copies of this file:
    each pins this value for its LIST_VERSION in its tests, and the integration compares a bridge's with its own."""
    text = json.dumps([MAX_REQUESTS, [[r.id, r.target, r.body] for r in REQUESTS],
                       {k: [sorted(t.addresses), sorted(t.manufacturers), sorted(t.circuits), sorted(t.hardware)]
                        for k, t in sorted(TARGETS.items())}], separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def allowed(telegram: str) -> bool:
    """Whether the report may send this telegram: a read (`check_read`) that the list produces for its address."""
    try:
        check_read(telegram)
    except NotARead:
        return False
    address, body = telegram[:2], telegram[2:]
    return any(r.body == body and (not TARGETS[r.target].addresses or address in TARGETS[r.target].addresses)
               for r in REQUESTS)


# ---- what ebusd says --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Slave:
    address: str
    manufacturer: str | None = None
    ident: str | None = None
    software: str | None = None
    hardware: str | None = None
    circuits: tuple[str, ...] = ()  # circuits of the files ebusd loaded there


_ADDRESS = re.compile(r"^address ([0-9a-f]{2}): (master|slave)([^\"]*)(.*)$")


def parse_slaves(info: str) -> list[Slave]:
    """The slaves of ebusd's `info` answer, ebusd's own address left out."""
    slaves = []
    for line in info.splitlines():
        match = _ADDRESS.match(line.strip())
        if match is None or match.group(2) != "slave" or match.group(3).rstrip().endswith("ebusd"):
            continue
        scanned = re.search(r'scanned "([^"]*)"', line)
        parts = dict(p.split("=", 1) for p in (scanned.group(1).split(";") if scanned else []) if "=" in p)
        loaded = re.search(r'loaded ((?:"[^"]*"(?:, )?)+)', line)
        files = re.findall(r'"([^"]*)"', loaded.group(1)) if loaded else []
        slaves.append(Slave(match.group(1), parts.get("MF"), parts.get("ID"), parts.get("SW"), parts.get("HW"),
                            tuple(circuit_of(f) for f in files)))
    return slaves


def circuit_of(file: str) -> str:
    """`kromschroeder/08.w.bc1.csv` -> `bc1`; `tem/15..sol.SW2522.csv` -> `sol`."""
    parts = file.rsplit("/", 1)[-1].removesuffix(".csv").split(".")
    return parts[2] if len(parts) > 2 and parts[2] else parts[-1]


@dataclass(frozen=True)
class Definition:
    circuit: str
    name: str
    zz: str
    pbsb: str
    id: str
    master_fields: bool  # a field in the master part: the request carries more than the ID


def parse_read_definitions(text: str) -> list[Definition]:
    """The active read definitions of `find -f` (ebusd's CSV form)."""
    found = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 8 or not row[0].startswith("r"):
            continue
        parts = [row[i] for i in range(9, len(row), 6) if row[i - 1]]
        found.append(Definition(row[1], row[2], row[5].lower(), row[6].lower(), row[7].lower(), "m" in parts))
    return found


def definition_for(definitions: Iterable[Definition], telegram: str) -> Definition | None:
    """The loaded read definition that sends exactly these bytes, if any."""
    zz, pbsb, data = telegram[:2], telegram[2:6], telegram[8:]
    return next((d for d in definitions
                 if d.zz == zz and d.pbsb == pbsb and d.id == data and not d.master_fields), None)


_HEX_FIND = re.compile(r"= ([0-9a-f]+) / ([0-9a-f]*)")


def plan(slaves: Iterable[Slave]) -> list[tuple[str, Request]]:
    """(address, request) for every slave and every request whose target admits it, in address order."""
    return [(s.address, r) for s in sorted(slaves, key=lambda s: s.address)
            for r in REQUESTS if TARGETS[r.target].admits(s)]


def cap(planned: list[tuple[str, Request]], max_requests: int = MAX_REQUESTS
        ) -> tuple[list[tuple[str, Request]], list[tuple[str, Request]]]:
    """(kept, left out): at most `max_requests` of the plan, in its order. Over the cap, the last request of the
    device with the most planned is left out first, so that every device keeps its first requests (its
    identification first of all) and no device behind a long one loses everything."""
    count: dict[str, int] = {}
    for address, _ in planned:
        count[address] = count.get(address, 0) + 1
    excess = len(planned) - max_requests
    while excess > 0:
        address = max(count, key=lambda a: (count[a], a))
        count[address] -= 1
        excess -= 1
    seen: dict[str, int] = {}
    kept, left = [], []
    for address, request in planned:
        seen[address] = seen.get(address, 0) + 1
        (kept if seen[address] <= count[address] else left).append((address, request))
    return kept, left


# ---- the collection ---------------------------------------------------------------------------------------------

class Ebusd(Protocol):
    async def command(self, text: str) -> str:
        """ebusd's answer to a command of its TCP port, an error line (`ERR: …`) included."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def collect(ebusd: Ebusd, slaves: list[Slave], definitions: list[Definition],
                  slot: Callable[[], Awaitable[None]], max_requests: int = MAX_REQUESTS) -> dict[str, Any]:
    """Send the requests of the plan, one per `slot()`, and return what was sent and answered.

    `slot()` waits until a request may go to the bus and takes it (the reader of the integration shares it).
    `ebusd.command` must refuse anything but `read -f`, `find` and an allowed `hex` (the caller's client does)."""
    entries: list[dict[str, Any]] = []
    planned = plan(slaves)
    kept, left_out = cap(planned, max_requests)
    hex_state = "not needed"
    for address, request in kept:
        telegram = request.telegram(address)
        check_read(telegram)
        entry: dict[str, Any] = {"id": request.id, "label": request.label, "address": address,
                                 "telegram": telegram, "via": None, "definition": None, "answer": None,
                                 "decoded": None, "error": None}
        entries.append(entry)
        definition = definition_for(definitions, telegram)
        if definition is not None:
            entry["via"], entry["definition"] = "definition", f"{definition.circuit}/{definition.name}"
            await slot()
            entry["at"] = _now()
            decoded = await ebusd.command(f"read -f -c {definition.circuit} {definition.name}")
            if decoded.startswith("ERR"):
                entry["error"] = decoded
            else:
                entry["decoded"] = decoded.strip()
            last = await ebusd.command(f"find -e -h -vvv -c {definition.circuit} {definition.name}")
            match = _HEX_FIND.search(last)
            if match:
                master, answer = match.groups()
                entry["sent"] = master[2:]  # without the source address
                entry["answer"] = answer
                if master[2:] != telegram:
                    entry["note"] = "ebusd sent other bytes than the list's"
                elif entry["error"]:
                    entry["note"] = "bytes of an earlier read: this one failed"
            else:
                entry["note"] = "ebusd gave no bytes for this read"
            continue
        entry["via"] = "hex"
        if hex_state == "disabled":
            entry["error"] = NO_HEX
            continue
        await slot()
        entry["at"] = _now()
        answer = (await ebusd.command(f"hex {telegram}")).strip()
        if answer.startswith("ERR"):
            entry["error"] = answer
            if any(text in answer for text in HEX_DISABLED):
                hex_state = "disabled"
                entry["error"] = NO_HEX
            continue
        hex_state = "enabled"
        entry["answer"] = answer
    return {
        "list_version": LIST_VERSION,
        "list_fingerprint": list_fingerprint(),
        "raw_reads": hex_state,  # whether ebusd took `hex`: enabled, disabled, or not needed
        "planned": len(planned),
        "sent": sum(1 for e in entries if "at" in e),
        "not_sent_over_cap": [f"{a}:{r.id}" for a, r in left_out],
        "devices": [{"address": s.address, "manufacturer": s.manufacturer, "ident": s.ident,
                     "software": s.software, "hardware": s.hardware, "circuits": list(s.circuits)}
                    for s in sorted(slaves, key=lambda s: s.address)],
        "requests": entries,
    }


# ---- standalone: an ebusd without the companion -----------------------------------------------------------------

STANDALONE_VERBS = frozenset({"info", "find", "read"})


class TcpEbusd:
    """The commands of the report to ebusd's TCP port: `info`, `find`, `read -f` and an allowed `hex`, nothing
    else (refused before anything is sent)."""

    def __init__(self, host: str, port: int, timeout: float = 15.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    @staticmethod
    def check(text: str) -> None:
        verb, _, rest = text.partition(" ")
        if verb == "hex":
            if not allowed(rest):
                raise NotARead(f"refused: {text!r}")
            return
        if verb not in STANDALONE_VERBS or (verb == "read" and not rest.startswith("-f -c ")):
            raise NotARead(f"refused: {text!r}")
        if any(option in text.split() for option in ("-h", "-def", "-s", "-d", "-i")) and verb != "find":
            raise NotARead(f"refused: {text!r}")

    async def command(self, text: str) -> str:
        self.check(text)
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
        try:
            writer.write(text.encode() + b"\n")
            await writer.drain()
            buf = b""
            while b"\n\n" not in buf:
                chunk = await asyncio.wait_for(reader.read(65536), self.timeout)
                if not chunk:
                    break
                buf += chunk
        finally:
            writer.close()
        return buf.split(b"\n\n", 1)[0].decode(errors="replace").strip()


async def standalone(host: str, port: int, gap: float) -> dict[str, Any]:
    ebusd = TcpEbusd(host, port)
    info = await ebusd.command("info")
    slaves = parse_slaves(info)
    definitions = parse_read_definitions(await ebusd.command("find -f"))
    last = [0.0]

    async def slot() -> None:
        wait = last[0] + gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        last[0] = time.monotonic()

    version = next((line.split(":", 1)[1].strip() for line in info.splitlines() if line.startswith("version:")), "")
    return {"kind": "weishaupt_installation_report", "source": "standalone", "created": _now(),
            "ebusd": {"version": version}, "raw": await collect(ebusd, slaves, definitions, slot)}


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Installation report for Weishaupt / Kromschroeder heating systems: "
                                                 "reads a fixed list of values once (nothing is written).")
    parser.add_argument("--host", default="127.0.0.1", help="host of ebusd (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8888, help="TCP port of ebusd (default 8888)")
    parser.add_argument("--gap", type=float, default=DEFAULT_GAP, help="seconds between two requests (2 or more)")
    parser.add_argument("--output", default="weishaupt-installation-report.json")
    args = parser.parse_args(argv)
    report = asyncio.run(standalone(args.host, args.port, max(args.gap, DEFAULT_GAP)))
    with open(args.output, "w", encoding="utf-8") as out:
        json.dump(report, out, indent=1, ensure_ascii=False)
    raw = report["raw"]
    print(f"{raw['sent']} requests sent, raw reads {raw['raw_reads']}: {args.output}")
    if raw["not_sent_over_cap"]:
        print(f"Left out (over the cap of {MAX_REQUESTS}): {', '.join(raw['not_sent_over_cap'])}")
    print("Attach this file to a new issue at https://github.com/aghulas/weishaupt-ebus/issues/new/choose")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
