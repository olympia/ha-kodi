"""Support for media browsing."""

import asyncio
from collections.abc import Callable, Mapping
import contextlib
import hashlib
from typing import TYPE_CHECKING, Any

from pykodi import Kodi

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN

RADIO_CHANNELS = "radio"

PLAYABLE_MEDIA_TYPES = [
    MediaType.ALBUM,
    MediaType.ARTIST,
    MediaType.SEASON,
    MediaType.TVSHOW,
]

CONTAINER_TYPES_SPECIFIC_MEDIA_CLASS: dict[str, MediaClass] = {
    MediaType.ALBUM: MediaClass.ALBUM,
    MediaType.ARTIST: MediaClass.ARTIST,
    MediaType.SEASON: MediaClass.SEASON,
    MediaType.TVSHOW: MediaClass.TV_SHOW,
}

CHILD_TYPE_MEDIA_CLASS: dict[str, MediaClass] = {
    MediaType.SEASON: MediaClass.SEASON,
    MediaType.ALBUM: MediaClass.ALBUM,
    MediaType.ARTIST: MediaClass.ARTIST,
    MediaType.MOVIE: MediaClass.MOVIE,
    MediaType.TRACK: MediaClass.TRACK,
    MediaType.TVSHOW: MediaClass.TV_SHOW,
    MediaType.CHANNEL: MediaClass.CHANNEL,
    MediaType.EPISODE: MediaClass.EPISODE,
}


type ThumbnailUrlGetter = Callable[[str, str, str], str]


async def build_item_response(
    media_library: Kodi,
    payload: Mapping[str, str],
    get_thumbnail_url: ThumbnailUrlGetter,
) -> BrowseMedia | None:
    """Create response payload for the provided media query."""
    search_id = payload["search_id"]
    search_type = payload["search_type"]

    image, title, media = await get_media_info(media_library, search_id, search_type)
    thumbnail = None
    # The image proxy serves only the image get_media_image finds
    if image:
        thumbnail = get_thumbnail_url(search_type, search_id, _image_key(image))

    if media is None:
        return None
    if TYPE_CHECKING:
        assert title is not None

    children = await asyncio.gather(
        *(item_payload(item, get_thumbnail_url) for item in media)
    )

    if search_type in (MediaType.TVSHOW, MediaType.MOVIE) and search_id == "":
        children.sort(key=lambda x: x.title.casefold().removeprefix("the "))

    response = BrowseMedia(
        media_class=CONTAINER_TYPES_SPECIFIC_MEDIA_CLASS.get(
            search_type, MediaClass.DIRECTORY
        ),
        media_content_id=search_id,
        media_content_type=search_type,
        title=title,
        can_play=bool(search_type in PLAYABLE_MEDIA_TYPES and search_id),
        can_expand=True,
        children=children,
        thumbnail=thumbnail,
    )

    if search_type == "library_music":
        response.children_media_class = MediaClass.MUSIC
    # calculate_children_class of Home Assistant fails on an empty list
    elif children:
        response.calculate_children_class()

    return response


async def item_payload(
    item: Mapping[str, Any], get_thumbnail_url: ThumbnailUrlGetter | None = None
) -> BrowseMedia:
    """Create response payload for a single media item.

    Used by async_browse_media.
    """
    title = item["label"]

    media_class = None

    if "songid" in item:
        media_content_type = MediaType.TRACK
        media_content_id = f"{item['songid']}"
        can_play = True
        can_expand = False
    elif "albumid" in item:
        media_content_type = MediaType.ALBUM
        media_content_id = f"{item['albumid']}"
        can_play = True
        can_expand = True
    elif "artistid" in item:
        media_content_type = MediaType.ARTIST
        media_content_id = f"{item['artistid']}"
        can_play = True
        can_expand = True
    elif "movieid" in item:
        media_content_type = MediaType.MOVIE
        media_content_id = f"{item['movieid']}"
        can_play = True
        can_expand = False
    elif "episodeid" in item:
        media_content_type = MediaType.EPISODE
        media_content_id = f"{item['episodeid']}"
        can_play = True
        can_expand = False
    elif "seasonid" in item:
        media_content_type = MediaType.SEASON
        media_content_id = f"{item['tvshowid']}/{item['season']}"
        can_play = True
        can_expand = True
    elif "tvshowid" in item:
        media_content_type = MediaType.TVSHOW
        media_content_id = f"{item['tvshowid']}"
        can_play = True
        can_expand = True
    elif "channelid" in item:
        media_content_type = MediaType.CHANNEL
        media_content_id = f"{item['channelid']}"
        if broadcasting := item.get("broadcastnow"):
            show = broadcasting.get("title")
            title = f"{title} - {show}"
        can_play = True
        can_expand = False
    else:
        # this case is for the top folder of each type
        # possible content types: album, artist, movie, library_music, tvshow, channel
        media_class = MediaClass.DIRECTORY
        media_content_type = item["type"]
        media_content_id = item.get("folder_id", "")
        can_play = False
        can_expand = True

    if media_class is None:
        media_class = CHILD_TYPE_MEDIA_CLASS[media_content_type]

    thumbnail = _image(item)
    if thumbnail and get_thumbnail_url is not None:
        thumbnail = get_thumbnail_url(
            media_content_type, media_content_id, _image_key(thumbnail)
        )

    return BrowseMedia(
        title=title,
        media_class=media_class,
        media_content_type=media_content_type,
        media_content_id=media_content_id,
        can_play=can_play,
        can_expand=can_expand,
        thumbnail=thumbnail,
    )


def _image_key(image: str) -> str:
    """Return a short key of a Kodi image for the image proxy URL."""
    # Home Assistant lets the browser cache a proxied image for an hour
    return hashlib.sha256(image.encode("utf-8")).hexdigest()[:16]


def _image(item: Mapping[str, Any]) -> str | None:
    """Return the Kodi image of a library item, or None."""
    if "art" in item:
        image = item["art"].get("poster", item.get("thumbnail"))
    else:
        image = item.get("thumbnail")
    # Kodi sends an empty thumbnail for an item without an image
    return image or None


def media_source_content_filter(item: BrowseMedia) -> bool:
    """Content filter for media sources."""
    # Filter out cameras using PNG over MJPEG. They don't work in Kodi.
    return not (
        item.media_content_id.startswith("media-source://camera/")
        and item.media_content_type == "image/png"
    )


async def library_payload(hass: HomeAssistant) -> BrowseMedia:
    """Create response payload to describe contents of a specific library.

    Used by async_browse_media.
    """
    library_info = BrowseMedia(
        media_class=MediaClass.DIRECTORY,
        media_content_id="library",
        media_content_type="library",
        title="Media Library",
        can_play=False,
        can_expand=True,
        children=[],
    )

    library = {
        ("library_music", ""): "Music",
        (MediaType.MOVIE, ""): "Movies",
        (MediaType.TVSHOW, ""): "TV shows",
        (MediaType.CHANNEL, ""): "Channels",
        (MediaType.CHANNEL, RADIO_CHANNELS): "Radio",
    }

    library_info.children = await asyncio.gather(
        *(
            item_payload(
                {
                    "label": name,
                    "type": type_,
                    "uri": type_,
                    "folder_id": folder_id,
                },
            )
            for (type_, folder_id), name in library.items()
        )
    )

    for child in library_info.children:
        child.thumbnail = "/api/brands/integration/kodi/logo.png"

    with contextlib.suppress(BrowseError):
        item = await media_source.async_browse_media(
            hass, None, content_filter=media_source_content_filter
        )
        # If domain is None, it's overview of available sources
        if item.domain is None:
            library_info.children.extend(item.children or [])
        else:
            library_info.children.append(item)

    return library_info


def _number(text: str) -> int | None:
    """Return the number written in the text with the digits 0-9 only, or None."""
    if not (text.isascii() and text.isdigit()):
        return None
    try:
        # int() refuses text over the integer string conversion length limit
        return int(text)
    except ValueError:
        return None


def _library_id(media_id: str, error: type[HomeAssistantError] = BrowseError) -> int:
    """Return the Kodi library ID of a browsed item."""
    library_id = _number(media_id)
    # Kodi library IDs start at 1, and pykodi leaves an ID of 0 out of a filter
    if library_id is None or library_id < 1:
        raise error(
            translation_domain=DOMAIN,
            translation_key="invalid_library_id",
            translation_placeholders={"media_id": media_id},
        )
    return library_id


def _season_ids(
    media_id: str, error: type[HomeAssistantError] = BrowseError
) -> tuple[int, int]:
    """Return the TV show ID and the season number of a browsed season."""
    tv_show_text, _, season_text = media_id.partition("/")
    tv_show_id = _number(tv_show_text)
    season = _number(season_text)
    if tv_show_id is None or season is None or tv_show_id < 1:
        raise error(
            translation_domain=DOMAIN,
            translation_key="invalid_season_id",
            translation_placeholders={"media_id": media_id},
        )
    return tv_show_id, season


async def _get_season(
    media_library: Kodi, tv_show_id: int, season: int
) -> dict[str, Any] | None:
    """Return the season of a TV show with this number, or None."""
    seasons = await media_library.get_seasons(
        tv_show_id=tv_show_id, properties=["season", "thumbnail", "art"]
    )
    return next(
        (item for item in seasons.get("seasons", []) if item["season"] == season),
        None,
    )


async def get_media_info(
    media_library: Kodi, search_id: str, search_type: str
) -> tuple[str | None, str | None, list[dict[str, Any]] | None]:
    """Fetch media/album."""
    image = None
    title = None
    media: list[dict[str, Any]] | None = None

    properties = ["thumbnail", "art"]
    if search_type == MediaType.ALBUM:
        if search_id:
            album_id = _library_id(search_id)
            album = await media_library.get_album_details(
                album_id=album_id, properties=properties
            )
            image = _image(album["albumdetails"])
            title = album["albumdetails"]["label"]
            reply = await media_library.get_songs(
                album_id=album_id,
                properties=[
                    "albumid",
                    "artist",
                    "duration",
                    "album",
                    "thumbnail",
                    "track",
                    "art",
                ],
            )
            media = reply.get("songs", [])
        else:
            reply = await media_library.get_albums(properties=properties)
            media = reply.get("albums", [])
            title = "Albums"

    elif search_type == MediaType.ARTIST:
        if search_id:
            artist_id = _library_id(search_id)
            reply = await media_library.get_albums(
                artist_id=artist_id, properties=properties
            )
            media = reply.get("albums", [])
            artist = await media_library.get_artist_details(
                artist_id=artist_id, properties=properties
            )
            image = _image(artist["artistdetails"])
            title = artist["artistdetails"]["label"]
        else:
            reply = await media_library.get_artists(properties)
            media = reply.get("artists", [])
            title = "Artists"

    elif search_type == "library_music":
        library = {MediaType.ALBUM: "Albums", MediaType.ARTIST: "Artists"}
        media = [{"label": name, "type": type_} for type_, name in library.items()]
        title = "Music Library"

    elif search_type == MediaType.MOVIE:
        if search_id:
            # A movie is not a folder, so only its ID is checked
            _library_id(search_id)
        else:
            reply = await media_library.get_movies(properties)
            media = reply.get("movies", [])
            title = "Movies"

    elif search_type == MediaType.TVSHOW:
        if search_id:
            tv_show_id = _library_id(search_id)
            reply = await media_library.get_seasons(
                tv_show_id=tv_show_id,
                properties=["thumbnail", "season", "tvshowid", "art"],
            )
            media = reply.get("seasons", [])
            tvshow = await media_library.get_tv_show_details(
                tv_show_id=tv_show_id, properties=properties
            )
            image = _image(tvshow["tvshowdetails"])
            title = tvshow["tvshowdetails"]["label"]
        else:
            reply = await media_library.get_tv_shows(properties)
            media = reply.get("tvshows", [])
            title = "TV Shows"

    elif search_type == MediaType.SEASON:
        tv_show_id, season_id = _season_ids(search_id)
        reply = await media_library.get_episodes(
            tv_show_id=tv_show_id,
            season_id=season_id,
            properties=["thumbnail", "art"],
        )
        media = reply.get("episodes", [])
        # The episodes of a season can include specials Kodi sorts into it
        if season := await _get_season(media_library, tv_show_id, season_id):
            image = _image(season)
            title = season["label"]
        else:
            title = f"Season {season_id}"

    elif search_type == MediaType.CHANNEL:
        if search_id and search_id != RADIO_CHANNELS:
            # A channel is not a folder, so only its ID is checked
            _library_id(search_id)
        else:
            radio = search_id == RADIO_CHANNELS
            channels = await media_library.get_channels(
                channel_group_id="allradio" if radio else "alltv",
                properties=["thumbnail", "channeltype", "channel", "broadcastnow"],
            )
            media = channels.get("channels")
            title = "Radio" if radio else "Channels"

    return image, title, media


DETAILS_GETTERS: dict[str, tuple[str, str, str]] = {
    MediaType.ALBUM: ("get_album_details", "album_id", "albumdetails"),
    MediaType.ARTIST: ("get_artist_details", "artist_id", "artistdetails"),
    MediaType.MOVIE: ("get_movie_details", "movie_id", "moviedetails"),
    MediaType.TVSHOW: ("get_tv_show_details", "tv_show_id", "tvshowdetails"),
    MediaType.EPISODE: ("get_episode_details", "episode_id", "episodedetails"),
    MediaType.TRACK: ("get_song_details", "song_id", "songdetails"),
}


async def get_media_image(
    media_library: Kodi, media_id: str, media_type: str
) -> str | None:
    """Return the Kodi image of a browsed item without asking for its children."""
    if media_type == MediaType.SEASON:
        season = await _get_season(media_library, *_season_ids(media_id))
        return _image(season) if season else None

    if media_type == MediaType.CHANNEL:
        reply = await media_library.get_channel_details(
            channel_id=_library_id(media_id), properties=["thumbnail"]
        )
        return _image(reply["channeldetails"])

    if media_type not in DETAILS_GETTERS:
        return None
    getter, argument, key = DETAILS_GETTERS[media_type]
    details = await getattr(media_library, getter)(
        **{argument: _library_id(media_id)}, properties=["thumbnail", "art"]
    )
    return _image(details[key])
