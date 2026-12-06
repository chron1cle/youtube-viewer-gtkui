"""The embedded player: a GLArea showing libmpv, plus a control bar.

The Details page pins this at the top of its pane; everything else on that
page scrolls underneath it. The mpv core itself lives in `ytvnext.mpv_embed`
and is created lazily, on the first play, so the app starts light and runs
fine on interpreters without python-mpv.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402


class _VideoArea(Gtk.GLArea):
    """The video surface, reporting every allocation it gets.

    GtkWidget:width/height never notify on this GTK build (verified on
    4.24 — a plain resize fires nothing), so the usual signal hooks for
    "the area changed size" are dead. size_allocate is the one notice
    that always arrives, including the post-fullscreen re-layout.
    """

    def __init__(self):
        super().__init__()
        self.on_resized = None

    def do_size_allocate(self, width, height, baseline):
        Gtk.GLArea.do_size_allocate(self, width, height, baseline)
        if self.on_resized is not None:
            self.on_resized()

from .. import mpv_embed  # noqa: E402

ASPECT = 9.0 / 16.0


def _fmt(secs) -> str:
    try:
        secs = int(secs or 0)
    except (TypeError, ValueError):
        return "0:00"
    if secs >= 3600:
        return f"{secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}"
    return f"{secs // 60}:{secs % 60:02d}"


class PlayerWidget(Gtk.Box):
    """Video surface + controls. Hidden until something is playing."""

    __gtype_name__ = "YtvPlayerWidget"

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.add_css_class("ytv-player")
        self.set_visible(False)

        self._embed = None
        self._fullscreen = False
        self._duration = 0.0
        # False from show_loading() until mpv has put a real frame up.
        self._started = False

        # The video surface lives in an overlay so a loading chip can sit on
        # top of it: when a video is chosen the area is claimed right away,
        # with a spinner, instead of popping in when the stream resolves.
        self.overlay = Gtk.Overlay()
        self.area = _VideoArea()
        self.area.add_css_class("ytv-player-area")
        self.area.set_can_focus(False)
        self.area.on_resized = self._apply_aspect
        self.overlay.set_child(self.area)

        self._chip = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._chip.add_css_class("ytv-player-loading")
        self._chip.set_halign(Gtk.Align.CENTER)
        self._chip.set_valign(Gtk.Align.CENTER)
        spinner = Adw.Spinner()
        spinner.set_size_request(42, 42)
        self._chip.append(spinner)
        chip_label = Gtk.Label(label="Loading…")
        self._chip.append(chip_label)
        self._chip.set_visible(False)
        self.overlay.add_overlay(self._chip)
        self.append(self.overlay)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._bar = bar
        bar.add_css_class("ytv-player-bar")
        bar.set_margin_start(10)
        bar.set_margin_end(10)
        bar.set_margin_top(4)
        bar.set_margin_bottom(6)

        self.stop_btn = self._icon_button("media-playback-stop-symbolic", "Stop playback", bar)
        self.stop_btn.connect("clicked", lambda *_: self.stop())
        self.play_btn = self._icon_button("media-playback-start-symbolic", "Play/pause", bar)
        self.play_btn.connect("clicked", lambda *_: self.toggle_pause())

        self.elapsed = Gtk.Label(label="0:00")
        self.elapsed.add_css_class("caption")
        bar.append(self.elapsed)

        self._adjust = Gtk.Adjustment(lower=0, upper=0.001, value=0, step_increment=5, page_increment=30)
        self.scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._adjust)
        self.scale.set_draw_value(False)
        self.scale.set_hexpand(True)
        # A Scale's own minimum is wide enough to push the fullscreen button
        # off-screen in a narrow pane; the seek bar must give way first.
        self.scale.set_size_request(60, -1)
        self.scale.connect("change-value", self._on_seek)
        bar.append(self.scale)

        self.total = Gtk.Label(label="0:00")
        self.total.add_css_class("caption")
        bar.append(self.total)

        self.mute_btn = self._icon_button("audio-volume-high-symbolic", "Mute", bar)
        self.mute_btn.connect("clicked", self._on_mute)

        self._vol_adjust = Gtk.Adjustment(lower=0, upper=130, value=100, step_increment=5)
        self.vol = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._vol_adjust)
        self.vol.set_draw_value(False)
        self.vol.set_size_request(64, -1)
        self.vol.connect("value-changed", lambda s: self._set_volume(s.get_value()))
        bar.append(self.vol)

        self.external_btn = Gtk.Button(label="External")
        self.external_btn.set_tooltip_text("Play in an external player")
        self.external_btn.connect("clicked", lambda *_: self.win.play_current_externally())
        bar.append(self.external_btn)

        self.fullscreen_btn = self._icon_button("view-fullscreen-symbolic", "Fullscreen", bar)
        self.fullscreen_btn.connect("clicked", lambda *_: self.win.set_player_fullscreen(not self._fullscreen))

        self.append(bar)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

    @staticmethod
    def _icon_button(icon, tip, parent) -> Gtk.Button:
        button = Gtk.Button(icon_name=icon)
        button.set_tooltip_text(tip)
        button.add_css_class("flat")
        parent.append(button)
        return button

    # -- playback ------------------------------------------------------------

    @property
    def is_playing(self) -> bool:
        return self.get_visible() and self._embed is not None

    def show_loading(self):
        """Claim the video area with a spinner while the stream URL resolves."""
        self._started = False
        self._chip.set_visible(True)
        self._bar.set_visible(False)
        self.set_visible(True)
        GLib.idle_add(self._apply_aspect)

    def abort_loading(self):
        """Stream resolution failed: give the space back if nothing started."""
        if self.get_visible() and not self._started:
            self.stop()

    def play(self, url, audio_url=None, title=None, srt_file=None, audio_only=False):
        if self._embed is None:
            self._embed = mpv_embed.MpvEmbed(self.area)
            self._watch(self._embed)
        self._embed.play(url, audio_url=audio_url, title=title,
                         sub_file=srt_file, audio_only=audio_only)
        # The chip stays up until mpv actually has a frame to show (the first
        # time-pos tick, see _on_time): the URL resolving is not the video
        # starting, and a black gap in between looks like a dead player.
        self._started = False
        self._chip.set_visible(True)
        self._bar.set_visible(False)
        self.set_visible(True)
        # A hidden widget is already allocated the full width, so showing it
        # may not change the area's size at all and no allocation notice
        # arrives; apply the aspect from an idle once it is visible.
        GLib.idle_add(self._apply_aspect)

    def stop(self):
        # Clearing the window's card cancels a stream that is still being
        # resolved: its late reply will find nothing to play into.
        self.win._embedded_card = None
        if self._embed is not None:
            self._embed.stop()
        if self._fullscreen:
            self.win.set_player_fullscreen(False)
        self._started = False
        self._chip.set_visible(False)
        self._bar.set_visible(True)
        self.set_visible(False)

    def toggle_pause(self):
        if self._embed is not None:
            self._embed.mpv.pause = not self._embed.mpv.pause

    def _watch(self, embed):
        # The button shows the action a click performs: while playing it
        # offers pause, while paused it offers play.
        embed.observe("pause", lambda v: self.play_btn.set_icon_name(
            "media-playback-start-symbolic" if v else "media-playback-pause-symbolic"))
        embed.observe("idle-active", lambda v: self.play_btn.set_icon_name("media-playback-start-symbolic") if v else None)
        embed.observe("time-pos", self._on_time)
        embed.observe("duration", self._on_duration)
        embed.observe("volume", lambda v: self._sync_volume(v))
        embed.observe("mute", lambda v: self._sync_mute(v))
        # Buffering stalls put the chip back over the frozen frame, and take
        # it away again when the stream catches up.
        embed.observe("paused-for-cache", self._on_buffering)

    def _on_buffering(self, stalled):
        # Only meaningful once a frame has actually been shown: before that
        # the initial chip already covers the wait, and mpv's opening chatter
        # (a paused-for-cache clearing to False) must not dismiss it early.
        if not self._started or self._embed is None or self._embed.mpv.idle_active:
            return
        self._chip.set_visible(bool(stalled))

    def _on_time(self, pos):
        pos = float(pos or 0)
        if not self._started and pos > 0:
            # mpv has a real frame on screen: the video is actually up.
            self._started = True
            self._chip.set_visible(False)
            self._bar.set_visible(True)
            self.play_btn.set_icon_name("media-playback-pause-symbolic")
        self.elapsed.set_text(_fmt(pos))
        if abs(pos - self._adjust.get_value()) > 0.6:
            self._adjust.set_value(pos)

    def _on_duration(self, duration):
        self._duration = float(duration or 0)
        self.total.set_text(_fmt(self._duration))
        self._adjust.set_upper(max(self._duration, 0.001))

    def _on_seek(self, _scale, _op, value):
        if self._embed is not None:
            self._embed.mpv.seek(float(value), reference="absolute")
        self._adjust.set_value(float(value))
        return True

    def _set_volume(self, value):
        if self._embed is not None:
            self._embed.mpv.volume = float(value)

    def _sync_volume(self, value):
        if value is not None and abs(float(value) - self._vol_adjust.get_value()) > 0.5:
            self._vol_adjust.set_value(float(value))

    def _on_mute(self, *_):
        if self._embed is not None:
            self._embed.mpv.mute = not self._embed.mpv.mute

    def _sync_mute(self, muted):
        self.mute_btn.set_icon_name(
            "audio-volume-muted-symbolic" if muted else "audio-volume-high-symbolic")

    # -- layout ---------------------------------------------------------------

    def _apply_aspect(self, *_):
        """Keep the surface 16:9 for its width, except in fullscreen. On a
        short window the video yields to the content below it: mpv
        letterboxes inside, which is what a player does anyway.
        Only the height is requested — the area always spans the pane, and
        pinning the width too would lock it to whatever width the last
        layout had (fullscreen included), clipping everything beside it.
        Runs from the area's size_allocate, so it must not re-request the
        same height: that would queue another allocation forever."""
        if self._fullscreen:
            return
        width = self.area.get_width()
        if width <= 0:
            return
        root = self.get_root()
        if isinstance(root, Gtk.Window) and root.is_fullscreen():
            # Mid fullscreen round-trip: the window still has the screen's
            # size, and measuring now bakes the fullscreen height into the
            # request — which then forces the restored window taller. The
            # unfullscreen re-allocation lands the correct number instead.
            return
        height = round(width * ASPECT)
        if root is not None and root.get_height() > 0:
            height = min(height, max(200, round(root.get_height() * 0.62)))
        if self.area.get_size_request()[1] != height:
            self.area.set_size_request(-1, height)

    def set_fullscreen(self, on: bool):
        self._fullscreen = on
        self.area.set_vexpand(on)
        self.fullscreen_btn.set_icon_name("view-restore-symbolic" if on else "view-fullscreen-symbolic")
        # Leaving fullscreen: drop every request now so the oversized one
        # never squeezes the restoring window; the unfullscreen re-allocation
        # re-measures through the area's size_allocate hook.
        self.area.set_size_request(-1, -1)
        if not on:
            GLib.idle_add(self._apply_aspect)

    # -- keys ------------------------------------------------------------------

    def _on_key(self, _ctrl, key, _code, mods):
        if self._embed is None:
            return False
        mpv = self._embed.mpv
        if key in (Gdk.KEY_space, Gdk.KEY_k):
            self.toggle_pause()
        elif key in (Gdk.KEY_Left, Gdk.KEY_h):
            mpv.seek(-5, reference="relative")
        elif key in (Gdk.KEY_Right, Gdk.KEY_l):
            mpv.seek(5, reference="relative")
        elif key in (Gdk.KEY_Up,):
            mpv.volume = min(130, (mpv.volume or 100) + 5)
        elif key in (Gdk.KEY_Down,):
            mpv.volume = max(0, (mpv.volume or 100) - 5)
        elif key in (Gdk.KEY_m,):
            mpv.mute = not mpv.mute
        elif key in (Gdk.KEY_f,):
            self.win.set_player_fullscreen(not self._fullscreen)
        else:
            return False
        return True
