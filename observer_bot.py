import os
import io
import re
import sys
import html
import json
import time
import random
import textwrap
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
import visuals

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=True,
)
logger = logging.getLogger("ObserveStatsAutoBot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(BASE_DIR, "observer_history.json")

GEMINI_API_KEY = (
    os.environ.get("GEMINI_API_KEY", "").strip()
    or os.environ.get("GOOGLE_API_KEY", "").strip()
)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
FORCE_SLOT = os.environ.get("FORCE_SLOT", "").strip().lower()

CHANNEL_ID = "@ObserveStatistics"
IST = timezone(timedelta(hours=5, minutes=30))
BOT_SIGNATURE = "📊 @ObserveStatistics"

# Verified active, non-deprecated models (all support free tier)
DEFAULT_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
_env_models = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
MODELS = _env_models if _env_models else DEFAULT_MODELS

try:
    GEMINI_TIMEOUT_MS = max(5_000, int(os.environ.get("GEMINI_TIMEOUT_MS", "25000").strip() or "25000"))
except ValueError:
    GEMINI_TIMEOUT_MS = 25_000
MAX_GEN_ATTEMPTS = 3
_SEARCH_GROUNDING_AVAILABLE = True

BANNED_HASHTAGS = {
    "facts", "fact", "viral", "trending", "knowledge", "daily", "interesting",
    "factoftheday", "amazing", "fyp", "explore", "didyouknow", "follow",
    "share", "like", "subscribe", "news", "post", "info", "reels", "shorts",
    "motivation", "life",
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
    logger.critical("Missing GEMINI_API_KEY (or GOOGLE_API_KEY) or TELEGRAM_BOT_TOKEN!")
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
        ("Google News Science", "https://news.google.com/rss/headlines/section/topic/SCIENCE?hl=en-IN&gl=IN&ceid=IN:en"),
    ],
    "space": [
        ("NASA", "https://www.nasa.gov/rss/dyn/breaking_news.rss"),
        ("Space.com", "https://www.space.com/feeds/all"),
    ],
    "tech": [
        ("MIT Tech Review", "https://www.technologyreview.com/feed/"),
        ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/technology-lab"),
        ("Google News Tech IN", "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-IN&gl=IN&ceid=IN:en"),
    ],
    "world": [
        ("Our World in Data", "https://ourworldindata.org/atom.xml"),
        ("BBC Science", "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml"),
    ],
    "live": [
        ("Google News India", "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en"),
        ("Google News World", "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-IN&gl=IN&ceid=IN:en"),
        ("Google News Business IN", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en"),
        ("Google News Science IN", "https://news.google.com/rss/headlines/section/topic/SCIENCE?hl=en-IN&gl=IN&ceid=IN:en"),
    ],
}

COMPARISON_THEMES = [
    "India vs Global infrastructure (railways, UPI/digital payments, metro networks, or renewable power)",
    "Space & Astronomy (stars, moons, ISRO vs NASA mission budgets, spacecraft speeds, or exoplanets)",
    "World Geography & Oceans (deepest trenches, longest rivers, deserts, or mega-cities)",
    "Global Economy & Tech (GDP per capita, submarine cables, semiconductor capacity, or EV adoption)",
    "Physics & Extremes (light vs sound, rockets vs maglev trains, or lightning vs nuclear output)",
    "Human Biology & Nature (brain energy, heart output, animal speeds, or giant trees)",
]

RANKING_THEMES = [
    "Top 5 countries by renewable energy / solar capacity / metro rail length",
    "Top 5 fastest objects, animals, spacecraft, or trains ever recorded",
    "Top 5 most populated cities, busiest airports, or largest ports in the world",
    "Top 5 languages by native speakers, internet users, or smartphone users",
    "Top 5 countries by scientific papers, space launches, or EV sales",
    "Top 5 deepest ocean points, tallest peaks, or longest river basins",
]

SPOTLIGHT_THEMES = [
    "One shocking number about India's UPI, railways, population, or ISRO efficiency",
    "One mind-bending space or physics number that breaks human intuition",
    "One eye-opening global economy, internet, AI, or energy statistic",
    "One wild biology, human body, or Earth science number",
    "One surprising everyday consumer/time/food statistic (X/Twitter viral style)",
]

INDIA_WORLD_THEMES = [
    "Digital payments (India UPI vs global card/cash transactions)",
    "Space exploration (ISRO cost efficiency vs global missions)",
    "Demographics & youth (India median age / workforce vs world/Japan/China/US)",
    "Food, tea, milk, or spice production (India share of global output)",
    "Mobile data cost, internet users, or smartphone adoption (India vs global average)",
    "Renewable energy / solar growth or rail network density (India vs global)",
    "Cinema / YouTube / creator economy scale (India vs US / world)",
]

ATRANGI_THEMES = [
    "Quirky, unexpected correlations or bizarre verified stats (like X/Twitter viral stats pages)",
    "Scale comparisons that break your brain (time, money, distance, population)",
    "Weird but true everyday statistics about sleep, commuting, phones, coffee/chai, or food",
    "Shocking geography illusions or map distortions (true country sizes, timezones, coastlines)",
    "Counter-intuitive math/probability twists in real life (sports, birthdays, traffic, flights)",
]

QUIZ_THEMES = [
    "Physics & Everyday Science",
    "Space, ISRO & Astrophysics",
    "Mathematics & Probability Paradox",
    "World & India Geography / Earth Science",
    "Human Biology & Chemistry",
    "Global & India Statistics / Economy",
    "Technology, Internet & Inventions",
    "Oceanography & Extreme Nature",
]

ADAPTIVE_CHART_THEMES = [
    ("donut", "Global energy share / internet traffic / smartphone OS / India electricity mix / global water usage split (percentage breakdown)"),
    ("horizontal_bar", "Multi-country or multi-category comparison (AI adoption, metro length, EV sales, R&D spend, or digital payments)"),
    ("line_area", "Historical trend over time (global solar growth 2015-2025, India UPI growth, global temperature anomaly, internet users, or EV adoption)"),
    ("timeline", "Space, computing, or India science milestones over time (ISRO launches, AI breakthroughs, telescope eras, or internet evolution)"),
]

SLOT_FALLBACK_TAGS = {
    "adaptive_chart": ["DataViz", "ObserveStatistics"],
    "comparison_card": ["DataComparison", "ObserveStatistics"],
    "ranking_card": ["Top5Data", "ObserveStatistics"],
    "spotlight_card": ["DataSpotlight", "ObserveStatistics"],
    "india_vs_world_card": ["IndiaVsWorld", "ObserveStatistics"],
    "live_trend": ["CurrentAffairs", "ObserveStatistics"],
    "atrangi_stat": ["WeirdStats", "ObserveStatistics"],
    "science_space": ["Science", "ObserveStatistics"],
    "engagement_post": ["DataInsights", "ObserveStatistics"],
    "stat_ranking_card": ["GlobalRankings", "ObserveStatistics"],
    "science_fact": ["Science", "ObserveStatistics"],
    "space_update": ["Space", "ObserveStatistics"],
    "tech_ai_news": ["Technology", "ObserveStatistics"],
    "world_data": ["GlobalData", "ObserveStatistics"],
    "daily_digest": ["ScienceDigest", "ObserveStatistics"],
    "history_today": ["ScienceHistory", "ObserveStatistics"],
}

# Fixed 10 IST posting times per day — formats are dynamically shuffled every day!
SLOT_TIMES = [
    "07:30",
    "09:00",
    "10:30",
    "12:00",
    "13:30",
    "15:30",
    "17:00",
    "19:00",
    "20:30",
    "22:00",
]

# Balanced 10-post daily pool (4 topic-adaptive visual cards, 2 bilingual quizzes, 4 varied text posts)
DAILY_FORMAT_POOL = [
    "adaptive_chart",
    "ranking_card",
    "spotlight_card",
    "india_vs_world_card",
    "poll_quiz",
    "math_paradox",
    "live_trend",
    "atrangi_stat",
    "science_space",
    "engagement_post",
]

IMAGE_FORMATS = {
    "adaptive_chart", "comparison_card", "ranking_card",
    "spotlight_card", "india_vs_world_card", "stat_ranking_card",
}
QUIZ_FORMATS = {"poll_quiz", "math_paradox"}


def get_daily_schedule(today_str):
    """Deterministically shuffle the 10 formats for `today_str`, avoiding adjacent duplicates of quizzes."""
    rng = random.Random(f"{today_str}-observe-statistics-v2")
    pool = list(DAILY_FORMAT_POOL)
    for _ in range(25):
        rng.shuffle(pool)
        # Keep quizzes separated and avoid 3 image cards in a row
        bad = False
        for i in range(len(pool) - 1):
            if pool[i] in QUIZ_FORMATS and pool[i + 1] in QUIZ_FORMATS:
                bad = True
                break
        if not bad:
            for i in range(len(pool) - 2):
                if pool[i] in IMAGE_FORMATS and pool[i + 1] in IMAGE_FORMATS and pool[i + 2] in IMAGE_FORMATS:
                    bad = True
                    break
        if not bad:
            break
    return list(zip(SLOT_TIMES, pool))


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
            past_norm = normalize_key(past)
            if norm_key and past_norm and len(past_norm) >= 24 and norm_key.startswith(past_norm):
                return True, f"matches legacy truncated key '{past_norm}'"

    return False, ""


def record_used_topic(state, topic_key, headline="", rss_url="", fmt="", source="", slot_time=""):
    clean_key = normalize_key(topic_key or headline)
    if clean_key:
        state["used_topics"].append(clean_key)
        state["used_topics"] = _dedupe_preserve_order(state["used_topics"])[-160:]
    clean_head = str(headline or "").strip()[:200]
    if clean_head:
        state["used_headlines"].append(clean_head)
        state["used_headlines"] = _dedupe_preserve_order(state["used_headlines"])[-160:]
    clean_url = str(rss_url or "").strip()
    if clean_url:
        state["used_rss_urls"].append(clean_url)
        state["used_rss_urls"] = _dedupe_preserve_order(state["used_rss_urls"])[-160:]

    # Save structured post memory so live_bot.py can learn from channel posts
    recent = state.get("recent_posts")
    if not isinstance(recent, list):
        recent = []
    recent.append(
        {
            "date": datetime.now(IST).strftime("%Y-%m-%d"),
            "slot": slot_time or datetime.now(IST).strftime("%H:%M"),
            "format": fmt,
            "topic_key": clean_key,
            "headline": clean_head,
            "source": str(source or "").strip()[:80],
        }
    )
    state["recent_posts"] = recent[-25:]


def load_state():
    default_state = {
        "posted_slots": [],
        "used_topics": [],
        "used_headlines": [],
        "used_rss_urls": [],
        "recent_posts": [],
    }
    if not os.path.exists(HISTORY_FILE):
        logger.warning("History file not found at %s; starting empty.", HISTORY_FILE)
        return default_state
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("Top-level JSON value must be an object")
        recent_posts = data.get("recent_posts") if isinstance(data.get("recent_posts"), list) else []
        return {
            "posted_slots": _dedupe_preserve_order(_ensure_list(data.get("posted_slots"))),
            "used_topics": _dedupe_preserve_order(_ensure_list(data.get("used_topics"))),
            "used_headlines": _dedupe_preserve_order(_ensure_list(data.get("used_headlines"))),
            "used_rss_urls": _dedupe_preserve_order(_ensure_list(data.get("used_rss_urls"))),
            "recent_posts": [p for p in recent_posts if isinstance(p, dict)][-25:],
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
    recent_posts = state.get("recent_posts") if isinstance(state.get("recent_posts"), list) else []
    clean_state = {
        "posted_slots": _dedupe_preserve_order(_ensure_list(state.get("posted_slots")))[-100:],
        "used_topics": _dedupe_preserve_order(_ensure_list(state.get("used_topics")))[-160:],
        "used_headlines": _dedupe_preserve_order(_ensure_list(state.get("used_headlines")))[-160:],
        "used_rss_urls": _dedupe_preserve_order(_ensure_list(state.get("used_rss_urls")))[-160:],
        "recent_posts": [p for p in recent_posts if isinstance(p, dict)][-25:],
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


def format_safe_html_post(hook, body_en, body_hi, source, hashtags, slot_type="science_space", cta="", max_len=4000):
    hook_clean = clean_text(hook).replace("\n", " ").strip()
    en_clean = clean_text(body_en)
    hi_clean = clean_text(body_hi)
    cta_clean = clean_text(cta).replace("\n", " ").strip()
    src_clean = clean_text(source)
    fallback_tags = SLOT_FALLBACK_TAGS.get(slot_type, ["DataInsights", "ObserveStatistics"])
    tags = clean_hashtags(hashtags, fallback_tags=fallback_tags)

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
        logger.warning("HTML tag validation failed; falling back to plain text.")
        return strip_html_tags(full)[:max_len], None
    return full, "HTML"


def safe_send_html_message(chat_id, text, parse_mode="HTML"):
    prepared = safe_truncate_html(text, 4000) if parse_mode == "HTML" else clean_text(text)[:4000]
    try:
        return bot.send_message(chat_id, prepared, parse_mode=parse_mode, disable_web_page_preview=True)
    except ApiTelegramException as e:
        logger.error("Telegram send_message failed (code=%s, parse_mode=%s): %s", e.error_code, parse_mode, e.description)
        if parse_mode == "HTML" and e.error_code == 400:
            return bot.send_message(chat_id, strip_html_tags(prepared)[:4000], disable_web_page_preview=True)
        raise


def safe_send_html_photo(chat_id, img_buf, caption, parse_mode="HTML"):
    prepared = safe_truncate_html(caption, 1020) if parse_mode == "HTML" else clean_text(caption)[:1020]
    try:
        img_buf.seek(0)
        return bot.send_photo(chat_id, img_buf, caption=prepared, parse_mode=parse_mode)
    except ApiTelegramException as e:
        logger.error("Telegram send_photo failed (code=%s, parse_mode=%s): %s", e.error_code, parse_mode, e.description)
        if parse_mode == "HTML" and e.error_code == 400:
            img_buf.seek(0)
            return bot.send_photo(chat_id, img_buf, caption=strip_html_tags(prepared)[:1020])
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


def _ascii_safe(text, fallback=""):
    """Keep text crisp and box-free for DejaVu/Liberation Latin fonts in Pillow images."""
    s = str(text or "")
    s = s.replace("—", "-").replace("–", "-").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("₹", "Rs.")
    cleaned = "".join(ch for ch in s if 32 <= ord(ch) <= 126 or ch in ("°", "%", "×", "÷", "±", "•", "₹", "€", "£", "→", "≥", "≤"))
    # Avoid rendering unsupported rupee/arrow glyphs if needed
    cleaned = cleaned.replace("₹", "Rs.").replace("×", "x")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or fallback


def _extract_gemini_text(resp, model_name):
    if resp is None:
        return None, "empty_response"
    prompt_fb = getattr(resp, "prompt_feedback", None)
    if prompt_fb and getattr(prompt_fb, "block_reason", None):
        return None, f"blocked:{prompt_fb.block_reason}"
    candidates = getattr(resp, "candidates", None) or []
    finish_reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    try:
        text = resp.text
    except ValueError as ve:
        logger.warning("Gemini model=%s resp.text ValueError (finish_reason=%s): %s", model_name, finish_reason, ve)
        return None, f"finish_reason:{finish_reason}"
    if text and text.strip():
        return text.strip(), None
    return None, f"empty_or_finish:{finish_reason}"


def ask_gemini(prompt, json_mode=False, temperature=None, use_search=False, max_passes=2):
    """Fast cross-model failover: Pass 1 tries every model once immediately on 503/429 before retrying."""
    global _SEARCH_GROUNDING_AVAILABLE
    want_search = use_search and not json_mode and _SEARCH_GROUNDING_AVAILABLE

    last_err = None
    for pass_num in range(1, max_passes + 1):
        if pass_num > 1:
            logger.info("Gemini Pass %d/%d after brief backoff (2.5s)...", pass_num, max_passes)
            time.sleep(2.5)

        for model_name in MODELS:
            cfg_kwargs = {}
            if json_mode:
                cfg_kwargs["response_mime_type"] = "application/json"
            if temperature is not None:
                cfg_kwargs["temperature"] = temperature
            if want_search:
                cfg_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
            config = types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None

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
                if issue and issue.startswith("blocked:"):
                    last_err = RuntimeError(f"Gemini blocked on {model_name}: {issue}")
                    break
                last_err = RuntimeError(f"Empty output from {model_name}: {issue}")
                logger.warning("Gemini empty output (model=%s, pass=%d, issue=%s) -> switching model", model_name, pass_num, issue)
            except Exception as e:
                last_err = e
                err_str = str(e).upper()
                is_search_err = any(
                    tok in err_str
                    for tok in ("GOOGLE_SEARCH", "GROUNDING", "TOOL", "NOT SUPPORTED", "PERMISSION_DENIED", "FAILED_PRECONDITION")
                )
                is_429 = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "QUOTA" in err_str
                if want_search and (is_search_err or is_429):
                    try:
                        cfg_kwargs.pop("tools", None)
                        retry_cfg = types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None
                        resp = client.models.generate_content(model=model_name, contents=prompt, config=retry_cfg)
                        text, _ = _extract_gemini_text(resp, model_name)
                        if text:
                            _SEARCH_GROUNDING_AVAILABLE = False
                            want_search = False
                            logger.warning(
                                "Google Search Grounding unavailable/quota-exhausted on this API key tier; using RSS live feeds instead: %s",
                                e,
                            )
                            return text
                    except Exception as retry_e:
                        last_err = retry_e
                        logger.warning("Retry without search failed (model=%s): %s", model_name, retry_e)
                    if is_search_err:
                        _SEARCH_GROUNDING_AVAILABLE = False
                        want_search = False
                    continue
                logger.warning(
                    "Gemini failed (model=%s, pass=%d/%d, search=%s) -> failing over immediately: %s",
                    model_name, pass_num, max_passes, want_search, e,
                )
    raise RuntimeError(f"Gemini failed across models {MODELS}: {last_err}")


def fetch_rss_items(category, state, limit=7):
    candidates = []
    feeds = list(SOURCE_FEEDS.get(category, []))
    random.shuffle(feeds)
    used_urls = {u.strip().lower() for u in state.get("used_rss_urls", [])}

    for source_name, url in feeds:
        try:
            resp = requests.get(
                url,
                timeout=12,
                headers={"User-Agent": "ObserveStatisticsBot/2.5 (+https://t.me/ObserveStatistics)"},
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
                candidates.append(f"- [{source_name}] {title}\n  Summary: {summary}\n  URL: {link}")
                if len(candidates) >= limit * 2:
                    break
        except Exception as e:
            logger.warning("RSS fetch failed for %s (%s): %s", source_name, url, e)
            continue

    random.shuffle(candidates)
    return "\n".join(candidates[:limit])


def fetch_live_research_brief(topic_area, state):
    """Step-0 live research using Google Search Grounding (auto-falls back to free RSS if unavailable)."""
    today_str = datetime.now(IST).strftime("%d %B %Y")
    avoid = build_avoid_summary(state, limit=20)
    if _SEARCH_GROUNDING_AVAILABLE:
        prompt = (
            f"Today is {today_str}. Find 1 genuinely fascinating, verified, trending statistic, discovery, or major current event "
            f"relevant to India or the world in: {topic_area}. "
            f"Avoid these already-covered topics: [{avoid}]. "
            f"Return a tight factual brief (5-7 lines) with exact numbers, date, and credible source name."
        )
        try:
            brief = ask_gemini(prompt, temperature=0.5, use_search=True, max_passes=1)
            if brief:
                logger.info("Live Google Search brief collected (%d chars).", len(brief))
                return brief
        except Exception as e:
            logger.warning("Live Google Search brief failed, falling back to RSS: %s", e)
    return ""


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


def _base_card(W=1080, H=680, badge_text="OBSERVE STATISTICS", accent="#38BDF8"):
    img = Image.new("RGB", (W, H), "#070B14")
    draw = ImageDraw.Draw(img)
    for x in range(0, W, 60):
        draw.line([(x, 0), (x, H)], fill="#0F172A", width=1)
    for y in range(0, H, 60):
        draw.line([(0, y), (W, y)], fill="#0F172A", width=1)

    draw.rounded_rectangle([32, 28, W - 32, H - 28], radius=26, fill="#0B1120", outline="#1E293B", width=2)
    # Top accent stripe
    draw.rounded_rectangle([72, 28, 280, 35], radius=4, fill=accent)

    f_badge = load_font(19, bold=True)
    badge = _ascii_safe(badge_text, "OBSERVE STATISTICS")
    bbox = draw.textbbox((0, 0), badge, font=f_badge)
    bw = bbox[2] - bbox[0] + 36
    draw.rounded_rectangle([72, 58, 72 + bw, 98], radius=12, fill="#111C33", outline=accent, width=2)
    draw.text((90, 67), badge, fill=accent, font=f_badge)
    return img, draw


def _card_footer(draw, W, H, source_text, accent="#38BDF8"):
    f_foot = load_font(19, bold=False)
    f_brand = load_font(20, bold=True)
    draw.line([(72, H - 96), (W - 72, H - 96)], fill="#1E293B", width=2)
    src = _ascii_safe(source_text, "Verified Data")[:52]
    draw.text((72, H - 72), f"Source: {src}", fill="#94A3B8", font=f_foot)
    draw.text((W - 72, H - 72), "@ObserveStatistics", fill=accent, font=f_brand, anchor="ra")


def create_comparison_card(headline, item1, val1_str, num1, item2, val2_str, num2, source_text, subtitle=""):
    W, H = 1080, 680
    img, draw = _base_card(W, H, "DATA COMPARISON  |  A vs B", "#38BDF8")

    f_head = load_font(36, bold=True)
    f_sub = load_font(21, bold=False)
    f_label = load_font(26, bold=True)
    f_val = load_font(32, bold=True)

    title_lines = textwrap.wrap(_ascii_safe(headline), width=38)[:2]
    y = 122
    for line in title_lines:
        draw.text((72, y), line, fill="#F8FAFC", font=f_head)
        y += 44
    if subtitle:
        draw.text((72, y + 4), _ascii_safe(subtitle)[:72], fill="#94A3B8", font=f_sub)
        y += 34

    n1 = max(abs(safe_float(num1)), 0.0)
    n2 = max(abs(safe_float(num2)), 0.0)
    max_val = max(n1, n2, 1.0)
    bar_max_w = W - 144
    w1 = max(int((n1 / max_val) * bar_max_w), 48)
    w2 = max(int((n2 / max_val) * bar_max_w), 48)

    bar1_y = max(y + 38, 255)
    draw.text((72, bar1_y), _ascii_safe(item1)[:34], fill="#E2E8F0", font=f_label)
    draw.text((W - 72, bar1_y - 4), _ascii_safe(val1_str)[:20], fill="#38BDF8", font=f_val, anchor="ra")
    draw.rounded_rectangle([72, bar1_y + 44, 72 + bar_max_w, bar1_y + 104], radius=16, fill="#111827")
    draw.rounded_rectangle([72, bar1_y + 44, 72 + w1, bar1_y + 104], radius=16, fill="#0EA5E9")

    bar2_y = bar1_y + 148
    draw.text((72, bar2_y), _ascii_safe(item2)[:34], fill="#E2E8F0", font=f_label)
    draw.text((W - 72, bar2_y - 4), _ascii_safe(val2_str)[:20], fill="#F59E0B", font=f_val, anchor="ra")
    draw.rounded_rectangle([72, bar2_y + 44, 72 + bar_max_w, bar2_y + 104], radius=16, fill="#111827")
    draw.rounded_rectangle([72, bar2_y + 44, 72 + w2, bar2_y + 104], radius=16, fill="#F59E0B")

    _card_footer(draw, W, H, source_text, "#38BDF8")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def create_ranking_card(headline, items, source_text, subtitle=""):
    """Top-5 horizontal leaderboard infographic card."""
    W, H = 1080, 760
    img, draw = _base_card(W, H, "TOP 5 RANKING  |  LEADERBOARD", "#A78BFA")

    f_head = load_font(35, bold=True)
    f_sub = load_font(20, bold=False)
    f_rank = load_font(22, bold=True)
    f_label = load_font(23, bold=True)
    f_val = load_font(23, bold=True)

    title_lines = textwrap.wrap(_ascii_safe(headline), width=40)[:2]
    y = 118
    for line in title_lines:
        draw.text((72, y), line, fill="#F8FAFC", font=f_head)
        y += 42
    if subtitle:
        draw.text((72, y + 2), _ascii_safe(subtitle)[:76], fill="#94A3B8", font=f_sub)
        y += 30

    clean_items = items[:5]
    max_val = max((abs(safe_float(it.get("num", 1))) for it in clean_items), default=1.0)
    if max_val <= 0:
        max_val = 1.0

    colors = ["#38BDF8", "#818CF8", "#A78BFA", "#34D399", "#F59E0B"]
    row_y = max(y + 24, 224)
    bar_x = 136
    bar_max_w = W - bar_x - 245

    for idx, it in enumerate(clean_items):
        lbl = _ascii_safe(it.get("label", f"Item {idx + 1}"))[:28]
        val_str = _ascii_safe(it.get("val_str", str(it.get("num", ""))))[:16]
        num = abs(safe_float(it.get("num", 0)))
        col = colors[idx % len(colors)]

        # Rank pill
        draw.rounded_rectangle([72, row_y + 10, 118, row_y + 56], radius=12, fill="#1E293B")
        draw.text((95, row_y + 21), f"{idx + 1}", fill=col, font=f_rank, anchor="ma")

        draw.text((bar_x, row_y + 2), lbl, fill="#E2E8F0", font=f_label)
        draw.text((W - 72, row_y + 2), val_str, fill=col, font=f_val, anchor="ra")

        bw = max(int((num / max_val) * bar_max_w), 28)
        draw.rounded_rectangle([bar_x, row_y + 38, bar_x + bar_max_w, row_y + 62], radius=10, fill="#111827")
        draw.rounded_rectangle([bar_x, row_y + 38, bar_x + bw, row_y + 62], radius=10, fill=col)

        row_y += 88

    _card_footer(draw, W, H, source_text, "#A78BFA")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def create_spotlight_card(headline, hero_stat, hero_unit, context_line, source_text):
    """Single Mind-Blowing Stat / Hero Number Spotlight Card."""
    W, H = 1080, 680
    img, draw = _base_card(W, H, "MIND-BLOWING STAT  |  SPOTLIGHT", "#F59E0B")

    f_head = load_font(33, bold=True)
    f_hero = load_font(96, bold=True)
    f_unit = load_font(30, bold=True)
    f_ctx = load_font(24, bold=False)

    title_lines = textwrap.wrap(_ascii_safe(headline), width=42)[:2]
    y = 126
    for line in title_lines:
        draw.text((72, y), line, fill="#E2E8F0", font=f_head)
        y += 42

    # Central hero stat panel
    panel_top = max(y + 24, 224)
    panel_bot = panel_top + 215
    draw.rounded_rectangle([72, panel_top, W - 72, panel_bot], radius=24, fill="#111827", outline="#334155", width=2)
    draw.rounded_rectangle([72, panel_top, 86, panel_bot], radius=6, fill="#F59E0B")

    hero_txt = _ascii_safe(hero_stat)[:14]
    if len(hero_txt) > 9:
        f_hero = load_font(74, bold=True)
    draw.text((W // 2, panel_top + 38), hero_txt, fill="#FBBF24", font=f_hero, anchor="ma")
    draw.text((W // 2, panel_bot - 58), _ascii_safe(hero_unit)[:40], fill="#38BDF8", font=f_unit, anchor="ma")

    # Context takeaway below panel
    ctx_lines = textwrap.wrap(_ascii_safe(context_line), width=56)[:2]
    cy = panel_bot + 30
    for line in ctx_lines:
        draw.text((W // 2, cy), line, fill="#CBD5E1", font=f_ctx, anchor="ma")
        cy += 32

    _card_footer(draw, W, H, source_text, "#F59E0B")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def create_india_vs_world_card(headline, india_label, india_val, world_label, world_val, ratio_badge, context_line, source_text):
    """Quirky split-panel India vs World visual stat card."""
    W, H = 1080, 700
    img, draw = _base_card(W, H, "INDIA vs WORLD  |  DATA SNAPSHOT", "#10B981")

    f_head = load_font(35, bold=True)
    f_side = load_font(22, bold=True)
    f_big = load_font(56, bold=True)
    f_lbl = load_font(21, bold=False)
    f_badge = load_font(22, bold=True)
    f_ctx = load_font(22, bold=False)

    title_lines = textwrap.wrap(_ascii_safe(headline), width=40)[:2]
    y = 122
    for line in title_lines:
        draw.text((72, y), line, fill="#F8FAFC", font=f_head)
        y += 42

    box_top = max(y + 28, 224)
    box_bot = box_top + 235
    mid = W // 2

    # Left panel: INDIA
    draw.rounded_rectangle([72, box_top, mid - 22, box_bot], radius=22, fill="#111C2D", outline="#F97316", width=3)
    draw.text(((72 + mid - 22) // 2, box_top + 26), "INDIA", fill="#FB923C", font=f_side, anchor="ma")
    iv = _ascii_safe(india_val)[:12]
    draw.text(((72 + mid - 22) // 2, box_top + 78), iv, fill="#F8FAFC", font=f_big if len(iv) <= 8 else load_font(42, bold=True), anchor="ma")
    for idx, line in enumerate(textwrap.wrap(_ascii_safe(india_label), width=24)[:2]):
        draw.text(((72 + mid - 22) // 2, box_top + 162 + idx * 26), line, fill="#CBD5E1", font=f_lbl, anchor="ma")

    # Right panel: WORLD
    draw.rounded_rectangle([mid + 22, box_top, W - 72, box_bot], radius=22, fill="#111C2D", outline="#38BDF8", width=3)
    draw.text(((mid + 22 + W - 72) // 2, box_top + 26), "WORLD", fill="#38BDF8", font=f_side, anchor="ma")
    wv = _ascii_safe(world_val)[:12]
    draw.text(((mid + 22 + W - 72) // 2, box_top + 78), wv, fill="#F8FAFC", font=f_big if len(wv) <= 8 else load_font(42, bold=True), anchor="ma")
    for idx, line in enumerate(textwrap.wrap(_ascii_safe(world_label), width=24)[:2]):
        draw.text(((mid + 22 + W - 72) // 2, box_top + 162 + idx * 26), line, fill="#CBD5E1", font=f_lbl, anchor="ma")

    # Center ratio pill
    r_txt = _ascii_safe(ratio_badge, "VS")[:18]
    rb = draw.textbbox((0, 0), r_txt, font=f_badge)
    rw = max(rb[2] - rb[0] + 34, 96)
    draw.rounded_rectangle([mid - rw // 2, (box_top + box_bot) // 2 - 24, mid + rw // 2, (box_top + box_bot) // 2 + 24], radius=20, fill="#10B981")
    draw.text((mid, (box_top + box_bot) // 2 - 12), r_txt, fill="#052E16", font=f_badge, anchor="ma")

    # Context line
    cy = box_bot + 30
    for line in textwrap.wrap(_ascii_safe(context_line), width=60)[:2]:
        draw.text((mid, cy), line, fill="#CBD5E1", font=f_ctx, anchor="ma")
        cy += 30

    _card_footer(draw, W, H, source_text, "#10B981")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def editor_review_post(draft, slot_type):
    """Step-2 Chief Editor filter: hook-driven Hindi+English mix, relatable insight, CTA, 2-3 hashtags."""
    editor_prompt = (
        f"You are the strict Chief Editor of '@ObserveStatistics' (India + Global viral data, science & curiosity channel).\n"
        f"Review this draft JSON for slot '{slot_type}':\n"
        f"{json.dumps(draft, ensure_ascii=False)}\n\n"
        f"EVALUATION CRITERIA:\n"
        f"1. HOOK-DRIVEN OPENING: `hook` (<=150 chars) must spark instant curiosity in a natural Hindi+English mix or crisp English with 1-2 tasteful emojis. Reject/rewrite generic openings ('Did you know', 'Today we learn').\n"
        f"2. RELATABLE PERSPECTIVE ('Iska matlab kya hai'): Don't just dump numbers — make sure `body_en` and `body_hi` explain what the stat actually means in everyday life for Indian & global readers!\n"
        f"3. ACCURACY & SOURCE: Every stat/claim must be factually sound and attributed to a credible source (World Bank, ITU, NASA, ISRO, WHO, RBI, UN, Our World in Data, etc.).\n"
        f"4. ENGAGING QUESTION / CTA: Include a short, natural `cta` question inviting comments (<=95 chars, e.g. 'Aapke hisaab se agle 5 saal mein India kahan hoga?').\n"
        f"5. FLEXIBLE LENGTH: Punchy & tight for quick stats, deeper only when the topic earns it. Zero filler.\n"
        f"6. HASHTAGS: Strictly 2-3 relevant, topic-specific hashtags (NO #facts #viral #trending #knowledge spam).\n\n"
        f"If the topic is boring, vague, cliché, or unverified, return:\n"
        f'{{"approved": false, "reason": "short reason"}}\n'
        f"Otherwise sharpen and return:\n"
        f'{{"approved": true, "reason": "brief note", "topic_key": "...", "hook": "...", "body_en": "...", "body_hi": "...", "cta": "...", "source": "...", "hashtags": ["#Tag1", "#Tag2"], "rss_url": "..."}}'
    )
    try:
        raw = ask_gemini(editor_prompt, json_mode=True, temperature=0.4)
        reviewed = parse_json_safe(raw)
        if reviewed.get("approved") is False:
            return False, None, str(reviewed.get("reason", "weak draft"))
        merged = dict(draft)
        for k in ("topic_key", "hook", "body_en", "body_hi", "cta", "source", "hashtags", "rss_url"):
            if reviewed.get(k):
                merged[k] = reviewed[k]
        return True, merged, str(reviewed.get("reason", "approved"))
    except Exception as e:
        logger.warning("2-step editor check failed (using Step-1 draft): %s", e)
        return True, draft, "editor_skipped_on_error"


def _post_image_card_with_editor(state, mode, slot_time, build_prompt_fn, render_fn):
    rejected = []
    for attempt in range(1, MAX_GEN_ATTEMPTS + 1):
        avoid = build_avoid_summary(state, extra_rejected=rejected)
        prompt = build_prompt_fn(avoid)
        raw = ask_gemini(prompt, json_mode=True, temperature=0.9)
        data = parse_json_safe(raw)

        topic_key = str(data.get("topic_key") or data.get("headline") or "").strip()
        headline = str(data.get("headline") or "").strip()
        is_dup, reason = is_duplicate_topic(state, topic_key, headline=headline)
        if is_dup:
            logger.warning("%s attempt %d rejected as duplicate (%s).", mode, attempt, reason)
            rejected.append(f"{topic_key} ({headline})")
            continue

        draft_for_editor = {
            "topic_key": topic_key,
            "hook": data.get("hook") or headline,
            "body_en": data.get("caption_en", ""),
            "body_hi": data.get("caption_hi", ""),
            "cta": data.get("cta", ""),
            "source": data.get("source", ""),
            "hashtags": data.get("hashtags", []),
            "rss_url": "",
        }
        approved, edited, ed_reason = editor_review_post(draft_for_editor, mode)
        if not approved:
            logger.warning("%s attempt %d rejected by editor (%s).", mode, attempt, ed_reason)
            rejected.append(f"{topic_key} ({headline})")
            continue

        final_key = edited.get("topic_key") or topic_key
        final_src = edited.get("source") or data.get("source", "")
        final_cta = edited.get("cta") or data.get("cta", "")

        caption, parse_mode = format_safe_html_post(
            edited.get("hook") or headline,
            edited.get("body_en") or data.get("caption_en", ""),
            edited.get("body_hi") or data.get("caption_hi", ""),
            final_src,
            edited.get("hashtags") or data.get("hashtags", []),
            slot_type=mode,
            cta=final_cta,
            max_len=1010,
        )

        # Safe render with graceful fallback to clean text post (never sends traceback to Telegram)
        img_buf = None
        rendered_kind = mode
        try:
            res = render_fn(data, edited)
            if isinstance(res, tuple):
                img_buf, rendered_kind = res
            else:
                img_buf = res
        except Exception as render_err:
            logger.exception("Image render failed for %s (%s); falling back to clean text post.", mode, render_err)

        if img_buf is not None:
            try:
                safe_send_html_photo(CHANNEL_ID, img_buf, caption, parse_mode=parse_mode)
                record_used_topic(state, final_key, headline=headline, fmt=f"{mode}:{rendered_kind}", source=final_src, slot_time=slot_time)
                logger.info("Posted %s (%s): key=%s headline=%s", mode, rendered_kind, final_key, headline)
                return
            except Exception as send_err:
                logger.exception("Photo send failed for %s (%s); falling back to text post.", mode, send_err)

        # Text-post fallback if image render or upload fails
        fallback_text, fb_mode = format_safe_html_post(
            edited.get("hook") or headline,
            edited.get("body_en") or data.get("caption_en", ""),
            edited.get("body_hi") or data.get("caption_hi", ""),
            final_src,
            edited.get("hashtags") or data.get("hashtags", []),
            slot_type=mode,
            cta=final_cta,
            max_len=4000,
        )
        safe_send_html_message(CHANNEL_ID, fallback_text, parse_mode=fb_mode)
        record_used_topic(state, final_key, headline=headline, fmt=f"{mode}:text_fallback", source=final_src, slot_time=slot_time)
        logger.info("Posted text fallback for %s: key=%s", mode, final_key)
        return

    raise RuntimeError(f"Failed to generate a fresh {mode} after {MAX_GEN_ATTEMPTS} attempts.")


def post_adaptive_chart(state, mode="adaptive_chart", slot_time=""):
    """Choose the best visual chart type (donut, horizontal_bar, line_area, timeline) for the topic & data."""
    preferred_type, theme = random.choice(ADAPTIVE_CHART_THEMES)
    def make_prompt(avoid):
        return (
            f"Create 1 verified, mobile-friendly infographic chart post for '@ObserveStatistics'.\n"
            f"Preferred visual type: '{preferred_type}' (choose another ONLY if data genuinely fits it better: "
            f"'donut' for % split, 'horizontal_bar' for category comparison, 'line_area' for trend over time, 'timeline' for milestones).\n"
            f"Theme idea: {theme}\n"
            f"STRICTLY AVOID: [{avoid}].\n\n"
            f"RULES:\n"
            f"- Image fields MUST be crisp, concise English only (no Devanagari inside image JSON fields).\n"
            f"- For 'donut' or 'horizontal_bar': provide `items`: 3-6 entries of {{\"label\": \"...\", \"val_str\": \"...\", \"num\": 45}} (same unit; positive for donut).\n"
            f"- For 'line_area': provide `points`: 5-9 entries of {{\"label\": \"2018\", \"num\": 12.5, \"val_str\": \"12.5%\"}}, plus optional `unit_suffix`.\n"
            f"- For 'timeline': provide `events`: 4-5 entries of {{\"year\": \"2014\", \"label\": \"Short milestone\", \"detail\": \"1 short context line\"}}.\n"
            f"- Caption: Hook-driven Hindi+English mix opening (`hook`), relatable 'what this means' framing (`caption_en` & `caption_hi`), short engaging question (`cta`), and 2-3 specific `hashtags`.\n"
            f"Return ONLY JSON: "
            f'{{"topic_key": "snake_case_id", "visual_type": "{preferred_type}", "headline": "Clear English title <=48 chars", '
            f'"subtitle": "unit/year context <=65 chars", "items": [], "points": [], "events": [], "unit_suffix": "", '
            f'"center_label": "", "center_sub": "", "source": "World Bank / ITU / NASA / ISRO / Our World in Data", '
            f'"hook": "curiosity hook (Hindi+English mix + 1-2 emojis) <=125 chars", '
            f'"caption_en": "1-2 punchy sentences explaining what the data means", '
            f'"caption_hi": "1-2 relatable Hindi (Devanagari) sentences", '
            f'"cta": "short engaging question <=90 chars", "hashtags": ["#Tag1", "#Tag2"]}}'
        )
    def render(data, edited):
        spec = dict(data)
        spec["source"] = edited.get("source") or data.get("source", "Verified Data")
        return visuals.render_adaptive_visual(spec)
    _post_image_card_with_editor(state, mode, slot_time, make_prompt, render)


def post_comparison_card(state, mode="comparison_card", slot_time=""):
    theme = random.choice(COMPARISON_THEMES)
    def make_prompt(avoid):
        return (
            f"Create 1 viral side-by-side 'VS' comparison card for '@ObserveStatistics' ({mode}).\n"
            f"Theme: {theme}\n"
            f"STRICTLY AVOID Jupiter vs Earth and: [{avoid}].\n"
            f"Ensure `num1` and `num2` are accurate numeric values in the SAME unit. "
            f"Image text (`headline`, `item1`, `item2`, `val1_str`, `val2_str`, `subtitle`) MUST be crisp English only.\n"
            f"Return ONLY JSON: "
            f'{{"topic_key": "snake_case_id", "hook": "curiosity hook (Hindi+English mix + emoji) <=120 chars", "headline": "English title <=46 chars", '
            f'"subtitle": "short context <=65 chars", "item1": "label 1", "val1_str": "formatted 1", "num1": 100, '
            f'"item2": "label 2", "val2_str": "formatted 2", "num2": 45, "ratio_badge": "e.g. 2.2x", "context_line": "what it means <=90 chars", '
            f'"source": "credible source", "caption_en": "1-2 punchy sentences explaining why this matters", '
            f'"caption_hi": "1-2 natural Hindi sentences", "cta": "short question <=90 chars", "hashtags": ["#Tag1", "#Tag2"]}}'
        )
    def render(data, edited):
        return visuals.render_vs_card(
            str(data["headline"]),
            str(data["item1"]), str(data["val1_str"]), data.get("subtitle", ""),
            str(data["item2"]), str(data["val2_str"]), "",
            str(edited.get("source") or data["source"]),
            ratio_badge=str(data.get("ratio_badge") or "VS"),
            context_line=str(data.get("context_line", "")),
        ), "vs_card"
    _post_image_card_with_editor(state, mode, slot_time, make_prompt, render)


def post_ranking_card(state, mode="ranking_card", slot_time=""):
    theme = random.choice(RANKING_THEMES)
    def make_prompt(avoid):
        return (
            f"Create 1 fascinating, 100% factually verified TOP 5 ranking bar chart card for '@ObserveStatistics'.\n"
            f"Theme: {theme}\n"
            f"STRICTLY AVOID: [{avoid}].\n"
            f"All 5 items must be in the SAME unit and sorted highest-to-lowest (`num`). Image labels/headline MUST be crisp English only.\n"
            f"Return ONLY JSON: "
            f'{{"topic_key": "snake_case_id", "hook": "curiosity hook (Hindi+English mix + emoji) <=120 chars", "headline": "Top 5 English title <=46 chars", '
            f'"subtitle": "unit/year context <=65 chars", '
            f'"items": [{{"label": "Name", "val_str": "formatted", "num": 100}}, ... 5 items ...], '
            f'"source": "credible source", "caption_en": "1-2 punchy sentences explaining the takeaway", '
            f'"caption_hi": "1-2 natural Hindi sentences", "cta": "short question <=90 chars", "hashtags": ["#Tag1", "#Tag2"]}}'
        )
    def render(data, edited):
        items = data.get("items") or []
        if len(items) < 2:
            raise ValueError("Ranking card requires at least 2 items")
        return visuals.render_ranking_card(
            str(data["headline"]), items, str(edited.get("source") or data["source"]), str(data.get("subtitle", ""))
        ), "ranking"
    _post_image_card_with_editor(state, mode, slot_time, make_prompt, render)


def post_spotlight_card(state, mode="spotlight_card", slot_time=""):
    theme = random.choice(SPOTLIGHT_THEMES)
    def make_prompt(avoid):
        return (
            f"Create 1 bold SINGLE BIG STAT spotlight card for '@ObserveStatistics'.\n"
            f"Theme: {theme}\n"
            f"STRICTLY AVOID: [{avoid}].\n"
            f"Pick ONE jaw-dropping, verified number (`hero_stat`, short like '14.6 Bn' or '99.8%' or '4.2 sec') with a clear unit (`hero_unit`). "
            f"Image fields MUST be English only.\n"
            f"Return ONLY JSON: "
            f'{{"topic_key": "snake_case_id", "hook": "curiosity hook (Hindi+English mix + emoji) <=120 chars", "headline": "Clear English title <=48 chars", '
            f'"hero_stat": "BIG NUMBER <=12 chars", "hero_unit": "what it measures <=36 chars", '
            f'"context_line": "1 crisp relatable takeaway <=95 chars", "source": "credible source", '
            f'"caption_en": "1-2 punchy sentences explaining what this means", '
            f'"caption_hi": "1-2 natural Hindi sentences", "cta": "short question <=90 chars", "hashtags": ["#Tag1", "#Tag2"]}}'
        )
    def render(data, edited):
        return visuals.render_spotlight_card(
            str(data["headline"]), str(data["hero_stat"]), str(data["hero_unit"]),
            str(data.get("context_line", "")), str(edited.get("source") or data["source"]),
        ), "spotlight"
    _post_image_card_with_editor(state, mode, slot_time, make_prompt, render)


def post_india_vs_world_card(state, mode="india_vs_world_card", slot_time=""):
    theme = random.choice(INDIA_WORLD_THEMES)
    def make_prompt(avoid):
        return (
            f"Create 1 viral, verified 'INDIA vs WORLD' side-by-side VS stat card for '@ObserveStatistics'.\n"
            f"Theme: {theme}\n"
            f"STRICTLY AVOID: [{avoid}].\n"
            f"Image fields MUST be crisp English only. Give a punchy ratio/share badge (`ratio_badge`, e.g. '49% Share' or '12x Faster').\n"
            f"Return ONLY JSON: "
            f'{{"topic_key": "snake_case_id", "hook": "curiosity hook (Hindi+English mix + emoji) <=120 chars", "headline": "English title <=46 chars", '
            f'"india_val": "short stat", "india_label": "what it is <=35 chars", '
            f'"world_val": "short stat", "world_label": "what it is <=35 chars", '
            f'"ratio_badge": "short badge <=14 chars", "context_line": "1 relatable insight <=95 chars", '
            f'"source": "credible source", "caption_en": "1-2 punchy sentences explaining what this means", '
            f'"caption_hi": "1-2 natural Hindi sentences", "cta": "short question <=90 chars", "hashtags": ["#Tag1", "#Tag2"]}}'
        )
    def render(data, edited):
        return visuals.render_vs_card(
            str(data["headline"]),
            "INDIA", str(data["india_val"]), str(data["india_label"]),
            "WORLD", str(data["world_val"]), str(data["world_label"]),
            str(edited.get("source") or data["source"]),
            ratio_badge=str(data.get("ratio_badge", "VS")),
            context_line=str(data.get("context_line", "")),
            badge="INDIA vs WORLD  |  DATA SNAPSHOT",
        ), "vs_card"
    _post_image_card_with_editor(state, mode, slot_time, make_prompt, render)


_SUPERSCRIPT_MAP = str.maketrans("0123456789n+-", "⁰¹²³⁴⁵⁶⁷⁸⁹ⁿ⁺⁻")


def _clean_truncate(text, limit):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[: max(limit - 1, 0)].rsplit(" ", 1)[0].strip()
    if not cut:
        cut = text[: max(limit - 1, 0)].strip()
    return cut.rstrip(",;:-/") + "…"


def sanitize_quiz_text(text):
    """Remove raw LaTeX/math markup and collapse duplicate parenthetical terms."""
    s = str(text or "").strip()
    s = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"\1/\2", s)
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
    s = re.sub(r"\$([^$]+)\$", r"\1", s)
    s = s.replace("$", "")
    s = re.sub(
        r"\^\{?([0-9n+\-]{1,4})\}?",
        lambda m: m.group(1).translate(_SUPERSCRIPT_MAP),
        s,
    )
    s = re.sub(r"\\[a-zA-Z]+", "", s)
    s = s.replace("{", "").replace("}", "").replace("\\", "")
    s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)

    def _dedupe_paren(match):
        inner = match.group(1).strip()
        before = s[: match.start()].rstrip()
        if before.lower().endswith(inner.lower()):
            return ""
        return match.group(0)

    for _ in range(3):
        updated = re.sub(r"\s*\(([^()]{2,60})\)", _dedupe_paren, s)
        if updated == s:
            break
        s = updated
    return re.sub(r"\s+", " ", s).strip()


def post_poll_quiz(state, mode="poll_quiz", slot_time=""):
    rejected = []
    quiz_style = random.choice(["hi_with_en_terms", "bilingual_mix", "en_with_hi_hint"])
    if quiz_style == "hi_with_en_terms":
        lang_instruction = (
            "Write `question` in simple, easy Hindi (Devanagari) with key technical words in English brackets ONLY ONCE "
            "(e.g., 'ध्वनि की गति (Speed of Sound)' — NEVER repeat identical words like 'expected value (expected value)'). "
            "Write `options` concisely in Hindi with English technical terms where helpful."
        )
    elif quiz_style == "en_with_hi_hint":
        lang_instruction = (
            "Write `question` in crisp English + concise easy Hindi after ' / '. "
            "Keep options concise and never repeat identical words inside brackets."
        )
    else:
        lang_instruction = (
            "Write `question` as a tight bilingual English + easy Hindi (Devanagari) question separated by ' / '. "
            "Never repeat identical words in brackets (NO 'term (term)'). "
            "Options should be concise and easy to read."
        )

    for attempt in range(1, MAX_GEN_ATTEMPTS + 1):
        avoid = build_avoid_summary(state, extra_rejected=rejected)
        theme = random.choice(QUIZ_THEMES)
        prompt = (
            f"Create 1 genuinely intriguing, 100% factually verified {mode} quiz on: {theme}.\n"
            f"{lang_instruction}\n"
            f"STRICT FORMATTING RULES:\n"
            f"- NO LaTeX or math markup whatsoever (STRICTLY NO $, ^, \\frac, \\times, {{}}, or raw formulas like $2^n$). "
            f"Write math in plain readable words or Unicode (e.g., '2 ki power n' or '2ⁿ').\n"
            f"- NO duplicated terms in brackets like 'expected value (expected value)'.\n"
            f"- `question` MUST be complete and <=240 chars total (never exceed 280).\n"
            f"- Each option MUST be distinct, plausible, and <=85 chars total.\n"
            f"- `explanation` <=185 chars with clear fact + source.\n"
            f"- Avoid clichés ('closest planet to Sun', 'Red Planet').\n"
            f"- STRICTLY AVOID: [{avoid}].\n"
            f"Return ONLY JSON: "
            f'{{"topic_key": "snake_case_id", "question": "...", "options": ["opt1", "opt2", "opt3", "opt4"], "correct": 0, "explanation": "..."}}'
        )
        raw = ask_gemini(prompt, json_mode=True, temperature=0.92)
        data = parse_json_safe(raw)

        topic_key = str(data.get("topic_key") or data.get("question") or "").strip()
        q = sanitize_quiz_text(data.get("question", ""))
        if not q or len(q) > 295:
            logger.warning("Quiz attempt %d skipped (question empty or too long: %d chars).", attempt, len(q))
            rejected.append(f"{topic_key} (too long)")
            continue

        is_dup, reason = is_duplicate_topic(state, topic_key, headline=q)
        if is_dup:
            logger.warning("Quiz attempt %d rejected as duplicate (%s).", attempt, reason)
            rejected.append(f"{topic_key} ({q[:80]})")
            continue

        raw_opts = [sanitize_quiz_text(o) for o in data.get("options", []) if sanitize_quiz_text(o)]
        raw_opts = [_clean_truncate(o, 95) for o in raw_opts]
        if len(raw_opts) < 2:
            logger.warning("Quiz attempt %d returned incomplete options.", attempt)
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
        if correct_text.lower() not in {o.lower() for o in opts}:
            opts[-1] = correct_text

        # Shuffle options randomly so the right answer doesn't cluster at index 0/1
        random.shuffle(opts)
        corr = next((idx for idx, o in enumerate(opts) if o.lower() == correct_text.lower()), 0)

        exp = _clean_truncate(sanitize_quiz_text(data.get("explanation", "")), 195)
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

        record_used_topic(state, topic_key, headline=_clean_truncate(q, 190), fmt=f"{mode}:{quiz_style}", slot_time=slot_time)
        logger.info("Posted bilingual quiz (%s, correct_idx=%d): key=%s", quiz_style, corr, topic_key)
        return

    raise RuntimeError(f"Failed to generate a fresh {mode} after {MAX_GEN_ATTEMPTS} attempts.")


def post_text_slot(state, slot_type, slot_time=""):
    rss_context = ""
    live_brief = ""
    today_str = datetime.now(IST).strftime("%d %B %Y")

    if slot_type == "live_trend":
        live_brief = fetch_live_research_brief("current trending India or global science, tech, economy, space, or data news", state)
        rss_context = fetch_rss_items("live", state, limit=8)
    elif slot_type in ("science_space", "science_fact", "space_update", "tech_ai_news", "world_data", "daily_digest"):
        cat = (
            "space" if slot_type == "space_update"
            else ("tech" if slot_type == "tech_ai_news"
            else ("world" if slot_type in ("world_data", "daily_digest")
            else random.choice(["science", "space", "tech"])))
        )
        rss_context = fetch_rss_items(cat, state, limit=7)

    style_guidance = {
        "live_trend": "Focus on a CURRENT, timely India or Global development from today's/recent live sources below.",
        "atrangi_stat": f"Focus on a wild, quirky, X/Twitter-viral style unexpected statistic. Angle: {random.choice(ATRANGI_THEMES)}",
        "engagement_post": "Write a relatable India + Global perspective, myth-bust, or 'guess-first' question post that sparks comments & shares.",
        "science_space": "Share a jaw-dropping science, space, or tech breakthrough/fact framed cleanly for curious readers.",
    }.get(slot_type, f"Create a standout post for slot '{slot_type}' tailored for Indian and global curious readers.")

    rejected = []
    for attempt in range(1, MAX_GEN_ATTEMPTS + 1):
        avoid = build_avoid_summary(state, extra_rejected=rejected)
        context_parts = []
        if live_brief:
            context_parts.append(f"LIVE GOOGLE SEARCH BRIEF ({today_str}):\n{live_brief}")
        if rss_context:
            context_parts.append(f"FRESH LIVE RSS CANDIDATES (pick the most fascinating ONE and put its exact URL in `rss_url`):\n{rss_context}")
        context_block = "\n\n".join(context_parts) if context_parts else "No external feed needed — pick a fresh verified evergreen insight."

        prompt = (
            f"Today is {today_str}. You are the lead writer of '@ObserveStatistics' (India + Global viral stats, science & curiosity channel).\n"
            f"Slot: '{slot_type}'. {style_guidance}\n\n"
            f"{context_block}\n\n"
            f"STRICTLY AVOID ALL of these previously posted topics/headlines:\n[{avoid}]\n\n"
            f"CREATIVE & EDITORIAL RULES:\n"
            f"1. HOOK-DRIVEN OPENING: First line (`hook`, <=150 chars) in a natural Hindi+English mix (or sharp English) with 1-2 tasteful emojis — surprising contrast, atrangi stat, or guess-first question. NO flat 'Did you know' openings.\n"
            f"2. RELATABLE PERSPECTIVE ('Iska matlab kya hai'): Don't just dump raw numbers — explain clearly what the stat means in everyday life for Indian & global readers!\n"
            f"3. CREDIBLE SOURCE: Always cite a credible source in `source` (World Bank, ITU, NASA, ISRO, WHO, RBI, UN, Our World in Data, Phys.org, ScienceDaily, etc.).\n"
            f"4. QUALITY-FIRST, FLEXIBLE LENGTH: Punchy & tight for quick stats (~under 110 words English works great), deeper only when the topic deserves it. Zero filler.\n"
            f"5. NATURAL BILINGUAL: Write `body_hi` in smooth, natural Hindi (Devanagari) with English technical terms in brackets when helpful.\n"
            f"6. ENGAGING QUESTION / CTA: Write a short, natural `cta` question (<=95 chars) inviting readers to reply in comments.\n"
            f"7. HASHTAGS: Strictly 2-3 genuinely topic-specific hashtags (NO #facts #viral #trending #knowledge spam).\n\n"
            f"Return ONLY JSON: "
            f'{{"topic_key": "snake_case_id", "hook": "...", "body_en": "...", "body_hi": "...", '
            f'"cta": "...", "source": "...", "hashtags": ["#Tag1", "#Tag2"], "rss_url": ""}}'
        )

        raw = ask_gemini(prompt, json_mode=True, temperature=0.9)
        draft = parse_json_safe(raw)

        topic_key = str(draft.get("topic_key") or draft.get("hook") or "").strip()
        hook = str(draft.get("hook") or "").strip()
        rss_url = str(draft.get("rss_url") or "").strip()

        is_dup, reason = is_duplicate_topic(state, topic_key, headline=hook, rss_url=rss_url)
        if is_dup:
            logger.warning("Text post attempt %d rejected as duplicate (%s).", attempt, reason)
            rejected.append(f"{topic_key} ({hook[:80]})")
            continue

        approved, final_draft, ed_reason = editor_review_post(draft, slot_type)
        if not approved:
            logger.warning("Text post attempt %d rejected by editor (%s).", attempt, ed_reason)
            rejected.append(f"{topic_key} ({hook[:80]})")
            continue

        final_key = str(final_draft.get("topic_key") or topic_key).strip()
        final_hook = str(final_draft.get("hook") or hook).strip()
        final_url = str(final_draft.get("rss_url") or rss_url).strip()
        final_src = str(final_draft.get("source") or "").strip()
        final_cta = str(final_draft.get("cta") or "").strip()

        formatted, parse_mode = format_safe_html_post(
            final_hook,
            final_draft.get("body_en", ""),
            final_draft.get("body_hi", ""),
            final_src,
            final_draft.get("hashtags", []),
            slot_type=slot_type,
            cta=final_cta,
            max_len=4000,
        )
        safe_send_html_message(CHANNEL_ID, formatted, parse_mode=parse_mode)
        record_used_topic(state, final_key, headline=final_hook, rss_url=final_url, fmt=slot_type, source=final_src, slot_time=slot_time)
        logger.info("Posted %s: key=%s hook=%s (editor=%s)", slot_type, final_key, final_hook[:70], ed_reason)
        return

    raise RuntimeError(f"Failed to generate a fresh {slot_type} post after {MAX_GEN_ATTEMPTS} attempts.")


def is_due(now_ist, time_str):
    h, m = map(int, time_str.split(":"))
    now_mins = now_ist.hour * 60 + now_ist.minute
    slot_mins = h * 60 + m
    diff = now_mins - slot_mins
    return -5 <= diff <= 95


def dispatch_slot(state, slot_to_run, slot_time=""):
    if slot_to_run == "adaptive_chart":
        post_adaptive_chart(state, mode=slot_to_run, slot_time=slot_time)
    elif slot_to_run == "comparison_card":
        post_comparison_card(state, mode=slot_to_run, slot_time=slot_time)
    elif slot_to_run in ("ranking_card", "stat_ranking_card"):
        post_ranking_card(state, mode="ranking_card", slot_time=slot_time)
    elif slot_to_run == "spotlight_card":
        post_spotlight_card(state, mode=slot_to_run, slot_time=slot_time)
    elif slot_to_run == "india_vs_world_card":
        post_india_vs_world_card(state, mode=slot_to_run, slot_time=slot_time)
    elif slot_to_run in ("poll_quiz", "math_paradox"):
        post_poll_quiz(state, mode=slot_to_run, slot_time=slot_time)
    else:
        post_text_slot(state, slot_to_run, slot_time=slot_time)


def main():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    now_str = now_ist.strftime("%H:%M")
    daily_schedule = get_daily_schedule(today_str)
    logger.info("[%s IST] Daily randomized schedule for %s: %s", now_str, today_str, daily_schedule)

    state = load_state()
    slot_to_run = None
    slot_key = None
    slot_time = ""

    if FORCE_SLOT:
        slot_to_run = FORCE_SLOT
        slot_time = now_str
    else:
        for time_str, s_type in daily_schedule:
            key = f"{today_str}_{time_str}"
            if key not in state["posted_slots"] and is_due(now_ist, time_str):
                slot_to_run = s_type
                slot_key = key
                slot_time = time_str
                break

    if not slot_to_run:
        logger.info("[%s IST] No due channel slot right now.", now_str)
        return

    logger.info("[%s IST] Running slot: %s (key=%s, models=%s)", now_str, slot_to_run, slot_key, MODELS)
    try:
        dispatch_slot(state, slot_to_run, slot_time=slot_time)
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
