import os
import re
import sys
import time
import uuid
import glob
import json
import subprocess
import threading
import shutil
import urllib.request
import zipfile
from urllib.parse import urlparse, parse_qs
from flask import Flask, request, jsonify, send_file, render_template
from waitress import serve

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
JOB_TTL = 3600           # 1 hour — how long to keep completed jobs
MAX_JOBS = 50            # maximum concurrent job records
FETCH_TIMEOUT = 60       # seconds to wait for yt-dlp info fetch
DOWNLOAD_TIMEOUT = 300   # seconds to wait for yt-dlp download
INFO_CACHE_TTL = 600     # 10 minutes — cache fetched video metadata
INFO_CACHE_MAX = 100
FFMPEG_RELEASE_ZIP = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

# ---------------------------------------------------------------------------
# App & Path Setup
# ---------------------------------------------------------------------------
app = Flask(__name__)
DOWNLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

if sys.platform == "win32":
    APP_DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "ReClip")
else:
    APP_DATA_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "reclip")

CONFIG_PATH = os.path.join(APP_DATA_DIR, "config.json")
DEFAULT_DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads", "ReClip")
USER_FFMPEG_PATH = os.path.join(APP_DATA_DIR, "bin", "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")

# ---------------------------------------------------------------------------
# Thread-safe state
# ---------------------------------------------------------------------------
_lock = threading.Lock()
_update_lock = threading.Lock()
_ytdlp_version_cache = None
_ffmpeg_status_cache = None
_info_cache = {}
jobs = {}
active_processes = {}


# ---------------------------------------------------------------------------
# Settings & Helpers
# ---------------------------------------------------------------------------
def get_silent_popen_kwargs(**extra):
    """Build subprocess kwargs that hide the console window on Windows."""
    kwargs = {**extra}
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
    return kwargs


def load_config():
    """Load persisted user configuration from CONFIG_PATH."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(cfg):
    """Persist user configuration atomically to CONFIG_PATH."""
    os.makedirs(APP_DATA_DIR, exist_ok=True)
    tmp_path = CONFIG_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp_path, CONFIG_PATH)


def get_download_dir():
    """Return the active user output directory, creating it if needed."""
    cfg = load_config()
    custom = (cfg.get("download_dir") or "").strip()
    target = custom if custom else DEFAULT_DOWNLOADS
    try:
        os.makedirs(target, exist_ok=True)
        return target
    except OSError:
        os.makedirs(DEFAULT_DOWNLOADS, exist_ok=True)
        return DEFAULT_DOWNLOADS


def set_download_dir(path):
    """Validate, create, and persist a custom output folder (or reset when empty)."""
    cleaned = (path or "").strip()
    target = os.path.abspath(os.path.expanduser(cleaned)) if cleaned else DEFAULT_DOWNLOADS
    os.makedirs(target, exist_ok=True)
    if not os.path.isdir(target):
        raise ValueError("Selected path is not a directory")
    cfg = load_config()
    if cleaned:
        cfg["download_dir"] = target
    else:
        cfg.pop("download_dir", None)
    save_config(cfg)
    return target


def get_ffmpeg_location():
    """Return the directory containing ffmpeg, or None if not found."""
    if os.path.isfile(USER_FFMPEG_PATH):
        return os.path.dirname(USER_FFMPEG_PATH)
    local_bin = os.path.join(os.path.dirname(sys.executable), "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    if os.path.isfile(local_bin):
        return os.path.dirname(local_bin)
    found = shutil.which("ffmpeg")
    if found:
        return os.path.dirname(found)
    return None


def get_ffmpeg_status(force_refresh=False):
    """Return availability and short version string for ffmpeg."""
    global _ffmpeg_status_cache
    if _ffmpeg_status_cache and not force_refresh:
        return _ffmpeg_status_cache
    ff_dir = get_ffmpeg_location()
    if not ff_dir:
        return {"available": False, "version": "missing", "path": ""}
    ff_bin = os.path.join(ff_dir, "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    if not os.path.isfile(ff_bin):
        ff_bin = shutil.which("ffmpeg") or "ffmpeg"
    version_str = "installed"
    try:
        kwargs = get_silent_popen_kwargs(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        res = subprocess.run([ff_bin, "-version"], timeout=5, **kwargs)
        if res.returncode == 0 and res.stdout.strip():
            first = res.stdout.strip().splitlines()[0]
            parts = first.split()
            if len(parts) >= 3 and parts[0].lower() == "ffmpeg" and parts[1].lower() == "version":
                version_str = parts[2].split("-")[0]
    except Exception:
        pass
    _ffmpeg_status_cache = {"available": True, "version": version_str, "path": ff_dir}
    return _ffmpeg_status_cache


def get_ytdlp_version(force_refresh=False):
    """Return the active yt-dlp Python package version string."""
    global _ytdlp_version_cache
    if _ytdlp_version_cache and not force_refresh:
        return _ytdlp_version_cache
    try:
        kwargs = get_silent_popen_kwargs(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        res = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], timeout=10, **kwargs)
        if res.returncode == 0 and res.stdout.strip():
            _ytdlp_version_cache = res.stdout.strip().splitlines()[0]
            return _ytdlp_version_cache
    except Exception:
        pass
    return "unknown"


def format_size(b):
    """Format bytes into a human-readable string."""
    if b is None:
        return ""
    for unit in ["", "K", "M", "G"]:
        if b < 1024:
            return f"{b:.1f}{unit}B"
        b /= 1024
    return f"{b:.1f}TB"


# ---------------------------------------------------------------------------
# Job management
# ---------------------------------------------------------------------------
def cleanup_jobs():
    """Remove completed/errored jobs older than JOB_TTL and their files."""
    now = time.time()
    with _lock:
        expired = [jid for jid, j in jobs.items()
                   if j.get("status") in ("done", "error")
                   and now - j.get("created", now) > JOB_TTL]
        for jid in expired:
            for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{jid}.*")):
                try:
                    os.remove(f)
                except OSError:
                    pass
            jobs.pop(jid, None)
        # Hard cap: if still too many, drop oldest completed
        if len(jobs) > MAX_JOBS:
            completed = sorted(
                [(jid, j) for jid, j in jobs.items() if j.get("status") in ("done", "error")],
                key=lambda x: x[1].get("created", 0),
            )
            for jid, _ in completed[:len(jobs) - MAX_JOBS]:
                for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{jid}.*")):
                    try:
                        os.remove(f)
                    except OSError:
                        pass
                jobs.pop(jid, None)


# ---------------------------------------------------------------------------
# Download worker
# ---------------------------------------------------------------------------
_TIMESTAMP_RE = re.compile(r"^\d+(?::\d{1,2}){0,2}(?:\.\d+)?$")


def _parse_timestamp_seconds(ts):
    """Parse SS, MM:SS, or HH:MM:SS timestamp into seconds."""
    if not _TIMESTAMP_RE.match(ts):
        raise ValueError(f"Invalid timestamp '{ts}'. Use SS, MM:SS, or HH:MM:SS.")
    parts = ts.split(":")
    if len(parts) > 1 and any(float(p) >= 60 for p in parts[1:]):
        raise ValueError(f"Minutes/seconds must be under 60 in '{ts}'.")
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total


def _build_trim_section(trim_start, trim_end):
    """Validate optional start/end timestamps and return yt-dlp --download-sections spec."""
    start = (trim_start or "").strip()
    end = (trim_end or "").strip()
    if not start and not end:
        return None
    start_sec = _parse_timestamp_seconds(start) if start else 0.0
    if end:
        end_sec = _parse_timestamp_seconds(end)
        if end_sec <= start_sec:
            raise ValueError("End time must be greater than start time.")
    return f"*{start or '0'}-{end or 'inf'}"


ALLOWED_AUDIO_FORMATS = {"mp3", "m4a", "flac", "wav"}
ALLOWED_VIDEO_CONTAINERS = {"mp4", "mkv", "webm"}
FILENAME_TEMPLATES = {"title", "uploader_title", "title_date"}
_SUB_LANG_RE = re.compile(r"^(?:all|[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})?)$")


def _sanitize_component(text, fallback="download"):
    """Keep only safe filename characters and trim whitespace."""
    cleaned = "".join(c for c in (text or "").strip() if c.isalnum() or c in (" ", "-", "_")).strip()
    return cleaned[:120].strip() if cleaned else fallback


def _format_output_stem(template_key, title, uploader="", upload_date=""):
    """Build a sanitized output filename stem according to template_key."""
    safe_title = _sanitize_component(title, "download")
    safe_uploader = _sanitize_component(uploader, "")
    formatted_date = ""
    raw_date = (upload_date or "").strip()
    if re.fullmatch(r"\d{8}", raw_date):
        formatted_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
    if template_key == "uploader_title" and safe_uploader:
        return f"{safe_uploader} - {safe_title}"
    if template_key == "title_date" and formatted_date:
        return f"{safe_title} ({formatted_date})"
    return safe_title


def run_download(job_id, url, format_choice, format_id, metadata=None, browser=None,
                 trim_section=None, embed_subs=False, embed_thumb=False, sponsorblock=False,
                 audio_format="mp3", video_container="mp4", sub_lang="en",
                 save_subs_external=False, filename_template="title",
                 uploader="", upload_date="", playlist_subfolder=False, playlist_title=""):
    with _lock:
        job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")
    progress_re = re.compile(
        r'\[download\]\s+([\d\.]+)%\s+of\s+(?:~\s*)?([\d\.]+\w+)\s+at\s+([\d\.]+\w+/s)\s+ETA\s+([\d:]+)'
    )

    job["percent"] = 0
    job["speed"] = "calculating..."
    job["eta"] = "calculating..."
    job["total_size"] = "calculating..."

    cmd = [sys.executable, "-m", "yt_dlp", "--newline", "--no-playlist", "-o", out_template]

    ffmpeg_dir = get_ffmpeg_location()
    if ffmpeg_dir:
        cmd += ["--ffmpeg-location", ffmpeg_dir]

    if browser:
        cmd += ["--cookies-from-browser", browser]

    if trim_section:
        cmd += ["--download-sections", trim_section, "--force-keyframes-at-cuts"]

    if embed_thumb:
        cmd += ["--embed-thumbnail"]

    if (embed_subs or save_subs_external) and format_choice != "audio":
        cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", sub_lang]
        if embed_subs:
            cmd += ["--embed-subs"]
        if save_subs_external:
            cmd += ["--convert-subs", "srt"]

    if sponsorblock:
        cmd += ["--sponsorblock-remove", "sponsor,selfpromo"]

    if metadata:
        if metadata.get("title"):
            cmd += ["--replace-in-metadata", "title", ".*", metadata["title"]]
        if metadata.get("artist"):
            cmd += ["--replace-in-metadata", "artist", ".*", metadata["artist"]]
        if metadata.get("album"):
            cmd += ["--replace-in-metadata", "album", ".*", metadata["album"]]
        cmd += ["--add-metadata"]

    target_ext = audio_format if format_choice == "audio" else video_container
    if format_choice == "audio":
        cmd += ["-x", "--audio-format", audio_format]
        if format_id and audio_format in ("mp3", "m4a"):
            cmd += ["--audio-quality", f"{format_id}K"]
    elif format_id:
        cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", video_container]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", video_container]

    cmd.append(url)

    try:
        popen_kwargs = get_silent_popen_kwargs(
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
        )
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        process = subprocess.Popen(cmd, **popen_kwargs)
        with _lock:
            active_processes[job_id] = process

        last_error = None
        for line in process.stdout:
            stripped = line.strip()
            if stripped.startswith("ERROR:"):
                last_error = stripped.removeprefix("ERROR:").strip()
            match = progress_re.search(line)
            if match:
                job["percent"] = float(match.group(1))
                job["total_size"] = match.group(2)
                job["speed"] = match.group(3)
                job["eta"] = match.group(4)
            elif "100%" in line:
                job["percent"] = 100

        process.wait(timeout=DOWNLOAD_TIMEOUT)
        with _lock:
            active_processes.pop(job_id, None)

        if process.returncode != 0:
            if job["status"] == "downloading":
                job["status"] = "error"
                job["error"] = last_error or f"Exit code {process.returncode}"
            return

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if not files:
            job["status"] = "error"
            job["error"] = "Download completed but no file was found"
            return

        sub_exts = (".srt", ".vtt", ".ass", ".lrc")
        media_files = [f for f in files if os.path.splitext(f)[1].lower() not in sub_exts]
        sub_files = [f for f in files if os.path.splitext(f)[1].lower() in sub_exts]

        if not media_files:
            job["status"] = "error"
            job["error"] = "Download completed but no media file was found"
            return

        target = [f for f in media_files if f.lower().endswith(f".{target_ext}")]
        chosen = target[0] if target else media_files[0]

        for f in media_files:
            if f != chosen:
                try:
                    os.remove(f)
                except OSError:
                    pass

        job["status"] = "done"
        job["percent"] = 100

        ext = os.path.splitext(chosen)[1]
        base_name = _format_output_stem(filename_template, job.get("title", ""), uploader, upload_date)
        save_dir = get_download_dir()
        if playlist_subfolder and playlist_title:
            safe_pl = _sanitize_component(playlist_title, "")
            if safe_pl:
                save_dir = os.path.join(save_dir, safe_pl)
                os.makedirs(save_dir, exist_ok=True)
        final_filename = f"{base_name}{ext}"
        final_path = os.path.join(save_dir, final_filename)

        counter = 1
        final_stem = base_name
        while os.path.exists(final_path):
            final_stem = f"{base_name} ({counter})"
            final_filename = f"{final_stem}{ext}"
            final_path = os.path.join(save_dir, final_filename)
            counter += 1

        try:
            shutil.move(chosen, final_path)
            job["file"] = final_path
            job["filename"] = final_filename
        except Exception as e:
            try:
                shutil.copy2(chosen, final_path)
                os.remove(chosen)
                job["file"] = final_path
                job["filename"] = final_filename
            except Exception:
                job["status"] = "error"
                job["error"] = f"Failed to save file to Downloads: {str(e)}"
                return

        if save_subs_external and sub_files:
            for sf in sub_files:
                prefix = f"{job_id}."
                sf_name = os.path.basename(sf)
                suffix = sf_name[len(prefix):] if sf_name.startswith(prefix) else os.path.splitext(sf_name)[1].lstrip(".")
                dest_sub = os.path.join(save_dir, f"{final_stem}.{suffix}")
                try:
                    shutil.move(sf, dest_sub)
                except Exception:
                    try:
                        shutil.copy2(sf, dest_sub)
                        os.remove(sf)
                    except OSError:
                        pass
        else:
            for sf in sub_files:
                try:
                    os.remove(sf)
                except OSError:
                    pass

    except subprocess.TimeoutExpired:
        if "process" in locals():
            process.kill()
        with _lock:
            active_processes.pop(job_id, None)
        job["status"] = "error"
        job["error"] = f"Download timed out ({DOWNLOAD_TIMEOUT // 60} min limit)"
    except Exception as e:
        if "process" in locals():
            process.kill()
        with _lock:
            active_processes.pop(job_id, None)
        job["status"] = "error"
        job["error"] = str(e)


# ---------------------------------------------------------------------------
# yt-dlp info helpers & cache
# ---------------------------------------------------------------------------
def parse_entries(stdout):
    """Parse yt-dlp JSON-lines output into a list of entry dicts."""
    entries = []
    for line in stdout.strip().split("\n"):
        if not line:
            continue
        try:
            entry = json.loads(line)
            if entry.get("_type") == "playlist":
                continue
            info = {
                "id": entry.get("id"),
                "url": entry.get("webpage_url") or entry.get("url"),
                "title": entry.get("title"),
                "thumbnail": entry.get("thumbnail") or (
                    entry.get("thumbnails")[0]["url"] if entry.get("thumbnails") else ""
                ),
                "duration": entry.get("duration"),
                "uploader": entry.get("uploader"),
            }
            entries.append(info)
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
    return entries


def _format_rank(f):
    """Prefer formats with known size and direct HTTP(S) transport over HLS/unknown-size streams."""
    has_size = 1 if (f.get("filesize") or f.get("filesize_approx")) else 0
    proto = (f.get("protocol") or "").lower()
    is_direct = 1 if (proto.startswith("http") and "m3u8" not in proto) else 0
    return (has_size, is_direct, f.get("tbr") or 0)


def _estimate_size_bytes(f, duration):
    """Return (bytes, is_estimated) for a format, falling back to bitrate * duration."""
    exact = f.get("filesize") or f.get("filesize_approx")
    if exact:
        return exact, False
    tbr = f.get("tbr")
    if tbr and duration and duration > 0:
        return (tbr * 1000 * duration) / 8, True
    return 0, False


def build_format_list(full_info, format_type):
    """Build the quality/format options list from full yt-dlp info."""
    duration = full_info.get("duration") or 0
    all_formats = full_info.get("formats", [])

    audio_formats = [
        f for f in all_formats
        if f.get("acodec") != "none" and f.get("vcodec") == "none"
    ]
    best_audio = max(audio_formats, key=_format_rank) if audio_formats else None
    audio_size, audio_estimated = _estimate_size_bytes(best_audio, duration) if best_audio else (0, False)

    formats = []
    if format_type == "audio":
        for br in [320, 256, 192, 128]:
            size_bytes = (br * 1000 * duration) / 8
            formats.append({
                "id": str(br),
                "label": f"{br}kbps",
                "bitrate": br,
                "size": format_size(size_bytes) if duration > 0 else "size unknown",
            })
    else:
        best_by_height = {}
        for f in all_formats:
            height = f.get("height")
            if height and f.get("vcodec", "none") != "none":
                if height not in best_by_height or _format_rank(f) > _format_rank(best_by_height[height]):
                    best_by_height[height] = f

        for height, f in best_by_height.items():
            f_size, f_estimated = _estimate_size_bytes(f, duration)
            if f_size > 0:
                needs_audio = f.get("acodec", "none") == "none"
                total_size = f_size + (audio_size if needs_audio else 0)
                prefix = "~" if (f_estimated or (needs_audio and audio_estimated)) else ""
                size_label = f"{prefix}{format_size(total_size)}"
            else:
                size_label = "size unknown"
            formats.append({
                "id": f["format_id"],
                "label": f"{height}p",
                "height": height,
                "size": size_label,
            })
        formats.sort(key=lambda x: x.get("height", 0), reverse=True)

    return formats


def _is_playlist_url(url):
    """Return True for URLs that point to a playlist, channel, or multi-video feed."""
    parsed = urlparse(url)
    path = parsed.path.lower()
    qs = parse_qs(parsed.query)
    if "/playlist" in path or "/playlists" in path:
        return True
    if "list" in qs and "v" not in qs:
        return True
    if any(seg in path for seg in ("/@", "/channel/", "/c/", "/user/")) or path.endswith(("/videos", "/shorts", "/streams")):
        return True
    return False


def _single_info_response(full_info, fallback_url, format_type):
    """Build the JSON response payload for a single resolved video."""
    formats = build_format_list(full_info, format_type)
    return jsonify({
        "is_list": False,
        "title": full_info.get("title"),
        "thumbnail": full_info.get("thumbnail"),
        "duration": full_info.get("duration"),
        "uploader": full_info.get("uploader"),
        "upload_date": full_info.get("upload_date") or "",
        "formats": formats,
        "url": full_info.get("webpage_url") or fallback_url,
    })


def _get_cached_info(url, browser):
    """Return cached yt-dlp full_info dict for (url, browser) if fresh."""
    now = time.time()
    key = (url, browser or "")
    with _lock:
        entry = _info_cache.get(key)
        if not entry:
            return None
        ts, info = entry
        if now - ts > INFO_CACHE_TTL:
            _info_cache.pop(key, None)
            return None
        return info


def _set_cached_info(url, browser, info):
    """Store full_info in the bounded TTL metadata cache."""
    now = time.time()
    b_key = browser or ""
    with _lock:
        if len(_info_cache) >= INFO_CACHE_MAX:
            expired = [k for k, (ts, _) in _info_cache.items() if now - ts > INFO_CACHE_TTL]
            for k in expired:
                _info_cache.pop(k, None)
            if len(_info_cache) >= INFO_CACHE_MAX:
                oldest = min(_info_cache.items(), key=lambda item: item[1][0])[0]
                _info_cache.pop(oldest, None)
        _info_cache[(url, b_key)] = (now, info)
        canonical = info.get("webpage_url")
        if canonical and canonical != url:
            _info_cache[(canonical, b_key)] = (now, info)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    browser = data.get("browser")
    format_type = data.get("format", "video")
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    is_search = not (url.startswith("http://") or url.startswith("https://"))
    fetch_id = data.get("fetch_id")
    use_flat = is_search or _is_playlist_url(url)

    if not use_flat:
        cached_info = _get_cached_info(url, browser)
        if cached_info:
            return _single_info_response(cached_info, url, format_type)

    common_opts = ["--no-playlist", "-j"]
    if browser:
        common_opts += ["--cookies-from-browser", browser]

    target = f"ytsearch5:{url}" if is_search else url
    cmd = [sys.executable, "-m", "yt_dlp"] + (["--flat-playlist"] if use_flat else []) + common_opts + [target]

    try:
        popen_kwargs = get_silent_popen_kwargs(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        process = subprocess.Popen(cmd, **popen_kwargs)
        if fetch_id:
            with _lock:
                active_processes[fetch_id] = process

        try:
            stdout, stderr = process.communicate(timeout=FETCH_TIMEOUT)

            if process.returncode != 0:
                return jsonify({"error": stderr.strip().split("\n")[-1] or "Failed to fetch info"}), 400

            raw_lines = [line for line in stdout.strip().split("\n") if line.strip()]
            if not use_flat and len(raw_lines) == 1:
                try:
                    full_info = json.loads(raw_lines[0])
                    if full_info.get("formats") and full_info.get("_type") != "playlist":
                        _set_cached_info(url, browser, full_info)
                        return _single_info_response(full_info, url, format_type)
                except json.JSONDecodeError:
                    pass

            entries = parse_entries(stdout)
        finally:
            if fetch_id:
                with _lock:
                    active_processes.pop(fetch_id, None)

        if not entries:
            return jsonify({"error": "No results found"}), 400

        if not is_search and len(entries) == 1:
            full_cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "-j", entries[0]["url"]]
            if browser:
                full_cmd += ["--cookies-from-browser", browser]

            sub_process = subprocess.Popen(full_cmd, **popen_kwargs)
            if fetch_id:
                with _lock:
                    active_processes[fetch_id] = sub_process

            try:
                stdout, stderr = sub_process.communicate(timeout=FETCH_TIMEOUT)
                if sub_process.returncode != 0:
                    return jsonify({"error": stderr.strip().split("\n")[-1] or "Detailed fetch failed or cancelled"}), 400

                full_info = json.loads(stdout)
                _set_cached_info(entries[0]["url"], browser, full_info)
                return _single_info_response(full_info, entries[0]["url"], format_type)
            finally:
                if fetch_id:
                    with _lock:
                        active_processes.pop(fetch_id, None)

        playlist_title = ""
        if not is_search:
            for line in stdout.strip().split("\n"):
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                    if entry.get("playlist_title"):
                        playlist_title = entry["playlist_title"]
                        break
                    if entry.get("_type") == "playlist" and entry.get("title"):
                        playlist_title = entry["title"]
                        break
                except (json.JSONDecodeError, TypeError):
                    continue

        return jsonify({
            "is_list": True,
            "playlist_title": playlist_title,
            "entries": entries,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info"}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.json
    url = data.get("url", "").strip()
    format_choice = data.get("format", "video")
    format_id = data.get("format_id")
    title = data.get("title", "")
    metadata = data.get("metadata")
    browser = data.get("browser")
    embed_subs = bool(data.get("embed_subs", False))
    embed_thumb = bool(data.get("embed_thumb", False))
    sponsorblock = bool(data.get("sponsorblock", False))
    audio_format = str(data.get("audio_format", "mp3")).lower()
    if audio_format not in ALLOWED_AUDIO_FORMATS:
        audio_format = "mp3"
    video_container = str(data.get("video_container", "mp4")).lower()
    if video_container not in ALLOWED_VIDEO_CONTAINERS:
        video_container = "mp4"
    sub_lang = str(data.get("sub_lang", "en")).strip()
    if not _SUB_LANG_RE.match(sub_lang):
        sub_lang = "en"
    save_subs_external = bool(data.get("save_subs_external", False))
    filename_template = str(data.get("filename_template", "title"))
    if filename_template not in FILENAME_TEMPLATES:
        filename_template = "title"
    uploader = str(data.get("uploader", "") or "")
    upload_date = str(data.get("upload_date", "") or "")
    playlist_subfolder = bool(data.get("playlist_subfolder", False))
    playlist_title = str(data.get("playlist_title", "") or "")

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    try:
        trim_section = _build_trim_section(data.get("trim_start"), data.get("trim_end"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    cleanup_jobs()
    job_id = uuid.uuid4().hex[:10]
    with _lock:
        jobs[job_id] = {"status": "downloading", "url": url, "title": title, "created": time.time()}

    thread = threading.Thread(
        target=run_download,
        args=(job_id, url, format_choice, format_id, metadata, browser,
              trim_section, embed_subs, embed_thumb, sponsorblock,
              audio_format, video_container, sub_lang, save_subs_external,
              filename_template, uploader, upload_date, playlist_subfolder, playlist_title),
    )
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def check_status(job_id):
    with _lock:
        job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify({
        "status": job["status"],
        "error": job.get("error"),
        "filename": job.get("filename"),
        "percent": job.get("percent", 0),
        "speed": job.get("speed"),
        "eta": job.get("eta"),
        "total_size": job.get("total_size"),
    })


@app.route("/api/file/<job_id>")
def download_file(job_id):
    with _lock:
        job = jobs.get(job_id)
    if not job or job["status"] != "done":
        return jsonify({"error": "File not ready"}), 404
    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


@app.route("/api/cancel/<job_id>", methods=["POST"])
def cancel_download(job_id):
    with _lock:
        process = active_processes.get(job_id)
        job = jobs.get(job_id)

    if process:
        process.kill()
        with _lock:
            active_processes.pop(job_id, None)

    if job:
        job["status"] = "error"
        job["error"] = "Cancelled by user"

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        for f in files:
            try:
                os.remove(f)
            except OSError:
                pass

    return jsonify({"success": True})


@app.route("/api/open-folder", methods=["POST"])
def open_folder():
    try:
        target_dir = get_download_dir()
        if sys.platform == "win32":
            os.startfile(target_dir)
        elif sys.platform == "darwin":
            subprocess.run(["open", target_dir])
        else:
            subprocess.run(["xdg-open", target_dir])
        return jsonify({"success": True, "download_dir": target_dir})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/reveal-file/<job_id>", methods=["POST"])
def reveal_file(job_id):
    with _lock:
        job = jobs.get(job_id)
    file_path = job.get("file") if job else None
    if not file_path or not os.path.exists(file_path):
        return open_folder()
    try:
        norm = os.path.normpath(file_path)
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", norm])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", norm])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(norm)])
        return jsonify({"success": True, "file": norm})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/settings", methods=["GET", "POST"])
def handle_settings():
    if request.method == "GET":
        ff = get_ffmpeg_status()
        return jsonify({
            "download_dir": get_download_dir(),
            "default_download_dir": DEFAULT_DOWNLOADS,
            "ytdlp_version": get_ytdlp_version(),
            "ytdlp_mode": "python",
            "ffmpeg_available": ff["available"],
            "ffmpeg_version": ff["version"],
            "can_install_ffmpeg": sys.platform == "win32",
        })
    data = request.json or {}
    try:
        updated_dir = set_download_dir(data.get("download_dir", ""))
        return jsonify({
            "success": True,
            "download_dir": updated_dir,
            "default_download_dir": DEFAULT_DOWNLOADS,
        })
    except Exception as exc:
        return jsonify({"error": f"Invalid folder path: {exc}"}), 400


@app.route("/api/choose-folder", methods=["POST"])
def choose_folder():
    current_dir = get_download_dir()
    if sys.platform == "win32":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$form = New-Object System.Windows.Forms.Form; "
            "$form.TopMost = $true; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$dlg.Description = 'Choose download folder for ReClip'; "
            "$dlg.ShowNewFolderButton = $true; "
            f"$dlg.SelectedPath = '{current_dir.replace(chr(39), chr(39)*2)}'; "
            "if ($dlg.ShowDialog($form) -eq [System.Windows.Forms.DialogResult]::OK) { "
            "Write-Output $dlg.SelectedPath }"
        )
        cmd = ["powershell", "-NoProfile", "-STA", "-Command", ps_script]
    elif sys.platform == "darwin":
        cmd = ["osascript", "-e", 'POSIX path of (choose folder with prompt "Choose download folder for ReClip")']
    else:
        return jsonify({"error": "Folder picker is unavailable in this environment; enter a path directly."}), 400

    try:
        kwargs = get_silent_popen_kwargs(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        res = subprocess.run(cmd, timeout=120, **kwargs)
        selected = res.stdout.strip()
        if selected:
            saved_dir = set_download_dir(selected)
            return jsonify({"selected": True, "download_dir": saved_dir})
        return jsonify({"selected": False, "download_dir": current_dir})
    except Exception as exc:
        return jsonify({"error": f"Could not open folder picker: {exc}"}), 500


@app.route("/api/update-engine", methods=["POST"])
def update_engine():
    if not _update_lock.acquire(blocking=False):
        return jsonify({"error": "Engine update already in progress"}), 409
    try:
        prev_version = get_ytdlp_version(force_refresh=True)
        kwargs = get_silent_popen_kwargs(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        pip_ipv4_script = (
            "import socket, runpy, sys; "
            "orig = socket.getaddrinfo; "
            "socket.getaddrinfo = lambda h, p, f=0, *a, **k: orig(h, p, socket.AF_INET if f == 0 else f, *a, **k); "
            "sys.argv = ['pip', 'install', '-q', '-U', 'yt-dlp', 'yt-dlp-ejs', 'mutagen']; "
            "runpy.run_module('pip', run_name='__main__')"
        )
        res = subprocess.run(
            [sys.executable, "-c", pip_ipv4_script],
            timeout=120,
            **kwargs,
        )
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip().splitlines()[-1] if res.stderr.strip() else "pip update failed")
        new_version = get_ytdlp_version(force_refresh=True)
        updated = new_version != prev_version
        msg = f"Updated yt-dlp to {new_version}" if updated else f"Already up to date ({new_version})"
        return jsonify({
            "updated": updated,
            "version": new_version,
            "mode": "python",
            "message": msg,
        })
    except Exception as exc:
        return jsonify({"error": f"Failed to update yt-dlp: {exc}"}), 500
    finally:
        _update_lock.release()


@app.route("/api/install-ffmpeg", methods=["POST"])
def install_ffmpeg():
    if not _update_lock.acquire(blocking=False):
        return jsonify({"error": "Engine operation already in progress"}), 409
    try:
        current = get_ffmpeg_status(force_refresh=True)
        if current["available"]:
            return jsonify({
                "installed": False,
                "already_available": True,
                "version": current["version"],
                "message": f"FFmpeg already available ({current['version']})",
            })
        if sys.platform != "win32":
            return jsonify({"error": "Install ffmpeg using your system package manager (e.g. brew or apt)."}), 400

        bin_dir = os.path.dirname(USER_FFMPEG_PATH)
        os.makedirs(bin_dir, exist_ok=True)
        tmp_zip = os.path.join(APP_DATA_DIR, "ffmpeg.zip.tmp")
        try:
            urllib.request.urlretrieve(FFMPEG_RELEASE_ZIP, tmp_zip)
            with zipfile.ZipFile(tmp_zip, "r") as zf:
                extracted = False
                for member in zf.namelist():
                    base_name = os.path.basename(member).lower()
                    if base_name in ("ffmpeg.exe", "ffprobe.exe"):
                        dest = os.path.join(bin_dir, os.path.basename(member))
                        with zf.open(member) as src, open(dest + ".tmp", "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        os.replace(dest + ".tmp", dest)
                        if base_name == "ffmpeg.exe":
                            extracted = True
                if not extracted:
                    raise RuntimeError("ffmpeg.exe not found inside archive")
        finally:
            if os.path.exists(tmp_zip):
                try:
                    os.remove(tmp_zip)
                except OSError:
                    pass

        status = get_ffmpeg_status(force_refresh=True)
        if not status["available"]:
            raise RuntimeError("Installed ffmpeg failed verification")
        return jsonify({
            "installed": True,
            "version": status["version"],
            "message": f"Installed FFmpeg {status['version']}",
        })
    except Exception as exc:
        return jsonify({"error": f"Failed to install FFmpeg: {exc}"}), 500
    finally:
        _update_lock.release()


if __name__ == "__main__":
    import logging
    logging.getLogger("waitress.queue").setLevel(logging.ERROR)
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"\n  ReClip Version 1.0 is live at http://{host}:{port}")
    print("  Ready for action. Press CTRL+C to stop.\n")
    serve(app, host=host, port=port, threads=8, channel_timeout=120)
