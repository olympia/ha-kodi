"""The coordinators of the Kodi sensors."""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial
import logging
from typing import Any, override

from pykodi import ProtocolError, TransportError

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .connection import KodiConfigEntry, KodiConnectionManager, _error_text
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=10)
# The default cooldown of 10 s would delay a stream change right after a refresh
REQUEST_REFRESH_COOLDOWN = 1


@dataclass(frozen=True)
class KodiStreamData:
    """The streams Kodi plays."""

    # The stream info of the video player, None when no video plays
    video: dict[str, Any] | None


class KodiStreamCoordinator(DataUpdateCoordinator[KodiStreamData | None]):
    """Read the streams of the video player of Kodi.

    The data is None while Kodi is off or cannot be reached.
    """

    config_entry: KodiConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: KodiConfigEntry,
        manager: KodiConnectionManager,
    ) -> None:
        """Initialize the coordinator."""
        self._manager = manager
        self._start_lock = asyncio.Lock()
        self._started = False
        self._connection = self._manager.connection
        self._kodi = self._manager.kodi
        # Raised when the streams change without a refresh, so the replies of
        # a refresh that started before are dropped
        self._generation = 0
        self._refresh_requested = False
        self._refresh_debouncer: Debouncer[Coroutine[Any, Any, None]] = Debouncer(
            hass, _LOGGER, cooldown=REQUEST_REFRESH_COOLDOWN, immediate=True
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=None if self._connection.can_subscribe else SCAN_INTERVAL,
            request_refresh_debouncer=self._refresh_debouncer,
            always_update=False,
        )

    async def async_start(self) -> None:
        """Start following the streams Kodi plays, once for all platforms."""
        async with self._start_lock:
            if not self._started:
                self._started = True
                await self._async_start()

    async def _async_start(self) -> None:
        if self._connection.can_subscribe:
            for notification, handler in (
                ("Player.OnAVStart", self._async_on_av_change),
                ("Player.OnAVChange", self._async_on_av_change),
                ("Player.OnStop", self._async_on_stop),
            ):
                self.config_entry.async_on_unload(
                    self._connection.subscribe(notification, handler)
                )
            self.config_entry.async_on_unload(
                self._manager.async_add_listener(self._async_connection_changed)
            )
            if self._manager.version is None:
                return

        await self.async_refresh()

    @callback
    def _async_request_refresh(self) -> None:
        self._refresh_requested = True
        self._refresh_debouncer.async_schedule_call()

    @override
    async def async_request_refresh(self) -> None:
        """Request a refresh, also while one runs."""
        self._refresh_requested = True
        await super().async_request_refresh()

    @override
    async def async_shutdown(self) -> None:
        """Stop the coordinator, and drop the replies of a running refresh."""
        self._generation += 1
        await super().async_shutdown()

    @callback
    def _async_on_av_change(self, sender: str, data: Any) -> None:
        self._async_request_refresh()

    @callback
    def _async_on_stop(self, sender: str, data: Any) -> None:
        # The sensors stay unavailable while Kodi is off
        if self._manager.version is None:
            return
        self._generation += 1
        self.async_set_updated_data(KodiStreamData(None))

    @callback
    def _async_connection_changed(self) -> None:
        if self._manager.version is not None:
            self._async_request_refresh()
            return
        self._generation += 1
        self.async_set_updated_data(None)

    @override
    async def _async_update_data(self) -> KodiStreamData | None:
        """Read the streams of the video player."""
        self._refresh_requested = False
        generation = self._generation
        try:
            data = await self._async_read_streams(generation)
        except (TransportError, ProtocolError) as error:
            # The watchdog and the poll of the media player log an unavailable Kodi
            _LOGGER.debug(
                "Error reading the streams of %s: %s",
                self.config_entry.title,
                _error_text(error),
            )
            data = None

        # The debouncer drops a request during a refresh that outlasts its cooldown
        if self._refresh_requested:
            self._refresh_debouncer.async_schedule_call()
        if generation != self._generation:
            return self.data
        return data

    async def _async_read_streams(self, generation: int) -> KodiStreamData | None:
        players = await self._kodi.get_players()
        # The reply is dropped, so the stream info is not worth a request
        if generation != self._generation:
            return None
        for player in players:
            if player["type"] == "video":
                return KodiStreamData(await self._kodi.get_stream_info(player))
        return KodiStreamData(None)


SCREENSAVER = "System.ScreenSaverActive"
DISPLAY_SLEEP = "System.DPMSActive"


@dataclass(frozen=True)
class KodiScreenData:
    """The screensaver and the display sleep of Kodi, None when not known."""

    screensaver: bool | None
    display_sleep: bool | None


class KodiScreenCoordinator(DataUpdateCoordinator[KodiScreenData | None]):
    """Follow the screensaver and the display sleep of Kodi.

    The data is None while Kodi is off or cannot be reached.
    """

    config_entry: KodiConfigEntry

    def __init__(self, hass: HomeAssistant, config_entry: KodiConfigEntry) -> None:
        """Initialize the coordinator."""
        self._manager = config_entry.runtime_data.manager
        self._connection = self._manager.connection
        self._kodi = self._manager.kodi
        # Raised when the connection is lost, so the reply of a running
        # refresh is dropped
        self._generation = 0
        # The fields notifications set since the start of the last refresh
        self._notified: set[str] = set()
        self._refresh_requested = False
        self._refresh_debouncer: Debouncer[Coroutine[Any, Any, None]] = Debouncer(
            hass, _LOGGER, cooldown=REQUEST_REFRESH_COOLDOWN, immediate=True
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=None if self._connection.can_subscribe else SCAN_INTERVAL,
            request_refresh_debouncer=self._refresh_debouncer,
        )

    async def async_start(self) -> None:
        """Start following the screensaver and the display sleep."""
        if self._connection.can_subscribe:
            for notification, change, read in (
                ("GUI.OnScreensaverActivated", {"screensaver": True}, False),
                # Kodi also sends it when the screensaver stays after a failed unlock
                ("GUI.OnScreensaverDeactivated", {"screensaver": False}, True),
                # Putting the display to sleep when idle also ends the screensaver,
                # without a notification
                ("GUI.OnDPMSActivated", {"display_sleep": True}, True),
                ("GUI.OnDPMSDeactivated", {"display_sleep": False}, False),
            ):
                self.config_entry.async_on_unload(
                    self._connection.subscribe(
                        notification, partial(self._async_on_change, change, read)
                    )
                )
            self.config_entry.async_on_unload(
                self._manager.async_add_listener(self._async_connection_changed)
            )
            if self._manager.version is None:
                return

        await self.async_refresh()

    @override
    async def async_request_refresh(self) -> None:
        """Request a refresh, also while one runs."""
        self._refresh_requested = True
        await super().async_request_refresh()

    @callback
    def _async_on_change(
        self, change: dict[str, bool], read: bool, sender: str, data: Any
    ) -> None:
        # The binary sensors stay unavailable while Kodi is off
        if self._manager.version is None:
            return
        self._notified.update(change)
        # async_set_updated_data would cancel a requested refresh
        self.data = replace(self.data or KodiScreenData(None, None), **change)
        # A cancelled refresh leaves it False
        self.last_update_success = True
        self.async_update_listeners()
        if read:
            self._refresh_requested = True
            self._refresh_debouncer.async_schedule_call()

    @callback
    def _async_connection_changed(self) -> None:
        if self._manager.version is not None:
            self._refresh_debouncer.async_schedule_call()
            return
        self._generation += 1
        self.async_set_updated_data(None)

    @override
    async def _async_update_data(self) -> KodiScreenData | None:
        """Read the screensaver and the display sleep."""
        self._refresh_requested = False
        self._notified.clear()
        if self._connection.can_subscribe and self._manager.version is None:
            return None
        generation = self._generation
        try:
            booleans = await self._kodi.get_infobooleans([SCREENSAVER, DISPLAY_SLEEP])
        except (TransportError, ProtocolError) as error:
            # The watchdog and the poll of the media player log an unavailable Kodi
            _LOGGER.debug(
                "Error reading the screen of %s: %s",
                self.config_entry.title,
                _error_text(error),
            )
            booleans = None
        finally:
            # The debouncer drops a request during a refresh that outlasts its
            # cooldown, also when the refresh is cancelled
            if self._refresh_requested:
                self._refresh_debouncer.async_schedule_call()

        if generation != self._generation:
            return self.data
        if booleans is None:
            return None
        # A notification during the request is at least as new as the reply
        return replace(
            KodiScreenData(booleans.get(SCREENSAVER), booleans.get(DISPLAY_SLEEP)),
            **{field: getattr(self.data, field) for field in self._notified},
        )
