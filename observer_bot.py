import os
import io
import re
import sys
import html
import json
import time
import random
import logging
import tempfile
import traceback
from datetime import datetime, timezone, timedelta

import requests
import feedparser
import telebot
from telebot.apihelper import ApiTelegramException
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)
logger = logging.getLogger("ObserveStatsAutoBot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(BASE_DIR, "observer_history.json")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
FORCE_SLOT = os.environ.get("FORCE_SLOT", "").strip().lower()

CHANNEL_ID = "@ObserveStatistics"
IST = timezone(timedelta(hours=5, minutes=30))
BOT_SIGNATURE = "📊 @ObserveStatistics"

# Verified active, non-deprecated models (all support free tier)
DEFAULT_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
_env_models = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
MODELS = _env_models if _env_models else DEFAULT_MODELS

GEMINI_TIMEOUT_MS = 60_000
MAX_GEN_ATTEMPTS = 3

BANNED_HASHTAGS = {
    "facts", "fact", "viral", "trending", "knowledge", "daily", "interesting",
    "factoftheday", "amazing", "fyp", "explore", "didyouknow", "follow",
    "share", "like", "subscribe", "india", "world", "news", "post", "info",
    "reels", "shorts", "motivation", "life",
}

STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for", "of",
    "with", "by", "from", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "can", "could",
    "should", "may", "might", "this", "that", "these", "those", "it", "its",
    "as", "if", "than", "then", "so", "not", "no", "how", "why", "what", "when",
    "where", "who", "which", "about", "into", "over", "after", "before", "more",
    "most", "very", "just", "vs", "via", "your", "you", "our", "we", "they",
}

OLD_TIMESTAMP_KEY_RE = re.compile(
    r"^(?:science_fact|history_today|space_update|tech_ai_news|world_data|daily_digest|stat_ranking_card|comparison_card|poll_quiz|math_paradox)_\d{4}$"
)

if not GEMINI_API_KEY or not TELEGRAM_BOT_TOKEN:
    logger.critical("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN in environment/GitHub Secrets!")
    raise RuntimeError("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN in GitHub Secrets!")

client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options={"timeout": GEMINI_TIMEOUT_MS},
)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN, parse_mode=None)

SOURCE_FEEDS = {
    "science": [
        ("ScienceDaily", "https://www.sciencedaily.com/rss/all.xml"),
        ("Phys.org", "https://phys.org/rss-feed/breaking/"),
    ],
    "space": [
        ("NASA", "https://www.nasa.gov/rss/dyn/breaking_news.rss"),
        ("Space.com", "https://www.space.com/feeds/all"),
    ],
    "tech": [
        ("MIT Tech Review", "https://www.technologyreview.com/feed/"),
        ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/technology-lab"),
    ],
    "world": [
        ("Our World in Data", "https://ourworldindata.org/atom.xml"),
        ("BBC Science", "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml"),
    ],
}

COMPARISON_THEMES = [
    "Space & Astronomy (stars, moons, spacecraft speeds, or exoplanets)",
    "World Geography & Oceans (deepest trenches, longest rivers, or mountains)",
    "Global Economy & Infrastructure (GDP, railways, renewable energy, or internet)",
    "Physics & Speeds (light, sound, rockets, or maglev trains)",
    "Human Biology & Nature (brain, heart, animal speeds, or giant trees)",
    "Technology & Computing (supercomputers, batteries, satellites, or AI data)",
    "Climate & Energy (solar vs coal, glaciers, rainfall extremes, or forest cover)",
    "History & Engineering (ancient megastructures, bridges, canals, or telescopes)",
]

QUIZ_THEMES = [
    "Physics & Everyday Science",
    "Space & Astrophysics",
    "Mathematics & Probability Paradox",
    "World Geography & Earth Science",
    "Human Biology & Chemistry",
    "Global Statistics & Technology",
    "Scientific History & Inventions",
    "Oceanography & Extreme Nature",
]

SLOT_FALLBACK_TAGS = {
    "science_fact": ["Science", "Discovery", "ObserveStatistics"],
    "space_update": ["Space", "Astronomy", "ObserveStatistics"],
    "tech_ai_news": ["Technology", "AI", "ObserveStatistics"],
    "world_data": ["GlobalData", "WorldStats", "ObserveStatistics"],
    "daily_digest": ["ScienceDigest", "DataInsights", "ObserveStatistics"],
    "history_today": ["ScienceHistory", "OnThisDay", "ObserveStatistics"],
    "comparison_card": ["DataComparison", "Statistics", "ObserveStatistics"],
    "stat_ranking_card": ["GlobalRankings", "Statistics", "ObserveStatistics"],
}

SCHEDULE = [
    ("07:30", "stat_ranking_card"),
    ("09:00", "science_fact"),
    ("10:30", "comparison_card"),
    ("12:00", "history_today"),
    ("13:30", "space_update"),
    ("15:30", "tech_ai_news"),
    ("17:00", "poll_quiz"),
    ("19:00", "math_paradox"),
    ("20:30", "world_data"),
    ("22:00", "daily_digest"),
]


def _ensure_list(val):
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, dict):
        return [str(k).strip() for k in val.keys() if str(k).strip()]
    return []


def _dedupe_preserve_order(items):
    seen = set()
    out = []
    for item in items:
        norm = item.strip().lower()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(item.strip())
    return out


def normalize_key(text):
    slug = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")
    return slug[:80]


def extract_tokens(text):
    words = re.findall(r"[a-z0-9]{3,}", str(text or "").lower().replace("_", " "))
    return {w for w in words if w not in STOPWORDS}


def is_meaningful_topic_key(key):
    return bool(key) and not OLD_TIMESTAMP_KEY_RE.match(key.strip().lower())


def is_duplicate_topic(state, topic_key, headline="", rss_url=""):
    norm_key = normalize_key(topic_key)
    norm_url = str(rss_url or "").strip().lower()

    existing_keys = {normalize_key(k) for k in state.get("used_topics", []) if is_meaningful_topic_key(k)}
    if norm_key and norm_key in existing_keys:
        return True, f"exact topic_key match: '{norm_key}'"

    if norm_url:
        existing_urls = {u.strip().lower() for u in state.get("used_rss_urls", [])}
        if norm_url in existing_urls:
            return True, f"exact rss_url match: '{norm_url}'"

    # Check token overlap (Jaccard similarity) against past headlines & semantic keys
    cand_tokens = extract_tokens(f"{topic_key} {headline}")
    if len(cand_tokens) >= 2:
        past_texts = [k for k in state.get("used_topics", []) if is_meaningful_topic_key(k)] + list(
            state.get("used_headlines", [])
        )
        for past in past_texts:
            past_tokens = extract_tokens(past)
            if len(past_tokens) < 2:
                continue
            overlap = len(cand_tokens & past_tokens)
            union = len(cand_tokens | past_tokens)
            if union > 0 and (overlap / union) >= 0.55:
                return True, f"high topic overlap ({overlap}/{union}) with '{past}'"
            # Also catch prefix-truncated historical keys (e.g. rogue_plane vs rogue_planet)
            past_norm = normalize_key(past)
            if norm_key and past_norm and len(past_norm) >= 24 and norm_key.startswith(past_norm):
                return True, f"matches legacy truncated key '{past_norm}'"

    return False, ""


def record_used_topic(state, topic_key, headline="", rss_url=""):
    clean_key = normalize_key(topic_key or headline)
    if clean_key:
        state["used_topics"].append(clean_key)
        state["used_topics"] = _dedupe_preserve_order(state["used_topics"])[-150:]
    clean_head = str(headline or "").strip()[:180]
    if clean_head:
        state["used_headlines"].append(clean_head)
        state["used_headlines"] = _dedupe_preserve_order(state["used_headlines"])[-150:]
    clean_url = str(rss_url or "").strip()
    if clean_url:
        state["used_rss_urls"].append(clean_url)
        state["used_rss_urls"] = _dedupe_preserve_order(state["used_rss_urls"])[-150:]


def load_state():
    default_state = {
        "posted_slots": [],
        "used_topics": [],
        "used_headlines": [],
        "used_rss_urls": [],
    }
    if not os.path.exists(HISTORY_FILE):
        logger.warning("History file not found at %s; starting with empty state.", HISTORY_FILE)
        return default_state
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("Top-level JSON value must be an object")
        return {
            "posted_slots": _dedupe_preserve_order(_ensure_list(data.get("posted_slots"))),
            "used_topics": _dedupe_preserve_order(_ensure_list(data.get("used_topics"))),
            "used_headlines": _dedupe_preserve_order(_ensure_list(data.get("used_headlines"))),
            "used_rss_urls": _dedupe_preserve_order(_ensure_list(data.get("used_rss_urls"))),
        }
    except Exception as e:
        backup_path = f"{HISTORY_FILE}.corrupt.{int(time.time())}"
        logger.error("Failed to parse %s (%s). Backing up to %s", HISTORY_FILE, e, backup_path)
        try:
            os.replace(HISTORY_FILE, backup_path)
        except Exception as bkp_err:
            logger.error("Failed to back up corrupt history file: %s", bkp_err)
        return default_state


def save_state(state):
    clean_state = {
        "posted_slots": _dedupe_preserve_order(_ensure_list(state.get("posted_slots")))[-80:],
        "used_topics": _dedupe_preserve_order(_ensure_list(state.get("used_topics")))[-150:],
        "used_headlines": _dedupe_preserve_order(_ensure_list(state.get("used_headlines")))[-150:],
        "used_rss_urls": _dedupe_preserve_order(_ensure_list(state.get("used_rss_urls")))[-150:],
    }
    dir_name = os.path.dirname(HISTORY_FILE) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".observer_history_", suffix=".tmp", dir=dir_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean_state, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, HISTORY_FILE)
        logger.info("Atomically saved state to %s", HISTORY_FILE)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except Exception:
            pass
        raise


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


def format_safe_html_post(hook, body_en, body_hi, source, hashtags, slot_type="science_fact", max_len=4000):
    hook_clean = clean_text(hook).replace("\n", " ").strip()
    en_clean = clean_text(body_en)
    hi_clean = clean_text(body_hi)
    src_clean = clean_text(source)
    fallback_tags = SLOT_FALLBACK_TAGS.get(slot_type, ["Science", "DataInsights", "ObserveStatistics"])
    tags = clean_hashtags(hashtags, fallback_tags=fallback_tags)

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
        logger.warning("HTML tag validation failed; falling back to plain text.")
        return strip_html_tags(full)[:max_len], None
    return full, "HTML"


def safe_send_html_message(chat_id, text, parse_mode="HTML"):
    prepared = safe_truncate_html(text, 4000) if parse_mode == "HTML" else clean_text(text)[:4000]
    try:
        return bot.send_message(chat_id, prepared, parse_mode=parse_mode, disable_web_page_preview=True)
    except ApiTelegramException as e:
        logger.error(
            "Telegram send_message failed (chat_id=%s, code=%s, parse_mode=%s): %s",
            chat_id,
            e.error_code,
            parse_mode,
            e.description,
        )
        if parse_mode == "HTML" and e.error_code == 400:
            plain = strip_html_tags(prepared)[:4000]
            logger.warning("Retrying channel message as plain text after HTML error.")
            return bot.send_message(chat_id, plain, disable_web_page_preview=True)
        raise


def safe_send_html_photo(chat_id, img_buf, caption, parse_mode="HTML"):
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
            logger.warning("Retrying photo caption as plain text after HTML error.")
            return bot.send_photo(chat_id, img_buf, caption=plain)
        raise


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
        logger.warning("Gemini model=%s returned None.", model_name)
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

    logger.warning("Gemini model=%s returned empty text (finish_reason=%s).", model_name, finish_reason)
    return None, f"empty_or_finish:{finish_reason}"


def ask_gemini(prompt, json_mode=False, temperature=None, max_retries_per_model=2):
    cfg_kwargs = {}
    if json_mode:
        cfg_kwargs["response_mime_type"] = "application/json"
    if temperature is not None:
        cfg_kwargs["temperature"] = temperature
    config = types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None

    last_err = None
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
                    last_err = RuntimeError(f"Gemini blocked on {model_name}: {issue}")
                    break
                last_err = RuntimeError(f"Empty output from {model_name}: {issue}")
                time.sleep(2 * attempt)
            except Exception as e:
                last_err = e
                err_str = str(e).upper()
                is_transient = any(
                    tok in err_str
                    for tok in ("429", "503", "500", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE", "TIMEOUT")
                )
                logger.warning(
                    "Gemini failed (model=%s, attempt=%d/%d, transient=%s): %s",
                    model_name,
                    attempt,
                    max_retries_per_model,
                    is_transient,
                    e,
                )
                if is_transient and attempt < max_retries_per_model:
                    time.sleep(3 * attempt)
                else:
                    break
    raise RuntimeError(f"Gemini failed across models {MODELS}: {last_err}")


def fetch_rss_items(category, state, limit=6):
    candidates = []
    feeds = list(SOURCE_FEEDS.get(category, []))
    random.shuffle(feeds)
    used_urls = {u.strip().lower() for u in state.get("used_rss_urls", [])}

    for source_name, url in feeds:
        try:
            resp = requests.get(
                url,
                timeout=12,
                headers={"User-Agent": "ObserveStatisticsBot/2.0 (+https://t.me/ObserveStatistics)"},
            )
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            for entry in feed.entries[:12]:
                title = getattr(entry, "title", "").strip()
                link = getattr(entry, "link", "").strip()
                if not title:
                    continue
                if link and link.lower() in used_urls:
                    continue
                dup, _ = is_duplicate_topic(state, "", headline=title, rss_url=link)
                if dup:
                    continue
                raw_summary = getattr(entry, "summary", "") or getattr(entry, "description", "")
                summary = re.sub(r"<[^>]+>", " ", raw_summary)
                summary = re.sub(r"\s+", " ", html.unescape(summary)).strip()[:280]
                candidates.append(
                    f"- [{source_name}] {title}\n  Summary: {summary}\n  URL: {link}"
                )
                if len(candidates) >= limit * 2:
                    break
        except Exception as e:
            logger.warning("RSS fetch failed for %s (%s): %s", source_name, url, e)
            continue

    random.shuffle(candidates)
    return "\n".join(candidates[:limit])


def build_avoid_summary(state, extra_rejected=None, limit=40):
    items = [k for k in state.get("used_topics", []) if is_meaningful_topic_key(k)]
    items.extend(state.get("used_headlines", []))
    if extra_rejected:
        items.extend(extra_rejected)
    items = _dedupe_preserve_order(items)
    return "; ".join(items[-limit:])


def load_font(size, bold=False):
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for p in paths:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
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

    # Bar 1
    draw.text((72, 210), item1[:34], fill="#CBD5E1", font=f_label)
    draw.text((W - 72, 210), val1_str[:20], fill="#38BDF8", font=f_val, anchor="ra")
    draw.rounded_rectangle([72, 256, 72 + bar_max_w, 312], radius=14, fill="#111827")
    draw.rounded_rectangle([72, 256, 72 + w1, 312], radius=14, fill="#0EA5E9")

    # Bar 2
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


def editor_review_post(draft, slot_type):
    """Step-2 Chief Editor filter: sharpens hooks, cuts fluff, or rejects weak drafts."""
    editor_prompt = (
        f"You are the strict Chief Editor of '@ObserveStatistics' (curiosity-driven science, space & data channel).\n"
        f"Review this draft JSON for slot '{slot_type}':\n"
        f"{json.dumps(draft, ensure_ascii=False)}\n\n"
        f"EVALUATION CRITERIA:\n"
        f"1. SCROLL-STOPPING HOOK: Does `hook` (first line, <=150 chars) create instant curiosity with a surprising contrast, vivid framing, or guess-first angle? Reject/rewrite flat openings like 'Did you know...', 'Today we learn...', 'Here is a fact...'.\n"
        f"2. ACCURACY & SOURCE: Are all numbers/claims established, credible, and attributed to a real institution (NASA, ISRO, WHO, UN, Our World in Data, USGS, etc.)?\n"
        f"3. ZERO-FRICTION FORMAT: Crisp bullets (•), clear comparisons, zero filler, zero robotic wording.\n"
        f"4. FLEXIBLE LENGTH: Do NOT force a rigid word count — tight & punchy for simple stats (~under 110 words English works well), slightly deeper only if substance deserves it.\n"
        f"5. NATURAL BILINGUAL: `body_hi` must read smoothly in natural Hindi (Devanagari), not awkward word-for-word translation.\n"
        f"6. HASHTAGS: 3-5 genuinely relevant, topic-specific hashtags (NO generic spam like #facts #viral #trending #knowledge #daily).\n\n"
        f"If the topic itself is boring, vague, cliché, or unverified, return:\n"
        f'{{"approved": false, "reason": "short reason why it should be regenerated"}}\n'
        f"Otherwise, sharpen/rewrite anything that can be stronger and return:\n"
        f'{{"approved": true, "reason": "brief note", "topic_key": "...", "hook": "...", "body_en": "...", "body_hi": "...", "source": "...", "hashtags": ["#Tag1", "#Tag2", "#Tag3"], "rss_url": "..."}}'
    )
    try:
        raw = ask_gemini(editor_prompt, json_mode=True, temperature=0.4)
        reviewed = parse_json_safe(raw)
        if reviewed.get("approved") is False:
            return False, None, str(reviewed.get("reason", "weak draft"))
        merged = dict(draft)
        for k in ("topic_key", "hook", "body_en", "body_hi", "source", "hashtags", "rss_url"):
            if reviewed.get(k):
                merged[k] = reviewed[k]
        return True, merged, str(reviewed.get("reason", "approved"))
    except Exception as e:
        logger.warning("2-step editor check failed (continuing with Step-1 draft): %s", e)
        return True, draft, "editor_skipped_on_error"


def post_comparison_card(state, mode="comparison_card"):
    rejected = []
    for attempt in range(1, MAX_GEN_ATTEMPTS + 1):
        avoid = build_avoid_summary(state, extra_rejected=rejected)
        theme = random.choice(COMPARISON_THEMES)
        prompt = (
            f"You are creating a viral-quality data comparison card for '@ObserveStatistics' ({mode}).\n"
            f"Theme: {theme}\n"
            f"STRICTLY AVOID Jupiter vs Earth and ALL of these past topics: [{avoid}].\n\n"
            f"QUALITY RULES:\n"
            f"- `hook`: Scroll-stopping curiosity line (<=120 chars). NO 'Did you know' or flat titles.\n"
            f"- `caption_en`: 1-2 crisp, punchy sentences highlighting the surprising contrast/insight.\n"
            f"- `caption_hi`: 1-2 natural sentences in Hindi (Devanagari) — engaging, not stiff literal translation.\n"
            f"- `source`: Credible source (NASA, ISRO, World Bank, UN, USGS, Our World in Data, etc.).\n"
            f"- `hashtags`: 3-5 topic-specific hashtags (NO #facts #viral #trending #knowledge spam).\n"
            f"- Ensure `num1` and `num2` are accurate numeric values in the SAME unit for fair visual bars.\n\n"
            f"Return ONLY a single JSON object with exact keys:\n"
            f'{{"topic_key": "descriptive_snake_case_id", "hook": "...", "headline": "English title max 45 chars", '
            f'"item1": "English label 1", "val1_str": "formatted value 1", "num1": 100, '
            f'"item2": "English label 2", "val2_str": "formatted value 2", "num2": 45, '
            f'"source": "...", "caption_en": "...", "caption_hi": "...", '
            f'"hashtags": ["#Tag1", "#Tag2", "#Tag3"]}}'
        )
        raw = ask_gemini(prompt, json_mode=True, temperature=0.9)
        data = parse_json_safe(raw)

        topic_key = str(data.get("topic_key") or data.get("headline") or "").strip()
        headline = str(data.get("headline") or "").strip()
        is_dup, reason = is_duplicate_topic(state, topic_key, headline=headline)
        if is_dup:
            logger.warning("Comparison attempt %d rejected as duplicate (%s).", attempt, reason)
            rejected.append(f"{topic_key} ({headline})")
            continue

        # 2-step editor sharpen on the card caption/hook
        draft_for_editor = {
            "topic_key": topic_key,
            "hook": data.get("hook") or headline,
            "body_en": data.get("caption_en", ""),
            "body_hi": data.get("caption_hi", ""),
            "source": data.get("source", ""),
            "hashtags": data.get("hashtags", []),
            "rss_url": "",
        }
        approved, edited, ed_reason = editor_review_post(draft_for_editor, mode)
        if not approved:
            logger.warning("Comparison attempt %d rejected by editor (%s).", attempt, ed_reason)
            rejected.append(f"{topic_key} ({headline})")
            continue

        img_buf = create_comparison_card(
            headline,
            str(data["item1"]),
            str(data["val1_str"]),
            data["num1"],
            str(data["item2"]),
            str(data["val2_str"]),
            data["num2"],
            str(edited.get("source") or data["source"]),
        )
        caption, parse_mode = format_safe_html_post(
            edited.get("hook") or headline,
            edited.get("body_en") or data.get("caption_en", ""),
            edited.get("body_hi") or data.get("caption_hi", ""),
            edited.get("source") or data.get("source", ""),
            edited.get("hashtags") or data.get("hashtags", []),
            slot_type=mode,
            max_len=1010,
        )
        safe_send_html_photo(CHANNEL_ID, img_buf, caption, parse_mode=parse_mode)
        record_used_topic(state, edited.get("topic_key") or topic_key, headline=headline)
        logger.info("Posted comparison card: key=%s headline=%s", topic_key, headline)
        return

    raise RuntimeError(f"Failed to generate a fresh, non-duplicate {mode} after {MAX_GEN_ATTEMPTS} attempts.")


def post_poll_quiz(state, mode="poll_quiz"):
    rejected = []
    for attempt in range(1, MAX_GEN_ATTEMPTS + 1):
        avoid = build_avoid_summary(state, extra_rejected=rejected)
        theme = random.choice(QUIZ_THEMES)
        prompt = (
            f"Create 1 genuinely intriguing, 100% factually verified {mode} question on the theme: {theme} in crisp English. "
            f"All 4 options MUST be distinct and plausible (no obvious giveaways). "
            f"Avoid cliché questions like 'closest planet to the Sun' or 'Red Planet'. "
            f"STRICTLY AVOID these past topics/questions: [{avoid}].\n"
            f"Return ONLY a single JSON object with exact keys:\n"
            f'{{"topic_key": "descriptive_snake_case_id", "question": "max 200 chars", '
            f'"options": ["opt1", "opt2", "opt3", "opt4"], "correct": 0, "explanation": "max 165 chars with quick fact/source"}}'
        )
        raw = ask_gemini(prompt, json_mode=True, temperature=0.92)
        data = parse_json_safe(raw)

        topic_key = str(data.get("topic_key") or data.get("question") or "").strip()
        q = str(data.get("question", "")).strip()[:250]
        is_dup, reason = is_duplicate_topic(state, topic_key, headline=q)
        if is_dup:
            logger.warning("Quiz attempt %d rejected as duplicate (%s).", attempt, reason)
            rejected.append(f"{topic_key} ({q[:80]})")
            continue

        raw_opts = [str(o).strip()[:95] for o in data.get("options", []) if str(o).strip()]
        if not q or len(raw_opts) < 2:
            logger.warning("Quiz attempt %d returned incomplete question/options.", attempt)
            continue

        raw_corr = int(data.get("correct", 0))
        if raw_corr < 0 or raw_corr >= len(raw_opts):
            raw_corr = 0
        correct_text = raw_opts[raw_corr]

        opts = []
        seen = set()
        for o in raw_opts:
            low = o.lower()
            if low not in seen:
                seen.add(low)
                opts.append(o)
        opts = opts[:4]
        if len(opts) < 2:
            continue

        corr = 0
        for idx, o in enumerate(opts):
            if o.lower() == correct_text.lower():
                corr = idx
                break

        exp = str(data.get("explanation", "")).strip()[:190]
        try:
            bot.send_poll(
                CHANNEL_ID,
                question=q,
                options=opts,
                type="quiz",
                correct_option_id=corr,
                explanation=exp,
                is_anonymous=True,
            )
        except ApiTelegramException as e:
            logger.error("Telegram send_poll failed (code=%s): %s", e.error_code, e.description)
            raise

        record_used_topic(state, topic_key, headline=q)
        logger.info("Posted quiz poll: key=%s q=%s", topic_key, q)
        return

    raise RuntimeError(f"Failed to generate a fresh, non-duplicate {mode} after {MAX_GEN_ATTEMPTS} attempts.")


def post_text_slot(state, slot_type):
    rss_context = ""
    if slot_type in ("science_fact", "space_update", "tech_ai_news", "world_data", "daily_digest"):
        cat = (
            "space" if slot_type == "space_update"
            else ("tech" if slot_type == "tech_ai_news"
            else ("world" if slot_type in ("world_data", "daily_digest") else "science"))
        )
        rss_context = fetch_rss_items(cat, state, limit=6)
        logger.info("Fetched RSS context for %s (%d chars)", slot_type, len(rss_context))

    rejected = []
    for attempt in range(1, MAX_GEN_ATTEMPTS + 1):
        avoid = build_avoid_summary(state, extra_rejected=rejected)
        rss_block = (
            f"FRESH RSS CANDIDATES (pick the most fascinating ONE and include its exact URL in `rss_url`):\n{rss_context}\n"
            if rss_context
            else "No RSS feed for this slot — choose a genuinely surprising, verified evergreen insight/historical milestone."
        )
        prompt = (
            f"You are the lead writer of '@ObserveStatistics' creating a channel post for slot '{slot_type}'.\n"
            f"{rss_block}\n"
            f"STRICTLY AVOID ALL of these previously posted topics/headlines:\n[{avoid}]\n\n"
            f"CREATIVE & EDITORIAL RULES:\n"
            f"1. SCROLL-STOPPING HOOK: First line (`hook`, ~first 150 chars) must be a bold, curiosity-driven headline — surprising contrast, counter-intuitive truth, relatable framing, or a 'guess-first' question. NEVER use flat textbook openings ('Did you know', 'Today we explore', 'Here is a fact').\n"
            f"2. ZERO-FRICTION FORMAT: In `body_en`, use crisp bullet points (•), striking comparisons, or a quick question-to-reveal flow that earns comments and shares.\n"
            f"3. CREDIBLE SOURCE: Always attribute stats/facts in `source` (NASA, ISRO, WHO, Our World in Data, Phys.org, ScienceDaily, etc.).\n"
            f"4. QUALITY-FIRST, FLEXIBLE LENGTH: Do NOT force a rigid word count. Keep quick facts punchy (around under ~110 words in English works well), and go slightly deeper only when a story genuinely deserves it. Never pad with filler, never sacrifice clarity.\n"
            f"5. NATURAL BILINGUAL: Write `body_hi` in sharp, natural Hindi (Devanagari) — conversational and accurate, not robotic literal translation.\n"
            f"6. RELEVANT HASHTAGS: Provide 3 to 5 topic-specific hashtags (science, space, data, or exact subject — NO generic spam like #facts #viral #trending #knowledge).\n"
            f"7. Do NOT ask for likes, shares, or subscribes.\n\n"
            f"Return ONLY a single JSON object with exact keys:\n"
            f'{{"topic_key": "descriptive_snake_case_id", "hook": "...", "body_en": "...", "body_hi": "...", '
            f'"source": "...", "hashtags": ["#Tag1", "#Tag2", "#Tag3"], "rss_url": ""}}'
        )

        raw = ask_gemini(prompt, json_mode=True, temperature=0.88)
        draft = parse_json_safe(raw)

        topic_key = str(draft.get("topic_key") or draft.get("hook") or "").strip()
        hook = str(draft.get("hook") or "").strip()
        rss_url = str(draft.get("rss_url") or "").strip()

        is_dup, reason = is_duplicate_topic(state, topic_key, headline=hook, rss_url=rss_url)
        if is_dup:
            logger.warning("Text post attempt %d rejected as duplicate (%s).", attempt, reason)
            rejected.append(f"{topic_key} ({hook[:80]})")
            continue

        # Step 2: Strict Chief Editor quality gate
        approved, final_draft, ed_reason = editor_review_post(draft, slot_type)
        if not approved:
            logger.warning("Text post attempt %d rejected by editor (%s).", attempt, ed_reason)
            rejected.append(f"{topic_key} ({hook[:80]})")
            continue

        # Re-verify dedup in case the editor shifted the topic angle
        final_key = str(final_draft.get("topic_key") or topic_key).strip()
        final_hook = str(final_draft.get("hook") or hook).strip()
        final_url = str(final_draft.get("rss_url") or rss_url).strip()

        formatted, parse_mode = format_safe_html_post(
            final_hook,
            final_draft.get("body_en", ""),
            final_draft.get("body_hi", ""),
            final_draft.get("source", ""),
            final_draft.get("hashtags", []),
            slot_type=slot_type,
            max_len=4000,
        )
        safe_send_html_message(CHANNEL_ID, formatted, parse_mode=parse_mode)
        record_used_topic(state, final_key, headline=final_hook, rss_url=final_url)
        logger.info("Posted %s: key=%s hook=%s (editor=%s)", slot_type, final_key, final_hook[:70], ed_reason)
        return

    raise RuntimeError(f"Failed to generate a fresh, high-quality {slot_type} post after {MAX_GEN_ATTEMPTS} attempts.")


def is_due(now_ist, time_str):
    h, m = map(int, time_str.split(":"))
    now_mins = now_ist.hour * 60 + now_ist.minute
    slot_mins = h * 60 + m
    diff = now_mins - slot_mins
    return -5 <= diff <= 95


def main():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    now_str = now_ist.strftime("%H:%M")
    logger.info(
        "[%s IST] Checking Observer Bot slots (FORCE_SLOT='%s', models=%s)...",
        now_str,
        FORCE_SLOT,
        MODELS,
    )

    state = load_state()
    slot_to_run = None
    slot_key = None

    if FORCE_SLOT:
        slot_to_run = FORCE_SLOT
    else:
        for time_str, s_type in SCHEDULE:
            key = f"{today_str}_{time_str}"
            if key not in state["posted_slots"] and is_due(now_ist, time_str):
                slot_to_run = s_type
                slot_key = key
                break

    if not slot_to_run:
        logger.info("[%s IST] No due channel slot right now.", now_str)
        return

    logger.info("[%s IST] Running slot: %s (key=%s)", now_str, slot_to_run, slot_key)
    try:
        if slot_to_run in ("comparison_card", "stat_ranking_card"):
            post_comparison_card(state, mode=slot_to_run)
        elif slot_to_run in ("poll_quiz", "math_paradox"):
            post_poll_quiz(state, mode=slot_to_run)
        else:
            post_text_slot(state, slot_to_run)

        if slot_key:
            state["posted_slots"].append(slot_key)
        save_state(state)
        logger.info("[%s IST] Successfully posted %s!", now_str, slot_to_run)
    except Exception as e:
        logger.error("[%s IST] ERROR posting %s: %s", now_str, slot_to_run, e)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
