import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from typing import Optional
from urllib.parse import quote

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask
from yt_dlp.utils import download_range_func

app = FastAPI(title="Smart Video Downloader API v2")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

RUNTIME_COOKIE_PATH = "/tmp/runtime_cookies.txt"


class InfoRequest(BaseModel):
    url: str


class CookiesRequest(BaseModel):
    cookies: str = ""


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


@app.api_route("/", methods=["GET", "HEAD"])
def root_health():
    content, source = get_cookies_text()
    return {
        "status": "ok",
        "message": "Video Downloader API v2 is running",
        "cookies_configured": bool(content),
        "cookies_source": source,
    }


@app.get("/api/health")
def api_health():
    content, source = get_cookies_text()
    return {
        "status": "ok",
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


@app.post("/api/info")
def get_video_info(req: InfoRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="لینک ویدیو نمی‌تواند خالی باشد.")

    tmp_dir = tempfile.mkdtemp(prefix="info_")
    try:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
        }
        cookie_file = prepare_cookie_file(tmp_dir)
        if cookie_file:
            ydl_opts["cookiefile"] = cookie_file

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise HTTPException(status_code=404, detail="اطلاعاتی برای این لینک پیدا نشد.")

            if "entries" in info and info["entries"]:
                info = info["entries"][0]

            duration = float(info.get("duration") or 0)
            formats = info.get("formats") or []

            # تخمین حجم بهترین صدا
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

            # تخمین حجم برای کیفیت best
            best_size = None
            if sorted_heights:
                best_size = height_sizes.get(sorted_heights[0])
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
                "label": "فقط صوت (MP3)",
                "size_bytes": int(best_audio_size) if best_audio_size else None,
                "size_text": audio_text,
            })

            return {
                "title": info.get("title") or "ویدیو بدون عنوان",
                "thumbnail": info.get("thumbnail") or "",
                "duration": int(duration),
                "platform": detect_platform(url, info.get("extractor_key") or ""),
                "uploader": info.get("uploader") or info.get("channel") or "",
                "url": url,
                "qualities": qualities,
                "sizes": sizes,
                "quality_details": quality_details,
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

        safe_title = re.sub(r'[\\/*?:"<>|\r\n]+', "", title).strip()[:60] or "cover"
        encoded_name = quote(f"{safe_title}{ext}")

        return Response(
            content=data,
            media_type=content_type,
            headers={
                "Content-Disposition": (
                    f'attachment; filename="cover{ext}"; '
                    f"filename*=UTF-8''{encoded_name}"
                )
            },
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"خطا در دانلود کاور: {str(e)}")


@app.get("/api/download")
def download_video(
    url: str = Query(..., description="لینک ویدیو"),
    quality: str = Query("best", description="کیفیت انتخابی مثل best، 1080 یا audio"),
    start: Optional[str] = Query(None, description="زمان شروع برش مثل 00:20"),
    end: Optional[str] = Query(None, description="زمان پایان برش مثل 01:10"),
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

    should_trim = start_sec is not None or end_sec is not None

    tmp_dir = tempfile.mkdtemp(prefix="dl_")
    output_template = os.path.join(tmp_dir, "media.%(ext)s")

    def build_ydl_opts(use_ranges: bool) -> dict:
        opts = {
            "outtmpl": output_template,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }
        cookie_file = prepare_cookie_file(tmp_dir)
        if cookie_file:
            opts["cookiefile"] = cookie_file

        if quality == "audio":
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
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
                    info = info["entries"][0]
                title = info.get("title") or "video"
                trimmed_by_ytdlp = should_trim
        except Exception:
            if not should_trim:
                raise
            # روش جایگزین در صورت عدم پشتیبانی سایت از برش مستقیم
            for fname in os.listdir(tmp_dir):
                if fname != "cookies.txt":
                    try:
                        os.remove(os.path.join(tmp_dir, fname))
                    except OSError:
                        pass
            with yt_dlp.YoutubeDL(build_ydl_opts(use_ranges=False)) as ydl:
                info = ydl.extract_info(url, download=True)
                if "entries" in info and info["entries"]:
                    info = info["entries"][0]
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
        ext = os.path.splitext(file_path)[1] or (".mp3" if quality == "audio" else ".mp4")

        # اگر برش در مرحله yt-dlp انجام نشده بود، با ffmpeg برش بزن
        if should_trim and not trimmed_by_ytdlp:
            trimmed_path = os.path.join(tmp_dir, f"trimmed{ext}")
            cmd = ["ffmpeg", "-y"]
            if start_sec is not None:
                cmd += ["-ss", str(start_sec)]
            cmd += ["-i", file_path]
            if end_sec is not None:
                dur = end_sec - (start_sec or 0.0)
                cmd += ["-t", str(dur)]
            if ext.lower() == ".mp3":
                cmd += ["-c:a", "libmp3lame", "-b:a", "192k", trimmed_path]
            else:
                cmd += ["-c", "copy", trimmed_path]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            file_path = trimmed_path

        suffix = "_clip" if should_trim else ""
        safe_title = re.sub(r'[\\/*?:"<>|\r\n]+', "", title).strip()[:75] or "video"
        ascii_fallback = f"download{suffix}{ext}"
        encoded_filename = quote(f"{safe_title}{suffix}{ext}")

        media_type = "audio/mpeg" if ext.lower() == ".mp3" else "video/mp4"
        headers = {
            "Content-Disposition": (
                f'attachment; filename="{ascii_fallback}"; '
                f"filename*=UTF-8''{encoded_filename}"
            )
        }

        return FileResponse(
            path=file_path,
            media_type=media_type,
            headers=headers,
            background=BackgroundTask(shutil.rmtree, tmp_dir, True),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=f"خطا در دانلود فایل: {str(e)}")
