import os
import re
import shutil
import tempfile
from urllib.parse import quote

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

app = FastAPI(title="Smart Video Downloader API")

# فعال‌سازی CORS برای ارتباط بدون خطا با اپلیکیشن و Vercel
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class InfoRequest(BaseModel):
    url: str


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
    return (extractor.split(":")[0].lower() if extractor else "other")


@app.get("/")
def health_check():
    return {"status": "ok", "message": "Video Downloader API is running"}


@app.post("/api/info")
def get_video_info(req: InfoRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="لینک ویدیو نمی‌تواند خالی باشد.")

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise HTTPException(status_code=404, detail="اطلاعاتی برای این لینک پیدا نشد.")

            if "entries" in info and info["entries"]:
                info = info["entries"][0]

            # استخراج کیفیت‌های استاندارد موجود
            standard_heights = {1080, 720, 480, 360}
            found_heights = set()
            for fmt in info.get("formats") or []:
                height = fmt.get("height")
                vcodec = fmt.get("vcodec")
                if isinstance(height, int) and vcodec != "none":
                    for target in standard_heights:
                        if abs(height - target) <= 20:
                            found_heights.add(target)

            sorted_qualities = [str(h) for h in sorted(found_heights, reverse=True)]
            qualities = ["best"] + sorted_qualities + ["audio"]

            return {
                "title": info.get("title") or "ویدیو بدون عنوان",
                "thumbnail": info.get("thumbnail") or "",
                "duration": int(info.get("duration") or 0),
                "platform": detect_platform(url, info.get("extractor_key") or ""),
                "uploader": info.get("uploader") or info.get("channel") or "",
                "url": url,
                "qualities": qualities,
            }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"خطا در بررسی لینک: {str(e)}")


@app.get("/api/download")
def download_video(
    url: str = Query(..., description="لینک ویدیو"),
    quality: str = Query("best", description="کیفیت انتخابی مثل best، 1080 یا audio"),
):
    url = url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="لینک ویدیو ارسال نشده است.")

    tmp_dir = tempfile.mkdtemp(prefix="dl_")
    output_template = os.path.join(tmp_dir, "media.%(ext)s")

    ydl_opts = {
        "outtmpl": output_template,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }

    if quality == "audio":
        ydl_opts["format"] = "bestaudio/best"
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    elif quality.isdigit():
        h = int(quality)
        ydl_opts["format"] = (
            f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
        )
        ydl_opts["merge_output_format"] = "mp4"
    else:
        ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
        ydl_opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            title = info.get("title") or "video"

        files = [
            os.path.join(tmp_dir, f)
            for f in os.listdir(tmp_dir)
            if os.path.isfile(os.path.join(tmp_dir, f)) and not f.endswith(".part")
        ]
        if not files:
            raise HTTPException(status_code=500, detail="فایل دانلودشده پیدا نشد.")

        file_path = max(files, key=os.path.getsize)
        ext = os.path.splitext(file_path)[1] or (".mp3" if quality == "audio" else ".mp4")

        # پاک‌سازی نام فایل برای جلوگیری از خطا در نام‌های فارسی
        safe_title = re.sub(r'[\\/*?:"<>|\r\n]+', "", title).strip()[:80] or "video"
        ascii_fallback = f"download{ext}"
        encoded_filename = quote(f"{safe_title}{ext}")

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
