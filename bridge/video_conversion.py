"""Videos in formats a network can't play, converted to MP4. The same file in
matrix-appservice-activitypub, -atproto and -nostr.

A video posted in a format a network's apps can't play (a QuickTime .mov,
say, or WebM on Bluesky) is converted to MP4 (H.264 video, AAC audio)
before it's published there, when it is no larger than the bridge's
``video_conversion_max_mb`` setting. Otherwise it goes out as it is, and
the bridge says in the post's thread that people there may not be able to
watch it.

Several bridges may need the same video converted. Like a decrypted copy
of an encrypted file, one converted copy is made and shared: the bridges
listed in ``encrypted_media.bridges`` take turns in that order. The one
that converts first announces with an ``ANNOUNCE_TYPE`` event related to
the post (``ANNOUNCE_TYPE`` as its rel_type too) that it's on it (no
``url``), then announces the MP4's ``url`` (or ``failed``). A later bridge
that needs the copy waits for that announcement instead of converting
again. Announcement content:

    {"m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": <post>},
     "source_url": <the post's mxc>, "url": <the MP4's mxc>,
     "info": {"mimetype": "video/mp4", "size": ..., "w": ..., "h": ...,
              "duration": <ms>}}

Each bridge remembers "source mxc -> MP4 mxc" under ``RECORD_KEY`` in its
key-value store, so a video is converted once however often it's posted.

Conversions take turns: one at a time per bridge, the rest queued in the
order they came, at most ``_MAX_WAITING`` of them; past that a video isn't
converted. ffmpeg runs at a low priority on at most ``_THREADS`` threads, so
a busy queue doesn't starve the bridge or the homeserver.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

ANNOUNCE_TYPE = "software.haven.converted_video"
RECORD_KEY = "converted_video:{}"
MP4 = "video/mp4"

# What each network's apps play. Bluesky's video embed takes only MP4;
# fediverse servers and Nostr clients mostly show video with the browser's
# own player, which plays MP4 and WebM everywhere.
PLAYABLE = {
    "bluesky": frozenset({MP4}),
    "fediverse": frozenset({MP4, "video/webm"}),
    "nostr": frozenset({MP4, "video/webm"}),
}
NETWORK_NAMES = {"bluesky": "Bluesky", "fediverse": "the fediverse", "nostr": "Nostr"}

# The longest a conversion may take, and the largest MP4 kept.
_TIMEOUT_SECONDS = 300
_MAX_OUTPUT_BYTES = 100 * 1024 * 1024
_PROBE_TIMEOUT_SECONDS = 30
# One conversion at a time, this many more waiting at most.
_MAX_WAITING = 20
_THREADS = 2
_turn = asyncio.Semaphore(1)
_waiting = 0


def base_mime(mime: str | None) -> str:
    return (mime or "").split(";", 1)[0].strip().lower()


def is_video(content: dict) -> bool:
    """Whether a Matrix event's content is a video: ``m.video``, or a file
    whose mimetype is ``video/...``."""
    info = content.get("info") if isinstance(content.get("info"), dict) else {}
    return content.get("msgtype") == "m.video" or base_mime(info.get("mimetype")).startswith("video/")


def playable(network: str, mime: str | None) -> bool:
    """Whether ``network``'s apps play a video of type ``mime``."""
    return base_mime(mime) in PLAYABLE[network]


def max_bytes(max_mb: float | int | None) -> int:
    """The ``video_conversion_max_mb`` setting in bytes; 0 when off."""
    try:
        value = float(max_mb or 0)
    except (TypeError, ValueError):
        return 0
    return int(value * 1024 * 1024) if value > 0 else 0


def should_convert(network: str, mime: str | None, size: int | None, max_mb: float | int | None) -> bool:
    """Whether a video of type ``mime`` and ``size`` bytes is converted for
    ``network``: not playable there, and no larger than the setting. An
    unknown size counts as too large to risk."""
    limit = max_bytes(max_mb)
    return bool(limit) and not playable(network, mime) and size is not None and 0 < size <= limit


def notice_text(network: str) -> str:
    """What the bridge says in the post's thread about a video it published
    unconverted."""
    return (
        f"Your video isn't in a format compatible with {NETWORK_NAMES[network]}, "
        "so people there may not be able to watch it."
    )


def mp4_filename(filename: str | None) -> str:
    """``filename`` with an .mp4 extension in place of its own."""
    stem = (filename or "").rsplit(".", 1)[0] if "." in (filename or "") else (filename or "")
    return f"{stem or 'video'}.mp4"


@dataclass(frozen=True)
class ConvertedVideo:
    data: bytes
    width: int | None
    height: int | None
    duration_ms: int | None

    def info(self) -> dict:
        """As a Matrix ``info`` object."""
        info: dict = {"mimetype": MP4, "size": len(self.data)}
        if self.width and self.height:
            info["w"], info["h"] = self.width, self.height
        if self.duration_ms:
            info["duration"] = self.duration_ms
        return info


async def convert_to_mp4(data: bytes) -> ConvertedVideo | None:
    """``data`` (a video in any format ffmpeg reads) as an MP4 with H.264
    video and AAC audio, for every network. H.264 video and AAC (or no)
    audio are only repackaged, without re-encoding; anything else is
    re-encoded. ``None`` if it can't be done: ffmpeg not installed, a file
    it can't read, a timeout, an MP4 over 100 MB, or too many videos
    already waiting their turn."""
    global _waiting
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        logger.info("ffmpeg isn't installed: videos aren't converted")
        return None
    if _waiting >= _MAX_WAITING:
        logger.warning("%d videos are already waiting to be converted: not converting another", _waiting)
        return None
    _waiting += 1
    try:
        await _turn.acquire()
    finally:
        _waiting -= 1
    try:
        return await _convert(ffmpeg, ffprobe, data)
    finally:
        _turn.release()


async def _convert(ffmpeg: str, ffprobe: str, data: bytes) -> ConvertedVideo | None:
    with tempfile.TemporaryDirectory() as tmp:
        source, output = Path(tmp) / "source", Path(tmp) / "out.mp4"
        await asyncio.to_thread(source.write_bytes, data)
        probe = await _probe(ffprobe, source)
        if probe is None:
            return None
        video, audio = probe
        if video is None:
            return None  # no picture at all
        copy_video = video.get("codec_name") == "h264" and video.get("pix_fmt") in ("yuv420p", "yuvj420p")
        copy_audio = audio is None or audio.get("codec_name") == "aac"
        nice = shutil.which("nice")
        command = ([nice, "-n", "10"] if nice else []) + [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-threads", str(_THREADS),
            "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", "-map_metadata", "-1",
            "-threads", str(_THREADS)]
        if copy_video:
            command += ["-c:v", "copy"]
        else:
            # H.264 in yuv420p needs even dimensions.
            command += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2:out_range=tv,format=yuv420p"]
        command += ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "128k"]
        command += ["-movflags", "+faststart", "-f", "mp4", str(output)]
        if not await _run(command, _TIMEOUT_SECONDS):
            return None
        try:
            size = output.stat().st_size
        except OSError:
            return None
        if not size or size > _MAX_OUTPUT_BYTES:
            logger.info("A converted video was empty or over 100 MB (%d bytes)", size)
            return None
        converted = await asyncio.to_thread(output.read_bytes)
        result = await _probe(ffprobe, output)
    width = height = duration_ms = None
    if result is not None and result[0] is not None:
        stream = result[0]
        width, height = _int(stream.get("width")), _int(stream.get("height"))
        seconds = stream.get("duration_seconds")
        duration_ms = int(seconds * 1000) if isinstance(seconds, float) and seconds > 0 else None
    return ConvertedVideo(converted, width, height, duration_ms)


def _int(value) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


async def _probe(ffprobe: str, path: Path) -> tuple[dict | None, dict | None] | None:
    """The first video and audio streams of ``path`` (the video's with the
    file's duration as ``duration_seconds``), or ``None`` if ffprobe can't
    read it."""
    command = [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,codec_name,pix_fmt,width,height",
               "-show_entries", "format=duration", "-of", "json", str(path)]
    out = await _run(command, _PROBE_TIMEOUT_SECONDS, capture=True)
    if not out:
        return None
    try:
        parsed = json.loads(out)
    except ValueError:
        return None
    streams = parsed.get("streams") if isinstance(parsed, dict) else None
    if not isinstance(streams, list):
        return None
    video = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)
    if video is not None:
        try:
            video = dict(video, duration_seconds=float((parsed.get("format") or {}).get("duration")))
        except (TypeError, ValueError):
            pass
    return video, audio


async def _run(command: list[str], timeout: float, *, capture: bool = False):
    """Runs ``command``: its output if ``capture``, else whether it worked."""
    tool = next((Path(c).name for c in command if Path(c).name.startswith("ff")), command[0])
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        logger.warning("Could not run %s", command[0], exc_info=True)
        return None if capture else False
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        raise
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        logger.warning("%s took longer than %ss", tool, timeout)
        return None if capture else False
    if process.returncode != 0:
        logger.warning("%s failed: %s", tool, (stderr or b"").decode(errors="replace")[:500])
        return None if capture else False
    return stdout.decode(errors="replace") if capture else True
