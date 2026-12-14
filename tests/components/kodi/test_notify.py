"""Tests for the Kodi notify platform."""

from collections.abc import Callable, Generator
from datetime import timedelta
import logging
import math
import traceback
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import hdrs, web
from freezegun.api import FrozenDateTimeFactory
import probatio
from pykodi import CannotConnectError, TransportError
import pytest
from pytest_aiohttp import AiohttpRawServer
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    async_fire_time_changed,
    mock_config_flow,
    mock_integration,
    mock_platform,
    setup_test_component_platform,
    snapshot_platform,
)
from syrupy.assertion import SnapshotAssertion

from custom_components.kodi import PLATFORMS
from custom_components.kodi.connection import KodiConnectionManager
from custom_components.kodi.const import DOMAIN
from homeassistant.components.notify import (
    DOMAIN as NOTIFY_DOMAIN,
    NotifyEntity,
    NotifyService,
    NotifyServiceArgument,
)
from homeassistant.config_entries import ConfigEntry, ConfigFlow
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import WATCHDOG_INTERVAL, setup_integration, websocket
from .util import UUID, kodi_error, login_page_error

ENTITY_ID = "notify.name"
MEDIA_PLAYER_ID = "media_player.name"


@pytest.fixture(autouse=True)
def platforms() -> Generator[None]:
    """Set up only the notify platform of the config entry."""
    with patch("custom_components.kodi.PLATFORMS", [Platform.NOTIFY]):
        yield


async def send_message(hass: HomeAssistant, **data: str) -> None:
    """Send a message with the notify entity of Kodi."""
    await hass.services.async_call(
        NOTIFY_DOMAIN,
        NotifyService.SEND_MESSAGE,
        {ATTR_ENTITY_ID: ENTITY_ID, NotifyServiceArgument.MESSAGE: "Hello", **data},
        blocking=True,
    )


NOTIFY_CONFIG = {
    NOTIFY_DOMAIN: {
        "platform": "kodi",
        "name": "kodi",
        "host": "1.1.1.1",
        "port": 8080,
    }
}


async def setup_notify(hass: HomeAssistant, kodi: AsyncMock) -> None:
    """Set up the Kodi notify platform with a mocked Kodi."""
    with patch("custom_components.kodi.notify.Kodi", return_value=kodi):
        assert await async_setup_component(hass, NOTIFY_DOMAIN, NOTIFY_CONFIG)
        await hass.async_block_till_done()


async def test_send_message(hass: HomeAssistant) -> None:
    """Test sending a notification to Kodi."""
    kodi = AsyncMock()
    await setup_notify(hass, kodi)

    await hass.services.async_call(
        NOTIFY_DOMAIN, "kodi", {"message": "Hello", "title": "Test"}, blocking=True
    )

    kodi.send_notification.assert_awaited_once_with("Test", "Hello", "info", 10000)


@pytest.mark.usefixtures("socket_enabled")
async def test_send_message_with_login_outside_latin1(
    hass: HomeAssistant, aiohttp_raw_server: AiohttpRawServer
) -> None:
    """Test the login goes to Kodi encoded as UTF-8."""
    authorizations: list[str | None] = []

    async def handle(request: web.BaseRequest) -> web.Response:
        authorizations.append(request.headers.get(hdrs.AUTHORIZATION))
        body = await request.json()
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": "OK"})

    server = await aiohttp_raw_server(handle)
    # Latin-1 has no "ő"
    config = {
        NOTIFY_DOMAIN: NOTIFY_CONFIG[NOTIFY_DOMAIN]
        | {
            "host": "127.0.0.1",
            "port": server.port,
            "username": "kodi",
            "password": "őszibarack",
        }
    }
    assert await async_setup_component(hass, NOTIFY_DOMAIN, config)
    await hass.async_block_till_done()

    await hass.services.async_call(
        NOTIFY_DOMAIN, "kodi", {"message": "Hello"}, blocking=True
    )

    assert authorizations == ["Basic a29kaTrFkXN6aWJhcmFjaw=="]


@pytest.mark.usefixtures("socket_enabled")
async def test_send_message_to_a_page_that_is_not_json(
    hass: HomeAssistant,
    aiohttp_raw_server: AiohttpRawServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a login page answering for Kodi gives a translated error."""
    caplog.set_level(logging.DEBUG)

    async def handle(request: web.BaseRequest) -> web.Response:
        return web.Response(text="<html>Login</html>", content_type="text/html")

    server = await aiohttp_raw_server(handle)
    config = {
        NOTIFY_DOMAIN: NOTIFY_CONFIG[NOTIFY_DOMAIN]
        | {
            "host": "127.0.0.1",
            "port": server.port,
            "username": "kodi",
            "password": "secret",
        }
    }
    assert await async_setup_component(hass, NOTIFY_DOMAIN, config)
    await hass.async_block_till_done()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            NOTIFY_DOMAIN, "kodi", {"message": "Hello"}, blocking=True
        )

    assert err.value.translation_key == "notify_failed"
    assert isinstance(err.value.__cause__, TransportError)
    traceback_text = "".join(traceback.format_exception(err.value))
    assert "Cannot deserialize response body" in traceback_text
    assert "a29kaTpzZWNyZXQ=" not in traceback_text
    assert "a29kaTpzZWNyZXQ=" not in caplog.text


@pytest.mark.parametrize(
    ("displaytime", "sent"),
    [
        pytest.param(1500, 1500, id="minimum"),
        pytest.param("5000", 5000, id="text"),
        pytest.param(2500.9, 2500, id="fraction"),
    ],
)
async def test_send_message_with_displaytime(
    hass: HomeAssistant, displaytime: Any, sent: int
) -> None:
    """Test the display time goes to Kodi as a whole number of milliseconds."""
    kodi = AsyncMock()
    await setup_notify(hass, kodi)

    await hass.services.async_call(
        NOTIFY_DOMAIN,
        "kodi",
        {"message": "Hello", "data": {"displaytime": displaytime, "icon": "warning"}},
        blocking=True,
    )

    kodi.send_notification.assert_awaited_once_with(
        "Home Assistant", "Hello", "warning", sent
    )
    assert type(kodi.send_notification.call_args.args[3]) is int


@pytest.mark.parametrize(
    "displaytime",
    [
        pytest.param(1499, id="below_minimum"),
        pytest.param("5", id="text_below_minimum"),
        pytest.param("abc", id="word"),
        pytest.param("5000.5", id="text_fraction"),
        pytest.param(None, id="none"),
        pytest.param(math.inf, id="infinite"),
        pytest.param([5000], id="list"),
    ],
)
async def test_send_message_with_invalid_displaytime(
    hass: HomeAssistant, displaytime: Any
) -> None:
    """Test a display time Kodi would reject is refused before sending."""
    kodi = AsyncMock()
    await setup_notify(hass, kodi)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            NOTIFY_DOMAIN,
            "kodi",
            {"message": "Hello", "data": {"displaytime": displaytime}},
            blocking=True,
        )

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "invalid_displaytime"
    assert err.value.translation_placeholders == {"displaytime": str(displaytime)}
    kodi.send_notification.assert_not_called()


async def test_send_message_transport_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an unreachable Kodi raises an error and logs its reason."""
    caplog.set_level(logging.DEBUG)
    kodi = AsyncMock()
    kodi.send_notification.side_effect = TransportError("Unable to connect")
    await setup_notify(hass, kodi)

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            NOTIFY_DOMAIN, "kodi", {"message": "Hello"}, blocking=True
        )

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "notify_failed"
    assert err.value.translation_placeholders is None
    assert err.value.__cause__ is kodi.send_notification.side_effect
    assert [
        (record.name, record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "custom_components.kodi.notify"
    ] == [
        (
            "custom_components.kodi.notify",
            logging.DEBUG,
            "Sending the notification to Kodi failed: Unable to connect",
        )
    ]


async def test_send_message_rejected(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an error reply of Kodi raises an error and logs its reason."""
    kodi = AsyncMock()
    kodi.send_notification.side_effect = kodi_error(-32602, "Invalid params.")
    await setup_notify(hass, kodi)

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            NOTIFY_DOMAIN, "kodi", {"message": "Hello"}, blocking=True
        )

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "notify_rejected"
    assert err.value.translation_placeholders is None
    assert err.value.__cause__ is kodi.send_notification.side_effect
    assert [
        (record.name, record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "custom_components.kodi.notify"
    ] == [
        (
            "custom_components.kodi.notify",
            logging.DEBUG,
            "Kodi rejected the notification: Invalid params. (-32602)",
        )
    ]


async def test_background_notify_error_keeps_the_credentials_out_of_the_log(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the logged error of a notification sent in the background leaves out the login."""
    caplog.set_level(logging.DEBUG)
    kodi = AsyncMock()
    kodi.send_notification.side_effect = login_page_error()
    await setup_notify(hass, kodi)

    await hass.services.async_call(NOTIFY_DOMAIN, "kodi", {"message": "Hello"})
    await hass.async_block_till_done()

    assert [
        str(record.exc_info[1])
        for record in caplog.records
        if record.name == "homeassistant.core" and record.exc_info
    ] == ["Unable to send the notification to Kodi. Is Kodi online?"]
    assert [
        (record.name, record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "custom_components.kodi.notify"
    ] == [
        (
            "custom_components.kodi.notify",
            logging.DEBUG,
            "Sending the notification to Kodi failed: 200, message='Attempt to "
            "decode JSON with unexpected mimetype: text/html', "
            "url='http://1.1.1.1:8080/jsonrpc'",
        )
    ]
    assert "dXNlcjpwYXNz" not in caplog.text


async def test_host_with_a_scheme(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a host given with http:// is used without it and logs a warning."""
    config = {NOTIFY_DOMAIN: {**NOTIFY_CONFIG[NOTIFY_DOMAIN], "host": "http://1.1.1.1"}}

    with patch(
        "custom_components.kodi.notify.get_kodi_connection"
    ) as mock_get_connection:
        assert await async_setup_component(hass, NOTIFY_DOMAIN, config)
        await hass.async_block_till_done()

    mock_get_connection.assert_called_once_with(
        "1.1.1.1",
        8080,
        None,
        None,
        None,
        False,
        timeout=5,
        session=async_get_clientsession(hass),
    )
    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "custom_components.kodi.notify"
    ] == [
        (
            logging.WARNING,
            "Kodi host name should no longer contain http:// See updated "
            "definitions here: https://www.home-assistant.io/integrations/kodi/",
        )
    ]


async def test_connection_settings(hass: HomeAssistant) -> None:
    """Test the notify platform connects with the settings of its configuration."""
    config = {
        "host": "fd00::1",
        "proxy_ssl": True,
        "username": "kodi",
        "password": "pass",
    }
    with patch(
        "custom_components.kodi.notify.get_kodi_connection"
    ) as mock_get_connection:
        assert await async_setup_component(
            hass,
            NOTIFY_DOMAIN,
            {NOTIFY_DOMAIN: NOTIFY_CONFIG[NOTIFY_DOMAIN] | config},
        )
        await hass.async_block_till_done()

    mock_get_connection.assert_called_once_with(
        "fd00::1",
        8080,
        None,
        "kodi",
        "pass",
        True,
        timeout=5,
        session=async_get_clientsession(hass),
    )


@pytest.mark.usefixtures("mock_connection", "mock_kodi")
@pytest.mark.parametrize(
    "unique_id",
    [pytest.param(UUID, id="unique_id"), pytest.param(None, id="no_unique_id")],
)
async def test_entity(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test the registered notify entity and its state."""
    await setup_integration(hass, mock_config_entry)

    await snapshot_platform(hass, entity_registry, snapshot, mock_config_entry.entry_id)


@pytest.mark.usefixtures("mock_connection", "freezer")
@pytest.mark.parametrize(
    ("data", "expected_title"),
    [
        pytest.param({NotifyServiceArgument.TITLE: "Test"}, "Test", id="title"),
        pytest.param({}, "Home Assistant", id="no_title"),
        pytest.param({NotifyServiceArgument.TITLE: ""}, "", id="empty_title"),
    ],
)
async def test_entity_send_message(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    data: dict[str, str],
    expected_title: str,
) -> None:
    """Test the notify entity shows the message on Kodi."""
    await setup_integration(hass, mock_config_entry)

    await send_message(hass, **data)

    mock_kodi.send_notification.assert_awaited_once_with(
        expected_title, "Hello", "info", 10000
    )
    assert hass.states.get(ENTITY_ID).state == dt_util.utcnow().isoformat()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(
            TransportError("Unable to connect"), "notify_failed", id="transport"
        ),
        pytest.param(
            kodi_error(-32602, "Invalid params."),
            "notify_rejected",
            id="protocol",
        ),
    ],
)
async def test_entity_send_message_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    error: Exception,
    translation_key: str,
) -> None:
    """Test an error of Kodi raises a translated error and records no notification."""
    mock_kodi.send_notification.side_effect = error
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(HomeAssistantError) as err:
        await send_message(hass)

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == translation_key
    assert err.value.__cause__ is error
    assert hass.states.get(ENTITY_ID).state == STATE_UNKNOWN


async def send_notification(hass: HomeAssistant, **data: Any) -> None:
    """Send a message with the send_message action of Kodi."""
    await hass.services.async_call(
        DOMAIN,
        "send_message",
        {ATTR_ENTITY_ID: ENTITY_ID, NotifyServiceArgument.MESSAGE: "Hello", **data},
        blocking=True,
    )


@pytest.mark.usefixtures("mock_connection", "freezer")
@pytest.mark.parametrize(
    ("data", "sent"),
    [
        pytest.param({}, ("Home Assistant", "info", 10000), id="defaults"),
        pytest.param(
            {
                NotifyServiceArgument.TITLE: "Doorbell",
                "icon": "warning",
                "duration": {"seconds": 3},
            },
            ("Doorbell", "warning", 3000),
            id="all_fields",
        ),
        pytest.param(
            {"icon": "special://home/media/bell.png"},
            ("Home Assistant", "special://home/media/bell.png", 10000),
            id="image_path",
        ),
        pytest.param(
            {"duration": "00:00:01.5"}, ("Home Assistant", "info", 1500), id="minimum"
        ),
        pytest.param(
            {"duration": {"milliseconds": 2500.7}},
            ("Home Assistant", "info", 2500),
            id="fraction_of_a_millisecond",
        ),
    ],
)
async def test_entity_send_notification(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    data: dict[str, Any],
    sent: tuple[str, str, int],
) -> None:
    """Test the send_message action of Kodi shows the message with its options."""
    await setup_integration(hass, mock_config_entry)

    await send_notification(hass, **data)

    title, icon, displaytime = sent
    mock_kodi.send_notification.assert_awaited_once_with(
        title, "Hello", icon, displaytime
    )
    assert type(mock_kodi.send_notification.call_args.args[3]) is int
    assert hass.states.get(ENTITY_ID).state == dt_util.utcnow().isoformat()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "milliseconds",
    [pytest.param(1499, id="whole"), pytest.param(1499.999, id="fraction")],
)
async def test_entity_send_notification_with_a_short_duration(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    milliseconds: float,
) -> None:
    """Test a display time Kodi would reject is refused before sending."""
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(ServiceValidationError) as err:
        await send_notification(hass, duration={"milliseconds": milliseconds})

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "invalid_displaytime"
    assert err.value.translation_placeholders == {"displaytime": "1499"}
    mock_kodi.send_notification.assert_not_called()
    assert hass.states.get(ENTITY_ID).state == STATE_UNKNOWN


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    "data",
    [
        pytest.param({ATTR_ENTITY_ID: ENTITY_ID}, id="no_message"),
        pytest.param(
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                NotifyServiceArgument.MESSAGE: "Hello",
                "duration": {"seconds": -2},
            },
            id="negative_duration",
        ),
        pytest.param(
            {ATTR_ENTITY_ID: ENTITY_ID, NotifyServiceArgument.MESSAGE: ["Hello"]},
            id="message_list",
        ),
        pytest.param(
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                NotifyServiceArgument.MESSAGE: "Hello",
                NotifyServiceArgument.TITLE: ["Doorbell"],
            },
            id="title_list",
        ),
        pytest.param(
            {
                ATTR_ENTITY_ID: ENTITY_ID,
                NotifyServiceArgument.MESSAGE: "Hello",
                "icon": ["info"],
            },
            id="icon_list",
        ),
    ],
)
async def test_send_notification_invalid_input(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    data: dict[str, Any],
) -> None:
    """Test the schema of the send_message action refuses invalid input."""
    await setup_integration(hass, mock_config_entry)

    with pytest.raises(probatio.Invalid):
        await hass.services.async_call(DOMAIN, "send_message", data, blocking=True)

    mock_kodi.send_notification.assert_not_called()


@pytest.mark.usefixtures("mock_connection")
@pytest.mark.parametrize(
    ("error", "translation_key"),
    [
        pytest.param(
            TransportError("Unable to connect"), "notify_failed", id="transport"
        ),
        pytest.param(
            kodi_error(-32602, "Invalid params."),
            "notify_rejected",
            id="protocol",
        ),
    ],
)
async def test_entity_send_notification_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
    freezer: FrozenDateTimeFactory,
    error: Exception,
    translation_key: str,
) -> None:
    """Test an error of Kodi raises a translated error and keeps the last send."""
    await setup_integration(hass, mock_config_entry)
    await send_notification(hass)
    sent = hass.states.get(ENTITY_ID).state
    freezer.tick(timedelta(minutes=1))
    mock_kodi.send_notification.side_effect = error

    with pytest.raises(HomeAssistantError) as err:
        await send_notification(hass)

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == translation_key
    assert err.value.__cause__ is error
    assert hass.states.get(ENTITY_ID).state == sent


class OtherNotifyEntity(NotifyEntity):
    """A notify entity of another integration."""

    _attr_name = "Other"
    _attr_unique_id = "other"

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        """Send nothing."""


@pytest.mark.usefixtures("mock_connection")
async def test_send_notification_targets_only_kodi(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the send_message action of Kodi leaves other notify entities alone."""
    await setup_integration(hass, mock_config_entry)

    async def setup_other_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.NOTIFY])

    mock_integration(hass, MockModule("test", async_setup_entry=setup_other_entry))
    mock_platform(hass, "test.config_flow")
    setup_test_component_platform(
        hass, NOTIFY_DOMAIN, [OtherNotifyEntity()], from_config_entry=True
    )
    other_entry = MockConfigEntry(domain="test")
    other_entry.add_to_hass(hass)
    with mock_config_flow("test", ConfigFlow):
        assert await hass.config_entries.async_setup(other_entry.entry_id)

    await hass.services.async_call(
        DOMAIN,
        "send_message",
        {ATTR_ENTITY_ID: "all", NotifyServiceArgument.MESSAGE: "Hello"},
        blocking=True,
    )

    mock_kodi.send_notification.assert_awaited_once_with(
        "Home Assistant", "Hello", "info", 10000
    )
    assert hass.states.get("notify.other").state == STATE_UNKNOWN
    assert hass.states.get(ENTITY_ID).state != STATE_UNKNOWN


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_entity_unavailable_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
) -> None:
    """Test the notify entity is unavailable while Kodi is off over WebSocket."""
    mock_connection.connected = False
    mock_connection.connect.side_effect = CannotConnectError

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE


@websocket
@pytest.mark.usefixtures("mock_kodi")
async def test_entity_follows_the_connection(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_connection: MagicMock,
) -> None:
    """Test the notify entity is unavailable after Kodi quits, until it is back."""
    await setup_integration(hass, mock_config_entry)
    assert hass.states.get(ENTITY_ID).state == STATE_UNKNOWN

    await mock_connection.server.System.OnQuit("xbmc", None)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    async_fire_time_changed(hass, dt_util.utcnow() + WATCHDOG_INTERVAL)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNKNOWN


@pytest.mark.usefixtures("mock_connection")
async def test_entity_available_over_http_while_kodi_is_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the notify entity stays available over HTTP, and sending fails."""
    mock_kodi.get_application_properties.side_effect = TransportError(
        "Unable to connect"
    )
    mock_kodi.send_notification.side_effect = TransportError("Unable to connect")

    await setup_integration(hass, mock_config_entry)

    assert hass.states.get(ENTITY_ID).state == STATE_UNKNOWN
    with pytest.raises(HomeAssistantError) as err:
        await send_message(hass)
    assert err.value.translation_key == "notify_failed"


@pytest.mark.usefixtures("mock_connection")
async def test_entity_with_the_other_platforms(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_config_entry: MockConfigEntry,
    mock_kodi: MagicMock,
) -> None:
    """Test the entry sets up the notify entity on the device of the media player."""
    with patch("custom_components.kodi.PLATFORMS", PLATFORMS):
        await setup_integration(hass, mock_config_entry)

    notify_entry = entity_registry.async_get(ENTITY_ID)
    assert notify_entry is not None
    assert notify_entry.device_id is not None
    assert (
        notify_entry.device_id == entity_registry.async_get(MEDIA_PLAYER_ID).device_id
    )
    await send_message(hass)
    mock_kodi.send_notification.assert_awaited_once_with(
        "Home Assistant", "Hello", "info", 10000
    )


@websocket
@pytest.mark.usefixtures("mock_connection", "mock_kodi")
async def test_entity_stops_following_the_connection_after_unload(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Test the unload removes the listener of the entity from the manager."""
    add_listener = KodiConnectionManager.async_add_listener
    removers: list[MagicMock] = []

    def track_listener(
        manager: KodiConnectionManager, listener: Callable[[], None]
    ) -> MagicMock:
        removers.append(MagicMock(side_effect=add_listener(manager, listener)))
        return removers[-1]

    with patch.object(
        KodiConnectionManager,
        "async_add_listener",
        autospec=True,
        side_effect=track_listener,
    ):
        await setup_integration(hass, mock_config_entry)
    assert len(removers) == 1

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)

    removers[0].assert_called_once_with()
