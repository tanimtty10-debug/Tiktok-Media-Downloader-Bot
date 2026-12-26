#!/usr/bin/env python3
"""Offline tests for TikTok URL validation, video yt-dlp, and photo downloading."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

import httpx

from downloader import (
    DEFAULT_FORMAT_SELECTOR,
    DEFAULT_TIKWM_API_URL,
    DownloadError,
    DownloadedPhotos,
    NoTikTokLinkError,
    TikTokDownloader,
    UnsupportedTikTokLinkError,
    WORKDIR_PREFIX,
    build_ytdlp_command,
    classify_ytdlp_error,
    detect_image_extension,
    extract_photo_post_from_html,
    extract_photo_post_from_tikwm,
    extract_tiktok_url,
    extract_tiktok_urls,
    format_size,
    is_photo_url,
    is_short_url,
    is_video_url,
    normalize_tiktok_url,
)

SAMPLE_ID = "7489575527632833838"
SAMPLE_URL = f"https://www.tiktok.com/@cnn/video/{SAMPLE_ID}"
SAMPLE_PHOTO_URL = f"https://www.tiktok.com/@cnn/photo/{SAMPLE_ID}"

FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
FAKE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
FAKE_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 "


def make_universal_html(
    images: list[list[str]],
    *,
    desc: str = "Slide show <title> & more",
    unique_id: str = "creator",
    item_id: str = SAMPLE_ID,
) -> str:
    payload = {
        "__DEFAULT_SCOPE__": {
            "webapp.video-detail": {
                "itemInfo": {
                    "itemStruct": {
                        "id": item_id,
                        "desc": desc,
                        "author": {"uniqueId": unique_id, "nickname": "Creator"},
                        "imagePost": {
                            "images": [
                                {"imageURL": {"urlList": urls}} for urls in images
                            ]
                        },
                    }
                }
            }
        }
    }
    return (
        "<html><head>"
        f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        f"{json.dumps(payload)}"
        "</script></head><body></body></html>"
    )


class LinkExtractionTests(unittest.TestCase):
    def test_full_url_with_share_text_and_query(self):
        text = f"Check this out! {SAMPLE_URL}?is_from_webapp=1&sender_device=pc#comments wow"
        self.assertEqual(
            extract_tiktok_url(text),
            f"{SAMPLE_URL}?is_from_webapp=1&sender_device=pc",
        )

    def test_photo_url_accepted(self):
        text = f"Pics: {SAMPLE_PHOTO_URL}?is_from_webapp=1#top"
        url = extract_tiktok_url(text)
        self.assertEqual(url, f"{SAMPLE_PHOTO_URL}?is_from_webapp=1")
        self.assertTrue(is_photo_url(url))
        self.assertFalse(is_video_url(url))
        self.assertFalse(is_short_url(url))

    def test_video_and_short_url_helpers(self):
        self.assertTrue(is_video_url(SAMPLE_URL))
        self.assertFalse(is_photo_url(SAMPLE_URL))
        self.assertTrue(is_short_url("https://vt.tiktok.com/ZSabc123/"))
        self.assertTrue(is_short_url("https://vm.tiktok.com/ZMabc123/"))
        self.assertTrue(is_short_url("https://www.tiktok.com/t/ZTabc123/"))
        self.assertFalse(is_short_url(SAMPLE_URL))

    def test_extract_multiple_unique_urls_in_order(self):
        text = (
            f"One {SAMPLE_URL} two {SAMPLE_PHOTO_URL} "
            f"dup {SAMPLE_URL} bad https://www.tiktok.com/@cnn"
        )
        self.assertEqual(
            extract_tiktok_urls(text),
            [SAMPLE_URL, SAMPLE_PHOTO_URL],
        )

    def test_share_links(self):
        self.assertEqual(
            extract_tiktok_url("Look https://vt.tiktok.com/ZSabc123/"),
            "https://vt.tiktok.com/ZSabc123/",
        )
        self.assertEqual(
            extract_tiktok_url("https://vm.tiktok.com/ZMabc_123/?k=1."),
            "https://vm.tiktok.com/ZMabc_123/?k=1",
        )
        self.assertEqual(
            extract_tiktok_url("https://www.tiktok.com/t/ZTabc123/"),
            "https://www.tiktok.com/t/ZTabc123/",
        )

    def test_bare_links_get_https(self):
        self.assertEqual(
            extract_tiktok_url("vt.tiktok.com/ZSabc123/"),
            "https://vt.tiktok.com/ZSabc123/",
        )
        self.assertEqual(
            extract_tiktok_url(f"tiktok.com/@cnn/photo/{SAMPLE_ID}"),
            f"https://tiktok.com/@cnn/photo/{SAMPLE_ID}",
        )

    def test_http_upgraded_and_host_lowercased(self):
        self.assertEqual(
            extract_tiktok_url(f"HTTP://WWW.TikTok.COM/@cnn/video/{SAMPLE_ID}"),
            SAMPLE_URL,
        )

    def test_mobile_url(self):
        self.assertEqual(
            extract_tiktok_url("https://m.tiktok.com/v/7489575527632833838.html?x=1"),
            "https://m.tiktok.com/v/7489575527632833838.html?x=1",
        )

    def test_trailing_punctuation_stripped(self):
        self.assertEqual(
            extract_tiktok_url("(https://vt.tiktok.com/ZSabc123/)."),
            "https://vt.tiktok.com/ZSabc123/",
        )
        self.assertEqual(
            extract_tiktok_url("Link: https://vt.tiktok.com/ZSabc123/，"),
            "https://vt.tiktok.com/ZSabc123/",
        )

    def test_profile_and_other_paths_rejected(self):
        for url in (
            "https://www.tiktok.com/@cnn",
            "https://www.tiktok.com/foryou",
            "https://www.tiktok.com/@cnn/video/not-a-number",
            "https://www.tiktok.com/@cnn/photo/not-a-number",
        ):
            with self.subTest(url=url):
                with self.assertRaises(UnsupportedTikTokLinkError):
                    extract_tiktok_url(url)

    def test_no_link(self):
        for text in ("", "   ", None, "hello world", "https://example.com/video/1"):
            with self.subTest(text=text):
                with self.assertRaises(NoTikTokLinkError):
                    extract_tiktok_url(text)

    def test_lookalike_domains_ignored(self):
        for text in (
            "https://notiktok.com/@cnn/video/123",
            "https://tiktok.com.evil.example/@cnn/photo/123",
            "www.tiktok.com.evil.example/@cnn/video/123",
        ):
            with self.subTest(text=text):
                with self.assertRaises(NoTikTokLinkError):
                    extract_tiktok_url(text)

    def test_url_too_long_rejected(self):
        with self.assertRaises(UnsupportedTikTokLinkError) as ctx:
            normalize_tiktok_url("https://vt.tiktok.com/ZSabc/?" + "a" * 2100)
        self.assertIn("too long", ctx.exception.message.lower())

    def test_normalize_rejects_bad_hosts_schemes_and_ports(self):
        for url in (
            "ftp://www.tiktok.com/@cnn/video/123",
            "https://www.tiktok.com:443/@cnn/photo/123",
            "https://user:pass@www.tiktok.com/@cnn/video/123",
            "https://evil.example/@cnn/photo/123",
        ):
            with self.subTest(url=url):
                with self.assertRaises(UnsupportedTikTokLinkError):
                    normalize_tiktok_url(url)


class PhotoParsingTests(unittest.TestCase):
    def test_detect_image_extension(self):
        self.assertEqual(detect_image_extension(FAKE_JPEG), ".jpg")
        self.assertEqual(detect_image_extension(FAKE_PNG), ".png")
        self.assertEqual(detect_image_extension(FAKE_WEBP), ".webp")
        self.assertEqual(detect_image_extension(b"GIF89a\x01\x00\x01\x00\x00\x00"), ".gif")
        self.assertIsNone(detect_image_extension(b"<html><body>verify</body></html>", "image/jpeg"))
        self.assertIsNone(detect_image_extension(b'{"code": -1}', "application/json"))
        self.assertIsNone(detect_image_extension(b"short"))

    def test_extract_universal_data_prefers_jpeg(self):
        html = make_universal_html(
            [
                [
                    "https://cdn.example/1.webp?format=webp",
                    "https://cdn.example/1.jpeg?format=jpeg",
                ],
                [
                    "https://cdn.example/2.avif",
                    "https://cdn.example/2.png",
                ],
            ],
            desc="My Slides",
            unique_id="alice",
        )
        post = extract_photo_post_from_html(html, SAMPLE_PHOTO_URL)
        self.assertIsNotNone(post)
        assert post is not None
        self.assertEqual(
            post.image_urls,
            [
                "https://cdn.example/1.jpeg?format=jpeg",
                "https://cdn.example/2.png",
            ],
        )
        self.assertEqual(post.title, "My Slides")
        self.assertEqual(post.uploader, "alice")
        self.assertEqual(post.webpage_url, f"https://www.tiktok.com/@alice/photo/{SAMPLE_ID}")
        self.assertEqual(post.source, "tiktok_html")

    def test_extract_sigi_state(self):
        sigi = {
            "ItemModule": {
                SAMPLE_ID: {
                    "id": SAMPLE_ID,
                    "desc": "Legacy slide",
                    "author": {"uniqueId": "bob"},
                    "imagePost": {
                        "images": [
                            {"imageURL": {"urlList": ["https://cdn.example/a.jpg"]}}
                        ]
                    },
                }
            }
        }
        html = f'<script id="SIGI_STATE" type="application/json">{json.dumps(sigi)}</script>'
        post = extract_photo_post_from_html(html, SAMPLE_PHOTO_URL)
        self.assertIsNotNone(post)
        assert post is not None
        self.assertEqual(post.image_urls, ["https://cdn.example/a.jpg"])
        self.assertEqual(post.uploader, "bob")

    def test_extract_tikwm_success(self):
        payload = {
            "code": 0,
            "msg": "success",
            "data": {
                "id": SAMPLE_ID,
                "title": "TikWM slides",
                "author": {"unique_id": "carol"},
                "images": [
                    "https://cdn.tikwm.test/1.jpg",
                    "javascript:alert(1)",
                    "https://cdn.tikwm.test/2.jpg",
                ],
            },
        }
        post = extract_photo_post_from_tikwm(payload, SAMPLE_PHOTO_URL)
        self.assertEqual(
            post.image_urls,
            ["https://cdn.tikwm.test/1.jpg", "https://cdn.tikwm.test/2.jpg"],
        )
        self.assertEqual(post.title, "TikWM slides")
        self.assertEqual(post.uploader, "carol")
        self.assertEqual(post.source, "tikwm")

    def test_extract_tikwm_errors(self):
        with self.assertRaises(DownloadError) as ctx:
            extract_photo_post_from_tikwm({"code": -1, "msg": "Video is private"}, SAMPLE_PHOTO_URL)
        self.assertEqual(ctx.exception.code, "unavailable")

        with self.assertRaises(DownloadError) as ctx2:
            extract_photo_post_from_tikwm({"code": 0, "data": {"id": "1"}}, SAMPLE_PHOTO_URL)
        self.assertEqual(ctx2.exception.code, "unsupported")


class PhotoDownloaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"

    def tearDown(self):
        self._tmp.cleanup()

    def leftover_workdirs(self):
        return list(self.work.iterdir()) if self.work.exists() else []

    def test_direct_photo_download_preserves_order_and_cleans_up(self):
        html = make_universal_html(
            [
                ["https://cdn.example/img1.jpg"],
                ["https://cdn.example/img2.png"],
            ],
            desc="Two pics",
            unique_id="alice",
        )

        async def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == SAMPLE_PHOTO_URL:
                return httpx.Response(200, text=html)
            if url == "https://cdn.example/img1.jpg":
                return httpx.Response(200, content=FAKE_JPEG, headers={"content-type": "image/jpeg"})
            if url == "https://cdn.example/img2.png":
                return httpx.Response(200, content=FAKE_PNG, headers={"content-type": "image/png"})
            if url == DEFAULT_TIKWM_API_URL:
                raise AssertionError("tikwm fallback should not be called")
            return httpx.Response(404)

        dl = TikTokDownloader(
            work_dir=self.work,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(SAMPLE_PHOTO_URL))
        self.assertIsInstance(media, DownloadedPhotos)
        assert isinstance(media, DownloadedPhotos)
        self.assertEqual(len(media.files), 2)
        self.assertEqual([f.name for f in media.files], ["photo_01.jpg", "photo_02.png"])
        self.assertEqual(media.title, "Two pics")
        self.assertEqual(media.uploader, "alice")
        self.assertEqual(media.source, "tiktok_html")
        self.assertEqual(media.file_size, len(FAKE_JPEG) + len(FAKE_PNG))
        media.cleanup()
        self.assertEqual(self.leftover_workdirs(), [])

    def test_falls_back_to_tikwm_when_direct_blocked(self):
        tikwm_called = False

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal tikwm_called
            url = str(request.url)
            if url == SAMPLE_PHOTO_URL:
                return httpx.Response(200, text="<html>captcha verify</html>")
            if url == DEFAULT_TIKWM_API_URL:
                tikwm_called = True
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "success",
                        "data": {
                            "id": SAMPLE_ID,
                            "title": "Fallback pic",
                            "author": {"unique_id": "bob"},
                            "images": ["https://tikwm-cdn.example/pic.jpg"],
                        },
                    },
                )
            if url == "https://tikwm-cdn.example/pic.jpg":
                return httpx.Response(200, content=FAKE_JPEG, headers={"content-type": "image/jpeg"})
            return httpx.Response(404)

        dl = TikTokDownloader(
            work_dir=self.work,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(SAMPLE_PHOTO_URL))
        self.assertTrue(tikwm_called)
        self.assertIsInstance(media, DownloadedPhotos)
        assert isinstance(media, DownloadedPhotos)
        self.assertEqual(media.source, "tikwm")
        self.assertEqual(media.uploader, "bob")
        self.assertEqual(len(media.files), 1)
        media.cleanup()
        self.assertEqual(self.leftover_workdirs(), [])

    def test_falls_back_to_tikwm_when_direct_only_webp_or_cdn_fails(self):
        html = make_universal_html([["https://cdn.example/only.webp"]])

        async def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == SAMPLE_PHOTO_URL:
                return httpx.Response(200, text=html)
            if url == DEFAULT_TIKWM_API_URL:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "id": SAMPLE_ID,
                            "title": "JPEG from tikwm",
                            "author": {"unique_id": "dora"},
                            "images": ["https://tikwm-cdn.example/clean.jpg"],
                        },
                    },
                )
            if url == "https://tikwm-cdn.example/clean.jpg":
                return httpx.Response(200, content=FAKE_JPEG)
            return httpx.Response(404)

        dl = TikTokDownloader(
            work_dir=self.work,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(SAMPLE_PHOTO_URL))
        assert isinstance(media, DownloadedPhotos)
        self.assertEqual(media.source, "tikwm")
        self.assertEqual(media.files[0].suffix, ".jpg")
        media.cleanup()

    def test_direct_webp_kept_if_tikwm_unavailable(self):
        html = make_universal_html([["https://cdn.example/only.webp"]])

        async def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == SAMPLE_PHOTO_URL:
                return httpx.Response(200, text=html)
            if url == DEFAULT_TIKWM_API_URL:
                return httpx.Response(503)
            if url == "https://cdn.example/only.webp":
                return httpx.Response(200, content=FAKE_WEBP)
            return httpx.Response(404)

        dl = TikTokDownloader(
            work_dir=self.work,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(SAMPLE_PHOTO_URL))
        assert isinstance(media, DownloadedPhotos)
        self.assertEqual(media.source, "tiktok_html")
        self.assertEqual(media.files[0].suffix, ".webp")
        media.cleanup()

    def test_short_link_redirecting_to_photo_downloads_photos(self):
        short = "https://vt.tiktok.com/ZSphoto123/"
        html = make_universal_html([["https://cdn.example/slide.jpg"]], unique_id="eve")

        async def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == short:
                return httpx.Response(302, headers={"Location": SAMPLE_PHOTO_URL})
            if url == SAMPLE_PHOTO_URL:
                return httpx.Response(200, text=html)
            if url == "https://cdn.example/slide.jpg":
                return httpx.Response(200, content=FAKE_JPEG)
            return httpx.Response(404)

        dl = TikTokDownloader(
            ytdlp_bin=str(self.root / "should-not-run"),
            work_dir=self.work,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(short))
        self.assertIsInstance(media, DownloadedPhotos)
        assert isinstance(media, DownloadedPhotos)
        self.assertEqual(media.uploader, "eve")
        media.cleanup()

    def test_ytdlp_no_format_falls_back_to_photos(self):
        script = self.root / "yt-dlp-nofmt"
        script.write_text(
            f"#!{sys.executable}\nimport sys\n"
            "print('ERROR: Requested format is not available', file=sys.stderr)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

        html = make_universal_html([["https://cdn.example/fb.jpg"]], unique_id="frank")

        async def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == SAMPLE_URL:
                return httpx.Response(200, text=html)
            if url == "https://cdn.example/fb.jpg":
                return httpx.Response(200, content=FAKE_JPEG)
            return httpx.Response(404)

        dl = TikTokDownloader(
            ytdlp_bin=str(script),
            work_dir=self.work,
            attempts=1,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(SAMPLE_URL))
        self.assertIsInstance(media, DownloadedPhotos)
        assert isinstance(media, DownloadedPhotos)
        self.assertEqual(media.uploader, "frank")
        media.cleanup()

    def test_cookies_path_passed_to_ytdlp(self):
        cookies = self.root / "cookies.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        args_file = self.root / "args.json"
        script = self.root / "yt-dlp-cookies"
        script.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"Path({str(args_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "args = sys.argv[1:]\n"
            "out = Path(args[args.index('--output') + 1])\n"
            "p = out.with_name(out.name.replace('%(ext)s', 'mp4'))\n"
            "p.write_bytes(b'ok')\nprint(p)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        dl = TikTokDownloader(
            ytdlp_bin=str(script),
            work_dir=self.work,
            attempts=1,
            ytdlp_cookies=cookies,
        )
        media = asyncio.run(dl.download(SAMPLE_URL))
        recorded = json.loads(args_file.read_text(encoding="utf-8"))
        self.assertIn("--cookies", recorded)
        self.assertEqual(recorded[recorded.index("--cookies") + 1], str(cookies))
        media.cleanup()

    def test_photo_stream_enforces_max_upload_bytes(self):
        html = make_universal_html([["https://cdn.example/huge.jpg"]])

        async def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == SAMPLE_PHOTO_URL:
                return httpx.Response(200, text=html)
            if url == "https://cdn.example/huge.jpg":
                return httpx.Response(
                    200,
                    content=FAKE_JPEG + b"x" * 2048,
                    headers={"content-type": "image/jpeg"},
                )
            return httpx.Response(404)

        dl = TikTokDownloader(
            work_dir=self.work,
            max_upload_bytes=128,
            enable_tikwm_fallback=False,
            http_transport=httpx.MockTransport(handler),
        )
        with self.assertRaises(DownloadError) as ctx:
            asyncio.run(dl.download(SAMPLE_PHOTO_URL))
        self.assertEqual(ctx.exception.code, "too_large")
        self.assertEqual(self.leftover_workdirs(), [])

    def test_short_video_link_uses_resolved_url_for_ytdlp(self):
        short = "https://vt.tiktok.com/ZSvid123/"
        args_file = self.root / "args_vid.json"
        script = self.root / "yt-dlp-url"
        script.write_text(
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"Path({str(args_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "args = sys.argv[1:]\n"
            "out = Path(args[args.index('--output') + 1])\n"
            "p = out.with_name(out.name.replace('%(ext)s', 'mp4'))\n"
            "p.write_bytes(b'ok')\nprint(p)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

        async def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == short:
                return httpx.Response(302, headers={"Location": SAMPLE_URL})
            return httpx.Response(404)

        dl = TikTokDownloader(
            ytdlp_bin=str(script),
            work_dir=self.work,
            attempts=1,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(short))
        recorded = json.loads(args_file.read_text(encoding="utf-8"))
        self.assertEqual(recorded[-1], SAMPLE_URL)
        media.cleanup()

    def test_webp_fallback_still_retries_tikwm_if_direct_cdn_fails(self):
        html = make_universal_html([["https://direct-cdn.example/only.webp"]])
        tikwm_calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal tikwm_calls
            url = str(request.url)
            if url == SAMPLE_PHOTO_URL:
                return httpx.Response(200, text=html)
            if url == DEFAULT_TIKWM_API_URL:
                tikwm_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "id": SAMPLE_ID,
                            "title": "WebP from tikwm",
                            "author": {"unique_id": "zoe"},
                            "images": ["https://tikwm-cdn.example/only.webp"],
                        },
                    },
                )
            if url == "https://direct-cdn.example/only.webp":
                return httpx.Response(403)
            if url == "https://tikwm-cdn.example/only.webp":
                return httpx.Response(200, content=FAKE_WEBP)
            return httpx.Response(404)

        dl = TikTokDownloader(
            work_dir=self.work,
            http_transport=httpx.MockTransport(handler),
        )
        media = asyncio.run(dl.download(SAMPLE_PHOTO_URL))
        assert isinstance(media, DownloadedPhotos)
        self.assertEqual(tikwm_calls, 2)
        self.assertEqual(media.source, "tikwm")
        media.cleanup()


class FormattingTests(unittest.TestCase):
    def test_format_size(self):
        self.assertEqual(format_size(0), "0 B")
        self.assertEqual(format_size(999), "999 B")
        self.assertEqual(format_size(1024), "1.0 KB")
        self.assertEqual(format_size(8590939), "8.2 MB")
        self.assertEqual(format_size("bad"), "0 B")

    def test_build_command(self):
        workdir = Path("/tmp/example-workdir")
        cmd = build_ytdlp_command(
            "/venv/bin/yt-dlp",
            "https://example.test/video",
            workdir,
            max_filesize_bytes=12345,
        )
        self.assertEqual(cmd[0], "/venv/bin/yt-dlp")
        self.assertIn("--ignore-config", cmd)
        self.assertIn("--no-playlist", cmd)
        self.assertIn("--no-simulate", cmd)
        self.assertEqual(cmd[cmd.index("--max-filesize") + 1], "12345")
        self.assertEqual(cmd[cmd.index("--format") + 1], DEFAULT_FORMAT_SELECTOR)
        self.assertEqual(
            cmd[cmd.index("--output") + 1], "/tmp/example-workdir/video.%(ext)s"
        )
        self.assertEqual(cmd[-2:], ["--", "https://example.test/video"])


class ErrorClassificationTests(unittest.TestCase):
    LIMIT = 50 * 1024 * 1024

    def classify(self, text):
        return classify_ytdlp_error(text, 1, self.LIMIT)

    def test_too_large(self):
        err = self.classify(
            "ERROR: File is larger than max-filesize (99999999 bytes > 52428800 bytes). Aborting."
        )
        self.assertEqual(err.code, "too_large")
        self.assertIn("50 MB", err.message)

    def test_no_video_format(self):
        err = self.classify("ERROR: Requested format is not available")
        self.assertEqual(err.code, "unsupported")

    def test_network_errors_are_retryable(self):
        for text in (
            "ERROR: [TikTok] 1: Unable to download webpage: HTTP Error 403: Forbidden",
            "ERROR: Unable to download webpage: HTTP Error 429: Too Many Requests",
            "ERROR: Read timed out",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).code, "network")

    def test_unavailable_errors(self):
        for text in (
            "ERROR: [TikTok] 1: Your IP address is blocked from accessing this post",
            "ERROR: [TikTok] 1: Video currently unavailable",
            "ERROR: HTTP Error 404: Not Found",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.classify(text).code, "unavailable")


class VideoDownloaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"

    def tearDown(self):
        self._tmp.cleanup()

    def write_script(self, name: str, body: str) -> str:
        path = self.root / name
        path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def make_downloader(self, script: str, **overrides) -> TikTokDownloader:
        options = dict(
            ytdlp_bin=script,
            max_upload_bytes=1024 * 1024,
            timeout=10,
            work_dir=self.work,
            attempts=1,
            retry_delay=0,
        )
        options.update(overrides)
        return TikTokDownloader(**options)

    def leftover_workdirs(self):
        return list(self.work.iterdir()) if self.work.exists() else []

    SUCCESS_BODY = """
import json, sys
from pathlib import Path
args = sys.argv[1:]
out = Path(args[args.index("--output") + 1])
path = out.with_name(out.name.replace("%(ext)s", "mp4"))
path.write_bytes(b"video-data" * 20)
info = {
    "title": "Fake <video> & test",
    "uploader": "tester",
    "uploader_url": "https://www.tiktok.com/@tester",
    "webpage_url": "https://www.tiktok.com/@tester/video/123",
    "duration": 12.4,
    "width": 720,
    "height": 1280,
    "format_id": "h264_720p",
    "format_note": "Direct video",
}
(path.parent / "video.info.json").write_text(json.dumps(info), encoding="utf-8")
print(path)
"""

    def test_successful_download_and_cleanup(self):
        script = self.write_script("yt-dlp-ok", self.SUCCESS_BODY)
        downloader = self.make_downloader(script)
        video = asyncio.run(downloader.download(SAMPLE_URL))
        self.assertTrue(video.file_path.is_file())
        self.assertEqual(video.file_size, 200)
        self.assertEqual(video.title, "Fake <video> & test")
        self.assertEqual(video.duration, 12)
        video.cleanup()
        self.assertEqual(self.leftover_workdirs(), [])

    def test_network_error_is_retried_once(self):
        counter = self.root / "count.txt"
        body = f"""
import sys
from pathlib import Path
counter = Path({str(counter)!r})
count = int(counter.read_text()) if counter.exists() else 0
count += 1
counter.write_text(str(count))
if count == 1:
    print("ERROR: [TikTok] 1: HTTP Error 403: Forbidden", file=sys.stderr)
    sys.exit(1)
args = sys.argv[1:]
out = Path(args[args.index("--output") + 1])
path = out.with_name(out.name.replace("%(ext)s", "mp4"))
path.write_bytes(b"retry-ok")
print(path)
"""
        script = self.write_script("yt-dlp-retry", body)
        downloader = self.make_downloader(script, attempts=2)
        video = asyncio.run(downloader.download(SAMPLE_URL))
        self.assertEqual(counter.read_text(), "2")
        video.cleanup()
        self.assertEqual(self.leftover_workdirs(), [])

    def test_timeout_kills_process_and_cleans_up(self):
        script = self.write_script("yt-dlp-slow", "import time\ntime.sleep(30)\n")
        downloader = self.make_downloader(script, timeout=0.2)
        started = time.monotonic()
        with self.assertRaises(DownloadError) as ctx:
            asyncio.run(downloader.download(SAMPLE_URL))
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(self.leftover_workdirs(), [])

    def test_cleanup_stale_workdirs(self):
        self.work.mkdir(parents=True)
        old = self.work / f"{WORKDIR_PREFIX}old"
        fresh = self.work / f"{WORKDIR_PREFIX}fresh"
        other = self.work / "other-dir"
        for path in (old, fresh, other):
            path.mkdir()
        old_time = time.time() - 7200
        os.utime(old, (old_time, old_time))
        os.utime(other, (old_time, old_time))
        downloader = self.make_downloader(str(self.root / "unused"))
        removed = downloader.cleanup_stale_workdirs(max_age_seconds=3600)
        self.assertEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(other.exists())


if __name__ == "__main__":
    unittest.main()
