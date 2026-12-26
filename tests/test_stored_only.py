"""`stored_only` of a weekly program (0.6.9): the hot-water and circulation programs of a room unit are left aside by the
installation only beside a system manager. The program topic and the descriptor say the same. No bus, no broker."""
from __future__ import annotations

import unittest
from unittest import mock

from test_definitions_4_0 import INSTALL
from test_definitions_4_8 import METADATA_48, RAW_48, Ebusd48
from test_bridge import FakePublisher
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import BusAddress, EbusdInfo
from weishaupt2mqtt.engine import WeishauptEngine

ALONE = {"08": "08.w.ga315.SW0315", "35": "35.w.fs1"}
KEPT = ("dhw_stored", "circulation_stored")


class StoredOnly(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _bridge(self, bus: Ebusd48) -> tuple[FakePublisher, MqttBridge]:
        config = Config(metadata_path=METADATA_48)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        engine._monotonic = lambda: self.now
        self.now = 1000.0
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        return pub, bridge

    def _check(self, pub: FakePublisher, stored_only: bool) -> None:
        described = {p["id"]: p for p in pub.last("weishaupt/bridge/descriptor")["programs"]}
        for name in KEPT:
            self.assertIs(pub.last(f"weishaupt/fs1/program/{name}")["stored_only"], stored_only, name)
            self.assertIs(described[f"fs1/{name}"]["stored_only"], stored_only, name)
            self.assertEqual(described[f"fs1/{name}"].get("regulation"), None if stored_only else "heating_circuit_1")
        self.assertIs(pub.last("weishaupt/fs1/program/heating1")["stored_only"], False)

    async def test_with_and_without_a_system_manager(self) -> None:
        for files, stored_only in ((ALONE, False), ({**ALONE, "15": "15.w.ka", "50": "50.w.em1"}, True)):
            with self.subTest(files=files):
                pub, _ = await self._bridge(Ebusd48(RAW_48, files, INSTALL))
                self._check(pub, stored_only)

    async def test_a_system_manager_found_later(self) -> None:
        """First listed without its file, then with it."""
        bus = Ebusd48(RAW_48, ALONE, INSTALL)
        pub, bridge = await self._bridge(bus)
        self._check(pub, False)
        info = bus.info

        async def listed() -> EbusdInfo:
            found = await info()
            found.addresses.setdefault("15", BusAddress("15", "slave", manufacturer="Kromschroeder", ident="W"))
            return found

        bus.info = listed  # type: ignore[method-assign]
        for _ in range(5):
            self.now += 15
            await bridge.poll_pass()
        self.assertIn("ka", pub.last("weishaupt/bridge/info")["circuits_waiting"])
        self._check(pub, True)

    async def test_the_solar_controller_answers_at_the_same_address(self) -> None:
        pub, _ = await self._bridge(Ebusd48(RAW_48, {**ALONE, "15": "15..wrsol.SW2522"}, INSTALL))
        self.assertIn("wrsol", pub.last("weishaupt/bridge/info")["circuits"])
        self._check(pub, False)


if __name__ == "__main__":
    unittest.main()
