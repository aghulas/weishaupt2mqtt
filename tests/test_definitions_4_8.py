"""The bridge with the metadata of the definitions 4.8.0 (`data/metadata-4.8.0.json`, checked below against the sum of
the release's `sha256sums-4.8.0.txt`).

- The registers with a range are signed (`SIN`) too: the write lines of 54 settings change type. Each allowed value is
  written with the same bytes as with 4.7.1, and `-` (0x8000, no value) is `null` where it was `32768`.
- The day and the month of the holidays answer 0 for a date not set. It is read, and never written.
- `ga216`, the WTC-A with software 02.16, and a few values of the WTC-A are public.

Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import BOTH, INSTALL
from test_definitions_4_2 import hypotheses
from test_definitions_4_7 import Ebusd47
from test_definitions_4_7_1 import ADDRESSES, RAW_471
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.descriptor import CASCADE_LOOPS, LOOPS
from weishaupt2mqtt.discovery import BOILER_ADDRESSES
from weishaupt2mqtt.ebusd import Definition, FieldDefinition
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import NEEDS_DEVICE_AT, Model, accepts, single_setting
from weishaupt2mqtt.writes import write_specs

METADATA_48 = Path(__file__).resolve().parent / "data" / "metadata-4.8.0.json"
RAW_48 = json.loads(METADATA_48.read_text(encoding="utf-8"))
SHA256 = "d48fb755a0f270be883f134bd729924cbb43c6a96ac9cfc2df52af0b7e780769"
COMMIT = "59389e6"
WTC_A = {"08": "08.w.ga315.SW0315", "15": "15.w.ka", "50": "50.w.em1", "35": "35.w.fs1"}
EARLY_WTC_A = {"08": "08.w.ga216.SW0216", "35": "35.w.fs1"}
PUBLIC_NOW = {f"ga315{place}/{name}" for place in ("", "_2", "_3", "_4", "_5")
              for name in ("AutomatFanSpeed", "AutomatPumpSignal", "AutomatPumpSignalRange")} \
    | {f"ga315_{n}/AutomatLoad" for n in range(2, 6)} | {"ga12/UserSettings", "ga315/UserSettings"}
HOLIDAY_DATES = {f"{circuit}/Holiday{end}{part}" for circuit in ("fs1", "fs3") for end in ("Start", "End")
                 for part in ("Day", "Month")}

# the write lines of every writable setting in the release's CSV: name -> (ID, divisor or value list), the same on every
# circuit and in 4.7.1. The type is the one of the metadata of the release.
WRITE_LINES = {
    "BlockingTime": ("4c2500", ""),
    "BoilerMCBoostTemp": ("ed1101", "10"),
    "CalorifierSwitchDiff": ("f1e2fd", "10"),
    "ChangeOverTime": ("3decfd", ""),
    "CircWithLegionella": ("f3f313", "0=off;1=on"),
    "ControlVariation": ("254101", "0=ConstantFlow;1=Outside;2=OutsideAndRoom;3=Room"),
    "DHWLegionellaDay": ("5d0101", "0=off;1=Monday;2=Tuesday;3=Wednesday;4=Thursday;5=Friday;6=Saturday;7=Sunday"),
    "DHWLoadTime": ("f18001", ""),
    "DHWSetpoint": ("541300", "10"),
    "DHWSwitchDiff": ("794001", "10"),
    "DeCoupleMaxTemp": ("dde6fd", "10"),
    "DeCoupleMinTemp": ("81e7fd", "10"),
    "FrostProtectionLimitTemp": ("b2be02", "10"),
    "GradientCurve": ("cd0e01", "10"),
    "HolidayEndDay": ("7d1e01", ""),
    "HolidayEndMonth": ("211f01", ""),
    "HolidayEndYear": ("3d2001", ""),
    "HolidayStartDay": ("0d1b01", ""),
    "HolidayStartMonth": ("c51c01", ""),
    "HolidayStartYear": ("991d01", ""),
    "HolidayTempLevel": ("a53d01", "0=Antifreeze;1=Setback"),
    "LegionellaCirculationTime": ("29b109", ""),
    "LegionellaSetpoint": ("3d8705", "10"),
    "ModulationMax": ("a9eafd", ""),
    "ModulationMin": ("f5ebfd", ""),
    "RegulationI": ("8e9e02", ""),
    "RegulationP": ("d29f02", ""),
    "RoomFrostProtectionTemp": ("96140a", "10"),
    "RoomNormalTemp": ("700500", "10"),
    "RoomSetbackTemp": ("580800", "10"),
    "SummerWinterChangeOverTemp": ("251601", "10"),
    "SupplyMaxTemp": ("642800", "10"),
    "SupplyMinTemp": ("812b01", "10"),
    "SwitchOnRuntime": ("b11001", "-15"),
}


def write_lines(raw: dict) -> dict[str, list[Definition]]:
    """The write lines of the settings as an ebusd with the definitions of the metadata `raw` lists them."""
    loaded: dict[str, list[Definition]] = {}
    for message in Model.from_dict(raw).messages.values():
        if message.write is None or single_setting(message) is None:
            continue
        ident, values = WRITE_LINES[message.name]
        (fld,) = message.fields
        loaded.setdefault(message.circuit, []).append(Definition(
            "w", message.circuit, message.name, f"[WCRC] {message.name}",
            (FieldDefinition("value", "m", fld.type, values, ""),), zz=ADDRESSES[message.circuit], pbsb="5023", id=ident))
    return loaded


def types(raw: dict) -> dict[str, list[str]]:
    return {key: [f["type"] for f in m["fields"]] for key, m in raw["messages"].items() if m.get("write")}


CHANGED = {key for key, found in types(RAW_48).items() if found != types(RAW_471)[key]}


class Ebusd48(Ebusd47):
    """Ebusd47 with the write lines of the release `lines`; a number written is read back as written."""

    modules = ()

    def __init__(self, raw: dict, files: dict[str, str], levels: frozenset[str], lines: dict | None = None) -> None:
        super().__init__(raw, files, levels)
        self.lines = write_lines(lines or raw)

    def _held(self, circuit: str, name: str) -> bool:  # also on an installation without a system manager
        return NEEDS_DEVICE_AT.get(f"{circuit}/{name}") in (None, *self.files_here)

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        if write and circuit in self.circuits and circuit in self.lines:
            return self.lines[circuit]
        return await super().definitions(circuit, write)

    async def write_register(self, circuit: str, telegram: str, source: str | None) -> str:
        name, divisor = next((n, v) for n, (ident, v) in WRITE_LINES.items() if ident[2:] == telegram[10:14])
        raw = int.from_bytes(bytes.fromhex(telegram[14:18]), "little", signed=True)
        self.recorded[f"{circuit}/{name}"] = (f"{raw / 10:.1f}" if divisor == "10" else str(raw),)
        return await super().write_register(circuit, telegram, source)


class Definitions48(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _start(self, bus: Ebusd48, **more: object) -> tuple[RawPublisher, WeishauptEngine]:
        config = Config(metadata_path=METADATA_48, base_topic=BASE, **more)  # type: ignore[arg-type]
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine

    # ---- the release ---------------------------------------------------------------------------------------

    def test_accepted_and_compared_with_4_7_1(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_48.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_48["definitions"]["version"], RAW_48["definitions"]["commit"]), ("4.8.0", COMMIT))
        self.assertTrue(accepts("4.8.0"))
        before, now = RAW_471["messages"], RAW_48["messages"]
        self.assertEqual(set(before) - set(now), {"ga315/AutomatLoad"})  # a second path of the load of Status
        self.assertIn("ga315/AutomatLoad", RAW_48["alternates"])
        self.assertEqual(set(now) - set(before) - hypotheses(RAW_48), {"ga216/UserSettings"})
        self.assertEqual((hypotheses(RAW_471) - hypotheses(RAW_48)) & set(now), PUBLIC_NOW)
        self.assertEqual(hypotheses(RAW_48) & (set(before) - hypotheses(RAW_471)), set())  # none hidden again
        writes = [{k: m["write"] for k, m in raw.items() if m.get("write")} for raw in (before, now)]
        self.assertEqual(*writes)
        self.assertEqual(len(CHANGED), 54)
        self.assertEqual({t for key in CHANGED for t in types(RAW_48)[key]}, {"SIN"})

    def test_the_regulations_are_named_in_every_language(self) -> None:
        languages = set(RAW_48["languages"])
        self.assertEqual(languages, {"en", "fr", "de", "nl", "it", "pl"})
        for loop in [loop for loops in LOOPS.values() for loop in loops] + list(CASCADE_LOOPS.values()):
            self.assertEqual({lang for lang, text in loop.label.items() if text}, languages, loop.id)
        heating, boiler = LOOPS["room"][0].label, LOOPS["boiler"][0].label
        for lang in sorted(languages):  # the words of the definitions
            self.assertEqual(heating[lang].format(n=4), RAW_48["devices"]["room4"]["label"][lang])
            self.assertEqual(boiler[lang].format(n=1), RAW_48["devices"]["boiler1"]["label"][lang])

    # ---- the write lines -----------------------------------------------------------------------------------

    def test_every_allowed_value_is_written_with_the_same_bytes(self) -> None:
        old, _, _ = write_specs(Model.from_dict(RAW_471), write_lines(RAW_471))
        new, refused, _ = write_specs(Model.from_dict(RAW_48), write_lines(RAW_48))
        self.assertEqual((len(new), set(new)), (87, set(old)))
        self.assertEqual([r for r in refused if r.exposed and not r.reason.startswith("kept by")], [])
        for key, spec in new.items():
            count = round((spec.maximum - spec.minimum) / spec.step) + 1
            self.assertGreater(count, 1, key)
            for value in (spec.minimum + i * spec.step for i in range(count)):
                self.assertEqual(spec.telegram(value), old[key].telegram(value), (key, value))

    async def test_an_ebusd_still_on_4_7_1_leaves_54_settings_read_only(self) -> None:
        bus = Ebusd48(RAW_48, REFERENCE, INSTALL, lines=RAW_471)
        pub, engine = await self._start(bus, writes_enabled=True, installer_writes_enabled=True)
        self.assertEqual(set(engine.specs), set(types(RAW_48)) & {
            f"{m.circuit}/{m.name}" for m in engine.model.messages.values() if single_setting(m)} - CHANGED)
        self.assertEqual(len(engine.specs), 33)
        self.assertIn("RoomNormalTemp", pub.last(f"{BASE}/fs1/state"))
        answer = await engine.write_setting("fs1", "RoomNormalTemp", 21.0, topic_level="user")
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_only"))
        self.assertEqual(bus.writes, [])

    # ---- no value, and a date not set ----------------------------------------------------------------------

    async def test_no_value_is_null_in_a_setting_with_a_range(self) -> None:
        bus = Ebusd48(RAW_48, REFERENCE, INSTALL)
        bus.recorded.update(dict.fromkeys(CHANGED, ("-",)))
        pub, engine = await self._start(bus, writes_enabled=True, installer_writes_enabled=True)
        for key in sorted(CHANGED):
            circuit, name = key.split("/")
            state = pub.last(f"{BASE}/{circuit}/state")
            self.assertIn(name, state, key)
            self.assertIsNone(state[name], key)
        answer = await engine.write_setting("fs1", "RoomNormalTemp", 21.0, topic_level="user")
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_failed"))
        self.assertEqual(bus.writes, [])

    async def test_a_holiday_date_not_set_is_0_and_is_never_written(self) -> None:
        bus = Ebusd48(RAW_48, REFERENCE, INSTALL)
        bus.recorded.update(dict.fromkeys(HOLIDAY_DATES, ("0",)))
        pub, engine = await self._start(bus, writes_enabled=True, installer_writes_enabled=True)
        self.assertLessEqual(HOLIDAY_DATES, set(engine.specs))
        for key in sorted(HOLIDAY_DATES):
            circuit, name = key.split("/")
            self.assertEqual(pub.last(f"{BASE}/{circuit}/state")[name], 0, key)
            level = "installer" if engine.specs[key].installer else "user"
            answer = await engine.write_setting(circuit, name, 0, topic_level=level, confirm=True)  # type: ignore[arg-type]
            self.assertEqual((answer["status"], answer["reason"]), ("refused", "out_of_range"), key)
        self.assertEqual(bus.writes, [])
        answer = await engine.write_setting("fs1", "HolidayStartDay", 24, topic_level="user", confirm=True)
        self.assertEqual((answer["status"], answer["before"], answer["after"]), ("ok", 0, 24))

    # ---- the WTC-A -----------------------------------------------------------------------------------------

    async def test_the_public_values_of_the_wtc_a(self) -> None:
        pub, _ = await self._start(Ebusd48(RAW_48, WTC_A, INSTALL))
        state = pub.last(f"{BASE}/ga315/state")
        self.assertLessEqual({"UserSettings", "AutomatFanSpeed", "AutomatPumpSignal", "AutomatPumpSignalRange"},
                             set(state))
        self.assertFalse({"AutomatFanSpeed", "UserSettings"} & set(state.get("_experimental", ())))
        self.assertNotIn("AutomatLoad", state)

    async def test_with_the_experimental_reads_the_load_is_read_in_the_status_only(self) -> None:
        bus = Ebusd48(RAW_48, WTC_A, BOTH)
        pub, _ = await self._start(bus, experimental_reads=True)
        state = pub.last(f"{BASE}/ga315/state")
        self.assertNotIn("AutomatLoad", state)
        self.assertNotIn("ga315/AutomatLoad", bus.reads)

    def test_every_circuit_at_a_boiler_address_is_a_boiler(self) -> None:
        """Nothing is ever written to one, whatever the definitions or ebusd allow."""
        engine = WeishauptEngine(Config(metadata_path=METADATA_48), client=Ebusd48(RAW_48, WTC_A, INSTALL))
        circuits = {c.circuit for d in engine.model.devices.values() for c in d.circuits if c.address in BOILER_ADDRESSES}
        self.assertIn("ga216", circuits)
        self.assertEqual(circuits, engine.boiler_circuits)

    async def test_the_wtc_a_with_software_02_16(self) -> None:
        pub, engine = await self._start(Ebusd48(RAW_48, EARLY_WTC_A, INSTALL),
                                        writes_enabled=True, installer_writes_enabled=True)
        self.assertIn("ga216", engine.present_circuits)
        self.assertIn("dhwsetpoint", pub.last(f"{BASE}/ga216/state")["UserSettings"])
        self.assertIn("ga216", engine.boiler_circuits)
        answer = await engine.write_setting("ga216", "UserSettings", 1, topic_level="installer", confirm=True)
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_only"))


if __name__ == "__main__":
    unittest.main()
