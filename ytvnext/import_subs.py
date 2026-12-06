"""Import subscriptions from a logged-in browser session.

The YouTube API wants OAuth for *your own* subscriptions. This path needs
neither an API key nor OAuth: a browser running with its DevTools port open
hands over its already-decrypted YouTube cookies (CDP ``Storage.getCookies``),
yt-dlp scrapes the subscribed-channels feed with them, and the channels are
merged into the shared ``youtube_users.txt``.

The exported cookie file holds a live session (SAPISID, LOGIN_INFO, ...) --
anyone holding it holds the account. It is written 0600 in a temp file and
deleted in a ``finally`` no matter how the import ends.

The DevTools websocket is spoken with plain sockets (RFC 6455 client side:
masked frames, 16/64-bit extended lengths) so the feature adds no
dependencies.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import subprocess
import tempfile

# Browser profile dirs that may hold a live DevToolsActivePort file.
_PORT_FILES = (
    "chromium/DevToolsActivePort",
    "google-chrome/DevToolsActivePort",
    "Chromium/DevToolsActivePort",
    "Google/Chrome/DevToolsActivePort",
)

CHANNEL_ID_RE = re.compile(r"\AUC[\w-]{22}\Z")


class ImportSubsError(Exception):
    """A failure worth showing to the user verbatim."""


def config_dir() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.environ.get("YTV_CONFIG_DIR") or os.path.join(xdg, "youtube-viewer")


def users_file_path() -> str:
    return os.path.join(config_dir(), "youtube_users.txt")


# -- DevTools discovery and CDP ------------------------------------------------


def find_devtools(port_files: list[str] | None = None) -> tuple[int, str] | None:
    """(port, browser websocket path) of a running browser, or None.

    The websocket path changes on every browser restart, so it is always
    read fresh from the port file.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    candidates = port_files or [os.path.join(xdg, p) for p in _PORT_FILES]
    for path in candidates:
        try:
            with open(path, encoding="ascii") as fh:
                lines = [line.strip() for line in fh if line.strip()]
        except OSError:
            continue
        if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith("/devtools/"):
            return int(lines[0]), lines[1]
    return None


def _ws_send_text(sock: socket.socket, text: str) -> None:
    """One masked text frame (client frames must be masked, RFC 6455 5.1)."""
    payload = text.encode()
    header = bytearray([0x81])  # FIN + text
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < (1 << 16):
        header.append(0x80 | 126)
        header += struct.pack("!H", n)
    else:
        header.append(0x80 | 127)
        header += struct.pack("!Q", n)
    mask = os.urandom(4)
    header += mask
    sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


class _WsReader:
    """Reassembles server (unmasked) frames into whole text messages."""

    def __init__(self, sock: socket.socket, initial: bytes = b""):
        self._sock = sock
        self._buf = bytearray(initial)

    def _need(self, n: int) -> None:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise ImportSubsError("the DevTools connection closed early")
            self._buf += chunk

    def recv_message(self) -> str:
        data = bytearray()
        while True:
            self._need(2)
            b0, b1 = self._buf[0], self._buf[1]
            fin, opcode = b0 & 0x80, b0 & 0x0F
            masked, length = b1 & 0x80, b1 & 0x7F
            off = 2
            if length == 126:
                self._need(4)
                length = struct.unpack("!H", self._buf[2:4])[0]
                off = 4
            elif length == 127:
                self._need(10)
                length = struct.unpack("!Q", self._buf[2:10])[0]
                off = 10
            key = None
            if masked:
                self._need(off + 4)
                key = self._buf[off:off + 4]
                off += 4
            self._need(off + length)
            payload = bytearray(self._buf[off:off + length])
            if key is not None:
                for i in range(length):
                    payload[i] ^= key[i % 4]
            del self._buf[:off + length]
            if opcode == 0x8:
                raise ImportSubsError("the DevTools connection was closed")
            if opcode in (0x9, 0xA):  # ping/pong: not our business
                continue
            if opcode in (0x1, 0x2):
                data += payload
                if fin:
                    return bytes(data).decode(errors="replace")


def cdp_get_cookies(port: int, ws_path: str, timeout: float = 30.0) -> list[dict]:
    """Ask the live browser for its decrypted cookies via CDP."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {ws_path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(request.encode())

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ImportSubsError("the DevTools port refused the websocket upgrade")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise ImportSubsError("the DevTools port did not switch to websocket")

        reader = _WsReader(sock, rest)
        _ws_send_text(sock, json.dumps({"id": 1, "method": "Storage.getCookies"}))
        while True:
            msg = json.loads(reader.recv_message())
            if msg.get("id") == 1:
                if "error" in msg:
                    raise ImportSubsError(f"DevTools: {msg['error'].get('message', 'failed')}")
                return msg.get("result", {}).get("cookies", [])
    finally:
        try:
            sock.close()
        except OSError:
            pass


# -- cookies -> Netscape file --------------------------------------------------


def cookies_to_netscape(cookies: list[dict]) -> str:
    """Netscape-format cookie text, YouTube domains only.

    Two parser traps inside yt-dlp's http.cookiejar: domains must start with
    a dot, and stray Google-domain cookies (mail.google.com COMPASS) trip the
    same "invalid Netscape format" error -- so only *.youtube.com survives.
    """
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = (c.get("domain") or "").lower()
        if not domain.endswith("youtube.com"):
            continue
        if not domain.startswith("."):
            domain = "." + domain
        expiry = int(c.get("expires") or 0)
        if expiry < 0:
            expiry = 0  # session cookie
        lines.append("\t".join([
            domain, "TRUE", "/",
            "TRUE" if c.get("secure") else "FALSE",
            str(expiry),
            c.get("name") or "", c.get("value") or "",
        ]))
    return "\n".join(lines) + "\n"


# -- scraping and merging ------------------------------------------------------


def scrape_subscribed_channels(cookie_file: str, ytdlp: str = "yt-dlp",
                               timeout: float = 300.0) -> list[tuple[str, str]]:
    """[(channel_id, title)] from the subscribed-channels feed.

    Never pipe/truncate yt-dlp's output: a SIGPIPE mid-run silently cuts the
    list short. Read it all, then filter.
    """
    cmd = [
        ytdlp, "--flat-playlist",
        "--print", "%(id)s\t%(title)s",
        "--cookies", cookie_file,
        "https://www.youtube.com/feed/channels",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ImportSubsError("yt-dlp is not installed") from exc
    except subprocess.TimeoutExpired:
        raise ImportSubsError("yt-dlp timed out scraping the subscriptions feed") from None

    channels = []
    for line in proc.stdout.splitlines():
        channel_id, _, title = line.partition("\t")
        if CHANNEL_ID_RE.match(channel_id.strip()):
            channels.append((channel_id.strip(), title.strip() or channel_id.strip()))
    if not channels:
        detail = (proc.stderr or "").strip().splitlines()
        hint = f": {detail[-1][:120]}" if detail else ""
        raise ImportSubsError(
            "yt-dlp found no subscribed channels -- the browser session may not "
            f"be signed in to YouTube{hint}")
    return channels


def merge_channels(channels: list[tuple[str, str]],
                   users_path: str | None = None) -> tuple[int, int]:
    """Append channels not already saved. Returns (added, total)."""
    path = users_path or users_file_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)

    existing, existing_ids = [], set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.rstrip("\n")
                if not line.strip():
                    continue
                existing.append(line)
                if not line.lstrip().startswith("#"):  # comments are kept, not counted
                    existing_ids.add(line.split(" ", 1)[0])

    added = 0
    for channel_id, name in channels:
        if channel_id in existing_ids:
            continue
        existing.append(f"{channel_id} {name}")
        existing_ids.add(channel_id)
        added += 1

    if added:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(existing) + "\n")
        os.replace(tmp, path)
    return added, len(existing_ids)


# -- orchestration --------------------------------------------------------------


def import_from_browser() -> dict:
    """Full import. Raises ImportSubsError with a user-facing message."""
    devtools = find_devtools()
    if devtools is None:
        raise ImportSubsError(
            "no running browser with a DevTools port was found "
            "(start the browser with --remote-debugging-port)")
    port, ws_path = devtools

    cookies = cdp_get_cookies(port, ws_path)
    if not any((c.get("domain") or "").endswith("youtube.com") for c in cookies):
        raise ImportSubsError("the browser has no YouTube cookies -- sign in to "
                              "youtube.com in that browser first")

    fd, cookie_file = tempfile.mkstemp(prefix="ytv-subs-cookies-", suffix=".txt")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(cookies_to_netscape(cookies))
        channels = scrape_subscribed_channels(cookie_file)
    finally:
        try:
            os.unlink(cookie_file)
        except OSError:
            pass

    added, total = merge_channels(channels)
    return {"channels": len(channels), "added": added, "total": total}
