"""The bridge with the metadata of the definitions 4.5.0 (`data/metadata-4.5.0.json`, the release's
`weishaupt-metadata-4.5.0.json`, checked below against the sum of its `sha256sums-4.5.0.txt`): 1570 messages, 340 of
them hypotheses, and 57 alternate paths.

- `fs4`, heating circuit 4 at the room-unit address `1c`, is new, read only. Where a heating module answers there,
  ebusd holds only the messages of `MODULE_ANSWERS`: the bridge reads, publishes and describes no other.
- `wrsol/CollectorPower` is public in the file of the WRSol 2.40 too; the hypothesis `CollectorPowerRaw` is gone.

Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import INSTALL, Ebusd40
from test_definitions_4_2 import hypotheses
from test_definitions_4_4 import RAW_44
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import Definition, EbusdNotFound
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import MODULE_ANSWERS, Model, accepts

METADATA_45 = Path(__file__).resolve().parent / "data" / "metadata-4.5.0.json"
RAW_45 = json.loads(METADATA_45.read_text(encoding="utf-8"))
SHA256 = "78c46e62d607d220ac4e79f85499db42457c36a8df2a9e574794efda1f43eed4"
FILES = {**REFERENCE, "1c": "1c.w.fs4"}
MODULE = {f"fs4/{name}" for name in MODULE_ANSWERS["fs4"]}


class Module45(Ebusd40):
    """A module at 1c: ebusd lists and reads of `fs4` only what the module has."""

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        return [d for d in await super().definitions(circuit, write)
                if circuit != "fs4" or d.name in MODULE_ANSWERS["fs4"]]

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if circuit == "fs4" and name not in MODULE_ANSWERS["fs4"]:
            raise EbusdNotFound("element not found")
        return await super().read(circuit, name, max_age)


class Definitions45(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _start(self, ebusd: Ebusd40) -> tuple[RawPublisher, WeishauptEngine]:
        config = Config(metadata_path=METADATA_45, base_topic=BASE)
        engine = WeishauptEngine(config, client=ebusd)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine

    def test_accepted_and_counted(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_45.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_45["definitions"]["version"], RAW_45["definitions"]["commit"]), ("4.5.0", "00c59a4"))
        self.assertTrue(accepts("4.5.0"))
        self.assertEqual((len(RAW_45["messages"]), len(hypotheses(RAW_45)), len(RAW_45["alternates"])), (1570, 340, 57))
        added = set(RAW_45["messages"]) - set(RAW_44["messages"])
        self.assertEqual({key.split("/")[0] for key in added}, {"fs4"})
        self.assertEqual(set(RAW_44["messages"]) - set(RAW_45["messages"]), {"wrsol/CollectorPowerRaw"})
        writes = [{k: m["write"] for k, m in raw["messages"].items() if m.get("write")} for raw in (RAW_44, RAW_45)]
        self.assertEqual(*writes)
        self.assertLessEqual(MODULE, added)
        self.assertNotIn("subset_files", RAW_45)
        model = Model.from_dict(RAW_45)
        self.assertIn("wrsol/CollectorPower", model.messages)
        self.assertNotIn("wrsol/CollectorPower", model.hypotheses)

    async def test_a_module_at_1c(self) -> None:
        pub, engine = await self._start(Module45(RAW_45, FILES, INSTALL))
        self.assertIn("fs4", engine.present_circuits)
        self.assertEqual(engine.module_circuits, ["fs4"])
        self.assertEqual(engine.bridge_info()["module_circuits"], ["fs4"])
        self.assertEqual({k for k in engine.model.messages if k.startswith("fs4/")}, MODULE)
        metadata = pub.metadata(BASE)
        self.assertEqual({k for k in metadata["messages"] if k.startswith("fs4/")}, MODULE)
        self.assertFalse([g for g in metadata["groups"] if g["circuit"] == "fs4"])
        descriptor = pub.last(f"{BASE}/bridge/descriptor")
        self.assertEqual({k for k in descriptor["parameters"] if k.startswith("fs4/")} - MODULE, set())
        self.assertFalse([p for p in descriptor["programs"] if p["id"].startswith("fs4/")])
        self.assertEqual(await engine.poll_programs(["fs4"]), [])
        # only the clearing of what a room unit there may have left (0.6.9)
        self.assertFalse([topic for topic, payload, _ in pub.messages
                          if topic.startswith(f"{BASE}/fs4/program/") and payload])
        # the room units of the other circuits are as before
        self.assertIn("fs1/RoomTemp", engine.model.messages)

    async def test_a_room_unit_at_1c(self) -> None:
        pub, engine = await self._start(Ebusd40(RAW_45, FILES, INSTALL))
        self.assertIn("fs4", engine.present_circuits)
        self.assertEqual(engine.module_circuits, [])
        self.assertIn("fs4/RoomTemp", engine.model.messages)
        self.assertIn("fs4/heating1", engine.model.groups)
        self.assertIn("fs4/RoomTemp", pub.metadata(BASE)["messages"])


if __name__ == "__main__":
    unittest.main()
