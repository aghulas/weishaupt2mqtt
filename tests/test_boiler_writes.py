"""The guarded write of a boiler setting (`boiler_writes`) on a simulated automat WTC-A 03.15, with every fault it is
built to stop at. The automat is a model: what it does after a write is assumed, not observed (record
`wtc-a-slot-writes` of the definitions)."""
from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from test_bridge import FakePublisher
from weishaupt2mqtt import boiler_writes
from weishaupt2mqtt.boiler_writes import BLOCKS, BoilerWrites, boiler_specs, check_byte, master_of
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import (
    CommandRefused, Definition, EbusdError, EbusdNotFound, FieldDefinition, check_command, check_slot_write,
)
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.guard import WriteGuard
from weishaupt2mqtt.model import Model

METADATA = Path(__file__).resolve().parent / "data" / "metadata-boiler-trial.json"  # circuit ga315 of a trial build
FIRST = 0x17
# the stored settings of a WTC 25-A 03.15, P42 40 and P43 70, with the check byte the automat had (0x3c)
STORED = bytes.fromhex("4604e56e" "4e5151e50328466214e5ff00" "323704440f1c190096202960" "3c0978d1082df0f114293c1e")
IDLE, BURNING = bytes.fromhex("0100000200"), bytes.fromhex("01067f5222")
MIN = {"setting": "PumpSpeedMin", "value": 41, "expected": 40, "confirm": True}


def line(name: str, slot: str, **changes: Any) -> Definition:
    spec = {"zz": "03", "pbsb": "5004", "id": slot, **changes}
    return Definition("w", "ga315", name, "", (FieldDefinition("value", "m", "UCH", "", "%"),), **spec)


LINES = {"ga315": [line("PumpSpeedMin", "2a"), line("PumpSpeedMax", "2b")]}


class Automat:
    """The part of the ebusd client the sequence uses, over a model of the automat. `fault` names what goes wrong."""

    def __init__(self, fault: str = "") -> None:
        self.fault, self.now, self.sent = fault, 1000.0, []
        self.store = bytearray(STORED)
        self.working = bytearray(self.store[0x20 - FIRST:0x22 - FIRST])
        self.status = IDLE
        self.next_status: list[bytes] = []
        self.later: list[tuple[float, Any]] = []
        self.unread = 0  # reads that fail

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        for due, action in [x for x in self.later if x[0] <= self.now]:
            action()
        self.later = [x for x in self.later if x[0] > self.now]
        await asyncio.sleep(0)

    def seal(self) -> None:
        self.store[0x3C - FIRST] = check_byte(bytes(self.store[:0x3C - FIRST]))

    async def read_from_bus(self, circuit: str, name: str) -> tuple[str, ...]:
        if self.unread:
            self.unread -= 1
            raise EbusdError("read timeout")
        return {"PumpSpeedMin": (str(self.working[0]),), "PumpSpeedMax": (str(self.working[1]),),
                "AutomatPumpSignalRange": ("0", str(self.working[0]), str(self.working[1]))}.get(name, ("0",))

    async def last_bytes(self, circuit: str, name: str) -> tuple[str, bytes]:
        low, high = self.working
        if name == "PumpSpeedMin":
            return "31085003012a", bytes((6, 0x35, low, 0x29, 0x2B, 0x14, 0x14))
        if name == "PumpSpeedMax":
            return "31085003012b", bytes((6, 0x35, high, 0x2A, 0x2D, low, low))
        request, first, size = {"InstallerParameters0": ("233217", 0x17, 4), "InstallerParameters": ("dfb21b", 0x1B, 12),
                                "InstallerParameters2": ("e3b227", 0x27, 12),
                                "InstallerParameters3": ("f7b233", 0x33, 12)}[name]
        return f"3108500003{request}", bytes((size + 1, 0)) + bytes(self.store[first - FIRST:first - FIRST + size])

    async def last_status(self, circuit: str) -> tuple[str, str]:
        if self.fault == "just started" and self.now < 1020:
            raise EbusdNotFound("element not found")
        if self.fault == "no status":
            return "2026-12-28 10:00:00", "f1fe500a05" + self.status.hex()
        turn = int(self.now // 30)
        status = self.status
        if self.next_status and turn > 33:
            status = self.next_status[0]
        return f"turn {turn}", f"f1fe500a{len(status):02x}" + status.hex()

    async def write_slot(self, circuit: str, telegram: str) -> str:
        check_slot_write(f"write -c {circuit} -h {telegram}")
        self.sent.append(telegram)
        fault, slot, value = self.fault, int(telegram[8:10], 16) - 0x2A, int(telegram[10:12], 16)
        if fault == "not found":
            raise EbusdNotFound("element not found")
        if fault in ("nak", "silent"):
            raise EbusdError(f"write failed: {'NAK received' if fault == 'nak' else 'read timeout'}")
        if fault == "ignored":
            return "done"
        self.working[slot] = value
        if fault != "ram only":
            self.store[0x20 - FIRST + slot] = value
        if fault == "other byte":
            self.store[0x30 - FIRST] ^= 1
        if fault == "wrong value":
            self.working[slot] = self.store[0x20 - FIRST + slot] = value + 1
        if fault == "late":
            self.later.append((self.now + 60, self.seal))
        elif fault != "stale":
            self.seal()
        if fault == "reverts":
            def back() -> None:
                self.working[slot] = self.store[0x20 - FIRST + slot] = 40
                self.seal()
            self.later.append((self.now + 60, back))
        if fault == "deaf":
            self.unread = 10**6
        if fault == "lost ack":
            raise EbusdError("write failed: ACK error")
        return "done"


class BoilerCase(unittest.IsolatedAsyncioTestCase):
    def writer(self, fault: str = "", **options: Any) -> tuple[Automat, BoilerWrites, list[dict[str, Any]]]:
        automat = Automat(fault)
        model = Model.load(METADATA)
        guard = WriteGuard(writes_enabled=options.get("writes", True), installer_writes_enabled=options.get("installer", True))
        host = SimpleNamespace(client=automat, model=model, guard=guard, states={"ga315": {"PumpSpeedMin": 40}}, own_address=options.get("own", "31"))
        writer = BoilerWrites(host, options.get("enabled", True), automat.sleep, lambda: automat.now)  # type: ignore[arg-type]
        writer.specs = boiler_specs(model, LINES)
        states: list[dict[str, Any]] = []

        async def publish(state: dict[str, Any]) -> None:
            states.append(state)
        writer.publish_state = publish
        return automat, writer, states

    async def write(self, writer: BoilerWrites, **changes: Any) -> dict[str, Any]:
        return await writer.write("ga315", {**MIN, **changes})


class Sequence(BoilerCase):
    async def test_written(self) -> None:
        for fault in ("", "late", "lost ack", "just started"):
            with self.subTest(fault):
                automat, writer, states = self.writer(fault)
                result = await self.write(writer)
                self.assertEqual((result["status"], result["before"], result["after"], result["applied"]), ("ok", 40, 41, True))
                self.assertEqual(automat.sent, ["03500402" "2a29"])
                self.assertEqual("bus_error" in result, fault == "lost ack")
                self.assertEqual([s["state"] for s in states], ["writing", "idle"])  # the first before the telegram
                self.assertEqual(automat.store[0x3C - FIRST], 0xF2)
                self.assertIsNone(writer.blocked)

    async def test_not_taken(self) -> None:
        for fault in ("nak", "silent", "ignored"):
            with self.subTest(fault):
                automat, writer, _ = self.writer(fault)
                self.assertEqual((await self.write(writer))["status"], "not_taken")
                self.assertEqual(len(automat.sent), 1)  # never sent again
                self.assertIsNone(writer.blocked)

    async def test_doubtful_blocks(self) -> None:
        reasons = {"stale": "check_byte_wrong", "ram only": "value_wrong", "other byte": "other_bytes_changed",
                   "wrong value": "value_wrong", "deaf": "not_read_back", "reverts": "value_wrong"}
        for fault, reason in reasons.items():
            with self.subTest(fault):
                automat, writer, states = self.writer(fault)
                result = await self.write(writer)
                self.assertEqual((result["status"], result["reason"]), ("doubtful", reason))
                self.assertEqual((result["restore"]["setting"], result["restore"]["value"]), ("PumpSpeedMin", 40))
                self.assertEqual(states[-1]["state"], "blocked")
                again = await self.write(writer)
                self.assertEqual((again["status"], again["reason"]), ("refused", "boiler_writes_blocked"))
                self.assertEqual(len(automat.sent), 1)

    async def test_not_sent(self) -> None:
        automat, writer, _ = self.writer("not found")
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"]), ("error", "not_sent"))
        self.assertIsNone(writer.blocked)

    async def test_nothing_sent_without_the_broker(self) -> None:
        automat, writer, _ = self.writer()

        async def lost(_: dict[str, Any]) -> None:
            raise ConnectionError("broker gone")
        writer.publish_state = lost
        result = await self.write(writer)
        self.assertEqual((result["status"], result["reason"], automat.sent), ("error", "not_sent", []))
        self.assertIsNone(writer.blocked)

    async def test_refused_before_sending(self) -> None:
        def broken(automat: Automat) -> None:
            automat.store[0x3C - FIRST] ^= 1

        def differs(automat: Automat) -> None:
            automat.working[0] = 45

        def changed(automat: Automat) -> None:
            automat.working[0] = automat.store[0x20 - FIRST] = 45
            automat.seal()

        def burning(automat: Automat) -> None:
            automat.status = BURNING

        def starts(automat: Automat) -> None:
            automat.next_status = [BURNING]

        def faulty(automat: Automat) -> None:
            automat.status = bytes.fromhex("0121800200")

        def mute(automat: Automat) -> None:
            automat.unread = 1

        def silent(automat: Automat) -> None:
            automat.fault = "no status"
        for change, reason in ((broken, "boiler_check_byte"), (differs, "boiler_store_differs"), (changed, "value_changed"),
                               (burning, "boiler_busy"), (starts, "boiler_busy"), (faulty, "boiler_fault"),
                               (mute, "read_failed"), (silent, "boiler_status_unknown")):
            with self.subTest(change.__name__):
                automat, writer, _ = self.writer()
                change(automat)
                result = await self.write(writer)
                self.assertEqual((result["status"], result["reason"], automat.sent), ("refused", reason, []))
                self.assertIsNone(writer.blocked)

    async def test_bound_of_the_other_setting(self) -> None:
        automat, writer, _ = self.writer()
        for changes, reason in (({"value": 71}, "linked_bound"),
                                ({"setting": "PumpSpeedMax", "value": 39, "expected": 70}, "linked_bound")):
            result = await self.write(writer, **changes)
            self.assertEqual((result["status"], result["reason"], automat.sent), ("refused", reason, []))
        self.assertEqual((await self.write(writer, value=70))["status"], "ok")

    async def test_unchanged(self) -> None:
        automat, writer, _ = self.writer()
        self.assertEqual((await self.write(writer, value=40))["status"], "unchanged")
        self.assertEqual(automat.sent, [])

    async def test_six_in_an_hour(self) -> None:
        automat, writer, _ = self.writer()
        for n in range(6):
            self.assertEqual((await self.write(writer, value=41 - n % 2, expected=40 + n % 2))["status"], "ok")
        self.assertEqual((await self.write(writer))["reason"], "rate_limit")
        automat.now += 3600
        self.assertEqual((await self.write(writer))["status"], "ok")


class Request(BoilerCase):
    async def test_switches(self) -> None:
        for options, reason in (({"writes": False}, "writes_disabled"), ({"installer": False}, "installer_writes_disabled"),
                                ({"enabled": False}, "boiler_writes_disabled"), ({"own": "ff"}, "source_not_own")):
            with self.subTest(reason):
                automat, writer, _ = self.writer(**options)
                self.assertEqual((await self.write(writer))["reason"], reason)
                self.assertEqual(automat.sent, [])

    async def test_confirmation(self) -> None:
        _, writer, _ = self.writer()
        for left_out in ("confirm", "expected"):
            result = writer.request("ga315", {k: v for k, v in MIN.items() if k != left_out})
            assert isinstance(result, dict)
            self.assertEqual((result["status"], result["current"], result["min"], result["max"], result["below"]),
                             ("confirmation_required", 40, 20.0, 99.0, "PumpSpeedMax"))

    async def test_payload(self) -> None:
        _, writer, _ = self.writer()
        for changes, reason in (({"value": 19}, "out_of_range"), ({"value": 100}, "out_of_range"), ({"value": 40.5}, "invalid_step"),
                                ({"value": "41"}, "invalid_payload"), ({"value": True}, "invalid_payload"),
                                ({"value": float("nan")}, "out_of_range"), ({"other": 1}, "invalid_payload"),
                                ({"setting": "InstallerParameters"}, "read_only")):
            with self.subTest(changes):
                result = writer.request("ga315", {**MIN, **changes})
                assert isinstance(result, dict)
                self.assertEqual((result["status"], result["reason"]), ("refused", reason))
        result = writer.request("ga12", MIN)
        assert isinstance(result, dict)
        self.assertEqual(result["reason"], "read_only")


class Restart(BoilerCase):
    async def test_an_unfinished_write_blocks_the_next_run(self) -> None:
        automat, writer, states = self.writer()
        task = asyncio.create_task(self.write(writer))
        while not automat.sent:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        left = json.loads(json.dumps(states[-1]))
        self.assertEqual(left["state"], "writing")
        _, later, _ = self.writer()
        self.assertTrue(later.take_retained(left))
        self.assertEqual((await self.write(later))["reason"], "boiler_writes_blocked")
        assert later.blocked is not None
        self.assertEqual((later.blocked["reason"], later.blocked["before"]), ("interrupted", 40))

    async def test_what_is_kept(self) -> None:
        for payload, blocks in (({"state": "idle"}, False), ({"state": "blocked", "write": {}}, True), (None, True), ({}, True)):
            _, writer, _ = self.writer()
            self.assertEqual(writer.take_retained(payload), blocks)

    async def test_own_state_given_again(self) -> None:
        _, writer, states = self.writer()
        await self.write(writer)
        self.assertFalse(writer.take_retained(states[0]))

    async def test_state_that_arrives_while_a_write_waits(self) -> None:
        automat, writer, states = self.writer()
        task = asyncio.create_task(self.write(writer))
        await asyncio.sleep(0)
        self.assertTrue(writer.take_retained({"state": "writing", "write": {"before": 50}}))
        self.assertEqual((await task)["reason"], "boiler_writes_blocked")
        self.assertEqual((automat.sent, states[-1]["state"], states[-1]["write"]["before"]), ([], "blocked", 50))

    async def test_broker_that_refuses_the_topic(self) -> None:
        _, writer, _ = self.writer()
        writer.state_readable = False
        self.assertEqual((await self.write(writer))["reason"], "boiler_state_unreadable")

    async def test_unblock(self) -> None:
        automat, writer, _ = self.writer("stale")
        await self.write(writer)
        with self.assertRaisesRegex(Exception, "check byte"):
            await writer.unblock()
        self.assertIsNotNone(writer.blocked)
        automat.working[0] = automat.store[0x20 - FIRST] = 40  # set at the panel
        automat.seal()
        await writer.unblock()
        self.assertIsNone(writer.blocked)


class Definitions(BoilerCase):
    def test_check_byte(self) -> None:
        block = BLOCKS["ga315"]
        self.assertEqual(check_byte(STORED[:block.last + 1 - FIRST]), STORED[block.check - FIRST])
        self.assertEqual(master_of("08"), "03")

    def test_only_the_expected_line(self) -> None:
        model = Model.load(METADATA)
        self.assertEqual(set(boiler_specs(model, LINES)), {"ga315/PumpSpeedMin", "ga315/PumpSpeedMax"})
        self.assertEqual(boiler_specs(model, {"ga315": []}), {})  # the level is not granted
        for changes in ({"zz": "08"}, {"pbsb": "5001"}, {"id": "2a00"}):
            self.assertEqual(boiler_specs(model, {"ga315": [line("PumpSpeedMin", "2a", **changes)]}), {})

    def test_commands(self) -> None:
        check_slot_write("write -c ga315 -h 035004022a29")
        for command in ("write -c ga315 -h 035001022a29", "write -c ga315 -h 035004022a2900", "write -s 10 -c ga315 -h 035004022a29",
                        "write -c ga315 PumpSpeedMin 41", "hex 035004022a29", "write -c ga315 -h 035004022a29\nread x"):
            with self.assertRaises(CommandRefused):
                check_slot_write(command)
        with self.assertRaises(CommandRefused):  # the way of the other settings does not carry it
            check_command("write -c ga315 -h 035004022a29")


class Bridge(BoilerCase):
    async def test_commands_and_topics(self) -> None:
        config = Config(metadata_path=METADATA, base_topic="w", writes_enabled=True, installer_writes_enabled=True,
                        boiler_writes_enabled=True)
        automat = Automat()
        engine = WeishauptEngine(config, client=automat)  # type: ignore[arg-type]
        engine.own_address = "31"
        writer = engine.boiler_writes
        writer._sleep, writer._clock = automat.sleep, lambda: automat.now
        writer.specs = boiler_specs(engine.model, LINES)
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        writer.publish_state, writer.publish_result = bridge.publish_boiler_state, bridge._boiler_result
        self.assertIn("w/+/boiler/set", bridge.subscriptions())
        self.assertIn("w/bridge/boiler_write", bridge.subscriptions())

        async def send(payload: dict[str, Any], topic: str = "w/ga315/boiler/set", **how: Any) -> None:
            await bridge.handle_message(topic, json.dumps(payload), **how)
        await send(MIN, retained=True)
        self.assertEqual(automat.sent, [])
        await send({**MIN, "correlation_id": "a"})
        await send({**MIN, "correlation_id": "b"})  # while the first is under way
        assert writer.task is not None
        await writer.task
        results = {(r["correlation_id"], r["status"]) for r in pub.all("w/ga315/result")}
        self.assertEqual(results, {("a", "in_progress"), ("b", "refused"), ("a", "ok")})
        self.assertEqual(json.loads(pub.retained["w/bridge/boiler_write"])["state"], "idle")
        self.assertEqual(len(automat.sent), 1)
        # the ways of the other settings do not reach a boiler
        for topic, payload in (("w/ga315/set", {"PumpSpeedMin": 45}), ("w/ga315/installer/set", {"PumpSpeedMin": 45, "confirm": True})):
            await send(payload, topic)
            self.assertEqual(pub.last("w/ga315/result")["status"], "refused")
        # a running bridge turns them off, not on
        await send({"boiler_writes_enabled": False}, "w/bridge/config/set")
        self.assertEqual(pub.last("w/bridge/result")["changed"], {"boiler_writes_enabled": False})
        await send({"boiler_writes_enabled": True}, "w/bridge/config/set")
        self.assertEqual(pub.last("w/bridge/result")["reason"], "boiler_writes_disabled")
        await send({**MIN, "expected": 41, "value": 42})
        self.assertEqual(pub.last("w/ga315/result")["reason"], "boiler_writes_disabled")
        self.assertEqual(len(automat.sent), 1)

    async def test_state_of_an_earlier_run(self) -> None:
        config = Config(metadata_path=METADATA, base_topic="w", boiler_writes_enabled=True)
        engine = WeishauptEngine(config, client=Automat())  # type: ignore[arg-type]
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        topic = f"w/{boiler_writes.STATE_TOPIC}"
        await bridge.handle_message(topic, json.dumps({"state": "writing"}))  # its own message coming back
        self.assertIsNone(engine.boiler_writes.blocked)
        await bridge.handle_message(topic, json.dumps({"state": "writing", "write": {"setting": "X"}}), retained=True)
        self.assertIsNotNone(engine.boiler_writes.blocked)
        self.assertEqual(json.loads(pub.retained[topic])["state"], "blocked")


if __name__ == "__main__":
    unittest.main()
