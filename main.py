import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from typing import Optional
from urllib.parse import parse_qs, quote, urlparse

import yt_dlp
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask
from yt_dlp.utils import download_range_func

app = FastAPI(title="Smart Video Downloader & Media Toolbox API v3")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

RUNTIME_COOKIE_PATH = "/tmp/runtime_cookies.txt"
MAX_UPLOAD_BYTES = 60 * 1024 * 1024  # محدودیت ۶۰ مگابایت برای حفظ پایداری رم سرور رایگان


class InfoRequest(BaseModel):
    url: str


class CookiesRequest(BaseModel):
    cookies: str = ""


class TranscriptRequest(BaseModel):
    url: str
    lang: str = "fa"


class SummarizeRequest(BaseModel):
    url: Optional[str] = None
    text: Optional[str] = None
    api_key: str
    lang: str = "fa"
    model: str = "gemini-2.5-flash"


def normalize_digits(text: str) -> str:
    persian_to_en = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return text.translate(persian_to_en)


def parse_time_to_seconds(value: Optional[str]) -> Optional[float]:
    if not value or not value.strip():
        return None
    cleaned = normalize_digits(value.strip())
    if re.fullmatch(r"\d+(\.\d+)?", cleaned):
        return float(cleaned)
    parts = cleaned.split(":")
    if len(parts) not in (2, 3):
        raise ValueError("فرمت زمان نامعتبر است. مثال درست: 01:30 یا 00:01:30")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        raise ValueError("فرمت زمان باید عددی باشد (مثل 00:25).")
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def format_size(size_bytes: Optional[float]) -> Optional[str]:
    if not size_bytes or size_bytes <= 0:
        return None
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit in ("B", "KB"):
                return f"{int(round(size))} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return None


def estimate_fmt_size(fmt: dict, duration: float) -> Optional[float]:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size and size > 0:
        return float(size)
    bitrate = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if bitrate and duration > 0:
        return float(bitrate) * 1000.0 / 8.0 * duration
    return None


def get_cookies_text() -> tuple[Optional[str], str]:
    if os.path.isfile(RUNTIME_COOKIE_PATH):
        try:
            with open(RUNTIME_COOKIE_PATH, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    return content, "runtime"
        except OSError:
            pass

    env_cookies = os.environ.get("COOKIES_TXT", "").strip()
    if env_cookies:
        return env_cookies, "env"

    if os.path.isfile("/app/cookies.txt"):
        try:
            with open("/app/cookies.txt", "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    return content, "file"
        except OSError:
            pass

    return None, "none"


def prepare_cookie_file(tmp_dir: str) -> Optional[str]:
    content, _ = get_cookies_text()
    if not content:
        return None
    cookie_path = os.path.join(tmp_dir, "cookies.txt")
    with open(cookie_path, "w", encoding="utf-8") as f:
        f.write(content)
    return cookie_path


def detect_platform(url: str, extractor: str = "") -> str:
    combined = f"{extractor} {url}".lower()
    if "youtube" in combined or "youtu.be" in combined:
        return "youtube"
    if "instagram" in combined:
        return "instagram"
    if "tiktok" in combined:
        return "tiktok"
    if "twitter" in combined or "x.com" in combined:
        return "x"
    if "aparat" in combined:
        return "aparat"
    return extractor.split(":")[0].lower() if extractor else "other"


def is_explicit_playlist_url(url: str) -> bool:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    path = parsed.path.lower()
    if "/playlist" in path and "list" in qs:
        return True
    if "list" in qs and "v" not in qs and "youtu.be" not in parsed.netloc.lower():
        return True
    return False


def extract_hashtags(info: dict) -> list[str]:
    seen = set()
    result = []
    raw_tags = info.get("tags") or []
    desc = info.get("description") or ""
    desc_hashtags = re.findall(r"#[\w\u0600-\u06FF]+", desc)

    for tag in list(desc_hashtags) + list(raw_tags):
        clean = str(tag).strip()
        if not clean:
            continue
        formatted = clean if clean.startswith("#") else f"#{clean.replace(' ', '_')}"
        key = formatted.lower()
        if key not in seen:
            seen.add(key)
            result.append(formatted)
        if len(result) >= 25:
            break
    return result


def build_attachment_headers(title: str, ext: str, fallback_base: str = "download") -> dict:
    safe_title = re.sub(r'[\\/*?:"<>|\r\n]+', "", title).strip()[:75] or fallback_base
    encoded_name = quote(f"{safe_title}{ext}")
    return {
        "Content-Disposition": (
            f'attachment; filename="{fallback_base}{ext}"; '
            f"filename*=UTF-8''{encoded_name}"
        )
    }


def save_upload_file(upload_file: UploadFile, dest_path: str) -> None:
    total = 0
    with open(dest_path, "wb") as out:
        while True:
            chunk = upload_file.file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="حجم فایل انتخابی نباید بیشتر از ۶۰ مگابایت باشد.",
                )
            out.write(chunk)


def parse_subtitle_content(raw_text: str) -> tuple[list[dict], str]:
    segments = []
    blocks = re.split(r"\r?\n\r?\n+", raw_text.strip())
    last_text = ""

    time_pattern = re.compile(
        r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,]\d{3}\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,]\d{3}"
    )

    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if lines[0].startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue

        time_label = None
        text_lines = []
        for line in lines:
            m = time_pattern.search(line)
            if m:
                h = m.group(1)
                mm = m.group(2)
                ss = m.group(3)
                time_label = f"{int(h):02d}:{mm}:{ss}" if h and int(h) > 0 else f"{mm}:{ss}"
                continue
            if re.fullmatch(r"\d+", line) and time_label is None:
                continue
            cleaned = re.sub(r"<[^>]+>", "", line)
            cleaned = re.sub(r"&nbsp;", " ", cleaned)
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            if cleaned:
                text_lines.append(cleaned)

        if not time_label or not text_lines:
            continue

        text = " ".join(text_lines).strip()
        if not text or text == last_text:
            continue
        if last_text and text.startswith(last_text):
            diff = text[len(last_text):].strip()
            if not diff:
                continue
            text = diff
        last_text = text
        segments.append({"time": time_label, "text": text})

    full_text = "\n".join(seg["text"] for seg in segments)
    return segments, full_text


def fetch_transcript_internal(url: str, lang: str = "fa") -> dict:
    tmp_dir = tempfile.mkdtemp(prefix="sub_")
    try:
        lang = (lang or "fa").strip().lower()
        fallback_langs = []
        for code in [lang, "fa", "en", "en-orig", "ar"]:
            if code and code not in fallback_langs:
                fallback_langs.append(code)

        cookie_file = prepare_cookie_file(tmp_dir)
        sub_file = None
        chosen_lang = lang
        video_title = "ویدیو"

        for candidate in fallback_langs:
            out_tmpl = os.path.join(tmp_dir, f"sub_{candidate}.%(ext)s")
            opts = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": [candidate],
                "subtitlesformat": "vtt/srt/best",
                "outtmpl": out_tmpl,
            }
            if cookie_file:
                opts["cookiefile"] = cookie_file

            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if info:
                        if "entries" in info and info["entries"]:
                            info = info["entries"][0]
                        video_title = info.get("title") or video_title
            except Exception:
                continue

            found = [
                os.path.join(tmp_dir, f)
                for f in os.listdir(tmp_dir)
                if f.startswith(f"sub_{candidate}.") and (f.endswith(".vtt") or f.endswith(".srt"))
            ]
            if found:
                sub_file = found[0]
                chosen_lang = candidate
                break

        if not sub_file:
            raise HTTPException(
                status_code=404,
                detail="زیرنویس یا متن قابل استخراجی برای این ویدیو پیدا نشد.",
            )

        with open(sub_file, "r", encoding="utf-8", errors="ignore") as f:
            raw = f.read()

        segments, full_text = parse_subtitle_content(raw)
        if not full_text.strip():
            raise HTTPException(status_code=404, detail="متن زیرنویس این ویدیو خالی است.")

        return {
            "title": video_title,
            "lang": chosen_lang,
            "segments": segments[:1500],
            "full_text": full_text,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.api_route("/", methods=["GET", "HEAD"])
def root_health():
    content, source = get_cookies_text()
    return {
        "status": "ok",
        "version": "3.0",
        "message": "Video Downloader & Media Toolbox API v3 is running",
        "cookies_configured": bool(content),
        "cookies_source": source,
    }


@app.get("/api/health")
def api_health():
    content, source = get_cookies_text()
    return {
        "status": "ok",
        "version": "3.0",
        "cookies_configured": bool(content),
        "cookies_source": source,
    }


@app.post("/api/cookies")
def save_cookies(req: CookiesRequest):
    text = (req.cookies or "").strip()
    if not text:
        if os.path.exists(RUNTIME_COOKIE_PATH):
            os.remove(RUNTIME_COOKIE_PATH)
        content, source = get_cookies_text()
        return {
            "status": "cleared",
            "cookies_configured": bool(content),
            "cookies_source": source,
        }

    with open(RUNTIME_COOKIE_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    return {
        "status": "saved",
        "cookies_configured": True,
        "cookies_source": "runtime",
    }


@app.get("/api/search")
def search_youtube(
    q: str = Query(..., min_length=1, description="عبارت جستجو"),
    limit: int = Query(8, ge=1, le=15),
):
    tmp_dir = tempfile.mkdtemp(prefix="search_")
    try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }
        cookie_file = prepare_cookie_file(tmp_dir)
        if cookie_file:
            opts["cookiefile"] = cookie_file

        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(f"ytsearch{limit}:{q.strip()}", download=False)

        results = []
        for entry in (data or {}).get("entries") or []:
            if not entry:
                continue
            vid_id = entry.get("id")
            vid_url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else "")
            if vid_url and not vid_url.startswith("http"):
                vid_url = f"https://www.youtube.com/watch?v={vid_url}"

            thumb = ""
            thumbs = entry.get("thumbnails") or []
            if thumbs:
                thumb = thumbs[-1].get("url") or ""
            elif vid_id:
                thumb = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"

            results.append({
                "id": vid_id or "",
                "title": entry.get("title") or "بدون عنوان",
                "url": vid_url,
                "thumbnail": thumb,
                "duration": int(entry.get("duration") or 0),
                "uploader": entry.get("uploader") or entry.get("channel") or "",
                "view_count": entry.get("view_count"),
            })

        return {"query": q, "results": results}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"خطا در جستجو: {str(e)}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.post("/api/info")
def get_video_info(req: InfoRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="لینک ویدیو نمی‌تواند خالی باشد.")

    tmp_dir = tempfile.mkdtemp(prefix="info_")
    try:
        explicit_playlist = is_explicit_playlist_url(url)
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": not explicit_playlist,
            "skip_download": True,
        }
        if explicit_playlist:
            ydl_opts["extract_flat"] = "in_playlist"
            ydl_opts["playlistend"] = 40

        cookie_file = prepare_cookie_file(tmp_dir)
        if cookie_file:
            ydl_opts["cookiefile"] = cookie_file

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise HTTPException(status_code=404, detail="اطلاعاتی برای این لینک پیدا نشد.")

        # حالت پلی‌لیست کامل (مثل پلی‌لیست یوتیوب)
        raw_entries = [e for e in (info.get("entries") or []) if e]
        if explicit_playlist and raw_entries:
            playlist_items = []
            for idx, entry in enumerate(raw_entries[:40], start=1):
                vid_id = entry.get("id") or ""
                item_url = entry.get("webpage_url") or entry.get("url") or ""
                if item_url and not item_url.startswith("http") and vid_id:
                    item_url = f"https://www.youtube.com/watch?v={vid_id}"
                thumb = entry.get("thumbnail") or ""
                if not thumb and entry.get("thumbnails"):
                    thumb = entry["thumbnails"][-1].get("url") or ""
                elif not thumb and vid_id and "youtube" in url.lower():
                    thumb = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
                playlist_items.append({
                    "index": idx,
                    "title": entry.get("title") or f"ویدیو {idx}",
                    "url": item_url or url,
                    "thumbnail": thumb,
                    "duration": int(entry.get("duration") or 0),
                    "uploader": entry.get("uploader") or entry.get("channel") or "",
                })

            first_thumb = playlist_items[0]["thumbnail"] if playlist_items else ""
            return {
                "title": info.get("title") or "پلی‌لیست ویدیو",
                "thumbnail": info.get("thumbnail") or first_thumb,
                "duration": sum(i["duration"] for i in playlist_items),
                "platform": detect_platform(url, info.get("extractor_key") or ""),
                "uploader": info.get("uploader") or info.get("channel") or "",
                "url": url,
                "is_playlist": True,
                "is_carousel": False,
                "entries": playlist_items,
                "qualities": ["best", "720", "audio"],
                "sizes": {},
                "description": (info.get("description") or "")[:2000],
                "hashtags": extract_hashtags(info),
                "subtitles": [],
                "has_auto_subs": False,
            }

        # حالت پست چنداسلایدی (مثل اسلایدر اینستاگرام)
        carousel_entries = []
        if raw_entries:
            if len(raw_entries) > 1:
                for idx, entry in enumerate(raw_entries, start=1):
                    carousel_entries.append({
                        "index": idx,
                        "title": entry.get("title") or f"اسلاید {idx}",
                        "url": entry.get("webpage_url") or url,
                        "thumbnail": entry.get("thumbnail") or "",
                        "duration": int(entry.get("duration") or 0),
                        "playlist_item": idx,
                    })
            info = raw_entries[0]

        duration = float(info.get("duration") or 0)
        formats = info.get("formats") or []

        best_audio_size = None
        audio_candidates = [
            f for f in formats
            if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")
        ]
        if audio_candidates:
            audio_sizes = [estimate_fmt_size(f, duration) for f in audio_candidates]
            audio_sizes = [s for s in audio_sizes if s]
            if audio_sizes:
                best_audio_size = max(audio_sizes)
        if not best_audio_size and duration > 0:
            best_audio_size = 192 * 1000 / 8 * duration

        standard_heights = [1080, 720, 480, 360]
        height_sizes: dict[int, Optional[float]] = {}

        for fmt in formats:
            height = fmt.get("height")
            vcodec = fmt.get("vcodec")
            if not isinstance(height, int) or vcodec == "none":
                continue
            for target in standard_heights:
                if abs(height - target) <= 20:
                    sz = estimate_fmt_size(fmt, duration)
                    if sz and fmt.get("acodec") in (None, "none") and best_audio_size:
                        sz += best_audio_size
                    prev = height_sizes.get(target)
                    if target not in height_sizes or (sz and (not prev or sz > prev)):
                        height_sizes[target] = sz

        sorted_heights = sorted(height_sizes.keys(), reverse=True)
        sorted_qualities = [str(h) for h in sorted_heights]
        qualities = ["best"] + sorted_qualities + ["audio"]

        best_size = height_sizes.get(sorted_heights[0]) if sorted_heights else None
        if not best_size:
            best_size = info.get("filesize") or info.get("filesize_approx")
            if not best_size and formats:
                all_sizes = [estimate_fmt_size(f, duration) for f in formats if f.get("vcodec") != "none"]
                all_sizes = [s for s in all_sizes if s]
                if all_sizes:
                    best_size = max(all_sizes)

        sizes: dict[str, Optional[str]] = {}
        quality_details = []

        best_text = format_size(best_size)
        sizes["best"] = best_text
        quality_details.append({
            "id": "best",
            "label": "بهترین کیفیت",
            "size_bytes": int(best_size) if best_size else None,
            "size_text": best_text,
        })

        for h in sorted_heights:
            q_str = str(h)
            s_val = height_sizes.get(h)
            s_text = format_size(s_val)
            sizes[q_str] = s_text
            quality_details.append({
                "id": q_str,
                "label": f"{q_str}p",
                "size_bytes": int(s_val) if s_val else None,
                "size_text": s_text,
            })

        audio_text = format_size(best_audio_size)
        sizes["audio"] = audio_text
        quality_details.append({
            "id": "audio",
            "label": "فقط صوت",
            "size_bytes": int(best_audio_size) if best_audio_size else None,
            "size_text": audio_text,
        })

        manual_subs = list((info.get("subtitles") or {}).keys())
        auto_subs = list((info.get("automatic_captions") or {}).keys())
        preferred_langs = ["fa", "en", "ar", "de", "fr", "tr", "es"]
        available_subs = [l for l in preferred_langs if l in manual_subs or l in auto_subs]
        for l in manual_subs:
            if l not in available_subs and len(available_subs) < 10:
                available_subs.append(l)

        return {
            "title": info.get("title") or "ویدیو بدون عنوان",
            "thumbnail": info.get("thumbnail") or "",
            "duration": int(duration),
            "platform": detect_platform(url, info.get("extractor_key") or ""),
            "uploader": info.get("uploader") or info.get("channel") or "",
            "url": url,
            "is_playlist": False,
            "is_carousel": len(carousel_entries) > 1,
            "entries": carousel_entries,
            "qualities": qualities,
            "sizes": sizes,
            "quality_details": quality_details,
            "description": (info.get("description") or "")[:3000],
            "hashtags": extract_hashtags(info),
            "subtitles": available_subs,
            "has_auto_subs": bool(auto_subs),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"خطا در بررسی لینک: {str(e)}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/api/thumbnail")
def download_thumbnail(
    url: str = Query(..., description="آدرس تصویر کاور"),
    title: str = Query("cover", description="نام فایل"),
):
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="آدرس کاور معتبر نیست.")

    try:
        req = urllib.request.Request(
            clean_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read()
            content_type = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()

        ext = ".jpg"
        if "png" in content_type:
            ext = ".png"
        elif "webp" in content_type:
            ext = ".webp"

        return Response(
            content=data,
            media_type=content_type,
            headers=build_attachment_headers(title, ext, "cover"),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"خطا در دانلود کاور: {str(e)}")


@app.get("/api/subtitles")
def download_subtitles(
    url: str = Query(..., description="لینک ویدیو"),
    lang: str = Query("fa", description="کد زبان زیرنویس مثل fa یا en"),
):
    tmp_dir = tempfile.mkdtemp(prefix="srt_")
    try:
        cookie_file = prepare_cookie_file(tmp_dir)
        out_tmpl = os.path.join(tmp_dir, "subtitle.%(ext)s")
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": [lang.strip().lower()],
            "subtitlesformat": "srt/vtt/best",
            "postprocessors": [{"key": "FFmpegSubtitlesConvertor", "format": "srt"}],
            "outtmpl": out_tmpl,
        }
        if cookie_file:
            opts["cookiefile"] = cookie_file

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url.strip(), download=True)
            if info and "entries" in info and info["entries"]:
                info = info["entries"][0]
            title = (info or {}).get("title") or "subtitle"

        srt_files = [
            os.path.join(tmp_dir, f)
            for f in os.listdir(tmp_dir)
            if f.endswith(".srt") or f.endswith(".vtt")
        ]
        if not srt_files:
            raise HTTPException(
                status_code=404,
                detail=f"زیرنویس با زبان ({lang}) برای این ویدیو موجود نیست.",
            )

        sub_path = sorted(srt_files, key=lambda p: 0 if p.endswith(".srt") else 1)[0]
        ext = os.path.splitext(sub_path)[1] or ".srt"

        return FileResponse(
            path=sub_path,
            media_type="text/plain; charset=utf-8",
            headers=build_attachment_headers(f"{title}_{lang}", ext, "subtitle"),
            background=BackgroundTask(shutil.rmtree, tmp_dir, True),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"خطا در دانلود زیرنویس: {str(e)}")


@app.post("/api/transcript")
def get_transcript(req: TranscriptRequest):
    if not req.url.strip():
        raise HTTPException(status_code=400, detail="لینک ویدیو خالی است.")
    return fetch_transcript_internal(req.url.strip(), req.lang)


@app.post("/api/summarize")
def summarize_video(req: SummarizeRequest):
    api_key = (req.api_key or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="لطفاً ابتدا کلید رایگان Gemini API را در تنظیمات وارد کنید.")

    text = (req.text or "").strip()
    title = ""
    if not text:
        if not req.url or not req.url.strip():
            raise HTTPException(status_code=400, detail="لینک یا متن ویدیو برای خلاصه‌سازی ارسال نشده است.")
        tr = fetch_transcript_internal(req.url.strip(), req.lang)
        text = tr["full_text"]
        title = tr["title"]

    excerpt = text[:18000]
    prompt = (
        "متن زیر زیرنویس یک ویدیو است. آن را به فارسی روان، شفاف و ساختاریافته خلاصه کن:\n"
        "۱. یک پاراگراف کوتاه درباره موضوع اصلی ویدیو.\n"
        "۲. لیست نکات کلیدی و مهم ویدیو به صورت بولت‌پوینت.\n"
        "۳. نتیجه‌گیری نهایی در ۲ جمله.\n\n"
        f"عنوان ویدیو: {title}\n\n"
        f"متن:\n{excerpt}"
    )

    model_name = re.sub(r"[^a-zA-Z0-9._-]", "", req.model or "gemini-2.5-flash")
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={quote(api_key)}"
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.4},
    }).encode("utf-8")

    http_req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(http_req, timeout=35) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        candidates = body.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        summary = "".join(p.get("text", "") for p in parts).strip()
        if not summary:
            raise HTTPException(status_code=500, detail="پاسخی از هوش مصنوعی دریافت نشد.")
        return {"title": title, "summary": summary}
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="ignore")
        raise HTTPException(
            status_code=400,
            detail=f"خطای سرویس Gemini API (کد {he.code}). کلید API را بررسی کنید. {err_body[:180]}",
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"خطا در خلاصه‌سازی: {str(e)}")


@app.get("/api/download")
def download_video(
    url: str = Query(..., description="لینک ویدیو"),
    quality: str = Query("best", description="کیفیت: best، 1080، 720، 480، 360، audio یا gif"),
    start: Optional[str] = Query(None, description="زمان شروع مثل 00:20"),
    end: Optional[str] = Query(None, description="زمان پایان مثل 01:10"),
    audio_format: str = Query("mp3", description="فرمت صدا: mp3 یا m4a"),
    audio_bitrate: str = Query("192", description="کیفیت صدا: 128، 192 یا 320"),
    sponsorblock: bool = Query(False, description="حذف خودکار تبلیغات و اسپانسر یوتیوب"),
    playlist_item: Optional[int] = Query(None, ge=1, description="شماره اسلاید در پست چندتایی"),
):
    url = url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="لینک ویدیو ارسال نشده است.")

    try:
        start_sec = parse_time_to_seconds(start)
        end_sec = parse_time_to_seconds(end)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    if start_sec is not None and start_sec < 0:
        raise HTTPException(status_code=400, detail="زمان شروع نمی‌تواند منفی باشد.")
    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise HTTPException(status_code=400, detail="زمان پایان باید بزرگ‌تر از زمان شروع باشد.")

    is_gif = quality.lower() == "gif"
    if is_gif:
        if start_sec is None:
            start_sec = 0.0
        if end_sec is None or (end_sec - start_sec) > 15:
            end_sec = start_sec + 10.0

    should_trim = start_sec is not None or end_sec is not None
    clean_audio_fmt = "m4a" if audio_format.lower() == "m4a" else "mp3"
    clean_bitrate = audio_bitrate if audio_bitrate in ("128", "192", "320") else "192"

    tmp_dir = tempfile.mkdtemp(prefix="dl_")
    output_template = os.path.join(tmp_dir, "media.%(ext)s")

    def build_ydl_opts(use_ranges: bool) -> dict:
        opts = {
            "outtmpl": output_template,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": playlist_item is None,
        }
        if playlist_item is not None:
            opts["playlist_items"] = str(playlist_item)

        cookie_file = prepare_cookie_file(tmp_dir)
        if cookie_file:
            opts["cookiefile"] = cookie_file

        postprocessors = []

        if quality == "audio":
            opts["format"] = "bestaudio/best"
            postprocessors.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": clean_audio_fmt,
                "preferredquality": clean_bitrate,
            })
        elif is_gif:
            opts["format"] = "bestvideo[height<=480][ext=mp4]/best[height<=480]/best"
            opts["merge_output_format"] = "mp4"
        elif quality.isdigit():
            h = int(quality)
            opts["format"] = (
                f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
            )
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
            opts["merge_output_format"] = "mp4"

        if sponsorblock and not should_trim and ("youtube" in url.lower() or "youtu.be" in url.lower()):
            sb_cats = ["sponsor", "selfpromo", "interaction", "intro", "outro"]
            postprocessors.append({"key": "SponsorBlock", "categories": sb_cats})
            postprocessors.append({"key": "ModifyChapters", "remove_sponsor_segments": sb_cats})

        if postprocessors:
            opts["postprocessors"] = postprocessors

        if use_ranges and should_trim:
            s = start_sec if start_sec is not None else 0.0
            e = end_sec if end_sec is not None else float("inf")
            opts["download_ranges"] = download_range_func(None, [(s, e)])
            opts["force_keyframes_at_cuts"] = True

        return opts

    try:
        trimmed_by_ytdlp = False
        try:
            with yt_dlp.YoutubeDL(build_ydl_opts(use_ranges=should_trim)) as ydl:
                info = ydl.extract_info(url, download=True)
                if "entries" in info and info["entries"]:
                    entries = [e for e in info["entries"] if e]
                    info = entries[0] if entries else info
                title = info.get("title") or "video"
                trimmed_by_ytdlp = should_trim
        except Exception:
            if not should_trim:
                raise
            for fname in os.listdir(tmp_dir):
                if fname != "cookies.txt":
                    try:
                        os.remove(os.path.join(tmp_dir, fname))
                    except OSError:
                        pass
            with yt_dlp.YoutubeDL(build_ydl_opts(use_ranges=False)) as ydl:
                info = ydl.extract_info(url, download=True)
                if "entries" in info and info["entries"]:
                    entries = [e for e in info["entries"] if e]
                    info = entries[0] if entries else info
                title = info.get("title") or "video"

        files = [
            os.path.join(tmp_dir, f)
            for f in os.listdir(tmp_dir)
            if os.path.isfile(os.path.join(tmp_dir, f))
            and not f.endswith(".part")
            and f != "cookies.txt"
        ]
        if not files:
            raise HTTPException(status_code=500, detail="فایل دانلودشده پیدا نشد.")

        file_path = max(files, key=os.path.getsize)
        ext = os.path.splitext(file_path)[1] or (f".{clean_audio_fmt}" if quality == "audio" else ".mp4")

        if is_gif:
            gif_path = os.path.join(tmp_dir, "output.gif")
            cmd = ["ffmpeg", "-y", "-threads", "1"]
            if not trimmed_by_ytdlp and start_sec is not None:
                cmd += ["-ss", str(start_sec)]
            cmd += ["-i", file_path]
            if not trimmed_by_ytdlp and end_sec is not None:
                dur = min(15.0, max(1.0, end_sec - (start_sec or 0.0)))
                cmd += ["-t", str(dur)]
            else:
                cmd += ["-t", "15"]
            cmd += [
                "-vf", "fps=10,scale=420:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
                gif_path,
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            file_path = gif_path
            ext = ".gif"
        elif should_trim and not trimmed_by_ytdlp:
            trimmed_path = os.path.join(tmp_dir, f"trimmed{ext}")
            cmd = ["ffmpeg", "-y", "-threads", "1"]
            if start_sec is not None:
                cmd += ["-ss", str(start_sec)]
            cmd += ["-i", file_path]
            if end_sec is not None:
                dur = end_sec - (start_sec or 0.0)
                cmd += ["-t", str(dur)]
            if ext.lower() == ".mp3":
                cmd += ["-c:a", "libmp3lame", "-b:a", f"{clean_bitrate}k", trimmed_path]
            elif ext.lower() == ".m4a":
                cmd += ["-c:a", "aac", "-b:a", f"{clean_bitrate}k", trimmed_path]
            else:
                cmd += ["-c", "copy", trimmed_path]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            file_path = trimmed_path

        suffix = "_gif" if is_gif else ("_clip" if should_trim else "")
        media_map = {
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".gif": "image/gif",
            ".mp4": "video/mp4",
        }
        media_type = media_map.get(ext.lower(), "application/octet-stream")

        return FileResponse(
            path=file_path,
            media_type=media_type,
            headers=build_attachment_headers(f"{title}{suffix}", ext, "download"),
            background=BackgroundTask(shutil.rmtree, tmp_dir, True),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"خطا در دانلود فایل: {str(e)}")


# ==================== جعبه ابزار رسانه (فایل‌های داخل گوشی) ====================

@app.post("/api/tools/video-to-audio")
def tool_video_to_audio(
    file: UploadFile = File(...),
    start: Optional[str] = Form(None),
    end: Optional[str] = Form(None),
    audio_format: str = Form("mp3"),
    bitrate: str = Form("192"),
):
    tmp_dir = tempfile.mkdtemp(prefix="tool_aud_")
    try:
        start_sec = parse_time_to_seconds(start)
        end_sec = parse_time_to_seconds(end)
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise HTTPException(status_code=400, detail="زمان پایان باید بزرگ‌تر از زمان شروع باشد.")

        in_ext = os.path.splitext(file.filename or "video.mp4")[1] or ".mp4"
        in_path = os.path.join(tmp_dir, f"input{in_ext}")
        save_upload_file(file, in_path)

        fmt = "m4a" if audio_format.lower() == "m4a" else "mp3"
        br = bitrate if bitrate in ("128", "192", "320") else "192"
        out_path = os.path.join(tmp_dir, f"ringtone.{fmt}")

        cmd = ["ffmpeg", "-y", "-threads", "1"]
        if start_sec is not None:
            cmd += ["-ss", str(start_sec)]
        cmd += ["-i", in_path]
        if end_sec is not None:
            cmd += ["-t", str(end_sec - (start_sec or 0.0))]
        cmd += ["-vn"]
        if fmt == "mp3":
            cmd += ["-c:a", "libmp3lame", "-b:a", f"{br}k", out_path]
            media_type = "audio/mpeg"
        else:
            cmd += ["-c:a", "aac", "-b:a", f"{br}k", out_path]
            media_type = "audio/mp4"

        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base_name = os.path.splitext(file.filename or "audio")[0]
        return FileResponse(
            path=out_path,
            media_type=media_type,
            headers=build_attachment_headers(f"{base_name}_audio", f".{fmt}", "audio"),
            background=BackgroundTask(shutil.rmtree, tmp_dir, True),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"خطا در استخراج صدا: {str(e)}")


@app.post("/api/tools/compress-video")
def tool_compress_video(
    file: UploadFile = File(...),
    level: str = Form("medium"),  # light | medium | strong
    mute: bool = Form(False),
    start: Optional[str] = Form(None),
    end: Optional[str] = Form(None),
):
    tmp_dir = tempfile.mkdtemp(prefix="tool_cmp_")
    try:
        start_sec = parse_time_to_seconds(start)
        end_sec = parse_time_to_seconds(end)
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise HTTPException(status_code=400, detail="زمان پایان باید بزرگ‌تر از زمان شروع باشد.")

        in_ext = os.path.splitext(file.filename or "video.mp4")[1] or ".mp4"
        in_path = os.path.join(tmp_dir, f"input{in_ext}")
        save_upload_file(file, in_path)

        out_path = os.path.join(tmp_dir, "compressed.mp4")
        crf_map = {"light": "25", "medium": "29", "strong": "34"}
        crf = crf_map.get(level, "29")

        cmd = ["ffmpeg", "-y", "-threads", "1"]
        if start_sec is not None:
            cmd += ["-ss", str(start_sec)]
        cmd += ["-i", in_path]
        if end_sec is not None:
            cmd += ["-t", str(end_sec - (start_sec or 0.0))]

        if level == "strong":
            cmd += ["-vf", "scale='min(720,iw)':-2"]

        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", crf, "-movflags", "+faststart"]
        if mute:
            cmd += ["-an"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "96k"]
        cmd.append(out_path)

        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base_name = os.path.splitext(file.filename or "video")[0]
        tag = "_muted" if mute else "_compressed"
        return FileResponse(
            path=out_path,
            media_type="video/mp4",
            headers=build_attachment_headers(f"{base_name}{tag}", ".mp4", "compressed"),
            background=BackgroundTask(shutil.rmtree, tmp_dir, True),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"خطا در فشرده‌سازی ویدیو: {str(e)}")


@app.post("/api/tools/video-to-gif")
def tool_video_to_gif(
    file: UploadFile = File(...),
    start: Optional[str] = Form("0"),
    end: Optional[str] = Form("10"),
    fps: int = Form(10),
    width: int = Form(420),
):
    tmp_dir = tempfile.mkdtemp(prefix="tool_gif_")
    try:
        start_sec = parse_time_to_seconds(start) or 0.0
        end_sec = parse_time_to_seconds(end)
        dur = 10.0 if end_sec is None else max(1.0, min(15.0, end_sec - start_sec))
        clean_fps = max(5, min(15, fps))
        clean_width = max(240, min(600, width))

        in_ext = os.path.splitext(file.filename or "video.mp4")[1] or ".mp4"
        in_path = os.path.join(tmp_dir, f"input{in_ext}")
        save_upload_file(file, in_path)

        out_path = os.path.join(tmp_dir, "output.gif")
        cmd = [
            "ffmpeg", "-y", "-threads", "1",
            "-ss", str(start_sec), "-t", str(dur), "-i", in_path,
            "-vf", f"fps={clean_fps},scale={clean_width}:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
            out_path,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base_name = os.path.splitext(file.filename or "animation")[0]
        return FileResponse(
            path=out_path,
            media_type="image/gif",
            headers=build_attachment_headers(f"{base_name}_gif", ".gif", "animation"),
            background=BackgroundTask(shutil.rmtree, tmp_dir, True),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"خطا در ساخت GIF: {str(e)}")
