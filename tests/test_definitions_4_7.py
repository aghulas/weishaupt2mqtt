"""The bridge with the metadata of the definitions 4.7.0 (`data/metadata-4.7.0.json`, checked below against the sum of
the release's `sha256sums-4.7.0.txt`).

- New circuits, read only: `fs5` to `fs8` (heating circuits 5 to 8, at `3c`, `7c`, `fc` and `24`), `bc5` (boiler 5, at
  `f8`), and the automats of the WTC-A and the WTC-OB at the places 2 to 5 of a cascade (`ga12_2`, `ga315_2`, `ob_2`
  and on). Where a heating module answers at a room unit's address, only the messages of `MODULE_ANSWERS` are read.
- `ka/Boiler3…`, `ka/Boiler4…` and the `PowerDemand` of `ga12`, `ga315` and `ob` are held by ebusd only with another
  automat on the bus: without it they are not described.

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
from test_definitions_4_6 import RAW_46
from test_descriptor import level_problems
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import Definition, EbusdNotFound
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import MODULE_ANSWERS, NEEDS_DEVICE_AT, Model, accepts

METADATA_47 = Path(__file__).resolve().parent / "data" / "metadata-4.7.0.json"
RAW_47 = json.loads(METADATA_47.read_text(encoding="utf-8"))
SHA256 = "6b4c5f9c05d02c0cc35656a41f75f5a58789a9fd5cead480c01e3e83f20aa563"
COMMIT = "01d93e7"
ROOMS = {"fs5": "3c", "fs6": "7c", "fs7": "fc", "fs8": "24"}
NEW_CIRCUITS = {"bc5", *ROOMS, *(f"{a}_{n}" for a in ("ga12", "ga315", "ob") for n in range(2, 6))}
# a WTC-GB, a WTC-OB, a WTC-A and the fifth boiler, a room unit at 3c, a heating module at 7c
CASCADE = {"08": "08.w.bc1.SW1104", "18": "18.w.ob_2.HW5103", "38": "38.w.ga12_3.SW1200", "f8": "f8.w.bc5.SW1104",
           "15": "15.w.ka", "50": "50.w.em1", "35": "35.w.fs1", "3c": "3c.w.fs5", "7c": "7c.w.fs6"}


class Ebusd47(Ebusd40):
    """A heating module answers at the addresses of `modules`; the lines of `NEEDS_DEVICE_AT` are held only with the
    automat they need. Every message has an answer, the first value of a list, else 0."""

    modules: tuple[str, ...] = ("fs6",)

    def __init__(self, raw: dict, files: dict[str, str], levels: frozenset[str]) -> None:
        super().__init__(raw, files, levels)
        self.files_here = files
        for key, message in self.full.messages.items():
            self.recorded.setdefault(key, tuple(
                fld.values[min(fld.values, key=int)] if fld.values and fld.shown else "0" for fld in message.fields))

    def _held(self, circuit: str, name: str) -> bool:
        if circuit in self.modules and name not in MODULE_ANSWERS[circuit]:
            return False
        return NEEDS_DEVICE_AT.get(f"{circuit}/{name}", "15") in self.files_here

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        return [d for d in await super().definitions(circuit, write) if self._held(circuit, d.name)]

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if not self._held(circuit, name):
            raise EbusdNotFound("element not found")
        return await super().read(circuit, name, max_age)


class Definitions47(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _start(self, files: dict[str, str], **more: object) -> tuple[RawPublisher, WeishauptEngine]:
        config = Config(metadata_path=METADATA_47, base_topic=BASE, **more)  # type: ignore[arg-type]
        engine = WeishauptEngine(config, client=Ebusd47(RAW_47, files, INSTALL))  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine

    def test_accepted_and_counted(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_47.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_47["definitions"]["version"], RAW_47["definitions"]["commit"]), ("4.7.0", COMMIT))
        self.assertTrue(accepts("4.7.0"))

    def test_no_write_is_added(self) -> None:
        writes = [{k: m["write"] for k, m in raw["messages"].items() if m.get("write")} for raw in (RAW_46, RAW_47)]
        self.assertEqual(*writes)
        circuits = {m["circuit"] for m in RAW_47["messages"].values()}
        self.assertLessEqual(NEW_CIRCUITS, circuits)
        self.assertFalse([k for k, m in RAW_47["messages"].items() if m["circuit"] in NEW_CIRCUITS and m.get("write")])

    def test_the_messages_that_need_another_device_are_public(self) -> None:
        self.assertLessEqual(set(NEEDS_DEVICE_AT), set(Model.from_dict(RAW_47).messages))
        self.assertFalse(set(NEEDS_DEVICE_AT) & hypotheses(RAW_47))

    async def test_a_cascade_of_several_automats(self) -> None:
        pub, engine = await self._start(CASCADE)
        self.assertLessEqual({"bc1", "ob_2", "ga12_3", "bc5", "fs5", "fs6"}, set(engine.present_circuits))
        self.assertEqual(engine.bridge_info()["module_circuits"], ["fs6"])
        self.assertIn("SupplyTemp", pub.last(f"{BASE}/ob_2/state"))
        self.assertIn("RoomTemp", pub.last(f"{BASE}/fs5/state"))
        self.assertIn("Boiler3Status", pub.last(f"{BASE}/ka/state"))
        self.assertLessEqual({k.split("/")[1] for k in pub.metadata(BASE)["messages"] if k.startswith("fs6/")},
                             MODULE_ANSWERS["fs6"])
        document = pub.last(f"{BASE}/bridge/descriptor")
        problems = level_problems(document)
        self.assertEqual((problems[1], problems[2]), ([], []))
        regulations = {r["id"]: r for r in document["regulations"]}
        self.assertEqual(len(regulations), len(document["regulations"]))
        self.assertEqual({r["device"] for i, r in regulations.items() if i.startswith("boiler_")},
                         {"boiler1", "oil-boiler-2", "gas-boiler-a-3", "boiler5"})
        self.assertEqual(regulations["boiler_2"]["loop"]["measured"], "ob_2/SupplyTemp")
        self.assertEqual(regulations["boiler_3"]["loop"]["measured"],
                         {"parameter": "ka/Boiler3Status", "field": "supplytemp"})
        self.assertLessEqual({"ob_2/SupplyTemp", "bc5/SupplyTemp", "ka/Boiler3Status"},
                             {w for w in regulations["cascade"]["watch"] if isinstance(w, str)})
        self.assertNotIn("ka/Boiler4Status", document["parameters"])
        self.assertIn("ob_2/faults", {b["id"].replace("oil-boiler-2", "ob_2") for b in document["faults"]})

    async def test_two_boilers_have_no_third(self) -> None:
        pub, engine = await self._start(REFERENCE)
        for name in ("Boiler3Status", "Boiler3Power", "Boiler4Status", "Boiler4Power"):
            self.assertNotIn(name, pub.last(f"{BASE}/ka/state"))
            self.assertNotIn(f"ka/{name}", pub.metadata(BASE)["messages"])
            self.assertNotIn(f"ka/{name}", pub.last(f"{BASE}/bridge/descriptor")["parameters"])
        self.assertIn("Boiler2Status", pub.last(f"{BASE}/ka/state"))
        self.assertEqual(engine.module_circuits, [])

    async def test_nothing_is_written_to_a_new_circuit(self) -> None:
        """With every write switched on, a write to each value of the new circuits is refused before the bus."""
        _, engine = await self._start(CASCADE, writes_enabled=True, installer_writes_enabled=True)
        self.assertFalse([key for key in engine.specs if key.split("/")[0] in NEW_CIRCUITS])
        self.assertFalse([key for key in engine.programs if key.split("/")[0] in NEW_CIRCUITS])
        settings = [m for m in engine.model.messages.values() if m.circuit in NEW_CIRCUITS and m.kind == "setting"
                    and m.circuit in engine.present_circuits]
        self.assertTrue(settings)
        for message in settings:
            answer = await engine.write_setting(message.circuit, message.name, 1, topic_level="installer", confirm=True)
            self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_only"), message.key)


if __name__ == "__main__":
    unittest.main()
