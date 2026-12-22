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
import traceback
from http.server import HTTPServer, BaseHTTPRequestHandler
from collections import defaultdict
from datetime import datetime, timezone, timedelta

import telebot
from telebot import types as tg_types
from telebot.apihelper import ApiTelegramException
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types as genai_types

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)
logger = logging.getLogger("ObserverAI")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "10000"))

CHANNEL_ID = "@ObserveStatistics"
ADMIN_USERNAME = "Ayush_4020"
BOT_USERNAME = os.environ.get("BOT_USERNAME", "TheObserverAI_bot").lstrip("@")
DAILY_USER_LIMIT = 15

# Verified active, non-deprecated models (all support free tier)
DEFAULT_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
_env_models = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
MODELS = _env_models if _env_models else DEFAULT_MODELS

GEMINI_TIMEOUT_MS = 45_000
MAX_CHAT_HISTORY_MESSAGES = 16  # 8 user/assistant turns
BOT_SIGNATURE = "📊 @ObserveStatistics"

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
]

if not GEMINI_API_KEY or not TELEGRAM_BOT_TOKEN:
    logger.critical("Missing required env vars: GEMINI_API_KEY and/or TELEGRAM_BOT_TOKEN")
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
    "hi": "Hindi (Devanagari script)",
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
    tg_types.BotCommand("quiz", "Interactive Science/Math/Space Quiz"),
    tg_types.BotCommand("fact", "Ek verified rochak tathya paayein"),
    tg_types.BotCommand("compare", "Do cheezon ka data comparison dekhein"),
    tg_types.BotCommand("verify", "Kisi claim ya post ka fact-check karein"),
    tg_types.BotCommand("myth", "Ek popular myth aur uska asli sach"),
    tg_types.BotCommand("explain", "Koi bhi topic aasaan bhasha mein samjhein"),
    tg_types.BotCommand("help", "Saare commands ki guide"),
]

ADMIN_COMMANDS = PUBLIC_COMMANDS + [
    tg_types.BotCommand("post", "[Admin] Channel par bilingual post bhejein"),
    tg_types.BotCommand("postquiz", "[Admin] Channel par quiz poll bhejein"),
    tg_types.BotCommand("postcard", "[Admin] Channel par comparison card bhejein"),
    tg_types.BotCommand("status", "[Admin] Bot uptime aur usage stats dekhein"),
    tg_types.BotCommand("resetquota", "[Admin] Aaj ka user quota reset karein"),
    tg_types.BotCommand("admin", "[Admin] Admin control panel"),
]

CHAT_SYSTEM_INSTRUCTION = (
    "You are Observer AI, the friendly, sharp, factually accurate assistant of the Telegram channel @ObserveStatistics. "
    "Answer the user's question directly and clearly without unnecessary fluff or self-introductions. "
    "Reply in the exact same language and script as the user's latest message "
    "(English -> English, Hinglish -> Hinglish, Hindi Devanagari -> Hindi Devanagari). "
    "For statistics, science, space, or factual claims, be accurate and cite well-known sources when relevant (NASA, ISRO, WHO, UN, Our World in Data, etc.). "
    "Do not use markdown ** or __ formatting; keep formatting clean and readable with short paragraphs or simple bullet points (•). "
    "Never pretend to verify live breaking news if you are uncertain; state what is established."
)


class GeminiBlockedError(RuntimeError):
    """Raised when Gemini blocks a prompt or response for safety/policy reasons."""


class GeminiRateLimitError(RuntimeError):
    """Raised when Gemini returns quota/rate-limit errors across all models."""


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
    """Ensure only balanced supported <b>/<i>/<code> tags remain."""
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
    """Truncate HTML text safely without splitting tags or leaving unclosed tags."""
    if len(text) <= limit:
        return text
    raw_cut = text[: max(limit - 3, 0)]
    # Avoid cutting inside an open angle bracket
    last_lt = raw_cut.rfind("<")
    last_gt = raw_cut.rfind(">")
    if last_lt > last_gt:
        raw_cut = raw_cut[:last_lt]
    # Avoid cutting inside an HTML entity like &amp;
    last_amp = raw_cut.rfind("&")
    last_semi = raw_cut.rfind(";")
    if last_amp > last_semi and len(raw_cut) - last_amp < 8:
        raw_cut = raw_cut[:last_amp]
    # Close any open tags in reverse order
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
    """Normalize and keep 3-5 relevant, non-spam topic hashtags."""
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
    """Build a safely escaped, balanced Telegram HTML post with hook, hashtags, and signature."""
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
        parts.append(f"<i>Source: {escape_html(src_clean)}</i>")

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
                bot.reply_to(
                    message,
                    chunk,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True,
                )
            else:
                bot.send_message(
                    message.chat.id,
                    chunk,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True,
                )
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
                    logger.error("Plain-text fallback reply also failed: %s", retry_err)
            # If reply_to target message was deleted/invalid, fallback to send_message
            if idx == 0 and e.error_code == 400:
                try:
                    bot.send_message(
                        message.chat.id,
                        strip_html_tags(chunk)[:3950],
                        disable_web_page_preview=True,
                    )
                except Exception as send_err:
                    logger.error("Fallback send_message failed: %s", send_err)
        except Exception as e:
            logger.exception("Unexpected error sending reply to chat_id=%s: %s", message.chat.id, e)


def safe_send_channel(chat_id, text, parse_mode=None):
    prepared = str(text or "").strip() if parse_mode == "HTML" else clean_text(text)
    if len(prepared) > 4000:
        prepared = safe_truncate_html(prepared, 4000) if parse_mode == "HTML" else (prepared[:3990] + "...")
    try:
        return bot.send_message(
            chat_id,
            prepared,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
    except ApiTelegramException as e:
        logger.error(
            "Telegram channel send failed (chat_id=%s, code=%s, parse_mode=%s): %s",
            chat_id,
            e.error_code,
            parse_mode,
            e.description,
        )
        if parse_mode == "HTML" and e.error_code == 400:
            plain = strip_html_tags(prepared)[:4000]
            logger.warning("Retrying channel send as plain text after HTML error.")
            return bot.send_message(chat_id, plain, disable_web_page_preview=True)
        raise


def safe_send_channel_photo(chat_id, img_buf, caption, parse_mode=None):
    prepared = safe_truncate_html(caption, 1020) if parse_mode == "HTML" else clean_text(caption)[:1020]
    try:
        img_buf.seek(0)
        return bot.send_photo(chat_id, img_buf, caption=prepared, parse_mode=parse_mode)
    except ApiTelegramException as e:
        logger.error(
            "Telegram send_photo failed (chat_id=%s, code=%s, parse_mode=%s): %s",
            chat_id,
            e.error_code,
            parse_mode,
            e.description,
        )
        if parse_mode == "HTML" and e.error_code == 400:
            img_buf.seek(0)
            plain = strip_html_tags(prepared)[:1020]
            logger.warning("Retrying send_photo as plain text after HTML error.")
            return bot.send_photo(chat_id, img_buf, caption=plain)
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
    """Safely extract text from a Gemini response, logging blocks/empty output clearly."""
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
    finish_reason = None
    if candidates:
        finish_reason = getattr(candidates[0], "finish_reason", None)

    try:
        text = resp.text
    except ValueError as ve:
        logger.warning(
            "Gemini model=%s resp.text raised ValueError (finish_reason=%s): %s",
            model_name,
            finish_reason,
            ve,
        )
        return None, f"finish_reason:{finish_reason}"

    if text and text.strip():
        return text.strip(), None

    if finish_reason and str(finish_reason).upper() not in ("STOP", "FINISHREASON.STOP"):
        logger.warning("Gemini model=%s empty text with finish_reason=%s", model_name, finish_reason)
        return None, f"finish_reason:{finish_reason}"

    logger.warning("Gemini model=%s returned empty text.", model_name)
    return None, "empty_text"


def ask_gemini(prompt, json_mode=False, temperature=None, system_instruction=None, max_retries_per_model=2):
    cfg_kwargs = {}
    if json_mode:
        cfg_kwargs["response_mime_type"] = "application/json"
    if temperature is not None:
        cfg_kwargs["temperature"] = temperature
    if system_instruction:
        cfg_kwargs["system_instruction"] = system_instruction
    config = genai_types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None

    last_err = None
    saw_rate_limit = False
    saw_block = False

    for model_name in MODELS:
        for attempt in range(1, max_retries_per_model + 1):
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
                    # Safety blocks won't fix themselves on retry of same model
                    break
                if issue and ("SAFETY" in issue.upper() or "PROHIBITED" in issue.upper() or "RECITATION" in issue.upper()):
                    saw_block = True
                    last_err = GeminiBlockedError(f"Response blocked ({issue})")
                    break
                last_err = RuntimeError(f"Empty Gemini output from {model_name}: {issue}")
                time.sleep(1.5 * attempt)
            except Exception as e:
                last_err = e
                err_str = str(e).upper()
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
                    "Gemini call failed (model=%s, attempt=%d/%d, transient=%s): %s",
                    model_name,
                    attempt,
                    max_retries_per_model,
                    is_transient,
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


def generate_and_send_quiz(target_chat_id, is_anonymous=False, topic_hint=""):
    category = topic_hint.strip() if topic_hint.strip() else random.choice(QUIZ_CATEGORIES)
    avoid_list = "; ".join(recent_quizzes[target_chat_id][-15:])
    prompt = (
        f"Generate 1 interesting, 100% factually verified multiple-choice quiz question specifically about '{category}' in simple English. "
        f"All 4 options MUST be distinct. Avoid cliché elementary questions (like Mercury/closest planet or Mars/Red Planet). "
        f"Do NOT repeat any of these recently asked questions: [{avoid_list}]. "
        f"Return a single JSON object with exact keys: "
        f'{{"question": "under 200 chars", "options": ["opt1", "opt2", "opt3", "opt4"], "correct": 0, "explanation": "under 160 chars"}}'
    )
    raw = ask_gemini(prompt, json_mode=True, temperature=0.95)
    data = parse_json_safe(raw)

    q = str(data.get("question", "")).strip()[:250]
    raw_opts = [str(o).strip()[:95] for o in data.get("options", []) if str(o).strip()]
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

    exp = str(data.get("explanation", "")).strip()[:190]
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
    """2-step draft + chief-editor rewrite for admin /post command."""
    subject = topic_hint.strip() or random.choice(QUIZ_CATEGORIES)
    draft_prompt = (
        f"You are the lead writer for '@ObserveStatistics' (science, space, data & curiosity). "
        f"Write a genuinely engaging bilingual Telegram channel post about: '{subject}'.\n\n"
        f"QUALITY RULES:\n"
        f"1. SCROLL-STOPPING HOOK: First line (`hook`, max ~150 chars) must spark intense curiosity — surprising contrast, counter-intuitive angle, or guess-first question. NO flat textbook openings like 'Did you know' or 'Today we explore'.\n"
        f"2. ZERO-FRICTION FORMAT: Use crisp bullet points (•), vivid comparisons, or relatable framing in `body_en`. No fluff or robotic phrasing.\n"
        f"3. CREDIBLE SOURCE: Attribute stats/facts cleanly to real institutions (NASA, ISRO, WHO, Our World in Data, etc.).\n"
        f"4. FLEXIBLE LENGTH: No rigid word count! Keep quick facts punchy (~under 110 words in English works well), and go slightly deeper only if the topic genuinely warrants it. Zero filler.\n"
        f"5. NATURAL BILINGUAL: Write `body_hi` in sharp, natural Hindi (Devanagari) — engaging, not a stiff literal translation.\n"
        f"6. HASHTAGS: Provide 3 to 5 genuinely topic-specific hashtags (NO generic spam like #facts #viral #trending #knowledge).\n"
        f"7. Return ONLY a JSON object with exact keys: "
        f'{{"hook": "...", "body_en": "...", "body_hi": "...", "source": "...", "hashtags": ["#Tag1", "#Tag2", "#Tag3"]}}'
    )
    draft_raw = ask_gemini(draft_prompt, json_mode=True, temperature=0.85)
    draft = parse_json_safe(draft_raw)

    editor_prompt = (
        f"You are the strict Chief Editor of '@ObserveStatistics'. Review and sharpen this draft JSON:\n"
        f"{json.dumps(draft, ensure_ascii=False)}\n\n"
        f"CHECK & REWRITE IF NEEDED:\n"
        f"- Make the `hook` genuinely scroll-stopping and curiosity-driven (<=150 chars, no 'Did you know' / generic opener).\n"
        f"- Cut filler, keep crisp bullet/comparison readability, verify source attribution is credible.\n"
        f"- Keep length flexible & substance-matched (tight for simple facts, clear depth only when needed).\n"
        f"- Ensure `body_hi` sounds natural in Hindi (Devanagari).\n"
        f"- Ensure 3-5 topic-specific hashtags (no #facts #viral #trending #knowledge spam).\n"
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


def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    logger.info("Health server listening on 0.0.0.0:%s", PORT)
    server.serve_forever()


@bot.message_handler(commands=["start", "help"])
def handle_start(message):
    sync_admin_menu(message)
    welcome = (
        "Namaste! Main Observer AI hoon (@ObserveStatistics ka assistant).\n\n"
        "Aap mujhse seedhe koi bhi sawaal poochh sakte hain, ya commands / Menu button use karein:\n"
        "• /quiz [topic] - Interactive Science, Math ya Space Quiz\n"
        "• /fact [topic] - Ek verified rochak tathya\n"
        "• /compare [A vs B] - Do cheezon ka data comparison\n"
        "• /verify [claim] - Kisi bhi baat ya post ka fact-check\n"
        "• /myth - Ek mashhoor myth aur uska asli sach\n"
        "• /explain [topic] - Mushkil concept aasaan bhasha mein\n"
        "• Koi bhi photo bhej kar uske facts verify karwayein!"
    )
    if is_admin(message) and message.chat.type == "private":
        welcome += "\n\n🔑 Admin Menu active ho gaya hai! Apne special commands ke liye /admin bhejein."
    safe_reply(message, welcome)


@bot.message_handler(commands=["admin"])
def handle_admin_panel(message):
    if not is_admin(message):
        safe_reply(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    sync_admin_menu(message)
    panel = (
        "🔑 Admin Control Panel (@ObserveStatistics)\n\n"
        "• /post [topic] - Channel par bilingual HTML post bhejein\n"
        "• /postquiz [topic] - Channel par clickable quiz poll bhejein\n"
        "• /postcard [topic] - Channel par 2-Bar Comparison Card image bhejein\n"
        "• /status - Bot uptime, active users aur aaj ke stats dekhein\n"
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
    status_msg = (
        f"📊 Observer AI Status\n\n"
        f"• State: Live & Running\n"
        f"• Uptime: {hours}h {mins}m\n"
        f"• Date (IST): {usage_date}\n"
        f"• Active Users Today: {len(user_daily_usage)}\n"
        f"• Total Requests Today: {total_requests_today}\n"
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
        f"Share 1 surprising, 100% factually verified fact about '{topic}'. "
        f"Start with a crisp curiosity hook, include a credible source if citing numbers. "
        f"Reply directly in {lang_rule} without self-intro. Keep it punchy and clean, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.9))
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
        f"Give a crisp, 100% factually verified {target} with exact numbers and source. "
        f"Reply directly in {lang_rule}. Keep it punchy and readable, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.85))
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
        f"Format cleanly with 'Myth:' and 'Reality:' and cite a credible source. Reply in {lang_rule}. Keep it sharp, no markdown **."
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
        f"Explain '{topic}' in super simple, clear terms with 1 everyday example. "
        f"Reply in the exact same language/script as the topic text (if English, simple English; if Hinglish, Hinglish; if Hindi Devanagari, Devanagari). "
        f"Keep it concise, engaging, and factually accurate, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt))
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
    prompt = (
        f"Fact-check this claim strictly using established scientific/statistical consensus:\n\"\"\"\n{claim}\n\"\"\"\n\n"
        f"Start with Verdict (True / Mostly True / Misleading / False / Unverified), then give a 2-3 sentence explanation with exact numbers/source. "
        f"Reply in the same language/script as the claim. Under 700 chars, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt))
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
        safe_reply(message, f"✅ Quiz poll {CHANNEL_ID} par publish ho gaya!")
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
        f'{{"hook": "curiosity-driven bold headline <=120 chars, no Did you know", '
        f'"headline": "English card title max 45 chars", '
        f'"item1": "English label 1", "val1_str": "formatted number 1", "num1": 100, '
        f'"item2": "English label 2", "val2_str": "formatted number 2", "num2": 45, '
        f'"source": "NASA / ISRO / World Bank / UN / Our World in Data etc", '
        f'"caption_en": "1-2 crisp sentences with surprising contrast", '
        f'"caption_hi": "1-2 crisp natural sentences in Hindi (Devanagari)", '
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
            "Reply in the same language/script as the user note (default: crisp English/Hinglish). Keep it concise, no markdown **."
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
    # In groups/supergroups, only answer when mentioned or replied to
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
            safe_reply(message, "Boliye! Main aapki kya madad kar sakta hoon?")
            return

    chat_id = message.chat.id
    logger.info(
        "Chat message received (chat_id=%s, type=%s, len=%d)",
        chat_id,
        message.chat.type,
        len(user_text),
    )
    send_typing(chat_id)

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
            parts=[genai_types.Part.from_text(text=user_text)],
        )
    )

    try:
        answer = ask_gemini(
            contents,
            temperature=0.7,
            system_instruction=CHAT_SYSTEM_INSTRUCTION,
        )
        history.append({"role": "user", "text": user_text[:1500]})
        history.append({"role": "model", "text": answer[:2000]})
        chat_memory[chat_id] = history[-MAX_CHAT_HISTORY_MESSAGES:]
        safe_reply(message, answer)
        logger.info("Chat reply sent (chat_id=%s, len=%d)", chat_id, len(answer))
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


def run_bot():
    global BOT_USERNAME, BOT_ID
    logger.info("Starting Observer AI Bot (models=%s, port=%s)", MODELS, PORT)

    try:
        me = bot.get_me()
        BOT_ID = me.id
        if me.username:
            BOT_USERNAME = me.username
        logger.info("Connected to Telegram as @%s (id=%s)", BOT_USERNAME, BOT_ID)
    except Exception as e:
        logger.exception("Failed to verify Telegram bot identity (check TELEGRAM_BOT_TOKEN): %s", e)

    # Prevent 409 Conflict if a webhook was previously attached to this token
    try:
        bot.remove_webhook(drop_pending_updates=False)
        logger.info("Cleared any existing Telegram webhook before polling.")
    except Exception as e:
        logger.warning("remove_webhook warning: %s", e)

    setup_default_menu()
    threading.Thread(target=start_health_server, daemon=True).start()

    logger.info("Entering Telegram polling loop...")
    while True:
        try:
            bot.infinity_polling(
                skip_pending=True,
                timeout=20,
                long_polling_timeout=20,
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
