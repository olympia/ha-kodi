"""Provides device automations for Kodi."""

from typing import Any

import probatio

from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_DEVICE_ID,
    CONF_DOMAIN,
    CONF_ENTITY_ID,
    CONF_PLATFORM,
    CONF_TYPE,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    HassJob,
    HomeAssistant,
    async_noop,
    callback,
)
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.trigger import (
    PluggableAction,
    TriggerActionType,
    TriggerInfo,
)
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, EVENT_TURN_OFF, EVENT_TURN_ON

TRIGGER_TYPES = {"turn_on", "turn_off"}

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {
        probatio.Required(CONF_ENTITY_ID): cv.entity_id_or_uuid,
        probatio.Required(CONF_TYPE): probatio.In(TRIGGER_TYPES),
    }
)


def async_get_turn_on_trigger(device_id: str) -> dict[str, str]:
    """Return the key of the turn on trigger of a Kodi device."""
    return {
        CONF_PLATFORM: "device",
        CONF_DOMAIN: DOMAIN,
        CONF_DEVICE_ID: device_id,
        CONF_TYPE: "turn_on",
    }


async def async_get_triggers(
    hass: HomeAssistant, device_id: str
) -> list[dict[str, str]]:
    """List device triggers for Kodi devices."""
    registry = er.async_get(hass)
    triggers = []

    # Get all the integrations entities for this device
    for entry in er.async_entries_for_device(registry, device_id):
        if entry.domain == MEDIA_PLAYER_DOMAIN:
            triggers.append(
                {
                    CONF_PLATFORM: "device",
                    CONF_DEVICE_ID: device_id,
                    CONF_DOMAIN: DOMAIN,
                    CONF_ENTITY_ID: entry.id,
                    CONF_TYPE: "turn_on",
                }
            )
            triggers.append(
                {
                    CONF_PLATFORM: "device",
                    CONF_DEVICE_ID: device_id,
                    CONF_DOMAIN: DOMAIN,
                    CONF_ENTITY_ID: entry.id,
                    CONF_TYPE: "turn_off",
                }
            )

    return triggers


@callback
def _attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    event_type: str,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    registry = er.async_get(hass)
    trigger_data = trigger_info["trigger_data"]
    job = HassJob(action)

    @callback
    def _handle_event(event: Event) -> None:
        # Resolved at each event, so a renamed media player still matches
        entity_id = er.async_resolve_entity_id(registry, config[ATTR_ENTITY_ID])
        if event.data[ATTR_ENTITY_ID] == entity_id:
            hass.async_run_hass_job(
                job,
                {
                    "trigger": {
                        **trigger_data,
                        **config,
                        "description": event_type,
                        "entity_id": entity_id,
                    }
                },
                event.context,
            )

    return hass.bus.async_listen(event_type, _handle_event)


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    """Attach a trigger."""
    if config[CONF_TYPE] == "turn_on":
        registry = er.async_get(hass)
        attached_entity_id = er.async_resolve_entity_id(
            registry, config[ATTR_ENTITY_ID]
        )
        job = HassJob(action)

        async def _async_run_action(
            run_variables: dict[str, Any], context: Context | None = None
        ) -> None:
            # The media player of the device, a configured entity ID can be stale.
            # Without it, after the entry is removed, the ID at attach time is used.
            entity_id = (
                next(
                    (
                        entry.entity_id
                        for entry in er.async_entries_for_device(
                            registry, config[CONF_DEVICE_ID]
                        )
                        if entry.domain == MEDIA_PLAYER_DOMAIN
                    ),
                    None,
                )
                or attached_entity_id
            )
            trigger = {**run_variables["trigger"], "entity_id": entity_id}
            if task := hass.async_run_hass_job(job, {"trigger": trigger}, context):
                await task

        # The media player runs the action and is available while one is attached
        return PluggableAction.async_attach_trigger(
            hass,
            async_get_turn_on_trigger(config[CONF_DEVICE_ID]),
            _async_run_action,
            {
                "trigger": {
                    **trigger_info["trigger_data"],
                    **config,
                    "description": EVENT_TURN_ON,
                }
            },
        )

    if config[CONF_TYPE] == "turn_off":
        return _attach_trigger(hass, config, action, EVENT_TURN_OFF, trigger_info)

    return async_noop
