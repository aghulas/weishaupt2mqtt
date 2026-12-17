"""The bridge with the metadata of the definitions 3.2 (3.2.1, `data/metadata-3.2.1.json` and
`data/fixtures-3.2.1.json`, checked against the release's `sha256sums-3.2.1.txt`).

- 3.2.0 renames two names of the oil boiler WTC-OB, with `renamed_from`: the field `systempressure` of
  `ob/SensorValues` is `waterpressure`, the message `ob/SystemPressureMin` is `ob/WaterPressureMin` (same registers).
  The bridge publishes the new names and takes the former ones out of a retained `ob/state` of an earlier run; with an
  external ebusd still on 3.1.x it reads the former message and publishes it under the new name.
- 3.2.0 moves `ka/Status` to the broadcast file ("proposal B"): with a system manager and a WTC-OB or a WTC-A, ebusd
  lists `ka/Status` (its circuit printed `Ka`) next to the automat's `Status` and decodes the manager's broadcast as
  `ka/Status`. The bridge reads it there, describes it, and no longer reads the automat's `Status`, which stays empty.
  With an ebusd that does not list it (files before 3.2.0), the rule of 3.1 holds: neither is read.
- 3.2.1 sets the range of the manager's `DeCoupleMinTemp` to 8.0 to 78.0 °C (0 to 50 before), and adds `Inputs` and
  `Outputs` on both gas boilers, diagnostics polled on demand.

Nothing goes to a bus."""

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

from test_bridge import FakePublisher  # noqa: E402
from test_definitions_3 import SCHEMA, Ebusd3, write_definitions  # noqa: E402
from test_oil_boiler import OIL_ALONE, REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import Definition, FieldDefinition  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model, accepts  # noqa: E402

METADATA_32 = HERE / "data" / "metadata-3.2.1.json"
FIXTURES_32 = HERE / "data" / "fixtures-3.2.1.json"
# from the release's sha256sums-3.2.1.txt
SHA256 = {METADATA_32: "c1d59ce3ff38bbcba9993eb4cd06c4667a8b33bb965a01659e74738526334d33",
          FIXTURES_32: "ca0a78bb005a9d046f829e0a1b663d5bd9c83f3c1233bb103490faae83eef1e4"}
BASE = "weishaupt"
MANAGER_WITH = {name: {**{a: f for a, f in REFERENCE.items() if a not in ("08", "18")}, "08": file}
                for name, file in (("ga12", "08.w.ga12.SW1200"), ("ga315", "08.w.ga315.SW0315"),
                                   ("ob", "08.w.ob.HW5103"))}


class Ebusd32(Ebusd3):
    """Ebusd3 on the files of 3.2.1: the write line of `DeCoupleMinTemp` too (register e7 fd, as the release's CSV).
    An ebusd on older files (`known` with `ob/SystemPressureMin`) answers the reading of the new name there."""

    def __init__(self, model: Model, files: dict[str, str], fixtures: Path, known: set[str] | None = None) -> None:
        super().__init__(model, files, fixtures, known=known)
        if known is not None and "ob/SystemPressureMin" in known:
            self.recorded["ob/SystemPressureMin"] = self.recorded["ob/WaterPressureMin"]

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        if write and circuit == "ka" and circuit in self.circuits:
            return write_definitions("ka") + [Definition(
                "w", "ka", "DeCoupleMinTemp", "[WCRC] minimum temperature at the de-couple sensor",
                (FieldDefinition("value", "m", "UIN", "10", "°C"),), zz="15", pbsb="5023", id="81e7fd")]
        found = await super().definitions(circuit, write)
        if write or self.known is None:
            return found
        return [d for d in found if f"{circuit}/{d.name}" in self.known]  # what an ebusd on older files holds


class Definitions32Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_32.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.from_dict(self.raw)

    async def _bridge(self, files: dict[str, str], retained: dict[str, Any] | None = None,
                      known: set[str] | None = None, **more: Any
                      ) -> tuple[Ebusd32, FakePublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA_32, base_topic=BASE, **more)
        bus = Ebusd32(self.model, files, FIXTURES_32, known=known)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        for circuit, state in (retained or {}).items():
            await bridge.handle_message(f"{BASE}/{circuit}/state", json.dumps(state))
        await bridge.poll_pass()
        return bus, pub, engine, bridge

    def _descriptor(self, pub: FakePublisher) -> dict[str, Any]:
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        return document

    # ---- the release ---------------------------------------------------------------------------------------

    def test_files_of_the_release(self) -> None:
        for path, digest in SHA256.items():
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest, path.name)
        self.assertEqual(self.model.version, "3.2.1")
        self.assertTrue(accepts("3.2.1") and accepts("3.2.0"))
        self.assertEqual(len(self.model.messages), 796)

    # ---- the oil boiler's water pressure, renamed in 3.2.0 -------------------------------------------------

    def test_renames_in_the_metadata(self) -> None:
        self.assertEqual(self.model.current_key("ob/SystemPressureMin"), "ob/WaterPressureMin")
        sensors = self.model.messages["ob/SensorValues"]
        self.assertEqual(next(f.renamed_from for f in sensors.fields if f.name == "waterpressure"), "systempressure")
        self.assertNotIn("ob/SystemPressureMin", self.model.messages)

    async def test_new_names_published_former_ones_taken_out_of_retained(self) -> None:
        """A retained `ob/state` of a bridge on 3.1.x holds `SensorValues.systempressure` and `SystemPressureMin`:
        both are taken out, the values come under `waterpressure` and `WaterPressureMin`."""
        updated = "2026-12-16T10:00:00+00:00"
        retained = {"ob": {"SensorValues": {"supplytemp": 50, "systempressure": 1.8},
                           "SystemPressureMin": 0.9, "_updated": updated}}
        with self.assertLogs("weishaupt2mqtt.bridge", "INFO") as logs:
            _, pub, _, _ = await self._bridge(OIL_ALONE, retained=retained)
        self.assertTrue(any("former names taken out" in line and "SystemPressureMin" in line
                            and "SensorValues.systempressure" in line for line in logs.output), logs.output)
        state = pub.last(f"{BASE}/ob/state")
        self.assertEqual(state["SensorValues"]["waterpressure"], 1.9)
        self.assertNotIn("systempressure", state["SensorValues"])
        self.assertEqual(state["WaterPressureMin"], 1.0)
        self.assertNotIn("SystemPressureMin", state)
        for published in pub.all(f"{BASE}/ob/state"):
            self.assertNotIn("SystemPressureMin", published)
            self.assertNotIn("systempressure", published.get("SensorValues", {}))
        parameters = self._descriptor(pub)["parameters"]
        self.assertIn("ob/WaterPressureMin", parameters)
        self.assertNotIn("ob/SystemPressureMin", parameters)

    async def test_an_external_ebusd_still_on_3_1(self) -> None:
        """ebusd runs the files of 3.1.x: it has `ob/SystemPressureMin`, not `ob/WaterPressureMin`. The bridge reads
        the former message and publishes it under the new name; `SensorValues` is read by position."""
        known = {key for key in self.model.messages if key != "ob/WaterPressureMin"} | {"ob/SystemPressureMin"}
        bus, pub, _, _ = await self._bridge(OIL_ALONE, known=known)
        self.assertIn("ob/SystemPressureMin", bus.reads)
        self.assertEqual(pub.last(f"{BASE}/ob/state")["WaterPressureMin"], 1.0)
        self.assertNotIn("SystemPressureMin", pub.last(f"{BASE}/ob/state"))

    # ---- the manager's status next to an automat with a status of its own ("proposal B") -------------------

    async def test_manager_with_an_automat_reads_ka_status(self) -> None:
        """ebusd lists `ka/Status` (circuit `Ka`): it is read, published and described as the manager's state; the
        automat's `Status` is not read, a retained one is taken out, and nothing is said to be not established."""
        updated = "2026-12-16T10:00:00+00:00"
        for circuit, files in MANAGER_WITH.items():
            with self.subTest(circuit=circuit):
                with self.assertNoLogs("weishaupt2mqtt.engine", "WARNING"):
                    bus, pub, engine, _ = await self._bridge(files, retained={
                        circuit: {"Status": {"supplytemp": 40.0}, "_updated": updated},
                        "broadcast": {"KaStatus": {"flame": "off"}, "_updated": updated}})
                self.assertTrue(engine.manager_status)
                self.assertEqual(self.model.status_not_established(engine.present_circuits, True), set())
                self.assertIn("ka/Status", bus.reads)
                for key in (f"{circuit}/Status", "broadcast/KaStatus"):
                    self.assertNotIn(key, bus.reads)
                self.assertEqual(pub.last(f"{BASE}/ka/state")["Status"]["decoupletemp"], 40.0)
                self.assertTrue(all("Status" not in state for state in pub.all(f"{BASE}/{circuit}/state")))
                self.assertTrue(all("KaStatus" not in state for state in pub.all(f"{BASE}/broadcast/state")))
                parameters = self._descriptor(pub)["parameters"]
                self.assertIn("ka/Status", parameters)
                for key in (f"{circuit}/Status", "broadcast/KaStatus"):
                    self.assertNotIn(key, parameters)

    async def test_manager_status_not_listed_keeps_the_rule_of_3_1(self) -> None:
        """An ebusd on files before 3.2.0 refuses `ka/Status` there: neither status is read, as with 3.1."""
        bus, pub, engine, _ = await self._bridge(MANAGER_WITH["ob"], known=set(self.model.messages) - {"ka/Status"})
        self.assertFalse(engine.manager_status)
        self.assertEqual(self.model.status_not_established(engine.present_circuits, False), {"ka/Status", "ob/Status"})

    async def test_manager_with_wtc_gb_unchanged(self) -> None:
        bus, pub, engine, _ = await self._bridge(REFERENCE)
        self.assertFalse(engine.manager_status)  # no automat with a status of its own: nothing to decide
        self.assertIn("Status", pub.last(f"{BASE}/ka/state"))
        self.assertNotIn("broadcast/KaStatus", bus.reads)

    async def test_automat_alone_reads_its_own_status(self) -> None:
        for circuit, file in (("ga315", "08.w.ga315.SW0315"), ("ob", "08.w.ob.HW5103")):
            with self.subTest(circuit=circuit):
                _, pub, engine, _ = await self._bridge({"08": file})
                self.assertFalse(engine.manager_status)
                self.assertIn("Status", pub.last(f"{BASE}/{circuit}/state"))

    # ---- DeCoupleMinTemp 8.0 to 78.0 (3.2.1) -------------------------------------------------------------

    async def test_decouple_min_temp_range(self) -> None:
        """Described and guarded with the range of 3.2.1; 50.5, above the former bound, is written as the telegram
        of the operator's write test (fixtures 3.2.1: register e7 fd, 505 = 01 f9)."""
        bus, pub, engine, _ = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        parameter = self._descriptor(pub)["parameters"]["ka/DeCoupleMinTemp"]
        (fld,) = parameter["fields"]
        self.assertEqual((fld["min"], fld["max"], fld["step"]), (8, 78, 0.5))
        for value in (7.5, 78.5):
            with self.subTest(value=value):
                refused = await engine.write_setting("ka", "DeCoupleMinTemp", value, topic_level="installer",
                                                     confirm=True)
                self.assertEqual((refused["status"], refused["reason"]), ("refused", "out_of_range"))
        bus.recorded["ka/DeCoupleMinTemp"] = ("8.0",)

        async def taken(circuit: str, telegram: str, source: str | None) -> str:
            bus.writes.append((circuit, telegram, source))
            bus.recorded["ka/DeCoupleMinTemp"] = ("50.5",)
            return "00"

        bus.write_register = taken  # type: ignore[method-assign]
        done = await engine.write_setting("ka", "DeCoupleMinTemp", 50.5, topic_level="installer", confirm=True)
        self.assertEqual((done["status"], done["before"], done["after"]), ("ok", 8, 50.5))
        self.assertEqual(bus.writes, [("ka", "15502305b9e7fdf901", "ff")])

    # ---- Inputs and Outputs of the gas boilers (3.2.1) ---------------------------------------------------

    async def test_inputs_and_outputs_on_demand(self) -> None:
        _, pub, _, _ = await self._bridge(REFERENCE)
        self.assertIn(pub.last(f"{BASE}/bc1/state")["Outputs"]["mfa1"], ("on", "off"))
        for circuit in ("bc1", "bc2"):
            for name in ("Inputs", "Outputs"):
                key = f"{circuit}/{name}"
                self.assertEqual(self.model.messages[key].poll, "on_demand")
                self.assertIn(key, self._descriptor(pub)["parameters"])
        outputs = self.model.messages["bc1/Outputs"]
        self.assertEqual([f.name for f in outputs.fields if not f.skip and not f.guard],
                         ["gasvalvesbit0", "ignition", "gasvalvesbit2", "gasvalvesbit3", "mfa1"])


if __name__ == "__main__":
    unittest.main()
