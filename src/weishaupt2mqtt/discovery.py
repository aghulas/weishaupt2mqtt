"""Device discovery, ebusd definition loading, access-level checks, and checksum probing."""
from __future__ import annotations

import logging
from typing import Any

from .ebusd import EbusdClient, EbusdConnectionError, EbusdError, EbusdInfo
from .model import (
    HYPOTHESIS_LEVEL,
    INSTALL_LEVEL,
    OWN_STATUS_UNDER_MANAGER,
    Hypothesis,
    Model,
    loaded_circuits,
)
from .programs import Program, SlotSpec, program_specs
from .writes import WriteSpec, capability, write_specs

_LOGGER = logging.getLogger(__name__)
PROBE_SETTING = "ka/BlockingTime"
CLOCK_KEY = "broadcast/Datetime"
# Slave addresses of the boilers A to E of a cascade, whatever the definitions cover (before 4.7.0 they have no `f8`)
BOILER_ADDRESSES = frozenset({"08", "18", "38", "78", "f8"})


def listed_circuits(model: Model, info: EbusdInfo) -> list[str]:
    """Circuits of the devices whose slave address ebusd lists, and the broadcasts. Listed is not readable:
    ebusd lists an address it saw on the bus before its scan of the device has loaded a file for it."""
    slaves = [a for a in info.addresses.values() if a.role == "slave" and not a.own]
    loaded = loaded_circuits({a.address: a.files for a in slaves})
    circuits: list[str] = []
    for dev in model.present_devices({a.address for a in slaves}, loaded).values():
        for c in dev.circuits:
            if c.circuit not in circuits:
                circuits.append(c.circuit)
    if "broadcast" not in circuits and "broadcast" in {m.circuit for m in model.messages.values()}:
        circuits.append("broadcast")
    return circuits


async def circuit_readable(client: EbusdClient, circuit: str, model: Model) -> bool:
    """Whether ebusd holds read definitions of the circuit (`find -f -c`, nothing sent to the bus). ebusd compares a
    part of the name: asked for `ga12`, it also lists `ga12_2`, another boiler's. A passive line alone does not count:
    ebusd holds that of `ka/Status` (`broadcast.csv`, loaded with the first device) before the file of the manager.
    It does for a circuit the metadata has no read of (`wcmsol`, definitions 4.11.0): nothing else can show it."""
    heard_only = not any(m.read for m in model.messages.values() if m.circuit == circuit)
    try:
        return any(d.circuit.lower() == circuit and (d.is_read or heard_only and d.is_passive)
                   for d in await client.definitions(circuit))
    except EbusdConnectionError:
        raise
    except EbusdError as err:
        _LOGGER.debug("Could not list the definitions of %s: %s", circuit, err)
        return False


async def boilers_without_definitions(client: EbusdClient, model: Model, info: EbusdInfo
                                      ) -> tuple[list[str], list[str]]:
    """The boiler addresses ebusd lists as slaves and holds no circuit of the metadata for: another make, or an automat
    the definitions do not cover. ebusd names another file there (upstream's `08..hc`), or none although the device
    has answered its scan. One not scanned yet may be a covered boiler: it is not counted, its circuits wait
    (`listed_circuits`). Where the metadata has no circuit at all, no scan can change that. Nothing goes to the bus.

    Returned apart: those that stand, and those identified with no file named, whose file ebusd may be about to load
    (the engine looks again before it names them). Another file named stands: ebusd names a file once it is loaded."""
    found: list[str] = []
    no_file: list[str] = []
    for slave in info.addresses.values():
        if slave.role != "slave" or slave.own or slave.address not in BOILER_ADDRESSES:
            continue
        ours = {c.circuit for d in model.devices.values() for c in d.circuits if c.address == slave.address}
        if slave.files:
            covered = bool(ours & loaded_circuits({slave.address: slave.files}).get(slave.address, set()))
        elif ours and slave.manufacturer is None and slave.ident is None:
            covered = True  # not scanned yet: not known
        else:  # an ebusd that loads its files without a scan names none, and holds the definitions all the same
            covered = any([await circuit_readable(client, circuit, model) for circuit in sorted(ours)])
        if not covered:
            (no_file if ours and not slave.files else found).append(slave.address)
    return sorted(found), sorted(no_file)


async def manager_status_listed(
    client: EbusdClient, model: Model, present_circuits: list[str], previous: bool
) -> bool:
    """Whether ebusd lists `ka/Status` where a system manager and a boiler automat with a status of its own
    are both present (`find -f -c ka`, nothing sent to the bus)."""
    manager = OWN_STATUS_UNDER_MANAGER[0]
    if not model._own_status_under_manager(set(present_circuits)):
        return False
    circuit, name = manager.split("/")
    try:
        return any(d.name == name for d in await client.definitions(circuit))
    except EbusdConnectionError:
        raise
    except EbusdError as err:
        _LOGGER.debug("Could not list the definitions of %s: %s", circuit, err)
        return previous


async def check_access_levels(
    client: EbusdClient,
    model: Model,
    present_circuits: list[str],
    loaded: dict[str, list[Any]],
    prev_install_hidden: list[str],
    hypotheses_here: list[Hypothesis],
    *,
    logger: logging.Logger = _LOGGER,
) -> tuple[list[str], list[str]]:
    """Return `(install_hidden, hypotheses_listed)` and log warnings when ebusd lacks required access levels."""
    listed = {(c, d.name) for c, found in loaded.items() for d in found if d.direction == "w"}
    leveled = [
        m
        for m in model.messages.values()
        if m.circuit in present_circuits and m.write is not None and m.write.level == INSTALL_LEVEL
    ]
    hidden = sorted(m.key for m in leveled if (m.circuit, m.name) not in listed)
    hidden = hidden if leveled and len(hidden) == len(leveled) and listed else []
    if hidden and hidden != prev_install_hidden:
        logger.warning(
            "ebusd lists no write line of the %d installer settings of level %s on this bus: it was "
            "not granted that level, and they stay read only. Start ebusd with --accesslevel=%s "
            "(the add-on's own ebusd has it)",
            len(hidden),
            INSTALL_LEVEL,
            INSTALL_LEVEL,
        )

    if not hypotheses_here:
        return hidden, []
    if not model.experimental:
        logger.info(
            "The definitions %s carry %d experimental reads (hypotheses, level %s) for the devices on "
            "this bus; not read: the experimental reads are off",
            model.version,
            len(hypotheses_here),
            HYPOTHESIS_LEVEL,
        )
        return hidden, []

    names: set[tuple[str, str]] = set()
    for circuit in sorted({h.circuit for h in hypotheses_here}):
        try:
            names |= {(circuit, d.name) for d in await client.definitions(circuit)}
        except EbusdConnectionError:
            raise
        except EbusdError as err:
            logger.debug("Could not list the definitions of %s: %s", circuit, err)
    listed_hyp = sorted(h.key for h in hypotheses_here if (h.circuit, h.name) in names)
    if not listed_hyp:
        logger.warning(
            "Experimental reads are on, but ebusd lists none of the %d hypotheses for this bus: it was "
            "not granted the level %s (--accesslevel=install;%s)",
            len(hypotheses_here),
            HYPOTHESIS_LEVEL,
            HYPOTHESIS_LEVEL,
        )
    else:
        logger.info(
            "Experimental reads on: %d hypotheses read with the settings, read only, published as experimental",
            len(listed_hyp),
        )
    return hidden, listed_hyp


async def probe_checksum(
    client: EbusdClient, specs: dict[str, WriteSpec], placeholders: dict[str, str]
) -> str:
    """Whether ebusd computes the run-time checksum, without writing to the bus."""
    probe_spec = specs.get(PROBE_SETTING) or next(iter(specs.values()), None)
    if probe_spec is None or probe_spec.key not in placeholders:
        return "unknown"
    try:
        val = probe_spec.minimum + probe_spec.step
        if val > probe_spec.maximum:
            val = probe_spec.minimum
        correct = await client.probe_write(probe_spec.telegram(val))
        placeholder = await client.probe_write(
            probe_spec.placeholder_telegram(val, placeholders[probe_spec.key])
        )
        return capability(correct, placeholder)
    except EbusdConnectionError:
        raise
    except EbusdError as err:
        _LOGGER.warning("Checksum capability probe failed: %s", err)
        return "unknown"


def take_definitions(
    model: Model, loaded: dict[str, list[Any]]
) -> tuple[dict[str, WriteSpec], dict[str, str], dict[str, Program], dict[str, SlotSpec], bool]:
    """Build write specs, placeholders, programs, slot specs and clock writability from loaded write definitions."""
    specs, _not_writable, placeholders = write_specs(model, loaded)
    programs, slot_specs, _prog_issues = program_specs(model, loaded)
    message = model.messages.get(CLOCK_KEY)
    clock_writable = bool(
        message is not None
        and message.write is not None
        and message.write.source == "31"
        and any(
            d.name == "Datetime" and d.direction == "w" and d.zz.lower() == "fe" and d.pbsb == "0700"
            for d in loaded.get("broadcast", [])
        )
    )
    return specs, placeholders, programs, slot_specs, clock_writable
