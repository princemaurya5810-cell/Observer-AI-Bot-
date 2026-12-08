import os
import io
import re
import sys
import json
import time
import random
import traceback
import feedparser
import telebot
from PIL import Image, ImageDraw, ImageFont
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import types

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
FORCE_SLOT = os.environ.get("FORCE_SLOT", "").strip().lower()

CHANNEL_ID = "@ObserveStatistics"
HISTORY_FILE = "observer_history.json"
IST = timezone(timedelta(hours=5, minutes=30))
MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]

if not GEMINI_API_KEY or not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN in GitHub Secrets!")

client = genai.Client(api_key=GEMINI_API_KEY)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN, parse_mode=None)

SOURCE_FEEDS = {
    "science": [
        "https://www.sciencedaily.com/rss/all.xml",
        "https://phys.org/rss-feed/breaking/",
    ],
    "space": [
        "https://www.nasa.gov/rss/dyn/breaking_news.rss",
        "https://www.space.com/feeds/all",
    ],
    "tech": [
        "https://www.technologyreview.com/feed/",
        "https://feeds.arstechnica.com/arstechnica/technology-lab",
    ],
    "world": [
        "https://ourworldindata.org/atom.xml",
        "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
    ],
}

COMPARISON_THEMES = [
    "Space & Astronomy (stars, moons, spacecraft speeds, or exoplanets)",
    "World Geography & Oceans (deepest trenches, longest rivers, or mountains)",
    "Global Economy & Infrastructure (GDP, railways, renewable energy, or internet)",
    "Physics & Speeds (light, sound, rockets, or maglev trains)",
    "Human Biology & Nature (brain, heart, animal speeds, or giant trees)",
    "Technology & Computing (supercomputers, batteries, satellites, or AI data)",
]

QUIZ_THEMES = [
    "Physics & Everyday Science",
    "Space & Astrophysics",
    "Mathematics & Probability Paradox",
    "World Geography & Earth Science",
    "Human Biology & Chemistry",
    "Global Statistics & Technology",
]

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
        return val
    if isinstance(val, dict):
        return list(val.keys())
    return []


def load_state():
    default_state = {"posted_slots": [], "used_topics": []}
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {
                        "posted_slots": _ensure_list(data.get("posted_slots")),
                        "used_topics": _ensure_list(data.get("used_topics")),
                    }
        except Exception:
            pass
    return default_state


def save_state(state):
    clean_state = {
        "posted_slots": _ensure_list(state.get("posted_slots"))[-60:],
        "used_topics": _ensure_list(state.get("used_topics"))[-120:],
    }
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(clean_state, f, indent=2, ensure_ascii=False)


def clean_text(text):
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"__(.*?)__", r"\1", text)
    return text.strip()


def parse_json_safe(raw):
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    if isinstance(data, list) and data:
        data = data[0]
    return data


def safe_float(val):
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.\-]", "", str(val).replace(",", ""))
    return float(cleaned) if cleaned else 1.0


def ask_gemini(prompt, json_mode=False, temperature=None):
    cfg_kwargs = {}
    if json_mode:
        cfg_kwargs["response_mime_type"] = "application/json"
    if temperature is not None:
        cfg_kwargs["temperature"] = temperature
    config = types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None

    last_err = None
    for model_name in MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            if resp and resp.text:
                return resp.text.strip()
        except Exception as e:
            last_err = e
            time.sleep(2)
    raise RuntimeError(f"Gemini failed: {last_err}")


def fetch_rss_items(category, limit=6):
    items = []
    urls = list(SOURCE_FEEDS.get(category, []))
    random.shuffle(urls)
    for url in urls:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:limit]:
                title = getattr(entry, "title", "").strip()
                summary = re.sub(r"<[^>]+>", "", getattr(entry, "summary", "")).strip()[:250]
                if title:
                    items.append(f"- {title}: {summary}")
        except Exception:
            continue
    return "\n".join(items[:limit])


def load_font(size, bold=False):
    path = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    )
    if os.path.exists(path):
        return ImageFont.truetype(path, size)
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


def post_comparison_card(state, mode="comparison"):
    avoid = ", ".join(state["used_topics"][-20:])
    theme = random.choice(COMPARISON_THEMES)
    prompt = (
        f"Create 1 fresh, 100% factually verified 2-item {mode} in the theme: {theme}. "
        f"Do NOT repeat Jupiter vs Earth or any of these recent topics: [{avoid}]. "
        f"Return a single JSON object with exact keys: "
        f'{{"topic_key": "short unique id", "headline": "English title max 45 chars", '
        f'"item1": "English label 1", "val1_str": "formatted number 1", "num1": 100, '
        f'"item2": "English label 2", "val2_str": "formatted number 2", "num2": 45, '
        f'"source": "NASA / World Bank / UN / USGS etc", '
        f'"caption_en": "2 crisp sentences in English", '
        f'"caption_hi": "2 crisp sentences in Hindi (Devanagari)"}}'
    )
    raw = ask_gemini(prompt, json_mode=True, temperature=0.9)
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
    caption = clean_text(
        f"📊 {data['headline']}\n\n"
        f"{data['caption_en']}\n\n"
        f"{data['caption_hi']}\n\n"
        f"Source: {data['source']} | @ObserveStatistics"
    )[:1000]
    bot.send_photo(CHANNEL_ID, img_buf, caption=caption)
    state["used_topics"].append(str(data.get("topic_key", data["headline"]))[:30])


def post_poll_quiz(state, mode="quiz"):
    avoid = ", ".join(state["used_topics"][-20:])
    theme = random.choice(QUIZ_THEMES)
    prompt = (
        f"Create 1 unique, 100% factually verified {mode} question on the theme: {theme} in simple English. "
        f"Avoid cliché questions like 'closest planet to the Sun' or 'Red Planet', and avoid: [{avoid}]. "
        f"Return a single JSON object with exact keys: "
        f'{{"topic_key": "short unique id", "question": "max 200 chars", "options": ["opt1", "opt2", "opt3", "opt4"], "correct": 0, "explanation": "max 160 chars"}}'
    )
    raw = ask_gemini(prompt, json_mode=True, temperature=0.9)
    data = parse_json_safe(raw)
    q = str(data["question"]).strip()[:250]
    opts = [str(o).strip()[:95] for o in data["options"] if str(o).strip()][:4]
    if len(opts) < 2:
        raise ValueError("Poll options kam aaye")
    corr = int(data["correct"])
    if corr < 0 or corr >= len(opts):
        corr = 0
    exp = str(data.get("explanation", "")).strip()[:190]
    bot.send_poll(
        CHANNEL_ID,
        question=q,
        options=opts,
        type="quiz",
        correct_option_id=corr,
        explanation=exp,
        is_anonymous=True,
    )
    state["used_topics"].append(str(data.get("topic_key", q))[:30])


def post_text_slot(state, slot_type):
    avoid = ", ".join(state["used_topics"][-15:])
    rss_context = ""
    if slot_type in ["science_fact", "space_update", "tech_ai_news", "world_data", "daily_digest"]:
        cat = (
            "space" if slot_type == "space_update"
            else ("tech" if slot_type == "tech_ai_news"
            else ("world" if slot_type in ["world_data", "daily_digest"] else "science"))
        )
        rss_context = fetch_rss_items(cat)

    prompt = (
        f"You are the editor of '@ObserveStatistics'. Create a post for slot '{slot_type}'. "
        f"Use ONLY 100% verified facts. Live RSS headlines for reference:\n{rss_context}\n\n"
        f"Avoid these recent topics: [{avoid}]. "
        f"Format: Start with a crisp English headline + 2-3 verified bullet points/sentences, then a blank line, then the Hindi (Devanagari) translation. "
        f"Keep total length under 900 chars, no markdown **, and do NOT ask for likes, shares, or subscribes."
    )
    text = clean_text(ask_gemini(prompt))
    bot.send_message(CHANNEL_ID, f"{text}\n\n@ObserveStatistics", disable_web_page_preview=True)
    state["used_topics"].append(f"{slot_type}_{datetime.now(IST).strftime('%d%H')}")


def is_due(now_ist, time_str):
    h, m = map(int, time_str.split(":"))
    now_mins = now_ist.hour * 60 + now_ist.minute
    slot_mins = h * 60 + m
    diff = now_mins - slot_mins
    return -5 <= diff <= 85


def main():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    now_str = now_ist.strftime("%H:%M")
    print(f"[{now_str} IST] Checking Observer Bot slots (FORCE_SLOT='{FORCE_SLOT}')...")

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
        print(f"[{now_str} IST] No due channel slot right now.")
        return

    print(f"[{now_str} IST] Running slot: {slot_to_run}")
    try:
        if slot_to_run in ["comparison_card", "stat_ranking_card"]:
            post_comparison_card(state, mode=slot_to_run)
        elif slot_to_run in ["poll_quiz", "math_paradox"]:
            post_poll_quiz(state, mode=slot_to_run)
        else:
            post_text_slot(state, slot_to_run)

        if slot_key:
            state["posted_slots"].append(slot_key)
        save_state(state)
        print(f"[{now_str} IST] Successfully posted {slot_to_run}!")
    except Exception as e:
        print(f"[{now_str} IST] ERROR posting {slot_to_run}: {e}")
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
