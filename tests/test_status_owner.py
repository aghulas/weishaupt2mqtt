"""Which device is there, and who decodes the status broadcast from f1 (definitions 3.1, companion contract).

- A device is present only when ebusd loaded the file of its circuit at its address. At 08 ebusd loads upstream's
  `08..hc` for an automat software the definitions have no file of: no Weishaupt device is there then.
- `ka/Status`, `ob/Status`, `ga12/Status` and `ga315/Status` take the same telegram; ebusd keeps one, and
  `broadcast/KaStatus` gets it only when none is loaded. With a system manager and a WTC-A (12.00, 03.15) or a
  WTC-OB on one bus, ebusd refuses `ka/Status` and decodes the manager's status as the automat's message, with the
  boiler's meaning: no installation of that kind is on record. The bridge then reads neither, describes neither,
  and takes them out of the states an earlier run left retained.

Metadata and fixtures of the release candidate 3.1.0 rc3, for these tests only."""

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

import jsonschema  # noqa: E402

from test_bridge import FakePublisher  # noqa: E402
from test_definitions_3 import SCHEMA, Ebusd3  # noqa: E402
from test_definitions_3_1 import FIXTURES_31, METADATA_31  # noqa: E402
from test_oil_boiler import REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import Model, loaded_circuits  # noqa: E402

BASE = "weishaupt"
BOILERS_AT_08 = {"bc1", "ob", "ga12", "ga315"}
# The manager's installation of the fixtures, with another automat at 08 in place of the WTC-GB `bc1`.
MANAGER_WITH = {name: {**{a: f for a, f in REFERENCE.items() if a not in ("08", "18")}, "08": file}
                for name, file in (("ga12", "08.w.ga12.SW1200"), ("ga315", "08.w.ga315.SW0315"),
                                   ("ob", "08.w.ob.HW5103"))}
UPSTREAM_HC = {**{a: f for a, f in REFERENCE.items() if a not in ("08", "18")}, "08": "08..hc"}


class StatusOwnerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.model = Model.load(METADATA_31)

    async def _bridge(self, files: dict[str, str], retained: dict[str, Any] | None = None
                      ) -> tuple[Ebusd3, FakePublisher, WeishauptEngine, MqttBridge]:
        bus = Ebusd3(self.model, files, FIXTURES_31)
        config = Config(metadata_path=METADATA_31, base_topic=BASE)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = FakePublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        for circuit, state in (retained or {}).items():
            await bridge.handle_message(f"{BASE}/{circuit}/state", json.dumps(state))
        await bridge.poll_pass()
        return bus, pub, engine, bridge

    def _descriptor(self, pub: FakePublisher) -> dict[str, Any]:
        document = pub.last(f"{BASE}/bridge/descriptor")
        jsonschema.validate(document, json.loads(SCHEMA.read_text(encoding="utf-8")))
        return document

    # ---- whether a device is there --------------------------------------------------------------------------

    def test_present_only_where_its_file_is_loaded(self) -> None:
        """At 08: the device of the file ebusd loaded, none for `hc`, every candidate while no file is named yet."""
        slaves = {"08", "15", "50"}
        boilers = {"boiler1", "oil-boiler", "gas-boiler-a"}
        for files, expected in (((), boilers),
                                (("kromschroeder/08.w.ga315.SW0315.csv",), {"gas-boiler-a"}),
                                (("kromschroeder/08.w.bc1.SW1104.csv",), {"boiler1"}),
                                (("wolf/08..hc.csv",), set())):
            with self.subTest(files=files):
                loaded = loaded_circuits({"08": files, "15": ("kromschroeder/15.w.ka.csv",)})
                present = set(self.model.present_devices(slaves, loaded))
                self.assertEqual(present & boilers, expected)
                self.assertIn("manager", present)
        # a file not of the metadata at an address the metadata has: nothing of the metadata there
        loaded = loaded_circuits({"15": ("wolf/15..hc.csv",)})
        self.assertEqual(self.model.present_devices({"15"}, loaded), {})

    async def test_upstream_hc_at_08_is_no_weishaupt_device(self) -> None:
        """ebusd loaded `08..hc`: no boiler circuit is present nor waited for, nothing of 08 is read or described,
        and `broadcast/KaStatus` is no longer taken over by a boiler (the manager's `ka/Status` is read)."""
        bus, pub, engine, _ = await self._bridge(UPSTREAM_HC)
        self.assertFalse(BOILERS_AT_08 & set(engine.present_circuits))
        self.assertFalse(BOILERS_AT_08 & set(engine.waiting_circuits))
        self.assertFalse([r for r in bus.reads if r.split("/")[0] in BOILERS_AT_08 | {"hc"}])
        devices = {d["id"] for d in self._descriptor(pub)["devices"]}
        self.assertFalse(devices & {"boiler1", "oil-boiler", "gas-boiler-a"})
        self.assertIn("Status", pub.last(f"{BASE}/ka/state"))

    # ---- who decodes the status broadcast -------------------------------------------------------------------

    async def test_manager_with_wtc_gb_reads_ka_status(self) -> None:
        """System manager and WTC-GB: `ka/Status` is the manager's state; `KaStatus` is not read."""
        bus, pub, _, _ = await self._bridge(REFERENCE)
        self.assertIn("Status", pub.last(f"{BASE}/ka/state"))
        self.assertNotIn("broadcast/KaStatus", bus.reads)
        self.assertIn("ka/Status", self._descriptor(pub)["parameters"])

    async def test_manager_with_an_automat_of_its_own_status(self) -> None:
        """System manager and a WTC-A or WTC-OB: ebusd decodes the manager's status as the automat's `Status`, with
        the boiler's meaning, and has no `ka/Status`. Neither is read nor described, `KaStatus` neither; the
        manager's other values are; the automat's regulation has no measured value from that status. The retained
        `Status` of `ka` and of the automat, and `KaStatus`, of an earlier run are taken out."""
        updated = "2026-12-01T10:00:00+00:00"
        for circuit, files in MANAGER_WITH.items():
            with self.subTest(circuit=circuit), self.assertLogs("weishaupt2mqtt.engine", "WARNING") as logs:
                bus, pub, engine, _ = await self._bridge(files, retained={
                    "ka": {"Status": {"decoupletemp": 40.0}, "OutsideTemp": 9.0, "_updated": updated},
                    circuit: {"Status": {"supplytemp": 40.0}, "_updated": updated},
                    "broadcast": {"KaStatus": {"flame": "off"}, "_updated": updated}})
                self.assertIn(circuit, engine.present_circuits)
                self.assertTrue(any("not established" in line for line in logs.output))
                for key in ("ka/Status", f"{circuit}/Status", "broadcast/KaStatus"):
                    self.assertNotIn(key, bus.reads)
                self.assertNotIn("Status", pub.last(f"{BASE}/ka/state"))
                self.assertIn("OutsideTemp", pub.last(f"{BASE}/ka/state"))
                for topic in (f"{BASE}/{circuit}/state", f"{BASE}/ka/state"):
                    self.assertTrue(all("Status" not in state for state in pub.all(topic)), topic)
                self.assertTrue(all("KaStatus" not in state for state in pub.all(f"{BASE}/broadcast/state")))
                document = self._descriptor(pub)
                for key in ("ka/Status", f"{circuit}/Status", "broadcast/KaStatus"):
                    self.assertNotIn(key, document["parameters"])
                cascade = next(r for r in document["regulations"] if r["id"] == "cascade")
                self.assertNotIn("ka/Status", json.dumps(cascade))
                boiler = next(r for r in document["regulations"] if r["device"] in ("gas-boiler-a", "oil-boiler"))
                self.assertNotIn(f"{circuit}/Status", json.dumps(boiler))

    async def test_automat_alone_reads_its_own_status(self) -> None:
        """Without a manager the automat's `Status` is its own state, read and described."""
        for circuit, file in (("ga315", "08.w.ga315.SW0315"), ("ob", "08.w.ob.HW5103")):
            with self.subTest(circuit=circuit):
                bus, pub, _, _ = await self._bridge({"08": file})
                self.assertIn("Status", pub.last(f"{BASE}/{circuit}/state"))
                self.assertIn(f"{circuit}/Status", self._descriptor(pub)["parameters"])
                self.assertNotIn("broadcast/KaStatus", bus.reads)


if __name__ == "__main__":
    unittest.main()
