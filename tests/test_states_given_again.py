"""Back from `offline`, the bridge publishes the states it has read again, with `_silent` as of then. No bus, no broker."""
from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from unittest import mock

import test_bridge
from test_starting_devices import GOOD, STATUS
from weishaupt2mqtt.bridge import MqttBridge, run_forever
from weishaupt2mqtt.engine import SILENT_AFTER, _Heard, _received_at

KEY = "ka/Boiler2Status"
NAME = "Boiler2Status"
START = datetime(2026, 12, 25, 13, 0, 0)


class GivenAgain(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bus, self.pub, self.engine, self.bridge = await test_bridge.TestWeishaupt2Mqtt()._make_bridge()
        self.now = 1000.0
        self.engine._monotonic = lambda: self.now
        self.engine.touch()
        self.sending = True  # the boiler sends its status, the same every 15 s
        self.bus.values[STATUS] = tuple(GOOD.split(";"))
        await self.bridge.publish_startup()
        await self._run(60)
        self.assertEqual(self.pub.last("weishaupt/ka/state")["_silent"], {})
        self.pub.messages.clear()

    async def _run(self, seconds: float, passes: bool = True) -> None:
        """Time goes on in steps of 15 s, the reading loop with it unless the MQTT connection is lost."""
        for _ in range(int(seconds / 15)):
            self.now += 15
            if self.sending:
                self.bus.heard[KEY] = f"{START + timedelta(seconds=self.now):%Y-%m-%d %H:%M:%S}"
            if passes:
                await self.bridge.poll_pass()

    def _lose(self, what: str) -> None:
        if what == "signal":
            self.bus.signal = False
        else:
            self.bus.down = True

    def _back(self, restarted: bool = False) -> None:
        self.bus.signal, self.bus.down = True, False
        if restarted:  # its memory is empty
            self.bus.heard.clear()
            self.bus.values.pop(STATUS)

    def _published(self) -> list[object]:
        """What a client saw of the state of the bridge and of the names in `_silent`, in this order."""
        return [body if topic.endswith("bridge/state") else sorted(body["_silent"]) for topic, body, _ in self.pub.messages
                if topic in ("weishaupt/bridge/state", "weishaupt/ka/state")]

    async def test_after_a_short_loss_equal_values_are_given_again(self) -> None:
        for what in ("signal", "ebusd"):
            with self.subTest(what=what):
                self.pub.messages.clear()
                self._lose(what)
                await self._run(75)
                self._back()
                await self._run(75)
                self.assertEqual(self._published(), ["offline", [], "online"])  # before `online`, and once
                await self._run(2 * SILENT_AFTER)
                self.assertEqual(self._published(), ["offline", [], "online"])

    async def test_a_boiler_gone_during_a_short_loss_is_named_15_minutes_after_its_last_status(self) -> None:
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.sending = False
                self._lose("ebusd")
                await self._run(60)
                self._back(restarted)
                await self._run(SILENT_AFTER - 60)
                self.assertEqual(self._published(), ["offline", [], "online"])
                await self._run(30)
                self.assertEqual(self._published(), ["offline", [], "online", [NAME]])
                self.bus.values[STATUS] = tuple(GOOD.split(";"))
                self.sending = True
                await self._run(30)
                self.pub.messages.clear()

    async def test_after_a_long_loss_a_silent_boiler_is_named_at_once(self) -> None:
        """Never given first as if it had just come: ebusd went on alone, and heard the boiler for two minutes more."""
        self._lose("ebusd")
        await self._run(120)
        self.sending = False
        await self._run(SILENT_AFTER + 60)
        self._back()
        await self._run(120)
        self.assertEqual(self._published(), ["offline", [NAME], "online"])
        since = datetime.fromisoformat(self.pub.last("weishaupt/ka/state")["_silent"][NAME])
        self.assertLess(since, datetime.now().astimezone() - timedelta(seconds=SILENT_AFTER))

    async def test_after_a_long_loss_a_boiler_ebusd_heard_all_along_is_not_named(self) -> None:
        self._lose("ebusd")
        await self._run(2 * SILENT_AFTER)
        self._back()
        await self._run(60)
        self.assertEqual(self._published(), ["offline", [], "online"])

    async def test_after_a_long_loss_what_nobody_heard_is_named_until_it_comes(self) -> None:
        for what in ("signal", "ebusd"):
            with self.subTest(what=what):
                self.sending = False
                self._lose(what)
                await self._run(2 * SILENT_AFTER)
                self._back(restarted=True)
                await self._run(60)
                said = self._published()
                self.assertEqual(said[-2:], [[NAME], "online"])
                self.bus.values[STATUS] = tuple(GOOD.split(";"))
                self.sending = True
                await self._run(60)
                self.assertEqual(self._published(), [*said, []])
                self.pub.messages.clear()

    async def test_short_losses_one_after_the_other_do_not_keep_a_silent_boiler(self) -> None:
        self.sending = False
        for _ in range(5):
            self._lose("ebusd")
            await self._run(60)
            self._back(restarted=True)
            self.bus.values[STATUS] = tuple(GOOD.split(";"))
            await self._run(180)
        said = [entry for entry in self._published() if isinstance(entry, list)]
        self.assertEqual(said, [[], [], [], [], [NAME], [NAME]])  # at the return, and when it is named

    async def test_an_ebusd_gone_again_at_once_gives_nothing(self) -> None:
        self._lose("ebusd")
        await self._run(60)
        self.pub.messages.clear()
        self.bus.down = False
        answer = await self.bus.info()

        async def info() -> object:
            self.bus.down = True
            return answer

        self.bus.info = info  # type: ignore[method-assign]
        self.bridge.tick = 1
        await self.bridge.poll_pass()
        self.assertEqual(self._published(), [])
        self.assertFalse(self.engine.ebusd_reachable)

    async def test_a_new_connection_gives_the_states_as_of_now(self) -> None:
        """The broker away for half an hour: nothing was read, and the boiler went after two minutes."""
        await self._run(120, passes=False)
        self.sending = False
        await self._run(2 * SILENT_AFTER, passes=False)
        self.pub = test_bridge.FakePublisher()
        self.bridge = MqttBridge(self.bridge.config, self.engine, self.pub)
        await self.bridge.publish_startup()
        await self._run(15)  # `offline` first: the reading loop did nothing for so long
        self.assertEqual(self._published(), [[NAME], "offline", [NAME], "online"])

    async def test_a_new_connection_without_ebusd_is_offline(self) -> None:
        self.bus.down = True
        self.pub = test_bridge.FakePublisher()
        self.bridge = MqttBridge(self.bridge.config, self.engine, self.pub)
        await self.bridge.publish_startup()
        self.assertEqual(self._published(), [[], "offline"])

    async def test_a_state_and_the_info_name_the_run(self) -> None:
        """By it a client tells what the bridge still holds from what the broker kept of an earlier run, in any order. When
        `online` comes, the states and `bridge/info` were there first."""
        run = self.engine.run
        for step in ("loss", "new connection", "new run"):
            with self.subTest(step=step):
                if step == "loss":
                    self._lose("signal")
                    await self._run(60)
                    self.pub.messages.clear()
                    self._back()
                    await self._run(60)
                else:
                    if step == "new run":
                        _, _, self.engine, _ = await test_bridge.TestWeishaupt2Mqtt()._make_bridge()
                    self.pub = test_bridge.FakePublisher()
                    self.bridge = MqttBridge(self.bridge.config, self.engine, self.pub)
                    await self.bridge.publish_startup()
                self.assertEqual(self.engine.run != run, step == "new run")
                seen = [topic.split("/", 1)[1] for topic, _, _ in self.pub.messages]
                online = [topic for topic, body, _ in self.pub.messages].index("weishaupt/bridge/state")
                self.assertEqual(self.pub.messages[online][1], "online")
                self.assertIn("bridge/info", seen[:online])
                self.assertEqual("ka/state" in seen[:online], step != "new run")
                if step == "new run":
                    await self.bridge.poll_pass()
                self.assertEqual(self.pub.last("weishaupt/bridge/info")["run"], self.engine.run)
                states = [body for topic, body, _ in self.pub.messages
                          if topic.endswith("/state") and topic != "weishaupt/bridge/state"]
                self.assertTrue(states)
                self.assertEqual({body["_run"] for body in states}, {self.engine.run})

    async def test_the_reading_loop_and_the_watch_together(self) -> None:
        """Both look at the state at the same moment, and ebusd goes while the first one asks it: `offline` stays."""
        self._lose("ebusd")
        await self._run(60)
        self._back()
        self.engine.ebusd_reachable = True
        heard = self.bus.last_heard

        async def slow() -> dict[str, str]:
            await asyncio.sleep(0)
            answer = await heard()
            self.engine.ebusd_reachable = False
            return answer

        self.bus.last_heard = slow  # type: ignore[method-assign]
        await asyncio.gather(self.bridge.publish_health(), self.bridge.publish_health())
        self.assertEqual(self.pub.last("weishaupt/bridge/state"), "offline")
        self.bus.last_heard = heard  # type: ignore[method-assign]
        self.engine.ebusd_reachable = True
        self.pub.messages.clear()
        await asyncio.gather(self.bridge.publish_health(), self.bridge.publish_health())
        self.assertEqual(self._published(), [[], "online"])


class Stopped(unittest.IsolatedAsyncioTestCase):
    """`run_forever` cancelled (Ctrl-C): the connection is closed in order, so the broker does not send the will."""

    async def _stopped(self, takes: bool = True) -> list[tuple[str, str]]:
        sent: list[tuple[str, str]] = []
        ready = asyncio.Event()

        class Client:
            def __init__(self, **_: object) -> None:
                self.messages = self._none()

            async def _none(self) -> AsyncIterator[object]:
                ready.set()
                await asyncio.Event().wait()
                yield

            async def __aenter__(self) -> Client:
                return self

            async def __aexit__(self, *_: object) -> None:
                sent.append(("closed", ""))

            async def subscribe(self, *_: object, **__: object) -> list[int]:
                return [1]

            async def publish(self, topic: str, payload: str, **_: object) -> None:
                if ready.is_set() and not takes:
                    await asyncio.Event().wait()
                sent.append((topic, payload))

        _, _, engine, bridge = await test_bridge.TestWeishaupt2Mqtt()._make_bridge()
        engine.start = mock.AsyncMock()  # type: ignore[method-assign]
        with (mock.patch("aiomqtt.Client", Client), mock.patch("weishaupt2mqtt.bridge.STOP_TIMEOUT", 0.05),
              mock.patch("weishaupt2mqtt.bridge.WeishauptEngine", return_value=engine)):
            task = asyncio.create_task(run_forever(bridge.config))
            await asyncio.wait_for(ready.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        return sent

    async def test_offline_is_the_last_word(self) -> None:
        sent = await self._stopped()
        self.assertIn(("weishaupt/bridge/state", "online"), sent)
        self.assertEqual(sent[-2:], [("weishaupt/bridge/state", "offline"), ("closed", "")])

    async def test_a_broker_that_does_not_answer_does_not_hold_it(self) -> None:
        self.assertEqual((await self._stopped(takes=False))[-1], ("closed", ""))


class ReceivedAt(unittest.TestCase):
    def test_as_long_after_the_one_before_as_ebusd_says(self) -> None:
        known = _Heard("2026-12-25 13:00:00", "", 1000.0)
        for when, before, now, expected in (
            ("2026-12-25 13:00:15", 1000.0, 1015.0, 1015.0),
            ("2026-12-25 13:02:00", 1000.0, 3000.0, 1120.0),  # two minutes after, seen half an hour later
            ("2026-12-25 13:02:00", 1500.0, 3000.0, 1500.0),  # not there yet when ebusd was last asked
            ("2026-12-25 14:02:00", 1000.0, 1120.0, 1120.0),  # summer time began
            ("2026-12-25 12:02:00", 1000.0, 1120.0, 1120.0),  # it ended
            ("0000-00-00 00:00:00", 1000.0, 1120.0, 1120.0),
        ):
            with self.subTest(when=when, before=before, now=now):
                self.assertEqual(_received_at(known, when, before, now), expected)
        self.assertEqual(_received_at(None, "2026-12-25 13:00:00", 0.0, 1120.0), 1120.0)


if __name__ == "__main__":
    unittest.main()
