"""Tests for the Kodi binary sensors."""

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

from custom_components.kodi import PLATFORMS
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import (
    AUDIO_PLAYER,
    PICTURE_PLAYER,
    VIDEO_PLAYER,
    WATCHDOG_INTERVAL,
    delay_players,
    set_playing,
    setup_integration,
    stream_info,
    websocket,
)
from .util import UUID, kodi_error

SCREENSAVER_ID = "binary_sensor.name_screensaver"
DISPLAY_SLEEP_ID = "binary_sensor.name_display_sleep"
DOLBY_VISION_HINT_ID = "binary_sensor.name_dolby_vision_hint"
HDR10_PLUS_HINT_ID = "binary_sensor.name_hdr10_plus_hint"
HDR10_HINT_ID = "binary_sensor.name_hdr10_hint"
HLG_HINT_ID = "binary_sensor.name_hlg_hint"
HDR_HINT_IDS = (DOLBY_VISION_HINT_ID, HDR10_PLUS_HINT_ID, HDR10_HINT_ID, HLG_HINT_ID)
DYNAMIC_RANGE_ID = "sensor.name_dynamic_range"
SCRIPT_ID = "script.update_screen"
SCREENSAVER = "System.ScreenSaverActive"
DISPLAY_SLEEP = "System.DPMSActive"
COORDINATOR_LOGGER = "custom_components.kodi.coordinator"

SCAN_INTERVAL = timedelta(seconds=10)
REQUEST_REFRESH_COOLDOWN = timedelta(seconds=1)


@pytest.fixture(autouse=True)
def platforms() -> Generator[None]:
    """Set up only the binary sensor platform."""
    with patch("custom_components.kodi.PLATFORMS", [Platform.BINARY_SENSOR]):
        yield


def set_screen(mock_kodi: MagicMock, screensaver: bool, display_sleep: bool) -> None:
    """Make Kodi report its screensaver and display sleep."""
    values = {SCREENSAVER: screensaver, DISPLAY_SLEEP: display_sleep}
    mock_kodi.get_infobooleans.side_effect = lambda booleans: {
        name: values[name] for name in booleans
    }


def read_states(hass: HomeAssistant) -> tuple[str, str]:
    """Return the states of the screensaver and the display sleep."""
    return (
        hass.states.get(SCREENSAVER_ID).state,
        hass.states.get(DISPLAY_SLEEP_ID).state,
    )


async def set_hdr_hints(
    hass: HomeAssistant, mock_kodi: MagicMock, hdr_hints: list[str]
) -> None:
    """Make Kodi play a video whose name has the given HDR hints."""
    await set_playing(hass, mock_kodi)
    mock_kodi.get_stream_info.return_value = stream_info("", hdr_hints=hdr_hints)


def read_hdr_hints(hass: HomeAssistant) -> dict[str, str]:
    """Return the states of the HDR hints."""
    return {entity_id: hass.states.get(entity_id).state for entity_id in HDR_HINT_IDS}


async def pass_time(hass: HomeAssistant, interval: timedelta) -> None:
    """Run the timers due within the interval, without moving the clock."""
    async_fire_time_changed(hass, dt_util.utcnow() + interval)
    await hass.async_block_till_done()


async def advance_time(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, interval: timedelta
) -> None:
    """Let the given time pass."""
    freezer.tick(interval)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def screensaver_on(connection: MagicMock) -> None:
    """Let Kodi report that the screensaver started."""
    await connection.server.GUI.OnScreensaverActivated("xbmc", None)


async def screensaver_off(connection: MagicMock) -> None:
    """Let Kodi report that the screensaver ended."""
    await connection.server.GUI.OnScreensaverDeactivated(
        "xbmc", {"shuttingdown": False}
    )


async def display_sleep_on(connection: MagicMock) -> None:
    """Let Kodi report that the display went to sleep."""
    await connection.server.GUI.OnDPMSActivated("xbmc", None)


async def display_sleep_off(connection: MagicMock) -> None:
    """Let Kodi report that the display woke up."""
    await connection.server.GUI.OnDPMSDeactivated("xbmc", None)


async def quit_kodi(connection: MagicMock) -> None:
    """Let Kodi report that it quits."""
    await connection.server.System.OnQuit("xbmc", None)


async def setup_update_script(hass: HomeAssistant) -> None:
    """Set up a script that asks for an update of the screensaver."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "update_screen": {
                    "sequence": [
                        {
                            "action": "homeassistant.update_entity",
                            "target": {"entity_id": SCREENSAVER_ID},
                        }
                    ]
                }
            }
        },
    )


async def update_entity(hass: HomeAssistant, entity_id: str, blocking: bool) -> None:
    """Ask for an update of a binary sensor."""
    assert await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": entity_id}, blocking=blocking
    )


@websocket
@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    "unique_id",
    [pytest.param(UUID, id="unique_id"), pytest.param(None, id="no_unique_id")],
)
async def test_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the registered binary sensors and their states."""
    await setup_integration(hass, mock_config_entry)

    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "can_subscribe",
    [pytest.param(True, id="websocket"), pytest.param(False, id="http")],
)
@pytest.mark.parametrize(
    ("screensaver", "display_sleep", "expected"),
    [
        pytest.param(False, False, (STATE_OFF, STATE_OFF), id="off"),
        pytest.param(True, False, (STATE_ON, STATE_OFF), id="screensaver"),
        pytest.param(False, True, (STATE_OFF, STATE_ON), id="display_sleep"),
        pytest.param(True, True, (STATE_ON, STATE_ON), id="both"),
    ],
)
async def test_read_at_setup(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    screensaver: bool,
    display_sleep: bool,
    expected: tuple[str, str],
) -> None:
    """Test the binary sensors are added with the screen of Kodi, in one request."""
    set_screen(mock_kodi, screensaver, display_sleep)

    await setup_integration(hass, mock_config_entry)

    assert read_states(hass) == expected
    mock_kodi.get_infobooleans.assert_awaited_once_with([SCREENSAVER, DISPLAY_SLEEP])


@websocket
@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        # PyKodi turns the null reply of a Kodi that shuts down into an empty one
        pytest.param({}, (STATE_UNKNOWN, STATE_UNKNOWN), id="empty"),
        pytest.param(
            {SCREENSAVER: True}, (STATE_ON, STATE_UNKNOWN), id="screensaver_only"
        ),
    ],
)
async def test_unknown_without_value(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    reply: dict[str, bool],
    expected: tuple[str, str],
) -> None:
    """Test a value missing from the reply is unknown."""
    mock_kodi.get_infobooleans.side_effect = None
    mock_kodi.get_infobooleans.return_value = reply

    await setup_integration(hass, mock_config_entry)

    assert read_states(hass) == expected


@websocket
@pytest.mark.parametrize(
    ("notification", "initial", "current", "expected", "reads"),
    [
        pytest.param(
            screensaver_on,
            (False, False),
            (True, False),
            (STATE_ON, STATE_OFF),
            1,
            id="screensaver_on",
        ),
        pytest.param(
            screensaver_off,
            (True, True),
            (False, True),
            (STATE_OFF, STATE_ON),
            2,
            id="screensaver_off",
        ),
        pytest.param(
            display_sleep_on,
            (False, False),
            (False, True),
            (STATE_OFF, STATE_ON),
            2,
            id="display_sleep_on",
        ),
        pytest.param(
            display_sleep_off,
            (True, True),
            (True, False),
            (STATE_ON, STATE_OFF),
            1,
            id="display_sleep_off",
        ),
        # Putting the display to sleep when idle ends the screensaver, which
        # Kodi does not report
        pytest.param(
            display_sleep_on,
            (True, False),
            (False, True),
            (STATE_OFF, STATE_ON),
            2,
            id="display_sleep_ends_the_screensaver",
        ),
        # The screensaver stays after a failed unlock
        pytest.param(
            screensaver_off,
            (True, False),
            (True, False),
            (STATE_ON, STATE_OFF),
            2,
            id="screensaver_stays_locked",
        ),
    ],
)
async def test_notification(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: Callable[[MagicMock], Awaitable[None]],
    initial: tuple[bool, bool],
    current: tuple[bool, bool],
    expected: tuple[str, str],
    reads: int,
) -> None:
    """Test a notification sets its binary sensor, and the two that need it a read."""
    set_screen(mock_kodi, *initial)
    await setup_integration(hass, mock_config_entry)
    set_screen(mock_kodi, *current)

    await notification(mock_connection)
    await hass.async_block_till_done()

    assert read_states(hass) == expected
    assert mock_kodi.get_infobooleans.await_count == reads


@websocket
@pytest.mark.parametrize(
    ("notification", "initial", "expected"),
    [
        pytest.param(
            display_sleep_on,
            (False, False),
            (STATE_OFF, STATE_ON),
            id="display_sleep_on",
        ),
        pytest.param(
            screensaver_off, (True, False), (STATE_OFF, STATE_OFF), id="screensaver_off"
        ),
    ],
)
async def test_notification_before_its_read(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: Callable[[MagicMock], Awaitable[None]],
    initial: tuple[bool, bool],
    expected: tuple[str, str],
) -> None:
    """Test a notification that asks for a read sets its binary sensor before the reply."""
    set_screen(mock_kodi, *initial)
    await setup_integration(hass, mock_config_entry)
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(booleans: list[str]) -> dict[str, bool]:
        requested.set()
        await replied.wait()
        return {SCREENSAVER: False, DISPLAY_SLEEP: expected[1] == STATE_ON}

    mock_kodi.get_infobooleans.side_effect = pending_request

    await notification(mock_connection)
    async with asyncio.timeout(5):
        await requested.wait()
    assert read_states(hass) == expected
    replied.set()
    await hass.async_block_till_done()

    assert read_states(hass) == expected


@websocket
async def test_display_wakes_up(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test Kodi waking a display that slept without a screensaver."""
    set_screen(mock_kodi, screensaver=False, display_sleep=True)
    await setup_integration(hass, mock_config_entry)
    set_screen(mock_kodi, screensaver=False, display_sleep=False)

    await display_sleep_off(mock_connection)
    await hass.async_block_till_done()
    assert read_states(hass) == (STATE_OFF, STATE_OFF)
    # Kodi also reports the end of the screensaver it did not show
    await screensaver_off(mock_connection)
    await hass.async_block_till_done()

    assert read_states(hass) == (STATE_OFF, STATE_OFF)
    assert mock_kodi.get_infobooleans.await_count == 2


@websocket
@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({}, id="empty"),
        pytest.param(TransportError("Timed out"), id="failed"),
    ],
)
async def test_notification_without_values(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    reply: dict[str, bool] | Exception,
) -> None:
    """Test a notification sets its binary sensor while the other stays unknown."""
    mock_kodi.get_infobooleans.side_effect = MagicMock(side_effect=[reply])
    await setup_integration(hass, mock_config_entry)

    await screensaver_on(mock_connection)

    assert read_states(hass) == (STATE_ON, STATE_UNKNOWN)


@websocket
async def test_unavailable_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the binary sensors are unavailable while Kodi is off."""
    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError

    await setup_integration(hass, mock_config_entry)
    await screensaver_on(mock_connection)

    assert read_states(hass) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)
    mock_kodi.get_infobooleans.assert_not_awaited()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "can_subscribe",
    [pytest.param(True, id="websocket"), pytest.param(False, id="http")],
)
@pytest.mark.parametrize(
    ("error", "error_text"),
    [
        pytest.param(
            TransportError("Connection lost"), "Connection lost", id="transport"
        ),
        pytest.param(
            kodi_error(-32602, "Invalid params."),
            "Invalid params. (-32602)",
            id="protocol",
        ),
    ],
)
async def test_unavailable_after_failed_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    error_text: str,
) -> None:
    """Test the binary sensors are unavailable when Kodi does not answer."""
    caplog.set_level(logging.DEBUG, logger=COORDINATOR_LOGGER)
    mock_kodi.get_infobooleans.side_effect = error

    await setup_integration(hass, mock_config_entry)

    assert read_states(hass) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)
    records = [record for record in caplog.records if record.name == COORDINATOR_LOGGER]
    assert {record.levelno for record in records} == {logging.DEBUG}
    assert f"Error reading the screen of name: {error_text}" in [
        record.getMessage() for record in records
    ]


@websocket
async def test_unavailable_after_quit(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the binary sensors are unavailable after Kodi quits, also after a notification."""
    await setup_integration(hass, mock_config_entry)

    await quit_kodi(mock_connection)
    await screensaver_on(mock_connection)
    await hass.async_block_till_done()

    assert read_states(hass) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)


@websocket
async def test_refresh_after_reconnect(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the screen is read again once the watchdog reconnects."""
    await setup_integration(hass, mock_config_entry)
    await screensaver_on(mock_connection)
    await quit_kodi(mock_connection)
    await hass.async_block_till_done()
    set_screen(mock_kodi, screensaver=False, display_sleep=True)

    await pass_time(hass, WATCHDOG_INTERVAL)

    assert read_states(hass) == (STATE_OFF, STATE_ON)
    assert mock_kodi.get_infobooleans.await_count == 2


@websocket
@pytest.mark.parametrize(
    ("notification", "expected"),
    [
        pytest.param(screensaver_on, (STATE_ON, STATE_ON), id="screensaver"),
        pytest.param(display_sleep_off, (STATE_OFF, STATE_OFF), id="display_sleep"),
    ],
)
async def test_notification_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: Callable[[MagicMock], Awaitable[None]],
    expected: tuple[str, str],
) -> None:
    """Test a notification during a refresh wins over the reply for its field."""
    await setup_integration(hass, mock_config_entry)
    await quit_kodi(mock_connection)
    await hass.async_block_till_done()
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(booleans: list[str]) -> dict[str, bool]:
        requested.set()
        await replied.wait()
        # Read before the notification, the other binary sensor is still current
        return {SCREENSAVER: False, DISPLAY_SLEEP: True}

    mock_kodi.get_infobooleans.side_effect = pending_request

    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    async with asyncio.timeout(5):
        await requested.wait()
        await notification(mock_connection)
        replied.set()
        await hass.async_block_till_done()

    assert read_states(hass) == expected


@websocket
async def test_quit_during_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the reply of a refresh that started before a quit is dropped."""
    await setup_integration(hass, mock_config_entry)
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(booleans: list[str]) -> dict[str, bool]:
        requested.set()
        await replied.wait()
        return dict.fromkeys(booleans, True)

    mock_kodi.get_infobooleans.side_effect = pending_request

    await update_entity(hass, SCREENSAVER_ID, blocking=False)
    async with asyncio.timeout(5):
        await requested.wait()
        await quit_kodi(mock_connection)
        replied.set()
        await hass.async_block_till_done()

    assert read_states(hass) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)


@websocket
async def test_failed_refresh_after_notification(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test a failed refresh makes both binary sensors unavailable after a notification."""
    mock_kodi.get_infobooleans.side_effect = TransportError("Timed out")
    await setup_integration(hass, mock_config_entry)
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def failing_request(booleans: list[str]) -> dict[str, bool]:
        requested.set()
        await replied.wait()
        raise TransportError("Timed out")

    mock_kodi.get_infobooleans.side_effect = failing_request

    await update_entity(hass, SCREENSAVER_ID, blocking=False)
    async with asyncio.timeout(5):
        await requested.wait()
        await display_sleep_off(mock_connection)
        assert read_states(hass) == (STATE_UNKNOWN, STATE_OFF)
        replied.set()
        await hass.async_block_till_done()

    assert read_states(hass) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)


@websocket
async def test_notification_keeps_a_requested_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a notification does not drop a refresh that waits for the cooldown."""
    await setup_integration(hass, mock_config_entry)
    # This refresh starts the cooldown of the debouncer
    await update_entity(hass, SCREENSAVER_ID, blocking=True)
    set_screen(mock_kodi, screensaver=True, display_sleep=True)
    await update_entity(hass, DISPLAY_SLEEP_ID, blocking=True)

    await screensaver_on(mock_connection)
    assert read_states(hass) == (STATE_ON, STATE_OFF)
    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert read_states(hass) == (STATE_ON, STATE_ON)
    assert mock_kodi.get_infobooleans.await_count == 3


@websocket
async def test_no_read_without_version(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the screen is not read over a connection without the Kodi version."""
    await setup_integration(hass, mock_config_entry)
    await quit_kodi(mock_connection)
    await hass.async_block_till_done()
    mock_kodi.get_application_properties.side_effect = TransportError("Timed out")
    await pass_time(hass, WATCHDOG_INTERVAL)
    assert mock_connection.connected

    await update_entity(hass, SCREENSAVER_ID, blocking=True)

    assert read_states(hass) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)
    mock_kodi.get_infobooleans.assert_awaited_once()


@websocket
@pytest.mark.parametrize(
    ("first_reply", "first_states"),
    [
        pytest.param(
            {SCREENSAVER: True, DISPLAY_SLEEP: False}, (STATE_ON, STATE_OFF), id="read"
        ),
        pytest.param(
            kodi_error(-32602, "Invalid params."),
            (STATE_UNAVAILABLE, STATE_UNAVAILABLE),
            id="failed",
        ),
    ],
)
async def test_request_during_slow_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    first_reply: dict[str, bool] | Exception,
    first_states: tuple[str, str],
) -> None:
    """Test a request during a refresh that outlasts the cooldown is not lost."""
    await setup_integration(hass, mock_config_entry)
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(booleans: list[str]) -> dict[str, bool]:
        set_screen(mock_kodi, screensaver=True, display_sleep=True)
        requested.set()
        await replied.wait()
        return MagicMock(side_effect=[first_reply])()

    mock_kodi.get_infobooleans.side_effect = pending_request

    await update_entity(hass, SCREENSAVER_ID, blocking=False)
    async with asyncio.timeout(5):
        await requested.wait()
    # Returns once the coordinator has the request, the refresh comes later
    await update_entity(hass, DISPLAY_SLEEP_ID, blocking=True)
    # The cooldown ends while the first refresh still waits for Kodi
    freezer.tick(REQUEST_REFRESH_COOLDOWN * 2)
    async_fire_time_changed(hass)
    async with asyncio.timeout(5):
        await asyncio.sleep(0)
        replied.set()
        await hass.async_block_till_done()
    assert read_states(hass) == first_states

    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert read_states(hass) == (STATE_ON, STATE_ON)
    assert mock_kodi.get_infobooleans.await_count == 3

    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert mock_kodi.get_infobooleans.await_count == 3


@websocket
async def test_read_after_notification_during_slow_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the read a notification asks for is not lost during a slow refresh."""
    set_screen(mock_kodi, screensaver=True, display_sleep=False)
    await setup_integration(hass, mock_config_entry)
    requested = asyncio.Event()
    replied = asyncio.Event()

    async def pending_request(booleans: list[str]) -> dict[str, bool]:
        # Kodi puts the display to sleep and ends the screensaver after this read
        set_screen(mock_kodi, screensaver=False, display_sleep=True)
        requested.set()
        await replied.wait()
        return {SCREENSAVER: True, DISPLAY_SLEEP: False}

    mock_kodi.get_infobooleans.side_effect = pending_request

    await update_entity(hass, SCREENSAVER_ID, blocking=False)
    async with asyncio.timeout(5):
        await requested.wait()
    await display_sleep_on(mock_connection)
    # The cooldown ends while the first refresh still waits for Kodi
    freezer.tick(REQUEST_REFRESH_COOLDOWN * 2)
    async_fire_time_changed(hass)
    async with asyncio.timeout(5):
        await asyncio.sleep(0)
        replied.set()
        await hass.async_block_till_done()
    assert read_states(hass) == (STATE_ON, STATE_ON)

    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert read_states(hass) == (STATE_OFF, STATE_ON)
    assert mock_kodi.get_infobooleans.await_count == 3


@websocket
@pytest.mark.parametrize(
    ("notification", "expected"),
    [
        pytest.param(screensaver_on, (STATE_ON, STATE_OFF), id="screensaver_on"),
        pytest.param(display_sleep_on, (STATE_OFF, STATE_ON), id="display_sleep_on"),
    ],
)
async def test_notification_after_cancelled_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    notification: Callable[[MagicMock], Awaitable[None]],
    expected: tuple[str, str],
) -> None:
    """Test a notification makes the binary sensors available after a cancelled refresh."""
    await setup_integration(hass, mock_config_entry)
    await setup_update_script(hass)
    requested = asyncio.Event()

    async def unanswered_request(booleans: list[str]) -> dict[str, bool]:
        requested.set()
        await asyncio.Event().wait()
        raise AssertionError

    mock_kodi.get_infobooleans.side_effect = unanswered_request
    await hass.services.async_call(
        "script", "turn_on", {"entity_id": SCRIPT_ID}, blocking=True
    )
    written: list[str] = []
    hass.bus.async_listen(
        EVENT_STATE_REPORTED,
        callback(lambda event: written.append(event.data["entity_id"])),
        event_filter=callback(lambda event_data: True),
    )
    changed = async_capture_events(hass, EVENT_STATE_CHANGED)
    async with asyncio.timeout(5):
        await requested.wait()
        await hass.services.async_call(
            "script", "turn_off", {"entity_id": SCRIPT_ID}, blocking=True
        )
        await hass.async_block_till_done()
    written.extend(event.data["entity_id"] for event in changed)
    assert not {SCREENSAVER_ID, DISPLAY_SLEEP_ID} & set(written)
    replied = asyncio.Event()

    async def pending_request(booleans: list[str]) -> dict[str, bool]:
        await replied.wait()
        return {
            SCREENSAVER: expected[0] == STATE_ON,
            DISPLAY_SLEEP: expected[1] == STATE_ON,
        }

    mock_kodi.get_infobooleans.side_effect = pending_request

    await notification(mock_connection)

    assert read_states(hass) == expected
    replied.set()
    await hass.async_block_till_done()
    assert read_states(hass) == expected


@websocket
async def test_read_after_cancelled_slow_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a cancelled slow refresh keeps the read a notification asked for."""
    set_screen(mock_kodi, screensaver=True, display_sleep=False)
    await setup_integration(hass, mock_config_entry)
    await setup_update_script(hass)
    requested = asyncio.Event()

    async def unanswered_request(booleans: list[str]) -> dict[str, bool]:
        # Kodi puts the display to sleep and ends the screensaver after this read
        set_screen(mock_kodi, screensaver=False, display_sleep=True)
        requested.set()
        await asyncio.Event().wait()
        raise AssertionError

    mock_kodi.get_infobooleans.side_effect = unanswered_request
    await hass.services.async_call(
        "script", "turn_on", {"entity_id": SCRIPT_ID}, blocking=True
    )
    async with asyncio.timeout(5):
        await requested.wait()
    await display_sleep_on(mock_connection)
    # The cooldown ends while the first refresh still waits for Kodi
    freezer.tick(REQUEST_REFRESH_COOLDOWN * 2)
    async_fire_time_changed(hass)
    async with asyncio.timeout(5):
        await asyncio.sleep(0)
        await hass.services.async_call(
            "script", "turn_off", {"entity_id": SCRIPT_ID}, blocking=True
        )
    await advance_time(hass, freezer, REQUEST_REFRESH_COOLDOWN)

    assert read_states(hass) == (STATE_OFF, STATE_ON)
    assert mock_kodi.get_infobooleans.await_count == 3


@pytest.mark.usefixtures("mock_connection")
@websocket
async def test_no_poll_over_websocket(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the screen is not polled over WebSocket."""
    await setup_integration(hass, mock_config_entry)

    await pass_time(hass, SCAN_INTERVAL)

    mock_kodi.get_infobooleans.assert_awaited_once()


async def test_poll(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the screen is polled without WebSocket."""
    await setup_integration(hass, mock_config_entry)
    assert read_states(hass) == (STATE_OFF, STATE_OFF)

    set_screen(mock_kodi, screensaver=True, display_sleep=False)
    # The coordinator can schedule the poll up to a second early
    await advance_time(hass, freezer, SCAN_INTERVAL - timedelta(seconds=2))
    assert read_states(hass) == (STATE_OFF, STATE_OFF)

    await advance_time(hass, freezer, timedelta(seconds=2))
    assert read_states(hass) == (STATE_ON, STATE_OFF)

    reported: list[str] = []
    hass.bus.async_listen(
        EVENT_STATE_REPORTED,
        callback(lambda event: reported.append(event.data["entity_id"])),
        event_filter=callback(lambda event_data: True),
    )
    changed = async_capture_events(hass, EVENT_STATE_CHANGED)
    await advance_time(hass, freezer, SCAN_INTERVAL)
    # Every poll writes the state of both binary sensors
    assert sorted(reported) == sorted([SCREENSAVER_ID, DISPLAY_SLEEP_ID])
    assert not changed

    mock_kodi.get_infobooleans.side_effect = TransportError("Connection refused")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert read_states(hass) == (STATE_UNAVAILABLE, STATE_UNAVAILABLE)


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_with_the_other_platforms(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the entry sets up the binary sensors on the device of the media player."""
    with patch("custom_components.kodi.PLATFORMS", PLATFORMS):
        await setup_integration(hass, mock_config_entry)

    device_id = entity_registry.async_get("media_player.name").device_id
    assert device_id is not None
    assert {
        entity_registry.async_get(entity_id).device_id
        for entity_id in (SCREENSAVER_ID, DISPLAY_SLEEP_ID, *HDR_HINT_IDS)
    } == {device_id}


@websocket
async def test_no_change_after_unload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the unload ends the subscriptions and the refreshes."""
    subscribe = mock_connection.subscribe.side_effect
    unsubscribes: dict[str, MagicMock] = {}

    def track_subscribe(
        method: str, handler: Callable[[str, Any], Any]
    ) -> Callable[[], None]:
        unsubscribes[method] = MagicMock(side_effect=subscribe(method, handler))
        return unsubscribes[method]

    mock_connection.subscribe.side_effect = track_subscribe
    await setup_integration(hass, mock_config_entry)

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await screensaver_on(mock_connection)
    await hass.async_block_till_done()

    assert hass.states.get(SCREENSAVER_ID).state == STATE_UNAVAILABLE
    mock_kodi.get_infobooleans.assert_awaited_once()
    assert {method: unsub.call_count for method, unsub in unsubscribes.items()} == {
        "GUI.OnScreensaverActivated": 1,
        "GUI.OnScreensaverDeactivated": 1,
        "GUI.OnDPMSActivated": 1,
        "GUI.OnDPMSDeactivated": 1,
        "Player.OnAVStart": 1,
        "Player.OnAVChange": 1,
        "Player.OnStop": 1,
        "System.OnQuit": 1,
        "System.OnRestart": 1,
        "System.OnSleep": 1,
    }


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "can_subscribe",
    [pytest.param(True, id="websocket"), pytest.param(False, id="http")],
)
@pytest.mark.parametrize(
    ("hdr_hints", "on"),
    [
        pytest.param([], (), id="no_hint"),
        pytest.param(["dolbyvision"], (DOLBY_VISION_HINT_ID,), id="dolby_vision"),
        pytest.param(["hdr10plus"], (HDR10_PLUS_HINT_ID,), id="hdr10_plus"),
        pytest.param(["hdr10"], (HDR10_HINT_ID,), id="hdr10"),
        pytest.param(["hlg"], (HLG_HINT_ID,), id="hlg"),
        pytest.param(
            ["dolbyvision", "hdr10plus"],
            (DOLBY_VISION_HINT_ID, HDR10_PLUS_HINT_ID),
            id="two_hints",
        ),
        pytest.param(
            ["dolbyvision", "hdr10plus", "hdr10", "hlg"], HDR_HINT_IDS, id="all_hints"
        ),
    ],
)
async def test_hdr_hints(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    hdr_hints: list[str],
    on: tuple[str, ...],
) -> None:
    """Test every HDR format named by the video turns on its own binary sensor."""
    await set_hdr_hints(hass, mock_kodi, hdr_hints)

    await setup_integration(hass, mock_config_entry)

    assert read_hdr_hints(hass) == dict.fromkeys(HDR_HINT_IDS, STATE_OFF) | (
        dict.fromkeys(on, STATE_ON)
    )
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
async def test_hdr_hints_off_without_video(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    players: list[dict[str, Any]],
) -> None:
    """Test the HDR hints are off while no video plays."""
    mock_kodi.get_players.return_value = players

    await setup_integration(hass, mock_config_entry)

    assert read_hdr_hints(hass) == dict.fromkeys(HDR_HINT_IDS, STATE_OFF)


@websocket
async def test_hdr_hints_follow_the_video(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
    mock_kodi: MagicMock,
) -> None:
    """Test the HDR hints follow the next video, its stop and the quit of Kodi."""
    await set_hdr_hints(hass, mock_kodi, ["dolbyvision"])
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(DOLBY_VISION_HINT_ID).state == STATE_ON

    await set_hdr_hints(hass, mock_kodi, ["hlg"])
    await mock_connection.server.Player.OnAVStart("xbmc", None)
    await pass_time(hass, REQUEST_REFRESH_COOLDOWN)
    assert read_hdr_hints(hass) == {
        DOLBY_VISION_HINT_ID: STATE_OFF,
        HDR10_PLUS_HINT_ID: STATE_OFF,
        HDR10_HINT_ID: STATE_OFF,
        HLG_HINT_ID: STATE_ON,
    }

    await mock_connection.server.Player.OnStop("xbmc", None)
    await hass.async_block_till_done()
    assert read_hdr_hints(hass) == dict.fromkeys(HDR_HINT_IDS, STATE_OFF)

    await quit_kodi(mock_connection)
    await hass.async_block_till_done()
    assert read_hdr_hints(hass) == dict.fromkeys(HDR_HINT_IDS, STATE_UNAVAILABLE)


@pytest.mark.usefixtures("mock_connection")
async def test_hdr_hints_poll(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the HDR hints are polled over HTTP, and unavailable after a failed poll."""
    await set_hdr_hints(hass, mock_kodi, [])
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(HDR10_HINT_ID).state == STATE_OFF

    await set_hdr_hints(hass, mock_kodi, ["hdr10"])
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert hass.states.get(HDR10_HINT_ID).state == STATE_ON

    mock_kodi.get_players.side_effect = TransportError("Connection refused")
    await advance_time(hass, freezer, SCAN_INTERVAL)
    assert read_hdr_hints(hass) == dict.fromkeys(HDR_HINT_IDS, STATE_UNAVAILABLE)


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "can_subscribe",
    [pytest.param(True, id="websocket"), pytest.param(False, id="http")],
)
@pytest.mark.parametrize(
    "order",
    [
        pytest.param(
            [Platform.BINARY_SENSOR, Platform.SENSOR], id="binary_sensor_listed_first"
        ),
        pytest.param(
            [Platform.SENSOR, Platform.BINARY_SENSOR], id="sensor_listed_first"
        ),
    ],
)
async def test_streams_read_once_for_both_platforms(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    order: list[Platform],
) -> None:
    """Test the sensors and the HDR hints are added with the same single read."""
    await set_hdr_hints(hass, mock_kodi, ["hdr10"])
    delay_players(mock_kodi)
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    with patch("custom_components.kodi.PLATFORMS", order):
        await setup_integration(hass, mock_config_entry)

    assert sorted(
        (event.data["entity_id"], event.data["new_state"].state)
        for event in events
        if event.data["entity_id"] in (DYNAMIC_RANGE_ID, HDR10_HINT_ID)
    ) == [(HDR10_HINT_ID, STATE_ON), (DYNAMIC_RANGE_ID, "sdr")]
    mock_kodi.get_players.assert_awaited_once()
    mock_kodi.get_stream_info.assert_awaited_once()


@pytest.mark.usefixtures("mock_connection")
async def test_hdr_hints_without_stream(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the HDR hints need only the name of the video, not its stream."""
    await set_hdr_hints(hass, mock_kodi, ["hdr10"])
    mock_kodi.get_stream_info.return_value["currentvideostream"] = None

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(HDR10_HINT_ID).state == STATE_ON


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("can_subscribe", "request_name", "reply", "added"),
    [
        # Over WebSocket Kodi replies in the order of the requests
        pytest.param(
            True,
            "get_players",
            [],
            (SCREENSAVER_ID, DISPLAY_SLEEP_ID),
            id="streams_websocket",
        ),
        pytest.param(
            False,
            "get_players",
            [],
            (SCREENSAVER_ID, DISPLAY_SLEEP_ID),
            id="streams_http",
        ),
        pytest.param(False, "get_infobooleans", {}, HDR_HINT_IDS, id="screen_http"),
    ],
)
async def test_slow_read_holds_only_its_own_entities(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    request_name: str,
    reply: Any,
    added: tuple[str, ...],
) -> None:
    """Test a slow first read does not delay the entities of the other read."""
    requested = asyncio.Event()
    replied = asyncio.Event()
    written = {entity_id: asyncio.Event() for entity_id in added}

    async def slow_request(*args: Any) -> Any:
        requested.set()
        await replied.wait()
        return reply

    getattr(mock_kodi, request_name).side_effect = slow_request
    async_track_state_change_event(
        hass, added, callback(lambda event: written[event.data["entity_id"]].set())
    )
    setup = hass.async_create_task(setup_integration(hass, mock_config_entry))

    try:
        async with asyncio.timeout(5):
            await requested.wait()
            for entity_written in written.values():
                await entity_written.wait()
    finally:
        # A failed wait must not leave the setup running
        replied.set()
        await setup

    assert {
        hass.states.get(entity_id).state
        for entity_id in (SCREENSAVER_ID, DISPLAY_SLEEP_ID, *HDR_HINT_IDS)
    } <= {STATE_OFF, STATE_UNKNOWN}
