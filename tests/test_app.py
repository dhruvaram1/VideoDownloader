"""Unit and integration tests for Shiva KV's Video Downloader."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import httpx

from app.main import _is_ios_user_agent, app
from app.media import (
    CachedMedia,
    FormatChoice,
    MediaError,
    TEMP_ROOT,
    _ensure_ios_compatible_mp4,
    _extract_ytdlp_info_sync,
    _probe_stream_codecs,
    _resolve_instagram_share_url,
    _select_best_audio,
    _translate_ytdlp_error,
    classify_resolution,
    get_ffmpeg_exe,
    sanitize_filename,
)
from app.security import URLValidationError, identify_platform, validate_public_url


class SecurityTests(unittest.TestCase):
    def test_rejects_invalid_schemes_and_local_hosts(self) -> None:
        bad_urls = [
            "",
            "   ",
            "ftp://example.com/video.mp4",
            "javascript:alert(1)",
            "http://user:pass@youtube.com/watch?v=123",
            "http://localhost:8000/video.mp4",
            "http://127.0.0.1/video.mp4",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.10/video.mp4",
            "http://10.0.0.1/video.mp4",
            "http://[::1]/video.mp4",
            "https://mybox.local/video.mp4",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(URLValidationError):
                    validate_public_url(url, allow_dns_failure=True)

    def test_identifies_supported_platforms(self) -> None:
        self.assertEqual(identify_platform("www.youtube.com"), "youtube")
        self.assertEqual(identify_platform("youtu.be"), "youtube")
        self.assertEqual(identify_platform("www.instagram.com"), "instagram")
        self.assertEqual(identify_platform("fb.watch"), "facebook")
        self.assertEqual(identify_platform("x.com"), "x")
        self.assertEqual(identify_platform("twitter.com"), "x")
        self.assertIsNone(identify_platform("cdn.example.org"))


class MediaLogicTests(unittest.TestCase):
    def test_classify_resolution_standard_and_vertical(self) -> None:
        self.assertEqual(classify_resolution(256, 144), (144, "144p"))
        self.assertEqual(classify_resolution(426, 240), (240, "240p"))
        self.assertEqual(classify_resolution(640, 360), (360, "360p"))
        self.assertEqual(classify_resolution(854, 480), (480, "480p"))
        self.assertEqual(classify_resolution(1280, 720), (720, "720p HD"))
        self.assertEqual(classify_resolution(1920, 1080), (1080, "1080p Full HD"))
        self.assertEqual(classify_resolution(2560, 1440), (1440, "1440p 2K"))
        self.assertEqual(classify_resolution(3840, 2160), (2160, "2160p 4K"))
        # Vertical 1080x1920 video should classify as 1080p Full HD, not upscaled
        self.assertEqual(classify_resolution(1080, 1920), (1080, "1080p Full HD"))
        # Ultrawide 1920x800 should classify via width as 1080p Full HD
        self.assertEqual(classify_resolution(1920, 800), (1080, "1080p Full HD"))
        # Non-standard 960x540 stays honest 540p
        self.assertEqual(classify_resolution(960, 540), (540, "540p"))
        self.assertIsNone(classify_resolution(None, None))

    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename('Test: Video / "2026"?'), "Test Video 2026")
        self.assertEqual(sanitize_filename("..."), "video")

    def test_translate_bot_check_distinct_from_private_auth(self) -> None:
        msg = _translate_ytdlp_error(
            "ERROR: [youtube] siVBqqTEuqc: Sign in to confirm you're not a bot.",
            "youtube",
        )
        self.assertIn("anti-bot check", msg)
        self.assertNotIn("Private, age-restricted", msg)

        ig_rate = _translate_ytdlp_error(
            "ERROR: [Instagram] DggpBd8Bk2G: Requested content is not available, rate-limit reached or login required.",
            "instagram",
        )
        self.assertIn("temporarily limiting", ig_rate)
        self.assertNotIn("Private, age-restricted", ig_rate)

    def test_x_unknown_codec_progressive_and_audio_formats(self) -> None:
        sample_info = {
            "title": "Sample X Video",
            "thumbnail": "https://pbs.twimg.com/media/thumb.jpg",
            "duration": 47,
            "formats": [
                {
                    "format_id": "hls-audio-128000-Audio",
                    "ext": "mp4",
                    "vcodec": "none",
                    "acodec": None,
                    "video_ext": "none",
                    "audio_ext": "mp4",
                    "tbr": 128,
                    "protocol": "m3u8_native",
                },
                {
                    "format_id": "http-950",
                    "ext": "mp4",
                    "vcodec": None,
                    "acodec": None,
                    "video_ext": "mp4",
                    "audio_ext": "none",
                    "width": 480,
                    "height": 852,
                    "tbr": 950,
                    "protocol": "https",
                },
                {
                    "format_id": "http-2176",
                    "ext": "mp4",
                    "vcodec": None,
                    "acodec": None,
                    "video_ext": "mp4",
                    "audio_ext": "none",
                    "width": 720,
                    "height": 1280,
                    "tbr": 2176,
                    "protocol": "https",
                },
                {
                    "format_id": "hls-872",
                    "ext": "mp4",
                    "vcodec": "avc1.64001F",
                    "acodec": "none",
                    "video_ext": "mp4",
                    "audio_ext": "none",
                    "width": 720,
                    "height": 1280,
                    "tbr": 872,
                    "protocol": "m3u8_native",
                },
            ],
        }
        best_audio = _select_best_audio(sample_info["formats"])
        self.assertIsNotNone(best_audio)
        self.assertEqual(best_audio["format_id"], "hls-audio-128000-Audio")

        with patch("app.media.yt_dlp.YoutubeDL") as mock_ydl_cls:
            mock_ydl_cls.return_value.__enter__.return_value.extract_info.return_value = sample_info
            media = _extract_ytdlp_info_sync("https://x.com/user/status/123", "x")
        self.assertEqual([c.label for c in media.choices.values()], ["480p", "720p HD"])
        self.assertEqual(media.choices["720p"].format_spec, "http-2176")

    def test_prefers_h264_over_progressive_non_h264_and_flags_transcode(self) -> None:
        sample_info = {
            "title": "iOS Codec Test",
            "formats": [
                {
                    "format_id": "140",
                    "ext": "m4a",
                    "vcodec": "none",
                    "acodec": "mp4a.40.2",
                    "abr": 128,
                },
                {
                    "format_id": "prog-vp9",
                    "ext": "mp4",
                    "vcodec": "vp09.00.41.08",
                    "acodec": "mp4a.40.2",
                    "width": 1280,
                    "height": 720,
                    "tbr": 2000,
                    "protocol": "https",
                },
                {
                    "format_id": "dash-avc",
                    "ext": "mp4",
                    "vcodec": "avc1.64001F",
                    "acodec": "none",
                    "width": 1280,
                    "height": 720,
                    "tbr": 1500,
                    "protocol": "https",
                },
                {
                    "format_id": "dash-hevc",
                    "ext": "mp4",
                    "vcodec": "hev1.1.6.L120.90",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "tbr": 2200,
                    "protocol": "https",
                },
                {
                    "format_id": "dash-av1-only",
                    "ext": "mp4",
                    "vcodec": "av01.0.08M.08",
                    "acodec": "none",
                    "width": 1920,
                    "height": 1080,
                    "tbr": 2500,
                    "protocol": "https",
                },
                {
                    "format_id": "dash-vp9-only",
                    "ext": "mp4",
                    "vcodec": "vp09.00.51.08",
                    "acodec": "none",
                    "width": 2560,
                    "height": 1440,
                    "tbr": 4500,
                    "protocol": "https",
                },
            ],
        }
        with (
            patch("app.media.get_ffmpeg_exe", return_value="ffmpeg"),
            patch("app.media.yt_dlp.YoutubeDL") as mock_ydl_cls,
        ):
            mock_ydl_cls.return_value.__enter__.return_value.extract_info.return_value = sample_info
            media = _extract_ytdlp_info_sync("https://www.youtube.com/watch?v=abc", "youtube")

        self.assertEqual(media.choices["720p"].format_spec, "dash-avc+140")
        self.assertFalse(media.choices["720p"].needs_transcode_video)
        self.assertEqual(media.choices["1080p"].format_spec, "dash-hevc+140")
        self.assertTrue(media.choices["1080p"].needs_hevc_tag)
        self.assertFalse(media.choices["1080p"].needs_transcode_video)
        self.assertEqual(media.choices["1440p"].format_spec, "dash-vp9-only+140")
        self.assertTrue(media.choices["1440p"].needs_transcode_video)

    def test_ios_user_agent_detection(self) -> None:
        self.assertTrue(_is_ios_user_agent("Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)"))
        self.assertTrue(_is_ios_user_agent("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)"))
        self.assertFalse(_is_ios_user_agent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0"))

    def test_fastapi_native_telemetry_disabled_for_vercel_compat(self) -> None:
        native_telemetry = getattr(app, "_native_telemetry", None)
        if native_telemetry is not None:
            self.assertFalse(native_telemetry.enabled())

    def test_ensure_ios_compatible_mp4_transcodes_incompatible_and_keeps_valid(self) -> None:
        ffmpeg_exe = get_ffmpeg_exe()
        if not ffmpeg_exe:
            self.skipTest("ffmpeg executable unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            incompatible = tmp_dir / "incompatible.mp4"
            # Odd dimensions + mpeg4 video + aac in mp4 (non-h264)
            subprocess.run(
                [
                    ffmpeg_exe,
                    "-hide_banner",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=duration=0.2:size=321x241",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=0.2",
                    "-c:v",
                    "mpeg4",
                    "-c:a",
                    "aac",
                    str(incompatible),
                ],
                capture_output=True,
                check=True,
            )
            # Desktop/Vercel fast path skips heavy video re-encoding on .mp4
            fast_pass = _ensure_ios_compatible_mp4(
                incompatible,
                tmp_dir / "fast.mp4",
                ffmpeg_exe=ffmpeg_exe,
                allow_video_transcode=False,
            )
            self.assertEqual(fast_pass, incompatible)

            # iOS path transcodes incompatible video cleanly to H.264 yuv420p + AAC
            dest = tmp_dir / "video.mp4"
            out = _ensure_ios_compatible_mp4(
                incompatible,
                dest,
                ffmpeg_exe=ffmpeg_exe,
                allow_video_transcode=True,
            )
            self.assertEqual(out, dest)
            vcodec, pix_fmt_ok, _is_hvc1, acodec = _probe_stream_codecs(ffmpeg_exe, out)
            self.assertEqual(vcodec, "h264")
            self.assertTrue(pix_fmt_ok)
            self.assertEqual(acodec, "aac")

            # Already valid H.264 yuv420p + AAC MP4 passes through untouched
            passthrough = _ensure_ios_compatible_mp4(dest, tmp_dir / "other.mp4", ffmpeg_exe=ffmpeg_exe)
            self.assertEqual(passthrough, dest)


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()

    async def test_homepage_contains_required_elements(self) -> None:
        resp = await self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        self.assertIn('<a class="title-link" href="/">Shiva KV\'s Video Downloader</a>', html)
        self.assertIn('placeholder="Paste your video URL here..."', html)
        self.assertIn("Fetch Video", html)

    async def test_direct_stream_download_and_cleanup(self) -> None:
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        temp_dir = TEMP_ROOT / "test_stream_cleanup_dir"
        temp_dir.mkdir(parents=True, exist_ok=True)
        sample_mp4 = temp_dir / "Stream Video (360p).mp4"
        sample_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        with patch(
            "app.main.download_mp4",
            new=AsyncMock(return_value=(sample_mp4, "Stream Video (360p).mp4", temp_dir)),
        ):
            dl_resp = await self.client.get(
                "/api/download",
                params={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "option": "360p"},
            )
        self.assertEqual(dl_resp.status_code, 200)
        self.assertEqual(dl_resp.headers["content-type"], "video/mp4")
        self.assertIn("Stream Video (360p).mp4", unquote(dl_resp.headers["content-disposition"]))
        self.assertEqual(dl_resp.content, b"\x00\x00\x00\x18ftypmp42")
        self.assertFalse(temp_dir.exists())

    async def test_fetch_rejects_local_url(self) -> None:
        resp = await self.client.post("/api/fetch", json={"url": "http://127.0.0.1:8000/secret.mp4"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.json())

    async def test_fetch_prepare_file_and_cleanup_workflow(self) -> None:
        fake_media = CachedMedia(
            source="youtube",
            source_label="YouTube",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            title="Sample Public Video",
            thumbnail_url="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
            duration=212,
            choices={
                "360p": FormatChoice(
                    key="360p",
                    resolution=360,
                    label="360p",
                    filesize=123456,
                    format_spec="18",
                ),
                "720p": FormatChoice(
                    key="720p",
                    resolution=720,
                    label="720p HD",
                    filesize=456789,
                    format_spec="136+140",
                ),
            },
            created_at=9999999999.0,
        )

        with patch("app.main.inspect_media", new=AsyncMock(return_value=fake_media)):
            fetch_resp = await self.client.post(
                "/api/fetch",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
            )
        self.assertEqual(fetch_resp.status_code, 200)
        body = fetch_resp.json()
        self.assertEqual(body["source_label"], "YouTube")
        self.assertEqual(body["title"], "Sample Public Video")
        self.assertEqual([o["label"] for o in body["options"]], ["360p", "720p HD"])

        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        temp_dir = TEMP_ROOT / "test_cleanup_dir"
        temp_dir.mkdir(parents=True, exist_ok=True)
        sample_mp4 = temp_dir / "Sample Public Video (720p HD).mp4"
        sample_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        with patch(
            "app.main.download_mp4",
            new=AsyncMock(return_value=(sample_mp4, "Sample Public Video (720p HD).mp4", temp_dir)),
        ):
            prep_resp = await self.client.post(
                "/api/prepare",
                json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "option": "720p"},
            )
        self.assertEqual(prep_resp.status_code, 200)
        file_url = prep_resp.json()["file_url"]

        dl_resp = await self.client.get(file_url)
        self.assertEqual(dl_resp.status_code, 200)
        self.assertEqual(dl_resp.headers["content-type"], "video/mp4")
        self.assertIn("Sample Public Video (720p HD).mp4", unquote(dl_resp.headers["content-disposition"]))
        self.assertEqual(dl_resp.content, b"\x00\x00\x00\x18ftypmp42")
        # BackgroundTask should have deleted the temporary directory after serving
        self.assertFalse(temp_dir.exists())

    async def test_resolve_instagram_share_url(self) -> None:
        fake_resp = httpx.Response(200)
        with patch(
            "app.media.fetch_following_safe_redirects",
            new=AsyncMock(return_value=(fake_resp, "https://www.instagram.com/reel/ABC123/")),
        ):
            resolved = await _resolve_instagram_share_url("https://www.instagram.com/share/HiPSygZqr")
        self.assertEqual(resolved, "https://www.instagram.com/reel/ABC123/")

        login_resp = httpx.Response(200)
        with patch(
            "app.media.fetch_following_safe_redirects",
            new=AsyncMock(return_value=(login_resp, "https://www.instagram.com/accounts/login/")),
        ):
            with self.assertRaises(MediaError):
                await _resolve_instagram_share_url("https://www.instagram.com/share/HiPSygZqr")


if __name__ == "__main__":
    unittest.main()
