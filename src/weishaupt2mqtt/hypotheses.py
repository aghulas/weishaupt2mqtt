"""The section `hypotheses` of the installation report: what the experimental reads returned, for the owner to compare
with the panel and send back.

From the definitions 4.0.0 a message whose meaning is a hypothesis taken from the vendor's software (metadata
`status: "hypothesis"`, `hypothesis.id` h001 ...) ships on the stable release with every line at the ebusd access
level NOT_YET_CONFIRMED: only an ebusd granted that level lists it. With the experimental reads on (add-on option
`experimental_reads`, which grants the level), the installation report reads each hypothesis of a device on the bus
once, through its loaded definition (`read -f`, never `hex`), and gives the request, the raw answer, the decoded value,
the device's identification (address, software and hardware version as ebusd's scan gives them) and what to compare
on the panel (`compare`). The owner adds the panel values and posts the report with the installation-report form of
the definitions' tracker; a reading that matches the panel is the evidence that promotes a hypothesis.

Kept apart from report_core.py, which is the companion's copy and pinned to it. Nothing in the section identifies a
site: no ebusd host, no name, no serial number (ebusd's scan of a Weishaupt device gives none).
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import urlencode

from .report_core import _HEX_FIND, BROADCAST, MASTER_ADDRESSES, Definition, Ebusd, NotARead, Slave, _now, crc

LEVEL = "NOT_YET_CONFIRMED"
LABEL = ("experimental reads: hypotheses, not established. Compare each value with the panel (`compare`), write the "
         "panel value next to it in the issue, and post the report")
ISSUE_REPOSITORY = "aghulas/weishaupt-ebus"
ISSUE_TEMPLATE = "installation-report.yml"
ISSUE_FIELD = "displays"  # "Values on the displays at the time of the report" of the form
# the form's required field "problem", prefilled with a fixed sentence the owner can change
PROBLEM_FIELD = "problem"
PROBLEM_TEXT = "Experimental reads report"
URL_LIMIT = 6000  # characters of the link, as the integration's
NOT_LISTED = f"ebusd does not list this message: it was not granted the level {LEVEL}"


def telegram_of(definition: Definition) -> str:
    """The bytes a read definition sends (`ZZ PB SB NN ID`, no source address)."""
    return f"{definition.zz}{definition.pbsb}{len(definition.id) // 2:02x}{definition.id}"


def check_read(telegram: str) -> None:
    """NotARead unless `telegram` is a read of a hypothesis to a slave address: the register read `50 22` with its
    check byte, of one register or of two in one telegram (definitions 4.1.0, h436 to h438), the service read `09 02` of one register (the twin of an established message), or the memory read
    `50 00` of the boiler automat (check byte, then items "code, address": the high nibble of the code is the number
    of bytes minus one, the low nibble the area 1 RAM, 2 EEPROM, 3 XRAM; code 06 sets the high byte of the address).
    Unlike the report's raw reads (`report_core.check_read`), a byte a9 or aa is allowed: these go out through
    ebusd's definition, and ebusd escapes them on the bus (registers 425 and 426 of the system manager, h008 and
    h009)."""
    try:
        raw = bytes.fromhex(telegram)
    except ValueError as err:
        raise NotARead(f"not hex bytes: {telegram!r}") from err
    if len(raw) < 7 or raw[0] in MASTER_ADDRESSES or raw[0] == BROADCAST or raw[3] != len(raw) - 4:
        raise NotARead("not one read of a slave")
    pbsb, data = raw[1:3], raw[4:]
    if pbsb == b"\x50\x00":
        items = data[1:]
        if len(items) % 2 or data[0] != crc(items):
            raise NotARead("50 00 without its check byte or with an item cut")
        codes = items[0::2]
        if not any(c != 0x06 for c in codes) or any(c != 0x06 and (c & 0x0F) not in (1, 2, 3) for c in codes):
            raise NotARead("50 00 with an item that is not a memory read")
        return
    if pbsb == b"\x50\x22" and len(data) in (3, 5) and data[0] == crc(data[1:]):
        return
    if len(raw) != 7:
        raise NotARead("not one register read of a slave")
    if pbsb == b"\x09\x02" and 1 <= data[2] <= 16:
        return
    raise NotARead("neither 50 22 with its check byte, 09 02 nor 50 00")


def _device(slave: Slave | None) -> dict[str, Any] | None:
    if slave is None:
        return None
    return {"manufacturer": slave.manufacturer, "ident": slave.ident, "software": slave.software,
            "hardware": slave.hardware}


async def collect(ebusd: Ebusd, hypotheses: Iterable[Any], slaves: Iterable[Slave], definitions: list[Definition],
                  slot: Callable[[], Awaitable[None]], versions: dict[str, Any]) -> dict[str, Any]:
    """Read once each hypothesis (`model.Hypothesis`) of a device on the bus (its circuit in a slave's files), one
    read per `slot()`. `versions`: bridge, add-on, definitions, ebusd. A message whose loaded definition is not a
    plain read of the report's kind (`report_core.check_read`) is not sent."""
    by_circuit = {c: s for s in slaves for c in s.circuits}
    loaded = {(d.circuit, d.name): d for d in definitions}
    entries: list[dict[str, Any]] = []
    for h in sorted(hypotheses, key=lambda h: (h.id, h.key)):
        if h.circuit not in by_circuit:
            continue
        record = h.record or {}
        entry: dict[str, Any] = {
            "id": record.get("id"), "key": h.key, "address": h.address,
            "device": _device(by_circuit[h.circuit]), "register": record.get("register"), "memory": record.get("memory"),
            "claim": record.get("claim"), "expect": record.get("expect"), "compare": record.get("compare"),
            "telegram": None, "decoded": None, "answer": None, "error": None,
            "panel": None,  # the owner's reading of the panel (`compare.what`), filled in by hand
        }
        entries.append(entry)
        definition = loaded.get((h.circuit, h.name))
        if definition is None:
            entry["error"] = NOT_LISTED
            continue
        telegram = telegram_of(definition)
        entry["telegram"] = telegram
        try:
            if definition.master_fields:
                raise NotARead("a field in the request")
            check_read(telegram)
        except NotARead as err:
            entry["error"] = f"not read: {err}"
            continue
        await slot()
        entry["at"] = _now()
        decoded = await ebusd.command(f"read -f -c {h.circuit} {h.name}")
        if decoded.startswith("ERR"):
            entry["error"] = decoded
        else:
            entry["decoded"] = decoded.strip()
        last = await ebusd.command(f"find -e -h -vvv -c {h.circuit} {h.name}")
        match = _HEX_FIND.search(last)
        if match:
            master, answer = match.groups()
            entry["sent"] = master[2:]  # without the source address
            entry["answer"] = answer
            if master[2:] != telegram:
                entry["note"] = "ebusd sent other bytes than its definition's"
            elif entry["error"]:
                entry["note"] = "bytes of an earlier read: this one failed"
        else:
            entry["note"] = "ebusd gave no bytes for this read"
    section: dict[str, Any] = {
        "experimental_reads": True, "level": LEVEL, "label": LABEL,
        "versions": {key: value for key, value in versions.items() if value},
        "planned": len(entries), "read": sum(1 for e in entries if "at" in e),
        "answered": sum(1 for e in entries if e["answer"] or e["decoded"]),
        "entries": entries,
    }
    section["issue_text"] = issue_text(section)
    section["issue_url"] = issue_url(section)
    return section


def off(hypotheses: Iterable[Any], circuits: Iterable[str]) -> dict[str, Any]:
    """The section when the experimental reads are off: how many hypotheses the definitions carry for this bus."""
    present = set(circuits)
    return {"experimental_reads": False, "level": LEVEL,
            "available": sorted(h.id or h.key for h in hypotheses if h.circuit in present)}


def _cut(text: str, size: int) -> str:
    """`text` at most `size` characters, an ellipsis where it was cut (the whole value is in the attached report)."""
    return text if len(text) <= size else text[: size - 1] + "…"


def _line(entry: dict[str, Any]) -> str:
    """`- h001 ka/OperatingMode @15: Standby [020b00]; panel P505: ?`: short, so that a whole installation (some fifty
    lines) fits in the link; the device's software, the whole value and what to compare in full are in the attached
    report (`device`, `decoded`, `answer`, `compare`)."""
    where = "@" + entry["address"]
    if entry.get("error"):
        read = "no answer"
    else:
        read = _cut(entry.get("decoded") or "-", 24) + (f" [{_cut(entry['answer'], 12)}]" if entry.get("answer") else "")
    compare = entry.get("compare") or {}
    what = compare.get("code") or compare.get("what") or ""
    what = _cut(what, 28)
    return f"- {entry['id']} {entry['key']} {where}: {read}; panel{' ' + what if what else ''}: ?"


def issue_text(section: dict[str, Any]) -> str:
    """The lines for the form's field "Values on the displays", one per hypothesis read: the reading, and what to
    compare, its panel value left as `?` for the owner."""
    versions = section.get("versions") or {}
    head = "Experimental reads (hypotheses), " + ", ".join(f"{key} {value}" for key, value in versions.items())
    lines = [head + ". Replace each ? by the value the panel shows:"]
    lines += [_line(e) for e in section["entries"] if e.get("at")]
    return "\n".join(lines)


def issue_url(section: dict[str, Any]) -> str:
    """Link to a new issue of the installation-report form, the field of the panel values filled in, at most
    URL_LIMIT characters. Nothing is sent: the owner opens it, completes it and attaches the report."""
    title = f"Installation report: experimental reads, definitions {section['versions'].get('definitions', '?')}"
    text = section.get("issue_text") or issue_text(section)
    base = f"https://github.com/{ISSUE_REPOSITORY}/issues/new?"
    while True:
        url = base + urlencode({"template": ISSUE_TEMPLATE, "title": title, PROBLEM_FIELD: PROBLEM_TEXT,
                                ISSUE_FIELD: text})
        if len(url) <= URL_LIMIT or not text:
            return url
        text = text[: max(0, len(text) - 200)].rsplit("\n", 1)[0] + "\n- (shortened: see the attached file)"
        text = text if len(text) > 60 else ""
