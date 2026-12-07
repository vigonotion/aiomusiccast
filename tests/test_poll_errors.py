"""Tests for YXC responses with a non-zero response_code."""

from __future__ import annotations

import logging
import unittest
from typing import Any, cast
from unittest.mock import AsyncMock

from aiomusiccast.exceptions import MusicCastConnectionException, MusicCastResponseException
from aiomusiccast.features import DeviceFeature
from aiomusiccast.musiccast_data import MusicCastZoneData
from aiomusiccast.musiccast_device import MusicCastDevice

BASE = "http://{host}/YamahaExtendedControl/v1/"

# Just enough of a device for fetch(): one zone, no netusb, tuner or clock.
RESPONSES: dict[str, dict[str, Any]] = {
    "system/getNetworkStatus": {"network_name": "Living Room"},
    "system/getDeviceInfo": {"model_name": "RX-A4A"},
    "system/getNameText": {
        "zone_list": [{"id": "main", "text": "Main"}],
        "input_list": [{"id": "hdmi1", "text": "Apple TV"}],
    },
    "system/getFeatures": {
        "system": {"func_list": [], "input_list": [{"id": "hdmi1"}]},
        "zone": [{"id": "main", "func_list": ["power"], "input_list": ["hdmi1"]}],
    },
    "main/getStatus": {"power": "on", "input": "hdmi1"},
}


class FakeYxc:
    """Answers YXC reads by path, or with only an error code."""

    def __init__(self) -> None:
        self.responses = {path: {"response_code": 0, **body} for path, body in RESPONSES.items()}
        self.reads: list[str] = []

    def fail(self, path: str, code: int = 5) -> None:
        self.responses[path] = {"response_code": code}

    async def request_json(self, url: str) -> dict[str, Any]:
        path = url.removeprefix(BASE).split("?")[0]
        self.reads.append(path)
        return self.responses.get(path, {"response_code": 0})


def _device(yxc: FakeYxc) -> MusicCastDevice:
    device = MusicCastDevice("192.0.2.1", cast("Any", object()))
    device.device.request_json = yxc.request_json  # type: ignore[method-assign]
    return device


class FailedPollTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_poll_keeps_device_data(self) -> None:
        cases = [
            ("_fetch_netusb", "netusb/getPlayInfo", "netusb_total_time", 200),
            ("_fetch_netusb_presets", "netusb/getPresetInfo", "netusb_preset_list", {1: ("spotify", "Morning")}),
            ("_fetch_tuner", "tuner/getPlayInfo", "band", "am"),
            ("_fetch_distribution_data", "dist/getDistributionInfo", "group_id", "abc123"),
            ("_fetch_func_status", "system/getFuncStatus", "speaker_pattern", 2),
            ("_fetch_clock_data", "clock/getSettings", "alarm_on", True),
        ]
        for method, path, attr, value in cases:
            with self.subTest(method):
                yxc = FakeYxc()
                device = _device(yxc)
                device.features |= DeviceFeature.SPEAKER_PATTERN
                setattr(device.data, attr, value)
                group_update = AsyncMock()
                device.register_group_update_callback(group_update)
                yxc.fail(path)

                await getattr(device, method)()

                assert getattr(device.data, attr) == value
                group_update.assert_not_awaited()

    async def test_failed_zone_poll_keeps_zone_data(self) -> None:
        yxc = FakeYxc()
        device = _device(yxc)
        device.data.zones["main"] = MusicCastZoneData()
        device.data.zones["main"].power = "on"
        device.data.zones["main"].input = "hdmi1"
        yxc.fail("main/getStatus")

        await device._fetch_zone("main")

        assert (device.data.zones["main"].power, device.data.zones["main"].input) == ("on", "hdmi1")

    async def test_successful_poll_still_updates(self) -> None:
        yxc = FakeYxc()
        device = _device(yxc)
        yxc.responses["tuner/getPlayInfo"] = {"response_code": 0, "band": "fm"}

        await device._fetch_tuner()

        assert device.data.band == "fm"


class ResponseErrorLoggingTest(unittest.IsolatedAsyncioTestCase):
    LOGGER = "aiomusiccast.musiccast_device"

    async def _poll_tuner(self, device: MusicCastDevice, times: int) -> list[logging.LogRecord]:
        with self.assertLogs(self.LOGGER, level="DEBUG") as logs:
            for _ in range(times):
                await device._fetch_tuner()
        return logs.records

    async def test_persistent_error_warns_once_per_streak(self) -> None:
        yxc = FakeYxc()
        device = _device(yxc)
        yxc.fail("tuner/getPlayInfo")

        records = await self._poll_tuner(device, 5)

        errors = [record for record in records if "response_code" in record.getMessage()]
        debug, warning = logging.DEBUG, logging.WARNING
        assert [record.levelno for record in errors] == [debug, debug, warning, debug, debug]
        assert "192.0.2.1: tuner/getPlayInfo returned response_code 5" in errors[2].getMessage()

    async def test_recovery_after_warning_is_logged(self) -> None:
        yxc = FakeYxc()
        device = _device(yxc)
        yxc.fail("tuner/getPlayInfo")
        await self._poll_tuner(device, 3)
        yxc.responses["tuner/getPlayInfo"] = {"response_code": 0, "band": "fm"}

        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            await device._fetch_tuner()

        assert logs.output == [f"INFO:{self.LOGGER}:192.0.2.1: tuner/getPlayInfo returned response_code 0 again"]
        assert device.data.band == "fm"

        # A new streak starts from zero and warns again.
        yxc.fail("tuner/getPlayInfo")
        records = await self._poll_tuner(device, 3)
        assert records[-1].levelno == logging.WARNING


class FailedSetupReadTest(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_with_valid_responses(self) -> None:
        device = _device(FakeYxc())

        await device.fetch()

        assert device.data.network_name == "Living Room"
        assert device.data.zones["main"].power == "on"

    async def test_failed_setup_read_raises_and_is_retried(self) -> None:
        yxc = FakeYxc()
        device = _device(yxc)
        yxc.fail("system/getDeviceInfo")

        # A subclass of MusicCastConnectionException, so consumers' existing handling treats it as a failed update.
        with self.assertRaises(MusicCastConnectionException):  # noqa: PT027
            await device.fetch()
        with self.assertRaises(MusicCastResponseException):  # noqa: PT027
            await device.fetch()

        # The successful network status read stays cached; the failed device info read is asked again.
        assert yxc.reads.count("system/getNetworkStatus") == 1
        assert yxc.reads.count("system/getDeviceInfo") == 2
        assert device.data.network_name == "Living Room"

        yxc.responses["system/getDeviceInfo"] = {"response_code": 0, **RESPONSES["system/getDeviceInfo"]}
        await device.fetch()
        assert device.data.model_name == "RX-A4A"

    async def test_failed_first_name_text_read_raises(self) -> None:
        yxc = FakeYxc()
        device = _device(yxc)
        yxc.fail("system/getNameText")

        with self.assertRaisesRegex(MusicCastResponseException, "getNameText"):  # noqa: PT027
            await device.fetch()

    async def test_failed_name_text_keeps_previous_names(self) -> None:
        yxc = FakeYxc()
        device = _device(yxc)
        await device.fetch()
        yxc.fail("system/getNameText")

        await device.fetch()

        assert device.data.input_names["hdmi1"] == "Apple TV"


if __name__ == "__main__":
    unittest.main()
