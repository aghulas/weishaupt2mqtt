"""`bridge/metadata` in parts (from 0.5.1): every retained message stays under the broker's packet limit.

The schema-1 metadata of the circuits present grew past 1.8 MB with the definitions 4.0.0, and past 3 MB with the
experimental reads. A broker closes the connection of a client that sends a packet over its limit (Mosquitto logs
"oversize packet"); the bridge reconnected, published the same document again and never got further. So the
document is published in pieces, none over `part_limit` bytes (256 KiB by default):

- `bridge/metadata`: every part of the document but the full messages (devices, menus, groups, curves, ...), and
  `messages` as an index: per key the `circuit`, `name`, `kind`, `mqtt_level`, `experimental` and `boiler_write` when set, the `fields`
  reduced to `name`, `kind`, `skip`, `guard`, and `part`, the part that holds the full entry. `split` lists the
  parts and their `generation`. A client that reads only `mqtt_level` (the Home Assistant integration) or the kind
  of each field reads this message as before.
- `bridge/metadata/<circuit>/<n>` (n from 1): `{"schema", "generation", "circuit", "part", "parts", "messages"}`,
  the full schema-1 entries of part n of the circuit's messages, in the document's order.

The full document is the index message with each `messages` entry replaced by the one of its part, and `split` taken
out. The parts of one document carry the `generation` of its index; the bridge publishes the parts first and the
index last, so a client that holds the index waits for the parts of its generation.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

TOPIC = "bridge/metadata"
PART_LIMIT = 256 * 1024  # bytes of a part at most: under the default limit of every common broker


def part_limit(max_payload: int) -> int:
    """The size of a part for a broker that takes `max_payload` bytes: 256 KiB, a quarter of it when that is less."""
    return min(PART_LIMIT, max_payload // 4)
# the keys of a field kept in the index: what a client needs to know which values are settings
_FIELD_KEYS = ("name", "kind", "skip", "guard")
_MESSAGE_KEYS = ("circuit", "name", "kind", "mqtt_level", "experimental", "boiler_write")


def dumps(document: Any) -> str:
    """Compact JSON, as published."""
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def size(text: str) -> int:
    return len(text.encode("utf-8"))


def _index_entry(message: dict[str, Any], part: str) -> dict[str, Any]:
    entry = {key: message[key] for key in _MESSAGE_KEYS if key in message}
    fields = message.get("fields")
    if isinstance(fields, list):
        entry["fields"] = [{key: field[key] for key in _FIELD_KEYS if key in field}
                           for field in fields if isinstance(field, dict)]
    entry["part"] = part
    return entry


def split(document: dict[str, Any], part_limit: int) -> tuple[str, dict[str, str]]:
    """The index message and the parts (`<circuit>/<n>` -> payload) of `document`, a schema-1 metadata document.
    A part holds the messages of one circuit, as many as fit in `part_limit` bytes; a message bigger than that alone
    (none is near it: the largest is about 25 kB) makes a part of its own."""
    by_circuit: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for key, message in document.get("messages", {}).items():
        by_circuit.setdefault(str(message.get("circuit")), []).append((key, message))
    envelope = size(dumps({"schema": 1, "generation": "0" * 16, "circuit": "", "part": 99, "parts": 99,
                           "messages": {}}))
    chunks: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = []
    for circuit, entries in by_circuit.items():
        current: list[tuple[str, dict[str, Any]]] = []
        used = envelope + len(circuit)
        for key, message in entries:
            cost = size(dumps({key: message})) - 1  # the braces of one object, less one comma between entries
            if current and used + cost > part_limit:
                chunks.append((circuit, current))
                current, used = [], envelope + len(circuit)
            current.append((key, message))
            used += cost
        if current:
            chunks.append((circuit, current))
    counts: dict[str, int] = {}
    for circuit, _ in chunks:
        counts[circuit] = counts.get(circuit, 0) + 1
    named: list[tuple[str, str, int, dict[str, Any]]] = []
    seen: dict[str, int] = {}
    for circuit, entries in chunks:
        seen[circuit] = seen.get(circuit, 0) + 1
        named.append((f"{circuit}/{seen[circuit]}", circuit, seen[circuit], dict(entries)))
    generation = hashlib.sha256(dumps([(name, messages) for name, _, _, messages in named]).encode("utf-8")
                                ).hexdigest()[:16]
    parts = {
        name: dumps({"schema": 1, "generation": generation, "circuit": circuit, "part": number,
                     "parts": counts[circuit], "messages": messages})
        for name, circuit, number, messages in named
    }
    where = {key: name for name, _, _, messages in named for key in messages}
    head = {key: value for key, value in document.items() if key != "messages"}
    head["messages"] = {key: _index_entry(message, where[key]) for key, message in document.get("messages", {}).items()}
    head["split"] = {"generation": generation, "parts": [name for name, _, _, _ in named]}
    return dumps(head), parts


def join(index: dict[str, Any], parts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The document `split` cut, from its index message and its parts (by name), as a client puts it together.
    ValueError when a part is missing or of another generation."""
    generation = index["split"]["generation"]
    messages: dict[str, Any] = {}
    for name in index["split"]["parts"]:
        part = parts.get(name)
        if part is None or part.get("generation") != generation:
            raise ValueError(f"part {name} missing or of another generation")
        messages.update(part["messages"])
    document = {key: value for key, value in index.items() if key not in ("messages", "split")}
    document["messages"] = {key: messages[key] for key in index["messages"]}
    return document
