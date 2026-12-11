"""Embedded playback: libmpv rendering into a Gtk.GLArea.

python-mpv drives the player core, but its render-context wrapper is
incomplete (get_info is a stub and the update callback needs a raw function
pointer), so the render API itself is called through cffi against the same
libmpv python-mpv loaded. This is the mechanism Celluloid uses — with one
lesson learned the hard way: the core must run with ``vo=libmpv``. That VO
has no probe function, so mpv never picks it on its own, and frames quietly
go to a window (or nowhere) instead of to the render context.

Every GLArea frame asks mpv to draw the current video frame into its FBO;
the render context's update callback (fired on an mpv thread) schedules the
next redraw through GLib.idle_add.
"""

from __future__ import annotations

import ctypes

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk  # noqa: E402

from . import log

# mpv_render_param types (mpv/render.h) and the one GL enum we need.
API_TYPE = 1
OPENGL_INIT = 2
OPENGL_FBO = 3
FLIP_Y = 4
GL_DRAW_FRAMEBUFFER_BINDING = 0x8CA6

_CDEF = """
typedef struct mpv_handle mpv_handle;
typedef struct mpv_render_context mpv_render_context;
typedef struct { int type; void *data; } mpv_render_param;
typedef struct { void *(*get_proc_address)(void *ctx, const char *name);
                 void *get_proc_address_ctx; } mpv_opengl_init_params;
typedef struct { int fbo; int w; int h; int internal_format; } mpv_opengl_fbo;
int mpv_render_context_create(mpv_render_context **res, mpv_handle *mpv,
                              mpv_render_param *params);
int mpv_render_context_set_update_callback(mpv_render_context *ctx,
    void (*update)(void *fp), void *update_fp);
int mpv_render_context_render(mpv_render_context *ctx, mpv_render_param *params);
void mpv_render_context_free(mpv_render_context *ctx);
const char *mpv_error_string(int error);
void *eglGetProcAddress(const char *name);
void glGetIntegerv(int pname, int *data);
"""

_lib = None  # (ffi, libmpv, libEGL, libGL) once loaded


def _load():
    """dlopen libmpv (and the GL helpers) once; raise if unavailable."""
    global _lib
    if _lib is None:
        from cffi import FFI

        ffi = FFI()
        ffi.cdef(_CDEF)
        try:
            mpv_lib = ffi.dlopen("libmpv.so.2")
        except OSError:
            mpv_lib = ffi.dlopen("libmpv.so")
        _lib = (ffi, mpv_lib, ffi.dlopen("libEGL.so.1"), ffi.dlopen("libGL.so.1"))
    return _lib


def available() -> bool:
    """True when this interpreter can drive an embedded mpv."""
    try:
        _load()
        import mpv  # noqa: F401
    except Exception:  # noqa: BLE001 - any missing piece disables the embed
        return False
    return True


class MpvEmbed:
    """One mpv core plus its GL render context, bound to one GLArea.

    Create it as soon as the GLArea exists: it wires the realize/render/
    destroy signals itself. The core is created immediately so that
    `play()` works no matter when the area happens to be realized.
    """

    def __init__(self, area: Gtk.GLArea):
        _load()
        import mpv

        self._ffi, self._mpv_lib, self._egl, self._gl = _lib
        self.area = area
        self._rctx = None
        self._alive = True
        self._redraw_pending = False
        self._keepalive: list = []

        self.mpv = mpv.MPV(
            ytdl=False,
            terminal="no",
            msg_level="all=error",
            keep_open="yes",
            idle="yes",
            vo="libmpv",
        )

        area.connect("realize", self._on_realize)
        area.connect("render", self._on_render)
        area.connect("destroy", self._on_destroy)
        # The loading chip realizes the area well before play() gets here;
        # a signal that already fired will never fire again, so create the
        # context now instead of waiting for it.
        if area.get_realized():
            self._on_realize(area)

    # -- render context ------------------------------------------------------

    def _on_realize(self, area):
        area.make_current()
        self._create_context()

    def _create_context(self):
        if self._rctx is not None or not self._alive:
            return
        ffi, lib = self._ffi, self._mpv_lib

        @ffi.callback("void *(void *, const char *)")
        def _get_proc(_ctx, name):
            return self._egl.eglGetProcAddress(name)

        init = ffi.new("mpv_opengl_init_params *")
        init.get_proc_address = _get_proc
        init.get_proc_address_ctx = ffi.NULL
        api = ffi.new("char[]", b"opengl")
        params = ffi.new("mpv_render_param[3]", [
            {"type": API_TYPE, "data": api},
            {"type": OPENGL_INIT, "data": init},
            {"type": 0, "data": ffi.NULL},
        ])
        self._keepalive.extend([_get_proc, init, api, params])

        res = ffi.new("mpv_render_context **")
        handle = ctypes.cast(self.mpv.handle, ctypes.c_void_p).value
        rc = lib.mpv_render_context_create(res, ffi.cast("mpv_handle *", handle), params)
        if rc < 0:
            log.warn(f"embed: render context failed: {ffi.string(lib.mpv_error_string(rc))}")
            return
        self._rctx = res[0]

        update = ffi.callback("void(void *)", self._on_update)
        self._keepalive.append(update)
        lib.mpv_render_context_set_update_callback(self._rctx, update, ffi.NULL)
        self._start_ticks()

    def _on_update(self, _fp):
        # Runs on an mpv thread: only ever touch GLib's scheduler here.
        if not self._redraw_pending:
            self._redraw_pending = True
            GLib.idle_add(self._schedule_draw)

    def _start_ticks(self):
        """mpv's update callback alone has proven unreliable across backends
        (the prototype only drew frames with a timer), so keep a 33ms pulse
        going while the render context is alive. Rendering an unchanged
        frame is cheap."""

        def tick():
            if not self._alive or self._rctx is None:
                return GLib.SOURCE_REMOVE
            if self.area.get_realized() and self.area.get_mapped():
                self.area.queue_draw()
            return GLib.SOURCE_CONTINUE

        GLib.timeout_add(33, tick)

    def _schedule_draw(self):
        self._redraw_pending = False
        if self._alive and self.area.get_realized():
            self.area.queue_draw()
        return GLib.SOURCE_REMOVE

    def _on_render(self, area, _context):
        if self._rctx is None:
            self._create_context()
            if self._rctx is None:
                return False
        ffi = self._ffi
        buf = ffi.new("int *")
        self._gl.glGetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, buf)
        fbo = ffi.new("mpv_opengl_fbo *")
        # The GLArea framebuffer is device pixels (allocation x scale
        # factor); mpv must be told that size or on a scaled display
        # (e.g. 2x on a Retina MacBook) it draws into the bottom-left
        # quarter at logical size and the video never spans the area.
        scale = area.get_scale_factor()
        fbo.fbo, fbo.internal_format = buf[0], 0
        fbo.w, fbo.h = area.get_width() * scale, area.get_height() * scale
        flip = ffi.new("int *", 1)
        params = ffi.new("mpv_render_param[3]", [
            {"type": OPENGL_FBO, "data": fbo},
            {"type": FLIP_Y, "data": flip},
            {"type": 0, "data": ffi.NULL},
        ])
        self._mpv_lib.mpv_render_context_render(self._rctx, params)
        return True

    def _on_destroy(self, _area):
        self._alive = False
        if self._rctx is not None:
            self._mpv_lib.mpv_render_context_free(self._rctx)
            self._rctx = None
        try:
            self.mpv.terminate()
        except Exception:  # noqa: BLE001 - teardown must not raise
            pass
        self._keepalive.clear()

    # -- playback ------------------------------------------------------------

    def play(self, url, audio_url=None, title=None, sub_file=None, audio_only=False):
        """Start one file. Split streams ride the `audio-files` property."""
        # No media-title: once a file is loaded mpv 0.42 rejects writes to it
        # (PROPERTY_ERROR), and nothing in this window displays it anyway.
        self.mpv.audio_files = [audio_url] if audio_url else []
        self.mpv.sub_files = [sub_file] if sub_file else []
        # A previous file may have been paused when it stopped; a fresh play
        # must never start frozen.
        self.mpv.pause = False
        # The "video" property is a tri-state flag: python-mpv sends bools as
        # "yes"/"no" strings through a path mpv rejects, and mpv 0.42 itself
        # rejects "yes" — "auto" is how you say "video on".
        self.mpv.video = "no" if audio_only else "auto"
        self.mpv.loadfile(url)

    def stop(self):
        try:
            self.mpv.stop()
        except Exception:  # noqa: BLE001 - core may already be gone
            pass

    def observe(self, name, callback):
        """Observe an mpv property; `callback(value)` always runs on the main thread."""

        def relay(_name, value):
            GLib.idle_add(lambda: (callback(value), False)[1])

        # A bound method would break python-mpv's unobserve bookkeeping;
        # a plain lambda keeps it happy.
        self.mpv.property_observer(name)(relay)
