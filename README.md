# ReClip

A self-hosted, open-source video and audio downloader with a clean web UI. Paste links from YouTube, TikTok, Instagram, Twitter/X, and 1000+ other sites — download as MP4 or MP3.

![Python](https://img.shields.io/badge/python-3.8+-blue)
![License](https://img.shields.io/badge/license-MIT-green)

![ReClip MP3 Mode](assets/preview-mp3.png)

## Features

- Download videos from 1000+ supported sites (via [yt-dlp](https://github.com/yt-dlp/yt-dlp))
- MP4 video or MP3 audio extraction
- Quality/resolution picker with accurate per-resolution file sizes
- Single-pass URL fetch with 10-minute in-memory metadata cache (instant MP4/MP3 switching)
- Clip trimming — set optional start and end timestamps (`SS`, `MM:SS`, `HH:MM:SS`)
- Bulk downloads with configurable parallel queue (1, 2, or 3 simultaneous downloads)
- Clipboard watcher — auto-adds copied video links when returning to the tab
- YouTube search — type a query instead of a URL
- Playlist import with batch selection
- Metadata editing (title, artist, album for MP3)
- Optional English subtitle embedding (MP4) and thumbnail/cover art embedding (MP3/MP4)
- Optional SponsorBlock integration (auto-removes sponsor and self-promo segments)
- Custom save folder picker (persisted across sessions) with one-click reset
- Live `yt-dlp` and `ffmpeg` status badges with one-click engine updater (IPv4-safe `pip`)
- Universal cancellation — cancel any fetch or download (or stop the whole parallel batch)
- Global batch progress bar
- Drag & drop links from another tab
- Desktop notifications when downloads finish
- Automatic URL deduplication & download history
- Bot bypass via browser cookies
- Clean, responsive dark/light UI — no frameworks, no build step
- Production-grade server (Waitress) for Windows stability

## Quick Start

### Windows

```bash
git clone https://github.com/shekhawat-ajay/reclip.git
cd reclip
reclip.bat
```

### macOS / Linux

```bash
brew install yt-dlp ffmpeg    # or apt install ffmpeg && pip install yt-dlp
git clone https://github.com/shekhawat-ajay/reclip.git
cd reclip
./reclip.sh
```

Open **http://localhost:8899**.

### Docker

```bash
docker build -t reclip . && docker run -p 8899:8899 reclip
```

## Usage

1. Paste one or more video URLs into the input box (or type a search query)
2. Choose **MP4** (video) or **MP3** (audio)
3. Click **Fetch** to load video info and thumbnails
4. Select quality/resolution if available
5. Click **Download** on individual videos, or use **Download All** for batch

## Supported Sites

Anything [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md), including:

YouTube, TikTok, Instagram, Twitter/X, Reddit, Facebook, Vimeo, Twitch, Dailymotion, SoundCloud, Loom, Streamable, Pinterest, Tumblr, Threads, LinkedIn, and many more.

## Stack

- **Backend:** Python + Flask + Waitress
- **Frontend:** Vanilla HTML/CSS/JS (single file, no build step)
- **Download engine:** [yt-dlp](https://github.com/yt-dlp/yt-dlp) + [ffmpeg](https://ffmpeg.org/)
- **Dependencies:** 5 (Flask, yt-dlp, yt-dlp-ejs, mutagen, Waitress)

## Disclaimer

This tool is intended for personal use only. Please respect copyright laws and the terms of service of the platforms you download from. The developers are not responsible for any misuse of this tool.

## License

[MIT](LICENSE)
