#!/usr/bin/env python3
"""Offline tests for the Telegram bot: config, captions, cooldowns and handlers."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, Update, User
from telegram.constants import ChatAction, ParseMode
from telegram.error import TelegramError

import bot
from downloader import DownloadedVideo

TOKEN = "123456789:AAFakeTokenForTests1234567890"
SAMPLE_URL = "https://www.tiktok.com/@cnn/video/7489575527632833838"


def make_video(**overrides) -> DownloadedVideo:
    data = dict(
        file_path=Path("/tmp/video.mp4"),
        workdir=Path("/tmp/work"),
        title="A Tennessee bride posted a video",
        uploader="cnn",
        uploader_url="https://www.tiktok.com/@cnn",
        webpage_url="https://www.tiktok.com/@cnn/video/1?is_from_webapp=1&sender_device=pc",
        duration=110,
        width=1080,
        height=1920,
        file_size=8590939,
        format_id="h264_1080p",
        format_note="Direct video",
        has_watermark=False,
    )
    data.update(overrides)
    return DownloadedVideo(**data)


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        settings = bot.parse_settings({"TELEGRAM_BOT_TOKEN": TOKEN})
        self.assertEqual(settings.token, TOKEN)
        self.assertEqual(settings.log_level, "INFO")
        self.assertEqual(settings.max_upload_mb, 50)
        self.assertEqual(settings.max_concurrent_downloads, 4)
        self.assertEqual(settings.user_cooldown_seconds, 0.0)
        self.assertEqual(settings.download_timeout_seconds, 180.0)
        self.assertIsNone(settings.work_dir)
        self.assertIsNone(settings.ytdlp_bin)

    def test_custom_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = bot.parse_settings(
                {
                    "TELEGRAM_BOT_TOKEN": f"  {TOKEN}  ",
                    "LOG_LEVEL": "debug",
                    "MAX_UPLOAD_MB": "25",
                    "MAX_CONCURRENT_DOWNLOADS": "3",
                    "USER_COOLDOWN_SECONDS": "0",
                    "DOWNLOAD_TIMEOUT_SECONDS": "60",
                    "WORK_DIR": tmp,
                    "YTDLP_BIN": "/opt/yt-dlp",
                }
            )
            self.assertEqual(settings.token, TOKEN)
            self.assertEqual(settings.log_level, "DEBUG")
            self.assertEqual(settings.max_upload_mb, 25)
            self.assertEqual(settings.max_concurrent_downloads, 3)
            self.assertEqual(settings.user_cooldown_seconds, 0.0)
            self.assertEqual(settings.download_timeout_seconds, 60.0)
            self.assertEqual(settings.work_dir, Path(tmp).resolve())
            self.assertEqual(settings.ytdlp_bin, "/opt/yt-dlp")

    def test_missing_or_malformed_token(self):
        for token in ("", "   ", "not-a-token", "123:short", "123:abc def"):
            with self.subTest(token=token):
                with self.assertRaises(bot.ConfigError):
                    bot.parse_settings({"TELEGRAM_BOT_TOKEN": token})

    def test_invalid_values(self):
        bad_envs = [
            {"LOG_LEVEL": "verbose"},
            {"MAX_UPLOAD_MB": "0"},
            {"MAX_UPLOAD_MB": "51"},
            {"MAX_UPLOAD_MB": "many"},
            {"MAX_CONCURRENT_DOWNLOADS": "0"},
            {"MAX_CONCURRENT_DOWNLOADS": "11"},
            {"MAX_CONCURRENT_DOWNLOADS": "two"},
            {"USER_COOLDOWN_SECONDS": "-1"},
            {"USER_COOLDOWN_SECONDS": "3601"},
            {"USER_COOLDOWN_SECONDS": "nan"},
            {"USER_COOLDOWN_SECONDS": "inf"},
            {"USER_COOLDOWN_SECONDS": "soon"},
            {"DOWNLOAD_TIMEOUT_SECONDS": "5"},
            {"DOWNLOAD_TIMEOUT_SECONDS": "1801"},
            {"DOWNLOAD_TIMEOUT_SECONDS": "later"},
        ]
        for extra in bad_envs:
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, **extra}
            with self.subTest(extra=extra):
                with self.assertRaises(bot.ConfigError):
                    bot.parse_settings(env)

    def test_load_dotenv(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "# comment\n"
                "TIKTOK_TEST_FOO=fromfile\n"
                "export TIKTOK_TEST_BAR='quoted value'\n"
                'TIKTOK_TEST_BAZ="double quoted"\n'
                "TIKTOK_TEST_EXISTING=fromfile\n"
                "not a valid line\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"TIKTOK_TEST_EXISTING": "from-env"},
                clear=True,
            ):
                bot.load_dotenv(path)
                self.assertEqual(os.environ["TIKTOK_TEST_FOO"], "fromfile")
                self.assertEqual(os.environ["TIKTOK_TEST_BAR"], "quoted value")
                self.assertEqual(os.environ["TIKTOK_TEST_BAZ"], "double quoted")
                self.assertEqual(os.environ["TIKTOK_TEST_EXISTING"], "from-env")

    def test_load_dotenv_missing_file_is_noop(self):
        bot.load_dotenv(Path("/definitely/not/here/.env"))


class CaptionTests(unittest.TestCase):
    def test_standard_caption_shows_only_title_and_owner(self):
        video = make_video(
            title="Cats <3 & dogs > geese",
            uploader="cnn",
            duration=110,
            webpage_url="https://www.tiktok.com/@cnn/video/1?is_from_webapp=1&sender_device=pc",
        )
        caption = bot.format_caption(video)
        self.assertEqual(
            caption,
            "🎬 <b>Cats &lt;3 &amp; dogs &gt; geese</b>\n👤 @cnn",
        )
        self.assertLessEqual(len(caption), bot.MAX_CAPTION_LENGTH)

    def test_watermark_is_not_shown(self):
        caption = bot.format_caption(make_video(has_watermark=True))
        self.assertEqual(caption.count("\n"), 1)
        self.assertNotIn("watermark", caption.lower())

    def test_missing_fields(self):
        video = make_video(title="", uploader="", duration=None)
        caption = bot.format_caption(video)
        self.assertEqual(caption, "🎬 <b>TikTok video</b>")
        self.assertNotIn("👤", caption)
        self.assertNotIn("⏱", caption)
        self.assertNotIn("href=", caption)

    def test_unusual_uploader_is_escaped(self):
        caption = bot.format_caption(make_video(uploader="<b>bad</b> name"))
        self.assertIn("👤 &lt;b&gt;bad&lt;/b&gt; name", caption)
        self.assertNotIn("<b>bad</b>", caption)

    def test_long_title_is_truncated_and_escaped(self):
        caption = bot.format_caption(make_video(title="<&>" * 500))
        self.assertLessEqual(len(caption), bot.MAX_CAPTION_LENGTH)
        self.assertNotIn("<&>", caption)
        self.assertIn("<b>&lt;&amp;&gt;", caption)
        self.assertIn("…</b>", caption)

    def test_format_duration(self):
        self.assertEqual(bot.format_duration(0), "")
        self.assertEqual(bot.format_duration(None), "")
        self.assertEqual(bot.format_duration("nope"), "")
        self.assertEqual(bot.format_duration(-5), "")
        self.assertEqual(bot.format_duration(59), "0:59")
        self.assertEqual(bot.format_duration(60), "1:00")
        self.assertEqual(bot.format_duration(110), "1:50")
        self.assertEqual(bot.format_duration(3600), "1:00:00")
        self.assertEqual(bot.format_duration(3661), "1:01:01")

    def test_telegram_error_messages(self):
        self.assertIn(
            "too large", bot.format_telegram_error(TelegramError("Bad Request: file is too big"), 50)
        )
        self.assertIn(
            "50 MB", bot.format_telegram_error(TelegramError("Bad Request: file is too big"), 50)
        )
        self.assertIn(
            "timed out", bot.format_telegram_error(TelegramError("Request timed out"), 50)
        )
        self.assertIn(
            "can't send messages",
            bot.format_telegram_error(TelegramError("Forbidden: bot was blocked"), 50),
        )
        self.assertIn(
            "couldn't accept", bot.format_telegram_error(TelegramError("odd failure"), 50)
        )


class CooldownTests(unittest.TestCase):
    def make_runtime(self, cooldown):
        return bot.BotRuntime(
            downloader=None,  # type: ignore[arg-type]
            gate=asyncio.Semaphore(1),
            cooldown_seconds=cooldown,
            max_upload_mb=50,
        )

    def test_cooldown_blocks_then_allows(self):
        runtime = self.make_runtime(5.0)
        self.assertEqual(runtime.take_cooldown(1, now=100.0), 0.0)
        self.assertEqual(runtime.take_cooldown(1, now=102.0), 3.0)
        self.assertEqual(runtime.take_cooldown(2, now=102.0), 0.0)
        self.assertEqual(runtime.take_cooldown(1, now=105.5), 0.0)

    def test_zero_cooldown_never_blocks(self):
        runtime = self.make_runtime(0.0)
        self.assertEqual(runtime.take_cooldown(1, now=100.0), 0.0)
        self.assertEqual(runtime.take_cooldown(1, now=100.0), 0.0)


class FakeStatus:
    def __init__(self):
        self.edits: list[str] = []
        self.deleted = 0

    async def edit_text(self, text, *args, **kwargs):
        self.edits.append(text)
        return self

    async def delete(self, *args, **kwargs):
        self.deleted += 1
        return True


class FakeDownloader:
    def __init__(self, base_dir: Path, *, error: Exception | None = None, delay: float = 0.0):
        self.base_dir = base_dir
        self.error = error
        self.delay = delay
        self.calls: list[str] = []
        self.workdirs: list[Path] = []

    async def download(self, url: str) -> DownloadedVideo:
        self.calls.append(url)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        workdir = Path(tempfile.mkdtemp(prefix="test-tiktok-", dir=self.base_dir))
        self.workdirs.append(workdir)
        path = workdir / "video.mp4"
        path.write_bytes(b"fake video data")
        return DownloadedVideo(
            file_path=path,
            workdir=workdir,
            title="Fake <title> & more",
            uploader="tester",
            uploader_url="https://www.tiktok.com/@tester",
            webpage_url="https://www.tiktok.com/@tester/video/123",
            duration=12,
            width=720,
            height=1280,
            file_size=path.stat().st_size,
            format_id="h264_720p",
            format_note="Direct video",
            has_watermark=False,
        )


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.texts: list[tuple[str, dict]] = []
        self.statuses: list[FakeStatus] = []
        self.video_calls: list[dict] = []
        self.document_calls: list[dict] = []
        test = self

        async def fake_reply_text(message, text, *args, **kwargs):
            test.texts.append((text, kwargs))
            status = FakeStatus()
            test.statuses.append(status)
            return status

        async def fake_reply_video(message, *args, **kwargs):
            test.video_calls.append(kwargs)
            return SimpleNamespace(message_id=100)

        async def fake_reply_document(message, *args, **kwargs):
            test.document_calls.append(kwargs)
            return SimpleNamespace(message_id=101)

        for name, func in (
            ("reply_text", fake_reply_text),
            ("reply_video", fake_reply_video),
            ("reply_document", fake_reply_document),
        ):
            patcher = patch.object(Message, name, new=func)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def make_update(
        self,
        text: str | None = "",
        *,
        chat_type: str = "private",
        chat_id: int | None = None,
        user_id: int | None = 7,
        message_id: int = 1,
        is_bot: bool = False,
        caption: str | None = None,
        reply_to_message: Message | None = None,
    ) -> Update:
        if chat_id is None:
            chat_id = 7 if chat_type == "private" else -1007
        chat = Chat(id=chat_id, type=chat_type)
        from_user = (
            User(id=user_id, first_name="Tester", is_bot=is_bot, username="tester")
            if user_id is not None
            else None
        )
        message = Message(
            message_id=message_id,
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=from_user,
            text=text if caption is None else None,
            caption=caption,
            reply_to_message=reply_to_message,
        )
        return Update(update_id=message_id, message=message)

    def make_runtime(self, downloader, *, cooldown: float = 5.0, gate=None) -> bot.BotRuntime:
        return bot.BotRuntime(
            downloader=downloader,
            gate=gate or asyncio.Semaphore(2),
            cooldown_seconds=cooldown,
            max_upload_mb=50,
        )

    def make_context(self, runtime, *, args=None):
        return SimpleNamespace(
            application=SimpleNamespace(bot_data={"runtime": runtime}),
            bot=SimpleNamespace(
                send_chat_action=AsyncMock(return_value=True),
                send_message=AsyncMock(side_effect=AssertionError("no fallback expected")),
            ),
            args=list(args or []),
        )

    def test_private_link_downloads_and_uploads_video(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update(f"Watch this! {SAMPLE_URL}?lang=en")

        asyncio.run(bot.handle_message(update, context))

        self.assertEqual(downloader.calls, [f"{SAMPLE_URL}?lang=en"])
        self.assertEqual(len(self.video_calls), 1)
        self.assertEqual(self.document_calls, [])
        kwargs = self.video_calls[0]
        self.assertEqual(kwargs["parse_mode"], ParseMode.HTML)
        self.assertTrue(kwargs["supports_streaming"])
        self.assertEqual(kwargs["duration"], 12)
        self.assertEqual(kwargs["width"], 720)
        self.assertEqual(kwargs["height"], 1280)
        self.assertEqual(kwargs["reply_parameters"].message_id, 1)
        self.assertEqual(kwargs["read_timeout"], 120)
        self.assertEqual(kwargs["write_timeout"], 120)
        caption = kwargs["caption"]
        self.assertEqual(
            caption,
            "🎬 <b>Fake &lt;title&gt; &amp; more</b>\n👤 @tester",
        )
        self.assertFalse(Path(kwargs["video"]).exists())
        self.assertFalse(downloader.workdirs[0].exists())

        self.assertEqual(len(self.statuses), 1)
        self.assertEqual(len(self.statuses[0].edits), 0)
        self.assertEqual(self.video_calls[0]["caption"].count("\n"), 1)

    def test_caption_link_is_downloaded(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update(caption="https://vt.tiktok.com/ZScap123/")
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(downloader.calls, ["https://vt.tiktok.com/ZScap123/"])
        self.assertEqual(len(self.video_calls), 1)

    def test_group_link_is_downloaded(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update(
            "look https://vt.tiktok.com/ZSgroup123/",
            chat_type="supergroup",
            chat_id=-1009876543210,
        )
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(downloader.calls, ["https://vt.tiktok.com/ZSgroup123/"])
        self.assertEqual(len(self.video_calls), 1)
        self.assertEqual(self.video_calls[0]["reply_parameters"].message_id, 1)

    def test_plain_group_chatter_is_ignored(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update(
            "hello everyone", chat_type="supergroup", chat_id=-1009876543210
        )
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(self.texts, [])
        self.assertEqual(downloader.calls, [])
        self.assertEqual(self.video_calls, [])

    def test_plain_private_message_gets_hint(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update("hello")
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(downloader.calls, [])
        self.assertEqual(len(self.texts), 1)
        self.assertIn("Send me a <b>TikTok video or photo link</b>", self.texts[0][0])
        self.assertLess(len(self.texts[0][0]), 120)

    def test_photo_link_is_downloaded(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update(
            "https://www.tiktok.com/@cnn/photo/7489575527632833838"
        )
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(downloader.calls, ["https://www.tiktok.com/@cnn/photo/7489575527632833838"])
        self.assertEqual(len(self.video_calls), 1)
        self.assertEqual(self.document_calls, [])

    def test_bot_sender_is_ignored(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update("https://vt.tiktok.com/ZSbot/", is_bot=True)
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(self.texts, [])
        self.assertEqual(downloader.calls, [])

    def test_cooldown_blocks_second_request(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader, cooldown=60.0))

        async def scenario():
            await bot.handle_message(
                self.make_update("https://vt.tiktok.com/ZSfirst/", message_id=1), context
            )
            await bot.handle_message(
                self.make_update("https://vt.tiktok.com/ZSsecond/", message_id=2), context
            )

        asyncio.run(scenario())
        self.assertEqual(downloader.calls, ["https://vt.tiktok.com/ZSfirst/"])
        self.assertEqual(len(self.video_calls), 1)
        self.assertEqual(len(self.texts), 2)
        self.assertIn("Please wait", self.texts[1][0])
        self.assertIn("second", self.texts[1][0])
        self.assertTrue(self.texts[1][1]["disable_notification"])
        self.assertEqual(self.statuses[0].deleted, 1)
        self.assertEqual(len(self.statuses), 2)
        self.assertEqual(self.statuses[1].edits, [])

    def test_zero_cooldown_allows_back_to_back_requests(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader, cooldown=0.0))

        async def scenario():
            await bot.handle_message(
                self.make_update("https://vt.tiktok.com/ZSone/", message_id=1), context
            )
            await bot.handle_message(
                self.make_update("https://vt.tiktok.com/ZStwo/", message_id=2), context
            )

        asyncio.run(scenario())
        self.assertEqual(
            downloader.calls,
            ["https://vt.tiktok.com/ZSone/", "https://vt.tiktok.com/ZStwo/"],
        )
        self.assertEqual(len(self.video_calls), 2)
        self.assertTrue(all(not path.exists() for path in downloader.workdirs))

    def test_download_error_edits_status(self):
        error = bot.DownloadError("unavailable", "This video isn't available & gone")
        downloader = FakeDownloader(self.root, error=error)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update("https://vt.tiktok.com/ZSfail/")
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(self.video_calls, [])
        self.assertEqual(len(self.texts), 2)
        self.assertTrue(self.texts[0][0].startswith("⏳"))
        self.assertIn("This video isn't available", self.texts[1][0])
        self.assertIn("&amp; gone", self.texts[1][0])

    def test_unexpected_exception_is_handled(self):
        downloader = FakeDownloader(self.root, error=RuntimeError("boom"))
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update("https://vt.tiktok.com/ZSboom/")
        with self.assertLogs("bot", level="ERROR"):
            asyncio.run(bot.handle_message(update, context))
        self.assertEqual(len(self.texts), 2)
        self.assertTrue(self.texts[0][0].startswith("⏳"))
        self.assertIn("Something went wrong", self.texts[1][0])
        self.assertEqual(self.video_calls, [])

    def test_upload_error_is_reported_and_temp_files_cleaned(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        update = self.make_update("https://vt.tiktok.com/ZSupload/")

        async def failing_reply_video(message, *args, **kwargs):
            raise TelegramError("Bad Request: file is too big")

        with patch.object(Message, "reply_video", new=failing_reply_video):
            with self.assertLogs("bot", level="WARNING"):
                asyncio.run(bot.handle_message(update, context))

        self.assertEqual(len(self.texts), 2)
        self.assertTrue(self.texts[0][0].startswith("⏳"))
        self.assertIn("too large", self.texts[1][0])
        self.assertIn("50 MB", self.texts[1][0])
        self.assertFalse(downloader.workdirs[0].exists())

    def test_queue_does_not_delay_messages(self):
        downloader = FakeDownloader(self.root, delay=0.05)
        runtime = self.make_runtime(
            downloader, cooldown=0.0, gate=asyncio.Semaphore(1)
        )
        context = self.make_context(runtime)

        async def scenario():
            await asyncio.gather(
                bot.handle_message(
                    self.make_update("https://vt.tiktok.com/ZS1/", user_id=1, message_id=1),
                    context,
                ),
                bot.handle_message(
                    self.make_update("https://vt.tiktok.com/ZS2/", user_id=2, message_id=2),
                    context,
                ),
            )

        asyncio.run(scenario())
        self.assertEqual(len(self.video_calls), 2)
        self.assertEqual(len(self.statuses), 2)
        self.assertTrue(len(self.statuses[0].edits) >= 0)
        self.assertTrue(len(self.statuses[1].edits) >= 0)

    def test_download_command_with_argument(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(
            self.make_runtime(downloader), args=["https://vt.tiktok.com/ZSargs/"]
        )
        update = self.make_update("/download https://vt.tiktok.com/ZSargs/")
        asyncio.run(bot.cmd_download(update, context))
        self.assertEqual(downloader.calls, ["https://vt.tiktok.com/ZSargs/"])
        self.assertEqual(len(self.video_calls), 1)

    def test_download_command_uses_replied_message(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader), args=[])
        target = self.make_update("see https://vt.tiktok.com/ZSreply/", message_id=5).message
        update = self.make_update("/download", message_id=6, reply_to_message=target)
        asyncio.run(bot.cmd_download(update, context))
        self.assertEqual(downloader.calls, ["https://vt.tiktok.com/ZSreply/"])
        self.assertEqual(len(self.video_calls), 1)

    def test_download_command_without_link_shows_usage(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader), args=[])
        update = self.make_update("/download")
        asyncio.run(bot.cmd_download(update, context))
        self.assertEqual(downloader.calls, [])
        self.assertEqual(len(self.texts), 1)
        self.assertIn("Send a TikTok video or photo link with the command", self.texts[0][0])

    def test_start_and_help(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader))
        asyncio.run(bot.cmd_start(self.make_update("/start", message_id=1), context))
        asyncio.run(bot.cmd_help(self.make_update("/help", message_id=2), context))
        self.assertEqual(len(self.texts), 2)
        self.assertIn("Send me a <b>TikTok video or photo link</b>", self.texts[0][0])
        self.assertIn("/help", self.texts[0][0])
        self.assertLess(len(self.texts[0][0]), 120)
        self.assertIn("How to download a TikTok video", self.texts[1][0])
        self.assertIn("/download &lt;link&gt;", self.texts[1][0])
        self.assertEqual(self.video_calls, [])

    def test_channel_post_without_user(self):
        downloader = FakeDownloader(self.root)
        context = self.make_context(self.make_runtime(downloader, cooldown=0.0))
        update = self.make_update(
            "https://vt.tiktok.com/ZSchannel/",
            chat_type="channel",
            chat_id=-1001234567890,
            user_id=None,
        )
        asyncio.run(bot.handle_message(update, context))
        self.assertEqual(downloader.calls, ["https://vt.tiktok.com/ZSchannel/"])
        self.assertEqual(len(self.video_calls), 1)


if __name__ == "__main__":
    unittest.main()
