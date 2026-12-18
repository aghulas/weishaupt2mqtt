"""The bridge with the metadata of the definitions 3.5 (3.5.0, `data/metadata-3.5.0.json` and
`data/fixtures-3.5.0.json`, checked against the release's `sha256sums-3.5.0.txt`).

- 3.5.0 corrects the layout of `HcMode` (`50 14`) of `em1`…`em8`: the room unit's part is read one byte later, the
  requested flow setpoint `supplyhcsettemp` as whole degrees and 1/256 (`SIR`, divisor 256) and the room
  temperature `roomtemp` as signed whole degrees (`SCH`). The field names are those of 3.4; `absent_below` -50 is
  kept on `roomtemp`, and a room unit without a sensor now gives exactly -100.
- 3.5.0 adds two reads of the WTC 25-A automat 03.15 (`ga315`): `InstallerParameters2` (P20, the outside sensor
  correction, EEPROM 0x2e) and `InstallerParameters3` (P30, the minimum flow temperature, EEPROM 0x37), menu
  `specialist`, kind `setting`, read with the settings and never written (the metadata gives them no write
  conditions). The fixtures have no reading of them.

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

from test_definitions_3 import SCHEMA  # noqa: E402
from test_definitions_3_3 import CEILING, LARGE, RawPublisher  # noqa: E402
from test_definitions_3_4 import WRSOL, Ebusd34  # noqa: E402
from test_oil_boiler import REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import Definition, FieldDefinition  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine, decode_message  # noqa: E402
from weishaupt2mqtt.model import Model, accepts  # noqa: E402

METADATA_35 = HERE / "data" / "metadata-3.5.0.json"
FIXTURES_35 = HERE / "data" / "fixtures-3.5.0.json"
METADATA_34 = HERE / "data" / "metadata-3.4.0.json"
# from the release's sha256sums-3.5.0.txt
SHA256 = {METADATA_35: "84fd5850d2b0450f9644f7b966468922336329f3de653e69f3496ee62aa4bd7f",
          FIXTURES_35: "eb277513f0542ab298b3bc0434b0a1895bf22f3c64796a7be07268e5ea791df7"}
BASE = "weishaupt"
NEW = ("InstallerParameters2", "InstallerParameters3")
MODULES = tuple(f"em{n}" for n in range(1, 9))


class Definitions35Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_35.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.from_dict(self.raw)

    async def _bridge(self, files: dict[str, str], **more: Any
                      ) -> tuple[Ebusd34, RawPublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA_35, base_topic=BASE, **more)
        bus = Ebusd34(self.model, files, FIXTURES_35)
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
        self.assertEqual(self.model.version, "3.5.0")
        self.assertTrue(accepts("3.5.0"))
        self.assertEqual(len(self.model.messages), 967)

    # ---- the two EEPROM reads of the automat 03.15 -------------------------------------------------------------

    def test_eeprom_reads_in_the_metadata(self) -> None:
        """Read with the settings, as `InstallerParameters` of the same automat; no write conditions."""
        known = self.model.messages["ga315/InstallerParameters"]
        for name, field in zip(NEW, ("outsidetempcorrection", "supplymintemp")):
            with self.subTest(name=name):
                message = self.model.messages[f"ga315/{name}"]
                self.assertEqual((message.address, message.menu, message.kind), ("08", "specialist", "setting"))
                self.assertTrue(message.read)
                self.assertFalse(message.passive)
                self.assertIsNone(message.write)
                self.assertFalse(message.writable)
                self.assertEqual((message.poll, message.reading_class), (known.poll, known.reading_class))
                self.assertEqual(message.reading_class, "on_demand")
                self.assertIn(field, [f.name for f in message.fields])
        self.assertFalse([d for d in self.model.number_entities if d.message.key in {f"ga315/{n}" for n in NEW}])
        self.assertFalse([d for d in self.model.select_entities if d.message.key in {f"ga315/{n}" for n in NEW}])

    async def test_eeprom_reads_polled_and_described_read_only(self) -> None:
        bus, pub, engine, _ = await self._bridge(WRSOL)
        self.assertIn("ga315", engine.present_circuits)
        for name in NEW:
            self.assertIn(f"ga315/{name}", bus.reads)
        parameters = self._descriptor(pub)["parameters"]
        known = parameters["ga315/InstallerParameters"]
        for name in NEW:
            with self.subTest(name=name):
                described = parameters[f"ga315/{name}"]
                self.assertEqual(described["read"]["cadence_s"], known["read"]["cadence_s"])
                self.assertNotIn("write", described)
                self.assertNotEqual(described.get("write_state"), "open")

    async def test_nothing_is_written_to_the_eeprom_reads(self) -> None:
        bus, pub, engine, bridge = await self._bridge(WRSOL, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        engine.config.allow_stock_ebusd = True
        for name in NEW:
            for level in ("user", "installer"):
                with self.subTest(name=name, level=level):
                    result = await engine.write_setting("ga315", name, 1, topic_level=level, confirm=True)
                    self.assertEqual((result["status"], result["reason"]), ("refused", "read_only"))
        for topic in (f"{BASE}/ga315/set", f"{BASE}/ga315/installer/set"):
            for name in NEW:
                await bridge.handle_message(topic, json.dumps({name: 1, "confirm": True}))
        self.assertFalse([k for k in engine.specs if k in {f"ga315/{n}" for n in NEW}])
        self.assertEqual(bus.writes, [])

    # ---- HcMode of the heating modules ---------------------------------------------------------------------

    def test_hcmode_types_of_3_5(self) -> None:
        old = Model.from_dict(json.loads(METADATA_34.read_text(encoding="utf-8")))
        for em in MODULES:
            with self.subTest(em=em):
                fields = {f.name: f for f in self.model.messages[f"{em}/HcMode"].fields}
                self.assertEqual((fields["supplyhcsettemp"].type, fields["supplyhcsettemp"].divisor), ("SIR", 256))
                self.assertEqual((fields["roomtemp"].type, fields["roomtemp"].divisor), ("SCH", None))
                self.assertEqual((fields["roomtemp"].absent, fields["roomtemp"].absent_below), (None, -50.0))
                # the same names and positions as 3.4: only the types changed
                self.assertEqual([f.name for f in old.messages[f"{em}/HcMode"].fields], list(fields))

    def _roomtemp(self, em: str, text: str) -> Any:
        message = self.model.messages[f"{em}/HcMode"]
        field = next(f for f in message.fields if f.name == "roomtemp")
        raw = ["0"] * len(message.fields)
        raw[field.index] = text
        valid, decoded = decode_message(message, tuple(raw))
        self.assertTrue(valid)
        return decoded["roomtemp"]

    def test_room_unit_without_sensor_is_null(self) -> None:
        """A room unit without a sensor now gives exactly -100: `null`. Whole degrees are a reading."""
        for em in MODULES:
            self.assertIsNone(self._roomtemp(em, "-100"), em)
            self.assertEqual(self._roomtemp(em, "23"), 23)
            self.assertEqual(self._roomtemp(em, "-5"), -5)

    async def test_hcmode_published_with_the_new_layout(self) -> None:
        """The fixtures of 3.5.0 (the passive `50 14` frames of the reference installation, decoded by ebusd with
        the new layout): the setpoint keeps its fraction, the room temperature is a whole number."""
        fixtures = json.loads(FIXTURES_35.read_text(encoding="utf-8"))
        expected = {}
        for reading in fixtures["readings"]:
            if reading.get("message") == "HcMode" and reading.get("type") == "passive" and "decoded" in reading:
                expected[reading["circuit"]] = reading["decoded"]  # the last one, as the simulated ebusd keeps
        self.assertEqual(set(expected), {"em1", "em2", "em3"})
        _, pub, _, _ = await self._bridge(REFERENCE)
        for em, decoded in expected.items():
            with self.subTest(em=em):
                published = pub.last(f"{BASE}/{em}/state")["HcMode"]
                self.assertEqual(published["supplyhcsettemp"], decoded["supplyhcsettemp"])
                self.assertEqual(published["roomtemp"], decoded["roomtemp"])
                self.assertIsInstance(published["roomtemp"], int)
                self.assertNotEqual(published["supplyhcsettemp"], round(published["supplyhcsettemp"]))

    def test_compare_tells_the_layouts_apart(self) -> None:
        """An ebusd on 3.4 (both fields `D2B`) differs from the 3.5 metadata, and an ebusd on 3.5 from the 3.4 one:
        `em*/HcMode` is then not used, so the bridge and the definitions it runs with go together. The bytes ebusd
        skips (`IGN`) are not compared."""
        old = Model.from_dict(json.loads(METADATA_34.read_text(encoding="utf-8")))

        def loaded(model: Model, em: str, ignored: bool) -> dict[str, list[Definition]]:
            fields = [FieldDefinition("ign1", "m", "IGN:1", "", "")] if ignored else []
            for f in model.messages[f"{em}/HcMode"].fields:
                values = "" if f.values is None else ";".join(
                    f"{raw}={n}" for raw, n in sorted(f.values.items(), key=lambda i: int(i[0])))
                if f.divisor is not None:
                    values = str(f.divisor)
                fields.append(FieldDefinition(f.name, "m", f.type, values, f.unit or ""))
            return {em: [Definition("u", em, "HcMode", "", tuple(fields))]}

        for em in MODULES:
            with self.subTest(em=em):
                key = f"{em}/HcMode"
                same = self.model.compare({em}, loaded(self.model, em, True))
                self.assertEqual([m for m in same if m.key == key], [])
                for ours, theirs in ((self.model, old), (old, self.model)):
                    mismatch = [m for m in ours.compare({em}, loaded(theirs, em, theirs is self.model))
                                if m.key == key]
                    self.assertEqual([m.reason for m in mismatch], ["differs"])

    # ---- what the broker takes ---------------------------------------------------------------------------------

    async def test_retained_documents_fit_a_broker(self) -> None:
        for files in (WRSOL, LARGE, {**REFERENCE}):
            _, pub, engine, _ = await self._bridge(files)
            for topic in ("bridge/metadata", "bridge/descriptor"):
                with self.subTest(files=sorted(files), topic=topic):
                    self.assertLess(pub.raw[f"{BASE}/{topic}"], CEILING)
            metadata = pub.last(f"{BASE}/bridge/metadata")
            self.assertEqual({m["circuit"] for m in metadata["messages"].values()}, set(engine.present_circuits))


if __name__ == "__main__":
    unittest.main()
