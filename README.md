# Kodi for Home Assistant

A custom integration that replaces the built-in [Kodi integration](https://www.home-assistant.io/integrations/kodi) of Home Assistant. It carries the same code, plus changes that are on their way into Home Assistant Core but are not released there yet. Every change here is made so it can go to [home-assistant/core](https://github.com/home-assistant/core) as a small pull request later.

It uses the domain `kodi`, so your config entries, entities, device triggers, the `kodi_keypress` event and the `kodi.add_to_playlist` and `kodi.call_method` actions stay the same. Going back to the built-in integration needs a few steps, see [Removal](#removal).

## What is different from the built-in integration

It is the Kodi integration of the Home Assistant Core dev branch with:

- a fix for a refresh that went on after Kodi stopped playing or quit ([home-assistant/core#192353](https://github.com/home-assistant/core/pull/192353))
- the connection to Kodi owned by the config entry instead of the media player, which closes the connection on unload and on stop, and no longer reconnects an entry that was unloaded during startup
- a check of the username and password at setup, at every poll of an entry without WebSocket, and while the WebSocket is connected with an HTTP ping at most once a minute; when the web server of Kodi rejects them, Home Assistant asks for new credentials
- one info message when Kodi becomes unavailable and one when it is available again, so a restart of Kodi no longer leaves a warning in the log
- the media player is unavailable while Kodi is off or cannot be reached, unless an automation uses the **Turn on** device trigger of the Kodi device, or a script waits for it: then it is off, as before, and turning it on runs that automation. The `kodi.turn_on` event is still fired, but an automation on that event does not keep the media player available. Home Assistant skips the actions of an unavailable media player, so they no longer report that Kodi is off
- over WebSocket a lost connection makes Kodi unavailable at once, and not only at the next check 10 seconds later
- the setup refuses a Kodi that is already set up at the same host and port, and discovery leaves a Kodi alone that was added by hand at the address it announces
- a description for every field of the setup, with the current names of the Kodi settings
- a reconfigure step that changes the host, port, SSL, WebSocket port, username and password of a Kodi. A password left empty keeps the current one
- the Kodi device shows the version of Kodi also without WebSocket, the way Kodi shows it, like `21.3` or `22.0-RC2`, and links to the web interface of Kodi
- `kodi.add_to_playlist` raises an error for input it can not use, like a name that matches nothing in the music library, where it used to add the first item of the library
- playing a TV show or a season with `media_player.play_media` and from the media browser: the episodes go to the video playlist of Kodi, sorted by season and episode, and that playlist plays. A TV show plays without its specials (season 0), a season 0 plays them. A season can be given as it is browsed, like `5/2`, or with its Kodi season ID.
- a **Radio** folder in the media browser with the radio channels of Kodi, next to the TV channels in **Channels**
- a search of the Kodi library for the `media_player.search_media` action and for the search and play sentences of Assist: movies, episodes, albums, artists, songs and TV shows whose title or name contains the text, at most 20 of each kind and in this order. Assist plays the first one.
- a **Dynamic range** sensor with the HDR format of the video Kodi plays: `sdr`, `hdr10`, `hdr10plus`, `dolbyvision` or `hlg`. It reads the format from the video player of Kodi, so it also works for files that are not in the library. It is `sdr` while no video plays and unavailable while Kodi is off or cannot be reached. Without WebSocket it is polled every 10 seconds.
- sensors of the video Kodi plays, read the same way and at the same times as the dynamic range, unknown while no video plays and unavailable while Kodi is off or cannot be reached:
  - **Video resolution**: `4k`, `1080p`, `720p`, `480p` or `sd`. The width or the height decides, so a 3840x1608 film is `4k`, as in the mediainfo bridge add-on.
  - **Audio format**: the format of the audio track, like Dolby TrueHD or DTS-HD Master Audio, with `other` for a rare one. It is the track of the video, not what an amplifier gets after Kodi decodes or downmixes it. Only Kodi 22 and newer can tell Dolby Atmos and DTS:X apart, Kodi 21 shows such a track of a file as Dolby TrueHD, Dolby Digital Plus or DTS-HD Master Audio. For live TV and add-ons that read the stream themselves, Kodi 21 can show any DTS track as DTS and a Dolby TrueHD track as unknown.
  - **Screen resolution**: the resolution of the display, like `3840x2160` (diagnostic).
  - **Video codec**, **Video width** and **Video height** (diagnostic, disabled by default).

  Together with the HDR hints below, these cover what the mediainfo bridge add-on sends in its `kodi_keypress` events, except the title and the file.
- a **Dolby Vision hint**, **HDR10 Plus hint**, **HDR10 hint** and **HLG hint** binary sensor, on while the file name of the video Kodi plays or the name of its folder names the format. More than one can be on, and `HDR10+` alone turns on only **HDR10 Plus hint**. Kodi 21 reports HDR10+ as `hdr10` and does not report the HDR10 layer of a Dolby Vision file, the hints show what the release says. They are read at the same times as the dynamic range, off while no video plays and unavailable while Kodi is off or cannot be reached.
- a **Screensaver** and a **Display sleep** binary sensor, on while the screensaver of Kodi runs and while Kodi has put the display to sleep (the Kodi setting **Put display to sleep when idle**). Over WebSocket Kodi reports the changes, without WebSocket they are polled every 10 seconds. They are unavailable while Kodi is off or cannot be reached.
- a notify entity on the Kodi device for the `notify.send_message` action, which shows the message as a notification on Kodi, with the title or `Home Assistant` without one, the info icon, for 10 seconds:

  ```yaml
  action: notify.send_message
  target:
    entity_id: notify.living_room
  data:
    title: Doorbell
    message: Someone is at the door
  ```

  Over WebSocket it is unavailable while Kodi is off or cannot be reached. Without WebSocket it stays available, and a send to a Kodi that is off fails with an error. The notify platform in YAML still works, with its icon and display time, but it is deprecated and will be removed with Home Assistant 2027.7. A repair issue names the notify entity that replaces it; a new notify entity of the matching Kodi device gets its entity ID from the name of the YAML platform, when the platform has one. Without an enabled Kodi device with the same host, port, username and password, the issue asks you to add or enable one.
- a `kodi.send_message` action for the notify entity, which also takes an icon and a display time. The icon is `info`, `warning`, `error` or the path of an image that Kodi itself can open, the default is `info`. The display time is in milliseconds, at least 1500, the default is 10000:

  ```yaml
  action: kodi.send_message
  target:
    entity_id: notify.living_room
  data:
    title: Doorbell
    message: Someone is at the door
    icon: warning
    displaytime: 5000
  ```
- the `media_season` and `media_episode` attributes of the media player are text, like `"3"`, the type Home Assistant gives them, where they used to be numbers. A template that compares them to a number has to compare them to text or convert them with `int`.
- the `media_content_id` attribute of the media player is the ID Kodi reports for the playing item of its library or PVR, as text, like `"42"`. For a movie, an episode, a song or a TV or radio channel this is the ID the media browser uses. A file that holds more than one episode can report the ID of another episode of the same file. It used to be the scraper IDs of a movie or episode, like `{"imdb": "tt0000001"}`, or the unique ID of a channel, so a template that reads the IMDb ID from it no longer works. A file outside the library has no content ID.
- the `dynamic_range` attribute of the media player is deprecated. A repair issue asks you to move your automations, scripts and templates to the sensor, because the attribute will be removed in June 2027, with Home Assistant 2027.6.

The [roadmap](#roadmap) lists what comes next.

## Requirements

- Home Assistant 2026.11.0 or newer.
- In Kodi, under **Settings** > **Services** > **Control**:
  - **Allow remote control via HTTP**: the integration sends its requests to the Kodi web server.
  - **Allow remote control from applications on this system**, and **Allow remote control from applications on other systems** when Home Assistant runs on another system: needed for the WebSocket connection, which tells Home Assistant right away when playback changes. If you leave the WebSocket port empty in the setup, the integration polls Kodi over HTTP every 10 seconds instead.

## Installation

The integration is installed from the Marketplace of Home Assistant, as a custom repository. Adding a custom repository needs a GitHub connection in the Marketplace.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=olympia&repository=ha-kodi&category=integration)

1. Open the link above, and add the repository when the Marketplace asks.
2. Install it. The Marketplace asks you to confirm, because the integration replaces a built-in one.
3. Restart Home Assistant, so it loads this integration in place of the built-in one.

Home Assistant then logs a warning that it found the custom integration `kodi`. That is expected.

## Configuration

Kodi is found on the network through zeroconf, or added by hand under **Settings** > **Devices & services** > **Add integration** > **Kodi**. The setup asks for:

- **Host**: the hostname or IP address of the system running Kodi.
- **Port**: the port of the Kodi web server, set under **Settings** > **Services** > **Control** in Kodi, 8080 by default.
- **Uses an SSL certificate**: turn on when you reach Kodi over HTTPS, like with **Enable SSL** on in Kodi or behind a reverse proxy with HTTPS.
- **Username** and **Password**: only asked when the Kodi web server requires a login. Kodi uses the username `kodi` by default.
- **Port** of the WebSocket: only asked when the WebSocket connection fails at 9090, the default of Kodi. Leave it empty to use HTTP only.

A Kodi that is already set up at the same host and port can not be added again.

To change these settings later, open **Settings** > **Devices & services** > **Kodi** and choose **Reconfigure** in the menu of the Kodi. It checks the new settings like the setup does, and leaving the WebSocket port empty switches to HTTP only.

## Known limitations

- A Kodi added by hand does not follow an address change that discovery reports. Change its host and port with **Reconfigure**.
- **Reconfigure** can not check that the new host and port belong to the same Kodi, because Kodi tells its unique ID only to discovery.
- Discovery keeps the host and port of a discovered Kodi at the address Kodi announces, also after **Reconfigure**. To reach a discovered Kodi at another address, like through a reverse proxy, add it by hand.
- The duplicate check compares the host and port as entered. The same Kodi under another name, like its hostname and its IP address, can be added twice.
- After you delete a Kodi that was added by hand, discovery offers it again only at its next announcement on the network. You can add it by hand again right away.
- A screensaver opened with `ActivateWindow(screensaver)`, like from a keymap or a script, does not send a notification. Over WebSocket the **Screensaver** binary sensor shows it only after the next reconnect, without WebSocket at the next poll.

## Removal

To remove Kodi from Home Assistant, delete it under **Settings** > **Devices & services** > **Kodi**, in the menu of each Kodi.

To go back to the built-in Kodi integration:

1. Delete every Kodi under **Settings** > **Devices & services** > **Kodi**. The Marketplace does not uninstall an integration that still has a config entry, even when a built-in integration would take it over. This removes the devices and entities of Kodi.
2. Uninstall the repository in the Marketplace.
3. Restart Home Assistant.
4. Add Kodi again, now with the built-in integration.
5. Check the automations and scripts that use a Kodi device, a device trigger or a Kodi entity.

## Roadmap

Each item is a separate change, in the order of the planned core pull requests:

- errors of media player commands and actions are raised instead of only logged

## Development

The tests use [pytest-homeassistant](https://pypi.org/project/pytest-homeassistant/), the test package of Home Assistant Core. With [uv](https://docs.astral.sh/uv/):

```shell
uv venv --python 3.14
uv pip install -r requirements_test.txt
pytest --cov --cov-report=json
python -m script.check_coverage
```

The settings of ruff, mypy, pytest and coverage follow home-assistant/core, see `pyproject.toml` and `tests/ruff.toml`.

### Translations

`custom_components/kodi/strings.json` is the source of the texts, as in core. Home Assistant only compiles it for integrations in core, so the files in `custom_components/kodi/translations` are generated:

```shell
python -m script.gen_translations
```

`en.json` gets `strings.json` with every reference replaced. The other languages come from the Kodi translations of the installed Home Assistant, for every key whose English text is unchanged here. A new or changed key shows in English until it is translated in core.

### Differences from the code in core

These are the only differences from what the code would be in core:

- `manifest.json` has `version` and `issue_tracker`, and `documentation` and `codeowners` point to this repository.
- `manifest.json` asks for a minimum version of `pykodi` instead of the exact pin of core, because hassfest refuses a custom integration that pins a package Home Assistant depends on.
- `translations/` is generated, see above. Core generates it at build time.
- The repair issue of a YAML notify platform without a matching Kodi device links to the configuration part of this README, in place of the Home Assistant page of the integration.
- `brand/` holds the images of the [brands repository](https://github.com/home-assistant/brands), because a custom integration ships its own.
- The tests import `custom_components.kodi` instead of `homeassistant.components.kodi`, with the imports sorted again by ruff.
- `pyproject.toml` sets the strict mypy checks for the integration, which core turns on with the `.strict-typing` line of the integration.

## License

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE). The code started as a copy of the Kodi integration of Home Assistant Core.
