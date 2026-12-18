import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

app = FastAPI(title="Media Downloader API")

API_KEY = os.getenv("API_KEY", "")


class DownloadRequest(BaseModel):
    url: str
    format: str = "video"


def cleanup(path):
    shutil.rmtree(path, ignore_errors=True)


@app.get("/")
def home():
    return {"status": "online", "service": "Media Downloader"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/download")
def download(
    request: DownloadRequest,
    x_api_key: str = Header(default="")
):
    if not API_KEY or x_api_key != API_KEY:
        raise HTTPException(401, "Invalid API key")

    url = request.url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "Invalid URL")

    if request.format not in ("video", "audio", "original"):
        raise HTTPException(400, "Invalid format")

    folder = Path(tempfile.mkdtemp(prefix="media_"))
    options = {
        "outtmpl": str(folder / "%(title).80s_%(id)s.%(ext)s"),
        "noplaylist": False,
        "ignoreerrors": True,
        "max_downloads": 20,
        "restrictfilenames": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 2,
        "format": "bestvideo+bestaudio/best",
    }

    if request.format == "audio":
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])

        files = [
            p for p in folder.iterdir()
            if p.is_file() and not p.name.endswith(".part")
        ]

        if not files:
            raise HTTPException(
                422, "No downloadable media found"
            )

        if len(files) == 1:
            file = files[0]
            return FileResponse(
                file,
                filename=file.name,
                background=BackgroundTask(cleanup, folder)
            )

        archive = folder / "media_collection.zip"
        with zipfile.ZipFile(
            archive, "w", zipfile.ZIP_DEFLATED
        ) as z:
            for file in files:
                z.write(file, file.name)

        return FileResponse(
            archive,
            filename="media_collection.zip",
            media_type="application/zip",
            background=BackgroundTask(cleanup, folder)
        )

    except HTTPException:
        cleanup(folder)
        raise

    except Exception as error:
        cleanup(folder)
        raise HTTPException(
            422, f"Download failed: {str(error)[:250]}"
        )
