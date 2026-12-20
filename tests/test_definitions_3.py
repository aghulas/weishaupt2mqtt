"""The definitions 3.1.0 on a simulated ebusd: the reference installation (two WTC-GB, a system manager, two heating
modules, three room units) and an oil boiler WTC-OB alone on its bus.

ebusd answers from the readings of the release's fixtures (`fixtures-3.1.0.json`, passive readings included, each
taken only on the installations it was recorded for: `without`). The metadata and the fixtures are the assets of the
release weishaupt-3.1.0 (`weishaupt-metadata-3.1.0.json`, `weishaupt-fixtures-3.1.0.json`, checked against its
`sha256sums-3.1.0.txt`). The renames this module tests came with 3.0.0, the pre-release of the same ebusd files;
what 3.1 changes is tested in `test_definitions_3_1`, against the metadata of 3.0.2 kept beside it.
Nothing goes to a bus; the only writes are to the simulated ebusd.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import jsonschema  # noqa: E402

from test_bridge import FakePublisher  # noqa: E402
from test_oil_boiler import OIL_ALONE, REFERENCE, FixtureEbusd, _no_pause  # noqa: E402
from weishaupt2mqtt import model as model_module  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import Definition, EbusdNotFound, FieldDefinition  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine, decode_message  # noqa: E402
from weishaupt2mqtt.model import Model, accepts  # noqa: E402

HERE = Path(__file__).resolve().parent
METADATA = HERE / "data" / "metadata-3.1.0.json"
FIXTURES = HERE / "data" / "fixtures-3.1.0.json"
METADATA_302 = HERE / "data" / "metadata-3.0.2.json"  # the release before: what 3.1 changes (`test_definitions_3_1`)
METADATA_2 = HERE / "data" / "metadata-2.4.0.json"
SCHEMA = HERE.parent / "docs" / "regulation-descriptor.schema.json"
BASE = "weishaupt"
CONTROL_VARIATION = ("ConstantFlow", "Outside", "OutsideAndRoom", "Room")


def write_definitions(circuit: str) -> list[Definition]:
    """Write lines of the release's CSV that the tests use, as `find -f -w -c <circuit>` gives them."""
    if circuit == "ka":
        return [Definition("w", "ka", "DeCoupleMaxTemp", "[WCRC] de-couple maximum temperature (parameter 553)",
                           (FieldDefinition("value", "m", "UIN", "10", "°C"),), zz="15", pbsb="5023", id="dde6fd")]
    if circuit not in ("fs1", "fs2", "fs3"):
        return []
    zz = {"fs1": "35", "fs2": "75", "fs3": "f5"}[circuit]
    values = ";".join(f"{raw}={name}" for raw, name in enumerate(CONTROL_VARIATION))
    return [
        Definition("w", circuit, "ControlVariation", "[WCRC] control variation of the heating circuit (parameter 315)",
                   (FieldDefinition("value", "m", "UIN", values, ""),), zz=zz, pbsb="5023", id="254101"),
        Definition("w", circuit, "HolidayStartYear", "[WCRC] year of the start date of the holiday period",
                   (FieldDefinition("value", "m", "UIN", "", ""),), zz=zz, pbsb="5023", id="991d01"),
    ]


def _before_3_2(version: str) -> bool:
    return tuple(int(part) for part in version.split(".")[:2]) < (3, 2)


class Ebusd3(FixtureEbusd):
    """The simulated ebusd of `test_oil_boiler`, with the passive readings of the fixtures (the last one recorded
    for the installation), the write definitions above, and the run-time checksum (`probe_write`)."""

    def __init__(self, model: Model, files: dict[str, str], fixtures: Path = FIXTURES,
                 known: set[str] | None = None) -> None:
        super().__init__(model, files)
        # `known`: the keys ebusd has definitions of (an ebusd running older definitions); None: those of the model
        self.known = known
        self.recorded = {}
        for reading in json.loads(fixtures.read_text(encoding="utf-8"))["readings"]:
            if reading.get("type") not in ("read", "passive") or "text" not in reading:
                continue
            if set(reading.get("without") or ()) & self.circuits:
                continue
            key = f"{reading['circuit']}/{reading['message']}"
            values = tuple(str(reading["text"]).split(";"))
            if reading["type"] == "passive" or key not in self.recorded or (
                    self.recorded[key][0] != "0" and values[0] == "0"):
                self.recorded[key] = values
        self.probes: list[str] = []

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        if write:
            return write_definitions(circuit) if circuit in self.circuits else []
        found = await super().definitions(circuit)
        if circuit == "ka" and self.circuits & {"ob", "ga12", "ga315"}:
            if _before_3_2(self.model.version):
                # ebusd loads the automat's file first and refuses `ka/Status` (same source, target and ID)
                return [d for d in found if d.name != "Status"]
            # 3.2.0 and later: `ka/Status` comes from the broadcast file, its circuit printed as written there
            return [replace(d, circuit="Ka") if d.name == "Status" else d for d in found]
        return found

    async def probe_write(self, telegram: str) -> str:
        self.probes.append(telegram)
        return "matched" if len(self.probes) % 2 == 1 else "not found"  # the correct checksum matches

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if self.known is not None and f"{circuit}/{name}" not in self.known:
            raise EbusdNotFound("element not found")
        return await super().read(circuit, name, max_age)


class Definitions3Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.raw = json.loads(METADATA.read_text(encoding="utf-8"))
        self.model = Model.from_dict(self.raw)

    async def _bridge(self, files: dict[str, str], metadata: Path = METADATA, model: Model | None = None,
                      fixtures: Path = FIXTURES, **more: Any) -> tuple[Ebusd3, FakePublisher, WeishauptEngine,
                                                                        MqttBridge]:
        config = Config(metadata_path=metadata, base_topic=BASE, **more)
        bus = Ebusd3(model or self.model, files, fixtures)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        return bus, pub, engine, bridge

    def _descriptor(self, pub: FakePublisher) -> dict[str, Any]:
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        return document

    # ---- versions ------------------------------------------------------------------------------------------

    def test_versions_accepted(self) -> None:
        self.assertEqual([accepts(v) for v in ("0.5.9", "0.6.0", "1.3.1", "2.5.0", "3.0.0", "3.0.1", "3.0.2", "3.1.0",
                                                    "3.9.1", "4.0.0", "4.9.9", "5.0.0", "x")],
                         [False, True, True, True, True, True, True, True, True, True, True, False, False])
        self.assertEqual(self.model.version, "3.1.0")

    async def test_room_temperature_of_a_module_has_no_range(self) -> None:
        """From 3.0.1 the room temperature a heating module broadcasts (`HcMode` `roomtemp`) has no bounds: about -100
        when the room unit sends none. Nothing in the bridge takes a range for it: the descriptor gives none."""
        _, pub, _, _ = await self._bridge(REFERENCE)
        descriptor = pub.last(f"{BASE}/bridge/descriptor")
        for em in ("em1", "em2", "em3"):
            message = self.model.messages[f"{em}/HcMode"]
            field = next(f for f in message.fields if f.name == "roomtemp")
            self.assertEqual((field.minimum, field.maximum, field.step), (None, None, None))
            described = next(f for f in descriptor["parameters"][f"{em}/HcMode"]["fields"] if f["name"] == "roomtemp")
            self.assertFalse({"min", "max", "step", "absent_below"} & set(described), em)

    # ---- a value below `absent_below` (3.0.2) --------------------------------------------------------------

    def _roomtemp(self, model: Model, em: str, text: str) -> Any:
        message = model.messages[f"{em}/HcMode"]
        field = next(f for f in message.fields if f.name == "roomtemp")
        raw = ["0"] * len(message.fields)
        raw[field.index] = text
        valid, decoded = decode_message(message, tuple(raw))
        self.assertTrue(valid)
        return decoded["roomtemp"]

    def test_room_temperature_below_absent_below_is_null(self) -> None:
        """3.0.2 sets `absent_below` -50.0 on `roomtemp` of `HcMode`: a room unit that sends no room temperature puts
        about -100 there, never quite the same, and the bridge gives `null` for it as for `absent`. A value equal
        to the threshold or above it is a reading."""
        for em in ("em1", "em2", "em3"):
            field = next(f for f in self.model.messages[f"{em}/HcMode"].fields if f.name == "roomtemp")
            self.assertEqual((field.absent, field.absent_below), (None, -50.0))
            for text in ("-100.000", "-99.300", "-99.900", "-50.100"):
                self.assertIsNone(self._roomtemp(self.model, em, text), (em, text))
            self.assertEqual(self._roomtemp(self.model, em, "-49.500"), -49.5)
            self.assertEqual(self._roomtemp(self.model, em, "-50.000"), -50)
            self.assertEqual(self._roomtemp(self.model, em, "21.301"), 21.301)

    def test_absent_is_checked_before_absent_below(self) -> None:
        """A field with both keys: its `absent` value gives `null` whether or not it lies below the threshold."""
        raw = json.loads(METADATA.read_text(encoding="utf-8"))
        for f in raw["messages"]["em1/HcMode"]["fields"]:
            if f["name"] == "roomtemp":
                f["absent"], f["absent_below"] = -30.0, -50.0
        model = Model.from_dict(raw)
        self.assertIsNone(self._roomtemp(model, "em1", "-30.000"))
        self.assertIsNone(self._roomtemp(model, "em1", "-99.300"))
        self.assertEqual(self._roomtemp(model, "em1", "-29.500"), -29.5)

    def test_metadata_without_absent_below_publishes_the_number(self) -> None:
        """Metadata without the key (before 3.0.2): the bridge publishes the number, as 0.2.0 did."""
        raw = json.loads(METADATA.read_text(encoding="utf-8"))
        for em in ("em1", "em2", "em3"):
            for f in raw["messages"][f"{em}/HcMode"]["fields"]:
                f.pop("absent_below", None)
        model = Model.from_dict(raw)
        for em in ("em1", "em2", "em3"):
            self.assertEqual(self._roomtemp(model, em, "-100.000"), -100)
            self.assertEqual(self._roomtemp(model, em, "-99.300"), -99.3)
            self.assertEqual(self._roomtemp(model, em, "-49.500"), -49.5)

    async def test_room_temperature_below_absent_below_in_the_state(self) -> None:
        """On MQTT: the heating modules broadcast `HcMode` with a room temperature of -100.0 (em1) and -99.3 (em2),
        published as `null` in `<em>/state`, and -49.5 (em3), published as it is."""
        fixtures = json.loads(FIXTURES.read_text(encoding="utf-8"))
        sent = {"em1": "-100.000", "em2": "-99.300", "em3": "-49.500"}
        index = {em: next(f.index for f in self.model.messages[f"{em}/HcMode"].fields if f.name == "roomtemp")
                 for em in sent}
        for reading in fixtures["readings"]:
            if reading.get("message") == "HcMode" and reading.get("circuit") in sent and "text" in reading:
                values = str(reading["text"]).split(";")
                values[index[reading["circuit"]]] = sent[reading["circuit"]]
                reading["text"] = ";".join(values)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixtures.json"
            path.write_text(json.dumps(fixtures), encoding="utf-8")
            bus, pub, _, _ = await self._bridge(REFERENCE, fixtures=path)
        self.assertEqual({em: bus.recorded[f"{em}/HcMode"][index[em]] for em in sent}, sent)
        published = {em: pub.last(f"{BASE}/{em}/state")["HcMode"]["roomtemp"] for em in sent}
        self.assertEqual(published, {"em1": None, "em2": None, "em3": -49.5})

    # ---- the status a system manager broadcasts ------------------------------------------------------------

    async def test_manager_status_is_published_as_ka_status(self) -> None:
        """Under a system manager, the status broadcast is `ka/Status` in `ka/state`, with the four fields of the
        manager (`boilerdemand`, `dhwload`, `decoupletemp`, `heatdemandtemp`); `broadcast/KaStatus` is not read,
        and nothing of `broadcast` being read, `broadcast/state` is not published."""
        bus, pub, engine, _ = await self._bridge(REFERENCE)
        status = pub.last(f"{BASE}/ka/state")["Status"]
        self.assertEqual(status["operatingphase"], "BurnerOff")
        self.assertEqual((status["boilerdemand"], status["dhwload"], status["pump"]), ("off", "off", "on"))
        self.assertEqual((status["decoupletemp"], status["heatdemandtemp"], status["dhwtemp"]), (40.0, 36, 25.5))
        for former in model_module.KASTATUS_FIELDS_UNDER_MANAGER:
            self.assertNotIn(former, status)
        self.assertNotIn("broadcast/KaStatus", bus.reads)
        self.assertIn("ka/Status", bus.reads)
        self.assertEqual(pub.all(f"{BASE}/broadcast/state"), [])

    async def test_manager_status_in_the_descriptor(self) -> None:
        """`ka/Status` is a parameter of the manager, in the cascade and its watch list; `broadcast/KaStatus` is no
        parameter (the device `system` has nothing left to describe)."""
        _, pub, _, _ = await self._bridge(REFERENCE)
        document = self._descriptor(pub)
        parameters = document["parameters"]
        self.assertNotIn("broadcast/KaStatus", parameters)
        self.assertNotIn("system", {d["id"] for d in document["devices"]})
        status = parameters["ka/Status"]
        self.assertEqual((status["device"], status["regulation"], status["kind"]), ("manager", "cascade", "state"))
        self.assertEqual(status["read"], {"topic": f"{BASE}/ka/state", "key": "/Status", "cadence_s": 15,
                                          "max_age_s": 3600})
        fields = {f["name"]: f for f in status["fields"]}
        self.assertEqual(fields["boilerdemand"]["key"], "/Status/boilerdemand")
        self.assertEqual(fields["decoupletemp"]["unit"], "°C")
        self.assertFalse(set(model_module.KASTATUS_FIELDS_UNDER_MANAGER) & set(fields))
        cascade = next(r for r in document["regulations"] if r["id"] == "cascade")
        self.assertIn("ka/Status", cascade["watch"])
        self.assertIn("ka/Status", cascade["parameters"])

    async def test_kastatus_heard_before_the_manager_is_read_goes(self) -> None:
        """A start into a noisy bus: ebusd hears the manager's status before its scan has loaded the manager's file,
        and decodes it as `broadcast/KaStatus`. Once `ka` is readable, `KaStatus` leaves `broadcast/state`."""
        config = Config(metadata_path=METADATA, base_topic=BASE)
        bus = Ebusd3(self.model, REFERENCE)
        bus.recorded["broadcast/KaStatus"] = bus.recorded["ka/Status"]
        bus.circuits.discard("ka")  # listed, not readable yet
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        self.assertIn("ka", engine.waiting_circuits)
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        self.assertIn("KaStatus", pub.last(f"{BASE}/broadcast/state"))
        bus.circuits.add("ka")
        await engine.refresh_devices()
        for circuit in await engine.poll_messages(("passive",)):
            await bridge.publish_circuit_state(circuit)
        self.assertNotIn("KaStatus", pub.last(f"{BASE}/broadcast/state"))
        self.assertIn("Status", pub.last(f"{BASE}/ka/state"))

    async def test_boiler_without_manager_keeps_kastatus(self) -> None:
        """A gas boiler alone on its bus: the status broadcast stays `broadcast/KaStatus`, fields as before."""
        bus, pub, engine, _ = await self._bridge({"08": "08.w.bc1.SW1104"})
        status = pub.last(f"{BASE}/broadcast/state")["KaStatus"]
        self.assertIn("flame", status)
        self.assertNotIn("boilerdemand", status)
        parameters = self._descriptor(pub)["parameters"]
        self.assertIn("broadcast/KaStatus", parameters)
        self.assertNotIn("ka/Status", parameters)

    async def test_manager_status_from_an_older_ebusd(self) -> None:
        """Metadata 3.1, ebusd on definitions 2.x (an external ebusd not yet updated): ebusd knows no `ka/Status`
        and decodes the manager's status as `broadcast/KaStatus`. The bridge reads it there and publishes it as
        `ka/Status`, under the names of the manager's fields."""
        files = REFERENCE
        known = {m.key for m in self.model.messages.values() if m.key not in ("ka/Status", "ob/Status")}
        config = Config(metadata_path=METADATA, base_topic=BASE)
        bus = Ebusd3(self.model, files, known=known)
        bus.recorded["broadcast/KaStatus"] = bus.recorded.pop("ka/Status")  # where the older ebusd puts it
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.poll_pass()
        status = pub.last(f"{BASE}/ka/state")["Status"]
        self.assertEqual((status["boilerdemand"], status["decoupletemp"], status["heatdemandtemp"]), ("off", 40.0, 36))
        self.assertEqual(pub.all(f"{BASE}/broadcast/state"), [])

    # ---- the retained states of an earlier run -------------------------------------------------------------

    async def _restarted(self, retained: dict[str, Any], files: dict[str, str] = REFERENCE,
                         known: set[str] | None = None, metadata: Path = METADATA,
                         model: Model | None = None) -> tuple[FakePublisher, WeishauptEngine, MqttBridge]:
        """A bridge that starts where an earlier run left `retained` (`<circuit>/state` -> object) on the broker:
        the broker hands them over on subscription, before the first pass."""
        config = Config(metadata_path=metadata, base_topic=BASE)
        bus = Ebusd3(model or self.model, files, known=known)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        self.assertIn(f"{BASE}/+/state", bridge.subscriptions())
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        for circuit, state in retained.items():
            await bridge.handle_message(f"{BASE}/{circuit}/state", json.dumps(state))
        return pub, engine, bridge

    async def test_retained_state_loses_only_its_former_names(self) -> None:
        """An earlier run under the definitions 2.x left `HolidayStartThird`, `broadcast/KaStatus` and the four
        former names of the manager's status fields. Only those keys are taken out, at once, each state keeping
        every other key, a message the metadata no longer knows included. A state is never answered."""
        updated = "2026-12-01T10:00:00+00:00"
        pub, _, bridge = await self._restarted({
            "fs1": {"HolidayStartThird": {"value": 26}, "HolidayStartYear": {"value": 26},
                    "RoomNormalTemp": {"value": 20.5}, "NoLongerKnown": {"value": 1}, "_updated": updated},
            "broadcast": {"KaStatus": {"flame": "off"}, "_updated": updated},
            "ka": {"Status": {"flame": "on", "supplytemp": 41.0, "boilerdemand": "on", "pump": "on"}},
        })
        self.assertEqual(pub.last(f"{BASE}/fs1/state"), {"HolidayStartYear": {"value": 26},
                                                          "RoomNormalTemp": {"value": 20.5},
                                                          "NoLongerKnown": {"value": 1}, "_updated": updated})
        self.assertEqual(pub.last(f"{BASE}/broadcast/state"), {"_updated": updated})
        self.assertEqual(pub.last(f"{BASE}/ka/state"), {"Status": {"boilerdemand": "on", "pump": "on"}})
        self.assertFalse([t for t, _, _ in pub.messages if t.endswith("/result")])
        self.assertTrue(all(r for t, _, r in pub.messages if t.endswith("/state")))
        # the broker sends the cleaned states back: nothing left to take out, nothing published again
        published = len(pub.messages)
        for circuit in ("fs1", "broadcast", "ka"):
            await bridge.handle_message(f"{BASE}/{circuit}/state", json.dumps(pub.last(f"{BASE}/{circuit}/state")))
        await bridge.handle_message(f"{BASE}/fs2/state", "")  # a cleared retained state
        self.assertEqual(len(pub.messages), published)

    async def test_retained_state_of_a_device_that_does_not_answer_stays(self) -> None:
        """After a restart, a device whose reads fail keeps its retained state as it was: nothing replaces it,
        not even an empty object, while the bridge has not read it."""
        known = {m.key for m in self.model.messages.values() if m.circuit != "fs2"}
        kept = {"RoomNormalTemp": {"value": 21.0}, "_updated": "2026-12-01T10:00:00+00:00"}
        pub, _, bridge = await self._restarted({"fs2": kept}, known=known)
        await bridge.poll_pass()
        self.assertEqual(pub.all(f"{BASE}/fs2/state"), [])
        self.assertIn("RoomNormalTemp", pub.last(f"{BASE}/fs1/state"))

    async def test_own_state_is_not_looked_at_again(self) -> None:
        """Once this connection has published a state, the copy the broker sends back is left alone."""
        pub, _, bridge = await self._restarted({})
        await bridge.poll_pass()
        published = len(pub.messages)
        await bridge.handle_message(f"{BASE}/fs1/state", json.dumps({"HolidayStartThird": {"value": 26}}))
        self.assertEqual(len(pub.messages), published)

    async def test_retained_kastatus_goes_once_the_manager_is_there(self) -> None:
        """The manager readable only after the start: the retained `broadcast/KaStatus` stays while `ka` is not
        there, and is taken out once it is (and read in full)."""
        config = Config(metadata_path=METADATA, base_topic=BASE)
        bus = Ebusd3(self.model, REFERENCE)
        bus.circuits.discard("ka")
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/broadcast/state", json.dumps({"KaStatus": {"flame": "off"}}))
        self.assertEqual(pub.all(f"{BASE}/broadcast/state"), [])
        await bridge.poll_pass()
        self.assertEqual(pub.all(f"{BASE}/broadcast/state"), [])
        bus.circuits.add("ka")
        bridge.tick = 1  # not a pass of the settings: the manager is read in full as a device found late
        engine.devices_due = lambda: True  # type: ignore[method-assign]
        await bridge.poll_pass()
        self.assertIn("RoomNormalTemp", pub.last(f"{BASE}/ka/state"))  # read in full
        self.assertEqual(pub.last(f"{BASE}/broadcast/state"), {})

    def test_former_names_with_metadata_2(self) -> None:
        """Metadata 2.4.0 renames nothing the bridge would take out: a state of the definitions 2.x stays whole."""
        model = Model.from_dict(json.loads(METADATA_2.read_text(encoding="utf-8")))
        self.assertEqual(model.former_names("fs1", {"HolidayStartThird": {}, "RoomNormalTemp": {}}, ["fs1"]), [])
        self.assertEqual(model.former_names("broadcast", {"KaStatus": {"flame": "on"}}, ["ka", "08"]), [])

    # ---- the oil boiler ------------------------------------------------------------------------------------

    async def test_oil_boiler_status(self) -> None:
        """On a WTC-OB, the status broadcast is `ob/Status` in `ob/state`, phases of the oil automat; the
        descriptor follows it in the `oil_boiler` regulation; `broadcast/KaStatus` is neither read nor described."""
        bus, pub, engine, _ = await self._bridge(OIL_ALONE)
        status = pub.last(f"{BASE}/ob/state")["Status"]
        oil_phases = set(self.model.messages["ob/Status"].field("operatingphase").values.values())
        self.assertIn(status["operatingphase"], oil_phases)
        self.assertIn("Cutoff", oil_phases)
        self.assertEqual(set(status) & {"flame", "solenoidvalve1", "solenoidvalve2", "cutoff", "heatingrelease",
                                        "diverterheating", "diverterdhw", "load", "supplysettemp"},
                         {"flame", "solenoidvalve1", "solenoidvalve2", "cutoff", "heatingrelease", "diverterheating",
                          "diverterdhw", "load", "supplysettemp"})
        self.assertNotIn("broadcast/KaStatus", bus.reads)
        document = self._descriptor(pub)
        self.assertNotIn("broadcast/KaStatus", document["parameters"])
        regulation = next(r for r in document["regulations"] if r["id"] == "oil_boiler")
        self.assertEqual(regulation["watch"], ["ob/ReturnTemp", "ob/Status"])
        self.assertIn("ob/Status", regulation["parameters"])
        phase = next(f for f in document["parameters"]["ob/Status"]["fields"] if f["name"] == "operatingphase")
        self.assertIn("ControlRelease", phase["value_labels"])
        self.assertNotIn("BurnerInOperation", phase["value_labels"])
        # the fault memory is as with 2.4.0
        self.assertEqual(pub.last(f"{BASE}/ob/faults")["history"][0]["operatingphase"], "ControlRelease")

    async def test_oil_boiler_is_never_written(self) -> None:
        _, _, engine, _ = await self._bridge(OIL_ALONE, writes_enabled=True, installer_writes_enabled=True)
        result = await engine.write_setting("ob", "PostPurgeTime", 40, topic_level="installer", confirm=True)
        self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))

    # ---- DeCoupleMaxTemp, writable from 3.1.0 ---------------------------------------------------------------

    async def test_decouple_max_temp_is_written_as_the_metadata_says(self) -> None:
        """3.1.0 makes the manager's `DeCoupleMaxTemp` writable: 8 to 78 °C in steps of 0.5, regulation risk. The
        bridge describes it on the installer level, refuses it on the user level, off its step and out of range,
        asks for a confirmation, then writes the telegram the service tool sent for 77.5 (fixtures 3.1.0)."""
        bus, pub, engine, _ = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        self.assertIn("DeCoupleMaxTemp", pub.last(f"{BASE}/ka/state"))
        parameter = self._descriptor(pub)["parameters"]["ka/DeCoupleMaxTemp"]
        self.assertEqual(parameter["write"]["mqtt_level"], "installer")
        (fld,) = parameter["fields"]
        self.assertEqual((fld["min"], fld["max"], fld["step"]), (8, 78, 0.5))
        for value, level, reason in ((60, "user", "installer_topic_required"), (60.3, "installer", "invalid_step"),
                                     (78.5, "installer", "out_of_range"), (7.5, "installer", "out_of_range")):
            with self.subTest(value=value, level=level):
                refused = await engine.write_setting("ka", "DeCoupleMaxTemp", value, topic_level=level, confirm=True)
                self.assertEqual((refused["status"], refused["reason"]), ("refused", reason))
        asked = await engine.write_setting("ka", "DeCoupleMaxTemp", 77.5, topic_level="installer")
        self.assertEqual(asked["status"], "confirmation_required")
        self.assertEqual(bus.writes, [])
        bus.recorded["ka/DeCoupleMaxTemp"] = ("78.0",)

        async def taken(circuit: str, telegram: str, source: str | None) -> str:
            bus.writes.append((circuit, telegram, source))
            bus.recorded["ka/DeCoupleMaxTemp"] = ("77.5",)
            return "00"

        bus.write_register = taken  # type: ignore[method-assign]
        done = await engine.write_setting("ka", "DeCoupleMaxTemp", 77.5, topic_level="installer", confirm=True)
        self.assertEqual((done["status"], done["before"], done["after"]), ("ok", 78, 77.5))
        self.assertEqual(bus.writes, [("ka", "155023057be6fd0703", "ff")])  # register e6 fd, 775 = 03 07

    # ---- ControlVariation, a value list --------------------------------------------------------------------

    async def test_control_variation_is_read_and_described_by_name(self) -> None:
        _, pub, engine, _ = await self._bridge(REFERENCE)
        self.assertIn(pub.last(f"{BASE}/fs1/state")["ControlVariation"], CONTROL_VARIATION)
        parameter = self._descriptor(pub)["parameters"]["fs1/ControlVariation"]
        self.assertEqual(parameter["write_state"], "open")
        self.assertEqual(parameter["write"]["mqtt_level"], "installer")
        (fld,) = parameter["fields"]
        self.assertEqual(list(fld["value_labels"]), list(CONTROL_VARIATION))
        self.assertFalse({"min", "max", "step"} & set(fld))

    async def test_control_variation_is_written_by_name(self) -> None:
        bus, pub, engine, bridge = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        bus.recorded["fs1/ControlVariation"] = ("ConstantFlow",)
        asked = await engine.write_setting("fs1", "ControlVariation", "Outside", topic_level="installer")
        self.assertEqual(asked["status"], "confirmation_required")
        self.assertEqual(asked["values"], list(CONTROL_VARIATION))
        self.assertNotIn("min", asked)

        async def taken(circuit: str, telegram: str, source: str | None) -> str:
            bus.writes.append((circuit, telegram, source))
            bus.recorded["fs1/ControlVariation"] = ("Outside",)
            return "00"

        bus.write_register = taken  # type: ignore[method-assign]
        done = await engine.write_setting("fs1", "ControlVariation", "Outside", topic_level="installer", confirm=True)
        self.assertEqual((done["status"], done["before"], done["after"]), ("ok", "ConstantFlow", "Outside"))
        ((circuit, telegram, source),) = bus.writes
        self.assertEqual((circuit, source), ("fs1", "ff"))
        self.assertTrue(telegram.startswith("35502305") and telegram.endswith("41010100"))  # register 41 01, value 1

    async def test_control_variation_refuses_what_is_not_an_entry(self) -> None:
        bus, _, engine, _ = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        unknown = await engine.write_setting("fs1", "ControlVariation", "Weather", topic_level="installer",
                                             confirm=True)
        self.assertEqual((unknown["status"], unknown["reason"]), ("refused", "invalid_payload"))
        self.assertIn("ConstantFlow, Outside, OutsideAndRoom, Room", unknown["detail"])
        beyond = await engine.write_setting("fs1", "ControlVariation", 4, topic_level="installer", confirm=True)
        self.assertEqual((beyond["status"], beyond["reason"]), ("refused", "out_of_range"))
        self.assertIn("[ConstantFlow, Room]", beyond["detail"])
        self.assertEqual(bus.writes, [])

    async def test_control_variation_still_takes_the_raw_number(self) -> None:
        """A client of the definitions 2.x sends the number 0 to 3: it is the same entry."""
        bus, _, engine, _ = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        bus.recorded["fs1/ControlVariation"] = ("Outside",)
        result = await engine.write_setting("fs1", "ControlVariation", 1, topic_level="installer", confirm=True)
        self.assertEqual((result["status"], result["after"]), ("unchanged", "Outside"))

    async def test_control_variation_refuses_nan_and_infinity(self) -> None:
        """NaN and Infinity, which a JSON parser may take, are no entry: `out_of_range`, nothing sent, and the
        result stays strict JSON (the value given back as the text that was sent)."""
        bus, pub, _, bridge = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        for text in ("NaN", "Infinity", "-Infinity", "1e999"):
            await bridge.handle_message(f"{BASE}/fs1/installer/set", '{"ControlVariation": %s, "confirm": true}' % text)
            result = pub.last(f"{BASE}/fs1/result")
            self.assertEqual((result["status"], result["reason"]), ("refused", "out_of_range"), text)
            self.assertEqual(result["requested"], "Infinity" if text == "1e999" else text)
            json.dumps(result, allow_nan=False)
        self.assertEqual(bus.writes, [])

    # ---- renamed messages: the holiday years ---------------------------------------------------------------

    async def test_holiday_years_by_their_new_names(self) -> None:
        _, pub, _, _ = await self._bridge(REFERENCE)
        state = pub.last(f"{BASE}/fs1/state")
        self.assertIn("HolidayStartYear", state)
        self.assertIn("HolidayEndYear", state)
        self.assertNotIn("HolidayStartThird", state)
        parameters = self._descriptor(pub)["parameters"]
        self.assertIn("fs2/HolidayEndYear", parameters)
        self.assertNotIn("fs2/HolidayEndThird", parameters)

    async def test_former_name_on_commands(self) -> None:
        """A command naming a message by its former name (`renamed_from`) acts on the message of now: `target`
        is the name of now, `requested_as` the name sent. The guards are those of the message of now."""
        bus, _, engine, bridge = await self._bridge(REFERENCE, writes_enabled=True, installer_writes_enabled=True)
        result = await engine.write_setting("fs1", "HolidayStartThird", 26, topic_level="installer", confirm=True)
        self.assertEqual((result["target"], result["requested_as"]), ("HolidayStartYear", "HolidayStartThird"))
        self.assertEqual(result["reason"], "read_only")  # no range in the definitions: not writable, as before
        self.assertEqual(bus.writes, [])
        refreshed = await engine.handle_bridge_config({"refresh": ["fs1/HolidayStartThird"]})
        self.assertEqual(refreshed["changed"]["refreshed"], ["fs1/HolidayStartYear"])
        self.assertNotIn("HolidayStartThird", engine.states["fs1"])

    async def test_renamed_message_read_from_an_older_ebusd(self) -> None:
        """Metadata 3.1, ebusd on 2.x definitions: it knows the holiday year by its former name only."""
        known = {m.key for m in self.model.messages.values()} - {"fs1/HolidayStartYear"} | {"fs1/HolidayStartThird"}
        config = Config(metadata_path=METADATA, base_topic=BASE)
        bus = Ebusd3(self.model, REFERENCE, known=known)
        bus.recorded["fs1/HolidayStartThird"] = bus.recorded.pop("fs1/HolidayStartYear")
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        await engine.poll_messages(("on_demand",), ["fs1"])
        self.assertIn("fs1/HolidayStartThird", bus.reads)
        self.assertIn("HolidayStartYear", engine.states["fs1"])

    async def test_refresh_reads_as_the_reading_loop_does(self) -> None:
        """`refresh` on an ebusd that runs definitions 2.x: by either name, the holiday year is read where that
        ebusd has it (`HolidayStartThird`), as the reading loop reads it. An item that cannot be read is named
        in `not_refreshed` with its reason, never left out without a word."""
        known = {m.key for m in self.model.messages.values()} - {"fs1/HolidayStartYear"} | {"fs1/HolidayStartThird"}
        config = Config(metadata_path=METADATA, base_topic=BASE)
        bus = Ebusd3(self.model, REFERENCE, known=known)
        bus.recorded["fs1/HolidayStartThird"] = bus.recorded.pop("fs1/HolidayStartYear")
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        for asked in ("fs1/HolidayStartThird", "fs1/HolidayStartYear"):
            engine.states.get("fs1", {}).pop("HolidayStartYear", None)
            result = await engine.handle_bridge_config({"refresh": asked})
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["changed"]["refreshed"], ["fs1/HolidayStartYear"], asked)
            self.assertNotIn("not_refreshed", result)
            self.assertIn("HolidayStartYear", engine.states["fs1"])
        bus.unanswered.add("fs1/RoomNormalTemp")
        result = await engine.handle_bridge_config(
            {"refresh": ["fs1/HolidayEndYear", "fs1/NoSuchMessage", "fs1RoomNormalTemp", 7, "fs1/RoomNormalTemp"]})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["changed"]["refreshed"], ["fs1/HolidayEndYear"])
        self.assertEqual([(i["item"], i["reason"]) for i in result["not_refreshed"]],
                         [("fs1/NoSuchMessage", "unknown_message"), ("fs1RoomNormalTemp", "invalid_payload"),
                          (7, "invalid_payload"), ("fs1/RoomNormalTemp", "read_failed")])

    # ---- the renamed boiler status bits -----------------------------------------------------------------

    async def test_renamed_status_bits_are_followed_everywhere(self) -> None:
        """3.0.0 renames the status bits `fan` -> `powerrequested` and `burnerstatus` -> `powerrequesttaken`
        (`renamed_from` on `broadcast/KaStatus` and the boiler statuses of the manager; `ka/Status`, new, has the
        new names only). The state and the descriptor take the new names, a loop point written with a former one
        still leads to the value, an ebusd that still has the former names is read by position, and a state
        retained under them loses those fields only."""
        renamed = {"fan": "powerrequested", "burnerstatus": "powerrequesttaken"}
        for key in ("broadcast/KaStatus", "ka/Boiler1Status", "ka/Boiler2Status"):
            fields = {f.name: f.renamed_from for f in self.model.messages[key].fields}
            self.assertEqual({fields[new]: new for new in renamed.values()}, renamed, key)
        self.assertTrue(set(renamed.values()) <= {f.name for f in self.model.messages["ka/Status"].fields})

        _, pub, _, _ = await self._bridge(REFERENCE)
        status = pub.last(f"{BASE}/ka/state")["Status"]
        self.assertEqual(set(renamed.values()) & set(status), set(renamed.values()))
        self.assertFalse(set(renamed) & set(status))

        _, pub, _, _ = await self._bridge({"08": "08.w.bc1.SW1104"})  # a gas boiler alone: KaStatus stays
        status = pub.last(f"{BASE}/broadcast/state")["KaStatus"]
        self.assertTrue(set(renamed.values()) <= set(status))
        self.assertFalse(set(renamed) & set(status))
        parameters = self._descriptor(pub)["parameters"]
        self.assertTrue(set(renamed.values()) <= {f["name"] for f in parameters["broadcast/KaStatus"]["fields"]})
        from weishaupt2mqtt.descriptor import point
        self.assertEqual(point("broadcast/KaStatus#fan", parameters, self.model),
                         {"parameter": "broadcast/KaStatus", "field": "powerrequested"})

        # an ebusd on definitions 2.x: the same fields, two of them under their former names
        message = self.model.messages["broadcast/KaStatus"]

        def loaded(names: dict[str, str]) -> dict[str, list[Definition]]:
            fields = []
            for f in message.fields:
                if f.values is not None:
                    shown = ";".join(f"{raw}={name}" for raw, name in sorted(f.values.items(), key=lambda i: int(i[0])))
                else:
                    shown = "" if f.divisor is None else str(f.divisor)
                fields.append(FieldDefinition(names.get(f.name, f.name), "m", f.type, shown, f.unit or ""))
            return {"broadcast": [Definition("u", "broadcast", "KaStatus", "", tuple(fields))]}

        compare = [m for m in self.model.compare({"broadcast"}, loaded({})) if m.key == message.key]
        self.assertEqual(compare, [])
        older = {new: old for old, new in renamed.items()}
        self.assertEqual([m for m in self.model.compare({"broadcast"}, loaded(older)) if m.key == message.key], [])
        self.assertTrue([m for m in self.model.compare({"broadcast"}, loaded({"powerrequested": "fanspeed"}))
                         if m.key == message.key])

        updated = "2026-12-01T10:00:00+00:00"
        pub, _, _ = await self._restarted(
            {"broadcast": {"KaStatus": {"fan": "off", "burnerstatus": "on", "pump": "on"}, "_updated": updated}},
            files={"08": "08.w.bc1.SW1104"})
        self.assertEqual(pub.last(f"{BASE}/broadcast/state"), {"KaStatus": {"pump": "on"}, "_updated": updated})
        pub, _, _ = await self._restarted({"ka": {"Boiler1Status": {"fan": "on", "load": 42}, "_updated": updated}})
        self.assertEqual(pub.last(f"{BASE}/ka/state"), {"Boiler1Status": {"load": 42}, "_updated": updated})

    # ---- the labels the bridge writes itself --------------------------------------------------------------

    async def test_every_label_the_bridge_writes_has_four_languages(self) -> None:
        """The names of the regulations are the bridge's own texts, the only labels of the descriptor that do not
        come from the metadata: each has English, French, German and Dutch, and the descriptor gives each in every
        language the metadata declares, English for a language the bridge does not know."""
        from weishaupt2mqtt.descriptor import LOOPS, localized
        four = {"en", "fr", "de", "nl"}
        for kind, loops in LOOPS.items():
            for loop in loops:
                self.assertEqual(set(loop.label), four, f"{kind}/{loop.id}")
                self.assertTrue(all(text.strip() for text in loop.label.values()), f"{kind}/{loop.id}")
        self.assertEqual(set(self.model.languages), four)
        for files in (REFERENCE, OIL_ALONE, {"08": "08.w.bc1.SW1104"}):
            _, pub, _, _ = await self._bridge(files)
            regulations = self._descriptor(pub)["regulations"]
            self.assertTrue(regulations)
            for regulation in regulations:
                self.assertEqual(set(regulation["label"]), four, regulation["id"])
                self.assertNotIn("{", "".join(regulation["label"].values()), regulation["id"])
        label = LOOPS["boiler"][0].label
        self.assertEqual(localized(label, ("fr", "en")), {"fr": label["fr"], "en": label["en"]})
        self.assertEqual(localized(label, ("en", "it")), {"en": label["en"], "it": label["en"]})

    # ---- definitions 2.x still work ------------------------------------------------------------------------

    async def test_metadata_2_unchanged(self) -> None:
        """With the metadata 2.4.0: `broadcast/KaStatus` is read and described as before, no `Status` anywhere."""
        model = Model.load(METADATA_2)
        _, pub, engine, _ = await self._bridge(REFERENCE, metadata=METADATA_2, model=model,
                                               fixtures=HERE / "data" / "fixtures-2.4.0.json")
        self.assertEqual(engine.model.superseded(engine.present_circuits), set())
        parameters = self._descriptor(pub)["parameters"]
        self.assertIn("broadcast/KaStatus", parameters)
        self.assertNotIn("ka/Status", parameters)
        self.assertIn("HolidayStartThird", pub.last(f"{BASE}/fs1/state"))


if __name__ == "__main__":
    unittest.main()
