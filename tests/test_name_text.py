"""Tests for the getNameText request URL."""

from __future__ import annotations

import asyncio
import contextlib
import unittest
from typing import Any, cast
from unittest.mock import AsyncMock

from aiomusiccast.musiccast_device import MusicCastDevice
from aiomusiccast.pyamaha import System


class _StopFetch(Exception):
    """Ends fetch() after the getNameText request."""


class NameTextTest(unittest.TestCase):
    def test_without_id_omits_query(self) -> None:
        url = System.get_name_text(None)
        assert url == "http://{host}/YamahaExtendedControl/v1/system/getNameText"

    def test_with_id(self) -> None:
        url = System.get_name_text("main")
        assert url == "http://{host}/YamahaExtendedControl/v1/system/getNameText?id=main"

    def test_fetch_requests_all_names(self) -> None:
        device = MusicCastDevice("192.0.2.1", cast("Any", object()))
        request_json = AsyncMock(side_effect=[{}, {}, _StopFetch()])
        device.device.request_json = request_json  # type: ignore[method-assign]
        with contextlib.suppress(_StopFetch):
            asyncio.run(device.fetch())
        name_text_url = request_json.await_args_list[2].args[0]
        assert name_text_url.endswith("/v1/system/getNameText")
