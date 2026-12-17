import asyncio
import json
import logging
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, unquote, urlparse

import requests
import yt_dlp
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("downloader_pro")

# ====================== مسیرها و محدودیت‌های رم/دیسک ======================
BASE_TMP = Path("/tmp/ali_dl_pro")
TEMP_DIR = BASE_TMP / "temp"
WORK_DIR = BASE_TMP / "work"
ARIA2_DIR = BASE_TMP / "aria2"
COOKIE_DIR = BASE_TMP / "cookies"

for _d in (TEMP_DIR, WORK_DIR, ARIA2_DIR, COOKIE_DIR):
    _d.mkdir(parents=True, exist_ok=True)

TEMP_TTL = 1800          # ۳۰ دقیقه اعتبار فایل آماده
MAX_TEMP_FILES = 12      # سقف فایل‌های آماده برای حفظ دیسک
MAX_ACTIVE_JOBS = 3      # سقف دانلود هم‌زمان برای رم ۵۱۲ مگابایت Render
ARIA2_PORT = 6800
ARIA2_RPC_URL = f"http://127.0.0.1:{ARIA2_PORT}/jsonrpc"
ARIA2_SECRET = uuid.uuid4().hex
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

ALLOWED_COOKIE_SITES = {"youtube", "instagram", "tiktok", "twitter", "generic"}

TEMP_REGISTRY: dict[str, dict[str, Any]] = {}
JOBS: dict[str, dict[str, Any]] = {}
JOB_PROCS: dict[str, asyncio.subprocess.Process] = {}
JOB_TASKS: dict[str, asyncio.Task] = {}
ARIA2_PROC: Optional[subprocess.Popen] = None


# ====================== توابع کمکی فرمت و حجم ======================
def format_bytes(n: Optional[float]) -> str:
    if not n or n <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    val = float(n)
    idx = 0
    while val >= 1024 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f"{val:.1f} {units[idx]}" if idx >= 2 else f"{val:.0f} {units[idx]}"


def format_eta(sec: Optional[float]) -> str:
    if sec is None or sec < 0 or sec > 86400 * 7:
        return "--"
    s = int(sec)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_duration(sec: Optional[float]) -> str:
    if not sec or sec <= 0:
        return "--:--"
    return format_eta(sec)


def parse_human_size(text: str) -> float:
    m = re.match(r"^\s*([\d.]+)\s*([KMGTP]?i?B)\s*$", text.strip(), re.I)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).upper()
    mult = {
        "B": 1,
        "KB": 1000, "KIB": 1024,
        "MB": 1000**2, "MIB": 1024**2,
        "GB": 1000**3, "GIB": 1024**3,
        "TB": 1000**4, "TIB": 1024**4,
    }.get(unit, 1)
    return val * mult


def parse_eta_str(text: str) -> Optional[int]:
    if not text:
        return None
    total = 0
    matched = False
    for num, unit in re.findall(r"(\d+)([dhms])", text.lower()):
        matched = True
        total += int(num) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    return total if matched else None


def safe_filename(name: str, fallback: str = "download.bin") -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n\t]+', "_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return fallback
    if len(cleaned) > 120:
        stem, ext = os.path.splitext(cleaned)
        cleaned = stem[: 120 - len(ext)] + ext
    return cleaned


def validate_url(url: str) -> str:
    u = (url or "").strip()
    if not re.match(r"^https?://", u, re.I):
        raise HTTPException(status_code=400, detail="لینک باید با http:// یا https:// شروع شود.")
    return u


def parse_time_to_seconds(t: str) -> Optional[float]:
    t = (t or "").strip()
    if not t:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", t):
        return float(t)
    parts = t.split(":")
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    raise HTTPException(status_code=400, detail=f"فرمت زمان نامعتبر است: {t} (مثال: 01:30)")


# ====================== مدیریت سرویس aria2c RPC ======================
def start_aria2_daemon() -> None:
    global ARIA2_PROC
    if ARIA2_PROC and ARIA2_PROC.poll() is None:
        return
    cmd = [
        "aria2c",
        "--enable-rpc",
        "--rpc-listen-all=false",
        f"--rpc-listen-port={ARIA2_PORT}",
        f"--rpc-secret={ARIA2_SECRET}",
        f"--dir={ARIA2_DIR}",
        "--max-concurrent-downloads=2",
        "--max-connection-per-server=8",
        "--split=8",
        "--min-split-size=1M",
        "--continue=true",
        "--file-allocation=none",
        "--disk-cache=16M",
        "--auto-file-renaming=true",
        "--allow-overwrite=true",
        f"--user-agent={USER_AGENT}",
        "--quiet=true",
    ]
    ARIA2_PROC = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    logger.info("aria2c RPC daemon started (pid=%s)", ARIA2_PROC.pid)


def stop_aria2_daemon() -> None:
    global ARIA2_PROC
    if ARIA2_PROC and ARIA2_PROC.poll() is None:
        ARIA2_PROC.terminate()
        try:
            ARIA2_PROC.wait(timeout=3)
        except subprocess.TimeoutExpired:
            ARIA2_PROC.kill()
    ARIA2_PROC = None


def aria2_rpc_sync(method: str, params: Optional[list] = None) -> Any:
    start_aria2_daemon()
    payload = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex[:8],
        "method": method,
        "params": [f"token:{ARIA2_SECRET}"] + (params or []),
    }
    r = requests.post(ARIA2_RPC_URL, json=payload, timeout=10)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(data["error"].get("message", "aria2 RPC error"))
    return data.get("result")


async def aria2_rpc(method: str, params: Optional[list] = None) -> Any:
    return await asyncio.to_thread(aria2_rpc_sync, method, params)


# ====================== مدیریت فایل‌های موقت و کوکی‌ها ======================
def cleanup_temp() -> None:
    now = time.time()
    expired = [
        tok for tok, meta in TEMP_REGISTRY.items()
        if (now - meta["created_at"] > TEMP_TTL) or not os.path.isfile(meta["path"])
    ]
    for tok in expired:
        meta = TEMP_REGISTRY.pop(tok, None)
        if meta and os.path.exists(meta["path"]):
            try:
                os.remove(meta["path"])
            except OSError:
                pass

    if len(TEMP_REGISTRY) > MAX_TEMP_FILES:
        oldest = sorted(TEMP_REGISTRY.items(), key=lambda kv: kv[1]["created_at"])
        for tok, meta in oldest[: len(TEMP_REGISTRY) - MAX_TEMP_FILES]:
            TEMP_REGISTRY.pop(tok, None)
            if os.path.exists(meta["path"]):
                try:
                    os.remove(meta["path"])
                except OSError:
                    pass


def register_temp_file(src_path: Path, display_name: Optional[str] = None, move: bool = True) -> dict[str, Any]:
    cleanup_temp()
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    final_name = safe_filename(display_name or src_path.name)
    ext = Path(final_name).suffix or src_path.suffix or ".bin"
    if not Path(final_name).suffix:
        final_name += ext
    token = uuid.uuid4().hex
    dst_path = TEMP_DIR / f"{token}{ext}"
    if move:
        shutil.move(str(src_path), str(dst_path))
    else:
        shutil.copy2(str(src_path), str(dst_path))
    size_bytes = dst_path.stat().st_size
    mime = mimetypes.guess_type(final_name)[0] or "application/octet-stream"
    TEMP_REGISTRY[token] = {
        "path": str(dst_path),
        "filename": final_name,
        "media_type": mime,
        "size_bytes": size_bytes,
        "created_at": time.time(),
    }
    return {
        "token": token,
        "filename": final_name,
        "mime_type": mime,
        "size_bytes": size_bytes,
        "size_text": format_bytes(size_bytes),
        "download_path": f"/api/temp/{token}",
        "preview_path": f"/api/temp/{token}?inline=1",
    }


def register_temp_bytes(data: bytes, filename: str, mime_type: Optional[str] = None) -> dict[str, Any]:
    cleanup_temp()
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    final_name = safe_filename(filename)
    ext = Path(final_name).suffix or ".txt"
    token = uuid.uuid4().hex
    dst_path = TEMP_DIR / f"{token}{ext}"
    dst_path.write_bytes(data)
    mime = mime_type or mimetypes.guess_type(final_name)[0] or "application/octet-stream"
    TEMP_REGISTRY[token] = {
        "path": str(dst_path),
        "filename": final_name,
        "media_type": mime,
        "size_bytes": len(data),
        "created_at": time.time(),
    }
    return {
        "token": token,
        "filename": final_name,
        "mime_type": mime,
        "size_bytes": len(data),
        "size_text": format_bytes(len(data)),
        "download_path": f"/api/temp/{token}",
        "preview_path": f"/api/temp/{token}?inline=1",
    }


def detect_cookie_site(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if any(k in host for k in ("youtube.com", "youtu.be", "music.youtube")):
        return "youtube"
    if "instagram.com" in host or "instagr.am" in host:
        return "instagram"
    if "tiktok.com" in host:
        return "tiktok"
    if "twitter.com" in host or "x.com" in host:
        return "twitter"
    return "generic"


def get_cookie_file_for_url(url: str) -> Optional[str]:
    site = detect_cookie_site(url)
    for cand in (site, "generic"):
        p = COOKIE_DIR / f"{cand}.txt"
        if p.is_file() and p.stat().st_size > 10:
            return str(p)
    return None


# ====================== Lifespan و اپلیکیشن FastAPI ======================
@asynccontextmanager
async def lifespan(app: FastAPI):
    start_aria2_daemon()
    await asyncio.sleep(0.4)
    yield
    for jid, proc in list(JOB_PROCS.items()):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            pass
    stop_aria2_daemon()


app = FastAPI(title="Ali Downloader Pro API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ====================== مدل‌های ورودی ======================
class InfoRequest(BaseModel):
    url: str


class JobStartRequest(BaseModel):
    url: str
    mode: str = "video"          # video | audio | gif | direct
    format_id: Optional[str] = None
    quality: str = "720"         # best | 2160 | 1440 | 1080 | 720 | 480 | 360
    use_aria2: bool = True
    audio_format: str = "mp3"    # mp3 | m4a | opus
    audio_bitrate: str = "192"   # 128 | 192 | 320
    clip_start: Optional[str] = None
    clip_end: Optional[str] = None
    sponsorblock: bool = False
    compress_crf: Optional[int] = None   # None | 24 | 28 | 32
    mute_audio: bool = False
    speed: float = 1.0                   # 0.5 .. 2.0
    custom_filename: Optional[str] = None
    title: Optional[str] = None


class SubtitleRequest(BaseModel):
    url: str
    lang: str = "en"
    api_key: Optional[str] = None
    translate_to_fa: bool = False
    raw_srt: Optional[str] = None


class AIAnalyzeRequest(BaseModel):
    url: str
    api_key: str
    task: str = "summary"        # summary | chapters | notes | transcript | qa
    question: Optional[str] = None
    history: list[dict[str, str]] = []


# ====================== سلامت و ابزارهای سیستمی ======================
@app.api_route("/", methods=["GET", "HEAD"])
def root():
    return {"status": "ok", "service": "Ali Downloader Pro API"}


@app.get("/api/health")
async def health():
    cleanup_temp()
    aria2_ver = None
    try:
        res = await aria2_rpc("aria2.getVersion")
        aria2_ver = res.get("version")
    except Exception:
        aria2_ver = None
    active = sum(1 for j in JOBS.values() if j["status"] in ("queued", "starting", "downloading", "processing", "paused"))
    return {
        "status": "ok",
        "yt_dlp": getattr(yt_dlp.version, "__version__", "unknown"),
        "aria2_ready": bool(aria2_ver),
        "aria2_version": aria2_ver,
        "ffmpeg_ready": bool(shutil.which("ffmpeg")),
        "active_jobs": active,
        "temp_files": len(TEMP_REGISTRY),
    }


@app.api_route("/api/temp/{token}", methods=["GET", "HEAD"])
def get_temp_file(token: str, inline: bool = Query(False)):
    cleanup_temp()
    meta = TEMP_REGISTRY.get(token)
    if not meta or not os.path.isfile(meta["path"]):
        raise HTTPException(status_code=404, detail="فایل منقضی شده است؛ لطفاً دوباره دانلود کنید.")
    disposition = "inline" if inline else "attachment"
    ext = Path(meta["filename"]).suffix or ".bin"
    encoded = quote(meta["filename"])
    return FileResponse(
        path=meta["path"],
        media_type=meta["media_type"],
        headers={
            "Content-Disposition": f'{disposition}; filename="file{ext}"; filename*=UTF-8\'\'{encoded}',
            "Accept-Ranges": "bytes",
        },
    )


@app.get("/api/proxy-image")
async def proxy_image(url: str = Query(...), download: bool = Query(False)):
    u = validate_url(url)
    def _fetch():
        r = requests.get(u, headers={"User-Agent": USER_AGENT}, timeout=15)
        r.raise_for_status()
        return r.content, r.headers.get("Content-Type", "image/jpeg")
    try:
        content, ctype = await asyncio.to_thread(_fetch)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"خطا در دریافت تصویر: {e}")
    headers = {}
    if download:
        ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
        headers["Content-Disposition"] = f'attachment; filename="thumbnail{ext}"'
    return Response(content=content, media_type=ctype, headers=headers)


# ====================== خزانه کوکی چندسایتی ======================
@app.get("/api/cookies")
def list_cookies():
    out = {}
    for site in sorted(ALLOWED_COOKIE_SITES):
        p = COOKIE_DIR / f"{site}.txt"
        if p.is_file():
            st = p.stat()
            lines = sum(1 for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip() and not ln.startswith("#"))
            out[site] = {
                "uploaded": True,
                "size_text": format_bytes(st.st_size),
                "entries": lines,
                "updated_at": int(st.st_mtime),
            }
        else:
            out[site] = {"uploaded": False, "size_text": "0 B", "entries": 0, "updated_at": None}
    return {"cookies": out}


@app.post("/api/cookies/upload")
async def upload_cookie(
    site: str = Form("youtube"),
    cookie_text: str = Form(""),
    file: Optional[UploadFile] = File(None),
):
    s = (site or "youtube").strip().lower()
    if s not in ALLOWED_COOKIE_SITES:
        raise HTTPException(status_code=400, detail="سایت انتخابی نامعتبر است.")
    raw_text = ""
    if file is not None:
        raw_bytes = await file.read()
        if len(raw_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="حجم فایل کوکی خیلی زیاد است.")
        raw_text = raw_bytes.decode("utf-8", errors="ignore")
    elif cookie_text.strip():
        raw_text = cookie_text.strip()
    else:
        raise HTTPException(status_code=400, detail="فایل یا متن کوکی ارسال نشده است.")

    if "# Netscape HTTP Cookie File" not in raw_text and "\t" in raw_text:
        raw_text = "# Netscape HTTP Cookie File\n" + raw_text

    target = COOKIE_DIR / f"{s}.txt"
    target.write_text(raw_text, encoding="utf-8")
    entries = sum(1 for ln in raw_text.splitlines() if ln.strip() and not ln.startswith("#"))
    return {"ok": True, "site": s, "entries": entries, "size_text": format_bytes(target.stat().st_size)}


@app.delete("/api/cookies/{site}")
def delete_cookie(site: str):
    s = site.strip().lower()
    if s not in ALLOWED_COOKIE_SITES:
        raise HTTPException(status_code=400, detail="سایت نامعتبر است.")
    p = COOKIE_DIR / f"{s}.txt"
    if p.is_file():
        p.unlink()
    return {"ok": True, "site": s}


# ====================== تحلیل لینک، پلی‌لیست و فایل مستقیم ======================
def _probe_direct_url(url: str) -> Optional[dict[str, Any]]:
    try:
        r = requests.head(url, allow_redirects=True, timeout=12, headers={"User-Agent": USER_AGENT})
        if r.status_code >= 400:
            r = requests.get(url, stream=True, allow_redirects=True, timeout=12, headers={"User-Agent": USER_AGENT})
            r.close()
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype:
            return None
        size = int(r.headers.get("Content-Length") or 0)
        cd = r.headers.get("Content-Disposition") or ""
        m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)\"?", cd, re.I)
        fname = unquote(m.group(1) or m.group(2)) if m else Path(urlparse(r.url).path).name
        fname = safe_filename(fname or "direct_file.bin")
        return {
            "is_direct": True,
            "is_playlist": False,
            "url": url,
            "title": fname,
            "filename": fname,
            "content_type": ctype or "application/octet-stream",
            "size_bytes": size,
            "size_text": format_bytes(size) if size else "نامشخص",
            "supports_range": "bytes" in (r.headers.get("Accept-Ranges") or "").lower(),
        }
    except Exception:
        return None


def _extract_info_sync(url: str) -> dict[str, Any]:
    direct_exts = (".zip", ".rar", ".7z", ".apk", ".pdf", ".exe", ".iso", ".tar", ".gz", ".dmg", ".bin")
    path_low = urlparse(url).path.lower()
    if any(path_low.endswith(ext) for ext in direct_exts):
        direct = _probe_direct_url(url)
        if direct:
            return direct

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "socket_timeout": 20,
        "http_headers": {"User-Agent": USER_AGENT},
    }
    ck = get_cookie_file_for_url(url)
    if ck:
        opts["cookiefile"] = ck

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        direct = _probe_direct_url(url)
        if direct:
            return direct
        raise RuntimeError(str(e))

    if not info:
        raise RuntimeError("اطلاعاتی از لینک استخراج نشد.")

    # حالت پلی‌لیست یا پست چنداسلایدی
    if info.get("_type") == "playlist" or (isinstance(info.get("entries"), list) and len(info.get("entries")) > 1):
        entries_out = []
        for idx, ent in enumerate(info.get("entries") or [], 1):
            if not ent:
                continue
            ent_url = ent.get("webpage_url") or ent.get("url") or ""
            if ent_url and not ent_url.startswith("http") and info.get("extractor_key") == "YoutubeTab":
                ent_url = f"https://www.youtube.com/watch?v={ent.get('id', ent_url)}"
            elif ent_url and not ent_url.startswith("http") and ent.get("id"):
                ent_url = f"https://www.youtube.com/watch?v={ent['id']}"
            thumb = ent.get("thumbnail")
            if not thumb and ent.get("thumbnails"):
                thumb = ent["thumbnails"][-1].get("url")
            entries_out.append({
                "index": idx,
                "id": ent.get("id") or str(idx),
                "title": ent.get("title") or f"آیتم {idx}",
                "url": ent_url or url,
                "duration": ent.get("duration"),
                "duration_text": format_duration(ent.get("duration")),
                "thumbnail": thumb,
            })
            if len(entries_out) >= 50:
                break
        return {
            "is_direct": False,
            "is_playlist": True,
            "url": url,
            "title": info.get("title") or "پلی‌لیست / مجموعه",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "count": len(entries_out),
            "entries": entries_out,
        }

    # حالت تک ویدیو / صدا
    if isinstance(info.get("entries"), list) and len(info["entries"]) == 1:
        info = info["entries"][0]

    formats = info.get("formats") or []
    best_audio_size = 0
    for f in formats:
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none"):
            sz = f.get("filesize") or f.get("filesize_approx") or 0
            if sz > best_audio_size:
                best_audio_size = sz

    by_height: dict[int, dict[str, Any]] = {}
    for f in formats:
        vcodec = f.get("vcodec")
        if vcodec in (None, "none"):
            continue
        height = f.get("height")
        if not height or height < 144:
            continue
        has_audio = f.get("acodec") not in (None, "none")
        raw_size = f.get("filesize") or f.get("filesize_approx") or 0
        if not raw_size and f.get("tbr") and info.get("duration"):
            raw_size = int((f["tbr"] * 1000 / 8) * info["duration"])
        total_est = raw_size + (0 if has_audio else best_audio_size)
        ext = f.get("ext") or "mp4"
        fps = f.get("fps") or 30
        score = (2 if ext == "mp4" else 1) * 100 + (50 if has_audio else 0) + (10 if "avc" in str(vcodec) else 0)
        prev = by_height.get(height)
        if not prev or score > prev["_score"]:
            by_height[height] = {
                "_score": score,
                "format_id": f.get("format_id"),
                "height": height,
                "label": f"{height}p" + (" (60fps)" if fps and fps >= 50 else ""),
                "ext": "mp4",
                "has_audio": has_audio,
                "size_bytes": total_est,
                "size_text": format_bytes(total_est) if total_est else "تخمینی",
                "quality": str(height),
            }

    video_qualities = sorted(by_height.values(), key=lambda x: x["height"], reverse=True)
    for q in video_qualities:
        q.pop("_score", None)

    if not video_qualities:
        video_qualities = [{
            "format_id": "best",
            "height": 720,
            "label": "بهترین کیفیت موجود",
            "ext": "mp4",
            "has_audio": True,
            "size_bytes": 0,
            "size_text": "خودکار",
            "quality": "best",
        }]

    subs_map = {}
    for src_key, is_auto in (("subtitles", False), ("automatic_captions", True)):
        for lang, items in (info.get(src_key) or {}).items():
            if lang not in subs_map and items:
                subs_map[lang] = {"lang": lang, "auto": is_auto}
    priority_langs = ["fa", "en", "en-US", "ar", "tr", "fr", "de"]
    subs_list = sorted(subs_map.values(), key=lambda x: (priority_langs.index(x["lang"]) if x["lang"] in priority_langs else 99, x["auto"], x["lang"]))[:25]

    thumb = info.get("thumbnail")
    if not thumb and info.get("thumbnails"):
        thumb = info["thumbnails"][-1].get("url")

    return {
        "is_direct": False,
        "is_playlist": False,
        "url": info.get("webpage_url") or url,
        "id": info.get("id"),
        "title": info.get("title") or "ویدیو",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0,
        "duration_text": format_duration(info.get("duration")),
        "view_count": info.get("view_count"),
        "thumbnail": thumb,
        "extractor": info.get("extractor_key") or "",
        "qualities": video_qualities,
        "audio_size_text": format_bytes(best_audio_size) if best_audio_size else "تخمینی",
        "subtitles": subs_list,
    }


@app.post("/api/info")
async def inspect_url(req: InfoRequest):
    u = validate_url(req.url)
    try:
        return await asyncio.to_thread(_extract_info_sync, u)
    except Exception as e:
        msg = str(e)
        if "Sign in" in msg or "cookies" in msg.lower():
            raise HTTPException(status_code=403, detail="این لینک نیاز به کوکی معتبر دارد؛ از بخش تنظیمات کوکی سایت را آپلود کنید.")
        raise HTTPException(status_code=400, detail=f"خطا در بررسی لینک: {msg[:260]}")


# ====================== جستجوی پیشرفته یوتیوب ======================
def _search_youtube_sync(q: str, duration: str, limit: int) -> list[dict[str, Any]]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "socket_timeout": 15,
    }
    ck = COOKIE_DIR / "youtube.txt"
    if ck.is_file() and ck.stat().st_size > 10:
        opts["cookiefile"] = str(ck)

    fetch_count = min(25, max(limit * 2, 15))
    with yt_dlp.YoutubeDL(opts) as ydl:
        res = ydl.extract_info(f"ytsearch{fetch_count}:{q}", download=False)

    items = []
    for ent in (res or {}).get("entries") or []:
        if not ent:
            continue
        dur = ent.get("duration") or 0
        if duration == "short" and (dur <= 0 or dur > 240):
            continue
        if duration == "medium" and not (240 <= dur <= 1200):
            continue
        if duration == "long" and dur < 1200:
            continue
        vid = ent.get("id")
        if not vid:
            continue
        thumbs = ent.get("thumbnails") or []
        thumb = ent.get("thumbnail") or (thumbs[-1]["url"] if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg")
        items.append({
            "id": vid,
            "title": ent.get("title") or "بدون عنوان",
            "url": f"https://www.youtube.com/watch?v={vid}",
            "channel": ent.get("channel") or ent.get("uploader") or "",
            "duration": dur,
            "duration_text": format_duration(dur),
            "view_count": ent.get("view_count"),
            "thumbnail": thumb,
        })
        if len(items) >= limit:
            break
    return items


@app.get("/api/search")
async def search_videos(
    q: str = Query(..., min_length=1),
    duration: str = Query("any"),   # any | short | medium | long
    limit: int = Query(12, ge=1, le=20),
):
    try:
        items = await asyncio.to_thread(_search_youtube_sync, q.strip(), duration, limit)
        return {"query": q.strip(), "results": items}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"خطا در جستجو: {str(e)[:200]}")


# ====================== موتور Job زنده (aria2c + yt-dlp + FFmpeg) ======================
def _update_job(job_id: str, **fields) -> None:
    job = JOBS.get(job_id)
    if not job:
        return
    job.update(fields)
    job["updated_at"] = time.time()


async def _run_aria2_direct_job(job_id: str, req: JobStartRequest) -> None:
    job_dir = ARIA2_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        _update_job(job_id, status="starting", stage_text="در حال ارسال به موتور aria2c...")
        options: dict[str, Any] = {"dir": str(job_dir)}
        if req.custom_filename:
            options["out"] = safe_filename(req.custom_filename)
        gid = await aria2_rpc("aria2.addUri", [[req.url], options])
        _update_job(job_id, gid=gid, status="downloading", stage_text="در حال دانلود چندکاناله با aria2c...")

        while True:
            job = JOBS.get(job_id)
            if not job or job["status"] == "cancelled":
                try:
                    await aria2_rpc("aria2.forceRemove", [gid])
                except Exception:
                    pass
                return

            st = await aria2_rpc("aria2.tellStatus", [gid])
            a_status = st.get("status")
            total = int(st.get("totalLength") or 0)
            done = int(st.get("completedLength") or 0)
            speed = int(st.get("downloadSpeed") or 0)
            pct = round((done / total * 100), 1) if total > 0 else 0.0
            eta = int((total - done) / speed) if (speed > 0 and total > done) else None

            files = st.get("files") or []
            fpath = files[0].get("path") if files else ""
            if fpath and (not job.get("title") or job["title"] == req.url):
                job["title"] = Path(fpath).name

            if a_status == "active":
                _update_job(
                    job_id,
                    status="downloading",
                    stage_text="در حال دانلود با aria2c (۸ کاناله)",
                    downloaded_bytes=done,
                    total_bytes=total,
                    downloaded_text=format_bytes(done),
                    total_text=format_bytes(total) if total else "نامشخص",
                    speed_bytes=speed,
                    speed_text=f"{format_bytes(speed)}/s",
                    eta_seconds=eta,
                    eta_text=format_eta(eta),
                    percent=pct,
                )
            elif a_status == "paused":
                _update_job(
                    job_id,
                    status="paused",
                    stage_text="متوقف شده (آماده ادامه)",
                    downloaded_bytes=done,
                    total_bytes=total,
                    downloaded_text=format_bytes(done),
                    total_text=format_bytes(total) if total else "نامشخص",
                    speed_bytes=0,
                    speed_text="0 B/s",
                    percent=pct,
                )
            elif a_status == "complete":
                target = Path(fpath) if fpath and os.path.isfile(fpath) else None
                if not target:
                    candidates = [p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith(".aria2")]
                    target = candidates[0] if candidates else None
                if not target:
                    raise RuntimeError("فایل دانلودشده پیدا نشد.")
                res = register_temp_file(target, req.custom_filename or target.name, move=True)
                _update_job(
                    job_id,
                    status="completed",
                    stage_text="آماده ذخیره در گوشی",
                    percent=100.0,
                    downloaded_bytes=res["size_bytes"],
                    total_bytes=res["size_bytes"],
                    downloaded_text=res["size_text"],
                    total_text=res["size_text"],
                    speed_text="0 B/s",
                    eta_text="00:00",
                    result=res,
                )
                return
            elif a_status in ("error", "removed"):
                err_msg = st.get("errorMessage") or "دانلود متوقف یا با خطا مواجه شد."
                if job["status"] != "cancelled":
                    _update_job(job_id, status="error", stage_text="خطا در دانلود", error=err_msg)
                return

            await asyncio.sleep(0.8)
    except Exception as e:
        if JOBS.get(job_id, {}).get("status") != "cancelled":
            _update_job(job_id, status="error", stage_text="خطا در دانلود", error=str(e)[:260])
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


ARIA2_LINE_RE = re.compile(
    r"\[#[0-9a-f]+\s+([\d.]+[KMGTP]?i?B)/([\d.]+[KMGTP]?i?B)\((\d+)%\).*?DL:([\d.]+[KMGTP]?i?B)(?:/s)?(?:\s+ETA:([0-9dhms]+))?",
    re.I,
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


async def _run_ffmpeg_postprocess(job_id: str, src: Path, job_dir: Path, req: JobStartRequest) -> Path:
    if req.mode == "gif":
        _update_job(job_id, status="processing", stage_text="در حال ساخت فایل GIF با کیفیت...")
        out_gif = job_dir / f"{src.stem}.gif"
        palette = job_dir / "palette.png"
        vf_base = "fps=12,scale=480:-1:flags=lanczos"
        dur_args = ["-t", "20"] if not (req.clip_start or req.clip_end) else []
        p1 = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", str(src), *dur_args,
            "-vf", f"{vf_base},palettegen", str(palette),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        await p1.wait()
        p2 = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", str(src), "-i", str(palette), *dur_args,
            "-lavfi", f"{vf_base} [x]; [x][1:v] paletteuse", str(out_gif),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        rc = await p2.wait()
        if rc == 0 and out_gif.is_file():
            return out_gif
        raise RuntimeError("تبدیل به GIF با خطا مواجه شد.")

    needs_edit = (
        req.mode == "video"
        and (req.compress_crf is not None or req.mute_audio or abs((req.speed or 1.0) - 1.0) > 0.02)
    )
    if not needs_edit:
        return src

    _update_job(job_id, status="processing", stage_text="در حال پردازش ویدیو با FFmpeg...")
    out_mp4 = job_dir / f"{src.stem}_edited.mp4"
    cmd = ["ffmpeg", "-y", "-i", str(src)]

    speed = max(0.5, min(2.0, float(req.speed or 1.0)))
    vfilters = []
    if abs(speed - 1.0) > 0.02:
        vfilters.append(f"setpts={1.0 / speed:.4f}*PTS")
    if vfilters:
        cmd += ["-vf", ",".join(vfilters)]

    crf = req.compress_crf if req.compress_crf in (24, 28, 32) else 23
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf)]

    if req.mute_audio:
        cmd += ["-an"]
    else:
        if abs(speed - 1.0) > 0.02:
            cmd += ["-af", f"atempo={speed:.3f}"]
        cmd += ["-c:a", "aac", "-b:a", "128k"]

    cmd += ["-movflags", "+faststart", str(out_mp4)]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True
    )
    JOB_PROCS[job_id] = proc
    _, err_bytes = await proc.communicate()
    JOB_PROCS.pop(job_id, None)
    if proc.returncode != 0 or not out_mp4.is_file():
        raise RuntimeError("پردازش FFmpeg ناموفق بود: " + err_bytes.decode("utf-8", "ignore")[-160:])
    return out_mp4


async def _run_ytdlp_job(job_id: str, req: JobStartRequest) -> None:
    job_dir = WORK_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        has_clip = bool((req.clip_start or "").strip() or (req.clip_end or "").strip())
        use_aria2 = bool(req.use_aria2) and not has_clip and req.mode != "gif"

        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--newline",
            "--progress",
            "--no-colors",
            "--retries", "5",
            "--fragment-retries", "5",
            "--user-agent", USER_AGENT,
            "--progress-template",
            "download:YTDLP|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(progress._percent_str)s",
            "-o", str(job_dir / "%(title).90s.%(ext)s"),
        ]

        ck = get_cookie_file_for_url(req.url)
        if ck:
            cmd += ["--cookies", ck]

        if req.mode == "audio":
            afmt = req.audio_format if req.audio_format in ("mp3", "m4a", "opus") else "mp3"
            abr = req.audio_bitrate if req.audio_bitrate in ("128", "192", "320") else "192"
            cmd += [
                "-f", "bestaudio/best",
                "-x", "--audio-format", afmt,
                "--audio-quality", f"{abr}K",
                "--add-metadata",
            ]
            if afmt in ("mp3", "m4a"):
                cmd += ["--embed-thumbnail"]
        elif req.mode == "gif":
            cmd += ["-f", "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]/best", "--merge-output-format", "mp4"]
        else:
            if req.format_id and req.format_id != "best":
                cmd += ["-f", f"{req.format_id}+bestaudio[ext=m4a]/{req.format_id}+bestaudio/{req.format_id}/best"]
            elif req.quality and req.quality.isdigit():
                h = int(req.quality)
                cmd += ["-f", f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"]
            else:
                cmd += ["-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"]
            cmd += ["--merge-output-format", "mp4"]

        if has_clip:
            s_sec = parse_time_to_seconds(req.clip_start) if req.clip_start else 0
            e_sec = parse_time_to_seconds(req.clip_end) if req.clip_end else None
            section = f"*{s_sec or 0}-{e_sec if e_sec is not None else 'inf'}"
            cmd += ["--download-sections", section, "--force-keyframes-at-cuts"]

        if req.sponsorblock:
            cmd += ["--sponsorblock-remove", "sponsor,selfpromo,intro,outro"]

        if use_aria2:
            cmd += [
                "--external-downloader", "aria2c",
                "--external-downloader-args",
                "aria2c:-x 8 -s 8 -k 1M --summary-interval=1 --console-log-level=notice --file-allocation=none",
            ]

        cmd.append(req.url)

        _update_job(
            job_id,
            status="downloading",
            engine="yt-dlp+aria2c" if use_aria2 else "yt-dlp",
            stage_text="در حال اتصال و شروع دانلود با aria2c..." if use_aria2 else "در حال اتصال به سرور منبع...",
        )

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        JOB_PROCS[job_id] = proc

        buf = ""
        last_error_line = ""
        while True:
            chunk = await proc.stdout.read(256)
            if not chunk:
                break
            text = ANSI_RE.sub("", chunk.decode("utf-8", errors="ignore"))
            buf += text
            lines = re.split(r"[\r\n]+", buf)
            buf = lines.pop()

            for raw_ln in lines:
                ln = raw_ln.strip()
                if not ln:
                    continue
                if "ERROR:" in ln:
                    last_error_line = ln.split("ERROR:", 1)[-1].strip()
                if ln.startswith("YTDLP|"):
                    parts = ln.split("|")
                    if len(parts) >= 7:
                        try:
                            dl = float(parts[1]) if parts[1] not in ("NA", "None", "") else 0.0
                            tot = float(parts[2]) if parts[2] not in ("NA", "None", "") else 0.0
                            if not tot:
                                tot = float(parts[3]) if parts[3] not in ("NA", "None", "") else 0.0
                            spd = float(parts[4]) if parts[4] not in ("NA", "None", "") else 0.0
                            eta = float(parts[5]) if parts[5] not in ("NA", "None", "") else None
                            pct_m = re.search(r"([\d.]+)", parts[6])
                            pct = float(pct_m.group(1)) if pct_m else (round(dl / tot * 100, 1) if tot else 0.0)
                            if JOBS.get(job_id, {}).get("status") != "paused":
                                _update_job(
                                    job_id,
                                    status="downloading",
                                    stage_text="در حال دانلود برش ویدیو..." if has_clip else "در حال دانلود از منبع...",
                                    downloaded_bytes=int(dl),
                                    total_bytes=int(tot),
                                    downloaded_text=format_bytes(dl),
                                    total_text=format_bytes(tot) if tot else "تخمینی",
                                    speed_bytes=int(spd),
                                    speed_text=f"{format_bytes(spd)}/s" if spd else "--",
                                    eta_seconds=int(eta) if eta is not None else None,
                                    eta_text=format_eta(eta),
                                    percent=min(99.5, round(pct, 1)),
                                )
                        except ValueError:
                            pass
                else:
                    am = ARIA2_LINE_RE.search(ln)
                    if am and JOBS.get(job_id, {}).get("status") != "paused":
                        dl = parse_human_size(am.group(1))
                        tot = parse_human_size(am.group(2))
                        pct = float(am.group(3))
                        spd = parse_human_size(am.group(4))
                        eta = parse_eta_str(am.group(5) or "")
                        _update_job(
                            job_id,
                            status="downloading",
                            stage_text="در حال دانلود چندکاناله با aria2c...",
                            downloaded_bytes=int(dl),
                            total_bytes=int(tot),
                            downloaded_text=format_bytes(dl),
                            total_text=format_bytes(tot),
                            speed_bytes=int(spd),
                            speed_text=f"{format_bytes(spd)}/s",
                            eta_seconds=eta,
                            eta_text=format_eta(eta),
                            percent=min(99.5, pct),
                        )
                    elif "[Merger]" in ln or "[ExtractAudio]" in ln or "[SponsorBlock]" in ln or "Fixup" in ln:
                        _update_job(job_id, status="processing", stage_text="در حال ادغام و نهایی‌سازی (FFmpeg)...", speed_text="--")

        rc = await proc.wait()
        JOB_PROCS.pop(job_id, None)

        if JOBS.get(job_id, {}).get("status") == "cancelled":
            return

        if rc != 0:
            raise RuntimeError(last_error_line or f"فرآیند دانلود با کد خطای {rc} متوقف شد.")

        candidates = [
            p for p in job_dir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".aria2", ".webp", ".jpg", ".png"))
        ]
        if not candidates:
            candidates = [p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl", ".aria2"))]
        if not candidates:
            raise RuntimeError("فایل خروجی پس از دانلود پیدا نشد.")

        media_file = max(candidates, key=lambda p: p.stat().st_size)
        media_file = await _run_ffmpeg_postprocess(job_id, media_file, job_dir, req)

        final_name = req.custom_filename or media_file.name
        res = register_temp_file(media_file, final_name, move=True)
        _update_job(
            job_id,
            status="completed",
            stage_text="آماده ذخیره در گوشی",
            percent=100.0,
            downloaded_bytes=res["size_bytes"],
            total_bytes=res["size_bytes"],
            downloaded_text=res["size_text"],
            total_text=res["size_text"],
            speed_text="0 B/s",
            eta_text="00:00",
            result=res,
        )
    except Exception as e:
        if JOBS.get(job_id, {}).get("status") != "cancelled":
            _update_job(job_id, status="error", stage_text="خطا در دانلود", error=str(e)[:280])
    finally:
        JOB_PROCS.pop(job_id, None)
        JOB_TASKS.pop(job_id, None)
        shutil.rmtree(job_dir, ignore_errors=True)


def _prune_old_jobs() -> None:
    if len(JOBS) <= 30:
        return
    done_jobs = sorted(
        [(jid, j) for jid, j in JOBS.items() if j["status"] in ("completed", "error", "cancelled")],
        key=lambda x: x[1]["created_at"],
    )
    for jid, _ in done_jobs[: len(JOBS) - 25]:
        JOBS.pop(jid, None)


@app.post("/api/jobs/start")
async def start_job(req: JobStartRequest):
    u = validate_url(req.url)
    req.url = u
    _prune_old_jobs()

    active = sum(1 for j in JOBS.values() if j["status"] in ("queued", "starting", "downloading", "processing", "paused"))
    if active >= MAX_ACTIVE_JOBS:
        raise HTTPException(status_code=429, detail=f"حداکثر {MAX_ACTIVE_JOBS} دانلود هم‌زمان مجاز است؛ منتظر اتمام یا لغو یکی بمانید.")

    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {
        "job_id": job_id,
        "url": u,
        "title": req.title or req.custom_filename or Path(urlparse(u).path).name or u[:60],
        "mode": req.mode,
        "engine": "aria2c" if req.mode == "direct" else ("yt-dlp+aria2c" if req.use_aria2 else "yt-dlp"),
        "status": "queued",
        "stage_text": "در صف شروع...",
        "percent": 0.0,
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "downloaded_text": "0 B",
        "total_text": "در حال بررسی...",
        "speed_bytes": 0,
        "speed_text": "--",
        "eta_seconds": None,
        "eta_text": "--",
        "gid": None,
        "error": None,
        "result": None,
        "created_at": time.time(),
        "updated_at": time.time(),
    }

    if req.mode == "direct":
        task = asyncio.create_task(_run_aria2_direct_job(job_id, req))
    else:
        task = asyncio.create_task(_run_ytdlp_job(job_id, req))
    JOB_TASKS[job_id] = task
    return JOBS[job_id]


@app.get("/api/jobs")
def list_jobs():
    ordered = sorted(JOBS.values(), key=lambda j: j["created_at"], reverse=True)
    return {"jobs": ordered[:25]}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="این دانلود پیدا نشد.")
    return job


@app.post("/api/jobs/{job_id}/pause")
async def pause_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="دانلود پیدا نشد.")
    if job["status"] not in ("downloading", "processing"):
        return job
    if job.get("gid"):
        await aria2_rpc("aria2.pause", [job["gid"]])
    elif job_id in JOB_PROCS:
        try:
            os.killpg(JOB_PROCS[job_id].pid, signal.SIGSTOP)
        except ProcessLookupError:
            pass
    _update_job(job_id, status="paused", stage_text="متوقف شده (آماده ادامه)", speed_text="0 B/s")
    return JOBS[job_id]


@app.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="دانلود پیدا نشد.")
    if job["status"] != "paused":
        return job
    if job.get("gid"):
        await aria2_rpc("aria2.unpause", [job["gid"]])
    elif job_id in JOB_PROCS:
        try:
            os.killpg(JOB_PROCS[job_id].pid, signal.SIGCONT)
        except ProcessLookupError:
            pass
    _update_job(job_id, status="downloading", stage_text="در حال ادامه دانلود...")
    return JOBS[job_id]


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="دانلود پیدا نشد.")
    _update_job(job_id, status="cancelled", stage_text="لغو شد", speed_text="0 B/s")
    if job.get("gid"):
        try:
            await aria2_rpc("aria2.forceRemove", [job["gid"]])
        except Exception:
            pass
    proc = JOB_PROCS.pop(job_id, None)
    if proc:
        try:
            os.killpg(proc.pid, signal.SIGCONT)
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    return JOBS[job_id]


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str):
    if job_id in JOBS and JOBS[job_id]["status"] in ("downloading", "paused", "processing", "starting"):
        await cancel_job(job_id)
    JOBS.pop(job_id, None)
    return {"ok": True}


# ====================== آزمایشگاه زیرنویس و هوش مصنوعی Gemini ======================
def _gemini_generate_sync(api_key: str, prompt: str, system: str) -> str:
    if not api_key or not api_key.strip():
        raise HTTPException(status_code=400, detail="کلید Gemini API در تنظیمات وارد نشده است.")
    key = api_key.strip()
    models = ["gemini-2.5-flash", "gemini-2.0-flash"]
    last_err = ""
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        r = requests.post(
            url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            },
            timeout=65,
        )
        if r.status_code == 200:
            data = r.json()
            cands = data.get("candidates") or []
            if cands:
                parts = (cands[0].get("content") or {}).get("parts") or []
                out = "".join(p.get("text", "") for p in parts).strip()
                if out:
                    return out
        last_err = f"HTTP {r.status_code}: {r.text[:180]}"
        if r.status_code in (400, 401, 403):
            break
    raise RuntimeError(f"خطای سرویس Gemini: {last_err}")


def _fetch_srt_sync(url: str, lang: str = "en") -> tuple[str, str]:
    sub_dir = WORK_DIR / f"sub_{uuid.uuid4().hex[:8]}"
    sub_dir.mkdir(parents=True, exist_ok=True)
    try:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": [lang, f"{lang}-orig", "fa", "en"] if lang else ["fa", "en"],
            "subtitlesformat": "srt/vtt/best",
            "outtmpl": str(sub_dir / "sub.%(ext)s"),
            "postprocessors": [{"key": "FFmpegSubtitlesConvertor", "format": "srt"}],
        }
        ck = get_cookie_file_for_url(url)
        if ck:
            opts["cookiefile"] = ck
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        title = (info or {}).get("title") or "subtitle"
        srts = sorted(sub_dir.glob("*.srt"), key=lambda p: (0 if f".{lang}." in p.name else 1, p.name))
        if not srts:
            vtts = list(sub_dir.glob("*.vtt"))
            if vtts:
                return vtts[0].read_text(encoding="utf-8", errors="ignore"), title
            raise RuntimeError("زیرنویسی برای این ویدیو و زبان انتخابی پیدا نشد.")
        return srts[0].read_text(encoding="utf-8", errors="ignore"), title
    finally:
        shutil.rmtree(sub_dir, ignore_errors=True)


def _srt_to_plain_text(srt: str) -> str:
    lines = []
    seen = set()
    for ln in srt.splitlines():
        s = ln.strip()
        if not s or s.isdigit() or "-->" in s or s.startswith("WEBVTT"):
            continue
        s = re.sub(r"<[^>]+>", "", s).strip()
        if s and s not in seen:
            lines.append(s)
            seen.add(s)
    return "\n".join(lines)


def _translate_srt_sync(srt_text: str, api_key: str) -> str:
    blocks = re.split(r"\r?\n\r?\n+", srt_text.strip())
    parsed = []
    for b in blocks:
        lines = [l for l in b.splitlines() if l.strip()]
        if len(lines) >= 3 and "-->" in lines[1]:
            parsed.append((lines[0], lines[1], "\n".join(lines[2:])))
    if not parsed:
        raise RuntimeError("ساختار فایل SRT معتبر نیست.")

    translated_blocks = []
    batch_size = 35
    system = (
        "تو مترجم حرفه‌ای زیرنویس فیلم و ویدیو به فارسی روان و طبیعی هستی. "
        "هر ورودی به شکل JSON با آرایه‌ای از جملات ارسال می‌شود. دقیقاً یک آرایه JSON هم‌تعداد از ترجمه فارسی برگردان و هیچ توضیح اضافه‌ای ننویس."
    )
    for i in range(0, len(parsed), batch_size):
        chunk = parsed[i : i + batch_size]
        texts = [c[2] for c in chunk]
        prompt = json.dumps(texts, ensure_ascii=False)
        raw = _gemini_generate_sync(api_key, prompt, system)
        m = re.search(r"\[.*\]", raw, re.S)
        try:
            tr_list = json.loads(m.group(0) if m else raw)
            if not isinstance(tr_list, list) or len(tr_list) != len(chunk):
                raise ValueError
        except Exception:
            tr_list = texts
        for (idx, ts, _), fa_txt in zip(chunk, tr_list):
            translated_blocks.append(f"{idx}\n{ts}\n{str(fa_txt).strip()}")
    return "\n\n".join(translated_blocks) + "\n"


@app.post("/api/subtitles/fetch")
async def fetch_or_translate_subtitle(req: SubtitleRequest):
    try:
        if req.raw_srt and req.raw_srt.strip():
            srt_text, title = req.raw_srt.strip(), "translated_sub"
        else:
            u = validate_url(req.url)
            srt_text, title = await asyncio.to_thread(_fetch_srt_sync, u, req.lang)

        if req.translate_to_fa:
            if not req.api_key:
                raise HTTPException(status_code=400, detail="برای ترجمه زیرنویس، کلید Gemini API را در تنظیمات وارد کنید.")
            srt_text = await asyncio.to_thread(_translate_srt_sync, srt_text, req.api_key)
            fname = safe_filename(f"{title}_fa.srt", "subtitle_fa.srt")
        else:
            fname = safe_filename(f"{title}_{req.lang}.srt", "subtitle.srt")

        file_meta = register_temp_bytes(srt_text.encode("utf-8-sig"), fname, "application/x-subrip")
        return {
            "ok": True,
            "title": title,
            "preview": srt_text[:4500],
            "file": file_meta,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)[:260])


@app.post("/api/ai/analyze")
async def ai_analyze_video(req: AIAnalyzeRequest):
    u = validate_url(req.url)
    if not req.api_key.strip():
        raise HTTPException(status_code=400, detail="لطفاً کلید رایگان Gemini API را در تب تنظیمات وارد کنید.")

    try:
        info = await asyncio.to_thread(_extract_info_sync, u)
    except Exception:
        info = {"title": "ویدیو", "url": u}

    transcript = ""
    try:
        srt_text, _ = await asyncio.to_thread(_fetch_srt_sync, u, "fa")
        transcript = _srt_to_plain_text(srt_text)
    except Exception:
        try:
            srt_text, _ = await asyncio.to_thread(_fetch_srt_sync, u, "en")
            transcript = _srt_to_plain_text(srt_text)
        except Exception:
            transcript = ""

    if req.task == "transcript":
        if not transcript:
            raise HTTPException(status_code=404, detail="متن زیرنویس برای این ویدیو در دسترس نیست.")
        meta = register_temp_bytes(transcript.encode("utf-8-sig"), safe_filename(f"{info.get('title', 'transcript')}.txt"), "text/plain")
        return {"ok": True, "answer": transcript[:8000], "file": meta}

    context_text = (
        f"عنوان ویدیو: {info.get('title', '')}\n"
        f"کانال: {info.get('uploader', '')}\n"
        f"مدت: {info.get('duration_text', '')}\n\n"
        f"متن زیرنویس/گفتار ویدیو:\n{transcript[:24000] if transcript else '(زیرنویس یافت نشد؛ بر اساس عنوان و اطلاعات ویدیو پاسخ بده و اشاره کن که زیرنویس موجود نبود.)'}"
    )

    prompts = {
        "summary": "این ویدیو را به فارسی روان، شفاف و ساختاریافته خلاصه کن: ابتدا یک پاراگراف کوتاه از ایده اصلی و سپس ۵ تا ۸ نکته کلیدی بولت‌دار بنویس.",
        "chapters": "بر اساس متن ویدیو، یک فهرست فصل‌بندی منظم با عنوان‌های فارسی دقیق و خلاصه هر بخش بساز.",
        "notes": "محتوای این ویدیو را تبدیل به یک جزوه آموزشی تمیز، نکته‌برداری‌شده و قابل مرور به زبان فارسی کن.",
        "qa": f"تاریخچه گفتگوی قبلی:\n{json.dumps(req.history[-6:], ensure_ascii=False)}\n\nسوال جدید کاربر: {req.question or 'درباره این ویدیو توضیح بده'}",
    }
    instruction = prompts.get(req.task, prompts["summary"])
    system = "تو دستیار هوشمند تحلیل ویدیو هستی. پاسخ‌هایت دقیق، کاربردی و به فارسی روان است."

    try:
        answer = await asyncio.to_thread(_gemini_generate_sync, req.api_key, f"{instruction}\n\n---\n{context_text}", system)
        return {"ok": True, "answer": answer, "has_transcript": bool(transcript)}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e)[:260])
