"""A field check (`check` of `bridge/config/set`): a few messages of the metadata read twice at once, with their bytes,
in place of the reading loop. Names only, never bytes; one at a time."""
from __future__ import annotations

import asyncio
import json
import re
import unittest
from pathlib import Path

from weishaupt2mqtt import check_core
from weishaupt2mqtt import engine as engine_module
from weishaupt2mqtt import report_core as rc
from weishaupt2mqtt.model import Model

from test_bridge import TestWeishaupt2Mqtt

INFO = 'address 15: slave #2, scanned "MF=Kromschroeder;ID=W;SW=0610;HW=0301", loaded "kromschroeder/15.w.ka.csv"\n'
FIND = ("r,ka,OutsideTemp,,,15,5022,cc1200,temp,s,SIN,10,,\n"
        "r,ka,WithField,,,15,5022,cc1300,x,m,UCH,,,,y,s,UCH,,,\n"
        "r,ka,ToAMaster,,,10,5022,cc1400,z,s,UCH,,,\n")
COMPANION_COPY = Path(__file__).resolve().parents[2] / "ha-weishaupt" / "custom_components" / "weishaupt" / "check_core.py"

HYPOTHESES = Path(__file__).resolve().parent / "data" / "metadata-4.0.0-rc.2.json"


class Ebusd:
    def __init__(self, answers=("7.5", "7.6"), sent="311550220" + "3cc1200") -> None:
        self.asked: list[str] = []
        self.answers = list(answers)
        self.sent = sent

    async def command(self, text: str) -> str:
        self.asked.append(text)
        if text.startswith("read"):
            return self.answers.pop(0)
        return f"ka OutsideTemp = {self.sent} / 024b00 [ZZ=15, active read]"


async def _nothing() -> None:
    pass


class TestCore(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, ebusd, *keys):
        return await check_core.collect(ebusd, keys, rc.parse_slaves(INFO), rc.parse_read_definitions(FIND), _nothing, _nothing)

    async def test_two_reads_with_bytes_and_the_device(self) -> None:
        ebusd = Ebusd()
        (entry,) = await self._collect(ebusd, "ka/OutsideTemp", "ka/OutsideTemp")
        self.assertEqual([(r["decoded"], r["answer"]) for r in entry["reads"]], [("7.5", "024b00"), ("7.6", "024b00")])
        self.assertEqual((entry["telegram"], entry["address"], entry["device"]["software"]), ("15502203cc1200", "15", "0610"))
        self.assertTrue(all(c.startswith(("read -f -c ka ", "find -e -h -vvv -c ka ")) for c in ebusd.asked))

    async def test_a_failed_read_has_no_bytes_of_an_earlier_one(self) -> None:
        (entry,) = await self._collect(Ebusd(("ERR: read timeout", "7.6")), "ka/OutsideTemp")
        self.assertEqual((entry["reads"][0]["error"], entry["reads"][0]["answer"]), ("ERR: read timeout", None))
        self.assertEqual(entry["reads"][1]["answer"], "024b00")

    async def test_bytes_of_another_request_are_not_given(self) -> None:
        (entry,) = await self._collect(Ebusd(sent="31155022039999ff"), "ka/OutsideTemp")
        self.assertIsNone(entry["reads"][0]["answer"])

    async def test_nothing_is_sent_for_what_is_no_plain_read(self) -> None:
        ebusd = Ebusd()
        entries = await self._collect(ebusd, "ka/WithField", "ka/ToAMaster", "ka/Unknown")
        self.assertEqual([e["error"] for e in entries],
                         [check_core.NOT_A_READ, check_core.NOT_A_READ, check_core.NOT_LISTED])
        self.assertEqual(ebusd.asked, [])

    @unittest.skipUnless(COMPANION_COPY.is_file(), "no companion checkout with check_core.py beside this one")
    def test_the_companion_has_the_same_file(self) -> None:
        self.assertEqual(COMPANION_COPY.read_text(), Path(check_core.__file__).read_text())


class TestCommand(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._kept = engine_module.REPORT_GAP, engine_module.CHECK_PAUSE
        engine_module.REPORT_GAP = engine_module.CHECK_PAUSE = 0.0

    def tearDown(self) -> None:
        engine_module.REPORT_GAP, engine_module.CHECK_PAUSE = self._kept

    async def _send(self, bridge, pub, payload):
        await bridge.handle_message("weishaupt/bridge/config/set", json.dumps(payload))
        if bridge._report_task is not None:
            await bridge._report_task
        return pub.last("weishaupt/bridge/result")

    async def test_refused(self) -> None:
        _, pub, engine, bridge = await TestWeishaupt2Mqtt()._make_bridge()
        passive = next(m.key for m in engine.model.messages.values() if m.passive)
        for check in (True, [], "ka/OutsideTemp", ["08502203d85010"], ["ka/Nothing"], [7], [passive], ["ka/OutsideTemp"] * 11):
            result = await self._send(bridge, pub, {"check": check})
            self.assertEqual((result["status"], result["reason"]), ("refused", "invalid_payload"), check)
        result = await self._send(bridge, pub, {"check": ["ka/OutsideTemp"], "writes_enabled": True})
        self.assertEqual(result["reason"], "invalid_payload")
        self.assertIsNone(bridge._report_task)

    async def test_a_hypothesis_needs_the_experimental_reads(self) -> None:
        _, _, engine, _ = await TestWeishaupt2Mqtt()._make_bridge()
        engine.model = Model.load(HYPOTHESES)
        key = next(k for k, h in engine.model.hypotheses.items())
        with self.assertRaisesRegex(ValueError, "experimental"):
            engine.check_keys([key])
        engine.model = Model.load(HYPOTHESES, experimental=True)
        self.assertEqual(engine.check_keys([key]), [key])

    async def test_answered_and_one_at_a_time(self) -> None:
        _, pub, engine, bridge = await TestWeishaupt2Mqtt()._make_bridge()
        gate = asyncio.Event()

        async def check(keys):
            await gate.wait()
            return {"entries": [{"key": k} for k in keys]}

        engine.field_check = check
        await bridge.handle_message("weishaupt/bridge/config/set", '{"check": ["ka/OutsideTemp"], "correlation_id": "c1"}')
        for body in ('{"check": ["ka/OutsideTemp"]}', '{"report": true}'):
            await bridge.handle_message("weishaupt/bridge/config/set", body)
            self.assertEqual(pub.last("weishaupt/bridge/result")["reason"], "report_running")
        gate.set()
        await bridge._report_task
        result = pub.last("weishaupt/bridge/result")
        self.assertEqual((result["status"], result["correlation_id"], result["check"]["entries"]),
                         ("ok", "c1", [{"key": "ka/OutsideTemp"}]))

    async def test_not_beside_a_write_to_a_boiler(self) -> None:
        _, pub, engine, bridge = await TestWeishaupt2Mqtt()._make_bridge()
        engine.boiler_writes.running = {"key": "x"}
        self.assertEqual((await self._send(bridge, pub, {"check": ["ka/OutsideTemp"]}))["reason"], "boiler_write_running")

    async def test_read_for_real_by_the_engine(self) -> None:
        _, pub, engine, bridge = await TestWeishaupt2Mqtt()._make_bridge()
        asked: list[str] = []

        class Client:
            async def info(self):
                from weishaupt2mqtt.ebusd import parse_info
                return parse_info(INFO)

            async def command(self, text):
                asked.append(text)
                return FIND if text == "find -f" else await Ebusd(("7.5",)).command(text)

        engine.client = Client()
        result = await self._send(bridge, pub, {"check": ["ka/OutsideTemp"]})
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(len(result["check"]["entries"][0]["reads"]), 2)
        self.assertEqual(result["check"]["versions"]["definitions"], engine.model.version)
        self.assertFalse(engine._report_lock.locked())
        self.assertFalse(any(re.match("write|hex", c) for c in asked))

    async def test_a_lost_ebusd_is_answered(self) -> None:
        _, pub, engine, bridge = await TestWeishaupt2Mqtt()._make_bridge()

        async def lost(keys):
            raise OSError("gone")

        engine.field_check = lost
        self.assertEqual((await self._send(bridge, pub, {"check": ["ka/OutsideTemp"]}))["reason"], "check_failed")

    async def test_announced(self) -> None:
        _, _, engine, _ = await TestWeishaupt2Mqtt()._make_bridge()
        self.assertIs(engine.bridge_info()["field_checks"], True)


if __name__ == "__main__":
    unittest.main()
