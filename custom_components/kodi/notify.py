"""Kodi notifications."""

import logging
from typing import Any, override

from pykodi import Kodi, ProtocolError, TransportError, get_kodi_connection

from homeassistant.components.notify import (
    ATTR_TITLE_DEFAULT,
    DOMAIN as NOTIFY_DOMAIN,
    BaseNotificationService,
    NotifyEntity,
    NotifyEntityFeature,
    NotifyServiceArgument,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_PROXY_SSL,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util import slugify

from .connection import KodiConfigEntry, _error_text
from .const import DEFAULT_NOTIFY_DISPLAYTIME, DEFAULT_NOTIFY_ICON, DOMAIN
from .entity import kodi_device_info
from .issue import YAML_NOTIFY_SCHEMA, async_get_entry_yaml_notify_configs

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

DEFAULT_TIMEOUT = 5
# The JSON-RPC schema of GUI.ShowNotification rejects a shorter display time
MIN_DISPLAYTIME = 1500

PLATFORM_SCHEMA = YAML_NOTIFY_SCHEMA

ATTR_DISPLAYTIME = "displaytime"
ATTR_ICON = "icon"


def _displaytime(value: Any) -> int:
    """Return the display time in milliseconds, or raise if Kodi would reject it."""
    try:
        displaytime = int(value)
    except TypeError, ValueError, OverflowError:
        displaytime = None
    if displaytime is None or displaytime < MIN_DISPLAYTIME:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_displaytime",
            translation_placeholders={"displaytime": str(value)},
        )
    return displaytime


async def _async_send(
    kodi: Kodi, title: str, message: str, icon: str, displaytime: int
) -> None:
    """Show the notification on Kodi."""
    try:
        await kodi.send_notification(title, message, icon, displaytime)
    except TransportError as err:
        _LOGGER.debug("Sending the notification to Kodi failed: %s", _error_text(err))
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="notify_failed",
        ) from err
    except ProtocolError as err:
        _LOGGER.debug("Kodi rejected the notification: %s", _error_text(err))
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="notify_rejected",
        ) from err


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: KodiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Kodi notify entity."""
    yaml_configs = async_get_entry_yaml_notify_configs(hass, config_entry)
    # A new entity gets its entity ID from the name of the first YAML platform, an
    # existing one keeps it. Without that name the ID is the one it gets without YAML.
    if yaml_configs and yaml_configs[0].name:
        er.async_get(hass).async_get_or_create(
            NOTIFY_DOMAIN,
            DOMAIN,
            config_entry.unique_id or config_entry.entry_id,
            config_entry=config_entry,
            suggested_object_id=slugify(yaml_configs[0].name),
        )

    async_add_entities([KodiNotifyEntity(config_entry)])


class KodiNotifyEntity(NotifyEntity):
    """Show notifications on Kodi."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = NotifyEntityFeature.TITLE

    def __init__(self, config_entry: KodiConfigEntry) -> None:
        """Initialize the entity."""
        self._manager = config_entry.runtime_data.manager
        self._attr_unique_id = config_entry.unique_id or config_entry.entry_id
        self._attr_device_info = kodi_device_info(config_entry)

    @property
    @override
    def available(self) -> bool:
        """Return if Kodi can be reached over WebSocket, always over HTTP."""
        return (
            not self._manager.connection.can_subscribe
            or self._manager.version is not None
        )

    @override
    async def async_added_to_hass(self) -> None:
        """Follow the connection to Kodi over WebSocket."""
        await super().async_added_to_hass()
        if self._manager.connection.can_subscribe:
            self.async_on_remove(
                self._manager.async_add_listener(self.async_write_ha_state)
            )

    @override
    async def async_send_message(self, message: str, title: str | None = None) -> None:
        """Show the notification on Kodi."""
        await _async_send(
            self._manager.kodi,
            ATTR_TITLE_DEFAULT if title is None else title,
            message,
            DEFAULT_NOTIFY_ICON,
            DEFAULT_NOTIFY_DISPLAYTIME,
        )

    async def async_send_notification(
        self,
        message: str,
        icon: str,
        displaytime: int,
        title: str = ATTR_TITLE_DEFAULT,
    ) -> None:
        """Show the notification on Kodi with an icon and a display time."""
        await _async_send(self._manager.kodi, title, message, icon, displaytime)
        self._async_record_notification()


async def async_get_service(
    hass: HomeAssistant,
    config: ConfigType,
    discovery_info: DiscoveryInfoType | None = None,
) -> KodiNotificationService:
    """Return the notify service."""
    username: str | None = config.get(CONF_USERNAME)
    password: str | None = config.get(CONF_PASSWORD)

    host: str = config[CONF_HOST]
    port: int = config[CONF_PORT]
    encryption: bool = config[CONF_PROXY_SSL]

    if host.startswith(("http://", "https://")):
        host = host[host.index("://") + 3 :]
        _LOGGER.warning(
            "Kodi host name should no longer contain http:// See updated "
            "definitions here: "
            "https://www.home-assistant.io/integrations/kodi/"
        )

    connection = get_kodi_connection(
        host,
        port,
        None,
        username,
        password,
        encryption,
        timeout=DEFAULT_TIMEOUT,
        session=async_get_clientsession(hass),
    )
    return KodiNotificationService(Kodi(connection))


class KodiNotificationService(BaseNotificationService):
    """Implement the notification service for Kodi."""

    def __init__(self, kodi: Kodi) -> None:
        """Initialize the service."""
        self._kodi = kodi

    @override
    async def async_send_message(self, message: str = "", **kwargs: Any) -> None:
        """Send a message to Kodi."""
        data = kwargs.get(NotifyServiceArgument.DATA) or {}

        displaytime = _displaytime(
            data.get(ATTR_DISPLAYTIME, DEFAULT_NOTIFY_DISPLAYTIME)
        )
        icon = data.get(ATTR_ICON, DEFAULT_NOTIFY_ICON)
        title = kwargs.get(NotifyServiceArgument.TITLE, ATTR_TITLE_DEFAULT)
        await _async_send(self._kodi, title, message, icon, displaytime)
