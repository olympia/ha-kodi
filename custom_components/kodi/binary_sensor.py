"""Binary sensors of the screen and the video of Kodi."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, override

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .connection import KodiConfigEntry
from .coordinator import (
    KodiScreenCoordinator,
    KodiScreenData,
    KodiStreamCoordinator,
    KodiStreamData,
)
from .entity import KodiCoordinatorEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class KodiBinarySensorEntityDescription[_DataT](BinarySensorEntityDescription):
    """Describes a Kodi binary sensor."""

    value_fn: Callable[[_DataT], bool | None]


def _has_hdr_hint(hint: str, data: KodiStreamData) -> bool:
    """Return if the file or folder name of the video names the HDR format."""
    return data.video is not None and hint in data.video["hdrhints"]


SCREEN_BINARY_SENSORS: tuple[KodiBinarySensorEntityDescription[KodiScreenData], ...] = (
    KodiBinarySensorEntityDescription(
        key="screensaver",
        translation_key="screensaver",
        value_fn=lambda data: data.screensaver,
    ),
    KodiBinarySensorEntityDescription(
        key="display_sleep",
        translation_key="display_sleep",
        value_fn=lambda data: data.display_sleep,
    ),
)

# The names PyKodi gives the formats
HDR_HINTS = ("dolbyvision", "hdr10plus", "hdr10", "hlg")
STREAM_BINARY_SENSORS: tuple[KodiBinarySensorEntityDescription[KodiStreamData], ...] = (
    tuple(
        KodiBinarySensorEntityDescription(
            key=f"{hint}_hint",
            translation_key=f"{hint}_hint",
            value_fn=partial(_has_hdr_hint, hint),
        )
        for hint in HDR_HINTS
    )
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: KodiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Kodi binary sensors."""

    async def _async_add(
        coordinator: KodiStreamCoordinator | KodiScreenCoordinator,
        descriptions: tuple[KodiBinarySensorEntityDescription[Any], ...],
    ) -> None:
        await coordinator.async_start()
        async_add_entities(
            KodiBinarySensorEntity(coordinator, description)
            for description in descriptions
        )

    await asyncio.gather(
        _async_add(KodiScreenCoordinator(hass, config_entry), SCREEN_BINARY_SENSORS),
        _async_add(config_entry.runtime_data.stream_coordinator, STREAM_BINARY_SENSORS),
    )


class KodiBinarySensorEntity[
    _CoordinatorT: KodiStreamCoordinator | KodiScreenCoordinator
](KodiCoordinatorEntity[_CoordinatorT], BinarySensorEntity):
    """A binary sensor of the screen or the video of Kodi."""

    entity_description: KodiBinarySensorEntityDescription[Any]

    @property
    @override
    def available(self) -> bool:
        """Return if Kodi is on and can be reached."""
        return super().available and self.coordinator.data is not None

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the state of the binary sensor."""
        return self.entity_description.value_fn(self.coordinator.data)
