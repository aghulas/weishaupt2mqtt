"""The bridge with the metadata of the definitions 4.9.0 (`data/metadata-4.9.0.json`, checked below against the sum of
the release's `sha256sums-4.9.0.txt`).

- 97 settings more can be written: `test_settings_4_9` writes each of them.
- Eleven settings of `fs2` are kept by `fs1` (`shared_with`).
- `ka/InputH1Function` has other entries.

`data/write-lines-4.9.0.csv` holds the write line of every setting, as the ebusd of the image (v26.1-weishaupt.2) lists them
(`find -f -w`) with the files of the release and the level `install`. Nothing goes to a bus."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_definitions_3_3 import RawPublisher
from test_definitions_3_7 import BASE
from test_definitions_4_0 import INSTALL
from test_definitions_4_2 import hypotheses
from test_definitions_4_8 import RAW_48, Ebusd48, write_lines
from test_oil_boiler import REFERENCE, _no_pause
from weishaupt2mqtt.bridge import MqttBridge
from weishaupt2mqtt.config import Config
from weishaupt2mqtt.ebusd import Definition, parse_definitions
from weishaupt2mqtt.engine import WeishauptEngine
from weishaupt2mqtt.model import Model, accepts
from weishaupt2mqtt.writes import WCRC_MARKER, write_specs

METADATA_49 = Path(__file__).resolve().parent / "data" / "metadata-4.9.0.json"
RAW_49 = json.loads(METADATA_49.read_text(encoding="utf-8"))
SHA256 = "7f62ca0ce6cfca2043d8e8f5185e73bf506f69c8b276e62d96705945bf706c8d"
COMMIT = "0107c47"
# <circuit>/<name> -> the write line of the setting, as ebusd lists it
LINES = {"/".join(line.split(",")[1:3]): line for line in
         (METADATA_49.parent / "write-lines-4.9.0.csv").read_text(encoding="utf-8").splitlines()}
# what the room unit of circuits 1 and 2 keeps once, from 4.9.0
SHARED = ("LegionellaSolar", "CircWithLegionella", "DHWLegionellaDay", "LegionellaCirculationTime", "LegionellaSetpoint",
          "SummerTimeStartDay", "SummerTimeStartMonth", "SummerTimeEndDay", "SummerTimeEndMonth", "WTCDelay", "InputH1Function")
# settings whose description warns of what a write does, and a part of the warning
WARNINGS = {
    **{f"fs{n}/HeatingCircuitType": "check both afterwards" for n in (1, 2, 3)},
    **{f"fs{n}/InputH1Function": "a change acts within seconds" for n in (1, 3)},
    **{f"ka/Output{name}Function": "must match what is connected" for name in ("MFA1", "MFA2", "VA")},
    "ka/InputH1Function": "on a first WCM-KA 2 is the system standby",
    "ka/OperatingMode": "stops the heating of all circuits",
}


def loaded(lines: dict[str, str] | None = None) -> dict[str, list[Definition]]:
    """The write lines by circuit, as ebusd lists them."""
    out: dict[str, list[Definition]] = {}
    for definition in parse_definitions("\n".join((LINES if lines is None else lines).values())):
        out.setdefault(definition.circuit, []).append(definition)
    return out


def writable(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {key: message["write"] for key, message in raw["messages"].items() if message.get("write")}


ADDED = set(writable(RAW_49)) - set(writable(RAW_48))


class Release(unittest.TestCase):
    def setUp(self) -> None:
        self.model = Model.from_dict(RAW_49)
        self.specs, self.refused, _ = write_specs(self.model, loaded())

    def test_accepted_and_compared_with_4_8_0(self) -> None:
        self.assertEqual(hashlib.sha256(METADATA_49.read_bytes()).hexdigest(), SHA256)
        self.assertEqual((RAW_49["definitions"]["version"], RAW_49["definitions"]["commit"]), ("4.9.0", COMMIT))
        self.assertTrue(accepts("4.9.0"))
        before, now = RAW_48["messages"], RAW_49["messages"]
        self.assertEqual(set(before) - hypotheses(RAW_48), set(now) - hypotheses(RAW_49))  # nothing public comes or goes
        former = writable(RAW_48)
        self.assertEqual({key: writable(RAW_49).get(key) for key in former}, former)
        self.assertEqual(len(ADDED), 97)
        for key in set(before) & set(now):  # what a state is read with
            fields = [[(f["name"], f["type"], f.get("divisor"), f.get("skip")) for f in raw[key]["fields"]]
                      for raw in (before, now)]
            self.assertEqual(*fields, key)
        lists = {key for key in set(before) & set(now)
                 if [f.get("values") for f in before[key]["fields"]] != [f.get("values") for f in now[key]["fields"]]}
        self.assertEqual(lists, {"ka/InputH1Function"})
        self.assertEqual({key for key, m in now.items() if m.get("shared_with") != before.get(key, m).get("shared_with")},
                         {f"fs2/{name}" for name in SHARED})

    def test_every_setting_is_taken_with_the_line_of_the_release(self) -> None:
        self.assertEqual((len(LINES), set(LINES)), (184, set(self.specs)))
        self.assertEqual([r for r in self.refused if r.exposed], [])
        self.assertLessEqual(ADDED, set(self.specs))
        self.assertEqual(sum(spec.installer for spec in self.specs.values()), 128)
        self.assertEqual({key for key, spec in self.specs.items() if spec.installer},
                         {key for key, write in writable(RAW_49).items() if write.get("level") == "install"} & set(LINES))

    def test_what_could_be_written_before_is_written_with_the_same_bytes(self) -> None:
        old, _, _ = write_specs(Model.from_dict(RAW_48), write_lines(RAW_48))
        self.assertEqual(len(old), 87)
        for key, spec in old.items():
            now = self.specs[key]
            self.assertEqual((spec.minimum, spec.maximum, spec.step, spec.values, spec.installer),
                             (now.minimum, now.maximum, now.step, now.values, now.installer), key)
            for value in (spec.minimum, spec.minimum + spec.step, spec.maximum):
                self.assertEqual(spec.telegram(value), now.telegram(value), (key, value))

    def test_what_a_person_should_know_is_in_the_note_or_the_description(self) -> None:
        """Where the write line says the same as the read line there is no note: the description says it."""
        for key, spec in self.specs.items():
            comment = parse_definitions(LINES[key])[0].comment.replace(WCRC_MARKER, "").strip()
            description = (self.model.messages[key].description or {})["en"]
            self.assertEqual("; ".join([description, *(spec.note or {}).values()]), comment, key)
        self.assertEqual({key for key, spec in self.specs.items() if spec.note}, {"fs1/OperatingMode", "fs3/OperatingMode"})
        for key, warning in WARNINGS.items():
            self.assertIn(warning, (self.model.messages[key].description or {})["en"])


class Ebusd49(Ebusd48):
    """Ebusd48 with the write lines of the release, or `lines`."""

    def __init__(self, raw: dict[str, Any], files: dict[str, str], levels: frozenset[str],
                 lines: dict[str, list[Definition]] | None = None) -> None:
        super().__init__(raw, files, levels, lines=RAW_48)
        self.lines = loaded() if lines is None else lines


class Running(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    async def _start(self, bus: Ebusd49) -> tuple[RawPublisher, WeishauptEngine]:
        config = Config(metadata_path=METADATA_49, base_topic=BASE, writes_enabled=True, installer_writes_enabled=True)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        bridge = MqttBridge(config, engine, pub)
        await bridge.publish_startup()
        await bridge.handle_message(f"{BASE}/bridge/state", "online")
        await bridge.poll_pass()
        return pub, engine

    async def test_the_reference_installation(self) -> None:
        pub, engine = await self._start(Ebusd49(RAW_49, REFERENCE, INSTALL))
        info = pub.last(f"{BASE}/bridge/info")
        self.assertEqual((info["definitions_version"], info["mismatched_messages"]), ("4.9.0", []))
        self.assertEqual(set(engine.specs), {key for key in LINES if key.split("/")[0] in engine.present_circuits})
        self.assertLessEqual({key.split("/")[1] for key in ADDED if key.startswith("ka/")}, set(pub.last(f"{BASE}/ka/state")))
        messages = pub.metadata(BASE)["messages"]
        parameters = pub.last(f"{BASE}/bridge/descriptor")["parameters"]
        for key, warning in WARNINGS.items():
            if key in engine.specs:
                self.assertIn(warning, messages[key]["description"]["en"])
                self.assertIn(warning, parameters[key]["description"]["en"])

    async def test_an_ebusd_still_on_4_8_0_leaves_the_97_read_only(self) -> None:
        bus = Ebusd49(RAW_49, REFERENCE, INSTALL, lines=write_lines(RAW_48))
        pub, engine = await self._start(bus)
        self.assertEqual(pub.last(f"{BASE}/bridge/info")["mismatched_messages"], [])
        self.assertFalse(ADDED & set(engine.specs))
        self.assertIn("fs1/RoomNormalTemp", engine.specs)
        answer = await engine.write_setting("fs1", "OperatingMode", "HeatingProgram1", topic_level="user")
        self.assertEqual((answer["status"], answer["reason"]), ("refused", "read_only"))
        self.assertEqual(bus.writes, [])


if __name__ == "__main__":
    unittest.main()
