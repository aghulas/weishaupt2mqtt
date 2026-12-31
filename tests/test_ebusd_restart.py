"""A bridge started while ebusd still loads its files, and an ebusd that restarts or stops answering during a full read
(0.6.7). No bus, no broker."""
from __future__ import annotations

import asyncio
import json
import math
import time
import unittest
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any
from unittest import mock

from test_bridge import FakePublisher
from test_definitions_4_0 import INSTALL
from test_definitions_4_7 import METADATA_47, Ebusd47
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import BusAddress, Definition, EbusdClient, EbusdConnectionError, EbusdInfo, EbusdNotFound
from weishaupt2mqtt.engine import LOSSES_AT_MOST, WeishauptEngine

FILES = {"08": "08.w.bc1.SW1104", "15": "15.w.ka", "50": "50.w.em1", "35": "35.w.fs1"}
CIRCUIT_AT = {"08": "bc1", "15": "ka", "50": "em1", "35": "fs1"}


class RestartingEbusd(Ebusd47):
    """An ebusd that loads the file of a device some time after it lists its address. `broadcast.csv` comes with the
    file of the first device: from then on it holds the write line of the clock and the passive `ka/Status`, as ebusd
    26.1 answered `find -f -c ka` two seconds before it loaded `15.w.ka.csv`."""

    modules = ()

    def __init__(self, levels: frozenset[str] = INSTALL, loaded: tuple[str, ...] = tuple(FILES)) -> None:
        super().__init__(json.loads(METADATA_47.read_text(encoding="utf-8")), FILES, levels)
        # From a whole second on: with a fraction, the rounding of each step can put a sum just over a limit
        self.now = float(math.ceil(time.monotonic()))  # the clock of the bridge
        self.load(*loaded)
        self.down = False
        self.never: set[str] = set()  # the messages it never answers in time
        self.tried: Counter[str] = Counter()  # how often those were asked for
        self.cut_after: int | None = None  # ebusd goes away once it has read that many more messages from the bus
        self.on_bus: list[str] = []  # the messages read from the bus
        self.cache: set[str] = set()  # those ebusd still holds the value of

    def load(self, *addresses: str) -> None:
        """The files ebusd holds from now on."""
        self.loaded = set(addresses)
        self.circuits = {CIRCUIT_AT[address] for address in addresses} | {"broadcast"}

    def restart(self, *loaded: str) -> None:
        """ebusd answers again, with an empty cache and the files of `loaded` only."""
        self.down = False
        self.cache.clear()
        self.load(*loaded)

    async def info(self) -> EbusdInfo:
        if self.down:
            raise EbusdConnectionError("cannot connect to ebusd: refused")
        info = await super().info()
        for address in set(FILES) - self.loaded:
            info.addresses[address] = BusAddress(address, "slave", manufacturer="Kromschroeder", ident="W")
        return info

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        if self.down:
            raise EbusdConnectionError("cannot connect to ebusd: refused")
        if circuit == "broadcast" and write and self.loaded:
            return [Definition("w", "Broadcast", "Datetime", "date and time", (), zz="fe", pbsb="0700")]
        if circuit == "ka" and "15" not in self.loaded:
            return [Definition("u", "Ka", "Status", "", (), zz="fe", pbsb="500a")] if self.loaded and not write else []
        return await super().definitions(circuit, write)

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if self.down:
            raise EbusdConnectionError("cannot connect to ebusd: refused")
        if circuit not in self.circuits:
            raise EbusdNotFound("element not found")
        key = f"{circuit}/{name}"
        if key in self.never:
            self.tried[key] += 1
            raise EbusdConnectionError("no answer from ebusd: TimeoutError")
        if key not in self.cache and not self.full.messages[key].passive:
            if self.cut_after == 0:
                self.cut_after, self.down = None, True
                raise EbusdConnectionError("no answer from ebusd: connection closed")
            if self.cut_after is not None:
                self.cut_after -= 1
            self.on_bus.append(key)
            if self.full.messages[key].reading_class == "on_demand" or self.full.messages[key].family == "fault_history":
                self.cache.add(key)
        return await super().read(circuit, name, max_age)


class RestartCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _bridge(self, bus: RestartingEbusd) -> tuple[FakePublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA_47)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        engine._monotonic = lambda: bus.now
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        return pub, engine, bridge


class WhileEbusdLoadsItsFiles(RestartCase):
    async def test_the_level_install_is_judged_once_the_file_is_loaded(self) -> None:
        for levels, missing in ((INSTALL, False), (frozenset(), True)):
            with self.subTest(levels=sorted(levels)):
                bus = RestartingEbusd(levels, loaded=("08",))
                with self.assertNoLogs("weishaupt2mqtt.engine", "WARNING"):
                    pub, engine, bridge = await self._bridge(bus)
                info = pub.last("weishaupt/bridge/info")
                self.assertFalse(info["install_level_missing"])
                # one passive line of `broadcast.csv` is not the file of the manager
                self.assertEqual(info["circuits"], ["bc1", "broadcast"])
                self.assertIn("ka", info["circuits_waiting"])

                bus.load(*FILES)
                with self.assertLogs("weishaupt2mqtt.engine", "INFO") as logs:
                    bus.now += 60
                    await bridge.poll_pass()
                self.assertEqual(any("--accesslevel=install" in line for line in logs.output), missing)
                info = pub.last("weishaupt/bridge/info")
                self.assertEqual(info["install_level_missing"], missing)
                self.assertEqual((info["circuits_waiting"], info["run_time_checksum"]), ([], "present"))
                self.assertEqual("ka/DeCoupleMaxTemp" in engine.specs, not missing)
                self.assertIn("BlockingTime", pub.last("weishaupt/ka/state"))

    async def test_a_manager_whose_file_comes_last_is_taken_with_its_settings(self) -> None:
        # no other circuit appears after it: up to 0.6.6 its settings stayed read only until the bridge restarted
        bus = RestartingEbusd(loaded=("08", "50", "35"))
        pub, engine, bridge = await self._bridge(bus)
        await bridge.poll_pass()
        bus.load(*FILES)
        for _ in range(4):
            bus.now += 15
            await bridge.poll_pass()
        self.assertIn("ka/DeCoupleMaxTemp", engine.specs)
        self.assertIn("BlockingTime", pub.last("weishaupt/ka/state"))


class LostDuringAFullRead(RestartCase):
    @staticmethod
    def _published(pub: FakePublisher) -> dict[str, Any]:
        """The last payload of each topic of a device, without its time and the run of the bridge."""
        found = {topic: payload for topic, payload, _ in pub.messages
                 if payload and not topic.startswith("weishaupt/bridge/")}
        return {topic: {k: v for k, v in payload.items() if k not in ("_updated", "_run")} for topic, payload in found.items()}

    async def _passes(self, bus: RestartingEbusd, bridge: MqttBridge, count: int) -> None:
        for _ in range(count):
            bus.now += 15
            await bridge.poll_pass()

    async def _whole(self) -> tuple[dict[str, Any], int]:
        """What is published when ebusd stays, and how many messages the first pass reads."""
        bus = RestartingEbusd()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        reads = len(bus.on_bus)
        await self._passes(bus, bridge, 9)
        return self._published(pub), reads

    def _settings_read(self, bus: RestartingEbusd, start: int = 0) -> Counter[str]:
        # the fault counters and the pointer are read with the settings, and once more for the fault memory
        faults = {m.key for m in bus.full.messages.values() if m.family == "fault_counter" or "Pointer" in m.name}
        return Counter(key for key in bus.on_bus[start:]
                       if WeishauptEngine._is_setting(bus.full.messages[key]) and key not in faults)

    async def test_the_missing_part_of_the_first_pass_is_read_once_ebusd_is_back(self) -> None:
        whole, reads = await self._whole()
        self.assertTrue(any("/program/" in topic for topic in whole))
        self.assertIn("weishaupt/bc1/faults", whole)
        for cut in range(0, reads, reads // 12):
            with self.subTest(cut=cut):
                bus = RestartingEbusd()
                pub, engine, bridge = await self._bridge(bus)
                bus.cut_after = cut
                await self._passes(bus, bridge, 2)
                self.assertEqual(pub.last("weishaupt/bridge/state"), "offline")
                before = self._published(pub)

                bus.restart()  # it answers, and has not scanned the devices yet
                await self._passes(bus, bridge, 1)
                bus.load("08")
                await self._passes(bus, bridge, 1)
                self.assertLessEqual(set(before), set(self._published(pub)))
                bus.load(*FILES)
                await self._passes(bus, bridge, 6)
                self.assertEqual(self._published(pub), whole)
                self.assertEqual(engine.unread, set())
                self.assertEqual(set(self._settings_read(bus).values()), {1})  # nothing asked twice
                self.assertEqual(bus.writes, [])

    async def test_circuits_just_found(self) -> None:
        whole, _ = await self._whole()
        for cut in (3, 40, 120):
            with self.subTest(cut=cut):
                bus = RestartingEbusd(loaded=("08",))
                pub, _, bridge = await self._bridge(bus)
                await self._passes(bus, bridge, 1)
                bus.load(*FILES)
                bus.now += 60
                bus.cut_after = cut
                await self._passes(bus, bridge, 2)
                self.assertTrue(bus.down)
                bus.restart("08")
                await self._passes(bus, bridge, 2)
                bus.load(*FILES)
                await self._passes(bus, bridge, 6)
                self.assertEqual(self._published(pub), whole)

    async def test_the_hourly_pass(self) -> None:
        bus = RestartingEbusd()
        pub, _, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        for down_before in (False, True):  # lost during the hourly pass, or back with it, its files not loaded yet
            with self.subTest(down_before=down_before):
                bridge.tick = 240
                bus.cache.clear()
                for message in bus.full.messages.values():
                    if message.key == "fs1/RoomNormalTemp":
                        bus.recorded[message.key] = ("23.5" if down_before else "22.5",)
                if down_before:
                    bus.down, bridge.engine.ebusd_reachable = False, False
                    bus.load()
                else:
                    bus.cut_after = 30
                await self._passes(bus, bridge, 1)
                self.assertNotEqual(self._published(pub)["weishaupt/fs1/state"]["RoomNormalTemp"],
                                    23.5 if down_before else 22.5)
                start = len(bus.on_bus)
                bus.restart(*FILES)
                await self._passes(bus, bridge, 4)
                self.assertEqual(self._published(pub)["weishaupt/fs1/state"]["RoomNormalTemp"],
                                 23.5 if down_before else 22.5)
                self.assertEqual(set(self._settings_read(bus, start).values()), {1})

    async def test_an_ebusd_that_keeps_going_away(self) -> None:
        """It goes on where it stopped: what is asked again is the program or the fault memory cut short, no more."""
        whole, reads = await self._whole()
        bus = RestartingEbusd()
        pub, engine, bridge = await self._bridge(bus)
        losses = 0
        for _ in range(200):
            if not bus.down and bus.cut_after is None:
                bus.cut_after = 60
            await self._passes(bus, bridge, 1)
            if bus.down:
                losses += 1
                bus.restart(*FILES)
            if not engine.unread:
                break
        self.assertGreater(losses, 5)
        self.assertEqual(engine.unread, set())
        self.assertEqual(set(self._settings_read(bus).values()), {1})
        slots = [n for key, n in Counter(bus.on_bus).items() if bus.full.messages[key].kind == "program_slot"]
        self.assertLessEqual(sum(slots) - len(slots), 21 * losses)
        bus.cut_after = None
        await self._passes(bus, bridge, 5)
        self.assertEqual(self._published(pub), whole)
        done = len(bus.on_bus)
        await self._passes(bus, bridge, 8)  # then only the live values
        self.assertEqual(self._settings_read(bus, done), Counter())

    async def test_a_restart_before_the_hourly_pass(self) -> None:
        """Its files are not loaded yet at that pass: the weeks and the fault memory are not published empty over the
        good ones, and what a device was to be read for is read once its file is loaded."""
        for noticed in (False, True):
            with self.subTest(noticed=noticed):
                bus = RestartingEbusd()
                pub, engine, bridge = await self._bridge(bus)
                await self._passes(bus, bridge, 1)
                before = self._published(pub)
                bus.recorded["fs1/RoomNormalTemp"] = ("23.5",)
                bridge.tick = 238 if noticed else 240  # noticed two passes before
                bus.down = noticed
                if noticed:
                    await self._passes(bus, bridge, 1)
                bus.restart("08")
                start, sent = len(bus.on_bus), len(pub.messages)
                await self._passes(bus, bridge, 3)
                topics = {topic for topic, _, _ in pub.messages[sent:]}
                self.assertEqual([t for t in topics if "/program/" in t or t.endswith("/faults")], [])
                self.assertTrue(engine.unread)

                bus.load(*FILES)
                await self._passes(bus, bridge, 6)
                after = self._published(pub)
                self.assertEqual(after["weishaupt/fs1/state"].pop("RoomNormalTemp"), 23.5)
                before["weishaupt/fs1/state"].pop("RoomNormalTemp")
                self.assertEqual(after, before)
                self.assertEqual(engine.unread, set())
                self.assertEqual(set(self._settings_read(bus, start).values()), {1})

    async def test_a_file_loaded_again_only_after_an_hourly_pass(self) -> None:
        whole, _ = await self._whole()
        bus = RestartingEbusd()
        pub, engine, bridge = await self._bridge(bus)
        bus.cut_after = 30
        await self._passes(bus, bridge, 2)
        bus.restart("08", "15")
        await self._passes(bus, bridge, 3)
        bridge.tick = 240
        await self._passes(bus, bridge, 3)
        self.assertTrue(any(key.startswith("fs1/") for key in engine.unread))
        bus.load(*FILES)
        await self._passes(bus, bridge, 6)
        self.assertEqual(self._published(pub), whole)

    async def test_a_program_ebusd_does_not_hold_is_no_empty_week(self) -> None:
        bus = RestartingEbusd()
        _, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        week = engine.programs_state["fs1"]["heating1"]
        bus.load("08")
        self.assertEqual(await engine.poll_programs(["fs1"]), [])
        self.assertIs(engine.programs_state["fs1"]["heating1"], week)

    async def test_online_again_while_the_rest_is_read(self) -> None:
        """What was left is minutes of reading: the bridge is `online` from the moment ebusd answers again, not from the
        end of that pass on. Only the states read before come first. An ebusd that kept its files, and one
        that restarted."""
        for files in (tuple(FILES), ("08",)):
            with self.subTest(files=files):
                bus = RestartingEbusd()
                pub, engine, bridge = await self._bridge(bus)
                bus.cut_after = 30
                await self._passes(bus, bridge, 1)
                self.assertEqual(pub.last("weishaupt/bridge/state"), "offline")
                self.assertEqual(engine.health()["reason"], "ebusd_unreachable")
                left = len(engine.unread)
                bus.restart(*files)
                sent, before = len(pub.messages), self._published(pub)
                await self._passes(bus, bridge, 1)
                topics = [(topic, payload) for topic, payload, _ in pub.messages[sent:]]
                states = [n for n, (topic, _) in enumerate(topics) if topic == "weishaupt/bridge/state"]
                self.assertEqual([topics[n][1] for n in states], ["online"])
                again = FakePublisher()
                for topic, payload in topics[:states[0]]:
                    if topic != "weishaupt/bridge/info":
                        await again.publish(topic, json.dumps(payload), retain=True)
                again_states = self._published(again)
                self.assertEqual(set(again_states), {t for t in before if t.endswith("/state")})
                for topic, state in again_states.items():  # with what was read just before ebusd stopped
                    self.assertEqual({**state, **before[topic]}, state)
                self.assertTrue([topic for topic, _ in topics[states[0]:] if topic.endswith("/state")])
                self.assertLess(len(engine.unread), left)
                self.assertTrue(engine.health()["ok"])

    async def test_a_read_ebusd_never_answers_is_given_up_until_the_next_hourly_pass(self) -> None:
        whole, _ = await self._whole()
        slot = RestartingEbusd().full.groups["fs1/heating1"].members[4]
        counter = next(m.key for m in RestartingEbusd().full.messages.values()
                       if m.circuit == "bc1" and m.family == "fault_history")
        for key, left_out in (("fs1/RoomNormalTemp", "weishaupt/fs1/state"),
                              (slot, "weishaupt/fs1/program/heating1"), (counter, "weishaupt/bc1/faults")):
            with self.subTest(key=key):
                bus = RestartingEbusd()
                bus.never = {key}
                pub, engine, bridge = await self._bridge(bus)
                with self.assertLogs("weishaupt2mqtt.engine", "WARNING") as logs:
                    await self._passes(bus, bridge, 20)
                self.assertEqual(bus.tried[key], LOSSES_AT_MOST)
                self.assertEqual(sum("not read before the next hourly pass" in line for line in logs.output), 1)
                self.assertEqual(pub.last("weishaupt/bridge/state"), "online")
                published = self._published(pub)
                self.assertEqual({t for t in whole if published.get(t) != whole[t]}, {left_out})
                if left_out.endswith("/state"):
                    self.assertEqual({k for k in whole[left_out] if k not in published[left_out]}, {"RoomNormalTemp"})

                bus.never.clear()
                bridge.tick = 240
                await self._passes(bus, bridge, 2)
                self.assertEqual(self._published(pub), whole)

    async def test_a_failure_of_the_bridge_is_not_tried_again_at_each_pass(self) -> None:
        bus = RestartingEbusd()
        _, engine, bridge = await self._bridge(bus)
        broken = mock.AsyncMock(side_effect=ValueError("broken"))
        with mock.patch.object(engine, "_poll_single_program", broken), self.assertLogs("weishaupt2mqtt.bridge", "ERROR"):
            await self._passes(bus, bridge, 6)
        self.assertEqual(broken.await_count, 2)
        self.assertEqual(engine.unread, set())


class AnAnswerCutShort(unittest.IsolatedAsyncioTestCase):
    """ebusd closes the connection before the blank line that ends an answer."""

    async def _client(self, answer: bytes) -> EbusdClient:
        async def close(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readline()
            writer.write(answer)
            writer.close()

        server = await asyncio.start_server(close, "127.0.0.1", 0)
        self.addCleanup(server.close)
        return EbusdClient("127.0.0.1", server.sockets[0].getsockname()[1])

    async def test_it_is_no_answer_whatever_was_asked(self) -> None:
        telegram = "3550230500010203e8"
        asked: dict[str, Callable[[EbusdClient], Awaitable[object]]] = {
            "read": lambda c: c.read("fs1", "RoomNormalTemp", 60),
            "info": lambda c: c.info(),
            "find -f": lambda c: c.definitions("fs1"),
            "find -p": lambda c: c.last_heard(),
            "find of the clock": lambda c: c.last_broadcast_of_clock(),
            "command": lambda c: c.command("find -f"),
            "probe": lambda c: c.probe_write(telegram),
            "write": lambda c: c.write_register("fs1", telegram, None),
            "clock": lambda c: c.write_broadcast("fe070009" + "00" * 9, lambda: True),
        }
        cut = b"version: ebusd 26.1\nga315 Status = 00 /  [ZZ=any, lastup=2026-12-27 02:00:00, passive read]\nfs1 X"
        for answer in (b"", cut, b"ERR: shutdown"):
            client = await self._client(answer)
            for name, ask in asked.items():
                with self.subTest(name, answer=answer), self.assertRaises(EbusdConnectionError):
                    await ask(client)

    async def test_a_whole_answer_before_the_close_is_one(self) -> None:
        client = await self._client(b"ga315 Status = 00 /  [ZZ=any, lastup=2026-12-27 02:00:00, passive read]\n\n")
        self.assertEqual(await client.last_heard(), {"ga315/Status": "2026-12-27 02:00:00"})
        self.assertEqual(await (await self._client(b"ERR: element not found\n\n")).last_heard(), {})

    async def test_the_time_ebusd_was_last_asked_stays(self) -> None:
        engine = WeishauptEngine(Config(), client=await self._client(b""))
        engine.ebusd_reachable, engine._heard_taken = True, 365.0
        with self.assertRaises(EbusdConnectionError):
            await engine._take_last_heard()
        self.assertEqual(engine._heard_taken, 365.0)
        self.assertFalse(engine.ebusd_reachable)

    async def test_a_write_whose_answer_is_lost_counts_once(self) -> None:
        engine = WeishauptEngine(Config(), client=await self._client(b""))
        with mock.patch.object(engine.guard, "record") as record:
            with self.assertRaises(EbusdConnectionError):
                await engine._counted("fs1/x", engine.client.write_register("fs1", "3550230500010203e8", None))
        record.assert_called_once_with("fs1/x")


if __name__ == "__main__":
    unittest.main()
