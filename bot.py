import os
import html
import re
import time
import threading
from pathlib import Path

import boto3
import telebot
from telebot import types
from botocore.client import Config

from downloader import get_video_data, download_video, get_video_comments


# ============================================================
# Configuration
# ============================================================

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("BOT_TOKEN پیدا نشد!")

FILONE_ACCESS_KEY = os.getenv("FILONE_ACCESS_KEY")
FILONE_SECRET_KEY = os.getenv("FILONE_SECRET_KEY")
FILONE_BUCKET = os.getenv("FILONE_BUCKET")
FILONE_ENDPOINT = os.getenv("FILONE_ENDPOINT")

try:
    FILONE_URL_EXPIRES = int(os.getenv("FILONE_URL_EXPIRES", str(7 * 24 * 60 * 60)))
except ValueError:
    FILONE_URL_EXPIRES = 7 * 24 * 60 * 60
if FILONE_URL_EXPIRES <= 0:
    FILONE_URL_EXPIRES = 7 * 24 * 60 * 60

for name, value in (
    ("FILONE_ACCESS_KEY", FILONE_ACCESS_KEY),
    ("FILONE_SECRET_KEY", FILONE_SECRET_KEY),
    ("FILONE_BUCKET", FILONE_BUCKET),
    ("FILONE_ENDPOINT", FILONE_ENDPOINT),
):
    if not value:
        raise RuntimeError(f"{name} پیدا نشد!")

try:
    TELEGRAM_DIRECT_VIDEO_LIMIT_MB = float(os.getenv("TELEGRAM_DIRECT_VIDEO_LIMIT_MB", "49.0"))
except ValueError:
    TELEGRAM_DIRECT_VIDEO_LIMIT_MB = 49.0

bot = telebot.TeleBot(TOKEN, parse_mode="HTML")
s3 = boto3.client(
    "s3",
    endpoint_url=FILONE_ENDPOINT,
    aws_access_key_id=FILONE_ACCESS_KEY,
    aws_secret_access_key=FILONE_SECRET_KEY,
    config=Config(signature_version="s3v4"),
    region_name="eu-west-1",
)

user_data = {}
active_jobs = set()
jobs_lock = threading.Lock()


# ============================================================
# Formatting and UI helpers
# ============================================================

def escape_text(value):
    return html.escape(str(value or ""))


def format_number(value):
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value or 0)


def format_bytes(value):
    try:
        value = float(value or 0)
    except (TypeError, ValueError):
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{value:.0f} B"
        value /= 1024
    return "—"


def format_speed(value):
    return f"{format_bytes(value)}/s" if value else "در حال محاسبه…"


def format_time(seconds):
    if seconds is None:
        return "در حال محاسبه…"
    try:
        seconds = max(0, int(seconds))
    except (TypeError, ValueError):
        return "در حال محاسبه…"
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def progress_bar(percent, width=12):
    percent = max(0, min(100, float(percent)))
    filled = int(width * percent / 100)
    return "🟦" * filled + "⬜" * (width - filled)


def main_menu():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("🎬 دانلود ویدیو", callback_data="menu_download"),
        types.InlineKeyboardButton("📖 راهنمای استفاده", callback_data="menu_help"),
    )
    markup.row(
        types.InlineKeyboardButton("✨ امکانات ربات", callback_data="menu_features"),
        types.InlineKeyboardButton("📊 وضعیت سرویس", callback_data="menu_status"),
    )
    return markup


def help_text():
    return (
        "📘 <b>راهنمای استفاده</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "1) لینک ویدیوی YouTube را همین‌جا ارسال کن.\n"
        "2) اطلاعات ویدیو و کیفیت‌های قابل دریافت نمایش داده می‌شود.\n"
        "3) کیفیت دلخواهت را انتخاب کن.\n"
        "4) پیشرفت دانلود، سرعت و زمان تقریبی باقی‌مانده را ببین.\n"
        "5) پس از آماده‌سازی و آپلود، لینک پخش و دانلود را دریافت می‌کنی.\n\n"
        "💡 لینک‌های Shorts و لینک معمولی YouTube قابل بررسی هستند.\n"
        "⚠️ دسترسی به بعضی ویدیوها ممکن است به محدودیت‌های خود YouTube وابسته باشد."
    )


def features_text():
    return (
        "✨ <b>امکانات ربات</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🎞 انتخاب کیفیت‌های موجود ویدیو\n"
        "📥 نمایش درصد و سرعت دانلود\n"
        "☁️ نمایش درصد و سرعت آپلود\n"
        "⏱ تخمین زمان باقی‌مانده هر مرحله\n"
        "▶️ لینک پخش آنلاین\n"
        "⬇️ لینک دانلود مستقیم\n"
        "📱 ارسال مستقیم ویدیو در تلگرام برای فایل‌های کوچک‌تر\n"
        "💬 دریافت کامنت‌ها در صورت پشتیبانی YouTube"
    )


def sanitize_filename(title, quality):
    name = str(title or "YouTube Video").strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .") or "YouTube Video"
    return f"{name[:180].rstrip(' .')} - {quality}p.mp4"


def extract_youtube_links(text):
    """Return distinct YouTube URLs found in a Telegram text message."""
    candidates = re.findall(r"https?://[^\s<>]+", text or "", flags=re.IGNORECASE)
    links = []
    for candidate in candidates:
        candidate = candidate.strip().rstrip(".,;:!?)]}\"'»")
        if is_youtube_url(candidate) and candidate not in links:
            links.append(candidate)
    return links


def is_youtube_url(url):
    """Check that a URL uses a supported YouTube host."""
    return bool(re.match(
        r"^https?://(?:(?:www|m)\.)?(?:youtube\.com|youtu\.be)/",
        (url or "").strip(),
        flags=re.IGNORECASE,
    ))

# ============================================================
# Live progress reporter
# ============================================================

class ProgressReporter:
    """Rate-limited Telegram progress UI with measured speed and ETA."""

    def __init__(self, chat_id, message_id, stage, title=""):
        self.chat_id = chat_id
        self.message_id = message_id
        self.stage = stage
        self.title = title
        self.last_edit = 0.0
        self.started_at = time.monotonic()
        self.last_sample_at = self.started_at
        self.last_sample_bytes = 0
        self.measured_speed = 0.0
        self.lock = threading.Lock()

    def update(self, data, force=False):
        now = time.monotonic()
        downloaded = int(data.get("downloaded_bytes") or 0)
        total = int(data.get("total_bytes") or 0)
        supplied_speed = float(data.get("speed") or 0)
        eta = data.get("eta")
        status = data.get("status", self.stage)

        with self.lock:
            sample_elapsed = now - self.last_sample_at
            if sample_elapsed >= 1.0:
                sample_speed = max(0, downloaded - self.last_sample_bytes) / sample_elapsed
                if sample_speed > 0:
                    self.measured_speed = sample_speed
                self.last_sample_at = now
                self.last_sample_bytes = downloaded
            speed = supplied_speed or self.measured_speed
            if not force and now - self.last_edit < 2.5:
                return
            self.last_edit = now

        if status == "processing":
            text = (
                "🛠 <b>مرحله آماده‌سازی ویدیو</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🎞 دانلود انجام شد؛ در حال آماده‌سازی فایل برای پخش روان…"
            )
        elif status == "starting":
            text = (
                f"📥 <b>در حال شروع دانلود {escape_text(self.title)}</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🔎 اتصال به YouTube و آماده‌سازی دریافت فایل…"
            )
        elif status == "finished":
            label = "آپلود" if self.stage == "upload" else "دانلود"
            text = (
                f"✅ <b>{label} کامل شد</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"📦 حجم منتقل‌شده: <b>{format_bytes(downloaded)}</b>"
            )
        else:
            percent = (downloaded / total * 100) if total > 0 else 0
            elapsed = max(0.1, now - self.started_at)
            average = downloaded / elapsed
            remaining = max(0, total - downloaded)
            eta_value = eta if eta is not None else (remaining / speed if speed > 0 and total else None)
            eta_text = format_time(eta_value)
            total_text = format_bytes(total) if total else "در حال تخمین…"
            percent_text = f"{percent:.1f}%" if total else "در حال دریافت اطلاعات"
            is_upload = self.stage == "upload"
            action = "آپلود" if is_upload else "دانلود"
            icon = "☁️" if is_upload else "📥"
            text = (
                f"{icon} <b>{action} ویدیو در حال انجام است</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"{progress_bar(percent)} <b>{percent_text}</b>\n"
                f"📦 منتقل‌شده: <b>{format_bytes(downloaded)}</b> از <b>{total_text}</b>\n"
                f"🚀 سرعت لحظه‌ای: <b>{format_speed(speed)}</b>\n"
                f"📈 میانگین سرعت: <b>{format_speed(average)}</b>\n"
                f"⏳ زمان باقی‌مانده: <b>{eta_text}</b>"
            )

        try:
            bot.edit_message_text(
                text, self.chat_id, self.message_id,
                parse_mode="HTML", disable_web_page_preview=True,
            )
        except Exception as exc:
            print("⚠️ Progress message update skipped:", repr(exc))


# ============================================================
# Fil.one upload with byte-level progress
# ============================================================

def upload_to_filon(file_path, object_name, download_filename, progress_callback=None):
    file_size = os.path.getsize(file_path)
    total_bytes = file_size * 2
    uploaded_bytes = 0
    callback_lock = threading.Lock()

    def on_upload(amount):
        nonlocal uploaded_bytes
        with callback_lock:
            uploaded_bytes += int(amount or 0)
            current = min(uploaded_bytes, total_bytes)
        if progress_callback:
            progress_callback({
                "status": "uploading",
                "downloaded_bytes": current,
                "total_bytes": total_bytes,
                "speed": 0,
            })

    print(f"⬆️ Uploading playback object to Fil.one: {file_path}")
    if progress_callback:
        progress_callback({"status": "uploading", "downloaded_bytes": 0, "total_bytes": total_bytes, "speed": 0})

    s3.upload_file(
        file_path, FILONE_BUCKET, object_name,
        ExtraArgs={"ContentType": "video/mp4", "ContentDisposition": "inline"},
        Callback=on_upload,
    )

    download_object_name = object_name.rsplit("/", 1)[0] + "/download.mp4"
    print(f"⬆️ Uploading download object to Fil.one: {download_object_name}")
    s3.upload_file(
        file_path, FILONE_BUCKET, download_object_name,
        ExtraArgs={
            "ContentType": "application/octet-stream",
            "ContentDisposition": f'attachment; filename="{download_filename}"',
        },
        Callback=on_upload,
    )

    print("✅ UPLOAD SUCCESS")
    playback_url = s3.generate_presigned_url(
        "get_object", Params={"Bucket": FILONE_BUCKET, "Key": object_name},
        ExpiresIn=FILONE_URL_EXPIRES,
    )
    download_url = s3.generate_presigned_url(
        "get_object", Params={"Bucket": FILONE_BUCKET, "Key": download_object_name},
        ExpiresIn=FILONE_URL_EXPIRES,
    )
    if not playback_url or not download_url:
        raise RuntimeError("ساخت لینک دانلود از Fil.one ناموفق بود.")
    if progress_callback:
        progress_callback({"status": "finished", "downloaded_bytes": total_bytes, "total_bytes": total_bytes, "speed": 0})
    print(f"🔗 Presigned URLs generated (expires in {FILONE_URL_EXPIRES}s)")
    return playback_url, download_url


# ============================================================
# Telegram commands and menus
# ============================================================

def setup_bot_commands():
    bot.set_my_commands([
        types.BotCommand("start", "منوی اصلی"),
        types.BotCommand("help", "راهنمای استفاده"),
        types.BotCommand("status", "وضعیت ربات"),
    ])
    print("✅ Professional bot menu configured.")


@bot.message_handler(commands=["start"])
def start(message):
    bot.send_message(
        message.chat.id,
        "🌟 <b>به YouTube Downloader خوش آمدی!</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🎬 ویدیوهای موردنظرت را با کیفیت دلخواه دریافت کن.\n"
        "⚡ وضعیت دانلود و آپلود را زنده دنبال کن.\n\n"
        "برای شروع، لینک YouTube را ارسال کن یا از منوی زیر استفاده کن.",
        reply_markup=main_menu(),
        disable_web_page_preview=True,
    )


@bot.message_handler(commands=["help"])
def help_command(message):
    bot.send_message(message.chat.id, help_text(), disable_web_page_preview=True)


@bot.message_handler(commands=["status"])
def status_command(message):
    with jobs_lock:
        busy = len(active_jobs)
    bot.send_message(
        message.chat.id,
        "📊 <b>وضعیت سرویس</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "🟢 ربات: فعال\n"
        f"⚙️ عملیات در حال اجرا: <b>{busy}</b>\n"
        f"🔗 اعتبار لینک‌های جدید: <b>{format_time(FILONE_URL_EXPIRES)}</b>",
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("menu_"))
def menu_callback(call):
    bot.answer_callback_query(call.id)
    if call.data == "menu_download":
        bot.send_message(call.message.chat.id, "🎬 <b>آماده دریافت لینک هستم.</b>\nلینک ویدیوی YouTube را ارسال کن.")
    elif call.data == "menu_help":
        bot.send_message(call.message.chat.id, help_text(), disable_web_page_preview=True)
    elif call.data == "menu_features":
        bot.send_message(call.message.chat.id, features_text())
    elif call.data == "menu_status":
        with jobs_lock:
            busy = len(active_jobs)
        bot.send_message(
            call.message.chat.id,
            "📊 <b>وضعیت سرویس</b>\n━━━━━━━━━━━━━━━━━━\n"
            "🟢 ربات فعال است\n"
            f"⚙️ عملیات در حال اجرا: <b>{busy}</b>\n"
            f"🔗 اعتبار لینک جدید: <b>{format_time(FILONE_URL_EXPIRES)}</b>",
        )


# ============================================================
# Receive and inspect YouTube URL
# ============================================================

@bot.message_handler(content_types=["text"], func=lambda message: True)
def handle_url(message):
    raw_text = (message.text or "").strip()
    links = extract_youtube_links(raw_text)

    if not links:
        bot.send_message(message.chat.id, "🔗 لطفاً یک لینک معتبر از YouTube ارسال کن.")
        return
    if len(links) > 1:
        bot.send_message(
            message.chat.id,
            "⚠️ <b>چند لینک در یک پیام دریافت شد.</b>\n"
            "برای جلوگیری از ترکیب شدن آدرس‌ها، لطفاً هر بار فقط <b>یک لینک YouTube</b> بفرست.",
            parse_mode="HTML",
        )
        print(f"⚠️ Multiple YouTube URLs rejected: {len(links)} links in one message.")
        return

    url = links[0]
    status = bot.send_message(
        message.chat.id,
        "🔎 <b>در حال بررسی ویدیو…</b>\n⏳ اطلاعات و کیفیت‌های قابل دریافت در حال استخراج است.",
    )
    try:
        video_info, quality_data = get_video_data(url)
        if not quality_data:
            raise RuntimeError("هیچ کیفیت قابل دریافتی پیدا نشد.")

        user_data[message.from_user.id] = {
            "url": url, "video_info": video_info, "quality_data": quality_data,
        }

        title = escape_text(video_info.get("title"))
        channel = escape_text(video_info.get("channel"))
        duration = escape_text(video_info.get("duration_text"))
        text = (
            "🎬 <b>ویدیو شناسایی شد</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"📌 <b>{title}</b>\n"
            f"📺 کانال: {channel}\n"
            f"⏱ مدت زمان: <b>{duration}</b>\n"
            f"👁 بازدید: <b>{format_number(video_info.get('views'))}</b>\n"
            f"👍 پسندها: <b>{format_number(video_info.get('likes'))}</b>\n\n"
            "🎯 <b>کیفیت موردنظرت را انتخاب کن:</b>"
        )
        markup = types.InlineKeyboardMarkup(row_width=2)
        buttons = [
            types.InlineKeyboardButton(
                f"🎥 {item['height']}p  ·  {item['size_text']}",
                callback_data=f"quality:{item['height']}",
            )
            for item in quality_data
        ]
        markup.add(*buttons)
        markup.row(types.InlineKeyboardButton("💬 مشاهده کامنت‌ها", callback_data="comments"))
        bot.edit_message_text(
            text, message.chat.id, status.message_id,
            reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True,
        )
    except Exception as exc:
        print("❌ Video inspection error:", repr(exc))
        bot.edit_message_text(
            "❌ <b>بررسی ویدیو ناموفق بود.</b>\n"
            "ممکن است YouTube دسترسی این ویدیو را محدود کرده باشد یا درخواست موقتاً با خطای 403/429 روبه‌رو شده باشد.\n"
            "لطفاً کمی بعد دوباره تلاش کن.",
            message.chat.id, status.message_id,
        )


# ============================================================
# Comments
# ============================================================

@bot.callback_query_handler(func=lambda call: call.data == "comments")
def comments_selected(call):
    bot.answer_callback_query(call.id, "⏳ در حال دریافت کامنت‌ها…")
    user = user_data.get(call.from_user.id)
    if not user:
        bot.send_message(call.message.chat.id, "⚠️ اطلاعات این ویدیو منقضی شده؛ لینک را دوباره ارسال کن.")
        return

    status = bot.send_message(call.message.chat.id, "💬 <b>در حال دریافت کامنت‌ها…</b>")
    try:
        comments = get_video_comments(user["url"], max_comments=100)
        if not comments:
            bot.edit_message_text(
                "💬 کامنتی دریافت نشد؛ ممکن است YouTube دسترسی به کامنت‌ها را محدود کرده باشد.",
                call.message.chat.id, status.message_id,
            )
            return

        output = "💬 <b>کامنت‌های ویدیو</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        for index, comment in enumerate(comments, start=1):
            block = (
                f"<b>{index}. {escape_text(comment['author'])}</b>\n"
                f"{escape_text(comment['text'])}\n"
                f"❤️ {format_number(comment['likes'])}\n\n"
            )
            if len(output + block) > 3800:
                bot.send_message(call.message.chat.id, output)
                output = ""
            output += block
        if output:
            bot.send_message(call.message.chat.id, output)
        bot.delete_message(call.message.chat.id, status.message_id)
    except Exception as exc:
        print("❌ Comments error:", repr(exc))
        bot.edit_message_text("❌ دریافت کامنت‌ها ناموفق بود.", call.message.chat.id, status.message_id)


# ============================================================
# Download, process and upload
# ============================================================

@bot.callback_query_handler(func=lambda call: call.data.startswith("quality:"))
def quality_selected(call):
    user_id = call.from_user.id
    user = user_data.get(user_id)
    if not user:
        bot.answer_callback_query(call.id, "اطلاعات درخواست منقضی شده است.")
        return

    with jobs_lock:
        if user_id in active_jobs:
            bot.answer_callback_query(call.id, "یک عملیات برای شما در حال اجراست.")
            return
        active_jobs.add(user_id)

    bot.answer_callback_query(call.id, "درخواست ثبت شد؛ عملیات شروع می‌شود.")
    chat_id = call.message.chat.id
    quality = call.data.split(":", 1)[1]
    title = user["video_info"].get("title") or "YouTube Video"
    status = bot.send_message(chat_id, "🚀 <b>در حال آماده‌سازی درخواست…</b>")
    file_path = None

    try:
        download_reporter = ProgressReporter(chat_id, status.message_id, "download", title)
        file_path = download_video(
            user["url"], quality,
            progress_callback=lambda data: download_reporter.update(data),
        )
        if not file_path or not os.path.exists(file_path):
            raise FileNotFoundError("فایل دانلودشده پیدا نشد.")

        file_size = os.path.getsize(file_path)
        file_size_mb = file_size / (1024 * 1024)
        download_reporter.update({"status": "processing", "downloaded_bytes": file_size, "total_bytes": file_size}, force=True)

        upload_reporter = ProgressReporter(chat_id, status.message_id, "upload", title)
        upload_reporter.update({
            "status": "uploading", "downloaded_bytes": 0,
            "total_bytes": file_size * 2, "speed": 0,
        }, force=True)

        video_id = user["video_info"].get("video_id") or "youtube_video"
        filename = sanitize_filename(title, quality)
        object_name = f"telegram-videos/{video_id}/{quality}p.mp4"
        playback_url, download_url = upload_to_filon(
            file_path, object_name, filename,
            progress_callback=lambda data: upload_reporter.update(data),
        )

        direct_sent = False
        if file_size_mb <= TELEGRAM_DIRECT_VIDEO_LIMIT_MB:
            try:
                upload_reporter.update({
                    "status": "finished", "downloaded_bytes": file_size * 2,
                    "total_bytes": file_size * 2,
                }, force=True)
                with open(file_path, "rb") as video_file:
                    bot.send_video(
                        chat_id, video_file, supports_streaming=True,
                        caption=(
                            "▶️ <b>پخش مستقیم در تلگرام</b>\n"
                            f"🎥 کیفیت: <b>{quality}p</b>\n"
                            f"📦 حجم: <b>{format_bytes(file_size)}</b>"
                        ),
                    )
                direct_sent = True
            except Exception as exc:
                print("⚠️ Telegram direct video delivery failed:", repr(exc))

        markup = types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            types.InlineKeyboardButton("▶️ پخش آنلاین ویدیو", url=playback_url),
            types.InlineKeyboardButton("⬇️ دانلود مستقیم فایل", url=download_url),
        )
        markup.add(types.InlineKeyboardButton("🎬 دانلود ویدیوی دیگر", callback_data="menu_download"))

        result_text = (
            "🎉 <b>ویدیوی شما آماده است!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"📌 {escape_text(title)}\n"
            f"🎥 کیفیت: <b>{quality}p</b>\n"
            f"📦 حجم: <b>{format_bytes(file_size)}</b>\n"
            f"🔗 اعتبار لینک: <b>{format_time(FILONE_URL_EXPIRES)}</b>\n\n"
            + ("📱 نسخه‌ای از ویدیو نیز در تلگرام ارسال شد.\n\n" if direct_sent else "")
            + "از دکمه‌های زیر برای پخش آنلاین یا دانلود فایل استفاده کن."
        )
        bot.edit_message_text(
            result_text, chat_id, status.message_id,
            reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True,
        )
        print("✅ Playback and download links sent.")

    except Exception as exc:
        print("❌ Quality processing error:", repr(exc))
        bot.edit_message_text(
            "❌ <b>عملیات کامل نشد.</b>\n"
            "ممکن است YouTube یا سرویس ذخیره‌سازی موقتاً در دسترس نباشد.\n"
            "لطفاً کمی بعد دوباره تلاش کن.",
            chat_id, status.message_id,
        )
    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
                print(f"🧹 Temporary file removed: {file_path}")
            except OSError as cleanup_error:
                print("⚠️ Temporary file cleanup failed:", repr(cleanup_error))
        with jobs_lock:
            active_jobs.discard(user_id)


# ============================================================
# Entrypoint
# ============================================================

if __name__ == "__main__":
    setup_bot_commands()
    print("🤖 YouTube Downloader Bot — Professional UI edition is running...")
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
