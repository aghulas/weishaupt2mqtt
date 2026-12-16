"""The oil boiler WTC-OB (circuit `ob`, device type `oil_boiler`, definitions 2.4.0) on a simulated ebusd, and the
installation of the reference (two WTC-GB, a system manager, two heating modules, three room units) with the same
metadata. ebusd answers from the readings of the release's fixtures (`weishaupt-fixtures-2.4.0.json`): bytes
recorded on real buses, the oil boiler's by a third party. Nothing is written; nothing goes to a bus."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import jsonschema  # noqa: E402

from test_bridge import FakePublisher  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import BusAddress, Definition, EbusdInfo, EbusdNoData, EbusdNotFound  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model, loaded_circuits  # noqa: E402
from weishaupt2mqtt.writes import WriteSpec  # noqa: E402

HERE = Path(__file__).resolve().parent
METADATA = HERE / "data" / "metadata-2.4.0.json"
FIXTURES = HERE / "data" / "fixtures-2.4.0.json"
SCHEMA = HERE.parent / "docs" / "regulation-descriptor.schema.json"
BASE = "weishaupt"
# The reference installation: address -> the file ebusd loads there (the gas boilers' files of 2.4.0).
REFERENCE = {"08": "08.w.bc1.SW1104", "18": "18.w.bc2.SW1104", "15": "15.w.ka", "50": "50.w.em1",
             "51": "51.w.em2", "52": "52.w.em3", "35": "35.w.fs1", "75": "75.w.fs2", "f5": "f5.w.fs3"}
# A WTC-OB alone on its bus, as on the third party's installation (no system manager).
OIL_ALONE = {"08": "08.w.ob.HW5103"}


def _recorded() -> dict[str, tuple[str, ...]]:
    """`<circuit>/<message>` -> ebusd's answer to a read, from the fixtures; where a message has several readings,
    the first whose first answer byte is 0 (the others record the device's answer to a read too short)."""
    out: dict[str, tuple[str, ...]] = {}
    for reading in json.loads(FIXTURES.read_text(encoding="utf-8"))["readings"]:
        if reading.get("type") != "read" or "text" not in reading:
            continue
        key = f"{reading['circuit']}/{reading['message']}"
        values = tuple(str(reading["text"]).split(";"))
        if key not in out or (out[key][0] != "0" and values[0] == "0"):
            out[key] = values
    return out


class FixtureEbusd:
    """ebusd with the definitions of a release loaded for the files of `files` (address -> file), answering reads
    from the recorded readings, and zeros for a fault-history entry it has no reading of (an empty entry)."""

    def __init__(self, model: Model, files: dict[str, str]) -> None:
        self.model = model
        self.files = dict(files)
        self.circuits = {f.split(".")[2] for f in files.values()} | {"broadcast"}
        self.recorded = _recorded()
        self.reads: list[str] = []
        self.unanswered: set[str] = set()  # keys whose read fails on the bus
        self.writes: list[tuple[str, str, str | None]] = []

    async def info(self) -> EbusdInfo:
        addresses = {"31": BusAddress("31", "master", own=True)}
        for address, name in self.files.items():
            addresses[address] = BusAddress(address, "slave", manufacturer="Kromschroeder", ident="W",
                                            files=(f"kromschroeder/{name}.csv",))
        return EbusdInfo(version="ebusd 26.1.p20261120", signal=True, addresses=addresses)

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        if circuit not in self.circuits or write:
            return []  # ebusd holds no file of a circuit it did not load; these definitions have no write line here
        return [Definition("u" if m.passive else "r", circuit, m.name, "", ())
                for m in self.model.messages.values() if m.circuit == circuit and (m.read or m.passive)]

    async def probe_write(self, telegram: str) -> str:
        return "not found"

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if circuit not in self.circuits:
            raise EbusdNotFound("element not found")
        key = f"{circuit}/{name}"
        self.reads.append(key)
        if key in self.unanswered:
            raise EbusdNoData("no answer")
        if key in self.recorded:
            return self.recorded[key]
        message = self.model.messages[key]
        if message.family == "fault_history":
            return tuple("0" if not f.values else f.values[min(f.values, key=int)] for f in message.fields)
        raise EbusdNoData("no data stored")

    async def read_from_bus(self, circuit: str, name: str) -> tuple[str, ...]:
        return await self.read(circuit, name, max_age=0)

    async def write_register(self, circuit: str, telegram: str, source: str | None) -> str:
        self.writes.append((circuit, telegram, source))
        return "00"


async def _no_pause(delay: float, result: Any = None) -> Any:
    return result


class OilBoilerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.load(METADATA)

    async def _bridge(self, files: dict[str, str], **more: Any) -> tuple[FixtureEbusd, FakePublisher,
                                                                          WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA, base_topic=BASE, **more)
        bus = FixtureEbusd(self.model, files)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        return bus, pub, engine, bridge

    # ---- which devices answer at 08 ------------------------------------------------------------------------

    def test_the_loaded_file_tells_the_two_boilers_at_08_apart(self) -> None:
        loaded = loaded_circuits({"08": ("kromschroeder/08.w.ob.HW5103.csv",), "15": ("kromschroeder/15.w.ka.csv",)})
        self.assertEqual(loaded, {"08": {"ob"}, "15": {"ka"}})
        self.assertEqual(set(self.model.present_devices({"08"}, loaded)), {"oil-boiler", "system"})
        self.assertEqual(set(self.model.present_devices({"08"}, {"08": {"bc1"}})), {"boiler1", "system"})
        # nothing loaded at 08 yet: either may answer there
        self.assertEqual(set(self.model.present_devices({"08"}, {})), {"boiler1", "oil-boiler", "system"})

    async def test_reference_installation_has_no_oil_boiler(self) -> None:
        """With the metadata 2.4.0, the installation of two WTC-GB sees the circuits, topics and descriptor devices
        it had before the oil boiler was added: `ob` is neither read nor waited for."""
        bus, pub, engine, _ = await self._bridge(REFERENCE)
        self.assertEqual(sorted(engine.present_circuits),
                         ["bc1", "bc2", "broadcast", "em1", "em2", "em3", "fs1", "fs2", "fs3", "ka"])
        info = pub.last(f"{BASE}/bridge/info")
        self.assertEqual(info["circuits_waiting"], [])
        self.assertFalse([key for key in bus.reads if key.startswith("ob/")])
        self.assertFalse([topic for topic, _, _ in pub.messages if topic.startswith(f"{BASE}/ob/")])
        document = pub.last(f"{BASE}/bridge/descriptor")
        self.assertEqual({d["id"] for d in document["devices"]},
                         {"boiler1", "boiler2", "manager", "module2", "module3", "room1", "room2", "room3", "system"})
        self.assertEqual({b["id"] for b in document["faults"]}, {"boiler1/faults", "boiler2/faults"})
        self.assertEqual({b["catalogue_ref"] for b in document["faults"]}, {"wtc-gb-faults"})

    async def test_gas_boiler_fault_memory_is_ordered_and_counted(self) -> None:
        """bc1 (regression): pointer `FaultHistoryPointer` 561 names slot 6, the most recent; the counters of the
        `fault_counter` group are in `bc1/faults`."""
        _, pub, _, _ = await self._bridge(REFERENCE)
        payload = pub.last(f"{BASE}/bc1/faults")
        self.assertEqual([e["slot"] for e in payload["history"]], [6, 5, 4, 3, 2, 1])
        self.assertEqual(payload["history"][0]["code"], "W12")
        self.assertEqual(payload["history"][0]["operatingphase"], "PostPurge")
        self.assertEqual(payload["history"][1]["code"], "F11")
        counts = {row["number"]: row["count"] for row in payload["counters"]}
        self.assertTrue(counts)
        self.assertTrue(all(row["key"].startswith("bc1/FaultCounters") for row in payload["counters"]))

    # ---- the oil boiler on its own bus ---------------------------------------------------------------------

    async def test_oil_boiler_is_read_like_a_boiler(self) -> None:
        bus, pub, engine, _ = await self._bridge(OIL_ALONE)
        self.assertEqual(sorted(engine.present_circuits), ["broadcast", "ob"])
        self.assertEqual(pub.last(f"{BASE}/bridge/info")["circuits_waiting"], [])
        state = pub.last(f"{BASE}/ob/state")
        self.assertEqual(state["SupplyTemp"], 63)
        self.assertEqual(state["ReturnTemp"], 37)
        self.assertEqual(state["FaultCounters12"], {"fault": 0, "warning": 34})
        self.assertEqual(state["FaultHistoryPointer"], 5)
        self.assertEqual(state["OperatingStatistics2"]["burnerstarts"], 4646)
        self.assertEqual(state["InstallerParameters3"]["outsidetempcorrection"], -2)
        self.assertNotIn("FaultHistoryEntry5", state)  # the entries are in `ob/faults`
        self.assertFalse([key for key in bus.reads if key.startswith("bc1/")])

    async def test_oil_boiler_fault_memory(self) -> None:
        """Pointer 5: entry 5 is the most recent; its two telegrams make one entry; the fifteen empty entries
        (number 0) are left out. The oil boiler has no `fault_counter` group: F12 / W12 are in `ob/state`."""
        bus, pub, _, _ = await self._bridge(OIL_ALONE)
        payload = pub.last(f"{BASE}/ob/faults")
        self.assertEqual(payload["circuit"], "ob")
        self.assertEqual(payload["counters"], [])
        self.assertEqual(len(payload["history"]), 1)
        entry = payload["history"][0]
        self.assertEqual(entry["slot"], 5)
        self.assertEqual(entry["code"], "W12")
        self.assertEqual(entry["number"], 12)
        self.assertEqual(entry["operatingphase"], "ControlRelease")
        self.assertEqual(entry["load"], 25.5)
        self.assertEqual(entry["burnerruntime"], 93)
        recorded = bus.recorded["ob/FaultHistoryEntry5Values"]
        self.assertEqual(entry["combustionchamberpressure"], float(recorded[1]))
        self.assertEqual(entry["supplytemp"], int(recorded[4]))
        self.assertIn("startssincelastfault", entry)
        for n in range(1, 17):  # both telegrams of every entry, and the pointer
            self.assertIn(f"ob/FaultHistoryEntry{n}", bus.reads)
            self.assertIn(f"ob/FaultHistoryEntry{n}Values", bus.reads)
        self.assertIn("ob/FaultHistoryPointer", bus.reads)

    async def test_the_order_follows_the_pointer(self) -> None:
        bus, pub, engine, bridge = await self._bridge(OIL_ALONE)
        bus.recorded["ob/FaultHistoryEntry16"] = ("0", "57", "fault", "PostPurge", "0", "12")
        bus.recorded["ob/FaultHistoryPointer"] = ("0", "16")
        engine.config.faults_cache_age = 0
        await bridge.poll_pass()
        for circuit in await engine.poll_faults(["ob"]):
            await bridge.publish_faults(circuit)
        history = pub.last(f"{BASE}/ob/faults")["history"]
        self.assertEqual([(e["slot"], e["code"]) for e in history], [(16, "F57"), (5, "W12")])
        self.assertEqual(history[0]["combustionchamberpressure"], 0)  # its second telegram read zeros

        # a second telegram that does not answer leaves its values out, not the entry
        bus.unanswered.add("ob/FaultHistoryEntry16Values")
        engine.faults_state.clear()
        for circuit in await engine.poll_faults(["ob"]):
            await bridge.publish_faults(circuit)
        history = pub.last(f"{BASE}/ob/faults")["history"]
        self.assertEqual([(e["slot"], e["code"]) for e in history], [(16, "F57"), (5, "W12")])
        self.assertNotIn("combustionchamberpressure", history[0])
        self.assertEqual(history[0]["burnerruntime"], 12)
        self.assertIn("combustionchamberpressure", history[1])

    async def test_descriptor_describes_the_oil_boiler(self) -> None:
        _, pub, _, _ = await self._bridge(OIL_ALONE)
        document = pub.last(f"{BASE}/bridge/descriptor")
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        errors = sorted(e.message for e in jsonschema.Draft202012Validator(schema).iter_errors(document))
        self.assertEqual(errors, [])
        self.assertIn("oil-boiler", {d["id"] for d in document["devices"]})
        regulation = next(r for r in document["regulations"] if r["device"] == "oil-boiler")
        self.assertEqual(regulation["kind"], "heat_generator")
        self.assertEqual(regulation["loop"]["measured"], "ob/SupplyTemp")
        self.assertEqual(regulation["watch"], ["ob/ReturnTemp"])
        self.assertEqual(regulation["faults"], ["oil-boiler/faults"])
        block = next(b for b in document["faults"] if b["id"] == "oil-boiler/faults")
        self.assertEqual(block["history"], {"topic": f"{BASE}/ob/faults"})
        self.assertEqual(block["catalogue"], [])  # no list of the WTC-OB's codes in 2.4.0: not the WTC-GB's
        self.assertNotIn("catalogue_ref", block)
        self.assertNotIn("fault_catalogues", document)
        # as on the gas boilers: settings without write conditions, nothing open
        self.assertEqual({p.get("write_state") for p in document["parameters"].values()}, {None, "unknown"})
        self.assertFalse([k for k, p in document["parameters"].items() if "write" in p])
        self.assertTrue(all(g["id"].startswith(("oil_boiler/", "system/")) for g in document["groups"]))

    # ---- nothing is ever written to it ---------------------------------------------------------------------

    async def test_no_write_reaches_the_oil_boiler(self) -> None:
        bus, _, engine, _ = await self._bridge(OIL_ALONE, writes_enabled=True, installer_writes_enabled=True)
        self.assertIn("ob", engine.boiler_circuits)
        self.assertFalse(engine._can_send("ob"))
        result = await engine.write_setting("ob", "PostPurgeTime", 40, topic_level="installer", confirm=True)
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        # even with a write definition ebusd would have loaded for it, and a stock ebusd allowed
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        message = engine.model.messages["ob/PostPurgeTime"]
        spec = mock.MagicMock(spec=WriteSpec, key=message.key, circuit="ob", name="PostPurgeTime",
                              risk="regulation", ebusd_source="31")
        engine.specs[message.key] = spec
        result = await engine.write_setting("ob", "PostPurgeTime", 40, topic_level="installer", confirm=True)
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        self.assertNotIn(message.key, engine.descriptor()["parameters"].get(message.key, {}).get("write", {}))
        self.assertEqual(bus.writes, [])

    def test_boiler_circuits_cover_every_boiler_type(self) -> None:
        engine = WeishauptEngine(Config(metadata_path=METADATA), client=FixtureEbusd(self.model, OIL_ALONE))
        types = {d.type for d in self.model.devices.values()}
        self.assertIn("oil_boiler", types)
        self.assertEqual(engine.boiler_circuits,
                         frozenset({c.circuit for d in self.model.devices.values()
                                    if d.type in ("boiler", "oil_boiler") for c in d.circuits}) | {"ga12", "ga315"})


if __name__ == "__main__":
    unittest.main()
