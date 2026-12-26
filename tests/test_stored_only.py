"""`stored_only` of a weekly program (0.6.9): the hot-water and circulation programs of a room unit are left aside by the
installation only beside a system manager. The program topic and the descriptor say the same. No bus, no broker."""
from __future__ import annotations

import json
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
from weishaupt2mqtt.model import MODULE_ANSWERS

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

    async def test_a_solar_controller_the_definitions_have_no_file_of(self) -> None:
        """Every circuit of its address waits, the manager's too: it counts as one only until ebusd has scanned it."""
        bus = Ebusd48(RAW_48, ALONE, INSTALL)
        info, solar = bus.info, BusAddress("15", "slave")

        async def listed() -> EbusdInfo:
            found = await info()
            found.addresses["15"] = solar
            return found

        bus.info = listed  # type: ignore[method-assign]
        pub, bridge = await self._bridge(bus)
        self._check(pub, True)
        solar = BusAddress("15", "slave", manufacturer="TEM", ident="19146", software="2300", hardware="1112")
        for _ in range(5):
            self.now += 15
            await bridge.poll_pass()
        self.assertIn("ka", pub.last("weishaupt/bridge/info")["circuits_waiting"])
        self._check(pub, False)
        # ebusd restarts, and has not scanned it again yet
        scanned, solar, sent = solar, BusAddress("15", "slave"), len(pub.messages)
        for device in (solar, scanned):
            solar = device
            for _ in range(5):
                self.now += 15
                await bridge.poll_pass()
            self._check(pub, False)
        self.assertNotIn("weishaupt/bridge/descriptor", {topic for topic, _, _ in pub.messages[sent:]})
        # a system manager in its place counts from its scan on
        solar = BusAddress("15", "slave", manufacturer="Kromschroeder", ident="W", software="1101", hardware="0201")
        for _ in range(5):
            self.now += 15
            await bridge.poll_pass()
        self._check(pub, True)

    async def test_a_heating_module_in_place_of_a_room_unit(self) -> None:
        """The programs of the unit go with it, and a device found later is taken as any other."""
        bus = Ebusd48(RAW_48, {**ALONE, "1c": "1c.w.fs4"}, INSTALL)
        pub, bridge = await self._bridge(bus)
        engine = bridge.engine
        self.assertIn("fs4", engine.programs_state)
        held = bus._held
        bus._held = lambda c, name: held(c, name) and (  # type: ignore[method-assign]
            c != "fs4" or name in MODULE_ANSWERS["fs4"])
        for address, file in (("15", "15.w.ka"), ("50", "50.w.em1"), ("75", "75.w.fs2")):
            bus.files[address] = bus.files_here[address] = file
            bus.circuits.add(file.split(".")[2])
            for _ in range(5):
                self.now += 15
                await bridge.poll_pass()
                self.assertIsNone(engine.read_error)
            self.assertIn(file.split(".")[2], engine.present_circuits)
            self.assertEqual((engine.module_circuits, engine.programs_state.get("fs4")), (["fs4"], None))
        self._check(pub, True)
        self.assertIn("fs2/RoomNormalTemp", engine.specs)

    def _retained(self, pub: FakePublisher) -> tuple[set[str], set[str]]:
        """Of `fs4`: the weekly programs the broker holds, and the names of the state a module has not."""
        programs = {t for t in pub.retained if t.startswith("weishaupt/fs4/program/")}
        state = json.loads(pub.retained["weishaupt/fs4/state"])
        return programs, {n for n in state if not n.startswith("_")} - MODULE_ANSWERS["fs4"]

    async def test_what_the_room_unit_had_leaves_the_broker(self) -> None:
        """Found between two passes, in the middle of a week, or in the middle of the live values."""
        for during in (None, "HCProgram1Wed1", "OutsideTemp"):
            with self.subTest(during=during):
                bus = Ebusd48(RAW_48, {**ALONE, "1c": "1c.w.fs4"}, INSTALL)
                pub, bridge = await self._bridge(bus)
                engine = bridge.engine
                self.assertTrue(all(self._retained(pub)))
                held, read = bus._held, bus.read

                def replaced() -> None:
                    bus.read = read  # type: ignore[method-assign]
                    bus._held = lambda c, name: held(c, name) and (  # type: ignore[method-assign]
                        c != "fs4" or name in MODULE_ANSWERS["fs4"])
                    bus.files["75"] = bus.files_here["75"] = "75.w.fs2"
                    bus.circuits.add("fs2")

                async def reading(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
                    answer = await read(circuit, name, max_age)
                    if (circuit, name) == ("fs4", during):
                        replaced()
                        await bridge._refresh_devices()  # as the pass does before its next read
                    return answer

                if during is None:
                    replaced()
                else:
                    bus.read = reading  # type: ignore[method-assign]
                    engine.begin_full_read(["fs4"])
                    if during.startswith("HC"):
                        engine.programs_state["fs4"]["heating1"]["days"] = {}  # so that the week read is another one
                for _ in range(6):
                    self.now += 15
                    await bridge.poll_pass()
                self.assertIs(bus.read, read)
                self.assertEqual(engine.module_circuits, ["fs4"])
                self.assertEqual(self._retained(pub), (set(), set()))
                self.assertNotIn("fs4", engine.programs_state)
                self.assertIn("RoomNormalTemp", pub.last("weishaupt/fs4/state"))

    async def test_the_programs_an_earlier_run_left_are_cleared(self) -> None:
        bus = Ebusd48(RAW_48, {**ALONE, "1c": "1c.w.fs4"}, INSTALL)
        pub, bridge = await self._bridge(bus)
        left = dict(pub.retained)
        held = bus._held
        bus._held = lambda c, name: held(c, name) and (  # type: ignore[method-assign]
            c != "fs4" or name in MODULE_ANSWERS["fs4"])
        engine = WeishauptEngine(bridge.config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        pub.retained = left
        await MqttBridge(bridge.config, engine, pub).publish_startup()
        self.assertEqual(self._retained(pub)[0], set())
        self.assertIn("weishaupt/fs1/program/heating1", pub.retained)


if __name__ == "__main__":
    unittest.main()
