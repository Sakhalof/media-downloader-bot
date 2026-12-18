
import asyncio
import ipaddress
import os
import re
import shutil
import socket
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import yt_dlp
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

API_KEY = os.getenv("API_KEY", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

MAX_TELEGRAM_UPLOAD = 49 * 1024 * 1024
MAX_DOWNLOAD = 100 * 1024 * 1024

URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


class DownloadRequest(BaseModel):
    url: str
    format: str = "video"


def cleanup(folder):
    shutil.rmtree(folder, ignore_errors=True)


def validate_url(url):
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Yanlış link.")

    host = parsed.hostname.lower()

    if host == "localhost" or host.endswith((".local", ".internal")):
        raise ValueError("Bu ünvan qəbul edilmir.")

    try:
        addresses = socket.getaddrinfo(host, None)

        for item in addresses:
            ip = ipaddress.ip_address(item[4][0])

            if not ip.is_global:
                raise ValueError("Bu ünvan təhlükəsiz deyil.")

    except socket.gaierror:
        pass

    return parsed


def download_media(url, folder, mode="video"):
    options = {
        "outtmpl": str(folder / "%(title).70s_%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 40,
        "retries": 2,
        "restrictfilenames": True,
        "format": (
            "bestaudio/best"
            if mode == "audio"
            else "bestvideo+bestaudio/best"
        ),
        "merge_output_format": "mp4",
        "max_filesize": MAX_DOWNLOAD,
    }

    if mode == "audio":
        options["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([url])

    files = [
        p for p in folder.iterdir()
        if p.is_file()
        and not p.name.endswith((".part", ".ytdl"))
    ]

    if not files:
        raise ValueError("Media tapılmadı.")

    return max(files, key=lambda p: p.stat().st_size)


def download_direct(url, folder):
    request = Request(
        url,
        headers={"User-Agent": "Mozilla/5.0"}
    )

    with urlopen(request, timeout=40) as response:
        validate_url(response.geturl())

        content_type = response.headers.get_content_type()

        if not (
            content_type.startswith("image/")
            or content_type.startswith("video/")
        ):
            raise ValueError("Birbaşa şəkil və ya video linki deyil.")

        extension = Path(urlparse(response.geturl()).path).suffix

        if not extension:
            extension = (
                ".jpg" if content_type.startswith("image/")
                else ".mp4"
            )

        path = folder / ("media" + extension)

        total = 0

        with open(path, "wb") as output:
            while True:
                chunk = response.read(1024 * 1024)

                if not chunk:
                    break

                total += len(chunk)

                if total > MAX_DOWNLOAD:
                    raise ValueError("Fayl 100 MB limitini keçir.")

                output.write(chunk)

    return path, content_type


def inspect_link(url):
    validate_url(url)

    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise ValueError("Media tapılmadı.")

    if info.get("entries") is not None:
        raise ValueError("Konkret video linki göndərin.")

    if info.get("formats") or info.get("url"):
        return "video", info.get("title")

    raise ValueError("Dəstəklənən media tapılmadı.")


async def send_file(message, path, media_type):
    if path.stat().st_size > MAX_TELEGRAM_UPLOAD:
        await message.reply_text(
            "Fayl 49 MB limitini keçir. "
            "Telegram vasitəsilə göndərmək mümkün olmadı."
        )
        return

    with open(path, "rb") as file:
        if media_type == "image":
            await message.reply_photo(photo=file)

        elif media_type == "audio":
            await message.reply_audio(
                audio=file,
                filename=path.name
            )

        else:
            await message.reply_video(
                video=file,
                filename=path.name,
                supports_streaming=True
            )


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message

    match = URL_RE.search(message.text or "")

    if not match:
        await message.reply_text("Zəhmət olmasa link göndərin.")
        return

    url = match.group(0).rstrip(".,);]}")

    await message.reply_text("Link yoxlanılır...")

    try:
        # Əvvəlcə birbaşa şəkil linkini yoxlayırıq.
        folder = Path(tempfile.mkdtemp(prefix="media_"))

        try:
            try:
                path, content_type = await asyncio.to_thread(
                    download_direct, url, folder
                )

                if content_type.startswith("image/"):
                    await send_file(message, path, "image")
                    return

                # Birbaşa video tapıldı: istifadəçiyə seçim göstər.
            except Exception:
                path = None

            media_type, title = await asyncio.to_thread(
                inspect_link, url
            )

            if media_type != "video":
                raise ValueError("Video tapılmadı.")

            context.user_data["pending_url"] = url

            keyboard = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🎬 Tam orijinal video",
                        callback_data="original"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🎵 Yalnız musiqi (MP3)",
                        callback_data="audio"
                    )
                ],
            ])

            await message.reply_text(
                f"Video tapıldı: {title or 'Video'}\n"
                "Yükləmə növünü seç:",
                reply_markup=keyboard
            )

        finally:
            cleanup(folder)

    except Exception as error:
        await message.reply_text(
            f"Xəta: {str(error)[:300]}"
        )


async def handle_choice(update, context):
    query = update.callback_query
    await query.answer()

    url = context.user_data.get("pending_url")

    if not url:
        await query.edit_message_text(
            "Link tapılmadı. Yenidən göndərin."
        )
        return

    mode = "audio" if query.data == "audio" else "video"

    await query.edit_message_text(
        "MP3 hazırlanır..." if mode == "audio"
        else "Video yüklənir..."
    )

    folder = Path(tempfile.mkdtemp(prefix="telegram_media_"))

    try:
        path = await asyncio.to_thread(
            download_media, url, folder, mode
        )

        await send_file(query.message, path, mode)

        context.user_data.pop("pending_url", None)

    except Exception as error:
        await query.message.reply_text(
            f"Yükləmə alınmadı: {str(error)[:300]}"
        )

    finally:
        cleanup(folder)


telegram_app = None


@asynccontextmanager
async def lifespan(app):
    global telegram_app

    if TELEGRAM_BOT_TOKEN:
        telegram_app = (
            Application.builder()
            .token(TELEGRAM_BOT_TOKEN)
            .build()
        )

        telegram_app.add_handler(
            CallbackQueryHandler(
                handle_choice,
                pattern="^(original|audio)$"
            )
        )

        telegram_app.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                handle_link
            )
        )

        await telegram_app.initialize()
        await telegram_app.start()
        await telegram_app.updater.start_polling(
            drop_pending_updates=True
        )

    yield

    if telegram_app:
        await telegram_app.updater.stop()
        await telegram_app.stop()
        await telegram_app.shutdown()


app = FastAPI(
    title="Media Downloader API",
    lifespan=lifespan
)


@app.get("/")
def home():
    return {
        "status": "online",
        "service": "Media Downloader",
        "telegram_bot": (
            "enabled" if TELEGRAM_BOT_TOKEN
            else "token_missing"
        )
    }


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

    try:
        validate_url(request.url)
    except ValueError as error:
        raise HTTPException(400, str(error))

    if request.format not in ("video", "audio", "original"):
        raise HTTPException(400, "Invalid format")

    folder = Path(tempfile.mkdtemp(prefix="media_api_"))

    try:
        mode = (
            "audio" if request.format == "audio"
            else "video"
        )

        path = download_media(
            request.url,
            folder,
            mode
        )

        return FileResponse(
            path,
            filename=path.name,
            background=BackgroundTask(cleanup, folder)
        )

    except Exception as error:
        cleanup(folder)

        raise HTTPException(
            422,
            f"Download failed: {str(error)[:250]}"
        )
