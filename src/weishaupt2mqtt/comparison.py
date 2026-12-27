"""What ebusd reads of a message, compared with the metadata.

ebusd answers the values of a message without their names, and the bridge names them by their position. That holds only
while both have the fields in the same order. From the definitions 5.0.0 `HcMode` has a field more, in the middle: an
ebusd of a release before beside the metadata of one after, or the reverse, would give the flow temperature as the
outside one, or a pump as off while it runs. ebusd does not say which release it runs, so its definitions
(`find -f`, nothing sent to the bus) are compared message by message.

Only what would be read wrong counts. A field with a former name (`renamed_from`), a hidden field with another name,
fields one of the two has more at the end, and another type of number (ebusd gives the value) are no difference. Nor is a
message ebusd does not list: a level it was not granted, a condition on the device, a file it did not load.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

from .ebusd import Definition, EbusdClient, EbusdConnectionError, EbusdError
from .model import Field, Message, Model

_LOGGER = logging.getLogger(__name__)
# Two names of one field the metadata does not state (`renamed_from`), or states only in the release after: the value is the
# same, at the same place. The last pair is planned for the
# definitions 5.0.0.
SAME_FIELD = (
    frozenset({"fluegastemp", "storagetemp"}),  # 3.1.0
    frozenset({"burnerstatus", "powerrequesttaken"}),  # 3.0.0
    frozenset({"fan", "powerrequested"}),  # 3.0.0
    frozenset({"burnerrunning", "burnerheating"}),  # 5.0.0
)


def _same(ours: Field, theirs: str) -> bool:
    return theirs in (ours.name, ours.renamed_from) or frozenset({ours.name, theirs}) in SAME_FIELD


def difference(fields: tuple[Field, ...], definition: Definition) -> str:
    """Why the values ebusd gives with `definition` are not those of `fields`, in words; empty when they are, or when
    ebusd names no field."""
    names = [f.name for f in definition.fields if not f.type.startswith("IGN")]  # an ignored field has no value
    for ours in fields:
        if ours.skip and not ours.guard:  # never published
            continue
        if ours.index >= len(names):
            break
        if not _same(ours, names[ours.index]):
            return (f"value {ours.index + 1} is {names[ours.index]}, {ours.name} in the metadata "
                    f"({len(names)} values, {len(fields)} in the metadata)")
    return ""


def _of(message: Message, name: str, definitions: list[Definition]) -> list[Definition]:
    return [d for d in definitions if d.name == name and (d.is_passive if message.passive else d.is_read)]


async def compare(client: EbusdClient, model: Model, circuits: Iterable[str]) -> tuple[dict[str, str], set[str]]:
    """The messages of `circuits` ebusd has with other fields, with the `difference`, and the circuits compared: not those
    ebusd lists nothing of (it has not loaded their file yet). A message ebusd does not list by its name is compared where
    the bridge reads it instead (`Model.fallbacks`)."""
    listed: dict[str, list[Definition]] = {}

    async def definitions(circuit: str) -> list[Definition]:
        if circuit not in listed:
            try:
                found = await client.definitions(circuit)
            except EbusdConnectionError:
                raise
            except EbusdError as err:
                _LOGGER.debug("Could not list the definitions of %s: %s", circuit, err)
                found = []
            # asked for `ga12`, ebusd also lists `ga12_2`
            listed[circuit] = [d for d in found if d.circuit.lower() == circuit.lower()]
        return listed[circuit]

    different: dict[str, str] = {}
    compared: set[str] = set()
    for circuit in circuits:
        if not await definitions(circuit):
            continue
        compared.add(circuit)
        for message in [m for m in model.messages.values() if m.circuit == circuit and (m.read or m.passive)]:
            found, fields = _of(message, message.name, await definitions(circuit)), message.fields
            if not found:
                for key in model.fallbacks(message):
                    other, _, name = key.partition("/")
                    if found := _of(message, name, await definitions(other)):
                        fields = model.messages[key].fields if key in model.messages else fields
                        break
            differences = [difference(fields, d) for d in found]
            if differences and all(differences):
                different[message.key] = differences[0]
    return different, compared
