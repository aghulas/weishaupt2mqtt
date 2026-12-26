"""The bridge with the metadata of the definitions 4.7.1 (`data/metadata-4.7.1.json`, checked below against the sum of
the release's `sha256sums-4.7.1.txt`).

- The registers of the system manager, the modules and the room units without a range are signed (`SIN`): ebusd answers
  `-` for one that holds no value (0x8000), published as `null`. The write lines of 19 settings change type with them;
  each allowed value is written with the same bytes as with 4.7.0.
- `TotalCounters` of the WTC-A 03.15 is public; ebusd refuses an answer whose first byte is not 0.
- `boiler_code_lists` on the fault numbers of the system manager and the room units, and the list `wtc-a-faults`: the
  bridge passes both on in `bridge/metadata`.

Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import INSTALL
from test_definitions_4_2 import hypotheses
from test_definitions_4_7 import RAW_47, Ebusd47
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import Definition, FieldDefinition
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Model, accepts
from weishaupt2mqtt.writes import write_specs

METADATA_471 = Path(__file__).resolve().parent / "data" / "metadata-4.7.1.json"
RAW_471 = json.loads(METADATA_471.read_text(encoding="utf-8"))
SHA256 = "f01385e2d488330598b259e2edb9aca79cc09457330487c9a2c6ab464e6a6890"
COMMIT = "5344541"
WTC_A = {"08": "08.w.ga315.SW0315", "15": "15.w.ka", "50": "50.w.em1", "35": "35.w.fs1"}
PUBLIC_NOW = {f"ga315{place}/{name}" for place in ("", "_2", "_3", "_4", "_5")
              for name in ("AutomatFlueGasTemp", "AutomatIonisation", "TotalCounters")} \
    | {f"ga315_{n}/Automat{name}" for n in range(2, 6) for name in ("SupplyTemp", "DHWTemp", "OutsideTemp")}
SECOND_PATHS = {f"ga315/Automat{name}" for name in ("SupplyTemp", "DHWTemp", "OutsideTemp")}

ADDRESSES = {"ka": "15", "em1": "50", "em2": "51", "em3": "52", "fs1": "35", "fs2": "75", "fs3": "f5"}
# the write lines of the release's CSV whose type changed: name -> (ID, divisor or value list, circuits)
WRITE_LINES = {
    "DHWLegionellaDay": ("5d0101", "0=off;1=Monday;2=Tuesday;3=Wednesday;4=Thursday;5=Friday;6=Saturday;7=Sunday",
                         ("ka",)),
    "CircWithLegionella": ("f3f313", "0=off;1=on", ("ka",)),
    "GradientCurve": ("cd0e01", "10", ("em1", "em2", "em3", "fs1", "fs2", "fs3")),
    "RoomSetbackTemp": ("580800", "10", ("em1", "em2", "em3", "fs1", "fs3")),
    "HolidayTempLevel": ("a53d01", "0=Antifreeze;1=Setback", ("fs1", "fs2", "fs3")),
    "ControlVariation": ("254101", "0=ConstantFlow;1=Outside;2=OutsideAndRoom;3=Room", ("fs1", "fs2", "fs3")),
}
CHANGED = {f"{circuit}/{name}" for name, (_, _, circuits) in WRITE_LINES.items() for circuit in circuits}


def write_lines(kind: str) -> dict[str, list[Definition]]:
    """Those lines as ebusd lists them, with the type `kind`: SIN from 4.7.1 on, UIN before."""
    loaded: dict[str, list[Definition]] = {}
    for name, (ident, values, circuits) in WRITE_LINES.items():
        for circuit in circuits:
            loaded.setdefault(circuit, []).append(Definition(
                "w", circuit, name, f"[WCRC] {name}", (FieldDefinition("value", "m", kind, values, ""),),
                zz=ADDRESSES[circuit], pbsb="5023", id=ident))
    return loaded


class Ebusd471(Ebusd47):
    """Ebusd47 with the write lines of `WRITE_LINES`; a register written is read back as written."""

    modules = ()
    kind = "SIN"

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        found = await super().definitions(circuit, write)
        if not write or circuit not in self.circuits:
            return found
        return [d for d in found if d.name not in WRITE_LINES] + write_lines(self.kind).get(circuit, [])

    async def write_register(self, circuit: str, telegram: str, source: str | None) -> str:
        name, values = next((n, v) for n, (ident, v, _) in WRITE_LINES.items() if ident[2:] == telegram[10:14])
        raw = int.from_bytes(bytes.fromhex(telegram[14:18]), "little", signed=True)
        self.recorded[f"{circuit}/{name}"] = (
            f"{raw / 10:.1f}" if values == "10" else values.split(";")[raw].split("=")[1],)
        return await super().write_register(circuit, telegram, source)


class Definitions471(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _start(self, bus: Ebusd471, **more: object) -> tuple[RawPublisher, WeishauptEngine]:
        config = Config(metadata_path=METADATA_471, base_topic=BASE, **more)  # type: ignore[arg-type]
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine

    # ---- the release ---------------------------------------------------------------------------------------

    def test_accepted_and_compared_with_4_7_0(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_471.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_471["definitions"]["version"], RAW_471["definitions"]["commit"]), ("4.7.1", COMMIT))
        self.assertTrue(accepts("4.7.1"))
        before, now = RAW_47["messages"], RAW_471["messages"]
        self.assertEqual(set(before) - set(now), SECOND_PATHS)
        self.assertEqual(set(now) - set(before), set())
        self.assertEqual(set(RAW_471["alternates"]) - set(RAW_47["alternates"]), SECOND_PATHS)
        self.assertEqual(hypotheses(RAW_47) - hypotheses(RAW_471), PUBLIC_NOW | SECOND_PATHS)
        self.assertLessEqual(PUBLIC_NOW, set(Model.from_dict(RAW_471).messages))
        writes = [{k: m["write"] for k, m in raw.items() if m.get("write")} for raw in (before, now)]
        self.assertEqual(*writes)
        self.assertEqual({k for k in writes[0] if [f["type"] for f in before[k]["fields"]]
                          != [f["type"] for f in now[k]["fields"]]}, CHANGED)

    # ---- the write lines -----------------------------------------------------------------------------------

    def test_every_allowed_value_is_written_with_the_same_bytes(self) -> None:
        old, _, _ = write_specs(Model.from_dict(RAW_47), write_lines("UIN"))
        new, _, _ = write_specs(Model.from_dict(RAW_471), write_lines("SIN"))
        self.assertEqual((set(old), set(new)), (CHANGED, CHANGED))
        for key, spec in new.items():
            count = round((spec.maximum - spec.minimum) / spec.step) + 1
            self.assertGreater(count, 1, key)
            for value in (spec.minimum + i * spec.step for i in range(count)):
                self.assertEqual(spec.telegram(value), old[key].telegram(value), (key, value))

    def test_a_write_line_of_the_other_side_of_4_7_1_is_not_used(self) -> None:
        for raw, kind in ((RAW_47, "SIN"), (RAW_471, "UIN")):
            specs, refused, _ = write_specs(Model.from_dict(raw), write_lines(kind))
            self.assertEqual(specs, {})
            self.assertLessEqual({(key, "ebusd loaded another write definition") for key in CHANGED},
                                 {(r.key, r.reason) for r in refused})

    async def test_signed_settings_are_written(self) -> None:
        bus = Ebusd471(RAW_471, REFERENCE, INSTALL)
        bus.recorded["fs1/GradientCurve"] = ("15.0",)
        _, engine = await self._start(bus, writes_enabled=True, installer_writes_enabled=True)
        self.assertLessEqual(CHANGED, set(engine.specs))
        for circuit, name, value, level, data in (
                ("fs1", "GradientCurve", 12.5, "user", "0e017d00"),
                ("fs1", "HolidayTempLevel", "Antifreeze", "user", "3d010000"),
                ("ka", "DHWLegionellaDay", "Sunday", "installer", "01010700")):
            answer = await engine.write_setting(circuit, name, value, topic_level=level,  # type: ignore[arg-type]
                                                confirm=True)
            self.assertEqual((answer["status"], answer["after"]), ("ok", value), answer)
            self.assertEqual((bus.writes[-1][0], bus.writes[-1][1][10:]), (circuit, data))

    async def test_an_ebusd_still_on_4_7_0_leaves_them_read_only(self) -> None:
        bus = Ebusd471(RAW_471, REFERENCE, INSTALL)
        bus.kind = "UIN"
        pub, engine = await self._start(bus, writes_enabled=True, installer_writes_enabled=True)
        self.assertFalse(CHANGED & set(engine.specs))
        self.assertIn("GradientCurve", pub.last(f"{BASE}/fs1/state"))
        answer = await engine.write_setting("fs1", "GradientCurve", 12.5, topic_level="user")
        self.assertEqual(answer["status"], "refused")
        self.assertEqual(bus.writes, [])

    # ---- no value ------------------------------------------------------------------------------------------

    async def test_no_value_is_null_in_every_signed_register(self) -> None:
        bus = Ebusd471(RAW_471, REFERENCE, INSTALL)
        signed = {key for key, m in Model.from_dict(RAW_471).messages.items() if m.circuit in ADDRESSES
                  and [f.type for f in m.fields] == ["SIN"] and m.read and m.kind != "program_slot"}
        self.assertGreater(len(signed), 100)
        bus.recorded.update(dict.fromkeys(signed, ("-",)))
        pub, engine = await self._start(bus, writes_enabled=True)
        for key in sorted(signed):
            circuit, name = key.split("/")
            state = pub.last(f"{BASE}/{circuit}/state")
            self.assertIn(name, state, key)
            self.assertIsNone(state[name], key)
        answer = await engine.write_setting("fs1", "GradientCurve", 12.5, topic_level="user")
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_failed"))
        self.assertEqual(bus.writes, [])

    # ---- the WTC-A -----------------------------------------------------------------------------------------

    async def test_total_counters_of_the_wtc_a(self) -> None:
        """Public without the experimental reads (an answer ebusd refuses: `test_no_value`)."""
        first, *counters = RAW_471["messages"]["ga315/TotalCounters"]["fields"]
        self.assertEqual((first["min"], first["max"]), (0, 0))
        bus = Ebusd471(RAW_471, WTC_A, INSTALL)
        bus.recorded["ga315/TotalCounters"] = ("0", "41000", "9000", "52000")
        pub, _ = await self._start(bus)
        state = pub.last(f"{BASE}/ga315/state")
        good = {"operatinghours": 41000, "burnerhours": 9000, "burnerstarts": 52000}
        self.assertEqual([f["name"] for f in counters], list(good))
        self.assertEqual({k: state["TotalCounters"][k] for k in good}, good)
        self.assertNotIn("TotalCounters", state.get("_experimental", ()))
        self.assertLessEqual({"AutomatFlueGasTemp", "AutomatIonisation"}, set(state))
        for key in SECOND_PATHS:
            self.assertNotIn(key.split("/")[1], state)

    async def test_the_fault_lists_by_boiler_are_passed_on(self) -> None:
        pub, _ = await self._start(Ebusd471(RAW_471, WTC_A, INSTALL))
        document = pub.metadata(BASE)
        lists = {"boiler": "wtc-gb-faults", "gas_boiler_a": "wtc-a-faults", "oil_boiler": "wtc-ob-faults"}
        for key in ("ka/ErrorStatus", "em1/ErrorCode", "fs1/ErrorCode", "fs1/ErrorStatus"):
            (fld,) = [f for f in document["messages"][key]["fields"] if "boiler_code_lists" in f]
            self.assertEqual(fld["boiler_code_lists"], lists, key)
            self.assertEqual(fld["code_lists"], ["wtc-gb-faults", "wcm-faults"], key)
        self.assertLessEqual(set(lists.values()), set(document["vendor_code_lists"]))
        self.assertEqual(document["vendor_code_lists"]["wtc-a-faults"],
                         RAW_471["vendor_code_lists"]["wtc-a-faults"])
        self.assertEqual({document["devices"][document["messages"][k]["device"]]["type"]
                          for k in document["messages"] if k.startswith("ga315/")}, {"gas_boiler_a"})


if __name__ == "__main__":
    unittest.main()
