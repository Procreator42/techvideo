"""YouTube format inspection and temporary download/merge via yt-dlp + ffmpeg."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yt_dlp

logger = logging.getLogger(__name__)


class _YdlLogger:
    """Forward yt-dlp warnings and errors into standard Python logging."""

    def debug(self, msg: str) -> None:
        if msg.startswith("[debug] "):
            return
        logger.debug("yt-dlp: %s", msg)

    def warning(self, msg: str) -> None:
        logger.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        logger.error("yt-dlp: %s", msg)

YOUTUBE_URL_RE = re.compile(
    r"https?://(?:(?:www|m|music)\.)?(?:youtube\.com/(?:watch\?[^\s]+|shorts/[^\s]+|live/[^\s]+)|youtu\.be/[^\s]+)",
    re.IGNORECASE,
)

AUDIO_TIERS: tuple[tuple[str, str, int], ...] = (
    ("a_64", "Audio Low (64k MP3)", 64),
    ("a_128", "Audio Medium (128k MP3)", 128),
    ("a_320", "Audio High (320k MP3)", 320),
)


class YouTubeError(Exception):
    """Raised when inspecting or downloading a YouTube link fails."""


class FileTooLargeError(YouTubeError):
    """Raised when the resulting file exceeds Telegram's 2 GB upload ceiling."""


@dataclass(frozen=True, slots=True)
class FormatOption:
    """A selectable quality option presented to the user."""

    id: str
    kind: str  # "video" or "audio"
    label: str
    format_spec: str
    audio_bitrate: int | None = None
    height: int | None = None
    est_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict for SQLite job storage."""
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "format_spec": self.format_spec,
            "audio_bitrate": self.audio_bitrate,
            "height": self.height,
            "est_bytes": self.est_bytes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FormatOption:
        """Deserialize from SQLite job JSON."""
        return cls(
            id=str(data["id"]),
            kind=str(data["kind"]),
            label=str(data["label"]),
            format_spec=str(data["format_spec"]),
            audio_bitrate=data.get("audio_bitrate"),
            height=data.get("height"),
            est_bytes=data.get("est_bytes"),
        )


@dataclass(frozen=True, slots=True)
class VideoInspection:
    """Metadata and available quality choices for a YouTube URL."""

    url: str
    title: str
    uploader: str | None
    duration: int | None
    options: list[FormatOption]


@dataclass(frozen=True, slots=True)
class DownloadedMedia:
    """Downloaded temporary media file and metadata ready for Telegram upload."""

    file_path: Path
    thumb_path: Path | None
    kind: str  # "video" or "audio"
    title: str
    uploader: str | None
    duration: int
    width: int
    height: int
    size_bytes: int


def extract_youtube_url(text: str) -> str | None:
    """Return the first YouTube URL found in message text, if any."""
    match = YOUTUBE_URL_RE.search(text.strip())
    return match.group(0) if match else None


def format_bytes(num_bytes: int | None) -> str:
    """Format a byte count into a compact human-readable string."""
    if not num_bytes or num_bytes <= 0:
        return "size N/A"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit in ("B", "KB"):
                return f"{size:.0f} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def format_duration(seconds: int | None) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    if not seconds or seconds <= 0:
        return "0:00"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _estimate_stream_bytes(fmt: dict[str, Any], duration: int | None) -> int | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if isinstance(size, (int, float)) and size > 0:
        return int(size)
    tbr = fmt.get("tbr")
    if isinstance(tbr, (int, float)) and tbr > 0 and duration and duration > 0:
        return int((tbr * 1000 / 8) * duration)
    return None


def _pick_best_audio_bytes(formats: list[dict[str, Any]], duration: int | None) -> int | None:
    audio_sizes: list[int] = []
    for fmt in formats:
        if fmt.get("vcodec") == "none" and fmt.get("acodec") not in (None, "none"):
            est = _estimate_stream_bytes(fmt, duration)
            if est:
                audio_sizes.append(est)
    return max(audio_sizes) if audio_sizes else None


def _build_options(info: dict[str, Any], max_bytes: int) -> list[FormatOption]:
    formats: list[dict[str, Any]] = info.get("formats") or []
    raw_duration = info.get("duration")
    duration = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None

    options: list[FormatOption] = []

    # 1. Audio options (Low -> High)
    for opt_id, label, bitrate in AUDIO_TIERS:
        est_audio = int((bitrate * 1000 / 8) * duration) if duration else None
        if est_audio is not None and est_audio > max_bytes:
            continue
        size_hint = format_bytes(est_audio)
        options.append(
            FormatOption(
                id=opt_id,
                kind="audio",
                label=f"{label} (~{size_hint})" if est_audio else label,
                format_spec="bestaudio/best",
                audio_bitrate=bitrate,
                est_bytes=est_audio,
            )
        )

    # 2. Video options grouped by resolution height (Low -> High)
    best_audio_bytes = _pick_best_audio_bytes(formats, duration) or 0
    by_height: dict[int, int | None] = {}

    for fmt in formats:
        vcodec = fmt.get("vcodec")
        height = fmt.get("height")
        if not vcodec or vcodec == "none" or not isinstance(height, int) or height < 144:
            continue

        video_est = _estimate_stream_bytes(fmt, duration)
        if video_est is not None:
            # If the format has no audio track, add best audio stream estimate.
            has_audio = fmt.get("acodec") not in (None, "none")
            total_est = video_est if has_audio else (video_est + best_audio_bytes)
        else:
            total_est = None

        prev = by_height.get(height)
        if height not in by_height:
            by_height[height] = total_est
        elif total_est is not None and (prev is None or total_est < prev):
            # Prefer smaller/more compatible stream estimate when multiple codecs exist.
            by_height[height] = total_est

    for height in sorted(by_height):
        est_bytes = by_height[height]
        if est_bytes is not None and est_bytes > max_bytes:
            continue
        size_text = f" (~{format_bytes(est_bytes)})" if est_bytes else ""
        options.append(
            FormatOption(
                id=f"v_{height}",
                kind="video",
                label=f"Video {height}p{size_text}",
                format_spec=(
                    f"bestvideo[height={height}][ext=mp4]+bestaudio[ext=m4a]/"
                    f"bestvideo[height={height}]+bestaudio/"
                    f"best[height<={height}]"
                ),
                height=height,
                est_bytes=est_bytes,
            )
        )

    return options


def _preferred_js_runtimes() -> dict[str, dict[str, Any]]:
    """Prefer low-memory QuickJS when installed, falling back to Deno."""
    if shutil.which("qjs"):
        return {"quickjs": {}}
    if shutil.which("deno"):
        return {"deno": {}}
    return {"quickjs": {}, "deno": {}}


def _base_ydl_opts(
    cookies_file: Path | None = None,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": False,
        "logger": _YdlLogger(),
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 3,
        "js_runtimes": _preferred_js_runtimes(),
    }
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        opts["cachedir"] = str(cache_dir)
    if cookies_file and cookies_file.is_file():
        opts["cookiefile"] = str(cookies_file)
    return opts


def _inspect_sync(
    url: str,
    max_bytes: int,
    cookies_file: Path | None = None,
    cache_dir: Path | None = None,
) -> VideoInspection:
    ydl_opts = _base_ydl_opts(cookies_file=cookies_file, cache_dir=cache_dir)
    ydl_opts["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        raise YouTubeError(f"Could not read YouTube link: {exc}") from exc

    if not isinstance(info, dict):
        raise YouTubeError("Unexpected metadata returned by yt-dlp.")

    if info.get("_type") == "playlist" and info.get("entries"):
        first = next((e for e in info["entries"] if e), None)
        if not isinstance(first, dict):
            raise YouTubeError("Playlist contains no playable videos.")
        info = first

    title = str(info.get("title") or "YouTube Media").strip()
    uploader = str(info.get("uploader") or info.get("channel") or "").strip() or None
    raw_duration = info.get("duration")
    duration = int(raw_duration) if isinstance(raw_duration, (int, float)) and raw_duration > 0 else None
    options = _build_options(info, max_bytes=max_bytes)

    if not options:
        raise YouTubeError("No downloadable formats found within the 2 GB Telegram limit.")

    return VideoInspection(
        url=str(info.get("webpage_url") or url),
        title=title,
        uploader=uploader,
        duration=duration,
        options=options,
    )


async def inspect_youtube(
    url: str,
    max_bytes: int,
    cookies_file: Path | None = None,
    cache_dir: Path | None = None,
) -> VideoInspection:
    """Inspect a YouTube link without downloading any media."""
    return await asyncio.to_thread(_inspect_sync, url, max_bytes, cookies_file, cache_dir)


def _find_downloaded_file(temp_dir: Path, kind: str) -> Path:
    """Locate the final media file produced in temp_dir."""
    preferred_exts = {".mp3", ".m4a", ".opus"} if kind == "audio" else {".mp4", ".mkv", ".webm"}
    thumb_exts = {".jpg", ".jpeg", ".png", ".webp"}

    candidates = [
        p
        for p in temp_dir.iterdir()
        if p.is_file()
        and p.suffix.lower() not in thumb_exts
        and not p.name.endswith(".part")
        and not p.name.endswith(".ytdl")
    ]
    if not candidates:
        raise YouTubeError("Download finished but no output media file was created.")

    preferred = [p for p in candidates if p.suffix.lower() in preferred_exts]
    pool = preferred or candidates
    return max(pool, key=lambda p: p.stat().st_size)


def _find_thumbnail(temp_dir: Path) -> Path | None:
    """Locate a downloaded thumbnail image if present."""
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        matches = list(temp_dir.glob(f"*{ext}"))
        if matches:
            return matches[0]
    return None


def _download_sync(
    url: str,
    option: FormatOption,
    temp_dir: Path,
    max_bytes: int,
    progress_callback: Callable[[int, int | None], None] | None = None,
    postprocess_callback: Callable[[], None] | None = None,
    cookies_file: Path | None = None,
    cache_dir: Path | None = None,
) -> DownloadedMedia:
    outtmpl = str(temp_dir / "media.%(ext)s")

    def _hook(status: dict[str, Any]) -> None:
        state = status.get("status")
        if state == "downloading" and progress_callback is not None:
            downloaded = int(status.get("downloaded_bytes") or 0)
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            progress_callback(downloaded, int(total) if total else None)

    def _pp_hook(status: dict[str, Any]) -> None:
        if status.get("status") == "started" and postprocess_callback is not None:
            postprocess_callback()

    ydl_opts = _base_ydl_opts(cookies_file=cookies_file, cache_dir=cache_dir)
    ydl_opts.update(
        {
            "format": option.format_spec,
            "outtmpl": outtmpl,
            "writethumbnail": True,
            "progress_hooks": [_hook],
            "postprocessor_hooks": [_pp_hook],
            "concurrent_fragment_downloads": 8,
        }
    )

    if option.kind == "audio":
        bitrate = str(option.audio_bitrate or 128)
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": bitrate,
            },
            {"key": "FFmpegMetadata"},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
        ]
    else:
        ydl_opts["merge_output_format"] = "mp4"
        ydl_opts["postprocessors"] = [
            {"key": "FFmpegMetadata"},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg"},
        ]

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as exc:
        raise YouTubeError(f"Download failed: {exc}") from exc

    if not isinstance(info, dict):
        raise YouTubeError("Download did not return media metadata.")

    file_path = _find_downloaded_file(temp_dir, option.kind)
    size_bytes = os.path.getsize(file_path)
    if size_bytes > max_bytes:
        raise FileTooLargeError(
            f"Downloaded file is {format_bytes(size_bytes)}, which exceeds Telegram's 2 GB bot upload limit."
        )

    thumb_path = _find_thumbnail(temp_dir)
    # Convert webp thumbnails if converter didn't run on a fallback format
    if thumb_path and thumb_path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        thumb_path = None

    title = str(info.get("title") or "YouTube Media").strip()
    uploader = str(info.get("uploader") or info.get("channel") or "").strip() or None
    duration = int(info.get("duration") or 0)
    width = int(info.get("width") or 0)
    height = int(info.get("height") or option.height or 0)

    return DownloadedMedia(
        file_path=file_path,
        thumb_path=thumb_path,
        kind=option.kind,
        title=title,
        uploader=uploader,
        duration=duration,
        width=width,
        height=height,
        size_bytes=size_bytes,
    )


async def download_format(
    url: str,
    option: FormatOption,
    temp_dir: Path,
    max_bytes: int,
    progress_callback: Callable[[int, int | None], None] | None = None,
    postprocess_callback: Callable[[], None] | None = None,
    cookies_file: Path | None = None,
    cache_dir: Path | None = None,
) -> DownloadedMedia:
    """Download and merge/convert the selected format inside temp_dir."""
    return await asyncio.to_thread(
        _download_sync,
        url,
        option,
        temp_dir,
        max_bytes,
        progress_callback,
        postprocess_callback,
        cookies_file,
        cache_dir,
    )
