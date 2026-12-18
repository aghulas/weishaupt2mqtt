"""The bridge with the metadata of the definitions 3.4 (3.4.0, `data/metadata-3.4.0.json` and
`data/fixtures-3.4.0.json`, checked against the release's `sha256sums-3.4.0.txt`).

- 3.4.0 adds the WRSol 2.0 solar controller: file `tem/15..sol.SW2522` (manufacturer TEM, any device ID, software
  2522), circuit `sol` at address `15`, device `solar` of type `solar`, one menu, seven values read with `09 00`
  and nothing written: buffer top and bottom, collector and its maximum (live, cyclic), partial and total yield and
  the collector pump hours (counters with no polling class, read with the settings from 0.4.3).
- `15` is also the address of the system manager's `ka`: a bus has one or the other, and the file ebusd loaded
  there decides which device is present.

The installation is the bench profile `wtc25a-0315-wrsol` of the workbench: a WTC 25-A (automat 03.15), a WRSol 2.0,
a WCM-EM and two room units, no system manager. Its readings of the WRSol are those of the fixtures (the 09 00 reads
of `sol-identification`). Nothing goes to a bus."""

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

from test_definitions_3 import SCHEMA, Ebusd3  # noqa: E402
from test_definitions_3_3 import CEILING, LARGE, RawPublisher  # noqa: E402
from test_oil_boiler import REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt import report_core as rc  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.descriptor import LOOPS  # noqa: E402
from weishaupt2mqtt.ebusd import BusAddress, EbusdInfo  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model, accepts, loaded_circuits  # noqa: E402

METADATA_34 = HERE / "data" / "metadata-3.4.0.json"
FIXTURES_34 = HERE / "data" / "fixtures-3.4.0.json"
# from the release's sha256sums-3.4.0.txt
SHA256 = {METADATA_34: "897527f87f6ce635d806c084519bfc0083ca08d802cd736430c1445f9d8bd63a",
          FIXTURES_34: "e2b6190ba7e5e530b05d82a8abd54baab0fc4333faa99b0566994584c2fc8f0c"}
BASE = "weishaupt"
SOL_FILE = "15..sol.SW2522"
# the bench profile wtc25a-0315-wrsol: file per address as ebusd names it (without its folder)
WRSOL = {"08": "08.w.ga315.SW0315", "15": SOL_FILE, "35": "35.w.fs1", "75": "75.w.fs2", "51": "51.w.em2"}
# what the WRSol showed on its display at the time of the reads (sol-identification), as ebusd decodes them
SOL_VALUES = {"BufferTopTemp": 53.5, "BufferBottomTemp": 29.1, "CollectorTemp": 28.9, "CollectorMaxTemp": 54.0,
              "YieldPartial": 7724, "YieldTotal": 107.7, "CollectorPumpHours": 22017}
COUNTERS = ("YieldPartial", "YieldTotal", "CollectorPumpHours")


class Ebusd34(Ebusd3):
    """The simulated ebusd, with the WRSol as ebusd's `info` lists it: manufacturer TEM, its file under `tem/`."""

    async def info(self) -> EbusdInfo:
        found = await super().info()
        addresses = dict(found.addresses)
        for address, name in self.files.items():
            if name.split(".")[2] == "sol":
                addresses[address] = BusAddress(address, "slave", manufacturer="TEM", ident="19146",
                                                software="2522", hardware="1112", files=(f"tem/{name}.csv",))
        return EbusdInfo(version=found.version, signal=found.signal, addresses=addresses)


class Definitions34Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_34.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.from_dict(self.raw)

    async def _bridge(self, files: dict[str, str], **more: Any
                      ) -> tuple[Ebusd34, RawPublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA_34, base_topic=BASE, **more)
        bus = Ebusd34(self.model, files, FIXTURES_34)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return bus, pub, engine, bridge

    def _descriptor(self, pub: RawPublisher) -> dict[str, Any]:
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        return document

    # ---- the release ---------------------------------------------------------------------------------------

    def test_files_of_the_release(self) -> None:
        for path, digest in SHA256.items():
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest, path.name)
        self.assertEqual(self.model.version, "3.4.0")
        self.assertTrue(accepts("3.4.0"))
        self.assertEqual(len(self.model.messages), 965)

    def test_solar_controller_in_the_metadata(self) -> None:
        device = self.model.devices["solar"]
        self.assertEqual(device.type, "solar")
        self.assertEqual([(c.circuit, c.address, c.file) for c in device.circuits], [("sol", "15", SOL_FILE)])
        sol = {m.name: m for m in self.model.messages.values() if m.circuit == "sol"}
        self.assertEqual(set(sol), set(SOL_VALUES))
        self.assertFalse([m.key for m in sol.values() if m.write is not None])  # read only
        self.assertEqual({n for n, m in sol.items() if m.kind == "counter"}, set(COUNTERS))
        # the counters have no polling class in the metadata: read with the settings
        self.assertEqual({sol[n].poll for n in COUNTERS}, {None})
        self.assertEqual({sol[n].reading_class for n in COUNTERS}, {"on_demand"})
        self.assertNotIn("solar", LOOPS)  # no regulation: the values belong to the device

    def test_the_file_at_15_decides_the_device(self) -> None:
        loaded = loaded_circuits({"15": (f"tem/{SOL_FILE}.csv",)})
        self.assertEqual(loaded, {"15": {"sol"}})
        self.assertEqual(set(self.model.present_devices({"15"}, loaded)) - {"system"}, {"solar"})
        loaded = loaded_circuits({"15": ("kromschroeder/15.w.ka.csv",)})
        self.assertNotIn("solar", self.model.present_devices({"15"}, loaded))
        self.assertIn("manager", self.model.present_devices({"15"}, loaded))

    # ---- the WRSol on its bus --------------------------------------------------------------------------------

    async def test_solar_controller_read_and_described(self) -> None:
        bus, pub, engine, _ = await self._bridge(WRSOL)
        self.assertIn("sol", engine.present_circuits)
        self.assertFalse({"ka", "em1"} & set(engine.present_circuits))
        self.assertNotIn("ka", engine.waiting_circuits)
        state = pub.last(f"{BASE}/sol/state")
        self.assertEqual({k: state[k] for k in SOL_VALUES}, SOL_VALUES)
        for name in SOL_VALUES:
            self.assertIn(f"sol/{name}", bus.reads)
        info = pub.last(f"{BASE}/bridge/info")
        self.assertIn("sol", info["circuits"])
        document = self._descriptor(pub)
        self.assertIn("solar", [d["id"] for d in document["devices"]])
        parameters = {k: p for k, p in document["parameters"].items() if k.startswith("sol/")}
        self.assertEqual(set(parameters), {f"sol/{n}" for n in SOL_VALUES})
        self.assertEqual({p["read"]["cadence_s"] for k, p in parameters.items() if k.split("/")[1] in COUNTERS},
                         {3600})
        self.assertFalse([k for k, p in parameters.items() if "write" in p or p.get("write_state") == "open"])
        self.assertFalse([r["id"] for r in document["regulations"] if "sol/" in json.dumps(r)])

    async def test_nothing_is_written_to_the_solar_controller(self) -> None:
        bus, pub, engine, bridge = await self._bridge(WRSOL, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        for name in SOL_VALUES:
            for level in ("user", "installer"):
                with self.subTest(name=name, level=level):
                    result = await engine.write_setting("sol", name, 1, topic_level=level, confirm=True)
                    self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        # and through the topics
        for topic in (f"{BASE}/sol/set", f"{BASE}/sol/installer/set"):
            await bridge.handle_message(topic, json.dumps({"BufferTopTemp": 40, "confirm": True}))
        self.assertFalse([k for k in engine.specs if k.startswith("sol/")])
        self.assertEqual(bus.writes, [])

    # ---- what the broker takes ---------------------------------------------------------------------------------

    async def test_retained_documents_fit_a_broker(self) -> None:
        """The WRSol shares no installation with a system manager (both at `15`): the largest installation of the
        definitions is still that of 3.3.0, four boilers, the manager and eight heating circuits."""
        for files in (WRSOL, LARGE, {**REFERENCE}):
            _, pub, engine, _ = await self._bridge(files)
            for topic in ("bridge/metadata", "bridge/descriptor"):
                with self.subTest(files=sorted(files), topic=topic):
                    self.assertLess(pub.raw[f"{BASE}/{topic}"], CEILING)
            metadata = pub.last(f"{BASE}/bridge/metadata")
            self.assertEqual({m["circuit"] for m in metadata["messages"].values()}, set(engine.present_circuits))
            self.assertEqual("sol" in engine.present_circuits, files is WRSOL)

    # ---- the installation report -------------------------------------------------------------------------------

    def test_report_asks_the_wrsol_at_15(self) -> None:
        """The report's `wrsol` target admits the TEM controller at 15 with its 3.4.0 file loaded; its buffer top
        request (`09 00` at 0xf48a) is the telegram of `sol/BufferTopTemp`, so it is read through that definition."""
        slaves = rc.parse_slaves(
            'address 15: slave #3, scanned "MF=TEM;ID=19146;SW=2522;HW=1112", loaded "tem/15..sol.SW2522.csv"')
        self.assertEqual(slaves, [rc.Slave("15", "TEM", "19146", "2522", "1112", ("sol",))])
        asked = [r.id for _, r in rc.plan(slaves)]
        self.assertEqual([i for i in asked if i.startswith("wrsol_")][:4],
                         ["wrsol_f48a_09_02", "wrsol_f48a_09_00", "wrsol_f484_09_02", "wrsol_f484_09_00"])
        # every register of the file, as the fixtures of the release read it, is a request of the list: the report
        # reads all seven through their definitions
        telegrams = {r.telegram("15") for r in rc.REQUESTS if r.target == "wrsol"}
        readings = [r for r in json.loads(FIXTURES_34.read_text(encoding="utf-8"))["readings"]
                    if r.get("circuit") == "sol"]
        self.assertEqual(len({r["message"] for r in readings}), 7)
        for reading in readings:
            self.assertIn(reading["telegram"][2:].split("/")[0], telegrams, reading["message"])


if __name__ == "__main__":
    unittest.main()
