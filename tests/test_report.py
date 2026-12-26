"""The installation report (`report` of `bridge/config/set`): the bridge reads its own fixed list, reads only, and
answers on `bridge/result`. report_core.py and ebusd.py are copies of the companion's (ha-weishaupt); the list's
checks are repeated here."""
from __future__ import annotations

import asyncio
import json
import re
import unittest
from pathlib import Path
from unittest import mock

from weishaupt2mqtt import engine as engine_module
from weishaupt2mqtt import report_core as rc
from weishaupt2mqtt.ebusd import CommandRefused, EbusdConnectionError, EbusdError, EbusdNoSignal, check_command, check_report_hex, parse_info

from test_bridge import TestWeishaupt2Mqtt

INFO = ('version: ebusd 26.1\nsignal: acquired\naddress 31: master #8, ebusd\n'
        'address 08: slave #11, scanned "MF=Kromschroeder;ID=W;SW=0315;HW=0301", loaded "kromschroeder/08.w.ga315.SW0315.csv"\n'
        'address 15: slave #2, scanned "MF=TEM;ID=19146;SW=2522;HW=1112"\n'
        'address 53: slave, scanned "MF=Kromschroeder;ID=W;SW=2305"\n')
FIND = "r,ga315,P42P43,parameter block,,08,5000,dfb21b,,s,HEX:12,,,\n"


class ReportClient:
    """ebusd as the report sees it: `info`, `find`, `read -f`, and `hex` when `hex_enabled`."""

    def __init__(self, hex_enabled: bool) -> None:
        self.hex_enabled = hex_enabled
        self.sent: list[str] = []

    async def info(self):
        return parse_info(INFO)

    async def command(self, text: str) -> str:
        self.sent.append(text)
        if text == "find -f":
            return FIND
        if text == "read -f -c ga315 P42P43":
            return "0a1e00000000000000000000"
        if text == "find -e -h -vvv -c ga315 P42P43":
            return "ga315 P42P43 = 3108500003dfb21b / 0c0a1e00000000000000000000 [ZZ=08, lastup=x, active read]"
        raise EbusdError(f"{text}: element not found")

    async def report_hex(self, telegram: str) -> str:
        check_report_hex(f"hex {telegram}")
        self.sent.append(f"hex {telegram}")
        if not self.hex_enabled:
            raise EbusdError("hex command not enabled")
        return "0201ff"


class TestReportList(unittest.TestCase):
    def test_every_request_is_a_read(self) -> None:
        for request in rc.REQUESTS:
            for address in sorted(rc.TARGETS[request.target].addresses) or ["08", "0c"]:
                raw = rc.check_read(request.telegram(address))
                self.assertEqual(raw[3], len(raw) - 4)
                self.assertTrue(rc.allowed(request.telegram(address)))

    def test_writes_and_free_bytes_are_refused(self) -> None:
        for telegram in ("085023057be6fd0703", "0850140100", "fe070009000d05471418110326", "080901038af402",
                         "080903038af402", "0850220400d8501000", "08502203005010", "35502203d85010",
                         "3850230500d8501000", "1c5023057be6fd0703", "54502203d85010", "10502203d85010"):
            self.assertFalse(rc.allowed(telegram), telegram)
            with self.assertRaises(CommandRefused):
                check_report_hex(f"hex {telegram}")
        with self.assertRaises(CommandRefused):
            check_command("hex 08502203d85010")  # the reading loop and the writes never send `hex`


# LIST_VERSION -> list_fingerprint(): the same table as the companion's tests/test_report_requests.py. A list changed
# without its version raised, or one copy changed and not the other, fails here or there.
FINGERPRINTS = {2: "0d03679007ee81c0", 3: "5e460cbd406fc3c1"}
COMPANION_COPY = Path(__file__).resolve().parents[2] / "ha-weishaupt" / "custom_components" / "weishaupt" / "report_core.py"


MODULES = ("50", "51", "52", "53", "54", "55", "56", "57")
# every address of every target: an oil boiler, four other boilers, the WRSol, eight room units, eight heating modules
LARGEST = [rc.Slave("08", "Kromschroeder", "W", "0500", "5103", ("ob",)),
           rc.Slave("15", "TEM", "19146", "2522", "1112", ("sol",)),
           *(rc.Slave(a, "Kromschroeder", "W", "0315", "0301") for a in ("18", "38", "78", "f8")),
           *(rc.Slave(a, "Kromschroeder", "W", "0110", "0301")
             for a in ("35", "75", "f5", "1c", "3c", "7c", "fc", "24", *MODULES))]


class TestReportListIsTheCompanions(unittest.TestCase):
    def test_the_list_is_pinned(self) -> None:
        self.assertEqual(rc.list_fingerprint(), FINGERPRINTS[rc.LIST_VERSION])

    @unittest.skipUnless(COMPANION_COPY.is_file(), "no checkout of ha-weishaupt beside this one")
    def test_the_companion_copy_of_the_same_version_is_the_same_file(self) -> None:
        text = COMPANION_COPY.read_text(encoding="utf-8")
        version = re.search(r"^LIST_VERSION = (\d+)", text, re.M)
        if version is None or int(version.group(1)) != rc.LIST_VERSION:
            self.skipTest("the companion's checkout carries another list version")
        self.assertEqual(text, Path(rc.__file__).read_text(encoding="utf-8"))

    def test_wrsol_reads_and_the_cap(self) -> None:
        wrsol = {r.body for r in rc.REQUESTS if r.target == "wrsol"}
        self.assertEqual(len(wrsol), 26)
        self.assertTrue({"0900038af402", "09000328f502", "09000300fc04", "09000330f40c"} <= wrsol)
        planned = rc.plan(LARGEST)
        self.assertEqual(len(planned), 201)
        self.assertEqual({a for t in rc.TARGETS.values() for a in t.addresses} - {s.address for s in LARGEST}, set())
        self.assertEqual(rc.cap(planned), (planned, []))
        self.assertEqual(rc.MAX_REQUESTS, 225)
        kept, left = rc.cap(planned, 120)
        self.assertEqual((len(kept), len(left)), (120, 81))
        self.assertFalse({a for a, _ in left} & set(MODULES))  # the short lists stay whole

    def test_every_planned_request_of_the_largest_installation_is_a_read(self) -> None:
        for address, request in rc.plan(LARGEST):
            telegram = request.telegram(address)
            rc.check_read(telegram)
            check_report_hex(f"hex {telegram}")
            self.assertIn(telegram[2:6], {"0704", "5022", "5000", "5003", "0900", "0902"})


class TestReportEngine(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._gap = engine_module.REPORT_GAP
        engine_module.REPORT_GAP = 0.0

    def tearDown(self) -> None:
        engine_module.REPORT_GAP = self._gap

    async def _engine(self, client):
        helper = TestWeishaupt2Mqtt()
        _, _, engine, _ = await helper._make_bridge()
        engine.client = client
        return engine

    async def test_without_hex(self) -> None:
        client = ReportClient(hex_enabled=False)
        engine = await self._engine(client)
        raw = await engine.installation_report()
        self.assertEqual(raw["raw_reads"], "disabled")
        block = next(r for r in raw["requests"] if r["id"] == "eeprom_1b")
        self.assertEqual((block["via"], block["decoded"], block["answer"]),
                         ("definition", "0a1e00000000000000000000", "0c0a1e00000000000000000000"))
        self.assertEqual(len([c for c in client.sent if c.startswith("hex ")]), 1)  # then no other
        ids = {(r["address"], r["id"]) for r in raw["requests"]}
        self.assertIn(("15", "wrsol_f48a_09_02"), ids)
        self.assertIn(("53", "flow_temp"), ids)

    async def test_with_hex(self) -> None:
        client = ReportClient(hex_enabled=True)
        engine = await self._engine(client)
        raw = await engine.installation_report()
        self.assertEqual(raw["raw_reads"], "enabled")
        self.assertTrue(all(c.split()[0] in ("find", "read", "hex") for c in client.sent))
        self.assertNotIn("hex 08500003dfb21b", client.sent)  # read through its definition


class LargestClient(ReportClient):
    """The largest installation, with 24 other slaves: the cap is reached. Every raw read is answered, and takes 2 s of
    the test's clock, as the gap between two requests does."""

    def __init__(self) -> None:
        super().__init__(hex_enabled=True)
        self.clock = 1000.0
        self.after_each = None

    async def info(self):
        text = "version: ebusd 26.1\nsignal: acquired\n"
        for s in LARGEST:
            text += (f'address {s.address}: slave, scanned "MF={s.manufacturer};ID={s.ident};SW={s.software};'
                     f'HW={s.hardware}"\n')
        others = [f"{high:x}{low}" for low in "bd" for high in range(12)]
        return parse_info(text + "".join(f"address {a}: slave\n" for a in others))

    async def report_hex(self, telegram: str) -> str:
        check_report_hex(f"hex {telegram}")
        self.sent.append(f"hex {telegram}")
        self.clock += 2.0
        await self.after_each()
        return "10" + "ff" * 16


class TestLargestReport(unittest.IsolatedAsyncioTestCase):
    async def test_the_bridge_stays_online_and_the_answer_is_published(self) -> None:
        """More than seven minutes of reading: the reading loop waits, which is no stall of it, and the answer is far under
        the size a message may have."""
        helper = TestWeishaupt2Mqtt()
        _, pub, engine, bridge = await helper._make_bridge()
        await bridge.publish_startup()
        client = LargestClient()
        engine.client = client
        engine._monotonic = lambda: client.clock
        engine.touch()
        client.after_each = bridge.publish_health
        with mock.patch.object(engine_module, "REPORT_GAP", 0.0):
            await bridge.handle_message("weishaupt/bridge/config/set", '{"report": true}')
            await bridge._report_task
        self.assertGreater(client.clock - 1000.0, engine_module.STALL_AFTER)
        self.assertEqual([body for topic, body, _ in pub.messages if topic == "weishaupt/bridge/state"], ["online"])
        report = pub.last("weishaupt/bridge/result")["report"]
        self.assertEqual((report["list_version"], report["sent"]), (3, rc.MAX_REQUESTS))
        self.assertLess(pub.largest, bridge.config.mqtt_max_payload)
        self.assertLess(len(json.dumps(pub.last("weishaupt/bridge/result"))), 200_000)


class LostClient(LargestClient):
    """ebusd (`error` a connection error) or the signal goes for `losses` requests, from the 20th one on."""

    def __init__(self, error: EbusdError, losses: int) -> None:
        super().__init__()
        self.error, self.losses = error, losses

    async def report_hex(self, telegram: str) -> str:
        if len(self.sent) >= 20 and self.losses:
            self.losses -= 1
            raise self.error
        return await super().report_hex(telegram)


class TestReportWithoutEbusd(unittest.IsolatedAsyncioTestCase):
    async def _report(self, error: EbusdError, losses: int):
        helper = TestWeishaupt2Mqtt()
        bus, pub, engine, bridge = await helper._make_bridge()
        await bridge.publish_startup()
        client = LostClient(error, losses)
        engine.client = client
        client.after_each = bridge.publish_health
        with mock.patch.object(engine_module, "REPORT_GAP", 0.0):
            await bridge.handle_message("weishaupt/bridge/config/set", '{"report": true}')
            await bridge._report_task
        return bus, pub, engine, bridge, client

    async def test_the_report_ends_and_the_bridge_says_it(self) -> None:
        for error, reason in ((EbusdConnectionError("cannot connect to ebusd: refused"), "ebusd_unreachable"),
                              (EbusdNoSignal("no signal"), "no_bus_signal")):
            with self.subTest(reason=reason):
                bus, pub, engine, bridge, client = await self._report(error, 1000)
                result = pub.last("weishaupt/bridge/result")
                self.assertEqual((result["status"], result["reason"]), ("error", "report_failed"))
                self.assertIn(str(error), result["detail"])
                self.assertEqual(1000 - client.losses, engine_module.REPORT_LOSSES_AT_MOST)
                engine.client = bus
                bus.down, bus.signal = reason == "ebusd_unreachable", False
                bridge.tick = 1  # not a pass that asks ebusd for its state in any case
                await bridge.poll_pass()
                self.assertEqual(pub.last("weishaupt/bridge/state"), "offline")
                self.assertEqual(pub.last("weishaupt/bridge/info")["health"]["reason"], reason)

    async def test_a_short_loss_does_not_end_it(self) -> None:
        _, pub, engine, _, _ = await self._report(EbusdNoSignal("no signal"), engine_module.REPORT_LOSSES_AT_MOST - 1)
        result = pub.last("weishaupt/bridge/result")
        self.assertEqual((result["status"], result["report"]["sent"]), ("ok", rc.MAX_REQUESTS))
        self.assertTrue(engine.ebusd_reachable)
        self.assertFalse(engine.signal_lost)


class TestReportHoldsTheReadingLoop(unittest.IsolatedAsyncioTestCase):
    async def test_reading_loop_waits(self) -> None:
        """While the report reads, a read of the reading loop waits for it: only the report's paced requests are
        on the bus."""
        helper = TestWeishaupt2Mqtt()
        fake, _, engine, _ = await helper._make_bridge()
        gate = asyncio.Event()

        async def report():
            await gate.wait()
            return {}

        engine._installation_report = report
        task = asyncio.create_task(engine.installation_report())
        await asyncio.sleep(0)
        read = asyncio.create_task(engine._poll_read("ka", "OutsideTemp", 60))
        await asyncio.sleep(0.05)
        self.assertFalse(read.done())
        gate.set()
        await task
        self.assertEqual(await read, ("7.5",))


class TestReportCommand(unittest.IsolatedAsyncioTestCase):
    async def test_report_answered_on_bridge_result(self) -> None:
        helper = TestWeishaupt2Mqtt()
        _, pub, engine, bridge = await helper._make_bridge()

        async def report():
            return {"list_version": rc.LIST_VERSION, "raw_reads": "not needed", "requests": []}

        engine.installation_report = report
        await bridge.handle_message("weishaupt/bridge/config/set", '{"report": true, "correlation_id": "c1"}')
        await asyncio.sleep(0)
        await bridge._report_task
        result = pub.last("weishaupt/bridge/result")
        self.assertEqual((result["status"], result["correlation_id"]), ("ok", "c1"))
        self.assertEqual(result["report"]["list_version"], rc.LIST_VERSION)

    async def test_report_refusals(self) -> None:
        helper = TestWeishaupt2Mqtt()
        _, pub, engine, bridge = await helper._make_bridge()
        for body in ('{"report": "08502203d85010"}', '{"report": true, "writes_enabled": true}',
                     '{"report": ["hex"]}'):
            await bridge.handle_message("weishaupt/bridge/config/set", body)
            self.assertEqual(pub.last("weishaupt/bridge/result")["reason"], "invalid_payload", body)
        gate = asyncio.Event()

        async def slow():
            await gate.wait()
            return {"requests": []}

        engine.installation_report = slow
        await bridge.handle_message("weishaupt/bridge/config/set", '{"report": true}')
        await bridge.handle_message("weishaupt/bridge/config/set", '{"report": true, "correlation_id": "c2"}')
        self.assertEqual(pub.last("weishaupt/bridge/result")["reason"], "report_running")
        gate.set()
        await bridge._report_task
        self.assertEqual(pub.last("weishaupt/bridge/result")["status"], "ok")
        json.dumps(pub.last("weishaupt/bridge/result"), allow_nan=False)


if __name__ == "__main__":
    unittest.main()
