"""A write that was sent and not confirmed: what the device holds is read again and published, and nothing is written again
(0.6.9). No bus, no broker."""
from __future__ import annotations

import asyncio
import json
import unittest
from collections import Counter
from collections.abc import Awaitable, Callable
from unittest import mock

from test_bridge import FakeEbusdClient, FakePublisher
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import EbusdError, EbusdNoSignal, EbusdNotFound
from weishaupt2mqtt.engine import REFUSALS_AT_MOST, WeishauptEngine

SETTING = ("fs1", "RoomNormalTemp")
MON2, MON3 = ("fs1", "HCProgram1Mon2"), ("fs1", "HCProgram1Mon3")
WEEK = "weishaupt/fs1/program/heating1"


class LosesTheAnswer(FakeEbusdClient):
    """The device takes the write; the answer to the write (`at_write`) or to the read-back is lost, and the `lost` reads
    from the device after it. ebusd holds the values it read before."""

    def __init__(self, key: tuple[str, str], *, at_write: bool, lost: int) -> None:
        super().__init__()
        self.key, self.at_write, self.lost, self.sent = key, at_write, lost, False
        self.held: dict[tuple[str, str], tuple[str, ...]] = {}
        self.asked: Counter[tuple[str, str]] = Counter()
        self.during: dict[tuple[str, str], Callable[[], Awaitable[None]]] = {}  # a command that comes at this read

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        key = (circuit, name)
        if max_age and key in self.during:
            await asyncio.ensure_future(self.during.pop(key)())
        if max_age and key in self.held:
            return self.held[key]
        if self.sent and key == self.key:
            self.asked[key] += 1
            if self.lost:
                self.lost -= 1
                raise EbusdError("read: read timeout")
        self.held[key] = await super().read(circuit, name, max_age)
        return self.held[key]

    async def write_register(self, circuit: str, telegram: str, source: str | None) -> str:
        before = self.values[self.key]
        answer = await super().write_register(circuit, telegram, source)
        if self.values[self.key] != before:
            self.sent = True
            if self.at_write:
                raise EbusdError("write: read timeout")
        return answer


class NotConfirmed(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _bridge(self, bus: LosesTheAnswer) -> tuple[FakePublisher, WeishauptEngine, MqttBridge]:
        config = Config(writes_enabled=True)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        return pub, engine, bridge

    async def test_a_setting_is_read_again_and_published(self) -> None:
        for at_write in (False, True):
            for lost in (1, 2):
                with self.subTest(at_write=at_write, lost=lost):
                    bus = LosesTheAnswer(SETTING, at_write=at_write, lost=lost)
                    pub, engine, bridge = await self._bridge(bus)
                    await bridge.handle_message("weishaupt/fs1/set", json.dumps({"RoomNormalTemp": 21.5}))
                    self.assertEqual(pub.last("weishaupt/fs1/result")["status"], "error")
                    self.assertEqual(pub.last("weishaupt/fs1/state")["RoomNormalTemp"], 20.0)
                    for _ in range(3):
                        await bridge.poll_pass()
                    self.assertEqual(pub.last("weishaupt/fs1/state")["RoomNormalTemp"], 21.5)
                    self.assertEqual((len(bus.writes), engine.unread), (1, set()))

    async def test_a_setting_the_device_took_otherwise(self) -> None:
        """Read back at once as before (`not_taken`), and taken a moment later."""
        bus = LosesTheAnswer(SETTING, at_write=False, lost=0)
        pub, _, bridge = await self._bridge(bus)
        bus.reject_take.add(SETTING)
        await bridge.handle_message("weishaupt/fs1/set", json.dumps({"RoomNormalTemp": 21.5}))
        self.assertEqual(pub.last("weishaupt/fs1/result")["status"], "not_taken")
        bus.values[SETTING] = ("21.5",)
        await bridge.poll_pass()
        self.assertEqual(pub.last("weishaupt/fs1/state")["RoomNormalTemp"], 21.5)
        self.assertEqual(len(bus.writes), 1)

    async def test_a_device_that_stays_silent_is_asked_a_few_times_only(self) -> None:
        bus = LosesTheAnswer(SETTING, at_write=True, lost=1000)
        _, engine, bridge = await self._bridge(bus)
        await bridge.handle_message("weishaupt/fs1/set", json.dumps({"RoomNormalTemp": 21.5}))
        for _ in range(20):
            await bridge.poll_pass()
        self.assertEqual(bus.asked[SETTING], REFUSALS_AT_MOST)
        self.assertEqual((len(bus.writes), engine.unread), (1, set()))

    async def test_the_failed_reads_of_before_the_write_do_not_count(self) -> None:
        bus = LosesTheAnswer(SETTING, at_write=False, lost=2)
        pub, engine, bridge = await self._bridge(bus)
        engine.unread.add("/".join(SETTING))
        for _ in range(REFUSALS_AT_MOST - 1):
            engine._failed_at("/".join(SETTING))
        await bridge.handle_message("weishaupt/fs1/set", json.dumps({"RoomNormalTemp": 21.5}))
        for _ in range(3):
            await bridge.poll_pass()
        self.assertEqual(pub.last("weishaupt/fs1/state")["RoomNormalTemp"], 21.5)
        self.assertEqual(engine.unread, set())

    async def test_a_weekly_program(self) -> None:
        """The first slot is written and confirmed, the second one sent and not confirmed."""
        for at_write in (False, True):
            with self.subTest(at_write=at_write):
                bus = LosesTheAnswer(MON2, at_write=at_write, lost=1)
                pub, engine, bridge = await self._bridge(bus)
                self.assertEqual(pub.last(WEEK)["days"]["1"], ["06:30-18:00"])
                await bridge.handle_message(f"{WEEK}/set", json.dumps({"days": {"1": ["06:00-12:00", "14:00-18:00"]}}))
                result = pub.last("weishaupt/fs1/result")
                self.assertEqual((result["status"], result["slots_written"], result["slots_unchanged"],
                                  result["failed_slot"]), ("error", 1, 1, MON2[1]))
                self.assertIn("read timeout", result["detail"])
                for _ in range(2):
                    await bridge.poll_pass()
                self.assertEqual(pub.last(WEEK)["days"]["1"], ["06:00-12:00", "14:00-18:00"])
                self.assertEqual((len(bus.writes), engine.unread), (2, set()))

    async def test_a_weekly_program_written_while_the_loop_reads_it(self) -> None:
        """The loop has read the first two slots of the week, and waits for the third one."""
        for lost, status in ((0, "ok"), (1, "error")):
            for at_write in (False, True) if lost else (False,):
                with self.subTest(status=status, at_write=at_write):
                    bus = LosesTheAnswer(MON2, at_write=at_write, lost=lost)
                    pub, engine, bridge = await self._bridge(bus)
                    bus.during[MON3] = lambda: bridge.handle_message(
                        f"{WEEK}/set", json.dumps({"days": {"1": ["06:00-12:00", "14:00-18:00"]}}))
                    engine.begin_full_read(["fs1"])
                    for _ in range(3):
                        await bridge.poll_pass()
                    self.assertEqual((bus.during, pub.last("weishaupt/fs1/result")["status"]), ({}, status))
                    self.assertEqual(pub.last(WEEK)["days"]["1"], ["06:00-12:00", "14:00-18:00"])
                    self.assertEqual((len(bus.writes), engine.unread, engine._stale), (2, set(), set()))

    async def test_a_setting_written_while_the_loop_reads_it(self) -> None:
        """ebusd answers the loop from its memory, after the write whose answer was lost."""
        for at_write in (False, True):
            with self.subTest(at_write=at_write):
                bus = LosesTheAnswer(SETTING, at_write=at_write, lost=1)
                pub, engine, bridge = await self._bridge(bus)
                bus.during[SETTING] = lambda: bridge.handle_message(
                    "weishaupt/fs1/set", json.dumps({"RoomNormalTemp": 21.5}))
                engine.begin_full_read(["fs1"])
                for _ in range(3):
                    await bridge.poll_pass()
                self.assertEqual((bus.during, pub.last("weishaupt/fs1/result")["status"]), ({}, "error"))
                self.assertEqual(pub.last("weishaupt/fs1/state")["RoomNormalTemp"], 21.5)
                self.assertEqual((len(bus.writes), engine.unread, engine._stale), (1, set(), set()))


class Counted(unittest.IsolatedAsyncioTestCase):
    """The limits of the writes hold for a write that failed: the device may have taken it."""

    async def _failing(self, error: BaseException) -> tuple[FakeEbusdClient, WeishauptEngine, Callable[[], None]]:
        bus = FakeEbusdClient()
        engine = WeishauptEngine(Config(writes_enabled=True, max_writes_per_hour=3), client=bus)  # type: ignore[arg-type]
        await engine.start()
        now = [1000.0]
        engine.guard._clock = lambda: now[0]

        async def fails(circuit: str, telegram: str, source: str | None) -> str:
            bus.writes.append((circuit, telegram, source))
            raise error

        bus.write_register = fails  # type: ignore[method-assign]

        def later() -> None:
            now[0] += 11.0

        return bus, engine, later

    async def _set(self, engine: WeishauptEngine, name: str = "RoomNormalTemp", value: float = 21.5) -> str:
        return (await engine.write_setting("fs1", name, value, topic_level="user"))["reason"]

    async def test_a_setting(self) -> None:
        for error in (EbusdError("write: read timeout"), EbusdNoSignal("no signal")):
            with self.subTest(error=error):
                bus, engine, later = await self._failing(error)
                self.assertEqual(await self._set(engine), "ebusd_error")
                self.assertEqual(await self._set(engine), "register_interval")
                self.assertEqual(await self._set(engine, "RoomSetbackTemp", 17.0), "ebusd_error")
                later()
                self.assertEqual(await self._set(engine), "ebusd_error")
                later()
                self.assertEqual(await self._set(engine), "rate_limit")
                self.assertEqual((len(bus.writes), engine.guard.used_last_hour), (3, 3))

    async def test_a_weekly_program(self) -> None:
        bus, engine, later = await self._failing(EbusdError("write: read timeout"))
        reasons = []
        for _ in range(5):
            result = await engine.write_program("fs1", "heating1", {"1": ["06:00-12:00"]})
            reasons.append(result["reason"])
            if len(reasons) > 1:
                later()
        self.assertEqual(reasons, ["ebusd_error", "register_interval", "ebusd_error", "ebusd_error", "rate_limit"])
        self.assertEqual(len(bus.writes), 3)

    async def test_a_command_cut_short(self) -> None:
        bus, engine, _ = await self._failing(asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self._set(engine)
        self.assertEqual((len(bus.writes), engine.guard.used_last_hour), (1, 1))

    async def test_not_one_ebusd_did_not_send(self) -> None:
        _, engine, _ = await self._failing(EbusdNotFound("element not found"))
        for _ in range(5):
            self.assertEqual(await self._set(engine), "ebusd_error")
        self.assertEqual(engine.guard.used_last_hour, 0)


if __name__ == "__main__":
    unittest.main()
