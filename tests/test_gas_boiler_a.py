"""The gas boilers of the WTC-A series (definitions 3.1): device type `gas_boiler_a`, circuits `ga12` and `ga315`.

A scan that finds a gas automat with software 12.00 or 03.15 at 08 loads `08.w.ga12.SW1200` or `08.w.ga315.SW0315`
instead of the controller file. The status broadcast (`50 0a` from f1) is then decoded as `ga12/Status` or
`ga315/Status` (byte 6 `storagetemp`), and `broadcast/KaStatus` stays empty there. Nothing is written to them.

No release 3.1 exists yet: the metadata is that of 3.0.2 with what fork branch `defs31-automats` adds
(`data/defs31-automats-delta.json`, built from that branch) and the `storagetemp` rename of 3.1. ebusd's answers
are those the evidence records give for the telegrams of a WTC 45-A (12.00) and a WTC 25-A (03.15)."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import jsonschema  # noqa: E402

from test_bridge import FakePublisher  # noqa: E402
from test_definitions_3 import METADATA, SCHEMA, Ebusd3  # noqa: E402
from test_definitions_3_1 import STORAGE_LABEL, metadata_3_1  # noqa: E402
from test_oil_boiler import _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model  # noqa: E402
from weishaupt2mqtt.writes import WriteSpec  # noqa: E402

BASE = "weishaupt"
DELTA = HERE / "data" / "defs31-automats-delta.json"
GA12_ALONE = {"08": "08.w.ga12.SW1200"}
GA315_ALONE = {"08": "08.w.ga315.SW0315"}
# The answers of ebusd, field by field, to the telegrams of the evidence records (fixtures of the fork branch):
# 01 06 7f 42 1a 4c ff ff 00 09 de 0a 1f, a WTC 45-A burning at minimum load with no tank sensor (byte 6 ff), and
# 01 06 7f 52 22 52 ff ff 00 03 02 03 2d, a WTC 25-A burning. Byte 6 0x60 (a tank at 48.0) for the second boiler
# of the 03.15 record is a reading of another installation, given here as the tank temperature 3.1 decodes.
GA12_STATUS = "1;BurnerInOperation;1;1;1;on;on;on;on;0;0;1;0;0;0;0;on;0;26;38.0;-;-;9.000;10.867;31"
GA315_STATUS = "1;BurnerInOperation;1;1;1;on;on;on;on;0;0;1;0;1;0;0;on;0;34;41.0;48.0;-;3.000;3.008;45"
GA315_READS = {"ga315/SupplyMinTemp": ("41",), "ga315/OutsideTempCorrection": ("-1",),
               "ga315/InstallerParameters": ("0", "60", "70")}


def metadata_ga(raw_302: dict[str, Any], device_type: str = "gas_boiler_a") -> dict[str, Any]:
    """The metadata 3.1 as the tests see it: 3.0.2, the device and messages of the WTC-A automats, `storagetemp`."""
    delta = json.loads(DELTA.read_text(encoding="utf-8"))
    out = copy.deepcopy(raw_302)
    out["devices"].update(copy.deepcopy(delta["devices"]))
    out["menus"].update(copy.deepcopy(delta["menus"]))
    out["messages"].update(copy.deepcopy(delta["messages"]))
    for key in ("ga12/Status", "ga315/Status"):  # 3.1 renames byte 6 here too (the fork branch is not rebased)
        fld = next(f for f in out["messages"][key]["fields"] if f["name"] == "fluegastemp")
        fld.update(name="storagetemp", type="D1C", label=dict(STORAGE_LABEL))
        fld.pop("description", None)
    out = metadata_3_1(out)
    out["devices"]["gas-boiler-a"]["type"] = device_type
    if device_type != "gas_boiler_a":
        out["menus"][device_type] = out["menus"].pop("gas_boiler_a")
    return out


class GasBoilerACase(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_302 = json.loads(METADATA.read_text(encoding="utf-8"))
        cls.tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _metadata(self, device_type: str = "gas_boiler_a") -> tuple[Path, Model]:
        raw = metadata_ga(self.raw_302, device_type)
        path = Path(self.tmp.name) / f"metadata-3.1.0-{device_type}.json"
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return path, Model.from_dict(raw)

    async def _bridge(self, files: dict[str, str], device_type: str = "gas_boiler_a", retained: dict[str, Any] | None = None,
                      **more: Any) -> tuple[Ebusd3, FakePublisher, WeishauptEngine, MqttBridge]:
        path, model = self._metadata(device_type)
        bus = Ebusd3(model, files)
        bus.recorded["ga12/Status"] = tuple(GA12_STATUS.split(";"))
        bus.recorded["ga315/Status"] = tuple(GA315_STATUS.split(";"))
        bus.recorded.update(GA315_READS)
        config = Config(metadata_path=path, base_topic=BASE, **more)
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

    # ---- which device is there ------------------------------------------------------------------------------

    def test_metadata(self) -> None:
        _, model = self._metadata()
        device = model.devices["gas-boiler-a"]
        self.assertEqual(device.type, "gas_boiler_a")
        self.assertEqual([(c.circuit, c.address) for c in device.circuits], [("ga12", "08"), ("ga315", "08")])
        self.assertFalse(any(m.write for m in model.messages.values() if m.circuit in ("ga12", "ga315")))
        self.assertEqual(model.superseded({"ga12"}), {"broadcast/KaStatus"})
        self.assertEqual(model.superseded({"ga315"}), {"broadcast/KaStatus"})
        self.assertEqual(model.superseded({"bc1"}), set())

    def test_names_of_the_two_files_do_not_clash(self) -> None:
        """`ga12` and `ga315` are one device whose two files ebusd never loads together: both have a `Status` with
        the same names, which the metadata loads (0.2.0 refused it: names used twice on a device)."""
        _, model = self._metadata()
        names = {}
        for entity in model.value_entities:
            if entity.message.key in ("ga12/Status", "ga315/Status"):
                names.setdefault(entity.message.circuit, set()).add(entity.name["en"])
        self.assertTrue(names["ga12"])
        self.assertEqual(names["ga12"], names["ga315"])
        self.assertIn("Storage tank temperature", names["ga12"])

    async def test_only_the_loaded_file_is_present(self) -> None:
        """At 08 ebusd loads one file: with `ga12` loaded, neither `bc1`, `ob` nor `ga315` is present."""
        for files, circuit in ((GA12_ALONE, "ga12"), (GA315_ALONE, "ga315")):
            with self.subTest(circuit=circuit):
                _, _, engine, _ = await self._bridge(files)
                self.assertIn(circuit, engine.present_circuits)
                self.assertEqual(({"bc1", "ob", "ga12", "ga315"} - {circuit}) & set(engine.present_circuits), set())

    # ---- the reading loop -----------------------------------------------------------------------------------

    async def test_status_is_published_kastatus_is_not_read(self) -> None:
        """The status broadcast is `Status` in `ga12/state` / `ga315/state`; `broadcast/KaStatus`, which ebusd
        leaves empty there, is not read and `broadcast/state` is not published."""
        for files, circuit in ((GA12_ALONE, "ga12"), (GA315_ALONE, "ga315")):
            with self.subTest(circuit=circuit):
                bus, pub, _, _ = await self._bridge(files)
                status = pub.last(f"{BASE}/{circuit}/state")["Status"]
                self.assertEqual((status["operatingphase"], status["flame"], status["burnerrunning"]),
                                 ("BurnerInOperation", "on", "on"))
                self.assertNotIn("fluegastemp", status)
                self.assertNotIn("broadcast/KaStatus", bus.reads)
                self.assertEqual(pub.all(f"{BASE}/broadcast/state"), [])
        self.assertEqual(status["storagetemp"], 48)
        self.assertEqual((status["supplytemp"], status["load"], status["supplysettemp"]), (41, 34, 45))

    async def test_on_demand_settings_of_the_0315_automat(self) -> None:
        """P30, P20, P42 and P43 of the 03.15 automat are read with the settings, as the display shows them."""
        _, pub, _, _ = await self._bridge(GA315_ALONE)
        state = pub.last(f"{BASE}/ga315/state")
        self.assertEqual((state["SupplyMinTemp"], state["OutsideTempCorrection"]), (41, -1))
        self.assertEqual(state["InstallerParameters"], {"pumploadmin": 60, "pumploadmax": 70})

    async def test_retained_kastatus_is_taken_out(self) -> None:
        """A `broadcast/KaStatus` an earlier run left retained (before ebusd loaded the WTC-A file) is taken out."""
        _, pub, _, _ = await self._bridge(GA12_ALONE, retained={
            "broadcast": {"KaStatus": {"flame": "on", "fluegastemp": None}, "_updated": "2026-12-01T10:00:00+00:00"}})
        self.assertEqual(pub.last(f"{BASE}/broadcast/state"), {"_updated": "2026-12-01T10:00:00+00:00"})

    async def test_a_gas_boiler_wtc_gb_keeps_kastatus(self) -> None:
        """With the same metadata, a WTC-GB alone (`bc1` loaded at 08) keeps `broadcast/KaStatus`."""
        bus, pub, _, _ = await self._bridge({"08": "08.w.bc1.SW1104"})
        self.assertIn("storagetemp", pub.last(f"{BASE}/broadcast/state")["KaStatus"])
        self.assertNotIn("ga12/Status", bus.reads)

    # ---- the descriptor -------------------------------------------------------------------------------------

    async def test_descriptor(self) -> None:
        """The device is described with a heat-generator loop on the circuit ebusd loaded; `broadcast/KaStatus` is
        no parameter. Every setting of it is read-only (`unknown`, no `write`)."""
        for files, circuit in ((GA12_ALONE, "ga12"), (GA315_ALONE, "ga315")):
            with self.subTest(circuit=circuit):
                _, pub, _, _ = await self._bridge(files)
                document = pub.last(f"{BASE}/bridge/descriptor")
                jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
                self.assertIn("gas-boiler-a", {d["id"] for d in document["devices"]})
                self.assertNotIn("broadcast/KaStatus", document["parameters"])
                regulation = next(r for r in document["regulations"] if r["device"] == "gas-boiler-a")
                self.assertEqual((regulation["id"], regulation["kind"]), ("gas_boiler_a", "heat_generator"))
                self.assertEqual(regulation["loop"]["measured"], {"parameter": f"{circuit}/Status", "field": "supplytemp"})
                self.assertEqual(regulation["watch"], [f"{circuit}/Status"])
                self.assertIn(f"{circuit}/Status", regulation["parameters"])
                ours = {k: p for k, p in document["parameters"].items() if k.startswith(f"{circuit}/")}
                self.assertTrue(ours)
                self.assertFalse([k for k, p in ours.items() if "write" in p])
                self.assertEqual({p.get("write_state") for p in ours.values()} - {None}, {"unknown"})

    # ---- nothing is ever written to it ----------------------------------------------------------------------

    async def test_no_write_reaches_a_wtc_a_automat(self) -> None:
        """`ga12` and `ga315` are boiler circuits: refused as `read_only`, even with a write definition ebusd would
        have loaded and a stock ebusd allowed. Also when the metadata gives the device another type."""
        for device_type in ("gas_boiler_a", "gas_boiler_z"):
            with self.subTest(device_type=device_type):
                bus, _, engine, _ = await self._bridge(GA315_ALONE, device_type, writes_enabled=True,
                                                       installer_writes_enabled=True)
                self.assertTrue({"ga12", "ga315"} <= engine.boiler_circuits)
                self.assertFalse(engine._can_send("ga315"))
                result = await engine.write_setting("ga315", "SupplyMinTemp", 40, topic_level="installer",
                                                    confirm=True)
                self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
                engine.checksum_capability = "present"
                engine.config.allow_stock_ebusd = True
                message = engine.model.messages["ga315/SupplyMinTemp"]
                engine.specs[message.key] = mock.MagicMock(spec=WriteSpec, key=message.key, circuit="ga315",
                                                           name="SupplyMinTemp", risk="regulation", ebusd_source="31")
                result = await engine.write_setting("ga315", "SupplyMinTemp", 40, topic_level="installer",
                                                    confirm=True)
                self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
                self.assertEqual(bus.writes, [])

    # ---- a device type the bridge does not know -------------------------------------------------------------

    async def test_unknown_device_type(self) -> None:
        """A type the bridge has no loop for (here the same device under another name): the bridge starts, reads and
        publishes the device, and describes it without a regulation."""
        _, pub, _, _ = await self._bridge(GA12_ALONE, "gas_boiler_z")
        self.assertIn("Status", pub.last(f"{BASE}/ga12/state"))
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        self.assertIn("gas-boiler-a", {d["id"] for d in document["devices"]})
        self.assertIn("ga12/Status", document["parameters"])
        self.assertFalse([r for r in document["regulations"] if r["device"] == "gas-boiler-a"])
        self.assertEqual(pub.all(f"{BASE}/broadcast/state"), [])


if __name__ == "__main__":
    unittest.main()
