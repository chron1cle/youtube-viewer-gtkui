"""A single logging entry point for the app.

`GLib.log_writer` is not introspectable and `GLib.LOG_MESSAGE_*` does not exist,
so the obvious-looking GLib calls raise AttributeError - usually inside an error
handler, which replaces the real problem with a second one. Python's `logging`
is available everywhere and keeps the call sites short.
"""

from __future__ import annotations

import logging
import os
import sys

_ROOT = "ytv"
_configured = False


def _configure() -> None:
    global _configured
    if _configured:
        return
    _configured = True

    level = logging.DEBUG if os.environ.get("YTV_DEBUG") else logging.WARNING
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    root = logging.getLogger(_ROOT)
    root.setLevel(level)
    root.addHandler(handler)
    root.propagate = False


def get(name: str = "") -> logging.Logger:
    _configure()
    return logging.getLogger(f"{_ROOT}.{name}" if name else _ROOT)


def debug(message: str) -> None:
    get().debug("%s", message)


def info(message: str) -> None:
    get().info("%s", message)


def warn(message: str) -> None:
    get().warning("%s", message)


def error(message: str) -> None:
    get().error("%s", message)
