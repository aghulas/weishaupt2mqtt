"""A bridge started while ebusd still loads its files (0.6.7). No bus, no broker."""
from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from test_bridge import FakePublisher
from test_definitions_4_0 import INSTALL
from test_definitions_4_7 import METADATA_47, Ebusd47
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import BusAddress, Definition, EbusdInfo, EbusdNotFound
from weishaupt2mqtt.engine import WeishauptEngine

FILES = {"08": "08.w.bc1.SW1104", "15": "15.w.ka", "50": "50.w.em1", "35": "35.w.fs1"}
CIRCUIT_AT = {"08": "bc1", "15": "ka", "50": "em1", "35": "fs1"}


class RestartingEbusd(Ebusd47):
    """An ebusd that loads the file of a device some time after it lists its address. `broadcast.csv` comes with the
    file of the first device: from then on it holds the write line of the clock and the passive `ka/Status`, as ebusd
    26.1 answered `find -f -c ka` two seconds before it loaded `15.w.ka.csv`."""

    modules = ()

    def __init__(self, levels: frozenset[str] = INSTALL, loaded: tuple[str, ...] = tuple(FILES)) -> None:
        super().__init__(json.loads(METADATA_47.read_text(encoding="utf-8")), FILES, levels)
        self.now = time.monotonic()  # the clock of the bridge
        self.load(*loaded)

    def load(self, *addresses: str) -> None:
        """The files ebusd holds from now on."""
        self.loaded = set(addresses)
        self.circuits = {CIRCUIT_AT[address] for address in addresses} | {"broadcast"}

    async def info(self) -> EbusdInfo:
        info = await super().info()
        for address in set(FILES) - self.loaded:
            info.addresses[address] = BusAddress(address, "slave", manufacturer="Kromschroeder", ident="W")
        return info

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        if circuit == "broadcast" and write and self.loaded:
            return [Definition("w", "Broadcast", "Datetime", "date and time", (), zz="fe", pbsb="0700")]
        if circuit == "ka" and "15" not in self.loaded:
            return [Definition("u", "Ka", "Status", "", (), zz="fe", pbsb="500a")] if self.loaded and not write else []
        return await super().definitions(circuit, write)

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if circuit not in self.circuits:
            raise EbusdNotFound("element not found")
        return await super().read(circuit, name, max_age)


class WhileEbusdLoadsItsFiles(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
