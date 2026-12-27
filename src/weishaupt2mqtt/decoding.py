"""Pure decoding and JSON value helpers for eBUS readings and MQTT payloads."""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from .model import Field, Message
from .writes import slot_time, time_text


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def finite_number(number: int | float) -> bool:
    """Whether a number of a command is a finite float (a JSON integer may be too large for one)."""
    try:
        return math.isfinite(float(number))
    except OverflowError:
        return False


def echo_json(value: Any) -> Any:
    """A value of a command as a result gives it back: NaN and Infinity, which json.loads takes but strict JSON
    has no number for, as the text that was sent (`"NaN"`, `"Infinity"`, `"-Infinity"`)."""
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    return value


def parse_scalar(field: Field, raw_text: str) -> Any:
    """Convert one ebusd field string to a clean JSON scalar (None for absent/replacement)."""
    text = raw_text.strip()
    if not text or text == "-":
        return None
    if field.values is not None:
        # a field that got its list when it was renamed: an ebusd of the release before gives the number. Only there, as
        # a list may name a value by a number that is the key of another
        if field.renamed_from is not None and text not in field.values.values():
            return field.values.get(text, text)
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
    if (
        num.is_integer()
        and (field.divisor is None or field.divisor == 1 or field.divisor < 0)
        and (field.step is None or field.step >= 1)
    ):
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
        if message.name == "LegionellaStartTime":  # quarters of an hour since midnight: 0 is a time here too
            raw = slot_time(raw.strip())
        return True, parse_scalar(f, raw)

    out: dict[str, Any] = {}
    for f in usable:
        raw = raw_values[f.index] if f.index < len(raw_values) else ""
        out[f.name] = parse_scalar(f, raw)
    return True, out


def ranges_to_list(ranges: list[tuple[int, int]]) -> list[str]:
    return [f"{time_text(s)}-{time_text(e)}" for s, e in ranges]
