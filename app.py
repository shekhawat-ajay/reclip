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
from flask import Flask, request, jsonify, send_file, render_template
from waitress import serve

app = Flask(__name__)
DOWNLOAD_DIR = os.path.join(os.path.dirname(__file__), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# System Downloads / ReClip directory
USER_DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads", "ReClip")
os.makedirs(USER_DOWNLOADS, exist_ok=True)

JOB_TTL = 3600           # 1 hour — how long to keep completed jobs
MAX_JOBS = 50            # maximum concurrent job records
FETCH_TIMEOUT = 60       # seconds to wait for yt-dlp info fetch
DOWNLOAD_TIMEOUT = 300   # seconds to wait for yt-dlp download

_lock = threading.Lock()
jobs = {}
active_processes = {}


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
                key=lambda x: x[1].get("created", 0)
            )
            for jid, _ in completed[:len(jobs) - MAX_JOBS]:
                for f in glob.glob(os.path.join(DOWNLOAD_DIR, f"{jid}.*")):
                    try:
                        os.remove(f)
                    except OSError:
                        pass
                jobs.pop(jid, None)


def run_download(job_id, url, format_choice, format_id, metadata=None, browser=None):
    with _lock:
        job = jobs[job_id]
    out_template = os.path.join(DOWNLOAD_DIR, f"{job_id}.%(ext)s")
    # [download]  10.0% of 100.00MiB at 10.00MiB/s ETA 00:09
    progress_re = re.compile(r'\[download\]\s+([\d\.]+)%\s+of\s+(?:~\s*)?([\d\.]+\w+)\s+at\s+([\d\.]+\w+/s)\s+ETA\s+([\d:]+)')

    job["percent"] = 0
    job["speed"] = "calculating..."
    job["eta"] = "calculating..."
    job["total_size"] = "calculating..."

    cmd = ["yt-dlp", "--newline", "--no-playlist", "-o", out_template]

    if browser:
        cmd += ["--cookies-from-browser", browser]

    if metadata:
        if metadata.get("title"):
            cmd += ["--replace-in-metadata", "title", ".*", metadata["title"]]
        if metadata.get("artist"):
            cmd += ["--replace-in-metadata", "artist", ".*", metadata["artist"]]
        if metadata.get("album"):
            cmd += ["--replace-in-metadata", "album", ".*", metadata["album"]]
        # Add metadata to file
        cmd += ["--add-metadata"]

    if format_choice == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
        if format_id:
            # Use format_id as bitrate (e.g. 320 for 320k)
            cmd += ["--audio-quality", f"{format_id}K"]
    elif format_id:
        cmd += ["-f", f"{format_id}+bestaudio/best", "--merge-output-format", "mp4"]
    else:
        cmd += ["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"]

    cmd.append(url)

    try:
        popen_kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        if sys.platform == 'win32':
            popen_kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
        process = subprocess.Popen(cmd, **popen_kwargs)
        with _lock:
            active_processes[job_id] = process
        
        for line in process.stdout:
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
            if job["status"] == "downloading": # Don't overwrite cancelled status
                job["status"] = "error"
                job["error"] = f"Exit code {process.returncode}"
            return

        files = glob.glob(os.path.join(DOWNLOAD_DIR, f"{job_id}.*"))
        if not files:
            job["status"] = "error"
            job["error"] = "Download completed but no file was found"
            return

        if format_choice == "audio":
            target = [f for f in files if f.endswith(".mp3")]
            chosen = target[0] if target else files[0]
        else:
            target = [f for f in files if f.endswith(".mp4")]
            chosen = target[0] if target else files[0]

        for f in files:
            if f != chosen:
                try:
                    os.remove(f)
                except OSError:
                    pass

        job["status"] = "done"
        job["percent"] = 100
        
        # Determine final filename
        ext = os.path.splitext(chosen)[1]
        title = job.get("title", "").strip()
        if not title:
            title = "download"
        # Sanitize filename
        safe_title = "".join(c for c in title if c.isalnum() or c in (' ', '-', '_')).strip()
        final_filename = f"{safe_title}{ext}"
        final_path = os.path.join(USER_DOWNLOADS, final_filename)
        
        # Handle duplicates in USER_DOWNLOADS
        counter = 1
        base_name = safe_title
        while os.path.exists(final_path):
            final_filename = f"{base_name} ({counter}){ext}"
            final_path = os.path.join(USER_DOWNLOADS, final_filename)
            counter += 1

        try:
            shutil.move(chosen, final_path)
            job["file"] = final_path
            job["filename"] = final_filename
        except Exception as e:
            # If move fails (e.g. cross-device), try copy + delete
            try:
                shutil.copy2(chosen, final_path)
                os.remove(chosen)
                job["file"] = final_path
                job["filename"] = final_filename
            except Exception:
                job["status"] = "error"
                job["error"] = f"Failed to save file to Downloads: {str(e)}"
                return
    except subprocess.TimeoutExpired:
        if 'process' in locals():
            process.kill()
        with _lock:
            active_processes.pop(job_id, None)
        job["status"] = "error"
        job["error"] = f"Download timed out ({DOWNLOAD_TIMEOUT // 60} min limit)"
    except Exception as e:
        if 'process' in locals():
            process.kill()
        with _lock:
            active_processes.pop(job_id, None)
        job["status"] = "error"
        job["error"] = str(e)


def format_size(b):
    if b is None: return ""
    for unit in ['', 'K', 'M', 'G']:
        if b < 1024: return f"{b:.1f}{unit}B"
        b /= 1024
    return f"{b:.1f}TB"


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

    # Search if not a URL
    is_search = not (url.startswith("http://") or url.startswith("https://"))
    fetch_id = data.get("fetch_id")
    common_opts = ["--no-playlist", "-j"]
    if browser:
        common_opts += ["--cookies-from-browser", browser]

    if is_search:
        search_query = f"ytsearch5:{url}"
        cmd = ["yt-dlp", "--flat-playlist"] + common_opts + [search_query]
    else:
        # Check if it's a playlist or a single video
        cmd = ["yt-dlp", "--flat-playlist"] + common_opts + [url]

    try:
        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if fetch_id:
            with _lock:
                active_processes[fetch_id] = process
        
        try:
            entries = []
            stdout, stderr = process.communicate(timeout=FETCH_TIMEOUT)
            
            if process.returncode != 0:
                return jsonify({"error": stderr.strip().split("\n")[-1] or "Failed to fetch info"}), 400

            for line in stdout.strip().split("\n"):
                if not line: continue
                try:
                    entry = json.loads(line)
                    # yt-dlp might return an entry for the playlist itself or for videos
                    if entry.get("_type") == "playlist":
                        # If it's the playlist root, it might have 'entries' if flat-playlist didn't flatten enough
                        # but usually with flat-playlist it returns multiple lines of _type: url
                        continue
                    
                    info = {
                        "id": entry.get("id"),
                        "url": entry.get("webpage_url") or entry.get("url"),
                        "title": entry.get("title"),
                        "thumbnail": entry.get("thumbnail") or (entry.get("thumbnails")[0]["url"] if entry.get("thumbnails") else ""),
                        "duration": entry.get("duration"),
                        "uploader": entry.get("uploader"),
                    }
                    entries.append(info)
                except (json.JSONDecodeError, KeyError, TypeError):
                    continue
        finally:
            if fetch_id:
                with _lock:
                    active_processes.pop(fetch_id, None)

        if not entries:
            return jsonify({"error": "No results found"}), 400

        # If it's a single non-search URL and we only got one entry, 
        # we might want more detailed info (like formats)
        if not is_search and len(entries) == 1:
            full_cmd = ["yt-dlp", "--no-playlist", "-j", entries[0]["url"]]
            if browser:
                full_cmd += ["--cookies-from-browser", browser]
            
            # Sub-fetch for detailed info
            sub_process = subprocess.Popen(full_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if fetch_id:
                with _lock:
                    active_processes[fetch_id] = sub_process
            
            try:
                stdout, stderr = sub_process.communicate(timeout=FETCH_TIMEOUT)
                if sub_process.returncode != 0:
                    return jsonify({"error": stderr.strip().split("\n")[-1] or "Detailed fetch failed or cancelled"}), 400
                
                full_info = json.loads(stdout)
                
                # Get best audio size to add to video size for accurate totals
                audio_formats = [f for f in full_info.get("formats", []) if f.get("acodec") != "none" and f.get("vcodec") == "none"]
                best_audio = max(audio_formats, key=lambda x: x.get("tbr") or 0) if audio_formats else None
                audio_size = (best_audio.get("filesize") or best_audio.get("filesize_approx") or 0) if best_audio else 0

                # Build quality options
                best_by_height = {}
                for f in full_info.get("formats", []):
                    height = f.get("height")
                    if height and f.get("vcodec", "none") != "none":
                        tbr = f.get("tbr") or 0
                        if height not in best_by_height or tbr > (best_by_height[height].get("tbr") or 0):
                            best_by_height[height] = f

                formats = []
                if format_type == "audio":
                    # Generate standard bitrates for audio
                    duration = full_info.get("duration") or 0
                    for br in [320, 256, 192, 128]:
                        # Size = (Bitrate kbps * 1000 * duration) / 8
                        size_bytes = (br * 1000 * duration) / 8
                        formats.append({
                            "id": str(br),
                            "label": f"{br}kbps",
                            "bitrate": br,
                            "size": format_size(size_bytes) if duration > 0 else "size unknown"
                        })
                else:
                    for height, f in best_by_height.items():
                        f_size = (f.get("filesize") or f.get("filesize_approx") or 0)
                        total_size = f_size + audio_size
                        size_label = format_size(total_size) if total_size > 0 else "size unknown"
                        formats.append({
                            "id": f["format_id"], 
                            "label": f"{height}p", 
                            "height": height,
                            "size": size_label
                        })
                    formats.sort(key=lambda x: x.get("height", 0), reverse=True)
                
                return jsonify({
                    "is_list": False,
                    "title": full_info.get("title"),
                    "thumbnail": full_info.get("thumbnail"),
                    "duration": full_info.get("duration"),
                    "uploader": full_info.get("uploader"),
                    "formats": formats,
                    "url": full_info.get("webpage_url") or entries[0]["url"]
                })
            finally:
                if fetch_id:
                    with _lock:
                        active_processes.pop(fetch_id, None)

        return jsonify({
            "is_list": True,
            "entries": entries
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

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    cleanup_jobs()
    job_id = uuid.uuid4().hex[:10]
    with _lock:
        jobs[job_id] = {"status": "downloading", "url": url, "title": title, "created": time.time()}

    thread = threading.Thread(target=run_download, args=(job_id, url, format_choice, format_id, metadata, browser))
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
        
        # Cleanup partial files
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
        if sys.platform == 'win32':
            os.startfile(USER_DOWNLOADS)
        elif sys.platform == 'darwin':
            subprocess.run(['open', USER_DOWNLOADS])
        else:
            subprocess.run(['xdg-open', USER_DOWNLOADS])
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    import logging
    logging.getLogger('waitress.queue').setLevel(logging.ERROR)
    port = int(os.environ.get("PORT", 8899))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"\n  ReClip Version 1.0 is live at http://{host}:{port}")
    print("  Ready for action. Press CTRL+C to stop.\n")
    serve(app, host=host, port=port, threads=8, channel_timeout=120)
