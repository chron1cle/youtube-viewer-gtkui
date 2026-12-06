"""Thumbnail loading.

Thumbnails are fetched by Python rather than the Perl backend so they can be
downloaded concurrently (the backend serves one request at a time and is busy
with API calls). Results are cached in memory and on disk.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import cairo
import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, GdkPixbuf, Gio, GLib  # noqa: E402

from .bridge import _deliver  # noqa: E402

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

# Thumbnails are requested at 2x so they stay sharp on HiDPI displays; GTK
# scales the texture down to the widget's allocation.
SCALE = 2

# Corner radius of the card thumbnail, in CSS pixels. GTK4 CSS has no
# `overflow`, so a child is not reliably clipped to its parent's border-radius;
# the corners are rounded into the pixels instead.
CORNER_RADIUS = 12

# The API hands back mqdefault.jpg (320x180), which is soft once a card is
# wider than that. maxresdefault is full resolution but not present for every
# video, so it is tried first and the original URL is the fallback.
_UPGRADE = "maxresdefault.jpg"


def _cache_dir() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    path = os.path.join(base, "ytv-next", "thumbs")
    os.makedirs(path, exist_ok=True)
    return path


def _round_corners(pixbuf: GdkPixbuf.Pixbuf, radius: int) -> GdkPixbuf.Pixbuf:
    """Clip *pixbuf* to rounded corners.

    GTK4 CSS has no `overflow`, so a child widget is not reliably clipped to its
    parent's border-radius. Rounding the pixels is the only version-independent
    way to get a card whose thumbnail corners actually match the card.
    """
    width = pixbuf.get_width()
    height = pixbuf.get_height()
    radius = min(radius, width // 2, height // 2)
    if radius <= 0:
        return pixbuf

    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    cr = cairo.Context(surface)

    # Rounded rectangle path.
    r = radius
    cr.new_sub_path()
    cr.arc(width - r, r, r, -math.pi / 2, 0)
    cr.arc(width - r, height - r, r, 0, math.pi / 2)
    cr.arc(r, height - r, r, math.pi / 2, math.pi)
    cr.arc(r, r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()
    cr.clip()

    Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0, 0)
    cr.paint()
    surface.flush()

    png = io.BytesIO()
    surface.write_to_png(png)
    stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes(png.getvalue()))
    try:
        return GdkPixbuf.Pixbuf.new_from_stream(stream, None) or pixbuf
    except GLib.Error:
        return pixbuf
    finally:
        stream.close()


class ThumbLoader:
    def __init__(self, width: int, height: int, workers: int = 6, mem_cache: int = 500, radius: int = CORNER_RADIUS):
        self.width = width
        self.height = height
        self.radius = radius
        self._disk = _cache_dir()
        self._mem: OrderedDict[str, GdkPixbuf.Pixbuf] = OrderedDict()
        self._mem_limit = mem_cache
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="thumbs")

    def set_size(self, width: int, height: int):
        self.width, self.height = width, height

    def texture_for(self, url: str):
        """Return a cached texture for *url*, or None."""
        return self._texture(self._mem.get(url))

    def load(self, url: str, on_ready):
        """Call *on_ready(texture_or_None)* on the main thread."""
        if not url:
            _deliver(on_ready, None)
            return

        cached = self._mem.get(url)
        if cached is not None:
            self._mem.move_to_end(url)
            _deliver(on_ready, self._texture(cached))
            return

        self._pool.submit(self._fetch, url, on_ready)

    @staticmethod
    def _texture(pixbuf):
        """Make a texture, or None. Never raises: a lost texture is not fatal."""
        if pixbuf is None:
            return None
        try:
            return Gdk.Texture.new_for_pixbuf(pixbuf)
        except Exception:  # noqa: BLE001 - no GL context, oversized image, ...
            return None

    # -- worker side -------------------------------------------------------

    def _cache_path(self, url: str) -> str:
        return os.path.join(self._disk, hashlib.md5(url.encode()).hexdigest() + ".png")

    def _candidates(self, url: str) -> list[str]:
        """The URL to try first, then the one the API actually gave us."""
        base, _, ext = url.rpartition("/")
        if ext in {"mqdefault.jpg", "hqdefault.jpg", "default.jpg", "mq1.jpg"}:
            upgraded = f"{base}/{_UPGRADE}"
            if upgraded != url:
                return [upgraded, url]
        return [url]

    def _fetch(self, url: str, on_ready):
        texture = None
        for candidate in self._candidates(url):
            try:
                data = self._read_disk(candidate) or self._download(candidate)
                if not data:
                    continue
                pixbuf = self._decode(data)
                if pixbuf is None:
                    continue
                self._remember(url, pixbuf)
                texture = self._texture(pixbuf)
                if texture is not None:
                    break
            except Exception:  # noqa: BLE001 - a missing thumbnail is not fatal
                continue

        _deliver(on_ready, texture)

    def _read_disk(self, url: str) -> bytes | None:
        path = self._cache_path(url)
        try:
            if os.path.getsize(path) > 0:
                with open(path, "rb") as fh:
                    return fh.read()
        except OSError:
            return None
        return None

    def _download(self, url: str) -> bytes | None:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = response.read()
        except Exception:  # noqa: BLE001 - offline, 404, reset: all just "no art"
            return None

        if not data:
            return None

        try:
            with open(self._cache_path(url), "wb") as fh:
                fh.write(data)
        except OSError:
            pass

        return data

    def _decode(self, data: bytes):
        stream = Gio.MemoryInputStream.new_from_data(data, None)
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_stream_at_scale(
                stream,
                self.width * SCALE,
                self.height * SCALE,
                True,
                None,
            )
        except GLib.Error:
            return None
        finally:
            stream.close()

        if pixbuf is None or pixbuf.get_width() < min(160, self.width * SCALE):
            # ytimg answers a missing maxresdefault.jpg with a small grey
            # placeholder rather than a 404, so treat it as "no art here".
            return None

        return _round_corners(pixbuf, self.radius * SCALE)

    def _remember(self, url: str, pixbuf: GdkPixbuf.Pixbuf):
        self._mem[url] = pixbuf
        self._mem.move_to_end(url)
        while len(self._mem) > self._mem_limit:
            self._mem.popitem(last=False)
