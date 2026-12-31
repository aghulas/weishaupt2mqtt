"""MQTT bridge exposing `WeishauptEngine` per docs/mqtt-contract.md."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import Any, Protocol

from . import boiler_writes, descriptor, metadata_parts
from .config import Config
from .ebusd import EbusdConnectionError
from .engine import WeishauptEngine, _now_iso as _now

_LOGGER = logging.getLogger(__name__)
STOP_TIMEOUT = 3.0  # seconds the bridge, when stopped, waits for the broker to take its `offline`
CANCEL_AGAIN = 1.0  # seconds after which a task that goes on although cancelled is cancelled again


class MqttPublisher(Protocol):
    async def publish(self, topic: str, payload: str, *, retain: bool = False, qos: int = 1) -> None: ...


class MqttBridge:
    """Routes MQTT topics to/from `WeishauptEngine`."""

    def __init__(self, config: Config, engine: WeishauptEngine, publisher: MqttPublisher) -> None:
        self.config = config
        self.engine = engine
        self.pub: MqttPublisher = _Bounded(publisher, config.mqtt_max_payload)
        self.base = config.base_topic.strip("/")
        self.tick = 0  # reading passes done on this connection
        self._heard_at: float | None = None  # when what ebusd heard was last taken (`_poll_heard`)
        self._hearing = False  # `_poll_heard` is at work
        self._unblocks: set[asyncio.Task[None]] = set()  # the answers to `boiler_unblock` under way
        self._report_task: asyncio.Task[None] | None = None  # the installation report being read (`report`)
        # circuits ebusd became able to read since the start, still to be read in full (settings, programs, faults)
        self._first_read: list[str] = []
        # errors of the MQTT connection itself: they leave `handle_message` and the reading loop (reconnection)
        self.transport_errors: tuple[type[BaseException], ...] = ()
        self._state: str | None = None  # last `bridge/state` published
        self._health_lock = asyncio.Lock()  # one `publish_health` at a time: the reading loop and `watch_health` call it
        self._info: str | None = None  # last `bridge/info` published
        self._descriptor: str | None = None  # last `bridge/descriptor` published ("" when it was cleared)
        self._metadata: str | None = None  # last `bridge/metadata` published (the index of the parts)
        self._parts: dict[str, str] = {}  # the parts `bridge/metadata/<circuit>/<n>` published on this connection
        self._cleared: set[tuple[str, str]] = set()  # weekly programs cleared (`_clear_module_programs`)
        self._mismatched: set[str] = set()  # as published: messages left out of the metadata, circuits without a room unit (`_publish_mismatched`)
        self._stated: set[str] = set()  # circuits whose `<circuit>/state` was published on this connection
        # `<circuit>/state` retained by the broker from an earlier run, while this connection has not published it
        self._retained: dict[str, dict[str, Any]] = {}

    def topic(self, suffix: str) -> str:
        return f"{self.base}/{suffix.lstrip('/')}"

    def subscriptions(self) -> list[str]:
        return [
            self.topic(boiler_writes.STATE_TOPIC),  # what an earlier run left of a boiler write: before any command
            self.topic("bridge/config/set"),
            self.topic("+/set"),
            self.topic("+/installer/set"),
            self.topic("+/program/+/set"),
            self.topic("+/boiler/set"),
            # the retained states of an earlier run, to take out what they hold under a former name
            self.topic("+/state"),
            # the retained metadata parts of an earlier run, to clear those the index no longer lists
            self.topic(f"{metadata_parts.TOPIC}/+/+"),
        ]

    async def publish_startup(self) -> None:
        self._state = self._info = self._descriptor = self._metadata = None
        self._parts = {}
        self._stated = set()
        self._retained = {}
        self._cleared = set()
        self._mismatched = {*self.engine.mismatched, *self.engine.not_room_units()}
        # the states of an earlier connection of this run (none at the start of the bridge), before `online` as in
        # `publish_health`
        await self._judge_states()
        await self._publish_states()
        await self.publish_health()
        await self.publish_metadata()
        await self.publish_descriptor()
        await self._clear_module_programs()
        await self._publish_read()
        # Not before this run has something to say: it would cover what an earlier run left in the broker.
        writer = self.engine.boiler_writes
        writer.publish_state, writer.publish_result = self.publish_boiler_state, self._boiler_result
        if writer.has_state:
            await self.publish_boiler_state(writer.state())

    async def _clear_module_programs(self) -> None:
        """Clear the retained weekly programs of a room unit where a heating module answers now, and those ebusd has with
        other fields, also those of an earlier run: once per connection, and again when a program was back meanwhile."""
        gone = {*self.engine.programs_of_modules(), *self.engine.programs_left_out()}
        for circuit, program_id in sorted(gone - self._cleared):
            await self.pub.publish(self.topic(f"{circuit}/program/{program_id}"), "", retain=True, qos=1)
        self._cleared = gone

    async def _publish_read(self) -> None:
        """The programs and fault memories read on an earlier connection (none at the start of the bridge). Like a state,
        each is published when it changes: one that changed while the connection failed, sent or not, would not
        reach the broker before its next change, and a broker that restarted may have lost the retained ones."""
        engine = self.engine
        for circuit, programs in list(engine.programs_state.items()):
            for program_id in list(programs):
                await self.publish_program(circuit, program_id)
        for circuit in list(engine.faults_state):
            await self.publish_faults(circuit)

    async def _publish_states(self) -> None:
        for circuit, state in list(self.engine.states.items()):
            if "_updated" in state:  # else its first reading was cut short: published once it is read
                await self.publish_circuit_state(circuit)

    async def _judge_states(self) -> bool:
        """`WeishauptEngine.judge_states`. False when ebusd does not answer: the bridge is `offline` then."""
        try:
            await self.engine.judge_states()
        except EbusdConnectionError as err:
            _LOGGER.warning("ebusd does not answer: %s", err)
            return False
        return True

    def _fits(self, topic: str, payload: str) -> bool:
        """Whether `payload` is within `mqtt_max_payload`. A broker closes the connection of a client that sends a
        packet over its limit, and the bridge would send it again at each reconnection and publish nothing else
        (0.5.0 with the experimental reads: `bridge/metadata` of 3 MB): a message too big is logged, not sent."""
        size = metadata_parts.size(payload)
        if size <= self.config.mqtt_max_payload:
            return True
        _LOGGER.error("Not published: %s would be %d bytes, over mqtt_max_payload (%d)", topic, size,
                      self.config.mqtt_max_payload)
        return False

    async def publish_metadata(self) -> None:
        """Publish `bridge/metadata` if it changed (at startup, when a circuit appears, when ebusd lists other
        hypotheses): the metadata of the circuits present, in parts of 256 KiB at most (`metadata_parts`). The parts that changed go first, then the index, then the parts of the earlier index
        that the new one does not list are cleared."""
        index, parts = metadata_parts.split(self.engine.filtered_metadata(),
                                            metadata_parts.part_limit(self.config.mqtt_max_payload))
        if index == self._metadata:
            return
        if not self._fits(self.topic(metadata_parts.TOPIC), index):
            return
        # the new names are known before the first part goes out: a part of an earlier run delivered meanwhile is
        # compared with them (`_metadata_part`)
        before, self._parts = self._parts, parts
        for name, payload in parts.items():
            topic = self.topic(f"{metadata_parts.TOPIC}/{name}")
            if before.get(name) != payload and self._fits(topic, payload):
                await self.pub.publish(topic, payload, retain=True, qos=1)
        self._metadata = index
        await self.pub.publish(self.topic(metadata_parts.TOPIC), index, retain=True, qos=1)
        for name in sorted(set(before) - set(parts)):
            await self.pub.publish(self.topic(f"{metadata_parts.TOPIC}/{name}"), "", retain=True, qos=1)

    async def _metadata_part(self, name: str, raw_payload: str | bytes, retained: bool) -> None:
        """A part of `bridge/metadata` the broker holds (subscription `bridge/metadata/+/+`): one the index of this
        connection does not list is of an earlier run, and cleared. Only a message the broker delivers as retained
        (at subscription) is looked at: the bridge's own parts come back to it unretained, while it publishes."""
        if not retained or not raw_payload or self._metadata is None or name in self._parts:
            return
        _LOGGER.info("Clearing the retained metadata part %s of an earlier run", name)
        await self.pub.publish(self.topic(f"{metadata_parts.TOPIC}/{name}"), "", retain=True, qos=1)

    async def publish_descriptor(self) -> None:
        """Publish `bridge/descriptor` if it changed (at startup, and when a circuit appears: its write levels
        depend on the definitions ebusd loaded), in compact JSON. A descriptor that cannot be built, or over
        `mqtt_max_payload`, is logged and the retained one is cleared: it must never stop the bridge, nor leave a
        document of another state behind."""
        try:
            payload = metadata_parts.dumps(self.engine.descriptor())
        except self.transport_errors:
            raise
        except Exception:  # noqa: BLE001 - the descriptor is an addition: reading and writing go on without it
            _LOGGER.exception("The regulation descriptor could not be built; none is published")
            payload = ""
        if payload and not self._fits(self.topic(descriptor.TOPIC), payload):
            payload = ""
        if payload != self._descriptor:
            self._descriptor = payload
            await self.pub.publish(self.topic(descriptor.TOPIC), payload, retain=True, qos=1)

    async def publish_bridge_info(self) -> None:
        self._info = json.dumps(self.engine.bridge_info(), ensure_ascii=False)
        await self.pub.publish(self.topic("bridge/info"), self._info, retain=True, qos=1)

    async def publish_health(self) -> None:
        """Publish `bridge/state` and `bridge/info` if they changed. `online` means values are being read:
        ebusd answers, it has a signal on the bus and the reading loop works (`health` in `bridge/info`).

        Back from `offline`, the states read are published again first, `_silent` as of now: it dates from before. Then
        `bridge/info`, which names the run, then `bridge/state`: at `online` a client knows which states still count."""
        async with self._health_lock:
            info = self.engine.bridge_info()
            if info["health"]["ok"] and self._state == "offline":
                if await self._judge_states():
                    await self._publish_states()
                info = self.engine.bridge_info()  # ebusd may be gone again
            state = "online" if info["health"]["ok"] else "offline"
            if state != self._state:
                if self._state is not None:
                    _LOGGER.warning("Bridge state %s: %s", state, info["health"]["reason"] or "reading again")
            if json.dumps(info, ensure_ascii=False) != self._info:
                await self.publish_bridge_info()
            if state != self._state:
                self._state = state
                await self.pub.publish(self.topic("bridge/state"), state, retain=True, qos=1)

    async def publish_offline(self) -> None:
        """Before a deliberate disconnection: the broker only sends the last will on an unexpected one."""
        self._state = "offline"
        await self.pub.publish(self.topic("bridge/state"), "offline", retain=True, qos=1)

    def _due(self, interval: float) -> bool:
        return self.tick % self.config.poll_passes(interval) == 0

    async def _poll_states(self, *classes: str, circuits: list[str] | None = None) -> None:
        changed = (
            await self.engine.poll_messages(classes)
            if circuits is None
            else await self.engine.poll_messages(classes, circuits)
        )
        for circuit in changed:
            await self.publish_circuit_state(circuit)

    async def _poll_heard(self) -> None:
        """Take what ebusd heard on the bus (the passive messages), from its memory: nothing is sent to the bus."""
        self._hearing = True
        try:
            await self._poll_states("passive")
        finally:
            self._hearing = False
            self._heard_at = self.engine._monotonic()

    def _heard_due(self) -> bool:
        return (not self._hearing and self._heard_at is not None
                and self.engine._monotonic() - self._heard_at >= self.config.poll_passive_interval)

    async def _refresh_devices(self) -> None:
        engine = self.engine
        checksum, listed = engine.checksum_capability, list(engine.hypotheses_listed)
        uncovered, reachable = engine.boilers_without_definitions, engine.ebusd_reachable
        manager = engine.system_manager
        new = await engine.refresh_devices()
        if (new or engine.checksum_capability != checksum or engine.hypotheses_listed != listed
                or engine.system_manager != manager):
            await self.publish_bridge_info()
            await self.publish_metadata()
            await self.publish_descriptor()
            await self._clear_module_programs()
        await self._publish_mismatched()
        self._first_read += [circuit for circuit in new if circuit not in self._first_read]
        if engine.boilers_without_definitions != uncovered or engine.ebusd_reachable != reachable:
            await self.publish_health()  # now: a pass can be long

    async def _publish_mismatched(self) -> None:
        """What describes the messages, when ebusd was found to have others with other fields, or no more: also in the
        middle of a pass (`WeishauptEngine._in_order`). The same when a heating module was found in place of a room unit."""
        now = {*self.engine.mismatched, *self.engine.not_room_units()}
        if now == self._mismatched:
            return
        self._mismatched = now
        await self.publish_bridge_info()
        await self.publish_metadata()
        await self.publish_descriptor()
        await self._clear_module_programs()

    async def _poll_programs(self, circuits: list[str] | None = None) -> None:
        changed = (
            await self.engine.poll_programs()
            if circuits is None
            else await self.engine.poll_programs(circuits)
        )
        for circuit, program_id in changed:
            await self.publish_program(circuit, program_id)

    async def _poll_faults(self, circuits: list[str] | None = None) -> None:
        changed = (
            await self.engine.poll_faults()
            if circuits is None
            else await self.engine.poll_faults(circuits)
        )
        for circuit in changed:
            await self.publish_faults(circuit)

    async def _poll_first_read(self) -> None:
        # A circuit ebusd became able to read (its scan succeeded late): read it in full now rather than at the
        # next hourly pass of the settings. What the pass already read comes from ebusd's cache.
        circuits, self._first_read = self._first_read, []
        self.engine.begin_full_read(circuits)
        # one ebusd has lost again meanwhile (it restarted) stays in `unread` (`_poll_unread`)
        circuits = [circuit for circuit in await self.engine.unread_circuits() if circuit in circuits]
        await self._poll_states("cyclic", "on_demand", circuits=circuits)
        await self._poll_programs(circuits)
        await self._poll_faults(circuits)
        # a device there now can make a broadcast message of an earlier run's state superseded
        for circuit in list(self._retained):
            await self.clean_retained(circuit)

    async def _poll_unread(self) -> None:
        # What a full read had not reached when ebusd stopped answering or the bus lost its signal, or could not read (nothing,
        # as a rule), and what a write may have changed: read now rather than at the next hourly pass, each
        # circuit once ebusd holds its definitions again.
        # Only what is missing, so that an ebusd that keeps going away is never asked for the same settings again and again.
        engine = self.engine
        engine.take_followers()
        circuits = await engine.unread_circuits()
        if not circuits:
            return
        _LOGGER.info("Reading what is still to be read: %s", circuits)
        try:
            for circuit in await engine.poll_messages(("on_demand",), circuits, unread=True):
                await self.publish_circuit_state(circuit)
            for circuit, program_id in await engine.poll_programs(circuits, unread=True):
                await self.publish_program(circuit, program_id)
            for circuit in await engine.poll_faults(circuits, unread=True):
                await self.publish_faults(circuit)
        except self.transport_errors:
            raise
        except Exception:
            if engine.ebusd_reachable:  # failed for another reason: not tried again before the hourly pass
                engine.unread = {key for key in engine.unread if key.split("/", 1)[0] not in circuits}
            raise

    async def _sync_clock_periodic(self) -> None:
        entry = await self.engine.sync_clock(periodic=True)
        await self.pub.publish(self.topic("bridge/journal"), json.dumps(entry, ensure_ascii=False), retain=False, qos=1)

    async def poll_pass(self) -> None:
        """One reading pass. Each step is tried on its own: the exception of one is logged, kept for `bridge/info`
        (`health.reason` = `reading_failed`) and does not stop the others, nor the next pass. An ebusd that does
        not answer ends the pass at once."""
        engine, config = self.engine, self.config
        errors: list[str] = []

        async def step(name: str, action: Any, always: bool = False) -> None:
            if not (always or engine.ebusd_reachable):
                return
            engine.touch()
            try:
                await action()
            except self.transport_errors:
                raise
            except Exception as err:  # noqa: BLE001 - the reading loop must outlive any failure of a pass
                _LOGGER.exception("Reading pass %d, step %s failed", self.tick, name)
                # An ebusd that went away is `ebusd_unreachable` until it answers again. Kept as an error of the pass, it
                # would hold the bridge offline to the end of the next one, minutes long when it reads what was left.
                if engine.ebusd_reachable or not isinstance(err, EbusdConnectionError):
                    errors.append(f"{name}: {type(err).__name__}: {err}")

        reader = asyncio.current_task()
        looking = False  # `look_again` is at work: its own reads only look for the boilers held back

        async def look_again() -> None:
            # Before each read of this pass. The first pass reads everything and lasts up to a quarter of an hour on
            # a noisy bus, the hourly one several minutes: a circuit ebusd becomes able to read meanwhile is taken
            # within a minute, as between passes, and read in full at once. What it costs is ebusd's own answers
            # (`info`, `find`), nothing on the bus. Only from this pass, not from a command run meanwhile.
            #
            # What ebusd hears is taken at its own interval too. Just after a restart ebusd has heard nothing yet: taken
            # only at the start of a pass, the broadcast values (`em2/HcMode`: pump, mixer, heating) were missing until
            # the end of the first one, and Home Assistant showed those of before the restart.
            nonlocal looking
            if asyncio.current_task() is not reader:
                return
            if self._heard_due():  # also while a circuit taken late is read in full, which is long too
                await step("passive", self._poll_heard)
            # not from inside `_poll_heard`: a device found there would be read in full before it goes on
            if self._hearing:
                return
            if looking:  # a circuit just found is read in full: what is found meanwhile is read after it
                if engine.boilers_due():
                    await step("devices", self._refresh_devices)
                return
            if not (engine.waiting_circuits and engine.devices_due()) and not engine.boilers_due():
                return
            looking = True
            try:
                await step("devices", self._refresh_devices)
                while self._first_read and engine.ebusd_reachable:
                    await step("first read", self._poll_first_read)
            finally:
                looking = False

        engine.before_read = look_again
        try:
            if self._due(config.poll_cyclic_interval) or not engine.ebusd_reachable or engine.signal_lost \
                    or engine.boilers_due():
                await step("devices", self._refresh_devices, always=True)
            await step("passive", self._poll_heard)
            await look_again()  # not done during the step before
            if self._due(config.poll_cyclic_interval):
                await step("cyclic", lambda: self._poll_states("cyclic"))
            settings, memories = self._due(config.poll_program_interval), self._due(config.poll_faults_interval)
            engine.begin_full_read(settings=settings, faults=memories)
            # Only of the circuits ebusd can read now. It may have restarted, also unnoticed in the pause before this
            # pass, and hold no definitions of the others until it has scanned them: they stay in `unread`.
            circuits = await engine.unread_circuits() if (settings or memories) and engine.ebusd_reachable else []
            if settings:
                await step("settings", lambda: self._poll_states("on_demand", circuits=circuits))
                await step("programs", lambda: self._poll_programs(circuits))
                if memories and engine.ebusd_reachable:
                    self._first_read = []  # every present circuit has just been read in full, or is in `unread`
            if memories:
                await step("faults", lambda: self._poll_faults(circuits))
            if self._first_read:
                await step("first read", self._poll_first_read)
            await step("unread", self._poll_unread)
            if engine.clock_due():
                await step("clock", self._sync_clock_periodic)
        finally:
            engine.before_read = None
            self.tick += 1
            engine.touch()
            engine.read_error = "; ".join(errors) or None
        await self._publish_mismatched()
        await self.publish_health()

    async def poll_loop(self) -> None:
        """Reading passes for as long as the connection lasts. Only cancellation and a failure of the MQTT
        connection end it."""
        while True:
            try:
                await self.poll_pass()
            except self.transport_errors:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Reading pass failed outside its steps")
            await asyncio.sleep(self.config.poll_passive_interval)

    async def watch_health(self, period: float = 30.0) -> None:
        """Beside the reading loop: publish the state when it changes while a pass is long or stuck."""
        while True:
            await asyncio.sleep(period)
            await self.publish_health()

    async def publish_circuit_state(self, circuit: str) -> None:
        state = self.engine.states.get(circuit)
        if state is not None:
            self._stated.add(circuit)
            self._retained.pop(circuit, None)
            await self.pub.publish(
                self.topic(f"{circuit}/state"),
                json.dumps({**state, "_run": self.engine.run}, ensure_ascii=False),
                retain=True,
                qos=0,
            )

    async def publish_program(self, circuit: str, program_id: str) -> None:
        prog = self.engine.programs_state.get(circuit, {}).get(program_id)
        if prog is not None:
            await self.pub.publish(
                self.topic(f"{circuit}/program/{program_id}"),
                json.dumps(prog, ensure_ascii=False),
                retain=True,
                qos=0,
            )

    async def publish_faults(self, circuit: str) -> None:
        data = self.engine.faults_state.get(circuit)
        if data is not None:
            await self.pub.publish(
                self.topic(f"{circuit}/faults"),
                json.dumps(data, ensure_ascii=False),
                retain=True,
                qos=0,
            )

    async def clean_retained(self, circuit: str) -> None:
        """Republish the retained state of an earlier run without the keys under a name the metadata no longer gives
        them (`Model.former_names`), every other key as it was. A device whose reads fail keeps its retained state;
        what it holds under `HolidayStartThird`, or a `broadcast/KaStatus` that `ka/Status` or `ob/Status` takes
        over, is not shown as current next to the values under their new names. Nor is a message no longer read because
        ebusd has it with other fields."""
        state = self._retained.get(circuit)
        if state is None or circuit in self._stated:
            return
        stale = self.engine.model.former_names(circuit, state, self.engine.present_circuits, self.engine.manager_status)
        stale += [name for name in state if f"{circuit}/{name}" in self.engine.mismatched and name not in stale]
        if not stale:
            return
        for name in stale:
            message, _, fld = name.partition(".")
            if fld:
                state[message] = {k: v for k, v in state[message].items() if k != fld}
            else:
                state.pop(message, None)
        _LOGGER.info("Retained %s/state of an earlier run: former names taken out: %s", circuit, ", ".join(stale))
        if not [k for k in state if not k.startswith("_")] and not any(
                m.circuit == circuit for m in self.engine.model.messages.values()):
            # a circuit the metadata no longer has (definitions 3.7.0: `sol` became `wrsol`), every value of it under
            # its new name: the retained topic is cleared rather than left with its time alone
            _LOGGER.info("Retained %s/state of an earlier run: the circuit is renamed, topic cleared", circuit)
            await self.pub.publish(self.topic(f"{circuit}/state"), "", retain=True, qos=0)
            return
        await self.pub.publish(self.topic(f"{circuit}/state"), json.dumps(state, ensure_ascii=False), retain=True, qos=0)

    async def _retained_state(self, circuit: str, raw_payload: str | bytes) -> None:
        # Never answered: a state is not a command. Only a state this connection has not published is cleaned.
        if circuit == "bridge":
            return
        text = raw_payload.decode("utf-8", errors="replace") if isinstance(raw_payload, bytes) else raw_payload
        try:
            state = json.loads(text) if text else None
        except ValueError:
            return
        if not isinstance(state, dict):
            return
        # also when a broadcast value was published just before: the state kept from the earlier run comes all the same
        self.engine.take_retained_state(circuit, state)
        if circuit not in self._stated:
            self._retained[circuit] = state
            await self.clean_retained(circuit)

    async def handle_message(self, topic: str, raw_payload: str | bytes, *, retained: bool = False) -> None:
        """Handle an incoming MQTT command. No exception of a handler leaves this method (only a failure of the
        MQTT connection does): it is logged and answered as `status: "error", reason: "internal_error"`.

        `retained`: the broker delivered a message it kept from before this connection. A command is never taken
        from one (see `_refuse_retained_command`); only the retained states are read."""
        try:
            parts_prefix = self.topic(metadata_parts.TOPIC) + "/"
            if topic.startswith(parts_prefix):
                await self._metadata_part(topic[len(parts_prefix):], raw_payload, retained)
                return
            if topic == self.topic(boiler_writes.STATE_TOPIC):
                await self._retained_boiler_state(raw_payload, retained)
                return
            if retained and await self._refuse_retained_command(topic, raw_payload):
                return
            await self._dispatch(topic, raw_payload)
        except self.transport_errors:
            raise
        except Exception as err:  # noqa: BLE001 - one bad command must not take the command loop down
            _LOGGER.exception("Command on %s failed", topic)
            first = topic[len(self.base) + 1:].split("/")[0] if topic.startswith(self.base + "/") else "bridge"
            await self.pub.publish(
                self.topic(f"{first}/result"),
                json.dumps({"status": "error", "reason": "internal_error", "detail": f"{type(err).__name__}: {err}"}),
                retain=False,
                qos=1,
            )

    async def _refuse_retained_command(self, topic: str, raw_payload: str | bytes) -> bool:
        """A command the broker kept retained (`bridge/config/set`, `<circuit>/set`, `/installer/set`,
        `/program/<id>/set`) is not carried out: commands are published unretained, and a retained one would be
        carried out again at every start (from 0.4.1; up to 0.4.0 a retained `{"writes_enabled": true}` turned
        writes on at each start, whatever the options). It is logged and taken out of the broker (an empty retained
        message on its topic). Returns whether the message was such a command."""
        if not topic.startswith(self.base + "/") or topic.endswith("/state"):
            return False
        if not raw_payload:
            return True  # the broker only keeps a retained message with a payload: nothing to clear
        _LOGGER.warning("Retained command on %s ignored and cleared from the broker: commands must be published "
                        "unretained", topic)
        await self.pub.publish(topic, "", retain=True, qos=1)
        return True

    async def _start_report(self, payload: dict[str, Any]) -> None:
        """`{"report": true}`: the installation report's list read once, answered on `bridge/result` with
        `report` when done. Nothing of the request is read but `true`: the list is the bridge's own."""
        corr = payload.get("correlation_id")
        base = {"timestamp": _now(), "correlation_id": corr, "kind": "bridge_config"}
        if payload["report"] is not True or set(payload) - {"report", "correlation_id"}:
            reason, detail = "invalid_payload", "report must be true, alone with an optional correlation_id"
        elif self._report_task is not None and not self._report_task.done():
            reason, detail = "report_running", "an installation report is being read"
        else:
            self._report_task = asyncio.create_task(self._run_report(base), name="installation report")
            return
        await self.pub.publish(self.topic("bridge/result"),
                               json.dumps({**base, "status": "refused", "reason": reason, "detail": detail}),
                               retain=False, qos=1)

    async def _start_check(self, payload: dict[str, Any]) -> None:
        """`{"check": ["<circuit>/<message>", ...]}`: a few messages read now, twice, answered on `bridge/result` with
        `check`. Names of the metadata only. One at a time, and none beside an installation report or a write to a
        boiler."""
        base = {"timestamp": _now(), "correlation_id": payload.get("correlation_id"), "kind": "bridge_config"}
        try:
            if set(payload) - {"check", "correlation_id"}:
                raise ValueError("check goes alone, with an optional correlation_id")
            keys = self.engine.check_keys(payload["check"])
        except ValueError as err:
            reason, detail = "invalid_payload", str(err)
        else:
            if self._report_task is not None and not self._report_task.done():
                reason, detail = "report_running", "an installation report or another check is being read"
            elif self.engine.boiler_writes.running is not None:
                reason, detail = "boiler_write_running", "a setting of a boiler is being written"
            else:
                self._report_task = asyncio.create_task(self._run_check(base, keys), name="field check")
                return
        await self.pub.publish(self.topic("bridge/result"),
                               json.dumps({**base, "status": "refused", "reason": reason, "detail": detail}),
                               retain=False, qos=1)

    async def _run_check(self, base: dict[str, Any], keys: list[str]) -> None:
        try:
            result = {**base, "status": "ok", "changed": {}, "check": await self.engine.field_check(keys)}
        except Exception as err:  # noqa: BLE001 - answered, never left without a result
            _LOGGER.warning("Field check failed: %s: %s", type(err).__name__, err)
            result = {**base, "status": "error", "reason": "check_failed", "detail": f"{type(err).__name__}: {err}"}
        try:
            await self.pub.publish(self.topic("bridge/result"), json.dumps(result, ensure_ascii=False), retain=False, qos=1)
        except self.transport_errors:
            _LOGGER.warning("Field check finished after MQTT disconnected; result not published")

    async def _run_report(self, base: dict[str, Any]) -> None:
        try:
            raw = await self.engine.installation_report()
            result = {**base, "status": "ok", "changed": {}, "report": raw}
        except Exception as err:  # noqa: BLE001 - answered, never left without a result
            _LOGGER.exception("Installation report failed")
            result = {**base, "status": "error", "reason": "report_failed", "detail": f"{type(err).__name__}: {err}"}
        try:
            await self.pub.publish(self.topic("bridge/result"), json.dumps(result, ensure_ascii=False), retain=False, qos=1)
        except self.transport_errors:
            _LOGGER.warning("Installation report finished after MQTT disconnected; result not published")

    async def _publish_command_result(self, circuit: str, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False)
        await self.pub.publish(self.topic(f"{circuit}/result"), encoded, retain=False, qos=1)
        await self.pub.publish(self.topic("bridge/journal"), encoded, retain=False, qos=1)

    async def _handle_bridge_config_cmd(self, payload: dict[str, Any]) -> None:
        if "report" in payload:
            await self._start_report(payload)
            return
        if "check" in payload:
            await self._start_check(payload)
            return
        if "boiler_unblock" in payload:  # waits for a status of the boiler: the other commands do not
            task = asyncio.create_task(self._bridge_config(payload), name="boiler unblock")
            self._unblocks.add(task)
            task.add_done_callback(self._unblock_done)
            return
        await self._bridge_config(payload)

    def _unblock_done(self, task: asyncio.Task[None]) -> None:
        self._unblocks.discard(task)
        if not task.cancelled() and (err := task.exception()) is not None:
            _LOGGER.warning("The answer to boiler_unblock was not published: %s: %s", type(err).__name__, err)

    async def _bridge_config(self, payload: dict[str, Any]) -> None:
        res = await self.engine.handle_bridge_config(payload)
        await self.pub.publish(self.topic("bridge/result"), json.dumps(res, ensure_ascii=False), retain=False, qos=1)
        if "clock" in res:
            await self.pub.publish(
                self.topic("bridge/journal"), json.dumps(res["clock"], ensure_ascii=False), retain=False, qos=1
            )
        await self.publish_bridge_info()
        if "boiler_unblock" in res.get("changed", {}):
            await self.publish_boiler_state(self.engine.boiler_writes.state())
            for circuit in sorted({key.split("/")[0] for key in self.engine.boiler_writes.specs}):
                await self.publish_circuit_state(circuit)  # read again before the block went
        for item in res.get("changed", {}).get("refreshed", []):
            message = self.engine.model.messages[item]
            # a slot or an entry is shown in its weekly program or fault memory, not in the state
            if message.kind == "program_slot" and message.group is not None:
                await self.publish_program(message.circuit, message.group)
            elif message.family == "fault_history":
                await self.publish_faults(message.circuit)
            else:
                await self.publish_circuit_state(message.circuit)

    async def _handle_setting_cmd(self, circuit: str, topic_level: str, payload: dict[str, Any]) -> None:
        confirm = payload.get("confirm") is True
        corr = payload.get("correlation_id")
        control_keys = {"confirm", "correlation_id"}
        settings = {k: v for k, v in payload.items() if k not in control_keys}
        if not settings:
            await self.pub.publish(
                self.topic(f"{circuit}/result"),
                json.dumps(
                    {
                        "correlation_id": corr,
                        "circuit": circuit,
                        "status": "refused",
                        "reason": "invalid_payload",
                        "detail": "no settings in payload",
                    }
                ),
                retain=False,
                qos=1,
            )
            return

        any_written = False
        for name, value in settings.items():
            res = await self.engine.write_setting(
                circuit,
                name,
                value,
                topic_level=topic_level,  # type: ignore[arg-type]
                confirm=confirm,
                correlation_id=corr,
            )
            await self._publish_command_result(circuit, res)
            if res.get("status") == "ok":
                any_written = True
        if any_written:
            await self.publish_circuit_state(circuit)
            await self.publish_bridge_info()

    async def publish_boiler_state(self, state: dict[str, Any]) -> None:
        await self.pub.publish(self.topic(boiler_writes.STATE_TOPIC), json.dumps(state, ensure_ascii=False), retain=True, qos=1)

    async def _boiler_result(self, circuit: str, result: dict[str, Any]) -> None:
        await self._publish_command_result(circuit, result)
        if result["status"] != "in_progress":
            await self.publish_circuit_state(circuit)
            await self.publish_bridge_info()

    async def _retained_boiler_state(self, raw_payload: str | bytes, retained: bool) -> None:
        """What the broker holds of a boiler write when the bridge subscribes. The bridge's own messages come back to it
        unretained: they are left alone."""
        if not retained or not raw_payload:
            return
        try:
            payload = json.loads(raw_payload)
        except ValueError:
            payload = None
        if self.engine.boiler_writes.take_retained(payload):
            await self.publish_boiler_state(self.engine.boiler_writes.state())
            await self.publish_bridge_info()

    async def _handle_boiler_cmd(self, circuit: str, payload: dict[str, Any]) -> None:
        """`<circuit>/boiler/set`: the checks that need no traffic are answered at once, the rest runs beside the command
        loop for some three minutes and answers with the same `correlation_id`. The task belongs to the engine: it goes on
        when the connection to the broker is lost."""
        writer = self.engine.boiler_writes
        checked = writer.request(circuit, payload)
        if isinstance(checked, dict):
            await self._publish_command_result(circuit, checked)
        elif writer.task is not None and not writer.task.done():
            busy = {"status": "refused", "reason": "boiler_write_running"}
            await self._publish_command_result(circuit, {**writer.base(circuit, payload), **busy})
        else:
            writer.task = asyncio.create_task(writer.run(circuit, payload), name="boiler write")

    async def _handle_program_cmd(self, circuit: str, program_id: str, payload: dict[str, Any]) -> None:
        res = await self.engine.write_program(
            circuit, program_id, payload.get("days"), correlation_id=payload.get("correlation_id")
        )
        await self._publish_command_result(circuit, res)
        if res.get("status") == "ok" or res.get("slots_written", 0) > 0:
            if res["status"] != "error":  # ebusd or the bus has just failed: the next pass reads it
                changed = await self.engine.poll_programs([circuit])
                for c, pid in changed:
                    await self.publish_program(c, pid)
            await self.publish_bridge_info()

    async def _dispatch(self, topic: str, raw_payload: str | bytes) -> None:
        prefix = self.base + "/"
        if not topic.startswith(prefix):
            return
        parts = topic[len(prefix):].split("/")
        if len(parts) == 2 and parts[1] == "state":
            await self._retained_state(parts[0], raw_payload)
            return

        text = raw_payload.decode("utf-8", errors="replace") if isinstance(raw_payload, bytes) else raw_payload
        if not text:
            return  # an empty message clears a retained one (also the bridge's own clearing): no command

        result_topic = self.topic("bridge/result") if parts[0] == "bridge" else self.topic(f"{parts[0]}/result")
        try:
            payload = json.loads(text)
        except ValueError as err:
            await self.pub.publish(
                result_topic,
                json.dumps({"status": "refused", "reason": "invalid_payload", "detail": str(err)}),
                retain=False,
                qos=1,
            )
            return

        if not isinstance(payload, dict):
            await self.pub.publish(
                result_topic,
                json.dumps({"status": "refused", "reason": "invalid_payload", "detail": "JSON object required"}),
                retain=False,
                qos=1,
            )
            return

        if parts == ["bridge", "config", "set"]:
            await self._handle_bridge_config_cmd(payload)
        elif (len(parts) == 2 and parts[1] == "set") or (
            len(parts) == 3 and parts[1] == "installer" and parts[2] == "set"
        ):
            await self._handle_setting_cmd(parts[0], "installer" if len(parts) == 3 else "user", payload)
        elif len(parts) == 3 and parts[1] == "boiler" and parts[2] == "set":
            await self._handle_boiler_cmd(parts[0], payload)
        elif len(parts) == 4 and parts[1] == "program" and parts[3] == "set":
            await self._handle_program_cmd(parts[0], parts[2], payload)


class _Bounded:
    """Every message of the bridge goes through here: one over `mqtt_max_payload` (a broker would close the
    connection) is logged and not sent. The documents check their size before (`MqttBridge._fits`), to clear
    what they replace; this catches any other (a `bridge/result` with a large installation report)."""

    def __init__(self, publisher: MqttPublisher, limit: int) -> None:
        self._publisher = publisher
        self._limit = limit

    async def publish(self, topic: str, payload: str, *, retain: bool = False, qos: int = 1) -> None:
        size = metadata_parts.size(payload)
        if size > self._limit:
            _LOGGER.error("Not published: %s would be %d bytes, over mqtt_max_payload (%d)", topic, size, self._limit)
            return
        await self._publisher.publish(topic, payload, retain=retain, qos=qos)


class _AiomqttAdapter:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def publish(self, topic: str, payload: str, *, retain: bool = False, qos: int = 1) -> None:
        await self._client.publish(topic, payload=payload, retain=retain, qos=qos)


def _refused(granted: Any) -> bool:
    """Whether a SUBACK refuses the subscription (reason code 0x80 or above, MQTT 3.1.1 and 5)."""
    try:
        return any(int(getattr(code, "value", code)) >= 0x80 for code in granted)
    except (TypeError, ValueError):
        return False


async def _end(tasks: set[asyncio.Task[None]]) -> None:
    """Cancel the tasks and wait until all have ended. A task can go on although cancelled: `asyncio.wait_for` of Python
    3.11, which the MQTT client uses, swallows a cancellation that comes together with the answer. So whoever is still
    there is cancelled again. A write cut short by the second cancellation counts as one cut short by the first."""
    pending = tasks
    while pending:
        for task in pending:
            task.cancel()
        _, pending = await asyncio.wait(pending, timeout=CANCEL_AGAIN)
    await asyncio.gather(*tasks, return_exceptions=True)  # all done: only takes their exceptions


async def run_forever(config: Config) -> None:
    """Connect to ebusd and MQTT broker and run polling + command loops."""
    import aiomqtt

    engine = WeishauptEngine(config)
    await engine.start(wait_for_slaves=True)
    _LOGGER.info(
        "Connected to ebusd (%s), definitions %s, circuits=%s, checksum=%s",
        engine.info.version if engine.info else "?",
        engine.model.version,
        engine.present_circuits,
        engine.checksum_capability,
    )

    will = aiomqtt.Will(topic=f"{config.base_topic.strip('/')}/bridge/state", payload="offline", qos=1, retain=True)
    while True:
        try:
            async with aiomqtt.Client(
                hostname=config.mqtt_host,
                port=config.mqtt_port,
                username=config.mqtt_username,
                password=config.mqtt_password,
                will=will,
            ) as client:
                bridge = MqttBridge(config, engine, _AiomqttAdapter(client))
                bridge.transport_errors = (aiomqtt.MqttError,)
                try:
                    # not writable while the broker does not let the bridge read what an earlier run left of a boiler write
                    state_topic = bridge.topic(boiler_writes.STATE_TOPIC)
                    engine.boiler_writes.state_readable = False
                    for sub in bridge.subscriptions():
                        if sub == state_topic:
                            engine.boiler_writes.state_readable = not _refused(await client.subscribe(sub, qos=1))
                            continue
                        if sub not in (bridge.topic("+/state"), bridge.topic(f"{metadata_parts.TOPIC}/+/+")):
                            await client.subscribe(sub, qos=1)
                            continue
                        # Only to clean the retained states and metadata parts of an earlier run: a broker that refuses
                        # it leaves them as they are, and the bridge goes on.
                        try:
                            granted = await client.subscribe(sub, qos=1)
                        except aiomqtt.MqttError as err:
                            _LOGGER.warning("No subscription to %s (%s): retained messages left as they are", sub, err)
                        else:
                            if _refused(granted):
                                _LOGGER.warning("The broker refused %s: retained messages left as they are", sub)
                    await bridge.publish_startup()

                    async def listen() -> None:
                        async for message in client.messages:
                            await bridge.handle_message(str(message.topic), message.payload, retained=message.retain)

                    tasks = {
                        asyncio.create_task(bridge.poll_loop(), name="reading loop"),
                        asyncio.create_task(bridge.watch_health(), name="health watch"),
                        asyncio.create_task(listen(), name="command loop"),
                    }
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        await _end(tasks)
                        if bridge._report_task is not None:  # after the command loop, which starts it
                            await _end({bridge._report_task})
                        await _end(set(bridge._unblocks))
                    # None of the three ends by itself: whichever did, say so and start over on a new connection.
                    for task in done:
                        error = task.exception()
                        if error is None or not isinstance(error, aiomqtt.MqttError):
                            _LOGGER.error("The %s ended (%r): restarting on a new connection", task.get_name(), error)
                            await bridge.publish_offline()
                        if error is not None:
                            raise error
                    raise RuntimeError("a loop of the bridge ended")
                except asyncio.CancelledError:
                    # Stopped (Ctrl-C): the connection is closed in order, and the broker does not send the will.
                    with suppress(Exception):
                        await asyncio.wait_for(bridge.publish_offline(), STOP_TIMEOUT)
                    raise
        except asyncio.CancelledError:
            raise
        except (aiomqtt.MqttError, OSError) as err:
            _LOGGER.warning("MQTT connection error (%s); reconnecting in 5 s", err)
            await asyncio.sleep(5.0)
        except Exception as err:  # noqa: BLE001 - already logged with its loop above; never leave the bridge down
            _LOGGER.warning("Bridge loops stopped (%r); starting again in 5 s", err)
            await asyncio.sleep(5.0)
