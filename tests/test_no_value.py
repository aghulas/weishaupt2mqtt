"""What the bridge makes of two answers the definitions 4.7.1 bring: `-` for a register that holds no value, and a first
answer byte ebusd refuses. No bus, no broker."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_bridge import FakeEbusdClient, _wcrc_def
from test_definitions_4_0 import INSTALL
from test_definitions_4_7 import Ebusd47
from test_definitions_4_7_1 import METADATA_471, RAW_471
from test_oil_boiler import _no_pause
from weishaupt2mqtt.config import DEFAULT_METADATA_PATH, Config
from weishaupt2mqtt.ebusd import _raise_for
from weishaupt2mqtt.engine import WeishauptEngine, decode_message
from weishaupt2mqtt.model import Model


class NoValue(unittest.IsolatedAsyncioTestCase):
    """0x8000 in a register read as signed: ebusd answers `-`."""

    async def asyncSetUp(self) -> None:
        raw = json.loads(DEFAULT_METADATA_PATH.read_text(encoding="utf-8"))
        for name in ("RoomNormalTemp", "RoomSetbackTemp"):
            raw["messages"][f"fs1/{name}"]["fields"][0]["type"] = "SIN"
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "metadata.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.bus = FakeEbusdClient()
        self.bus.defs["fs1"][:2] = [_wcrc_def("fs1", "RoomNormalTemp", "35", "0102", "SIN", "10", "°C"),
                                    _wcrc_def("fs1", "RoomSetbackTemp", "35", "0202", "SIN", "10", "°C")]
        self.engine = WeishauptEngine(Config(metadata_path=path, writes_enabled=True),
                                      client=self.bus)  # type: ignore[arg-type]
        await self.engine.start()

    async def _write(self, name: str, value: float) -> tuple[str, str | None]:
        answer = await self.engine.write_setting("fs1", name, value, topic_level="user")
        return answer["status"], answer.get("reason")

    async def test_a_signed_setting_is_written(self) -> None:
        self.assertEqual(await self._write("RoomNormalTemp", 21.0), ("ok", None))
        self.assertEqual(len(self.bus.writes), 1)

    async def test_it_is_published_as_null(self) -> None:
        self.bus.values[("fs1", "RoomNormalTemp")] = ("-",)
        await self.engine.poll_messages(("cyclic", "on_demand"))
        self.assertIsNone(self.engine.states["fs1"]["RoomNormalTemp"])

    async def test_neither_it_nor_what_it_bounds_is_written(self) -> None:
        self.bus.values[("fs1", "RoomNormalTemp")] = ("-",)
        self.assertEqual(await self._write("RoomNormalTemp", 21.0), ("refused", "read_failed"))
        self.assertEqual(await self._write("RoomSetbackTemp", 17.0), ("refused", "linked_unknown"))
        self.assertEqual(self.bus.writes, [])
        self.assertEqual(self.engine.guard.used_last_hour, 0)


class LegionellaAtMidnight(unittest.IsolatedAsyncioTestCase):
    """ebusd answers the byte 00 of a time `-:-`: midnight for the legionella start time, on each circuit that has it."""

    async def test_it_is_published_as_a_time(self) -> None:
        bus = FakeEbusdClient()
        engine = WeishauptEngine(Config(), client=bus)  # type: ignore[arg-type]
        await engine.start()
        for answer, published in (("-:-", "00:00"), ("22:00", "22:00"), ("-", None)):
            with self.subTest(answer=answer):
                bus.values[("ka", "LegionellaStartTime")] = (answer,)
                await engine.poll_messages(("on_demand",))
                self.assertEqual(engine.states["ka"]["LegionellaStartTime"], published)

    def test_no_other_time_is_changed(self) -> None:
        messages = Model.load(METADATA_471).messages
        self.assertEqual(decode_message(messages["fs1/LegionellaStartTime"], ("-:-",)), (True, "00:00"))
        slot = decode_message(messages["fs1/HCProgram1Mon1"], ("-:-", "Enabled", "-:-", "Enabled"))[1]
        self.assertEqual((slot["totime"], slot["fromtime"]), ("-:-", "-:-"))
        other = replace(messages["fs1/LegionellaStartTime"], name="OtherTime")
        self.assertEqual(decode_message(other, ("-:-",)), (True, "-:-"))


class RefusedFirstByte(unittest.IsolatedAsyncioTestCase):
    async def test_the_device_is_asked_once_more_and_the_last_value_stays(self) -> None:
        """ebusd keeps the answer it refused (range 0 to 0 of `firstbyte`) as long as a value: the device is asked once more
        at once, then by the next pass of the settings, or by `refresh`. Where the range is not in the definitions, the
        bridge refuses the byte itself."""
        key = ("ga315", "TotalCounters")
        fields = [f["name"] for f in RAW_471["messages"]["/".join(key)]["fields"]]

        class Refusing(Ebusd47):
            answers: list[tuple[str, ...] | None] = []  # the last one stays
            ages: list[int] = []

            async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
                if (circuit, name) != key:
                    return await super().read(circuit, name, max_age)
                self.ages.append(max_age)
                answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
                if answer is None:
                    _raise_for("ERR: argument value out of valid range", "read")
                assert answer is not None
                return answer

        bus = Refusing(RAW_471, {"08": "08.w.ga315.SW0315", "15": "15.w.ka"}, INSTALL)
        engine = WeishauptEngine(Config(metadata_path=METADATA_471), client=bus)  # type: ignore[arg-type]
        with mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause):
            await engine.start()
            seven, eight = (("0", *(n for _ in fields[1:])) for n in "78")
            for refused in (None, ("1", *("9" for _ in fields[1:]))):
                bus.answers, bus.ages = [seven], []
                await engine.poll_messages(("on_demand",))
                good = engine.states["ga315"]["TotalCounters"]
                self.assertEqual(set(good.values()) - {0}, {7})
                bus.answers = [refused]
                await engine.poll_messages(("on_demand",))
                self.assertEqual(engine.states["ga315"]["TotalCounters"], good)
                _, missed = await engine._refresh_messages(["ga315/TotalCounters"])
                self.assertEqual([m["reason"] for m in missed], ["read_failed"])
                self.assertEqual(bus.ages, [3600, 3600, 0, 0])

                bus.answers, bus.ages = [refused, eight], []  # once only
                await engine.poll_messages(("on_demand",))
                self.assertEqual(set(engine.states["ga315"]["TotalCounters"].values()) - {0}, {8})
                self.assertEqual(bus.ages, [3600, 0])


if __name__ == "__main__":
    unittest.main()
