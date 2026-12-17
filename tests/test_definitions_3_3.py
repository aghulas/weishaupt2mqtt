"""The bridge with the metadata of the definitions 3.3 (3.3.0, `data/metadata-3.3.0.json` and
`data/fixtures-3.3.0.json`, checked against the release's `sha256sums-3.3.0.txt`).

- 3.3.0 adds the boilers C and D of a cascade (`38.w.bc3.SW1104`, `78.w.bc4.SW1104`: devices `boiler3` and
  `boiler4`, type `boiler`, the file of `bc1` and `bc2` at another address) and the heating modules 4 to 8
  (`53.w.em4` to `57.w.em8`: devices `module4` to `module8`, type `module`, settings read only).
- The cascade follows the flow and return temperatures of every gas boiler of the metadata that answers (`bc1` to
  `bc4`), not of `bc1` and `bc2` only.
- Nothing is ever written to a boiler: `bc3` and `bc4` are boiler circuits by their device type, as `bc1` and `bc2`.

The fixtures of 3.3.0 hold no reading of `bc3`, `bc4` or `em4` to `em8` (no installation of that size has been
read): the simulated ebusd answers them with the readings of the same file at its first address (`bc1`, `em3`).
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
from test_definitions_3 import SCHEMA, Ebusd3  # noqa: E402
from test_oil_boiler import REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.descriptor import boiler_circuits  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model, accepts  # noqa: E402
from weishaupt2mqtt.writes import WriteSpec  # noqa: E402

METADATA_33 = HERE / "data" / "metadata-3.3.0.json"
FIXTURES_33 = HERE / "data" / "fixtures-3.3.0.json"
# from the release's sha256sums-3.3.0.txt
SHA256 = {METADATA_33: "6948d528cf467ca013542919481bd711d897f8f1eb4934f823dadc864f9a820e",
          FIXTURES_33: "79bb66ae4a9ab53e6a9108609ad0029b81fd451cbf06d69520b74a6fc1ff31d8"}
BASE = "weishaupt"
# Four WTC-GB under a system manager, its own circuit and seven heating modules, three room units: the bench profile
# `four-wtc-gb-manager-seven-em` of the workbench.
LARGE = {**REFERENCE, "38": "38.w.bc3.SW1104", "78": "78.w.bc4.SW1104",
         **{f"{0x50 + n:02x}": f"{0x50 + n:02x}.w.em{n + 1}" for n in range(3, 8)}}
# The same file at another address: the reading of its first one.
COPIED = {"bc3": "bc1", "bc4": "bc2", **{f"em{n}": "em3" for n in range(4, 9)}}


# The packet limit of a Mosquitto 2.1 broker by default (no `max_packet_size` set): a client that publishes more is
# disconnected ("oversize packet"), and the bridge never comes online. A retained document must stay well under it.
BROKER_LIMIT = 2_000_000
CEILING = 1_850_000


class RawPublisher(FakePublisher):
    """FakePublisher that also keeps the bytes handed to the broker, per topic (the last)."""

    def __init__(self) -> None:
        super().__init__()
        self.raw: dict[str, int] = {}

    async def publish(self, topic: str, payload: str, *, retain: bool = False, qos: int = 1) -> None:
        self.raw[topic] = len(payload.encode("utf-8"))
        await super().publish(topic, payload, retain=retain, qos=qos)


class Ebusd33(Ebusd3):
    def __init__(self, model: Model, files: dict[str, str], fixtures: Path) -> None:
        super().__init__(model, files, fixtures)
        for key, values in list(self.recorded.items()):
            circuit, name = key.split("/", 1)
            for copy, source in COPIED.items():
                if source == circuit and f"{copy}/{name}" in model.messages:
                    self.recorded.setdefault(f"{copy}/{name}", values)


class Definitions33Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_33.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.from_dict(self.raw)

    async def _bridge(self, files: dict[str, str], **more: Any
                      ) -> tuple[Ebusd33, RawPublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA_33, base_topic=BASE, **more)
        bus = Ebusd33(self.model, files, FIXTURES_33)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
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
        self.assertEqual(self.model.version, "3.3.0")
        self.assertTrue(accepts("3.3.0"))
        self.assertEqual(len(self.model.messages), 958)

    def test_new_devices_in_the_metadata(self) -> None:
        devices = self.model.devices
        self.assertEqual({k: devices[k].type for k in ("boiler3", "boiler4")}, {"boiler3": "boiler", "boiler4": "boiler"})
        self.assertEqual([(c.circuit, c.address) for k in ("boiler3", "boiler4") for c in devices[k].circuits],
                         [("bc3", "38"), ("bc4", "78")])
        self.assertEqual({devices[f"module{n}"].type for n in range(4, 9)}, {"module"})
        self.assertEqual(boiler_circuits(self.model), ("bc1", "bc2", "bc3", "bc4"))
        # no write conditions on any of them: read only
        new = {"bc3", "bc4", *(f"em{n}" for n in range(4, 9))}
        self.assertFalse([m.key for m in self.model.messages.values() if m.circuit in new and m.write is not None])

    # ---- four boilers and eight heating circuits on one bus -----------------------------------------------

    async def test_four_boilers_read_and_described(self) -> None:
        bus, pub, engine, _ = await self._bridge(LARGE)
        for circuit in ("bc3", "bc4", "em4", "em8"):
            self.assertIn(circuit, engine.present_circuits)
        self.assertIn("bc3/SupplyTemp", bus.reads)
        self.assertIn("bc4/SupplyTemp", bus.reads)
        self.assertIn("SupplyTemp", pub.last(f"{BASE}/bc3/state"))
        self.assertIn("SupplyTemp", pub.last(f"{BASE}/bc4/state"))
        self.assertTrue(pub.all(f"{BASE}/em5/state"))
        document = self._descriptor(pub)
        ids = [d["id"] for d in document["devices"]]
        for device in ("boiler3", "boiler4", "module4", "module8"):
            self.assertIn(device, ids)
        regulations = {r["id"]: r for r in document["regulations"]}
        for regulation in ("boiler_3", "boiler_4", "module_circuit_5", "module_circuit_8"):
            self.assertIn(regulation, regulations)
        self.assertEqual(regulations["cascade"]["watch"], [
            "ka/Boiler1Status", "ka/Boiler1Power", "ka/Boiler2Status", "ka/Boiler2Power", "ka/ErrorStatus",
            "ka/OutsideTemp", "bc1/SupplyTemp", "bc1/ReturnTemp", "bc2/SupplyTemp", "bc2/ReturnTemp",
            "bc3/SupplyTemp", "bc3/ReturnTemp", "bc4/SupplyTemp", "bc4/ReturnTemp", "ka/Status"])

    async def test_cascade_shows_only_the_boilers_there(self) -> None:
        """Three boilers of four answer: the cascade names none of the fourth's values."""
        three = {a: f for a, f in LARGE.items() if a != "38"}
        _, pub, _, _ = await self._bridge(three)
        cascade = next(r for r in self._descriptor(pub)["regulations"] if r["id"] == "cascade")
        self.assertEqual([k for k in cascade["watch"] if k.startswith("bc")],
                         ["bc1/SupplyTemp", "bc1/ReturnTemp", "bc2/SupplyTemp", "bc2/ReturnTemp",
                          "bc4/SupplyTemp", "bc4/ReturnTemp"])
        _, pub, _, _ = await self._bridge(REFERENCE)
        cascade = next(r for r in self._descriptor(pub)["regulations"] if r["id"] == "cascade")
        self.assertFalse([k for k in cascade["watch"] if k.startswith(("bc3/", "bc4/"))])

    # ---- what the broker takes ---------------------------------------------------------------------------------

    async def test_retained_documents_fit_a_broker(self) -> None:
        """The whole metadata of 3.3.0 with the write levels is over 2 MB: published as it was up to 0.4.1, a
        Mosquitto 2.1 broker closed the bridge's connection at every start (bench, profile
        four-wtc-gb-manager-seven-em). `bridge/metadata` is the metadata of the circuits present, in compact JSON:
        on the largest installation of the definitions it stays well under the limit."""
        _, pub, engine, _ = await self._bridge(LARGE)
        whole = len(json.dumps(self.raw, ensure_ascii=False).encode())
        self.assertGreater(whole, BROKER_LIMIT)  # what 0.4.1 would have sent, without the write levels
        for topic in ("bridge/metadata", "bridge/descriptor"):
            with self.subTest(topic=topic):
                self.assertLess(pub.raw[f"{BASE}/{topic}"], CEILING)
        metadata = pub.last(f"{BASE}/bridge/metadata")
        self.assertEqual({m["circuit"] for m in metadata["messages"].values()}, set(engine.present_circuits))
        self.assertEqual({g["circuit"] for g in metadata["groups"]} - set(engine.present_circuits), set())
        self.assertEqual(set(metadata), set(self.raw))  # every part of the document, its messages filtered
        self.assertEqual(metadata["devices"], self.raw["devices"])

    async def test_metadata_follows_the_circuits_present(self) -> None:
        """Published again when a circuit appears, with its messages; not again when nothing changed."""
        bus, pub, engine, bridge = await self._bridge({a: f for a, f in LARGE.items() if a != "78"})
        self.assertFalse([k for k in pub.last(f"{BASE}/bridge/metadata")["messages"] if k.startswith("bc4/")])
        before = len(pub.all(f"{BASE}/bridge/metadata"))
        await bridge.poll_pass()
        self.assertEqual(len(pub.all(f"{BASE}/bridge/metadata")), before)
        bus.files["78"] = LARGE["78"]
        bus.circuits.add("bc4")
        for _ in range(3):
            await bridge.poll_pass()
            if "bc4" in engine.present_circuits:
                break
        self.assertIn("bc4", engine.present_circuits)
        self.assertIn("bc4/SupplyTemp", pub.last(f"{BASE}/bridge/metadata")["messages"])

    # ---- nothing is written to boilers C and D ---------------------------------------------------------------

    async def test_no_write_reaches_boilers_c_and_d(self) -> None:
        bus, pub, engine, _ = await self._bridge(LARGE, writes_enabled=True, installer_writes_enabled=True)
        self.assertTrue({"bc1", "bc2", "bc3", "bc4"} <= engine.boiler_circuits)
        # even with a write definition ebusd would have loaded, the run-time checksum and a stock ebusd allowed
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        for circuit in ("bc3", "bc4"):
            with self.subTest(circuit=circuit):
                self.assertFalse(engine._can_send(circuit))
                message = self.model.messages[f"{circuit}/InstallerParameters1"]
                result = await engine.write_setting(circuit, message.name, 1, topic_level="installer", confirm=True)
                self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
                engine.specs[message.key] = mock.MagicMock(spec=WriteSpec, key=message.key, circuit=circuit,
                                                           name=message.name, risk="regulation", ebusd_source="31")
                result = await engine.write_setting(circuit, message.name, 1, topic_level="installer", confirm=True)
                self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
                self.assertNotIn("write", engine.descriptor()["parameters"].get(message.key, {}))
        parameters = self._descriptor(pub)["parameters"]
        self.assertFalse([k for k, p in parameters.items() if k.startswith(("bc3/", "bc4/")) and "write" in p])
        self.assertEqual(bus.writes, [])

    async def test_new_heating_modules_read_only(self) -> None:
        """A setting of `em5` has no write conditions in 3.3.0: refused, and not open in the descriptor."""
        bus, pub, engine, _ = await self._bridge(LARGE, writes_enabled=True, installer_writes_enabled=True)
        result = await engine.write_setting("em5", "RoomNormalTemp", 20, topic_level="user", confirm=True)
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        parameter = self._descriptor(pub)["parameters"]["em5/RoomNormalTemp"]
        self.assertNotIn("write", parameter)
        self.assertNotEqual(parameter.get("write_state"), "open")
        self.assertEqual(bus.writes, [])


if __name__ == "__main__":
    unittest.main()
