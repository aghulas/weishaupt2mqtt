"""The bridge starts over on a new connection when the broker went away, also when one of its loops goes on although
cancelled. No bus, no broker."""
from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator
from unittest import mock

import aiomqtt

import test_bridge
from weishaupt2mqtt.bridge import MqttBridge, _end, run_forever
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import EbusdClient
from weishaupt2mqtt.engine import WeishauptEngine


async def _deaf(times: int = 1) -> None:
    """Goes on although cancelled, `times` times, as `asyncio.wait_for` of Python 3.11 can."""
    while True:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not times:
                raise
            times -= 1


async def _all_ended() -> None:
    """Nothing is left of a test, whatever it found: the end of a test waits for its tasks."""
    while left := asyncio.all_tasks() - {asyncio.current_task()}:
        for task in left:
            task.cancel()
        await asyncio.wait(left, timeout=0.02)


class ALoopThatGoesOn(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        patch = mock.patch("weishaupt2mqtt.bridge.CANCEL_AGAIN", 0.01)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_the_bridge_connects_again(self) -> None:
        connections = 0
        again = asyncio.Event()

        class Client:
            def __init__(self, **_: object) -> None:
                self.messages = self._lost()

            async def _lost(self) -> AsyncIterator[object]:
                await asyncio.sleep(0)
                if connections > 1:
                    again.set()
                    await asyncio.Event().wait()
                raise aiomqtt.MqttError("Disconnected during message iteration")
                yield

            async def __aenter__(self) -> Client:
                nonlocal connections
                connections += 1
                return self

            async def __aexit__(self, *_: object) -> None:
                pass

            async def subscribe(self, *_: object, **__: object) -> list[int]:
                return [1]

            async def publish(self, *_: object, **__: object) -> None:
                pass

        sleep = asyncio.sleep

        async def no_pause(seconds: float) -> None:
            await sleep(0 if seconds == 5.0 else seconds)

        async def loop(bridge: MqttBridge) -> None:
            bridge._report_task = asyncio.create_task(_deaf())
            await _deaf()

        _, _, engine, bridge = await test_bridge.TestWeishaupt2Mqtt()._make_bridge()
        engine.start = mock.AsyncMock()  # type: ignore[method-assign]
        with (mock.patch("aiomqtt.Client", Client), mock.patch.object(MqttBridge, "poll_loop", loop),
              mock.patch("weishaupt2mqtt.bridge.WeishauptEngine", return_value=engine),
              mock.patch("asyncio.sleep", no_pause)):
            running = asyncio.create_task(run_forever(bridge.config))
            await asyncio.wait({running, asyncio.create_task(again.wait())}, timeout=1,
                               return_when=asyncio.FIRST_COMPLETED)
            await _all_ended()
        self.assertTrue(again.is_set(), "no new connection")
        self.assertEqual(connections, 2)

    async def test_a_write_under_way_counts_once(self) -> None:
        engine = WeishauptEngine(Config(), client=mock.Mock())

        async def write() -> str:
            await _deaf()
            return ""

        with mock.patch.object(engine.guard, "record") as record:
            task = asyncio.create_task(engine._counted("fs1/x", write()))
            await asyncio.sleep(0)
            await asyncio.wait({asyncio.create_task(_end({task}))}, timeout=1)
            ended = task.cancelled()
            await _all_ended()
        self.assertTrue(ended, "the write went on")
        record.assert_called_once_with("fs1/x")


class CancelledAsTheAnswerComes(unittest.IsolatedAsyncioTestCase):
    async def test_a_request_to_ebusd_ends(self) -> None:
        """Whatever the step of the event loop between the answer and the cancellation."""
        for steps in range(6):
            reader = asyncio.StreamReader()
            writer = mock.Mock(drain=mock.AsyncMock(), wait_closed=mock.AsyncMock())

            async def ask_on() -> None:
                client = EbusdClient("ebusd")
                await client.command("info")
                await asyncio.Event().wait()  # the reading loop goes on

            with self.subTest(steps=steps), mock.patch("asyncio.open_connection", return_value=(reader, writer)):
                task = asyncio.create_task(ask_on())
                for _ in range(5):
                    await asyncio.sleep(0)
                writer.write.assert_called_once()
                reader.feed_data(b"signal: acquired\n\n")
                for _ in range(steps):
                    await asyncio.sleep(0)
                task.cancel()
                await asyncio.wait({task}, timeout=0.05)
                ended = task.done()
                await _all_ended()
                self.assertTrue(ended, "the request went on")


if __name__ == "__main__":
    unittest.main()
