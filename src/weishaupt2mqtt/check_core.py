"""One question of a field check: a few messages read twice at the moment the owner looks at the display, with their
bytes. The same file in the companion (ha-weishaupt) and in the bridge, as report_core.py.

Reads through loaded definitions only (`read -f`, never `hex`): the names come from the caller, the bytes from ebusd's
definition. The result names the device (software, hardware), the request and the answers; no host, no name, no serial
number.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .report_core import _HEX_FIND, BROADCAST, MASTER_ADDRESSES, Definition, Ebusd, Slave, _now

MAX_MESSAGES = 10  # messages of one check
READS = 2  # of each message: a value that moves between them is not compared as one that stands still
PAUSE = 5.0  # seconds between the reads of one message

NOT_LISTED = "ebusd lists no read of this message"
NOT_A_READ = "not a plain read of a device"


async def collect(ebusd: Ebusd, keys: Iterable[str], slaves: Iterable[Slave], definitions: Iterable[Definition],
                  slot: Callable[[], Awaitable[None]], pause: Callable[[], Awaitable[None]]) -> list[dict[str, Any]]:
    """Read each message of `keys` (`<circuit>/<message>`) READS times, one request per `slot()`, `pause()` between the
    rounds. An entry with `error` and no `reads` was not sent."""
    devices = {s.address: s for s in slaves}
    loaded = {f"{d.circuit}/{d.name}": d for d in definitions}
    entries: list[dict[str, Any]] = []
    for key in dict.fromkeys(keys):
        definition = loaded.get(key)
        entry: dict[str, Any] = {"key": key, "address": None, "device": None, "telegram": None, "reads": [],
                                 "error": None}
        entries.append(entry)
        if definition is None:
            entry["error"] = NOT_LISTED
            continue
        entry["address"] = definition.zz
        entry["telegram"] = f"{definition.zz}{definition.pbsb}{len(definition.id) // 2:02x}{definition.id}"
        if (slave := devices.get(definition.zz)) is not None:
            entry["device"] = {"manufacturer": slave.manufacturer, "ident": slave.ident, "software": slave.software,
                               "hardware": slave.hardware}
        zz = int(definition.zz, 16)
        if definition.master_fields or zz in MASTER_ADDRESSES or zz == BROADCAST:
            entry["error"] = NOT_A_READ
    asked = [e for e in entries if e["error"] is None]
    for number in range(READS):
        if number and asked:
            await pause()
        for entry in asked:
            entry["reads"].append(await _read(ebusd, entry["key"], entry["telegram"], slot))
    return entries


async def _read(ebusd: Ebusd, key: str, telegram: str, slot: Callable[[], Awaitable[None]]) -> dict[str, Any]:
    circuit, name = key.split("/", 1)
    await slot()
    read: dict[str, Any] = {"at": _now(), "decoded": None, "answer": None, "error": None}
    decoded = await ebusd.command(f"read -f -c {circuit} {name}")
    if decoded.startswith("ERR"):
        read["error"] = decoded.strip()
        return read  # ebusd still holds the bytes of an earlier read: they are not this one's
    read["decoded"] = decoded.strip()
    match = _HEX_FIND.search(await ebusd.command(f"find -e -h -vvv -c {circuit} {name}"))
    if match and match.group(1)[2:] == telegram:  # without the source address
        read["answer"] = match.group(2)
    return read
