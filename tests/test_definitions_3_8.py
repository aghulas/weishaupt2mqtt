"""The bridge with the metadata of the definitions 3.8 (3.8.0, `data/metadata-3.8.0.json` and
`data/fixtures-3.8.0.json`, checked against the release's `sha256sums-3.8.0.txt`).

- The WRSol's solar pump speed, `wrsol/CollectorPumpSpeed` (%, read only), in both WRSol files.
- The oil automat WTC-OB has a warning and fault list of its own, `wtc-ob-faults` (scheme `wtc-ob`), named by the
  `number` of its fault history: the oil boiler's fault block carries that catalogue, never the gas boilers' one.

Compatible with 3.7.0: nothing is renamed, removed or moved. Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import jsonschema  # noqa: E402

from test_definitions_3 import SCHEMA  # noqa: E402
from test_definitions_3_7 import BASE, WRSOL_37, Ebusd37  # noqa: E402
from test_definitions_3_3 import RawPublisher  # noqa: E402
from test_oil_boiler import OIL_ALONE, _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model  # noqa: E402

METADATA_38 = HERE / "data" / "metadata-3.8.0.json"
FIXTURES_38 = HERE / "data" / "fixtures-3.8.0.json"
# from the release's sha256sums-3.8.0.txt
SHA256 = {METADATA_38: "007d247456c9d00d101f248b473cfc8d0eb588fd5717b3bcb8ab29d5f7736afd",
          FIXTURES_38: "3a219454ac35ac4c1226243fd2a74829c2f1954da5a0c67eb4de15816a923703"}


class Definitions38Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_38.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _bridge(self, files: dict[str, str]) -> RawPublisher:
        config = Config(metadata_path=METADATA_38, base_topic=BASE)
        model = Model.from_dict(self.raw)
        bus = Ebusd37(model, files, FIXTURES_38)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub

    def test_files_of_the_release(self) -> None:
        for path, digest in SHA256.items():
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest, path.name)
        self.assertEqual(self.raw["definitions"]["version"], "3.8.0")

    def test_the_oil_list(self) -> None:
        listed = self.raw["vendor_code_lists"]["wtc-ob-faults"]
        self.assertEqual((listed["scheme"], listed["status"], len(listed["entries"])), ("wtc-ob", "accepted", 55))
        self.assertIn("wtc-ob", self.raw["vendor_schemes"])

    async def test_the_oil_boiler_has_its_own_catalogue(self) -> None:
        pub = await self._bridge(OIL_ALONE)
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        block = next(b for b in document["faults"] if b["id"] == "oil-boiler/faults")
        catalogue = {entry["code"]: entry["label"] for entry in block["catalogue"]}
        self.assertEqual(catalogue["F30"]["en"], "Flow sensor fault")  # the flow sensor on the oil automat
        self.assertEqual(catalogue["W35"]["en"], "Hot-water draw-off sensor fault (B12)")
        self.assertNotIn("catalogue_ref", block)  # not the gas boilers' list
        self.assertNotIn("fault_catalogues", document)

    async def test_the_solar_pump_speed(self) -> None:
        pub = await self._bridge(WRSOL_37)
        state = pub.last(f"{BASE}/wrsol/state")
        self.assertIn("CollectorPumpSpeed", state)
        self.assertIsInstance(state["CollectorPumpSpeed"], (int, float))
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
