"""The bridge with the metadata of the definitions 4.4.0 (`data/metadata-4.4.0.json`, the release's
`weishaupt-metadata-4.4.0.json`, checked below against the sum of its `sha256sums-4.4.0.txt`): 1398 messages, 336 of
them hypotheses, and 57 alternate paths.

- `fs1/RoomSensorCorrection`, the correction of the room sensor of a remote control WCM-FB, is new, read only.
- Two hypotheses of the solar controller WRSol 2.40, whose records name a range of its RAM.

Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from test_definitions_4_2 import hypotheses
from test_definitions_4_3 import RAW_43, Definitions43Case
from weishaupt2mqtt.model import Model, accepts

METADATA_44 = Path(__file__).resolve().parent / "data" / "metadata-4.4.0.json"
RAW_44 = json.loads(METADATA_44.read_text(encoding="utf-8"))
SHA256 = "d837a0011d0840cb779760a1aa392d74acd48fdcbc8772e7b8779626b2e2084e"
CORRECTION = "fs1/RoomSensorCorrection"
HYPOTHESES = {"wrsol/CollectorPowerRaw", "wrsol/ErrorBits"}


class Definitions44(unittest.TestCase):
    def test_accepted_and_counted(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_44.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_44["definitions"]["version"], RAW_44["definitions"]["commit"]), ("4.4.0", "5b9cb79"))
        self.assertTrue(accepts("4.4.0"))
        self.assertEqual((len(RAW_44["messages"]), len(hypotheses(RAW_44)), len(RAW_44["alternates"])), (1398, 336, 57))
        self.assertEqual(set(RAW_44["messages"]) - set(RAW_43["messages"]), HYPOTHESES | {CORRECTION})
        self.assertFalse(set(RAW_43["messages"]) - set(RAW_44["messages"]))
        writes = [{k: m["write"] for k, m in raw["messages"].items() if m.get("write")} for raw in (RAW_43, RAW_44)]
        self.assertEqual(*writes)

    def test_the_hypotheses_only_with_the_experimental_reads(self) -> None:
        self.assertIn(CORRECTION, Model.from_dict(RAW_44).messages)
        self.assertFalse(HYPOTHESES & set(Model.from_dict(RAW_44).messages))
        self.assertLessEqual(HYPOTHESES, set(Model.from_dict(RAW_44, experimental=True).messages))


del Definitions43Case  # its helpers only; not run a second time here


if __name__ == "__main__":
    unittest.main()
