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
from http.server import HTTPServer, BaseHTTPRequestHandler
from collections import defaultdict
from datetime import datetime, timezone, timedelta

import requests
import telebot
from telebot import types as tg_types
from telebot.apihelper import ApiTelegramException
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types as genai_types

# Configure unbuffered stdout logging immediately for Render
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)
logger = logging.getLogger("ObserverAI")

PORT = int(os.environ.get("PORT", "10000"))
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
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Observer AI Live OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        return


_health_server_started = False
_health_server_lock = threading.Lock()


def start_health_server():
    global _health_server_started
    with _health_server_lock:
        if _health_server_started:
            return
        _health_server_started = True
    try:
        server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
        logger.info("Health server bound and listening on 0.0.0.0:%s", PORT)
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

CHANNEL_ID = "@ObserveStatistics"
ADMIN_USERNAME = "Ayush_4020"
BOT_USERNAME = os.environ.get("BOT_USERNAME", "TheObserverAI_bot").lstrip("@")
DAILY_USER_LIMIT = 20

# Verified active, non-deprecated models (all support free tier)
DEFAULT_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
_env_models = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
MODELS = _env_models if _env_models else DEFAULT_MODELS

GEMINI_TIMEOUT_MS = 45_000
MAX_CHAT_HISTORY_MESSAGES = 16  # 8 user/assistant turns
BOT_SIGNATURE = "📊 @ObserveStatistics"

# Auto-disabled if key is on Free Tier (where Search Grounding tool is unavailable)
_SEARCH_GROUNDING_AVAILABLE = True
_CHANNEL_MEMORY_CACHE = {"ts": 0.0, "text": ""}
_CHANNEL_MEMORY_TTL = 900  # 15 minutes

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
        f"Do not use markdown ** or __ formatting; use crisp short paragraphs or bullet points (•)."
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
            r = requests.get(url, timeout=6, headers={"User-Agent": "ObserverAI-Bot/2.0"})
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


def sync_admin_menu(message):
    if message.chat.type != "private":
        return
    if message.chat.id in admin_menu_synced:
        return
    if is_admin(message):
        try:
            bot.set_my_commands(
                ADMIN_COMMANDS,
                scope=tg_types.BotCommandScopeChat(chat_id=message.chat.id),
            )
            admin_menu_synced.add(message.chat.id)
            logger.info("Admin menu synced for chat_id=%s", message.chat.id)
        except Exception as e:
            logger.error("Admin menu setup error: %s", e)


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
        if len(result) >= 5:
            break

    if len(result) < 3 and fallback_tags:
        for fb in fallback_tags:
            cleaned = re.sub(r"[^\w]", "", fb.strip().lstrip("#"), flags=re.UNICODE)
            low = cleaned.lower()
            if cleaned and low not in seen and low not in BANNED_HASHTAGS:
                seen.add(low)
                result.append(f"#{cleaned}")
            if len(result) >= 3:
                break
    return result[:5]


def format_channel_html_post(hook, body_en, body_hi, source, hashtags, max_len=4000):
    hook_clean = clean_text(hook).replace("\n", " ").strip()
    en_clean = clean_text(body_en)
    hi_clean = clean_text(body_hi)
    src_clean = clean_text(source)
    tags = clean_hashtags(hashtags, fallback_tags=["ObserveStatistics", "DataInsights", "Science"])

    parts = []
    if hook_clean:
        parts.append(f"<b>{escape_html(hook_clean)}</b>")
    if en_clean:
        parts.append(escape_html(en_clean))
    if hi_clean:
        parts.append(escape_html(hi_clean))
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
    max_retries_per_model=2,
):
    global _SEARCH_GROUNDING_AVAILABLE
    want_search = use_search and not json_mode and _SEARCH_GROUNDING_AVAILABLE

    last_err = None
    saw_rate_limit = False
    saw_block = False

    for model_name in MODELS:
        for attempt in range(1, max_retries_per_model + 1):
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

            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=config,
                )
                text, issue = _extract_gemini_text(resp, model_name)
                if text:
                    return text
                if issue and issue.startswith("blocked:"):
                    saw_block = True
                    last_err = GeminiBlockedError(f"Content blocked ({issue})")
                    break
                if issue and any(t in issue.upper() for t in ("SAFETY", "PROHIBITED", "RECITATION")):
                    saw_block = True
                    last_err = GeminiBlockedError(f"Response blocked ({issue})")
                    break
                last_err = RuntimeError(f"Empty Gemini output from {model_name}: {issue}")
                time.sleep(1.5 * attempt)
            except Exception as e:
                last_err = e
                err_str = str(e).upper()
                # Gracefully disable Google Search Grounding if unavailable on this API tier
                if want_search and any(
                    tok in err_str
                    for tok in ("GOOGLE_SEARCH", "GROUNDING", "TOOL", "NOT SUPPORTED", "BILLING", "PERMISSION_DENIED", "FAILED_PRECONDITION")
                ):
                    logger.warning("Google Search Grounding unavailable on this API key tier; falling back to RSS/standard mode: %s", e)
                    _SEARCH_GROUNDING_AVAILABLE = False
                    want_search = False
                    continue

                is_rate_limit = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "QUOTA" in err_str
                is_transient = (
                    is_rate_limit
                    or "503" in err_str
                    or "UNAVAILABLE" in err_str
                    or "500" in err_str
                    or "DEADLINE" in err_str
                    or "TIMEOUT" in err_str
                )
                if is_rate_limit:
                    saw_rate_limit = True
                logger.warning(
                    "Gemini call failed (model=%s, attempt=%d/%d, search=%s): %s",
                    model_name,
                    attempt,
                    max_retries_per_model,
                    want_search,
                    e,
                )
                if is_transient and attempt < max_retries_per_model:
                    time.sleep(2.0 * attempt)
                else:
                    break

    if saw_block and not saw_rate_limit:
        raise GeminiBlockedError(str(last_err))
    if saw_rate_limit:
        raise GeminiRateLimitError(str(last_err))
    raise RuntimeError(f"Gemini error across all models {MODELS}: {last_err}")


def format_gemini_user_error(err, message, default_msg):
    if is_admin(message):
        return f"Debug error: {type(err).__name__}: {str(err)[:300]}"
    if isinstance(err, GeminiBlockedError):
        return "Yeh sawaal/content safety filter ki wajah se process nahi ho saka. Kripya alag tarah se poochhein."
    if isinstance(err, GeminiRateLimitError):
        return "Abhi AI quota/rate limit temporarily busy hai. 1 minute baad dobara try karein!"
    return default_msg


def is_admin(message):
    user = getattr(message, "from_user", None)
    if user:
        uname = (user.username or "").lstrip("@").lower()
        if uname == ADMIN_USERNAME.lstrip("@").lower():
            return True
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat:
        sc_uname = (sender_chat.username or "").lstrip("@").lower()
        if sc_uname == CHANNEL_ID.lstrip("@").lower():
            return True
    return False


def check_quota(message):
    global usage_date, total_requests_today
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if today != usage_date:
        user_daily_usage.clear()
        total_requests_today = 0
        usage_date = today

    total_requests_today += 1
    if is_admin(message):
        sync_admin_menu(message)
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
    W, H = 1080, 640
    img = Image.new("RGB", (W, H), "#090E1A")
    draw = ImageDraw.Draw(img)

    for x in range(0, W, 60):
        draw.line([(x, 0), (x, H)], fill="#10182B", width=1)
    for y in range(0, H, 60):
        draw.line([(0, y), (W, y)], fill="#10182B", width=1)

    draw.rounded_rectangle([36, 32, W - 36, H - 32], radius=24, outline="#1E293B", width=2)

    f_tag = load_font(22, bold=True)
    f_head = load_font(36, bold=True)
    f_label = load_font(27, bold=True)
    f_val = load_font(32, bold=True)
    f_foot = load_font(20, bold=False)

    draw.text((72, 62), "OBSERVE STATISTICS  |  DATA COMPARISON", fill="#38BDF8", font=f_tag)
    draw.text((72, 112), headline[:48], fill="#F8FAFC", font=f_head)

    n1 = abs(safe_float(num1))
    n2 = abs(safe_float(num2))
    max_val = max(n1, n2, 1.0)
    bar_max_w = 936
    w1 = max(int((n1 / max_val) * bar_max_w), 40)
    w2 = max(int((n2 / max_val) * bar_max_w), 40)

    draw.text((72, 210), item1[:34], fill="#CBD5E1", font=f_label)
    draw.text((W - 72, 210), val1_str[:20], fill="#38BDF8", font=f_val, anchor="ra")
    draw.rounded_rectangle([72, 256, 72 + bar_max_w, 312], radius=14, fill="#111827")
    draw.rounded_rectangle([72, 256, 72 + w1, 312], radius=14, fill="#0EA5E9")

    draw.text((72, 365), item2[:34], fill="#CBD5E1", font=f_label)
    draw.text((W - 72, 365), val2_str[:20], fill="#F59E0B", font=f_val, anchor="ra")
    draw.rounded_rectangle([72, 411, 72 + bar_max_w, 467], radius=14, fill="#111827")
    draw.rounded_rectangle([72, 411, 72 + w2, 467], radius=14, fill="#F59E0B")

    draw.line([(72, 535), (W - 72, 535)], fill="#1E293B", width=2)
    draw.text((72, 558), f"Source: {source_text[:45]}", fill="#94A3B8", font=f_foot)
    draw.text((W - 72, 558), "@ObserveStatistics", fill="#38BDF8", font=f_foot, anchor="ra")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def generate_and_send_quiz(target_chat_id, is_anonymous=False, topic_hint="", bilingual_style="auto"):
    category = topic_hint.strip() if topic_hint.strip() else random.choice(QUIZ_CATEGORIES)
    avoid_list = "; ".join(recent_quizzes[target_chat_id][-15:])
    if bilingual_style == "auto":
        bilingual_style = random.choice(["bilingual_mix", "hi_with_en_terms", "en_with_hi_hint"])

    if bilingual_style == "hi_with_en_terms":
        lang_rule = (
            "Write the question in clear Hindi (Devanagari) with important technical/scientific terms in English brackets, "
            "e.g. 'गुरुत्वाकर्षण (Gravity)'. Options should also be Hindi with English technical terms where helpful."
        )
    elif bilingual_style == "en_with_hi_hint":
        lang_rule = (
            "Write the question in crisp English followed by a short Hindi translation after ' / ', keeping technical words in both. "
            "Keep options concise in English (or English/Hindi if very short)."
        )
    else:
        lang_rule = (
            "Write a compact bilingual English + Hindi (Devanagari) question separated by ' / ' with technical terms in both languages. "
            "Options should include Hindi + English for technical terms when they fit under 90 chars."
        )

    prompt = (
        f"Generate 1 interesting, 100% factually verified multiple-choice quiz question specifically about '{category}'. "
        f"{lang_rule} "
        f"CRITICAL LIMITS: `question` MUST be under 240 chars total; each option MUST be under 88 chars total; `explanation` under 180 chars (bilingual or crisp Hinglish/English with source). "
        f"All 4 options MUST be distinct and plausible. Avoid cliché elementary questions (like Mercury/closest planet or Mars/Red Planet). "
        f"Do NOT repeat any of these recently asked questions: [{avoid_list}]. "
        f"Return a single JSON object with exact keys: "
        f'{{"question": "...", "options": ["opt1", "opt2", "opt3", "opt4"], "correct": 0, "explanation": "..."}}'
    )
    raw = ask_gemini(prompt, json_mode=True, temperature=0.95)
    data = parse_json_safe(raw)

    q = str(data.get("question", "")).strip()[:255]
    raw_opts = [str(o).strip()[:98] for o in data.get("options", []) if str(o).strip()]
    if not q or len(raw_opts) < 2:
        raise ValueError("Quiz question ya options adhure aaye")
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
        raise ValueError("Quiz options kam aaye")

    corr = 0
    for idx, o in enumerate(opts):
        if o.lower() == correct_text.lower():
            corr = idx
            break

    exp = str(data.get("explanation", "")).strip()[:195]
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


def build_engaging_channel_post(topic_hint=""):
    subject = topic_hint.strip() or random.choice(QUIZ_CATEGORIES)
    live_ctx = ""
    if _looks_like_live_query(subject):
        live_ctx = fetch_quick_live_news_context(subject)
    live_block = f"\nLive headlines for context:\n{live_ctx}\n" if live_ctx else ""

    draft_prompt = (
        f"You are the lead writer for '@ObserveStatistics' (viral X/Twitter-style science, space, India & global data channel). "
        f"Write a creative, relatable bilingual Telegram post about: '{subject}'.\n{live_block}\n"
        f"QUALITY RULES:\n"
        f"1. SCROLL-STOPPING HOOK: First line (`hook`, <=150 chars) with 1-2 tasteful emojis — surprising contrast, atrangi stat, or guess-first question. NO 'Did you know' openings.\n"
        f"2. ENGAGING & EMOJIFIED: Use crisp bullet points (•) and natural context-appropriate emojis (don't spam!). Frame for India + Global curiosity.\n"
        f"3. CREDIBLE SOURCE: Attribute stats/facts cleanly (NASA, ISRO, WHO, RBI, UN, Our World in Data, etc.).\n"
        f"4. FLEXIBLE LENGTH: Punchy & sharp (~under 110 words English works well), deeper only if topic warrants it.\n"
        f"5. NATURAL BILINGUAL: Write `body_hi` in natural Hindi (Devanagari) with English technical terms in brackets when helpful.\n"
        f"6. HASHTAGS: 3-5 topic-specific hashtags (no generic spam like #facts #viral #trending).\n"
        f"Return ONLY a JSON object with keys: hook, body_en, body_hi, source, hashtags."
    )
    draft_raw = ask_gemini(draft_prompt, json_mode=True, temperature=0.88)
    draft = parse_json_safe(draft_raw)

    editor_prompt = (
        f"You are the strict Chief Editor of '@ObserveStatistics'. Review and sharpen this draft JSON:\n"
        f"{json.dumps(draft, ensure_ascii=False)}\n"
        f"Check hook punchiness, tasteful emojis, factual accuracy/source, natural Hindi (Devanagari) with English technical terms, "
        f"flexible tight length, and 3-5 topic-specific hashtags. "
        f"Return ONLY the improved JSON object with keys: hook, body_en, body_hi, source, hashtags."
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
        max_len=4000,
    )


@bot.message_handler(commands=["start", "help"])
def handle_start(message):
    sync_admin_menu(message)
    logger.info("Command /start or /help from chat_id=%s", message.chat.id)
    welcome = (
        "Namaste! Main Observer AI hoon (@ObserveStatistics ka assistant) 🤖📊\n\n"
        "Aap mujhse seedhe koi bhi sawaal poochh sakte hain (live news, science, India/global stats!), ya commands use karein:\n"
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
        welcome += "\n\n🔑 Admin Menu active ho gaya hai! Special commands ke liye /admin bhejein."
    safe_reply(message, welcome)


@bot.message_handler(commands=["latest"])
def handle_latest(message):
    send_typing(message.chat.id)
    mem = get_channel_memory_context(force_refresh=True)
    if not mem:
        safe_reply(message, "Abhi channel ke recent posts sync nahi ho paaye. @ObserveStatistics par seedhe check karein!")
        return
    safe_reply(message, f"📰 Recent posts on @ObserveStatistics:\n\n{mem}")


@bot.message_handler(commands=["admin"])
def handle_admin_panel(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    sync_admin_menu(message)
    panel = (
        "🔑 Admin Control Panel (@ObserveStatistics)\n\n"
        "• /post [topic] - Channel par creative bilingual HTML post bhejein\n"
        "• /postquiz [topic] - Channel par bilingual quiz poll bhejein\n"
        "• /postcard [topic] - Channel par 2-Bar Comparison Card image bhejein\n"
        "• /status - Bot uptime, search grounding & stats dekhein\n"
        "• /resetquota - Sabhi users ka aaj ka limit reset karein\n\n"
        "Tip: Aapke Telegram Menu button mein bhi yeh saare Admin commands add ho chuke hain."
    )
    safe_reply(message, panel)


@bot.message_handler(commands=["status"])
def handle_status(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    sync_admin_menu(message)
    uptime = datetime.now(IST) - BOT_START_TIME
    hours, rem = divmod(int(uptime.total_seconds()), 3600)
    mins, _ = divmod(rem, 60)
    search_state = "Active" if _SEARCH_GROUNDING_AVAILABLE else "RSS Fallback (Free Tier)"
    status_msg = (
        f"📊 Observer AI Status\n\n"
        f"• State: Live & Running\n"
        f"• Uptime: {hours}h {mins}m\n"
        f"• Date (IST): {usage_date}\n"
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
    safe_reply(message, "✅ Sabhi users ka aaj ka daily quota reset kar diya gaya hai.")


@bot.message_handler(commands=["fact"])
def handle_fact(message):
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "fact") or random.choice(QUIZ_CATEGORIES)
    lang_rule = get_user_region_hint(message.from_user)
    prompt = (
        f"Share 1 surprising, atrangi, 100% factually verified fact about '{topic}'. "
        f"Start with a crisp curiosity hook with 1 emoji and cite a credible source if citing numbers. "
        f"Reply directly in {lang_rule} without self-intro. Keep it punchy and clean, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.9, use_search=_looks_like_live_query(topic)))
    except Exception as e:
        logger.exception("handle_fact failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Abhi fact load nahi ho paaya, thodi der baad try karein."))


@bot.message_handler(commands=["compare"])
def handle_compare(message):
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
        f"Reply directly in {lang_rule}. Keep it punchy and readable, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.85, use_search=bool(topic)))
    except Exception as e:
        logger.exception("handle_compare failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Comparison load karne mein dikkat aayi, thodi der baad try karein."))


@bot.message_handler(commands=["myth"])
def handle_myth(message):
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
        f"Keep it concise, engaging, and factually accurate, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, use_search=_looks_like_live_query(topic)))
    except Exception as e:
        logger.exception("handle_explain failed: %s", e)
        safe_reply(message, format_gemini_user_error(e, message, "Abhi explain karne mein dikkat aayi, thodi der baad try karein."))


@bot.message_handler(commands=["verify", "factcheck"])
def handle_verify(message):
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
        safe_reply(message, f"Post error: {e}")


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
        safe_reply(message, f"Postquiz error: {e}")


@bot.message_handler(commands=["postcard"])
def handle_admin_postcard(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    send_typing(message.chat.id)
    topic = get_command_arg(message, "postcard") or random.choice(QUIZ_CATEGORIES)
    prompt = (
        f"Create 1 fresh, 100% factually verified 2-item statistical comparison card for '{topic}'. "
        f"Return a single JSON object with exact keys: "
        f'{{"hook": "curiosity-driven bold headline with 1 emoji <=120 chars, no Did you know", '
        f'"headline": "English card title max 45 chars", '
        f'"item1": "English label 1", "val1_str": "formatted number 1", "num1": 100, '
        f'"item2": "English label 2", "val2_str": "formatted number 2", "num2": 45, '
        f'"source": "NASA / ISRO / World Bank / UN / Our World in Data etc", '
        f'"caption_en": "1-2 crisp sentences with surprising contrast and 1 emoji", '
        f'"caption_hi": "1-2 crisp natural sentences in Hindi (Devanagari) with English technical terms if helpful", '
        f'"hashtags": ["#Tag1", "#Tag2", "#Tag3"]}}'
    )
    try:
        raw = ask_gemini(prompt, json_mode=True, temperature=0.85)
        data = parse_json_safe(raw)
        img_buf = create_comparison_card(
            str(data["headline"]),
            str(data["item1"]),
            str(data["val1_str"]),
            data["num1"],
            str(data["item2"]),
            str(data["val2_str"]),
            data["num2"],
            str(data["source"]),
        )
        caption, parse_mode = format_channel_html_post(
            data.get("hook") or data["headline"],
            data.get("caption_en", ""),
            data.get("caption_hi", ""),
            data.get("source", ""),
            data.get("hashtags", []),
            max_len=1010,
        )
        safe_send_channel_photo(CHANNEL_ID, img_buf, caption, parse_mode=parse_mode)
        safe_reply(message, f"✅ Comparison card {CHANNEL_ID} par publish ho gaya!")
    except Exception as e:
        logger.exception("handle_admin_postcard failed: %s", e)
        safe_reply(message, f"Postcard error: {e}")


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    if message.chat.type == "channel":
        return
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


def _should_reply_to_text(message):
    if message.chat.type == "channel":
        return False
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return False
    if message.chat.type == "private":
        return True
    bot_tag = f"@{BOT_USERNAME.lower()}"
    if bot_tag in text.lower():
        return True
    replied = getattr(message, "reply_to_message", None)
    if replied and getattr(replied, "from_user", None):
        if BOT_ID and replied.from_user.id == BOT_ID:
            return True
        if (replied.from_user.username or "").lower() == BOT_USERNAME.lower():
            return True
    return False


# Keep this catch-all chat handler LAST so it never shadows commands or quiz handlers.
@bot.message_handler(content_types=["text"], func=_should_reply_to_text)
def handle_chat_message(message):
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return

    user_text = (message.text or "").strip()
    if message.chat.type in ("group", "supergroup"):
        user_text = re.sub(rf"@{re.escape(BOT_USERNAME)}\b", "", user_text, flags=re.IGNORECASE).strip()
        if not user_text:
            safe_reply(message, "Boliye! Main aapki kya madad kar sakta hoon? 😊")
            return

    chat_id = message.chat.id
    logger.info("Chat message received (chat_id=%s, type=%s, len=%d)", chat_id, message.chat.type, len(user_text))
    send_typing(chat_id)

    is_live = _looks_like_live_query(user_text)
    live_ctx = ""
    if is_live and not _SEARCH_GROUNDING_AVAILABLE:
        live_headlines = fetch_quick_live_news_context(user_text)
        if live_headlines:
            live_ctx = f"\n\n[Live Google News India/World headlines for context]:\n{live_headlines}"

    history = chat_memory[chat_id]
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
            parts=[genai_types.Part.from_text(text=f"{user_text}{live_ctx}")],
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
        chat_memory[chat_id] = history[-MAX_CHAT_HISTORY_MESSAGES:]
        safe_reply(message, answer)
        logger.info("Chat reply sent (chat_id=%s, len=%d, live=%s)", chat_id, len(answer), is_live)
    except Exception as e:
        logger.exception("handle_chat_message failed (chat_id=%s): %s", chat_id, e)
        safe_reply(
            message,
            format_gemini_user_error(
                e,
                message,
                "Abhi reply generate karne mein dikkat aayi. Kripya thodi der baad dobara try karein!",
            ),
        )


def _bootstrap_telegram_metadata():
    """Verify bot token, clear stale webhooks, and sync menu without blocking port binding."""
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
        bot.remove_webhook(drop_pending_updates=False)
        logger.info("Cleared any existing Telegram webhook before polling.")
    except Exception as e:
        logger.warning("remove_webhook warning: %s", e)

    setup_default_menu()


def run_bot():
    # Ensure health server is already listening before any network call
    ensure_health_server_running()
    logger.info("Starting Observer AI Bot (models=%s, port=%s)", MODELS, PORT)

    # Run startup Telegram metadata checks cleanly
    _bootstrap_telegram_metadata()

    logger.info("Entering Telegram polling loop (allowed_updates=['message', 'edited_message'])...")
    while True:
        try:
            bot.infinity_polling(
                skip_pending=True,
                timeout=20,
                long_polling_timeout=20,
                allowed_updates=["message", "edited_message"],
                logger_level=logging.WARNING,
            )
        except ApiTelegramException as e:
            if e.error_code == 409:
                logger.critical(
                    "Telegram 409 Conflict! Another bot instance or webhook is active for this token. Retrying in 15s: %s",
                    e.description,
                )
                time.sleep(15)
            else:
                logger.exception("Telegram API error in polling loop (code=%s): %s", e.error_code, e.description)
                time.sleep(5)
        except Exception as e:
            logger.exception("Unexpected error in polling loop, restarting in 5s: %s", e)
            time.sleep(5)


if __name__ == "__main__":
    run_bot()
