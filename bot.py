import os
import re
import asyncio
import shutil
import time
import random
from pathlib import Path
from typing import Optional, Tuple
import json
import uuid
import datetime

import aiohttp
import aiosqlite
from balethon import Client
from balethon.objects import InlineKeyboard, InlineKeyboardButton


# ===================== CONFIG =====================
BALE_BOT_TOKEN = os.getenv("BALE_BOT_TOKEN", "").strip()
if not BALE_BOT_TOKEN:
    raise RuntimeError("Missing BALE_BOT_TOKEN env var")

DB_PATH = os.getenv("DB_PATH", "bale_mirror.db").strip()

DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "./downloads")).resolve()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Public link publish (fallback when Bale can't upload)
PUBLIC_DIR = os.getenv("PUBLIC_DIR", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip()
PUBLIC_DIR_PATH = Path(PUBLIC_DIR).resolve() if PUBLIC_DIR else None
if PUBLIC_DIR_PATH:
    PUBLIC_DIR_PATH.mkdir(parents=True, exist_ok=True)

# Example you want:
# PUBLIC_BASE_URL="88.99.72.87/balethon"
# (you can also include scheme like https://... if you want)
BOT_USERNAME = os.getenv("BOT_USERNAME", "DownloadITBot").strip().lstrip("@")  # @DownloadITBot

MAX_SEND_MB = int(os.getenv("MAX_SEND_MB", "200"))
MAX_SEND_BYTES = MAX_SEND_MB * 1024 * 1024

SEND_FILE_THRESHOLD_BYTES = 10 * 1024 * 1024  # >10MB => prefer file/doc (not send_video)

CONCURRENCY = int(os.getenv("CONCURRENCY", "2"))
HISTORY_LIMIT = int(os.getenv("STATUS_LIMIT", "6"))
DAILY_FREE_LIMIT = int(os.getenv("DAILY_FREE_LIMIT", "3"))

# Admin / unlimited user (you)
ADMIN_USER_ID = 1148758379
ADMIN_USERNAME = "haajahmad"

URL_RE = re.compile(r"(https?://\S+)", re.IGNORECASE)
YTDLP_SITE_RE = re.compile(r"(youtube\.com|youtu\.be)", re.IGNORECASE)

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}

bot = Client(BALE_BOT_TOKEN)

HELP = (
    "🤖 DownloadITBot (Mirror/Leech)\n\n"
    "✅ /mirror لینک مستقیم فایل\n"
    "✅ Leech یوتیوب با yt-dlp + انتخاب کیفیت\n"
    "✅ سرچ یوتیوب با ارسال متن\n\n"
    "دستورها:\n"
    "/start\n"
    "/help\n"
    "/mirror <url>\n"
    "/status\n"
    "/cancel <job_id>\n"
    "/account (یا: حساب کاربری)\n"
    "/invite  (یا: دعوت دوستان)\n"
    "/upgrade (یا: ارتقا)\n\n"
    "یا فقط لینک/متن رو ارسال کن."
)

UPGRADE_INFO = (
    "💎 ارتقا حساب:\n"
    "1 ماه: 100,000 تومان\n"
    "3 ماه: 250,000 تومان\n"
    "12 ماه: 750,000 تومان\n\n"
    "برای خرید ارتقا با پشتیبانی تماس بگیرید."
)


# ===================== CALLBACK STORE (in-memory) =====================
PENDING = {}  # token -> dict(payload..., exp=timestamp)
PENDING_TTL = 15 * 60  # 15 minutes

def _token() -> str:
    return uuid.uuid4().hex[:16]

def pending_put(payload: dict) -> str:
    tok = _token()
    payload["exp"] = time.time() + PENDING_TTL
    PENDING[tok] = payload
    return tok

def pending_get(tok: str) -> Optional[dict]:
    p = PENDING.get(tok)
    if not p:
        return None
    if p.get("exp", 0) < time.time():
        PENDING.pop(tok, None)
        return None
    return p


# ===================== HELPERS =====================
def _is_timeout_exc(e: Exception) -> bool:
    name = e.__class__.__name__.lower()
    s = str(e).lower()
    return ("timeout" in name) or ("timeout" in s) or ("writetimeout" in name) or ("writetimeout" in s)

async def bale_retry(callable_fn, *args, tries: int = 4, base_delay: float = 1.2, **kwargs):
    last_exc = None
    for attempt in range(1, tries + 1):
        try:
            res = callable_fn(*args, **kwargs)
            if asyncio.iscoroutine(res):
                return await res
            return res
        except Exception as e:
            last_exc = e
            if not _is_timeout_exc(e) or attempt == tries:
                raise
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, 0.4)
            await asyncio.sleep(delay)
    raise last_exc

def _bar(pct: float) -> str:
    pct = max(0.0, min(100.0, pct))
    blocks = int(pct / 10)
    return "█" * blocks + "░" * (10 - blocks)

def fmt_bytes(n: float) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.2f} {units[i]}"

def is_video_file(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS

def extract_url(text: str) -> Optional[str]:
    m = URL_RE.search(text or "")
    return m.group(1) if m else None

def safe_name(name: str) -> str:
    name = re.sub(r"[^\w\-.() ]+", "_", name).strip("._ ")
    return name[:180] if len(name) > 180 else (name or "file.bin")

def guess_filename_from_url(url: str) -> str:
    tail = url.split("?")[0].rstrip("/").split("/")[-1]
    return safe_name(tail) if tail else "file.bin"

def is_ytdlp_url(url: str) -> bool:
    return bool(YTDLP_SITE_RE.search(url))

async def bot_reply(message, text: str):
    try:
        r = message.reply(text)
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        try:
            chat_id = str(getattr(getattr(message, "chat", None), "id", "0"))
            await create_status_message(bot, chat_id, text)
        except Exception:
            pass

def publish_file(file_path: Path) -> Optional[str]:
    """
    Copy to PUBLIC_DIR using a safe short filename,
    then return PUBLIC_BASE_URL link.
    Example: https://example.com/files/YjZaLqC9_z8.mp4
    """

    if not (PUBLIC_DIR_PATH and PUBLIC_BASE_URL):
        return None

    # Extract YouTube ID if present inside filename: [YjZaLqC9_z8]
    m = re.search(r"\[([a-zA-Z0-9_-]{6,})\]", file_path.name)
    if m:
        video_id = m.group(1)
        safe_filename = f"{video_id}{file_path.suffix.lower()}"
    else:
        # fallback: random safe name
        safe_filename = f"file_{uuid.uuid4().hex[:8]}{file_path.suffix.lower()}"

    dest = PUBLIC_DIR_PATH / safe_filename

    # Copy file into public folder
    if dest.resolve() != file_path.resolve():
        shutil.copy2(file_path, dest)

    # Return clean public URL
    return f"{PUBLIC_BASE_URL.rstrip('/')}/{dest.name}"

def _now_ts() -> int:
    return int(time.time())

def _today_str() -> str:
    return datetime.date.today().isoformat()

def _fmt_dt(ts: int) -> str:
    if not ts:
        return "—"
    dt = datetime.datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d %H:%M")


# ===================== DB =====================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            url TEXT NOT NULL,
            status TEXT NOT NULL,
            file_path TEXT,
            public_url TEXT,
            error TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_chat ON jobs(chat_id, id)")

        await db.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            username TEXT,
            plan_expires_at INTEGER DEFAULT 0,
            daily_date TEXT,
            daily_used INTEGER DEFAULT 0,
            referred_by TEXT,
            referral_rewarded INTEGER DEFAULT 0,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """)
        await db.commit()

async def db_get_user(user_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT user_id, username, plan_expires_at, daily_date, daily_used, referred_by, referral_rewarded "
            "FROM users WHERE user_id=?",
            (user_id,)
        )
        return await cur.fetchone()

async def db_upsert_user(user_id: str, username: str):
    row = await db_get_user(user_id)
    if row:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
            await db.commit()
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO users(user_id, username, daily_date, daily_used) VALUES(?,?,?,?)",
            (user_id, username, _today_str(), 0)
        )
        await db.commit()

async def db_reset_daily_if_needed(user_id: str):
    row = await db_get_user(user_id)
    if not row:
        return
    daily_date = row[3] or ""
    if daily_date != _today_str():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE users SET daily_date=?, daily_used=0 WHERE user_id=?", (_today_str(), user_id))
            await db.commit()

async def db_inc_daily(user_id: str):
    await db_reset_daily_if_needed(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET daily_used=daily_used+1 WHERE user_id=?", (user_id,))
        await db.commit()

async def db_daily_status(user_id: str):
    await db_reset_daily_if_needed(user_id)
    row = await db_get_user(user_id)
    if not row:
        return (0, DAILY_FREE_LIMIT, 0)
    used = int(row[4] or 0)
    plan_expires_at = int(row[2] or 0)
    return (used, DAILY_FREE_LIMIT, plan_expires_at)

async def db_add_plan_seconds(user_id: str, seconds: int):
    row = await db_get_user(user_id)
    now = _now_ts()
    if not row:
        await db_upsert_user(user_id, "")
        row = await db_get_user(user_id)

    plan_expires_at = int(row[2] or 0)
    base = plan_expires_at if plan_expires_at > now else now
    new_exp = base + seconds

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET plan_expires_at=? WHERE user_id=?", (new_exp, user_id))
        await db.commit()

async def db_set_referred_by(invitee_id: str, inviter_id: str):
    # set only once
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET referred_by=?, referral_rewarded=0 "
            "WHERE user_id=? AND (referred_by IS NULL OR referred_by='')",
            (inviter_id, invitee_id)
        )
        await db.commit()

async def db_mark_referral_rewarded(invitee_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET referral_rewarded=1 WHERE user_id=?", (invitee_id,))
        await db.commit()

async def db_add_job(chat_id: str, user_id: str, url: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO jobs(chat_id,user_id,url,status) VALUES(?,?,?,?)",
            (chat_id, user_id, url, "queued")
        )
        await db.commit()
        return cur.lastrowid

async def db_update_job(job_id: int, **fields):
    if not fields:
        return
    keys = list(fields.keys())
    values = [fields[k] for k in keys]
    sets = ", ".join([f"{k}=?" for k in keys])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*values, job_id))
        await db.commit()

async def db_last_jobs(chat_id: str, limit: int = 6):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id,url,status,public_url,file_path,error,created_at "
            "FROM jobs WHERE chat_id=? ORDER BY id DESC LIMIT ?",
            (chat_id, limit)
        )
        return await cur.fetchall()


# ===================== LIMIT / PLAN =====================
def is_admin(user_id: str, username: str) -> bool:
    try:
        if int(user_id) == int(ADMIN_USER_ID):
            return True
    except Exception:
        pass
    if (username or "").lower() == ADMIN_USERNAME.lower():
        return True
    return False

async def can_user_leech(user_id: str, username: str) -> Tuple[bool, str]:
    if is_admin(user_id, username):
        return True, ""

    await db_upsert_user(user_id, username or "")
    used, limit_, plan_expires_at = await db_daily_status(user_id)
    now = _now_ts()

    if plan_expires_at and plan_expires_at > now:
        return True, ""

    if used >= limit_:
        msg = (
            f"⛔️ سقف روزانه شما پر شده.\n"
            f"📌 امروز: {used}/{limit_}\n\n"
            f"{UPGRADE_INFO}\n\n"
            f"یا با دعوت دوستان، 1 روز ارتقا رایگان بگیر 🙂"
        )
        return False, msg

    return True, ""


# ===================== PROGRESS MSG =====================
class LiveProgress:
    def __init__(self, client: Client, chat_id: str, message_id: int, title: str = ""):
        self.client = client
        self.chat_id = chat_id
        self.message_id = message_id
        self.title = title
        self._last_edit = 0.0
        self._min_interval = 2.0

    async def update(self, text: str, force: bool = False):
        now = time.time()
        if (not force) and (now - self._last_edit) < self._min_interval:
            return
        self._last_edit = now
        try:
            await bale_retry(self.client.edit_message_text, self.chat_id, self.message_id, text, tries=3)
        except Exception:
            pass

    async def done(self, text: str):
        await self.update(text, force=True)

async def create_status_message(client: Client, chat_id: str, text: str, reply_markup=None):
    if hasattr(client, "send_message"):
        try:
            return await client.send_message(chat_id, text, reply_markup=reply_markup)
        except TypeError:
            return await client.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
    raise RuntimeError("Client.send_message not available in this balethon version")


# ===================== YT SEARCH + KEYBOARDS =====================
_PROGRESS_RE = re.compile(
    r"(?:download:)?\[download\]\s+(?P<pct>\d+(?:\.\d+)?)%.*?at\s+(?P<speed>[\d\.]+[KMG]?i?B/s).*?ETA\s+(?P<eta>[\d:]+)",
    re.IGNORECASE,
)

async def ytdlp_search(query: str, limit: int = 5) -> list[dict]:
    if not shutil.which("yt-dlp"):
        raise RuntimeError("yt-dlp is not installed.")
    target = f"ytsearch{limit}:{query}"
    cmd = ["yt-dlp", "--flat-playlist", "--dump-json", "--no-warnings", target]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(("yt-dlp search failed: " + (err or b"").decode(errors="ignore"))[:900])

    results = []
    for line in out.splitlines():
        try:
            j = json.loads(line.decode("utf-8", errors="ignore"))
            vid = j.get("id")
            title = j.get("title") or "Untitled"
            if vid:
                results.append({"id": vid, "title": title, "url": f"https://www.youtube.com/watch?v={vid}"})
        except Exception:
            continue
    return results

def build_search_keyboard(results: list[dict]) -> InlineKeyboard:
    tok = pending_put({"type": "search", "results": results})
    rows = []
    for i, r in enumerate(results):
        title = r["title"]
        if len(title) > 42:
            title = title[:42] + "…"
        rows.append([InlineKeyboardButton(text=f"{i+1}. {title}", callback_data=f"S|{tok}|{i}")])
    return InlineKeyboard(*rows)

def build_quality_keyboard(url: str) -> InlineKeyboard:
    tok = pending_put({"type": "quality", "url": url})

    video_quals = [
        ("🎬 360p",  "bv*[height<=360][ext=mp4]+ba[ext=m4a]/b[height<=360]/best[height<=360]"),
        ("🎬 480p",  "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480]/best[height<=480]"),
        ("🎬 720p",  "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720]/best[height<=720]"),
        ("🎬 1080p", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080]/best[height<=1080]"),
    ]
    audio_opts = [
        ("🎵 Audio (m4a)", "bestaudio[ext=m4a]/bestaudio", "m4a"),
        ("🎵 Audio (mp3)", "bestaudio/best", "mp3"),
    ]

    rows = [
        [
            InlineKeyboardButton(text=audio_opts[0][0], callback_data=f"Q|{tok}|A0"),
            InlineKeyboardButton(text=audio_opts[1][0], callback_data=f"Q|{tok}|A1"),
        ]
    ]
    for i, (label, _) in enumerate(video_quals):
        rows.append([InlineKeyboardButton(text=label, callback_data=f"Q|{tok}|V{i}")])

    return InlineKeyboard(*rows)


# ===================== SEND HELPERS =====================
async def send_via_message_reply(message, file_path: Path) -> bool:
    """Fallback sender that correctly awaits async reply_* methods."""
    for method_name in ("reply_document", "reply_file", "reply_media"):
        fn = getattr(message, method_name, None)
        if not fn:
            continue
        try:
            r = fn(str(file_path))
            if asyncio.iscoroutine(r):
                await r
            return True
        except TypeError:
            try:
                r = fn(document=str(file_path))
                if asyncio.iscoroutine(r):
                    await r
                return True
            except Exception:
                continue
        except Exception:
            continue
    return False

async def send_video_with_status(client: Client, chat_id: str, reply_to_message_id: Optional[int], file_path: Path, prog: LiveProgress):
    size = file_path.stat().st_size
    start = time.time()
    spinner = ["⠋","⠙","⠹","⠸","⠼","⠴","⠦","⠧","⠇","⠏"]
    stop_flag = False

    async def ticker():
        i = 0
        while not stop_flag:
            elapsed = max(0.1, time.time() - start)
            avg = size / elapsed
            await prog.update(
                f"⬆️ Uploading (video)...\n"
                f"{spinner[i % len(spinner)]} Elapsed: {elapsed:.1f}s\n"
                f"📦 Size: {fmt_bytes(size)}\n"
                f"🚀 Avg speed: {fmt_bytes(avg)}/s"
            )
            i += 1
            await asyncio.sleep(1.0)

    tick_task = asyncio.create_task(ticker())
    try:
        try:
            msg = await bale_retry(
                client.send_video,
                chat_id=chat_id,
                video=str(file_path),
                caption=file_path.name,
                reply_to_message_id=reply_to_message_id,
                tries=4
            )
        except TypeError:
            msg = await bale_retry(client.send_video, chat_id, str(file_path), tries=4)
    finally:
        stop_flag = True
        try:
            await tick_task
        except Exception:
            pass

    elapsed = max(0.1, time.time() - start)
    avg = size / elapsed
    await prog.done(
        f"✅ Uploaded.\n"
        f"📦 {fmt_bytes(size)}\n"
        f"🚀 Avg upload: {fmt_bytes(avg)}/s\n"
        f"🎬 Sent as video."
    )
    return msg

async def send_file_with_status(client: Client, chat_id: str, reply_to_message_id: Optional[int], file_path: Path, prog: LiveProgress):
    size = file_path.stat().st_size
    start = time.time()
    spinner = ["⠋","⠙","⠹","⠸","⠼","⠴","⠦","⠧","⠇","⠏"]
    stop_flag = False

    async def ticker():
        i = 0
        while not stop_flag:
            elapsed = max(0.1, time.time() - start)
            avg = size / elapsed
            await prog.update(
                f"⬆️ Uploading (file)...\n"
                f"{spinner[i % len(spinner)]} Elapsed: {elapsed:.1f}s\n"
                f"📦 Size: {fmt_bytes(size)}\n"
                f"🚀 Avg speed: {fmt_bytes(avg)}/s"
            )
            i += 1
            await asyncio.sleep(1.0)

    tick_task = asyncio.create_task(ticker())
    try:
        if hasattr(client, "send_file"):
            sender = client.send_file
            kwargs = dict(chat_id=chat_id, file=str(file_path), caption=file_path.name, reply_to_message_id=reply_to_message_id)
        elif hasattr(client, "send_document"):
            sender = client.send_document
            kwargs = dict(chat_id=chat_id, document=str(file_path), caption=file_path.name, reply_to_message_id=reply_to_message_id)
        else:
            raise RuntimeError("Neither send_file nor send_document is available in this balethon version")

        try:
            msg = await bale_retry(sender, tries=4, **kwargs)
        except TypeError:
            msg = await bale_retry(sender, chat_id, str(file_path), tries=4)
    finally:
        stop_flag = True
        try:
            await tick_task
        except Exception:
            pass

    elapsed = max(0.1, time.time() - start)
    avg = size / elapsed
    await prog.done(
        f"✅ Uploaded.\n"
        f"📦 {fmt_bytes(size)}\n"
        f"🚀 Avg upload: {fmt_bytes(avg)}/s\n"
        f"📎 Sent as file."
    )
    return msg


# ===================== DOWNLOADERS =====================
async def ytdlp_download_with_progress(url: str, out_dir: Path, prog: LiveProgress, mode: str = "video",
                                      fmt: Optional[str] = None, audio_fmt: Optional[str] = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)

    if not shutil.which("yt-dlp"):
        raise RuntimeError("yt-dlp is not installed.")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed.")
    if not shutil.which("node"):
        raise RuntimeError("nodejs runtime not found.")

    cookies_path = os.getenv("YTDLP_COOKIES", "").strip()
    if not cookies_path or not Path(cookies_path).exists():
        raise RuntimeError("YouTube requires login on this server IP. Set YTDLP_COOKIES to a valid cookies.txt path.")

    out_tmpl = str(out_dir / "%(title).160s [%(id)s].%(ext)s")
    selected_fmt = fmt or "bv*[height<=360][ext=mp4]+ba[ext=m4a]/b[height<=360]/best[height<=360]"

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--newline",
        "--progress",
        "--progress-template",
        "download:[download] %(progress._percent_str)s at %(progress._speed_str)s ETA %(progress._eta_str)s",
        "--retries", "5",
        "--fragment-retries", "5",
        "--extractor-retries", "5",
        "--concurrent-fragments", "4",
        "--js-runtimes", "node",
        "--remote-components", "ejs:github",
        "--cookies", cookies_path,
    ]

    if mode == "audio":
        cmd += ["-f", selected_fmt, "--extract-audio"]
        if (audio_fmt or "").lower() == "mp3":
            cmd += ["--audio-format", "mp3"]
        else:
            cmd += ["--audio-format", "m4a"]
    else:
        cmd += ["-f", selected_fmt, "--merge-output-format", "mp4"]

    cmd += ["-o", out_tmpl, url]

    await prog.update(f"⏬ Downloading...\n{url}", force=True)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    last_pct = last_speed = last_eta = None
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            s = line.decode(errors="ignore").strip()
            m = _PROGRESS_RE.search(s)
            if m:
                pct = m.group("pct")
                speed = m.group("speed")
                eta = m.group("eta")
                last_pct, last_speed, last_eta = pct, speed, eta
                try:
                    bar_blocks = max(0, min(10, int(float(pct) / 10)))
                except Exception:
                    bar_blocks = 0
                bar = "█" * bar_blocks + "░" * (10 - bar_blocks)
                await prog.update(
                    f"⏬ Downloading...\n"
                    f"[{bar}] {pct}%\n"
                    f"🚀 Speed: {speed}\n"
                    f"⏳ ETA: {eta}"
                )

        code = await proc.wait()
        if code != 0:
            raise RuntimeError("yt-dlp failed (see server logs)")
    finally:
        if proc.returncode is None:
            proc.kill()

    files = sorted([p for p in out_dir.glob("*") if p.is_file()], key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        raise RuntimeError("yt-dlp finished but no output file found")

    await prog.done(
        f"✅ Download complete.\n"
        f"{files[0].name}\n"
        f"{('Last: ' + str(last_pct) + ' @ ' + str(last_speed) + ' ETA ' + str(last_eta)) if last_pct else ''}"
    )
    return files[0]

async def http_download_with_progress(url: str, out_path: Path, prog: LiveProgress):
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=300)
    headers = {"User-Agent": "DownloadITBot/1.0"}

    await prog.update(f"⏬ Downloading (http)...\n{url}", force=True)

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url, allow_redirects=True) as r:
            r.raise_for_status()

            total = r.headers.get("Content-Length")
            total = int(total) if total and total.isdigit() else None

            downloaded = 0
            start = time.time()
            last_update = 0.0

            with open(out_path, "wb") as f:
                async for chunk in r.content.iter_chunked(1024 * 128):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)

                    now = time.time()
                    if now - last_update >= 1.0:
                        last_update = now
                        elapsed = max(0.1, now - start)
                        speed = downloaded / elapsed

                        if total:
                            pct = (downloaded / total) * 100.0
                            eta = int((total - downloaded) / max(1.0, speed))
                            await prog.update(
                                f"⏬ Downloading (http)...\n"
                                f"[{_bar(pct)}] {pct:.1f}%\n"
                                f"📦 {fmt_bytes(downloaded)} / {fmt_bytes(total)}\n"
                                f"🚀 Speed: {fmt_bytes(speed)}/s\n"
                                f"⏳ ETA: {eta}s"
                            )
                        else:
                            await prog.update(
                                f"⏬ Downloading (http)...\n"
                                f"📦 {fmt_bytes(downloaded)}\n"
                                f"🚀 Speed: {fmt_bytes(speed)}/s"
                            )

    await prog.update("✅ Download complete.", force=True)
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("aria2 download finished but output file is missing or empty")
    return out_path

_ARIA2_RE = re.compile(
    r"\(#(?P<gid>[0-9a-fA-F]+)\)\s+DL:(?P<dl>[\d\.]+[KMG]?i?B)\s+"
    r"(?P<done>[\d\.]+[KMG]?i?B)\s*/\s*(?P<total>[\d\.]+[KMG]?i?B)\s*"
    r"\((?P<pct>\d+)%\)\s*ETA:(?P<eta>[\d\w]+)",
    re.IGNORECASE,
)

async def aria2_download_with_progress(url: str, out_dir: Path, out_name: str, prog: LiveProgress) -> Path:
    cmd = [
        "aria2c",
        "--allow-overwrite=true",
        "--file-allocation=none",
        "--max-connection-per-server=8",
        "--split=8",
        "--min-split-size=1M",
        "--summary-interval=1",
        "--console-log-level=notice",
        "--enable-color=false",
        "--dir", str(out_dir),
        "--out", out_name,
        url
    ]

    await prog.update(f"⏬ Downloading (aria2c)...\n{url}", force=True)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT
    )

    last_line = ""
    try:
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            s = line.decode(errors="ignore").strip()
            if not s:
                continue
            last_line = s

            m = _ARIA2_RE.search(s)
            if m:
                pct = float(m.group("pct"))
                dl = m.group("dl")
                eta = m.group("eta")
                await prog.update(
                    f"⏬ Downloading (aria2c)...\n"
                    f"[{_bar(pct)}] {pct:.0f}%\n"
                    f"🚀 Speed: {dl}/s\n"
                    f"⏳ ETA: {eta}"
                )

        code = await proc.wait()
        if code != 0:
            raise RuntimeError(("aria2c failed: " + last_line)[:900])
    finally:
        if proc.returncode is None:
            proc.kill()

    out_path = out_dir / out_name
    if not out_path.exists():
        files = sorted([p for p in out_dir.glob("*") if p.is_file()], key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            raise RuntimeError("aria2c finished but no output file found")
        out_path = files[0]

    await prog.update("✅ Download complete.", force=True)
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("HTTP download finished but output file is missing or empty")
    return out_path


# ===================== JOB SYSTEM (same loop as handlers) =====================
job_queue = None
active_tasks = {}

_INIT_DONE = False
_INIT_LOCK = asyncio.Lock()

async def ensure_runtime_started():
    global _INIT_DONE, job_queue
    if _INIT_DONE:
        return
    async with _INIT_LOCK:
        if _INIT_DONE:
            return
        await init_db()
        job_queue = asyncio.Queue()
        for i in range(CONCURRENCY):
            asyncio.create_task(worker_loop(i))
        _INIT_DONE = True

async def send_result_with_progress(message, job_id: int, file_path: Path, prog: LiveProgress):
    """
    Required behavior:
    - If Bale upload fails => send PUBLIC LINK, NOT server path.
    """
    size = file_path.stat().st_size
    chat_id = str(getattr(getattr(message, "chat", None), "id", "0"))
    reply_to = getattr(message, "id", None)

    # Try Bale upload first
    if size <= MAX_SEND_BYTES:
        try:
            if size > SEND_FILE_THRESHOLD_BYTES:
                await prog.update("⬆️ Preparing upload (file)...", force=True)
                await send_file_with_status(bot, chat_id, reply_to, file_path, prog)
                await bot_reply(message, f"✅ Job #{job_id} تمام شد.\n📎 فایل ارسال شد: {file_path.name}")
                return

            # <=10MB: send_video if video
            if is_video_file(file_path) and hasattr(bot, "send_video"):
                await prog.update("⬆️ Preparing upload (video)...", force=True)
                await send_video_with_status(bot, chat_id, reply_to, file_path, prog)
                await bot_reply(message, f"✅ Job #{job_id} تمام شد.\n🎬 ویدیو ارسال شد: {file_path.name}")
                return

            # non-video <=10MB fallback reply
            ok = await send_via_message_reply(message, file_path)
            if ok:
                await prog.done("✅ Uploaded (reply file).")
                await bot_reply(message, f"✅ Job #{job_id} تمام شد.\n📦 فایل ارسال شد: {file_path.name}")
                return

        except Exception:
            # Upload failed -> publish link (do not send server path)
            pass

    # Always send link if possible
    public_url = publish_file(file_path)
    if public_url:
        await db_update_job(job_id, public_url=public_url)
        await prog.done("✅ Done. Sent public link.")
        await bot_reply(
            message,
            f"✅ Job #{job_id} تمام شد.\n📦 فایل: {file_path.name}\n🔗 لینک دانلود:\n{public_url}"
        )
        return

    await prog.done("⚠️ Upload failed and public link not configured.")
    await bot_reply(
        message,
        "❌ ارسال به بله انجام نشد و لینک عمومی هم تنظیم نیست.\n\n"
        "✅ لطفاً این دو متغیر را تنظیم کن:\n"
        "PUBLIC_DIR=/path/to/public\n"
        "PUBLIC_BASE_URL=88.99.72.87/balethon\n\n"
        "تا همیشه لینک مثل:\n"
        "88.99.72.87/balethon/asd.mp4\n"
        "برای کاربر ارسال شود."
    )

async def cleanup_job_dir(job_dir: Path, keep_file: Optional[Path] = None):
    try:
        if not job_dir.exists():
            return
        for item in job_dir.iterdir():
            if keep_file and item.resolve() == keep_file.resolve():
                continue
            if item.is_file() or item.is_symlink():
                item.unlink(missing_ok=True)
            elif item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
        if not any(job_dir.iterdir()):
            job_dir.rmdir()
    except Exception:
        pass

async def worker_loop(worker_id: int):
    assert job_queue is not None
    while True:
        job_id, message, url, mode, fmt, audio_fmt = await job_queue.get()
        status_msg_id = None
        chat_id = "0"
        try:
            chat_id = str(getattr(getattr(message, "chat", None), "id", "0"))
            await db_update_job(job_id, status="downloading")

            status_msg = await bale_retry(create_status_message, bot, chat_id, f"⏳ Job #{job_id} started...", tries=3)
            status_msg_id = getattr(status_msg, "id", None) or getattr(status_msg, "message_id", None)
            if status_msg_id is None:
                try:
                    status_msg_id = status_msg.get("id") or status_msg.get("message_id")
                except Exception:
                    status_msg_id = None
            if status_msg_id is None:
                raise RuntimeError(f"Could not detect status message id (type={type(status_msg)}).")

            prog = LiveProgress(bot, chat_id, int(status_msg_id), title=f"Job {job_id}")

            job_dir = DOWNLOAD_DIR / f"job_{job_id}"
            job_dir.mkdir(parents=True, exist_ok=True)

            async def do_download():
                if is_ytdlp_url(url):
                    m = mode or "video"
                    return await ytdlp_download_with_progress(url, job_dir, prog, mode=m, fmt=fmt, audio_fmt=audio_fmt)

                out_name = safe_name(guess_filename_from_url(url))
                out_path = job_dir / out_name
                if out_path.exists():
                    out_name = f"{job_id}_{out_name}"
                    out_path = job_dir / out_name

                await prog.update("⏬ Downloading direct link...", force=True)
                if shutil.which("aria2c"):
                    p = await aria2_download_with_progress(url, job_dir, out_name, prog)
                else:
                    await http_download_with_progress(url, out_path, prog)
                    p = out_path
                await prog.update("✅ Download complete.", force=True)
                return p

            task = asyncio.create_task(do_download())
            active_tasks[job_id] = task

            file_path = await task
            await db_update_job(job_id, status="done", file_path=str(file_path))
            await send_result_with_progress(message, job_id, file_path, prog)

        except asyncio.CancelledError:
            try:
                await db_update_job(job_id, status="cancelled", error="cancelled")
            except Exception:
                pass
            try:
                if status_msg_id is not None:
                    await bale_retry(bot.edit_message_text, chat_id, int(status_msg_id), f"⛔️ Job #{job_id} cancelled.", tries=3)
            except Exception:
                pass
            await bot_reply(message, f"⛔️ Job #{job_id} لغو شد.")

        except Exception as e:
            err_text = (str(e) or repr(e) or "unknown error")[:900]
            try:
                await db_update_job(job_id, status="error", error=err_text)
            except Exception:
                pass
            try:
                if status_msg_id is not None:
                    await bale_retry(bot.edit_message_text, chat_id, int(status_msg_id), f"❌ Job #{job_id} error:\n{err_text[:600]}", tries=3)
            except Exception:
                pass
            await bot_reply(message, f"❌ خطا در Job #{job_id}:\n{err_text}")

        finally:
            try:
                if 'job_dir' in locals():
                    await cleanup_job_dir(job_dir)
            finally:
                active_tasks.pop(job_id, None)
                job_queue.task_done()


# ===================== REFERRAL =====================
def referral_link_for(user_id: str) -> str:
    # exactly as you requested
    return f"https://ble.ir/{BOT_USERNAME}?ref={user_id}"

def parse_ref_from_start_arg(arg: str) -> Optional[str]:
    """
    Accepts many forms:
    - "ref=1148758379"
    - "ref_1148758379"
    - "1148758379"
    """
    a = (arg or "").strip()
    if not a:
        return None

    # query style
    m = re.search(r"ref=([0-9]{5,20})", a)
    if m:
        return m.group(1)

    # ref_ style
    if a.startswith("ref_") and a[4:].isdigit():
        return a[4:]

    # just digits
    if a.isdigit():
        return a

    return None


# ===================== CALLBACK QUERY =====================
@bot.on_callback_query()
async def on_callback_query(callback_query):
    await ensure_runtime_started()
    assert job_queue is not None

    data = (getattr(callback_query, "data", "") or "").strip()
    if not data:
        return

    parts = data.split("|")
    if len(parts) < 3:
        return

    kind, tok, sel = parts[0], parts[1], parts[2]
    payload = pending_get(tok)
    if not payload:
        try:
            await callback_query.answer("Expired. Please try again.")
        except Exception:
            pass
        return

    msg = getattr(callback_query, "message", None)
    chat_id = str(getattr(getattr(msg, "chat", None), "id", "0"))
    author_id = str(getattr(getattr(callback_query, "author", None), "id", "0"))
    author_username = str(getattr(getattr(callback_query, "author", None), "username", "") or "")

    # Limit check BEFORE creating jobs
    ok, deny_msg = await can_user_leech(author_id, author_username)
    if not ok:
        try:
            await callback_query.answer("Limit reached")
        except Exception:
            pass
        await create_status_message(bot, chat_id, deny_msg)
        return

    # Search selection -> show quality keyboard
    if kind == "S" and payload.get("type") == "search":
        try:
            idx = int(sel)
        except Exception:
            return
        results = payload.get("results") or []
        if idx < 0 or idx >= len(results):
            return
        url = results[idx]["url"]

        kb = build_quality_keyboard(url)
        try:
            await callback_query.answer("Choose quality…")
        except Exception:
            pass

        await create_status_message(bot, chat_id, f"🔎 Selected:\n{url}\n\n🎛️ Choose quality:", reply_markup=kb)
        return

    # Quality selection -> enqueue job
    if kind == "Q" and payload.get("type") == "quality":
        url = payload["url"]

        video_formats = [
            "bv*[height<=360][ext=mp4]+ba[ext=m4a]/b[height<=360]/best[height<=360]",
            "bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[height<=480]/best[height<=480]",
            "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720]/best[height<=720]",
            "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080]/best[height<=1080]",
        ]
        audio_options = [
            ("bestaudio[ext=m4a]/bestaudio", "m4a"),
            ("bestaudio/best", "mp3"),
        ]

        mode = "video"
        fmt = None
        audio_fmt = None

        try:
            if sel.startswith("V"):
                qidx = int(sel[1:])
                fmt = video_formats[max(0, min(qidx, len(video_formats)-1))]
                mode = "video"
            elif sel.startswith("A"):
                aidx = int(sel[1:])
                aidx = max(0, min(aidx, len(audio_options)-1))
                fmt, audio_fmt = audio_options[aidx]
                mode = "audio"
            else:
                return
        except Exception:
            return

        jid = await db_add_job(chat_id, author_id, url)
        await db_update_job(jid, status="queued")

        # Consume quota for free users only (admin + active plan excluded)
        if not is_admin(author_id, author_username):
            used, limit_, plan_exp = await db_daily_status(author_id)
            if not (plan_exp and plan_exp > _now_ts()):
                await db_inc_daily(author_id)

        try:
            await callback_query.answer(f"Queued Job #{jid}")
        except Exception:
            pass

        await job_queue.put((jid, msg, url, mode, fmt, audio_fmt))
        await create_status_message(bot, chat_id, f"✅ Job #{jid} queued.\n{url}")
        return


# ===================== MESSAGE HANDLER =====================
@bot.on_message()
async def on_message(message):
    await ensure_runtime_started()
    assert job_queue is not None

    text = (getattr(message, "text", "") or "").strip()
    if not text:
        return

    chat_id = str(getattr(getattr(message, "chat", None), "id", "0"))
    user_id = str(getattr(getattr(message, "author", None), "id", "0"))
    username = str(getattr(getattr(message, "author", None), "username", "") or "")
    low = text.lower()

    await db_upsert_user(user_id, username)

    # /start + referral
    if low.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2:
            inviter = parse_ref_from_start_arg(parts[1].strip())
            if inviter and inviter != user_id:
                # ensure inviter exists
                await db_upsert_user(inviter, "")
                await db_set_referred_by(user_id, inviter)

                # reward only once per invitee
                row = await db_get_user(user_id)
                if row and int(row[6] or 0) == 0:
                    await db_add_plan_seconds(inviter, 24 * 3600)  # +1 day
                    await db_mark_referral_rewarded(user_id)

        await bot_reply(message, "سلام 👋\n" + HELP)
        return

    if low.startswith("/help"):
        await bot_reply(message, HELP)
        return

    # Persian menu commands
    if text.strip() == "حساب کاربری" or low.startswith("/account"):
        used, limit_, plan_exp = await db_daily_status(user_id)
        now = _now_ts()
        active = plan_exp > now
        msg = (
            "👤 حساب کاربری\n\n"
            f"🆔 ID: {user_id}\n"
            f"👤 Username: @{username if username else '—'}\n"
            f"📌 مصرف امروز: {used}/{limit_}\n"
            f"💎 وضعیت ارتقا: {'فعال ✅' if active else 'غیرفعال ❌'}\n"
            f"⏳ پایان ارتقا: {_fmt_dt(plan_exp) if active else '—'}\n"
        )
        await create_status_message(bot, chat_id, msg)
        return

    if text.strip() == "دعوت دوستان" or low.startswith("/invite"):
        invite_msg = (
            "🤝 دعوت دوستان\n\n"
            "با دعوت هر دوست که بات را /start کند، شما 1 روز ارتقا رایگان می‌گیرید ✅\n\n"
            f"🔗 لینک دعوت شما:\n{referral_link_for(user_id)}\n\n"
            "دوستت باید از همین لینک وارد بات شود."
        )
        await create_status_message(bot, chat_id, invite_msg)
        return

    if text.strip() == "ارتقا" or low.startswith("/upgrade"):
        await create_status_message(bot, chat_id, UPGRADE_INFO)
        return

    if low.startswith("/status"):
        rows = await db_last_jobs(chat_id, limit=HISTORY_LIMIT)
        if not rows:
            await bot_reply(message, "هیچ Job ای ثبت نشده.")
            return
        lines = ["📊 آخرین Job ها:"]
        for (jid, url, status, public_url, file_path, err, created) in rows:
            short = url[:45] + ("..." if len(url) > 45 else "")
            extra = ""
            if status == "done":
                extra = " | 🔗 لینک آماده" if public_url else ""
            if status == "error" and err:
                extra = " | ❌ error"
            lines.append(f"#{jid} | {status}{extra}\n{short}")
        await bot_reply(message, "\n\n".join(lines))
        return

    if low.startswith("/cancel"):
        parts = text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            await bot_reply(message, "فرمت درست:\n/cancel 123")
            return
        jid = int(parts[1])

        task = active_tasks.get(jid)
        if task and not task.done():
            task.cancel()
            await bot_reply(message, f"⛔️ درخواست لغو Job #{jid} ارسال شد.")
        else:
            await bot_reply(message, f"Job #{jid} در حال دانلود نیست (یا تمام شده).")
        return

    # Limit check for leech attempts
    ok, deny_msg = await can_user_leech(user_id, username)
    if not ok:
        await create_status_message(bot, chat_id, deny_msg)
        return

    # Parse URL
    url = None
    if low.startswith("/mirror"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            await bot_reply(message, "فرمت درست:\n/mirror https://example.com/file.zip")
            return
        url = extract_url(parts[1]) or parts[1].strip()
    else:
        url = extract_url(text)

    # 1) YT link -> quality keyboard (quota not consumed yet; consumed when quality chosen)
    if url and is_ytdlp_url(url):
        kb = build_quality_keyboard(url)
        await create_status_message(bot, chat_id, "🎛️ Choose quality to download:", reply_markup=kb)
        return

    # 2) Direct link -> enqueue + consume quota now (for free users)
    if url:
        jid = await db_add_job(chat_id, user_id, url)
        await bot_reply(message, f"✅ Job #{jid} در صف قرار گرفت.")
        await job_queue.put((jid, message, url, None, None, None))

        if not is_admin(user_id, username):
            used, limit_, plan_exp = await db_daily_status(user_id)
            if not (plan_exp and plan_exp > _now_ts()):
                await db_inc_daily(user_id)

        return

    # 3) Not a link -> search YouTube
    if not low.startswith("/"):
        try:
            results = await ytdlp_search(text, limit=5)
            if not results:
                await bot_reply(message, "چیزی پیدا نکردم. یه عبارت دیگه امتحان کن.")
                return
            kb = build_search_keyboard(results)
            await create_status_message(bot, chat_id, "🔎 Search results (choose one):", reply_markup=kb)
        except Exception as e:
            await bot_reply(message, f"❌ خطا در سرچ:\n{str(e)[:500]}")
        return

    await bot_reply(message, "دستور رو متوجه نشدم. /help")


# ===================== STARTUP =====================
def main():
    # DB/workers are started lazily in ensure_runtime_started()
    bot.run()

if __name__ == "__main__":
    main()
