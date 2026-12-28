from __future__ import annotations

import asyncio
import logging
import math
import mimetypes
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, time, timezone
from functools import wraps
from typing import Any, ParamSpec, TypeVar
from xml.etree.ElementTree import ParseError
from xml.sax.saxutils import escape

from aiohttp import ClientError, ClientSession

from aiomusiccast.const import (
    ALARM_ONEDAY,
    ALARM_WEEK_DAYS,
    ALARM_WEEKLY,
    DEVICE_FUNC_LIST_TO_FEATURE_MAPPING,
    MC_LINK,
    MC_LINK_SOURCES,
    MIME_TYPE_UPNP_CLASS,
    NETUSB_SEEKABLE,
    NULL_GROUP,
    ZONE_FUNC_LIST_TO_FEATURE_MAPPING,
    DeviceFeature,
    ZoneFeature,
)
from aiomusiccast.exceptions import (
    MusicCastConnectionException,
    MusicCastException,
    MusicCastGroupException,
    MusicCastResponseException,
    MusicCastUnsupportedException,
)

from .capability_registry import build_device_capabilities, build_zone_capabilities
from .features import Feature
from .musiccast_data import (
    Category,
    Dimmer,
    MusicCastAlarmDetails,
    MusicCastData,
    MusicCastListItem,
    MusicCastPlayQueue,
    MusicCastSignalInfo,
    MusicCastTunerPreset,
    MusicCastZoneData,
    RangeStep,
)
from .pyamaha import CD, AsyncDevice, Clock, Dist, NetUSB, System, Tuner, Zone

Callback = Callable[[], None]

HDMI_OUT_FEATURES = {1: DeviceFeature.HDMI_OUT_1, 2: DeviceFeature.HDMI_OUT_2, 3: DeviceFeature.HDMI_OUT_3}
# Relative commands in some option lists of getFeatures (e.g. the Auro-3D modes)
RELATIVE_OPTIONS = ("prev", "next", "toggle")
AsyncCallback = Callable[[], Awaitable[None]]
P = ParamSpec("P")
R = TypeVar("R")

_LOGGER = logging.getLogger(__name__)

# DLNA flags of a resource the renderer can seek in (byte-based seek supported)
DLNA_SEEKABLE_FLAGS = "DLNA.ORG_OP=01;DLNA.ORG_FLAGS=01700000000000000000000000000000"
DLNA_TIMEOUT = 5  # seconds, as for the other requests
# The renderer plays (or holds) a URL that was sent to it
DLNA_ACTIVE = re.compile(r"<CurrentTransportState>(PLAYING|PAUSED_PLAYBACK|TRANSITIONING)</CurrentTransportState>")
DLNA_DURATION = re.compile(r"<TrackDuration>(\d+):(\d+):(\d+)")
# In the track's metadata: its server supports byte-based seeking
DLNA_SEEKABLE = re.compile(r"DLNA\.ORG_OP=[01]1")


def _hms(seconds: float) -> str:
    """Format seconds as H:MM:SS, as DLNA expects it."""
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def _check_feature(feature: Feature) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Return a decorator that checks whether a feature is supported.

    Should be used for all methods of MusicCastDevice, which rely on
    features. A decorated function relying on a zone feature must
    provide the zone_id as the first parameter.
    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        if isinstance(feature, ZoneFeature):

            @wraps(func)
            def inner(self: MusicCastDevice, zone_id: str, *args: P.args, **kwargs: P.kwargs) -> R:
                if zone_id not in self.data.zones:
                    raise MusicCastException("Zone %s does not exist.", zone_id)
                if not feature & self.data.zones[zone_id].features:
                    raise MusicCastUnsupportedException("Zone %s doesn't support %s.", zone_id, feature.name)

                return func(self, zone_id, *args, **kwargs)

        elif isinstance(feature, DeviceFeature):

            @wraps(func)
            def inner(self: MusicCastDevice, *args: P.args, **kwargs: P.kwargs) -> R:
                if not feature & self.features:
                    raise MusicCastUnsupportedException("Device doesn't support %s.", feature.name)

                return func(self, *args, **kwargs)

        else:
            raise MusicCastException("Unknown feature type ")

        return inner

    return decorator


NETUSB_FUNC_LIST_TO_FEATURE_MAPPING = {
    "recent_info": DeviceFeature.RECENT_INFO,
    "play_queue": DeviceFeature.PLAY_QUEUE,
    "mc_playlist": DeviceFeature.MC_PLAYLIST,
}
LIST_PAGE_SIZE = 8  # the device returns lists in pages of 8
MAX_LIST_PAGES = 64  # stop paging there, should a device never end a list


def _list_item(index: int, entry: dict[str, Any]) -> MusicCastListItem:
    return MusicCastListItem(
        index=index,
        text=entry.get("text") or entry.get("track") or "",
        input=entry.get("input") or None,
        thumbnail=entry.get("thumbnail") or entry.get("albumart_url") or None,
        raw=entry,
    )


class MusicCastDevice:
    """Dummy MusicCastDevice (device for HA) for Hello World example."""

    device: AsyncDevice
    features: DeviceFeature = DeviceFeature.NONE

    def __init__(self, ip: str, client: ClientSession, upnp_description: str | None = None) -> None:
        """Init dummy MusicCastDevice."""
        self.ip = ip
        self.client = client

        try:
            self.event_loop = asyncio.get_running_loop()
        except RuntimeError:
            self.event_loop = asyncio.new_event_loop()

        self.device: AsyncDevice = AsyncDevice(client, ip, self.event_loop, self.handle, upnp_description)
        self._callbacks: set[Callback] = set()
        self._group_update_callbacks: set[AsyncCallback] = set()
        self.group_reduce_by_source: bool = False
        self.data: MusicCastData = MusicCastData()

        # the following data must not be updated frequently
        self._zone_ids: list[str] = []
        self._network_status: dict[str, Any] | None = None
        self._device_info: dict[str, Any] | None = None
        self._features: dict[str, Any] = {}
        self._netusb_play_info: dict[str, Any] | None = None
        self._dlna_seekable: bool = False
        self._tuner_play_info: dict[str, Any] | None = None
        self._clock_info: dict[str, Any] | None = None
        self._func_status: dict[str, Any] | None = None
        self._distribution_info: dict[str, Any] = {}
        self._name_text: dict[str, Any] | None = None
        self._response_errors: dict[str, int] = {}

    @classmethod
    async def check_yamaha_ssdp(cls, location: str, client: ClientSession) -> bool:
        res = await client.get(location)
        text = await res.text()
        return "<yamaha:X_yxcControlURL>/YamahaExtendedControl/v1/</yamaha:X_yxcControlURL>" in text

    @classmethod
    async def get_device_info(cls, ip: str, client: ClientSession) -> dict[str, Any]:
        try:
            event_loop = asyncio.get_running_loop()
        except RuntimeError:
            event_loop = asyncio.new_event_loop()
        device = AsyncDevice(client, ip, event_loop)
        return await device.request_json(System.get_device_info())

    # -----UDP messaging-----

    async def handle(self, message):
        """Handle udp events."""
        if message is None:
            # The event could not be read: fetch everything instead.
            await self.fetch()
            for callback in self._callbacks:
                callback()
            return

        update_func_status = bool((message.get("system") or {}).get("func_status_updated"))

        for parameter in message:
            if parameter in ["main", "zone2", "zone3", "zone4"]:
                new_zone_data = message[parameter]

                if DeviceFeature.PARTY_MODE in self.features and (
                    "power" in new_zone_data or new_zone_data.get("status_updated")
                ):
                    # Party mode turns its target zones on and off.
                    update_func_status = True

                zone = self.data.zones.get(parameter)

                if zone:
                    zone.current_volume = new_zone_data.get("volume", zone.current_volume)
                    zone.power = new_zone_data.get("power", zone.power)
                    zone.mute = new_zone_data.get("mute", zone.mute)
                    await self._update_input(parameter, new_zone_data.get("input", zone.input))
                else:
                    _LOGGER.warning(
                        "Zone %s does not exist. Available zones are: %s",
                        parameter,
                        list(self.data.zones),
                    )

                if new_zone_data.get("play_info_updated") or new_zone_data.get("status_updated"):
                    await self._fetch_zone(parameter)

                if new_zone_data.get("signal_info_updated") and zone:
                    await self._fetch_signal_info(parameter)

        netusb_message = message.get("netusb")
        if netusb_message:
            if netusb_message.get("play_info_updated"):
                await self._fetch_netusb()

            play_time = netusb_message.get("play_time")
            if play_time:
                self.data.netusb_play_time = play_time
                self.data.netusb_play_time_updated = datetime.now(timezone.utc)

            if netusb_message.get("preset_info_updated"):
                await self._fetch_netusb_presets()

        cd_message = message.get("cd")
        if cd_message and DeviceFeature.CD in self.features:
            if cd_message.get("play_info_updated"):
                await self._fetch_cd()
            elif "play_time" in cd_message:
                self.data.cd_play_time = cd_message["play_time"]
                self.data.cd_play_time_updated = datetime.now(timezone.utc)

        tuner_message = message.get("tuner")
        if tuner_message and tuner_message.get("play_info_updated"):
            await self._fetch_tuner()

        dist_message = message.get("dist")
        if dist_message and dist_message.get("dist_info_updated"):
            await self._fetch_distribution_data()

        clock_message = message.get("clock")
        if clock_message and clock_message.get("settings_updated"):
            await self._fetch_clock_data()

        if update_func_status:
            await self._fetch_func_status()

        for callback in self._callbacks:
            callback()

    def register_callback(self, callback: Callback) -> None:
        """Register callbacks invoked when the device changes state."""
        self._callbacks.add(callback)

    def remove_callback(self, callback: Callback) -> None:
        """Remove previously registered callback."""
        self._callbacks.discard(callback)

    async def _update_input(self, zone_id: str, new_input: str) -> None:
        """Trigger group updates when a zone toggles MC_LINK state.

        The helper ensures that listeners receive callbacks whenever the
        link state changes.
        """
        trigger_group_cb = (
            self.data.zones[zone_id].input == MC_LINK or new_input == MC_LINK
        ) and not self.data.group_update_lock.locked()

        self.data.zones[zone_id].input = new_input
        if trigger_group_cb:
            if self.data.zones[zone_id].input != MC_LINK:
                self.group_reduce_by_source = True
            try:
                for cb in self._group_update_callbacks:
                    await cb()
            finally:
                self.group_reduce_by_source = False

    # -----Data Fetching-----

    async def _request_data(self, url: str) -> dict[str, Any] | None:
        """Request a poll-time read, or None on an error response.

        A receiver that is busy or initializing can answer with an error
        response_code and none of the usual fields. Callers then keep
        the data from the previous poll instead of overwriting it with
        defaults. A read that keeps failing is logged as a warning once
        per streak, and at info level when it recovers.
        """
        data: dict[str, Any] = await self.device.request_json(url)
        endpoint = url.removeprefix("http://{host}/YamahaExtendedControl/v1/")
        if (code := data.get("response_code", 0)) != 0:
            errors = self._response_errors.get(url, 0) + 1
            self._response_errors[url] = errors
            # A busy receiver answers like this now and then; warn once a read fails 3 times in a row.
            level = logging.WARNING if errors == 3 else logging.DEBUG
            _LOGGER.log(
                level,
                "%s: %s returned response_code %s (%d in a row), keeping previous data",
                self.ip,
                endpoint,
                code,
                errors,
            )
            return None
        if self._response_errors.pop(url, 0) >= 3:
            _LOGGER.info("%s: %s returned response_code 0 again", self.ip, endpoint)
        return data

    async def _require_data(self, url: str) -> dict[str, Any]:
        """Request a read, raising on an error response.

        For reads that have no previous data to fall back on.
        """
        data: dict[str, Any] = await self.device.request_json(url)
        if data.get("response_code", 0) != 0:
            raise MusicCastResponseException(f"{url} returned response_code {data.get('response_code')}")
        return data

    async def _fetch_netusb(self):
        """Fetch NetUSB data."""
        _LOGGER.debug("Fetching netusb...")
        netusb_play_info = await self._request_data(NetUSB.get_play_info())
        if netusb_play_info is None:
            return
        self._netusb_play_info = netusb_play_info

        self.data.netusb_input = self._netusb_play_info.get("input", self.data.netusb_input)
        self.data.netusb_playback = self._netusb_play_info.get("playback", self.data.netusb_playback)
        self.data.netusb_repeat = self._netusb_play_info.get("repeat", self.data.netusb_repeat)
        self.data.netusb_shuffle = self._netusb_play_info.get("shuffle", self.data.netusb_shuffle)
        self.data.netusb_artist = self._netusb_play_info.get("artist", self.data.netusb_artist)
        self.data.netusb_album = self._netusb_play_info.get("album", self.data.netusb_album)
        self.data.netusb_track = self._netusb_play_info.get("track", self.data.netusb_track)
        self.data.netusb_albumart_url = self._netusb_play_info.get("albumart_url", self.data.netusb_albumart_url)
        self.data.netusb_total_time = self._netusb_play_info.get("total_time", None)
        self.data.netusb_play_time = self._netusb_play_info.get("play_time", None)
        self.data.netusb_attribute = self._netusb_play_info.get("attribute")

        self.data.netusb_play_time_updated = datetime.now(timezone.utc)

        await self._fetch_dlna()

    async def _fetch_dlna(self):
        """Complete the netusb data for a URL sent by DLNA.

        The play info has the state and position of such a URL, but
        always reports total time 0 and that it does not allow seeking.
        """
        self._dlna_seekable = False
        if (
            not self.device.upnp_description
            or self.data.netusb_input != "server"
            or self.data.netusb_playback not in ("play", "pause")
            or self.netusb_seekable  # a track of a media server
        ):
            return

        try:
            # The renderer keeps the last URL, also while a track of a media
            # server plays; only its state tells which of them it is.
            if not DLNA_ACTIVE.search(await self._dlna("GetTransportInfo", {"InstanceID": 0})):
                return
            position_info = await self._dlna("GetPositionInfo", {"InstanceID": 0})
        except (MusicCastException, ParseError) as err:
            _LOGGER.debug("Could not read the DLNA renderer: %s", err)
            return

        self._dlna_seekable = bool(DLNA_SEEKABLE.search(position_info))
        if not self.data.netusb_total_time and (duration := DLNA_DURATION.search(position_info)):
            hours, minutes, seconds = (int(part) for part in duration.groups())
            self.data.netusb_total_time = hours * 3600 + minutes * 60 + seconds

    async def _fetch_tuner(self):
        """Fetch tuner data."""
        _LOGGER.debug("Fetching tuner...")
        tuner_play_info = await self._request_data(Tuner.get_play_info())
        if tuner_play_info is None:
            return
        self._tuner_play_info = tuner_play_info

        self.data.band = self._tuner_play_info.get("band", self.data.band)

        self.data.fm_freq = self._tuner_play_info.get("fm", {}).get("freq", self.data.fm_freq)
        self.data.am_freq = self._tuner_play_info.get("am", {}).get("freq", self.data.am_freq)
        self.data.rds_text_a = self._tuner_play_info.get("rds", {}).get("radio_text_a", self.data.rds_text_a).strip()
        self.data.rds_text_b = self._tuner_play_info.get("rds", {}).get("radio_text_b", self.data.rds_text_b).strip()
        self.data.dab_service_label = (
            self._tuner_play_info.get("dab", {}).get("service_label", self.data.dab_service_label).strip()
        )
        self.data.dab_dls = self._tuner_play_info.get("dab", {}).get("dls", self.data.dab_dls).strip()

        fm = self._tuner_play_info.get("fm", {})
        rds = self._tuner_play_info.get("rds", {})
        dab = self._tuner_play_info.get("dab", {})
        self.data.fm_preset = fm.get("preset", self.data.fm_preset)
        self.data.rds_program_service = (rds.get("program_service") or "").strip()
        self.data.rds_program_type = (rds.get("program_type") or "").strip()
        self.data.dab_preset = dab.get("preset", self.data.dab_preset)
        self.data.dab_ensemble_label = (dab.get("ensemble_label") or "").strip()
        self.data.dab_channel_label = (dab.get("ch_label") or "").strip()
        self.data.dab_program_type = (dab.get("program_type") or "").strip()
        self.data.dab_bit_rate = dab.get("bit_rate")
        self.data.dab_quality = dab.get("quality")
        self.data.dab_plus = dab.get("dab_plus")

    async def _fetch_signal_info(self, zone_id):
        """Fetch the audio signal a zone plays."""
        if ZoneFeature.SIGNAL_INFO not in self.data.zones[zone_id].features:
            return
        signal_info = await self._request_data(Zone.get_signal_info(zone_id))
        if signal_info is None:
            return
        audio = signal_info.get("audio", {})
        # Without a signal or in standby, devices report "---" or an empty string.
        values = {key: None if audio.get(key) in ("", "---") else audio.get(key) for key in ("format", "fs", "bit")}
        self.data.zones[zone_id].signal_info = MusicCastSignalInfo(
            format=values["format"],
            sample_rate=values["fs"],
            bit_depth=values["bit"],
            bitrate=audio.get("bitrate"),
            error=audio.get("error"),
        )

    async def fetch_network_status(self):
        """Fetch the network status: connection, IP address, Wi-Fi."""
        network_status = await self._request_data(System.get_network_status())
        if network_status is None:
            return
        self._network_status = network_status

        self.data.network_name = self._network_status.get("network_name")
        self.data.mac_addresses = self._network_status.get("mac_address")
        self.data.network_connection = self._network_status.get("connection")
        self.data.ip_address = self._network_status.get("ip_address")

        wlan = self._network_status.get("wireless_lan") or {}
        on_wifi = self.data.network_connection == "wireless_lan"
        self.data.wlan_ssid = (wlan.get("ssid") or None) if on_wifi else None
        self.data.wlan_channel = wlan.get("ch") if on_wifi else None
        strength = wlan.get("strength")
        self.data.wlan_strength = strength if on_wifi and isinstance(strength, int) and strength >= 0 else None

    async def _fetch_zone(self, zone_id):
        _LOGGER.debug("Fetching zone %s...", zone_id)
        zone = await self._request_data(Zone.get_status(zone_id))
        if zone is None:
            return
        zone_data: MusicCastZoneData = self.data.zones.get(zone_id, MusicCastZoneData())

        zone_data.power = zone.get("power")
        zone_data.current_volume = zone.get("volume")
        zone_data.mute = zone.get("mute")
        zone_data.sound_program = zone.get("sound_program")
        zone_data.sleep_time = zone.get("sleep")

        zone_data.extra_bass = zone.get("extra_bass")
        zone_data.bass_extension = zone.get("bass_extension")
        zone_data.subwoofer_volume = zone.get("subwoofer_volume")
        zone_data.adaptive_drc = zone.get("adaptive_drc")
        zone_data.enhancer = zone.get("enhancer")
        zone_data.pure_direct = zone.get("pure_direct")
        zone_data.clear_voice = zone.get("clear_voice")
        zone_data.surround_3d = zone.get("surround_3d")
        zone_data.surround_ai = zone.get("surround_ai")
        zone_data.adaptive_dsp_level = zone.get("adaptive_dsp_level")
        zone_data.mono = zone.get("mono")
        zone_data.balance = zone.get("balance")

        actual_volume = zone.get("actual_volume") or {}
        zone_data.actual_volume = actual_volume.get("value")
        zone_data.actual_volume_mode = actual_volume.get("mode")

        auro_3d = zone.get("auro_3d") or {}
        zone_data.auro_3d_listening_mode = auro_3d.get("listening_mode")
        zone_data.auro_matic_preset = auro_3d.get("auro_matic_preset")
        zone_data.auro_matic_strength = auro_3d.get("auro_matic_strength")

        zone_data.surr_decoder_type = zone.get("surr_decoder_type")

        zone_data.equalizer_mode = zone.get("equalizer", {}).get("mode")
        zone_data.equalizer_high = zone.get("equalizer", {}).get("high")
        zone_data.equalizer_mid = zone.get("equalizer", {}).get("mid")
        zone_data.equalizer_low = zone.get("equalizer", {}).get("low")

        zone_data.tone_mode = zone.get("tone_control", {}).get("mode")
        zone_data.tone_bass = zone.get("tone_control", {}).get("bass")
        zone_data.tone_treble = zone.get("tone_control", {}).get("treble")

        zone_data.dialogue_level = zone.get("dialogue_level")
        zone_data.dialogue_lift = zone.get("dialogue_lift")
        zone_data.dts_dialogue_control = zone.get("dts_dialogue_control")

        zone_data.link_audio_delay = zone.get("link_audio_delay")
        zone_data.link_audio_quality = zone.get("link_audio_quality")
        zone_data.link_control = zone.get("link_control")

        self.data.zones[zone_id] = zone_data
        await self._update_input(zone_id, zone.get("input"))

    async def _fetch_cd(self):
        """Fetch CD play info."""
        _LOGGER.debug("Fetching cd...")
        info = await self.device.request_json(CD.get_play_info())

        self.data.cd_device_status = info.get("device_status")
        self.data.cd_playback = info.get("playback")
        self.data.cd_repeat = info.get("repeat")
        self.data.cd_repeat_available = info.get("repeat_available", [])
        self.data.cd_shuffle = info.get("shuffle")
        self.data.cd_shuffle_available = info.get("shuffle_available", [])
        self.data.cd_play_time = info.get("play_time")
        self.data.cd_play_time_updated = datetime.now(timezone.utc)
        self.data.cd_total_time = info.get("total_time")
        self.data.cd_disc_time = info.get("disc_time")
        self.data.cd_track_number = info.get("track_number")
        self.data.cd_total_tracks = info.get("total_tracks")
        self.data.cd_artist = info.get("artist") or None
        self.data.cd_album = info.get("album") or None
        self.data.cd_track = info.get("track") or None

    async def _fetch_distribution_data(self):
        _LOGGER.debug("Fetching Distribution data...")
        distribution_info = await self._request_data(Dist.get_distribution_info())
        if distribution_info is None:
            return
        self._distribution_info = distribution_info
        self.data.last_group_role = self.data.group_role
        self.data.last_group_id = self.data.group_id
        self.data.group_id = self._distribution_info.get("group_id", None)
        self.data.group_name = self._distribution_info.get("group_name", None)
        self.data.group_role = self._distribution_info.get("role", None)
        self.data.group_server_zone = self._distribution_info.get("server_zone", None)
        self.data.group_client_list = [
            client.get("ip_address", "") for client in self._distribution_info.get("client_list", [])
        ]
        if not self.data.group_update_lock.locked():
            for cb in self._group_update_callbacks:
                await cb()

    async def _fetch_clock_data(self):
        _LOGGER.debug("Fetching Clock data...")
        clock_info = await self._request_data(Clock.get_clock_settings())
        if clock_info is None:
            return
        self._clock_info = clock_info

        self.data.alarm_on = self._clock_info.get("alarm", {}).get("alarm_on", False)
        self.data.alarm_volume = self._clock_info.get("alarm", {}).get("volume", None)
        self.data.alarm_mode = self._clock_info.get("alarm", {}).get("mode", None)

        days = []
        if DeviceFeature.ALARM_WEEKLY in self.features:
            days += ALARM_WEEK_DAYS

        if DeviceFeature.ALARM_ONEDAY in self.features:
            days += [ALARM_ONEDAY]

        for day in days:
            if day not in self.data.alarm_details:
                self.data.alarm_details[day] = MusicCastAlarmDetails()

            day_info = self._clock_info.get("alarm", {}).get(day, {})
            time_str = day_info.get("time")
            if isinstance(time_str, str):
                time_str = f"{time_str[:2]}:{time_str[2:]}"

            self.data.alarm_details[day].enabled = day_info.get("enable")
            self.data.alarm_details[day].beep = day_info.get("beep")
            self.data.alarm_details[day].time = time_str
            self.data.alarm_details[day].playback_type = day_info.get("playback_type")
            self.data.alarm_details[day].resume_input = day_info.get("resume", {}).get("input")
            self.data.alarm_details[day].preset = day_info.get("preset", {}).get("num")
            self.data.alarm_details[day].preset_type = day_info.get("preset", {}).get("type")
            self.data.alarm_details[day].preset_info = (
                day_info.get("preset", {}).get("netusb_info", {})
                if self.data.alarm_details[day].preset_type == "netusb"
                else day_info.get("preset", {}).get("tuner_info", {})
            )

    async def _fetch_func_status(self):
        _LOGGER.debug("Fetching func status...")

        func_status = await self._request_data(System.get_func_status())
        if func_status is None:
            return
        self._func_status = func_status

        if DeviceFeature.SPEAKER_A in self.features:
            self.data.speaker_a = self._func_status.get("speaker_a")

        if DeviceFeature.SPEAKER_B in self.features:
            self.data.speaker_b = self._func_status.get("speaker_b")

        for num, feature in HDMI_OUT_FEATURES.items():
            if feature in self.features:
                self.data.hdmi_out[num] = self._func_status.get(f"hdmi_out_{num}")

        if DeviceFeature.SPEAKER_PATTERN in self.features:
            raw = self._func_status.get("speaker_pattern")
            self.data.speaker_pattern = int(raw) if raw is not None else None

        if DeviceFeature.PARTY_MODE in self.features:
            # Not from the zones' "party_enable": it is off for zones that are
            # not a party mode target.
            self.data.party_enable = self._func_status.get("party_mode")

        if DeviceFeature.DIMMER in self.features and "dimmer" in self._func_status and self.data.dimmer:
            self.data.dimmer.dimmer_current = self._func_status.get("dimmer")

    async def fetch(self):
        """Fetch data from musiccast device."""
        await self.fetch_network_status()

        # The setup reads below are cached once they succeed, so an error must raise (and be retried on the next
        # fetch) rather than be cached.
        if not self._device_info:
            self._device_info = await self._require_data(System.get_device_info())

            self.data.device_id = self._device_info.get("device_id")
            self.data.model_name = self._device_info.get("model_name")
            self.data.system_version = self._device_info.get("system_version")
            self.data.api_version = self._device_info.get("api_version")
            self.data.category = Category(self._device_info.get("category_code", 0))

        # Zone names are only read in the run-once features block below, so the first name text read is required.
        if self._name_text is None:
            self._name_text = await self._require_data(System.get_name_text(None))
        elif (name_text := await self._request_data(System.get_name_text(None))) is not None:
            self._name_text = name_text
        zone_names = {zone.get("id"): zone.get("text") for zone in self._name_text.get("zone_list", [])}

        if not self._features:
            self._features = await self._require_data(System.get_features())

            # feature flags from func list
            for feature in self._features.get("system", {}).get("func_list", []):
                feature_bit = DEVICE_FUNC_LIST_TO_FEATURE_MAPPING.get(feature)

                if feature_bit:
                    self.features |= feature_bit
                else:
                    _LOGGER.info(
                        "The model %s supports the feature %s which is not known to aiomusiccast. Please consider "
                        "opening an issue on GitHub to tell us about this feature so we can implement it.",
                        self.data.model_name,
                        feature,
                    )

            self._zone_ids = [zone.get("id") for zone in self._features.get("zone", [])]
            self.data.web_control_url = self._features.get("system", {}).get("web_control_url")

            for zone in self._features.get("zone", []):
                zone_id = zone.get("id")

                zone_data: MusicCastZoneData = self.data.zones.get(zone_id, MusicCastZoneData())

                zone_data.sound_program_list = zone.get("sound_program_list", [])

                zone_data.tone_control_mode_list = zone.get("tone_control_mode_list", ["manual"])
                zone_data.surr_decoder_type_list = zone.get("surr_decoder_type_list", None)
                zone_data.link_control_list = zone.get("link_control_list", None)
                zone_data.link_audio_delay_list = zone.get("link_audio_delay_list", None)
                zone_data.link_audio_quality_list = zone.get("link_audio_quality_list", None)
                zone_data.equalizer_mode_list = zone.get("equalizer_mode_list", ["manual"])
                zone_data.actual_volume_mode_list = zone.get("actual_volume_mode_list", [])
                # The lists also hold relative commands, which are no states.
                zone_data.auro_3d_listening_mode_list = [
                    mode for mode in zone.get("auro_3d_listening_mode_list", []) if mode not in RELATIVE_OPTIONS
                ]
                zone_data.auro_matic_preset_list = [
                    preset for preset in zone.get("auro_matic_preset_list", []) if preset not in RELATIVE_OPTIONS
                ]
                zone_data.scene_num = zone.get("scene_num", 0)

                for range_step in zone.get("range_step", []):
                    current = RangeStep()
                    current.minimum = range_step.get("min")
                    current.maximum = range_step.get("max")
                    current.step = range_step.get("step")
                    zone_data.range_step[range_step.get("id")] = current

                zone_data.input_list = zone.get("input_list", [])
                zone_data.func_list = zone.get("func_list")

                zone_data.name = zone_names.get(zone_id)

                for feature in zone_data.func_list:
                    feature_bit = ZONE_FUNC_LIST_TO_FEATURE_MAPPING.get(feature)

                    if feature_bit:
                        zone_data.features |= feature_bit
                    else:
                        _LOGGER.info(
                            "Zone %s of model %s supports the feature %s which is not known to aiomusiccast. Please "
                            "consider opening an issue on GitHub to tell us about this feature so we can implement it.",
                            zone_id,
                            self.data.model_name,
                            feature,
                        )

                if ZoneFeature.VOLUME in zone_data.features:
                    range_volume = next(item for item in zone.get("range_step") if item["id"] == "volume")

                    zone_data.min_volume = range_volume.get("min")
                    zone_data.max_volume = range_volume.get("max")

                self.data.zones[zone_id] = zone_data

            for func in self._features.get("netusb", {}).get("func_list", []):
                if feature_bit := NETUSB_FUNC_LIST_TO_FEATURE_MAPPING.get(func):
                    self.features |= feature_bit

            tuner_features = self._features.get("tuner", {})
            self.data.tuner_preset_type = tuner_features.get("preset", {}).get("type")
            self.data.tuner_bands = [
                band for band in tuner_features.get("func_list", []) if band in ("am", "fm", "dab")
            ]

            if "clock" in self._features:
                clock_features = self._features.get("clock", {})
                if "alarm" in clock_features.get("func_list", []):
                    if ALARM_ONEDAY in clock_features.get("alarm_mode_list", []):
                        self.features |= DeviceFeature.ALARM_ONEDAY
                    if ALARM_WEEKLY in clock_features.get("alarm_mode_list", []):
                        self.features |= DeviceFeature.ALARM_WEEKLY

                if "date_and_time" in clock_features.get("func_list", []):
                    self.features |= DeviceFeature.CLOCK

                for value_range in clock_features.get("range_step", []):
                    if value_range.get("id") == "alarm_volume":
                        self.data.alarm_volume_range = (
                            value_range.get("min", 0),
                            value_range.get("max", 0),
                        )
                        self.data.alarm_volume_step = value_range.get("step", 1)

                    if value_range.get("id") == "alarm_fade":
                        self.data.alarm_fade_range = (
                            value_range.get("min", 0),
                            value_range.get("max", 0),
                        )
                        self.data.alarm_fade_step = value_range.get("step", 1)

                self.data.alarm_preset_list = clock_features.get("alarm_preset_list", [])
                self.data.alarm_resume_input_list = clock_features.get("alarm_input_list", [])

        if any(source.get("id") == "cd" for source in self._features.get("system", {}).get("input_list", [])):
            self.features |= DeviceFeature.CD

        self.data.input_names = {
            source.get("id"): source.get("text") for source in self._name_text.get("input_list", [])
        }

        self.data.sound_program_names = {
            program.get("id"): program.get("text") for program in self._name_text.get("sound_program_list", [])
        }

        netusb_features = self._features.get("netusb", {})
        if "netusb" in self._features and netusb_features.get("func_list"):
            await self._fetch_netusb()
            await self._fetch_netusb_presets()

        if "tuner" in self._features:
            await self._fetch_tuner()
        if DeviceFeature.CD in self.features:
            await self._fetch_cd()
        await self._fetch_distribution_data()
        if DeviceFeature.ALARM_ONEDAY in self.features or DeviceFeature.ALARM_WEEKLY in self.features:
            await self._fetch_clock_data()

        for zone in self._zone_ids:
            await self._fetch_zone(zone)
            await self._fetch_signal_info(zone)

        ranges = self._features.get("system").get("range_step")

        if DeviceFeature.DIMMER in self.features and ranges:
            dimmer_range = next(filter(lambda x: x.get("id") == "dimmer", ranges))
            self.data.dimmer = Dimmer(dimmer_range.get("min"), dimmer_range.get("max"), dimmer_range.get("step"), 0)

        if DeviceFeature.SPEAKER_PATTERN in self.features:
            num_patterns = self._features.get("system", {}).get("speaker_pattern_num", 0)
            self.data.speaker_pattern_list = list(range(1, num_patterns + 1))

        await self._fetch_func_status()

    def build_capabilities(self):
        """Build capabilities for the device and its zones."""
        self.data.capabilities = build_device_capabilities(self)

        for zone_id in self.data.zones:
            self.data.zones[zone_id].capabilities = build_zone_capabilities(self, zone_id)

    # -----Commands-----
    async def turn_on(self, zone_id):
        """Turn the media player on."""
        await self.device.request(Zone.set_power(zone_id, "on"))

    async def turn_off(self, zone_id):
        """Turn the media player off."""
        await self.device.request(Zone.set_power(zone_id, "standby"))

    async def mute_volume(self, zone_id, mute):
        """Mute the volume."""
        await self.device.request(Zone.set_mute(zone_id, mute))

    async def set_volume_level(self, zone_id, volume):
        """Set the volume level, range 0..1."""
        vol = (
            self.data.zones[zone_id].min_volume
            + (self.data.zones[zone_id].max_volume - self.data.zones[zone_id].min_volume) * volume
        )

        await self.device.request(Zone.set_volume(zone_id, round(vol), 1))

    async def volume_up(self, zone_id, step=None):
        """Increase volume by the provided step or the default step."""

        await self.device.request(Zone.set_volume(zone_id, "up", step))

    async def volume_down(self, zone_id, step=None):
        """Decrease volume by the provided step or the default step."""

        await self.device.request(Zone.set_volume(zone_id, "down", step))

    @_check_feature(ZoneFeature.TONE_CONTROL)
    async def set_tone_control(self, zone_id, mode=None, bass=None, treble=None):
        """Set treble, bass, mode using tone_control."""
        await self.device.request(Zone.set_tone_control(zone_id, mode, bass, treble))

    @_check_feature(ZoneFeature.EQUALIZER)
    async def set_equalizer(self, zone_id, mode=None, low=None, mid=None, high=None):
        """Set low, mid, high, mode using equalizer."""
        await self.device.request(Zone.set_equalizer(zone_id, mode, low, mid, high))

    @_check_feature(ZoneFeature.DIALOGUE_LEVEL)
    async def set_dialogue_level(self, zone_id, level):
        """Adjust the dialogue level for the zone."""
        await self.device.request(Zone.set_dialogue_level(zone_id, level))

    @_check_feature(ZoneFeature.DIALOGUE_LIFT)
    async def set_dialogue_lift(self, zone_id, level):
        """Set the vertical position of the dialogues."""
        await self.device.request(Zone.set_dialogue_lift(zone_id, level))

    @_check_feature(ZoneFeature.DTS_DIALOGUE_CONTROL)
    async def set_dts_dialogue_control(self, zone_id, value):
        """Adjust the dialogue level for DTS sound programs."""
        await self.device.request(Zone.set_dts_dialogue_control(zone_id, value))

    @_check_feature(ZoneFeature.EXTRA_BASS)
    async def set_extra_bass(self, zone_id, value):
        """Set extra bass for a higher bass level."""
        await self.device.request(Zone.set_extra_bass(zone_id, value))

    @_check_feature(ZoneFeature.BASS_EXTENSION)
    async def set_bass_extension(self, zone_id, value):
        """Set bass extension for a higher bass level."""
        await self.device.request(Zone.set_bass_extension(zone_id, value))

    @_check_feature(ZoneFeature.ENHANCER)
    async def set_enhancer(self, zone_id, value):
        """Enable or disable the audio enhancer for the device."""
        await self.device.request(Zone.set_enhancer(zone_id, value))

    @_check_feature(DeviceFeature.PARTY_MODE)
    async def set_party_mode(self, value):
        """Set the party mode."""
        await self.device.request(System.set_partymode(value))

    @_check_feature(ZoneFeature.ADAPTIVE_DRC)
    async def set_adaptive_drc(self, zone_id, value):
        """Set the dynamic range control."""
        await self.device.request(Zone.set_adaptive_drc(zone_id, value))

    @_check_feature(ZoneFeature.PURE_DIRECT)
    async def set_pure_direct(self, zone_id, value):
        """Set pure direct mode to pass through the signal."""
        await self.device.request(Zone.set_pure_direct(zone_id, value))

    @_check_feature(ZoneFeature.LINK_AUDIO_DELAY)
    async def set_link_audio_delay(self, zone_id, option):
        """Select if lip sync or sync of multi room is preferred."""
        await self.device.request(Zone.set_link_audio_delay(zone_id, option))

    @_check_feature(ZoneFeature.LINK_AUDIO_QUALITY)
    async def set_link_audio_quality(self, zone_id, option):
        """Set the audio quality for musiccast linked speakers."""
        await self.device.request(Zone.set_link_audio_quality(zone_id, option))

    @_check_feature(ZoneFeature.LINK_CONTROL)
    async def set_link_control(self, zone_id, option):
        """Set link control."""
        await self.device.request(Zone.set_link_control(zone_id, option))

    @_check_feature(ZoneFeature.SURR_DECODER_TYPE)
    async def set_surround_decoder(self, zone_id, option):
        """Set surround decoder for sound mode 'surr_decoder'."""
        await self.device.request(Zone.set_surr_decoder_type(zone_id, option))

    @_check_feature(DeviceFeature.DIMMER)
    async def set_dimmer(self, dimmer: int):
        """Set the dimmer on the device."""
        self.data.dimmer.check(dimmer)

        await self.device.request(System.set_dimmer(dimmer))

    async def netusb_play(self):
        await self.device.request(NetUSB.set_playback("play"))

    async def netusb_pause(self):
        await self.device.request(NetUSB.set_playback("pause"))

    async def netusb_stop(self):
        await self.device.request(NetUSB.set_playback("stop"))

    async def netusb_seek(self, position: float):
        """Seek to position (seconds) in the netusb track playing.

        This includes URLs played with play_url_media(seekable=True).
        """
        if not self.netusb_seekable:
            raise MusicCastUnsupportedException("The track playing does not allow seeking")
        if self.data.netusb_total_time and not 0 <= position <= self.data.netusb_total_time:
            raise MusicCastException(
                f"Position {position} is not within the track (0 to {self.data.netusb_total_time})"
            )
        await self.device.request(NetUSB.set_play_position(position))
        self.data.netusb_play_time = int(position)
        self.data.netusb_play_time_updated = datetime.now(timezone.utc)

    async def netusb_shuffle(self, shuffle: bool):
        if self.data.api_version < 1.19:
            if (self.data.netusb_shuffle == "on") != shuffle:
                await self.device.request(NetUSB.toggle_shuffle())
        else:
            await self.device.request(NetUSB.set_shuffle("on" if shuffle else "off"))

    @_check_feature(DeviceFeature.SPEAKER_A)
    async def set_speaker_a(self, speaker_a: bool):
        """Set speaker a."""
        await self.device.request(System.set_speaker_a(speaker_a))

    @_check_feature(DeviceFeature.SPEAKER_B)
    async def set_speaker_b(self, speaker_b: bool):
        """Set speaker b."""
        await self.device.request(System.set_speaker_b(speaker_b))

    @_check_feature(DeviceFeature.SPEAKER_PATTERN)
    async def set_speaker_pattern(self, num: int):
        """Set the speaker pattern."""
        await self.device.request(System.set_speaker_pattern(num))

    @_check_feature(ZoneFeature.SUBWOOFER_VOLUME)
    async def set_subwoofer_volume(self, zone_id, level):
        """Set the level of the subwoofer volume."""
        await self.device.request(Zone.set_subwoofer_volume(zone_id, level))

    @_check_feature(ZoneFeature.CLEAR_VOICE)
    async def set_clear_voice(self, zone_id, value):
        """Set clear voice option."""
        await self.device.request(Zone.set_clear_voice(zone_id, value))

    @_check_feature(ZoneFeature.SURROUND_3D)
    async def set_surround_3d(self, zone_id, value):
        """Set 3d surround option."""
        await self.device.request(Zone.set_surround_3d(zone_id, value))

    @_check_feature(ZoneFeature.SURROUND_AI)
    async def set_surround_ai(self, zone_id, value):
        """Set surround AI option."""
        await self.device.request(Zone.set_surround_ai(zone_id, value))

    @_check_feature(ZoneFeature.ADAPTIVE_DSP_LEVEL)
    async def set_adaptive_dsp_level(self, zone_id, value):
        """Set Adaptive DSP Level."""
        await self.device.request(Zone.set_adaptive_dsp_level(zone_id, value))

    @_check_feature(ZoneFeature.MONO)
    async def set_mono(self, zone_id, value):
        """Set mono output."""
        await self.device.request(Zone.set_mono(zone_id, value))

    @_check_feature(ZoneFeature.BALANCE)
    async def set_balance(self, zone_id, value: int):
        """Set the left/right balance."""
        await self.device.request(Zone.set_balance(zone_id, value))

    @_check_feature(ZoneFeature.ACTUAL_VOLUME)
    async def set_actual_volume_db(self, zone_id, value: float):
        """Set the volume in dB."""
        await self.device.request(Zone.set_actual_volume(zone_id, "db", value))

    @_check_feature(ZoneFeature.AURO_3D_LISTENING_MODE)
    async def set_auro_3d_listening_mode(self, zone_id, mode: str):
        """Set the Auro-3D listening mode."""
        await self.device.request(Zone.set_auro_3d_listening_mode(zone_id, mode))

    @_check_feature(ZoneFeature.AURO_MATIC_PRESET)
    async def set_auro_matic_preset(self, zone_id, preset: str):
        """Set the Auro-Matic preset."""
        await self.device.request(Zone.set_auro_matic_preset(zone_id, preset))

    @_check_feature(ZoneFeature.AURO_MATIC_STRENGTH)
    async def set_auro_matic_strength(self, zone_id, value: int):
        """Set the Auro-Matic strength."""
        await self.device.request(Zone.set_auro_matic_strength(zone_id, value))

    @_check_feature(ZoneFeature.SCENE)
    async def recall_scene(self, zone_id, num: int):
        """Recall scene num (1 to the zone's scene_num)."""
        scene_num = self.data.zones[zone_id].scene_num
        if not 1 <= num <= scene_num:
            raise MusicCastException(f"Scene {num} is not in the range 1 to {scene_num}")
        await self.device.request(Zone.recall_scene(zone_id, num))

    async def set_hdmi_out(self, num: int, value: bool):
        """Turn HDMI output num (1-3) on or off."""
        feature = HDMI_OUT_FEATURES.get(num)
        if feature is None or feature not in self.features:
            raise MusicCastUnsupportedException(f"HDMI out {num} is not supported")
        setter = {1: System.set_hdmi_out_1, 2: System.set_hdmi_out_2, 3: System.set_hdmi_out_3}[num]
        await self.device.request(setter(value))

    @_check_feature(DeviceFeature.SYSTEM_REBOOT)
    async def reboot(self):
        """Restart the device."""
        await self.device.request(System.request_system_reboot())

    @_check_feature(DeviceFeature.NETWORK_REBOOT)
    async def reboot_network_module(self):
        """Restart only the network module (streaming, DLNA)."""
        await self.device.request(System.request_network_reboot())

    async def select_sound_mode(self, zone_id, sound_mode):
        """Select sound mode."""
        await self.device.request(Zone.set_sound_program(zone_id, sound_mode))

    async def netusb_previous_track(self):
        await self.device.request(NetUSB.set_playback("previous"))

    async def netusb_next_track(self):
        await self.device.request(NetUSB.set_playback("next"))

    @_check_feature(DeviceFeature.CD)
    async def cd_play(self):
        """Play the CD."""
        await self.device.request(CD.set_playback("play"))

    @_check_feature(DeviceFeature.CD)
    async def cd_pause(self):
        """Pause the CD."""
        await self.device.request(CD.set_playback("pause"))

    @_check_feature(DeviceFeature.CD)
    async def cd_stop(self):
        """Stop the CD."""
        await self.device.request(CD.set_playback("stop"))

    @_check_feature(DeviceFeature.CD)
    async def cd_previous_track(self):
        """Go to the previous track (or the start of this one)."""
        await self.device.request(CD.set_playback("previous"))

    @_check_feature(DeviceFeature.CD)
    async def cd_next_track(self):
        """Go to the next track."""
        await self.device.request(CD.set_playback("next"))

    @_check_feature(DeviceFeature.CD)
    async def cd_select_track(self, num: int):
        """Play track num (1 to cd_total_tracks)."""
        total = self.data.cd_total_tracks
        if not total or not 1 <= num <= total:
            raise MusicCastException(f"Track {num} is not on the disc ({total or 0} tracks)")
        await self.device.request(CD.set_playback("track_select", num))

    @_check_feature(DeviceFeature.CD)
    async def cd_toggle_tray(self):
        """Open or close the tray."""
        await self.device.request(CD.toggle_tray())

    @_check_feature(DeviceFeature.CD)
    async def cd_toggle_repeat(self):
        """Switch to the next repeat mode (cd_repeat_available)."""
        await self.device.request(CD.toggle_repeat())

    @_check_feature(DeviceFeature.CD)
    async def cd_toggle_shuffle(self):
        """Switch to the next shuffle mode (cd_shuffle_available)."""
        await self.device.request(CD.toggle_shuffle())

    async def tuner_previous_station(self):
        if self.data.band in ("fm", "am"):
            await self.device.request(Tuner.set_freq(self.data.band, "auto_down", 0))
        elif self.data.band == "dab":
            await self.device.request(Tuner.set_dab_service("previous"))

    async def tuner_next_station(self):
        if self.data.band in ("fm", "am"):
            await self.device.request(Tuner.set_freq(self.data.band, "auto_up", 0))
        elif self.data.band == "dab":
            await self.device.request(Tuner.set_dab_service("next"))

    async def netusb_repeat(self, mode: str):
        """Set the repeat mode for NetUSB playback."""
        if self.data.api_version < 1.19:
            if self.data.netusb_repeat not in {mode, "one"}:
                await self.device.request(NetUSB.toggle_repeat())
        else:
            await self.device.request(NetUSB.set_repeat(mode))

    async def select_source(self, zone_id, source, mode=""):
        await self.device.request(Zone.set_input(zone_id, source, mode))

    async def recall_netusb_preset(self, zone_id, preset):
        """Play the selected preset."""
        await self.device.get(NetUSB.recall_preset(zone_id, preset))

    async def store_netusb_preset(self, preset):
        """Play the selected preset."""
        await self.device.get(NetUSB.store_preset(preset))

    # -----Device lists-----

    async def _read_pages(self, url: Callable[[int], str], key: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Read a paged list; return its entries and the last page."""
        entries: list[dict[str, Any]] = []
        page: dict[str, Any] = {}
        for _ in range(MAX_LIST_PAGES):
            page = await self.device.request_json(url(len(entries)))
            lines = page.get(key) or []
            entries += lines
            if not lines or len(entries) >= (page.get("max_line") or 0):
                break
        return entries, page

    @_check_feature(DeviceFeature.PLAY_QUEUE)
    async def get_play_queue(self) -> MusicCastPlayQueue:
        """Return the play queue (what the device plays next)."""
        entries, page = await self._read_pages(NetUSB.get_play_queue, "track_info")
        playing = page.get("playing_index")
        return MusicCastPlayQueue(
            items=[_list_item(index, entry) for index, entry in enumerate(entries)],
            playing_index=playing if isinstance(playing, int) and playing >= 0 else None,
        )

    @_check_feature(DeviceFeature.PLAY_QUEUE)
    async def play_queue_item(self, zone_id, index: int):
        """Play the queue from entry index (counted from 0)."""
        await self.device.request(NetUSB.manage_play_queue("play", index, zone_id))

    @_check_feature(DeviceFeature.PLAY_QUEUE)
    async def remove_play_queue_item(self, zone_id, index: int):
        """Remove entry index (counted from 0) from the queue."""
        await self.device.request(NetUSB.manage_play_queue("remove", index, zone_id))

    @_check_feature(DeviceFeature.PLAY_QUEUE)
    async def clear_play_queue(self):
        """Empty the play queue."""
        await self.device.request(NetUSB.clear_play_queue())

    @_check_feature(DeviceFeature.RECENT_INFO)
    async def get_recent_items(self) -> list[MusicCastListItem]:
        """Return the recently played items.

        Play one with recall_recent_item.

        Unused slots (no text or input "unknown") are left out; index
        stays the position on the device.
        """
        result = await self.device.request_json(NetUSB.get_recent_info())
        return [
            _list_item(index, entry)
            for index, entry in enumerate(result.get("recent_info") or [])
            if entry.get("text") and entry.get("input") not in (None, "", "unknown")
        ]

    @_check_feature(DeviceFeature.RECENT_INFO)
    async def recall_recent_item(self, zone_id, index: int):
        """Play a recently played item.

        index counts from 0, as MusicCastListItem.index of
        get_recent_items.
        """
        await self.device.request(NetUSB.recall_recent_item(zone_id, index + 1))

    @_check_feature(DeviceFeature.MC_PLAYLIST)
    async def get_mc_playlist_names(self) -> list[str]:
        """Return the MusicCast playlist names; bank 1 is the first."""
        result = await self.device.request_json(NetUSB.get_mc_playlist_name())
        return list(result.get("name_list") or [])

    @_check_feature(DeviceFeature.MC_PLAYLIST)
    async def get_mc_playlist(self, bank: int) -> list[MusicCastListItem]:
        """Return the tracks of a MusicCast playlist (bank from 1)."""
        entries, _ = await self._read_pages(lambda index: NetUSB.get_mc_playlist(bank, index), "track_info")
        return [_list_item(index, entry) for index, entry in enumerate(entries)]

    @_check_feature(DeviceFeature.MC_PLAYLIST)
    async def play_mc_playlist(self, zone_id, bank: int, index: int = 0):
        """Play a MusicCast playlist (bank from 1) from track index."""
        await self.device.request(NetUSB.manage_mc_playlist(bank, "play", index, zone_id))

    @property
    def tuner_preset_bands(self) -> list[str]:
        """Return the bands to read presets of: ["common"] or one per band."""
        if self.data.tuner_preset_type == "common":
            return ["common"]
        return list(self.data.tuner_bands)

    async def get_tuner_presets(self, band: str) -> list[MusicCastTunerPreset]:
        """Return the stored presets of a band of tuner_preset_bands."""
        if band not in self.tuner_preset_bands:
            raise MusicCastUnsupportedException(f"No tuner presets for band {band}")
        result = await self.device.request_json(Tuner.get_preset_info(band))
        return [
            MusicCastTunerPreset(
                num=num,
                band=entry.get("band"),
                number=entry.get("number") or 0,
                text=(entry.get("text") or "").strip(),
            )
            for num, entry in enumerate(result.get("preset_info") or [], 1)
            if entry.get("band") not in (None, "", "unknown")
        ]

    async def recall_tuner_preset(self, zone_id, band: str, num: int):
        """Play tuner preset num (from 1) of a band."""
        if band not in self.tuner_preset_bands:
            raise MusicCastUnsupportedException(f"No tuner presets for band {band}")
        await self.device.request(Tuner.recall_preset(zone_id, band, num))

    async def set_sleep_timer(self, zone_id, sleep_time=0):
        """Set sleep time."""
        sleep_time = math.ceil(sleep_time / 30) * 30
        await self.device.get(Zone.set_sleep(zone_id, sleep_time))

    async def configure_alarm(
        self,
        alarm_on: bool | None = None,
        volume: float | None = None,
        alarm_time: time | str | None = None,
        source: str | None = None,
        mode: str | None = None,
        day: str | None = None,
        enable_day: bool | None = None,
        beep: bool | None = None,
    ) -> None:
        """Configure an alarm.

        Parameters
        ----------
        alarm_on : Any
            Define whether the alarm should be turned on (bool)
        volume : Any
            Alarm volume 0..1 (float)
        alarm_time : Any
            Alarm time in str in hh:mm form or as time object (valid only with mode and day)
        source : Any
            Source for the alarm in PLAYBACKTYPE:SOURCE[:ID] form e.g. preset:netusb:2
            (valid only with mode and day)
        mode : Any
            'oneday' or 'weekly' must be set together with day
        day : Any
            Must be set with mode
        enable_day : Any
            Define whether to enable the alarm for the defined day (valid only with mode and day)
        beep : Any
            Define to enable the beep mode (valid only with mode and day)
        """
        resume_input = None
        preset_type = None
        preset_num = None
        playback_type = None

        if day is None or mode is None:
            assert source is None, "if no day or mode is defined, the source cannot be set"
            assert alarm_time is None, "if no day or mode is defined, the alarm_time cannot be set"
            assert enable_day is None, "if no day or mode is defined, the enable_day cannot be set"
            assert beep is None, "if no day or mode is defined, the beep cannot be set"
            assert day is None, "day must not be defined without mode"
            assert mode is None, "mode must not be defined without day"
        else:
            # For some reason beep can only be set, if the alarm time or source are send together with it.
            # To ensure that this is working as expected in all cases, the alarm time will always be send with details.
            alarm_time = alarm_time if alarm_time is not None else self.data.alarm_details[day].time

        if source is not None:
            source_parts = source.split(":")
            if len(source_parts) > 0 and source_parts[0] != "":
                playback_type = source_parts[0]
                if playback_type == "resume":
                    resume_input = source_parts[1]
                elif playback_type == "preset":
                    preset_type = source_parts[1]
                    preset_num = int(source_parts[2])

        if volume is not None:
            volume = (
                self.data.alarm_volume_range[0]
                + (self.data.alarm_volume_range[1] - self.data.alarm_volume_range[0]) * volume
            )
            volume = self.data.alarm_volume_step * round(volume / self.data.alarm_volume_step)

        if isinstance(alarm_time, str) and alarm_time.find(":") != -1:
            time_parts = alarm_time.split(":")
            alarm_time = time_parts[0] + time_parts[1]

        if isinstance(alarm_time, time):
            alarm_time = alarm_time.strftime("%H%M")

        await self.device.post(
            *Clock.set_alarm_settings(
                alarm_on=alarm_on,
                volume=volume,
                mode=mode,
                day=day,
                playback_type=playback_type,
                alarm_time=alarm_time,
                preset_num=preset_num,
                preset_type=preset_type,
                enable=enable_day,
                resume_input=resume_input,
                beep=beep,
            )
        )

    # -----NetUSB Browsing-----
    async def get_list_info(self, source, start_index):
        return await self.device.request_json(NetUSB.get_list_info(source, start_index, 8, "en", "main"))

    async def select_list_item(self, item, zone_id):
        await self.device.request(NetUSB.set_list_control("main", "select", item, zone_id))

    async def return_in_list(self, zone_id):
        await self.device.request(NetUSB.set_list_control("main", "return", "", zone_id))

    async def play_list_media(self, item, zone_id):
        await self.device.request(NetUSB.set_list_control("main", "play", item, zone_id))

    async def enqueue_list_media(self, item, zone_id, mode: str):
        """Queue entry item of the current list: play_now, play_next or add_to_queue."""
        await self.device.request(NetUSB.manage_list("main", mode, item, zone_id))

    async def search_list_item(self, search_string, item):
        """Run a search on a list entry that is capable of search.

        The device enters the entry with the search applied, like selecting
        it with ``select_list_item``.
        """
        return await self.device.request_json(NetUSB.set_search_string(search_string, "main", int(item)))

    async def play_url_media(
        self,
        zone_id,
        media_url,
        title,
        mime_type=None,
        *,
        artist: str | None = None,
        album: str | None = None,
        image_url: str | None = None,
        duration: float | None = None,
        size: int | None = None,
        seekable: bool = False,
    ):
        """Play a URL on the device's DLNA renderer.

        Parameters
        ----------
        zone_id
            Zone to play in; it is switched to the server input.
        media_url
            URL of the media.
        title
            Title the device shows.
        mime_type
            MIME type of the media; guessed from the URL if not given.
        artist, album, image_url
            Further metadata the device shows (image_url: cover art).
        duration
            Length in seconds. With it, the device shows the progress.
        size
            Size in bytes.
        seekable
            Whether the server supports range requests, so that the device
            can seek (see netusb_seek).
        """
        await self.select_source(zone_id, "server", "autoplay_disabled")

        await self.device.dlna_avt_request("Stop", {"InstanceID": 0})

        if not mime_type:
            mime_type, _ = mimetypes.guess_type(media_url)

        if not mime_type:
            mime_type = "application/octet-stream"

        obj_class = None
        for mime, upnp in MIME_TYPE_UPNP_CLASS.items():
            if mime_type.startswith(mime):
                obj_class = upnp
                break

        if not obj_class:
            obj_class = "object.item"

        res_attributes = f'protocolInfo="http-get:*:{escape(mime_type)}:{DLNA_SEEKABLE_FLAGS if seekable else "*"}"'
        if duration:
            res_attributes += f' duration="{_hms(duration)}.000"'
        if size:
            res_attributes += f' size="{int(size)}"'

        fields = [f"<dc:title>{escape(title)}</dc:title>"]
        if artist:
            fields.append(f"<dc:creator>{escape(artist)}</dc:creator>")
            fields.append(f"<upnp:artist>{escape(artist)}</upnp:artist>")
        if album:
            fields.append(f"<upnp:album>{escape(album)}</upnp:album>")
        if image_url:
            fields.append(f"<upnp:albumArtURI>{escape(image_url)}</upnp:albumArtURI>")

        meta = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns:sec="http://www.sec.co.kr/">'
            '<item id="0" parentID="-1" restricted="false">' + "".join(fields) + f"<upnp:class>{obj_class}</upnp:class>"
            f"<res {res_attributes}>{escape(media_url)}</res>"
            "</item>"
            "</DIDL-Lite>"
        )

        await self.device.dlna_avt_request(
            "SetAVTransportURI",
            {
                "InstanceID": 0,
                "CurrentURI": escape(media_url),
                "CurrentURIMetaData": escape(meta),
            },
        )

        await self.device.dlna_avt_request(
            "Play",
            {
                "InstanceID": 0,
                "Speed": 1,
            },
        )

    async def _dlna(self, action: str, args: dict[str, Any]) -> str:
        """Send an AVTransport action; return the response body."""

        async def request() -> tuple[int, str]:
            response = await self.device.dlna_avt_request(action, args)
            return response.status, await response.text()

        try:
            status, text = await asyncio.wait_for(request(), DLNA_TIMEOUT)
        except (ClientError, asyncio.TimeoutError) as err:
            raise MusicCastConnectionException(f"DLNA {action} failed: {err!r}") from err
        if status >= 400:
            raise MusicCastException(f"DLNA {action} was refused (HTTP {status})")
        return text

    # -----Properties-----

    @property
    def web_page_url(self) -> str | None:
        """Return the URL of the device's web page, if it has one."""
        path = self.data.web_control_url
        if not path:
            return None
        return f"http://{self.ip}{path if path.startswith('/') else '/' + path}"

    @property
    def media_image_url(self) -> str:
        """Return the image url of current playing media."""
        return f"http://{self.device.ip}{self.data.netusb_albumart_url}" if self.data.netusb_albumart_url else ""

    @property
    def tuner_media_title(self) -> str | None:
        if self.data.band == "dab":
            return self.data.dab_dls
        if self.data.rds_text_a == "" and self.data.rds_text_b != "":
            return self.data.rds_text_b
        if self.data.rds_text_a != "" and self.data.rds_text_b == "":
            return self.data.rds_text_a
        if self.data.rds_text_a != "" and self.data.rds_text_b != "":
            return f"{self.data.rds_text_a} / {self.data.rds_text_b}"

        return None

    @property
    def tuner_media_artist(self) -> str | None:
        if self.data.band == "dab":
            return self.data.dab_service_label
        if self.data.band == "fm":
            return self.data.fm_freq_str
        if self.data.band == "am":
            return self.data.am_freq_str

        return None

    @property
    def netusb_seekable(self) -> bool:
        """Return whether the netusb track playing allows seeking.

        Bit 31 of the attribute in getPlayInfo, set where the device
        seeks: TIDAL and media servers on a WX-021 or an RX-A8A, but not
        TIDAL on a CD-NT670D. Media servers may report no duration
        (total time 0) and still seek. For a URL sent by DLNA, the bit is
        never set; there it depends on what the sender said about the
        URL's server (see play_url_media).

        The play info is that of the device's netusb player. It stays at
        the last track while a zone is in standby or on another input,
        so check that the zone is on and plays the netusb input.
        """
        attribute = self.data.netusb_attribute
        return self._dlna_seekable or (attribute is not None and bool(attribute & NETUSB_SEEKABLE))

    @property
    def alarm_input_list(self) -> dict[str, str]:
        inputs = {
            "resume:" + inp: "Resume " + self.data.input_names.get(inp, inp)
            for inp in self.data.alarm_resume_input_list
        }

        if "netusb" in self.data.alarm_preset_list:
            inputs = {
                **inputs,
                **{
                    "preset:netusb:" + str(index): self.data.input_names.get(entry[0], entry[0]) + " - " + entry[1]
                    for index, entry in self.data.netusb_preset_list.items()
                },
            }

        return inputs

    # -----Group Management------

    def register_group_update_callback(self, callback: AsyncCallback) -> None:
        """Register callbacks invoked after distribution updates."""
        self._group_update_callbacks.add(callback)

    def remove_group_update_callback(self, callback: AsyncCallback) -> None:
        """Remove callbacks invoked after distribution data changes."""
        self._group_update_callbacks.discard(callback)

    # Simple check functions for better code readability

    def _check_clients_removed(self, clients: list[str]) -> bool:
        return all(client not in self.data.group_client_list for client in clients)

    def _check_clients_added(self, clients: list[str]) -> bool:
        return all(client in self.data.group_client_list for client in clients)

    def _check_group_id(self, group_id: str | None) -> bool:
        return self.data.group_id == group_id

    def _check_source(self, source: str, zone: str) -> bool:
        return self.data.zones[zone].input == source

    def _check_group_role(self, role):
        return self.data.group_role == role

    def _check_group_server_zone(self, zone):
        return self.data.group_server_zone == zone

    def _check_power_status(self, zone_id, status):
        return self.data.zones[zone_id].power == status

    # Group update checking functions

    async def wait_for_data_update(self, checks):
        while True:
            if all(check() for check in checks):
                return
            await asyncio.sleep(0.1)

    async def check_group_data(self, checks):
        try:
            await asyncio.wait_for(self.wait_for_data_update(checks), 1)
        except asyncio.exceptions.TimeoutError:
            _LOGGER.warning(
                "Coordinator of %s did not receive the expected group data update via UDP. Fetching manually.",
                self.ip,
            )
            await self._fetch_distribution_data()
        return all(check() for check in checks)

    # Group server functions

    async def mc_server_group_extend(self, zone, client_ips, group_id, distribution_num, retry=True):
        """Extend the given group by the given clients.

        If the group does not exist, it will be created.
        """
        async with self.data.group_update_lock:
            await self.device.post(*Dist.set_server_info(group_id, zone, "add", client_ips))
            await self.device.get(Dist.start_distribution(distribution_num))
            if await self.check_group_data(
                [
                    lambda: self._check_clients_added(client_ips),
                    lambda: self._check_group_id(group_id),
                    lambda: self._check_group_role("server"),
                    lambda: self._check_group_server_zone(zone),
                ]
            ):
                return

        if retry:
            await self.mc_server_group_extend(zone, client_ips, group_id, distribution_num, False)
        else:
            raise MusicCastGroupException(self.ip + ": Failed to extent group by clients " + str(client_ips))

    async def mc_server_group_reduce(self, zone, client_ips_for_removal, distribution_num, retry=True):
        """Reduce the current group by the given clients."""
        async with self.data.group_update_lock:
            await self.device.post(
                *Dist.set_server_info(
                    self.data.group_id,
                    zone,
                    "remove",
                    client_ips_for_removal,
                )
            )
            if await self.check_group_data([lambda: self._check_clients_removed(client_ips_for_removal)]):
                if self.data.group_client_list:
                    await self.device.get(Dist.start_distribution(distribution_num))
                return

        if retry:
            await self.mc_server_group_reduce(zone, client_ips_for_removal, distribution_num, False)
        else:
            raise MusicCastGroupException(
                self.ip + ": Failed to reduce group by clients " + str(client_ips_for_removal)
            )

    async def mc_server_group_close(self, retry=True):
        """Close the current group."""
        async with self.data.group_update_lock:
            await self.device.get(Dist.stop_distribution())
            await self.device.post(*Dist.set_server_info(""))
            if await self.check_group_data([lambda: self._check_group_id(NULL_GROUP)]):
                return

        if retry:
            await self.mc_server_group_close(False)
        else:
            raise MusicCastGroupException(self.ip + ": Failed to close group.")

    # Group client functions

    async def mc_client_join(self, server_ip, group_id, zone, retry=True):
        """Join the given group as a client."""
        async with self.data.group_update_lock:
            await self.device.post(*Dist.set_client_info(group_id, [zone], server_ip))
            await self.device.request(Zone.set_input(zone, MC_LINK, ""))
            if await self.check_group_data(
                [
                    lambda: self._check_group_id(group_id),
                    lambda: self._check_source(MC_LINK, zone),
                ]
            ):
                return

        if retry:
            await self.mc_client_join(server_ip, group_id, zone, False)
        else:
            raise MusicCastGroupException(self.ip + ": Failed to join the group.")

    async def mc_client_unjoin(self, retry=True):
        """Unjoin the current group."""
        async with self.data.group_update_lock:
            await self.device.post(*Dist.set_client_info(""))
            if await self.check_group_data([lambda: self._check_group_id(NULL_GROUP)]):
                return

        if retry:
            await self.mc_client_unjoin(False)
        else:
            raise MusicCastGroupException(self.ip + ": Failed to leave group")

    async def zone_unjoin(self, zone_id, retry=True):
        """Stop playback for one zone while keeping the device grouped.

        The previous input is restored if possible and the zone is
        turned off.
        """
        async with self.data.group_update_lock:
            save_inputs = self.get_save_inputs(zone_id)
            if len(save_inputs):
                await self.select_source(zone_id, save_inputs[0])
            else:
                _LOGGER.warning("%s: did not find a save input for zone %s", self.ip, zone_id)
            # Then turn off the zone
            await self.turn_off(zone_id)
            if await self.check_group_data([lambda: self._check_power_status(zone_id, "standby")]):
                return

        if retry:
            await self.zone_unjoin(zone_id, False)
        else:
            raise MusicCastGroupException(self.ip + ": Failed to leave group with zone " + zone_id)

    async def zone_join(self, zone_id, retry=True):
        """Join a MusicCast group with another zone on this device.

        The zone switches to the MC_LINK input and retries automatically
        on transient failures.
        """
        async with self.data.group_update_lock:
            await self.select_source(zone_id, MC_LINK)

            if await self.check_group_data([lambda: self._check_source(MC_LINK, zone_id)]):
                return

        if retry:
            await self.zone_join(zone_id, False)
        else:
            raise MusicCastGroupException(self.ip + ": Failed to join group with zone " + zone_id)

    # Misc

    def get_save_inputs(self, zone_id):
        """Return a save save source for the given zone_id.

        A save input can be any input except netusb ones if the netusb
        module is already in use.
        """

        netusb_in_use = any(zone.input == self.data.netusb_input for zone in self.data.zones.values())

        zone = self.data.zones.get(zone_id)

        return [
            source.get("id")
            for source in self._features.get("system", {}).get("input_list", [])
            if source.get("distribution_enable")
            and (source.get("play_info_type") != "netusb" or not netusb_in_use)
            and source.get("id") not in MC_LINK_SOURCES
            and source.get("id") in (zone.input_list if zone else [])
        ]

    async def _fetch_netusb_presets(self):
        result = await self._request_data(NetUSB.get_preset_info())
        if result is None:
            return
        self.data.netusb_preset_list = {
            index + 1: (entry.get("input"), entry.get("text"))
            for index, entry in enumerate(result.get("preset_info", []))
            if entry.get("input") != "unknown"
        }
