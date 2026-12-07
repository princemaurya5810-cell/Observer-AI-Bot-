import os
import re
import json
import time
import random
import textwrap
import requests
import feedparser
import telebot
from io import BytesIO
from datetime import datetime, timedelta, timezone
from PIL import Image, ImageDraw, ImageFont
from google import genai

# ================= CONFIGURATION (Loaded safely from GitHub Secrets) =================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
FORCE_SLOT = os.environ.get("FORCE_SLOT", "").strip()

CHANNEL_ID = "@ObserveStatistics"
BRAND_TAG = "📊 @ObserveStatistics"
HISTORY_FILE = "observer_history.json"
# =====================================================================================

if not GEMINI_API_KEY or not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN in GitHub Secrets!")

client = genai.Client(api_key=GEMINI_API_KEY)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)
IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {"User-Agent": "Mozilla/5.0"}

SOURCE_POOLS = {
    "space_pool": [
        ("ISRO / India Space", "https://news.google.com/rss/search?q=ISRO+space+mission&hl=en-IN&gl=IN&ceid=IN:en"),
        ("NASA", "https://www.nasa.gov/feeds/iotd-feed/"),
        ("ESA", "https://www.esa.int/rssfeed/Our_Activities/Space_Science"),
        ("Space.com", "https://www.space.com/feeds/all"),
    ],
    "trending_pool": [
        ("India Science & Tech", "https://news.google.com/rss/headlines/section/topic/SCIENCE?hl=en-IN&gl=IN&ceid=IN:en"),
        ("Global Tech Trends", "https://news.google.com/rss/headlines/section/topic/TECHNOLOGY?hl=en-US&gl=US&ceid=US:en"),
    ],
    "data_pool": [
        ("Our World in Data", "https://ourworldindata.org/atom.xml"),
        ("Visual Capitalist", "https://www.visualcapitalist.com/feed/"),
        ("India Economy & Data", "https://news.google.com/rss/search?q=India+RBI+OR+ISRO+OR+GDP+data+statistics&hl=en-IN&gl=IN&ceid=IN:en"),
    ],
    "science_pool": [
        ("Phys.org", "https://phys.org/rss-feed/breaking/"),
        ("ScienceDaily", "https://www.sciencedaily.com/rss/top/science.xml"),
        ("MIT Tech Review", "https://www.technologyreview.com/feed/"),
    ],
    "curiosity_pool": [
        ("Quanta Magazine", "https://www.quantamagazine.org/feed/"),
        ("Nature News", "https://www.nature.com/nature.rss"),
    ],
}

SCHEDULE = [
    ("07:30", "stat_ranking_card"),
    ("09:00", "space_pool"),
    ("10:30", "comparison_card"),
    ("12:00", "trending_pool"),
    ("13:30", "data_pool"),
    ("15:30", "quiz_poll"),
    ("17:00", "science_pool"),
    ("19:00", "math_paradox"),
    ("20:30", "curiosity_pool"),
    ("22:00", "opinion_poll"),
]

def load_state():
    default_state = {"links": [], "posted_slots": {}}
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    default_state["links"] = data
                elif isinstance(data, dict):
                    default_state["links"] = data.get("links", [])
                    default_state["posted_slots"] = data.get("posted_slots", {})
        except Exception:
            pass
    return default_state

def save_state(state):
    today = datetime.now(IST).strftime("%Y-%m-%d")
    state["links"] = list(dict.fromkeys(state.get("links", [])))[-300:]
    state["posted_slots"] = {today: state.get("posted_slots", {}).get(today, [])}
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

state = load_state()
sent_links = set(state["links"])

def clean_html(text):
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\w)\*(.+?)\*(?!\w)", r"<i>\1</i>", text)
    return text.strip()

def ask_gemini(contents):
    last_err = None
    for model_name in ["gemini-3.5-flash-lite", "gemini-2.5-flash"]:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=contents,
            )
            if resp and resp.text:
                return resp.text.strip()
        except Exception as e:
            last_err = e
            time.sleep(1)
    raise last_err

def get_font(size, bold=False):
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for p in paths:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()

def create_stat_card(headline, big_stat, subtext, source_text):
    W, H = 1080, 1080
    img = Image.new("RGB", (W, H), "#0B1120")
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle([48, 48, W - 48, H - 48], radius=32, fill="#111827", outline="#1E293B", width=3)
    draw.rectangle([96, 105, 220, 115], fill="#38BDF8")
    draw.text((96, 135), "OBSERVE STATISTICS", fill="#38BDF8", font=get_font(28, bold=True))

    f_head = get_font(48, bold=True)
    y = 225
    for line in textwrap.wrap(headline, width=28)[:3]:
        draw.text((96, y), line, fill="#F8FAFC", font=f_head)
        y += 64

    y += 35
    f_big = get_font(84, bold=True)
    for line in textwrap.wrap(big_stat, width=16)[:2]:
        draw.text((96, y), line, fill="#FBBF24", font=f_big)
        y += 100

    y += 30
    f_sub = get_font(36, bold=False)
    for line in textwrap.wrap(subtext, width=38)[:4]:
        draw.text((96, y), line, fill="#CBD5E1", font=f_sub)
        y += 50

    draw.line([(96, H - 155), (W - 96, H - 155)], fill="#1E293B", width=2)
    draw.text((96, H - 125), f"Source: {source_text}"[:32], fill="#94A3B8", font=get_font(26, bold=False))
    draw.text((W - 390, H - 125), "@ObserveStatistics", fill="#38BDF8", font=get_font(26, bold=True))

    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf

def create_comparison_card(title, label_a, value_a, pct_a, label_b, value_b, pct_b, takeaway, source_text):
    W, H = 1080, 1080
    img = Image.new("RGB", (W, H), "#0B1120")
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle([48, 48, W - 48, H - 48], radius=32, fill="#111827", outline="#1E293B", width=3)
    draw.rectangle([96, 105, 220, 115], fill="#FBBF24")
    draw.text((96, 135), "SCALE COMPARISON", fill="#FBBF24", font=get_font(28, bold=True))

    f_head = get_font(46, bold=True)
    y = 210
    for line in textwrap.wrap(title, width=29)[:2]:
        draw.text((96, y), line, fill="#F8FAFC", font=f_head)
        y += 60

    bar_x = 96
    bar_max_w = W - 192
    bar_h = 54
    p_a = max(0.08, min(1.0, float(pct_a)))
    p_b = max(0.08, min(1.0, float(pct_b)))

    y = 395
    draw.text((bar_x, y), label_a[:34], fill="#E2E8F0", font=get_font(32, bold=True))
    draw.text((W - 96, y), value_a[:20], fill="#38BDF8", font=get_font(32, bold=True), anchor="ra")
    y += 48
    draw.rounded_rectangle([bar_x, y, bar_x + bar_max_w, y + bar_h], radius=16, fill="#1E293B")
    draw.rounded_rectangle([bar_x, y, bar_x + int(bar_max_w * p_a), y + bar_h], radius=16, fill="#38BDF8")

    y += 120
    draw.text((bar_x, y), label_b[:34], fill="#E2E8F0", font=get_font(32, bold=True))
    draw.text((W - 96, y), value_b[:20], fill="#FBBF24", font=get_font(32, bold=True), anchor="ra")
    y += 48
    draw.rounded_rectangle([bar_x, y, bar_x + bar_max_w, y + bar_h], radius=16, fill="#1E293B")
    draw.rounded_rectangle([bar_x, y, bar_x + int(bar_max_w * p_b), y + bar_h], radius=16, fill="#FBBF24")

    y += 115
    f_sub = get_font(34, bold=False)
    for line in textwrap.wrap(takeaway, width=40)[:3]:
        draw.text((96, y), line, fill="#CBD5E1", font=f_sub)
        y += 46

    draw.line([(96, H - 155), (W - 96, H - 155)], fill="#1E293B", width=2)
    draw.text((96, H - 125), f"Source: {source_text}"[:32], fill="#94A3B8", font=get_font(26, bold=False))
    draw.text((W - 390, H - 125), "@ObserveStatistics", fill="#38BDF8", font=get_font(26, bold=True))

    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf

def fetch_pool_items(pool_name):
    items = []
    for source_name, url in SOURCE_POOLS[pool_name]:
        try:
            r = requests.get(url, headers=HEADERS, timeout=12)
            feed = feedparser.parse(r.content)
            for entry in feed.entries[:3]:
                link = entry.get("link", "")
                if link and link not in sent_links:
                    items.append({
                        "source": source_name,
                        "title": entry.get("title", ""),
                        "summary": re.sub(r"<[^>]+>", "", entry.get("summary", ""))[:350],
                        "link": link,
                        "entry": entry,
                    })
        except Exception as e:
            print(f"Feed skip ({source_name}): {e}")
    return items

def get_image_url(entry):
    if "media_content" in entry and entry.media_content:
        return entry.media_content[0].get("url")
    if "enclosures" in entry and entry.enclosures:
        for enc in entry.enclosures:
            if "image" in enc.get("type", ""):
                return enc.get("href")
    raw_summary = entry.get("summary", "")
    m = re.search(r'src="(https?://[^"]+\.(?:jpg|jpeg|png|webp))"', raw_summary)
    return m.group(1) if m else None

def safe_send_text(text):
    text = clean_html(text)
    try:
        bot.send_message(CHANNEL_ID, text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        clean = re.sub(r"<[^>]+>", "", text)
        bot.send_message(CHANNEL_ID, clean, disable_web_page_preview=True)

def safe_send_photo(photo_source, caption):
    caption = clean_html(caption)
    try:
        bot.send_photo(CHANNEL_ID, photo_source, caption=caption[:980], parse_mode="HTML")
    except Exception:
        safe_send_text(caption)

def run_slot(slot_type):
    print(f"[{datetime.now(IST).strftime('%H:%M')} IST] Running slot: {slot_type}")

    if slot_type == "stat_ranking_card":
        items = (fetch_pool_items("data_pool") + fetch_pool_items("space_pool")[:4])[:12]
        if not items:
            print("No fresh RSS items for stat_ranking_card")
            return False

        candidates_text = "\n".join([
            f"[{i}] Source: {it['source']} | Title: {it['title']} | Details: {it['summary'][:220]}"
            for i, it in enumerate(items)
        ])

        prompt = (
            "You are a strict fact-checking editor for 'Observe Statistics'. "
            "Pick ONE candidate below that contains a clear, real number, measurement, or milestone explicitly stated in the text. "
            "CRITICAL FACTUAL RULE: Use ONLY the exact numbers and facts present in the chosen candidate. "
            "NEVER invent, multiply, guess, or exaggerate any number.\n\n"
            f"Candidates:\n{candidates_text}\n\n"
            "Return ONLY valid JSON with these exact keys:\n"
            '{"chosen_index": 0, '
            '"card_headline": "Short English title (max 42 chars)", '
            '"card_big_stat": "Exact number/stat from text (max 20 chars)", '
            '"card_subtext": "2 crisp English lines accurately summarizing the fact (max 110 chars)", '
            '"source": "Short institution/source name (max 22 chars)", '
            '"caption_en": "2 punchy English lines accurately explaining this fact", '
            '"caption_hi": "2 punchy Hindi lines in Devanagari script (strictly no Hinglish)"}'
        )
        raw = re.sub(r"```json|```", "", ask_gemini(prompt)).strip()
        data = json.loads(raw)
        idx = int(data.get("chosen_index", 0))
        best = items[idx] if 0 <= idx < len(items) else items[0]

        sent_links.add(best["link"])
        state["links"].append(best["link"])

        card_img = create_stat_card(
            data["card_headline"],
            data["card_big_stat"],
            data["card_subtext"],
            data["source"],
        )
        caption = (
            f"<b>{data['card_headline']}</b>\n\n"
            f"{data['caption_en']}\n\n"
            f"{data['caption_hi']}\n\n"
            f"📌 Source: <a href='{best['link']}'>{data['source']}</a>\n{BRAND_TAG}"
        )
        safe_send_photo(card_img, caption)
        return True

    elif slot_type == "comparison_card":
        comparisons = [
            "Earth's orbital speed around the Sun (107,000 km/h) vs a commercial passenger jet (900 km/h)",
            "Mount Everest height (8.85 km) vs Mariana Trench depth (10.98 km)",
            "Diameter of Earth (12,742 km) vs Diameter of Mars (6,779 km)",
            "Speed of Sound in air (1,235 km/h) vs ISS orbital speed (27,600 km/h)",
            "Surface gravity on Earth (9.8 m/s²) vs Surface gravity on the Moon (1.62 m/s²)",
            "Distance from Earth to Moon (384,400 km) vs Earth's equatorial circumference (40,075 km)",
        ]
        chosen = random.choice(comparisons)
        prompt = (
            f"Create a 100% scientifically accurate 2-bar visual comparison card for: {chosen}. "
            "Use ONLY the exact verified numbers. Compute proportional bar ratios (pct_a and pct_b between 0.10 and 1.0, where the larger item is 1.0). "
            "Return ONLY valid JSON with these exact keys:\n"
            '{"title": "Short English title (max 42 chars)", '
            '"label_a": "Item A name (max 28 chars)", "value_a": "Exact value A (max 18 chars)", "pct_a": 1.0, '
            '"label_b": "Item B name (max 28 chars)", "value_b": "Exact value B (max 18 chars)", "pct_b": 0.35, '
            '"takeaway": "1-2 crisp English lines explaining the perspective (max 110 chars)", '
            '"source": "NASA / Scientific Consensus", '
            '"caption_en": "2 punchy English lines explaining this scale", '
            '"caption_hi": "2 punchy Hindi lines in Devanagari script (strictly no Hinglish)"}'
        )
        raw = re.sub(r"```json|```", "", ask_gemini(prompt)).strip()
        d = json.loads(raw)
        card_img = create_comparison_card(
            d["title"], d["label_a"], d["value_a"], d["pct_a"],
            d["label_b"], d["value_b"], d["pct_b"],
            d["takeaway"], d["source"],
        )
        caption = (
            f"⚖️ <b>{d['title']}</b>\n\n"
            f"{d['caption_en']}\n\n"
            f"{d['caption_hi']}\n\n"
            f"📌 Source: {d['source']}\n{BRAND_TAG}"
        )
        safe_send_photo(card_img, caption)
        return True

    elif slot_type == "math_paradox":
        lang = random.choice(["Simple, punchy English", "Natural Hindi in Devanagari script (strictly no Hinglish) with standard English math terms"])
        prompt = (
            f"Share 1 classic, 100% mathematically accurate paradox or probability concept (like Benford's Law, Birthday Paradox, Simpson's Paradox, Survivorship Bias, Monty Hall Problem, or Law of Large Numbers). "
            f"Language: {lang}. Keep it crystal clear, curiosity-driven, under 105 words, with 2-3 emojis and HTML <b></b> for the title. No markdown **."
        )
        safe_send_text(f"{ask_gemini(prompt)}\n\n{BRAND_TAG}")
        return True

    elif slot_type == "quiz_poll":
        prompt = (
            "Create 1 100% factually verified Science, Space (ISRO/NASA), Math, or Statistics quiz question based on established scientific facts. "
            "Write the question in BOTH English and Hindi (in Devanagari script, strictly no Hinglish) together. "
            "Return ONLY valid JSON with exact keys: "
            '{"question": "max 260 chars", "options": ["Opt 1", "Opt 2", "Opt 3", "Opt 4"], "correct_index": 0, "explanation": "Accurate 1-line explanation in English + Hindi Devanagari (max 180 chars)"}'
        )
        raw = re.sub(r"```json|```", "", ask_gemini(prompt)).strip()
        data = json.loads(raw)
        bot.send_poll(
            CHANNEL_ID,
            question=data["question"][:280],
            options=[str(o)[:95] for o in data["options"][:4]],
            is_anonymous=True,
            type="quiz",
            correct_option_id=int(data["correct_index"]),
            explanation=data.get("explanation", "")[:195],
        )
        return True

    elif slot_type == "opinion_poll":
        prompt = (
            "Create 1 thought-provoking, relatable opinion poll about future tech, AI, space exploration, or daily life habits. "
            "Write the question in BOTH English and Hindi (in Devanagari script, strictly no Hinglish) together. "
            'Return ONLY valid JSON: {"question": "max 260 chars", "options": ["Opt 1", "Opt 2", "Opt 3", "Opt 4"]}'
        )
        raw = re.sub(r"```json|```", "", ask_gemini(prompt)).strip()
        data = json.loads(raw)
        bot.send_poll(
            CHANNEL_ID,
            question=data["question"][:280],
            options=[str(o)[:95] for o in data["options"][:4]],
            is_anonymous=True,
        )
        return True

    elif slot_type in SOURCE_POOLS:
        items = fetch_pool_items(slot_type)[:10]
        if not items:
            print(f"No fresh items in {slot_type}")
            return False

        lang_map = {
            "space_pool": "Simple Hindi in Devanagari script (strictly no Hinglish) with natural English science terms",
            "trending_pool": "Crisp English with a 1-line Hindi takeaway in Devanagari script at the end",
            "data_pool": "Crisp English",
            "science_pool": "Simple Hindi in Devanagari script (strictly no Hinglish) with natural English science terms",
            "curiosity_pool": "Crisp English",
        }

        candidates_text = "\n".join([
            f"[{i}] Source: {it['source']} | Title: {it['title']} | Info: {it['summary'][:200]}"
            for i, it in enumerate(items)
        ])

        prompt = (
            f"You are Chief Editor of 'Observe Statistics'. From the candidates below, pick the SINGLE most fascinating story, "
            f"and turn it into a crisp Telegram post.\n"
            f"STRICT FACTUAL RULE: Stick strictly to the facts and numbers given in the candidate—never invent extra statistics.\n"
            f"Language: {lang_map[slot_type]}\n"
            f"Rules: Start with 1 scroll-stopping hook in <b></b> tags. Give 3 short bullet points with relevant emojis. "
            f"Keep post 65-105 words. No markdown **, only HTML <b>.\n\n"
            f"Candidates:\n{candidates_text}\n\n"
            f'Return ONLY valid JSON: {{"chosen_index": 0, "post": "your formatted post text"}}'
        )
        raw = re.sub(r"```json|```", "", ask_gemini(prompt)).strip()
        res = json.loads(raw)
        idx = int(res.get("chosen_index", 0))
        best = items[idx] if 0 <= idx < len(items) else items[0]

        sent_links.add(best["link"])
        state["links"].append(best["link"])

        use_photo = slot_type in ["space_pool", "data_pool", "science_pool", "curiosity_pool"]
        photo_url = get_image_url(best["entry"]) if use_photo else None
        footer = f"\n\n📌 Source: <a href='{best['link']}'>{best['source']}</a>\n{BRAND_TAG}"

        if photo_url:
            safe_send_photo(photo_url, res["post"] + footer)
        else:
            safe_send_text(res["post"] + footer)
        return True

    return False

def main():
    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    now_mins = now.hour * 60 + now.minute
    posted_today = set(state.get("posted_slots", {}).get(today_str, []))

    slot_to_run = None
    slot_key = None

    if FORCE_SLOT:
        slot_to_run = FORCE_SLOT
        slot_key = f"manual_{FORCE_SLOT}"
    else:
        for time_str, s_type in SCHEDULE:
            if time_str in posted_today:
                continue
            sh, sm = map(int, time_str.split(":"))
            slot_min
