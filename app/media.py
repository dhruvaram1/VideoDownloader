"""Media inspection, resolution discovery, MP4 download, and temp cleanup."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import imageio_ffmpeg
import yt_dlp

from app.security import (
    PLATFORM_LABELS,
    URLValidationError,
    fetch_following_safe_redirects,
    identify_platform,
    validate_public_url,
)

logger = logging.getLogger(__name__)

TEMP_ROOT = Path(tempfile.gettempdir()) / "universal_video_downloader"
TEMP_MAX_AGE_SECONDS = 1800
CACHE_TTL_SECONDS = 600
MAX_DIRECT_DOWNLOAD_BYTES = 500 * 1024 * 1024  # 500 MB safety cap for direct downloads

STANDARD_RESOLUTIONS: dict[int, str] = {
    144: "144p",
    240: "240p",
    360: "360p",
    480: "480p",
    720: "720p HD",
    1080: "1080p Full HD",
    1440: "1440p 2K",
    2160: "2160p 4K",
}

STANDARD_WIDTH_TO_RES: dict[int, int] = {
    256: 144,
    426: 240,
    640: 360,
    854: 480,
    1280: 720,
    1920: 1080,
    2560: 1440,
    3840: 2160,
}

DIRECT_VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".webm"}


class MediaError(Exception):
    """User-facing error during media inspection or download."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass
class FormatChoice:
    key: str
    resolution: int | None
    label: str
    filesize: int | None
    format_spec: str
    needs_transcode_audio: bool = False
    needs_transcode_video: bool = False
    needs_hevc_tag: bool = False
    direct_url: str | None = None
    direct_ext: str | None = None


@dataclass
class CachedMedia:
    source: str
    source_label: str
    url: str
    title: str
    thumbnail_url: str | None
    duration: int | None
    choices: dict[str, FormatChoice]
    created_at: float


_MEDIA_CACHE: dict[str, CachedMedia] = {}


def get_ffmpeg_exe() -> str | None:
    """Return path to bundled ffmpeg executable if available."""
    try:
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg")


def cleanup_stale_temp_dirs() -> None:
    """Remove abandoned temporary download directories older than TEMP_MAX_AGE_SECONDS."""
    if not TEMP_ROOT.exists():
        return
    now = time.time()
    for entry in TEMP_ROOT.iterdir():
        try:
            if entry.is_dir() and (now - entry.stat().st_mtime) > TEMP_MAX_AGE_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def remove_temp_dir(path: str | Path) -> None:
    """Delete a temporary download directory safely."""
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        logger.debug("Failed to remove temp directory %s", path, exc_info=True)


def sanitize_filename(name: str, default: str = "video") -> str:
    """Produce a safe filesystem/Content-Disposition filename stem."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", name or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    if not cleaned:
        return default
    return cleaned[:100]


def classify_resolution(width: int | None, height: int | None) -> tuple[int, str] | None:
    """Map genuine video dimensions to a resolution tier and display label without upscaling."""
    w = int(width) if width and width > 0 else None
    h = int(height) if height and height > 0 else None
    if w is None and h is None:
        return None

    if w is not None and h is not None:
        short_side = min(w, h)
        long_side = max(w, h)
    else:
        short_side = h or w  # type: ignore[assignment]
        long_side = None

    for std_res, label in STANDARD_RESOLUTIONS.items():
        if abs(short_side - std_res) <= 12:
            return std_res, label

    if long_side is not None:
        for std_w, mapped_res in STANDARD_WIDTH_TO_RES.items():
            if abs(long_side - std_w) <= 24:
                return mapped_res, STANDARD_RESOLUTIONS[mapped_res]

    return short_side, f"{short_side}p"


def _classify_vcodec(vcodec: str | None, ext: str) -> str:
    """Classify a format's video codec as 'h264', 'hevc', or 'other'."""
    vc = (vcodec or "").strip().lower()
    if not vc:
        return "h264" if ext.lower() == "mp4" else "other"
    if vc.startswith("avc") or "h264" in vc:
        return "h264"
    if vc.startswith(("hev1", "hvc1", "hevc")):
        return "hevc"
    return "other"


def _format_score(fmt: dict[str, Any]) -> tuple[int, int, int, int, float]:
    """Score a video format so H.264 > HEVC > other codecs, preferring single-file HTTP MP4."""
    ext = (fmt.get("ext") or "").lower()
    vcodec = fmt.get("vcodec")
    acodec_raw = fmt.get("acodec")
    protocol = (fmt.get("protocol") or "").lower()

    vcodec_family = _classify_vcodec(vcodec, ext)
    codec_tier = 2 if vcodec_family == "h264" else (1 if vcodec_family == "hevc" else 0)
    is_mp4 = 1 if ext == "mp4" else 0
    has_audio = 1 if acodec_raw != "none" else 0
    is_direct_http = 1 if protocol in {"http", "https"} else 0
    tbr = float(fmt.get("tbr") or fmt.get("vbr") or 0.0)
    return (codec_tier, has_audio, is_mp4, is_direct_http, tbr)


def _select_best_audio(formats: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the best non-DRM audio-only stream, preferring AAC/m4a for MP4 compatibility."""
    audio_candidates = [
        f
        for f in formats
        if not f.get("has_drm")
        and f.get("vcodec") == "none"
        and f.get("acodec") != "none"
        and (f.get("audio_ext") != "none" or f.get("acodec") is not None)
        and (f.get("ext") or "").lower() != "mhtml"
        and (f.get("protocol") or "").lower() != "mhtml"
        and f.get("format_id")
    ]
    if not audio_candidates:
        return None

    def audio_score(fmt: dict[str, Any]) -> tuple[int, int, float]:
        ext = (fmt.get("ext") or "").lower()
        acodec = (fmt.get("acodec") or "").lower()
        is_aac = 1 if ("mp4a" in acodec or "aac" in acodec or ext == "m4a") else 0
        is_mp4_ext = 1 if ext in {"m4a", "mp4"} else 0
        abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
        return (is_aac, is_mp4_ext, abr)

    return max(audio_candidates, key=audio_score)


def _translate_ytdlp_error(raw_message: str, platform: str | None) -> str:
    """Translate raw extractor errors into clear, honest user-facing messages."""
    lower = raw_message.lower()
    platform_name = PLATFORM_LABELS.get(platform or "", "This platform")

    if "drm" in lower or "widevine" in lower or "encrypted" in lower:
        return f"{platform_name} protects this video with DRM, which cannot be bypassed or downloaded."

    if "not a bot" in lower or ("bot" in lower and "confirm" in lower):
        return (
            f"{platform_name} blocked automated retrieval from this server's IP address "
            "(anti-bot check). Cloud hosts such as Vercel are commonly blocked by platforms; "
            "direct MP4 URLs or running locally will work."
        )

    if any(token in lower for token in ("429", "rate-limit", "rate limit", "too many requests", "blocked")):
        return (
            f"{platform_name} is temporarily limiting or blocking automated retrieval for this video. "
            "Please try again later or verify that the post is publicly accessible."
        )

    if any(
        token in lower
        for token in (
            "login",
            "sign in",
            "logged-in",
            "cookies",
            "authentication",
            "private",
            "age-restricted",
            "confirm your age",
            "members-only",
            "subscriber",
            "nsfw",
        )
    ):
        return (
            f"{platform_name} requires authentication or restricts access to this video. "
            "Private, age-restricted, or login-only content cannot be downloaded."
        )

    if any(token in lower for token in ("404", "not found", "unavailable", "removed", "deleted", "does not exist")):
        return "This video is unavailable, deleted, or could not be found."

    if "unsupported url" in lower:
        return "Unsupported URL. Please enter a valid public video URL from YouTube, Instagram, Facebook, X (Twitter), or a direct MP4 link."

    if "no video formats" in lower or "empty media" in lower:
        return f"No downloadable public MP4 video streams were found for this {platform_name} URL."

    return f"Could not retrieve video information from {platform_name}. Make sure the URL points to a public video."


def _run_ffmpeg_probe(ffmpeg_exe: str, source: str, *, timeout: int = 8) -> str:
    """Run ffmpeg -i on a URL or local file and return stderr stream info."""
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", source],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.stderr or ""
    except Exception:
        return ""


def _probe_direct_dimensions(url: str) -> tuple[int | None, int | None]:
    """Use ffmpeg header probing (no full download) to inspect genuine dimensions of a direct video."""
    ffmpeg_exe = get_ffmpeg_exe()
    if not ffmpeg_exe:
        return None, None
    output = _run_ffmpeg_probe(ffmpeg_exe, url, timeout=8)
    match = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", output)
    if match:
        return int(match.group(1)), int(match.group(2))
    return None, None


def _probe_stream_codecs(ffmpeg_exe: str, file_path: Path) -> tuple[str | None, bool, bool, str | None]:
    """Return (video_codec, pix_fmt_is_8bit_420, has_hvc1_tag, audio_codec) from a local media file."""
    output = _run_ffmpeg_probe(ffmpeg_exe, str(file_path), timeout=10)
    video_match = re.search(r"Video:\s*([a-z0-9_]+)(.*)", output, re.IGNORECASE)
    if video_match:
        vcodec: str | None = video_match.group(1).lower()
        rest = video_match.group(2)
        pix_fmt_ok = bool(re.search(r"\byuvj?420p\b", rest))
        is_hvc1 = bool(re.search(r"\bhvc1\b", rest, re.IGNORECASE))
    else:
        vcodec = None
        pix_fmt_ok = False
        is_hvc1 = False

    audio_match = re.search(r"Audio:\s*([a-z0-9_]+)", output, re.IGNORECASE)
    acodec = audio_match.group(1).lower() if audio_match else None
    return vcodec, pix_fmt_ok, is_hvc1, acodec


def _ios_h264_encode_args() -> list[str]:
    """FFmpeg arguments producing iOS-compatible 8-bit 4:2:0 H.264 video (handles odd dimensions)."""
    return [
        "-vf",
        "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "high",
        "-level",
        "4.1",
        "-preset",
        "ultrafast",
        "-crf",
        "21",
    ]


def _ensure_ios_compatible_mp4(
    src_file: Path,
    dest_file: Path,
    *,
    ffmpeg_exe: str | None,
    allow_video_transcode: bool = True,
    force_video_transcode: bool = False,
    force_audio_transcode: bool = False,
) -> Path:
    """Ensure the output MP4 uses fast stream-copy when possible, or iOS-compatible H.264/hvc1 + AAC."""
    is_mp4 = src_file.suffix.lower() == ".mp4"
    if not ffmpeg_exe:
        if is_mp4 and not force_video_transcode and not force_audio_transcode:
            return src_file
        raise MediaError("FFmpeg is required to package this video into MP4.", 500)

    vcodec, pix_fmt_ok, is_hvc1, acodec = _probe_stream_codecs(ffmpeg_exe, src_file)
    if vcodec is None and is_mp4 and not force_video_transcode and not force_audio_transcode:
        return src_file

    audio_ok = (not force_audio_transcode) and (acodec is None or acodec in {"aac", "mp3"})

    if vcodec == "hevc":
        # Apple iOS 11+ decodes HEVC natively in hardware as long as it is tagged hvc1.
        if is_mp4 and is_hvc1 and audio_ok:
            return src_file
        video_args = ["-c:v", "copy", "-tag:v", "hvc1"]
    elif (not force_video_transcode) and ((vcodec == "h264" and pix_fmt_ok) or (vcodec is None and is_mp4)):
        if is_mp4 and audio_ok:
            return src_file
        video_args = ["-c:v", "copy"]
    elif not allow_video_transcode and not force_video_transcode and is_mp4:
        if audio_ok:
            return src_file
        video_args = ["-c:v", "copy"]
    else:
        video_args = _ios_h264_encode_args()

    target = dest_file if dest_file != src_file else src_file.with_name(f"ios_{src_file.stem}.mp4")
    cmd = [ffmpeg_exe, "-y", "-i", str(src_file)]
    cmd.extend(video_args)
    cmd.extend(["-c:a", "copy"] if audio_ok else ["-c:a", "aac", "-b:a", "128k"])
    cmd.extend(["-movflags", "+faststart", str(target)])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("Video packaging timed out on this large file. Please try a lower resolution.", 504) from exc
    if proc.returncode != 0 or not target.is_file():
        raise MediaError("Could not package the downloaded stream into MP4.", 500)
    if target != dest_file:
        target.replace(dest_file)
        return dest_file
    return target


async def _inspect_direct_video(url: str) -> CachedMedia:
    """Verify a non-platform URL is a genuine public video file and inspect its metadata."""
    headers = {"User-Agent": "UniversalVideoDownloader/1.0"}
    async with httpx.AsyncClient(timeout=12.0) as client:
        try:
            resp, final_url = await fetch_following_safe_redirects(client, "HEAD", url, headers=headers)
            if resp.status_code in {403, 405, 501}:
                await resp.aclose()
                resp, final_url = await fetch_following_safe_redirects(
                    client,
                    "GET",
                    url,
                    headers={**headers, "Range": "bytes=0-0"},
                )
        except URLValidationError:
            raise
        except httpx.HTTPError as exc:
            raise MediaError("Could not reach the provided URL. Please check the link and try again.", 502) from exc

        try:
            if resp.status_code >= 400:
                raise MediaError(f"The server returned HTTP {resp.status_code} for this URL.", 400)

            content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            content_length_hdr = resp.headers.get("content-length")
            content_range_hdr = resp.headers.get("content-range")
            disposition = resp.headers.get("content-disposition") or ""
        finally:
            await resp.aclose()

    path_ext = Path(unquote(urlsplit(final_url).path)).suffix.lower()
    is_video_ct = content_type.startswith("video/") or content_type == "application/mp4"
    is_video_ext = path_ext in DIRECT_VIDEO_EXTENSIONS and content_type in {"", "application/octet-stream", "binary/octet-stream"}

    if not (is_video_ct or is_video_ext):
        raise MediaError(
            "Unsupported URL. Please enter a YouTube, Instagram, Facebook, X (Twitter), or direct MP4 video URL.",
            400,
        )

    filesize: int | None = None
    if content_range_hdr and "/" in content_range_hdr:
        total_part = content_range_hdr.rsplit("/", 1)[-1].strip()
        if total_part.isdigit():
            filesize = int(total_part)
    elif content_length_hdr and content_length_hdr.isdigit():
        filesize = int(content_length_hdr)

    filename_match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposition, re.IGNORECASE)
    if filename_match:
        raw_title = Path(unquote(filename_match.group(1))).stem
    else:
        raw_title = Path(unquote(urlsplit(final_url).path)).stem or "Direct Video"
    title = sanitize_filename(raw_title, default="Direct Video")

    width, height = await asyncio.to_thread(_probe_direct_dimensions, final_url)
    classified = classify_resolution(width, height)
    if classified:
        res_num, label = classified
        key = f"{res_num}p"
    else:
        res_num = None
        label = "Original (MP4)"
        key = "original"

    choice = FormatChoice(
        key=key,
        resolution=res_num,
        label=label,
        filesize=filesize,
        format_spec="direct",
        direct_url=final_url,
        direct_ext=path_ext or (".mp4" if "mp4" in content_type else ".video"),
    )

    return CachedMedia(
        source="direct",
        source_label=PLATFORM_LABELS["direct"],
        url=url,
        title=title,
        thumbnail_url=None,
        duration=None,
        choices={key: choice},
        created_at=time.time(),
    )


async def _try_official_x_api(url: str) -> CachedMedia | None:
    """Use official X API v2 if X_BEARER_TOKEN is configured in the server environment."""
    bearer = os.environ.get("X_BEARER_TOKEN", "").strip()
    if not bearer:
        return None
    match = re.search(r"/status/(\d+)", urlsplit(url).path)
    if not match:
        return None
    tweet_id = match.group(1)

    api_url = (
        f"https://api.twitter.com/2/tweets/{tweet_id}"
        "?tweet.fields=text&expansions=attachments.media_keys"
        "&media.fields=type,variants,preview_image_url,width,height,duration_ms"
    )
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp = await client.get(api_url, headers={"Authorization": f"Bearer {bearer}"})
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        payload = resp.json()

    media_items = (payload.get("includes") or {}).get("media") or []
    video_item = next((m for m in media_items if m.get("type") in {"video", "animated_gif"}), None)
    if not video_item:
        return None

    variants = [
        v for v in (video_item.get("variants") or [])
        if v.get("content_type") == "video/mp4" and v.get("url")
    ]
    if not variants:
        return None

    choices: dict[str, FormatChoice] = {}
    for variant in variants:
        v_url = variant["url"]
        res_match = re.search(r"/(\d{2,4})x(\d{2,4})/", v_url)
        w = int(res_match.group(1)) if res_match else video_item.get("width")
        h = int(res_match.group(2)) if res_match else video_item.get("height")
        classified = classify_resolution(w, h)
        if classified:
            res_num, label = classified
            key = f"{res_num}p"
        else:
            res_num = None
            label = "Original (MP4)"
            key = "original"
        choices[key] = FormatChoice(
            key=key,
            resolution=res_num,
            label=label,
            filesize=None,
            format_spec="direct",
            direct_url=v_url,
            direct_ext=".mp4",
        )

    title_raw = ((payload.get("data") or {}).get("text") or "X Video").split("https://t.co/")[0].strip()
    duration_ms = video_item.get("duration_ms")
    return CachedMedia(
        source="x",
        source_label=PLATFORM_LABELS["x"],
        url=url,
        title=sanitize_filename(title_raw, default="X Video"),
        thumbnail_url=video_item.get("preview_image_url"),
        duration=int(duration_ms // 1000) if isinstance(duration_ms, (int, float)) else None,
        choices=choices,
        created_at=time.time(),
    )


def _extract_ytdlp_info_sync(url: str, platform: str) -> CachedMedia:
    """Inspect a public platform URL using yt-dlp without bypassing auth or DRM."""
    ffmpeg_exe = get_ffmpeg_exe()
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "extract_flat": False,
        "socket_timeout": 15,
    }
    if ffmpeg_exe:
        ydl_opts["ffmpeg_location"] = ffmpeg_exe

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise MediaError(_translate_ytdlp_error(str(exc), platform), 400) from exc
    except Exception as exc:
        raise MediaError(f"Could not retrieve video metadata from {PLATFORM_LABELS.get(platform, 'the platform')}.", 502) from exc

    if not info:
        raise MediaError("No public video information was returned for this URL.", 404)

    if "entries" in info and isinstance(info["entries"], list):
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise MediaError("No playable video was found at this URL.", 404)
        info = entries[0]

    formats: list[dict[str, Any]] = info.get("formats") or []
    best_audio = _select_best_audio(formats)

    best_per_tier: dict[str, tuple[tuple[int, int, int, int, float], FormatChoice]] = {}

    for fmt in formats:
        if fmt.get("has_drm"):
            continue
        fmt_id = fmt.get("format_id")
        vcodec_raw = fmt.get("vcodec")
        acodec_raw = fmt.get("acodec")
        acodec = (acodec_raw or "").lower()
        ext = (fmt.get("ext") or "").lower()
        video_ext = (fmt.get("video_ext") or "").lower()
        protocol = (fmt.get("protocol") or "").lower()

        if not fmt_id or vcodec_raw == "none" or video_ext == "none" or ext == "mhtml" or protocol == "mhtml":
            continue

        classified = classify_resolution(fmt.get("width"), fmt.get("height"))
        if not classified:
            continue
        res_num, label = classified
        key = f"{res_num}p"

        vcodec_family = _classify_vcodec(vcodec_raw, ext)

        has_audio = acodec_raw != "none"
        if not has_audio and (not best_audio or not ffmpeg_exe):
            # Cannot merge video-only stream without an audio track and ffmpeg.
            continue

        if has_audio:
            if ext != "mp4" and not ffmpeg_exe:
                continue
            format_spec = str(fmt_id)
            filesize = fmt.get("filesize") or fmt.get("filesize_approx")
            needs_audio_transcode = bool(acodec) and "mp4a" not in acodec and "aac" not in acodec and "mp3" not in acodec
            if needs_audio_transcode and not ffmpeg_exe:
                continue
        else:
            assert best_audio is not None
            format_spec = f"{fmt_id}+{best_audio['format_id']}"
            v_size = fmt.get("filesize") or fmt.get("filesize_approx")
            a_size = best_audio.get("filesize") or best_audio.get("filesize_approx")
            filesize = (v_size + a_size) if (v_size and a_size) else (v_size or None)
            a_codec = (best_audio.get("acodec") or "").lower()
            needs_audio_transcode = "mp4a" not in a_codec and "aac" not in a_codec

        score = _format_score(fmt)
        choice = FormatChoice(
            key=key,
            resolution=res_num,
            label=label,
            filesize=int(filesize) if filesize else None,
            format_spec=format_spec,
            needs_transcode_audio=needs_audio_transcode,
            needs_transcode_video=(vcodec_family == "other"),
            needs_hevc_tag=(vcodec_family == "hevc"),
        )

        existing = best_per_tier.get(key)
        if existing is None or score > existing[0]:
            best_per_tier[key] = (score, choice)

    if not best_per_tier:
        raise MediaError(
            f"No downloadable public MP4 resolutions were found for this {PLATFORM_LABELS.get(platform, 'video')} URL.",
            404,
        )

    sorted_items = sorted(
        (pair[1] for pair in best_per_tier.values()),
        key=lambda c: c.resolution or 0,
    )
    choices = {item.key: item for item in sorted_items}

    title = sanitize_filename(info.get("title") or "Video", default="Video")
    thumbnail = info.get("thumbnail")
    if not thumbnail and info.get("thumbnails"):
        thumbs = [t.get("url") for t in info["thumbnails"] if t.get("url")]
        thumbnail = thumbs[-1] if thumbs else None

    duration = info.get("duration")
    return CachedMedia(
        source=platform,
        source_label=PLATFORM_LABELS.get(platform, platform.title()),
        url=url,
        title=title,
        thumbnail_url=thumbnail,
        duration=int(duration) if isinstance(duration, (int, float)) else None,
        choices=choices,
        created_at=time.time(),
    )


async def _resolve_instagram_share_url(url: str) -> str:
    """Resolve Instagram /share/... links via standard HTTP redirects so yt-dlp's InstagramIE matches."""
    if not urlsplit(url).path.lower().startswith("/share/"):
        return url

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp, final_url = await fetch_following_safe_redirects(client, "HEAD", url, headers=headers)
            if resp.status_code in {403, 405, 501} or urlsplit(final_url).path.lower().startswith("/share/"):
                await resp.aclose()
                resp, final_url = await fetch_following_safe_redirects(client, "GET", url, headers=headers)
        except URLValidationError:
            raise
        except httpx.HTTPError:
            return url
        await resp.aclose()

    final_parsed = urlsplit(final_url)
    if "/accounts/login" in final_parsed.path.lower():
        raise MediaError(
            "Instagram requires authentication or restricts access to this video. "
            "Private, age-restricted, or login-only content cannot be downloaded.",
            400,
        )
    if final_parsed.hostname and identify_platform(final_parsed.hostname) == "instagram":
        return final_url
    return url


async def inspect_media(raw_url: str) -> CachedMedia:
    """Validate URL, identify source, retrieve genuine metadata & MP4 resolution choices."""
    cleanup_stale_temp_dirs()
    url, platform = validate_public_url(raw_url)

    if platform is None:
        media = await _inspect_direct_video(url)
    elif platform == "x":
        media = await _try_official_x_api(url)
        if media is None:
            media = await asyncio.to_thread(_extract_ytdlp_info_sync, url, platform)
    elif platform == "instagram":
        resolved_url = await _resolve_instagram_share_url(url)
        media = await asyncio.to_thread(_extract_ytdlp_info_sync, resolved_url, platform)
        _MEDIA_CACHE[resolved_url] = media
    else:
        media = await asyncio.to_thread(_extract_ytdlp_info_sync, url, platform)

    _MEDIA_CACHE[url] = media
    return media


async def _get_cached_or_inspect(raw_url: str) -> CachedMedia:
    url, _ = validate_public_url(raw_url)
    cached = _MEDIA_CACHE.get(url)
    if cached and (time.time() - cached.created_at) < CACHE_TTL_SECONDS:
        return cached
    return await inspect_media(url)


async def _download_direct_mp4(choice: FormatChoice, title: str, temp_dir: Path) -> tuple[Path, str]:
    """Download a direct video URL to temp_dir and convert to MP4 if needed (never upscaling)."""
    assert choice.direct_url is not None
    raw_ext = choice.direct_ext if choice.direct_ext in DIRECT_VIDEO_EXTENSIONS else ".mp4"
    raw_path = temp_dir / f"source{raw_ext}"
    final_path = temp_dir / f"{sanitize_filename(title)}.mp4"

    total = 0
    current_url = choice.direct_url
    headers = {"User-Agent": "UniversalVideoDownloader/1.0"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
        for _ in range(6):
            validate_public_url(current_url)
            async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
                if resp.is_redirect and "location" in resp.headers:
                    current_url = str(httpx.URL(current_url).join(resp.headers["location"]))
                    continue
                if resp.status_code >= 400:
                    raise MediaError(f"Download failed with HTTP {resp.status_code}.", 502)
                with raw_path.open("wb") as handle:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > MAX_DIRECT_DOWNLOAD_BYTES:
                            raise MediaError("Direct video exceeds the 500 MB download safety limit.", 413)
                        handle.write(chunk)
                break
        else:
            raise MediaError("Too many redirects while downloading the direct video.", 502)

    ffmpeg_exe = get_ffmpeg_exe()
    if raw_ext != ".mp4" and not ffmpeg_exe:
        raise MediaError("FFmpeg is required to package this direct video into MP4.", 500)

    downloaded = await asyncio.to_thread(
        _ensure_ios_compatible_mp4,
        raw_path,
        final_path,
        ffmpeg_exe=ffmpeg_exe,
        allow_video_transcode=True,
        force_video_transcode=False,
        force_audio_transcode=False,
    )
    if downloaded != final_path:
        downloaded.rename(final_path)
    return final_path, f"{sanitize_filename(title)}.mp4"


def _download_ytdlp_mp4_sync(
    url: str,
    source: str,
    choice: FormatChoice,
    title: str,
    temp_dir: Path,
    *,
    prefer_ios_h264: bool = False,
) -> tuple[Path, str]:
    """Download the chosen genuine resolution as an MP4 file into temp_dir."""
    ffmpeg_exe = get_ffmpeg_exe()
    out_template = str(temp_dir / "video.%(ext)s")
    allow_video_transcode = prefer_ios_h264 and not os.environ.get("VERCEL")
    do_video_transcode = choice.needs_transcode_video and allow_video_transcode

    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": choice.format_spec,
        "outtmpl": out_template,
        "merge_output_format": "mp4",
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 8,
        "http_chunk_size": 10 * 1024 * 1024,
        "buffersize": 65536,
    }
    if ffmpeg_exe:
        ydl_opts["ffmpeg_location"] = ffmpeg_exe
        if do_video_transcode or choice.needs_hevc_tag or choice.needs_transcode_audio:
            merger_args: list[str] = []
            if do_video_transcode:
                merger_args.extend(_ios_h264_encode_args())
            elif choice.needs_hevc_tag:
                merger_args.extend(["-c:v", "copy", "-tag:v", "hvc1"])
            else:
                merger_args.extend(["-c:v", "copy"])
            merger_args.extend(["-c:a", "aac", "-b:a", "128k"] if choice.needs_transcode_audio else ["-c:a", "copy"])
            ydl_opts["postprocessor_args"] = {"merger": merger_args}

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
    except yt_dlp.utils.DownloadError as exc:
        raise MediaError(_translate_ytdlp_error(str(exc), source), 400) from exc
    except Exception as exc:
        raise MediaError("Failed to download the requested video stream.", 502) from exc

    target_mp4 = temp_dir / "video.mp4"
    if target_mp4.is_file():
        src_file = target_mp4
    else:
        mp4_files = list(temp_dir.glob("*.mp4"))
        if mp4_files:
            src_file = mp4_files[0]
        else:
            candidates = [p for p in temp_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
            if not candidates:
                raise MediaError("Download completed without producing a video file.", 500)
            src_file = candidates[0]

    is_merged = "+" in choice.format_spec and src_file.suffix.lower() == ".mp4"
    downloaded = _ensure_ios_compatible_mp4(
        src_file,
        target_mp4,
        ffmpeg_exe=ffmpeg_exe,
        allow_video_transcode=allow_video_transcode,
        force_video_transcode=do_video_transcode and not is_merged,
        force_audio_transcode=choice.needs_transcode_audio and not is_merged,
    )

    suffix = f" ({choice.label})" if choice.resolution else ""
    download_name = f"{sanitize_filename(title)}{suffix}.mp4"
    return downloaded, download_name


async def download_mp4(
    raw_url: str,
    option_key: str,
    *,
    prefer_ios_h264: bool = False,
) -> tuple[Path, str, Path]:
    """Download the requested resolution into a fresh temp dir. Caller must clean up temp_dir."""
    media = await _get_cached_or_inspect(raw_url)
    choice = media.choices.get(option_key)
    if choice is None:
        raise MediaError("The requested resolution is not available for this video.", 400)

    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="uvd_", dir=str(TEMP_ROOT)))
    try:
        if choice.direct_url is not None:
            file_path, filename = await _download_direct_mp4(choice, media.title, temp_dir)
        else:
            file_path, filename = await asyncio.to_thread(
                _download_ytdlp_mp4_sync,
                media.url,
                media.source,
                choice,
                media.title,
                temp_dir,
                prefer_ios_h264=prefer_ios_h264,
            )
        return file_path, filename, temp_dir
    except Exception:
        remove_temp_dir(temp_dir)
        raise
