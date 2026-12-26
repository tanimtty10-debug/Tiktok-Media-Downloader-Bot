# TikTok Video Downloader Bot

A Telegram bot that turns a public TikTok link into a video sent straight back to the chat — without the watermark whenever TikTok provides a clean version.

Paste a TikTok share link, and the bot downloads the video with `yt-dlp`, checks it fits Telegram's upload limit, and replies with the video captioned with just its title and creator.

## Features

- **Paste-and-go:** finds TikTok links inside normal messages and captions, including short share links (`vt.tiktok.com`, `vm.tiktok.com`, `tiktok.com/t/…`).
- **Private chats and groups:** works with `/download <link>`, reply-to-link, or automatic link detection in groups.
- **Native video upload:** sends a real Telegram video (not a document) with streaming support, caption and fallback to document for unusual formats.
- **Smart format choice:** prefers a clean, non-watermarked MP4 with audio.
- **Safe link handling:** only TikTok video links are accepted; lookalike domains, profile links and photo/slideshow posts are rejected before anything is downloaded.
- **Reliable:** isolated temp folders, per-user cooldown, download queue, subprocess timeout, one automatic retry for transient network errors, stale-file cleanup and strict size checks.
- **Clear errors:** friendly messages for private/removed videos, region blocks, oversized videos, timeouts and rate limits.
- **No token leaks:** HTTP client request logging is suppressed so bot tokens do not end up in logs.

## Requirements

- Python 3.10+ (tested on Python 3.14; Docker uses 3.12)
- Internet access to `api.telegram.org` and TikTok
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

No `ffmpeg` is required for normal TikTok videos because the bot selects progressive MP4 formats.

## Setup

1. **Create the bot:** in Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot`, pick a name and username, and copy the token (looks like `123456789:AA…`).

2. **Configure the token:** the `.env` file in this folder already holds `TELEGRAM_BOT_TOKEN`. To configure a different token, edit `.env` (or copy `.env.example` to `.env`).

3. **Start the bot:**

   ```bash
   sh run.sh
   ```

   Device shared storage is mounted `noexec`, so scripts cannot be executed directly from this folder — always launch with `sh run.sh`. The virtual environment is created in `$HOME/projects/.buildtools/telebot-venv` (app-private storage) and installs `python-telegram-bot` and `yt-dlp` on the first run. Later runs start immediately.

   Manual alternative:

   ```bash
   VENV="$HOME/projects/.buildtools/telebot-venv"
   python3 -m venv "$VENV"
   "$VENV/bin/pip" install -r requirements.txt
   "$VENV/bin/python" bot.py
   ```

4. **Use it:** open your bot in Telegram, press **Start**, and send a TikTok video link.

### Using it in groups and channels

- **Default privacy mode:** add the bot to the group. Use `/download <link>`, or reply to a message containing a TikTok link with `/download`.
- **Automatic link detection in groups:** an admin should open @BotFather → `/setprivacy` → choose the bot → **Disable**, or make the bot a group admin. Then any TikTok link posted in the group is downloaded automatically.
- **Channels:** add the bot as an admin and post a TikTok link, or use `/download <link>`.

## Commands

| Command | What it does |
|---|---|
| `/start` | Welcome message with supported links and limits |
| `/help` | Step-by-step guide, limits and troubleshooting |
| `/download <link>` | Download a TikTok video link (useful in groups) |
| `/download` as a reply | Download the TikTok link in the message you replied to |
| Plain TikTok link | Downloaded automatically in private chats, and in groups when the bot can read messages |

## Configuration

Set these in `.env` (or as environment variables; real environment variables take precedence):

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | *(required)* | Token from @BotFather |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` |
| `MAX_UPLOAD_MB` | `50` | Maximum video size in MB. Telegram's cloud Bot API allows bots to upload up to 50 MB; allowed range is 1–50 |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Downloads running at once (1–10). Extra requests wait in a queue |
| `USER_COOLDOWN_SECONDS` | `5` | Minimum seconds between link requests from the same user (0 disables) |
| `DOWNLOAD_TIMEOUT_SECONDS` | `180` | Maximum time for one yt-dlp attempt (10–1800) |
| `WORK_DIR` | system temp dir | Where temporary download folders are created |
| `YTDLP_BIN` | beside Python / `yt-dlp` | Custom path to the yt-dlp executable |

## How it works

1. The message text (or caption / replied-to message) is scanned for a TikTok URL.
2. The URL is normalized and validated: only `tiktok.com` hosts, no credentials/ports, and only single-video paths or share links. Only text links to TikTok are ever passed to yt-dlp.
3. A per-user cooldown and a concurrency gate (queue) keep the bot responsive.
4. yt-dlp runs in a private temporary folder with:
   - progressive MP4 + audio format selection,
   - a format filter that excludes `download*` streams marked as watermarked,
   - H.264 preferred when resolution is equal,
   - a hard `--max-filesize` matching `MAX_UPLOAD_MB`, plus a final size check.
5. The bot uploads the file as a Telegram video (or document for non-video extensions) with an HTML caption and deletes the temp folder afterwards.
6. A network failure such as `HTTP 403`, `429` or a timeout is retried once automatically. Private, removed, region-restricted or otherwise unavailable posts get a specific error message.

### About watermarks

yt-dlp's TikTok extractor marks formats that include TikTok's watermark. The bot's default format filter avoids those and prefers the clean playback stream. Some videos only expose a watermarked download; the caption stays minimal (title and creator only) either way.

## Telegram limits and supported content

- **Public video posts only.** Private videos, friends-only posts, removed videos and some region-restricted posts cannot be downloaded.
- **50 MB maximum** for bot uploads through Telegram's cloud Bot API. Larger videos are refused with a clear message.
- **Photo and slideshow posts are not supported** — only videos.
- **One link per message** is processed (the first valid one).
- TikTok may temporarily block requests from a server/device IP. Such errors are retried once, then reported to the user; try again later.
- Respect copyright and TikTok's terms when downloading and sharing content.

## Running in the background

```bash
VENV="$HOME/projects/.buildtools/telebot-venv"
LOG="$HOME/projects/.buildtools/telebot.log"
nohup "$VENV/bin/python" bot.py > "$LOG" 2>&1 &
echo $! > "$HOME/projects/.buildtools/telebot.pid"
```

Useful commands:

```bash
tail -f "$HOME/projects/.buildtools/telebot.log"       # follow logs
kill "$(cat "$HOME/projects/.buildtools/telebot.pid")"  # stop the bot
```

Only one polling instance can use a bot token at a time. A second instance logs `409 Conflict` from Telegram and keeps retrying.

## Updating yt-dlp

TikTok changes its site and anti-bot checks regularly. If downloads start failing, update yt-dlp first:

```bash
"$HOME/projects/.buildtools/telebot-venv/bin/python" -m pip install -U yt-dlp
```

Then restart the bot.

## Tests

The test suite is offline — it uses a fake yt-dlp executable and fake Telegram message methods, so no token or network is needed:

```bash
"$HOME/projects/.buildtools/telebot-venv/bin/python" -m unittest discover -s tests -t . -v
```

It covers link extraction/validation (including lookalike domains and photo posts), error classification, yt-dlp command construction, download cleanup, timeouts, retries, caption escaping/limits, config parsing, cooldowns, queueing and the Telegram handlers.

## Docker

```bash
docker build -t tiktok-downloader-bot .
docker run -d \
  --name tiktok-downloader-bot \
  --restart unless-stopped \
  --env-file .env \
  tiktok-downloader-bot
```

The image contains only `bot.py`, `downloader.py` and the installed dependencies; the token is passed at runtime. Docker logs: `docker logs -f tiktok-downloader-bot`.

## Project layout

```text
/storage/emulated/0/telebot/
├── bot.py              # Telegram handlers, config, captions and upload flow
├── downloader.py       # URL validation, yt-dlp subprocess, errors and cleanup
├── .env                # BotFather token (kept here too; protect your shared storage)
├── .env.example
├── tests/
│   ├── test_bot.py     # handler, caption, config and cooldown tests
│   └── test_downloader.py
├── requirements.txt
├── run.sh              # sets up the app-private venv on first run, then starts the bot
├── Dockerfile
└── README.md
```

## Troubleshooting

| Message / symptom | What it means / what to do |
|---|---|
| `TELEGRAM_BOT_TOKEN is not set` | Copy `.env.example` to `.env` and add the BotFather token |
| `This TikTok video isn't available to the bot` | The post is private, removed, region-restricted, or TikTok is blocking the bot's IP for this post. Check the link in a browser and try again later |
| `TikTok didn't respond or refused the request` | Transient TikTok `403`/`429`/timeout. The bot already retried once; wait a moment and try again |
| `larger than Telegram's 50 MB bot upload limit` | The video is too large for Telegram's cloud Bot API |
| `Photo and slideshow posts aren't supported` | Send a normal video post instead |
| Bot says nothing when a link is posted in a group | Group privacy mode is on. Use `/download <link>`, reply with `/download`, or disable privacy in @BotFather |
| Bot doesn't see any messages in a group | Disable privacy mode in @BotFather, or make the bot an admin |
| `409 Conflict` in logs | Another process is polling with the same token |
| Downloads suddenly fail for all links | Update yt-dlp: `"$HOME/projects/.buildtools/telebot-venv/bin/python" -m pip install -U yt-dlp` and restart |
