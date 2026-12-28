"""Tests for playing URLs by DLNA: metadata, duration and seeking."""

from __future__ import annotations

import unittest
import xml.etree.ElementTree as ET
from typing import Any, cast
from unittest.mock import AsyncMock

from aiohttp import ClientConnectionError

from aiomusiccast.exceptions import MusicCastException, MusicCastUnsupportedException
from aiomusiccast.musiccast_device import DLNA_SEEKABLE_FLAGS, MusicCastDevice
from aiomusiccast.pyamaha import NetUSB

AVT_NS = "urn:schemas-upnp-org:service:AVTransport:1"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
DIDL_NS = "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"
DC_NS = "http://purl.org/dc/elements/1.1/"
UPNP_NS = "urn:schemas-upnp-org:metadata-1-0/upnp/"


def _envelope(action: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action}Response xmlns:u="{AVT_NS}">{body}</u:{action}Response></s:Body></s:Envelope>'
    )


def _position_info(duration: str, protocol_info: str) -> str:
    return (
        f"<Track>1</Track><TrackDuration>{duration}</TrackDuration><TrackMetaData>&lt;DIDL-Lite&gt;&lt;item&gt;"
        f"&lt;res protocolInfo=&quot;http-get:*:audio/mpeg:{protocol_info}&quot;&gt;http://192.0.2.2/a.mp3&lt;/res&gt;"
        "&lt;/item&gt;&lt;/DIDL-Lite&gt;</TrackMetaData><TrackURI>http://192.0.2.2/a.mp3</TrackURI>"
        "<RelTime>0:00:03</RelTime><AbsTime>0:00:03</AbsTime><RelCount>3</RelCount><AbsCount>3</AbsCount>"
    )


# As a WX-021 answers, for a URL played with a duration and seekable=True.
ANSWERS = {
    "GetPositionInfo": _position_info("0:05:00", DLNA_SEEKABLE_FLAGS),
    "GetTransportInfo": "<CurrentTransportState>PLAYING</CurrentTransportState>"
    "<CurrentTransportStatus>OK</CurrentTransportStatus><CurrentSpeed>1</CurrentSpeed>",
}
# netusb/getPlayInfo of the WX-021 for a URL sent by DLNA and for a track of a media server.
DLNA_PLAY_INFO = {"input": "server", "playback": "play", "play_time": 3, "total_time": 0, "attribute": 92291191}
SERVER_PLAY_INFO = {**DLNA_PLAY_INFO, "attribute": 2231370239}


class FakeResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text


class FakeClient:
    """Answers the AVTransport actions and records the requests."""

    def __init__(self, status: int = 200, failures: int = 0) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.status = status
        self.failures = failures
        self.answers = dict(ANSWERS)

    async def request(self, method: str, url: str, *, headers: dict[str, str], data: bytes) -> FakeResponse:
        del method, url
        action = headers["SOAPACTION"].split("#")[1].strip('"')
        envelope = ET.fromstring(data.decode("utf-8"))
        body = envelope.find(f"{{{SOAP_NS}}}Body")[0]  # type: ignore[index]
        self.requests.append((action, {child.tag: child.text or "" for child in body}))
        if self.failures:
            self.failures -= 1
            raise ClientConnectionError("Connection closed")
        return FakeResponse(self.status, _envelope(action, self.answers.get(action, "")))


def _musiccast(client: FakeClient, play_info: dict[str, Any] | None = None) -> MusicCastDevice:
    musiccast = MusicCastDevice("192.0.2.1", cast("Any", client), "http://192.0.2.1:49154/MediaRenderer/desc.xml")
    device = musiccast.device
    device.upnp_avt_ns = cast("Any", AVT_NS)
    device.upnp_avt_ctrl = cast("Any", "/AVTransport/ctrl")
    cast("Any", device).request = AsyncMock()
    cast("Any", device).request_json = AsyncMock(return_value=play_info or DLNA_PLAY_INFO)
    cast("Any", musiccast).select_source = AsyncMock()
    return musiccast


class MetadataTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_metadata(self) -> None:
        client = FakeClient()
        musiccast = _musiccast(client)

        await musiccast.play_url_media(
            "main",
            "http://192.0.2.2/episode.mp3?token=a&b=c",
            "Episode 329",
            "audio/mpeg",
            artist="Host & Guest",
            album="Łódź Radio",
            image_url="http://192.0.2.2/cover.jpg?x=1&y=2",
            duration=6992,
            size=111_872_000,
            seekable=True,
        )

        meta = ET.fromstring(client.requests[1][1]["CurrentURIMetaData"])
        item = meta.find(f"{{{DIDL_NS}}}item")
        assert item is not None
        assert item.findtext(f"{{{DC_NS}}}title") == "Episode 329"
        assert item.findtext(f"{{{DC_NS}}}creator") == "Host & Guest"
        assert item.findtext(f"{{{UPNP_NS}}}artist") == "Host & Guest"
        assert item.findtext(f"{{{UPNP_NS}}}album") == "Łódź Radio"
        assert item.findtext(f"{{{UPNP_NS}}}albumArtURI") == "http://192.0.2.2/cover.jpg?x=1&y=2"
        res = item.find(f"{{{DIDL_NS}}}res")
        assert res is not None
        assert res.text == "http://192.0.2.2/episode.mp3?token=a&b=c"
        assert res.get("protocolInfo") == f"http-get:*:audio/mpeg:{DLNA_SEEKABLE_FLAGS}"
        assert res.get("duration") == "1:56:32.000"
        assert res.get("size") == "111872000"

    async def test_title_only_as_before(self) -> None:
        client = FakeClient()
        musiccast = _musiccast(client)

        await musiccast.play_url_media("main", "http://192.0.2.2/a.mp3", "Title", "audio/mpeg")

        meta = ET.fromstring(client.requests[1][1]["CurrentURIMetaData"])
        item = meta.find(f"{{{DIDL_NS}}}item")
        assert item is not None
        assert [child.tag.split("}")[1] for child in item] == ["title", "class", "res"]
        res = item.find(f"{{{DIDL_NS}}}res")
        assert res is not None
        assert res.attrib == {"protocolInfo": "http-get:*:audio/mpeg:*"}


async def _assert_raises(error: type[Exception], call: Any) -> str:
    try:
        await call()
    except error as err:
        return str(err)
    raise AssertionError(f"{error.__name__} not raised")


class PlayInfoTest(unittest.IsolatedAsyncioTestCase):
    async def test_url_sent_by_dlna(self) -> None:
        musiccast = _musiccast(FakeClient())

        await musiccast._fetch_netusb()

        assert musiccast.data.netusb_total_time == 300
        assert musiccast.data.netusb_play_time == 3
        assert musiccast.netusb_seekable

    async def test_url_without_duration_and_seeking(self) -> None:
        client = FakeClient()
        client.answers["GetPositionInfo"] = _position_info("0:00:00", "*")
        musiccast = _musiccast(client)

        await musiccast._fetch_netusb()

        assert musiccast.data.netusb_total_time == 0
        assert not musiccast.netusb_seekable
        await _assert_raises(MusicCastUnsupportedException, lambda: musiccast.netusb_seek(100))

    async def test_renderer_stopped(self) -> None:
        # It still answers with the last URL it played.
        client = FakeClient()
        client.answers["GetTransportInfo"] = "<CurrentTransportState>STOPPED</CurrentTransportState>"
        musiccast = _musiccast(client)

        await musiccast._fetch_netusb()

        assert musiccast.data.netusb_total_time == 0
        assert not musiccast.netusb_seekable

    async def test_renderer_only_asked_when_needed(self) -> None:
        for play_info in (
            SERVER_PLAY_INFO,
            {**DLNA_PLAY_INFO, "input": "net_radio"},
            {**DLNA_PLAY_INFO, "playback": "stop"},
        ):
            client = FakeClient()
            await _musiccast(client, play_info)._fetch_netusb()
            assert client.requests == [], play_info

    async def test_without_upnp_description(self) -> None:
        client = FakeClient()
        musiccast = _musiccast(client)
        musiccast.device.upnp_description = None

        await musiccast._fetch_netusb()

        assert client.requests == []

    async def test_renderer_does_not_answer(self) -> None:
        for client in (FakeClient(failures=2), FakeClient(status=500)):
            musiccast = _musiccast(client)

            await musiccast._fetch_netusb()

            assert musiccast.data.netusb_play_time == 3
            assert not musiccast.netusb_seekable


class SeekTest(unittest.IsolatedAsyncioTestCase):
    async def test_url_sent_by_dlna(self) -> None:
        musiccast = _musiccast(FakeClient())
        await musiccast._fetch_netusb()

        await musiccast.netusb_seek(75.6)

        cast("Any", musiccast.device.request).assert_awaited_once_with(NetUSB.set_play_position(75))
        assert musiccast.data.netusb_play_time == 75

        await _assert_raises(MusicCastException, lambda: musiccast.netusb_seek(301))
        cast("Any", musiccast.device.request).assert_awaited_once()

    async def test_another_input_after_a_url(self) -> None:
        musiccast = _musiccast(FakeClient())
        await musiccast._fetch_netusb()
        cast("Any", musiccast.device.request_json).return_value = {**DLNA_PLAY_INFO, "input": "net_radio"}

        await musiccast._fetch_netusb()

        assert not musiccast.netusb_seekable
        assert musiccast.data.netusb_total_time == 0
