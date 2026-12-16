"""Tests for the Kodi integration."""

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_load_json_object_fixture

from custom_components.kodi.const import DOMAIN
from homeassistant.core import HomeAssistant

VIDEO_PLAYER = {"playerid": 1, "type": "video"}
AUDIO_PLAYER = {"playerid": 0, "type": "audio"}
PICTURE_PLAYER = {"playerid": 2, "type": "picture"}

PLAYER_PROPERTIES: dict[str, Any] = {
    "time": {"hours": 1, "minutes": 10, "seconds": 5, "milliseconds": 71},
    "totaltime": {"hours": 1, "minutes": 30, "seconds": 0, "milliseconds": 672},
    "speed": 1,
    "live": False,
}
OTHER_PLAYER_PROPERTIES: dict[str, Any] = {
    "time": {"hours": 0, "minutes": 0, "seconds": 0, "milliseconds": 0},
    "totaltime": {"hours": 0, "minutes": 0, "seconds": 0, "milliseconds": 0},
    "speed": 0,
    "live": False,
}
OTHER_PLAYER_ITEM: dict[str, Any] = {"id": 5, "type": "song", "label": "Other player"}

# Kodi returns these item fields even when they are not requested
ITEM_BASE_FIELDS = ("id", "label", "type")

WATCHDOG_INTERVAL = timedelta(seconds=10)

websocket = pytest.mark.parametrize(
    "can_subscribe", [pytest.param(True, id="websocket")]
)


async def setup_integration(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    """Set up the Kodi integration using the connection and client fixtures."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


async def set_playing(
    hass: HomeAssistant,
    mock_kodi: MagicMock,
    item: dict[str, Any] | None = None,
    players: list[dict[str, Any]] | None = None,
    **properties: Any,
) -> None:
    """Make Kodi report a playing item.

    The movie fixture plays on the video player unless another item or other
    players are given. Like Kodi, only the requested fields are returned, and
    the item and the properties belong to the first active player.
    """
    playing_item = (
        await async_load_json_object_fixture(hass, "movie.json", DOMAIN)
        if item is None
        else item
    )
    active_players = players or [VIDEO_PLAYER]
    player_properties = PLAYER_PROPERTIES | properties

    def get_player_properties(
        player: dict[str, Any], requested: list[str]
    ) -> dict[str, Any]:
        source = (
            player_properties
            if player == active_players[0]
            else OTHER_PLAYER_PROPERTIES
        )
        return {key: source[key] for key in requested}

    def get_playing_item_properties(
        player: dict[str, Any], requested: list[str]
    ) -> dict[str, Any]:
        source = playing_item if player == active_players[0] else OTHER_PLAYER_ITEM
        return {
            key: value
            for key, value in source.items()
            if key in requested or key in ITEM_BASE_FIELDS
        }

    mock_kodi.get_players.return_value = active_players
    mock_kodi.get_player_properties.side_effect = get_player_properties
    mock_kodi.get_playing_item_properties.side_effect = get_playing_item_properties


def stream_info(
    hdr_type: str,
    *,
    width: int = 3840,
    height: int = 2160,
    hdr_hints: list[str] | None = None,
    audio_codec: str = "dtshd_ma",
    screen: tuple[str, str] = ("3840", "2160"),
) -> dict[str, Any]:
    """Return the stream info of a video with the given HDR type of Kodi."""
    stream = {"codec": "hevc", "index": 0, "width": width, "height": height}
    audio_stream = {"channels": 8, "codec": audio_codec, "index": 0}
    return {
        "currentaudiostream": audio_stream,
        "audiostreams": [audio_stream],
        "currentvideostream": stream,
        "videostreams": [stream],
        "infolabels": {
            "VideoPlayer.HdrType": hdr_type,
            "System.ScreenWidth": screen[0],
            "System.ScreenHeight": screen[1],
        },
        "hdrhints": hdr_hints or [],
    }


def set_idle(mock_kodi: MagicMock) -> None:
    """Make Kodi report that nothing is playing."""
    mock_kodi.get_players.return_value = []


def delay_players(mock_kodi: MagicMock) -> None:
    """Make Kodi report its players a loop iteration later, as over a network."""
    players = mock_kodi.get_players.return_value

    async def get_players() -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        return players

    mock_kodi.get_players.side_effect = get_players
