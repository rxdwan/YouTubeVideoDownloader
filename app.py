import os
import re
import sys
import json
import shutil
import threading
import subprocess
import uuid
import time
import platform
from pathlib import Path
from flask import Flask, request, jsonify, send_file, render_template_string

app = Flask(__name__)
DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

jobs = {}
jobs_lock = threading.Lock()

with open("index.html", encoding="utf-8") as f:
    HTML = f.read()

# ── OS / runtime detection ────────────────────────────────────────────────────

def is_termux():
    return "com.termux" in os.environ.get("PREFIX", "") or \
           Path("/data/data/com.termux").exists()

def find_exe(name):
    found = shutil.which(name)
    if found:
        return found
    termux_path = Path(f"/data/data/com.termux/files/usr/bin/{name}")
    if termux_path.exists():
        return str(termux_path)
    return None

YTDLP = find_exe("yt-dlp")
FFMPEG = find_exe("ffmpeg")
NODE = find_exe("node")

# ── Helpers ───────────────────────────────────────────────────────────────────

def human_size(size_bytes):
    for unit in ["B", "KB", "MB", "GB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} GB"

def ytdlp_base_cmd():
    if not YTDLP:
        raise FileNotFoundError("yt-dlp is not installed or not in PATH. Install: pip install yt-dlp")
    cmd = [YTDLP, "--newline", "--progress"]
    if NODE:
        cmd += ["--js-runtimes", "node"]
    return cmd

def build_format_args(mode, quality, audio_format):
    thumb_args = ["--embed-thumbnail", "--convert-thumbnails", "jpg",
                  "--ignore-errors", "--no-keep-video"]
    if mode == "audio":
        if audio_format == "best":
            return ["-f", "bestaudio/best", "--no-playlist", *thumb_args]
        return ["-f", "bestaudio/best", "-x",
                "--audio-format", audio_format, "--audio-quality", "0",
                "--no-playlist", *thumb_args]
    elif mode == "mute":
        return ["-f", f"bestvideo[height<={quality}][ext=mp4]/bestvideo[height<={quality}]/bestvideo",
                "--no-playlist", *thumb_args]
    else:
        return ["-f",
                f"bestvideo[height<={quality}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={quality}]+bestaudio/best[height<={quality}]/best",
                "--merge-output-format", "mp4", "--no-playlist", *thumb_args]

def friendly_error(text, returncode):
    t = text.lower()
    if "video unavailable" in t or "has been removed" in t:
        return "This video is unavailable or has been removed from YouTube."
    if "private video" in t:
        return "This video is private and cannot be downloaded."
    if "age-restricted" in t or "age restricted" in t:
        return "This video is age-restricted. Try logging in with cookies."
    if "members-only" in t or "members only" in t:
        return "This is a members-only video. A channel membership is required."
    if "copyright" in t:
        return "This video is blocked due to a copyright claim."
    if "geo" in t and ("blocked" in t or "restricted" in t):
        return "This video is geo-restricted and not available in your region."
    if "unable to extract" in t or "could not find" in t:
        return "Could not extract video info. The URL may be unsupported."
    if "http error 403" in t:
        return "Access denied (HTTP 403). The video may require authentication or is geo-blocked."
    if "http error 404" in t:
        return "Video not found (HTTP 404). The URL may be wrong or the video was deleted."
    if "network" in t or "connection" in t or "timeout" in t:
        return "Network error. Check your internet connection and try again."
    if "ffmpeg" in t and "not found" in t:
        return "FFmpeg is not installed. Install it for format merging and audio conversion."
    if "no such format" in t or "requested format is not available" in t:
        return "Requested format/quality is not available. Try a lower quality setting."
    if "sign in" in t or "login" in t:
        return "This video requires sign-in. Use --cookies to authenticate."
    if returncode == 1:
        return "yt-dlp encountered an error. The video may be unavailable or the URL is not supported."
    return f"Download failed (exit code {returncode}). Check the URL and try again."

def parse_progress(line):
    if "[download]" not in line:
        return None
    m = re.search(r'(\d+\.?\d*)%', line)
    if not m:
        return None
    pct = float(m.group(1))
    speed_m = re.search(r'at\s+(\S+)', line)
    eta_m = re.search(r'ETA\s+(\S+)', line)
    txt = "Downloading..."
    if speed_m:
        txt = f"Downloading at {speed_m.group(1)}"
    if eta_m:
        txt += f" · ETA {eta_m.group(1)}"
    return pct, txt

# ── Cache helpers ─────────────────────────────────────────────────────────────

def get_cache_info():
    total = 0
    count = 0
    if DOWNLOAD_DIR.exists():
        for job_dir in DOWNLOAD_DIR.iterdir():
            if job_dir.is_dir():
                for f in job_dir.iterdir():
                    if f.is_file():
                        total += f.stat().st_size
                        count += 1
    return {"total": total, "total_human": human_size(total), "count": count}

# ── Single download ───────────────────────────────────────────────────────────

def run_download(job_id, url, mode, quality, audio_format, chapter=None):
    job_dir = DOWNLOAD_DIR / job_id
    job_dir.mkdir(exist_ok=True)

    with jobs_lock:
        # Only initialise if not already seeded (batch pre-seeds entries to
        # avoid a race where the aggregator reads before the thread starts).
        if job_id not in jobs:
            jobs[job_id] = {"done": False, "percent": 0, "status_text": "Starting...",
                            "error": None, "filename": None, "filesize": None, "filepath": None}
        else:
            jobs[job_id]["status_text"] = "Starting..."

    try:
        base_cmd = ytdlp_base_cmd()
    except FileNotFoundError as e:
        with jobs_lock:
            jobs[job_id].update({"done": True, "error": str(e)})
        return

    fmt_args = build_format_args(mode, quality, audio_format)

    section_args = []
    if chapter:
        start = int(chapter["start_time"])
        end = int(chapter["end_time"])
        # --download-sections must come BEFORE -f / format args.
        # --force-keyframes-at-cuts is intentionally omitted: it causes yt-dlp
        # to re-encode with ffmpeg which (a) is slow, (b) silently exits non-zero
        # on some builds, leaving the job stuck. The small keyframe misalignment
        # at cut points is an acceptable trade-off.
        section_args = ["--download-sections", f"*{start}-{end}"]

    if chapter:
        safe = re.sub(r'[\\/*?:"<>|]', "_", chapter["title"])
        out_tpl = str(job_dir / f"{safe}.%(ext)s")
    else:
        out_tpl = str(job_dir / "%(title).80s.%(ext)s")

    # section_args before fmt_args — yt-dlp processes flags left-to-right
    cmd = [*base_cmd, "-o", out_tpl, *section_args, *fmt_args, url]
    stderr_buf = []

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        with procs_lock:
            procs[job_id] = proc
        for line in proc.stdout:
            line = line.strip()
            stderr_buf.append(line)
            parsed = parse_progress(line)
            if parsed:
                pct, txt = parsed
                with jobs_lock:
                    jobs[job_id]["percent"] = pct
                    jobs[job_id]["status_text"] = txt
            elif "[ExtractAudio]" in line or "Merging" in line or "[Merger]" in line:
                with jobs_lock:
                    jobs[job_id]["percent"] = 95
                    jobs[job_id]["status_text"] = "Processing audio/video..."
            elif "[ffmpeg]" in line or "Destination" in line:
                with jobs_lock:
                    jobs[job_id]["status_text"] = "Finalizing..."

        proc.wait()
        with procs_lock:
            procs.pop(job_id, None)

        if proc.returncode != 0:
            msg = friendly_error("\n".join(stderr_buf), proc.returncode)
            with jobs_lock:
                jobs[job_id].update({"done": True, "error": msg})
            return

        files = list(job_dir.glob("*"))
        if not files:
            with jobs_lock:
                jobs[job_id].update({"done": True,
                    "error": "No file was downloaded. The video format may be unsupported."})
            return

        out_file = max(files, key=lambda f: f.stat().st_size)
        size = out_file.stat().st_size
        with jobs_lock:
            jobs[job_id].update({
                "done": True, "percent": 100, "status_text": "Done!",
                "filename": out_file.name, "filepath": str(out_file),
                "filesize": human_size(size),
            })

    except FileNotFoundError:
        with jobs_lock:
            jobs[job_id].update({"done": True,
                "error": "yt-dlp not found. Install with: pip install yt-dlp"})
    except Exception as e:
        with jobs_lock:
            jobs[job_id].update({"done": True, "error": f"Unexpected error: {str(e)}"})

# ── Parallel chapter batch ────────────────────────────────────────────────────

def run_chapter_batch(batch_job_id, url, mode, quality, audio_format, chapters):
    chapter_job_ids = [f"{batch_job_id}_ch{i}" for i in range(len(chapters))]
    total = len(chapters)

    # Pre-initialise ALL child job entries BEFORE spawning any thread.
    # Without this the aggregator loop below can read {} for jobs that haven't
    # started yet, see done_count==total (every {} has done=False → 0 done),
    # and spin forever — or worse, exit early.
    with jobs_lock:
        jobs[batch_job_id] = {
            "done": False, "percent": 0,
            "status_text": f"Starting {total} chapter download(s)...",
            "error": None, "is_batch": True,
            "chapter_jobs": chapter_job_ids,
            "chapters": [ch["title"] for ch in chapters],
        }
        for cid in chapter_job_ids:
            jobs[cid] = {
                "done": False, "percent": 0,
                "status_text": "Queued...",
                "error": None, "filename": None,
                "filesize": None, "filepath": None,
            }

    sem = threading.Semaphore(3)

    def worker(cid, ch):
        with sem:
            run_download(cid, url, mode, quality, audio_format, chapter=ch)

    for cid, ch in zip(chapter_job_ids, chapters):
        threading.Thread(target=worker, args=(cid, ch), daemon=True).start()

    # Aggregate progress — safe now because all cids are pre-initialised
    while True:
        with jobs_lock:
            child_jobs = [jobs[cid] for cid in chapter_job_ids]

        done_count = sum(1 for j in child_jobs if j.get("done"))
        avg_pct = sum(j.get("percent", 0) for j in child_jobs) / total
        errors = [j["error"] for j in child_jobs if j.get("error")]

        with jobs_lock:
            jobs[batch_job_id]["percent"] = avg_pct
            jobs[batch_job_id]["status_text"] = (
                f"Downloading chapters: {done_count}/{total} done"
            )
            if done_count == total:
                jobs[batch_job_id]["done"] = True
                if errors:
                    jobs[batch_job_id]["error"] = (
                        f"{len(errors)} chapter(s) failed: {errors[0]}"
                    )
                else:
                    jobs[batch_job_id]["status_text"] = f"All {total} chapter(s) downloaded!"
                    jobs[batch_job_id]["percent"] = 100
                break

        time.sleep(0.8)

# ── Flask routes ──────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template_string(HTML)

@app.route("/info", methods=["POST"])
def get_info():
    data = request.json
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided."})
    if not YTDLP:
        return jsonify({"error": "yt-dlp is not installed. Run: pip install yt-dlp"})
    try:
        result = subprocess.run(
            [YTDLP, "--dump-json", "--no-playlist", "--no-warnings",
             *( ["--js-runtimes", "node"] if NODE else [] ), url],
            capture_output=True, text=True, timeout=40
        )
        if result.returncode != 0:
            return jsonify({"error": friendly_error(result.stderr + result.stdout, result.returncode)})
        info = json.loads(result.stdout)
        chapters = []
        for ch in (info.get("chapters") or []):
            chapters.append({
                "title": ch.get("title", f"Chapter {len(chapters)+1}"),
                "start_time": ch.get("start_time", 0),
                "end_time": ch.get("end_time", info.get("duration", 0)),
            })
        return jsonify({
            "title": info.get("title"),
            "uploader": info.get("uploader"),
            "duration_string": info.get("duration_string"),
            "duration": info.get("duration"),
            "thumbnail": info.get("thumbnail"),
            "ext": info.get("ext"),
            "view_count": info.get("view_count"),
            "upload_date": info.get("upload_date"),
            "chapters": chapters,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Timed out fetching video info (>40s). Check your connection."})
    except json.JSONDecodeError:
        return jsonify({"error": "Could not parse video info. The URL may not be a valid YouTube video."})
    except Exception as e:
        return jsonify({"error": f"Unexpected error: {str(e)}"})

@app.route("/download", methods=["POST"])
def download():
    data = request.json
    url = data.get("url", "").strip()
    mode = data.get("mode", "video")
    quality = data.get("quality", "1080")
    audio_format = data.get("audio_format", "mp3")
    chapters = data.get("chapters", None)

    if not url:
        return jsonify({"error": "No URL provided."})
    if not YTDLP:
        return jsonify({"error": "yt-dlp is not installed. Run: pip install yt-dlp"})

    job_id = str(uuid.uuid4())[:8]
    if chapters and len(chapters) > 0:
        t = threading.Thread(target=run_chapter_batch,
            args=(job_id, url, mode, quality, audio_format, chapters), daemon=True)
    else:
        t = threading.Thread(target=run_download,
            args=(job_id, url, mode, quality, audio_format), daemon=True)
    t.start()
    return jsonify({"job_id": job_id})

@app.route("/progress/<job_id>")
def progress(job_id):
    with jobs_lock:
        job = dict(jobs.get(job_id, {}))
    if job.get("is_batch"):
        chapter_progress = []
        for cid in job.get("chapter_jobs", []):
            with jobs_lock:
                cj = dict(jobs.get(cid, {}))
            chapter_progress.append({
                "job_id": cid,
                "percent": cj.get("percent", 0),
                "done": cj.get("done", False),
                "error": cj.get("error"),
                "filename": cj.get("filename"),
                "filesize": cj.get("filesize"),
                "status_text": cj.get("status_text", "Waiting..."),
            })
        job["chapter_progress"] = chapter_progress
    return jsonify(job)

@app.route("/file/<job_id>")
def serve_file(job_id):
    with jobs_lock:
        job = jobs.get(job_id, {})
    filepath = job.get("filepath")
    if not filepath or not Path(filepath).exists():
        return "File not found", 404
    return send_file(filepath, as_attachment=True, download_name=job.get("filename"))

# Track live subprocess handles so cancel can kill them
procs = {}
procs_lock = threading.Lock()

@app.route("/cancel/<job_id>", methods=["POST"])
def cancel_job(job_id):
    """Kill the subprocess(es) for a job and mark it cancelled."""
    killed = []
    with procs_lock:
        # kill exact job and any batch children (job_id + "_ch*")
        to_kill = [jid for jid in list(procs) if jid == job_id or jid.startswith(job_id + "_ch")]
        for jid in to_kill:
            proc = procs.pop(jid, None)
            if proc:
                try:
                    proc.kill()
                    killed.append(jid)
                except Exception:
                    pass
    with jobs_lock:
        for jid in ([job_id] + [k for k in list(jobs) if k.startswith(job_id + "_ch")]):
            if jid in jobs:
                jobs[jid]["done"] = True
                jobs[jid]["error"] = "Cancelled by user."
    return jsonify({"ok": True, "killed": killed})

@app.route("/cache", methods=["GET"])
def cache_info():
    return jsonify(get_cache_info())

@app.route("/cache/clear", methods=["POST"])
def cache_clear():
    data = request.json or {}
    job_id = data.get("job_id")
    try:
        if job_id:
            target = DOWNLOAD_DIR / job_id
            if target.exists():
                shutil.rmtree(target)
            if DOWNLOAD_DIR.exists():
                for d in DOWNLOAD_DIR.iterdir():
                    if d.is_dir() and d.name.startswith(job_id + "_ch"):
                        shutil.rmtree(d)
            return jsonify({"ok": True, "message": "Job cache cleared."})
        else:
            if DOWNLOAD_DIR.exists():
                shutil.rmtree(DOWNLOAD_DIR)
            DOWNLOAD_DIR.mkdir(exist_ok=True)
            return jsonify({"ok": True, "message": "All cached files deleted."})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/system", methods=["GET"])
def system_info():
    return jsonify({
        "os": platform.system(),
        "termux": is_termux(),
        "ytdlp": bool(YTDLP),
        "ffmpeg": bool(FFMPEG),
        "node": bool(NODE),
    })

if __name__ == "__main__":
    port = 5730
    env = "Termux" if is_termux() else platform.system()
    print(f"\n  YT Downloader [{env}] → http://localhost:{port}\n")
    if not YTDLP:
        print("  ⚠  yt-dlp not found — install with: pip install yt-dlp")
    if not FFMPEG:
        print("  ⚠  ffmpeg not found — audio conversion & merging may fail")
    if not NODE:
        print("  ℹ  node not found — using Python JS runtime (slower)")
    print()
    app.run(debug=False, port=port, threaded=True)