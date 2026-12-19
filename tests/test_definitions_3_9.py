"""The bridge with the metadata of the definitions 3.9 (3.9.0, `data/metadata-3.9.0.json` and
`data/fixtures-3.9.0.json`, checked against the release's `sha256sums-3.9.0.txt`).

- 25 read-only settings: on the system manager (`ka`), the heating modules (`em2`, `em3`) and the room units (`fs1`
  to `fs3`), the settings the vendor tool reads on its screens.
- The holiday years of the room units, `HolidayStartYear` and `HolidayEndYear` (registers 1d 01 and 20 01 of `fs1`,
  `fs2`, `fs3`), get the range 0 to 99: with a range, the six become writable (before: "no range", not writable).
- `ka/CalorifierSwitchDiff` stops at 7 K (20 before), the vendor tool's own bound.
- The room units' `FrostProtectionLimitTemp` carries `off = 1.0`: a reading of +1.0 means off. The field keeps the
  write range -20 to 0, so the bridge refuses to write 1.0; the descriptor passes `off`.
- `ErrorId` of `em1` and `fs1` to `fs3` (register 2970, the vendor tool's history selector) becomes
  `HistorySelector`, with `renamed_from`.
- The WRSol adds `wrsol/CollectorPumpAverageSpeed` (%, 0 to 100) and `wrsol/CollectorPower` (kW), read only.

Nothing is removed or moved. Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import jsonschema  # noqa: E402

from test_definitions_3 import SCHEMA  # noqa: E402
from test_definitions_3_3 import RawPublisher  # noqa: E402
from test_definitions_3_7 import BASE, WRSOL_37, Ebusd37  # noqa: E402
from test_oil_boiler import REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import Definition, FieldDefinition  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine, _parse_scalar  # noqa: E402
from weishaupt2mqtt.model import Model  # noqa: E402

METADATA_39 = HERE / "data" / "metadata-3.9.0.json"
FIXTURES_39 = HERE / "data" / "fixtures-3.9.0.json"
METADATA_38 = HERE / "data" / "metadata-3.8.0.json"
# from the release's sha256sums-3.9.0.txt
SHA256 = {METADATA_39: "58a6346a56168507b99f0b53a6c60d5b96ba12b818c7fcdf19f53aef895218a7",
          FIXTURES_39: "7efd536faca3e1a80f9d8a78074eab0a3fba20b24c9e2a40e11f98f5d4cb7ce9"}
NEW = tuple(f"ka/{n}" for n in ("DHWMaxTemp", "DHWMaxLoad", "OutputMFA1Function", "OutputMFA2Function",
                                 "OutputVAFunction", "InputH1Function", "InputN1Signal", "SequenceChange")) \
    + tuple(f"{c}/{n}" for c in ("em2", "em3") for n in ("NormalSupplyTemp", "SetbackSupplyTemp", "ReducedOperation",
                                                          "PumpControl", "SolarYieldHC")) \
    + tuple(f"{c}/{n}" for c in ("fs1", "fs3") for n in ("ReducedOperation", "BuildingConstruction",
                                                          "RoomSensorConfig")) \
    + ("fs2/ReducedOperation",)
NEW_WRSOL = ("wrsol/CollectorPumpAverageSpeed", "wrsol/CollectorPower")
RENAMED = {f"{c}/HistorySelector": f"{c}/ErrorId" for c in ("em1", "fs1", "fs2", "fs3")}
FROST = tuple(f"{c}/FrostProtectionLimitTemp" for c in ("fs1", "fs2", "fs3"))
ROOM_UNITS = {"fs1": "35", "fs2": "75", "fs3": "f5"}
# name: (ID of the release's CSV, register, checksum of the telegram writing 24 in the record holiday-dates)
HOLIDAY_YEARS = {"HolidayStartYear": ("991d01", "1d01", "bc"), "HolidayEndYear": ("3d2001", "2001", "08")}
YEARS = tuple(f"{c}/{n}" for c in ROOM_UNITS for n in HOLIDAY_YEARS)


class Ebusd39(Ebusd37):
    """Ebusd37 with the write lines of 3.9.0 the tests use: the six holiday years, the calorifier differential and
    the frost protection limit (its write line: -20 to 0)."""

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        found = await super().definitions(circuit, write)
        if not write or circuit not in self.circuits:
            return found
        if circuit in ROOM_UNITS:
            found = [d for d in found if d.name not in HOLIDAY_YEARS] + [
                Definition("w", circuit, name, f"[WCRC] {name}", (FieldDefinition("value", "m", "UIN", "", ""),),
                           zz=ROOM_UNITS[circuit], pbsb="5023", id=ident)
                for name, (ident, _, _) in HOLIDAY_YEARS.items()]
            found = [d for d in found if d.name != "FrostProtectionLimitTemp"] + [Definition(
                "w", circuit, "FrostProtectionLimitTemp", "[WCRC] frost protection limit",
                (FieldDefinition("value", "m", "SIN", "10", "°C"),), zz=ROOM_UNITS[circuit], pbsb="5023",
                id="b2be02")]
        if circuit == "ka":
            found = found + [Definition(
                "w", "ka", "CalorifierSwitchDiff", "[WCRC] switching differential of the calorifier",
                (FieldDefinition("value", "m", "SIN", "10", "K"),), zz="15", pbsb="5023", id="f1e2fd")]
        return found


class Definitions39Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_39.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.from_dict(self.raw)

    async def _bridge(self, files: dict[str, str], **more: Any) -> tuple[Ebusd39, RawPublisher, WeishauptEngine]:
        config = Config(metadata_path=METADATA_39, base_topic=BASE, **more)
        bus = Ebusd39(self.model, files, FIXTURES_39)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return bus, pub, engine

    def _descriptor(self, pub: RawPublisher) -> dict[str, Any]:
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        return document

    # ---- the release ---------------------------------------------------------------------------------------

    def test_files_of_the_release(self) -> None:
        for path, digest in SHA256.items():
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest, path.name)
        self.assertEqual(self.raw["definitions"]["version"], "3.9.0")
        self.assertNotEqual(self.raw["definitions"].get("channel", "stable"), "test")

    def test_added_and_two_ranges(self) -> None:
        before = Model.from_dict(json.loads(METADATA_38.read_text(encoding="utf-8")))
        self.assertEqual(len(NEW) + len(NEW_WRSOL), 27)
        self.assertEqual(set(before.messages) - set(self.model.messages), set(RENAMED.values()))  # renamed only
        self.assertEqual(set(self.model.messages) - set(before.messages), set(NEW) | set(NEW_WRSOL) | set(RENAMED))
        for key, former in RENAMED.items():
            with self.subTest(key=key):
                self.assertEqual(self.model.messages[key].renamed_from, former)
                self.assertEqual(self.model.current_key(former), key)
                self.assertIsNone(self.model.messages[key].write)
        for key in YEARS:
            with self.subTest(key=key):
                (old,), (new,) = before.messages[key].fields, self.model.messages[key].fields
                self.assertEqual((old.minimum, old.maximum), (None, None))
                self.assertEqual((new.minimum, new.maximum), (0, 99))
        (old,), (new,) = (m.messages["ka/CalorifierSwitchDiff"].fields for m in (before, self.model))
        self.assertEqual((old.minimum, old.maximum, new.minimum, new.maximum, new.step), (1, 20, 1, 7, 0.5))

    # ---- the 25 read-only settings -------------------------------------------------------------------------

    def test_new_settings_read_only(self) -> None:
        for key in NEW:
            with self.subTest(key=key):
                message = self.model.messages[key]
                self.assertEqual(message.kind, "setting")
                self.assertTrue(message.read)
                self.assertIsNone(message.write)
                self.assertFalse(message.writable)
        self.assertFalse([d for d in self.model.number_entities if d.message.key in NEW])
        self.assertFalse([d for d in self.model.select_entities if d.message.key in NEW])

    async def test_new_settings_read_and_never_written(self) -> None:
        bus, pub, engine = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        document = self._descriptor(pub)
        for key in NEW:
            with self.subTest(key=key):
                self.assertIn(key, bus.reads)
                self.assertNotIn("write", document["parameters"].get(key, {}))
                circuit, name = key.split("/")
                result = await engine.write_setting(circuit, name, 1, topic_level="installer", confirm=True)
                self.assertEqual(result["status"], "refused")
        self.assertEqual(bus.writes, [])

    # ---- the holiday years: 0 to 99, writable ----------------------------------------------------------------

    async def test_holiday_years_writable(self) -> None:
        """The six are offered for writing with 0 to 99 and written as the telegrams of the record holiday-dates
        (24 = 18 00); 100 is refused. Without a range (3.8.0), the bridge refused them: "no range"."""
        bus, pub, engine = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        document = self._descriptor(pub)
        for key in YEARS:
            circuit, name = key.split("/")
            ident, register, crc = HOLIDAY_YEARS[name]
            with self.subTest(key=key):
                (fld,) = document["parameters"][key]["fields"]
                self.assertEqual((fld["min"], fld["max"]), (0, 99))
                self.assertIn("write", document["parameters"][key])
                refused = await engine.write_setting(circuit, name, 100, topic_level="installer", confirm=True)
                self.assertEqual((refused["status"], refused["reason"]), ("refused", "out_of_range"))
                bus.recorded[key] = ("0",)
                bus.writes.clear()

                async def taken(circuit: str, telegram: str, source: str | None, key: str = key) -> str:
                    bus.writes.append((circuit, telegram, source))
                    bus.recorded[key] = ("24",)
                    return "00"

                bus.write_register = taken  # type: ignore[method-assign]
                done = await engine.write_setting(circuit, name, 24, topic_level="installer", confirm=True)
                self.assertEqual((done["status"], done["before"], done["after"]), ("ok", 0, 24))
                self.assertEqual(bus.writes, [(circuit, f"{ROOM_UNITS[circuit]}502305{crc}{register}1800", "ff")])

    # ---- the calorifier switching differential: 1 to 7 K -----------------------------------------------------

    async def test_calorifier_switch_diff_to_seven(self) -> None:
        """7.5 and 20, allowed until 3.8.0, are refused; 2.5 is written as the telegram of the record
        settings-writes (24 e2 fd 19 00)."""
        bus, pub, engine = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        (fld,) = self._descriptor(pub)["parameters"]["ka/CalorifierSwitchDiff"]["fields"]
        self.assertEqual((fld["min"], fld["max"], fld["step"]), (1, 7, 0.5))
        for value in (0.5, 7.5, 20):
            with self.subTest(value=value):
                refused = await engine.write_setting("ka", "CalorifierSwitchDiff", value, topic_level="installer",
                                                     confirm=True)
                self.assertEqual((refused["status"], refused["reason"]), ("refused", "out_of_range"))
        self.assertEqual(bus.writes, [])
        bus.recorded["ka/CalorifierSwitchDiff"] = ("2.0",)

        async def taken(circuit: str, telegram: str, source: str | None) -> str:
            bus.writes.append((circuit, telegram, source))
            bus.recorded["ka/CalorifierSwitchDiff"] = ("2.5",)
            return "00"

        bus.write_register = taken  # type: ignore[method-assign]
        done = await engine.write_setting("ka", "CalorifierSwitchDiff", 2.5, topic_level="installer", confirm=True)
        self.assertEqual((done["status"], done["before"], done["after"]), ("ok", 2, 2.5))
        self.assertEqual(bus.writes, [("ka", "1550230524e2fd1900", "ff")])

    # ---- the frost protection limit: +1.0 is off, not written ------------------------------------------------

    async def test_frost_limit_off_read_not_written(self) -> None:
        """`off` reaches the model and the descriptor; the write range stays -20 to 0, so 1.0 is refused; a reading
        of 1.0 is published as the number (a client shows "off")."""
        bus, pub, engine = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        document = self._descriptor(pub)
        for key in FROST:
            circuit, name = key.split("/")
            with self.subTest(key=key):
                (fld,) = self.model.messages[key].fields
                self.assertEqual((fld.minimum, fld.maximum, fld.off), (-20, 0, 1.0))
                self.assertEqual(_parse_scalar(fld, "1.0"), 1.0)
                (described,) = document["parameters"][key]["fields"]
                self.assertEqual((described["min"], described["max"], described["off"]), (-20, 0, 1))
                refused = await engine.write_setting(circuit, name, 1.0, topic_level="installer", confirm=True)
                self.assertEqual((refused["status"], refused["reason"]), ("refused", "out_of_range"))
                self.assertEqual(bus.writes, [])
                # -5 is in the write range: written as the record's value bytes (ce ff)
                bus.recorded[key] = ("0.0",)

                async def taken(circuit: str, telegram: str, source: str | None, key: str = key) -> str:
                    bus.writes.append((circuit, telegram, source))
                    bus.recorded[key] = ("-5.0",)
                    return "00"

                bus.write_register = taken  # type: ignore[method-assign]
                done = await engine.write_setting(circuit, name, -5, topic_level="installer", confirm=True)
                self.assertEqual((done["status"], done["after"]), ("ok", -5))
                ((_, telegram, _),) = bus.writes
                self.assertTrue(telegram.startswith(f"{ROOM_UNITS[circuit]}502305") and telegram.endswith("be02ceff"),
                                telegram)
                bus.writes.clear()
        self.assertFalse([f for m in self.model.messages.values() for f in m.fields
                          if f.off is not None and m.key not in FROST])

    # ---- the WRSol: average pump speed and collector power ---------------------------------------------------

    async def test_wrsol_average_speed_and_power(self) -> None:
        for key, unit, bounds in ((NEW_WRSOL[0], "%", (0, 100)), (NEW_WRSOL[1], "kW", (None, None))):
            with self.subTest(key=key):
                message = self.model.messages[key]
                (fld,) = message.fields
                self.assertEqual((message.kind, fld.unit, fld.divisor, (fld.minimum, fld.maximum)),
                                 ("live", unit, 10, bounds))
                self.assertIsNone(message.write)
        bus, pub, engine = await self._bridge(WRSOL_37)
        for key in NEW_WRSOL:
            self.assertIn(key, bus.reads)
        self.assertEqual(bus.writes, [])


if __name__ == "__main__":
    unittest.main()
