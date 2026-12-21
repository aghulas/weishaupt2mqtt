"""The bridge with the metadata of the definitions 4.0: the release candidate 4.0.0-rc.2 (`data/metadata-4.0.0-rc.2.json`,
the release's `weishaupt-metadata-4.0.0-rc.2.json`, SHA-256 76a720e5…c0ec as in its `sha256sums-4.0.0-rc.2.txt`; the
add-on bundles it for its option definitions_preview). The counts may still change before 4.0.0.

- ebusd access levels on the lines. `write.level` "install" on the write line of the 41 settings of the panel's
  installer level: the bridge takes its installer gate (installer switch, `installer/set`, confirmation) from it. The
  18 settings of risk "regulation" without a level (slope, frost room temperature, summer/winter changeover of the
  modules and room units, the panel's user level) are user writes from 4.0.0. Metadata without write levels (3.9.0
  and before) keeps the gate on the risk class.
- 326 hypotheses (`status: "hypothesis"`, every line at the level NOT_YET_CONFIRMED), 210 of them the program slots
  of the remote controls WCM-FB (`fs1/Fb…Program…`, `fs2/Fb…Program…`, kind `program_slot`, in the files
  `35.w.fs1.HW0000` and `75.w.fs2.HW0000` beside the room units' own). Off (the default), the bridge neither reads
  nor publishes nor describes them, and leaves them out of `bridge/metadata`. With the experimental reads on, the
  others are read with the settings, published in `<circuit>/state` named in `_experimental`, described with
  `experimental`, marked in `bridge/metadata`, never written; all of them, the program slots included, are read once
  more in the installation report's section `hypotheses`, with what to compare on the panel and a link to a
  prefilled issue. Known limit: the poll skips every program slot, so the hypotheses among them appear in the
  installation report only.
- The six holiday dates of room unit 2 (`fs2/Holiday…`) are read from the store of room unit 1 (`shared_with`
  `fs1/<name>`): read only, without write line or write conditions; they are written on `fs1`, as user writes.
- The simulated ebusd hides what it is not granted: a write line of level install without `install`, a hypothesis
  without `NOT_YET_CONFIRMED`; the bridge says so (`bridge/info`, the log).

Nothing goes to a bus."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import jsonschema  # noqa: E402

from test_definitions_3 import SCHEMA  # noqa: E402
from test_definitions_3_3 import LARGE, RawPublisher  # noqa: E402
from test_definitions_3_7 import BASE  # noqa: E402
from test_definitions_3_9 import FIXTURES_39, METADATA_39, Ebusd39  # noqa: E402
from test_oil_boiler import REFERENCE, _no_pause  # noqa: E402
from weishaupt2mqtt import hypotheses as hyp  # noqa: E402
from weishaupt2mqtt import report_core as rc  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.ebusd import BusAddress, Definition, EbusdError, EbusdInfo, EbusdNotFound  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine  # noqa: E402
from weishaupt2mqtt.model import (ACCEPTED_DEFINITIONS, HYPOTHESIS_LEVEL, INSTALL_LEVEL, Model, accepts,  # noqa: E402
                                  loaded_circuits)

METADATA_40 = HERE / "data" / "metadata-4.0.0-rc.2.json"
INSTALL = frozenset({INSTALL_LEVEL})
BOTH = frozenset({INSTALL_LEVEL, HYPOTHESIS_LEVEL})
# of the reference installation (system manager, two modules, three room units): their circuits are on the bus
ON_REFERENCE = ("bc1", "bc2", "ka", "em2", "em3", "fs1", "fs2", "fs3")
# settings of the reference installation's write lines in the simulated ebusd (Ebusd39), by their 4.0.0 tier
INSTALLER_HERE = ("ka/DeCoupleMaxTemp", "ka/CalorifierSwitchDiff", "fs1/ControlVariation", "fs1/FrostProtectionLimitTemp")
USER_HERE = ("fs1/HolidayStartYear", "fs1/HolidayEndYear")


class Ebusd40(Ebusd39):
    """Ebusd39 on the definitions 4.0.0, granted `levels`: it neither lists nor reads nor writes a line whose level
    it was not granted (`find -f`, `find -f -w`, `read`), as ebusd does (`Message::checkLevel`). It holds every
    line of the release, hypotheses included, and answers the commands of the installation report. It lists every
    hypothesis of a circuit on the bus: a real ebusd lists those of the files it loaded only (the remote controls'
    `Fb…` lines are in `35.w.fs1.HW0000` and `75.w.fs2.HW0000`, which it loads for a WCM-FB, not for a room unit
    FS 2.0), and it reads them with the service of their file, not always with 50 22 as here."""

    def __init__(self, raw: dict[str, Any], files: dict[str, str], levels: frozenset[str]) -> None:
        self.full = Model.from_dict(raw, experimental=True)  # what ebusd loaded: every line, at its level
        super().__init__(self.full, files, FIXTURES_39)
        self.levels = levels
        self.write_level = {key: m.write.level for key, m in self.full.messages.items() if m.write is not None}
        for h in self.full.hypotheses.values():
            message = self.full.messages[h.key]
            self.recorded[h.key] = tuple(fld.values[min(fld.values, key=int)] if fld.values and fld.shown else "0"
                                         for fld in message.fields)  # every field, the hidden first byte included

    def _granted(self, key: str, write: bool = False) -> bool:
        level = self.write_level.get(key) if write else (HYPOTHESIS_LEVEL if key in self.full.hypotheses else None)
        return level is None or level in self.levels

    async def info(self) -> EbusdInfo:
        found = await super().info()
        addresses = {a: BusAddress(b.address, b.role, b.own, b.manufacturer, b.ident,
                                   "0102" if b.role == "slave" else b.software, "0201" if b.role == "slave" else b.hardware,
                                   b.files)
                     for a, b in found.addresses.items()}
        return EbusdInfo(version=found.version, signal=found.signal, addresses=addresses)

    async def definitions(self, circuit: str, write: bool = False) -> list[Definition]:
        return [d for d in await super().definitions(circuit, write) if self._granted(f"{circuit}/{d.name}", write)]

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if not self._granted(f"{circuit}/{name}"):
            raise EbusdNotFound("element not found")
        return await super().read(circuit, name, max_age)

    async def report_hex(self, telegram: str) -> str:
        raise EbusdError("hex command not enabled")  # started without --enablehex: the report's list says so

    def _hypothesis_csv(self) -> str:
        lines = []
        for h in self.full.hypotheses.values():
            if h.circuit in self.circuits and self._granted(h.key):
                if "memory" in h.record:  # 50 00: items "code, address", code = (bytes - 1) << 4 | area
                    memory = h.record["memory"]
                    area, address, left = {"ram": 1, "eeprom": 2, "xram": 3}[memory["area"]], memory["address"], memory["length"]
                    items = b""
                    while left:
                        size = min(left, 16)
                        high = bytes((0x06, address >> 8)) if address > 0xff else b""
                        items += high + bytes((((size - 1) << 4) | area, address & 0xff))
                        address, left = address + size, left - size
                    lines.append(f"r,{h.circuit},{h.name},,,{h.address},5000,{rc.crc(items):02x}{items.hex()},,s,UCH,,,")
                    continue
                register = int(h.record["register"])
                low, high = register & 0xff, register >> 8
                ident = f"{rc.crc(bytes((low, high))):02x}{low:02x}{high:02x}"
                lines.append(f"r,{h.circuit},{h.name},,,{h.address},5022,{ident},,s,UIN,,,")
        return "\n".join(lines) + "\n"

    async def command(self, text: str) -> str:
        if text == "find -f":
            return self._hypothesis_csv()
        verb, _, rest = text.partition(" -c ")
        circuit, _, name = rest.partition(" ")
        if not self._granted(f"{circuit}/{name}"):
            raise EbusdError(f"{text}: element not found")
        if verb == "read -f":
            return ";".join(await self.read(circuit, name))
        if verb == "find -e -h -vvv":
            (line,) = [row for row in self._hypothesis_csv().splitlines() if f",{circuit},{name}," in row]
            row = line.split(",")
            return f"{circuit} {name} = 31{row[5]}{row[6]}{len(row[7]) // 2:02x}{row[7]} / 020b00 [ZZ={row[5]}, active read]"
        raise EbusdError(f"{text}: element not found")


class EbusdFs20(Ebusd40):
    """Ebusd40 beside room units FS 2.0, as on the reference installation: ebusd loads `35.w.fs1` and `75.w.fs2`
    for them, not the remote controls' `HW0000` files, so it neither lists nor reads the `Fb…` lines (the 210 program
    slots and 30 more hypotheses of the WCM-FB). Granted NOT_YET_CONFIRMED, it lists 51 hypotheses, as the field
    test of 2026-12-21 counted."""

    def _granted(self, key: str, write: bool = False) -> bool:
        if key in self.full.hypotheses and key.split("/", 1)[1].startswith("Fb"):
            return False
        return super()._granted(key, write)


# Largest message a broker is taken to accept. Mosquitto 2.1 (about 2 MB by default) closed the bridge's connection
# ("oversize packet") on the `bridge/metadata` of 0.5.0 with the experimental reads (3.1 MB); EMQX takes 1 MB by
# default, the bound here. Kept in the test, not taken from the bridge, so that it measures the bridge rather than
# agrees with it.
BROKER_PACKET = 1024 * 1024


class Definitions40Case(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = json.loads(METADATA_40.read_text(encoding="utf-8"))

    def setUp(self) -> None:
        patcher = mock.patch("weishaupt2mqtt.engine.asyncio.sleep", _no_pause)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _bridge(self, levels: frozenset[str], bus_class: type[Ebusd40] = Ebusd40, **more: Any
                      ) -> tuple[Ebusd40, RawPublisher, WeishauptEngine, MqttBridge]:
        config = Config(metadata_path=METADATA_40, base_topic=BASE, **more)
        bus = bus_class(self.raw, REFERENCE, levels)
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

    # ---- the document --------------------------------------------------------------------------------------

    def test_accepted_and_counted(self) -> None:
        self.assertEqual(ACCEPTED_DEFINITIONS, ((0, 6), (5, 0)))
        self.assertTrue(accepts(self.raw["definitions"]["version"]))
        model = Model.from_dict(self.raw)
        self.assertTrue(model.write_levels)
        self.assertEqual(self.raw["definitions"]["version"], "4.0.0-rc.2")
        self.assertEqual(len(model.hypotheses), 326)  # by key: an id may stand on several circuits (h026-h030 on bc1-bc4)
        self.assertEqual(len({h.id for h in model.hypotheses.values()}), 175)
        slots = [k for k, m in self.raw["messages"].items() if m.get("status") == "hypothesis" and m["kind"] == "program_slot"]
        self.assertEqual(len(slots), 210)
        self.assertEqual({k.split("/")[0] for k in slots}, {"fs1", "fs2"})
        self.assertTrue(all(k.split("/")[1].startswith("Fb") for k in slots))
        self.assertEqual(sorted(h.id for h in model.hypotheses.values())[:3], ["h001", "h002", "h002"])
        self.assertFalse(set(model.hypotheses) & set(model.messages))
        written = [m for m in model.messages.values() if m.write is not None]
        self.assertEqual(sum(m.write.installer for m in written), 41)
        self.assertEqual(sum(m.write.risk == "regulation" for m in written), 59)
        self.assertTrue(all(m.write.level == INSTALL_LEVEL for m in written if m.write.installer))
        self.assertTrue(all(m.write.risk == "regulation" for m in written if m.write.installer))
        self.assertEqual(len(written), 340)

    def test_files_of_the_room_units(self) -> None:
        """From rc.2 the room units 1 and 2 have a second file, `HW0000`, of the remote controls WCM-FB at their
        addresses; the bridge takes the circuit from the third part of a file name, so either file names `fs1`/`fs2`.
        The `subset_files` (a WRSol file holding part of the circuit's messages at another address) are not read by
        the bridge; their names give the circuit all the same."""
        devices = self.raw["devices"]
        self.assertEqual([c["file"] for c in devices["room1"]["circuits"]], ["35.w.fs1", "35.w.fs1.HW0000"])
        self.assertEqual([c["file"] for c in devices["room2"]["circuits"]], ["75.w.fs2", "75.w.fs2.HW0000"])
        self.assertEqual([c["file"] for c in devices["room3"]["circuits"]], ["f5.w.fs3"])
        self.assertEqual(list(self.raw["subset_files"]), ["fc..wrsol.SW2422"])
        self.assertEqual(loaded_circuits({"35": ("weishaupt/35.w.fs1.HW0000.csv",), "75": ("weishaupt/75.w.fs2.csv",),
                                          "fc": ("weishaupt/fc..wrsol.SW2422.csv",)}),
                         {"35": {"fs1"}, "75": {"fs2"}, "fc": {"wrsol"}})

    def test_pre_releases_are_accepted(self) -> None:
        """A pre-release of the definitions (`4.0.0-rc.1`, the add-on's option definitions_preview) is read as its
        release; one of the next major is not."""
        self.assertTrue(accepts("4.0.0-rc.1") and accepts("4.1.0-rc.2"))
        self.assertFalse(accepts("5.0.0-rc.1"))
        raw = json.loads(json.dumps(self.raw))
        raw["definitions"]["version"] = "4.0.0-rc.1"
        self.assertEqual(Model.from_dict(raw).version, "4.0.0-rc.1")
        with mock.patch.dict("os.environ", {"WEISHAUPT_DEFINITIONS_SET": "preview"}):
            self.assertEqual(Config.from_sources(None).definitions_set, "preview")

    def test_tiers_moved_by_the_levels(self) -> None:
        """From 4.0.0 the tier is the write line's level: the slope stays regulation but is a user write; the
        holiday dates are comfort; the manager's hot-water setpoint is an installer write."""
        model = Model.from_dict(self.raw)
        for key, installer in (("em1/GradientCurve", False), ("fs1/RoomFrostProtectionTemp", False),
                               ("fs1/HolidayStartDay", False), ("ka/DHWSetpoint", True), ("ka/SupplyMaxTemp", True),
                               ("fs1/SupplyMaxTemp", True)):
            with self.subTest(key=key):
                self.assertEqual(model.messages[key].write.installer, installer)

    def test_metadata_without_levels_keeps_the_risk_class(self) -> None:
        model = Model.from_dict(json.loads(METADATA_39.read_text(encoding="utf-8")))
        self.assertFalse(model.write_levels)
        self.assertFalse(model.hypotheses)
        for message in model.messages.values():
            if message.write is not None:
                self.assertEqual(message.write.installer, message.write.risk == "regulation", message.key)
                self.assertIsNone(message.write.level)

    def test_hypotheses_in_the_messages_only_when_experimental(self) -> None:
        model = Model.from_dict(self.raw, experimental=True)
        self.assertTrue(set(model.hypotheses) <= set(model.messages))
        for key in model.hypotheses:
            message = model.messages[key]
            with self.subTest(key=key):
                self.assertTrue(message.experimental)
                self.assertIsNone(message.write)
                self.assertEqual(message.reading_class, "on_demand")  # read with the settings, whatever its class
                self.assertEqual(message.hypothesis["id"], model.hypotheses[key].id)

    # ---- access levels in the running bridge -------------------------------------------------------------------

    async def test_installer_writes_need_the_level_install(self) -> None:
        """Granted `install`, the installer settings are installer writes; not granted, ebusd hides their write line
        and the bridge says so (`install_level_missing`, the log); the user writes are there either way."""
        for levels, missing in ((INSTALL, False), (frozenset(), True)):
            with self.subTest(levels=sorted(levels)):
                with self.assertLogs("weishaupt2mqtt.engine", "INFO") as logs:
                    _, pub, engine, _ = await self._bridge(levels, writes_enabled=True, installer_writes_enabled=True)
                info = pub.last(f"{BASE}/bridge/info")
                self.assertEqual(info["install_level_missing"], missing)
                self.assertEqual(any("--accesslevel=install" in line for line in logs.output), missing)
                for key in INSTALLER_HERE:
                    self.assertEqual(key in engine.specs, not missing, key)
                for key in USER_HERE:
                    self.assertFalse(engine.specs[key].installer, key)
                if not missing:
                    for key in INSTALLER_HERE:
                        self.assertTrue(engine.specs[key].installer, key)
                        self.assertEqual(engine.specs[key].level, INSTALL_LEVEL)

    async def test_topics_follow_the_level(self) -> None:
        bus, pub, engine, _ = await self._bridge(INSTALL, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        document = self._descriptor(pub)
        write = document["parameters"]["ka/DeCoupleMaxTemp"]["write"]
        self.assertEqual((write["mqtt_level"], write["level"], write["confirm_required"]),
                         ("installer", INSTALL_LEVEL, True))
        self.assertTrue(write["topic"].endswith("/ka/installer/set"))
        write = document["parameters"]["fs1/HolidayStartYear"]["write"]
        self.assertEqual((write["mqtt_level"], write["confirm_required"]), ("user", False))
        self.assertNotIn("level", write)
        write = document["parameters"]["em1/GradientCurve"]["write"]
        self.assertEqual((write["mqtt_level"], write["risk"]), ("user", "regulation"))
        refused = await engine.write_setting("ka", "DeCoupleMaxTemp", 70, topic_level="user")
        self.assertEqual((refused["status"], refused["reason"]), ("refused", "installer_topic_required"))
        refused = await engine.write_setting("fs1", "HolidayStartYear", 27, topic_level="installer", confirm=True)
        self.assertEqual(refused["status"], "refused")
        metadata = pub.last(f"{BASE}/bridge/metadata")["messages"]
        self.assertEqual(metadata["ka/DeCoupleMaxTemp"]["mqtt_level"], "installer")
        self.assertEqual(metadata["fs1/HolidayStartYear"]["mqtt_level"], "user")
        self.assertEqual(bus.writes, [])

    async def test_fs2_holiday_dates_are_read_only_copies_of_fs1(self) -> None:
        """Room units 1 and 2 share one holiday period from rc.2: the six dates of `fs2` are read from the store of
        `fs1` (`shared_with` `fs1/<name>`), carry no write conditions, are described read only and refused on
        either topic (`shared_with`); the dates of `fs1` are user writes."""
        model = Model.from_dict(self.raw)
        names = [f"Holiday{edge}{part}" for edge in ("Start", "End") for part in ("Day", "Month", "Year")]
        for name in names:
            with self.subTest(name=name):
                copy, own = model.messages[f"fs2/{name}"], model.messages[f"fs1/{name}"]
                self.assertEqual(copy.shared_with, f"fs1/{name}")
                self.assertIsNone(copy.write)
                self.assertNotIn("write", self.raw["messages"][f"fs2/{name}"])
                self.assertTrue(copy.read)
                self.assertIsNone(own.shared_with)
                self.assertIsNotNone(own.write)
                self.assertFalse(own.write.installer)
                self.assertIsNone(own.write.level)
        bus, pub, engine, _ = await self._bridge(INSTALL, writes_enabled=True, installer_writes_enabled=True)
        engine.checksum_capability = "present"
        document = self._descriptor(pub)
        for name in names:
            with self.subTest(name=name):
                self.assertNotIn(f"fs2/{name}", engine.specs)
                if f"fs1/{name}" in engine.specs:  # the simulated ebusd has the write lines of the years only
                    self.assertFalse(engine.specs[f"fs1/{name}"].installer)
                parameter = document["parameters"][f"fs2/{name}"]
                self.assertEqual(parameter["shared_with"], f"fs1/{name}")
                self.assertNotIn("write", parameter)
                self.assertEqual(document["parameters"][f"fs1/{name}"]["write"]["mqtt_level"], "user")
                for level, confirm in (("user", False), ("installer", True)):
                    refused = await engine.write_setting("fs2", name, 1, topic_level=level, confirm=confirm)
                    self.assertEqual((refused["status"], refused["reason"]), ("refused", "shared_with"))
                    self.assertEqual(refused["detail"], f"stored on fs1/{name}")
        self.assertEqual(bus.writes, [])

    # ---- experimental reads ------------------------------------------------------------------------------------

    async def test_off_by_default(self) -> None:
        for levels in (INSTALL, BOTH):  # even with an ebusd that lists them
            with self.subTest(levels=sorted(levels)):
                bus, pub, engine, _ = await self._bridge(levels)
                self.assertFalse(set(bus.reads) & set(engine.model.hypotheses))
                document = self._descriptor(pub)
                self.assertFalse(set(document["parameters"]) & set(engine.model.hypotheses))
                self.assertFalse(set(pub.last(f"{BASE}/bridge/metadata")["messages"]) & set(engine.model.hypotheses))
                info = pub.last(f"{BASE}/bridge/info")["experimental_reads"]
                self.assertEqual((info["enabled"], info["listed"]), (False, 0))
                self.assertEqual(info["hypotheses"], sum(h.circuit in ON_REFERENCE
                                                         for h in engine.model.hypotheses.values()))
                for circuit in ON_REFERENCE:
                    state = pub.last(f"{BASE}/{circuit}/state") or {}
                    self.assertNotIn("_experimental", state)

    async def test_on_read_published_marked_never_written(self) -> None:
        bus, pub, engine, _ = await self._bridge(BOTH, experimental_reads=True, writes_enabled=True,
                                                 installer_writes_enabled=True)
        engine.checksum_capability = "present"
        here = [h for h in engine.model.hypotheses.values() if h.circuit in ON_REFERENCE]
        slots = [h for h in here if engine.model.messages[h.key].kind == "program_slot"]
        polled = [h for h in here if engine.model.messages[h.key].kind != "program_slot"]
        self.assertEqual((len(here), len(polled), len(slots)), (291, 81, 210))
        info = pub.last(f"{BASE}/bridge/info")["experimental_reads"]
        self.assertEqual((info["enabled"], info["hypotheses"], info["listed"]), (True, len(here), len(here)))
        document = self._descriptor(pub)
        metadata = pub.last(f"{BASE}/bridge/metadata")["messages"]
        for h in polled:
            with self.subTest(key=h.key):
                self.assertIn(h.key, bus.reads)
                state = pub.last(f"{BASE}/{h.circuit}/state")
                self.assertIn(h.name, state)
                self.assertIn(h.name, state["_experimental"])
                parameter = document["parameters"][h.key]
                self.assertEqual(parameter["experimental"]["id"], h.id)
                self.assertIn("compare", parameter["experimental"])
                self.assertNotIn("write", parameter)
                self.assertNotIn(h.key, [k for r in document["regulations"] for k in r["parameters"]])
                self.assertEqual((metadata[h.key]["mqtt_level"], metadata[h.key]["experimental"]), ("readonly", True))
                result = await engine.write_setting(h.circuit, h.name, 1, topic_level="installer", confirm=True)
                self.assertEqual(result["status"], "refused")
        # Known limit: the poll skips every program slot (`engine` leaves kind program_slot to the programs), so the
        # remote controls' slot hypotheses are neither read nor published nor described as parameters; they are
        # listed in bridge/metadata, marked experimental, and read in the installation report only.
        for h in slots:
            with self.subTest(key=h.key):
                self.assertNotIn(h.key, bus.reads)
                self.assertNotIn(h.name, pub.last(f"{BASE}/{h.circuit}/state") or {})
                self.assertNotIn(h.name, (pub.last(f"{BASE}/{h.circuit}/state") or {}).get("_experimental", []))
                self.assertNotIn(h.key, document["parameters"])
                self.assertEqual((metadata[h.key]["mqtt_level"], metadata[h.key]["experimental"]), ("readonly", True))
                result = await engine.write_setting(h.circuit, h.name, 1, topic_level="installer", confirm=True)
                self.assertEqual(result["status"], "refused")
        self.assertEqual(bus.writes, [])

    async def test_on_without_the_level(self) -> None:
        """An ebusd not granted NOT_YET_CONFIRMED (an external one) lists none: the bridge says so, reads fail
        quietly, nothing is published."""
        with self.assertLogs("weishaupt2mqtt.engine", "WARNING") as logs:
            bus, pub, engine, _ = await self._bridge(INSTALL, experimental_reads=True)
        self.assertTrue(any(HYPOTHESIS_LEVEL in line for line in logs.output))
        self.assertEqual(pub.last(f"{BASE}/bridge/info")["experimental_reads"]["listed"], 0)
        for circuit in ON_REFERENCE:
            self.assertNotIn("_experimental", pub.last(f"{BASE}/{circuit}/state") or {})

    # ---- what the broker takes (0.5.1) ---------------------------------------------------------------------------

    async def test_every_message_fits_the_broker(self) -> None:
        """Field test of 2026-12-21, definitions 4.0.0-rc.2, the circuits of the reference installation: with the
        experimental reads on, 0.5.0 published `bridge/metadata` at 3.1 MB (1.84 MB off); the broker closed the
        connection a second after each reconnection and nothing was published for 18 minutes. From 0.5.1 no message
        is over the broker's limit, and the retained index and parts put together are the metadata as it was."""
        for bus_class in (EbusdFs20, Ebusd40):  # room units FS 2.0; remote controls WCM-FB, every hypothesis listed
            for experimental in (True, False):
                with self.subTest(bus=bus_class.__name__, experimental=experimental):
                    _, pub, engine, _ = await self._bridge(BOTH, bus_class, experimental_reads=experimental)
                    self.assertEqual(sorted(engine.present_circuits), sorted(ON_REFERENCE + ("em1", "broadcast")))
                    self.assertLessEqual(pub.largest, BROKER_PACKET)
                    self.assertEqual(pub.metadata(BASE), json.loads(json.dumps(engine.filtered_metadata())))
                    index = pub.last(f"{BASE}/bridge/metadata")
                    for key, entry in index["messages"].items():  # what the Home Assistant integration reads
                        self.assertIn(entry["mqtt_level"], ("user", "installer", "readonly"), key)
                    self._descriptor(pub)
        # the largest installation of the definitions (four boilers, seven modules), every hypothesis listed: the
        # metadata parts still fit 1 MB, and the descriptor, not cut, Mosquitto's 2 MB under the default limit
        config = Config(metadata_path=METADATA_40, base_topic=BASE, experimental_reads=True)
        engine = WeishauptEngine(config, client=Ebusd40(self.raw, LARGE, BOTH))  # type: ignore[arg-type]
        await engine.start()
        pub = RawPublisher()
        await MqttBridge(config, engine, pub).publish_startup()
        sizes = {t: len(p.encode()) for t, p in pub.retained.items()}
        self.assertLessEqual(max(s for t, s in sizes.items() if t.startswith(f"{BASE}/bridge/metadata")), BROKER_PACKET)
        self.assertLessEqual(sizes[f"{BASE}/bridge/descriptor"], 1_900_000)

    async def test_metadata_carries_the_hypotheses_ebusd_lists(self) -> None:
        """0.5.0 put in `bridge/metadata` every hypothesis of the circuits present (291 here), ebusd listing them or
        not: the remote controls' `Fb…` lines are in files ebusd loads for a WCM-FB only. From 0.5.1 the metadata and
        the descriptor have those ebusd lists (`hypotheses_listed`), 51 beside room units FS 2.0."""
        _, pub, engine, _ = await self._bridge(BOTH, EbusdFs20, experimental_reads=True)
        listed = set(engine.hypotheses_listed)
        self.assertEqual(len(listed), 51)
        self.assertFalse([k for k in listed if k.split("/", 1)[1].startswith("Fb")])
        hypotheses = set(engine.model.hypotheses)
        self.assertEqual(set(pub.metadata(BASE)["messages"]) & hypotheses, listed)
        self.assertEqual(set(pub.last(f"{BASE}/bridge/metadata")["messages"]) & hypotheses, listed)
        self.assertLessEqual(set(self._descriptor(pub)["parameters"]) & hypotheses, listed)

    async def test_parts_of_another_index_are_cleared(self) -> None:
        """The parts the index no longer lists are cleared: those of this connection when the metadata shrinks
        (ebusd lists fewer hypotheses), those of an earlier run when the broker delivers them retained. A part the
        index lists is left; nothing of it is taken for a command."""
        _, pub, engine, bridge = await self._bridge(BOTH, experimental_reads=True)
        before = {t for t in pub.retained if t.startswith(f"{BASE}/bridge/metadata/")}
        engine.hypotheses_listed = []
        await bridge.publish_metadata()
        after = {t for t in pub.retained if t.startswith(f"{BASE}/bridge/metadata/")}
        self.assertLess(len(after), len(before))
        self.assertEqual({f"{BASE}/bridge/metadata/{n}" for n in pub.last(f"{BASE}/bridge/metadata")["split"]["parts"]},
                         after)
        self.assertEqual(pub.metadata(BASE), json.loads(json.dumps(engine.filtered_metadata())))
        self.assertFalse(set(pub.metadata(BASE)["messages"]) & set(engine.model.hypotheses))
        listed = next(iter(sorted(after)))
        await bridge.handle_message(listed, pub.retained[listed], retained=True)
        self.assertIn(listed, pub.retained)
        await bridge.handle_message(f"{BASE}/bridge/metadata/fs4/1", '{"schema":1}', retained=True)
        self.assertEqual(pub.messages[-1], (f"{BASE}/bridge/metadata/fs4/1", "", True))
        self.assertNotIn(f"{BASE}/bridge/metadata/fs4/1", pub.retained)
        self.assertIn(f"{BASE}/bridge/metadata/+/+", bridge.subscriptions())

    async def test_own_parts_coming_back_are_kept(self) -> None:
        """The bridge receives its own parts back (subscription `bridge/metadata/+/+`), unretained, while it
        publishes: a circuit that appears later adds a part name, and its part must not be taken for one of an
        earlier run and cleared."""

        class Echo(RawPublisher):
            bridge: MqttBridge | None = None

            async def publish(self, topic: str, payload: str, *, retain: bool = False, qos: int = 1) -> None:
                await super().publish(topic, payload, retain=retain, qos=qos)
                if self.bridge is not None:
                    await self.bridge.handle_message(topic, payload, retained=False)

        config = Config(metadata_path=METADATA_40, base_topic=BASE, experimental_reads=True)
        bus = EbusdFs20(self.raw, {a: f for a, f in REFERENCE.items() if a != "50"}, BOTH)
        engine = WeishauptEngine(config, client=bus)  # type: ignore[arg-type]
        await engine.start()
        pub = Echo()
        bridge = MqttBridge(config, engine, pub)
        pub.bridge = bridge
        await bridge.publish_startup()
        self.assertNotIn("em1", engine.present_circuits)
        bus.files["50"] = REFERENCE["50"]
        bus.circuits.add("em1")
        for _ in range(3):
            await bridge.poll_pass()
            if "em1" in engine.present_circuits:
                break
        index = pub.last(f"{BASE}/bridge/metadata")
        self.assertIn("em1/1", index["split"]["parts"])
        self.assertEqual({t for t in pub.retained if t.startswith(f"{BASE}/bridge/metadata/")},
                         {f"{BASE}/bridge/metadata/{n}" for n in index["split"]["parts"]})
        self.assertEqual(pub.metadata(BASE), json.loads(json.dumps(engine.filtered_metadata())))

    async def test_a_message_over_the_limit_is_not_sent(self) -> None:
        """A document over `mqtt_max_payload` is logged and not sent, whatever it holds: the broker would close the
        connection, and the bridge send it again at each reconnection."""
        with self.assertLogs("weishaupt2mqtt.bridge", "ERROR") as logs:
            _, pub, _, _ = await self._bridge(BOTH, experimental_reads=True, mqtt_max_payload=200 * 1024)
        self.assertLessEqual(pub.largest, 200 * 1024)
        self.assertTrue(any("mqtt_max_payload" in line for line in logs.output))
        self.assertNotIn(f"{BASE}/bridge/metadata", pub.retained)  # the index (about 350 kB here) does not fit
        self.assertNotIn(f"{BASE}/bridge/descriptor", pub.retained)
        self.assertTrue(pub.all(f"{BASE}/bridge/info"))  # the rest goes on

    # ---- the installation report -------------------------------------------------------------------------------

    async def test_report_section_on(self) -> None:
        _, _, engine, _ = await self._bridge(BOTH, experimental_reads=True)
        engine.config.addon_version = "0.6.0"
        with mock.patch("weishaupt2mqtt.engine.REPORT_GAP", 0):
            report = await engine.installation_report()
        section = report["hypotheses"]
        self.assertTrue(section["experimental_reads"])
        self.assertEqual(section["level"], HYPOTHESIS_LEVEL)
        self.assertEqual(section["versions"], {"bridge": "0.5.2", "addon": "0.6.0", "definitions": "4.0.0-rc.2",
                                               "ebusd": "ebusd 26.1.p20261120"})
        self.assertIsNone(engine.bridge_info()["definitions_set"])  # outside the add-on
        engine.config.definitions_set = "preview"  # the add-on on its pre-release (option definitions_preview)
        with mock.patch("weishaupt2mqtt.engine.REPORT_GAP", 0):
            preview = (await engine.installation_report())["hypotheses"]
        self.assertEqual(preview["versions"]["definitions_set"], "preview")
        self.assertIn("definitions_set preview", preview["issue_text"].splitlines()[0])
        self.assertEqual(engine.bridge_info()["definitions_set"], "preview")
        engine.config.definitions_set = ""
        here = sorted(h.id for h in engine.model.hypotheses.values() if h.circuit in ON_REFERENCE)
        self.assertEqual(sorted(e["id"] for e in section["entries"]), here)
        self.assertEqual(section["read"], len(here))
        self.assertEqual(len(here), 291)
        # the program slots the poll skips (the known limit) are read here: the report is where they appear
        slots = {h.key for h in engine.model.hypotheses.values()
                 if h.circuit in ON_REFERENCE and engine.model.messages[h.key].kind == "program_slot"}
        self.assertEqual(len(slots), 210)
        self.assertLessEqual(slots, {e["key"] for e in section["entries"] if e["error"] is None})
        first = section["entries"][0]
        self.assertEqual(first["id"], "h001")
        self.assertEqual(first["key"], "ka/OperatingMode")
        self.assertEqual(first["device"]["software"], "0102")
        self.assertEqual(first["telegram"], first["sent"])
        self.assertEqual(first["answer"], "020b00")
        self.assertIsNone(first["error"])
        self.assertIsNone(first["panel"])
        self.assertIn("what", first["compare"])
        rc.check_read(first["telegram"])
        # registers 425 and 426 hold a9 / aa, which ebusd escapes: read through the definition all the same
        h008 = next(e for e in section["entries"] if e["id"] == "h008")
        self.assertEqual((h008["telegram"], h008["error"]), ("15502203c9a901", None))
        for telegram in ("1550230524e2fd1900", "155022030a1201", "105022036c1201", "fe5022036c1201", "350902030a5b00"):
            with self.assertRaises(rc.NotARead, msg=telegram):
                hyp.check_read(telegram)
        hyp.check_read("350902035b0a02")
        # the memory reads of the boiler automat (50 00, h026 to h030): items "code, address" after the check byte
        h030 = next(e for e in section["entries"] if e["id"] == "h030" and e["key"] == "bc1/ManufacturerSettings")
        self.assertEqual(h030["memory"], {"area": "eeprom", "address": 2, "length": 22})
        self.assertIsNone(h030["register"])
        self.assertTrue(h030["telegram"].startswith("085000"))
        self.assertEqual((h030["error"], h030["telegram"]), (None, h030["sent"]))
        for telegram in ("0850000332b202920e"[:-2], "085000037e0121", "085000037f0121", "0850000306060a"):
            with self.assertRaises(rc.NotARead, msg=telegram):
                hyp.check_read(telegram)
        hyp.check_read("08500005e206019296")
        # nothing that names a site: no ebusd host or port, no serial number
        text = json.dumps(section)
        for word in (engine.config.ebusd_host, "serial", "127.0.0.1"):
            self.assertNotIn(word, text)
        # the link to a new issue: the form, the panel values' field filled in, within the limit
        url = urlparse(section["issue_url"])
        query = parse_qs(url.query)
        self.assertEqual((url.netloc, url.path), ("github.com", "/aghulas/weishaupt-ebus/issues/new"))
        self.assertEqual(query["template"], ["installation-report.yml"])
        self.assertIn("- h001 ka/OperatingMode @15: ", query["displays"][0])
        self.assertIn("- h002 em2/RoomThermostatFunction @51: 0 [020b00]; panel P505 (circuit 1), P506 (cir…: ?",
                      query["displays"][0])
        self.assertIn("- h030 bc1/ManufacturerSettings @08: ", query["displays"][0])
        self.assertIn("shortened", query["displays"][0])  # 291 on the reference installation: the file has them all
        self.assertLessEqual(len(section["issue_url"]), hyp.URL_LIMIT)

    async def test_report_section_off_and_not_granted(self) -> None:
        _, _, engine, _ = await self._bridge(INSTALL)
        with mock.patch("weishaupt2mqtt.engine.REPORT_GAP", 0):
            report = await engine.installation_report()
        self.assertEqual(report["hypotheses"]["experimental_reads"], False)
        self.assertIn("h001", report["hypotheses"]["available"])
        self.assertNotIn("entries", report["hypotheses"])
        _, _, engine, _ = await self._bridge(INSTALL, experimental_reads=True)
        with mock.patch("weishaupt2mqtt.engine.REPORT_GAP", 0):
            report = await engine.installation_report()
        section = report["hypotheses"]
        self.assertEqual(section["read"], 0)
        self.assertTrue(all(e["error"] == hyp.NOT_LISTED for e in section["entries"]))

    def test_issue_link_is_shortened(self) -> None:
        entry = {"id": "h001", "key": "ka/OperatingMode", "address": "15", "device": {"software": "0102"},
                 "compare": {"what": "x" * 200}, "decoded": "Standby", "answer": "020100", "error": None, "at": "t"}
        section = {"versions": {"definitions": "4.0.0"}, "entries": [dict(entry) for _ in range(60)]}
        url = hyp.issue_url(section)
        self.assertLessEqual(len(url), hyp.URL_LIMIT)
        self.assertIn("shortened", parse_qs(urlparse(url).query)["displays"][0])
        self.assertEqual(parse_qs(urlparse(url).query)["problem"], [hyp.PROBLEM_TEXT])  # required, prefilled


if __name__ == "__main__":
    unittest.main()
