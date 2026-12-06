"""Launching mpv.

Playback stays in an external player, as the original app does: this resolves
the stream through the backend and hands mpv a URL (plus a second input when
YouTube splits audio and video).
"""

from __future__ import annotations

import shutil
import subprocess

MPV_ARGS = [
    "--really-quiet",
    "--no-terminal",
    "--force-media-title={title}",
    "--stream-lavf-o-append=request_size=10485760",
    "--no-ytdl",
]


def find_player(configured: str | None = None) -> str | None:
    for candidate in (configured, "mpv", "vlc"):
        if candidate:
            found = shutil.which(candidate)
            if found:
                return found
    return None


def play(found: str, video_url: str, audio_url: str | None = None, title: str = "", fullscreen: bool = False, audio_only: bool = False, srt_file: str | None = None):
    """Start the player detached from this process."""
    cmd = [found]

    if found.endswith("vlc"):
        cmd += ["--quiet", "--play-and-exit", "--no-video-title-show"]
        if audio_only:
            cmd += ["--no-video"]
        if title:
            cmd += [f"--input-title-format={title}"]
        if fullscreen:
            cmd += ["--fullscreen"]
        if audio_url:
            cmd += [f"--input-slave={audio_url}"]
        if srt_file:
            cmd += [f"--sub-file={srt_file}"]
        cmd.append(video_url)
    else:
        cmd += [arg.format(title=title) for arg in MPV_ARGS]
        if audio_only:
            cmd += ["--no-video"]
        if fullscreen:
            cmd += ["--fullscreen"]
        if srt_file:
            cmd += [f"--sub-file={srt_file}"]
        cmd.append(video_url)
        if audio_url:
            cmd += [f"--audio-file={audio_url}"]

    subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def play_list(found: str, video_urls: list[str], title: str = "", fullscreen: bool = False):
    """One mpv process, many videos: mpv builds its own playlist.

    The URLs must be merged (progressive) streams, since a second audio input
    can only serve the first entry.
    """
    cmd = [found]

    if found.endswith("vlc"):
        cmd += ["--quiet", "--play-and-exit", "--no-video-title-show"]
    else:
        cmd += [arg.format(title=title) for arg in MPV_ARGS]
        if fullscreen:
            cmd += ["--fullscreen"]

    cmd += video_urls

    subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
