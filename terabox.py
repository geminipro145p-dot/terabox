import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Optional

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

# ============================================================
# CONFIG
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "8078907998:AAFKz-zy1Cdfa2zIHBGcJYpiyVxXZNsWERg")
RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "8339831afcmsh3e4fd914f03ef2ep19cf00jsnf334f98ae9a7")
RAPIDAPI_HOST = os.getenv(
    "RAPIDAPI_HOST",
    "terabox-downloader-direct-download-link-generator.p.rapidapi.com",
)
RAPIDAPI_URL = os.getenv(
    "RAPIDAPI_URL",
    f"https://{RAPIDAPI_HOST}/fetch",
)
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "1900"))
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "downloads")
TEMP_CHUNK_SIZE = 1024 * 512

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("terabox_bot")

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
TERABOX_HOSTS = (
    "terabox.com",
    "1024tera.com",
    "teraboxapp.com",
    "nephobox.com",
    "freeterabox.com",
    "4funbox.com",
    "mirrobox.com",
    "momerybox.com",
    "terasharelink.com",
    "terabox.app",
)


class LinkStates(StatesGroup):
    waiting_for_link = State()


@dataclass
class ResolvedMedia:
    title: str
    direct_url: str
    file_name: str
    size_bytes: Optional[int] = None
    thumbnail_url: Optional[str] = None


# ============================================================
# UI HELPERS
# ============================================================
def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📥 Download Video", callback_data="download")],
            [InlineKeyboardButton(text="ℹ️ Help", callback_data="help")],
            [InlineKeyboardButton(text="🧹 Clear", callback_data="clear")],
        ]
    )


def action_buttons() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📎 Send Another Link", callback_data="download")],
            [InlineKeyboardButton(text="🏠 Main Menu", callback_data="menu")],
        ]
    )


def human_size(num_bytes: Optional[int]) -> str:
    if num_bytes is None:
        return "Unknown"
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(num_bytes)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{num_bytes} B"


def progress_bar(percent: float, width: int = 12) -> str:
    percent = max(0.0, min(percent, 100.0))
    filled = round((percent / 100) * width)
    return "🟩" * filled + "⬜" * (width - filled)


def eta_text(done: int, total: Optional[int], speed: float) -> str:
    if not total or speed <= 0:
        return "Calculating..."
    remaining = max(total - done, 0)
    seconds = int(remaining / speed)
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {secs}s"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def is_terabox_url(text: str) -> bool:
    match = URL_RE.search(text or "")
    if not match:
        return False
    url = match.group(0).lower()
    return any(host in url for host in TERABOX_HOSTS)


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = "video"
    if not cleaned.lower().endswith(".mp4"):
        cleaned += ".mp4"
    return cleaned[:180]


# ============================================================
# API RESOLVER
# ============================================================
async def resolve_terabox_direct_url(shared_url: str) -> ResolvedMedia:
    if not RAPIDAPI_KEY or RAPIDAPI_KEY == "PASTE_NEW_RAPIDAPI_KEY_HERE":
        raise RuntimeError("RapidAPI key not configured.")

    headers = {
        "Content-Type": "application/json",
        "x-rapidapi-key": RAPIDAPI_KEY,
        "x-rapidapi-host": RAPIDAPI_HOST,
    }
    payload = {"url": shared_url}

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        async with session.post(RAPIDAPI_URL, json=payload, headers=headers) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"API error {resp.status}: {text[:300]}")
            try:
                data = await resp.json(content_type=None)
            except Exception:
                raise RuntimeError(f"Invalid API response: {text[:300]}")

    # Flexible parsing because different APIs may return slightly different keys
    direct_url = (
        data.get("download_link")
        or data.get("downloadUrl")
        or data.get("direct_link")
        or data.get("direct_url")
        or data.get("url")
    )
    title = data.get("title") or data.get("file_name") or data.get("filename") or "Terabox Video"
    file_name = safe_filename(data.get("file_name") or data.get("filename") or title)

    size_bytes = None
    raw_size = data.get("size") or data.get("size_bytes") or data.get("filesize")
    if isinstance(raw_size, int):
        size_bytes = raw_size
    elif isinstance(raw_size, str) and raw_size.isdigit():
        size_bytes = int(raw_size)

    thumbnail_url = data.get("thumbnail") or data.get("thumbnail_url") or data.get("thumb")

    if not direct_url:
        raise RuntimeError(f"Direct download link not found in API response: {data}")

    return ResolvedMedia(
        title=str(title),
        direct_url=str(direct_url),
        file_name=file_name,
        size_bytes=size_bytes,
        thumbnail_url=thumbnail_url,
    )


# ============================================================
# NETWORK HELPERS
# ============================================================
async def head_file_info(session: aiohttp.ClientSession, url: str) -> Optional[int]:
    try:
        async with session.head(url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status < 400:
                length = resp.headers.get("Content-Length")
                return int(length) if length and length.isdigit() else None
    except Exception:
        return None
    return None


async def download_with_progress(
    session: aiohttp.ClientSession,
    url: str,
    destination: str,
    status_message: Message,
    label: str,
) -> str:
    started = time.time()
    last_update = 0.0

    async with session.get(url, allow_redirects=True, timeout=None) as resp:
        resp.raise_for_status()
        total = resp.headers.get("Content-Length")
        total_bytes = int(total) if total and total.isdigit() else None
        downloaded = 0

        with open(destination, "wb") as f:
            async for chunk in resp.content.iter_chunked(TEMP_CHUNK_SIZE):
                if not chunk:
                    continue
                f.write(chunk)
                downloaded += len(chunk)
                now = time.time()
                if now - last_update >= 1.2:
                    elapsed = max(now - started, 0.001)
                    speed = downloaded / elapsed
                    percent = (downloaded / total_bytes * 100) if total_bytes else 0.0
                    text = (
                        f"{label}\n\n"
                        f"📥 <b>Downloading...</b>\n"
                        f"{progress_bar(percent)} <b>{percent:.1f}%</b>\n"
                        f"📦 Downloaded: <b>{human_size(downloaded)}</b> / <b>{human_size(total_bytes)}</b>\n"
                        f"⚡ Speed: <b>{human_size(int(speed))}/s</b>\n"
                        f"⏳ ETA: <b>{eta_text(downloaded, total_bytes, speed)}</b>"
                    )
                    try:
                        await status_message.edit_text(text)
                    except Exception:
                        pass
                    last_update = now

    return destination


# ============================================================
# BOT SETUP
# ============================================================
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())


@dp.message(CommandStart())
async def start_handler(message: Message, state: FSMContext):
    await state.clear()
    text = (
        "👋 <b>Welcome to TeraBox Downloader Bot</b>\n\n"
        "Send a TeraBox share link and I will fetch the direct link using your API, then download and upload it here.\n\n"
        "✨ <b>Features</b>\n"
        "• Buttons and emojis\n"
        "• Download progress\n"
        "• Upload status\n"
        "• Clean interface"
    )
    await message.answer(text, reply_markup=main_menu())


@dp.message(Command("help"))
async def help_handler(message: Message):
    text = (
        "ℹ️ <b>How to use</b>\n\n"
        "1. Tap <b>📥 Download Video</b>\n"
        "2. Send a TeraBox share link\n"
        "3. Wait for resolving, downloading and uploading\n\n"
        "⚠️ Keep your bot token and API key private."
    )
    await message.answer(text, reply_markup=action_buttons())


@dp.callback_query(F.data == "menu")
async def menu_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("🏠 <b>Main Menu</b>", reply_markup=main_menu())
    await callback.answer()


@dp.callback_query(F.data == "help")
async def help_callback(callback: CallbackQuery):
    await callback.message.edit_text(
        "ℹ️ <b>Help</b>\n\nSend a TeraBox share link after tapping download.\nYou will see live download status and upload status.",
        reply_markup=action_buttons(),
    )
    await callback.answer()


@dp.callback_query(F.data == "clear")
async def clear_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("🧹 State cleared.", reply_markup=main_menu())
    await callback.answer("Done")


@dp.callback_query(F.data == "download")
async def download_callback(callback: CallbackQuery, state: FSMContext):
    await state.set_state(LinkStates.waiting_for_link)
    await callback.message.edit_text(
        "📎 <b>Send your TeraBox link</b>\n\nPaste the share link here."
    )
    await callback.answer()


@dp.message(LinkStates.waiting_for_link)
async def receive_link_handler(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text:
        await message.answer("❌ Please send a valid link.")
        return

    if not is_terabox_url(text):
        await message.answer(
            "⚠️ This does not look like a TeraBox link. Please send a valid share link.",
            reply_markup=action_buttons(),
        )
        return

    status = await message.answer("🔎 <b>Resolving link...</b>")

    try:
        media = await resolve_terabox_direct_url(text)
    except Exception as e:
        logger.exception("Resolver failed")
        await status.edit_text(
            "❌ <b>Failed to resolve link</b>\n\n"
            f"Reason: <code>{type(e).__name__}: {e}</code>",
            reply_markup=action_buttons(),
        )
        return

    file_path = os.path.join(DOWNLOAD_DIR, media.file_name)

    async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
        size_bytes = media.size_bytes
        if size_bytes is None:
            size_bytes = await head_file_info(session, media.direct_url)
            media.size_bytes = size_bytes

        if size_bytes and size_bytes > MAX_FILE_SIZE_MB * 1024 * 1024:
            await status.edit_text(
                "🚫 <b>File too large</b>\n\n"
                f"Size: <b>{human_size(size_bytes)}</b>\n"
                f"Limit: <b>{MAX_FILE_SIZE_MB} MB</b>",
                reply_markup=action_buttons(),
            )
            return

        await status.edit_text(
            f"🎬 <b>Video Found</b>\n\n"
            f"📝 Title: <b>{media.title}</b>\n"
            f"📁 File: <code>{media.file_name}</code>\n"
            f"📦 Size: <b>{human_size(media.size_bytes)}</b>\n\n"
            f"⏬ Starting download..."
        )

        try:
            await download_with_progress(
                session=session,
                url=media.direct_url,
                destination=file_path,
                status_message=status,
                label=f"🎬 <b>{media.title}</b>",
            )
        except Exception as e:
            logger.exception("Download failed")
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    pass
            await status.edit_text(
                "❌ <b>Download failed</b>\n\n"
                f"Reason: <code>{type(e).__name__}: {e}</code>",
                reply_markup=action_buttons(),
            )
            return

    final_size = os.path.getsize(file_path) if os.path.exists(file_path) else None
    await status.edit_text(
        f"✅ <b>Download complete</b>\n\n"
        f"📦 Size: <b>{human_size(final_size)}</b>\n"
        f"📤 Uploading to Telegram..."
    )

    try:
        video_file = FSInputFile(file_path)
        await message.answer_video(
            video=video_file,
            caption=(
                f"🎉 <b>Here is your video</b>\n\n"
                f"📝 Title: <b>{media.title}</b>\n"
                f"📦 Size: <b>{human_size(final_size)}</b>"
            ),
            supports_streaming=True,
        )
        await status.edit_text(
            "✅ <b>Upload complete</b>\n\nYour video has been sent successfully. 🎉",
            reply_markup=action_buttons(),
        )
    except Exception:
        logger.exception("Video upload failed, trying document")
        try:
            document_file = FSInputFile(file_path)
            await message.answer_document(
                document=document_file,
                caption=(
                    f"🎉 <b>Here is your file</b>\n\n"
                    f"📝 Title: <b>{media.title}</b>\n"
                    f"📦 Size: <b>{human_size(final_size)}</b>"
                ),
            )
            await status.edit_text(
                "✅ <b>Upload complete</b>\n\nSent as document because video upload was not supported.",
                reply_markup=action_buttons(),
            )
        except Exception as e:
            logger.exception("Upload failed")
            await status.edit_text(
                "❌ <b>Upload failed</b>\n\n"
                f"Reason: <code>{type(e).__name__}: {e}</code>",
                reply_markup=action_buttons(),
            )
    finally:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError:
                pass

    await state.clear()


@dp.message()
async def fallback_handler(message: Message):
    await message.answer(
        "🙂 Use the button below to start.",
        reply_markup=main_menu(),
    )


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
