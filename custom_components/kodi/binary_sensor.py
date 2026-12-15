"""Binary sensors of the screensaver and the display sleep of Kodi."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .connection import KodiConfigEntry
from .coordinator import KodiScreenCoordinator, KodiScreenData
from .entity import KodiCoordinatorEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class KodiBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes a Kodi binary sensor."""

    value_fn: Callable[[KodiScreenData], bool | None]


BINARY_SENSORS: tuple[KodiBinarySensorEntityDescription, ...] = (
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


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: KodiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Kodi binary sensors."""
    coordinator = KodiScreenCoordinator(hass, config_entry)
    await coordinator.async_start()
    async_add_entities(
        KodiBinarySensorEntity(coordinator, description)
        for description in BINARY_SENSORS
    )


class KodiBinarySensorEntity(
    KodiCoordinatorEntity[KodiScreenCoordinator], BinarySensorEntity
):
    """A binary sensor of the screen of Kodi."""

    entity_description: KodiBinarySensorEntityDescription

    @property
    @override
    def available(self) -> bool:
        """Return if Kodi is on and can be reached."""
        return super().available and self.coordinator.data is not None

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the state of the binary sensor."""
        if TYPE_CHECKING:
            assert self.coordinator.data is not None
        return self.entity_description.value_fn(self.coordinator.data)
