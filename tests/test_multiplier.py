"""A negative divisor -N is a multiplier (value = raw x N): definitions 2.0.0, `SwitchOnRuntime` in minutes.

Uses the real 2.0.0 metadata (tests/data) and the real field of `fs1/SwitchOnRuntime` (`UIN`, divisor -15, 0 to 240
in steps of 15). No bus, no broker."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "src"))

from test_bridge import FakeEbusdClient, FakePublisher, _wcrc_def  # noqa: E402
from weishaupt2mqtt.bridge import MqttBridge  # noqa: E402
from weishaupt2mqtt.config import Config  # noqa: E402
from weishaupt2mqtt.engine import WeishauptEngine, decode_message  # noqa: E402
from weishaupt2mqtt.model import Model  # noqa: E402
from weishaupt2mqtt.writes import WriteSpec, write_specs  # noqa: E402

METADATA = HERE / "data" / "metadata-2.0.0.json"
KEY = "fs1/SwitchOnRuntime"


def _model() -> Model:
    return Model.load(METADATA)


def _spec(model: Model | None = None) -> WriteSpec:
    model = model or _model()
    loaded = {"fs1": [_wcrc_def("fs1", "SwitchOnRuntime", "35", "1001", "UIN", "-15", "min")]}
    specs, _, _ = write_specs(model, loaded)
    return specs[KEY]


def test_real_2_0_0_metadata_loads() -> None:
    model = _model()
    assert model.version == "2.0.0"
    for circuit in ("fs1", "fs2", "fs3"):
        fld = model.messages[f"{circuit}/SwitchOnRuntime"].fields[0]
        assert (fld.divisor, fld.minimum, fld.maximum, fld.step, fld.unit) == (-15, 0, 240, 15, "min")


def test_spec_from_the_real_field() -> None:
    spec = _spec()
    assert (spec.divisor, spec.multiplier) == (-15, 15)
    assert (spec.minimum, spec.maximum, spec.step) == (0.0, 240.0, 15.0)
    assert spec.decimals == 0


def test_write_raw_is_value_divided_by_n() -> None:
    spec = _spec()
    assert spec.raw(45) == 3
    assert spec.raw(0) == 0
    assert spec.raw(240) == 16
    assert spec.raw(45.0) == 3


def test_read_value_is_raw_times_n() -> None:
    spec = _spec()
    assert spec.value_of(3) == 45.0
    assert spec.value_of(16) == 240.0
    assert spec.raw_of_text("45") == 3  # what ebusd answers to a read is the value in minutes
    assert spec.raw_of_values(("240",)) == 16


@pytest.mark.parametrize("value", [3, 50, 7.5, 14, 16, 1])
def test_value_off_the_step_is_refused_by_the_spec(value: float) -> None:
    spec = _spec()
    assert not spec.on_step(value)
    with pytest.raises(ValueError):
        spec.raw(value)


@pytest.mark.parametrize("value", [0, 15, 30, 45, 60, 225, 240])
def test_value_on_the_step(value: float) -> None:
    assert _spec().on_step(value)


def test_telegram_carries_the_raw_value() -> None:
    spec = _spec()
    # 45 min -> register 3, low byte first
    assert spec.telegram(45).endswith("1001" + "0300")
    assert spec.telegram(240).endswith("1001" + "1000")


def test_value_too_big_for_the_type_is_refused() -> None:
    spec = _spec()
    with pytest.raises(ValueError):
        spec.raw(15 * 0x10000)


def test_decode_published_value_is_an_integer() -> None:
    message = _model().messages[KEY]
    assert decode_message(message, ("45",)) == (True, 45)
    value = decode_message(message, ("45",))[1]
    assert isinstance(value, int) and json.dumps(value) == "45"


class _Client(FakeEbusdClient):
    def __init__(self) -> None:
        super().__init__()
        self.values[("fs1", "SwitchOnRuntime")] = ("30",)
        self.defs["fs1"].append(_wcrc_def("fs1", "SwitchOnRuntime", "35", "1001", "UIN", "-15", "min"))




async def _bridge():
    cfg = Config(writes_enabled=True, installer_writes_enabled=True, metadata_path=METADATA, max_writes_per_hour=30)
    client = _Client()
    engine = WeishauptEngine(cfg, client=client)
    await engine.start()
    pub = FakePublisher()
    return client, pub, engine, MqttBridge(cfg, engine, pub)


class TestSwitchOnRuntimeWrites(unittest.IsolatedAsyncioTestCase):
    async def _set(self, value: float):
        client, pub, engine, bridge = await _bridge()
        await bridge.handle_message("weishaupt/fs1/installer/set",
                                    json.dumps({"SwitchOnRuntime": value, "confirm": True}))
        return client, pub.last("weishaupt/fs1/result")

    async def test_write_45_minutes_end_to_end(self) -> None:
        client, res = await self._set(45)
        self.assertEqual(res["status"], "ok", res)
        self.assertEqual((res["before"], res["after"]), (30, 45))
        self.assertEqual(len(client.writes), 1)
        self.assertTrue(client.writes[0][1].endswith("10010300"))  # register value 3
        self.assertEqual(client.values[("fs1", "SwitchOnRuntime")], ("45",))

    async def test_off_the_step_is_refused_before_anything_is_sent(self) -> None:
        for value in (3, 50, 7.5):
            client, res = await self._set(value)
            self.assertEqual((res["status"], res["reason"]), ("refused", "invalid_step"), value)
            self.assertEqual(client.writes, [], value)

    async def test_out_of_bounds_is_refused(self) -> None:
        for value in (-15, 255, 300):
            client, res = await self._set(value)
            self.assertEqual(res["status"], "refused", value)
            self.assertIn(res["reason"], ("out_of_range", "invalid_step"), value)
            self.assertEqual(client.writes, [], value)

    async def test_bounds_zero_and_240_are_accepted(self) -> None:
        for value, tail in ((0, "10010000"), (240, "10011000")):
            client, res = await self._set(value)
            self.assertEqual(res["status"], "ok", res)
            self.assertTrue(client.writes[-1][1].endswith(tail))

    async def test_spec_only_when_ebusd_loaded_the_multiplier(self) -> None:
        wrong = {"fs1": [_wcrc_def("fs1", "SwitchOnRuntime", "35", "1001", "UIN", "", "min")]}
        specs, refused, _ = write_specs(_model(), wrong)
        self.assertNotIn(KEY, specs)
        self.assertTrue(any(r.key == KEY and r.reason == "ebusd loaded another write definition" for r in refused))
