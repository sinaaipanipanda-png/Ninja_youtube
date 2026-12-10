import asyncio
import logging
import os
import re
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from pytubefix import YouTube
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    FSInputFile
)
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
import imageio_ffmpeg
from aiohttp import web

# ------------------------------------------------------------
# Ninja YouTube - pytubefix edition + HTTP health server for Render Web Service.
# Use only for content you own or are authorized to download.
# ------------------------------------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or "0")
DB_PATH = Path(os.getenv("DB_PATH", "ninja_youtube.db"))
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Telegram's hosted Bot API has a file-upload size limit.
# Keep this conservative; larger uploads need a separately hosted
# Local Bot API server or an external delivery/storage solution.
TELEGRAM_UPLOAD_LIMIT = 49 * 1024 * 1024

PLANS = {
    "bronze": {
        "title": "🥉 برنزی", "price": "رایگان", "days": None,
        "max_video": 50 * 1024 * 1024, "daily": 125 * 1024 * 1024,
        "max_height": 720, "music": False, "parallel": 1,
    },
    "silver": {
        "title": "🥈 نقره‌ای", "price": "۸۹۲٬۰۰۰ ریال / ۳۰ روز",
        "days": 30, "max_video": 150 * 1024 * 1024,
        "daily": 725 * 1024 * 1024, "max_height": 1080,
        "music": False, "parallel": 2,
    },
    "gold": {
        "title": "🥇 طلایی", "price": "۱٬۲۸۱٬۰۰۰ ریال / ۳۰ روز",
        "days": 30, "max_video": 450 * 1024 * 1024,
        "daily": 1580 * 1024 * 1024, "max_height": 2000,
        "music": True, "parallel": 5,
    },
    "diamond": {
        "title": "💎 الماسی", "price": "۲٬۸۲۲٬۰۰۰ ریال / ۳۰ روز",
        "days": 30, "max_video": 1350 * 1024 * 1024,
        "daily": 4342 * 1024 * 1024, "max_height": 3100,
        "music": True, "parallel": 15,
    },
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("ninja-youtube")

bot = Bot(BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()

# Pending video info is held in memory; it is cleared when the worker restarts.
pending = {}
user_locks = {}
user_semaphores = {}
audio_mode = set()


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                plan TEXT NOT NULL DEFAULT 'bronze',
                expires_at TEXT,
                created_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                bytes_used INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            )
        """)


def now_utc():
    return datetime.now(timezone.utc)


def get_plan(user_id):
    with db() as con:
        row = con.execute(
            "SELECT plan, expires_at FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()
        if row is None:
            con.execute(
                "INSERT INTO users(user_id, plan, expires_at, created_at) VALUES(?, 'bronze', NULL, ?)",
                (user_id, now_utc().isoformat())
            )
            return "bronze", None

        plan = row["plan"] if row["plan"] in PLANS else "bronze"
        expires = row["expires_at"]
        if plan != "bronze" and expires:
            try:
                if datetime.fromisoformat(expires) <= now_utc():
                    con.execute(
                        "UPDATE users SET plan='bronze', expires_at=NULL WHERE user_id=?",
                        (user_id,)
                    )
                    return "bronze", None
            except ValueError:
                con.execute(
                    "UPDATE users SET plan='bronze', expires_at=NULL WHERE user_id=?",
                    (user_id,)
                )
                return "bronze", None
        return plan, expires


def set_plan(user_id, plan):
    details = PLANS[plan]
    expiry = None
    if details["days"]:
        expiry = (now_utc() + timedelta(days=details["days"])).isoformat()
    with db() as con:
        con.execute("""
            INSERT INTO users(user_id, plan, expires_at, created_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan, expires_at=excluded.expires_at
        """, (user_id, plan, expiry, now_utc().isoformat()))
    return expiry


def usage_today(user_id):
    day = now_utc().date().isoformat()
    with db() as con:
        row = con.execute(
            "SELECT bytes_used FROM daily_usage WHERE user_id=? AND day=?",
            (user_id, day)
        ).fetchone()
    return int(row["bytes_used"]) if row else 0


def add_usage(user_id, amount):
    day = now_utc().date().isoformat()
    with db() as con:
        con.execute("""
            INSERT INTO daily_usage(user_id, day, bytes_used) VALUES(?, ?, ?)
            ON CONFLICT(user_id, day) DO UPDATE SET bytes_used=bytes_used+excluded.bytes_used
        """, (user_id, day, int(amount)))


def fmt_bytes(n):
    n = float(max(0, n))
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


def progress_bar(percent):
    filled = max(0, min(8, int(percent / 12.5)))
    return "█" * filled + "░" * (8 - filled)


def valid_youtube_url(url):
    try:
        host = (urlparse(url).hostname or "").lower()
        return host in {
            "youtube.com", "www.youtube.com", "m.youtube.com",
            "youtu.be", "www.youtube-nocookie.com"
        }
    except Exception:
        return False


def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📥 دانلود ویدیو", callback_data="menu_video"),
            InlineKeyboardButton(text="🎵 دانلود موسیقی", callback_data="menu_audio"),
        ],
        [
            InlineKeyboardButton(text="👤 حساب کاربری", callback_data="menu_account"),
            InlineKeyboardButton(text="💎 اشتراک‌ها", callback_data="menu_plans"),
        ],
        [
            InlineKeyboardButton(text="📊 آمار دانلود", callback_data="menu_stats"),
            InlineKeyboardButton(text="🆘 راهنما", callback_data="menu_help"),
        ],
    ])


def plans_text():
    lines = ["💎 **اشتراک‌های نینجا یوتیوب**", ""]
    for key in ("bronze", "silver", "gold", "diamond"):
        p = PLANS[key]
        duration = "دائمی" if not p["days"] else "۳۰ روزه"
        lines.append(
            f"{p['title']}\n"
            f"• کیفیت: تا {p['max_height']}p\n"
            f"• حجم هر ویدیو: {fmt_bytes(p['max_video'])}\n"
            f"• حجم روزانه: {fmt_bytes(p['daily'])}\n"
            f"• موسیقی: {'فعال' if p['music'] else 'غیرفعال'}\n"
            f"• دانلود هم‌زمان: {p['parallel']}\n"
            f"• قیمت: {p['price']} ({duration})"
        )
        lines.append("")
    lines.append("برای خرید، فعلاً به پشتیبانی پیام بده تا مدیر اشتراک را پس از بررسی فعال کند.")
    return "\n".join(lines)


def quality_keyboard(token, heights):
    rows = []
    row = []
    for h in heights:
        row.append(InlineKeyboardButton(
            text=f"{h}p", callback_data=f"q:{token}:{h}"
        ))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="↩️ منوی اصلی", callback_data="back_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def safe_edit(message, text):
    try:
        await message.edit_text(text)
    except (TelegramBadRequest, TelegramNetworkError):
        pass


async def extract_info(url):
    """Read public video metadata and available MP4 video resolutions."""
    def run():
        yt = YouTube(url, use_oauth=False, use_po_token=False)
        streams = list(yt.streams.filter(file_extension="mp4"))
        heights = sorted({
            int(stream.height)
            for stream in streams
            if getattr(stream, "includes_video_track", False)
            and getattr(stream, "height", None)
        }, reverse=True)
        return {
            "title": yt.title or "YouTube video",
            "heights": heights,
        }
    return await asyncio.to_thread(run)


def available_heights(info, max_height):
    return [h for h in info.get("heights", []) if h <= max_height][:12]


def _make_progress_callback(status_message, loop, total_hint=0):
    state = {
        "last_t": 0.0,
        "last_pct": -1,
        "totals": {},
        "downloaded": {},
        "total_hint": int(total_hint or 0),
    }

    def hook(stream, chunk, bytes_remaining):
        key = str(getattr(stream, "itag", id(stream)))
        total = int(getattr(stream, "filesize", 0) or 0)
        remaining = max(0, int(bytes_remaining or 0))
        if total:
            state["totals"][key] = total
            state["downloaded"][key] = max(0, total - remaining)
        else:
            state["downloaded"][key] = state["downloaded"].get(key, 0) + len(chunk or b"")

        known_total = sum(state["totals"].values()) or state["total_hint"]
        downloaded = sum(state["downloaded"].values())
        pct = min(99, int(downloaded * 100 / known_total)) if known_total else 0
        now = time.monotonic()
        if pct == 99 or (pct != state["last_pct"] and now - state["last_t"] >= 1.0):
            state["last_t"] = now
            state["last_pct"] = pct
            total_text = fmt_bytes(known_total) if known_total else "نامشخص"
            text = f"📥 {pct}% [{progress_bar(pct)}] {fmt_bytes(downloaded)} / {total_text}"
            asyncio.run_coroutine_threadsafe(safe_edit(status_message, text), loop)

    return hook


def _run_ffmpeg(args):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "FFmpeg failed")[-1200:]
        raise RuntimeError(f"خطا در ترکیب یا تبدیل فایل: {detail}")


async def download_video(url, height, token, status_message, user_id):
    """Download a permitted video with pytubefix; merge DASH tracks if needed."""
    loop = asyncio.get_running_loop()
    video_path = DOWNLOAD_DIR / f"{token}.video.mp4"
    audio_path = DOWNLOAD_DIR / f"{token}.audio.mp4"
    final_path = DOWNLOAD_DIR / f"{token}.mp4"

    def run():
        yt = YouTube(
            url,
            on_progress_callback=_make_progress_callback(status_message, loop),
            use_oauth=False,
            use_po_token=False,
        )
        streams = list(yt.streams.filter(file_extension="mp4"))
        candidates = [
            stream for stream in streams
            if getattr(stream, "includes_video_track", False)
            and getattr(stream, "height", None) == height
        ]
        if not candidates:
            raise RuntimeError(f"کیفیت {height}p دیگر در دسترس نیست؛ لینک را دوباره بفرست.")

        # Prefer a single progressive file when available; otherwise merge
        # separate adaptive video/audio tracks using the bundled FFmpeg binary.
        progressive = [s for s in candidates if getattr(s, "is_progressive", False)]
        selected = progressive[0] if progressive else candidates[0]
        if getattr(selected, "is_progressive", False):
            saved = selected.download(
                output_path=str(DOWNLOAD_DIR),
                filename=f"{token}.mp4",
                skip_existing=False,
                max_retries=2,
            )
            if not saved:
                raise RuntimeError("دریافت ویدیو کامل نشد.")
            return Path(saved)

        audio_stream = yt.streams.get_audio_only(subtype="mp4")
        if audio_stream is None:
            raise RuntimeError("صدای سازگار MP4 برای این ویدیو پیدا نشد.")

        saved_video = selected.download(
            output_path=str(DOWNLOAD_DIR),
            filename=video_path.name,
            skip_existing=False,
            max_retries=2,
        )
        saved_audio = audio_stream.download(
            output_path=str(DOWNLOAD_DIR),
            filename=audio_path.name,
            skip_existing=False,
            max_retries=2,
        )
        if not saved_video or not saved_audio:
            raise RuntimeError("دریافت یکی از بخش‌های ویدیو کامل نشد.")
        _run_ffmpeg([
            "-i", str(saved_video), "-i", str(saved_audio),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c", "copy", "-movflags", "+faststart", str(final_path),
        ])
        return final_path

    try:
        result = await asyncio.to_thread(run)
        await safe_edit(
            status_message,
            f"📥 100% [{progress_bar(100)}] {fmt_bytes(result.stat().st_size)} / {fmt_bytes(result.stat().st_size)}"
        )
    finally:
        for temp in (video_path, audio_path):
            try:
                temp.unlink(missing_ok=True)
            except Exception:
                pass


async def download_audio(url, token, status_message):
    """Download an audio track and convert it to MP3 for eligible plans."""
    loop = asyncio.get_running_loop()
    source_path = DOWNLOAD_DIR / f"{token}.audio.mp4"
    final_path = DOWNLOAD_DIR / f"{token}.mp3"

    def run():
        yt = YouTube(
            url,
            on_progress_callback=_make_progress_callback(status_message, loop),
            use_oauth=False,
            use_po_token=False,
        )
        stream = yt.streams.get_audio_only(subtype="mp4")
        if stream is None:
            raise RuntimeError("نسخه صوتی سازگار پیدا نشد.")
        saved = stream.download(
            output_path=str(DOWNLOAD_DIR),
            filename=source_path.name,
            skip_existing=False,
            max_retries=2,
        )
        if not saved:
            raise RuntimeError("دریافت فایل صوتی کامل نشد.")
        _run_ffmpeg([
            "-i", str(saved), "-vn", "-c:a", "libmp3lame",
            "-b:a", "192k", str(final_path),
        ])
        return final_path

    try:
        result = await asyncio.to_thread(run)
        await safe_edit(
            status_message,
            f"📥 100% [{progress_bar(100)}] {fmt_bytes(result.stat().st_size)} / {fmt_bytes(result.stat().st_size)}"
        )
    finally:
        try:
            source_path.unlink(missing_ok=True)
        except Exception:
            pass


def find_output(token):
    files = sorted(DOWNLOAD_DIR.glob(f"{token}.*"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


@dp.message(CommandStart())
async def start(message: Message):
    get_plan(message.from_user.id)
    await message.answer(
        "🥷 **به نینجا یوتیوب خوش آمدی!**\n\n"
        "سلام نینجای عزیز! 👋\n"
        "لینک ویدیوی معمولی یا Shorts یوتیوب را بفرست؛ "
        "کیفیت‌های قابل دریافت را نشانت می‌دهم تا انتخاب کنی.\n\n"
        "⚠️ فقط محتوایی را دریافت کن که مالک آن هستی یا اجازه دانلودش را داری.",
        reply_markup=main_menu(),
        parse_mode="Markdown"
    )


@dp.message(Command("id"))
async def show_id(message: Message):
    await message.answer(f"شناسه تلگرام شما: `{message.from_user.id}`", parse_mode="Markdown")


@dp.message(Command("grant"))
async def grant(message: Message):
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return await message.answer("⛔ این دستور فقط برای مدیر است.")
    parts = (message.text or "").split()
    if len(parts) != 3 or parts[2] not in PLANS:
        return await message.answer("روش استفاده:\n/grant USER_ID bronze|silver|gold|diamond")
    try:
        target_id = int(parts[1])
    except ValueError:
        return await message.answer("شناسه کاربر باید عددی باشد.")
    expiry = set_plan(target_id, parts[2])
    exp_text = "دائمی" if not expiry else datetime.fromisoformat(expiry).strftime("%Y-%m-%d %H:%M UTC")
    await message.answer(f"✅ اشتراک {PLANS[parts[2]]['title']} برای {target_id} فعال شد.\nانقضا: {exp_text}")
    try:
        await bot.send_message(target_id, f"🎉 اشتراک شما فعال شد: {PLANS[parts[2]]['title']}\nانقضا: {exp_text}")
    except Exception:
        pass


@dp.callback_query(F.data == "back_home")
async def back_home(call: CallbackQuery):
    await call.message.edit_text("🥷 منوی اصلی نینجا یوتیوب", reply_markup=main_menu())
    await call.answer()


@dp.callback_query(F.data == "menu_plans")
async def menu_plans(call: CallbackQuery):
    await call.message.edit_text(plans_text(), parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ منوی اصلی", callback_data="back_home")]
        ]))
    await call.answer()


@dp.callback_query(F.data == "menu_account")
async def menu_account(call: CallbackQuery):
    plan, expires = get_plan(call.from_user.id)
    p = PLANS[plan]
    expiry_text = "دائمی" if not expires else datetime.fromisoformat(expires).strftime("%Y-%m-%d %H:%M UTC")
    used = usage_today(call.from_user.id)
    text = (
        f"👤 **حساب کاربری شما**\n\n"
        f"اشتراک: {p['title']}\n"
        f"انقضا: {expiry_text}\n"
        f"مصرف امروز: {fmt_bytes(used)} / {fmt_bytes(p['daily'])}\n"
        f"حداکثر کیفیت: {p['max_height']}p\n"
        f"دانلود موسیقی: {'فعال' if p['music'] else 'غیرفعال'}"
    )
    await call.message.edit_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="↩️ منوی اصلی", callback_data="back_home")]]
    ))
    await call.answer()


@dp.callback_query(F.data == "menu_stats")
async def menu_stats(call: CallbackQuery):
    plan, _ = get_plan(call.from_user.id)
    used = usage_today(call.from_user.id)
    p = PLANS[plan]
    await call.message.edit_text(
        f"📊 **آمار امروز**\n\nحجم دریافت‌شده: {fmt_bytes(used)}\nسقف روزانه: {fmt_bytes(p['daily'])}",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ منوی اصلی", callback_data="back_home")]
        ])
    )
    await call.answer()


@dp.callback_query(F.data == "menu_help")
async def menu_help(call: CallbackQuery):
    await call.message.edit_text(
        "📌 **راهنمای نینجا**\n\n"
        "۱) لینک ویدیوی عمومی یوتیوب یا Shorts را بفرست.\n"
        "۲) کیفیت دلخواه را انتخاب کن.\n"
        "۳) پس از آماده‌شدن، فایل برایت ارسال می‌شود.\n\n"
        "دانلود موسیقی برای اشتراک طلایی و الماسی فعال است.\n"
        "این ربات برای محتوای خودت یا محتوای دارای مجوز دانلود است.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ منوی اصلی", callback_data="back_home")]
        ])
    )
    await call.answer()


@dp.callback_query(F.data.in_({"menu_video", "menu_audio"}))
async def menu_download(call: CallbackQuery):
    if call.data == "menu_audio":
        plan, _ = get_plan(call.from_user.id)
        if not PLANS[plan]["music"]:
            await call.answer("دانلود موسیقی برای اشتراک طلایی و الماسی فعال است.", show_alert=True)
            return
        audio_mode.add(call.from_user.id)
        await call.message.answer("🎵 لینک ویدیوی یوتیوب را بفرست تا صدای آن به MP3 تبدیل شود.")
    else:
        audio_mode.discard(call.from_user.id)
        await call.message.answer("🔗 لینک ویدیوی معمولی یا Shorts یوتیوب را بفرست.")
    await call.answer()


@dp.message(F.text)
async def receive_link(message: Message):
    url = (message.text or "").strip()
    if not valid_youtube_url(url):
        return await message.answer("لطفاً یک لینک معتبر YouTube یا Shorts بفرست.")
    plan, _ = get_plan(message.from_user.id)
    p = PLANS[plan]
    used = usage_today(message.from_user.id)
    if used >= p["daily"]:
        return await message.answer("⛔ سقف دانلود روزانه اشتراک شما تمام شده است.")

    status = await message.answer("🔎 در حال بررسی لینک یوتیوب...")
    try:
        info = await extract_info(url)
        if info.get("_type") == "playlist":
            raise ValueError("لطفاً لینک یک ویدیوی تکی بفرست، نه فهرست پخش.")
        title = info.get("title", "YouTube video")[:100]

        # Audio mode: user selected the music button or /audio.
        if message.from_user.id in audio_mode:
            audio_mode.discard(message.from_user.id)
            if not p["music"]:
                raise ValueError("دانلود موسیقی برای اشتراک طلایی و الماسی فعال است.")
            token_file = uuid.uuid4().hex
            await safe_edit(status, f"📥 0% [{progress_bar(0)}] 0 KB / نامشخص")
            try:
                await download_audio(url, token_file, status)
                path = find_output(token_file)
                if not path or not path.exists():
                    raise RuntimeError("فایل صوتی خروجی ساخته نشد.")
                size = path.stat().st_size
                if size > min(p["max_video"], TELEGRAM_UPLOAD_LIMIT):
                    raise RuntimeError(
                        f"حجم فایل {fmt_bytes(size)} است و از سقف قابل ارسال بیشتر است."
                    )
                await safe_edit(
                    status,
                    f"📤 100% [{progress_bar(100)}] {fmt_bytes(size)} / {fmt_bytes(size)}\\nدر حال ارسال فایل صوتی..."
                )
                await bot.send_audio(
                    chat_id=message.from_user.id,
                    audio=FSInputFile(path),
                    title=title[:64],
                    caption=f"🎵 {title}"
                )
                add_usage(message.from_user.id, size)
                await safe_edit(status, "✅ موسیقی با موفقیت ارسال شد!")
            finally:
                try:
                    path = find_output(token_file)
                    if path and path.exists():
                        path.unlink()
                except Exception:
                    pass
            return

        heights = available_heights(info, p["max_height"])
        if not heights:
            raise ValueError("کیفیت قابل دریافت برای این ویدیو پیدا نشد.")
        token = uuid.uuid4().hex[:10]
        pending[token] = {
            "url": url, "title": title,
            "user_id": message.from_user.id, "created": time.time()
        }
        await status.edit_text(
            f"🎬 **{title}**\\n\\nکیفیت موردنظرت را انتخاب کن:",
            parse_mode="Markdown",
            reply_markup=quality_keyboard(token, heights)
        )
    except Exception as e:
        await safe_edit(status, f"❌ نتوانستم لینک را پردازش کنم.\\n{str(e)[:700]}")

@dp.callback_query(F.data.startswith("q:"))
async def choose_quality(call: CallbackQuery):
    try:
        _, token, height_text = call.data.split(":")
        height = int(height_text)
        item = pending.get(token)
        if not item or item["user_id"] != call.from_user.id:
            return await call.answer("این درخواست منقضی شده؛ لینک را دوباره بفرست.", show_alert=True)
        if time.time() - item["created"] > 1800:
            pending.pop(token, None)
            return await call.answer("این درخواست منقضی شده؛ لینک را دوباره بفرست.", show_alert=True)

        plan, _ = get_plan(call.from_user.id)
        p = PLANS[plan]
        if height > p["max_height"]:
            return await call.answer("این کیفیت در اشتراک شما فعال نیست.", show_alert=True)

        sem = user_semaphores.setdefault(call.from_user.id, asyncio.Semaphore(p["parallel"]))
        async with sem:
            await call.answer("دانلود شروع شد.")
            await safe_edit(call.message, f"📥 0% [{progress_bar(0)}] 0 KB / نامشخص")
            token_file = uuid.uuid4().hex
            try:
                await download_video(item["url"], height, token_file, call.message, call.from_user.id)
                path = find_output(token_file)
                if not path or not path.exists():
                    raise RuntimeError("فایل خروجی ساخته نشد.")
                size = path.stat().st_size
                if size > min(p["max_video"], TELEGRAM_UPLOAD_LIMIT):
                    raise RuntimeError(
                        f"حجم فایل {fmt_bytes(size)} است و از سقف قابل ارسال این ربات بیشتر است."
                    )
                await safe_edit(call.message, f"📤 100% [{progress_bar(100)}] {fmt_bytes(size)} / {fmt_bytes(size)}\nدر حال ارسال فایل...")
                await bot.send_video(
                    chat_id=call.from_user.id,
                    video=FSInputFile(path),
                    caption=f"🥷 {item['title']}\nکیفیت انتخابی: {height}p"
                )
                add_usage(call.from_user.id, size)
                await safe_edit(call.message, "✅ دانلود و ارسال با موفقیت انجام شد!")
            except Exception as e:
                await safe_edit(call.message, f"❌ خطا در دانلود یا ارسال:\n{str(e)[:700]}")
            finally:
                try:
                    path = find_output(token_file)
                    if path and path.exists():
                        path.unlink()
                except Exception:
                    pass
                pending.pop(token, None)
    except Exception as e:
        log.exception("quality handler error")
        await call.answer(f"خطا: {str(e)[:150]}", show_alert=True)


@dp.message(Command("audio"))
async def audio_command(message: Message):
    plan, _ = get_plan(message.from_user.id)
    if not PLANS[plan]["music"]:
        return await message.answer("🎵 دانلود موسیقی برای اشتراک طلایی و الماسی فعال است.")
    audio_mode.add(message.from_user.id)
    await message.answer("🎵 لینک ویدیوی یوتیوب را بفرست تا صدای آن به MP3 تبدیل شود.")


async def health(request: web.Request):
    return web.json_response({
        "status": "ok",
        "service": "Ninja YouTube",
        "bot": "running"
    })


async def start_http_server():
    """Open the HTTP port required by Render Web Services."""
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    log.info("HTTP health server is listening on 0.0.0.0:%s", port)
    return runner


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("متغیر BOT_TOKEN در Render تنظیم نشده است.")

    init_db()
    log.info("Ninja YouTube Web Service is starting...")

    # Start HTTP first so Render can detect the open port.
    http_runner = await start_http_server()

    try:
        # A second process polling the same bot token causes TelegramConflictError.
        # Keep exactly one running instance of this bot.
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            handle_signals=False
        )
    finally:
        await http_runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
