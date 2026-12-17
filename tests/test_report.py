"""The installation report (`report` of `bridge/config/set`): the bridge reads its own fixed list, reads only, and
answers on `bridge/result`. report_core.py and ebusd.py are copies of the companion's (ha-weishaupt); the list's
checks are repeated here."""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from weishaupt2mqtt import engine as engine_module  # noqa: E402
from weishaupt2mqtt import report_core as rc  # noqa: E402
from weishaupt2mqtt.ebusd import CommandRefused, EbusdError, check_command, check_report_hex, parse_info  # noqa: E402

from test_bridge import FakePublisher, TestWeishaupt2Mqtt  # noqa: E402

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
                         "080903038af402", "0850220400d8501000", "08502203005010", "35502203d85010"):
            self.assertFalse(rc.allowed(telegram), telegram)
            with self.assertRaises(CommandRefused):
                check_report_hex(f"hex {telegram}")
        with self.assertRaises(CommandRefused):
            check_command("hex 08502203d85010")  # the reading loop and the writes never send `hex`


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
