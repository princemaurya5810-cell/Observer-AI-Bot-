import os
import io
import re
import sys
import html
import json
import time
import random
import logging
import threading
from urllib.parse import urlparse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from collections import defaultdict
from datetime import datetime, timezone, timedelta

import requests
import telebot
from telebot import types as tg_types
from telebot.apihelper import ApiTelegramException
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types as genai_types
import visuals

# Configure unbuffered stdout logging immediately for Render
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)
logger = logging.getLogger("ObserverAI")


def _safe_int_env(name, default, minimum=None):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        logger.warning("Invalid integer env var %s=%r; using default %s", name, raw, default)
        return default
    if minimum is not None:
        val = max(minimum, val)
    return val


PORT = _safe_int_env("PORT", 10000, minimum=1)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(BASE_DIR, "observer_history.json")
GITHUB_HISTORY_RAW_URL = os.environ.get(
    "GITHUB_HISTORY_RAW_URL",
    "https://raw.githubusercontent.com/princemaurya5810-cell/Observer-AI-Bot-/main/observer_history.json",
).strip()

# Prevent Telegram HTTP calls from hanging forever on Render
telebot.apihelper.CONNECT_TIMEOUT = 10
telebot.apihelper.READ_TIMEOUT = 25


class HealthHandler(BaseHTTPRequestHandler):
    def _normalized_path(self):
        path = urlparse(self.path).path.rstrip("/")
        return path if path else "/"

    def _send_bytes(self, code, body=b"", content_type="text/plain; charset=utf-8", head_only=False):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", "0" if head_only else str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def do_GET(self):
        path = self._normalized_path()
        if path in ("/", "/health"):
            self._send_bytes(200, b"OK")
        else:
            self._send_bytes(404, b"Not Found")

    def do_HEAD(self):
        path = self._normalized_path()
        if path in ("/", "/health"):
            self._send_bytes(200, head_only=True)
        else:
            self._send_bytes(404, head_only=True)

    def log_message(self, format, *args):
        return


_health_server_started = False
_health_server_lock = threading.Lock()


class _HealthHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_health_server():
    global _health_server_started
    with _health_server_lock:
        if _health_server_started:
            return
        _health_server_started = True
    try:
        server = _HealthHTTPServer(("0.0.0.0", PORT), HealthHandler)
        logger.info("Health server bound and listening on 0.0.0.0:%s (GET/HEAD / and /health -> 200 OK)", PORT)
        server.serve_forever()
    except Exception as e:
        logger.exception("Health server crashed: %s", e)


def ensure_health_server_running():
    """Start the HTTP server immediately so Render port scans always succeed."""
    t = threading.Thread(target=start_health_server, daemon=True)
    t.start()
    time.sleep(0.15)


# Start health server IMMEDIATELY when run as main (before any external API calls!)
if __name__ == "__main__":
    ensure_health_server_running()

GEMINI_API_KEY = (
    os.environ.get("GEMINI_API_KEY", "").strip()
    or os.environ.get("GOOGLE_API_KEY", "").strip()
)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

CHANNEL_ID = os.environ.get("CHANNEL_ID", "@ObserveStatistics").strip()
ADMIN_CHAT_ID = _safe_int_env("ADMIN_CHAT_ID", 7461858589)
BOT_USERNAME = os.environ.get("BOT_USERNAME", "TheObserverAI_bot").lstrip("@")

# Public DM toggle: default False keeps Gemini quota safe while keeping code ready to re-enable via env var
PUBLIC_DM_ENABLED = os.environ.get("PUBLIC_DM_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

# Optional comma-separated numeric group/supergroup chat IDs allowed for comment tagging (empty = allow any group)
_raw_allowed_groups = os.environ.get("ALLOWED_GROUP_IDS", "").strip()
ALLOWED_GROUP_IDS = set()
for _gid in _raw_allowed_groups.split(","):
    _gid = _gid.strip()
    if _gid:
        try:
            ALLOWED_GROUP_IDS.add(int(_gid))
        except ValueError:
            logger.warning("Ignoring invalid ALLOWED_GROUP_IDS entry: %s", _gid)

GROUP_USER_COOLDOWN_SEC = _safe_int_env("GROUP_USER_COOLDOWN_SEC", 12, minimum=1)
DAILY_USER_LIMIT = _safe_int_env("DAILY_USER_LIMIT", 20, minimum=1)
HEARTBEAT_INTERVAL_SEC = _safe_int_env("HEARTBEAT_INTERVAL_SEC", 900, minimum=60)

# Verified active, non-deprecated models (all support free tier)
DEFAULT_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
_env_models = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
MODELS = _env_models if _env_models else DEFAULT_MODELS

GEMINI_TIMEOUT_MS = _safe_int_env("GEMINI_TIMEOUT_MS", 20_000, minimum=5_000)
MAX_CHAT_HISTORY_MESSAGES = 16  # 8 user/assistant turns
BOT_SIGNATURE = "📊 @ObserveStatistics"

PUBLIC_DM_DISABLED_MSG = (
    "Namaste! 📊 Public DM chat aur commands abhi band hain.\n\n"
    "Daily data, science facts aur quizzes ke liye hamara channel join karein:\n"
    "👉 https://t.me/ObserveStatistics\n\n"
    "Kisi channel post par sawaal ho to wahan comments mein @TheObserverAI_bot ko tag karein!"
)

# Auto-disabled if key is on Free Tier (where Search Grounding tool is unavailable)
_SEARCH_GROUNDING_AVAILABLE = True
_CHANNEL_MEMORY_CACHE = {"ts": 0.0, "text": ""}
_CHANNEL_MEMORY_TTL = 900  # 15 minutes

_poll_state = {
    "started_at": time.time(),
    "last_update_ts": None,
    "restarts": 0,
    "updates_seen": 0,
    "last_error": "",
}
_dm_notice_last_ts = {}
_group_user_last_ts = {}

BANNED_HASHTAGS = {
    "facts", "fact", "viral", "trending", "knowledge", "daily", "interesting",
    "factoftheday", "amazing", "fyp", "explore", "didyouknow", "follow",
    "share", "like", "subscribe", "india", "world", "news", "post", "info",
}

QUIZ_CATEGORIES = [
    "Physics & Laws of Motion",
    "Space Exploration & Deep Space",
    "Mathematics, Logic & Probability",
    "Human Biology & Neuroscience",
    "Chemistry & Elements",
    "World Geography & Extremes",
    "Computers, Internet & AI",
    "Earth Science, Volcanoes & Oceans",
    "World Statistics & Demographics",
    "Famous Scientific Inventions",
    "Energy, Electricity & Magnetism",
    "Animal Kingdom & Evolution",
    "India Science, ISRO & Economy Stats",
]

if not GEMINI_API_KEY or not TELEGRAM_BOT_TOKEN:
    logger.critical("Missing required env vars: GEMINI_API_KEY (or GOOGLE_API_KEY) and/or TELEGRAM_BOT_TOKEN")
    raise RuntimeError("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN!")

client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options={"timeout": GEMINI_TIMEOUT_MS},
)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN, parse_mode=None, threaded=True)
BOT_ID = None

IST = timezone(timedelta(hours=5, minutes=30))
BOT_START_TIME = datetime.now(IST)
user_daily_usage = defaultdict(int)
usage_date = datetime.now(IST).strftime("%Y-%m-%d")
total_requests_today = 0
chat_memory = defaultdict(list)
recent_quizzes = defaultdict(list)
admin_menu_synced = set()

LANG_NAMES = {
    "hi": "Hindi (Devanagari script) with English technical terms in brackets when helpful",
    "en": "English",
    "bn": "Bengali",
    "ta": "Tamil",
    "te": "Telugu",
    "mr": "Marathi",
    "gu": "Gujarati",
    "ur": "Urdu",
}

PUBLIC_COMMANDS = [
    tg_types.BotCommand("start", "Start Observer AI"),
    tg_types.BotCommand("quiz", "Bilingual Science/Math/Space Quiz"),
    tg_types.BotCommand("fact", "Verified rochak tathya (with live context)"),
    tg_types.BotCommand("compare", "Do cheezon ka data comparison"),
    tg_types.BotCommand("verify", "Kisi claim ya news ka fact-check"),
    tg_types.BotCommand("myth", "Popular myth aur uska asli sach"),
    tg_types.BotCommand("explain", "Koi bhi topic aasaan bhasha mein"),
    tg_types.BotCommand("latest", "Channel ke recent posts dekhein"),
    tg_types.BotCommand("help", "Saare commands ki guide"),
]

ADMIN_COMMANDS = PUBLIC_COMMANDS + [
    tg_types.BotCommand("post", "[Admin] Channel par creative post bhejein"),
    tg_types.BotCommand("postquiz", "[Admin] Channel par bilingual quiz poll bhejein"),
    tg_types.BotCommand("postcard", "[Admin] Channel par comparison card bhejein"),
    tg_types.BotCommand("status", "[Admin] Bot uptime aur usage stats dekhein"),
    tg_types.BotCommand("resetquota", "[Admin] Aaj ka user quota reset karein"),
    tg_types.BotCommand("admin", "[Admin] Admin control panel"),
]


class GeminiBlockedError(RuntimeError):
    """Raised when Gemini blocks a prompt or response for safety/policy reasons."""


class GeminiRateLimitError(RuntimeError):
    """Raised when Gemini returns quota/rate-limit errors across all models."""


def get_channel_memory_context(force_refresh=False):
    """Load recent channel posts from GitHub raw (fallback: local JSON) so chat learns from the channel."""
    now = time.time()
    if not force_refresh and _CHANNEL_MEMORY_CACHE["text"] and (now - _CHANNEL_MEMORY_CACHE["ts"]) < _CHANNEL_MEMORY_TTL:
        return _CHANNEL_MEMORY_CACHE["text"]

    data = None
    if GITHUB_HISTORY_RAW_URL:
        try:
            resp = requests.get(GITHUB_HISTORY_RAW_URL, timeout=6)
            if resp.ok:
                data = resp.json()
        except Exception as e:
            logger.debug("Could not refresh channel memory from GitHub raw: %s", e)

    if data is None and os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.warning("Could not read local %s: %s", HISTORY_FILE, e)

    lines = []
    if isinstance(data, dict):
        recent_posts = data.get("recent_posts") or []
        if isinstance(recent_posts, list) and recent_posts:
            for item in recent_posts[-10:]:
                if isinstance(item, dict):
                    dt = item.get("date", "")
                    head = item.get("headline", "")
                    fmt = item.get("format", "")
                    src = item.get("source", "")
                    if head:
                        meta = f" [{fmt}]" if fmt else ""
                        src_str = f" (Source: {src})" if src else ""
                        lines.append(f"• {dt}{meta}: {head}{src_str}")
        if not lines:
            for h in (data.get("used_headlines") or [])[-8:]:
                lines.append(f"• {h}")
            if not lines:
                for t in (data.get("used_topics") or [])[-8:]:
                    lines.append(f"• {t}")

    summary = "\n".join(lines).strip()
    _CHANNEL_MEMORY_CACHE["ts"] = now
    _CHANNEL_MEMORY_CACHE["text"] = summary
    return summary


def build_chat_system_instruction():
    today_ist = datetime.now(IST).strftime("%d %B %Y, %I:%M %p IST")
    mem = get_channel_memory_context()
    mem_block = (
        f"\n\nRecent posts published on @ObserveStatistics (for context if user asks about the channel):\n{mem}"
        if mem
        else ""
    )
    return (
        f"You are Observer AI, the friendly, sharp, factually accurate assistant of the Telegram channel @ObserveStatistics "
        f"(built for Indian and global curious readers). Current date/time: {today_ist}.\n"
        f"Answer directly, clearly, and naturally with light tasteful emojis when helpful — no filler or robotic self-intros. "
        f"Reply in the exact same language and script as the user's latest message "
        f"(English -> English, Hinglish -> Hinglish, Hindi Devanagari -> Hindi Devanagari with English technical terms in brackets when helpful). "
        f"Cite credible sources when sharing stats or current news (NASA, ISRO, WHO, UN, RBI, Our World in Data, etc.). "
        f"If you do not have live web search access for a breaking event from today, be honest about it instead of guessing. "
        f"Do not use markdown ** or __ or raw LaTeX ($...$, ^, \\frac) formatting; use crisp short paragraphs or bullet points (•)."
        f"{mem_block}"
    )


def fetch_quick_live_news_context(query_hint=""):
    """Lightweight free live RSS fallback for current-affairs queries."""
    urls = [
        "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
        "https://news.google.com/rss/headlines/section/topic/SCIENCE?hl=en-IN&gl=IN&ceid=IN:en",
        "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-IN&gl=IN&ceid=IN:en",
    ]
    if query_hint:
        q_enc = requests.utils.quote(query_hint[:100])
        urls.insert(0, f"https://news.google.com/rss/search?q={q_enc}&hl=en-IN&gl=IN&ceid=IN:en")
    items = []
    for url in urls[:2]:
        try:
            r = requests.get(url, timeout=6, headers={"User-Agent": "ObserverAI-Bot/2.5"})
            if not r.ok:
                continue
            titles = re.findall(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", r.text)
            for t in titles[1:6]:
                clean_t = html.unescape(t).strip()
                if clean_t and clean_t not in items:
                    items.append(clean_t)
        except Exception:
            continue
    return "\n".join(f"- {it}" for it in items[:6])


def _looks_like_live_query(text):
    t = (text or "").lower()
    keywords = (
        "today", "aaj", "latest", "recent", "news", "current", "now", "abhi",
        "live", "2026", "2027", "update", "price", "score", "match", "election",
        "launch", "isro", "nasa", "stock", "weather", "who won", "kya hua",
        "breaking", "trending", "taaza", "khabar", "haal",
    )
    return any(k in t for k in keywords)


def setup_default_menu():
    try:
        bot.set_my_commands(PUBLIC_COMMANDS, scope=tg_types.BotCommandScopeDefault())
        bot.set_chat_menu_button(menu_button=tg_types.MenuButtonCommands())
        logger.info("Default Telegram command menu configured.")
    except Exception as e:
        logger.error("Default menu setup error: %s", e)


def sync_admin_menu(chat_id=None, message=None):
    target_id = chat_id
    if target_id is None and message is not None:
        if message.chat.type != "private":
            return
        if not is_admin(message):
            return
        target_id = message.chat.id
    if not target_id or target_id in admin_menu_synced:
        return
    try:
        bot.set_my_commands(
            ADMIN_COMMANDS,
            scope=tg_types.BotCommandScopeChat(chat_id=target_id),
        )
        admin_menu_synced.add(target_id)
        logger.info("Admin menu synced for chat_id=%s", target_id)
    except Exception as e:
        logger.error("Admin menu setup error (chat_id=%s): %s", target_id, e)


def clean_text(text):
    text = str(text or "")
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"__(.*?)__", r"\1", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    return text.strip()


def escape_html(text):
    return html.escape(str(text or ""), quote=False)


def strip_html_tags(text):
    return html.unescape(re.sub(r"</?(?:b|i|u|s|code|pre|a)(?:\s[^>]*)?>", "", str(text or ""), flags=re.IGNORECASE))


def validate_telegram_html(text):
    tag_re = re.compile(r"<(/?)(b|i|code)>", re.IGNORECASE)
    stack = []
    for match in tag_re.finditer(text):
        is_close, tag = match.group(1) == "/", match.group(2).lower()
        if not is_close:
            stack.append(tag)
        else:
            if not stack or stack[-1] != tag:
                return False
            stack.pop()
    return len(stack) == 0


def safe_truncate_html(text, limit):
    if len(text) <= limit:
        return text
    raw_cut = text[: max(limit - 3, 0)]
    last_lt = raw_cut.rfind("<")
    last_gt = raw_cut.rfind(">")
    if last_lt > last_gt:
        raw_cut = raw_cut[:last_lt]
    last_amp = raw_cut.rfind("&")
    last_semi = raw_cut.rfind(";")
    if last_amp > last_semi and len(raw_cut) - last_amp < 8:
        raw_cut = raw_cut[:last_amp]
    tag_re = re.compile(r"<(/?)(b|i|code)>", re.IGNORECASE)
    stack = []
    for match in tag_re.finditer(raw_cut):
        is_close, tag = match.group(1) == "/", match.group(2).lower()
        if not is_close:
            stack.append(tag)
        elif stack and stack[-1] == tag:
            stack.pop()
    suffix = "..." + "".join(f"</{t}>" for t in reversed(stack))
    while len(raw_cut) + len(suffix) > limit and raw_cut:
        raw_cut = raw_cut[:-1]
    return raw_cut.rstrip() + suffix


def _clean_truncate(text, limit):
    """Truncate on a word boundary so quiz questions/options never cut mid-word."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[: max(limit - 1, 0)].rsplit(" ", 1)[0].strip()
    if not cut:
        cut = text[: max(limit - 1, 0)].strip()
    return cut.rstrip(",;:-/") + "…"


_SUPERSCRIPT_MAP = str.maketrans("0123456789n+-", "⁰¹²³⁴⁵⁶⁷⁸⁹ⁿ⁺⁻")


def sanitize_quiz_text(text):
    """Remove raw LaTeX/math markup and collapse duplicate parenthetical terms."""
    s = str(text or "").strip()
    # Convert simple \frac{a}{b} -> a/b
    s = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"\1/\2", s)
    # Replace common LaTeX operators
    s = (
        s.replace("\\times", "×")
        .replace("\\cdot", "×")
        .replace("\\div", "÷")
        .replace("\\infty", "infinity")
        .replace("\\pi", "pi")
        .replace("\\approx", "≈")
        .replace("\\leq", "≤")
        .replace("\\geq", "≥")
        .replace("\\sqrt", "sqrt")
        .replace("\\%", "%")
    )
    # Unwrap $...$ math delimiters
    s = re.sub(r"\$([^$]+)\$", r"\1", s)
    s = s.replace("$", "")
    # Convert simple exponents like 2^n, x^2, 10^{8} -> Unicode superscript
    s = re.sub(
        r"\^\{?([0-9n+\-]{1,4})\}?",
        lambda m: m.group(1).translate(_SUPERSCRIPT_MAP),
        s,
    )
    # Remove leftover LaTeX braces/backslashes/markdown bold
    s = re.sub(r"\\[a-zA-Z]+", "", s)
    s = s.replace("{", "").replace("}", "").replace("\\", "")
    s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)
    # Collapse duplicate parentheticals like "expected value (expected value)"
    def _dedupe_paren(match):
        inner = match.group(1).strip()
        start = match.start()
        before = s[:start].rstrip()
        if before.lower().endswith(inner.lower()):
            return ""
        return match.group(0)
    # Apply iteratively in case multiple exist
    for _ in range(3):
        updated = re.sub(r"\s*\(([^()]{2,60})\)", _dedupe_paren, s)
        if updated == s:
            break
        s = updated
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_hashtags(raw_tags, fallback_tags=None):
    if isinstance(raw_tags, str):
        candidates = re.split(r"[\s,]+", raw_tags)
    elif isinstance(raw_tags, list):
        candidates = [str(t) for t in raw_tags]
    else:
        candidates = []

    result = []
    seen = set()
    for tag in candidates:
        cleaned = re.sub(r"[^\w]", "", tag.strip().lstrip("#"), flags=re.UNICODE)
        if not cleaned or len(cleaned) < 2 or len(cleaned) > 32:
            continue
        low = cleaned.lower()
        if low in BANNED_HASHTAGS or low in seen:
            continue
        seen.add(low)
        result.append(f"#{cleaned}")
        if len(result) >= 3:
            break

    if len(result) < 2 and fallback_tags:
        for fb in fallback_tags:
            cleaned = re.sub(r"[^\w]", "", fb.strip().lstrip("#"), flags=re.UNICODE)
            low = cleaned.lower()
            if cleaned and low not in seen and low not in BANNED_HASHTAGS:
                seen.add(low)
                result.append(f"#{cleaned}")
            if len(result) >= 2:
                break
    return result[:3]


def format_channel_html_post(hook, body_en, body_hi, source, hashtags, cta="", max_len=4000):
    hook_clean = clean_text(hook).replace("\n", " ").strip()
    en_clean = clean_text(body_en)
    hi_clean = clean_text(body_hi)
    cta_clean = clean_text(cta).replace("\n", " ").strip()
    src_clean = clean_text(source)
    tags = clean_hashtags(hashtags, fallback_tags=["DataInsights", "ObserveStatistics"])

    parts = []
    if hook_clean:
        parts.append(f"<b>{escape_html(hook_clean)}</b>")
    if en_clean:
        parts.append(escape_html(en_clean))
    if hi_clean:
        parts.append(escape_html(hi_clean))
    if cta_clean:
        parts.append(f"💬 {escape_html(cta_clean)}")
    if src_clean:
        parts.append(f"<i>📌 Source: {escape_html(src_clean)}</i>")

    footer = f"{' '.join(tags)}\n{BOT_SIGNATURE}" if tags else BOT_SIGNATURE
    body = "\n\n".join(parts)
    full = f"{body}\n\n{footer}" if body else footer

    if len(full) > max_len:
        allowed_body = max_len - len(footer) - 2
        if allowed_body > 40:
            body = safe_truncate_html(body, allowed_body)
            full = f"{body}\n\n{footer}"
        else:
            full = safe_truncate_html(full, max_len)

    if not validate_telegram_html(full):
        logger.warning("HTML balance check failed; falling back to plain text.")
        return strip_html_tags(full)[:max_len], None
    return full, "HTML"


def split_message_chunks(text, max_len=3900, max_chunks=3):
    text = text.strip()
    if len(text) <= max_len:
        return [text]
    chunks = []
    remaining = text
    while remaining and len(chunks) < max_chunks:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at < max_len // 3:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 3:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at < 1:
            split_at = max_len
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining and chunks:
        last = chunks[-1]
        if len(last) > max_len - 3:
            last = last[: max_len - 3]
        chunks[-1] = last.rstrip() + "..."
    return chunks


def safe_reply(message, text, parse_mode=None):
    prepared = str(text or "").strip() if parse_mode == "HTML" else clean_text(text)
    if not prepared:
        prepared = "Maaf kijiye, abhi response khaali aaya. Kripya dobara try karein."
    chunks = split_message_chunks(prepared, max_len=3950)
    for idx, chunk in enumerate(chunks):
        try:
            if idx == 0:
                bot.reply_to(message, chunk, parse_mode=parse_mode, disable_web_page_preview=True)
            else:
                bot.send_message(message.chat.id, chunk, parse_mode=parse_mode, disable_web_page_preview=True)
        except ApiTelegramException as e:
            logger.error(
                "Telegram reply failed (chat_id=%s, code=%s, parse_mode=%s): %s",
                message.chat.id,
                e.error_code,
                parse_mode,
                e.description,
            )
            if parse_mode == "HTML" and e.error_code == 400:
                plain = strip_html_tags(chunk)[:3950]
                try:
                    if idx == 0:
                        bot.reply_to(message, plain, disable_web_page_preview=True)
                    else:
                        bot.send_message(message.chat.id, plain, disable_web_page_preview=True)
                    continue
                except Exception as retry_err:
                    logger.error("Plain-text fallback reply failed: %s", retry_err)
            if idx == 0 and e.error_code == 400:
                try:
                    bot.send_message(message.chat.id, strip_html_tags(chunk)[:3950], disable_web_page_preview=True)
                except Exception as send_err:
                    logger.error("Fallback send_message failed: %s", send_err)
        except Exception as e:
            logger.exception("Unexpected error sending reply to chat_id=%s: %s", message.chat.id, e)


def safe_send_channel(chat_id, text, parse_mode=None):
    prepared = str(text or "").strip() if parse_mode == "HTML" else clean_text(text)
    if len(prepared) > 4000:
        prepared = safe_truncate_html(prepared, 4000) if parse_mode == "HTML" else (prepared[:3990] + "...")
    try:
        return bot.send_message(chat_id, prepared, parse_mode=parse_mode, disable_web_page_preview=True)
    except ApiTelegramException as e:
        logger.error("Telegram channel send failed (code=%s): %s", e.error_code, e.description)
        if parse_mode == "HTML" and e.error_code == 400:
            return bot.send_message(chat_id, strip_html_tags(prepared)[:4000], disable_web_page_preview=True)
        raise


def safe_send_channel_photo(chat_id, img_buf, caption, parse_mode=None):
    prepared = safe_truncate_html(caption, 1020) if parse_mode == "HTML" else clean_text(caption)[:1020]
    try:
        img_buf.seek(0)
        return bot.send_photo(chat_id, img_buf, caption=prepared, parse_mode=parse_mode)
    except ApiTelegramException as e:
        logger.error("Telegram send_photo failed (code=%s): %s", e.error_code, e.description)
        if parse_mode == "HTML" and e.error_code == 400:
            img_buf.seek(0)
            return bot.send_photo(chat_id, img_buf, caption=strip_html_tags(prepared)[:1020])
        raise


def send_typing(chat_id):
    try:
        bot.send_chat_action(chat_id, "typing")
    except Exception:
        pass


def parse_json_safe(raw):
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from Gemini")
    return data


def safe_float(val):
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.\-]", "", str(val).replace(",", ""))
    return float(cleaned) if cleaned else 1.0


def _extract_gemini_text(resp, model_name):
    if resp is None:
        logger.warning("Gemini model=%s returned None response.", model_name)
        return None, "empty_response"

    prompt_fb = getattr(resp, "prompt_feedback", None)
    if prompt_fb:
        block_reason = getattr(prompt_fb, "block_reason", None)
        if block_reason:
            logger.warning("Gemini model=%s blocked prompt: %s", model_name, block_reason)
            return None, f"blocked:{block_reason}"

    candidates = getattr(resp, "candidates", None) or []
    finish_reason = getattr(candidates[0], "finish_reason", None) if candidates else None

    try:
        text = resp.text
    except ValueError as ve:
        logger.warning("Gemini model=%s resp.text ValueError (finish_reason=%s): %s", model_name, finish_reason, ve)
        return None, f"finish_reason:{finish_reason}"

    if text and text.strip():
        return text.strip(), None

    if finish_reason and str(finish_reason).upper() not in ("STOP", "FINISHREASON.STOP"):
        logger.warning("Gemini model=%s empty text with finish_reason=%s", model_name, finish_reason)
        return None, f"finish_reason:{finish_reason}"

    logger.warning("Gemini model=%s returned empty text.", model_name)
    return None, "empty_text"


def ask_gemini(
    prompt,
    json_mode=False,
    temperature=None,
    system_instruction=None,
    use_search=False,
    max_passes=2,
):
    """Fast cross-model failover: Pass 1 tries every model once immediately on 503/429 before retrying."""
    global _SEARCH_GROUNDING_AVAILABLE
    want_search = use_search and not json_mode and _SEARCH_GROUNDING_AVAILABLE

    last_err = None
    saw_rate_limit = False
    saw_block = False

    for pass_num in range(1, max_passes + 1):
        if pass_num > 1:
            logger.info("Gemini Pass %d/%d after brief backoff (2.0s)...", pass_num, max_passes)
            time.sleep(2.0)

        for model_name in MODELS:
            cfg_kwargs = {}
            if json_mode:
                cfg_kwargs["response_mime_type"] = "application/json"
            if temperature is not None:
                cfg_kwargs["temperature"] = temperature
            if system_instruction:
                cfg_kwargs["system_instruction"] = system_instruction
            if want_search:
                cfg_kwargs["tools"] = [genai_types.Tool(google_search=genai_types.GoogleSearch())]
            config = genai_types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None

            t0 = time.time()
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
                text, issue = _extract_gemini_text(resp, model_name)
                elapsed_ms = int((time.time() - t0) * 1000)
                if text:
                    logger.info(
                        "Gemini OK (model=%s, pass=%d/%d, search=%s, elapsed=%dms, chars=%d)",
                        model_name, pass_num, max_passes, want_search, elapsed_ms, len(text),
                    )
                    return text
                if issue and (issue.startswith("blocked:") or any(t in issue.upper() for t in ("SAFETY", "PROHIBITED", "RECITATION"))):
                    saw_block = True
                    last_err = GeminiBlockedError(f"Content blocked ({issue})")
                    raise last_err
                last_err = RuntimeError(f"Empty Gemini output from {model_name}: {issue}")
                logger.warning("Gemini empty output (model=%s, pass=%d, issue=%s) -> switching model", model_name, pass_num, issue)
            except GeminiBlockedError:
                raise
            except Exception as e:
                last_err = e
                err_str = str(e).upper()
                # Gracefully disable Google Search Grounding if unavailable on this API tier / endpoint
                is_search_err = any(
                    tok in err_str
                    for tok in ("GOOGLE_SEARCH", "GROUNDING", "TOOL", "NOT SUPPORTED", "PERMISSION_DENIED", "FAILED_PRECONDITION")
                )
                is_429 = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "QUOTA" in err_str
                if want_search and (is_search_err or is_429):
                    try:
                        cfg_kwargs.pop("tools", None)
                        retry_cfg = genai_types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None
                        resp = client.models.generate_content(model=model_name, contents=prompt, config=retry_cfg)
                        text, _ = _extract_gemini_text(resp, model_name)
                        if text:
                            _SEARCH_GROUNDING_AVAILABLE = False
                            want_search = False
                            logger.warning(
                                "Google Search Grounding unavailable/quota-exhausted on this API key tier; switched to RSS fallback cleanly: %s",
                                e,
                            )
                            return text
                    except Exception as retry_e:
                        last_err = retry_e
                        logger.warning("Retry without search failed (model=%s): %s", model_name, retry_e)
                    if is_search_err:
                        _SEARCH_GROUNDING_AVAILABLE = False
                        want_search = False
                    elif is_429:
                        saw_rate_limit = True
                    continue

                is_rate_limit = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "QUOTA" in err_str
                if is_rate_limit:
                    saw_rate_limit = True
                logger.warning(
                    "Gemini failed (model=%s, pass=%d/%d, search=%s) -> failing over immediately: %s",
                    model_name, pass_num, max_passes, want_search, e,
                )

    if saw_block and not saw_rate_limit:
        raise GeminiBlockedError(str(last_err))
    if saw_rate_limit:
        raise GeminiRateLimitError(str(last_err))
    raise RuntimeError(f"Gemini error across all models {MODELS}: {last_err}")


def format_gemini_user_error(err, message, default_msg):
    """Never leak internal stack traces or secrets to Telegram chat."""
    if isinstance(err, GeminiBlockedError):
        return "Yeh sawaal/content safety filter ki wajah se process nahi ho saka. Kripya alag tarah se poochhein."
    if isinstance(err, GeminiRateLimitError):
        return "Abhi AI quota/rate limit temporarily busy hai. 1 minute baad dobara try karein!"
    if is_admin(message):
        return "Temporary AI error occurred. Please check Render logs for details."
    return default_msg


def is_admin(message):
    """Strictly verify numeric ADMIN_CHAT_ID (never rely solely on spoofable/changeable usernames)."""
    if message is None:
        return False
    user = getattr(message, "from_user", None)
    if user and getattr(user, "id", None) == ADMIN_CHAT_ID:
        return True
    chat = getattr(message, "chat", None)
    if chat and getattr(chat, "type", None) == "private" and getattr(chat, "id", None) == ADMIN_CHAT_ID:
        return True
    return False


def _check_dm_allowed(message):
    """Enforce PUBLIC_DM_ENABLED flag on ALL private DM interactions without calling Gemini."""
    if message.chat.type != "private":
        return True
    if is_admin(message):
        sync_admin_menu(message=message)
        return True
    if PUBLIC_DM_ENABLED:
        return True

    uid = getattr(getattr(message, "from_user", None), "id", message.chat.id)
    now = time.time()
    logger.info("Ignored public DM (PUBLIC_DM_ENABLED=False, user_id=%s, chat_id=%s)", uid, message.chat.id)
    # Rate-limit static notice to once per 60s per user
    if now - _dm_notice_last_ts.get(uid, 0.0) >= 60.0:
        _dm_notice_last_ts[uid] = now
        safe_reply(message, PUBLIC_DM_DISABLED_MSG)
    return False


def _is_group_allowed(chat_id):
    if not ALLOWED_GROUP_IDS:
        return True
    return chat_id in ALLOWED_GROUP_IDS


def _check_group_cooldown(user_id):
    if user_id == ADMIN_CHAT_ID:
        return True, 0
    now = time.time()
    last = _group_user_last_ts.get(user_id, 0.0)
    elapsed = now - last
    if elapsed < GROUP_USER_COOLDOWN_SEC:
        return False, int(GROUP_USER_COOLDOWN_SEC - elapsed) + 1
    _group_user_last_ts[user_id] = now
    return True, 0


def check_quota(message):
    global usage_date, total_requests_today
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if today != usage_date:
        user_daily_usage.clear()
        total_requests_today = 0
        usage_date = today

    total_requests_today += 1
    if is_admin(message):
        sync_admin_menu(message=message)
        return True

    user = getattr(message, "from_user", None)
    if not user:
        return True
    uid = user.id
    if user_daily_usage[uid] >= DAILY_USER_LIMIT:
        return False
    user_daily_usage[uid] += 1
    return True


def get_command_arg(message, cmd_name):
    return re.sub(rf"^/{cmd_name}(@\w+)?", "", message.text or "", count=1, flags=re.IGNORECASE).strip()


def get_user_region_hint(user):
    code = (getattr(user, "language_code", "") or "en").lower()[:2] if user else "en"
    return LANG_NAMES.get(code, "the exact same language and script as the user's message")


def load_font(size, bold=False):
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for p in paths:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def create_comparison_card(headline, item1, val1_str, num1, item2, val2_str, num2, source_text):
    items = [
        {"label": item1, "val_str": val1_str, "num": num1},
        {"label": item2, "val_str": val2_str, "num": num2},
    ]
    return visuals.render_horizontal_bar(headline, items, source_text, badge="DATA COMPARISON  |  A vs B")


def generate_and_send_quiz(target_chat_id, is_anonymous=False, topic_hint="", bilingual_style="auto"):
    category = topic_hint.strip() if topic_hint.strip() else random.choice(QUIZ_CATEGORIES)
    avoid_list = "; ".join(recent_quizzes[target_chat_id][-15:])
    if bilingual_style == "auto":
        bilingual_style = random.choice(["bilingual_mix", "hi_with_en_terms", "en_with_hi_hint"])

    if bilingual_style == "hi_with_en_terms":
        lang_rule = (
            "Write the question in simple Hindi (Devanagari) with important technical terms in English brackets ONLY ONCE "
            "(e.g. 'गुरुत्वाकर्षण (Gravity)' — NEVER repeat the same English word like 'expected value (expected value)'). "
            "Options should also be concise Hindi with English technical terms where helpful."
        )
    elif bilingual_style == "en_with_hi_hint":
        lang_rule = (
            "Write the question in crisp English followed by a concise easy Hindi translation after ' / '. "
            "Keep options concise and easy to read."
        )
    else:
        lang_rule = (
            "Write a compact bilingual English + easy Hindi (Devanagari) question separated by ' / '. "
            "Never repeat identical words in brackets (NO 'term (term)'). "
            "Options should include Hindi + English for technical terms only when they fit cleanly under 85 chars."
        )

    for attempt in range(1, 3):
        prompt = (
            f"Generate 1 interesting, 100% factually verified multiple-choice quiz question specifically about '{category}'. "
            f"{lang_rule} "
            f"STRICT FORMATTING RULES:\n"
            f"- NO LaTeX or math markup whatsoever (STRICTLY NO $, ^, \\frac, \\times, {{}}, or raw formulas like $2^n$). "
            f"Write math in plain readable words or Unicode (e.g., '2 ki power n' or '2ⁿ').\n"
            f"- NO duplicated terms in brackets like 'expected value (expected value)'.\n"
            f"- `question` MUST be complete and under 250 chars total (never exceed 280).\n"
            f"- Each option MUST be distinct, plausible, and under 85 chars total.\n"
            f"- `explanation` under 185 chars with clear fact + source.\n"
            f"- Avoid cliché elementary questions (like Mercury/closest planet or Mars/Red Planet).\n"
            f"- Do NOT repeat: [{avoid_list}].\n"
            f"Return ONLY JSON: "
            f'{{"question": "...", "options": ["opt1", "opt2", "opt3", "opt4"], "correct": 0, "explanation": "..."}}'
        )
        raw = ask_gemini(prompt, json_mode=True, temperature=0.92)
        data = parse_json_safe(raw)

        q = sanitize_quiz_text(data.get("question", ""))
        if not q or len(q) > 295:
            logger.warning("Quiz attempt %d skipped (question empty or too long: %d chars)", attempt, len(q))
            continue

        raw_opts = [sanitize_quiz_text(o) for o in data.get("options", []) if sanitize_quiz_text(o)]
        raw_opts = [_clean_truncate(o, 95) for o in raw_opts]
        if len(raw_opts) < 2:
            logger.warning("Quiz attempt %d skipped (fewer than 2 valid options)", attempt)
            continue

        raw_corr = int(data.get("correct", 0))
        if raw_corr < 0 or raw_corr >= len(raw_opts):
            raw_corr = 0
        correct_text = raw_opts[raw_corr]

        opts = []
        seen = set()
        for o in raw_opts:
            key = o.lower()
            if key not in seen:
                seen.add(key)
                opts.append(o)
        opts = opts[:4]
        if len(opts) < 2:
            continue
        if correct_text.lower() not in {o.lower() for o in opts}:
            opts[-1] = correct_text

        # Randomize option order so correct answer isn't stuck on index 0/1
        random.shuffle(opts)
        corr = next((idx for idx, o in enumerate(opts) if o.lower() == correct_text.lower()), 0)

        exp = _clean_truncate(sanitize_quiz_text(data.get("explanation", "")), 195)
        bot.send_poll(
            target_chat_id,
            question=q,
            options=opts,
            type="quiz",
            correct_option_id=corr,
            explanation=exp,
            is_anonymous=is_anonymous,
        )
        recent_quizzes[target_chat_id].append(q)
        recent_quizzes[target_chat_id] = recent_quizzes[target_chat_id][-20:]
        logger.info("Sent quiz poll (chat_id=%s, style=%s, correct_idx=%d)", target_chat_id, bilingual_style, corr)
        return

    raise RuntimeError("Could not generate a clean valid quiz within Telegram limits.")


def build_engaging_channel_post(topic_hint=""):
    subject = topic_hint.strip() or random.choice(QUIZ_CATEGORIES)
    live_ctx = ""
    if _looks_like_live_query(subject):
        live_ctx = fetch_quick_live_news_context(subject)
    live_block = f"\nLive headlines for context:\n{live_ctx}\n" if live_ctx else ""

    draft_prompt = (
        f"You are the lead writer for '@ObserveStatistics' (India & global data, science, space & curiosity channel). "
        f"Write a creative, relatable bilingual Telegram post about: '{subject}'.\n{live_block}\n"
        f"QUALITY RULES:\n"
        f"1. HOOK-DRIVEN OPENING: First line (`hook`, <=150 chars) in a natural Hindi+English mix (or sharp English) with 1-2 tasteful emojis — surprising contrast, atrangi stat, or guess-first question. NO 'Did you know' openings.\n"
        f"2. RELATABLE PERSPECTIVE ('Iska matlab kya hai'): Don't just state numbers — explain clearly what the stat means in everyday life for Indian & global readers!\n"
        f"3. CREDIBLE SOURCE: Attribute stats/facts cleanly (World Bank, ITU, NASA, ISRO, WHO, RBI, UN, Our World in Data, etc.).\n"
        f"4. FLEXIBLE LENGTH: Punchy & sharp (~under 110 words English works well), deeper only if topic warrants it.\n"
        f"5. NATURAL BILINGUAL: Write `body_hi` in natural Hindi (Devanagari) with English technical terms in brackets when helpful.\n"
        f"6. ENGAGING QUESTION / CTA: Short natural `cta` question (<=95 chars) inviting comments.\n"
        f"7. HASHTAGS: Strictly 2-3 topic-specific hashtags (no generic spam like #facts #viral #trending).\n"
        f"Return ONLY a JSON object with keys: hook, body_en, body_hi, cta, source, hashtags."
    )
    draft_raw = ask_gemini(draft_prompt, json_mode=True, temperature=0.88)
    draft = parse_json_safe(draft_raw)

    editor_prompt = (
        f"You are the strict Chief Editor of '@ObserveStatistics'. Review and sharpen this draft JSON:\n"
        f"{json.dumps(draft, ensure_ascii=False)}\n"
        f"Check hook punchiness (Hindi+English mix), relatable 'what this means' perspective, credible source, "
        f"short engaging `cta` question, flexible tight length, and strictly 2-3 topic-specific hashtags. "
        f"Return ONLY the improved JSON object with keys: hook, body_en, body_hi, cta, source, hashtags."
    )
    try:
        edited_raw = ask_gemini(editor_prompt, json_mode=True, temperature=0.45)
        edited = parse_json_safe(edited_raw)
        if edited.get("hook") and edited.get("body_en"):
            draft = edited
    except Exception as e:
        logger.warning("Admin /post editor step failed, using draft: %s", e)

    return format_channel_html_post(
        draft.get("hook", ""),
        draft.get("body_en", ""),
        draft.get("body_hi", ""),
        draft.get("source", ""),
        draft.get("hashtags", []),
        cta=draft.get("cta", ""),
        max_len=4000,
    )


def _command_gate(message):
    """Unified gate for public commands: blocks non-admin DMs when PUBLIC_DM_ENABLED=False and checks group allowlist."""
    if message.chat.type == "channel":
        return False
    if message.chat.type == "private":
        return _check_dm_allowed(message)
    if not _is_group_allowed(message.chat.id):
        logger.warning("Ignored command in disallowed group chat_id=%s", message.chat.id)
        return False
    user_id = getattr(getattr(message, "from_user", None), "id", 0)
    ok, wait_s = _check_group_cooldown(user_id)
    if not ok:
        logger.info("Cooldown hit for group command (user_id=%s, chat_id=%s, wait=%ds)", user_id, message.chat.id, wait_s)
        return False
    return True


@bot.message_handler(commands=["start", "help"])
def handle_start(message):
    if not _command_gate(message):
        return
    sync_admin_menu(message=message)
    logger.info("Command /start or /help from chat_id=%s type=%s", message.chat.id, message.chat.type)
    welcome = (
        "Namaste! Main Observer AI hoon (@ObserveStatistics ka assistant) 🤖📊\n\n"
        "Aap mujhse seedhe koi bhi sawaal poochh sakte hain (ya channel comments mein @TheObserverAI_bot tag karein!), ya commands use karein:\n"
        "• /quiz [topic] - Bilingual Science, Math ya Space Quiz\n"
        "• /fact [topic] - Ek verified atrangi/rochak tathya\n"
        "• /compare [A vs B] - Do cheezon ka data comparison\n"
        "• /verify [claim] - Kisi bhi baat ya news ka fact-check\n"
        "• /myth - Popular myth aur uska asli sach\n"
        "• /explain [topic] - Mushkil concept aasaan bhasha mein\n"
        "• /latest - Channel ke recent posts dekhein\n"
        "• Koi bhi photo bhej kar uske facts verify karwayein!"
    )
    if is_admin(message) and message.chat.type == "private":
        welcome += "\n\n🔑 Admin Menu active hai! Special commands ke liye /admin bhejein."
    safe_reply(message, welcome)


@bot.message_handler(commands=["latest"])
def handle_latest(message):
    if not _command_gate(message):
        return
    send_typing(message.chat.id)
    mem = get_channel_memory_context(force_refresh=True)
    if not mem:
        safe_reply(message, "Abhi channel ke recent posts sync nahi ho paaye. @ObserveStatistics par seedhe check karein!")
        return
    safe_reply(message, f"📰 Recent posts on @ObserveStatistics:\n\n{mem}")


@bot.message_handler(commands=["admin"])
def handle_admin_panel(message):
    if not is_admin(message):
        logger.warning("Unauthorized /admin attempt from user_id=%s chat_id=%s", getattr(message.from_user, "id", None), message.chat.id)
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    sync_admin_menu(message=message)
    panel = (
        "🔑 Admin Control Panel (@ObserveStatistics)\n\n"
        "• /post [topic] - Channel par creative bilingual HTML post bhejein\n"
        "• /postquiz [topic] - Channel par bilingual quiz poll bhejein\n"
        "• /postcard [topic] - Channel par 2-Bar Comparison Card image bhejein\n"
        "• /status - Bot uptime, polling health, DM flag & stats dekhein\n"
        "• /resetquota - Sabhi users ka aaj ka limit reset karein\n\n"
        "Tip: Aapke Telegram Menu button mein bhi yeh saare Admin commands add ho chuke hain."
    )
    safe_reply(message, panel)


@bot.message_handler(commands=["status"])
def handle_status(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    sync_admin_menu(message=message)
    uptime = datetime.now(IST) - BOT_START_TIME
    hours, rem = divmod(int(uptime.total_seconds()), 3600)
    mins, _ = divmod(rem, 60)
    search_state = "Active" if _SEARCH_GROUNDING_AVAILABLE else "RSS Fallback (Free Tier)"
    last_upd = (
        f"{int(time.time() - _poll_state['last_update_ts'])}s ago"
        if _poll_state["last_update_ts"]
        else "none yet"
    )
    allowed_grp = (
        ", ".join(str(g) for g in sorted(ALLOWED_GROUP_IDS))
        if ALLOWED_GROUP_IDS
        else "Any (not restricted)"
    )
    status_msg = (
        f"📊 Observer AI Status\n\n"
        f"• State: Live & Running\n"
        f"• Uptime: {hours}h {mins}m\n"
        f"• Date (IST): {usage_date}\n"
        f"• Public DM Enabled: {PUBLIC_DM_ENABLED}\n"
        f"• Allowed Group IDs: {allowed_grp}\n"
        f"• Group Cooldown: {GROUP_USER_COOLDOWN_SEC}s\n"
        f"• Polling Restarts: {_poll_state['restarts']}\n"
        f"• Updates Seen: {_poll_state['updates_seen']} (last: {last_upd})\n"
        f"• Active Users Today: {len(user_daily_usage)}\n"
        f"• Total Requests Today: {total_requests_today}\n"
        f"• Live Search Grounding: {search_state}\n"
        f"• Models: {', '.join(MODELS)}"
    )
    safe_reply(message, status_msg)


@bot.message_handler(commands=["resetquota"])
def handle_reset_quota(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    user_daily_usage.clear()
    _group_user_last_ts.clear()
    safe_reply(message, "✅ Sabhi users ka aaj ka daily quota aur cooldown reset kar diya gaya hai.")


@bot.message_handler(commands=["fact"])
def handle_fact(message):
    if not _command_gate(message):
        return
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "fact") or random.choice(QUIZ_CATEGORIES)
    lang_rule = get_user_region_hint(message.from_user)
    is_live = _looks_like_live_query(topic)
    prompt = (
        f"Share 1 surprising, atrangi, 100% factually verified fact about '{topic}'. "
        f"Start with a crisp curiosity hook with 1 emoji and cite a credible source if citing numbers. "
        f"Reply directly in {lang_rule} without self-intro. Keep it punchy and clean, no markdown ** or LaTeX."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.9, use_search=is_live))
    except Exception as e:
        logger.exception("handle_fact failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Abhi fact load nahi ho paaya, thodi der baad try karein."))


@bot.message_handler(commands=["compare"])
def handle_compare(message):
    if not _command_gate(message):
        return
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "compare")
    lang_rule = get_user_region_hint(message.from_user)
    if topic:
        target = f"comparing: {topic}"
    else:
        target = f"2-item statistical comparison in {random.choice(QUIZ_CATEGORIES)}"
    prompt = (
        f"Give a crisp, 100% factually verified {target} with exact numbers, 1-2 relevant emojis, and source. "
        f"Reply directly in {lang_rule}. Keep it punchy and readable, no markdown ** or LaTeX."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.85, use_search=bool(topic)))
    except Exception as e:
        logger.exception("handle_compare failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Comparison load karne mein dikkat aayi, thodi der baad try karein."))


@bot.message_handler(commands=["myth"])
def handle_myth(message):
    if not _command_gate(message):
        return
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "myth") or random.choice(QUIZ_CATEGORIES)
    lang_rule = get_user_region_hint(message.from_user)
    prompt = (
        f"Bust 1 widespread popular myth related to '{topic}' with 100% verified science/data. "
        f"Format cleanly with '❌ Myth:' and '✅ Reality:' and cite a credible source. Reply in {lang_rule}. Keep it sharp, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.9))
    except Exception as e:
        logger.exception("handle_myth failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Abhi myth load nahi ho paaya, thodi der baad try karein."))


@bot.message_handler(commands=["explain"])
def handle_explain(message):
    if not _command_gate(message):
        return
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    topic = get_command_arg(message, "explain")
    if not topic:
        safe_reply(message, "Kripya topic bhi likhein, jaise: /explain black hole ya /explain inflation")
        return
    send_typing(message.chat.id)
    prompt = (
        f"Explain '{topic}' in super simple, clear terms with 1 relatable Indian/everyday example and light tasteful emojis. "
        f"Reply in the exact same language/script as the topic text (if English, simple English; if Hinglish, Hinglish; if Hindi Devanagari, Devanagari with English technical terms in brackets). "
        f"Keep it concise, engaging, and factually accurate, no markdown ** or LaTeX."
    )
    try:
        safe_reply(message, ask_gemini(prompt, use_search=_looks_like_live_query(topic)))
    except Exception as e:
        logger.exception("handle_explain failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Abhi explain karne mein dikkat aayi, thodi der baad try karein."))


@bot.message_handler(commands=["verify", "factcheck"])
def handle_verify(message):
    if not _command_gate(message):
        return
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    text_lower = (message.text or "").lower()
    cmd_used = "factcheck" if text_lower.startswith("/factcheck") else "verify"
    claim = get_command_arg(message, cmd_used)
    if not claim and message.reply_to_message:
        claim = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()[:1200]
    if not claim:
        safe_reply(message, "Fact-check ke liye koi claim likhein (jaise: /verify Earth core is 5500C) ya kisi message par reply karke /verify bhejein.")
        return
    send_typing(message.chat.id)
    live_ctx = ""
    if not _SEARCH_GROUNDING_AVAILABLE and _looks_like_live_query(claim):
        live_ctx = f"\nRecent live headlines for reference:\n{fetch_quick_live_news_context(claim)}\n"
    prompt = (
        f"Fact-check this claim strictly using established scientific/statistical consensus (and current verified facts if relevant):\n\"\"\"\n{claim}\n\"\"\"\n{live_ctx}\n"
        f"Start with Verdict (✅ True / 🟡 Mostly True / ⚠️ Misleading / ❌ False / ❓ Unverified), then give a 2-3 sentence explanation with exact numbers/source. "
        f"Reply in the same language/script as the claim. Under 750 chars, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, use_search=True))
    except Exception as e:
        logger.exception("handle_verify failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Fact-check mein abhi dikkat aayi, thodi der baad try karein."))


@bot.message_handler(commands=["quiz"])
def handle_quiz(message):
    if not _command_gate(message):
        return
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "quiz")
    logger.info("Command /quiz from chat_id=%s topic='%s'", message.chat.id, topic)
    try:
        generate_and_send_quiz(message.chat.id, is_anonymous=False, topic_hint=topic)
    except Exception as e:
        logger.exception("handle_quiz failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Abhi quiz generate nahi ho paaya, thodi der baad try karein."))


@bot.message_handler(commands=["post"])
def handle_admin_post(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "post")
    try:
        formatted, parse_mode = build_engaging_channel_post(topic)
        safe_send_channel(CHANNEL_ID, formatted, parse_mode=parse_mode)
        safe_reply(message, f"✅ Post {CHANNEL_ID} par publish ho gaya!")
    except Exception as e:
        logger.exception("handle_admin_post failed: %s", e)
        safe_reply(message, "Post publish failed. Please check Render logs.")


@bot.message_handler(commands=["postquiz"])
def handle_admin_postquiz(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "postquiz")
    try:
        generate_and_send_quiz(CHANNEL_ID, is_anonymous=True, topic_hint=topic)
        safe_reply(message, f"✅ Bilingual quiz poll {CHANNEL_ID} par publish ho gaya!")
    except Exception as e:
        logger.exception("handle_admin_postquiz failed: %s", e)
        safe_reply(message, "Quiz publish failed. Please check Render logs.")


@bot.message_handler(commands=["postcard"])
def handle_admin_postcard(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "postcard") or random.choice(QUIZ_CATEGORIES)
    prompt = (
        f"Create 1 fresh, verified, mobile-friendly infographic visual for '@ObserveStatistics' about: '{topic}'.\n"
        f"Choose the BEST `visual_type` for the data:\n"
        f"- 'donut': percentage split / share composition (provide `items`: 3-6 positive {{\"label\", \"val_str\", \"num\"}})\n"
        f"- 'horizontal_bar': category or country comparison (provide `items`: 2-6 {{\"label\", \"val_str\", \"num\"}})\n"
        f"- 'line_area': trend over time / historical data (provide `points`: 5-9 {{\"label\", \"num\", \"val_str\"}}, optional `unit_suffix`)\n"
        f"- 'timeline': historical milestones (provide `events`: 4-5 {{\"year\", \"label\", \"detail\"}})\n"
        f"- 'vs_card': two-entity comparison (provide `left_name`, `left_val`, `left_label`, `right_name`, `right_val`, `right_label`, `ratio_badge`, `context_line`)\n"
        f"- 'spotlight': single shocking statistic (provide `hero_stat`, `hero_unit`, `context_line`)\n"
        f"- 'ranking': Top 5 ranked list (provide `items`: 5 {{\"label\", \"val_str\", \"num\"}} sorted high-to-low)\n"
        f"Image fields MUST be crisp English only. Caption uses hook-driven Hindi+English mix, relatable meaning, short `cta` question, and 2-3 `hashtags`.\n"
        f"Return ONLY JSON: "
        f'{{"visual_type": "horizontal_bar", "headline": "English title <=46 chars", "subtitle": "context <=65 chars", '
        f'"items": [], "points": [], "events": [], "unit_suffix": "", "center_label": "", "center_sub": "", '
        f'"left_name": "", "left_val": "", "left_label": "", "right_name": "", "right_val": "", "right_label": "", "ratio_badge": "VS", '
        f'"hero_stat": "", "hero_unit": "", "context_line": "", '
        f'"source": "World Bank / ITU / NASA / ISRO / UN / Our World in Data", '
        f'"hook": "curiosity hook (Hindi+English mix + emoji) <=120 chars", '
        f'"caption_en": "1-2 crisp sentences explaining what this means", '
        f'"caption_hi": "1-2 natural Hindi sentences", "cta": "short question <=90 chars", "hashtags": ["#Tag1", "#Tag2"]}}'
    )
    try:
        raw = ask_gemini(prompt, json_mode=True, temperature=0.85)
        data = parse_json_safe(raw)
        caption, parse_mode = format_channel_html_post(
            data.get("hook") or data.get("headline", topic),
            data.get("caption_en", ""),
            data.get("caption_hi", ""),
            data.get("source", ""),
            data.get("hashtags", []),
            cta=data.get("cta", ""),
            max_len=1010,
        )
        img_buf = None
        rendered_kind = "visual"
        try:
            img_buf, rendered_kind = visuals.render_adaptive_visual(data)
        except Exception as render_err:
            logger.exception("handle_admin_postcard render failed (%s); falling back to text post.", render_err)

        if img_buf is not None:
            safe_send_channel_photo(CHANNEL_ID, img_buf, caption, parse_mode=parse_mode)
            safe_reply(message, f"✅ Adaptive chart ({rendered_kind}) {CHANNEL_ID} par publish ho gaya!")
        else:
            fb_text, fb_mode = format_channel_html_post(
                data.get("hook") or data.get("headline", topic),
                data.get("caption_en", ""),
                data.get("caption_hi", ""),
                data.get("source", ""),
                data.get("hashtags", []),
                cta=data.get("cta", ""),
                max_len=4000,
            )
            safe_send_channel(CHANNEL_ID, fb_text, parse_mode=fb_mode)
            safe_reply(message, f"✅ Chart render failed, clean text post {CHANNEL_ID} par publish kar diya (details Render logs mein).")
    except Exception as e:
        logger.exception("handle_admin_postcard failed: %s", e)
        safe_reply(message, "Visual post publish failed. Please check Render logs.")


def _extract_mentions_from_entities(text, entities):
    if not text or not entities:
        return []
    mentions = []
    for ent in entities:
        if getattr(ent, "type", None) == "mention":
            start = getattr(ent, "offset", 0)
            length = getattr(ent, "length", 0)
            # Telegram offsets use UTF-16 code units
            try:
                encoded = text.encode("utf-16-le")
                val = encoded[start * 2 : (start + length) * 2].decode("utf-16-le", errors="ignore")
                mentions.append(val.lower())
            except Exception:
                mentions.append(text[start : start + length].lower())
    return mentions


def _is_bot_mentioned_or_replied(message):
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    bot_tag = f"@{BOT_USERNAME.lower()}"

    entity_mentions = _extract_mentions_from_entities(text, entities)
    if bot_tag in entity_mentions or bot_tag in text.lower():
        return True, "mention"

    replied = getattr(message, "reply_to_message", None)
    if replied and getattr(replied, "from_user", None):
        if BOT_ID and replied.from_user.id == BOT_ID:
            return True, "reply_to_bot_id"
        if (replied.from_user.username or "").lower() == BOT_USERNAME.lower():
            return True, "reply_to_bot_username"
    return False, "none"


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    if message.chat.type == "channel":
        return
    if message.chat.type == "private":
        if not _check_dm_allowed(message):
            return
    else:
        if not _is_group_allowed(message.chat.id):
            logger.warning("Ignored photo in disallowed group chat_id=%s", message.chat.id)
            return
        triggered, reason = _is_bot_mentioned_or_replied(message)
        if not triggered:
            logger.info("Ignored group photo without mention/reply (chat_id=%s)", message.chat.id)
            return
        uid = getattr(getattr(message, "from_user", None), "id", 0)
        ok, wait_s = _check_group_cooldown(uid)
        if not ok:
            logger.info("Group photo cooldown hit (user_id=%s, wait=%ds)", uid, wait_s)
            return
        logger.info("Processing group photo (%s, chat_id=%s)", reason, message.chat.id)

    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    send_typing(message.chat.id)
    try:
        largest = message.photo[-1]
        file_info = bot.get_file(largest.file_id)
        img_bytes = bot.download_file(file_info.file_path)
        user_caption = (message.caption or "").strip()
        prompt = (
            "Analyze this image carefully. If it contains claims, charts, news, or statistics, fact-check and explain them clearly with established scientific/statistical consensus and credible sources. "
            "If it is a general photo, briefly describe and share 1-2 accurate, useful insights. "
            f"User note: {user_caption or '(none)'}. "
            "Reply in the same language/script as the user note (default: crisp English/Hinglish). Keep it concise with light tasteful emojis, no markdown **."
        )
        contents = [
            genai_types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
            prompt,
        ]
        reply_text = ask_gemini(contents, temperature=0.4)
        safe_reply(message, reply_text)
    except Exception as e:
        logger.exception("handle_photo failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Photo analyze karne mein abhi dikkat aayi. Thodi der baad try karein."))


def _should_handle_text(message):
    if message.chat.type == "channel":
        return False
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return False
    if message.chat.type == "private":
        return True  # Handled with PUBLIC_DM_ENABLED gate inside handle_chat_message
    return True  # Evaluate & log group/comment messages inside handle_chat_message


# Keep this catch-all chat handler LAST so it never shadows commands or quiz handlers.
@bot.message_handler(content_types=["text"], func=_should_handle_text)
def handle_chat_message(message):
    chat_id = message.chat.id
    chat_type = message.chat.type
    user = getattr(message, "from_user", None)
    user_id = getattr(user, "id", 0)
    raw_text = (message.text or "").strip()

    if chat_type == "private":
        if not _check_dm_allowed(message):
            return
        thread_key = chat_id
        user_text = raw_text
    else:
        if not _is_group_allowed(chat_id):
            logger.warning("Ignored group message in disallowed chat_id=%s (user_id=%s)", chat_id, user_id)
            return
        triggered, trigger_reason = _is_bot_mentioned_or_replied(message)
        if not triggered:
            logger.info(
                "Ignored group/comment msg (no mention/reply, chat_id=%s, thread_id=%s, user_id=%s)",
                chat_id,
                getattr(message, "message_thread_id", None),
                user_id,
            )
            return
        ok, wait_s = _check_group_cooldown(user_id)
        if not ok:
            logger.info(
                "Group cooldown hit (user_id=%s, chat_id=%s, wait=%ds, reason=%s)",
                user_id, chat_id, wait_s, trigger_reason,
            )
            return
        user_text = re.sub(rf"@{re.escape(BOT_USERNAME)}\b", "", raw_text, flags=re.IGNORECASE).strip()
        if not user_text:
            safe_reply(message, "Boliye! Is post ya topic par kya poochhna chahte hain? 😊")
            return
        replied = getattr(message, "reply_to_message", None)
        thread_id = getattr(message, "message_thread_id", None) or (replied.message_id if replied else message.message_id)
        thread_key = (chat_id, thread_id)
        logger.info(
            "Handling group/comment tag (chat_id=%s, thread_id=%s, user_id=%s, trigger=%s, has_reply_ctx=%s)",
            chat_id, thread_id, user_id, trigger_reason, bool(replied),
        )

    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return

    logger.info("Chat message accepted (chat_id=%s, type=%s, user_id=%s, len=%d)", chat_id, chat_type, user_id, len(user_text))
    send_typing(chat_id)

    # Inject channel post / replied message context for comment threads (and private replies!)
    replied = getattr(message, "reply_to_message", None)
    reply_ctx = ""
    if replied:
        replied_body = (replied.text or replied.caption or "").strip()[:2000]
        if replied_body:
            reply_ctx = f"\n\n[Context — Channel post / message the user is replying to]:\n\"\"\"\n{replied_body}\n\"\"\""

    is_live = _looks_like_live_query(user_text)
    live_ctx = ""
    rss_used = False
    if is_live and not _SEARCH_GROUNDING_AVAILABLE:
        live_headlines = fetch_quick_live_news_context(user_text)
        if live_headlines:
            rss_used = True
            live_ctx = f"\n\n[Live Google News India/World headlines for context]:\n{live_headlines}"

    history = chat_memory[thread_key]
    contents = []
    for turn in history[-(MAX_CHAT_HISTORY_MESSAGES - 2):]:
        contents.append(
            genai_types.Content(
                role=turn["role"],
                parts=[genai_types.Part.from_text(text=turn["text"])],
            )
        )
    contents.append(
        genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=f"{user_text}{reply_ctx}{live_ctx}")],
        )
    )

    try:
        answer = ask_gemini(
            contents,
            temperature=0.7,
            system_instruction=build_chat_system_instruction(),
            use_search=is_live,
        )
        history.append({"role": "user", "text": user_text[:1500]})
        history.append({"role": "model", "text": answer[:2000]})
        chat_memory[thread_key] = history[-MAX_CHAT_HISTORY_MESSAGES:]
        safe_reply(message, answer)
        logger.info(
            "Chat reply sent (chat_id=%s, type=%s, len=%d, live=%s, search_avail=%s, rss_used=%s)",
            chat_id, chat_type, len(answer), is_live, _SEARCH_GROUNDING_AVAILABLE, rss_used,
        )
    except Exception as e:
        logger.exception("handle_chat_message failed (chat_id=%s, type=%s): %s", chat_id, chat_type, e)
        safe_reply(
            message,
            format_gemini_user_error(
                e,
                message,
                "Abhi reply generate karne mein dikkat aayi. Kripya thodi der baad dobara try karein!",
            ),
        )


def _on_updates_received(updates):
    """Lightweight update listener for polling heartbeat & visibility in Render logs."""
    _poll_state["last_update_ts"] = time.time()
    _poll_state["updates_seen"] += len(updates)
    for upd in updates:
        msg = getattr(upd, "message", None) or getattr(upd, "edited_message", None)
        ch_post = getattr(upd, "channel_post", None)
        if ch_post:
            logger.info("Update channel_post (chat_id=%s, msg_id=%s)", ch_post.chat.id, ch_post.message_id)
        elif msg and msg.chat.type in ("group", "supergroup"):
            logger.info(
                "Update group_msg (chat_id=%s, thread_id=%s, user_id=%s, has_text=%s)",
                msg.chat.id,
                getattr(msg, "message_thread_id", None),
                getattr(getattr(msg, "from_user", None), "id", None),
                bool(msg.text or msg.caption),
            )


def _heartbeat_loop():
    while True:
        time.sleep(HEARTBEAT_INTERVAL_SEC)
        uptime_m = int((time.time() - _poll_state["started_at"]) // 60)
        last_upd = (
            f"{int(time.time() - _poll_state['last_update_ts'])}s ago"
            if _poll_state["last_update_ts"]
            else "none"
        )
        logger.info(
            "HEARTBEAT uptime=%dm updates_seen=%d last_update=%s poll_restarts=%d public_dm=%s search_avail=%s",
            uptime_m,
            _poll_state["updates_seen"],
            last_upd,
            _poll_state["restarts"],
            PUBLIC_DM_ENABLED,
            _SEARCH_GROUNDING_AVAILABLE,
        )


def _bootstrap_telegram_metadata():
    """Verify bot token, clear stale webhooks cleanly (no drop_pending_updates TypeError), and sync menus."""
    global BOT_USERNAME, BOT_ID
    try:
        me = bot.get_me()
        BOT_ID = me.id
        if me.username:
            BOT_USERNAME = me.username
        logger.info("Connected to Telegram as @%s (id=%s)", BOT_USERNAME, BOT_ID)
    except Exception as e:
        logger.exception("Failed to verify Telegram bot identity (check TELEGRAM_BOT_TOKEN): %s", e)

    try:
        bot.delete_webhook(drop_pending_updates=False)
        logger.info("Cleared any existing Telegram webhook via delete_webhook().")
    except (TypeError, AttributeError):
        try:
            bot.remove_webhook()
            logger.info("Cleared any existing Telegram webhook via remove_webhook().")
        except Exception as e2:
            logger.warning("remove_webhook fallback warning: %s", e2)
    except Exception as e:
        logger.warning("delete_webhook warning: %s", e)

    setup_default_menu()
    sync_admin_menu(chat_id=ADMIN_CHAT_ID)


def run_bot():
    ensure_health_server_running()
    logger.info(
        "Starting Observer AI Bot (models=%s, port=%s, admin_id=%s, public_dm=%s, allowed_groups=%s, cooldown=%ss)",
        MODELS, PORT, ADMIN_CHAT_ID, PUBLIC_DM_ENABLED, sorted(ALLOWED_GROUP_IDS) if ALLOWED_GROUP_IDS else "any", GROUP_USER_COOLDOWN_SEC,
    )

    _bootstrap_telegram_metadata()
    bot.set_update_listener(_on_updates_received)
    threading.Thread(target=_heartbeat_loop, daemon=True).start()

    allowed = ["message", "edited_message", "channel_post"]
    logger.info("Entering Telegram polling loop (allowed_updates=%s)...", allowed)
    while True:
        try:
            bot.infinity_polling(
                skip_pending=True,
                timeout=20,
                long_polling_timeout=20,
                allowed_updates=allowed,
                logger_level=logging.WARNING,
            )
            _poll_state["restarts"] += 1
            logger.warning("Polling loop exited unexpectedly; restarting (#%d) in 5s...", _poll_state["restarts"])
            time.sleep(5)
        except ApiTelegramException as e:
            _poll_state["restarts"] += 1
            _poll_state["last_error"] = f"Telegram {e.error_code}"
            if e.error_code == 409:
                logger.critical(
                    "Telegram 409 Conflict! Another bot instance or webhook is active for this token. Retrying (#%d) in 15s: %s",
                    _poll_state["restarts"], e.description,
                )
                time.sleep(15)
            else:
                logger.exception("Telegram API error in polling loop (code=%s, restart=#%d): %s", e.error_code, _poll_state["restarts"], e.description)
                time.sleep(5)
        except Exception as e:
            _poll_state["restarts"] += 1
            _poll_state["last_error"] = type(e).__name__
            logger.exception("Unexpected error in polling loop (restart=#%d), restarting in 5s: %s", _poll_state["restarts"], e)
            time.sleep(5)


if __name__ == "__main__":
    run_bot()
