"""A restart into a noisy bus, on a simulated ebusd (no bus, no broker), with the 2.2.0 metadata.

What the trial of 0.1.9 on the real bus showed (02/12/2026): ebusd restarted with the bridge, its scan of the
devices failed again and again (`scan config 15: ERR: read timeout`, ...) and ended after six rounds, so ebusd held
no definitions for most devices while `info` already listed their addresses. ebusd answers a read of a circuit it
has no definitions for with `ERR: element not found`, before anything is sent to the bus. Meanwhile every read of
the one room unit whose file was loaded (`fs3`, address f5) failed on the bus (`SYN received`, `read timeout`).

`SimulatedEbusd` plays that ebusd: the addresses it lists, the ones whose definitions it loaded, the ones whose
reads fail on the bus, and what each read costs on the bus. Its clock moves only with the reads that go out on the
bus; a read ebusd answers from its cache (younger than `-m`) costs nothing.
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_bridge import FakePublisher, _wcrc_def  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import (  # noqa: E402
    BusAddress,
    Definition,
    EbusdError,
    EbusdInfo,
    EbusdNoData,
    EbusdNotFound,
)
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model  # noqa: E402
from weishaupt2mqtt.writes import crc  # noqa: E402

METADATA = Path(__file__).resolve().parent / "data" / "metadata-2.2.0.json"
# The devices of the test installation, by slave address (`bridge/info` of 02/12/2026: ten circuits).
SITE = {"08": "bc1", "18": "bc2", "15": "ka", "50": "em1", "51": "em2", "52": "em3",
        "35": "fs1", "75": "fs2", "f5": "fs3"}


class SimulatedEbusd:
    """ebusd on a bus: which slaves `info` lists, which of them ebusd loaded a file for, which fail on the bus."""

    def __init__(self, model: Model, *, listed: set[str], loaded: set[str], failing: set[str] = frozenset(),
                 read_cost: float = 0.0, scans: tuple[tuple[float, set[str]], ...] = ()) -> None:
        self.model = model
        self.listed, self.loaded, self.failing = set(listed), set(loaded), set(failing)
        self.address = {circuit: address for address, circuit in SITE.items()}
        self.address["broadcast"] = "fe"
        self.sent: list[str] = []  # circuits of the reads that went out on the bus
        self.on_bus: list[str] = []  # keys of the reads that went out on the bus and were answered
        self.not_found: list[str] = []  # circuits of the reads ebusd refused for want of definitions
        # The clock the bridge goes by (`engine._monotonic`): seconds, moved by each read sent to the bus
        self.start = self.now = time.monotonic()
        self.read_cost = read_cost
        self._cache: dict[str, float] = {}  # time of the last answer from the bus, by message key
        # (seconds after the start, addresses): when ebusd's scan of these devices gets through and loads their files
        self._scans = sorted(scans, key=lambda scan: scan[0])

    def clock(self) -> float:
        while self._scans and self.now - self.start >= self._scans[0][0]:
            self.loaded |= self._scans.pop(0)[1]
        return self.now

    def _loaded(self, circuit: str) -> bool:
        address = self.address.get(circuit)
        return address == "fe" or address in self.loaded

    async def info(self) -> EbusdInfo:
        addresses = {"31": BusAddress("31", "master", own=True)}
        for address in sorted(self.listed):
            files = (f"kromschroeder/{address}.w.{SITE[address]}.csv",) if address in self.loaded else ()
            addresses[address] = BusAddress(address, "slave", files=files)
        return EbusdInfo(version="ebusd 26.1.p20261120", signal=True, addresses=addresses)

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        if not self._loaded(circuit):
            return []  # `find` answers `ERR: element not found`, which the client turns into no definitions
        if write:
            return [_wcrc_def("ka", "BlockingTime", "15", "2500", "UIN", "", "min")] if circuit == "ka" else []
        return [Definition("u" if msg.passive else "r", circuit, msg.name, "", ())
                for msg in self.model.messages.values() if msg.circuit == circuit and (msg.read or msg.passive)]

    async def probe_write(self, telegram: str) -> str:
        body = bytes.fromhex(telegram[10:18])
        return "matched" if int(telegram[8:10], 16) == crc(body) else "not found"

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if not self._loaded(circuit):
            self.not_found.append(circuit)
            raise EbusdNotFound("element not found")
        message = self.model.messages[f"{circuit}/{name}"]
        if message.passive:
            raise EbusdNoData("no data stored")
        values = tuple("0" for _ in range(max((f.index for f in message.fields), default=0) + 1))
        answered = self._cache.get(message.key)
        if answered is not None and self.clock() - answered < max_age:
            return values  # from ebusd's cache: nothing sent
        self.sent.append(circuit)
        self.now += self.read_cost
        if self.address[circuit] in self.failing:
            raise EbusdError(f"read -m {max_age} -c {circuit} {name}: SYN received")
        self.on_bus.append(message.key)
        self._cache[message.key] = self.clock()
        return values

    async def read_from_bus(self, circuit: str, name: str) -> tuple[str, ...]:
        return await self.read(circuit, name, max_age=0)


class TimedPublisher(FakePublisher):
    """`FakePublisher` that also keeps when each message was published, on the clock of the simulated ebusd."""

    def __init__(self, sim: SimulatedEbusd) -> None:
        super().__init__()
        self.sim = sim
        self.times: list[float] = []

    async def publish(self, topic: str, payload: str, *, retain: bool = False, qos: int = 1) -> None:
        await super().publish(topic, payload, retain=retain, qos=qos)
        self.times.append(self.sim.clock() - self.sim.start)

    def first(self, topic: str, accept: Any = lambda payload: True) -> float:
        """Seconds after the start at which `topic` was first published with a payload `accept` takes."""
        for (t, payload, _), at in zip(self.messages, self.times):
            if t == topic and accept(payload):
                return at
        raise AssertionError(f"No such message published on {topic}")


class TestNoisyBus(unittest.IsolatedAsyncioTestCase):
    async def _bridge(self, **bus: Any) -> tuple[SimulatedEbusd, FakePublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA)
        model = Model.from_dict(__import__("json").loads(METADATA.read_text(encoding="utf-8")))
        sim = SimulatedEbusd(model, **bus)
        engine = WeishauptEngine(config, client=sim)  # type: ignore[arg-type]
        engine._monotonic = sim.clock
        await engine.start()
        pub = TimedPublisher(sim)
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        return sim, pub, engine, bridge

    def _states(self, pub: FakePublisher) -> set[str]:
        return {topic.split("/")[1] for topic, _, _ in pub.messages if topic.endswith("/state")
                and not topic.startswith("weishaupt/bridge/")}

    async def test_one_failing_slave_holds_back_no_other_circuit(self) -> None:
        """Every read of fs3 fails on the bus: the other circuits are read and published in the same pass."""
        sim, pub, _, bridge = await self._bridge(listed=set(SITE), loaded=set(SITE), failing={"f5"})
        await bridge.poll_pass()

        self.assertIn("fs3", sim.sent)  # fs3 was asked, and failed
        self.assertEqual(self._states(pub) & {"ka", "bc1", "bc2", "em1", "fs1", "fs2"},
                         {"ka", "bc1", "bc2", "em1", "fs1", "fs2"})
        self.assertTrue(pub.last("weishaupt/bridge/info")["health"]["ok"])

    async def test_restart_into_a_failing_scan(self) -> None:
        """ebusd lists every slave but loaded no file yet (its scan failed), and fs3 fails on the bus."""
        sim, pub, engine, bridge = await self._bridge(listed=set(SITE), loaded=set(), failing={"f5"})

        # A circuit is present once ebusd can read it, not as soon as its address is listed. The broadcasts are
        # defined apart from any device (`broadcast.csv`): ebusd reads them from the start.
        self.assertEqual(engine.present_circuits, ["broadcast"])
        info = pub.last("weishaupt/bridge/info")
        self.assertEqual(info["circuits"], ["broadcast"])
        self.assertEqual(sorted(info["circuits_waiting"]), sorted(SITE.values()))
        self.assertEqual(info["run_time_checksum"], "unknown")

        for _ in range(4):  # a minute of passes: nothing asked of ebusd that it cannot read
            await bridge.poll_pass()
        self.assertEqual(sim.not_found, [])

        # ebusd's scan gets through for the system manager, the first boiler and fs3
        sim.loaded |= {"15", "08", "f5"}
        for _ in range(4):  # up to the next pass that asks ebusd for its state (one per minute)
            await bridge.poll_pass()

        info = pub.last("weishaupt/bridge/info")
        self.assertEqual(sorted(engine.present_circuits), ["bc1", "broadcast", "fs3", "ka"])
        self.assertEqual(sorted(info["circuits_waiting"]), ["bc2", "em1", "em2", "em3", "fs1", "fs2"])
        # the write definitions are taken and the checksum probed again: ebusd computes it
        self.assertEqual(info["run_time_checksum"], "present")
        self.assertIn("ka/BlockingTime", engine.specs)
        # the new circuits are read in full now, not at the next hourly pass of the settings
        ka = pub.last("weishaupt/ka/state")
        self.assertIn("OutsideTemp", ka)  # a live value
        self.assertIn("BlockingTime", ka)  # a setting
        self.assertIn("SupplyTemp", pub.last("weishaupt/bc1/state"))
        self.assertIn("weishaupt/bc1/faults", {topic for topic, _, _ in pub.messages})
        self.assertTrue(pub.last("weishaupt/bridge/info")["health"]["ok"])
        self.assertEqual(sim.not_found, [])

    async def test_circuits_readable_during_the_first_pass_are_taken_within_a_minute(self) -> None:
        """As on the bus of the test installation on 03/12/2026: ebusd lists every device at the start but holds no
        definitions of the three heating modules yet, and its scan loads their files ten seconds later. The first
        pass reads everything; each read costs a second on the bus, so it lasts about ten minutes. The modules are
        taken and read in full within about a minute, in the middle of that pass, not once it ends."""
        modules = {"50", "51", "52"}
        sim, pub, engine, bridge = await self._bridge(listed=set(SITE), loaded=set(SITE) - modules, read_cost=1.0,
                                                      scans=((10.0, modules),))
        self.assertEqual(sorted(pub.last("weishaupt/bridge/info")["circuits_waiting"]), ["em1", "em2", "em3"])

        await bridge.poll_pass()  # the first pass
        end = sim.clock() - sim.start
        self.assertGreater(end, 8 * 60)  # it is long, and the check below happens inside it

        info = pub.last("weishaupt/bridge/info")
        self.assertEqual(info["circuits_waiting"], [])
        self.assertTrue({"em1", "em2", "em3"} <= set(engine.present_circuits))
        # taken at the first read a minute after the start, when the pass asks ebusd again
        taken = pub.first("weishaupt/bridge/info", lambda payload: "em1" in payload["circuits"])
        self.assertLessEqual(taken, 10.0 + 60.0)
        # and read in full at once: em1's settings, the first of the three modules, a minute and a half later
        em1 = pub.first("weishaupt/em1/state", lambda payload: "RoomNormalTemp" in payload)
        self.assertLessEqual(em1, taken + 120.0)
        self.assertLess(em1, end - 5 * 60)
        self.assertIn("weishaupt/em3/state", {topic for topic, _, _ in pub.messages})
        # nothing more on the bus: no message went out twice in the pass, none to a circuit ebusd could not read
        self.assertEqual(len(sim.on_bus), len(set(sim.on_bus)))
        self.assertEqual(sim.not_found, [])
        self.assertTrue(info["health"]["ok"])


if __name__ == "__main__":
    unittest.main()
