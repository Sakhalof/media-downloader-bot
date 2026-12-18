import asyncio
import ipaddress
import mimetypes
import os
import re
import shutil
import socket
import tempfile
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import yt_dlp
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, HttpUrl
from starlette.background import BackgroundTask
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API_KEY = os.getenv("API_KEY", "").strip()
MAX_TELEGRAM_BYTES = 49 * 1024 * 1024
MAX_DIRECT_IMAGE_BYTES = 15 * 1024 * 1024
DOWNLOAD_ROOT = Path(tempfile.gettempdir()) / "media_downloader"
DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)

URL_PATTERN = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def validate_public_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Yalnız http/https linkləri qəbul olunur.")

    host = parsed.hostname.lower()
    if host in {"localhost", "localhost.localdomain"}:
        raise ValueError("Bu ünvan qəbul edilmir.")

    try:
        addresses = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ValueError("Linkin server ünvanı tapılmadı.")

    for item in addresses:
        ip = ipaddress.ip_address(item[4][0])
        if not ip.is_global:
            raise ValueError("Şəxsi və daxili şəbəkə ünvanları qəbul edilmir.")


def clean_url(value: str) -> str:
    return value.strip().rstrip(".,!?)]}\"'")


def is_direct_image(url: str) -> bool:
    return Path(urlparse(url).path).suffix.lower() in IMAGE_EXTENSIONS


def make_ydl_options(folder: Path, mode: str = "video") -> dict:
    options = {
        "outtmpl": str(folder / "%(title).100s-%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "socket_timeout": 25,
        "retries": 2,
        "fragment_retries": 2,
        "max_filesize": MAX_TELEGRAM_BYTES,
    }

    if mode == "audio":
        options.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    else:
        options.update({
            "format": "bestvideo*+bestaudio/best",
            "merge_output_format": "mp4",
        })

    return options


def find_downloaded_file(folder: Path) -> Path:
    files = [
        p for p in folder.iterdir()
        if p.is_file() and not p.name.endswith((".part", ".ytdl"))
        and p.name != "archive.zip"
    ]
    if not files:
        raise RuntimeError("Yüklənmiş fayl tapılmadı.")
    if len(files) == 1:
        return files[0]

    archive = folder / "archive.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for file in files:
            zf.write(file, arcname=file.name)
    return archive


def download_with_ytdlp(url: str, folder: Path, mode: str = "video") -> Path:
    validate_public_url(url)
    with yt_dlp.YoutubeDL(make_ydl_options(folder, mode)) as ydl:
        ydl.download([url])
    return find_downloaded_file(folder)


def fetch_direct_image(url: str, folder: Path) -> Path:
    validate_public_url(url)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=20) as response:
        content_type = response.headers.get_content_type()
        if not content_type.startswith("image/"):
            raise ValueError("Bu link birbaşa şəkil deyil.")
        data = response.read(MAX_DIRECT_IMAGE_BYTES + 1)

    if len(data) > MAX_DIRECT_IMAGE_BYTES:
        raise ValueError("Şəkil çox böyükdür.")

    extension = mimetypes.guess_extension(content_type) or ".jpg"
    image_path = folder / f"image{extension}"
    image_path.write_bytes(data)
    return image_path


async def run_download(url: str, folder: Path, mode: str = "video") -> Path:
    return await asyncio.to_thread(download_with_ytdlp, url, folder, mode)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Salam! 👋 Media Downloader botuna xoş gəlmisiniz.\n\n"
        "Mənə video və ya şəkil linki göndərin.\n"
        "Video üçün orijinal video və MP3 seçimləri təqdim edəcəyəm.\n"
        "Birbaşa şəkil linklərini isə avtomatik göndərəcəyəm."
    )


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.text:
        return

    matches = URL_PATTERN.findall(message.text)
    if not matches:
        await message.reply_text("Zəhmət olmasa düzgün video və ya şəkil linki göndərin.")
        return

    url = clean_url(matches[0])
    try:
        validate_public_url(url)
    except Exception as exc:
        await message.reply_text(f"Link qəbul edilmədi: {exc}")
        return

    if is_direct_image(url):
        status = await message.reply_text("Şəkil yüklənir...")
        folder = Path(tempfile.mkdtemp(dir=DOWNLOAD_ROOT))
        try:
            image_path = await asyncio.to_thread(fetch_direct_image, url, folder)
            with image_path.open("rb") as photo:
                await message.reply_photo(photo=photo)
            await status.delete()
        except Exception as exc:
            await status.edit_text(f"Şəkil göndərilə bilmədi: {exc}")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        return

    choice_id = uuid.uuid4().hex[:16]
    context.user_data[f"media_url_{choice_id}"] = url
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🎬 Tam orijinal video",
                callback_data=f"video|{choice_id}",
            ),
            InlineKeyboardButton(
                "🎵 Yalnız musiqi (MP3)",
                callback_data=f"audio|{choice_id}",
            ),
        ]
    ])
    await message.reply_text(
        "Link qəbul edildi. Hansı formatda yükləyim?",
        reply_markup=keyboard,
    )


async def handle_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    try:
        mode, choice_id = query.data.split("|", 1)
        url = context.user_data.pop(f"media_url_{choice_id}", None)
    except (AttributeError, ValueError):
        await query.edit_message_text("Seçim düzgün deyil. Linki yenidən göndərin.")
        return

    if mode not in {"video", "audio"} or not url:
        await query.edit_message_text(
            "Bu seçim artıq aktiv deyil. Linki yenidən göndərin."
        )
        return

    await query.edit_message_text("⏳ Fayl yüklənir və hazırlanır...")
    folder = Path(tempfile.mkdtemp(dir=DOWNLOAD_ROOT))

    try:
        file_path = await run_download(url, folder, mode)
        if file_path.stat().st_size > MAX_TELEGRAM_BYTES:
            raise ValueError(
                "Fayl Telegram göndərmə limitindən böyükdür. "
                "Daha aşağı keyfiyyətli mənbə lazımdır."
            )

        with file_path.open("rb") as media:
            if mode == "audio":
                await query.message.reply_audio(
                    audio=media,
                    title=file_path.stem[:64],
                )
            elif file_path.suffix.lower() == ".mp4":
                await query.message.reply_video(
                    video=media,
                    supports_streaming=True,
                )
            else:
                await query.message.reply_document(document=media)

        await query.message.reply_text("✅ Hazırdır!")
    except Exception as exc:
        await query.message.reply_text(
            "❌ Yükləmə alınmadı.\n"
            f"Səbəb: {str(exc)[:700]}\n\n"
            "Bəzi saytlar, özəl hesablar və qorunan videolar dəstəklənməyə bilər."
        )
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def telegram_error(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    print(f"Telegram handler error: {context.error!r}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    telegram_app = None

    if TELEGRAM_BOT_TOKEN:
        telegram_app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
        telegram_app.add_handler(CommandHandler("start", start))
        telegram_app.add_handler(
            CallbackQueryHandler(handle_choice, pattern=r"^(video|audio)\|")
        )
        telegram_app.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link)
        )
        telegram_app.add_error_handler(telegram_error)

        await telegram_app.initialize()
        await telegram_app.start()

        if telegram_app.updater is None:
            raise RuntimeError("Telegram updater yaradılmadı.")

        await telegram_app.updater.start_polling()
        app.state.telegram_app = telegram_app
        print("Telegram bot polling started.")
    else:
        print("TELEGRAM_BOT_TOKEN yoxdur: Telegram bot söndürülüb.")

    try:
        yield
    finally:
        if telegram_app:
            if telegram_app.updater and telegram_app.updater.running:
                await telegram_app.updater.stop()
            if telegram_app.running:
                await telegram_app.stop()
            await telegram_app.shutdown()


app = FastAPI(
    title="Media Downloader API",
    version="2.0.0",
    lifespan=lifespan,
)


class DownloadRequest(BaseModel):
    url: HttpUrl
    mode: str = "video"


@app.get("/")
async def home():
    return {
        "service": "Media Downloader",
        "status": "online",
        "telegram_bot": "enabled" if TELEGRAM_BOT_TOKEN else "token_missing",
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/download")
async def download(
    payload: DownloadRequest,
    x_api_key: str | None = Header(default=None),
):
    if not API_KEY:
        raise HTTPException(
            status_code=503,
            detail="API_KEY serverdə təyin edilməyib.",
        )
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="API açarı yanlışdır.")
    if payload.mode not in {"video", "audio", "original"}:
        raise HTTPException(
            status_code=400,
            detail="mode video, audio və ya original olmalıdır.",
        )

    folder = Path(tempfile.mkdtemp(dir=DOWNLOAD_ROOT))
    try:
        file_path = await run_download(str(payload.url), folder, payload.mode)
        return FileResponse(
            path=file_path,
            filename=file_path.name,
            background=BackgroundTask(
                shutil.rmtree,
                folder,
                ignore_errors=True,
            ),
        )
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)[:700])


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
    )
