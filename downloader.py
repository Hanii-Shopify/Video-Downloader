import os
import re
import json
import secrets
import threading
import webbrowser
import uuid
import time
import shutil
import subprocess
from urllib.parse import urlsplit, parse_qs
from datetime import timedelta
from pathlib import Path
from functools import wraps

import yt_dlp
from flask import (Flask, Response, request, jsonify, render_template_string,
                    send_file, session, redirect, url_for)

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", secrets.token_hex(32))
app.permanent_session_lifetime = timedelta(days=30)

# ── Server mode (set SERVER_MODE=1 env var on VPS) ──
SERVER_MODE  = os.getenv("SERVER_MODE", "0") == "1"
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "./downloads" if SERVER_MODE else str(Path.home() / "Downloads"))
AUTH_USER    = os.getenv("AUTH_USER", "")
AUTH_PASS    = os.getenv("AUTH_PASS", "")

# ── Optional YouTube cookies (Netscape format) for age/bot-check-gated videos ──
COOKIE_FILE = os.getenv("COOKIE_FILE", "")


def _cookie_opts():
    if COOKIE_FILE and os.path.isfile(COOKIE_FILE):
        return {"cookiefile": COOKIE_FILE}
    return {}

def _runtime_opts():
    # Deno first; Node is a fallback when installed and supported by yt-dlp.
    runtimes = {}
    for name in ("deno", "node"):
        path = shutil.which(name)
        if path:
            runtimes[name] = {"path": path}
    return {"js_runtimes": runtimes}


def _validate_url(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "Enter a valid HTTP or HTTPS video URL."
        host = parsed.hostname.lower()
        video_id = None
        if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
            if parsed.path == "/watch":
                video_id = parse_qs(parsed.query).get("v", [None])[0]
            elif parsed.path.startswith(("/shorts/", "/live/", "/embed/")):
                video_id = parsed.path.split("/")[2]
        elif host == "youtu.be":
            video_id = parsed.path.strip("/")
        if video_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return "Invalid YouTube video ID. Copy the original link again."
    except ValueError:
        return "Invalid video URL."
    return None


def _runtime_version(name):
    path = shutil.which(name)
    if not path:
        return None
    try:
        return subprocess.check_output([path, "--version"], text=True, timeout=5).splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


# Bounded recovery: never repeatedly hammer an upstream rate limit.
_cooldown_until = 0.0

def _rate_limited(message):
    return bool(re.search(r'\b429\b|too many requests|rate.limit', str(message), re.I))

def _temporary(message):
    return bool(re.search(r'failed to extract any player response|timed? out|timeout|connection reset|temporary failure|\b50[234]\b', str(message), re.I))

def _friendly_error(message):
    if re.search(r"\b403\b|forbidden", str(message), re.I):
        return "Source refused access (HTTP 403). Check runtime diagnostics; retry later or test locally."
    if _rate_limited(message):
        return 'Source rate limit reached. Wait before retrying.'
    if re.search(r'failed to extract any player response', str(message), re.I):
        return 'YouTube player unavailable. Retry later; check extractor version and hosting logs.'
    return re.sub(r"\x1b\[[0-9;]*m", "", str(message))[:220]

def _with_recovery(operation, on_retry=lambda seconds: None, cancel=None):
    global _cooldown_until
    if time.monotonic() < _cooldown_until:
        raise yt_dlp.utils.DownloadError('Source rate limit cooldown active')
    for attempt in range(3):
        try:
            return operation()
        except yt_dlp.utils.DownloadError as exc:
            if _rate_limited(exc):
                _cooldown_until = time.monotonic() + 120
                raise
            if attempt == 2 or not _temporary(exc) or (cancel and cancel.is_set()):
                raise
            delay = 3 * (2 ** attempt)
            on_retry(delay)
            if cancel:
                if cancel.wait(delay):
                    raise yt_dlp.utils.DownloadError('Cancelled')
            else:
                time.sleep(delay)

def _extract(url, opts):
    def operation():
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    return _with_recovery(operation)

if SERVER_MODE:
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)

SETTINGS_FILE = Path.home() / ".video_downloader_settings.json"
_cancel = threading.Event()

# ── Progress state (polled by the client instead of pushed via SSE, which
#    requires a long-lived connection that's fragile behind proxies/restarts) ──
_progress_lock = threading.Lock()
_progress_state = {"entries": {}, "all_done": True}


def _set_entry(dl_id, **fields):
    with _progress_lock:
        entry = _progress_state["entries"].setdefault(dl_id, {})
        entry.update(fields)


def _mark_all_done():
    with _progress_lock:
        _progress_state["all_done"] = True


def _try_start_download():
    """Atomically claim the download slot. Returns False if a download is
    already running, so callers can reject the duplicate request instead of
    racing a second yt-dlp process against the same output file."""
    with _progress_lock:
        if not _progress_state["all_done"]:
            return False
        _progress_state["entries"] = {}
        _progress_state["all_done"] = False
        return True


LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Sign in · VideoGet</title>
<style>
:root{
  --bg:#0c0c12;--surf:#13131c;--card:#1a1a27;--border:#24243a;
  --red:#e8394a;--orange:#ff8c00;--text:#eeeef8;--sub:#9090b8;--muted:#50507a;
}
*{box-sizing:border-box;margin:0;padding:0}
body{
  background:radial-gradient(circle at 50% 0%,#1a1424 0%,var(--bg) 55%);
  color:var(--text);font-family:'Segoe UI',system-ui,sans-serif;
  min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;
}
.card{
  background:var(--card);border:1px solid var(--border);border-radius:18px;
  width:100%;max-width:340px;padding:36px 32px;
  box-shadow:0 20px 60px rgba(0,0,0,.45);
}
.logo{display:flex;align-items:center;justify-content:center;gap:10px;margin-bottom:6px}
.logo span{
  font-size:1.4rem;font-weight:800;
  background:linear-gradient(135deg,var(--red),var(--orange));
  -webkit-background-clip:text;-webkit-text-fill-color:transparent;
}
.tagline{text-align:center;color:var(--sub);font-size:0.82rem;margin-bottom:28px}
label{display:block;font-size:0.75rem;font-weight:700;color:var(--muted);
      text-transform:uppercase;letter-spacing:.06em;margin-bottom:6px}
.field{margin-bottom:16px}
input{
  width:100%;padding:11px 14px;border-radius:10px;font-size:0.95rem;
  border:1.5px solid var(--border);background:#0f0f1a;color:var(--text);
  outline:none;transition:border-color .2s;
}
input:focus{border-color:var(--red)}
input::placeholder{color:var(--muted)}
button{
  width:100%;margin-top:8px;padding:12px;border-radius:10px;border:none;
  background:linear-gradient(135deg,var(--red),#c0203a);color:#fff;
  font-size:0.95rem;font-weight:700;cursor:pointer;transition:opacity .15s,transform .1s;
}
button:hover{opacity:.9;transform:translateY(-1px)}
button:active{transform:none}
.err{
  background:rgba(232,57,74,.12);border:1px solid rgba(232,57,74,.35);color:#ff8a95;
  font-size:0.82rem;padding:9px 12px;border-radius:8px;margin-bottom:16px;text-align:center;
}
</style></head><body>
<form class="card" method="POST" autocomplete="on">
  <div class="logo">
    <svg width="30" height="30" viewBox="0 0 28 28" fill="none">
      <rect width="28" height="28" rx="8" fill="url(#lg)"/>
      <polygon points="11,8 22,14 11,20" fill="white"/>
      <defs><linearGradient id="lg" x1="0" y1="0" x2="28" y2="28">
        <stop stop-color="#e8394a"/><stop offset="1" stop-color="#ff8c00"/>
      </linearGradient></defs>
    </svg>
    <span>VideoGet</span>
  </div>
  <div class="tagline">Sign in to continue</div>
  {% if error %}<div class="err">{{ error }}</div>{% endif %}
  <div class="field">
    <label>Username</label>
    <input type="text" name="username" placeholder="admin" autofocus required autocomplete="username">
  </div>
  <div class="field">
    <label>Password</label>
    <input type="password" name="password" placeholder="••••••••" required autocomplete="current-password">
  </div>
  <button type="submit">Sign In</button>
</form>
</body></html>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if not AUTH_USER:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if request.form.get("username") == AUTH_USER and request.form.get("password") == AUTH_PASS:
            session.clear()
            session.permanent = True
            session["authenticated"] = True
            return redirect(url_for("index"))
        error = "Invalid username or password"
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if AUTH_USER and not session.get("authenticated"):
            if request.method == "GET" and request.path not in ("/progress",):
                return redirect(url_for("login"))
            return jsonify({"error": "unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated


def load_settings():
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text())
        except Exception:
            pass
    return {"last_dir": str(Path.home() / "Downloads")}


def save_settings(s):
    SETTINGS_FILE.write_text(json.dumps(s))


def build_fmt(quality, out_fmt):
    if quality == "audio":
        return "bestaudio/best"
    h = quality
    if out_fmt == "mp4":
        if h == "best":
            return ("bestvideo[ext=mp4]+bestaudio[ext=m4a]"
                    "/bestvideo[ext=mp4]+bestaudio"
                    "/bestvideo+bestaudio[ext=m4a]"
                    "/bestvideo+bestaudio/best")
        return (f"bestvideo[ext=mp4][height<={h}]+bestaudio[ext=m4a]"
                f"/bestvideo[ext=mp4][height<={h}]+bestaudio"
                f"/bestvideo[height<={h}]+bestaudio/best[height<={h}]/best")
    if out_fmt == "webm":
        if h == "best":
            return "bestvideo[ext=webm]+bestaudio[ext=webm]/bestvideo+bestaudio/best"
        return (f"bestvideo[ext=webm][height<={h}]+bestaudio[ext=webm]"
                f"/bestvideo[height<={h}]+bestaudio/best[height<={h}]/best")
    if h == "best":
        return "bestvideo+bestaudio/best"
    return f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"


HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>VideoGet</title>
<style>
:root{
  --bg:#0c0c12;--surf:#13131c;--card:#1a1a27;--border:#24243a;
  --red:#e8394a;--orange:#ff8c00;--green:#22c55e;--blue:#3b82f6;
  --text:#eeeef8;--sub:#9090b8;--muted:#50507a;
  --radius:14px;--r8:8px;
}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:'Segoe UI',system-ui,sans-serif;min-height:100vh}
a{color:inherit;text-decoration:none}

/* ── Header ── */
#header{
  display:flex;align-items:center;justify-content:space-between;
  padding:14px 28px;background:var(--surf);border-bottom:1px solid var(--border);
  position:sticky;top:0;z-index:100;
}
.logo{display:flex;align-items:center;gap:10px;font-size:1.25rem;font-weight:800}
.logo span{background:linear-gradient(135deg,var(--red),var(--orange));-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.logo svg{flex-shrink:0}
#folderBtn{
  display:flex;align-items:center;gap:8px;background:#0f0f1a;border:1.5px solid var(--border);
  border-radius:40px;padding:7px 16px;cursor:pointer;font-size:0.82rem;color:var(--sub);
  max-width:340px;overflow:hidden;transition:border-color .2s;
}
#folderBtn:hover{border-color:var(--blue)}
#folderBtn .path{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

/* ── Main ── */
#main{max-width:900px;margin:0 auto;padding:32px 20px 60px}

/* ── URL bar ── */
#urlBar{
  display:flex;align-items:center;gap:10px;
  background:var(--card);border:1.5px solid var(--border);border-radius:50px;
  padding:8px 8px 8px 22px;margin-bottom:20px;
  transition:border-color .2s;
}
#urlBar:focus-within{border-color:var(--red)}
#urlInput{
  flex:1;background:none;border:none;outline:none;
  color:var(--text);font-size:1rem;
}
#urlInput::placeholder{color:var(--muted)}
.pill-btn{
  border:none;border-radius:30px;cursor:pointer;font-weight:700;
  padding:9px 22px;font-size:0.9rem;transition:opacity .15s,transform .1s;white-space:nowrap;
}
.pill-btn:hover{opacity:.88;transform:translateY(-1px)}
.pill-btn:active{transform:none}
.pill-btn:disabled{opacity:.35;cursor:not-allowed;transform:none}
.pill-red{background:linear-gradient(135deg,var(--red),#c0203a);color:#fff}
.pill-ghost{background:#0f0f1a;border:1.5px solid var(--border);color:var(--sub)}

/* ── Toggle groups ── */
.opt-row{display:flex;align-items:center;gap:10px;margin-bottom:12px;flex-wrap:wrap}
.opt-label{font-size:0.75rem;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.07em;min-width:52px}
.tog-group{display:flex;gap:6px;flex-wrap:wrap}
.tog{
  background:#0f0f1a;border:1.5px solid var(--border);border-radius:8px;
  color:var(--muted);cursor:pointer;font-size:0.82rem;font-weight:700;
  padding:5px 13px;transition:all .15s;outline:none;
}
.tog:hover{border-color:var(--red);color:var(--text)}
.tog.on{background:var(--red);border-color:var(--red);color:#fff;box-shadow:0 0 14px rgba(232,57,74,.35)}
.tog.on.fmt-webm{background:var(--blue);border-color:var(--blue);box-shadow:0 0 14px rgba(59,130,246,.35)}
.tog.on.fmt-mkv{background:var(--orange);border-color:var(--orange);box-shadow:0 0 14px rgba(255,140,0,.35)}
.tog.on.fmt-mp3{background:var(--green);border-color:var(--green);color:#000;box-shadow:0 0 14px rgba(34,197,94,.35)}

/* ── Info section ── */
#infoSection{display:none}

/* Single video card */
.single-card{
  background:var(--card);border:1px solid var(--border);border-radius:var(--radius);
  overflow:hidden;margin-bottom:24px;
}
.single-inner{display:flex;gap:0}
.single-thumb-wrap{position:relative;flex-shrink:0;width:360px;min-height:204px}
.single-thumb-wrap img{width:100%;height:204px;object-fit:cover;display:block}
.single-meta{padding:22px 24px;flex:1;display:flex;flex-direction:column;justify-content:center}
.single-title{font-size:1.1rem;font-weight:700;line-height:1.35;margin-bottom:8px}
.single-sub{font-size:0.83rem;color:var(--sub);margin-bottom:20px}
.dl-btn-big{
  display:inline-flex;align-items:center;gap:8px;
  background:linear-gradient(135deg,var(--red),#c0203a);
  color:#fff;border:none;border-radius:10px;
  font-size:0.95rem;font-weight:700;padding:12px 28px;
  cursor:pointer;transition:opacity .15s,transform .1s;
  margin-top:auto;width:fit-content;
}
.dl-btn-big:hover{opacity:.88;transform:translateY(-1px)}
.dl-btn-big:disabled{opacity:.35;cursor:not-allowed;transform:none}
.preview-btn{
  display:inline-flex;align-items:center;gap:7px;
  background:transparent;border:1.5px solid var(--border);color:var(--sub);
  border-radius:10px;font-size:0.9rem;font-weight:700;
  padding:10px 22px;cursor:pointer;transition:all .15s;margin-top:8px;width:fit-content;
}
.preview-btn:hover{border-color:var(--blue);color:var(--blue)}
.pl-prev-btn{
  background:none;border:1px solid var(--border);color:var(--muted);
  border-radius:6px;font-size:0.72rem;font-weight:700;
  padding:3px 9px;cursor:pointer;transition:all .15s;
}
.pl-prev-btn:hover{border-color:var(--blue);color:var(--blue)}

/* Playlist header */
.pl-header{
  background:var(--card);border:1px solid var(--border);border-radius:var(--radius);
  padding:20px 24px;margin-bottom:16px;
  display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;
}
.pl-title{font-size:1.1rem;font-weight:700}
.pl-count{font-size:0.83rem;color:var(--sub);margin-top:3px}
.pl-actions{display:flex;gap:10px}

/* Playlist item */
.pl-list{display:flex;flex-direction:column;gap:10px;margin-bottom:24px}
.pl-item{
  background:var(--card);border:1px solid var(--border);border-radius:var(--r8);
  display:flex;align-items:center;gap:14px;padding:10px 16px 10px 10px;
  transition:border-color .2s;
}
.pl-item:hover{border-color:var(--border)}
.pl-num{
  font-size:0.82rem;font-weight:800;color:var(--muted);
  min-width:26px;text-align:center;flex-shrink:0;
}
.pl-thumb-wrap{position:relative;flex-shrink:0;width:120px;height:68px;border-radius:6px;overflow:hidden}
.pl-thumb-wrap img{width:100%;height:100%;object-fit:cover;display:block}
.pl-info{flex:1;min-width:0}
.pl-vname{font-size:0.9rem;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pl-dur{font-size:0.78rem;color:var(--sub);margin-top:3px}
.pl-status{flex-shrink:0;width:140px;text-align:right}

/* Thumbnail overlay (progress) */
.thumb-overlay{
  position:absolute;inset:0;display:flex;flex-direction:column;
  align-items:center;justify-content:center;
  background:rgba(0,0,0,.72);opacity:0;pointer-events:none;
  transition:opacity .25s;
}
.thumb-overlay.active{opacity:1;pointer-events:auto}

/* Circular progress */
.circ-wrap{position:relative;width:64px;height:64px;margin-bottom:8px}
.circ-wrap svg{transform:rotate(-90deg)}
.circ-bg{fill:none;stroke:#333;stroke-width:4}
.circ-fg{fill:none;stroke:var(--red);stroke-width:4;stroke-linecap:round;
  stroke-dasharray:0 100;transition:stroke-dasharray .3s ease}
.circ-pct{
  position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
  font-size:0.72rem;font-weight:800;color:#fff;
}
.overlay-speed{font-size:0.72rem;color:rgba(255,255,255,.75);text-align:center}
.overlay-prog-bar{
  position:absolute;bottom:0;left:0;right:0;height:3px;
  background:rgba(255,255,255,.12);
}
.overlay-prog-fill{height:100%;background:var(--red);transition:width .3s ease;width:0%}
.overlay-cancel-btn{
  background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.25);
  color:#fff;border-radius:20px;font-size:0.72rem;font-weight:700;
  padding:4px 13px;cursor:pointer;margin-top:2px;transition:background .15s;
}
.overlay-cancel-btn:hover{background:rgba(232,57,74,.55)}

/* Done overlay */
.done-overlay{
  position:absolute;inset:0;display:flex;flex-direction:column;
  align-items:center;justify-content:center;
  background:rgba(0,0,0,.6);opacity:0;pointer-events:none;
  transition:opacity .3s;gap:8px;
}
.done-overlay.active{opacity:1;pointer-events:auto}
.done-overlay.video-playing{background:transparent}
.done-overlay.video-playing .play-btn-overlay{background:rgba(0,0,0,.55);border:1.5px solid rgba(255,255,255,.2)}
.play-btn-overlay{
  display:flex;align-items:center;gap:6px;
  background:rgba(34,197,94,.9);color:#000;
  border:none;border-radius:30px;
  font-size:0.88rem;font-weight:800;padding:9px 20px;
  cursor:pointer;transition:transform .15s;
}
.play-btn-overlay:hover{transform:scale(1.05)}
.done-check{font-size:1.4rem}

/* Mini progress for playlist rows */
.mini-prog{display:flex;flex-direction:column;align-items:flex-end;gap:4px}
.mini-bar-wrap{width:120px;height:4px;background:#252535;border-radius:4px;overflow:hidden}
.mini-bar-fill{height:100%;background:var(--red);transition:width .3s ease;width:0%}
.mini-pct{font-size:0.75rem;color:var(--sub)}
.mini-done{display:flex;align-items:center;gap:6px;font-size:0.8rem;color:var(--green);font-weight:700}
.mini-err{font-size:0.75rem;color:var(--red);overflow-wrap:anywhere;max-width:240px}
.mini-play{
  background:var(--green);color:#000;border:none;border-radius:20px;
  font-size:0.75rem;font-weight:800;padding:4px 12px;cursor:pointer;
}

/* Folder picker modal */
#fpModal{
  display:none;position:fixed;inset:0;z-index:999;
  background:rgba(0,0,0,.7);backdrop-filter:blur(6px);
  align-items:center;justify-content:center;
}
#fpModal.open{display:flex}
.fp-box{
  background:var(--surf);border:1px solid var(--border);border-radius:var(--radius);
  width:90%;max-width:520px;max-height:80vh;display:flex;flex-direction:column;
  box-shadow:0 20px 60px rgba(0,0,0,.6);overflow:hidden;
}
.fp-head{
  padding:18px 20px 14px;border-bottom:1px solid var(--border);
  display:flex;align-items:center;justify-content:space-between;
}
.fp-head h3{font-size:1rem;font-weight:700}
.fp-close{background:none;border:none;color:var(--muted);cursor:pointer;font-size:1.3rem;line-height:1}
.fp-crumb{
  padding:10px 20px;background:var(--bg);border-bottom:1px solid var(--border);
  display:flex;align-items:center;gap:4px;flex-wrap:wrap;font-size:0.8rem;
}
.crumb-part{color:var(--sub);cursor:pointer;padding:2px 4px;border-radius:4px}
.crumb-part:hover{color:var(--text);background:var(--border)}
.crumb-sep{color:var(--muted)}
.fp-list{flex:1;overflow-y:auto;padding:10px}
.fp-folder{
  display:flex;align-items:center;gap:12px;padding:10px 14px;
  border-radius:var(--r8);cursor:pointer;transition:background .15s;
}
.fp-folder:hover{background:var(--card)}
.fp-folder svg{flex-shrink:0;color:var(--orange)}
.fp-folder span{font-size:0.9rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fp-empty{padding:30px;text-align:center;color:var(--muted);font-size:0.9rem}
.fp-foot{
  padding:14px 20px;border-top:1px solid var(--border);
  display:flex;align-items:center;justify-content:space-between;gap:12px;
}
.fp-cur{font-size:0.8rem;color:var(--sub);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.fp-sel{background:linear-gradient(135deg,var(--red),#c0203a);color:#fff;border:none;border-radius:8px;font-weight:700;font-size:0.88rem;padding:9px 20px;cursor:pointer}

/* Spinner */
.spinner{width:22px;height:22px;border:3px solid var(--border);border-top-color:var(--red);border-radius:50%;animation:spin .7s linear infinite;flex-shrink:0}
@keyframes spin{to{transform:rotate(360deg)}}

/* Duration badge on thumbnails */
.dur-badge{
  position:absolute;bottom:4px;right:4px;
  background:rgba(0,0,0,.82);color:#fff;
  font-size:0.68rem;font-weight:700;padding:2px 5px;border-radius:4px;pointer-events:none;
}

/* Inline editable name */
.pl-name-input{
  background:none;border:none;border-bottom:1.5px solid transparent;
  color:var(--text);font-size:0.9rem;font-weight:600;width:100%;
  outline:none;padding:1px 0;transition:border-color .15s;cursor:text;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}
.pl-name-input:focus{border-bottom-color:var(--red);white-space:normal;cursor:text}
.pl-name-row{display:flex;align-items:center;gap:6px;min-width:0}
.pencil-btn{
  background:none;border:none;color:var(--muted);cursor:pointer;
  flex-shrink:0;padding:2px;border-radius:4px;display:flex;align-items:center;
  opacity:0;transition:opacity .15s,color .15s;
}
.pl-item:hover .pencil-btn{opacity:1}
.pencil-btn:hover{color:var(--red)}

/* Single video filename edit */
.fname-row{
  display:flex;align-items:center;gap:8px;
  background:#0f0f1a;border:1.5px solid var(--border);
  border-radius:8px;padding:8px 12px;margin-top:10px;
  transition:border-color .2s;
}
.fname-row:focus-within{border-color:var(--red)}
.fname-label{font-size:0.75rem;color:var(--muted);white-space:nowrap;font-weight:600}
.fname-input{
  flex:1;background:none;border:none;outline:none;
  color:var(--text);font-size:0.88rem;
}
.fname-input::placeholder{color:var(--muted)}
.fname-pencil{
  background:none;border:none;color:var(--muted);cursor:pointer;
  padding:2px;border-radius:4px;display:flex;align-items:center;flex-shrink:0;
  opacity:0;transition:color .15s,opacity .15s;
}
.fname-row:hover .fname-pencil,.fname-row:focus-within .fname-pencil{opacity:1}
.fname-pencil:hover{color:var(--red)}

/* Skeleton loader */
.skeleton-list{display:flex;flex-direction:column;gap:10px;margin-bottom:24px}
.sk-item{
  background:var(--card);border:1px solid var(--border);border-radius:var(--r8);
  display:flex;align-items:center;gap:14px;padding:10px 16px 10px 10px;
}
.sk-thumb{width:120px;height:68px;border-radius:6px;flex-shrink:0}
.sk-lines{flex:1;display:flex;flex-direction:column;gap:8px}
.sk-line{height:10px;border-radius:4px}
.sk-w80{width:80%}.sk-w50{width:50%}.sk-w30{width:30%}
.shimmer{
  background:linear-gradient(90deg,#1a1a27 25%,#252535 50%,#1a1a27 75%);
  background-size:200% 100%;animation:shimmer 1.4s infinite;
}
@keyframes shimmer{0%{background-position:200% 0}100%{background-position:-200% 0}}
.fetch-status{
  text-align:center;color:var(--sub);font-size:0.85rem;padding:12px 0;
  display:flex;align-items:center;justify-content:center;gap:10px;
}

/* Misc */
.hidden{display:none!important}
.tag{background:var(--border);color:var(--sub);border-radius:20px;font-size:0.75rem;padding:3px 10px;font-weight:600}

/* ── Video Player Modal ── */
#playerModal{
  display:none;position:fixed;inset:0;z-index:1000;
  background:rgba(0,0,0,.92);backdrop-filter:blur(10px);
  align-items:center;justify-content:center;flex-direction:column;
}
/* Back to top */
#backTop{
  position:fixed;bottom:28px;right:28px;z-index:200;
  width:42px;height:42px;border-radius:50%;
  background:linear-gradient(135deg,var(--red),#c0203a);
  border:none;cursor:pointer;color:#fff;
  display:flex;align-items:center;justify-content:center;
  box-shadow:0 4px 18px rgba(232,57,74,.45);
  opacity:0;pointer-events:none;
  transition:opacity .25s,transform .2s;
}
#backTop.show{opacity:1;pointer-events:auto}
#backTop:hover{transform:translateY(-3px)}
#playerModal.open{display:flex}
.player-wrap{
  width:90%;max-width:960px;
  display:flex;flex-direction:column;gap:0;
  border-radius:14px;overflow:hidden;
  box-shadow:0 30px 80px rgba(0,0,0,.8);
}
.player-head{
  background:#0d0d12;padding:12px 18px;
  display:flex;align-items:center;justify-content:space-between;gap:12px;
  border-bottom:1px solid #1a1a2a;
}
.player-head-title{font-size:0.95rem;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.player-close{
  background:rgba(255,255,255,.08);border:none;color:#fff;
  width:32px;height:32px;border-radius:50%;cursor:pointer;
  font-size:1rem;display:flex;align-items:center;justify-content:center;
  flex-shrink:0;transition:background .15s;
}
.player-close:hover{background:rgba(232,57,74,.7)}
#playerVideo{
  width:100%;max-height:75vh;background:#000;display:block;outline:none;
}
</style>
</head>
<body>

<!-- ── Header ── -->
<div id="header">
  <div class="logo">
    <svg width="28" height="28" viewBox="0 0 28 28" fill="none">
      <rect width="28" height="28" rx="8" fill="url(#lg)"/>
      <polygon points="11,8 22,14 11,20" fill="white"/>
      <defs><linearGradient id="lg" x1="0" y1="0" x2="28" y2="28"><stop stop-color="#e8394a"/><stop offset="1" stop-color="#ff8c00"/></linearGradient></defs>
    </svg>
    <span>VideoGet</span>
  </div>
  <button id="folderBtn" onclick="openFolderPicker()">
    <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2z"/></svg>
    <span class="path" id="folderPath">{{ last_dir }}</span>
  </button>
</div>

<!-- ── Main ── -->
<div id="main">

  <!-- URL bar -->
  <div id="urlBar">
    <input id="urlInput" type="text" placeholder="Paste video or playlist URL here…"
      autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"
      onkeydown="if(event.key==='Enter')fetchInfo()"
      onpaste="handlePaste(event)"/>
    <button class="pill-btn pill-ghost" id="pasteBtn" onclick="pasteAndFetch()" style="padding:9px 16px" title="Click then press Ctrl+V / Cmd+V">
      <svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><rect x="9" y="2" width="13" height="13" rx="2"/><rect x="2" y="9" width="13" height="13" rx="2"/></svg>
    </button>
    <button class="pill-btn pill-red" id="fetchBtn" onclick="fetchInfo()">Fetch</button>
  </div>

  <!-- Options row -->
  <div class="opt-row">
    <span class="opt-label">Quality</span>
    <div class="tog-group" id="qualGrp">
      <button class="tog on" data-v="best"  onclick="selQ(this)">Best</button>
      <button class="tog"    data-v="1080"  onclick="selQ(this)">1080p</button>
      <button class="tog"    data-v="720"   onclick="selQ(this)">720p</button>
      <button class="tog"    data-v="480"   onclick="selQ(this)">480p</button>
      <button class="tog"    data-v="360"   onclick="selQ(this)">360p</button>
      <button class="tog"    data-v="240"   onclick="selQ(this)">240p</button>
      <button class="tog"    data-v="144"   onclick="selQ(this)">144p</button>
      <button class="tog"    data-v="audio" onclick="selQ(this)">Audio</button>
    </div>
  </div>
  <div class="opt-row" style="margin-bottom:24px">
    <span class="opt-label">Format</span>
    <div class="tog-group" id="fmtGrp">
      <button class="tog on fmt-mp4"  data-v="mp4"  onclick="selF(this)">MP4</button>
      <button class="tog fmt-webm"    data-v="webm" onclick="selF(this)">WebM</button>
      <button class="tog fmt-mkv"     data-v="mkv"  onclick="selF(this)">MKV</button>
      <button class="tog fmt-mp3"     data-v="mp3"  onclick="selF(this)">MP3</button>
    </div>
  </div>

  <!-- Info section -->
  <div id="infoSection">

    <!-- Single video -->
    <div id="singleView" class="hidden">
      <div class="single-card">
        <div class="single-inner">
          <div class="single-thumb-wrap">
            <img id="sThumb" src="" alt=""/>
            <video id="sInlineVideo" controls playsinline
              style="display:none;position:absolute;inset:0;width:100%;height:100%;background:#000;object-fit:contain;z-index:10"></video>
            <!-- progress overlay -->
            <div class="thumb-overlay" id="sOverlay">
              <div class="circ-wrap">
                <svg width="64" height="64" viewBox="0 0 36 36">
                  <circle class="circ-bg" cx="18" cy="18" r="15.9"/>
                  <circle class="circ-fg" id="sCirc" cx="18" cy="18" r="15.9" pathLength="100"/>
                </svg>
                <div class="circ-pct" id="sPct">0%</div>
              </div>
              <div class="overlay-speed" id="sSpeed"></div>
              <button class="overlay-cancel-btn" onclick="cancelDownload()">Cancel</button>
              <div class="overlay-prog-bar"><div class="overlay-prog-fill" id="sProgFill"></div></div>
            </div>
            <!-- done overlay -->
            <div class="done-overlay" id="sDoneOverlay">
              <button class="play-btn-overlay" id="sPlayBtn" onclick="playFile(this)">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><polygon points="5,3 19,12 5,21"/></svg>
                Play
              </button>
            </div>
          </div>
          <div class="single-meta">
            <div class="single-title" id="sTitle"></div>
            <div class="single-sub" id="sSub"></div>
            <div class="fname-row">
              <span class="fname-label">Save as</span>
              <input class="fname-input" id="sCustomName" type="text" placeholder="File name"/>
              <button class="fname-pencil" onclick="document.getElementById('sCustomName').focus();document.getElementById('sCustomName').select()" title="Edit name">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M17 3a2.828 2.828 0 114 4L7.5 20.5 2 22l1.5-5.5L17 3z"/></svg>
              </button>
            </div>
            <button class="dl-btn-big" id="sDlBtn" onclick="downloadSingle()" style="margin-top:14px">
              <svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M12 4v12M6 14l6 6 6-6"/><path d="M4 20h16"/></svg>
              Download Now
            </button>
            <button class="preview-btn" id="sPreviewBtn" onclick="previewSingleVideo()">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
              Preview
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Skeleton loader (shown while fetching playlist) -->
    <div id="skeletonView" class="hidden">
      <div class="pl-header" style="opacity:.5">
        <div><div class="sk-line sk-w80 shimmer" style="height:16px;border-radius:6px;margin-bottom:8px"></div>
        <div class="sk-line sk-w30 shimmer" style="height:10px;border-radius:6px"></div></div>
      </div>
      <div id="fetchStatus" class="fetch-status"><span class="spinner"></span><span id="fetchMsg">Fetching playlist…</span></div>
      <div class="skeleton-list" id="skList"></div>
    </div>

    <!-- Playlist view -->
    <div id="playlistView" class="hidden">
      <div class="pl-header">
        <div>
          <div class="pl-title" id="plTitle"></div>
          <div class="pl-count" id="plCount"></div>
        </div>
        <div class="pl-actions">
          <button class="pill-btn pill-ghost" style="font-size:.83rem;padding:8px 16px" id="selectAllBtn" onclick="toggleSelectAll()">Deselect All</button>
          <button class="pill-btn pill-ghost hidden" style="font-size:.83rem;padding:8px 16px" id="plCancelBtn" onclick="cancelDownload()">Cancel</button>
          <button class="pill-btn pill-red"   style="font-size:.83rem;padding:8px 18px" id="plDlBtn" onclick="downloadPlaylist()">Download Selected</button>
        </div>
      </div>
      <div class="pl-list" id="plList"></div>
    </div>

  </div><!-- /infoSection -->
</div><!-- /main -->

<!-- ── Video Player Modal ── -->
<div id="playerModal">
  <div class="player-wrap">
    <div class="player-head">
      <span class="player-head-title" id="playerTitle"></span>
      <button class="player-close" onclick="closePlayer()"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <video id="playerVideo" controls playsinline>
      Your browser does not support HTML5 video.
    </video>
  </div>
</div>

<!-- Back to top -->
<button id="backTop" onclick="window.scrollTo({top:0,behavior:'smooth'})" title="Back to top">
  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="18 15 12 9 6 15"/></svg>
</button>

<!-- ── Folder Picker Modal ── -->
<div id="fpModal">
  <div class="fp-box">
    <div class="fp-head">
      <h3>Choose Download Folder</h3>
      <button class="fp-close" onclick="closeFolderPicker()"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
    </div>
    <div class="fp-crumb" id="fpCrumb"></div>
    <div class="fp-list" id="fpList"></div>
    <div class="fp-foot">
      <span class="fp-cur" id="fpCur"></span>
      <button class="fp-sel" onclick="confirmFolder()">Select This Folder</button>
    </div>
  </div>
</div>

<script>
// ── State ──
const SERVER_MODE = {{ server_mode|tojson }};
let Q = 'best', F = 'mp4';
let savePath = {{ last_dir|tojson }};
let videoData = null;
let fpPath    = savePath;
let progressTimer = null;
let lastEntries = [];
let failedIds = new Set();
let polling = false;
let seenActive  = new Set();
let seenFinal   = new Set();
let allSelected = true;
let sSingleDone = false; // true after single video successfully downloaded

// ── Quality / Format toggles ──
function selQ(btn) {
  document.querySelectorAll('#qualGrp .tog').forEach(b=>b.classList.remove('on'));
  btn.classList.add('on'); Q = btn.dataset.v;
  if (Q==='audio'){ selFbyVal('mp3'); }
  else if (F==='mp3'){ selFbyVal('mp4'); }
  if(sSingleDone) resetSingleForDownload();
}
function selF(btn) {
  document.querySelectorAll('#fmtGrp .tog').forEach(b=>b.classList.remove('on'));
  btn.classList.add('on'); F = btn.dataset.v;
  if (F==='mp3'){ selQbyVal('audio'); }
  else if (Q==='audio'){ selQbyVal('best'); }
  if(sSingleDone) resetSingleForDownload();
}

function resetSingleForDownload(){
  sSingleDone = false;
  // Stop and hide any inline video that was playing
  const iv = document.getElementById('sInlineVideo');
  if(iv){ iv.pause(); iv.src=''; iv.style.display='none'; }
  // Re-render the card from cached data — resets to pre-download state instantly,
  // no network call, downloaded file on disk is untouched
  if(videoData && videoData.type==='video') renderInfo(videoData);
}
function selQbyVal(v){ document.querySelectorAll('#qualGrp .tog').forEach(b=>{b.classList.toggle('on',b.dataset.v===v)}); Q=v; }
function selFbyVal(v){ document.querySelectorAll('#fmtGrp .tog').forEach(b=>{b.classList.toggle('on',b.dataset.v===v)}); F=v; }

// ── Paste ──
// Called by the native onpaste event — always works
function handlePaste(e){
  const text = (e.clipboardData || window.clipboardData).getData('text');
  if(text && text.trim()){
    e.preventDefault();
    document.getElementById('urlInput').value = text.trim();
    fetchInfo();
  }
}

// Called by the paste button click
async function pasteAndFetch(){
  const inp = document.getElementById('urlInput');

  // Try modern Clipboard API first (works on localhost + HTTPS)
  if(navigator.clipboard && navigator.clipboard.readText){
    try{
      const text = await navigator.clipboard.readText();
      if(text && text.trim()){ inp.value = text.trim(); fetchInfo(); return; }
    } catch(e){ /* blocked — fall through */ }
  }

  // Focus the input and flash it — user presses Ctrl+V / Cmd+V
  // The onpaste handler above will auto-fetch when they paste
  inp.focus();
  inp.select();
  const bar = document.getElementById('urlBar');
  bar.style.borderColor = 'var(--red)';
  inp.placeholder = 'Now press Ctrl+V or Cmd+V';
  setTimeout(()=>{
    bar.style.borderColor = '';
    inp.placeholder = 'Paste video or playlist URL here…';
  }, 3000);
}

// ── Fetch info ──
async function fetchInfo(){
  const url = document.getElementById('urlInput').value.trim();
  if(!url) return;
  const btn = document.getElementById('fetchBtn');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>';

  // Reset and show skeleton
  ['singleView','playlistView','skeletonView'].forEach(id=>document.getElementById(id).classList.add('hidden'));
  document.getElementById('infoSection').style.display='block';

  // Detect playlist URL for skeleton hint
  const looksLikePlaylist = url.includes('list=') || url.includes('playlist') || url.includes('channel') || url.includes('/user');
  if(looksLikePlaylist){
    showSkeleton('Fetching playlist info — this may take a few seconds…');
  }

  try {
    const r = await fetch('/info',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url})});
    const d = await r.json();
    document.getElementById('skeletonView').classList.add('hidden');
    if(d.error){ alert('Error: '+d.error); document.getElementById('infoSection').style.display='none'; return; }
    videoData = d;
    renderInfo(d);
  } catch(e){ alert('Network error: '+e.message); document.getElementById('infoSection').style.display='none'; }
  finally{ btn.disabled=false; btn.innerHTML='Fetch'; }
}

function showSkeleton(msg){
  document.getElementById('fetchMsg').textContent = msg||'Fetching…';
  // Build 5 skeleton rows
  const sl = document.getElementById('skList');
  sl.innerHTML = Array.from({length:5},()=>`
    <div class="sk-item">
      <div class="sk-thumb shimmer"></div>
      <div class="sk-lines">
        <div class="sk-line sk-w80 shimmer"></div>
        <div class="sk-line sk-w50 shimmer"></div>
      </div>
      <div style="width:80px;text-align:right"><div class="sk-line sk-w80 shimmer" style="margin-left:auto"></div></div>
    </div>`).join('');
  document.getElementById('skeletonView').classList.remove('hidden');
}

function fmt_duration(s){
  if(!s) return '';
  s=Math.round(s);
  const h=Math.floor(s/3600),m=Math.floor((s%3600)/60),sec=s%60;
  if(h) return `${h}:${String(m).padStart(2,'0')}:${String(sec).padStart(2,'0')}`;
  return `${m}:${String(sec).padStart(2,'0')}`;
}

function renderInfo(d){
  if(d.type==='video'){
    document.getElementById('singleView').classList.remove('hidden');
    document.getElementById('playlistView').classList.add('hidden');
    document.getElementById('sThumb').src = d.thumbnail||'';
    document.getElementById('sTitle').textContent = d.title||'';
    const dur = fmt_duration(d.duration);
    document.getElementById('sSub').textContent = [d.uploader, dur].filter(Boolean).join(' · ');
    document.getElementById('sCustomName').value = d.title ? sanitizeName(d.title) : '';
    sSingleDone = false;
    const sDlBtn = document.getElementById('sDlBtn');
    sDlBtn.disabled = false;
    sDlBtn.style.display = '';
    sDlBtn.innerHTML = '<svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M12 4v12M6 14l6 6 6-6"/><path d="M4 20h16"/></svg> Download Now';
    sDlBtn.onclick = downloadSingle;
    document.getElementById('sOverlay').classList.remove('active');
    document.getElementById('sDoneOverlay').classList.remove('active');
    document.getElementById('sPlayBtn').dataset.fp = '';
    const iv = document.getElementById('sInlineVideo');
    iv.pause(); iv.src = ''; iv.style.display = 'none';
  } else {
    document.getElementById('singleView').classList.add('hidden');
    document.getElementById('playlistView').classList.remove('hidden');
    document.getElementById('plTitle').textContent = d.title||'Playlist';
    document.getElementById('plCount').textContent = `${d.entries.length} video${d.entries.length!==1?'s':''}`;
    const list = document.getElementById('plList');
    list.innerHTML = '';
    d.entries.forEach((e,i)=>{
      const dur = fmt_duration(e.duration);
      const item = document.createElement('div');
      item.className='pl-item'; item.id='plitem-'+e.id;
      item.innerHTML=`
        <input type="checkbox" checked style="accent-color:var(--red);width:15px;height:15px;flex-shrink:0" id="chk-${e.id}" onchange="updateSelectAllBtn()"/>
        <div class="pl-num">${i+1}</div>
        <div class="pl-thumb-wrap">
          <img src="${e.thumbnail||''}" alt="" loading="lazy" onerror="this.style.background='#252535'"/>
          <video id="pv-${e.id}" controls playsinline
            style="display:none;position:absolute;inset:0;width:100%;height:100%;background:#000;object-fit:contain;z-index:10"></video>
          ${dur?`<span class="dur-badge">${dur}</span>`:''}
          <div class="thumb-overlay" id="ov-${e.id}">
            <div class="circ-wrap" style="width:40px;height:40px">
              <svg width="40" height="40" viewBox="0 0 36 36">
                <circle class="circ-bg" cx="18" cy="18" r="15.9"/>
                <circle class="circ-fg" id="circ-${e.id}" cx="18" cy="18" r="15.9" pathLength="100"/>
              </svg>
              <div class="circ-pct" id="pct-${e.id}" style="font-size:.6rem">0%</div>
            </div>
            <div class="overlay-prog-bar"><div class="overlay-prog-fill" id="fill-${e.id}"></div></div>
          </div>
          <div class="done-overlay" id="done-${e.id}">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#22c55e" stroke-width="2.5"><circle cx="12" cy="12" r="10"/><polyline points="7,12 10,15 17,9"/></svg>
          </div>
        </div>
        <div class="pl-info">
          <div class="pl-name-row">
            <input class="pl-name-input" id="name-${e.id}"
              value="${esc(e.title)}"
              onfocus="this.select()"
              onkeydown="if(event.key==='Enter')this.blur()"/>
            <button class="pencil-btn" onclick="const inp=document.getElementById('name-${e.id}');inp.focus();inp.select()" title="Rename file">
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M17 3a2.828 2.828 0 114 4L7.5 20.5 2 22l1.5-5.5L17 3z"/></svg>
            </button>
          </div>
          ${e.uploader?`<div class="pl-dur" style="margin-top:3px">${esc(e.uploader)}</div>`:''}
        </div>
        <div class="pl-status" id="stat-${e.id}">
          <div style="display:flex;flex-direction:column;align-items:flex-end;gap:5px">
            <span class="tag">Pending</span>
            <button class="pl-prev-btn" onclick='previewVideo(${JSON.stringify(e.url)})'>
              <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="vertical-align:middle;margin-right:3px"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>Preview
            </button>
          </div>
        </div>`;
      list.appendChild(item);
    });
    allSelected = true;
  }
}

function sanitizeName(s){ return s.replace(/[<>:"/\\|?*]/g,'_').trim(); }

function esc(s){ const d=document.createElement('div'); d.textContent=s||''; return d.innerHTML; }

// ── Select All toggle ──
function updateSelectAllBtn(){
  const boxes = document.querySelectorAll('#plList input[type=checkbox]');
  const allChecked = boxes.length && Array.from(boxes).every(c=>c.checked);
  const btn = document.getElementById('selectAllBtn');
  if(btn) btn.textContent = allChecked ? 'Deselect All' : 'Select All';
  allSelected = allChecked;
}
function toggleSelectAll(){
  const boxes = document.querySelectorAll('#plList input[type=checkbox]');
  const allChecked = Array.from(boxes).every(c=>c.checked);
  boxes.forEach(c=>c.checked=!allChecked);
  updateSelectAllBtn();
}

// ── Download single ──
function downloadSingle(){
  if(!videoData) return;
  const customName = document.getElementById('sCustomName').value.trim();
  const entries = [{id: videoData.id, url: videoData.url,
                    title: videoData.title, thumbnail: videoData.thumbnail,
                    custom_name: customName}];
  const btn = document.getElementById('sDlBtn');
  btn.innerHTML = '<svg width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg> Cancel';
  btn.onclick = cancelDownload;
  startDownload(entries);
}

// ── Download playlist ──
function downloadPlaylist(){
  if(!videoData || videoData.type!=='playlist') return;
  const entries = videoData.entries
    .filter(e=>{ const c=document.getElementById('chk-'+e.id); return c&&c.checked; })
    .map(e=>{
      const inp = document.getElementById('name-'+e.id);
      const customName = (inp ? inp.value.trim() : '') || '';
      return {...e, custom_name: customName !== e.title ? customName : ''};
    });
  if(!entries.length){ alert('Select at least one video.'); return; }
  document.getElementById('plDlBtn').disabled = true;
  document.getElementById('plCancelBtn').classList.remove('hidden');
  startDownload(entries);
}

// ── Start download ──
async function startDownload(entries){
  if(progressTimer){ clearInterval(progressTimer); progressTimer=null; }
  seenActive.clear();
  seenFinal.clear();
  lastEntries = entries;
  failedIds.clear();

  try {
  const response = await fetch('/download',{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({entries, quality:Q, out_fmt:F, savedir:savePath})
  });

  const result = await response.json();
  if(!response.ok || !result.ok) throw new Error(result.error || "Download could not start");
  progressTimer = setInterval(pollProgress, 750);
  pollProgress();
  } catch(e){ restoreAfterDownload(); alert(e.message); }
}

function pollProgress(){
  if(polling) return;
  polling = true;
  fetch('/progress',{cache:'no-store'}).then(r=>r.json()).then(d=>{
    for(const [id, e] of Object.entries(d.entries||{})){
      if(e.status==='downloading'){
        if(!seenActive.has(id)){
          seenActive.add(id);
          setSingleOverlay(id,'downloading');
          setPlStatus(id,'downloading',0,'','');
        }
        updateProgress(id, e.pct||0, [e.speed,e.size].filter(Boolean).join(' · '), e.eta||'');
      } else if(e.status==='done' && !seenFinal.has(id)){
        seenFinal.add(id);
        setSingleOverlay(id,'done', e.filepath||'');
        setPlStatus(id,'done',100,'','', e.filepath||'');
      } else if(e.status==='error' && !seenFinal.has(id)){
        seenFinal.add(id);
        failedIds.add(id);
        setSingleOverlay(id,'idle');
        setPlStatus(id,'error',0,e.msg||'','','');
        if(videoData && videoData.id===id) alert(e.msg||'Download failed');
      } else if(e.status==='cancelled' && !seenFinal.has(id)){
        seenFinal.add(id);
        setSingleOverlay(id,'idle');
        setPlStatus(id,'error',0,'Cancelled','','');
      }
    }
    if(d.all_done && progressTimer){
      clearInterval(progressTimer); progressTimer=null;
      restoreAfterDownload();
    }
  }).catch(()=>{}).finally(()=>{polling=false;});
}

function retryFailed(){
  if(progressTimer) return;
  const entries=lastEntries.filter(e=>failedIds.has(e.id));
  if(entries.length) startDownload(entries);
}

function previewSingleVideo(){
  if(!videoData) return;
  openPlayer('/preview_stream?url='+encodeURIComponent(videoData.url), 'Preview — '+(videoData.title||''));
}
function previewVideo(url){
  if(!url) return;
  openPlayer('/preview_stream?url='+encodeURIComponent(url), 'Preview');
}

function cancelDownload(){
  fetch('/cancel', {method:'POST'});
}

function restoreAfterDownload(){
  // Only restore the single-video dl button if the download was cancelled (not completed)
  if(!sSingleDone){
    const dlBtn = document.getElementById('sDlBtn');
    dlBtn.innerHTML = '<svg width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.5" viewBox="0 0 24 24"><path d="M12 4v12M6 14l6 6 6-6"/><path d="M4 20h16"/></svg> Download Now';
    dlBtn.onclick = downloadSingle;
    dlBtn.style.display = '';
    dlBtn.disabled = !videoData;
  }
  const plBtn = document.getElementById('plDlBtn');
  const cancelBtn = document.getElementById('plCancelBtn');
  if(plBtn){ plBtn.disabled = false; }
  if(cancelBtn){ cancelBtn.classList.add('hidden'); }
}

// Single video overlay states: 'idle'|'downloading'|'done'
function setSingleOverlay(id, state, filepath){
  if(!videoData || videoData.id!==id) return;
  const ov   = document.getElementById('sOverlay');
  const dov  = document.getElementById('sDoneOverlay');
  ov.classList.toggle('active',  state==='downloading');
  dov.classList.toggle('active', state==='done');
  if(state==='done'){
    sSingleDone = true;
    document.getElementById('sDlBtn').style.display = 'none';
    document.getElementById('sCustomName').disabled = true;
    document.getElementById('sCustomName').style.opacity = '.4';
    const fp2 = document.getElementById('sCustomName').closest('.fname-row');
    if(fp2) fp2.querySelector('.fname-pencil').style.display = 'none';
  }
  if(state==='done' && filepath){
    const btn = document.getElementById('sPlayBtn');
    btn.dataset.fp = filepath;
    btn.dataset.fn = filepath.split('/').pop();
    btn.innerHTML  = SERVER_MODE
      ? '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M12 4v12M6 14l6 6 6-6"/><path d="M4 20h16"/></svg> Save to Computer'
      : '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><polygon points="5,3 19,12 5,21"/></svg> Play';
  }
}

function updateProgress(id, pct, speed, eta){
  // Single card
  if(videoData && videoData.id===id){
    document.getElementById('sCirc').style.strokeDasharray=`${pct} 100`;
    document.getElementById('sPct').textContent=Math.round(pct)+'%';
    document.getElementById('sProgFill').style.width=pct+'%';
    const spd = [speed, eta?'ETA '+eta:''].filter(Boolean).join('  ');
    document.getElementById('sSpeed').textContent=spd;
  }
  // Playlist row
  const circ = document.getElementById('circ-'+id);
  if(circ){ circ.style.strokeDasharray=`${pct} 100`; }
  const pctEl = document.getElementById('pct-'+id);
  if(pctEl){ pctEl.textContent=Math.round(pct)+'%'; }
  const fill = document.getElementById('fill-'+id);
  if(fill){ fill.style.width=pct+'%'; }
  setPlStatus(id,'downloading',pct,speed,eta);
}

function setPlStatus(id, state, pct, speed, eta, filepath){
  const statEl = document.getElementById('stat-'+id);
  const ov     = document.getElementById('ov-'+id);
  const done   = document.getElementById('done-'+id);
  if(!statEl) return;

  if(state==='downloading'){
    if(ov)   ov.classList.add('active');
    if(done) done.classList.remove('active');
    statEl.innerHTML=`<div class="mini-prog">
      <div class="mini-bar-wrap"><div class="mini-bar-fill" id="mb-${id}" style="width:${pct}%"></div></div>
      <div class="mini-pct">${Math.round(pct)}% ${speed?'· '+esc(speed):''} ${eta?'· '+esc(eta):''}</div>
    </div>`;
  } else if(state==='done'){
    if(ov)   ov.classList.remove('active');
    if(done) done.classList.add('active');
    const nameInp = document.getElementById('name-'+id);
    if(nameInp){ nameInp.disabled=true; nameInp.style.opacity='.4'; nameInp.style.cursor='default'; }
    const plItem = document.getElementById('plitem-'+id);
    if(plItem){ const pb=plItem.querySelector('.pencil-btn'); if(pb) pb.style.display='none'; }
    statEl.innerHTML=`<div class="mini-done">
      <span>Done</span>
      ${filepath?`<button class="mini-play" onclick='playFilePath(${JSON.stringify(filepath)},${JSON.stringify(id)})'>${SERVER_MODE?'Save':'Play'}</button>`:''}
    </div>`;
  } else if(state==='error'){
    if(ov) ov.classList.remove('active');
    statEl.innerHTML=`<div class="mini-err">Failed: ${esc(speed||'Error')}</div><button class="mini-play" onclick="retryFailed()">Retry failed</button>`;
  }
}

function playFile(btn){
  const fp = btn.dataset.fp || '';
  const fn = btn.dataset.fn || fp.split('/').pop();
  if(SERVER_MODE){
    const a = document.createElement('a');
    a.href = '/serve/'+encodeURIComponent(fn);
    a.download = fn;
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    return;
  }
  const video = document.getElementById('sInlineVideo');
  const dov   = document.getElementById('sDoneOverlay');
  const pb    = document.getElementById('sPlayBtn');
  const pauseIcon = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>';
  const playIcon  = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><polygon points="5,3 19,12 5,21"/></svg>';
  // Toggle play/pause if video already loaded
  if(video.style.display !== 'none'){
    video.paused ? video.play().catch(()=>{}) : video.pause();
    return;
  }
  // First play — load the video
  video.src = '/stream_local?path='+encodeURIComponent(fp);
  video.style.display = 'block';
  dov.classList.add('active','video-playing');
  video.onplay  = ()=>{ dov.classList.add('video-playing');    pb.innerHTML = pauseIcon+' Pause'; };
  video.onpause = ()=>{ dov.classList.remove('video-playing'); pb.innerHTML = playIcon +' Play';  };
  video.onended = ()=>{ dov.classList.remove('video-playing'); pb.innerHTML = playIcon +' Play';  };
  video.load();
  video.play().catch(()=>{});
}
function playFilePath(fp, itemId){
  if(!fp) return;
  const fn = fp.split('/').pop();
  if(SERVER_MODE){
    const a = document.createElement('a');
    a.href = '/serve/'+encodeURIComponent(fn);
    a.download = fn;
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    return;
  }
  const video = itemId ? document.getElementById('pv-'+itemId) : null;
  if(!video) return;

  // Toggle play/pause if this video is already showing
  if(video.style.display !== 'none'){
    video.paused ? video.play().catch(()=>{}) : video.pause();
    return;
  }

  // Pause every other playlist video and reset their buttons to "Play"
  document.querySelectorAll('[id^="pv-"]').forEach(v => {
    if(v.id !== 'pv-'+itemId){
      v.pause();
      v.style.display = 'none';
      const oid = v.id.slice(3);
      const od = document.getElementById('done-'+oid);
      if(od) od.classList.add('active');
      const ob = document.querySelector('#stat-'+oid+' .mini-play');
      if(ob) ob.textContent = 'Play';
    }
  });

  // First play — load the video
  video.src = '/stream_local?path='+encodeURIComponent(fp);
  video.style.display = 'block';
  const done = document.getElementById('done-'+itemId);
  if(done) done.classList.remove('active');

  // Live-query the button so it works even after statEl.innerHTML is re-set
  const btn = ()=> document.querySelector('#stat-'+itemId+' .mini-play');
  video.onplay  = ()=>{ const b=btn(); if(b) b.textContent='Pause'; };
  video.onpause = ()=>{ const b=btn(); if(b) b.textContent='Play';  };
  video.onended = ()=>{ const b=btn(); if(b) b.textContent='Play';  };

  video.load();
  video.play().catch(()=>{});
}
function openPlayer(src, title){
  const video = document.getElementById('playerVideo');
  document.getElementById('playerTitle').textContent = title || '';
  video.src = src;
  video.load();
  document.getElementById('playerModal').classList.add('open');
  video.play().catch(()=>{});
}
function closePlayer(){
  const video = document.getElementById('playerVideo');
  video.pause();
  video.src = '';
  document.getElementById('playerModal').classList.remove('open');
}
document.getElementById('playerModal').addEventListener('click', e=>{
  if(e.target===document.getElementById('playerModal')) closePlayer();
});
document.addEventListener('keydown', e=>{ if(e.key==='Escape') closePlayer(); });

// ── Folder Picker ──
async function openFolderPicker(){
  if(SERVER_MODE) return;
  document.getElementById('fpModal').classList.add('open');
  await loadDir(savePath);
}
function closeFolderPicker(){
  document.getElementById('fpModal').classList.remove('open');
}
function confirmFolder(){
  savePath = fpPath;
  document.getElementById('folderPath').textContent = savePath;
  fetch('/save_dir',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dir:savePath})});
  closeFolderPicker();
}
async function loadDir(path){
  const r = await fetch('/browse?path='+encodeURIComponent(path));
  const d = await r.json();
  fpPath = d.path;
  // breadcrumbs
  const crumb = document.getElementById('fpCrumb');
  crumb.innerHTML = d.breadcrumbs.map((b,i)=>
    `<span class="crumb-part" onclick='loadDir(${JSON.stringify(b.path)})'>${esc(b.name)}</span>${i<d.breadcrumbs.length-1?'<span class="crumb-sep">/</span>':''}`
  ).join('');
  // list
  const list = document.getElementById('fpList');
  if(!d.items.length){
    list.innerHTML='<div class="fp-empty">No subfolders here</div>';
  } else {
    list.innerHTML = d.items.map(name=>`
      <div class="fp-folder" onclick='loadDir(${JSON.stringify(d.path+'/'+name)})'>
        <svg width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24">
          <path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2z"/>
        </svg>
        <span>${esc(name)}</span>
      </div>`).join('');
  }
  document.getElementById('fpCur').textContent = d.path;
}

// Close modal on backdrop click
document.getElementById('fpModal').addEventListener('click',e=>{
  if(e.target===document.getElementById('fpModal')) closeFolderPicker();
});

// Back to top
window.addEventListener('scroll',()=>{
  document.getElementById('backTop').classList.toggle('show', window.scrollY > 300);
});
</script>
</body>
</html>"""


@app.route("/")
@require_auth
def index():
    if SERVER_MODE:
        last = os.path.abspath(DOWNLOAD_DIR)
    else:
        s = load_settings()
        last = s.get("last_dir", str(Path.home() / "Downloads"))
    return render_template_string(HTML, last_dir=last, server_mode=SERVER_MODE)


@app.route("/info", methods=["POST"])
@require_auth
def info():
    url = request.get_json().get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL"}), 400

    invalid = _validate_url(url)
    if invalid:
        return jsonify({"error": invalid}), 400

    flat_opts = {
        "quiet": True,
        "no_warnings": False,
        "extract_flat": True,       # fast mode — good for playlists
        "skip_download": True,
        "socket_timeout": 15,
        "ignoreerrors": False,
        "lazy_playlist": False,
        **_cookie_opts(),
        **_runtime_opts(),
    }
    full_opts = {
        "quiet": True,
        "no_warnings": False,
        "skip_download": True,
        "socket_timeout": 30,
        "ignoreerrors": False,
        "extractor_retries": 1,
        **_cookie_opts(),
        **_runtime_opts(),
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        },
    }

    try:
        try:
            data = _extract(url, flat_opts)
        except yt_dlp.utils.DownloadError as exc:
            if _rate_limited(exc) or _temporary(exc) or re.search(r"\b403\b|forbidden", str(exc), re.I):
                raise
            data = None

        # Some extractors (bilibili.tv, etc.) return incomplete data under extract_flat.
        # Detect this and retry with a full extraction.
        needs_full = (
            data is None
            or data.get("_type") == "url"
            or (not data.get("entries") and not data.get("title") and not data.get("id"))
        )
        if needs_full:
            data = _extract(url, full_opts)

        if data is None:
            return jsonify({"error": "Could not fetch video info"}), 400

        if data.get("_type") == "playlist" or "entries" in data:
            entries = []
            for e in (data.get("entries") or []):
                if not e:
                    continue
                vid_id = e.get("id", "")
                thumb = (e.get("thumbnail")
                         or (f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg" if vid_id else ""))
                entries.append({
                    "id": str(uuid.uuid4()),
                    "url": e.get("webpage_url") or e.get("url") or url,
                    "title": e.get("title", "Unknown"),
                    "duration": e.get("duration"),
                    "thumbnail": thumb,
                })
            return jsonify({
                "type": "playlist",
                "title": data.get("title", "Playlist"),
                "count": len(entries),
                "entries": entries,
            })
        else:
            thumbs = sorted(
                [t for t in (data.get("thumbnails") or []) if t.get("url")],
                key=lambda t: (t.get("width", 0) or 0) * (t.get("height", 0) or 0),
                reverse=True,
            )
            thumb = thumbs[0]["url"] if thumbs else data.get("thumbnail", "")
            return jsonify({
                "type": "video",
                "id": str(uuid.uuid4()),
                "url": url,
                "title": data.get("title", "Unknown"),
                "uploader": data.get("uploader", ""),
                "duration": data.get("duration", 0),
                "thumbnail": thumb,
            })

    except Exception as e:
        clean = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
        app.logger.warning("Extraction failed: %s", clean)
        return jsonify({"error": _friendly_error(clean)}), 400


@app.route("/download", methods=["POST"])
@require_auth
def download():
    data = request.get_json()
    entries  = data.get("entries", [])
    quality  = data.get("quality", "best")
    out_fmt  = data.get("out_fmt", "mp4")
    savedir  = os.path.abspath(DOWNLOAD_DIR) if SERVER_MODE else data.get("savedir", str(Path.home() / "Downloads"))

    if not entries:
        return jsonify({"error": "No entries"}), 400

    if not _try_start_download():
        return jsonify({"error": "A download is already in progress"}), 409

    os.makedirs(savedir, exist_ok=True)
    s = load_settings()
    s["last_dir"] = savedir
    save_settings(s)
    _cancel.clear()

    def run():
        is_audio = quality == "audio" or out_fmt == "mp3"
        fmt_str  = build_fmt(quality, out_fmt)
        container = "mp3" if is_audio else out_fmt

        for entry in entries:
            if _cancel.is_set():
                _set_entry(entry["id"], status="cancelled")
                continue

            dl_id = entry["id"]
            _set_entry(dl_id, status="downloading", title=entry.get("title", ""),
                       pct=0, speed="Connecting…", eta="")

            # Tracks the final filepath after all postprocessing
            final_file = [None]
            samples = {}

            def make_dl_hook(did):
                def hook(d):
                    if _cancel.is_set():
                        raise yt_dlp.utils.DownloadError("Cancelled")
                    st = d.get("status")
                    if st == "downloading":
                        dl   = d.get("downloaded_bytes", 0)
                        tot  = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                        now = time.monotonic()
                        key = d.get("filename", "")
                        previous = samples.get(key)
                        spd = d.get("speed") or 0
                        if not spd and previous and now > previous[0]:
                            spd = max(0, (dl - previous[1]) / (now - previous[0]))
                        samples[key] = (now, dl)
                        eta  = d.get("eta") or 0
                        pct  = round(dl / tot * 100, 1) if tot else 0
                        spd_s = (f"{spd/1024/1024:.1f} MB/s" if spd >= 1024*1024
                                 else f"{spd/1024:.0f} KB/s") if spd else "Calculating speed…"
                        _set_entry(did, status="downloading", pct=min(99, pct), speed=spd_s,
                                   size=f"{dl/1048576:.1f} MB" + (f" / {tot/1048576:.1f} MB" if tot else ""),
                                   eta=f"{eta}s" if eta else "")
                    elif st == "finished":
                        _set_entry(did, status="downloading", pct=99, speed="Processing…",
                                   eta="")
                return hook

            def make_pp_hook(did):
                # Called after each postprocessor finishes — gives us the real final path
                def hook(d):
                    if d.get("status") == "finished":
                        info = d.get("info_dict", {})
                        fp = (info.get("filepath")
                              or info.get("filename")
                              or info.get("_filename"))
                        if fp and os.path.isfile(fp):
                            final_file[0] = fp
                return hook

            custom_name = entry.get("custom_name", "").strip()
            if custom_name:
                safe_name = re.sub(r'[<>:"/\\|?*\n\r\t]', '_', custom_name).strip()
                outtmpl = os.path.join(savedir, f"{safe_name}.%(ext)s")
            else:
                outtmpl = os.path.join(savedir, "%(title)s.%(ext)s")

            ydl_opts = {
                "format": fmt_str,
                "outtmpl": outtmpl,
                "merge_output_format": container,
                "noplaylist": True,
                "progress_hooks": [make_dl_hook(dl_id)],
                "postprocessor_hooks": [make_pp_hook(dl_id)],
                "quiet": True,
                "concurrent_fragment_downloads": max(1, min(8, int(os.getenv("FRAGMENT_CONNECTIONS", "4")))),
                "continuedl": True,
                "skip_unavailable_fragments": False,
                "retries": 2,
                "fragment_retries": 3,
                "extractor_retries": 1,
                "file_access_retries": 5,
                "retry_sleep_functions": {"http": lambda n: min(2 ** n, 10)},
                "socket_timeout": 60,
                "buffersize": 1024 * 64,
                **_cookie_opts(),
                **_runtime_opts(),
                "http_headers": {
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Accept-Language": "en-US,en;q=0.9",
                },
            }

            if is_audio:
                ydl_opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }]
            else:
                ydl_opts["postprocessors"] = [{
                    "key": "FFmpegVideoRemuxer",
                    "preferedformat": out_fmt,
                }]

            _video_exts = {'.mp4', '.webm', '.mkv', '.mp3', '.m4a', '.ogg', '.mov', '.avi'}
            try:
                pre_files = {f for f in os.listdir(savedir)
                             if os.path.splitext(f)[1].lower() in _video_exts}
            except OSError:
                pre_files = set()

            try:
                def operation():
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        return ydl.download([entry["url"]])
                _with_recovery(operation, lambda seconds: _set_entry(dl_id, speed=f"Retrying in {seconds}s", eta=""), _cancel)

                # Fallback: if postprocessor hook didn't capture the path, find the newest new file
                if not final_file[0]:
                    try:
                        new_files = [os.path.join(savedir, f) for f in os.listdir(savedir)
                                     if os.path.splitext(f)[1].lower() in _video_exts
                                     and f not in pre_files
                                     and os.path.isfile(os.path.join(savedir, f))]
                        if new_files:
                            final_file[0] = max(new_files, key=os.path.getmtime)
                    except OSError:
                        pass

                if not _cancel.is_set():
                    fp = final_file[0] or ""
                    if not fp or not os.path.isfile(fp):
                        raise RuntimeError("Download finished without a verified output file")
                    _set_entry(dl_id, status="done", pct=100, filepath=fp)
                else:
                    _set_entry(dl_id, status="cancelled")

            except yt_dlp.utils.DownloadError as e:
                if _cancel.is_set():
                    _set_entry(dl_id, status="cancelled")
                    continue
                clean = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
                app.logger.warning("Download failed: %s", clean)
                _set_entry(dl_id, status="error", msg=_friendly_error(clean))
            except Exception as e:
                _set_entry(dl_id, status="error", msg=str(e)[:300])


    def guarded_run():
        try:
            run()
        finally:
            _mark_all_done()
    threading.Thread(target=guarded_run, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/diagnostics")
@require_auth
def diagnostics():
    import shutil
    from yt_dlp.version import __version__
    from importlib.metadata import version, PackageNotFoundError
    try:
        ejs = version("yt-dlp-ejs")
    except PackageNotFoundError:
        ejs = None
    return jsonify({"release": "V4", "yt_dlp": __version__, "node": bool(shutil.which("node")),
                    "deno": _runtime_version("deno"), "node_version": _runtime_version("node"),
                    "ejs_version": ejs, "configured_runtimes": list(_runtime_opts()["js_runtimes"]),
                    "ffmpeg": bool(shutil.which("ffmpeg")), "server_mode": SERVER_MODE,
                    "cooldown_seconds": max(0, int(_cooldown_until-time.monotonic()))})

@app.route("/progress")
@require_auth
def progress():
    with _progress_lock:
        response = jsonify(_progress_state)
        response.headers["Cache-Control"] = "no-store"
        return response


@app.route("/cancel", methods=["POST"])
@require_auth
def cancel():
    _cancel.set()
    return jsonify({"ok": True})


@app.route("/play", methods=["POST"])
@require_auth
def play():
    fp = request.get_json().get("filepath", "")
    if not SERVER_MODE and os.path.isfile(fp):
        os.system(f'open "{fp}"')
    return jsonify({"ok": True})


@app.route("/serve/<path:filename>")
@require_auth
def serve(filename):
    safe = os.path.abspath(os.path.join(DOWNLOAD_DIR, os.path.basename(filename)))
    if not safe.startswith(os.path.abspath(DOWNLOAD_DIR)):
        return jsonify({"error": "Forbidden"}), 403
    if not os.path.isfile(safe):
        return jsonify({"error": "Not found"}), 404
    return send_file(safe, as_attachment=True,
                     download_name=os.path.basename(safe))


@app.route("/stream/<path:filename>")
@require_auth
def stream_server(filename):
    """Stream video for in-browser playback (server mode)."""
    safe = os.path.abspath(os.path.join(DOWNLOAD_DIR, os.path.basename(filename)))
    if not safe.startswith(os.path.abspath(DOWNLOAD_DIR)):
        return jsonify({"error": "Forbidden"}), 403
    if not os.path.isfile(safe):
        return jsonify({"error": "Not found"}), 404
    return send_file(safe, conditional=True)


@app.route("/stream_local")
def stream_local():
    """Stream video for in-browser playback (local mode only)."""
    if SERVER_MODE:
        return jsonify({"error": "Not available in server mode"}), 403
    import mimetypes
    fp = request.args.get("path", "")
    if not fp or not os.path.isfile(fp):
        return jsonify({"error": "Not found"}), 404
    mime = mimetypes.guess_type(fp)[0] or "video/mp4"
    return send_file(fp, mimetype=mime, conditional=True)


@app.route("/preview_stream")
@require_auth
def preview_stream():
    """Pipe yt-dlp stdout to the browser for in-app preview (no download saved)."""
    import subprocess, sys
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL"}), 400

    def generate():
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "-o", "-",
            "-f", "18/best[height<=480][vcodec!=none][acodec!=none]/best[height<=480]/best",
            "--no-playlist", "-q", "--no-warnings",
        ]
        for runtime, config in _runtime_opts()["js_runtimes"].items():
            cmd += ["--js-runtimes", runtime + ":" + config["path"]]
        if COOKIE_FILE and os.path.isfile(COOKIE_FILE):
            cmd += ["--cookies", COOKIE_FILE]
        cmd.append(url)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try: proc.kill()
            except: pass

    return Response(
        generate(),
        mimetype="video/mp4",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/save_dir", methods=["POST"])
@require_auth
def save_dir():
    if SERVER_MODE:
        return jsonify({"ok": True})
    d = request.get_json().get("dir", "")
    if d:
        s = load_settings()
        s["last_dir"] = d
        save_settings(s)
    return jsonify({"ok": True})


@app.route("/browse")
@require_auth
def browse():
    path = request.args.get("path", str(Path.home()))
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        path = str(Path.home())

    try:
        items = sorted(
            d for d in os.listdir(path)
            if os.path.isdir(os.path.join(path, d)) and not d.startswith(".")
        )
    except PermissionError:
        items = []

    parts = Path(path).parts
    crumbs = [{"name": p if p != "/" else "Root",
               "path": str(Path(*parts[:i+1]))} for i, p in enumerate(parts)]

    return jsonify({"path": path, "items": items, "breadcrumbs": crumbs})


if __name__ == "__main__":
    port = int(os.getenv("PORT", 7891))
    host = "0.0.0.0" if SERVER_MODE else "127.0.0.1"
    url  = f"http://127.0.0.1:{port}"
    if not SERVER_MODE:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    print(f"\n  VideoGet  →  {url}\n  Ctrl+C to quit.\n")
    app.run(host=host, port=port, debug=False, threaded=True)
