"""Tests for the Kodi sensors."""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from datetime import timedelta
import logging
from typing import Any
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
from jsonrpc_base.jsonrpc import TransportError
from pykodi import CannotConnectError
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from custom_components.kodi.const import DOMAIN
from homeassistant.const import (
    CONF_NAME,
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import (
    AUDIO_PLAYER,
    PICTURE_PLAYER,
    VIDEO_PLAYER,
    WATCHDOG_INTERVAL,
    delay_players,
    set_idle,
    set_playing,
    setup_integration,
    stream_info,
    websocket,
)
from .util import UUID, kodi_error

ENTITY_ID = "sensor.name_dynamic_range"
AUDIO_FORMAT_ID = "sensor.name_audio_format"
VIDEO_RESOLUTION_ID = "sensor.name_video_resolution"
VIDEO_CODEC_ID = "sensor.name_video_codec"
VIDEO_WIDTH_ID = "sensor.name_video_width"
VIDEO_HEIGHT_ID = "sensor.name_video_height"
SCREEN_RESOLUTION_ID = "sensor.name_screen_resolution"
STREAM_SENSOR_IDS = (
    AUDIO_FORMAT_ID,
    VIDEO_RESOLUTION_ID,
    VIDEO_CODEC_ID,
    VIDEO_WIDTH_ID,
    VIDEO_HEIGHT_ID,
    SCREEN_RESOLUTION_ID,
)
COORDINATOR_LOGGER = "custom_components.kodi.coordinator"

SCAN_INTERVAL = timedelta(seconds=10)
REQUEST_REFRESH_COOLDOWN = timedelta(seconds=1)


@pytest.fixture(autouse=True)
def platforms() -> Generator[None]:
    """Set up only the sensor platform."""
    with patch("custom_components.kodi.PLATFORMS", [Platform.SENSOR]):
        yield


async def set_video(hass: HomeAssistant, mock_kodi: MagicMock, hdr_type: str) -> None:
    """Make Kodi play a video with the given HDR type."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = stream_info(hdr_type)


async def advance_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, interval: timedelta
) -> None:
    """Let the given time pass."""
    freezer.tick(interval)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def pass_time(hass: HomeAssistant, interval: timedelta) -> None:
    """Run the timers due within the interval and 0.5 s more, without moving the clock."""
    async_fire_time_changed(hass, dt_util.utcnow() + interval)
    await hass.async_block_till_done()


async def av_start(connection: MagicMock) -> None:
    """Let Kodi report that a stream started."""
    await connection.server.Player.OnAVStart(
        "xbmc", {"item": {"id": 1, "type": "movie"}, "player": {"playerid": 1}}
    )


async def av_change(connection: MagicMock) -> None:
    """Let Kodi report that a stream changed."""
    await connection.server.Player.OnAVChange(
        "xbmc", {"item": {"id": 1, "type": "movie"}, "player": {"playerid": 1}}
    )


async def stop_playback(connection: MagicMock) -> None:
    """Let Kodi report that the playback stopped."""
    await connection.server.Player.OnStop(
        "xbmc", {"end": False, "item": {"id": 1, "type": "movie"}}
    )


async def quit_kodi(connection: MagicMock) -> None:
    """Let Kodi report that it quits."""
    await connection.server.System.OnQuit("xbmc", None)


async def update_entity(hass: HomeAssistant, connection: MagicMock) -> None:
    """Ask for an update of the sensor while a refresh runs."""
    assert await async_setup_component(hass, "homeassistant", {})
    # Returns once the coordinator has the request, the refresh comes later
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": ENTITY_ID}, blocking=True
    )


async def stream_change(hass: HomeAssistant, connection: MagicMock) -> None:
    """Let Kodi report a changed stream."""
    await av_change(connection)


@websocket
@pytest.mark.usefixtures("mock_connection", "entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    "unique_id",
    [pytest.param(UUID, id="unique_id"), pytest.param(None, id="no_unique_id")],
)
async def test_entity_and_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the registered sensor, its state and the device of Kodi."""
    await set_video(hass, mock_kodi, "hdr10")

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
        pytest.param(None, "Living room", "Living room", id="added_by_hand"),
        pytest.param("cinema", "Living room", "cinema", id="discovered"),
    ],
)
async def test_device_name_after_reload(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    mock_config_entry: MockConfigEntry,
    name: str | None,
    title: str,
    expected_name: str,
) -> None:
    """Test the sensor keeps the name of the device, or the entry title without one."""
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


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("hdr_type", "expected_state"),
    [
        pytest.param("", "sdr", id="sdr"),
        pytest.param("hdr10", "hdr10", id="hdr10"),
        pytest.param("hdr10plus", "hdr10plus", id="hdr10plus"),
        pytest.param("dolbyvision", "dolbyvision", id="dolbyvision"),
        pytest.param("hlg", "hlg", id="hlg"),
        pytest.param("hdrvivid", STATE_UNKNOWN, id="unknown_type"),
    ],
)
async def test_dynamic_range(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    hdr_type: str,
    expected_state: str,
) -> None:
    """Test the dynamic range follows the HDR type of the playing video."""
    await set_video(hass, mock_kodi, hdr_type)

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == expected_state
    mock_kodi.get_stream_info.assert_awaited_once_with(VIDEO_PLAYER)


@websocket
@pytest.mark.usefixtures("mock_connection")
async def test_dynamic_range_of_video_player(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the streams are read from the video player when more players play."""
    await set_video(hass, mock_kodi, "dolbyvision")
    mock_kodi.get_players.return_value = [AUDIO_PLAYER, VIDEO_PLAYER]

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == "dolbyvision"
    mock_kodi.get_stream_info.assert_awaited_once_with(VIDEO_PLAYER)


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "players",
    [
        pytest.param([], id="idle"),
        pytest.param([AUDIO_PLAYER], id="music"),
        pytest.param([PICTURE_PLAYER], id="pictures"),
    ],
)
async def test_sdr_without_video(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    players: list[dict[str, Any]],
) -> None:
    """Test the dynamic range is SDR while no video plays."""
    mock_kodi.get_players.return_value = players

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == "sdr"
    mock_kodi.get_stream_info.assert_not_awaited()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "can_subscribe",
    [pytest.param(True, id="websocket"), pytest.param(False, id="http")],
)
async def test_added_with_the_streams_of_kodi(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the sensors are added and reloaded with the streams Kodi plays."""
    await set_video(hass, mock_kodi, "hdr10")
    delay_players(mock_kodi)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    await setup_integration(hass, mock_config_entry)
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert [
        event.data["new_state"].state
        for event in events
        if event.data["entity_id"] == ENTITY_ID
    ] == ["hdr10", STATE_UNAVAILABLE, "hdr10"]


@websocket
async def test_unavailable_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the dynamic range is unavailable while Kodi is off."""
    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await set_video(hass, mock_kodi, "hdr10")

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    mock_kodi.get_players.assert_not_awaited()


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("request_name", "error", "error_text"),
    [
        pytest.param(
            "get_players",
            TransportError("Connection lost"),
            "Connection lost",
            id="players",
        ),
        pytest.param(
            "get_stream_info",
            kodi_error(-32602, "Invalid params."),
            "Invalid params. (-32602)",
            id="stream_info",
        ),
    ],
)
async def test_unavailable_after_failed_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
    request_name: str,
    error: Exception,
    error_text: str,
) -> None:
    """Test the dynamic range is unavailable when Kodi does not answer."""
    caplog.set_level(logging.DEBUG, logger=COORDINATOR_LOGGER)
    await set_video(hass, mock_kodi, "hdr10")
    getattr(mock_kodi, request_name).side_effect = error

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    records = [record for record in caplog.records if record.name == COORDINATOR_LOGGER]
    assert {record.levelno for record in records} == {logging.DEBUG}
    assert f"Error reading the streams of name: {error_text}" in [
        record.getMessage() for record in records
    ]


@websocket
@pytest.mark.parametrize(
    "notification",
    [pytest.param(av_start, id="av_start"), pytest.param(av_change, id="av_change")],
)
async def test_refresh_on_stream_change(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    notification: Callable[[MagicMock], Awaitable[None]],
) -> None:
    """Test a started or changed stream refreshes the dynamic range at once."""
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == "sdr"
    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)
    await set_video(hass, mock_kodi, "hdr10")

    await notification(mock_connection)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == "hdr10"


@websocket
async def test_refresh_after_cooldown(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a stream change right after a refresh is read once the cooldown ends."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    await av_change(mock_connection)
    await hass.async_block_till_done()
    mock_kodi.get_stream_info.return_value = stream_info("dolbyvision")

    await av_change(mock_connection)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == "hdr10"

    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert hass.states.get(ENTITY_ID).state == "dolbyvision"
    assert mock_kodi.get_stream_info.await_count == 3


@websocket
async def test_stream_change_during_first_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a stream change while the first refresh waits for Kodi is read later."""
    await set_video(hass, mock_kodi, "hdr10")
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(player: dict[str, Any]) -> dict[str, Any]:
        mock_kodi.get_stream_info.side_effect = None
        requested.set()
        await replied.wait()
        return stream_info("hdr10")

    mock_kodi.get_stream_info.side_effect = pending_request
    mock_kodi.get_stream_info.return_value = stream_info("hlg")

    async with asyncio.timeout(5):
        setup = hass.async_create_task(setup_integration(hass, mock_config_entry))
        await requested.wait()
        await av_change(mock_connection)
        replied.set()
        await setup
    assert hass.states.get(ENTITY_ID).state == "hdr10"

    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert hass.states.get(ENTITY_ID).state == "hlg"
    assert mock_kodi.get_stream_info.await_count == 2


@websocket
async def test_unchanged_streams_do_not_write_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a refresh that reads the same streams leaves the state alone."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    last_reported = hass.states.get(ENTITY_ID).last_reported
    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    await av_change(mock_connection)
    await hass.async_block_till_done()

    assert mock_kodi.get_stream_info.await_count == 2
    assert hass.states.get(ENTITY_ID).last_reported == last_reported


@websocket
async def test_sdr_after_stop(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the dynamic range is SDR once the playback stops."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)

    await stop_playback(mock_connection)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == "sdr"
    mock_kodi.get_stream_info.assert_awaited_once()


@websocket
async def test_sdr_after_stop_following_failed_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a stop gives SDR also when the refresh before it failed."""
    await set_video(hass, mock_kodi, "hdr10")
    mock_kodi.get_stream_info.side_effect = TransportError("Connection lost")
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    await stop_playback(mock_connection)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == "sdr"


@websocket
async def test_unavailable_after_quit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the dynamic range is unavailable after Kodi quits, also after OnStop."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)

    await quit_kodi(mock_connection)
    await stop_playback(mock_connection)
    await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE


@websocket
@pytest.mark.parametrize(
    ("notification", "expected_state"),
    [
        pytest.param(stop_playback, "sdr", id="stop"),
        pytest.param(quit_kodi, STATE_UNAVAILABLE, id="quit"),
    ],
)
async def test_reset_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: Callable[[MagicMock], Awaitable[None]],
    expected_state: str,
) -> None:
    """Test a refresh that started before a stop or quit does not bring back HDR."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    await pass_time(hass, REQUEST_REFRESH_COOLDOWN)
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(player: dict[str, Any]) -> dict[str, Any]:
        requested.set()
        await replied.wait()
        return stream_info("dolbyvision")

    mock_kodi.get_stream_info.side_effect = pending_request

    async with asyncio.timeout(5):
        await av_change(mock_connection)
        await requested.wait()
        await notification(mock_connection)
        assert hass.states.get(ENTITY_ID).state == expected_state
        replied.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == expected_state


@websocket
async def test_stop_during_refresh_after_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a stop during the refresh after a reconnect does not bring back HDR."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    await quit_kodi(mock_connection)
    await hass.async_block_till_done()
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(player: dict[str, Any]) -> dict[str, Any]:
        requested.set()
        await replied.wait()
        return stream_info("hdr10")

    mock_kodi.get_stream_info.side_effect = pending_request

    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    async with asyncio.timeout(5):
        await requested.wait()
        assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
        await stop_playback(mock_connection)
        assert hass.states.get(ENTITY_ID).state == "sdr"
        replied.set()
        await hass.async_block_till_done()

    assert hass.states.get(ENTITY_ID).state == "sdr"


@websocket
@pytest.mark.parametrize(
    "request_refresh",
    [
        pytest.param(stream_change, id="stream_change"),
        pytest.param(update_entity, id="update_entity"),
    ],
)
@pytest.mark.parametrize(
    ("first_reply", "first_state"),
    [
        pytest.param(stream_info("hdr10"), "hdr10", id="read"),
        pytest.param(
            kodi_error(-32602, "Invalid params."), STATE_UNAVAILABLE, id="failed"
        ),
    ],
)
async def test_request_during_slow_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    request_refresh: Callable[[HomeAssistant, MagicMock], Awaitable[None]],
    first_reply: dict[str, Any] | Exception,
    first_state: str,
) -> None:
    """Test a request during a refresh that outlasts the cooldown is not lost."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(player: dict[str, Any]) -> dict[str, Any]:
        mock_kodi.get_stream_info.side_effect = None
        requested.set()
        await replied.wait()
        return MagicMock(side_effect=[first_reply])()

    mock_kodi.get_stream_info.side_effect = pending_request
    mock_kodi.get_stream_info.return_value = stream_info("hlg")

    await av_start(mock_connection)
    assert requested.is_set()
    await request_refresh(hass, mock_connection)
    # The cooldown ends while the first refresh still waits for Kodi
    freezer.tick(REQUEST_REFRESH_COOLDOWN * 2)
    async_fire_time_changed(hass)
    async with asyncio.timeout(5):
        await asyncio.sleep(0)
        replied.set()
        await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == first_state

    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert hass.states.get(ENTITY_ID).state == "hlg"
    assert mock_kodi.get_stream_info.await_count == 3


@websocket
async def test_refresh_after_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the dynamic range is read again once the watchdog reconnects."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    await quit_kodi(mock_connection)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    mock_kodi.get_stream_info.return_value = stream_info("hlg")

    await advance_time(hass, freezer, WATCHDOG_INTERVAL)

    assert hass.states.get(ENTITY_ID).state == "hlg"


@websocket
async def test_no_refresh_after_unload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the unload ends the subscriptions, so Kodi no longer refreshes."""
    subscribe = mock_connection.subscribe.side_effect
    unsubscribes: dict[str, MagicMock] = {}

    def track_subscribe(
        method: str, handler: Callable[[str, Any], Any]
    ) -> Callable[[], None]:
        unsubscribes[method] = MagicMock(side_effect=subscribe(method, handler))
        return unsubscribes[method]

    mock_connection.subscribe.side_effect = track_subscribe
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await av_change(mock_connection)
    await hass.async_block_till_done()

    mock_kodi.get_stream_info.assert_awaited_once()
    assert {method: unsub.call_count for method, unsub in unsubscribes.items()} == {
        "Player.OnAVStart": 1,
        "Player.OnAVChange": 1,
        "Player.OnStop": 1,
        "System.OnQuit": 1,
        "System.OnRestart": 1,
        "System.OnSleep": 1,
    }


@pytest.mark.usefixtures("mock_connection")
@websocket
async def test_no_poll_over_websocket(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the dynamic range is not polled over WebSocket."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)

    await advance_time(hass, freezer, SCAN_INTERVAL)

    mock_kodi.get_stream_info.assert_awaited_once()


async def test_poll(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the stream sensors are polled without WebSocket."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == "hdr10"
    assert hass.states.get(AUDIO_FORMAT_ID).state == "dtshd_ma"

    set_idle(mock_kodi)
    # The coordinator can schedule the poll up to a second early
    await advance_time(hass, freezer, SCAN_INTERVAL - timedelta(seconds=2))
    assert hass.states.get(ENTITY_ID).state == "hdr10"

    await advance_time(hass, freezer, timedelta(seconds=2))
    assert hass.states.get(ENTITY_ID).state == "sdr"
    assert hass.states.get(AUDIO_FORMAT_ID).state == STATE_UNKNOWN

    mock_kodi.get_players.side_effect = TransportError("Connection refused")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE


@pytest.mark.parametrize(
    "end_entry",
    [
        pytest.param(
            lambda hass, entry_id: hass.config_entries.async_unload(entry_id),
            id="unload",
        ),
        pytest.param(
            lambda hass, entry_id: hass.config_entries.async_reload(entry_id),
            id="reload",
        ),
    ],
)
async def test_no_stream_request_after_unload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    end_entry: Callable[[HomeAssistant, str], Awaitable[bool]],
) -> None:
    """Test a refresh that runs during the unload sends no further request."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    mock_kodi.get_stream_info.reset_mock()
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request() -> list[dict[str, Any]]:
        # The first refresh after a reload finds no video, so any stream
        # request comes from the refresh that started before
        mock_kodi.get_players.side_effect = None
        mock_kodi.get_players.return_value = []
        requested.set()
        await replied.wait()
        return [VIDEO_PLAYER]

    mock_kodi.get_players.side_effect = pending_request

    assert await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": ENTITY_ID}
    )
    async with asyncio.timeout(5):
        await requested.wait()
        assert await end_entry(hass, mock_config_entry.entry_id)
        replied.set()
        await hass.async_block_till_done()

    mock_kodi.get_stream_info.assert_not_awaited()


@websocket
@pytest.mark.usefixtures("mock_connection")
async def test_diagnostic_sensors_disabled_by_default(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the codec and the size of the video are disabled by default."""
    await set_video(hass, mock_kodi, "hdr10")

    await setup_integration(hass, mock_config_entry)

    assert {
        entity_id: entity_registry.async_get(entity_id).disabled_by
        for entity_id in STREAM_SENSOR_IDS
    } == {
        AUDIO_FORMAT_ID: None,
        VIDEO_RESOLUTION_ID: None,
        VIDEO_CODEC_ID: er.RegistryEntryDisabler.INTEGRATION,
        VIDEO_WIDTH_ID: er.RegistryEntryDisabler.INTEGRATION,
        VIDEO_HEIGHT_ID: er.RegistryEntryDisabler.INTEGRATION,
        SCREEN_RESOLUTION_ID: None,
    }


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("width", "height", "expected_state"),
    [
        pytest.param(3840, 2160, "4k", id="uhd"),
        pytest.param(3840, 1608, "4k", id="uhd_scope"),
        pytest.param(2880, 2160, "4k", id="uhd_height"),
        pytest.param(3839, 2159, "1080p", id="below_uhd"),
        pytest.param(1920, 800, "1080p", id="hd_scope"),
        pytest.param(1440, 1080, "1080p", id="hd_height"),
        pytest.param(1919, 1079, "720p", id="below_hd"),
        pytest.param(1280, 536, "720p", id="720_scope"),
        pytest.param(960, 720, "720p", id="720_height"),
        pytest.param(1279, 719, "480p", id="below_720"),
        pytest.param(720, 576, "480p", id="pal"),
        pytest.param(720, 404, "480p", id="480_width"),
        pytest.param(640, 480, "480p", id="480_height"),
        pytest.param(719, 479, "sd", id="below_480"),
        pytest.param(1, 0, "sd", id="width_only"),
        pytest.param(0, 1, "sd", id="height_only"),
        pytest.param(0, 0, STATE_UNKNOWN, id="no_size"),
    ],
)
async def test_video_resolution(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    width: int,
    height: int,
    expected_state: str,
) -> None:
    """Test the resolution class of the video, by width or by height."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = stream_info("", width=width, height=height)

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(VIDEO_RESOLUTION_ID).state == expected_state


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("codec", "expected_state"),
    [
        pytest.param("truehd_atmos", "truehd_atmos", id="truehd_atmos"),
        pytest.param("truehd", "truehd", id="truehd"),
        pytest.param("eac3_ddp_atmos", "eac3_ddp_atmos", id="eac3_ddp_atmos"),
        pytest.param("eac3", "eac3", id="eac3"),
        pytest.param("ac3", "ac3", id="ac3"),
        pytest.param("ac4", "ac4", id="ac4"),
        pytest.param("dtshd_ma_x_imax", "dtshd_ma_x_imax", id="dtshd_ma_x_imax"),
        pytest.param("dtshd_ma_x", "dtshd_ma_x", id="dtshd_ma_x"),
        pytest.param("dtshd_ma", "dtshd_ma", id="dtshd_ma"),
        pytest.param("dtshd_hra", "dtshd_hra", id="dtshd_hra"),
        pytest.param("dts_es", "dts_es", id="dts_es"),
        pytest.param("dts_96_24", "dts_96_24", id="dts_96_24"),
        pytest.param("dts_express", "dts_express", id="dts_express"),
        pytest.param("dts", "dts", id="dts"),
        pytest.param("dca", "dts", id="dts_of_kodi_21"),
        pytest.param("flac", "flac", id="flac"),
        pytest.param("alac", "alac", id="alac"),
        pytest.param("pcm", "pcm", id="pcm"),
        pytest.param("pcm_s24le", "pcm", id="pcm_s24le"),
        pytest.param("pcm_bluray", "pcm", id="pcm_bluray"),
        pytest.param("aac", "aac", id="aac"),
        pytest.param("aac_lc", "aac", id="aac_lc"),
        pytest.param("aac_latm", "aac", id="aac_latm"),
        pytest.param("he_aac", "aac", id="he_aac"),
        pytest.param("he_aac_v2", "aac", id="he_aac_v2"),
        pytest.param("opus", "opus", id="opus"),
        pytest.param("vorbis", "vorbis", id="vorbis"),
        pytest.param("mp3", "mp3", id="mp3"),
        pytest.param("mp2", "mp2", id="mp2"),
        pytest.param("wmapro", "other", id="other"),
    ],
)
async def test_audio_format(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    codec: str,
    expected_state: str,
) -> None:
    """Test the audio format of the codec names of Kodi."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = stream_info("", audio_codec=codec)

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(AUDIO_FORMAT_ID).state == expected_state


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "current_audio_stream",
    [
        pytest.param(None, id="none"),
        pytest.param({}, id="empty"),
        pytest.param({"channels": 2, "codec": "", "index": 0}, id="no_codec"),
    ],
)
async def test_audio_format_unknown_without_codec(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    current_audio_stream: dict[str, Any] | None,
) -> None:
    """Test the audio format is unknown for a video without a known audio track."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = {
        **stream_info("hdr10"),
        "currentaudiostream": current_audio_stream,
    }

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(AUDIO_FORMAT_ID).state == STATE_UNKNOWN
    assert hass.states.get(ENTITY_ID).state == "hdr10"


@websocket
async def test_audio_format_follows_the_track(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the audio format changes with the audio track of the video."""
    tracks = [
        {"channels": 8, "codec": "truehd", "index": 0},
        {"channels": 6, "codec": "ac3", "index": 1},
    ]
    stream = {**stream_info(""), "audiostreams": tracks}
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = {**stream, "currentaudiostream": tracks[0]}
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(AUDIO_FORMAT_ID).state == "truehd"

    mock_kodi.get_stream_info.return_value = {**stream, "currentaudiostream": tracks[1]}
    await av_change(mock_connection)
    await pass_time(hass, REQUEST_REFRESH_COOLDOWN)

    assert hass.states.get(AUDIO_FORMAT_ID).state == "ac3"


@websocket
@pytest.mark.usefixtures("mock_connection", "entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    ("stream", "expected_states"),
    [
        pytest.param(
            {"codec": "hevc", "width": 1920, "height": 800},
            {VIDEO_CODEC_ID: "hevc", VIDEO_WIDTH_ID: "1920", VIDEO_HEIGHT_ID: "800"},
            id="full",
        ),
        pytest.param(
            {"codec": "h264", "width": 1920, "height": 0},
            {
                VIDEO_CODEC_ID: "h264",
                VIDEO_WIDTH_ID: "1920",
                VIDEO_HEIGHT_ID: STATE_UNKNOWN,
            },
            id="no_height",
        ),
    ],
)
async def test_video_stream_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    stream: dict[str, Any],
    expected_states: dict[str, str],
) -> None:
    """Test the codec, the size of the video and the screen resolution."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = {
        **stream_info("", screen=("1920", "1080")),
        "currentvideostream": {"index": 0, **stream},
    }

    await setup_integration(hass, mock_config_entry)

    assert {
        entity_id: hass.states.get(entity_id).state
        for entity_id in (
            VIDEO_CODEC_ID,
            VIDEO_WIDTH_ID,
            VIDEO_HEIGHT_ID,
            SCREEN_RESOLUTION_ID,
        )
    } == {**expected_states, SCREEN_RESOLUTION_ID: "1920x1080"}


@websocket
@pytest.mark.usefixtures("mock_connection", "entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    "screen",
    [
        pytest.param(("", "1080"), id="no_width"),
        pytest.param(("1920", ""), id="no_height"),
    ],
)
async def test_screen_resolution_unknown_without_label(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    screen: tuple[str, str],
) -> None:
    """Test the screen resolution is unknown when Kodi gives an empty label."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = stream_info("", screen=screen)

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(SCREEN_RESOLUTION_ID).state == STATE_UNKNOWN


@websocket
@pytest.mark.usefixtures("mock_connection", "entity_registry_enabled_by_default")
@pytest.mark.parametrize(
    "current_video_stream",
    [
        pytest.param({}, id="missing"),
        pytest.param({"currentvideostream": None}, id="none"),
        pytest.param({"currentvideostream": {}}, id="empty"),
        pytest.param(
            {"currentvideostream": {"codec": "", "index": 0, "width": 0, "height": 0}},
            id="zero",
        ),
    ],
)
async def test_video_stream_unknown_without_stream(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
    current_video_stream: dict[str, Any],
) -> None:
    """Test only the sensors of the video stream are unknown without a stream."""
    await set_playing(hass, mock_kodi)
    info = stream_info("hdr10", screen=("1920", "1080"))
    del info["currentvideostream"]
    mock_kodi.get_stream_info.return_value = {**info, **current_video_stream}

    await setup_integration(hass, mock_config_entry)

    assert {
        entity_id: hass.states.get(entity_id).state for entity_id in STREAM_SENSOR_IDS
    } == {
        **dict.fromkeys(
            (VIDEO_RESOLUTION_ID, VIDEO_CODEC_ID, VIDEO_WIDTH_ID, VIDEO_HEIGHT_ID),
            STATE_UNKNOWN,
        ),
        AUDIO_FORMAT_ID: "dtshd_ma",
        SCREEN_RESOLUTION_ID: "1920x1080",
    }
    assert [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ] == []


@websocket
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_stream_sensors_unknown_without_video(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the stream sensors are unknown once the video stops."""
    await set_video(hass, mock_kodi, "hdr10")
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(VIDEO_RESOLUTION_ID).state == "4k"

    await stop_playback(mock_connection)
    await hass.async_block_till_done()

    assert {
        entity_id: hass.states.get(entity_id).state for entity_id in STREAM_SENSOR_IDS
    } == dict.fromkeys(STREAM_SENSOR_IDS, STATE_UNKNOWN)


@websocket
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_stream_sensors_unavailable_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the stream sensors are unavailable while Kodi is off."""
    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError
    await set_video(hass, mock_kodi, "hdr10")

    await setup_integration(hass, mock_config_entry)

    assert {
        entity_id: hass.states.get(entity_id).state for entity_id in STREAM_SENSOR_IDS
    } == dict.fromkeys(STREAM_SENSOR_IDS, STATE_UNAVAILABLE)
