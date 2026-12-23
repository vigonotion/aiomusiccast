"""Tests for the party mode state."""

from __future__ import annotations

import json
import unittest
from typing import Any, cast

from aiomusiccast.capabilities import BinarySetter
from aiomusiccast.musiccast_device import MusicCastDevice

PREFIX = "http://{host}/YamahaExtendedControl/v1/"
ZONES = ("main", "zone2", "zone3", "zone4")


class FakeReceiver:
    """An RX-A8A on which Zone 4 is not a party mode target."""

    def __init__(self, *, supported: bool = True) -> None:
        self.supported = supported
        self.party_mode = False
        self.requests: list[str] = []

    async def request_json(self, url: str) -> dict[str, Any]:
        path = url.removeprefix(PREFIX)
        self.requests.append(path)
        zone, _, method = path.partition("/")
        if path == "system/getFeatures":
            return {
                "system": {"func_list": ["party_mode"] if self.supported else []},
                "zone": [{"id": z, "func_list": ["power"]} for z in ZONES],
            }
        if path == "system/getFuncStatus":
            return {"party_mode": self.party_mode} if self.supported else {}
        if method == "getStatus":
            on = zone == "main" or (self.party_mode and zone != "zone4")
            return {
                "power": "on" if on else "standby",
                "input": "phono",
                "party_enable": self.party_mode and zone != "zone4",
            }
        return {"response_code": 0}

    async def request(self, url: str) -> None:
        path = url.removeprefix(PREFIX)
        self.requests.append(path)
        self.party_mode = json.loads(path.removeprefix("system/setPartyMode?enable="))


async def _device(receiver: FakeReceiver) -> MusicCastDevice:
    device = MusicCastDevice("192.0.2.1", cast("Any", None))
    device.device.request_json = receiver.request_json  # type: ignore[method-assign]
    device.device.request = receiver.request  # type: ignore[method-assign]
    await device.fetch()
    device.build_capabilities()
    receiver.requests.clear()
    return device


def _switch(device: MusicCastDevice) -> BinarySetter:
    return cast("BinarySetter", next(c for c in device.data.capabilities if c.id == "PARTY_MODE"))


class PartyModeTest(unittest.IsolatedAsyncioTestCase):
    async def test_zone_that_is_not_a_target(self) -> None:
        receiver = FakeReceiver()
        device = await _device(receiver)
        assert _switch(device).current is False

        receiver.party_mode = True
        await device.fetch()

        assert _switch(device).current is True

    async def test_on_and_off_with_events(self) -> None:
        receiver = FakeReceiver()
        device = await _device(receiver)
        switch = _switch(device)

        await switch.set(True)
        await device.handle({"zone2": {"power": "on"}})
        assert switch.current is True

        await device.handle({"zone4": {"status_updated": True}})
        assert switch.current is True

        await switch.set(False)
        await device.handle({"zone2": {"power": "standby"}})
        assert switch.current is False

    async def test_one_request_per_message(self) -> None:
        receiver = FakeReceiver()
        device = await _device(receiver)

        await device.handle(
            {
                "system": {"func_status_updated": True},
                "zone2": {"power": "on"},
                "zone3": {"power": "on"},
            }
        )
        assert receiver.requests == ["system/getFuncStatus"]

    async def test_no_extra_requests(self) -> None:
        receiver = FakeReceiver()
        device = await _device(receiver)
        await device.handle({"zone2": {"volume": 30}})
        assert receiver.requests == []

        receiver = FakeReceiver(supported=False)
        device = await _device(receiver)
        await device.handle({"zone2": {"power": "on"}})
        assert receiver.requests == []
        assert device.data.party_enable is None
