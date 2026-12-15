"""Sensors of the streams Kodi plays."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .connection import KodiConfigEntry
from .coordinator import KodiStreamCoordinator, KodiStreamData
from .entity import KodiCoordinatorEntity

PARALLEL_UPDATES = 0

# Kodi reports these with CStreamDetails::HdrTypeToString, and SDR as empty text
DYNAMIC_RANGES = ["sdr", "hdr10", "hdr10plus", "dolbyvision", "hlg"]

VIDEO_RESOLUTIONS = ["4k", "1080p", "720p", "480p", "sd"]
# Width or height reaching a bound gives the resolution, so a 3840x1608 film is 4k
_RESOLUTION_BOUNDS = (
    (3840, 2160, "4k"),
    (1920, 1080, "1080p"),
    (1280, 720, "720p"),
    (720, 480, "480p"),
)


def _dynamic_range(data: KodiStreamData) -> str | None:
    """Return the dynamic range of the video Kodi plays, SDR without video."""
    if data.video is None:
        return "sdr"
    hdr_type = data.video["infolabels"]["VideoPlayer.HdrType"] or "sdr"
    # A newer Kodi could report a type that is not an option of the sensor
    return hdr_type if hdr_type in DYNAMIC_RANGES else None


def _current_video_stream(data: KodiStreamData) -> dict[str, Any]:
    """Return the video stream Kodi plays, empty without video."""
    if data.video is None:
        return {}
    return data.video.get("currentvideostream") or {}


def _video_resolution(data: KodiStreamData) -> str | None:
    """Return the resolution class of the video Kodi plays."""
    stream = _current_video_stream(data)
    width = stream.get("width", 0)
    height = stream.get("height", 0)
    for min_width, min_height, resolution in _RESOLUTION_BOUNDS:
        if width >= min_width or height >= min_height:
            return resolution
    return "sd" if width > 0 or height > 0 else None


def _hdr_hint(data: KodiStreamData) -> str | None:
    """Return the HDR formats named in the file or folder name of the video."""
    if data.video is None:
        return None
    return ", ".join(data.video["hdrhints"]) or "none"


def _screen_resolution(data: KodiStreamData) -> str | None:
    """Return the resolution of the display while Kodi plays a video."""
    if data.video is None:
        return None
    labels = data.video["infolabels"]
    width = labels["System.ScreenWidth"]
    height = labels["System.ScreenHeight"]
    return f"{width}x{height}" if width and height else None


@dataclass(frozen=True, kw_only=True)
class KodiSensorEntityDescription(SensorEntityDescription):
    """Describes a Kodi sensor."""

    value_fn: Callable[[KodiStreamData], StateType]


SENSORS: tuple[KodiSensorEntityDescription, ...] = (
    KodiSensorEntityDescription(
        key="dynamic_range",
        translation_key="dynamic_range",
        device_class=SensorDeviceClass.ENUM,
        options=DYNAMIC_RANGES,
        value_fn=_dynamic_range,
    ),
    KodiSensorEntityDescription(
        key="video_resolution",
        translation_key="video_resolution",
        device_class=SensorDeviceClass.ENUM,
        options=VIDEO_RESOLUTIONS,
        value_fn=_video_resolution,
    ),
    KodiSensorEntityDescription(
        key="hdr_hint",
        translation_key="hdr_hint",
        value_fn=_hdr_hint,
    ),
    KodiSensorEntityDescription(
        key="video_codec",
        translation_key="video_codec",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda data: _current_video_stream(data).get("codec") or None,
    ),
    KodiSensorEntityDescription(
        key="video_width",
        translation_key="video_width",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="px",
        suggested_display_precision=0,
        value_fn=lambda data: _current_video_stream(data).get("width") or None,
    ),
    KodiSensorEntityDescription(
        key="video_height",
        translation_key="video_height",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="px",
        suggested_display_precision=0,
        value_fn=lambda data: _current_video_stream(data).get("height") or None,
    ),
    KodiSensorEntityDescription(
        key="screen_resolution",
        translation_key="screen_resolution",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_screen_resolution,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: KodiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Kodi sensors."""
    coordinator = KodiStreamCoordinator(hass, config_entry)
    await coordinator.async_start()
    async_add_entities(
        KodiSensorEntity(coordinator, description) for description in SENSORS
    )


class KodiSensorEntity(KodiCoordinatorEntity[KodiStreamCoordinator], SensorEntity):
    """A sensor of the streams Kodi plays."""

    entity_description: KodiSensorEntityDescription

    @property
    @override
    def available(self) -> bool:
        """Return if Kodi is on and answered the last refresh."""
        return super().available and self.coordinator.data is not None

    @property
    @override
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        if TYPE_CHECKING:
            assert self.coordinator.data is not None
        return self.entity_description.value_fn(self.coordinator.data)
