"""Boilers ebusd lists and has no definitions for (`boilers_without_definitions` of `bridge/info`, 0.6.5), named
only once ebusd had the time to load their file (0.6.6). No bus, no broker."""
from __future__ import annotations

import json
import math
import time
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import FakePublisher
from test_definitions_4_0 import INSTALL
from test_definitions_4_6 import METADATA_46
from test_definitions_4_7 import METADATA_47, Ebusd47
from test_oil_boiler import _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import (
    BusAddress,
    Definition,
    EbusdConnectionError,
    EbusdInfo,
    EbusdNotFound,
    parse_info,
)
from weishaupt2mqtt.engine import NO_FILE_AFTER, NO_FILE_AT_MOST, WeishauptEngine

ONE_BOILER = {"08": "08.w.bc1.SW1104", "15": "15.w.ka", "50": "50.w.em1", "35": "35.w.fs1"}
SCANNED = {"manufacturer": "Kromschroeder", "ident": "W", "software": "9999", "hardware": "0102"}
NO_FILE = BusAddress("18", "slave", **SCANNED)
UNSCANNED = BusAddress("18", "slave")
WAITING_AT_18 = ["bc2", "ga12_2", "ga315_2", "ob_2"]


def _file(address: str, *names: str) -> BusAddress:
    return BusAddress(address, "slave", **SCANNED, files=names)


class CascadeEbusd(Ebusd47):
    """`others`: further addresses of `info`, or those of `files` listed otherwise. As ebusd does, `find -c` also lists
    the circuits whose name contains the one asked for."""

    def __init__(self, raw: dict, files: dict[str, str]) -> None:
        super().__init__(raw, files, INSTALL)
        self.others: dict[str, BusAddress] = {}
        self.down = False
        self.scan = "finished"  # what `info` says of the scan
        self.looks = 0
        # From a whole second on: with a fraction, the rounding of each step can put a sum just over a limit
        self.now = float(math.ceil(time.monotonic()))  # the clock of the bridge, moved by the tests and by each read
        self.read_cost = 0.0

    async def info(self) -> EbusdInfo:
        if self.down:
            raise EbusdConnectionError("cannot connect to ebusd: refused")
        self.looks += 1
        info = await super().info()
        info.values["scan"] = self.scan
        info.addresses.update(self.others)
        return info

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        found: list[Definition] = []
        for name in sorted(self.circuits):
            if circuit in name:
                found += await super().definitions(name, write)
        return found

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if circuit not in self.circuits:
            raise EbusdNotFound("element not found")
        self.now += self.read_cost
        return await super().read(circuit, name, max_age)


class UncoveredBoilers(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _bridge(self, *others: BusAddress, files: dict[str, str] = ONE_BOILER, metadata: Path = METADATA_47
                      ) -> tuple[CascadeEbusd, FakePublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=metadata)
        bus = CascadeEbusd(json.loads(metadata.read_text(encoding="utf-8")), files)
        bus.others = {a.address: a for a in others}
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        engine._monotonic = lambda: bus.now
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        return bus, pub, engine, bridge

    @staticmethod
    def _shown(pub: FakePublisher) -> tuple[list[str], list[str]]:
        info = pub.last("weishaupt/bridge/info")
        return info["boilers_without_definitions"], sorted(info["circuits_waiting"])

    async def _again(self, engine: WeishauptEngine, bridge: MqttBridge) -> None:
        """What the reading loop does each minute."""
        engine.client.now += 60  # type: ignore[attr-defined]
        engine.touch()
        await bridge._refresh_devices()
        await bridge.publish_health()

    async def test_which_addresses_are_listed(self) -> None:
        for others, uncovered, waiting in (
                ((), [], []),
                # not scanned yet: it may be a covered boiler
                ((UNSCANNED,), [], WAITING_AT_18),
                # scanned, and no file for this software
                ((NO_FILE,), ["18"], WAITING_AT_18),
                # another file: upstream's, one named without a circuit, one that holds broadcasts only
                ((_file("18", "kromschroeder/18..hc.csv"),), ["18"], []),
                ((_file("18", "vaillant/18.bai.csv"),), ["18"], WAITING_AT_18),
                ((_file("18", "kromschroeder/broadcast.csv"),), ["18"], WAITING_AT_18),
                # a file of the definitions beside another one
                ((_file("38", "kromschroeder/broadcast.csv", "kromschroeder/38.w.bc3.SW1104.csv"),), [], ["bc3"]),
                # a circuit of the definitions, of another address
                ((_file("f8", "kromschroeder/f8.w.bc2.csv"), NO_FILE), ["18", "f8"], WAITING_AT_18),
                # no boiler address; a master; ebusd's own address
                ((_file("76", "vaillant/76.vwz.csv"), BusAddress("10", "master"),
                  BusAddress("78", "slave", own=True)), [], [])):
            with self.subTest(others=others):
                _, pub, engine, bridge = await self._bridge(*others)
                await self._again(engine, bridge)
                self.assertEqual(self._shown(pub), (uncovered, waiting))

    async def test_upstreams_file_at_08(self) -> None:
        _, pub, engine, _ = await self._bridge(files={"08": "08..hc", "15": "15.w.ka", "50": "50.w.em1"})
        self.assertEqual(self._shown(pub), (["08"], []))
        self.assertNotIn("bc1", engine.present_circuits)

    async def test_an_address_the_definitions_in_use_do_not_have(self) -> None:
        # f8 has no circuit before 4.7.0: no scan will change that
        for other in (BusAddress("f8", "slave"), _file("f8", "kromschroeder/f8.w.bc5.SW1104.csv")):
            _, pub, _, _ = await self._bridge(other, metadata=METADATA_46)
            self.assertEqual(self._shown(pub), (["f8"], []))

    async def test_files_loaded_without_a_scan(self) -> None:
        # `info` names no file at 08, ebusd holds the definitions of `bc1`
        bus, pub, engine, _ = await self._bridge(BusAddress("08", "slave", **SCANNED))
        self.assertIn("bc1", engine.present_circuits)
        self.assertEqual(self._shown(pub), ([], []))

    async def test_another_boiler_whose_circuit_name_contains_this_one(self) -> None:
        """`find -c ga12` lists `ga12_2` too: the WTC-A at 18 is not the one waited for at 08."""
        files = {"18": "18.w.ga12_2.SW1200", "15": "15.w.ka", "50": "50.w.em1"}
        _, pub, engine, _ = await self._bridge(BusAddress("08", "slave"), files=files)
        self.assertNotIn("ga12", engine.present_circuits)
        self.assertEqual(self._shown(pub), ([], ["bc1", "ga12", "ga306", "ga315", "ob"]))
        _, pub, engine, bridge = await self._bridge(BusAddress("08", "slave", **SCANNED), files=files)
        await self._again(engine, bridge)
        self.assertEqual(self._shown(pub)[0], ["08"])

    async def test_it_appears_is_scanned_and_goes(self) -> None:
        bus, pub, engine, bridge = await self._bridge()
        for address, shown in ((UNSCANNED, ([], WAITING_AT_18)), (NO_FILE, (["18"], WAITING_AT_18)),
                               (_file("18", "kromschroeder/18..hc.csv"), (["18"], [])), (None, ([], []))):
            bus.others = {} if address is None else {"18": address}
            before = len([t for t, _, _ in pub.messages if t == "weishaupt/bridge/info"])
            await self._again(engine, bridge)
            await self._again(engine, bridge)
            after = len([t for t, _, _ in pub.messages if t == "weishaupt/bridge/info"])
            self.assertEqual((self._shown(pub), after - before), (shown, 1))

    async def test_a_covered_boiler_scanned_late_is_never_listed(self) -> None:
        bus, pub, engine, bridge = await self._bridge(UNSCANNED)
        bus.others = {}
        bus.files["18"] = "18.w.bc2.SW1104"
        bus.circuits.add("bc2")
        await self._again(engine, bridge)
        self.assertEqual(self._shown(pub), ([], []))
        self.assertIn("bc2", pub.last("weishaupt/bridge/info")["circuits"])
        self.assertFalse([p for t, p, _ in pub.messages if t == "weishaupt/bridge/info"
                          and p["boilers_without_definitions"]])

    async def test_another_boiler_in_the_place_of_a_covered_one(self) -> None:
        bus, pub, engine, bridge = await self._bridge()
        bus.files["08"] = "08..hc"
        bus.circuits.discard("bc1")
        await self._again(engine, bridge)
        self.assertEqual(self._shown(pub)[0], ["08"])
        self.assertIn("bc1", pub.last("weishaupt/bridge/info")["circuits"])  # kept until the bridge restarts

    async def test_after_a_restart_of_ebusd_the_former_circuit_counts_until_the_scan(self) -> None:
        bus, pub, engine, bridge = await self._bridge()
        del bus.files["08"]
        bus.circuits.discard("bc1")
        for address, shown in ((BusAddress("08", "slave"), []), (BusAddress("08", "slave", **SCANNED), ["08"])):
            bus.others = {"08": address}
            await self._again(engine, bridge)
            await self._again(engine, bridge)
            self.assertEqual(self._shown(pub), (shown, []))
            self.assertIn("bc1", pub.last("weishaupt/bridge/info")["circuits"])

    async def test_ebusd_lost_while_a_new_circuit_is_taken(self) -> None:
        """At whichever `find` it is lost, the next look loads the definitions of the circuit and names it as new."""
        cut = 0
        while True:
            cut += 1
            bus, _, engine, _ = await self._bridge(NO_FILE)
            bus.files["f8"] = "f8.w.bc5.SW1104"
            bus.circuits.add("bc5")
            asked, whole = 0, bus.definitions

            async def lost(circuit: str, write: bool = False) -> list[Definition]:
                nonlocal asked
                asked += 1
                if asked == cut:
                    raise EbusdConnectionError("cannot connect to ebusd: refused")
                return await whole(circuit, write)

            with mock.patch.object(bus, "definitions", lost):
                first = await engine.refresh_devices()
            if asked < cut:  # it went through
                self.assertEqual(first, ["bc5"])
                break
            with self.subTest(cut=cut), mock.patch.object(engine, "_load_definitions",
                                                          wraps=engine._load_definitions) as load:
                self.assertEqual(first, [])
                self.assertEqual(await engine.refresh_devices(), ["bc5"])
                self.assertEqual(load.await_count, 1)
                self.assertEqual(await engine.refresh_devices(), [])
        self.assertGreater(cut, 6)

    async def test_ebusd_gone_for_a_while_changes_nothing(self) -> None:
        bus, pub, engine, bridge = await self._bridge(NO_FILE)
        await self._again(engine, bridge)
        bus.down = True
        await self._again(engine, bridge)
        self.assertFalse(pub.last("weishaupt/bridge/info")["health"]["ok"])
        self.assertEqual(self._shown(pub)[0], ["18"])

    async def test_nothing_is_asked_of_the_bus(self) -> None:
        bus, _, engine, _ = await self._bridge(NO_FILE)
        self.assertEqual((bus.reads, bus.writes), ([], []))
        await engine.refresh_devices()
        self.assertEqual((bus.reads, bus.writes), ([], []))

    async def test_as_ebusd_writes_it(self) -> None:
        text = ('version: ebusd 26.1.p20261120\nsignal: acquired\n'
                'address 08: slave #11, scanned "MF=Kromschroeder;ID=W;SW=1104;HW=5103", '
                'loaded "kromschroeder/08.w.bc1.SW1104.csv"\n'
                'address 18: slave #14, scanned "MF=Kromschroeder;ID=W;SW=9999;HW=0102"\n'
                'address 38: slave #20, scanning\naddress 78: slave #22, scanned\naddress 31: master #8, ebusd')
        _, pub, engine, bridge = await self._bridge(*parse_info(text).addresses.values())
        await self._again(engine, bridge)
        self.assertEqual(self._shown(pub)[0], ["18"])

    # ---- identified, its file not loaded yet (0.6.6) ----------------------------------------------------------

    @staticmethod
    def _load_18(bus: CascadeEbusd) -> None:
        bus.others = {}
        bus.files["18"] = "18.w.bc2.SW1104"
        bus.circuits.add("bc2")

    def _ever_named(self, pub: FakePublisher) -> list[str]:
        return sorted({a for t, p, _ in pub.messages if t == "weishaupt/bridge/info"
                       for a in p["boilers_without_definitions"]})

    async def _passes(self, bus: CascadeEbusd, pub: FakePublisher, bridge: MqttBridge, seconds: float,
                      uncovered: list[str]) -> float | None:
        """Reading passes for `seconds`; when `uncovered` was published first, in seconds."""
        start, shown = bus.now, None
        while bus.now - start <= seconds:
            await bridge.poll_pass()
            if shown is None and self._shown(pub)[0] == uncovered:
                shown = bus.now - start
            bus.now += bridge.config.poll_passive_interval
        return shown

    async def test_a_covered_boiler_seen_before_its_file_is_loaded(self) -> None:
        for at_start in (True, False):
            with self.subTest(at_start=at_start):
                files = {**ONE_BOILER}
                bus, pub, engine, bridge = await self._bridge(*([NO_FILE] if at_start else []), files=files)
                bus.others = {"18": NO_FILE}
                with self.assertLogs("weishaupt2mqtt.engine", "INFO") as log:
                    await bridge.poll_pass()
                    self.assertEqual(self._shown(pub), ([], WAITING_AT_18))
                    bus.now += 2
                    self._load_18(bus)
                    await self._passes(bus, pub, bridge, 30, [])
                self.assertIn("bc2", pub.last("weishaupt/bridge/info")["circuits"])
                self.assertEqual(self._ever_named(pub), [])
                self.assertNotIn("no definitions of this release", "\n".join(log.output))
                self.assertFalse(engine.boilers_due())

    async def test_an_uncovered_boiler_is_named_soon_and_stays(self) -> None:
        for intervals in ({}, {"poll_cyclic_interval": 1.0}, {"poll_cyclic_interval": 3600.0}):
            with self.subTest(intervals=intervals):
                bus, pub, engine, bridge = await self._bridge(NO_FILE)
                for name, value in intervals.items():
                    object.__setattr__(bridge.config, name, value)
                shown = await self._passes(bus, pub, bridge, 40, ["18"])
                assert shown is not None
                self.assertGreaterEqual(shown, NO_FILE_AFTER)
                self.assertLessEqual(shown, NO_FILE_AFTER + bridge.config.poll_passive_interval)
                before = len(pub.messages)
                await self._passes(bus, pub, bridge, 200, ["18"])
                self.assertTrue(all(p["boilers_without_definitions"] == ["18"] for t, p, _ in pub.messages[before:]
                                    if t == "weishaupt/bridge/info"))
                self.assertFalse(engine.boilers_due())

    async def test_named_during_a_long_pass_without_a_look_at_each_read(self) -> None:
        bus, pub, engine, bridge = await self._bridge(NO_FILE)
        bus.read_cost = 1.0
        start, looks, named = bus.now, bus.looks, None
        whole = bus.read

        async def read(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
            nonlocal named
            if named is None and self._shown(pub)[0] == ["18"]:  # published during the pass
                named = bus.now - start
            return await whole(circuit, name, max_age)

        with mock.patch.object(bus, "read", read):
            await bridge.poll_pass()
        length = bus.now - start
        self.assertGreater(length, 120)
        assert named is not None
        self.assertLessEqual(named, NO_FILE_AFTER + 2)
        self.assertLessEqual(bus.looks - looks, length / 60 + 3)  # then each minute, as for any circuit waited for

    async def test_looked_for_while_circuits_just_found_are_read_in_full(self) -> None:
        # while the settings are read, ebusd loads the files of two devices, identifies 18 and scans on
        for loaded in (False, True):
            with self.subTest(loaded=loaded):
                bus, pub, engine, bridge = await self._bridge(UNSCANNED, files={"08": ONE_BOILER["08"], "15": "15.w.ka"})
                bus.scan = "running"
                whole = bus.read
                late: list[float] = []  # when a read of the two devices began
                named: list[float] = []  # when a read began with 18 published as uncovered

                async def read(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
                    bus.read_cost = 0.0 if bridge._hearing else 3.0
                    if engine.model.messages[f"{circuit}/{name}"].reading_class == "on_demand" and "35" not in bus.files:
                        bus.others = {"18": NO_FILE}
                        bus.files.update({"50": ONE_BOILER["50"], "35": ONE_BOILER["35"]})
                        bus.circuits |= {"em1", "fs1"}
                    if circuit in ("em1", "fs1"):
                        late.append(bus.now)
                    if loaded and late and bus.now - late[0] > 45:
                        self._load_18(bus)
                    if self._shown(pub)[0]:
                        named.append(bus.now)
                    return await whole(circuit, name, max_age)

                with mock.patch.object(bus, "read", read):
                    await bridge.poll_pass()
                self.assertGreater(late[-1] - late[0], 120)  # read in full, which is long
                self.assertFalse(engine.boilers_due())
                if loaded:
                    self.assertEqual(self._ever_named(pub), [])
                    settings = {m.name for m in engine.model.messages.values()
                                if m.circuit == "bc2" and m.reading_class == "on_demand"}
                    self.assertTrue(settings & set(pub.last("weishaupt/bc2/state")))  # read in full after the two
                else:
                    self.assertGreaterEqual(named[0] - late[0], NO_FILE_AT_MOST)
                    self.assertLessEqual(named[0] - late[0], NO_FILE_AT_MOST + NO_FILE_AFTER + 5)

    async def test_found_during_a_full_read_that_ebusd_cuts_short(self) -> None:
        # 18 waits for its turn behind two devices just found when ebusd stops answering: read in full once it is back
        bus, pub, engine, bridge = await self._bridge(UNSCANNED, files={"08": ONE_BOILER["08"], "15": "15.w.ka"})
        whole = bus.read
        found: list[float] = []  # when a read of the two devices began
        lost = False

        async def read(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
            nonlocal lost
            bus.read_cost = 0.0 if bridge._hearing else 3.0
            if engine.model.messages[f"{circuit}/{name}"].reading_class == "on_demand" and "35" not in bus.files:
                bus.others = {"18": NO_FILE}
                bus.files.update({"50": ONE_BOILER["50"], "35": ONE_BOILER["35"]})
                bus.circuits |= {"em1", "fs1"}
            if circuit in ("em1", "fs1"):
                found.append(bus.now)
                if "18" not in bus.files and bus.now - found[0] > 5:
                    self._load_18(bus)
            if not lost and "bc2" in engine.present_circuits:
                lost = bus.down = True
            if bus.down:
                raise EbusdConnectionError("cannot connect to ebusd: refused")
            return await whole(circuit, name, max_age)

        with mock.patch.object(bus, "read", read):
            await bridge.poll_pass()
            self.assertTrue(lost)
            self.assertFalse(engine.ebusd_reachable)
            bus.down = False
            for _ in range(3):
                bus.now += 15
                await bridge.poll_pass()
        settings = {m.name for m in engine.model.messages.values()
                    if m.circuit == "bc2" and m.reading_class == "on_demand"}
        self.assertTrue(settings & set(pub.last("weishaupt/bc2/state")))

    async def test_while_the_scan_of_ebusd_is_running(self) -> None:
        # a full scan identifies every device before it loads the file of the first
        for loaded in (True, False):
            with self.subTest(loaded=loaded):
                bus, pub, engine, bridge = await self._bridge(NO_FILE)
                bus.scan = "running, some messages pending"
                self.assertIsNone(await self._passes(bus, pub, bridge, 40, ["18"]))
                if loaded:
                    self._load_18(bus)
                shown = await self._passes(bus, pub, bridge, NO_FILE_AT_MOST, ["18"])
                self.assertEqual(shown is not None, not loaded)
                self.assertEqual(self._ever_named(pub), [] if loaded else ["18"])

    async def test_a_restart_of_ebusd_starts_the_wait_anew(self) -> None:
        bus, pub, engine, bridge = await self._bridge(NO_FILE)
        bus.down = True
        await self._again(engine, bridge)
        bus.down = False
        await self._again(engine, bridge)  # identified again, its file not loaded: long after it was first seen so
        self.assertEqual(self._shown(pub)[0], [])
        self._load_18(bus)
        await self._again(engine, bridge)
        self.assertEqual(self._ever_named(pub), [])
        # and a covered boiler read before the restart
        bus.others = {"18": NO_FILE}
        del bus.files["18"]
        bus.circuits.discard("bc2")
        await self._again(engine, bridge)
        self._load_18(bus)
        await self._again(engine, bridge)
        self.assertEqual(self._ever_named(pub), [])

    async def test_a_boiler_named_stays_named_across_a_restart_not_seen(self) -> None:
        bus, pub, engine, bridge = await self._bridge(_file("18", "kromschroeder/18..hc.csv"))
        self.assertEqual(self._shown(pub)[0], ["18"])
        bus.others = {"18": NO_FILE}
        await self._again(engine, bridge)
        self.assertEqual(self._shown(pub)[0], ["18"])

    async def test_a_boiler_switched_off_while_it_is_held_back(self) -> None:
        bus, pub, engine, bridge = await self._bridge(NO_FILE)
        bus.others = {}
        await self._again(engine, bridge)
        self.assertFalse(engine.boilers_due())
        bus.others = {"18": NO_FILE}  # back much later: it waits anew
        await self._again(engine, bridge)
        self.assertEqual(self._shown(pub)[0], [])
        bus.now += NO_FILE_AFTER
        self.assertTrue(engine.boilers_due())
        await self._again(engine, bridge)
        self.assertEqual(self._shown(pub)[0], ["18"])


if __name__ == "__main__":
    unittest.main()
