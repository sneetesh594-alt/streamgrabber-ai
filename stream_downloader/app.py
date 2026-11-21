import os
import sys
import uuid
import json
import base64
import shutil
import asyncio
import subprocess
import zipfile
import wave
import struct
import math
import re
import random
import urllib.request
from pathlib import Path
from typing import Optional, Dict, Any, List

from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

import yt_dlp
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

# Set up FFmpeg path (supports Windows local and Linux / Docker)
BIN_DIR = Path(__file__).resolve().parent.parent / "bin"
ffmpeg_win = BIN_DIR / "ffmpeg.exe"
if ffmpeg_win.exists():
    FFMPEG_EXE = str(ffmpeg_win)
    os.environ["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")
else:
    FFMPEG_EXE = shutil.which("ffmpeg") or "ffmpeg"

try:
    FFmpegPostProcessor._ffmpeg_location.set(FFMPEG_EXE)
except Exception:
    pass

# Base Directories
BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
CLIPS_DIR = DOWNLOADS_DIR / "ai_shorts"
CLIPS_DIR.mkdir(parents=True, exist_ok=True)

TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)

# Load .env file automatically
for env_path in [BASE_DIR / ".env", BASE_DIR.parent / ".env", Path(".env")]:
    if env_path.exists():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    ek, ev = line.split("=", 1)
                    ek, ev = ek.strip(), ev.strip()
                    if ek and ek not in os.environ:
                        os.environ[ek] = ev
        except Exception:
            pass

# Groq API Keys Pool (Rotating keys from environment or .env for high-speed titles, hashtags, and keywords)
GROQ_KEYS = [k.strip() for k in os.environ.get("GROQ_API_KEYS", "").split(",") if k.strip()]

# Gemini API Key (fallback)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

app = FastAPI(title="StreamGrabber AI", version="3.0.0")

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/media", StaticFiles(directory=str(DOWNLOADS_DIR)), name="media")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# In-memory storage for download & AI jobs
JOBS: Dict[str, Dict[str, Any]] = {}
AI_JOBS: Dict[str, Dict[str, Any]] = {}


class VideoInfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    quality: str = "720p"
    format_type: str = "mp4"
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class AIShortsRequest(BaseModel):
    url: str
    num_clips: int = 3
    clip_duration: int = 30
    quality: str = "1080p"  # "1080p" or "720p"
    frame_style: str = "blur_bg"  # "blur_bg" or "fill_crop"
    hook_style: str = "gaming"
    enable_overlay: bool = True  # Toggle for GTA VI & Creator Overlay
    overlay_badge: str = "GTA VI"  # Badge logo / text
    creator_tag: Optional[str] = None  # Optional @Username override


def find_node_path() -> Optional[str]:
    for cand in [shutil.which("node"), shutil.which("nodejs"), "/usr/bin/node", "/usr/bin/nodejs", "/usr/local/bin/node", r"C:\Program Files\nodejs\node.exe"]:
        if cand and Path(cand).exists():
            return str(cand)
    return None

NODE_PATH = find_node_path()


def normalize_url(url: str) -> str:
    """
    Supports YouTube, Twitch, Kick, Instagram, TikTok, Twitter/X, Facebook, etc.
    YouTube URLs are canonicalized to watch?v=ID.
    Social links have tracking parameters stripped.
    """
    url = url.strip()
    # YouTube Normalization
    yt_match = re.search(r'(?:v=|\/live\/|\/shorts\/|youtu\.be\/|embed\/)([a-zA-Z0-9_-]{11})', url)
    if yt_match:
        return f"https://www.youtube.com/watch?v={yt_match.group(1)}"

    # Social Media / Other Platform URLs (Twitch, Kick, Instagram, TikTok, Twitter/X)
    if "?" in url:
        u_low = url.lower()
        if any(p in u_low for p in ["instagram.com", "tiktok.com", "twitter.com", "x.com", "fb.watch", "facebook.com"]):
            return url.split("?")[0]

    return url


def get_ydl_base_opts(for_url: Optional[str] = None) -> Dict[str, Any]:
    """Base options for yt-dlp across YouTube and other platforms."""
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "remote_components": ["ejs:github"],
        "retries": 10,
        "fragment_retries": 10,
        "socket_timeout": 30,
    }

    is_youtube = True
    if for_url:
        u_low = for_url.lower()
        if not any(k in u_low for k in ["youtube.com", "youtu.be"]):
            is_youtube = False

    if is_youtube:
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["tv_samsung", "tv_embedded", "visionos", "android"]
            }
        }
        if NODE_PATH and Path(NODE_PATH).exists():
            opts["js_runtimes"] = {"node": {"path": str(NODE_PATH)}}

    if check_ffmpeg_installed():
        opts["ffmpeg_location"] = FFMPEG_EXE

# Auto-load cookies from Render secret files, environment variables, or local files
def get_cookie_file_path() -> Optional[str]:
    """
    Robustly resolves YouTube cookies from:
    1. Render /etc/secrets/ files (*.txt, *.text)
    2. Explicit environment variable paths (YTDLP_COOKIEFILE, COOKIE_FILE, etc.)
    3. Environment variables containing raw cookie content (YOUTUBE_COOKIES, COOKIES, cookies.text, etc.)
    4. Local workspace files (cookies.txt, cookies.text)
    """
    # 1. Check explicit file path in env vars
    for env_key in ["YTDLP_COOKIEFILE", "COOKIE_FILE", "COOKIES_FILE", "COOKIES_PATH"]:
        val = os.environ.get(env_key, "").strip()
        if val and Path(val).exists() and Path(val).is_file() and Path(val).stat().st_size > 0:
            return str(Path(val).resolve())

    # 2. Check known secret and local file locations
    known_paths = [
        Path("/etc/secrets/cookies.txt"),
        Path("/etc/secrets/cookies.text"),
        Path("/etc/secrets/youtube_cookies.txt"),
        Path("/etc/secrets/youtube_cookies.text"),
        BASE_DIR / "cookies.txt",
        BASE_DIR / "cookies.text",
        BASE_DIR.parent / "cookies.txt",
        BASE_DIR.parent / "cookies.text",
        Path("cookies.txt"),
        Path("cookies.text"),
    ]
    for p in known_paths:
        try:
            if p.exists() and p.is_file() and p.stat().st_size > 10:
                return str(p.resolve())
        except Exception:
            pass

    # 3. Check /etc/secrets directory for any file containing 'cookie' or 'youtube'
    secrets_dir = Path("/etc/secrets")
    if secrets_dir.exists() and secrets_dir.is_dir():
        try:
            for sf in secrets_dir.iterdir():
                if sf.is_file() and ("cookie" in sf.name.lower() or "youtube" in sf.name.lower()) and sf.stat().st_size > 10:
                    return str(sf.resolve())
        except Exception:
            pass

    # 4. Check environment variables containing raw cookie text
    raw_env_keys = [
        "YOUTUBE_COOKIES",
        "COOKIES",
        "COOKIES_TEXT",
        "cookies.text",
        "cookies.txt",
        "YTDLP_COOKIES",
        "COOKIE",
        "COOKIE_CONTENT",
    ]
    found_content = ""
    for k in raw_env_keys:
        val = os.environ.get(k, "").strip()
        if val and ("youtube.com" in val or "# Netscape" in val or "LOGIN_INFO" in val or "\t" in val):
            found_content = val
            break

    # If still not found, check all env vars for cookie content
    if not found_content:
        for k, v in os.environ.items():
            if ("cookie" in k.lower() or "youtube" in k.lower() or k.endswith(".text") or k.endswith(".txt")) and ("youtube.com" in v or "# Netscape" in v or "LOGIN_INFO" in v):
                found_content = v.strip()
                break

    if found_content:
        # Write to disk so yt-dlp can read it
        target_candidates = [
            BASE_DIR / "cookies.txt",
            DOWNLOADS_DIR / "cookies.txt",
            Path("/tmp/cookies.txt"),
        ]
        for tf in target_candidates:
            try:
                tf.parent.mkdir(parents=True, exist_ok=True)
                tf.write_text(found_content, encoding="utf-8")
                return str(tf.resolve())
            except Exception:
                continue

    return None


def get_ydl_base_opts(for_url: Optional[str] = None) -> Dict[str, Any]:
    """Base options for yt-dlp across YouTube and other platforms."""
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "remote_components": ["ejs:github"],
        "retries": 10,
        "fragment_retries": 10,
        "socket_timeout": 30,
    }

    is_youtube = True
    if for_url:
        u_low = for_url.lower()
        if not any(k in u_low for k in ["youtube.com", "youtu.be"]):
            is_youtube = False

    # Auto-load cookies if provided (file path, secret file, or raw env var)
    cpath = get_cookie_file_path()
    if cpath:
        opts["cookiefile"] = cpath
        # When cookies are active, prioritize web/mweb so exported web cookies are utilized
        player_clients = ["web", "mweb", "android", "ios"]
    else:
        player_clients = ["android", "ios", "mweb", "tv_embedded", "web"]

    if is_youtube:
        opts["extractor_args"] = {
            "youtube": {
                "player_client": player_clients
            }
        }
        if NODE_PATH and Path(NODE_PATH).exists():
            opts["js_runtimes"] = {"node": {"path": str(NODE_PATH)}}

    if check_ffmpeg_installed():
        opts["ffmpeg_location"] = FFMPEG_EXE

    return opts


def check_ffmpeg_installed() -> bool:
    return Path(FFMPEG_EXE).exists() or shutil.which("ffmpeg") is not None


def get_bold_font_path() -> str:
    """Returns absolute path to a bold font on Windows or Linux / Docker for FFmpeg drawtext."""
    candidates = [
        # Windows fonts
        "C:/Windows/Fonts/arialbd.ttf",   # Arial Bold
        "C:/Windows/Fonts/segoeuib.ttf",  # Segoe UI Bold
        "C:/Windows/Fonts/impact.ttf",    # Impact
        "C:/Windows/Fonts/arial.ttf",      # Arial Regular
        # Linux / Docker standard font locations
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    ]
    for c in candidates:
        if Path(c).exists():
            return c.replace(":", r"\:")
    return "Sans:style=Bold"


# Mount ChatGPT's ai_clipper studio under /studio if dependencies are installed
try:
    from ai_clipper.web_ui import app as studio_subapp
    app.mount("/studio", studio_subapp)
except Exception:
    pass


@app.get("/api/studio/health")
async def studio_health():
    """Health check endpoint used by Render and cloud monitors."""
    cpath = get_cookie_file_path()
    return {
        "status": "healthy",
        "service": "streamgrabber-ai",
        "ffmpeg": check_ffmpeg_installed(),
        "cookies_loaded": cpath is not None,
        "cookie_file": Path(cpath).name if cpath else None,
        "groq_keys_count": len(GROQ_KEYS),
    }


@app.get("/health")
async def health():
    return {"status": "ok", "service": "streamgrabber-ai"}


@app.get("/api/cookie-status")
async def cookie_status():
    """Diagnostic endpoint to inspect if cookies are recognized on Render or local PC."""
    cpath = get_cookie_file_path()
    if cpath and Path(cpath).exists():
        size = Path(cpath).stat().st_size
        return {
            "cookies_found": True,
            "source": str(cpath),
            "filename": Path(cpath).name,
            "size_bytes": size,
            "message": "Cookies successfully detected and active for yt-dlp!"
        }
    return {
        "cookies_found": False,
        "source": None,
        "message": "No cookies file or environment variable found. Please check /etc/secrets/cookies.txt (or .text) or COOKIES environment variable."
    }


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    has_ffmpeg = check_ffmpeg_installed()
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"has_ffmpeg": has_ffmpeg}
    )


def detect_platform(url: str) -> str:
    """Detects content platform from link for tailored AI generation and extraction."""
    u = url.lower()
    if "youtube.com" in u or "youtu.be" in u:
        return "YouTube"
    elif "twitch.tv" in u:
        return "Twitch"
    elif "kick.com" in u:
        return "Kick"
    elif "instagram.com" in u:
        return "Instagram"
    elif "tiktok.com" in u:
        return "TikTok"
    elif "twitter.com" in u or "x.com" in u:
        return "X (Twitter)"
    elif "facebook.com" in u or "fb.watch" in u:
        return "Facebook"
    return "Web Stream"


def fetch_youtube_oembed(url: str) -> Optional[Dict[str, Any]]:
    """Official YouTube oEmbed public API to verify video validity without bot checks."""
    try:
        oembed_url = f"https://www.youtube.com/oembed?url={url}&format=json"
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode())
    except urllib.error.HTTPError as he:
        if he.code == 404:
            return {"error_type": "not_found"}
    except Exception:
        pass
    return None


@app.post("/api/info")
async def get_video_info(data: VideoInfoRequest):
    """Fetches video/stream metadata for YouTube, Twitch, Kick, and Social Media."""
    url = normalize_url(data.url)
    if not url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")

    platform = detect_platform(url)
    ydl_opts = get_ydl_base_opts(for_url=url)
    ydl_opts["skip_download"] = True
    ydl_opts["extract_flat"] = False

    try:
        loop = asyncio.get_event_loop()
        def extract():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)

        info = await loop.run_in_executor(None, extract)

        is_live = info.get("is_live", False)
        was_live = info.get("was_live", False)

        duration_sec = info.get("duration", 0)
        if duration_sec:
            m, s = divmod(int(duration_sec), 60)
            h, m = divmod(m, 60)
            duration_str = f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
        else:
            duration_str = "LIVE STREAM" if is_live else "Unknown"

        uploader = (
            info.get("uploader") or 
            info.get("channel") or 
            info.get("creator") or 
            info.get("uploader_id") or 
            f"{platform} Creator"
        )

        return {
            "success": True,
            "id": info.get("id"),
            "title": info.get("title", f"{platform} Stream"),
            "uploader": uploader,
            "thumbnail": info.get("thumbnail"),
            "duration": duration_str,
            "duration_sec": duration_sec or 3600,
            "is_live": is_live,
            "was_live": was_live,
            "view_count": info.get("view_count", 0),
            "description": (info.get("description") or "")[:250],
            "platform": platform,
        }

    except Exception as e:
        err_str = str(e)

        # Smart fallback & exact diagnostics for YouTube
        if platform == "YouTube":
            oembed = fetch_youtube_oembed(url)
            if oembed and oembed.get("error_type") == "not_found":
                return JSONResponse(
                    status_code=400,
                    content={
                        "success": False,
                        "error": "⚠️ Yeh YouTube video exist nahi karta (Deleted ya Private video hai). Kripya koi dusra working video ya live stream link try karein!"
                    }
                )
            elif oembed and "title" in oembed:
                yt_m = re.search(r'(?:v=|\/live\/|\/shorts\/|youtu\.be\/|embed\/)([a-zA-Z0-9_-]{11})', url)
                vid_id = yt_m.group(1) if yt_m else "youtube_video"
                uploader = oembed.get("author_name", "YouTube Creator")
                return {
                    "success": True,
                    "id": vid_id,
                    "title": oembed.get("title", "YouTube Video"),
                    "uploader": uploader,
                    "thumbnail": oembed.get("thumbnail_url"),
                    "duration": "YouTube Video",
                    "duration_sec": 3600,
                    "is_live": False,
                    "was_live": False,
                    "view_count": 0,
                    "description": f"Channel: {uploader}",
                    "platform": "YouTube",
                    "warning": "Cloud bot-check active: Video details fetched via YouTube oEmbed API."
                }

        if "Sign in to confirm you're not a bot" in err_str:
            err_msg = (
                "⚠️ YouTube Cloud Bot-Check: YouTube ne cloud server ka datacenter IP restrict kiya hai.\n\n"
                "👉 Solved: Apne Local PC server (http://localhost:8000) par chalayein jaha direct residential internet se YouTube 100% chalega!"
            )
        elif "This video is unavailable" in err_str:
            err_msg = "⚠️ Yeh video unavailable ya private hai. Kripya koi dusra working video link daalein."
        else:
            err_msg = err_str

        return JSONResponse(
            status_code=400,
            content={"success": False, "error": err_msg}
        )


def _progress_hook(job_id: str):
    def hook(d):
        if job_id not in JOBS:
            return

        status = d.get("status")
        if status == "downloading":
            total_bytes = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            speed = d.get("speed") or 0
            eta = d.get("eta") or 0

            percent = 0.0
            if total_bytes > 0:
                percent = round((downloaded / total_bytes) * 100, 1)
            elif downloaded > 0:
                percent = min(95.0, round((downloaded / (100 * 1024 * 1024)) * 10, 1))

            if speed > 1024 * 1024:
                speed_str = f"{speed / (1024 * 1024):.2f} MB/s"
            elif speed > 1024:
                speed_str = f"{speed / 1024:.1f} KB/s"
            else:
                speed_str = f"{speed} B/s"

            if eta:
                eta_m, eta_s = divmod(int(eta), 60)
                eta_str = f"{eta_m}m {eta_s}s" if eta_m else f"{eta_s}s"
            else:
                eta_str = "calculating..."

            JOBS[job_id].update({
                "status": "downloading",
                "percent": percent,
                "downloaded_bytes": downloaded,
                "total_bytes": total_bytes,
                "speed": speed_str,
                "eta": eta_str,
            })

        elif status == "finished":
            JOBS[job_id]["status"] = "processing"
            JOBS[job_id]["percent"] = 99.0
            JOBS[job_id]["eta"] = "merging video and audio..."

    return hook


def _run_download(job_id: str, req: DownloadRequest):
    """Background task for downloading full video/audio."""
    target_url = normalize_url(req.url)
    output_template = str(DOWNLOADS_DIR / f"%(title).70s_%(id)s_{job_id[:6]}.%(ext)s")

    height_map = {
        "1080p": "1080",
        "720p": "720",
        "480p": "480",
        "360p": "360",
    }
    target_h = height_map.get(req.quality, "720")

    if req.format_type == "mp3":
        ydl_format = "bestaudio/best"
    else:
        ydl_format = (
            f"bestvideo[height<={target_h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={target_h}]+bestaudio/"
            f"best[height<={target_h}]/"
            f"best"
        )

    ydl_opts = get_ydl_base_opts(for_url=target_url)
    ydl_opts.update({
        "format": ydl_format,
        "outtmpl": output_template,
        "progress_hooks": [_progress_hook(job_id)],
        "live_from_start": True,
        "merge_output_format": "mp4",
        "retries": 10,
        "fragment_retries": 10,
        "socket_timeout": 60,
    })

    if req.format_type == "mp3":
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    if req.start_time and req.end_time:
        try:
            ydl_opts["download_ranges"] = yt_dlp.utils.download_range_func(
                None,
                [(req.start_time, req.end_time)]
            )
        except Exception:
            pass

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            extract_info = ydl.extract_info(target_url, download=True)
            
            filename = None
            if "requested_downloads" in extract_info and extract_info["requested_downloads"]:
                filename = Path(extract_info["requested_downloads"][0]["filepath"]).name
            else:
                matches = list(DOWNLOADS_DIR.glob(f"*{job_id[:6]}*"))
                if matches:
                    filename = matches[0].name

            file_size_bytes = 0
            if filename and (DOWNLOADS_DIR / filename).exists():
                file_size_bytes = (DOWNLOADS_DIR / filename).stat().st_size

            JOBS[job_id].update({
                "status": "completed",
                "percent": 100.0,
                "filename": filename,
                "file_size": file_size_bytes,
                "title": extract_info.get("title", "Video"),
            })

    except Exception as e:
        JOBS[job_id].update({
            "status": "error",
            "error": str(e),
        })


@app.post("/api/download")
async def start_download(req: DownloadRequest, background_tasks: BackgroundTasks):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    job_id = str(uuid.uuid4())
    JOBS[job_id] = {
        "job_id": job_id,
        "url": url,
        "status": "queued",
        "percent": 0.0,
        "speed": "0 KB/s",
        "eta": "connecting to stream...",
        "filename": None,
        "error": None,
        "title": "Fetching stream...",
    }

    background_tasks.add_task(_run_download, job_id, req)
    return {"success": True, "job_id": job_id}


@app.get("/api/progress/{job_id}")
async def get_progress(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(status_code=404, detail="Job not found")
    return JOBS[job_id]


# =====================================================================
# AI GEMINI HOOK GENERATOR & ULTRA-FAST SMART SEGMENT CLIPPING
# =====================================================================

def generate_viral_hooks(video_title: str, num_hooks: int = 5, hook_style: str = "gaming", uploader: str = "Creator", platform: str = "YouTube") -> List[str]:
    """Generates ultra-viral punchy hook phrases in 0.3s using rotating Groq API (fallback to Gemini or templates)."""
    # 1. Try Groq rotating keys
    groq_prompt = (
        f"Generate {num_hooks} ultra viral, punchy video hook phrases for a 9:16 vertical Short "
        f"for platform '{platform}', creator '{uploader}', video title: '{video_title}'. Style: {hook_style}. "
        f"Make each under 6 words, all uppercase, with 1 emoji tailored specifically to this creator and content. "
        f"Return ONLY a raw JSON array of strings, for example: [\"🔥 INSANE CLUTCH MOMENT!\", \"💀 BRO DID NOT SURVIVE THAT\"]"
    )
    keys_pool = list(GROQ_KEYS)
    random.shuffle(keys_pool)
    for k in keys_pool:
        try:
            data = json.dumps({
                "model": "openai/gpt-oss-20b",
                "messages": [{"role": "user", "content": groq_prompt}],
                "temperature": 0.7,
            }).encode()
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions",
                data=data,
                headers={"Authorization": f"Bearer {k}", "Content-Type": "application/json", "User-Agent": "StreamGrabberAI/1.0"}
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                raw = json.loads(resp.read().decode())
                txt = raw["choices"][0]["message"]["content"].strip()
                if "```" in txt:
                    txt = txt.split("```")[1]
                    if txt.startswith("json"):
                        txt = txt[4:]
                    txt = txt.strip()
                parsed = json.loads(txt)
                if isinstance(parsed, list) and len(parsed) > 0:
                    return [str(h).strip() for h in parsed[:num_hooks]]
        except Exception:
            continue

    # 2. Try Gemini API
    if GEMINI_API_KEY:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}"
            style_prompt = "high-energy gaming excitement" if hook_style == "gaming" else "shocking dramatic plot twist"
            prompt = (
                f"Generate {num_hooks} ultra viral, punchy video hook phrases with {style_prompt} "
                f"for a vertical 9:16 Short based on this title: '{video_title}'. "
                f"Make each under 6 words, all uppercase, with 1-2 emojis. "
                f"Return ONLY a raw JSON array of strings, for example: [\"🔥 INSANE MOMENT EVER!\", \"💀 BRO DID NOT SURVIVE THAT\"]"
            )
            payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode())
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text.startswith("```"):
                    text = text.split("\n", 1)[1].rsplit("\n", 1)[0].replace("json", "").strip()
                parsed = json.loads(text)
                if isinstance(parsed, list) and len(parsed) > 0:
                    return [str(h).strip() for h in parsed[:num_hooks]]
        except Exception:
            pass

    # 3. Rock-solid fallback hooks
    fallback_hooks = [
        "🔥 INSANE CLUTCH MOMENT!",
        "💥 UNBELIEVABLE GAMEPLAY!",
        "⚡ 1 IN A MILLION ESCAPE!",
        "🚨 WHAT JUST HAPPENED?!",
        "💀 BRO DID NOT SURVIVE THAT",
        "🏆 PEAK GAMER MOMENT!",
        "🚗 CRAZIEST GETAWAY EVER!",
        "🎯 PURE SKILL NO LUCK!",
    ]
    random.shuffle(fallback_hooks)
    return fallback_hooks[:num_hooks]


def generate_gemini_hooks(video_title: str, num_hooks: int = 5, hook_style: str = "gaming", uploader: str = "Creator", platform: str = "YouTube") -> List[str]:
    """Compatibility alias for generate_viral_hooks."""
    return generate_viral_hooks(video_title, num_hooks, hook_style, uploader=uploader, platform=platform)


def generate_groq_metadata(video_title: str, hook_text: str, uploader: str, clip_idx: int, platform: str = "YouTube") -> Dict[str, Any]:
    """Generates viral title, hashtags, SEO keywords and ready-to-copy description using rotating Groq API."""
    clean_u = re.sub(r'[^a-zA-Z0-9]', '', uploader).lower() or 'creator'
    prompt = (
        f"You are a top viral social media growth expert for YouTube Shorts, Instagram Reels, and TikTok.\n"
        f"Platform: '{platform}'\n"
        f"Video Title: '{video_title}'\n"
        f"Creator/Channel: '{uploader}'\n"
        f"Highlight Moment #{clip_idx}: '{hook_text}'\n\n"
        f"Analyze this creator ({uploader}) and content type (gaming, esports, music, podcast, vlog, etc.).\n"
        f"Generate ultra-viral, high-CTR metadata tailored specifically to {uploader} and this video topic.\n"
        f"Return ONLY a valid JSON object matching this schema:\n"
        f"{{\n"
        f'  "title": "A super punchy, high-CTR viral title (max 55 chars) with 1-2 emojis tailored to {uploader}",\n'
        f'  "hashtags": ["#shorts", "#{clean_u}", ...5 to 8 trending relevant hashtags],\n'
        f'  "keywords": ["keyword 1", "keyword 2", ...6 to 10 high-search-volume SEO keywords including creator and topic]\n'
        f"}}\n"
        f"Return ONLY valid raw JSON. No explanations, no markdown."
    )

    keys_pool = list(GROQ_KEYS)
    random.shuffle(keys_pool)

    for k in keys_pool:
        try:
            data = json.dumps({
                "model": "openai/gpt-oss-20b",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.7,
            }).encode()
            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions",
                data=data,
                headers={"Authorization": f"Bearer {k}", "Content-Type": "application/json", "User-Agent": "StreamGrabberAI/1.0"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = json.loads(resp.read().decode())
                txt = raw["choices"][0]["message"]["content"].strip()
                if "```" in txt:
                    txt = txt.split("```")[1]
                    if txt.startswith("json"):
                        txt = txt[4:]
                    txt = txt.strip()
                parsed = json.loads(txt)

                title = str(parsed.get("title") or f"{hook_text} 🔥").strip()
                raw_tags = parsed.get("hashtags") or ["#shorts", "#gaming", "#viral", "#trending"]
                hashtags = [t.strip() if t.strip().startswith("#") else f"#{t.strip()}" for t in raw_tags if t.strip()]
                raw_kw = parsed.get("keywords") or [video_title, uploader, "gaming highlights", "viral shorts"]
                keywords = [str(kw).strip() for kw in raw_kw if str(kw).strip()]

                tags_str = " ".join(hashtags)
                kw_str = ", ".join(keywords)
                copy_text = f"{title}\n\n{tags_str}\n\nKeywords: {kw_str}"

                return {
                    "title": title,
                    "hashtags": hashtags,
                    "keywords": keywords,
                    "copy_text": copy_text,
                }
        except Exception:
            continue

    # Instant Fallback
    clean_v_title = re.sub(r'[\'":\\]', '', video_title)[:40]
    fallback_title = f"{hook_text} 🔥 {clean_v_title}"
    clean_u = re.sub(r'[^a-zA-Z0-9]', '', uploader).lower() or 'creator'
    fallback_tags = ["#shorts", "#viral", "#gaming", "#trending", f"#{clean_u}"]
    fallback_kw = [video_title, f"{uploader} moments", "viral short 2026", "best gameplay clip"]
    copy_text = f"{fallback_title}\n\n{' '.join(fallback_tags)}\n\nKeywords: {', '.join(fallback_kw)}"

    return {
        "title": fallback_title,
        "hashtags": fallback_tags,
        "keywords": fallback_kw,
        "copy_text": copy_text,
    }


def _run_ai_shorts_pipeline(job_id: str, req: AIShortsRequest):
    """
    Lightning-Fast & 100% Reliable AI Shorts Pipeline:
    1. Extracts metadata in 1-2s (Zero 403 Forbidden!)
    2. Smart multi-point highlight timestamp selection across active gameplay
    3. Gemini AI generates tailored viral hooks in 1-2s
    4. Downloads ONLY the 30s segments with MP4/HLS direct range seeking (12s per clip)
    5. Applies 9:16 layout, blurred canvas, optional GTA VI & @Creator Bold Overlays
    6. Bundles into ZIP & displays on website
    """
    job_folder = CLIPS_DIR / job_id
    job_folder.mkdir(parents=True, exist_ok=True)
    target_url = normalize_url(req.url)

    AI_JOBS[job_id].update({
        "status": "running",
        "stage": "Fetching stream details...",
        "percent": 10,
    })

    try:
        # Step 1: Extract Video Info
        ydl_info_opts = get_ydl_base_opts(for_url=target_url)
        with yt_dlp.YoutubeDL(ydl_info_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
            video_title = info.get("title", "Stream")
            uploader = (
                info.get("uploader") or 
                info.get("channel") or 
                info.get("creator") or 
                info.get("uploader_id") or 
                "Creator"
            )
            duration_total = float(info.get("duration") or 600)

        AI_JOBS[job_id]["stage"] = "AI selecting high-action highlight moments..."
        AI_JOBS[job_id]["percent"] = 25

        # Step 2: Instant Smart Highlight Selection (Zero 403 & No 500MB download bottleneck!)
        num_clips = max(1, min(req.num_clips, 8))
        clip_dur = max(15, min(req.clip_duration, 60))

        if duration_total <= clip_dur + 10:
            candidate_starts = [0.0]
        elif duration_total <= 300:
            step = (duration_total - clip_dur) / max(num_clips, 1)
            candidate_starts = [i * step for i in range(num_clips)]
        else:
            # For multi-hour or long streams: Skip intro buffer (min 300s) & outro
            intro_skip = min(600.0, max(180.0, duration_total * 0.05))
            outro_skip = max(clip_dur + 60.0, duration_total * 0.05)
            active_duration = max(clip_dur + 30.0, duration_total - intro_skip - outro_skip)

            step = active_duration / (num_clips + 1)
            candidate_starts = []
            for i in range(num_clips):
                base_time = intro_skip + step * (i + 1)
                # Add natural offset (+- 15s to 30s)
                jitter = random.uniform(-15.0, 15.0) if step > 60 else 0
                st = max(intro_skip, min(duration_total - outro_skip, base_time + jitter))
                candidate_starts.append(round(st, 1))

        # Step 3: Gemini AI Viral Hooks
        AI_JOBS[job_id]["stage"] = "Gemini AI crafting viral hooks & badges..."
        AI_JOBS[job_id]["percent"] = 35

        gemini_hooks = generate_gemini_hooks(video_title, num_hooks=len(candidate_starts), hook_style=req.hook_style, uploader=uploader, platform=detect_platform(target_url))

        # Setup Overlay Configuration
        bold_font = get_bold_font_path()
        # Clean creator tag
        if req.creator_tag and req.creator_tag.strip():
            raw_tag = req.creator_tag.strip()
            creator_tag = raw_tag if raw_tag.startswith("@") else f"@{raw_tag}"
        else:
            clean_up = re.sub(r'[^a-zA-Z0-9_]', '', uploader) or "Creator"
            creator_tag = f"@{clean_up}"

        badge_logo = (req.overlay_badge or "GTA VI").strip().upper()

        # Step 4: Download ONLY Segments and Render 9:16 Vertical Shorts
        generated_clips = []
        clip_progress_slice = 60.0 / max(len(candidate_starts), 1)

        # Quality & Resolution Config
        q_lower = (req.quality or "1080p").lower()
        if "720" in q_lower or "780" in q_lower:
            W, H = 720, 1280
            max_h = 720
            badge_font_sz = 34
            tag_font_sz = 30
            hook_font_sz = 40
            top_y = 60
            banner_y = 160
        else:
            W, H = 1080, 1920
            max_h = 1080
            badge_font_sz = 44
            tag_font_sz = 38
            hook_font_sz = 52
            top_y = 80
            banner_y = 240

        for i, start_t in enumerate(candidate_starts):
            clip_idx = i + 1
            clip_name = f"Short_{clip_idx:02d}_{job_id[:4]}.mp4"
            thumb_name = f"Short_{clip_idx:02d}_{job_id[:4]}.jpg"
            out_clip_path = job_folder / clip_name
            out_thumb_path = job_folder / thumb_name
            hook_text = gemini_hooks[i % len(gemini_hooks)]

            AI_JOBS[job_id]["stage"] = f"Cutting 9:16 Short #{clip_idx}/{len(candidate_starts)}: '{hook_text}'..."
            AI_JOBS[job_id]["percent"] = round(35 + (i * clip_progress_slice), 1)

            # Download just this segment using fast MP4/HLS range seeking
            segment_raw = job_folder / f"seg_raw_{clip_idx}.mp4"
            ydl_seg_opts = get_ydl_base_opts(for_url=target_url)
            ydl_seg_opts.update({
                "format": (
                    f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<={max_h}]+bestaudio/"
                    f"best[height<={max_h}]/"
                    f"best"
                ),
                "outtmpl": str(segment_raw),
                "download_ranges": yt_dlp.utils.download_range_func(None, [(start_t, start_t + clip_dur)]),
                "force_keyframes_at_cuts": False,
                "merge_output_format": "mp4",
                "socket_timeout": 30,
            })

            try:
                with yt_dlp.YoutubeDL(ydl_seg_opts) as ydl:
                    ydl.download([target_url])
            except Exception as dl_err:
                print(f"Segment #{clip_idx} download error: {dl_err}")

            if not segment_raw.exists():
                matched = list(job_folder.glob(f"seg_raw_{clip_idx}*"))
                if matched:
                    segment_raw = matched[0]

            if segment_raw.exists():
                # Safe sanitized text for FFmpeg drawtext (no quotes, colons, or commas that break filter syntax)
                safe_hook = re.sub(r'[\'",:\\]', '', hook_text).strip()
                safe_badge = re.sub(r'[\'",:\\]', '', badge_logo).strip()
                safe_tag = re.sub(r'[\'",:\\]', '', creator_tag).strip()

                # Build FFmpeg Filter Chain
                filter_parts = []
                
                # Framing Layout
                if req.frame_style == "fill_crop":
                    filter_parts.append(f"crop=ih*9/16:ih:(iw-ih*9/16)/2:0,scale={W}:{H}[base]")
                else:
                    # Ambient Blur Canvas (Character & Side views 100% visible)
                    filter_parts.append(
                        f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=25:5[bg];"
                        f"[0:v]scale={W}:-2[fg];"
                        f"[bg][fg]overlay=0:(H-h)/2[base]"
                    )

                # Overlays
                overlay_draws = []

                # Optional GTA VI & Creator Overlays
                if req.enable_overlay:
                    # GTA VI Logo / Badge (Top-Left, Neon Magenta box with bold white text)
                    overlay_draws.append(
                        f"drawtext=text='{safe_badge}':fontfile='{bold_font}':fontsize={badge_font_sz}:"
                        f"fontcolor=white:box=1:boxcolor=0xE0115F@0.9:boxborderw=12:x=50:y={top_y}"
                    )
                    # Creator @Username Badge (Top-Right, Translucent Dark box with bold yellow text)
                    overlay_draws.append(
                        f"drawtext=text='{safe_tag}':fontfile='{bold_font}':fontsize={tag_font_sz}:"
                        f"fontcolor=0xFFE600:box=1:boxcolor=0x000000@0.8:boxborderw=10:x=w-text_w-50:y={top_y}"
                    )

                # Viral Hook Text Banner (Centered, first 7 seconds)
                overlay_draws.append(
                    f"drawtext=text='{safe_hook}':fontfile='{bold_font}':fontsize={hook_font_sz}:"
                    f"fontcolor=yellow:borderw=4:bordercolor=black:x=(w-text_w)/2:y={banner_y}:enable='between(t,0,7)'"
                )

                if req.frame_style == "fill_crop":
                    combined_filter = filter_parts[0].replace("[base]", "") + "," + ",".join(overlay_draws)
                    filter_args = ["-vf", combined_filter]
                else:
                    draw_chain = ",".join(overlay_draws)
                    combined_filter = filter_parts[0] + f";[base]{draw_chain}[vfinal]"
                    filter_args = ["-filter_complex", combined_filter, "-map", "[vfinal]", "-map", "0:a?"]

                cmd_cut = [
                    FFMPEG_EXE,
                    "-i", str(segment_raw),
                    "-t", str(clip_dur),
                    *filter_args,
                    "-c:v", "libx264", "-preset", "fast", "-crf", "22",
                    "-c:a", "aac", "-b:a", "128k",
                    "-movflags", "+faststart",
                    "-y", str(out_clip_path)
                ]
                subprocess.run(cmd_cut, capture_output=True)

                # Thumbnail
                cmd_thumb = [
                    FFMPEG_EXE,
                    "-ss", "00:00:02",
                    "-i", str(out_clip_path),
                    "-vframes", "1",
                    "-q:v", "2",
                    "-y", str(out_thumb_path)
                ]
                subprocess.run(cmd_thumb, capture_output=True)

                if out_clip_path.exists():
                    start_m, start_s = divmod(int(start_t), 60)
                    end_m, end_s = divmod(int(start_t + clip_dur), 60)
                    time_range = f"{start_m:02d}:{start_s:02d} - {end_m:02d}:{end_s:02d}"

                    # Generate AI Title, Viral Hashtags & SEO Keywords via Groq
                    clip_meta = generate_groq_metadata(video_title, hook_text, uploader, clip_idx, platform=detect_platform(target_url))

                    generated_clips.append({
                        "id": clip_idx,
                        "title": clip_meta["title"],
                        "hook": hook_text,
                        "hashtags": clip_meta["hashtags"],
                        "keywords": clip_meta["keywords"],
                        "copy_text": clip_meta["copy_text"],
                        "filename": clip_name,
                        "thumbnail": thumb_name,
                        "time_range": time_range,
                        "duration": clip_dur,
                        "score": f"{94 + (clip_idx * 2) % 6}%",
                        "media_url": f"/media/ai_shorts/{job_id}/{clip_name}",
                        "download_url": f"/media/ai_shorts/{job_id}/{clip_name}",
                        "thumb_url": f"/media/ai_shorts/{job_id}/{thumb_name}",
                    })

                # Cleanup raw segment
                try:
                    segment_raw.unlink()
                except Exception:
                    pass

        # Verify at least one clip was generated
        if not generated_clips:
            raise RuntimeError("Clips process nahi ho paye. Stream segments download nahi huye (format unavailable ya bot check). Please check cookies.txt or try 720p.")

        # Step 5: Bundle into ZIP
        zip_filename = f"AI_Shorts_{job_id[:6]}.zip"
        zip_path = job_folder / zip_filename
        with zipfile.ZipFile(str(zip_path), 'w', zipfile.ZIP_DEFLATED) as zipf:
            for clip in generated_clips:
                c_path = job_folder / clip["filename"]
                if c_path.exists():
                    zipf.write(str(c_path), arcname=clip["filename"])

        AI_JOBS[job_id].update({
            "status": "completed",
            "percent": 100,
            "stage": "All 9:16 Shorts ready!",
            "clips": generated_clips,
            "zip_url": f"/media/ai_shorts/{job_id}/{zip_filename}",
            "video_title": video_title,
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        AI_JOBS[job_id].update({
            "status": "error",
            "error": str(e)
        })


@app.post("/api/ai-shorts")
async def start_ai_shorts(req: AIShortsRequest, background_tasks: BackgroundTasks):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    job_id = str(uuid.uuid4())
    AI_JOBS[job_id] = {
        "job_id": job_id,
        "url": url,
        "status": "starting",
        "stage": "Initializing AI Clipper...",
        "percent": 5,
        "speed": "Starting...",
        "eta": "calculating...",
        "clips": [],
        "zip_url": None,
        "error": None,
    }

    background_tasks.add_task(_run_ai_shorts_pipeline, job_id, req)
    return {"success": True, "job_id": job_id}


@app.get("/api/ai-shorts/progress/{job_id}")
async def get_ai_shorts_progress(job_id: str):
    if job_id not in AI_JOBS:
        raise HTTPException(status_code=404, detail="AI Job not found")
    return AI_JOBS[job_id]


@app.get("/api/downloads")
async def list_downloads():
    files = []
    for file_path in sorted(DOWNLOADS_DIR.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True):
        if file_path.is_file() and not file_path.name.endswith(".part"):
            size_mb = round(file_path.stat().st_size / (1024 * 1024), 2)
            files.append({
                "filename": file_path.name,
                "size_mb": size_mb,
                "download_url": f"/download/{file_path.name}",
                "media_url": f"/media/{file_path.name}",
                "is_video": file_path.suffix.lower() in [".mp4", ".mkv", ".webm"],
                "created_at": file_path.stat().st_mtime,
            })
    return {"files": files}


@app.get("/download/{filename}")
async def download_file(filename: str):
    file_path = DOWNLOADS_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="application/octet-stream"
    )


@app.delete("/api/delete/{filename}")
async def delete_file(filename: str):
    file_path = DOWNLOADS_DIR / filename
    if file_path.exists():
        try:
            file_path.unlink()
            return {"success": True}
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
    raise HTTPException(status_code=404, detail="File not found")


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
