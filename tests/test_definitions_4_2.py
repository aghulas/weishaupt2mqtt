"""The bridge with the metadata of the definitions 4.2.0 (`data/metadata-4.2.0.json`, the release's
`weishaupt-metadata-4.2.0.json`, checked below against the sum of its `sha256sums-4.2.0.txt`): 1379 messages, 334 of
them hypotheses, and 57 alternate paths.

- 42 hypotheses of 4.1.0 are ordinary read-only messages: read and published without the experimental reads, no longer
  named in `_experimental`, never written.
- The three grouped register reads of the oil automat (h436 to h438) are alternates: left alone, as the others.

Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import BOTH, INSTALL, Ebusd40
from test_definitions_4_1 import RAW_41, Alternates41Case
from test_oil_boiler import REFERENCE
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import HYPOTHESIS_LEVEL, Model, accepts

HERE = Path(__file__).resolve().parent
METADATA_42 = HERE / "data" / "metadata-4.2.0.json"
RAW_42 = json.loads(METADATA_42.read_text(encoding="utf-8"))
SHA256 = "762decb4a4d285e4696b8f08076b3abc97427bc633b762ef4bfa4afbca47168c"
PAIRS = {"ob/BurnerStartsPair", "ob/BurnerHoursPair", "ob/OilConsumptionPair"}


def hypotheses(raw: dict) -> set[str]:
    return {k for k, m in raw["messages"].items() if m.get("level") == HYPOTHESIS_LEVEL}


PROMOTED = hypotheses(RAW_41) - hypotheses(RAW_42) - PAIRS


class Ebusd42(Ebusd40):
    """Ebusd40 with an answer for the messages 4.2.0 made public too (the first value of a list, else 0): the recorded
    fixtures it answers from are those of 3.9.0."""

    def __init__(self, raw: dict[str, Any], files: dict[str, str], levels: frozenset[str]) -> None:
        super().__init__(raw, files, levels)
        for key in PROMOTED & set(self.full.messages):
            self.recorded[key] = tuple(fld.values[min(fld.values, key=int)] if fld.values and fld.shown else "0"
                                       for fld in self.full.messages[key].fields)


class Definitions42Case(Alternates41Case):
    """The cases of 4.1.0 are inherited with the metadata 4.2.0: its alternates change nothing published either."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.raw41 = RAW_42
        cls.bare = {key: value for key, value in RAW_42.items() if key != "alternates"}

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch("test_definitions_4_1.Ebusd40", Ebusd42)  # the bus `_run` starts the bridge on
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_accepted_and_counted(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_42.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_42["definitions"]["version"], RAW_42["definitions"]["commit"]), ("4.2.0", "4cb9275"))
        self.assertTrue(accepts("4.2.0"))
        self.assertEqual((len(RAW_42["messages"]), len(hypotheses(RAW_42)), len(RAW_42["alternates"])), (1379, 334, 57))
        self.assertLessEqual(PAIRS, set(RAW_42["alternates"]))
        self.assertEqual(len(PROMOTED), 42)
        # nothing removed but the three pairs; what 4.1.0 lets write is unchanged
        self.assertEqual(set(RAW_41["messages"]) - set(RAW_42["messages"]), PAIRS)
        writes = [{k: m["write"] for k, m in raw["messages"].items() if m.get("write")} for raw in (RAW_41, RAW_42)]
        self.assertEqual(*writes)

    async def test_former_hypotheses_are_published_without_the_experimental_reads(self) -> None:
        pub, engine = await self._run(RAW_42, INSTALL)
        here = {key for key in PROMOTED if key.split("/")[0] in engine.present_circuits}
        self.assertEqual(here, PROMOTED)  # all on the reference installation
        parameters = pub.last(f"{BASE}/bridge/descriptor")["parameters"]
        metadata = pub.metadata(BASE)["messages"]
        for key in sorted(PROMOTED):
            with self.subTest(key=key):
                circuit, name = key.split("/")
                state = pub.last(f"{BASE}/{circuit}/state")
                self.assertIn(name, state)
                self.assertNotIn("_experimental", state)
                self.assertNotIn("write", parameters[key])
                self.assertNotIn("experimental", parameters[key])
                self.assertEqual(metadata[key]["mqtt_level"], "readonly")
                result = await engine.write_setting(circuit, name, 1, topic_level="installer", confirm=True)
                self.assertEqual(result["status"], "refused")

    def test_a_state_without_a_polling_class_is_read_as_a_live_value(self) -> None:
        """`poll` null on a state (up to 0.6.0 never read): the outputs of the system manager, the pump and the H1
        release of the modules, the pump and the fault of the oil boiler."""
        messages = Model.from_dict(RAW_42).messages
        states = {k for k, m in messages.items() if m.kind == "state" and m.poll is None and m.read and not m.passive}
        self.assertEqual({messages[k].reading_class for k in states}, {"cyclic"})
        self.assertLessEqual({"ka/OutputMFA1State", "ka/OutputVAState", "em2/ScreedDryingDay", "em2/MixerPump",
                              "em2/H1Status", "ob/PumpStatus", "ob/ErrorStatus"}, states)
        self.assertFalse([k for k, m in messages.items() if m.read and m.reading_class is None])

    async def test_an_ebusd_still_on_4_1_does_not_stop_the_poll(self) -> None:
        """An external ebusd with the files of 4.1.0 hides them (level not granted): the rest is read as before."""
        path = self.tmp / "metadata.json"
        path.write_text(json.dumps(RAW_42), encoding="utf-8")
        config = Config(metadata_path=path, base_topic=BASE)
        engine = WeishauptEngine(config, client=Ebusd42(RAW_41, REFERENCE, INSTALL))  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        state = pub.last(f"{BASE}/ka/state")
        self.assertIn("BlockingTime", state)
        self.assertNotIn("OutputVAState", state)

    async def test_experimental_reads_name_the_remaining_ones_only(self) -> None:
        pub, engine = await self._run(RAW_42, BOTH, experimental_reads=True)
        for circuit in engine.present_circuits:
            state = json.loads(pub.retained.get(f"{BASE}/{circuit}/state") or "{}")
            named = {f"{circuit}/{name}" for name in state.get("_experimental", [])}
            self.assertLessEqual(named, hypotheses(RAW_42), circuit)
        self.assertIn("ChargingPump", pub.last(f"{BASE}/em2/state")["_experimental"])


del Alternates41Case  # inherited above; not run a second time here


if __name__ == "__main__":
    unittest.main()
