"""The bridge with the metadata of the definitions 3.1: byte 6 of the boiler status is `storagetemp`.

Up to 3.0.2 that byte was `fluegastemp`, in whole degrees. 3.1 names it `storagetemp`, a storage tank temperature in
half degrees (D1C), in `broadcast/KaStatus`, `ka/Boiler1Status`, `ka/Boiler2Status`, `ka/Status` and `ob/Status`,
with no `renamed_from`: the byte never carried the flue gas. The flue gas of the boilers (`bc1`/`bc2`
`Temperatures`, i31) and of the fault histories keeps its name.

The metadata and fixtures are those of the release candidate 3.1.0 rc3 (`data/metadata-3.1.0-rc3.json`,
`data/fixtures-3.1.0-rc3.json`, checked against its `sha256sums-3.1.0.txt`), for these tests only until 3.1.0 is
out: its labels may still change. Byte 6 reads `-` (0xff) on the test installation."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

from test_bridge import FakePublisher  # noqa: E402
from test_definitions_3 import METADATA, SCHEMA, Ebusd3  # noqa: E402

METADATA_31 = HERE / "data" / "metadata-3.1.0-rc3.json"
FIXTURES_31 = HERE / "data" / "fixtures-3.1.0-rc3.json"
from test_oil_boiler import OIL_ALONE, REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import Definition, FieldDefinition  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine, decode_message  # noqa: E402
from weishaupt2mqtt.model import Model, accepts  # noqa: E402

import jsonschema  # noqa: E402

BASE = "weishaupt"
# The five status messages whose byte 6 3.1 renames; nothing else changes.
STATUS = ("broadcast/KaStatus", "ka/Boiler1Status", "ka/Boiler2Status", "ka/Status", "ob/Status")
STORAGE_LABEL = {"en": "Storage tank temperature", "fr": "Température du réservoir de stockage",
                 "de": "Speichertemperatur", "nl": "Temperatuur opslagvat"}


def byte6(model: Model, key: str) -> int:
    return next(f.index for f in model.messages[key].fields if f.name == "storagetemp")


class Definitions31Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw_302 = json.loads(METADATA.read_text(encoding="utf-8"))
        cls.raw = json.loads(METADATA_31.read_text(encoding="utf-8"))
        cls.metadata = METADATA_31

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.from_dict(self.raw)

    def _bus(self, files: dict[str, str], **more: Any) -> Ebusd3:
        return Ebusd3(self.model, files, FIXTURES_31, **more)

    async def _bridge(self, bus: Ebusd3) -> tuple[FakePublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=self.metadata, base_topic=BASE)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        return pub, engine, bridge

    def _set_byte6(self, bus: Ebusd3, key: str, text: str) -> None:
        values = list(bus.recorded[key])
        values[byte6(self.model, key)] = text
        bus.recorded[key] = tuple(values)

    # ---- the metadata ---------------------------------------------------------------------------------------

    def test_metadata_renames_byte6_of_the_status_only(self) -> None:
        """3.1 is accepted. `storagetemp` replaces `fluegastemp` at the same place in the five status messages, with
        no former name; every other `fluegastemp` (bc `Temperatures`, the fault histories) is unchanged. Of the
        messages of 3.0.2, only these five change; 3.1 adds those of the WTC-A automats and `fs1/SystemWeekday`."""
        self.assertTrue(accepts("3.1.0"))
        self.assertEqual(self.model.version, "3.1.0")
        old = Model.from_dict(self.raw_302)
        changed = sorted(k for k, m in self.raw_302["messages"].items() if self.raw["messages"].get(k) != m)
        self.assertEqual(changed, sorted(STATUS))
        added = set(self.raw["messages"]) - set(self.raw_302["messages"])
        self.assertEqual({k.split("/")[0] for k in added}, {"ga12", "ga315", "fs1"})
        for key in STATUS:
            names = [f.name for f in self.model.messages[key].fields]
            self.assertNotIn("fluegastemp", names)
            fld = self.model.messages[key].fields[byte6(self.model, key)]
            self.assertEqual((fld.type, fld.unit, fld.renamed_from), ("D1C", "°C", None))
            self.assertEqual(old.messages[key].fields[fld.index].name, "fluegastemp")
            self.assertEqual([f.name for f in old.messages[key].fields if f.index != fld.index],
                             [f.name for f in self.model.messages[key].fields if f.index != fld.index])
        flue = sorted(m.key for m in self.model.messages.values() if any(f.name == "fluegastemp" for f in m.fields))
        self.assertIn("bc1/Temperatures", flue)
        self.assertIn("bc2/Temperatures", flue)
        self.assertFalse(set(flue) & set(STATUS))
        self.assertEqual(len(flue), len([m for m in old.messages.values()
                                         if any(f.name == "fluegastemp" for f in m.fields)]) - len(STATUS))

    def test_half_degrees_and_none_sent(self) -> None:
        """D1C in half degrees: 48.5 stays 48.5, 48.0 is 48; `-` (0xff, no sensor) is null."""
        message = self.model.messages["ka/Status"]
        values = list(self._bus(REFERENCE).recorded["ka/Status"])
        for text, expected in (("48.5", 48.5), ("48.0", 48), ("-", None)):
            values[byte6(self.model, "ka/Status")] = text
            valid, decoded = decode_message(message, tuple(values))
            self.assertTrue(valid)
            self.assertEqual(decoded["storagetemp"], expected)
            self.assertNotIn("fluegastemp", decoded)

    def test_manager_status_still_read_from_an_older_broadcast(self) -> None:
        """`ka/Status` and `broadcast/KaStatus` still line up field by field (same rename on both): with an ebusd
        that knows no `ka/Status` (definitions 2.x), the manager's status is read from `broadcast/KaStatus`."""
        self.assertIn("broadcast/KaStatus", self.model.fallbacks(self.model.messages["ka/Status"]))

    # ---- what is published ----------------------------------------------------------------------------------

    async def test_status_of_the_manager_and_its_boilers(self) -> None:
        """`ka/state`: `Status`, `Boiler1Status` and `Boiler2Status` carry `storagetemp`, never `fluegastemp`; the
        flue gas of the boilers stays `fluegastemp` in `bc1/state` and `bc2/state`."""
        bus = self._bus(REFERENCE)
        self._set_byte6(bus, "ka/Status", "48.5")
        pub, _, bridge = await self._bridge(bus)
        await bridge.poll_pass()
        ka = pub.last(f"{BASE}/ka/state")
        self.assertEqual(ka["Status"]["storagetemp"], 48.5)
        for name in ("Boiler1Status", "Boiler2Status"):
            self.assertIsNone(ka[name]["storagetemp"])  # 0xff in the fixtures: no value sent
        for name in ("Status", "Boiler1Status", "Boiler2Status"):
            self.assertNotIn("fluegastemp", ka[name])
        for bc in ("bc1", "bc2"):
            self.assertIn("fluegastemp", pub.last(f"{BASE}/{bc}/state")["Temperatures"])

    async def test_status_of_a_boiler_alone_and_of_an_oil_boiler(self) -> None:
        """`broadcast/KaStatus` of a gas boiler alone, `ob/Status` of an oil boiler: `storagetemp` too."""
        for files, topic, name in (({"08": "08.w.bc1.SW1104"}, "broadcast/state", "KaStatus"),
                                   (OIL_ALONE, "ob/state", "Status")):
            with self.subTest(topic=topic):
                bus = self._bus(files)
                pub, _, bridge = await self._bridge(bus)
                await bridge.poll_pass()
                status = pub.last(f"{BASE}/{topic}")[name]
                self.assertIn("storagetemp", status)
                self.assertNotIn("fluegastemp", status)

    async def test_descriptor(self) -> None:
        """The descriptor builds and validates; the status fields it lists are those of the metadata."""
        bus = self._bus(REFERENCE)
        pub, _, bridge = await self._bridge(bus)
        await bridge.poll_pass()
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        for key in ("ka/Status", "ka/Boiler1Status", "ka/Boiler2Status"):
            fields = {f["name"]: f for f in document["parameters"][key]["fields"]}
            self.assertNotIn("fluegastemp", fields)
            name = key.split("/")[1]
            self.assertEqual((fields["storagetemp"]["key"], fields["storagetemp"]["type"], fields["storagetemp"]["unit"]),
                             (f"/{name}/storagetemp", "D1C", "°C"))
            self.assertEqual(fields["storagetemp"]["label"], STORAGE_LABEL)

    # ---- the retained state of an earlier run ---------------------------------------------------------------

    async def _restarted(self, bus: Ebusd3, retained: dict[str, Any]) -> tuple[FakePublisher, MqttBridge]:
        pub, _, bridge = await self._bridge(bus)
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        for circuit, state in retained.items():
            await bridge.handle_message(f"{BASE}/{circuit}/state", json.dumps(state))
        return pub, bridge

    async def test_retained_fluegastemp_is_not_a_former_name(self) -> None:
        """A state of a run on 3.0.x holds `fluegastemp`. It is no former name of `storagetemp` (no `renamed_from`):
        the retained state is not republished at the start. The bridge's own first state of the circuit replaces
        it whole, with `storagetemp` and without `fluegastemp`."""
        old = {"ka": {"Status": {"operatingphase": "BurnerOff", "fluegastemp": 96, "dhwtemp": 25.5},
                      "Boiler1Status": {"load": 25, "fluegastemp": None}},
               "broadcast": {"KaStatus": {"flame": "off", "fluegastemp": None}}}
        self.assertEqual(self.model.former_names("ka", old["ka"], ["ka", "bc1", "bc2"]), [])
        self.assertEqual(self.model.former_names("broadcast", old["broadcast"], ["bc1"]), [])
        bus = self._bus({"08": "08.w.bc1.SW1104", "15": "15.w.ka"})
        pub, bridge = await self._restarted(bus, {"ka": old["ka"]})
        self.assertEqual(pub.all(f"{BASE}/ka/state"), [])
        await bridge.poll_pass()
        ka = pub.last(f"{BASE}/ka/state")
        for name in ("Status", "Boiler1Status"):
            self.assertIn("storagetemp", ka[name])
            self.assertNotIn("fluegastemp", ka[name])

    async def test_retained_fluegastemp_of_a_boiler_alone_goes_with_its_first_state(self) -> None:
        """Same for `broadcast/KaStatus` of a gas boiler alone."""
        bus = self._bus({"08": "08.w.bc1.SW1104"})
        pub, bridge = await self._restarted(bus, {"broadcast": {"KaStatus": {"flame": "off", "fluegastemp": None}}})
        self.assertEqual(pub.all(f"{BASE}/broadcast/state"), [])
        await bridge.poll_pass()
        status = pub.last(f"{BASE}/broadcast/state")["KaStatus"]
        self.assertIn("storagetemp", status)
        self.assertNotIn("fluegastemp", status)

    async def test_retained_fluegastemp_of_a_device_that_does_not_answer_stays(self) -> None:
        """A manager whose reads fail keeps its retained state whole, `fluegastemp` included, as it keeps any key
        the metadata no longer gives: nothing replaces it."""
        known = {m.key for m in self.model.messages.values() if m.circuit != "ka"}
        bus = self._bus(REFERENCE, known=known)
        kept = {"Status": {"fluegastemp": 96}, "_updated": "2026-12-01T10:00:00+00:00"}
        pub, bridge = await self._restarted(bus, {"ka": kept})
        await bridge.poll_pass()
        self.assertEqual(pub.all(f"{BASE}/ka/state"), [])

    # ---- an ebusd still on the definitions 3.0.x -----------------------------------------------------------

    def test_compare_names_the_status_of_an_ebusd_on_3_0(self) -> None:
        """An ebusd on 3.0.x has the same message names, byte 6 as `fluegastemp` in whole degrees. The bridge reads
        by position, so it would publish that value as `storagetemp`; the comparison with what ebusd loaded tells
        the two apart (`differs`), while the same definition as the metadata's is no mismatch."""
        message = self.model.messages["ka/Status"]

        def loaded(byte6_name: str, byte6_type: str) -> dict[str, list[Definition]]:
            fields = []
            for f in message.fields:
                name, ftype = (byte6_name, byte6_type) if f.name == "storagetemp" else (f.name, f.type)
                values = "" if f.values is None else ";".join(
                    f"{raw}={n}" for raw, n in sorted(f.values.items(), key=lambda i: int(i[0])))
                if f.divisor is not None:
                    values = str(f.divisor)
                fields.append(FieldDefinition(name, "m", ftype, values, f.unit or ""))
            return {"ka": [Definition("u", "ka", "Status", "", tuple(fields))]}

        self.assertEqual([m for m in self.model.compare({"ka"}, loaded("storagetemp", "D1C")) if m.key == message.key],
                         [])
        mismatch = [m for m in self.model.compare({"ka"}, loaded("fluegastemp", "UCH")) if m.key == message.key]
        self.assertEqual([m.reason for m in mismatch], ["differs"])


if __name__ == "__main__":
    unittest.main()
