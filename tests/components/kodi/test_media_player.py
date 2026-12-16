"""Tests for the Kodi media player."""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from datetime import timedelta
import hashlib
from http import HTTPStatus
import logging
import math
from operator import attrgetter
from pathlib import Path
import re
import sys
from typing import Any
from unittest.mock import MagicMock, call, patch
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientConnectionError, web
from freezegun.api import FrozenDateTimeFactory
from jsonrpc_base.jsonrpc import ProtocolError, Request, TransportError
from pykodi import CannotConnectError
import pytest
from pytest_aiohttp import AiohttpRawServer
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    async_load_json_object_fixture,
    snapshot_platform,
)
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant.typing import ClientSessionGenerator, WebSocketGenerator
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from custom_components.kodi.const import DOMAIN
from homeassistant.components import automation
from homeassistant.components.media_player import (
    SCAN_INTERVAL,
    BrowseError,
    MediaClass,
    MediaPlayerEntityStateAttribute,
    MediaPlayerServiceArgument,
    MediaPlayerState,
    MediaType,
    SearchError,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_ENTITY_PICTURE,
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_SSL,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    Platform,
)
from homeassistant.core import (
    Context,
    CoreState,
    Event,
    EventStateChangedData,
    HomeAssistant,
    ServiceCall,
    callback,
)
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, intent
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import (
    AUDIO_PLAYER,
    VIDEO_PLAYER,
    WATCHDOG_INTERVAL,
    delay_players,
    set_idle,
    set_playing,
    setup_integration,
    websocket,
)
from .util import UUID, kodi_error, login_page_error

ENTITY_ID = "media_player.name"
ATTR_DYNAMIC_RANGE = "dynamic_range"


def player_notification(speed: int) -> dict[str, Any]:
    """Return the data of a Kodi player notification."""
    return {
        "item": {"id": 1, "type": "movie"},
        "player": {"playerid": 1, "speed": speed},
    }


async def advance_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, interval: timedelta
) -> None:
    """Let the given time pass."""
    freezer.tick(interval)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def set_version(mock_kodi: MagicMock, version: dict[str, Any]) -> None:
    """Make Kodi report the given version."""
    get_properties = mock_kodi.get_application_properties.side_effect

    def get_application_properties(properties: list[str]) -> dict[str, Any]:
        reply = get_properties(properties)
        return reply | {key: version for key in properties if key == "version"}

    mock_kodi.get_application_properties.side_effect = get_application_properties


async def start_home_assistant(hass: HomeAssistant) -> None:
    """Announce that Home Assistant has started."""
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()


def cannot_connect(cause: Exception) -> CannotConnectError:
    """Return a PyKodi connection error raised from the given cause."""
    error = CannotConnectError()
    error.__cause__ = cause
    return error


def info_records(caplog: pytest.LogCaptureFixture, text: str) -> int:
    """Return how many records at info level contain the text."""
    return sum(
        record.levelno == logging.INFO and text in record.getMessage()
        for record in caplog.records
    )


async def pass_watchdog_interval(hass: HomeAssistant) -> None:
    """Let the watchdog interval pass."""
    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def platforms() -> Generator[None]:
    """Set up only the media player platform."""
    with patch("custom_components.kodi.PLATFORMS", [Platform.MEDIA_PLAYER]):
        yield


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    "unique_id",
    [pytest.param(UUID, id="unique_id"), pytest.param(None, id="no_unique_id")],
)
async def test_entity_and_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the registered entity and device."""
    await setup_integration(hass, mock_config_entry)

    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)
    devices = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    assert devices == snapshot(name="devices")


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    ("name", "title", "expected_name"),
    [
        pytest.param(None, "1.1.1.1", "1.1.1.1", id="added_by_hand"),
        pytest.param(None, "Living room", "Living room", id="renamed_entry"),
        pytest.param("cinema", "Living room", "cinema", id="discovered"),
        pytest.param("", "Living room", "Living room", id="empty_imported_name"),
    ],
)
async def test_device_name_after_reload(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    name: str | None,
    title: str,
    expected_name: str,
) -> None:
    """Test the device keeps its name, or the entry title without one, after a reload."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={**mock_config_entry.data, CONF_NAME: name},
    )
    await setup_integration(hass, entry)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    (device,) = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert device.name == expected_name
    (entity,) = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert hass.states.get(entity.entity_id).name == expected_name


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    ("host", "ssl", "expected_url"),
    [
        pytest.param("1.1.1.1", False, "http://1.1.1.1:8080", id="http"),
        pytest.param("kodi.local", True, "https://kodi.local:8080", id="https"),
        pytest.param("fd00::1", False, "http://[fd00::1]:8080", id="ipv6"),
        pytest.param("[fd00::1]", False, "http://[fd00::1]:8080", id="ipv6_bracketed"),
        pytest.param("fe80::1%eth0", False, None, id="ipv6_zone"),
    ],
)
async def test_device_configuration_url(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    host: str,
    ssl: bool,
    expected_url: str | None,
) -> None:
    """Test the device links to the web interface of Kodi, if a browser can open it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="name",
        unique_id=mock_config_entry.unique_id,
        data={**mock_config_entry.data, CONF_HOST: host, CONF_SSL: ssl},
    )
    await setup_integration(hass, entry)

    (device,) = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert device.configuration_url == expected_url


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_device_configuration_url_removed(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test a host a browser cannot open removes the link of the earlier host."""
    await setup_integration(hass, mock_config_entry)

    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, CONF_HOST: "fe80::1%eth0"},
    )
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    assert device.configuration_url is None


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "can_subscribe",
    [pytest.param(True, id="websocket"), pytest.param(False, id="http")],
)
@pytest.mark.parametrize(
    ("version", "expected_version"),
    [
        pytest.param({"major": 21, "minor": 3, "tag": "stable"}, "21.3", id="stable"),
        pytest.param(
            {"major": 23, "minor": 0, "tag": "alpha", "tagversion": "1"},
            "23.0-ALPHA1",
            id="alpha",
        ),
        pytest.param(
            {"major": 22, "minor": 0, "tag": "beta", "tagversion": "2"},
            "22.0-BETA2",
            id="beta",
        ),
        pytest.param(
            {"major": 22, "minor": 0, "tag": "releasecandidate", "tagversion": "2"},
            "22.0-RC2",
            id="release_candidate",
        ),
        pytest.param(
            {"major": 23, "minor": 0, "tag": "alpha"}, "23.0-ALPHA", id="no_tagversion"
        ),
        pytest.param(
            {"major": 23, "minor": 0, "tag": "prealpha"}, "23.0-PREALPHA", id="prealpha"
        ),
    ],
)
async def test_device_version(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    version: dict[str, Any],
    expected_version: str,
) -> None:
    """Test the device shows the version of Kodi with its suffix."""
    set_version(mock_kodi, version)

    await setup_integration(hass, mock_config_entry)

    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    assert device.sw_version == expected_version


@pytest.mark.usefixtures("mock_connection")
async def test_http_version_after_outage(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the poll reads the version once, and again after an outage."""
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.get_application_properties.assert_awaited_once_with(["version"])

    mock_kodi.get_players.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    # Kodi was updated while it could not be reached, and the first poll
    # after it reads the version but fails later
    set_version(mock_kodi, {"major": 22, "minor": 0, "tag": "stable"})
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    assert device.sw_version == "22.0"

    set_version(mock_kodi, {"major": 22, "minor": 1, "tag": "stable"})
    mock_kodi.get_players.side_effect = None
    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE
    device = device_registry.async_get(device.id)
    assert device.sw_version == "22.1"
    assert mock_kodi.get_application_properties.await_count == 3


@pytest.mark.usefixtures("mock_connection")
async def test_http_version_after_reload(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the first poll after a reload reads the version again."""
    await setup_integration(hass, mock_config_entry)
    set_version(mock_kodi, {"major": 22, "minor": 0, "tag": "stable"})

    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    assert device.sw_version == "22.0"


@pytest.mark.usefixtures("mock_connection")
async def test_http_failed_version_request(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a failed version request fails the poll, and the next poll reads it."""
    get_properties = mock_kodi.get_application_properties.side_effect
    mock_kodi.get_application_properties.side_effect = TransportError("Connection lost")
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    mock_kodi.get_players.assert_not_awaited()

    mock_kodi.get_application_properties.side_effect = get_properties
    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE
    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    assert device.sw_version == "21.2"


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("speed", "expected_state"),
    [
        pytest.param(0, MediaPlayerState.PAUSED, id="paused"),
        pytest.param(1, MediaPlayerState.PLAYING, id="playing"),
    ],
)
async def test_polled_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    speed: int,
    expected_state: MediaPlayerState,
) -> None:
    """Test the state derived from the polled playback speed."""
    await set_playing(hass, mock_kodi, speed=speed)
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == expected_state


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "can_subscribe",
    [pytest.param(True, id="websocket"), pytest.param(False, id="http")],
)
async def test_added_with_the_state_of_kodi(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the media player is added and reloaded with the state Kodi reports."""
    await set_playing(hass, mock_kodi)
    delay_players(mock_kodi)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    await setup_integration(hass, mock_config_entry)
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert [
        event.data["new_state"].state
        for event in events
        if event.data["entity_id"] == ENTITY_ID
    ] == [MediaPlayerState.PLAYING, STATE_UNAVAILABLE, MediaPlayerState.PLAYING]


@pytest.mark.parametrize(
    ("can_subscribe", "connected", "connect_error", "players_requests"),
    [
        pytest.param(True, False, CannotConnectError, 0, id="websocket"),
        # An HTTP connection is always connected, only its requests fail
        pytest.param(False, True, None, 1, id="http"),
    ],
)
async def test_added_unavailable_without_kodi(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_http_kodi: MagicMock,
    mock_kodi: MagicMock,
    connected: bool,
    connect_error: type[Exception] | None,
    players_requests: int,
) -> None:
    """Test the media player is added unavailable when Kodi cannot be reached."""
    mock_connection.connected = connected
    mock_connection.connect.side_effect = connect_error
    mock_http_kodi.ping.side_effect = CannotConnectError
    mock_kodi.get_players.side_effect = TransportError("Connection refused")
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    await setup_integration(hass, mock_config_entry)

    assert [
        event.data["new_state"].state
        for event in events
        if event.data["entity_id"] == ENTITY_ID
    ] == [STATE_UNAVAILABLE]
    assert mock_kodi.get_players.await_count == players_requests


@pytest.mark.parametrize(
    ("connected", "get_players", "expected_state"),
    [
        pytest.param(
            False,
            {"return_value": [VIDEO_PLAYER]},
            MediaPlayerState.OFF,
            id="not_connected",
        ),
        pytest.param(
            True,
            {"side_effect": TransportError("Connection lost")},
            STATE_UNAVAILABLE,
            id="request_failed",
        ),
        pytest.param(
            True, {"return_value": None}, MediaPlayerState.OFF, id="players_unavailable"
        ),
    ],
)
async def test_polled_state_turns_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    connected: bool,
    get_players: dict[str, Any],
    expected_state: str,
) -> None:
    """Test losing Kodi while polling, a failed poll makes it unavailable."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING

    mock_connection.connected = connected
    mock_kodi.get_players.configure_mock(**get_players)
    await advance_time(hass, freezer, SCAN_INTERVAL)

    state = hass.states.get(ENTITY_ID)
    assert state.state == expected_state
    assert MediaPlayerEntityStateAttribute.MEDIA_TITLE not in state.attributes


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.freeze_time("2026-01-01 12:00:00+00:00")
@pytest.mark.parametrize(
    ("players", "fixture", "properties"),
    [
        pytest.param([VIDEO_PLAYER], "movie.json", {}, id="movie"),
        pytest.param([VIDEO_PLAYER], "episode.json", {}, id="episode"),
        pytest.param([AUDIO_PLAYER], "song.json", {}, id="song"),
        pytest.param([VIDEO_PLAYER], "channel.json", {"live": True}, id="live_channel"),
        pytest.param(
            [VIDEO_PLAYER, AUDIO_PLAYER], "movie.json", {}, id="first_of_two_players"
        ),
    ],
)
async def test_state_attributes(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    snapshot: SnapshotAssertion,
    players: list[dict[str, Any]],
    fixture: str,
    properties: dict[str, Any],
) -> None:
    """Test the state attributes for each kind of playing item."""
    item = await async_load_json_object_fixture(hass, fixture, DOMAIN)
    await set_playing(hass, mock_kodi, item, players, **properties)
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    # The entity picture contains a random access token
    assert hass.states.get(ENTITY_ID) == snapshot(exclude=props(ATTR_ENTITY_PICTURE))


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_idle_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the state and attributes while nothing is playing."""
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert hass.states.get(ENTITY_ID) == snapshot


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("item", "expected_title"),
    [
        pytest.param(
            {"title": "Title", "label": "Label", "file": "/movie.mkv"},
            "Title",
            id="title",
        ),
        pytest.param(
            {"title": "", "label": "Label", "file": "/movie.mkv"},
            "Label",
            id="label",
        ),
        pytest.param(
            {"title": "", "label": "", "file": "/movie.mkv"},
            "/movie.mkv",
            id="file",
        ),
    ],
)
async def test_media_title_fallback(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    item: dict[str, Any],
    expected_title: str,
) -> None:
    """Test the media title falls back to the label and then the file."""
    await set_playing(hass, mock_kodi, item)
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert (
        hass.states.get(ENTITY_ID).attributes[
            MediaPlayerEntityStateAttribute.MEDIA_TITLE
        ]
        == expected_title
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("players", "item_type", "expected_content_type"),
    [
        pytest.param([VIDEO_PLAYER], "episode", MediaType.TVSHOW, id="known_type"),
        pytest.param([VIDEO_PLAYER], "unknown", MediaType.VIDEO, id="unknown_video"),
        pytest.param([AUDIO_PLAYER], "unknown", MediaType.MUSIC, id="unknown_audio"),
        pytest.param([VIDEO_PLAYER], "channel", MediaType.VIDEO, id="tv_channel"),
        pytest.param([AUDIO_PLAYER], "channel", MediaType.MUSIC, id="radio_channel"),
        pytest.param(
            [VIDEO_PLAYER, AUDIO_PLAYER],
            "unknown",
            MediaType.VIDEO,
            id="first_of_two_players",
        ),
    ],
)
async def test_media_content_type(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    players: list[dict[str, Any]],
    item_type: str,
    expected_content_type: MediaType,
) -> None:
    """Test unknown and channel items use the type of the active player."""
    await set_playing(hass, mock_kodi, {"type": item_type, "label": "Label"}, players)
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    state = hass.states.get(ENTITY_ID)
    assert (
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_CONTENT_TYPE]
        == expected_content_type
    )


@pytest.mark.usefixtures("mock_connection")
async def test_media_position_updated_at(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the position timestamp only moves when the position changes."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)

    first_update = dt_util.utcnow()
    state = hass.states.get(ENTITY_ID)
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_POSITION] == 4205
    assert (
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_POSITION_UPDATED_AT]
        == first_update
    )

    await advance_time(hass, freezer, SCAN_INTERVAL)
    state = hass.states.get(ENTITY_ID)
    assert (
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_POSITION_UPDATED_AT]
        == first_update
    )

    await set_playing(
        hass,
        mock_kodi,
        time={"hours": 1, "minutes": 11, "seconds": 0, "milliseconds": 71},
    )
    await advance_time(hass, freezer, SCAN_INTERVAL)
    state = hass.states.get(ENTITY_ID)
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_POSITION] == 4260
    assert (
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_POSITION_UPDATED_AT]
        == dt_util.utcnow()
    )


@pytest.mark.usefixtures("mock_connection")
async def test_media_position_updated_at_after_idle(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the position timestamp is set again after playback was stopped."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)

    set_idle(mock_kodi)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    state = hass.states.get(ENTITY_ID)
    assert state.state == MediaPlayerState.IDLE
    assert (
        MediaPlayerEntityStateAttribute.MEDIA_POSITION_UPDATED_AT
        not in state.attributes
    )

    await set_playing(hass, mock_kodi)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    state = hass.states.get(ENTITY_ID)
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_POSITION] == 4205
    assert (
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_POSITION_UPDATED_AT]
        == dt_util.utcnow()
    )


IMAGE_URL = "http://user:pass@1.1.1.1:8080/image/image%3A%2F%2F"


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("player", "fixture", "url"),
    [
        pytest.param(
            VIDEO_PLAYER,
            "movie.json",
            f"{IMAGE_URL}https%253a%252f%252fimage.example.com%252fmovie-poster.jpg%2F",
            id="movie_poster",
        ),
        pytest.param(
            VIDEO_PLAYER,
            "episode.json",
            f"{IMAGE_URL}https%253a%252f%252fimage.example.com%252fepisode.jpg%2F",
            id="episode_thumbnail",
        ),
        pytest.param(
            AUDIO_PLAYER,
            "song.json",
            f"{IMAGE_URL}music%40%252fmedia%252fmusic%252fArtist%252fAlbum%252f01%2520-%2520Song%2520title.flac%2F",
            id="song_thumbnail",
        ),
        pytest.param(
            VIDEO_PLAYER,
            "channel.json",
            f"{IMAGE_URL}pvrchannel_tv%40http%253a%252f%252fpvr.example.com%252fimagecache%252f80%2F",
            id="channel_logo",
        ),
    ],
)
async def test_entity_picture_of_library_item(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    player: dict[str, Any],
    fixture: str,
    url: str,
) -> None:
    """Test the entity picture of the items Kodi was seen to send."""
    item = await async_load_json_object_fixture(hass, fixture, DOMAIN)
    await set_playing(hass, mock_kodi, item, [player])
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    picture = hass.states.get(ENTITY_ID).attributes[ATTR_ENTITY_PICTURE]
    url_hash = hashlib.sha256(url.encode()).hexdigest()[:16]
    assert picture.endswith(f"&cache={url_hash}")


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("item", "url"),
    [
        pytest.param(
            {"label": "Movie", "thumbnail": "image://movie.jpg/"},
            f"{IMAGE_URL}movie.jpg%2F",
            id="thumbnail_without_art",
        ),
        pytest.param(
            {
                "label": "Movie",
                "thumbnail": "image://video@%2fmedia%2fmovies%2fMovie%20(2026)%2fMovie.2026.2160p.mkv/",
                "art": {
                    "poster": "image://https%3a%2f%2fimage.example.com%2fmovie-poster.jpg/",
                    "thumb": "image://video@%2fmedia%2fmovies%2fMovie%20(2026)%2fMovie.2026.2160p.mkv/",
                },
            },
            f"{IMAGE_URL}video%40%252fmedia%252fmovies%252fMovie%2520%282026%29%252fMovie.2026.2160p.mkv%2F",
            id="movie_extracted_thumbnail",
        ),
        pytest.param(
            {
                "label": "Episode",
                "thumbnail": "",
                "art": {
                    "season.poster": "image://https%3a%2f%2fimage.example.com%2fseason-poster.jpg/",
                    "tvshow.poster": "image://https%3a%2f%2fimage.example.com%2ftvshow-poster.jpg/",
                },
            },
            f"{IMAGE_URL}https%253a%252f%252fimage.example.com%252fseason-poster.jpg%2F",
            id="episode_season_poster",
        ),
        pytest.param(
            {
                "label": "Episode",
                "thumbnail": "",
                "art": {
                    "tvshow.poster": "image://https%3a%2f%2fimage.example.com%2ftvshow-poster.jpg/"
                },
            },
            f"{IMAGE_URL}https%253a%252f%252fimage.example.com%252ftvshow-poster.jpg%2F",
            id="episode_tvshow_poster",
        ),
        pytest.param(
            {
                "label": "Item",
                "thumbnail": "https://image.example.com/programme.webp",
                "art": {
                    "poster": "image://https%3a%2f%2fimage.example.com%2fmovie-poster.jpg/",
                    "thumb": "image://pvrchannel_tv@http%3a%2f%2fpvr.example.com%2fimagecache%2f80/",
                },
            },
            f"{IMAGE_URL}https%253a%252f%252fimage.example.com%252fmovie-poster.jpg%2F",
            id="poster_before_thumb",
        ),
        pytest.param(
            {
                "label": "Item",
                "thumbnail": "https://image.example.com/programme.webp",
                "art": {
                    "thumb": "image://pvrchannel_tv@http%3a%2f%2fpvr.example.com%2fimagecache%2f80/",
                    "season.poster": "image://https%3a%2f%2fimage.example.com%2fseason-poster.jpg/",
                },
            },
            f"{IMAGE_URL}pvrchannel_tv%40http%253a%252f%252fpvr.example.com%252fimagecache%252f80%2F",
            id="thumb_before_season_poster",
        ),
    ],
)
async def test_entity_picture(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    item: dict[str, Any],
    url: str,
) -> None:
    """Test the entity picture is the thumbnail, or the art Kodi has instead."""
    await set_playing(hass, mock_kodi, item)
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    picture = hass.states.get(ENTITY_ID).attributes[ATTR_ENTITY_PICTURE]
    url_hash = hashlib.sha256(url.encode()).hexdigest()[:16]
    assert picture.endswith(f"&cache={url_hash}")


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "item",
    [
        pytest.param({"label": "Movie", "thumbnail": "", "art": {}}, id="no_art"),
        pytest.param(
            {
                "label": "Movie",
                "thumbnail": "",
                "art": {
                    "fanart": "image://https%3a%2f%2fimage.example.com%2ffanart.jpg/"
                },
            },
            id="only_fanart",
        ),
        pytest.param(
            {
                "label": "Item",
                "thumbnail": "https://image.example.com/programme.webp",
                "art": {},
            },
            id="web_thumbnail",
        ),
    ],
)
async def test_no_entity_picture(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    item: dict[str, Any],
) -> None:
    """Test an item without a usable image has no entity picture."""
    await set_playing(hass, mock_kodi, item)
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert ATTR_ENTITY_PICTURE not in hass.states.get(ENTITY_ID).attributes


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("item", "expected_dynamic_range"),
    [
        pytest.param({"label": "Label"}, "sdr", id="no_streamdetails"),
        pytest.param(
            {"streamdetails": {"video": [{"hdrtype": ""}]}},
            "sdr",
            id="empty_hdrtype",
        ),
        pytest.param(
            {"streamdetails": {"video": [{"hdrtype": "hdr10"}]}},
            "hdr10",
            id="hdr10",
        ),
        pytest.param(
            {"streamdetails": {"video": [{"hdrtype": "hlg"}, {"hdrtype": "hdr10"}]}},
            "hlg",
            id="first_of_two_streams",
        ),
    ],
)
async def test_dynamic_range(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    item: dict[str, Any],
    expected_dynamic_range: str,
) -> None:
    """Test the dynamic range attribute follows the video stream details."""
    await set_playing(hass, mock_kodi, item)
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    state = hass.states.get(ENTITY_ID)
    assert state.attributes[ATTR_DYNAMIC_RANGE] == expected_dynamic_range


@pytest.mark.parametrize(
    ("can_subscribe", "connect_error"),
    [
        pytest.param(True, CannotConnectError, id="websocket"),
        # An HTTP connection stays connected, only its requests fail
        pytest.param(False, None, id="http"),
    ],
)
async def test_no_dynamic_range_when_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    connect_error: type[Exception] | None,
) -> None:
    """Test the dynamic range attribute is not set while Kodi is off."""
    mock_connection.connect.side_effect = connect_error
    mock_kodi.get_players.side_effect = TransportError("Connection refused")
    await setup_integration(hass, mock_config_entry)

    # Without an automation an unreachable Kodi is unavailable, not off
    await attach_turn_on_automation(hass)

    state = hass.states.get(ENTITY_ID)
    assert state.state == MediaPlayerState.OFF
    assert ATTR_DYNAMIC_RANGE not in state.attributes


@pytest.mark.usefixtures("mock_connection")
@websocket
async def test_websocket_setup(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test a connected websocket refreshes the state and the device."""
    await set_playing(hass, mock_kodi)

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, mock_config_entry.unique_id), mock_config_entry.entry_id
    )
    assert device.sw_version == "21.2"


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("speed", "expected_state"),
    [
        pytest.param(0, MediaPlayerState.PAUSED, id="paused"),
        pytest.param(1, MediaPlayerState.PLAYING, id="playing"),
    ],
)
async def test_websocket_setup_while_refresh_in_progress(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    speed: int,
    expected_state: MediaPlayerState,
) -> None:
    """Test adding the entity while Kodi is playing and the first refresh is pending."""
    await set_playing(hass, mock_kodi, speed=speed)
    get_player_properties = mock_kodi.get_player_properties.side_effect

    async def slow_get_player_properties(*args: Any) -> dict[str, Any]:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return get_player_properties(*args)

    async def slow_ping() -> bool:
        await asyncio.sleep(0)
        return True

    mock_kodi.get_player_properties.side_effect = slow_get_player_properties
    mock_kodi.ping.side_effect = slow_ping

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == expected_state


@websocket
@pytest.mark.usefixtures("mock_connection")
async def test_websocket_does_not_poll(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the state is only refreshed by notifications over the websocket."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_players.reset_mock()

    await advance_time(hass, freezer, SCAN_INTERVAL)

    mock_kodi.get_players.assert_not_awaited()


@websocket
@pytest.mark.parametrize(
    ("notification", "speed", "expected_state"),
    [
        pytest.param("OnPlay", 1, MediaPlayerState.PLAYING, id="play"),
        pytest.param("OnPause", 0, MediaPlayerState.PAUSED, id="pause"),
        pytest.param("OnResume", 1, MediaPlayerState.PLAYING, id="resume"),
        pytest.param("OnAVStart", 1, MediaPlayerState.PLAYING, id="av_start"),
        pytest.param("OnAVChange", 1, MediaPlayerState.PLAYING, id="av_change"),
        pytest.param("OnSeek", 1, MediaPlayerState.PLAYING, id="seek"),
        pytest.param("OnSpeedChanged", 2, MediaPlayerState.PLAYING, id="speed_changed"),
    ],
)
async def test_websocket_player_notification(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: str,
    speed: int,
    expected_state: MediaPlayerState,
) -> None:
    """Test player notifications refresh the state from Kodi."""
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE
    await set_playing(hass, mock_kodi, speed=speed)

    getattr(mock_connection.server.Player, notification)(
        "xbmc", player_notification(speed)
    )
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert state.state == expected_state
    assert (
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_TITLE] == "Movie title"
    )


@websocket
async def test_websocket_seek_refreshes_position(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a seek in the playing library item refreshes the position."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    assert (
        hass.states.get(ENTITY_ID).attributes[
            MediaPlayerEntityStateAttribute.MEDIA_POSITION
        ]
        == 4205
    )

    await set_playing(
        hass,
        mock_kodi,
        time={"hours": 1, "minutes": 11, "seconds": 0, "milliseconds": 71},
    )
    mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
    await hass.async_block_till_done()

    assert (
        hass.states.get(ENTITY_ID).attributes[
            MediaPlayerEntityStateAttribute.MEDIA_POSITION
        ]
        == 4260
    )


@websocket
async def test_websocket_refresh_failure(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a failed refresh keeps the state reported by the notification."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_players.side_effect = TransportError("Connection lost")

    mock_connection.server.Player.OnPause("xbmc", player_notification(0))
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PAUSED


async def stop_playback(connection: MagicMock) -> None:
    """Let Kodi report that the playback stopped."""
    connection.server.Player.OnStop(
        "xbmc", {"end": False, "item": {"id": 1, "type": "movie"}}
    )


async def quit_kodi(connection: MagicMock) -> None:
    """Let Kodi report that it quits."""
    await connection.server.System.OnQuit("xbmc", None)


REFRESH_REQUESTS = [
    "get_players",
    "get_application_properties",
    "get_player_properties",
    "get_playing_item_properties",
]


@websocket
@pytest.mark.parametrize(
    "request_name", [pytest.param(value, id=value) for value in REFRESH_REQUESTS]
)
@pytest.mark.parametrize(
    ("notification", "expected_state"),
    [
        pytest.param(stop_playback, MediaPlayerState.IDLE, id="stop"),
        pytest.param(quit_kodi, STATE_UNAVAILABLE, id="quit"),
    ],
)
async def test_websocket_reset_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
    request_name: str,
    notification: Callable[[MagicMock], Awaitable[None]],
    expected_state: str,
) -> None:
    """Test a stop or quit ends a refresh that waits for a reply."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    requested, replied = hold_request(mock_kodi, request_name)
    mock_kodi.reset_mock()

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnPause("xbmc", player_notification(0))
        await requested.wait()
        await notification(mock_connection)
        replied.set()
        await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert state.state == expected_state
    assert MediaPlayerEntityStateAttribute.MEDIA_TITLE not in state.attributes
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    for later_request in REFRESH_REQUESTS[REFRESH_REQUESTS.index(request_name) + 1 :]:
        getattr(mock_kodi, later_request).assert_not_awaited()


def hold_request(
    mock_kodi: MagicMock, request_name: str
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold back the reply of a request until it is released.

    Return the event set when the request is sent and the one that releases it.
    """
    request = getattr(mock_kodi, request_name)
    reply = request.side_effect
    requested = asyncio.Event()
    released = asyncio.Event()

    async def pending_request(*args: Any) -> Any:
        result = reply(*args) if reply else request.return_value
        requested.set()
        await released.wait()
        return result

    request.side_effect = pending_request
    return requested, released


async def change_volume(connection: MagicMock) -> None:
    """Let Kodi report a new volume."""
    connection.server.Application.OnVolumeChanged("xbmc", {"volume": 35, "muted": True})


async def pause_playback(connection: MagicMock) -> None:
    """Let Kodi report that the playback paused."""
    connection.server.Player.OnPause("xbmc", player_notification(0))


@websocket
@pytest.mark.parametrize(
    ("notification", "speed", "expected"),
    [
        pytest.param(
            change_volume,
            1,
            (MediaPlayerState.PLAYING, 0.35, True),
            id="volume",
        ),
        pytest.param(
            pause_playback,
            0,
            (MediaPlayerState.PAUSED, 0.8, False),
            id="pause",
        ),
    ],
)
async def test_websocket_notification_during_refresh_is_kept(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: Callable[[MagicMock], Awaitable[None]],
    speed: int,
    expected: tuple[str, float, bool],
) -> None:
    """Test a notification after a request replied is kept when the refresh ends."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    requested, released = hold_request(mock_kodi, "get_playing_item_properties")

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnPlay("xbmc", player_notification(1))
        await requested.wait()
        # The pause case reads the new speed in later replies
        await set_playing(hass, mock_kodi, speed=speed)
        await notification(mock_connection)
        released.set()
        await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert (
        state.state,
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_LEVEL],
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_MUTED],
    ) == expected


@websocket
async def test_websocket_playback_starts_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a playback that starts while a refresh waits for the players."""
    await setup_integration(hass, mock_config_entry)
    requested, released = hold_request(mock_kodi, "get_players")

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnPlay("xbmc", player_notification(1))
        await requested.wait()
        await set_playing(hass, mock_kodi)
        mock_connection.server.Player.OnAVStart("xbmc", player_notification(1))
        mock_connection.server.Player.OnAVChange("xbmc", player_notification(1))
        released.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    # The setup, the refresh that was held, and one more for both notifications
    assert mock_kodi.get_players.await_count == 3


@websocket
async def test_websocket_pause_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a pause while a refresh waits for the speed read before it."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    requested, released = hold_request(mock_kodi, "get_player_properties")

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
        await requested.wait()
        await set_playing(hass, mock_kodi, speed=0)
        await pause_playback(mock_connection)
        released.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PAUSED


@websocket
async def test_websocket_seek_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a seek while a refresh waits for the position read before it."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    requested, released = hold_request(mock_kodi, "get_player_properties")

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
        await requested.wait()
        await set_playing(
            hass,
            mock_kodi,
            time={"hours": 1, "minutes": 11, "seconds": 0, "milliseconds": 0},
        )
        mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
        released.set()
        await hass.async_block_till_done()

    assert (
        hass.states.get(ENTITY_ID).attributes[
            MediaPlayerEntityStateAttribute.MEDIA_POSITION
        ]
        == 4260
    )


@websocket
async def test_websocket_new_item_after_failed_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a new item is read when the refresh before it fails."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    requested = asyncio.Event()
    released = asyncio.Event()

    async def failing_request(*args: Any) -> dict[str, Any]:
        requested.set()
        await released.wait()
        raise ProtocolError(-32100, "Failed to execute method.", {"error": {}})

    mock_kodi.get_playing_item_properties.side_effect = failing_request

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
        await requested.wait()
        await set_playing(
            hass,
            mock_kodi,
            await async_load_json_object_fixture(hass, "song.json", DOMAIN),
            [AUDIO_PLAYER],
        )
        mock_connection.server.Player.OnPlay("xbmc", player_notification(1))
        released.set()
        await hass.async_block_till_done()

    assert (
        hass.states.get(ENTITY_ID).attributes[
            MediaPlayerEntityStateAttribute.MEDIA_TITLE
        ]
        == "Song title"
    )


@websocket
@pytest.mark.parametrize(
    "initial_players",
    [pytest.param([VIDEO_PLAYER], id="playing"), pytest.param([], id="idle")],
)
async def test_websocket_volume_after_stop_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    initial_players: list[dict[str, Any]],
) -> None:
    """Test a stop drops the refresh a notification asked for before it."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_players.return_value = initial_players
    await setup_integration(hass, mock_config_entry)
    await set_playing(hass, mock_kodi)
    requested, released = hold_request(mock_kodi, "get_players")

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnPlay("xbmc", player_notification(1))
        await requested.wait()
        await pause_playback(mock_connection)
        set_idle(mock_kodi)
        await stop_playback(mock_connection)
        await change_volume(mock_connection)
        released.set()
        await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert (
        state.state,
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_LEVEL],
        state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_MUTED],
    ) == (MediaPlayerState.IDLE, 0.35, True)
    # The setup and the refresh that was held
    assert mock_kodi.get_players.await_count == 2


@websocket
async def test_websocket_pause_during_repeated_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a pause during the refresh repeated for a playback start."""
    await setup_integration(hass, mock_config_entry)
    players_requested, players_released = hold_request(mock_kodi, "get_players")

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnPlay("xbmc", player_notification(1))
        await players_requested.wait()
        await set_playing(hass, mock_kodi)
        requested, released = hold_request(mock_kodi, "get_player_properties")
        mock_connection.server.Player.OnAVStart("xbmc", player_notification(1))
        players_released.set()
        await requested.wait()
        await set_playing(hass, mock_kodi, speed=0)
        await pause_playback(mock_connection)
        released.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PAUSED


@websocket
async def test_websocket_reconnect_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a reconnect while a refresh on the new connection waits for Kodi."""
    await setup_integration(hass, mock_config_entry)
    mock_connection.lose_connection()
    await hass.async_block_till_done()
    version_requested, version_released = hold_request(
        mock_kodi, "get_application_properties"
    )
    players_requested, players_released = hold_request(mock_kodi, "get_players")

    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    async with asyncio.timeout(5):
        await version_requested.wait()
        # Kodi sends a notification on the new connection before the version
        mock_connection.server.Player.OnPlay("xbmc", player_notification(1))
        await players_requested.wait()
        await set_playing(hass, mock_kodi)
        version_released.set()
        # The watchdog takes the version before the players reply
        await asyncio.sleep(0)
        players_released.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING


@websocket
async def test_websocket_stop_before_version_keeps_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a stop while the version read times out keeps the refresh asked for."""
    await setup_integration(hass, mock_config_entry)
    mock_connection.lose_connection()
    await hass.async_block_till_done()
    version_requested = asyncio.Event()
    version_timed_out = asyncio.Event()

    async def time_out(properties: list[str]) -> dict[str, Any]:
        version_requested.set()
        await version_timed_out.wait()
        raise TransportError("Timed out")

    mock_kodi.get_application_properties.side_effect = time_out
    players_requested, players_released = hold_request(mock_kodi, "get_players")

    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    async with asyncio.timeout(5):
        await version_requested.wait()
        mock_connection.server.Player.OnPlay("xbmc", player_notification(1))
        await players_requested.wait()
        mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
        await stop_playback(mock_connection)
        # Kodi replies in order, so the version times out before the players reply
        version_timed_out.set()
        players_requested.clear()
        players_released.set()
        await players_requested.wait()
        await hass.async_block_till_done()

    # The setup, the refresh that was held and the repeated one
    assert mock_kodi.get_players.await_count == 3


@websocket
async def test_websocket_pause_during_first_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the entity is added paused after a pause during its first refresh."""
    await set_playing(hass, mock_kodi)
    requested, released = hold_request(mock_kodi, "get_player_properties")
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    async with asyncio.timeout(5):
        setup = hass.async_create_task(setup_integration(hass, mock_config_entry))
        await requested.wait()
        await set_playing(hass, mock_kodi, speed=0)
        await pause_playback(mock_connection)
        released.set()
        await setup

    assert [
        event.data["new_state"].state
        for event in events
        if event.data["entity_id"] == ENTITY_ID
    ] == [MediaPlayerState.PAUSED]


@websocket
async def test_websocket_no_refresh_after_disable(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a refresh requested during a refresh is dropped when disabled."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    requested, released = hold_request(mock_kodi, "get_players")
    removed = asyncio.Event()

    @callback
    def is_removal(data: EventStateChangedData) -> bool:
        return data["entity_id"] == ENTITY_ID and data["new_state"] is None

    @callback
    def set_removed(event: Event[EventStateChangedData]) -> None:
        removed.set()

    hass.bus.async_listen(EVENT_STATE_CHANGED, set_removed, event_filter=is_removal)

    async with asyncio.timeout(5):
        mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
        await requested.wait()
        mock_connection.server.Player.OnSeek("xbmc", player_notification(1))
        # The entry reloads 30 s later, the connection stays open until then
        entity_registry.async_update_entity(
            ENTITY_ID, disabled_by=er.RegistryEntryDisabler.USER
        )
        await removed.wait()
        released.set()
        await hass.async_block_till_done()

    # The setup and the refresh that was held
    assert mock_kodi.get_players.await_count == 2


@websocket
@pytest.mark.parametrize(
    "request_name",
    [
        pytest.param("get_players", id="players"),
        pytest.param("get_player_properties", id="player_properties"),
        pytest.param("get_playing_item_properties", id="item"),
    ],
)
async def test_websocket_stop_during_first_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    request_name: str,
) -> None:
    """Test a stop while the refresh after the connect waits for a reply."""
    await set_playing(hass, mock_kodi)
    requested, released = hold_request(mock_kodi, request_name)

    async with asyncio.timeout(5):
        setup = hass.async_create_task(setup_integration(hass, mock_config_entry))
        await requested.wait()
        await stop_playback(mock_connection)
        released.set()
        await setup

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE


@websocket
async def test_websocket_stop_during_refresh_after_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a stop while the refresh after a reconnect waits for the players."""
    await setup_integration(hass, mock_config_entry)
    mock_connection.lose_connection()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    await set_playing(hass, mock_kodi)
    requested, released = hold_request(mock_kodi, "get_players")

    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    async with asyncio.timeout(5):
        await requested.wait()
        await stop_playback(mock_connection)
        released.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE


@websocket
async def test_websocket_stop_before_version_after_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a stop while the reconnect still waits for the version of Kodi."""
    await setup_integration(hass, mock_config_entry)
    # Without an automation an unreachable Kodi is unavailable whatever the stop does
    await attach_turn_on_automation(hass)
    mock_connection.lose_connection()
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF
    requested, released = hold_request(mock_kodi, "get_application_properties")

    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    async with asyncio.timeout(5):
        await requested.wait()
        await stop_playback(mock_connection)
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF
        # The state of the next notification shows what the stop left behind
        await change_volume(mock_connection)
        assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF

        released.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE


@websocket
async def test_websocket_stop(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the stop notification sets the state to idle without a refresh."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    mock_kodi.get_players.reset_mock()

    mock_connection.server.Player.OnStop(
        "xbmc", {"end": False, "item": {"id": 1, "type": "movie"}}
    )
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID) == snapshot
    mock_kodi.get_players.assert_not_awaited()


@websocket
async def test_websocket_volume_changed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the volume notification updates the state without a refresh."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    state = hass.states.get(ENTITY_ID)
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_LEVEL] == 0.8
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_MUTED] is False
    mock_kodi.get_players.reset_mock()

    mock_connection.server.Application.OnVolumeChanged(
        "xbmc", {"volume": 35, "muted": True}
    )
    await hass.async_block_till_done()

    state = hass.states.get(ENTITY_ID)
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_LEVEL] == 0.35
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_MUTED] is True
    mock_kodi.get_players.assert_not_awaited()


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_websocket_keypress(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
) -> None:
    """Test a key press notification is fired as an event."""
    await setup_integration(hass, mock_config_entry)
    events = async_capture_events(hass, f"{DOMAIN}_keypress")

    mock_connection.server.Other.OnKeyPress("KodiLivingroom", {"key": "volume_up"})
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data == {
        "type": "keypress",
        "device_id": entity_registry.async_get(ENTITY_ID).device_id,
        "entity_id": ENTITY_ID,
        "sender": "KodiLivingroom",
        "data": {"key": "volume_up"},
    }


@websocket
async def test_websocket_keypress_before_version(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a key press before the version is read names the device."""
    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await setup_integration(hass, mock_config_entry)

    async def connect() -> None:
        mock_connection.connected = True

    mock_connection.connect.side_effect = connect
    mock_kodi.get_application_properties.side_effect = TransportError("Timed out")
    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    await hass.async_block_till_done()
    events = async_capture_events(hass, f"{DOMAIN}_keypress")

    mock_connection.server.Other.OnKeyPress("xbmc", {"key": "volume_up"})
    await hass.async_block_till_done()

    assert mock_connection.connected
    assert [event.data["device_id"] for event in events] == [
        entity_registry.async_get(ENTITY_ID).device_id
    ]


@websocket
@pytest.mark.parametrize(
    "notification",
    [
        pytest.param("OnQuit", id="quit"),
        pytest.param("OnRestart", id="restart"),
        pytest.param("OnSleep", id="sleep"),
    ],
)
async def test_websocket_system_notification(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: str,
) -> None:
    """Test Kodi going away turns the state off and closes the connection."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await attach_turn_on_automation(hass)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING

    await getattr(mock_connection.server.System, notification)("xbmc", None)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF
    mock_connection.close.assert_awaited_once()

    mock_connection.server.Player.OnStop(
        "xbmc", {"end": False, "item": {"id": 1, "type": "movie"}}
    )
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF


@websocket
@pytest.mark.parametrize(
    ("core_state", "trigger"),
    [
        pytest.param(
            CoreState.not_running, start_home_assistant, id="home_assistant_started"
        ),
        pytest.param(CoreState.running, pass_watchdog_interval, id="watchdog_interval"),
    ],
)
async def test_watchdog_connects(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    core_state: CoreState,
    trigger: Callable[[HomeAssistant], Awaitable[None]],
) -> None:
    """Test the watchdog connects the websocket and refreshes the state."""

    async def connect() -> None:
        mock_connection.connected = True

    hass.set_state(core_state)
    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    mock_connection.connect.side_effect = connect

    await trigger(hass)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING


@websocket
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(CannotConnectError("Timeout"), id="cannot_connect"),
        pytest.param(TransportError("Connection lost"), id="transport"),
    ],
)
async def test_watchdog_ping_failure(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Test a failed ping turns the state off and logs only once."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    mock_kodi.ping.side_effect = error

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    mock_connection.close.assert_awaited_once()

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_watchdog_connect_failure(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a failed reconnect keeps the state off and logs only once."""
    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1
    mock_connection.close.assert_not_awaited()


@websocket
async def test_watchdog_logs_again_after_ping_failure_and_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a ping failing again after a reconnect is reported again."""
    await setup_integration(hass, mock_config_entry)

    mock_kodi.ping.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1
    assert not mock_connection.connected

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)
    assert mock_connection.connected

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 2


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_watchdog_logs_again_after_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a connection lost after a reconnect is reported again."""

    async def connect() -> None:
        mock_connection.connected = True

    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await setup_integration(hass, mock_config_entry)
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1

    mock_connection.connect.side_effect = connect
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE

    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 2


@websocket
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(TransportError("No reply"), id="transport"),
        pytest.param(ProtocolError("No version"), id="protocol"),
    ],
)
async def test_watchdog_reconnect_without_version(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Test a reconnected Kodi that does not report its version stays off."""
    await setup_integration(hass, mock_config_entry)
    get_application_properties = mock_kodi.get_application_properties.side_effect

    mock_connection.connected = False
    mock_kodi.get_application_properties.side_effect = error
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1

    mock_kodi.get_application_properties.side_effect = get_application_properties
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE
    assert info_records(caplog, "Kodi at 1.1.1.1 is available again") == 1


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_reload_keeps_version_while_kodi_is_off(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
) -> None:
    """Test the device keeps its version if Kodi is off when the entry loads."""
    await setup_integration(hass, mock_config_entry)
    mock_connection.connect.side_effect = CannotConnectError

    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, mock_config_entry.unique_id), mock_config_entry.entry_id
    )
    assert device.sw_version == "21.2"


@websocket
async def test_watchdog_reconnects_after_quit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the state returns once Kodi is back after it quit."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)

    await mock_connection.server.System.OnQuit("xbmc", None)
    await mock_connection.server.System.OnQuit("xbmc", None)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    assert not mock_connection.connected

    await advance_time(hass, freezer, WATCHDOG_INTERVAL - timedelta(seconds=1))
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    await advance_time(hass, freezer, timedelta(seconds=1))
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING


@websocket
async def test_watchdog_reconnect_refreshes_state_and_version(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a reconnect after a silently lost connection refreshes the entity."""

    async def get_application_properties(properties: list[str]) -> dict[str, Any]:
        return {
            "version": {"major": 22, "minor": 0, "tag": "stable"},
            "volume": 50,
            "muted": False,
        }

    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE

    mock_connection.connected = False
    await set_playing(hass, mock_kodi)
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING

    mock_connection.connected = False
    mock_kodi.get_application_properties.side_effect = get_application_properties
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, mock_config_entry.unique_id), mock_config_entry.entry_id
    )
    assert device.sw_version == "22.0"


@websocket
async def test_watchdog_recovers_from_failed_version_request(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the watchdog asks for the version again if Kodi did not answer."""
    get_application_properties = mock_kodi.get_application_properties.side_effect
    failed = False

    def fail_once(properties: list[str]) -> dict[str, Any]:
        nonlocal failed
        if not failed:
            failed = True
            raise TransportError("No reply")
        return get_application_properties(properties)

    mock_kodi.get_application_properties.side_effect = fail_once
    await set_playing(hass, mock_kodi)

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, mock_config_entry.unique_id), mock_config_entry.entry_id
    )
    assert device.sw_version == "21.2"
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 0


@websocket
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ProtocolError("No version"), id="protocol"),
        pytest.param(TransportError("No reply"), id="transport"),
    ],
)
async def test_watchdog_closes_connection_without_version(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Test a Kodi that answers the ping but not the version request is off."""
    mock_kodi.get_application_properties.side_effect = error

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    mock_connection.close.assert_awaited_once()
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_watchdog_waits_for_slow_connect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the watchdog does not connect again while a connect is pending."""
    connected = asyncio.Event()

    async def connect() -> None:
        await connected.wait()
        mock_connection.connected = True

    await setup_integration(hass, mock_config_entry)
    mock_connection.connected = False
    mock_connection.connect.reset_mock()
    mock_connection.connect.side_effect = connect

    freezer.tick(WATCHDOG_INTERVAL)
    async_fire_time_changed(hass)
    freezer.tick(WATCHDOG_INTERVAL)
    async_fire_time_changed(hass)
    connected.set()
    await hass.async_block_till_done()

    mock_connection.connect.assert_awaited_once()
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE


@pytest.mark.usefixtures("mock_kodi")
@websocket
async def test_unload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test unloading closes the connection and stops the watchdog."""
    await setup_integration(hass, mock_config_entry)

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    mock_connection.close.assert_awaited_once()
    mock_connection.connect.reset_mock()

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)
    await mock_connection.server.System.OnQuit("xbmc", None)
    hass.set_state(CoreState.stopping)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    mock_connection.connect.assert_not_awaited()
    mock_connection.close.assert_awaited_once()


@websocket
async def test_removed_entity_ignores_kodi(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test an entity removed from a loaded entry no longer follows Kodi."""
    await setup_integration(hass, mock_config_entry)
    events = async_capture_events(hass, f"{DOMAIN}_keypress")
    entity_registry.async_remove(ENTITY_ID)
    await hass.async_block_till_done()
    mock_kodi.reset_mock()

    mock_connection.server.Player.OnPause("xbmc", player_notification(0))
    mock_connection.server.Other.OnKeyPress("xbmc", {"key": "volume_up"})
    await mock_connection.server.System.OnQuit("xbmc", None)
    # The entry still handles the quit
    mock_connection.close.assert_awaited_once()
    assert not mock_connection.connected
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID) is None
    assert not events
    mock_kodi.get_players.assert_not_awaited()
    assert mock_connection.connected


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("season", "episode", "expected_season", "expected_episode"),
    [
        pytest.param(-1, -1, None, None, id="unset"),
        pytest.param(-2, -3, None, None, id="other_negative"),
        pytest.param(0, 0, "0", "0", id="special"),
    ],
)
async def test_season_and_episode(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    season: int,
    episode: int,
    expected_season: str | None,
    expected_episode: str | None,
) -> None:
    """Test negative season and episode numbers are not reported, while 0 is kept."""
    await set_playing(
        hass,
        mock_kodi,
        {"title": "Title", "season": season, "episode": episode},
    )
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    attributes = hass.states.get(ENTITY_ID).attributes
    assert (
        attributes.get(MediaPlayerEntityStateAttribute.MEDIA_SEASON) == expected_season
    )
    assert (
        attributes.get(MediaPlayerEntityStateAttribute.MEDIA_EPISODE)
        == expected_episode
    )


@pytest.mark.usefixtures("mock_connection")
async def test_content_id_outside_library(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a file outside the Kodi library has no content ID."""
    await set_playing(
        hass,
        mock_kodi,
        {"label": "Video.mkv", "type": "unknown", "file": "/media/Video.mkv"},
    )
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    state = hass.states.get(ENTITY_ID)
    assert state.state == MediaPlayerState.PLAYING
    assert MediaPlayerEntityStateAttribute.MEDIA_CONTENT_ID not in state.attributes


@pytest.mark.usefixtures("mock_connection")
async def test_empty_series_title_and_album(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test empty series title and album name are not reported."""
    await set_playing(hass, mock_kodi, {"title": "Title", "showtitle": "", "album": ""})
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    attributes = hass.states.get(ENTITY_ID).attributes
    assert MediaPlayerEntityStateAttribute.MEDIA_SERIES_TITLE not in attributes
    assert MediaPlayerEntityStateAttribute.MEDIA_ALBUM_NAME not in attributes


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_watchdog_logs_available_again_once(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the end of an outage is logged once, at info level."""

    async def connect() -> None:
        mock_connection.connected = True

    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await setup_integration(hass, mock_config_entry)
    assert info_records(caplog, "Kodi at 1.1.1.1 is available again") == 0
    mock_connection.connect.side_effect = connect

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert info_records(caplog, "Kodi at 1.1.1.1 is available again") == 1
    assert not [
        record
        for record in caplog.records
        if DOMAIN in record.name.split(".") and record.levelno > logging.INFO
    ]


@pytest.mark.usefixtures("mock_connection")
async def test_poll_logs_unavailable_and_available_once(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test failed polls of an entry without websocket are logged once per outage."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_players.side_effect = TransportError("Connection refused")

    await advance_time(hass, freezer, SCAN_INTERVAL)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert (
        info_records(caplog, "Kodi at 1.1.1.1 is unavailable: Connection refused") == 1
    )
    assert info_records(caplog, "Kodi at 1.1.1.1 is available again") == 0

    mock_kodi.get_players.side_effect = None
    await advance_time(hass, freezer, SCAN_INTERVAL)
    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert info_records(caplog, "Kodi at 1.1.1.1 is available again") == 1
    assert not [
        record
        for record in caplog.records
        if DOMAIN in record.name.split(".") and record.levelno > logging.INFO
    ]


@websocket
@pytest.mark.parametrize(
    ("error", "text"),
    [
        pytest.param(
            cannot_connect(
                TransportError(
                    "Transport Error",
                    None,
                    ClientConnectionError("Connect call failed"),
                )
            ),
            "Kodi at 1.1.1.1 is unavailable: Connect call failed",
            id="cause",
        ),
        pytest.param(
            cannot_connect(TimeoutError()),
            "Kodi at 1.1.1.1 is unavailable: TimeoutError",
            id="timeout",
        ),
        pytest.param(
            TransportError("Transport Error", None, TimeoutError()),
            "Kodi at 1.1.1.1 is unavailable: TimeoutError",
            id="transport_timeout",
        ),
        pytest.param(
            TransportError("Connection lost"),
            "Kodi at 1.1.1.1 is unavailable: Connection lost",
            id="transport_error",
        ),
        pytest.param(
            TransportError(
                "Cannot deserialize response body", None, ValueError("Expecting value")
            ),
            "Kodi at 1.1.1.1 is unavailable: Cannot deserialize response body",
            id="invalid_response",
        ),
        pytest.param(
            TransportError.__new__(TransportError),
            "Kodi at 1.1.1.1 is unavailable: TransportError",
            id="transport_error_without_args",
        ),
        pytest.param(
            ProtocolError(
                -32100, "Failed to execute method.", {"id": "1", "error": {}}
            ),
            "Kodi at 1.1.1.1 is unavailable: Failed to execute method. (-32100)",
            id="error_response",
        ),
        pytest.param(
            CannotConnectError(),
            "Kodi at 1.1.1.1 is unavailable: CannotConnectError",
            id="no_text",
        ),
    ],
)
@pytest.mark.usefixtures("mock_kodi")
async def test_unavailable_log_names_the_cause(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    text: str,
) -> None:
    """Test the unavailable log shows the error behind the PyKodi exception."""
    mock_connection.connected = False
    mock_connection.connect.side_effect = error

    await setup_integration(hass, mock_config_entry)

    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and "is unavailable" in record.getMessage()
    ] == [text]


@websocket
async def test_websocket_update_does_not_log_available(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a refresh while the watchdog reads no version keeps the outage open."""
    await async_setup_component(hass, "homeassistant", {})
    await setup_integration(hass, mock_config_entry)
    mock_connection.connected = False
    mock_kodi.get_application_properties.side_effect = ProtocolError(-32100, "Failed")
    await advance_time(hass, freezer, WATCHDOG_INTERVAL)
    assert mock_connection.connected

    mock_kodi.get_players.reset_mock()
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": ENTITY_ID}, blocking=True
    )

    mock_kodi.get_players.assert_awaited()
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1
    assert info_records(caplog, "is available again") == 0


@pytest.mark.usefixtures("mock_connection")
@websocket
async def test_websocket_update_error_does_not_log_unavailable(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a failed refresh over websocket leaves the outage to the watchdog."""
    await async_setup_component(hass, "homeassistant", {})
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_players.reset_mock()
    mock_kodi.get_players.side_effect = TransportError("No reply")

    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": ENTITY_ID}, blocking=True
    )

    mock_kodi.get_players.assert_awaited()
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 0


def _artist(artist_id: int, name: str) -> dict[str, Any]:
    return {"artist": name, "artistid": artist_id, "label": name}


def _album(album_id: int, title: str, artist_id: int) -> dict[str, Any]:
    return {"albumid": album_id, "artistid": [artist_id], "label": title}


def _song(song_id: int, title: str, artist_id: int) -> dict[str, Any]:
    return {"artistid": [artist_id], "label": title, "songid": song_id}


LIBRARY = {
    "artists": [
        _artist(1, "MrX Lamp"),
        _artist(2, "Mr. Lamp"),
        _artist(3, "[Missing Tag]"),
        _artist(4, "The Lanterns"),
    ],
    "albums": [
        _album(10, "Harbour Lights", 4),
        _album(11, "Night Drive", 4),
        _album(12, "Night Drive", 2),
        _album(13, "Unknown", 3),
    ],
    "songs": [
        _song(20, "Night Drive", 4),
        _song(21, "Night Drive (Live)", 4),
        _song(22, "Morning Light", 2),
        _song(23, "Night Drive", 2),
        _song(24, "Lamp Post", 2),
        _song(25, "Lamp\u00a0Light", 2),
    ],
}
EMPTY_LIBRARY: dict[str, list[dict[str, Any]]] = {
    "artists": [],
    "albums": [],
    "songs": [],
}


def set_library(mock_kodi: MagicMock, library: dict[str, list[dict[str, Any]]]) -> None:
    """Answer the library queries of the client like Kodi does."""

    def result(key: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        limits = {"limits": {"end": len(items), "start": 0, "total": len(items)}}
        return {key: items, **limits} if items else limits

    def by_artist(key: str, artist_id: int | None) -> dict[str, Any]:
        # Without properties Kodi only returns the ID and the label
        return result(
            key,
            [
                {field: value for field, value in item.items() if field != "artistid"}
                for item in library[key]
                if not artist_id or artist_id in item["artistid"]
            ],
        )

    mock_kodi.get_artists.side_effect = lambda properties=None: result(
        "artists", library["artists"]
    )
    mock_kodi.get_albums.side_effect = (
        lambda artist_id=None, album_id=None, properties=None: by_artist(
            "albums", artist_id
        )
    )
    mock_kodi.get_songs.side_effect = (
        lambda artist_id=None, album_id=None, properties=None: by_artist(
            "songs", artist_id
        )
    )


def playlist_writes(mock_kodi: MagicMock) -> list[Any]:
    """Return the calls of the client that add to the playlist."""
    return [
        client_call
        for client_call in mock_kodi.mock_calls
        if client_call[0].startswith("add_")
    ]


async def add_to_playlist(hass: HomeAssistant, **data: str) -> None:
    """Call the add_to_playlist action on the Kodi media player."""
    await hass.services.async_call(
        DOMAIN,
        "add_to_playlist",
        {ATTR_ENTITY_ID: ENTITY_ID, **data},
        blocking=True,
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("data", "method", "item_id"),
    [
        pytest.param(
            {"media_type": "SONG", "media_id": "22"},
            "add_song_to_playlist",
            22,
            id="song_id",
        ),
        pytest.param(
            {"media_type": "SONG", "media_id": "22", "media_name": "Night Drive"},
            "add_song_to_playlist",
            22,
            id="song_id_before_name",
        ),
        pytest.param(
            {"media_type": "ALBUM", "media_id": "12"},
            "add_album_to_playlist",
            12,
            id="album_id",
        ),
        pytest.param(
            {"media_type": "ALBUM", "media_id": "12", "media_name": "Harbour Lights"},
            "add_album_to_playlist",
            12,
            id="album_id_before_name",
        ),
        pytest.param(
            {"media_type": "SONG", "media_name": "night drive"},
            "add_song_to_playlist",
            20,
            id="first_best_song",
        ),
        pytest.param(
            {"media_type": "SONG", "media_name": "Night Drive (Live)"},
            "add_song_to_playlist",
            21,
            id="song_name_with_parentheses",
        ),
        pytest.param(
            {"media_type": "SONG", "media_name": "Lamp\u00a0Light"},
            "add_song_to_playlist",
            25,
            id="song_name_with_no_break_space",
        ),
        pytest.param(
            {
                "media_type": "SONG",
                "media_name": "Night Drive",
                "artist_name": "Mr. Lamp",
            },
            "add_song_to_playlist",
            23,
            id="song_of_artist_with_dot",
        ),
        pytest.param(
            {"media_type": "SONG", "media_name": "morning  drive "},
            "add_song_to_playlist",
            20,
            id="partial_song_name",
        ),
        pytest.param(
            {
                "media_type": "ALBUM",
                "media_name": "Night Drive",
                "artist_name": "Mr. Lamp",
            },
            "add_album_to_playlist",
            12,
            id="album_of_artist",
        ),
        pytest.param(
            {"media_type": "ALBUM", "media_name": "harbour"},
            "add_album_to_playlist",
            10,
            id="partial_album_name",
        ),
    ],
)
async def test_add_to_playlist(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    data: dict[str, str],
    method: str,
    item_id: int,
) -> None:
    """Test adding a song or an album to the playlist by ID or by name."""
    set_library(mock_kodi, LIBRARY)
    await setup_integration(hass, mock_config_entry)

    await add_to_playlist(hass, **data)

    assert playlist_writes(mock_kodi) == [getattr(call, method)(item_id)]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("data", "album_ids"),
    [
        pytest.param({"artist_name": "The Lanterns"}, [10, 11], id="no_media_name"),
        pytest.param(
            {"media_name": "", "artist_name": "The Lanterns"},
            [10, 11],
            id="empty_media_name",
        ),
        pytest.param(
            {"media_name": "ALL", "artist_name": "the lanterns"}, [10, 11], id="all"
        ),
        pytest.param({"artist_name": "[Missing Tag]"}, [13], id="artist_with_brackets"),
    ],
)
async def test_add_all_albums_to_playlist(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    data: dict[str, str],
    album_ids: list[int],
) -> None:
    """Test adding all albums of an artist to the playlist."""
    set_library(mock_kodi, LIBRARY)
    await setup_integration(hass, mock_config_entry)

    await add_to_playlist(hass, media_type="ALBUM", **data)

    assert playlist_writes(mock_kodi) == [
        call.add_album_to_playlist(album_id) for album_id in album_ids
    ]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("library", "data", "translation_key", "placeholders"),
    [
        pytest.param(
            LIBRARY,
            {"media_type": "song", "media_id": "22"},
            "invalid_media_type",
            {"media_type": "song"},
            id="media_type",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "SONG", "media_id": "22a"},
            "invalid_media_id",
            {"media_id": "22a"},
            id="song_id",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "SONG", "media_id": ""},
            "invalid_media_id",
            {"media_id": ""},
            id="empty_song_id",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "ALBUM", "media_id": "twelve"},
            "invalid_media_id",
            {"media_id": "twelve"},
            id="album_id",
        ),
        pytest.param(
            LIBRARY, {"media_type": "SONG"}, "missing_media", None, id="no_song"
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "SONG", "media_name": ""},
            "missing_media",
            None,
            id="empty_song_name",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "ALBUM"},
            "missing_artist_name",
            None,
            id="all_albums_without_artist",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "ALBUM", "media_name": ""},
            "missing_artist_name",
            None,
            id="empty_album_name_without_artist",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "SONG", "media_name": "Thunder Road"},
            "song_not_found",
            {"media_name": "Thunder Road"},
            id="song",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "SONG", "media_name": "Driv"},
            "song_not_found",
            {"media_name": "Driv"},
            id="part_of_word",
        ),
        pytest.param(
            LIBRARY,
            {
                "media_type": "SONG",
                "media_name": "Morning Light",
                "artist_name": "The Lanterns",
            },
            "song_not_found",
            {"media_name": "Morning Light"},
            id="song_of_other_artist",
        ),
        pytest.param(
            EMPTY_LIBRARY,
            {"media_type": "SONG", "media_name": "Night Drive"},
            "song_not_found",
            {"media_name": "Night Drive"},
            id="song_in_empty_library",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "ALBUM", "media_name": "Thunder Road"},
            "album_not_found",
            {"media_name": "Thunder Road"},
            id="album",
        ),
        pytest.param(
            EMPTY_LIBRARY,
            {"media_type": "ALBUM", "media_name": "Night Drive"},
            "album_not_found",
            {"media_name": "Night Drive"},
            id="album_in_empty_library",
        ),
        pytest.param(
            LIBRARY,
            {
                "media_type": "SONG",
                "media_name": "Night Drive",
                "artist_name": "Mister",
            },
            "artist_not_found",
            {"artist_name": "Mister"},
            id="artist_of_song",
        ),
        pytest.param(
            LIBRARY,
            {
                "media_type": "ALBUM",
                "media_name": "Night Drive",
                "artist_name": "Mister",
            },
            "artist_not_found",
            {"artist_name": "Mister"},
            id="artist_of_album",
        ),
        pytest.param(
            EMPTY_LIBRARY,
            {"media_type": "ALBUM", "artist_name": "The Lanterns"},
            "artist_not_found",
            {"artist_name": "The Lanterns"},
            id="artist_in_empty_library",
        ),
        pytest.param(
            LIBRARY,
            {"media_type": "ALBUM", "media_name": "ALL", "artist_name": "MrX Lamp"},
            "no_albums",
            {"artist_name": "MrX Lamp"},
            id="artist_without_albums",
        ),
    ],
)
async def test_add_to_playlist_invalid_input(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    library: dict[str, list[dict[str, Any]]],
    data: dict[str, str],
    translation_key: str,
    placeholders: dict[str, str] | None,
) -> None:
    """Test invalid input or media missing from the library adds nothing."""
    set_library(mock_kodi, library)
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(ServiceValidationError) as exc_info:
        await add_to_playlist(hass, **data)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == placeholders
    assert playlist_writes(mock_kodi) == []


def command(service: str, data: dict[str, Any], method: str, func: str) -> Any:
    """Return a media player action and the Kodi request it sends."""
    return pytest.param(service, data, method, func, id=service)


COMMANDS = [
    command("volume_up", {}, "volume_up", "async_volume_up"),
    command("volume_down", {}, "volume_down", "async_volume_down"),
    command(
        "volume_set",
        {"volume_level": 0.5},
        "set_volume_level",
        "async_set_volume_level",
    ),
    command("volume_mute", {"is_volume_muted": True}, "mute", "async_mute_volume"),
    command("media_play_pause", {}, "play_pause", "async_media_play_pause"),
    command("media_play", {}, "play", "async_media_play"),
    command("media_pause", {}, "pause", "async_media_pause"),
    command("media_stop", {}, "stop", "async_media_stop"),
    command("media_next_track", {}, "next_track", "async_media_next_track"),
    command("media_previous_track", {}, "previous_track", "async_media_previous_track"),
    command("media_seek", {"seek_position": 10}, "media_seek", "async_media_seek"),
    command(
        "play_media",
        {"media_content_type": "channel", "media_content_id": "5"},
        "play_channel",
        "async_play_media",
    ),
]


async def media_player_action(
    hass: HomeAssistant, service: str, data: dict[str, Any]
) -> None:
    """Call a media player action on the Kodi media player."""
    await hass.services.async_call(
        "media_player",
        service,
        {ATTR_ENTITY_ID: ENTITY_ID, **data},
        blocking=True,
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("service", "data", "method", "func"),
    [
        *COMMANDS,
        command("shuffle_set", {"shuffle": True}, "set_shuffle", "async_set_shuffle"),
    ],
)
async def test_command_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    service: str,
    data: dict[str, Any],
    method: str,
    func: str,
) -> None:
    """Test a command Kodi fails raises a translated error."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    getattr(mock_kodi, method).side_effect = TransportError("Connection lost")

    with pytest.raises(HomeAssistantError) as exc_info:
        await media_player_action(hass, service, data)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "communication_error"
    assert exc_info.value.translation_placeholders == {"name": "name", "func": func}


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "translation_key", "text"),
    [
        pytest.param(
            TransportError("Transport Error", None, ClientConnectionError("Reset")),
            "communication_error",
            "Reset",
            id="connection_error",
        ),
        pytest.param(
            ProtocolError(-32100, "Failed to execute method.", {"error": {}}),
            "kodi_error",
            "Failed to execute method. (-32100)",
            id="kodi_error",
        ),
    ],
)
async def test_command_error_reason(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    translation_key: str,
    text: str,
) -> None:
    """Test the error of a command names the kind of failure and logs its reason."""
    caplog.set_level(logging.DEBUG)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.play_pause.side_effect = error

    with pytest.raises(HomeAssistantError) as exc_info:
        await media_player_action(hass, "media_play_pause", {})

    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_media_play_pause",
    }
    assert exc_info.value.__cause__ is error
    assert [
        (record.name, record.levelno, record.getMessage())
        for record in caplog.records
        if record.getMessage().startswith("Running ")
    ] == [
        (
            "custom_components.kodi.media_player",
            logging.DEBUG,
            f"Running async_media_play_pause on name failed: {text}",
        )
    ]


async def make_kodi_idle(
    hass: HomeAssistant, mock_kodi: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Let a poll find Kodi with nothing playing."""
    set_idle(mock_kodi)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE


# The entity ID Home Assistant derives from the alias of the automation
TURN_ON_AUTOMATION = "automation.turn_on_kodi"


async def attach_turn_on_automation(hass: HomeAssistant) -> None:
    """Set up an automation on the turn on trigger of the Kodi device."""
    entry = er.async_get(hass).async_get(ENTITY_ID)
    assert await async_setup_component(
        hass,
        automation.DOMAIN,
        {
            automation.DOMAIN: {
                "alias": "Turn on Kodi",
                "trigger": {
                    "platform": "device",
                    "domain": DOMAIN,
                    "device_id": entry.device_id,
                    "entity_id": entry.id,
                    "type": "turn_on",
                },
                "action": {"event": "kodi_test_turned_on"},
            }
        },
    )
    await hass.async_block_till_done()


async def turn_off_by_failed_poll(
    hass: HomeAssistant, mock_kodi: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Let a poll fail like it does when Kodi stops answering over HTTP.

    A turn on automation keeps the media player available, so it takes actions.
    """
    await attach_turn_on_automation(hass)
    get_players = mock_kodi.get_players.side_effect
    mock_kodi.get_players.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.get_players.side_effect = get_players
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(("service", "data", "method", "func"), COMMANDS)
async def test_command_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    service: str,
    data: dict[str, Any],
    method: str,
    func: str,
) -> None:
    """Test a command Kodi fails while it is off says that Kodi is off."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await turn_off_by_failed_poll(hass, mock_kodi, freezer)
    error = TransportError("Connection lost")
    getattr(mock_kodi, method).side_effect = error

    with pytest.raises(HomeAssistantError) as exc_info:
        await media_player_action(hass, service, data)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "kodi_off"
    assert exc_info.value.translation_placeholders == {"name": "name", "func": func}
    assert exc_info.value.__cause__ is error


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(("service", "data", "method", "func"), COMMANDS)
async def test_command_succeeds_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    service: str,
    data: dict[str, Any],
    method: str,
    func: str,
) -> None:
    """Test a command Kodi runs while the state is still off succeeds."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await turn_off_by_failed_poll(hass, mock_kodi, freezer)

    await media_player_action(hass, service, data)

    getattr(mock_kodi, method).assert_awaited_once()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("make_state", "translation_key"),
    [
        pytest.param(make_kodi_idle, "communication_error", id="idle"),
        pytest.param(turn_off_by_failed_poll, "kodi_off", id="off"),
    ],
)
async def test_command_error_names_the_renamed_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    make_state: Callable[
        [HomeAssistant, MagicMock, FrozenDateTimeFactory], Awaitable[None]
    ],
    translation_key: str,
) -> None:
    """Test the error of a command uses the name the user gave the device."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await make_state(hass, mock_kodi, freezer)
    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    device_registry.async_update_device(device.id, name_by_user="Living room")
    mock_kodi.volume_up.side_effect = TransportError("Connection lost")

    with pytest.raises(HomeAssistantError) as exc_info:
        await media_player_action(hass, "volume_up", {})

    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders["name"] == "Living room"


def refresh_error_records(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    """Return the log records of failed refreshes."""
    return [
        record
        for record in caplog.records
        if record.name == "custom_components.kodi.media_player"
        and record.getMessage().startswith("Error refreshing media_player.name")
    ]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(TransportError("No reply"), "No reply", id="transport"),
        pytest.param(
            TransportError("Transport Error", None, ClientConnectionError("Refused")),
            "Refused",
            id="transport_cause",
        ),
        pytest.param(
            kodi_error(-32602, "Invalid params."),
            "Invalid params. (-32602)",
            id="protocol",
        ),
    ],
)
async def test_polled_refresh_error_is_a_debug_message(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    reason: str,
) -> None:
    """Test a poll Kodi fails halfway is logged at debug next to the info."""
    caplog.set_level(logging.DEBUG)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_application_properties.side_effect = error

    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert [
        (record.levelno, record.getMessage())
        for record in refresh_error_records(caplog)
    ] == [(logging.DEBUG, f"Error refreshing {ENTITY_ID}: {reason}")]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@websocket
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(TransportError("No reply"), "No reply", id="transport"),
        pytest.param(
            kodi_error(-32602, "Invalid params."),
            "Invalid params. (-32602)",
            id="protocol",
        ),
    ],
)
async def test_websocket_refresh_error_is_a_debug_message(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    reason: str,
) -> None:
    """Test a refresh Kodi fails leaves the logging to the watchdog."""
    caplog.set_level(logging.DEBUG)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    mock_kodi.get_playing_item_properties.side_effect = error

    mock_connection.server.Player.OnPause("xbmc", player_notification(0))
    await hass.async_block_till_done()

    assert [
        (record.levelno, record.getMessage())
        for record in refresh_error_records(caplog)
    ] == [(logging.DEBUG, f"Error refreshing {ENTITY_ID}: {reason}")]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.usefixtures("mock_connection")
async def test_failed_poll_is_a_debug_message(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a poll Kodi does not answer is logged at debug next to the info."""
    caplog.set_level(logging.DEBUG)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)

    await turn_off_by_failed_poll(hass, mock_kodi, freezer)

    assert [
        (record.levelno, record.getMessage())
        for record in refresh_error_records(caplog)
    ] == [(logging.DEBUG, f"Error refreshing {ENTITY_ID}: Connection lost")]
    assert info_records(caplog, "Kodi at 1.1.1.1 is unavailable") == 1


@pytest.mark.usefixtures("mock_connection")
async def test_refresh_error_keeps_the_credentials_out_of_the_log(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the log of a failed refresh leaves out the login sent to Kodi."""
    caplog.set_level(logging.DEBUG)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_players.side_effect = login_page_error()

    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert [record.getMessage() for record in refresh_error_records(caplog)] == [
        f"Error refreshing {ENTITY_ID}: 200, message='Attempt to decode JSON with "
        "unexpected mimetype: text/html', url='http://1.1.1.1:8080/jsonrpc'"
    ]
    assert "dXNlcjpwYXNz" not in caplog.text


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("make_state", "message"),
    [
        pytest.param(
            make_kodi_idle,
            "Could not communicate with name to run async_volume_up",
            id="idle",
        ),
        pytest.param(
            turn_off_by_failed_poll,
            "name is off and cannot run async_volume_up",
            id="off",
        ),
    ],
)
async def test_background_command_error_keeps_the_credentials_out_of_the_log(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    make_state: Callable[
        [HomeAssistant, MagicMock, FrozenDateTimeFactory], Awaitable[None]
    ],
    message: str,
) -> None:
    """Test the logged error of a command run in the background leaves out the login."""
    caplog.set_level(logging.DEBUG)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await make_state(hass, mock_kodi, freezer)
    mock_kodi.volume_up.side_effect = login_page_error()

    await hass.services.async_call(
        "media_player", "volume_up", {ATTR_ENTITY_ID: ENTITY_ID}
    )
    await hass.async_block_till_done()

    assert [
        str(record.exc_info[1])
        for record in caplog.records
        if record.name == "homeassistant.core" and record.exc_info
    ] == [message]
    assert (
        "Running async_volume_up on name failed: 200, message='Attempt to decode "
        "JSON with unexpected mimetype: text/html', url='http://1.1.1.1:8080/jsonrpc'"
    ) in caplog.text
    assert "dXNlcjpwYXNz" not in caplog.text


ADD_TO_PLAYLIST_KODI_CALLS = [
    pytest.param(
        {"media_type": "SONG", "media_name": "Night Drive", "artist_name": "Mr. Lamp"},
        "get_artists",
        id="find_artist",
    ),
    pytest.param(
        {"media_type": "SONG", "media_name": "Night Drive"},
        "get_songs",
        id="find_song",
    ),
    pytest.param(
        {"media_type": "ALBUM", "media_name": "Night Drive"},
        "get_albums",
        id="find_album",
    ),
    pytest.param(
        {"media_type": "ALBUM", "media_name": "ALL", "artist_name": "Mr. Lamp"},
        "get_albums",
        id="all_albums",
    ),
    pytest.param(
        {"media_type": "SONG", "media_id": "22"},
        "add_song_to_playlist",
        id="add_song",
    ),
    pytest.param(
        {"media_type": "ALBUM", "media_id": "12"},
        "add_album_to_playlist",
        id="add_album",
    ),
]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(TransportError("No reply"), "communication_error", id="transport"),
        pytest.param(
            kodi_error(-32602, "Invalid params."), "kodi_error", id="protocol"
        ),
    ],
)
@pytest.mark.parametrize(("data", "method"), ADD_TO_PLAYLIST_KODI_CALLS)
async def test_add_to_playlist_kodi_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    data: dict[str, str],
    method: str,
    error: Exception,
    translation_key: str,
) -> None:
    """Test kodi.add_to_playlist reports a failed Kodi request."""
    set_library(mock_kodi, LIBRARY)
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    getattr(mock_kodi, method).side_effect = error

    with pytest.raises(HomeAssistantError) as exc_info:
        await add_to_playlist(hass, **data)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_add_media_to_playlist",
    }


@pytest.mark.usefixtures("mock_connection")
async def test_add_to_playlist_fails_between_albums(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test kodi.add_to_playlist reports a failed write after an added album."""
    set_library(mock_kodi, LIBRARY)
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.add_album_to_playlist.side_effect = [
        None,
        kodi_error(-32602, "Invalid params."),
    ]

    with pytest.raises(HomeAssistantError) as exc_info:
        await add_to_playlist(
            hass, media_type="ALBUM", media_name="ALL", artist_name="The Lanterns"
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "kodi_error"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_add_media_to_playlist",
    }
    assert playlist_writes(mock_kodi) == [
        call.add_album_to_playlist(10),
        call.add_album_to_playlist(11),
    ]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(("data", "method"), ADD_TO_PLAYLIST_KODI_CALLS)
async def test_add_to_playlist_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    data: dict[str, str],
    method: str,
) -> None:
    """Test kodi.add_to_playlist reports a failed request while Kodi is off."""
    set_library(mock_kodi, LIBRARY)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await turn_off_by_failed_poll(hass, mock_kodi, freezer)
    getattr(mock_kodi, method).side_effect = TransportError("Connection lost")

    with pytest.raises(HomeAssistantError) as exc_info:
        await add_to_playlist(hass, **data)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "kodi_off"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_add_media_to_playlist",
    }


@pytest.mark.usefixtures("mock_connection")
async def test_background_add_to_playlist_error_keeps_the_credentials_out_of_the_log(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the logged error of kodi.add_to_playlist in the background has no login."""
    caplog.set_level(logging.DEBUG)
    set_library(mock_kodi, LIBRARY)
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.get_songs.side_effect = login_page_error()

    await hass.services.async_call(
        DOMAIN,
        "add_to_playlist",
        {ATTR_ENTITY_ID: ENTITY_ID, "media_type": "SONG", "media_name": "Night Drive"},
    )
    await hass.async_block_till_done()

    assert [
        str(record.exc_info[1])
        for record in caplog.records
        if record.name == "homeassistant.core" and record.exc_info
    ] == ["Could not communicate with name to run async_add_media_to_playlist"]
    assert (
        "Running async_add_media_to_playlist on name failed: 200, message='Attempt "
        "to decode JSON with unexpected mimetype: text/html', "
        "url='http://1.1.1.1:8080/jsonrpc'"
    ) in caplog.text
    assert "dXNlcjpwYXNz" not in caplog.text


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(
            TransportError("Connection lost"), "communication_error", id="transport"
        ),
        pytest.param(kodi_error(-32100, "Failed"), "kodi_error", id="protocol"),
    ],
)
async def test_command_error_while_idle(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    error: Exception,
    translation_key: str,
) -> None:
    """Test a command Kodi fails while nothing plays is not reported as off."""
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE
    mock_kodi.volume_up.side_effect = error

    with pytest.raises(HomeAssistantError) as exc_info:
        await media_player_action(hass, "volume_up", {})

    assert exc_info.value.translation_key == translation_key


@pytest.mark.usefixtures("mock_connection")
async def test_kodi_error_response_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test an error response of a Kodi that answers again while off says off."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await turn_off_by_failed_poll(hass, mock_kodi, freezer)
    mock_kodi.volume_up.side_effect = kodi_error(-32100, "Failed")

    with pytest.raises(HomeAssistantError) as exc_info:
        await media_player_action(hass, "volume_up", {})

    assert exc_info.value.translation_key == "kodi_off"


PLAY_MEDIA_TYPES = [
    "channel",
    "playlist",
    "movie",
    "episode",
    "artist",
    "album",
    "track",
]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "kodi_calls"),
    [
        pytest.param("channel", [call.play_channel(5)], id="channel"),
        pytest.param("playlist", [call.play_playlist(5)], id="playlist"),
        pytest.param("movie", [call.play_item({"movieid": 5})], id="movie"),
        pytest.param("episode", [call.play_item({"episodeid": 5})], id="episode"),
        pytest.param(
            "artist",
            [
                call.clear_playlist(),
                call.add_artist_to_playlist(5),
                call.play_playlist(0),
            ],
            id="artist",
        ),
        pytest.param(
            "album",
            [
                call.clear_playlist(),
                call.add_album_to_playlist(5),
                call.play_playlist(0),
            ],
            id="album",
        ),
        pytest.param(
            "track",
            [
                call.clear_playlist(),
                call.add_song_to_playlist(5),
                call.play_playlist(0),
            ],
            id="track",
        ),
    ],
)
async def test_play_media_by_library_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    kodi_calls: list[Any],
) -> None:
    """Test play_media sends the media ID to Kodi as a number."""
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.reset_mock()

    await media_player_action(
        hass, "play_media", {"media_content_type": media_type, "media_content_id": "5"}
    )

    action_calls = mock_kodi.method_calls[: len(kodi_calls)]
    # The repr tells an ID of 5 from 5.0, which compare equal
    assert repr(action_calls) == repr(kodi_calls)
    # Home Assistant refreshes a polled entity after an action
    assert {name for name, _, _ in mock_kodi.method_calls[len(kodi_calls) :]} == {
        "get_players",
        "thumbnail_url",
    }


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "media_type", [pytest.param(value, id=value) for value in PLAY_MEDIA_TYPES]
)
async def test_play_media_rejects_an_id_that_is_not_a_number(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
) -> None:
    """Test play_media with a media ID that is not a number leaves Kodi alone."""
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.reset_mock()

    with pytest.raises(ServiceValidationError) as exc_info:
        await media_player_action(
            hass,
            "play_media",
            {"media_content_type": media_type, "media_content_id": "five"},
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "invalid_media_id"
    assert exc_info.value.translation_placeholders == {"media_id": "five"}
    assert mock_kodi.method_calls == []


def kodi_episodes(*numbers: tuple[int, int, int]) -> dict[str, Any]:
    """Return a reply of VideoLibrary.GetEpisodes with the season and episode."""
    return {
        "episodes": [
            {"episodeid": episode_id, "season": season, "episode": episode}
            for episode_id, season, episode in numbers
        ]
    }


async def play_episodes(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    media_id: str,
) -> None:
    """Set up an idle Kodi and play a TV show or a season on it."""
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.reset_mock()

    await media_player_action(
        hass,
        "play_media",
        {"media_content_type": media_type, "media_content_id": media_id},
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "season_details", "kodi_calls"),
    [
        pytest.param(
            "tvshow",
            "5",
            None,
            [call.get_episodes(5, None, ["season", "episode"])],
            id="tv_show",
        ),
        pytest.param(
            "season",
            "5/2",
            None,
            [call.get_episodes(5, 2, ["season", "episode"])],
            id="browsed_season",
        ),
        pytest.param(
            "season",
            "7",
            {"seasondetails": {"tvshowid": 5, "season": 2, "label": "Season 2"}},
            [
                call.get_season_details(7, ["tvshowid", "season"]),
                call.get_episodes(5, 2, ["season", "episode"]),
            ],
            id="kodi_season_id",
        ),
    ],
)
async def test_play_media_episodes(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    media_id: str,
    season_details: dict[str, Any] | None,
    kodi_calls: list[Any],
) -> None:
    """Test a TV show or a season plays its episodes in order from the video playlist."""
    mock_kodi.get_season_details.return_value = season_details
    mock_kodi.get_episodes.return_value = kodi_episodes(
        (12, 2, 2), (13, 3, 1), (11, 2, 1), (14, 10, 1)
    )

    await play_episodes(
        hass, mock_config_entry, mock_kodi, freezer, media_type, media_id
    )

    episodes = [
        {"episodeid": 11},
        {"episodeid": 12},
        {"episodeid": 13},
        {"episodeid": 14},
    ]
    expected = [
        *kodi_calls,
        call.clear_playlist(1),
        call.add_to_playlist(1, episodes),
        call.play_playlist(1),
    ]
    action_calls = mock_kodi.method_calls[: len(expected)]
    # The repr tells an ID of 5 from 5.0, which compare equal
    assert repr(action_calls) == repr(expected)
    # Home Assistant refreshes a polled entity after an action
    assert {name for name, _, _ in mock_kodi.method_calls[len(expected) :]} == {
        "get_players",
        "thumbnail_url",
    }


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "reply", "season", "episodes"),
    [
        pytest.param(
            "tvshow",
            "5",
            kodi_episodes((11, 1, 1), (10, 0, 1)),
            None,
            [{"episodeid": 11}],
            id="tv_show_without_specials",
        ),
        pytest.param(
            "season",
            "5/0",
            kodi_episodes((11, 0, 2), (10, 0, 1)),
            0,
            [{"episodeid": 10}, {"episodeid": 11}],
            id="specials",
        ),
    ],
)
async def test_play_media_specials_only_as_a_season(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    media_id: str,
    reply: dict[str, Any],
    season: int | None,
    episodes: list[dict[str, int]],
) -> None:
    """Test a TV show plays without season 0, while season 0 plays its specials."""
    mock_kodi.get_episodes.return_value = reply

    await play_episodes(
        hass, mock_config_entry, mock_kodi, freezer, media_type, media_id
    )

    # The repr tells a season of 0 from False, which pykodi leaves out
    assert repr(mock_kodi.get_episodes.call_args_list) == repr(
        [call(5, season, ["season", "episode"])]
    )
    mock_kodi.add_to_playlist.assert_called_once_with(1, episodes)


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_ids", "started"),
    [
        pytest.param(
            "tvshow",
            ("5", "6"),
            [[{"episodeid": 50}], [{"episodeid": 60}]],
            id="tv_shows",
        ),
        pytest.param(
            "season",
            ("5/0", "6/0"),
            [[{"episodeid": 50}], [{"episodeid": 60}]],
            id="seasons",
        ),
        pytest.param("album", ("5", "6"), [[5], [6]], id="albums"),
    ],
)
async def test_play_media_at_the_same_time_keeps_each_playlist(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    media_ids: tuple[str, str],
    started: list[list[Any]],
) -> None:
    """Test two play_media actions at once each start their own playlist."""
    playlist: list[Any] = []
    started_with: list[list[Any]] = []

    async def let_the_other_action_run(steps: int = 2) -> None:
        for _ in range(steps):
            await asyncio.sleep(0)

    async def clear_playlist(*args: Any) -> None:
        await let_the_other_action_run()
        playlist.clear()

    async def add_to_playlist(playlist_id: int, items: list[Any]) -> None:
        await let_the_other_action_run()
        playlist.extend(items)

    async def add_album_to_playlist(album_id: int) -> None:
        await let_the_other_action_run()
        playlist.append(album_id)

    async def play_playlist(playlist_id: int) -> None:
        # Long enough for the other action to replace the playlist meanwhile
        await let_the_other_action_run(10)
        started_with.append(list(playlist))

    mock_kodi.clear_playlist.side_effect = clear_playlist
    mock_kodi.add_to_playlist.side_effect = add_to_playlist
    mock_kodi.add_album_to_playlist.side_effect = add_album_to_playlist
    mock_kodi.play_playlist.side_effect = play_playlist
    mock_kodi.get_episodes.side_effect = lambda tv_show_id, season, properties: (
        kodi_episodes((tv_show_id * 10, 1, 1))
    )
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)

    await asyncio.gather(
        *(
            media_player_action(
                hass,
                "play_media",
                {"media_content_type": media_type, "media_content_id": media_id},
            )
            for media_id in media_ids
        )
    )

    assert started_with == started


@pytest.mark.usefixtures("mock_connection")
async def test_play_media_looks_up_episodes_while_another_plays(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a play_media action gets its episodes while another holds the playlist."""
    lookups_at_start: list[int] = []

    async def play_playlist(playlist_id: int) -> None:
        # Let the other action run while this one starts the playlist
        for _ in range(10):
            await asyncio.sleep(0)
        lookups_at_start.append(mock_kodi.get_episodes.call_count)

    mock_kodi.get_episodes.side_effect = lambda tv_show_id, season, properties: (
        kodi_episodes((tv_show_id * 10, 1, 1))
    )
    mock_kodi.play_playlist.side_effect = play_playlist
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)

    await asyncio.gather(
        *(
            media_player_action(
                hass,
                "play_media",
                {"media_content_type": "tvshow", "media_content_id": media_id},
            )
            for media_id in ("5", "6")
        )
    )

    assert lookups_at_start == [2, 2]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "reply"),
    [
        pytest.param("tvshow", "5", {"limits": {"total": 0}}, id="empty_tv_show"),
        pytest.param(
            "tvshow", "5", kodi_episodes((10, 0, 1)), id="tv_show_with_specials_only"
        ),
        pytest.param("season", "5/3", {"limits": {"total": 0}}, id="empty_season"),
    ],
)
async def test_play_media_without_episodes(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    media_id: str,
    reply: dict[str, Any],
) -> None:
    """Test a TV show or a season without episodes leaves the playlist alone."""
    mock_kodi.get_episodes.return_value = reply

    with pytest.raises(ServiceValidationError) as exc_info:
        await play_episodes(
            hass, mock_config_entry, mock_kodi, freezer, media_type, media_id
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "no_episodes"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "media_id": media_id,
    }
    assert [name for name, _, _ in mock_kodi.method_calls] == ["get_episodes"]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "translation_key"),
    [
        pytest.param("tvshow", "five", "invalid_library_id", id="tv_show_word"),
        pytest.param("tvshow", "0", "invalid_library_id", id="tv_show_zero"),
        pytest.param("tvshow", "-5", "invalid_library_id", id="tv_show_negative"),
        pytest.param(
            "season", "five", "invalid_library_id", id="season_library_id_word"
        ),
        pytest.param("season", "0", "invalid_library_id", id="season_library_id_zero"),
        pytest.param("season", "0/1", "invalid_season_id", id="season_zero_tv_show"),
        pytest.param("season", "5/x", "invalid_season_id", id="season_word_number"),
        pytest.param(
            "season", "5/-1", "invalid_season_id", id="season_negative_number"
        ),
    ],
)
async def test_play_media_rejects_an_invalid_tv_show_or_season_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    media_id: str,
    translation_key: str,
) -> None:
    """Test play_media with an invalid TV show or season ID leaves Kodi alone."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await play_episodes(
            hass, mock_config_entry, mock_kodi, freezer, media_type, media_id
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == {"media_id": media_id}
    assert mock_kodi.method_calls == []


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("name_by_user", "name"),
    [
        pytest.param(None, "name", id="name"),
        pytest.param("Living room", "Living room", id="name_by_user"),
    ],
)
async def test_shuffle_without_a_player(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    name_by_user: str | None,
    name: str,
) -> None:
    """Test shuffle while Kodi plays nothing names the device."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING
    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    device_registry.async_update_device(device.id, name_by_user=name_by_user)
    # Kodi stopped after the last poll, so pykodi finds no player
    mock_kodi.set_shuffle.return_value = False

    with pytest.raises(ServiceValidationError) as exc_info:
        await media_player_action(hass, "shuffle_set", {"shuffle": True})

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "no_active_player"
    assert exc_info.value.translation_placeholders == {"name": name}
    mock_kodi.set_shuffle.assert_awaited_once_with(True)


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "shuffle", [pytest.param(True, id="on"), pytest.param(False, id="off")]
)
async def test_shuffle_once_kodi_plays_again(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    shuffle: bool,
) -> None:
    """Test shuffle reaches Kodi that started playing after the last poll."""
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE
    mock_kodi.set_shuffle.return_value = True

    await media_player_action(hass, "shuffle_set", {"shuffle": shuffle})

    mock_kodi.set_shuffle.assert_awaited_once_with(shuffle)


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "position",
    [
        pytest.param("1e309", id="overflow_string"),
        pytest.param(math.inf, id="positive_infinity"),
    ],
)
async def test_media_seek_to_an_infinite_position(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    position: str | float,
) -> None:
    """Test a seek to a position that is not a finite number leaves Kodi alone."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.reset_mock()

    with pytest.raises(ServiceValidationError) as exc_info:
        await media_player_action(hass, "media_seek", {"seek_position": position})

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "invalid_seek_position"
    assert exc_info.value.translation_placeholders == {"position": "inf"}
    assert mock_kodi.method_calls == []


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "position",
    [
        pytest.param(0.0, id="zero"),
        pytest.param(10.5, id="fraction"),
        pytest.param(86401.25, id="over_a_day"),
    ],
)
async def test_media_seek_to_a_finite_position(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    position: float,
) -> None:
    """Test a seek passes a finite position to Kodi unchanged."""
    await setup_integration(hass, mock_config_entry)

    await media_player_action(hass, "media_seek", {"seek_position": position})

    mock_kodi.media_seek.assert_awaited_once_with(position)


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("name_by_user", "name"),
    [
        pytest.param(None, "name", id="name"),
        pytest.param("Living room", "Living room", id="name_by_user"),
    ],
)
async def test_media_seek_without_a_player(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    name_by_user: str | None,
    name: str,
) -> None:
    """Test a seek while Kodi plays nothing names the device."""
    await setup_integration(hass, mock_config_entry)
    (device,) = dr.async_entries_for_config_entry(
        device_registry, mock_config_entry.entry_id
    )
    device_registry.async_update_device(device.id, name_by_user=name_by_user)
    mock_kodi.media_seek.return_value = False

    with pytest.raises(ServiceValidationError) as exc_info:
        await media_player_action(hass, "media_seek", {"seek_position": 10})

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "no_active_player_seek"
    assert exc_info.value.translation_placeholders == {"name": name}
    mock_kodi.media_seek.assert_awaited_once_with(10)


async def browse_media(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    media_content_type: str,
    media_content_id: str = "",
) -> dict[str, Any]:
    """Browse the media of the Kodi media player over the websocket API."""
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "media_player/browse_media",
            "entity_id": ENTITY_ID,
            "media_content_type": media_content_type,
            "media_content_id": media_content_id,
        }
    )
    return await client.receive_json()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "message"),
    [
        pytest.param(
            TransportError("No reply"),
            "Could not communicate with name to run async_browse_media",
            id="transport",
        ),
        pytest.param(
            kodi_error(-32602, "Invalid params."),
            "name returned an error or an invalid response for async_browse_media",
            id="protocol",
        ),
    ],
)
async def test_browse_media_kodi_error(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    error: Exception,
    message: str,
) -> None:
    """Test a failed Kodi request while browsing gives a translated error."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.get_movies.side_effect = error

    response = await browse_media(hass, hass_ws_client, MediaType.MOVIE)

    assert not response["success"]
    assert response["error"] == {
        "code": "unknown_error",
        "message": message,
    }


@pytest.mark.usefixtures("mock_connection")
async def test_browse_media_action_kodi_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the media_player.browse_media action raises a translated error."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.get_movies.side_effect = TransportError("No reply")

    with pytest.raises(BrowseError) as exc_info:
        await hass.services.async_call(
            "media_player",
            "browse_media",
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.MOVIE,
            },
            blocking=True,
            return_response=True,
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "communication_error"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_browse_media",
    }
    assert exc_info.value.__cause__ is mock_kodi.get_movies.side_effect


@pytest.mark.usefixtures("mock_connection")
async def test_browse_media_while_kodi_is_off(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a failed Kodi request while browsing tells that Kodi is off."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await turn_off_by_failed_poll(hass, mock_kodi, freezer)
    mock_kodi.get_movies.side_effect = TransportError("Connection lost")

    response = await browse_media(hass, hass_ws_client, MediaType.MOVIE)

    assert not response["success"]
    assert response["error"] == {
        "code": "unknown_error",
        "message": "name is off and cannot run async_browse_media",
    }


@pytest.mark.usefixtures("mock_connection")
async def test_browse_media_error_keeps_the_credentials_out_of_the_log(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the error of a failed browse request leaves the login out of the log."""
    caplog.set_level(logging.DEBUG)
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.get_movies.side_effect = login_page_error()

    response = await browse_media(hass, hass_ws_client, MediaType.MOVIE)

    assert not response["success"]
    assert "dXNlcjpwYXNz" not in response["error"]["message"]
    assert "dXNlcjpwYXNz" not in caplog.text


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_browse_media_not_found(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test browsing a content type Kodi media is not listed for."""
    await setup_integration(hass, mock_config_entry)

    response = await browse_media(hass, hass_ws_client, MediaType.PLAYLIST, "5")

    assert not response["success"]
    assert response["error"] == {
        "code": "unknown_error",
        "message": "Media not found: playlist / 5",
    }


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    ("data", "media_id"),
    [
        pytest.param({MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "5"}, "5", id="id"),
        pytest.param({}, "", id="no_id"),
    ],
)
async def test_browse_media_action_not_found(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    data: dict[str, str],
    media_id: str,
) -> None:
    """Test the media_player.browse_media action raises a translated not found error."""
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(BrowseError) as exc_info:
        await hass.services.async_call(
            "media_player",
            "browse_media",
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.PLAYLIST,
                **data,
            },
            blocking=True,
            return_response=True,
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "media_not_found"
    assert exc_info.value.translation_placeholders == {
        "media_content_type": "playlist",
        "media_content_id": media_id,
    }


@pytest.mark.usefixtures("mock_connection")
async def test_browse_media_action_lists_the_movies(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the media_player.browse_media action returns the movies of Kodi."""
    mock_kodi.get_movies.return_value = {
        "movies": [{"movieid": 7, "label": "Example Movie"}]
    }
    await setup_integration(hass, mock_config_entry)

    response = await hass.services.async_call(
        "media_player",
        "browse_media",
        {
            ATTR_ENTITY_ID: ENTITY_ID,
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.MOVIE,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "",
        },
        blocking=True,
        return_response=True,
    )

    result = response[ENTITY_ID].as_dict()
    assert result["title"] == "Movies"
    assert result["media_content_type"] == MediaType.MOVIE
    assert [
        (child["title"], child["media_content_type"], child["media_content_id"])
        for child in result["children"]
    ] == [("Example Movie", MediaType.MOVIE, "7")]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "method", "key", "id_field"),
    [
        pytest.param(MediaType.MOVIE, "get_movies", "movies", "movieid", id="movies"),
        pytest.param(
            MediaType.TVSHOW, "get_tv_shows", "tvshows", "tvshowid", id="tv_shows"
        ),
    ],
)
async def test_browse_media_sorts_by_title_without_the_leading_article(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    method: str,
    key: str,
    id_field: str,
) -> None:
    """Test the movies and TV shows are sorted by title, case and a leading "The" aside."""
    titles = [
        "Zorro",
        "Strasse Zwei",
        "Theory",
        "Straße",
        "Beyond The Sea",
        "Dune",
        "THE CROW",
        "amelie",
        "Solaris",
        "Beyond Sunset",
        "The Abyss",
    ]
    getattr(mock_kodi, method).return_value = {
        key: [
            {id_field: index, "label": title} for index, title in enumerate(titles, 1)
        ]
    }
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "",
        },
    )

    assert [child["title"] for child in result["children"]] == [
        "The Abyss",
        "amelie",
        "Beyond Sunset",
        "Beyond The Sea",
        "THE CROW",
        "Dune",
        "Solaris",
        "Straße",
        "Strasse Zwei",
        "Theory",
        "Zorro",
    ]


async def browse_media_action(
    hass: HomeAssistant, data: dict[str, Any]
) -> dict[str, Any]:
    """Browse the media of the Kodi media player with the media_player.browse_media action."""
    response = await hass.services.async_call(
        "media_player",
        "browse_media",
        {ATTR_ENTITY_ID: ENTITY_ID, **data},
        blocking=True,
        return_response=True,
    )
    return response[ENTITY_ID].as_dict()


def browsed_children(result: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Return the title, type and ID of the children of a browse result."""
    return [
        (child["title"], child["media_content_type"], child["media_content_id"])
        for child in result["children"]
    ]


@pytest.fixture
def int_max_str_digits() -> Generator[None]:
    """Set the integer string conversion length limit of Python to its default."""
    limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(sys.int_info.default_max_str_digits)
    yield
    sys.set_int_max_str_digits(limit)


@pytest.mark.usefixtures("mock_connection")
async def test_browse_media_action_without_an_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test browsing a category without a media content ID lists the category."""
    mock_kodi.get_movies.return_value = {
        "movies": [
            {"movieid": 7, "label": "Zebra Crossing"},
            {"movieid": 8, "label": "Orchard"},
            {"movieid": 9, "label": "The Apple Tree"},
        ]
    }
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass, {MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.MOVIE}
    )

    assert result["title"] == "Movies"
    assert result["media_content_id"] == ""
    assert result["thumbnail"] is None
    assert browsed_children(result) == [
        ("The Apple Tree", MediaType.MOVIE, "9"),
        ("Orchard", MediaType.MOVIE, "8"),
        ("Zebra Crossing", MediaType.MOVIE, "7"),
    ]


@pytest.mark.usefixtures("mock_connection", "int_max_str_digits")
@pytest.mark.parametrize(
    "media_type",
    [
        pytest.param(MediaType.ALBUM, id="album"),
        pytest.param(MediaType.ARTIST, id="artist"),
        pytest.param(MediaType.MOVIE, id="movie"),
        pytest.param(MediaType.TVSHOW, id="tv_show"),
        pytest.param(MediaType.CHANNEL, id="channel"),
    ],
)
@pytest.mark.parametrize(
    "media_id",
    [
        pytest.param("abc", id="word"),
        pytest.param("0", id="zero"),
        pytest.param("-1", id="negative"),
        pytest.param("1_0", id="underscore"),
        pytest.param(" 5", id="space"),
        pytest.param("+5", id="plus"),
        pytest.param("\u0665", id="arabic_indic_digit"),
        pytest.param("9" * 4301, id="digits_4301"),
        pytest.param("0" * 4300 + "1", id="zeros_4300_one"),
    ],
)
async def test_browse_media_rejects_an_invalid_library_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
) -> None:
    """Test browsing with an ID that is not a Kodi library ID asks Kodi for nothing."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.reset_mock()

    with pytest.raises(BrowseError) as exc_info:
        await browse_media_action(
            hass,
            {
                MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
                MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
            },
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "invalid_library_id"
    assert exc_info.value.translation_placeholders == {"media_id": media_id}
    assert mock_kodi.method_calls == []


@pytest.mark.usefixtures("mock_connection", "int_max_str_digits")
@pytest.mark.parametrize(
    ("data", "media_id"),
    [
        pytest.param({}, "", id="no_id"),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1"}, "1", id="no_season"
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "a/1"},
            "a/1",
            id="word_tv_show",
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1/b"},
            "1/b",
            id="word_season",
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1/2/3"},
            "1/2/3",
            id="three_parts",
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "0/1"},
            "0/1",
            id="zero_tv_show",
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1/-1"},
            "1/-1",
            id="negative_season",
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1_0/1"},
            "1_0/1",
            id="underscore",
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1/ 2"}, "1/ 2", id="space"
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1/" + "9" * 4301},
            "1/" + "9" * 4301,
            id="digits_4301",
        ),
        pytest.param(
            {MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "0" * 4300 + "1/1"},
            "0" * 4300 + "1/1",
            id="zeros_4300_one",
        ),
    ],
)
async def test_browse_media_rejects_an_invalid_season_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    data: dict[str, str],
    media_id: str,
) -> None:
    """Test browsing a season with an ID not made of two numbers asks Kodi for nothing."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.reset_mock()

    with pytest.raises(BrowseError) as exc_info:
        await browse_media_action(
            hass,
            {MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.SEASON, **data},
        )

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "invalid_season_id"
    assert exc_info.value.translation_placeholders == {"media_id": media_id}
    assert mock_kodi.method_calls == []


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "method", "title"),
    [
        pytest.param(MediaType.ALBUM, "", "get_albums", "Albums", id="albums"),
        pytest.param(MediaType.ARTIST, "", "get_artists", "Artists", id="artists"),
        pytest.param(MediaType.ARTIST, "4", "get_albums", "The Lanterns", id="artist"),
        pytest.param(MediaType.ALBUM, "10", "get_songs", "First Light", id="album"),
    ],
)
async def test_browse_media_empty_music_library(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
    method: str,
    title: str,
) -> None:
    """Test an empty music library result is an empty folder.

    Kodi leaves the list out of the result when nothing in the music library
    matches.
    """
    getattr(mock_kodi, method).return_value = {
        "limits": {"start": 0, "end": 0, "total": 0}
    }
    mock_kodi.get_artist_details.return_value = {
        "artistdetails": {"label": "The Lanterns", "art": {}}
    }
    mock_kodi.get_album_details.return_value = {
        "albumdetails": {"label": "First Light", "art": {}}
    }
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
        },
    )

    assert result["title"] == title
    assert result["children"] == []


@pytest.mark.usefixtures("mock_connection")
async def test_browse_image_with_an_id_that_is_not_a_number(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the image of a browsed item with an ID that is not a number is not found."""
    await setup_integration(hass, mock_config_entry)
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/abc"
    )

    assert response.status == HTTPStatus.NOT_FOUND
    mock_kodi.get_movie_details.assert_not_called()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ProtocolError("Unknown method"), id="protocol"),
        pytest.param(TransportError("Connection lost"), id="transport"),
    ],
)
async def test_browse_image_when_kodi_fails(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    error: Exception,
) -> None:
    """Test the image of a browsed item is not found when Kodi fails."""
    mock_kodi.get_movie_details.side_effect = error
    await setup_integration(hass, mock_config_entry)
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/1"
    )

    assert response.status == HTTPStatus.NOT_FOUND
    assert mock_kodi.get_movie_details.call_args.kwargs["movie_id"] == 1


@pytest.mark.usefixtures("mock_connection")
async def test_browse_media_empty_video_library(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test an empty video library result is an empty folder."""
    mock_kodi.get_movies.return_value = {
        "limits": {"start": 0, "end": 0, "total": 0},
        "movies": [],
    }
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.MOVIE,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "",
        },
    )

    assert result["title"] == "Movies"
    assert result["children"] == []


@pytest.mark.usefixtures("mock_connection", "int_max_str_digits")
@pytest.mark.parametrize(
    ("media_type", "media_id", "requests"),
    [
        pytest.param(
            MediaType.ALBUM,
            "0010",
            {"get_album_details": {"album_id": 10}, "get_songs": {"album_id": 10}},
            id="album",
        ),
        pytest.param(
            MediaType.ALBUM,
            "0" * 4299 + "1",
            {"get_album_details": {"album_id": 1}, "get_songs": {"album_id": 1}},
            id="album_zeros_4299_one",
        ),
        pytest.param(
            MediaType.ARTIST,
            "4",
            {"get_albums": {"artist_id": 4}, "get_artist_details": {"artist_id": 4}},
            id="artist",
        ),
        pytest.param(
            MediaType.TVSHOW,
            "3",
            {
                "get_seasons": {"tv_show_id": 3},
                "get_tv_show_details": {"tv_show_id": 3},
            },
            id="tv_show",
        ),
        pytest.param(
            MediaType.SEASON,
            "3/0",
            {"get_episodes": {"tv_show_id": 3, "season_id": 0}},
            id="season_zero",
        ),
        pytest.param(
            MediaType.SEASON,
            "0003/00",
            {"get_episodes": {"tv_show_id": 3, "season_id": 0}},
            id="season_zeros",
        ),
    ],
)
async def test_browse_media_asks_kodi_for_the_browsed_id(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
    requests: dict[str, dict[str, int]],
) -> None:
    """Test browsing an item asks Kodi for the items of that ID."""
    mock_kodi.get_album_details.return_value = {
        "albumdetails": {"label": "First Light", "art": {}}
    }
    mock_kodi.get_artist_details.return_value = {
        "artistdetails": {"label": "The Lanterns", "art": {}}
    }
    mock_kodi.get_tv_show_details.return_value = {
        "tvshowdetails": {"label": "Example Show", "art": {}}
    }
    mock_kodi.get_songs.return_value = {"songs": []}
    mock_kodi.get_albums.return_value = {"albums": []}
    mock_kodi.get_seasons.return_value = {"seasons": []}
    mock_kodi.get_episodes.return_value = {"episodes": []}
    await setup_integration(hass, mock_config_entry)

    await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
        },
    )

    assert {
        method: {key: getattr(mock_kodi, method).call_args.kwargs[key] for key in ids}
        for method, ids in requests.items()
    } == requests


# How Home Assistant's get_url answers: is_internal_request is true when it finds a URL
CLIENTS = pytest.mark.parametrize(
    "client",
    [
        pytest.param({"return_value": "http://192.168.1.2:8123"}, id="internal"),
        pytest.param({"side_effect": NoURLAvailableError}, id="external"),
    ],
)


def request_from(client: dict[str, Any]) -> Any:
    """Make Home Assistant see the request as one of an internal or an external client."""
    return patch("homeassistant.helpers.network.get_url", **client)


def proxy_url_parts(url: str) -> tuple[str, str, str]:
    """Return the scheme, the host and the path of a thumbnail URL."""
    return urlsplit(url)[:3]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "media_type",
    [
        pytest.param(MediaType.MOVIE, id="movie"),
        pytest.param(MediaType.CHANNEL, id="channel"),
    ],
)
async def test_browse_media_item_that_is_not_a_folder(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
) -> None:
    """Test browsing a movie or a channel, which is not a folder, asks Kodi for nothing."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.reset_mock()

    with pytest.raises(BrowseError) as exc_info:
        await browse_media_action(
            hass,
            {
                MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
                MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "0007",
            },
        )

    assert exc_info.value.translation_key == "media_not_found"
    assert mock_kodi.method_calls == []


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id"),
    [
        pytest.param(MediaType.SEASON, "1/0", id="season"),
        pytest.param(MediaType.TVSHOW, "1", id="tv_show"),
    ],
)
async def test_browse_media_item_without_an_image_has_no_thumbnail(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
) -> None:
    """Test a browsed item Kodi has no image for gets no thumbnail URL."""
    mock_kodi.get_episodes.return_value = {"episodes": []}
    mock_kodi.get_seasons.return_value = {"seasons": []}
    mock_kodi.get_tv_show_details.return_value = {
        "tvshowdetails": {"label": "Example Show", "art": {}}
    }
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
        },
    )

    assert result["thumbnail"] is None


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("movie", "path"),
    [
        pytest.param({"thumbnail": "", "art": {}}, None, id="empty"),
        pytest.param({"thumbnail": ""}, None, id="no_art"),
        pytest.param(
            {"thumbnail": "image://thumb/", "art": {}},
            f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/7",
            id="thumbnail",
        ),
        pytest.param(
            {"thumbnail": "", "art": {"poster": "image://poster/"}},
            f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/7",
            id="poster",
        ),
    ],
)
@CLIENTS
async def test_browse_media_child_thumbnail(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    movie: dict[str, Any],
    path: str | None,
    client: dict[str, Any],
) -> None:
    """Test a listed item gets a thumbnail URL of the image proxy only with an image."""
    mock_kodi.get_movies.return_value = {
        "movies": [{"movieid": 7, "label": "Example Movie", **movie}]
    }
    await setup_integration(hass, mock_config_entry)

    with request_from(client):
        result = await browse_media_action(
            hass,
            {
                MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.MOVIE,
                MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "",
            },
        )

    thumbnail = result["children"][0]["thumbnail"]
    assert (thumbnail and proxy_url_parts(thumbnail)) == (path and ("", "", path))


CALL_METHOD_EVENT = f"{DOMAIN}_call_method_result"


async def call_method(hass: HomeAssistant, method: str, **params: Any) -> None:
    """Call the call_method action on the Kodi media player."""
    await hass.services.async_call(
        DOMAIN,
        "call_method",
        {ATTR_ENTITY_ID: ENTITY_ID, "method": method, **params},
        blocking=True,
    )


def kodi_reply(reply: Any) -> Callable[..., Any]:
    """Return a call_method side effect that parses the reply with jsonrpc-base."""
    return lambda *args, **kwargs: Request("JSONRPC.Ping", None, "1").parse_response(
        reply
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("result", "events"),
    [
        pytest.param(
            {"version": {"major": 13}},
            [
                {
                    "entity_id": ENTITY_ID,
                    "result": {"version": {"major": 13}},
                    "result_ok": True,
                    "input": {
                        "method": "JSONRPC.Version",
                        "params": {"properties": ["version"]},
                    },
                }
            ],
            id="object",
        ),
        pytest.param(
            {},
            [
                {
                    "entity_id": ENTITY_ID,
                    "result": {},
                    "result_ok": True,
                    "input": {
                        "method": "JSONRPC.Version",
                        "params": {"properties": ["version"]},
                    },
                }
            ],
            id="empty_object",
        ),
        pytest.param("OK", [], id="not_an_object"),
        pytest.param([], [], id="list"),
    ],
)
async def test_call_method(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    result: Any,
    events: list[dict[str, Any]],
) -> None:
    """Test kodi.call_method sends the method and fires an event for an object."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.call_method.return_value = result
    fired = async_capture_events(hass, CALL_METHOD_EVENT)

    await call_method(hass, "JSONRPC.Version", properties=["version"])

    mock_kodi.call_method.assert_called_once_with(
        "JSONRPC.Version", properties=["version"]
    )
    assert [event.data for event in fired] == events


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param({"code": -32601, "message": "Method not found."}, id="error"),
        pytest.param({}, id="empty_error"),
    ],
)
async def test_call_method_error_reply(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    error: dict[str, Any],
) -> None:
    """Test kodi.call_method fires the error object of Kodi, then raises."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.call_method.side_effect = kodi_reply(
        {"jsonrpc": "2.0", "id": "1", "error": error}
    )
    fired = async_capture_events(hass, CALL_METHOD_EVENT)

    with pytest.raises(HomeAssistantError) as exc_info:
        await call_method(hass, "JSONRPC.Missing", value=1)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "kodi_error"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_call_method",
    }
    assert [event.data for event in fired] == [
        {
            "entity_id": ENTITY_ID,
            "result": error,
            "result_ok": False,
            "input": {"method": "JSONRPC.Missing", "params": {"value": 1}},
        }
    ]
    # The error reaches the caller, so the integration logs no warning or error for it
    assert [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.kodi")
        and record.levelno >= logging.WARNING
    ] == []


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param([], id="list"),
        pytest.param({"jsonrpc": "2.0", "id": "1", "error": None}, id="null_error"),
        pytest.param({"jsonrpc": "2.0", "id": "1"}, id="no_result"),
    ],
)
async def test_call_method_invalid_reply(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    reply: Any,
) -> None:
    """Test kodi.call_method raises for a reply without a result or an error object."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.call_method.side_effect = kodi_reply(reply)
    fired = async_capture_events(hass, CALL_METHOD_EVENT)

    with pytest.raises(HomeAssistantError) as exc_info:
        await call_method(hass, "JSONRPC.Ping")

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "kodi_error"
    assert fired == []


@pytest.mark.usefixtures("mock_connection")
async def test_call_method_transport_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test kodi.call_method raises when Kodi cannot be reached."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.call_method.side_effect = TransportError("No reply")
    fired = async_capture_events(hass, CALL_METHOD_EVENT)

    with pytest.raises(HomeAssistantError) as exc_info:
        await call_method(hass, "JSONRPC.Ping")

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "communication_error"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_call_method",
    }
    assert fired == []
    # The error reaches the caller, so the integration logs no warning or error for it
    assert [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.kodi")
        and record.levelno >= logging.WARNING
    ] == []


@pytest.mark.usefixtures("mock_connection")
async def test_call_method_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test kodi.call_method reports a failed request while Kodi is off."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await turn_off_by_failed_poll(hass, mock_kodi, freezer)
    mock_kodi.call_method.side_effect = TransportError("Connection lost")

    with pytest.raises(HomeAssistantError) as exc_info:
        await call_method(hass, "JSONRPC.Ping")

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "kodi_off"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_call_method",
    }


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "method",
    [
        pytest.param("Ping", id="no_namespace"),
        pytest.param("JSONRPC.Ping.Now", id="two_dots"),
        pytest.param("A.B.C.D", id="three_dots"),
        pytest.param("", id="empty"),
        pytest.param("_JSONRPC.Ping", id="leading_underscore"),
    ],
)
async def test_call_method_invalid_method(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    method: str,
) -> None:
    """Test kodi.call_method refuses a method name its client libraries would reject."""
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(ServiceValidationError) as exc_info:
        await call_method(hass, method)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "invalid_method"
    assert exc_info.value.translation_placeholders == {"method": method}
    mock_kodi.call_method.assert_not_called()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "method",
    [
        pytest.param(".", id="dot"),
        pytest.param("JSONRPC.", id="no_method"),
        pytest.param(".Ping", id="no_namespace"),
        pytest.param("JSONRPC._Ping", id="underscore_method"),
        pytest.param(" JSONRPC.Ping ", id="surrounding_spaces"),
    ],
)
async def test_call_method_sends_names_the_client_libraries_accept(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    method: str,
) -> None:
    """Test kodi.call_method leaves any other method name for Kodi to judge."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.call_method.return_value = "OK"

    await call_method(hass, method)

    mock_kodi.call_method.assert_called_once_with(method)


@pytest.mark.usefixtures("mock_connection")
async def test_call_method_param_named_obj(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test kodi.call_method sends a param named like the entity argument of cmd."""
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.call_method.return_value = "OK"

    await call_method(hass, "JSONRPC.Ping", obj=1)

    mock_kodi.call_method.assert_called_once_with("JSONRPC.Ping", obj=1)


@pytest.mark.usefixtures("socket_enabled")
async def test_call_method_param_named_self(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    aiohttp_raw_server: AiohttpRawServer,
) -> None:
    """Test kodi.call_method sends a param named self through the client libraries."""
    # Kodi has no param of this name and refuses it
    error = {
        "code": -32602,
        "message": "Invalid params.",
        "data": {"message": "Too many parameters", "method": "JSONRPC.Version"},
    }
    replies: dict[str, dict[str, Any]] = {
        "JSONRPC.Ping": {"result": "pong"},
        "JSONRPC.Version": {"error": error},
        "Application.GetProperties": {
            "result": {
                "version": {"major": 21, "minor": 2, "tag": "stable"},
                "volume": 80,
                "muted": False,
            }
        },
        "Player.GetActivePlayers": {"result": []},
    }
    sent: dict[str, Any] = {}

    async def handle(request: web.BaseRequest) -> web.Response:
        body = await request.json()
        sent[body["method"]] = body.get("params")
        return web.json_response(
            {"jsonrpc": "2.0", "id": body["id"]} | replies[body["method"]]
        )

    server = await aiohttp_raw_server(handle)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="name",
        unique_id=UUID,
        data={
            **mock_config_entry.data,
            CONF_HOST: "127.0.0.1",
            CONF_PORT: server.port,
        },
    )
    await setup_integration(hass, entry)
    fired = async_capture_events(hass, CALL_METHOD_EVENT)

    with pytest.raises(HomeAssistantError) as exc_info:
        await call_method(hass, "JSONRPC.Version", self=1)

    assert exc_info.value.translation_key == "kodi_error"
    assert sent["JSONRPC.Version"] == {"self": 1}
    assert [event.data for event in fired] == [
        {
            "entity_id": ENTITY_ID,
            "result": error,
            "result_ok": False,
            "input": {"method": "JSONRPC.Version", "params": {"self": 1}},
        }
    ]


@pytest.mark.usefixtures("mock_connection")
async def test_call_method_invalid_method_with_param_named_obj(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test kodi.call_method refuses an invalid method name with a param named obj."""
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(ServiceValidationError) as exc_info:
        await call_method(hass, "Ping", obj=1)

    assert exc_info.value.translation_key == "invalid_method"
    assert exc_info.value.translation_placeholders == {"method": "Ping"}
    mock_kodi.call_method.assert_not_called()


@pytest.mark.usefixtures("mock_connection")
async def test_background_call_method_error_keeps_the_credentials_out_of_the_log(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the logged error of kodi.call_method in the background has no login."""
    caplog.set_level(logging.DEBUG)
    await setup_integration(hass, mock_config_entry)
    await make_kodi_idle(hass, mock_kodi, freezer)
    mock_kodi.call_method.side_effect = login_page_error()

    await hass.services.async_call(
        DOMAIN, "call_method", {ATTR_ENTITY_ID: ENTITY_ID, "method": "JSONRPC.Ping"}
    )
    await hass.async_block_till_done()

    assert [
        str(record.exc_info[1])
        for record in caplog.records
        if record.name == "homeassistant.core" and record.exc_info
    ] == ["Could not communicate with name to run async_call_method"]
    assert (
        "Running async_call_method on name failed: 200, message='Attempt to decode "
        "JSON with unexpected mimetype: text/html', url='http://1.1.1.1:8080/jsonrpc'"
    ) in caplog.text
    assert "dXNlcjpwYXNz" not in caplog.text


@websocket
async def test_available_while_a_turn_on_automation_exists(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a Kodi that is off is off with a turn on automation, else unavailable."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await quit_kodi(mock_connection)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    await attach_turn_on_automation(hass)
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF

    await hass.services.async_call(
        automation.DOMAIN,
        "turn_off",
        {ATTR_ENTITY_ID: TURN_ON_AUTOMATION},
        blocking=True,
    )
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_turn_on_runs_the_automation_and_fires_the_event(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test turning on runs the turn on automation once and keeps the event."""
    await setup_integration(hass, mock_config_entry)
    await attach_turn_on_automation(hass)
    turn_on_events = async_capture_events(hass, f"{DOMAIN}.turn_on")
    automation_events = async_capture_events(hass, "kodi_test_turned_on")

    await media_player_action(hass, "turn_on", {})
    await hass.async_block_till_done()

    assert [event.data for event in turn_on_events] == [{ATTR_ENTITY_ID: ENTITY_ID}]
    assert len(automation_events) == 1


async def test_poll_makes_kodi_available_again(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a poll that Kodi answers again makes the media player available."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    get_players = mock_kodi.get_players.side_effect
    mock_kodi.get_players.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    mock_kodi.get_players.side_effect = get_players
    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING


async def test_poll_without_a_player_makes_kodi_available_again(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a poll that finds no active player also makes Kodi available."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_players.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    mock_kodi.get_players.side_effect = None
    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.IDLE


HALFWAY_METHODS = [
    "get_application_properties",
    "get_player_properties",
    "get_playing_item_properties",
]


@pytest.mark.parametrize(
    "method", [pytest.param(value, id=value) for value in HALFWAY_METHODS]
)
async def test_poll_failing_halfway_keeps_kodi_unavailable(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    """Test only a poll Kodi answers in full makes Kodi available again."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    get_players = mock_kodi.get_players.side_effect
    mock_kodi.get_players.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    mock_kodi.get_players.side_effect = get_players
    request = getattr(mock_kodi, method)
    answer = request.side_effect
    request.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    assert info_records(caplog, "Kodi at 1.1.1.1 is available again") == 0

    request.side_effect = answer
    await advance_time(hass, freezer, SCAN_INTERVAL)

    state = hass.states.get(ENTITY_ID)
    assert state.state == MediaPlayerState.PLAYING
    assert state.attributes[MediaPlayerEntityStateAttribute.MEDIA_VOLUME_LEVEL] == 0.8
    assert info_records(caplog, "Kodi at 1.1.1.1 is available again") == 1


@pytest.mark.parametrize(
    "method", [pytest.param(value, id=value) for value in HALFWAY_METHODS]
)
async def test_poll_failing_halfway_turns_kodi_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    method: str,
) -> None:
    """Test a poll Kodi stops answering halfway drops the playing item."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await attach_turn_on_automation(hass)
    getattr(mock_kodi, method).side_effect = TransportError("Connection lost")

    await advance_time(hass, freezer, SCAN_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF


OTHER_ENTITY_ID = "media_player.other"


def other_kodi_entry(mock_config_entry: MockConfigEntry) -> MockConfigEntry:
    """Return the config entry of a second Kodi."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="other",
        unique_id="other",
        data={**mock_config_entry.data, CONF_NAME: "other", CONF_HOST: "2.2.2.2"},
    )


async def attach_turn_on_automations(
    hass: HomeAssistant,
    entity_ids: list[str],
    configured_entity: Callable[[er.RegistryEntry], str] = attrgetter("id"),
) -> None:
    """Set up an automation on the turn on trigger of each Kodi device."""
    registry = er.async_get(hass)
    entries = [registry.async_get(entity_id) for entity_id in entity_ids]
    assert await async_setup_component(
        hass,
        automation.DOMAIN,
        {
            automation.DOMAIN: [
                {
                    "trigger": {
                        "platform": "device",
                        "domain": DOMAIN,
                        "device_id": entry.device_id,
                        "entity_id": configured_entity(entry),
                        "type": "turn_on",
                    },
                    "action": {
                        "event": "kodi_test_turned_on",
                        "event_data": {
                            "device_id": entry.device_id,
                            "entity_id": "{{ trigger.entity_id }}",
                        },
                    },
                }
                for entry in entries
            ]
        },
    )
    await hass.async_block_till_done()


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_turn_on_runs_only_the_automation_of_its_device(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test turning on one of two Kodi runs only the automation of that Kodi."""
    await setup_integration(hass, mock_config_entry)
    await setup_integration(hass, other_kodi_entry(mock_config_entry))
    other_entity_id = OTHER_ENTITY_ID
    await attach_turn_on_automations(hass, [ENTITY_ID, other_entity_id])
    events = async_capture_events(hass, "kodi_test_turned_on")
    expected = [
        {
            "device_id": entity_registry.async_get(entity_id).device_id,
            "entity_id": entity_id,
        }
        for entity_id in (ENTITY_ID, other_entity_id)
    ]

    await media_player_action(hass, "turn_on", {})
    assert [event.data for event in events] == expected[:1]

    await media_player_action(hass, "turn_on", {ATTR_ENTITY_ID: other_entity_id})
    assert [event.data for event in events] == expected


async def test_automation_removed_while_a_poll_is_pending(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test a poll that has not finished does not make Kodi available yet."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await attach_turn_on_automation(hass)
    mock_kodi.get_players.side_effect = TransportError("Connection lost")
    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
    await hass.async_block_till_done()
    mock_kodi.get_players.side_effect = None
    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.OFF
    started = asyncio.Event()
    release = asyncio.Event()

    async def pending(*args: Any) -> dict[str, Any]:
        started.set()
        await release.wait()
        raise TransportError("Connection lost")

    mock_kodi.get_application_properties.side_effect = pending
    async_fire_time_changed(hass, dt_util.utcnow() + SCAN_INTERVAL)
    async with asyncio.timeout(5):
        await started.wait()

    await hass.services.async_call(
        automation.DOMAIN,
        "turn_off",
        {ATTR_ENTITY_ID: TURN_ON_AUTOMATION},
        blocking=True,
    )
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    release.set()
    async with asyncio.timeout(5):
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_turn_on_runs_the_automations_after_the_entry_is_removed(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test removing Kodi while a turn on automation runs keeps the next one."""
    await setup_integration(hass, mock_config_entry)
    started = asyncio.Event()
    release = asyncio.Event()

    async def wait(call: ServiceCall) -> None:
        started.set()
        await release.wait()

    hass.services.async_register("test", "wait", wait)
    entry = entity_registry.async_get(ENTITY_ID)
    trigger = {
        "platform": "device",
        "domain": DOMAIN,
        "device_id": entry.device_id,
        "entity_id": entry.id,
        "type": "turn_on",
    }
    assert await async_setup_component(
        hass,
        automation.DOMAIN,
        {
            automation.DOMAIN: [
                {"trigger": trigger, "action": {"action": "test.wait"}},
                {
                    "trigger": trigger,
                    "action": {
                        "event": "kodi_test_turned_on",
                        "event_data": {"entity_id": "{{ trigger.entity_id }}"},
                    },
                },
            ]
        },
    )
    await hass.async_block_till_done()
    events = async_capture_events(hass, "kodi_test_turned_on")
    turn_on = asyncio.create_task(media_player_action(hass, "turn_on", {}))
    await started.wait()

    await hass.config_entries.async_remove(mock_config_entry.entry_id)
    release.set()
    await turn_on

    assert [event.data for event in events] == [{"entity_id": ENTITY_ID}]


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_turn_on_waits_for_the_turn_on_automation(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test turning on returns after the turn on automation has run."""
    await setup_integration(hass, mock_config_entry)
    started = asyncio.Event()
    release = asyncio.Event()

    async def wait(call: ServiceCall) -> None:
        started.set()
        await release.wait()

    hass.services.async_register("test", "wait", wait)
    entry = entity_registry.async_get(ENTITY_ID)
    assert await async_setup_component(
        hass,
        automation.DOMAIN,
        {
            automation.DOMAIN: {
                "trigger": {
                    "platform": "device",
                    "domain": DOMAIN,
                    "device_id": entry.device_id,
                    "entity_id": entry.id,
                    "type": "turn_on",
                },
                "action": {"action": "test.wait"},
            }
        },
    )
    await hass.async_block_till_done()

    turn_on = asyncio.create_task(media_player_action(hass, "turn_on", {}))
    await started.wait()
    assert not turn_on.done()

    release.set()
    await turn_on


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    "configured_entity",
    [
        pytest.param(attrgetter("id"), id="registry_id"),
        pytest.param(attrgetter("entity_id"), id="entity_id"),
    ],
)
async def test_turn_on_automation_gets_the_renamed_entity(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    configured_entity: Callable[[er.RegistryEntry], str],
) -> None:
    """Test the turn on automation gets the entity ID its media player has now.

    The old ID of the media player is given to another Kodi meanwhile.
    """
    # The sensors share the device of the media player
    platforms = [Platform.SENSOR, Platform.MEDIA_PLAYER]
    with patch("custom_components.kodi.PLATFORMS", platforms):
        await setup_integration(hass, mock_config_entry)
        await setup_integration(hass, other_kodi_entry(mock_config_entry))
    await attach_turn_on_automations(hass, [ENTITY_ID], configured_entity)
    device_id = entity_registry.async_get(ENTITY_ID).device_id
    renamed = "media_player.renamed"
    entity_registry.async_update_entity(ENTITY_ID, new_entity_id=renamed)
    entity_registry.async_update_entity(OTHER_ENTITY_ID, new_entity_id=ENTITY_ID)
    await hass.async_block_till_done()
    events = async_capture_events(hass, "kodi_test_turned_on")
    context = Context()

    await hass.services.async_call(
        "media_player",
        "turn_on",
        {ATTR_ENTITY_ID: renamed},
        blocking=True,
        context=context,
    )

    assert [(event.data, event.context.parent_id) for event in events] == [
        ({"device_id": device_id, "entity_id": renamed}, context.id)
    ]


async def test_unavailable_media_player_sends_nothing_to_kodi(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test Home Assistant skips the actions of an unavailable media player."""
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_players.side_effect = TransportError("Connection lost")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    await media_player_action(hass, "media_pause", {})

    mock_kodi.pause.assert_not_awaited()


@websocket
@pytest.mark.parametrize(
    ("error", "error_text"),
    [
        pytest.param(None, "Connection lost", id="lost"),
        pytest.param(TransportError("Invalid JSON"), "Invalid JSON", id="error"),
    ],
)
async def test_lost_connection_is_reported_at_once(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    error: BaseException | None,
    error_text: str,
) -> None:
    """Test a lost WebSocket makes Kodi unavailable before the next watchdog run."""
    caplog.set_level(logging.INFO, logger="custom_components.kodi.connection")

    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)

    mock_connection.lose_connection(error)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.kodi.connection"
    ] == [f"Kodi at 1.1.1.1 is unavailable: {error_text}"]

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == MediaPlayerState.PLAYING


@websocket
async def test_lost_connection_after_unload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the unload ends the report of a lost connection."""
    caplog.set_level(logging.INFO, logger="custom_components.kodi.connection")
    await setup_integration(hass, mock_config_entry)
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)

    mock_connection.lose_connection()
    await hass.async_block_till_done()

    assert "is unavailable" not in caplog.text


LIBRARY_FOLDERS = [
    ("Music", "library_music", ""),
    ("Movies", MediaType.MOVIE, ""),
    ("TV shows", MediaType.TVSHOW, ""),
    ("Channels", MediaType.CHANNEL, ""),
    ("Radio", MediaType.CHANNEL, "radio"),
]
MEDIA_SOURCE_ID = "media-source://media_source/local/."


async def setup_media_source(hass: HomeAssistant, tmp_path: Path) -> None:
    """Set up the media sources with one local media folder."""
    (tmp_path / "media").mkdir()
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    assert await async_setup_component(hass, "media_source", {})


def sent_fields(
    item: dict[str, Any], fields: list[str], properties: list[str] | None
) -> dict[str, Any]:
    """Return the fields of an item that Kodi sends.

    Kodi always sends the label and the fields given here, such as the ID
    or the artist name, the other fields only when they are asked for.
    """
    sent = {"label", *fields, *(properties or [])}
    return {name: value for name, value in item.items() if name in sent}


def kodi_list(
    key: str, fields: list[str], items: list[dict[str, Any]]
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Answer a Kodi list request with the fields Kodi sends."""

    async def reply(
        properties: list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        rows = [sent_fields(item, fields, properties) for item in items]
        return {key: rows, "limits": {"start": 0, "end": len(rows), "total": len(rows)}}

    return reply


def kodi_details(
    key: str, fields: list[str], details: dict[str, Any]
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Answer a Kodi details request with the fields Kodi sends."""

    async def reply(
        properties: list[str] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        return {key: sent_fields(details, fields, properties)}

    return reply


# Kodi lists a special that airs before season 1 with the episodes of season 1
SEASON_ONE_EPISODES = kodi_list(
    "episodes",
    ["episodeid"],
    [
        {"episodeid": 50, "label": "Christmas Special", "thumbnail": "", "art": {}},
        {
            "episodeid": 9,
            "label": "Pilot",
            "thumbnail": "image://pilot/",
            "art": {"thumb": "image://pilot/"},
        },
    ],
)
SEASONS = kodi_list(
    "seasons",
    ["seasonid"],
    [
        {
            "seasonid": 30,
            "tvshowid": 7,
            "label": "Specials",
            "season": 0,
            "thumbnail": "",
            "art": {"poster": "image://specials/"},
        },
        {
            "seasonid": 31,
            "tvshowid": 7,
            "label": "First Season",
            "season": 1,
            "thumbnail": "",
            "art": {"poster": "image://season1/"},
        },
    ],
)
SEASONS_WITHOUT_POSTERS = kodi_list(
    "seasons",
    ["seasonid"],
    [
        {
            "seasonid": 30,
            "label": "Specials",
            "season": 0,
            "thumbnail": "image://specials/",
            "art": {"thumb": "image://specials/"},
        },
        {
            "seasonid": 31,
            "label": "First Season",
            "season": 1,
            "thumbnail": "image://season1/",
            "art": {"thumb": "image://season1/"},
        },
    ],
)


@pytest.mark.usefixtures("mock_connection")
async def test_browse_media_season(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test browsing a season lists its episodes under the name of the season."""
    mock_kodi.get_episodes.side_effect = SEASON_ONE_EPISODES
    mock_kodi.get_seasons.side_effect = SEASONS
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.SEASON,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "7/1",
        },
    )

    assert result["title"] == "First Season"
    assert browsed_children(result) == [
        ("Christmas Special", MediaType.EPISODE, "50"),
        ("Pilot", MediaType.EPISODE, "9"),
    ]
    assert [child["thumbnail"] is not None for child in result["children"]] == [
        False,
        True,
    ]
    assert mock_kodi.get_episodes.call_args.kwargs["tv_show_id"] == 7
    assert mock_kodi.get_episodes.call_args.kwargs["season_id"] == 1
    assert mock_kodi.get_seasons.call_args.kwargs["tv_show_id"] == 7


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "seasons",
    [
        pytest.param(SEASONS, id="poster"),
        pytest.param(SEASONS_WITHOUT_POSTERS, id="thumbnail"),
    ],
)
async def test_browse_image_of_a_season(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    seasons: Callable[..., Awaitable[dict[str, Any]]],
) -> None:
    """Test the image of a browsed season is the image of that season."""
    mock_kodi.get_episodes.side_effect = SEASON_ONE_EPISODES
    mock_kodi.get_seasons.side_effect = seasons
    aioclient_mock.get(
        mock_kodi.thumbnail_url("image://specials/"), content=b"specials"
    )
    aioclient_mock.get(mock_kodi.thumbnail_url("image://season1/"), content=b"season1")
    await setup_integration(hass, mock_config_entry)
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/season/1/1"
    )

    assert response.status == HTTPStatus.OK
    assert await response.read() == b"season1"
    mock_kodi.get_episodes.assert_not_called()
    mock_kodi.get_seasons.assert_awaited_once_with(
        tv_show_id=1, properties=["season", "thumbnail", "art"]
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "can_play"),
    [
        pytest.param(MediaType.TVSHOW, "7", True, id="tv_show"),
        pytest.param(MediaType.SEASON, "7/1", True, id="season"),
        pytest.param(MediaType.TVSHOW, "", False, id="tv_shows"),
    ],
)
async def test_browse_media_tv_show_and_season_are_playable(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
    can_play: bool,
) -> None:
    """Test an opened TV show or season can be played like its list item."""
    mock_kodi.get_tv_shows.return_value = {"tvshows": []}
    mock_kodi.get_tv_show_details.return_value = {
        "tvshowdetails": {"label": "Example Show", "thumbnail": "", "art": {}}
    }
    mock_kodi.get_episodes.side_effect = SEASON_ONE_EPISODES
    mock_kodi.get_seasons.side_effect = SEASONS
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
        },
    )

    assert result["can_play"] is can_play


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_id", "title"),
    [
        pytest.param("1/9", "Season 9", id="season_9"),
        pytest.param("0001/00", "Season 0", id="season_zero"),
    ],
)
async def test_browse_media_season_kodi_does_not_list(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_id: str,
    title: str,
) -> None:
    """Test a season Kodi does not list is an empty folder named after its number."""
    mock_kodi.get_episodes.return_value = {
        "limits": {"start": 0, "end": 0, "total": 0},
        "episodes": [],
    }
    mock_kodi.get_seasons.side_effect = kodi_list(
        "seasons",
        ["seasonid"],
        [{"seasonid": 31, "label": "First Season", "season": 1, "art": {}}],
    )
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.SEASON,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
        },
    )

    assert result["title"] == title
    assert result["children"] == []
    assert result["thumbnail"] is None


EXAMPLE_ALBUMS = kodi_list(
    "albums",
    ["albumid"],
    [{"albumid": 3, "label": "Example Album", "thumbnail": "", "art": {}}],
)


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    ("data", "sources", "source_children"),
    [
        pytest.param({}, [], [("media", "", MEDIA_SOURCE_ID)], id="no_type"),
        pytest.param(
            {
                MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: "library",
                MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "",
            },
            [],
            [("media", "", MEDIA_SOURCE_ID)],
            id="library",
        ),
        pytest.param(
            {},
            ["image_upload"],
            [
                ("Image upload", MediaType.APP, "media-source://image_upload"),
                ("My media", MediaType.APP, "media-source://media_source"),
            ],
            id="two_sources",
        ),
    ],
)
async def test_browse_media_library(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    tmp_path: Path,
    data: dict[str, Any],
    sources: list[str],
    source_children: list[tuple[str, str, str]],
) -> None:
    """Test browsing the top lists the Kodi libraries and the media sources."""
    await setup_media_source(hass, tmp_path)
    for source in sources:
        assert await async_setup_component(hass, source, {})
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(hass, data)

    assert result["title"] == "Media Library"
    assert browsed_children(result) == [*LIBRARY_FOLDERS, *source_children]
    assert {child["thumbnail"] for child in result["children"][:4]} == {
        "/api/brands/integration/kodi/logo.png"
    }


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_browse_media_media_source(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    tmp_path: Path,
) -> None:
    """Test browsing a media source ID browses that folder of the media source."""
    await setup_media_source(hass, tmp_path)
    (tmp_path / "media" / "rock").mkdir()
    (tmp_path / "media" / "rock" / "song.mp3").write_bytes(b"")
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: "app",
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "media-source://media_source/local/rock",
        },
    )

    assert result["title"] == "rock"
    assert browsed_children(result) == [
        ("song.mp3", "audio/mpeg", "media-source://media_source/local/rock/song.mp3")
    ]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "replies", "title", "children"),
    [
        pytest.param(
            "library_music",
            "",
            {},
            "Music Library",
            [
                ("Albums", MediaType.ALBUM, "", False, True),
                ("Artists", MediaType.ARTIST, "", False, True),
            ],
            id="music_library",
        ),
        pytest.param(
            MediaType.ALBUM,
            "",
            {"get_albums": EXAMPLE_ALBUMS},
            "Albums",
            [("Example Album", MediaType.ALBUM, "3", True, True)],
            id="albums",
        ),
        pytest.param(
            MediaType.ALBUM,
            "3",
            {
                "get_album_details": kodi_details(
                    "albumdetails",
                    ["albumid"],
                    {
                        "albumid": 3,
                        "label": "Example Album",
                        "thumbnail": "",
                        "art": {},
                    },
                ),
                "get_songs": kodi_list(
                    "songs",
                    ["songid"],
                    [
                        {
                            "songid": 9,
                            "label": "Example Song",
                            "albumid": 3,
                            "artist": ["Example Artist"],
                            "duration": 215,
                            "album": "Example Album",
                            "thumbnail": "",
                            "track": 1,
                            "art": {},
                        }
                    ],
                ),
            },
            "Example Album",
            [("Example Song", MediaType.TRACK, "9", True, False)],
            id="album",
        ),
        pytest.param(
            MediaType.ARTIST,
            "",
            {
                "get_artists": kodi_list(
                    "artists",
                    ["artistid", "artist"],
                    [
                        {
                            "artistid": 2,
                            "artist": "Example Artist",
                            "label": "Example Artist",
                            "thumbnail": "",
                            "art": {},
                        }
                    ],
                )
            },
            "Artists",
            [("Example Artist", MediaType.ARTIST, "2", True, True)],
            id="artists",
        ),
        pytest.param(
            MediaType.ARTIST,
            "2",
            {
                "get_albums": EXAMPLE_ALBUMS,
                "get_artist_details": kodi_details(
                    "artistdetails",
                    ["artistid", "artist"],
                    {
                        "artistid": 2,
                        "artist": "Example Artist",
                        "label": "Example Artist",
                        "thumbnail": "",
                        "art": {},
                    },
                ),
            },
            "Example Artist",
            [("Example Album", MediaType.ALBUM, "3", True, True)],
            id="artist",
        ),
        pytest.param(
            MediaType.TVSHOW,
            "",
            {
                "get_tv_shows": kodi_list(
                    "tvshows",
                    ["tvshowid"],
                    [
                        {
                            "tvshowid": 4,
                            "label": "Example Show",
                            "thumbnail": "",
                            "art": {},
                        }
                    ],
                )
            },
            "TV Shows",
            [("Example Show", MediaType.TVSHOW, "4", True, True)],
            id="tv_shows",
        ),
        pytest.param(
            MediaType.TVSHOW,
            "4",
            {
                "get_seasons": kodi_list(
                    "seasons",
                    ["seasonid"],
                    [
                        {
                            "seasonid": 11,
                            "label": "Season 1",
                            "thumbnail": "",
                            "season": 1,
                            "tvshowid": 4,
                            "art": {},
                        }
                    ],
                ),
                "get_tv_show_details": kodi_details(
                    "tvshowdetails",
                    ["tvshowid"],
                    {
                        "tvshowid": 4,
                        "label": "Example Show",
                        "thumbnail": "",
                        "art": {},
                    },
                ),
            },
            "Example Show",
            [("Season 1", MediaType.SEASON, "4/1", True, True)],
            id="tv_show",
        ),
        pytest.param(
            MediaType.CHANNEL,
            "",
            {
                "get_channels": kodi_list(
                    "channels",
                    ["channelid"],
                    [
                        {
                            "channelid": 5,
                            "label": "Example TV",
                            "thumbnail": "",
                            "channeltype": "tv",
                            "channel": "Example TV",
                            "broadcastnow": {
                                "broadcastid": 12,
                                "title": "Example News",
                            },
                        }
                    ],
                )
            },
            "Channels",
            [("Example TV - Example News", MediaType.CHANNEL, "5", True, False)],
            id="channels",
        ),
        pytest.param(
            MediaType.CHANNEL,
            "radio",
            {
                "get_channels": kodi_list(
                    "channels",
                    ["channelid"],
                    [
                        {
                            "channelid": 7,
                            "label": "Example Radio",
                            "thumbnail": "",
                            "channeltype": "radio",
                            "channel": "Example Radio",
                        }
                    ],
                )
            },
            "Radio",
            [("Example Radio", MediaType.CHANNEL, "7", True, False)],
            id="radio",
        ),
    ],
)
async def test_browse_media_library_lists(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
    replies: dict[str, Any],
    title: str,
    children: list[tuple[str, str, str, bool, bool]],
) -> None:
    """Test browsing the music, TV show and channel libraries lists their items."""
    for request, reply in replies.items():
        getattr(mock_kodi, request).side_effect = reply
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
        },
    )

    assert result["title"] == title
    assert [
        (
            child["title"],
            child["media_content_type"],
            child["media_content_id"],
            child["can_play"],
            child["can_expand"],
        )
        for child in result["children"]
    ] == children


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_id", "group"),
    [
        pytest.param("", "alltv", id="tv"),
        pytest.param("radio", "allradio", id="radio"),
    ],
)
async def test_browse_channel_folder(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_id: str,
    group: str,
) -> None:
    """Test a channel folder lists its group of channels and does not play."""
    mock_kodi.get_channels.side_effect = kodi_list("channels", ["channelid"], [])
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.CHANNEL,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
        },
    )

    assert result["can_play"] is False
    assert result["children"] == []
    mock_kodi.get_channels.assert_awaited_once_with(
        channel_group_id=group,
        properties=["thumbnail", "channeltype", "channel", "broadcastnow"],
    )


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_browse_media_music_library_children_are_music(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the folders of the music library are shown as music."""
    await setup_integration(hass, mock_config_entry)

    result = await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: "library_music",
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "",
        },
    )

    assert result["children_media_class"] == MediaClass.MUSIC
    assert {child["media_class"] for child in result["children"]} == {
        MediaClass.DIRECTORY
    }


MOVIE_POSTERS = {7: {"poster": "image://poster/"}}


async def movie_details(movie_id: int, properties: list[str]) -> dict[str, Any]:
    """Answer the details of movie 1 without and of movie 7 with a poster."""
    details = {
        "movieid": movie_id,
        "label": "Example Movie",
        "thumbnail": "",
        "art": MOVIE_POSTERS.get(movie_id, {}),
    }
    return {"moviedetails": sent_fields(details, ["movieid"], properties)}


@pytest.mark.usefixtures("mock_connection")
async def test_browse_image(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the image of a browsed item is the image Kodi has for that item."""
    mock_kodi.get_movie_details.side_effect = movie_details
    aioclient_mock.get(
        mock_kodi.thumbnail_url("image://poster/"),
        content=b"poster",
        headers={"Content-Type": "image/jpeg"},
    )
    await setup_integration(hass, mock_config_entry)
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/7"
    )

    assert response.status == HTTPStatus.OK
    assert await response.read() == b"poster"
    assert response.content_type == "image/jpeg"


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "getter", "id_argument", "details", "item"),
    [
        pytest.param(
            MediaType.ALBUM,
            "10",
            "get_album_details",
            "album_id",
            "albumdetails",
            {"albumid": 10, "thumbnail": "", "art": {"poster": "image://image/"}},
            id="album",
        ),
        pytest.param(
            MediaType.ARTIST,
            "4",
            "get_artist_details",
            "artist_id",
            "artistdetails",
            {"artistid": 4, "thumbnail": "image://image/", "art": {}},
            id="artist",
        ),
        pytest.param(
            MediaType.MOVIE,
            "7",
            "get_movie_details",
            "movie_id",
            "moviedetails",
            {"movieid": 7, "thumbnail": "", "art": {"poster": "image://image/"}},
            id="movie",
        ),
        pytest.param(
            MediaType.TVSHOW,
            "1",
            "get_tv_show_details",
            "tv_show_id",
            "tvshowdetails",
            {"tvshowid": 1, "thumbnail": "", "art": {"poster": "image://image/"}},
            id="tv_show",
        ),
        pytest.param(
            MediaType.EPISODE,
            "9",
            "get_episode_details",
            "episode_id",
            "episodedetails",
            {
                "episodeid": 9,
                "thumbnail": "image://image/",
                "art": {"thumb": "image://image/"},
            },
            id="episode",
        ),
        pytest.param(
            MediaType.TRACK,
            "5",
            "get_song_details",
            "song_id",
            "songdetails",
            {
                "songid": 5,
                "thumbnail": "image://image/",
                "art": {"album.thumb": "image://image/"},
            },
            id="track",
        ),
    ],
)
async def test_browse_image_asks_kodi_for_the_item_only(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
    getter: str,
    id_argument: str,
    details: str,
    item: dict[str, Any],
) -> None:
    """Test the image of a browsed item takes one request, without its children."""
    getattr(mock_kodi, getter).side_effect = kodi_details(
        details, [next(iter(item))], {"label": "Example", **item}
    )
    aioclient_mock.get(mock_kodi.thumbnail_url("image://image/"), content=b"image")
    await setup_integration(hass, mock_config_entry)
    mock_kodi.reset_mock()
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/{media_type}/{media_id}"
    )

    assert response.status == HTTPStatus.OK
    assert await response.read() == b"image"
    assert [
        name for name, _, _ in mock_kodi.method_calls if name != "thumbnail_url"
    ] == [getter]
    getattr(mock_kodi, getter).assert_awaited_once_with(
        **{id_argument: int(media_id)}, properties=["thumbnail", "art"]
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "media_type",
    [
        pytest.param("library_music", id="library_music"),
        pytest.param("playlist", id="playlist"),
    ],
)
async def test_browse_image_of_a_type_without_images(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
) -> None:
    """Test a media type without images has none and asks Kodi for nothing."""
    await setup_integration(hass, mock_config_entry)
    mock_kodi.reset_mock()
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/{media_type}/1"
    )

    assert response.status == HTTPStatus.NOT_FOUND
    assert [
        name for name, _, _ in mock_kodi.method_calls if name != "thumbnail_url"
    ] == []


def channel_details(thumbnail: str) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Answer a channel details request for channel 902."""
    return kodi_details(
        "channeldetails",
        ["channelid"],
        {"channelid": 902, "label": "Channel Two", "thumbnail": thumbnail},
    )


@pytest.mark.usefixtures("mock_connection")
async def test_browse_image_of_a_channel(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the image of a channel is its thumbnail, read with one request."""
    mock_kodi.get_channel_details.side_effect = channel_details("image://two/")
    aioclient_mock.get(mock_kodi.thumbnail_url("image://two/"), content=b"two")
    await setup_integration(hass, mock_config_entry)
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/channel/902"
    )

    assert response.status == HTTPStatus.OK
    assert await response.read() == b"two"
    mock_kodi.get_channel_details.assert_awaited_once_with(
        channel_id=902, properties=["thumbnail"]
    )
    mock_kodi.get_channels.assert_not_called()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(channel_details(""), id="no_thumbnail"),
        pytest.param(kodi_error(-32602, "Invalid params."), id="unknown_channel"),
    ],
)
async def test_browse_image_of_a_channel_without_one(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    answer: Callable[..., Awaitable[dict[str, Any]]] | ProtocolError,
) -> None:
    """Test a channel without a thumbnail, or unknown to Kodi, has no image."""
    mock_kodi.get_channel_details.side_effect = answer
    await setup_integration(hass, mock_config_entry)
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/channel/902"
    )

    assert response.status == HTTPStatus.NOT_FOUND


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "answers"),
    [
        pytest.param(
            MediaType.ALBUM,
            "10",
            {
                "get_album_details": {
                    "albumdetails": {
                        "label": "Example Album",
                        "thumbnail": "",
                        "art": {"poster": "image://image/"},
                    }
                },
                "get_songs": {"songs": []},
            },
            id="album",
        ),
        pytest.param(
            MediaType.ARTIST,
            "4",
            {
                "get_artist_details": {
                    "artistdetails": {
                        "label": "Example Artist",
                        "thumbnail": "image://image/",
                        "art": {},
                    }
                },
                "get_albums": {"albums": []},
            },
            id="artist",
        ),
        pytest.param(
            MediaType.TVSHOW,
            "1",
            {
                "get_tv_show_details": {
                    "tvshowdetails": {
                        "label": "Example Show",
                        "thumbnail": "",
                        "art": {"poster": "image://image/"},
                    }
                },
                "get_seasons": {"seasons": []},
            },
            id="tv_show",
        ),
        pytest.param(
            MediaType.SEASON,
            "1/1",
            {
                "get_episodes": {"episodes": []},
                "get_seasons": {
                    "seasons": [
                        {
                            "seasonid": 31,
                            "label": "First Season",
                            "season": 1,
                            "thumbnail": "",
                            "art": {"poster": "image://image/"},
                        }
                    ]
                },
            },
            id="season",
        ),
    ],
)
@CLIENTS
async def test_browse_media_opened_item_thumbnail(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_type: str,
    media_id: str,
    answers: dict[str, dict[str, Any]],
    client: dict[str, Any],
) -> None:
    """Test a browsed folder with an image gets a thumbnail URL of the image proxy."""
    for getter, answer in answers.items():
        getattr(mock_kodi, getter).return_value = answer
    await setup_integration(hass, mock_config_entry)

    with request_from(client):
        result = await browse_media_action(
            hass,
            {
                MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: media_type,
                MediaPlayerServiceArgument.MEDIA_CONTENT_ID: media_id,
            },
        )

    assert proxy_url_parts(result["thumbnail"]) == (
        "",
        "",
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/{media_type}/{media_id}",
    )


def movie_list(poster: str) -> dict[str, Any]:
    """Answer the movie list with one movie that has this poster."""
    return {
        "movies": [
            {
                "movieid": 7,
                "label": "Example Movie",
                "thumbnail": "",
                "art": {"poster": poster},
            }
        ]
    }


def show_details(poster: str) -> dict[str, Any]:
    """Answer the details of a TV show that has this poster."""
    return {
        "tvshowdetails": {
            "tvshowid": 1,
            "label": "Example Show",
            "thumbnail": "",
            "art": {"poster": poster},
        }
    }


async def browse_movies(hass: HomeAssistant) -> dict[str, Any]:
    """Browse the movie list."""
    return await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.MOVIE,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "",
        },
    )


async def browse_show(hass: HomeAssistant) -> dict[str, Any]:
    """Open TV show 1."""
    return await browse_media_action(
        hass,
        {
            MediaPlayerServiceArgument.MEDIA_CONTENT_TYPE: MediaType.TVSHOW,
            MediaPlayerServiceArgument.MEDIA_CONTENT_ID: "1",
        },
    )


async def search_movies(hass: HomeAssistant) -> dict[str, Any]:
    """Search the movies."""
    response = await hass.services.async_call(
        "media_player",
        "search_media",
        {
            ATTR_ENTITY_ID: ENTITY_ID,
            "search_query": "Example",
            "media_filter_classes": [MediaClass.MOVIE],
        },
        blocking=True,
        return_response=True,
    )
    return response[ENTITY_ID].as_dict()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("getter", "answer", "request_items", "pick", "path"),
    [
        pytest.param(
            "get_movies",
            movie_list,
            browse_movies,
            lambda result: result["children"][0]["thumbnail"],
            f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/7",
            id="listed_item",
        ),
        pytest.param(
            "get_tv_show_details",
            show_details,
            browse_show,
            lambda result: result["thumbnail"],
            f"/api/media_player_proxy/{ENTITY_ID}/browse_media/tvshow/1",
            id="opened_folder",
        ),
        pytest.param(
            "get_movies",
            movie_list,
            search_movies,
            lambda result: result["result"][0]["thumbnail"],
            f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/7",
            id="search_result",
        ),
    ],
)
async def test_browse_media_thumbnail_follows_the_image(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    getter: str,
    answer: Callable[[str], dict[str, Any]],
    request_items: Callable[[HomeAssistant], Awaitable[dict[str, Any]]],
    pick: Callable[[dict[str, Any]], str],
    path: str,
) -> None:
    """Test the thumbnail URL changes with the image Kodi has for the item."""
    mock_kodi.get_seasons.return_value = {"seasons": []}
    await setup_integration(hass, mock_config_entry)
    thumbnails = []
    for poster in ("image://first/", "image://second/", "image://first/"):
        getattr(mock_kodi, getter).return_value = answer(poster)
        thumbnails.append(pick(await request_items(hass)))

    first, second, first_again = thumbnails
    assert first != second
    assert first == first_again
    assert {proxy_url_parts(thumbnail) for thumbnail in thumbnails} == {("", "", path)}
    # The key is a hash, the image path of Kodi stays out of the URL
    assert all(
        re.fullmatch(
            "[0-9a-f]{16}", parse_qs(urlsplit(thumbnail).query)["media_image_id"][0]
        )
        for thumbnail in thumbnails
    )


@pytest.mark.usefixtures("mock_connection")
async def test_browse_image_of_an_item_without_an_image(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the image of a browsed item without an image is not found."""
    mock_kodi.get_movie_details.side_effect = movie_details
    await setup_integration(hass, mock_config_entry)
    client = await hass_client()

    response = await client.get(
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/1"
    )

    assert response.status == HTTPStatus.NOT_FOUND


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_type", "media_id", "kodi_call"),
    [
        pytest.param(
            "file",
            "/storage/movie.mkv",
            call.play_file("/storage/movie.mkv"),
            id="file",
        ),
        pytest.param(
            "directory",
            "/storage/movies/",
            call.play_directory("/storage/movies/"),
            id="directory",
        ),
        pytest.param(
            MediaType.MUSIC,
            "http://music.example/song.mp3",
            call.play_file("http://music.example/song.mp3"),
            id="url",
        ),
    ],
)
async def test_play_media_path(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    media_type: str,
    media_id: str,
    kodi_call: Any,
) -> None:
    """Test play_media sends a file, a folder or a URL to Kodi."""
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.reset_mock()

    await media_player_action(
        hass,
        "play_media",
        {"media_content_type": media_type, "media_content_id": media_id},
    )

    assert mock_kodi.method_calls[0] == kodi_call


@pytest.mark.usefixtures("mock_connection")
async def test_play_media_relative_url(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test play_media sends a path of Home Assistant as a full URL."""
    await async_process_ha_core_config(
        hass, {"internal_url": "http://example.local:8123"}
    )
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.reset_mock()

    await media_player_action(
        hass,
        "play_media",
        {"media_content_type": MediaType.MUSIC, "media_content_id": "/local/song.mp3"},
    )

    assert mock_kodi.method_calls[0] == call.play_file(
        "http://example.local:8123/local/song.mp3"
    )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "media_type",
    [
        pytest.param(MediaType.MUSIC, id="music"),
        pytest.param(MediaType.ALBUM, id="album"),
    ],
)
async def test_play_media_from_a_media_source(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    tmp_path: Path,
    media_type: str,
) -> None:
    """Test play_media sends a signed URL of a local media file to Kodi.

    The URL serves the file without a login, as Kodi has none.
    """
    await async_process_ha_core_config(
        hass, {"internal_url": "http://example.local:8123"}
    )
    await setup_media_source(hass, tmp_path)
    (tmp_path / "media" / "song.mp3").write_bytes(b"example song")
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    mock_kodi.reset_mock()

    await media_player_action(
        hass,
        "play_media",
        {
            "media_content_type": media_type,
            "media_content_id": "media-source://media_source/local/song.mp3",
        },
    )

    assert mock_kodi.method_calls[0][0] == "play_file"
    url = urlsplit(mock_kodi.method_calls[0].args[0])
    assert (url.scheme, url.netloc, url.path) == (
        "http",
        "example.local:8123",
        "/media/local/song.mp3",
    )
    client = await hass_client_no_auth()
    response = await client.get(f"{url.path}?{url.query}")
    assert response.status == HTTPStatus.OK
    assert await response.read() == b"example song"


SEARCH_REPLIES = {
    # Kodi gives its own order, which is not the order of the titles
    "get_movies": ("movies", "movieid", [(9, "Other Example"), (3, "Example Movie")]),
    "get_episodes": ("episodes", "episodeid", [(8, "Example Episode")]),
    "get_albums": ("albums", "albumid", [(3, "Example Album")]),
    "get_artists": ("artists", "artistid", [(4, "Example Artist")]),
    "get_songs": ("songs", "songid", [(5, "Example Song")]),
    "get_tv_shows": ("tvshows", "tvshowid", [(6, "Example Show")]),
}
SEARCH_RESULTS = {
    "get_movies": [
        ("Other Example", MediaType.MOVIE, "9"),
        ("Example Movie", MediaType.MOVIE, "3"),
    ],
    "get_episodes": [("Example Episode", MediaType.EPISODE, "8")],
    "get_albums": [("Example Album", MediaType.ALBUM, "3")],
    "get_artists": [("Example Artist", MediaType.ARTIST, "4")],
    "get_songs": [("Example Song", MediaType.TRACK, "5")],
    "get_tv_shows": [("Example Show", MediaType.TVSHOW, "6")],
}
# The whole episode list asks for no TV show and season (None, None)
SEARCH_ARGUMENTS = {"get_episodes": (None, None)}
SEARCH_FIELDS = {
    "get_movies": "title",
    "get_episodes": "title",
    "get_albums": "album",
    "get_artists": "artist",
    "get_songs": "title",
    "get_tv_shows": "title",
}


def answer_searches(mock_kodi: MagicMock, found: bool = True) -> None:
    """Let every library list of Kodi answer a search with its items or none."""
    for getter, (key, id_field, found_items) in SEARCH_REPLIES.items():
        items = [
            {id_field: library_id, "label": label, "thumbnail": "", "art": {}}
            for library_id, label in found_items
        ]
        reply = kodi_list(key, [id_field], items[: len(items) * found])

        async def search_reply(
            *args: Any, _reply: Callable[..., Awaitable[Any]] = reply, **kwargs: Any
        ) -> Any:
            return await _reply(**kwargs)

        getattr(mock_kodi, getter).side_effect = search_reply


async def search_media_action(
    hass: HomeAssistant, data: dict[str, Any]
) -> list[tuple[str, str, str]]:
    """Search the Kodi media player and return title, type and ID of the results."""
    response = await hass.services.async_call(
        "media_player",
        "search_media",
        {ATTR_ENTITY_ID: ENTITY_ID, **data},
        blocking=True,
        return_response=True,
    )
    return [
        (result.title, result.media_content_type, result.media_content_id)
        for result in response[ENTITY_ID].result
    ]


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "content",
    [
        pytest.param({}, id="no_content"),
        pytest.param(
            {"media_content_type": "album", "media_content_id": "5"}, id="album_given"
        ),
    ],
)
async def test_search_media_in_every_library_list(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    content: dict[str, str],
) -> None:
    """Test a search asks every library list of Kodi and keeps the result order."""
    answer_searches(mock_kodi)
    await setup_integration(hass, mock_config_entry)

    results = await search_media_action(hass, {"search_query": "  Example ", **content})

    assert results == [
        result
        for getter_results in SEARCH_RESULTS.values()
        for result in getter_results
    ]
    for getter, field in SEARCH_FIELDS.items():
        getattr(mock_kodi, getter).assert_awaited_once_with(
            *SEARCH_ARGUMENTS.get(getter, ()),
            properties=["thumbnail", "art"],
            filter={"field": field, "operator": "contains", "value": "Example"},
            limits={"start": 0, "end": 20},
        )


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("media_classes", "getters"),
    [
        pytest.param(
            [MediaClass.TRACK, MediaClass.ALBUM],
            ["get_albums", "get_songs"],
            id="album_and_track",
        ),
        pytest.param(
            [MediaClass.CHANNEL, MediaClass.MOVIE], ["get_movies"], id="with_channel"
        ),
        pytest.param([MediaClass.CHANNEL], [], id="channel_only"),
    ],
)
async def test_search_media_by_media_class(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    media_classes: list[MediaClass],
    getters: list[str],
) -> None:
    """Test a search asks only the library lists of the classes asked for."""
    answer_searches(mock_kodi)
    await setup_integration(hass, mock_config_entry)

    results = await search_media_action(
        hass, {"search_query": "Example", "media_filter_classes": media_classes}
    )

    assert results == [
        result for getter in getters for result in SEARCH_RESULTS[getter]
    ]
    assert {
        getter for getter in SEARCH_REPLIES if getattr(mock_kodi, getter).await_count
    } == set(getters)


@pytest.mark.usefixtures("mock_connection")
async def test_search_media_without_results(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test a search that Kodi finds nothing for returns no results."""
    answer_searches(mock_kodi, found=False)
    await setup_integration(hass, mock_config_entry)

    assert await search_media_action(hass, {"search_query": "Nothing"}) == []


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "search_query", [pytest.param("", id="empty"), pytest.param("   ", id="spaces")]
)
async def test_search_media_rejects_an_empty_query(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    search_query: str,
) -> None:
    """Test an empty search leaves Kodi alone."""
    answer_searches(mock_kodi)
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(ServiceValidationError) as exc_info:
        await search_media_action(hass, {"search_query": search_query})

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "empty_search_query"
    assert not any(getattr(mock_kodi, getter).await_count for getter in SEARCH_REPLIES)


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(
            kodi_error(-32602, "Invalid params."), "kodi_error", id="protocol"
        ),
        pytest.param(
            TransportError("Connection lost"), "communication_error", id="transport"
        ),
    ],
)
async def test_search_media_kodi_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    error: Exception,
    translation_key: str,
) -> None:
    """Test a failed Kodi request of a search raises a translated SearchError."""
    answer_searches(mock_kodi)
    mock_kodi.get_songs.side_effect = error
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)

    with pytest.raises(SearchError) as exc_info:
        await search_media_action(hass, {"search_query": "Example"})

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == translation_key
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_search_media",
    }
    assert exc_info.value.__cause__ is error


async def search_movie_thumbnail(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    client: dict[str, Any],
) -> str | None:
    """Search a movie with a poster and return the image URL of the result."""
    mock_kodi.get_movies.side_effect = kodi_list(
        "movies",
        ["movieid"],
        [
            {
                "movieid": 7,
                "label": "Example Movie",
                "thumbnail": "image://thumb/",
                "art": {"poster": "image://poster/"},
            }
        ],
    )
    await setup_integration(hass, mock_config_entry)

    with request_from(client):
        response = await hass.services.async_call(
            "media_player",
            "search_media",
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                "search_query": "Example",
                "media_filter_classes": [MediaClass.MOVIE],
            },
            blocking=True,
            return_response=True,
        )
    return response[ENTITY_ID].result[0].thumbnail


@pytest.mark.usefixtures("mock_connection")
@CLIENTS
async def test_search_media_thumbnail(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    client: dict[str, Any],
) -> None:
    """Test a found item gets a thumbnail URL of the image proxy."""
    thumbnail = await search_movie_thumbnail(hass, mock_config_entry, mock_kodi, client)

    assert thumbnail is not None
    assert proxy_url_parts(thumbnail) == (
        "",
        "",
        f"/api/media_player_proxy/{ENTITY_ID}/browse_media/movie/7",
    )


@pytest.mark.usefixtures("mock_connection")
async def test_assist_searches_and_plays_the_first_result(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the search and play intent of Assist plays the first found movie."""
    answer_searches(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    assert await async_setup_component(hass, "intent", {})
    await hass.async_block_till_done()

    await intent.async_handle(
        hass,
        "test",
        "HassMediaSearchAndPlay",
        {"search_query": {"value": "Example"}},
    )

    mock_kodi.play_item.assert_awaited_once_with({"movieid": 9})


@pytest.mark.usefixtures("mock_connection")
async def test_search_media_asks_every_list_at_once(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test a search sends all of its requests before Kodi answers any of them."""
    running: list[int] = []
    running_when_answered: list[int] = []

    async def search_reply(*args: Any, **kwargs: Any) -> dict[str, Any]:
        running.append(1)
        # Let the other requests start before this one is answered
        for _ in range(10):
            await asyncio.sleep(0)
        running_when_answered.append(len(running))
        return {"limits": {"start": 0, "end": 0, "total": 0}}

    for getter in SEARCH_REPLIES:
        getattr(mock_kodi, getter).side_effect = search_reply
    await setup_integration(hass, mock_config_entry)

    assert await search_media_action(hass, {"search_query": "Example"}) == []
    assert running_when_answered == [6] * 6


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(
            kodi_error(-32602, "Invalid params."), "kodi_error", id="protocol"
        ),
        pytest.param(
            TransportError("Connection lost"), "communication_error", id="transport"
        ),
    ],
)
async def test_search_media_error_stops_the_other_requests(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    error: Exception,
    translation_key: str,
) -> None:
    """Test a failed request of a search stops the requests that still wait."""
    stopped: list[str] = []

    def waiting_reply(getter: str) -> Callable[..., Awaitable[dict[str, Any]]]:
        async def reply(*args: Any, **kwargs: Any) -> dict[str, Any]:
            try:
                # Long after the error, so only a cancel ends it before
                for _ in range(50):
                    await asyncio.sleep(0)
            except asyncio.CancelledError:
                # A cancelled request still closes its connection
                for _ in range(5):
                    await asyncio.sleep(0)
                stopped.append(getter)
                raise
            return {}

        return reply

    async def failing_reply(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0)
        raise error

    for getter in SEARCH_REPLIES:
        getattr(mock_kodi, getter).side_effect = waiting_reply(getter)
    mock_kodi.get_songs.side_effect = failing_reply
    set_idle(mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, SCAN_INTERVAL)

    with pytest.raises(SearchError) as exc_info:
        await search_media_action(hass, {"search_query": "Example"})

    assert exc_info.value.translation_key == translation_key
    assert sorted(stopped) == sorted(set(SEARCH_REPLIES) - {"get_songs"})


@pytest.mark.usefixtures("mock_connection")
async def test_search_media_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a search Kodi fails while it is off says that Kodi is off."""
    answer_searches(mock_kodi)
    await set_playing(hass, mock_kodi)
    await setup_integration(hass, mock_config_entry)
    await turn_off_by_failed_poll(hass, mock_kodi, freezer)
    mock_kodi.get_movies.side_effect = TransportError("Connection lost")

    with pytest.raises(SearchError) as exc_info:
        await search_media_action(hass, {"search_query": "Example"})

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "kodi_off"
    assert exc_info.value.translation_placeholders == {
        "name": "name",
        "func": "async_search_media",
    }
