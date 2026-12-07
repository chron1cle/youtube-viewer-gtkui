# YouTube Viewer — GTK4 UI

A modern **GTK4 + libadwaita** front end for YouTube, sitting on the battle-tested
Perl backend of [youtube-viewer](https://github.com/trizen/youtube-viewer).
No browser tab, no tracking, and — unlike the original frontend — **no freezes**.

## Features

- **Home** (trending), **search** with type/duration/sort filters, **subscriptions**,
  **history**, local playlists and a **queue**.
- **Details page**: embedded `mpv` player (with fullscreen), comments, related
  videos, download button, copy-link, channel jump.
- **Channel** and **playlist** pages, context menus on every card
  (play, queue, save, subscribe, open externally).
- **Subscriptions without OAuth**: a local channel list, shared with
  `gtk-youtube-viewer` (`~/.config/youtube-viewer/youtube_users.txt`), and an
  *Import from Browser* button that pulls your real subscription list out of a
  logged-in browser session — no API OAuth dance.
- A real **preferences window** (the original's was a Perl-hash text editor).
- The subscription feed pages results (60 at a time) and fetches uploads for
  changed channels in parallel, so a 200+ channel list refreshes in seconds.

## Requirements

- Python 3 with PyGObject, **GTK 4** and **libadwaita**
- Perl with the [`WWW::YoutubeViewer`](https://metacpan.org/pod/WWW::YoutubeViewer)
  module (distro package or `cpanm`)
- `mpv` for playback. The *embedded* player additionally needs `python-mpv`,
  `cffi` and `PyOpenGL`; without them playback falls back to an external `mpv`
  window and everything else still works.
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) for downloads and the browser
  subscription import.

## Setup

The easy path is the installer — it checks the system dependencies, creates the
virtualenv with the embedded-player extras, and puts a "YouTube Viewer" entry
in your app launcher:

```bash
./install.sh              # install / update (idempotent)
./install.sh --launcher   # re-point the launcher entry after moving the repo
./install.sh --uninstall  # remove the launcher entry and icon
```

The manual steps it performs, if you prefer them:

1. **API key.** Create a *YouTube Data API v3* key at the
   [Google Cloud console](https://console.cloud.google.com/apis/credentials)
   and save it as `~/.config/youtube-viewer/api.json`:

   ```json
   {
       "key":           "YOUR_API_KEY",
       "client_id":     "CLIENT_ID",
       "client_secret": "CLIENT_SECRET"
   }
   ```

   (Only `key` is needed for browsing; the OAuth pair is for account features.)

2. **Virtualenv** (recommended — carries the embedded-player extras):

   ```bash
   uv venv --system-site-packages .venv    # or: python3 -m venv --system-site-packages .venv
   uv pip install --python .venv python-mpv cffi PyOpenGL
   ```

3. **Run:**

   ```bash
   ./run.sh              # or: .venv/bin/python -m ytvnext
   ./run.sh --verbose    # backend log lines on stderr
   ```

## Configuration

`~/.config/youtube-viewer/gtk-youtube-viewer.conf` is Perl source
(`our $CONFIG = {...}`), so the backend owns reading and writing it: the bridge
evaluates and dumps the real file, preserving comments and formatting. Both
front ends therefore share one config file with no migration, and preferences
changed here show up in `gtk-youtube-viewer` and vice versa.

## Importing subscriptions from your browser

The Data API wants OAuth for *your own* subscriptions. The import path needs
neither: start your browser with `--remote-debugging-port`, sign in to
youtube.com, then press **Import from Browser** on the Subscriptions page. The
session cookies are read over the DevTools port, handed to `yt-dlp` through a
`0600` temp file that is deleted as soon as the scrape finishes, and the
channels are merged into `youtube_users.txt` (duplicates ignored).

## Why it doesn't freeze

In the original app every network call happened inside a GTK signal handler, so
the window could not repaint until YouTube had answered. Here the GUI process
never touches the network on its own thread:

```
GTK main loop ──worker threads──▶ Perl subprocess ──▶ YouTube
      ▲                                  │
      └────── GLib.idle_add ◀────────────┘
```

- **`bridge.py`** keeps one long-lived `bridge/ytv_bridge.pl` process alive and
  correlates requests by id over a line-delimited JSON protocol. Calls are made
  from worker threads; results are delivered back with `GLib.idle_add`.
- **`ytv_bridge.pl`** owns all YouTube access and reuses `WWW::YoutubeViewer`
  unchanged, so upstream fixes to the API layer keep applying. It flattens the
  API's nested items into the small card dicts the UI renders.
- **`thumbs.py`** fetches thumbnails on a thread pool with an in-memory LRU and
  a disk cache under `~/.cache/ytv-next/`, so images arrive progressively.

## Layout

| Path | Purpose |
| --- | --- |
| `bridge/ytv_bridge.pl` | JSON-over-stdio backend: search, trending, subscriptions, streaming URLs, config |
| `ytvnext/bridge.py` | async client for the subprocess |
| `ytvnext/settings.py` | settings cache, writes through the bridge |
| `ytvnext/thumbs.py` | concurrent thumbnail loader and cache |
| `ytvnext/player.py` | playback command building and the embedded surface |
| `ytvnext/mpv_embed.py` | libmpv render context for the embedded player |
| `ytvnext/downloader.py` | yt-dlp downloads |
| `ytvnext/import_subs.py` | browser subscription import (CDP cookies + yt-dlp) |
| `ytvnext/ui/window.py` | window, sidebar, page stack, shared actions |
| `ytvnext/ui/pages.py` | trending, search, subscriptions, history, saved |
| `ytvnext/ui/details.py` | details page: player, comments, related |
| `ytvnext/ui/channel.py` `playlist.py` | channel and playlist pages |
| `ytvnext/ui/results.py` `cards.py` | card grid with loading / empty / error states |
| `ytvnext/ui/preferences.py` | real preferences window |
| `tests/` | smoke-test suites (see below) |

## Tests

```bash
./tests/run.sh            # static + backend + frontend
./tests/run.sh static     # one suite
```

The frontend suite drives real windows and writes screenshots to
`$YTV_SHOT_DIR` (default: `shots/` in the repo). It needs a display and an
API key; tests that would hammer a rate-limited endpoint skip themselves and
say why. The config dir is sandboxed (`YTV_CONFIG_DIR`) so a test run can never
touch your real subscription lists.

## License and credits

MIT (see `LICENSE`). This repository contains no code from
[trizen/youtube-viewer](https://github.com/trizen/youtube-viewer); it uses the
dual-licensed (GPL / Artistic) `WWW::YoutubeViewer` Perl module as a runtime
dependency and shares its config and subscription file formats. Many thanks to
Trizen for the backend and the original app that inspired this one.
