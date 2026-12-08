"""Tests for the Kodi notify platform."""

import logging
import math
from typing import Any
from unittest.mock import AsyncMock, patch

from aiohttp import hdrs, web
from pykodi import ProtocolError, TransportError
import pytest
from pytest_aiohttp import AiohttpRawServer

from custom_components.kodi.const import DOMAIN
from homeassistant.components.notify import DOMAIN as NOTIFY_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component

from .util import login_page_error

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
    assert err.value.__cause__ is None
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
    assert err.value.__cause__ is None
    assert err.value.__suppress_context__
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
    kodi.send_notification.side_effect = ProtocolError(-32602, "Invalid params.", {})
    await setup_notify(hass, kodi)

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            NOTIFY_DOMAIN, "kodi", {"message": "Hello"}, blocking=True
        )

    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "notify_rejected"
    assert err.value.translation_placeholders is None
    assert err.value.__cause__ is None
    assert err.value.__suppress_context__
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
