"""What `refresh` of `bridge/config/set` publishes (0.6.9): a slot of a weekly program and an entry of a fault memory in
their own topic, a message a device sends by itself from what ebusd heard. No bus, no broker."""
from __future__ import annotations

import asyncio
import json

from test_failed_on_the_bus import Holding
from test_kept_over_a_loss import FAULTS, SLOT, LossCase
from weishaupt2mqtt.ebusd import EbusdError, EbusdNotFound

WEEK = "weishaupt/fs1/program/heating1"


class Real(Holding):
    """As a real ebusd: a passive message is not found by `read -f`, which looks for a line it can ask."""

    async def read(self, circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
        if not max_age and self.full.messages[f"{circuit}/{name}"].passive:
            raise EbusdNotFound("element not found")
        return await super().read(circuit, name, max_age)


class Refresh(LossCase):
    async def _started(self):
        bus = Real()
        pub, engine, bridge = await self._bridge(bus)
        await self._passes(bus, bridge, 1)
        return bus, pub, engine, bridge

    async def _refresh(self, pub, bridge, *items: str) -> dict:
        await bridge.handle_message("weishaupt/bridge/config/set", json.dumps({"refresh": list(items)}))
        return pub.last("weishaupt/bridge/result")

    async def test_a_slot_of_a_weekly_program(self) -> None:
        bus, pub, _, bridge = await self._started()
        week = bus.full.groups["fs1/heating1"].members
        used = bus.recorded[week[0]]
        self.assertNotEqual(used, bus.recorded[week[2]])
        self.assertNotIn(self._range(used), pub.last(WEEK)["days"]["7"])
        bus.recorded[week[20]] = used
        result = await self._refresh(pub, bridge, week[20])
        self.assertEqual((result["status"], result["changed"]["refreshed"]), ("ok", [week[20]]))
        self.assertIn(self._range(used), pub.last(WEEK)["days"]["7"])
        self.assertNotIn(week[20].split("/")[1], pub.last("weishaupt/fs1/state"))

    async def test_while_the_loop_reads_the_same_week_or_memory(self) -> None:
        """The loop holds the first part as ebusd had it, and is still reading: it does not publish it over the new one."""
        for changed, during, topic in (("fs1/HCProgram1Mon1", "fs1/HCProgram1Tue1", WEEK), (f"{SLOT}1", f"{SLOT}4", FAULTS)):
            with self.subTest(topic=topic):
                bus, pub, _, bridge = await self._started()
                before, read = pub.last(topic), bus.read

                async def refreshed(circuit: str, name: str, max_age: int = 60) -> tuple[str, ...]:
                    if f"{circuit}/{name}" == during:
                        bus.read = read
                        if topic == WEEK:
                            bus.recorded[changed] = ("12:00", "Enabled", "06:00", "Enabled")
                        else:
                            bus.fault(1, "57")
                        await asyncio.ensure_future(self._refresh(pub, bridge, changed))
                    return await read(circuit, name, max_age)

                bus.read = refreshed
                sent = len(pub.messages)
                await self._hourly(bus, bridge)
                self.assertIs(bus.read, read)
                key = "days" if topic == WEEK else "history"
                shown = [payload[key] for t, payload, _ in pub.messages[sent:] if t == topic]
                self.assertTrue(shown)
                for payload in shown:
                    self.assertNotEqual(payload, before[key])
                if topic == WEEK:
                    self.assertIn("06:00-12:00", shown[-1]["1"])
                else:
                    self.assertIn((1, 57), {(e["slot"], e["number"]) for e in shown[-1]})

    @staticmethod
    def _range(slot: tuple[str, ...]) -> str:
        return f"{slot[2]}-{slot[0]}"

    async def test_an_entry_of_the_fault_memory(self) -> None:
        bus, pub, _, bridge = await self._started()
        bus.fault(3, "57")
        result = await self._refresh(pub, bridge, f"{SLOT}3")
        self.assertEqual(result["changed"]["refreshed"], [f"{SLOT}3"])
        self.assertIn((3, 57), {(e["slot"], e["number"]) for e in pub.last(FAULTS)["history"]})
        self.assertNotIn("FaultHistorySlot3", pub.last("weishaupt/bc1/state"))

    async def test_a_message_the_device_sends(self) -> None:
        """With the number of a fault it carries in place of the phase, which is gone with it."""
        bus, pub, _, bridge = await self._started()
        key = "ka/Boiler1Status"
        fields = [fld.name for fld in bus.full.messages[key].fields]
        good = bus.recorded[key]
        for phase, error, fault in (("36", "on", {"Boiler1Status": 36}), (good[fields.index("operatingphase")], "off", {})):
            bus.recorded[key] = tuple({"operatingphase": phase, "error": error}.get(name, value)
                                      for name, value in zip(fields, good, strict=True))
            result = await self._refresh(pub, bridge, key)
            self.assertEqual(result["changed"]["refreshed"], [key])
            self.assertNotIn("not_refreshed", result)
            self.assertEqual(pub.last("weishaupt/ka/state")["_phase_fault"], fault)

    async def test_the_rest_of_a_week_not_read(self) -> None:
        bus, pub, engine, bridge = await self._started()
        week = bus.full.groups["fs1/heating1"].members
        before = pub.last(WEEK)
        poll = engine._poll_single_program

        async def failing(*args: object) -> bool:
            raise EbusdError("read: read timeout")

        engine._poll_single_program = failing  # type: ignore[method-assign, assignment]
        result = await self._refresh(pub, bridge, week[0])
        self.assertEqual([m["reason"] for m in result["not_refreshed"]], ["read_failed"])
        self.assertEqual(pub.last(WEEK), before)
        self.assertEqual(engine.unread, {"fs1/heating1"})
        engine._poll_single_program = poll  # type: ignore[method-assign]
        await self._passes(bus, bridge, 1)
        self.assertEqual(engine.unread, set())
