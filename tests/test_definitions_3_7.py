"""The bridge with the metadata of the definitions 3.7 (3.7.0, `data/metadata-3.7.0.json` and
`data/fixtures-3.7.0.json`, checked against the release's `sha256sums-3.7.0.txt`).

- The WRSol's circuit `sol` becomes `wrsol` (its file `15..wrsol.SW2522`, and `fc..wrsol.SW2422` for the WRSol 2.40
  at `fc`), and the two tank temperatures are renamed: `BufferTopTemp` / `BufferBottomTemp` become `StorageTopTemp` /
  `StorageBottomTemp` (sensors TSO / TSU). Every message of the circuit carries `renamed_from`.
- Five settings of the WTC-A automats, read only: `ga12/InstallerParameters2` and `3`, `ga315/InstallerParameters0`,
  `4` and `5` (menu `specialist`, kind `setting`, no write conditions).
- The operating mode of the room units and the heating modules gains the value 20, `BoilerStandby`.

The upgrade from 3.5.0 runs on the bench profile `wtc25a-0315-wrsol`: a bridge on 3.5.0 publishes `sol/state`; the
bridge on 3.7.0, started against the same broker, publishes `wrsol/state` under the new names and clears the
retained `sol/state`. Nothing goes to a bus."""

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
from test_definitions_3_3 import CEILING, LARGE, RawPublisher  # noqa: E402
from test_definitions_3_4 import WRSOL, Ebusd34  # noqa: E402
from test_gas_boiler_a import GA12_ALONE  # noqa: E402
from test_oil_boiler import REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt import report_core as rc  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import BusAddress, EbusdInfo  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine, decode_message  # noqa: E402
from weishaupt2mqtt.model import Model, accepts  # noqa: E402

METADATA_37 = HERE / "data" / "metadata-3.7.0.json"
FIXTURES_37 = HERE / "data" / "fixtures-3.7.0.json"
METADATA_35 = HERE / "data" / "metadata-3.5.0.json"
FIXTURES_35 = HERE / "data" / "fixtures-3.5.0.json"
# from the release's sha256sums-3.7.0.txt
SHA256 = {METADATA_37: "e975cd8cdf24e2ad46adcbb51013e72e5c90db64c0718da02be1fdaaada52d3d",
          FIXTURES_37: "c185236f10a20cc4da1ea409eaa440190becb497407afb26994569c76e046e9e"}
BASE = "weishaupt"
WRSOL_37 = {**WRSOL, "15": "15..wrsol.SW2522"}  # the same installation, the WRSol under the file of 3.7.0
RENAMED = {"StorageTopTemp": "BufferTopTemp", "StorageBottomTemp": "BufferBottomTemp", "CollectorTemp": "CollectorTemp",
           "CollectorMaxTemp": "CollectorMaxTemp", "YieldPartial": "YieldPartial", "YieldTotal": "YieldTotal",
           "CollectorPumpHours": "CollectorPumpHours"}
NEW = ("ga12/InstallerParameters2", "ga12/InstallerParameters3", "ga315/InstallerParameters0",
       "ga315/InstallerParameters4", "ga315/InstallerParameters5")
MODES = tuple(f"em{n}/OperatingMode" for n in range(2, 9)) + tuple(f"fs{n}/OperatingMode" for n in range(1, 4))


class Ebusd37(Ebusd34):
    """The simulated ebusd with the WRSol under the circuit of its file, `sol` (3.4 to 3.6) or `wrsol` (3.7)."""

    async def info(self) -> EbusdInfo:
        found = await super().info()
        addresses = dict(found.addresses)
        for address, name in self.files.items():
            if name.split(".")[2] == "wrsol":
                addresses[address] = BusAddress(address, "slave", manufacturer="TEM", ident="19146",
                                                software="2522", hardware="1112", files=(f"tem/{name}.csv",))
        return EbusdInfo(version=found.version, signal=found.signal, addresses=addresses)


class QosPublisher(RawPublisher):
    """RawPublisher that also keeps the retain flag and QoS of each publish."""

    def __init__(self) -> None:
        super().__init__()
        self.flags: list[tuple[str, bool, int]] = []

    async def publish(self, topic: str, payload: str, *, retain: bool = False, qos: int = 1) -> None:
        self.flags.append((topic, retain, qos))
        await super().publish(topic, payload, retain=retain, qos=qos)


class Definitions37Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_37.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.from_dict(self.raw)

    async def _bridge(self, files: dict[str, str], metadata: Path = METADATA_37, fixtures: Path = FIXTURES_37,
                      pub: RawPublisher | None = None, retained: dict[str, Any] | None = None, **more: Any
                      ) -> tuple[Ebusd37, RawPublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=metadata, base_topic=BASE, **more)
        model = Model.from_dict(json.loads(metadata.read_text(encoding="utf-8")))
        bus = Ebusd37(model, files, fixtures)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = pub or RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        for topic, payload in (retained or {}).items():  # what the broker sends back on subscribing
            await bridge.handle_message(topic, payload, retained=True)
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
        self.assertEqual(self.model.version, "3.7.0")
        self.assertTrue(accepts("3.7.0"))
        self.assertEqual(len(self.model.messages), 972)

    # ---- the WRSol: circuit wrsol, the tank temperatures renamed -------------------------------------------------

    def test_wrsol_renamed_in_the_metadata(self) -> None:
        device = self.model.devices["solar"]
        self.assertEqual([(c.circuit, c.address, c.file) for c in device.circuits],
                         [("wrsol", "15", "15..wrsol.SW2522"), ("wrsol", "fc", "fc..wrsol.SW2422")])
        wrsol = {m.name: m for m in self.model.messages.values() if m.circuit == "wrsol"}
        self.assertEqual(set(wrsol), set(RENAMED))
        for name, former in RENAMED.items():
            self.assertEqual(wrsol[name].renamed_from, f"sol/{former}", name)
            self.assertEqual(self.model.current_key(f"sol/{former}"), f"wrsol/{name}")
        self.assertFalse([m.key for m in self.model.messages.values() if m.circuit == "sol"])
        self.assertFalse([m.key for m in wrsol.values() if m.write is not None])

    def test_the_report_reads_every_wrsol_register(self) -> None:
        """The installation report's WRSol reads hold every register of the release, as its fixtures read them."""
        telegrams = {r.telegram("15") for r in rc.REQUESTS if r.target == "wrsol"}
        readings = [r for r in json.loads(FIXTURES_37.read_text(encoding="utf-8"))["readings"]
                    if r.get("device") == "solar" and r["type"] == "read"]
        self.assertEqual({r["circuit"] for r in readings}, {"wrsol"})
        self.assertEqual(len({r["message"] for r in readings}), 7)
        for reading in readings:
            self.assertIn(reading["telegram"][2:].split("/")[0], telegrams, reading["message"])

    async def test_wrsol_published_under_its_new_names(self) -> None:
        _, pub, engine, _ = await self._bridge(WRSOL_37)
        self.assertIn("wrsol", engine.present_circuits)
        state = pub.last(f"{BASE}/wrsol/state")
        self.assertTrue(set(RENAMED) <= set(state), sorted(state))
        parameters = self._descriptor(pub)["parameters"]
        self.assertIn("wrsol/StorageTopTemp", parameters)
        self.assertFalse([k for k in parameters if k.startswith("sol/")])

    async def test_former_circuit_published_as_an_alias(self) -> None:
        """Deprecated, until 0.6.0: the WRSol's state is also published as `sol/state` under the names of 3.4 to
        3.6, same retain and QoS, and `bridge/info` lists `sol` after the circuits present, for the integration 2.4
        (which reads `sol`). Read only: nothing of `sol` is in the descriptor, a write to it is refused, a refresh of
        a former name reads the message of now."""
        pub = QosPublisher()
        _, pub, engine, bridge = await self._bridge(WRSOL_37, pub=pub)
        new = pub.last(f"{BASE}/wrsol/state")
        alias = pub.last(f"{BASE}/sol/state")
        self.assertEqual(alias, {RENAMED.get(k, k): v for k, v in new.items()})
        self.assertEqual({(t, r, q) for t, r, q in pub.flags if t.endswith("sol/state")},
                         {(f"{BASE}/wrsol/state", True, 0), (f"{BASE}/sol/state", True, 0)})
        info = pub.last(f"{BASE}/bridge/info")
        self.assertEqual(info["circuits"][-1], "sol")
        self.assertEqual(info["circuits"][:-1], engine.present_circuits)
        self.assertNotIn("sol", engine.present_circuits)
        self.assertFalse([k for k in self._descriptor(pub)["parameters"] if k.startswith("sol/")])
        await bridge.handle_message(f"{BASE}/sol/set", json.dumps({"BufferTopTemp": 50}))
        result = pub.last(f"{BASE}/sol/result")
        self.assertEqual(result["status"], "refused", result)
        await bridge.handle_message(f"{BASE}/bridge/config/set", json.dumps({"refresh": ["sol/BufferTopTemp"]}))
        result = pub.last(f"{BASE}/bridge/result")
        self.assertEqual(result["changed"]["refreshed"], ["wrsol/StorageTopTemp"], result)

    async def test_without_a_wrsol_no_alias(self) -> None:
        _, pub, _, _ = await self._bridge(GA12_ALONE)
        self.assertEqual(pub.all(f"{BASE}/sol/state"), [])
        self.assertNotIn("sol", pub.last(f"{BASE}/bridge/info")["circuits"])

    async def test_upgrade_from_3_5_keeps_the_values_and_the_former_topic(self) -> None:
        """Bench profile wtc25a-0315-wrsol. The bridge on 3.5.0 (ebusd loading `15..sol.SW2522`) left a retained
        `sol/state`; the bridge on 3.7.0 (ebusd loading `15..wrsol.SW2522`) publishes the same values on
        `wrsol/state` under the names of 3.7.0, and on `sol/state` under those of 3.5.0 (the alias, never cleared:
        the integration 2.4 keeps reading it). Every other circuit keeps its topic."""
        _, before, _, _ = await self._bridge(WRSOL, METADATA_35, FIXTURES_35)
        old = before.last(f"{BASE}/sol/state")
        self.assertTrue({"BufferTopTemp", "BufferBottomTemp"} <= set(old))
        retained = {t: json.dumps(before.last(t)) for t in {t for t, _, r in before.messages
                                                           if r and t.endswith("/state")}}
        _, pub, engine, _ = await self._bridge(WRSOL_37, retained=retained)
        new = pub.last(f"{BASE}/wrsol/state")
        for name, former in RENAMED.items():
            with self.subTest(name=name):
                self.assertEqual(new[name], old[former])
        self.assertNotIn("", pub.all(f"{BASE}/sol/state"))  # never cleared
        alias = pub.last(f"{BASE}/sol/state")
        for name, former in RENAMED.items():
            with self.subTest(former=former):
                self.assertEqual(alias[former], old[former])
        for topic in retained:
            circuit = topic.split("/")[1]
            if circuit not in ("sol", "bridge"):
                self.assertIn(circuit, engine.present_circuits, topic)
                self.assertNotEqual(pub.all(topic)[-1:], [""], topic)

    async def test_upgrade_with_ebusd_still_on_3_5(self) -> None:
        """The bridge on 3.7.0 beside an ebusd that still loads the 3.5.0 file (`ebusd_external`): the WRSol's circuit
        is not the metadata's, so the solar device is not set up and nothing is published for it; the boiler and
        the room units are. The add-on loads the definitions it ships with, so this does not happen there."""
        _, pub, engine, _ = await self._bridge(WRSOL, fixtures=FIXTURES_35)
        self.assertNotIn("wrsol", engine.present_circuits)
        self.assertEqual(pub.all(f"{BASE}/wrsol/state"), [])
        self.assertIn("ga315", engine.present_circuits)

    # ---- five settings of the WTC-A automats, read only --------------------------------------------------------

    def test_new_settings_read_only(self) -> None:
        for key in NEW:
            with self.subTest(key=key):
                message = self.model.messages[key]
                self.assertEqual((message.address, message.menu, message.kind), ("08", "specialist", "setting"))
                self.assertTrue(message.read)
                self.assertIsNone(message.write)
                self.assertFalse(message.writable)
                self.assertEqual(message.reading_class, "on_demand")
        self.assertFalse([d for d in self.model.number_entities if d.message.key in NEW])
        self.assertFalse([d for d in self.model.select_entities if d.message.key in NEW])

    async def test_new_settings_polled_and_never_written(self) -> None:
        for files, circuit in ((WRSOL_37, "ga315"), (GA12_ALONE, "ga12")):
            bus, pub, engine, bridge = await self._bridge(files, writes_enabled=True, installer_writes_enabled=True)
            engine.checksum_capability = "present"
            engine.config.allow_stock_ebusd = True
            keys = [k for k in NEW if k.startswith(f"{circuit}/")]
            parameters = self._descriptor(pub)["parameters"]
            for key in keys:
                with self.subTest(key=key):
                    self.assertIn(key, bus.reads)
                    self.assertNotIn("write", parameters[key])
                    name = key.split("/")[1]
                    result = await engine.write_setting(circuit, name, 1, topic_level="installer", confirm=True)
                    self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
            self.assertEqual(bus.writes, [])

    # ---- operating mode 20 ---------------------------------------------------------------------------------

    def test_operating_mode_20(self) -> None:
        for key in MODES:
            with self.subTest(key=key):
                message = self.model.messages[key]
                field = next(f for f in message.fields if f.values and "20" in f.values)
                self.assertEqual(field.values["20"], "BoilerStandby")
                raw = ["0"] * len(message.fields)
                raw[field.index] = "BoilerStandby"
                valid, decoded = decode_message(message, tuple(raw))
                self.assertTrue(valid)
                value = decoded[field.name] if isinstance(decoded, dict) else decoded  # one field: the value alone
                self.assertEqual(value, "BoilerStandby")

    # ---- what the broker takes ---------------------------------------------------------------------------------

    async def test_retained_documents_fit_a_broker(self) -> None:
        for files in (WRSOL_37, LARGE, {**REFERENCE}):
            _, pub, engine, _ = await self._bridge(files)
            for topic in ("bridge/metadata", "bridge/descriptor"):
                with self.subTest(files=sorted(files), topic=topic):
                    self.assertLess(pub.raw[f"{BASE}/{topic}"], CEILING)
            metadata = pub.last(f"{BASE}/bridge/metadata")
            self.assertEqual({m["circuit"] for m in metadata["messages"].values()}, set(engine.present_circuits))


if __name__ == "__main__":
    unittest.main()
