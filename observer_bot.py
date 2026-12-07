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
from google.genai import types

# ================= CONFIGURATION (Loaded safely from GitHub Secrets) =================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
FORCE_SLOT = os.environ.get("FORCE_SLOT", "").strip()

CHANNEL_ID = "@ObserveStatistics"
BRAND_TAG = "📊 @ObserveStatistics"
ADMIN_USERNAMES = {"ayush_4020"}  # Unlimited access + /post + /testpost
DAILY_USER_LIMIT = 12             # Free quota protection for normal users
HISTORY_FILE = "observer_history.json"
# =====================================================================================

if not GEMINI_API_KEY or not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN in GitHub Secrets!")

client = genai.Client(api_key=GEMINI_API_KEY)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)
IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {"User-Agent": "Mozilla/5.0"}

# Multi-Source RSS Pools (ISRO, NASA, ESA, Global & Indian Data, Latest Tech)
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

# 10 Daily Slots (IST Time)
SCHEDULE = [
    ("07:30", "stat_ranking_card"),   # Grounded Stat Card Image from Live Data/News RSS
    ("09:00", "space_pool"),          # ISRO / NASA / ESA
    ("10:30", "relatable_stat"),      # Timeless Verified Science/Human Body Perspective
    ("12:00", "trending_pool"),       # Latest Science & Tech News
    ("13:30", "data_pool"),           # Hard Data (OWID / Visual Capitalist)
    ("15:30", "quiz_poll"),           # Bilingual Quiz Poll (Verified Basics)
    ("17:00", "science_pool"),        # Science Breakthroughs
    ("19:00", "math_paradox"),        # Math / Probability / Logic (Timeless)
    ("20:30", "curiosity_pool"),      # Deep Curiosity (Quanta / Nature)
    ("22:00", "opinion_poll"),        # Bilingual Night Poll
]

LANG_NAMES = {
    "hi": "Hindi (Devanagari script)",
    "en": "English",
    "mr": "Marathi (Devanagari script)",
    "bn": "Bengali",
    "ta": "Tamil",
    "te": "Telugu",
    "gu": "Gujarati",
    "pa": "Punjabi",
    "ur": "Urdu",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "ru": "Russian",
    "ar": "Arabic",
}

def load_state():
    default_state = {"links": [], "posted_slots": {}, "user_usage": {}, "last_update_id": 0}
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    default_state["links"] = data
                elif isinstance(data, dict):
                    default_state.update(data)
        except Exception:
            pass
    return default_state

def save_state(state):
    today = datetime.now(IST).strftime("%Y-%m-%d")
    state["links"] = list(dict.fromkeys(state.get("links", [])))[-300:]
    state["posted_slots"] = {today: state.get("posted_slots", {}).get(today, [])}
    state["user_usage"] = {
        k: v for k, v in state.get("user_usage", {}).items() if k.endswith(f":{today}")
    }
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

def is_admin(user):
    uname = (getattr(user, "username", "") or "").lower()
    return uname in ADMIN_USERNAMES

def check_quota(user):
    if is_admin(user):
        return True
    today = datetime.now(IST).strftime("%Y-%m-%d")
    key = f"{user.id}:{today}"
    count = state["user_usage"].get(key, 0)
    if count >= DAILY_USER_LIMIT:
        return False
    state["user_usage"][key] = count + 1
    return True

def get_user_region_hint(user):
    code = (getattr(user, "language_code", "") or "en").lower().split("-")[0]
    lang_label = LANG_NAMES.get(code, f"language code '{code}'")
    return code, lang_label

# ================= CLEAN MINIMAL STAT CARD GENERATOR =================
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
    """Generates a clean, minimal dark editorial graphic card without text overlap."""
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

# ================= RSS MULTI-SOURCE =================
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

# ================= CHANNEL SLOT RUNNER =================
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

    elif slot_type == "relatable_stat":
        angles = [
            "light speed travel time from the Sun to Earth (8 minutes 20 seconds) and to nearby stars",
            "human heartbeats (~100,000 per day) or blood vessel length (~96,000 km) in the human body",
            "Earth's orbital speed around the Sun (~107,000 km/h) vs a commercial jet",
            "power of exponential growth (folding paper 42 times or doubling a penny for 30 days)",
        ]
        prompt = (
            f"Write 1 super relatable, 100% scientifically accurate perspective comparison about {random.choice(angles)}. "
            f"CRITICAL RULE: Only state universally verified scientific/mathematical facts—never guess recent year statistics. "
            f"Write 2-3 punchy lines in English first, then a short Hindi version in Devanagari script (strictly no Hinglish). "
            f"Use HTML <b></b> for key numbers and 2-3 tasteful emojis. Add '📌 Source: NASA / Scientific Consensus' at the end. "
            f"Under 100 words total. No markdown **."
        )
        safe_send_text(f"{ask_gemini(prompt)}\n\n{BRAND_TAG}")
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

# ================= PROCESS PENDING DIRECT BOT MESSAGES =================
def process_pending_messages():
    """Handles any direct messages, photos, or admin commands queued while offline."""
    offset = state.get("last_update_id", 0)
    try:
        updates = bot.get_updates(offset=offset + 1 if offset else None, timeout=5)
    except Exception as e:
        print(f"Update fetch skip: {e}")
        return

    for upd in updates:
        state["last_update_id"] = max(state.get("last_update_id", 0), upd.update_id)
        msg = upd.message
        if not msg or msg.chat.type != "private":
            continue

        user = msg.from_user
        code, lang_label = get_user_region_hint(user)
        text = (msg.text or "").strip()

        try:
            if text.startswith("/start") or text.startswith("/help"):
                admin_note = (
                    "\n\n🔐 <b>Admin Controls:</b>\n"
                    "• <code>/post आपका आइडिया</code> — सीधे @ObserveStatistics पर पब्लिश करें\n"
                    "• <code>/testpost slot_name</code> — किसी भी स्लॉट को तुरंत चलाएं"
                    if is_admin(user) else ""
                )
                if code == "hi":
                    welcome = (
                        "🌌 <b>Observer AI में आपका स्वागत है!</b>\n"
                        "मैं <b>@ObserveStatistics</b> का आधिकारिक AI असिस्टेंट हूँ — जहाँ <b>विज्ञान, अंतरिक्ष (ISRO/NASA), गणित और असली डेटा</b> की सबसे रोचक कहानियाँ मिलती हैं।\n\n"
                        "• 💬 कोई भी सवाल हिंदी, Hinglish या English में पूछें\n"
                        "• 📸 किसी भी <b>ग्राफ़, चार्ट या स्क्रीनशॉट की फोटो</b> भेजकर उसका मतलब समझें\n"
                        "• ⚡ /fact | ⚖️ /compare | 🎯 /quiz"
                        f"{admin_note}"
                    )
                else:
                    welcome = (
                        "🌌 <b>Welcome to Observer AI!</b>\n"
                        "I am the official AI companion of <b>@ObserveStatistics</b> — turning <b>Science, Space (ISRO/NASA), Math & Real Data</b> into curiosity.\n\n"
                        "• 💬 Ask anything in your own language\n"
                        "• 📸 Send any <b>chart, graph, or screenshot</b> for an instant breakdown\n"
                        "• ⚡ /fact | ⚖️ /compare | 🎯 /quiz"
                        f"{admin_note}"
                    )
                bot.reply_to(msg, welcome, parse_mode="HTML")

            elif text.startswith("/post"):
                if not is_admin(user):
                    bot.reply_to(msg, "Ye command sirf @ObserveStatistics ke admin ke liye hai.")
                    continue
                raw_idea = text.replace("/post", "", 1).strip()
                if raw_idea:
                    prompt = (
                        f"Turn this rough note/topic into a crisp, factually accurate Telegram post for 'Observe Statistics'. "
                        f"Do NOT invent any unverified statistics. Match the language of the note. "
                        f"Under 110 words. Use HTML <b></b> tags, strictly no markdown **.\n\nNote: {raw_idea}"
                    )
                    safe_send_text(f"{ask_gemini(prompt)}\n\n{BRAND_TAG}")
                    bot.reply_to(msg, "✅ Post @ObserveStatistics par publish ho gayi!")

            elif text.startswith("/testpost"):
                if not is_admin(user):
                    continue
                slot = text.replace("/testpost", "", 1).strip()
                valid_slots = {s for _, s in SCHEDULE}
                if slot in valid_slots:
                    run_slot(slot)
                    bot.reply_to(msg, f"✅ Slot <b>{slot}</b> publish ho gaya!", parse_mode="HTML")
                else:
                    bot.reply_to(msg, f"Valid slots: <code>{', '.join(sorted(valid_slots))}</code>", parse_mode="HTML")

            elif msg.photo:
                if not check_quota(user):
                    bot.reply_to(msg, "Aaj ki free chat limit poori ho gayi hai. Kal phir try karein!")
                    continue
                file_info = bot.get_file(msg.photo[-1].file_id)
                img_bytes = bot.download_file(file_info.file_path)
                cap = (msg.caption or "").strip()
                img_part = types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg")

                if cap.lower().startswith("/post") and is_admin(user):
                    note = cap[5:].strip() or "Explain this image/chart clearly."
                    prompt = f"Create a crisp Telegram post for 'Observe Statistics' based strictly on this image and note: '{note}'. Use HTML <b></b>, no markdown **, under 100 words."
                    safe_send_photo(msg.photo[-1].file_id, f"{ask_gemini([img_part, prompt])}\n\n{BRAND_TAG}")
                    bot.reply_to(msg, "✅ Photo post @ObserveStatistics par publish ho gayi!")
                else:
                    default_lang = "Hindi (Devanagari script) and simple English" if code == "hi" else lang_label
                    ask_text = cap if cap else f"Explain what is shown in this image or chart clearly in {default_lang}."
                    prompt = (
                        f"You are Observer AI for 'Observe Statistics'. Answer clearly (under 150 words) in the caption's language/script, or {default_lang}. "
                        f"Use HTML <b></b> tags, NO markdown **.\n\nRequest: {ask_text}"
                    )
                    reply = clean_html(ask_gemini([img_part, prompt]))
                    bot.reply_to(msg, reply, parse_mode="HTML")

            elif text:
                if not check_quota(user):
                    bot.reply_to(msg, "Aaj ki free chat limit poori ho gayi hai. Kal phir try karein!")
                    continue
                if text.startswith("/quiz"):
                    prompt = (
                        "Create 1 100% factually verified Science, Space, or Math quiz question in English + Hindi (Devanagari). "
                        'Return ONLY valid JSON: {"question": "max 250 chars", "options": ["Opt 1", "Opt 2", "Opt 3", "Opt 4"], "correct_index": 0, "explanation": "Short accurate explanation (max 150 chars)"}'
                    )
                    data = json.loads(re.sub(r"```json|```", "", ask_gemini(prompt)).strip())
                    bot.send_poll(
                        msg.chat.id,
                        question=data["question"][:280],
                        options=[str(o)[:95] for o in data["options"][:4]],
                        is_anonymous=False,
                        type="quiz",
                        correct_option_id=int(data["correct_index"]),
                        explanation=data.get("explanation", "")[:195],
                    )
                    continue
                elif text.startswith("/fact"):
                    lang_rule = "Hindi (Devanagari) + short English" if code == "hi" else lang_label
                    q = f"Give 1 100% verified, timeless science or space fact in {lang_rule}, under 75 words. Include '📌 Source: ...', HTML <b></b>, no **."
                elif text.startswith("/compare"):
                    lang_rule = "Hindi (Devanagari) and English" if code == "hi" else lang_label
                    q = f"Share 1 100% scientifically accurate perspective comparison in {lang_rule}, under 80 words. HTML <b></b>, no **."
                else:
                    q = (
                        f"You are Observer AI for 'Observe Statistics'. User's Telegram language: {lang_label}. "
                        f"Reply in the exact same language and script as the user's message. Be strictly factual, concise (under 150 words), use HTML <b></b>, NO markdown **.\n\nUser: {text}"
                    )
                reply = clean_html(ask_gemini(q))
                bot.reply_to(msg, reply, parse_mode="HTML")
        except Exception as e:
            print(f"Message error: {e}")

# ================= MAIN EXECUTION =================
def main():
    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    now_mins = now.hour * 60 + now.minute
    posted_today = set(state.get("posted_slots", {}).get(today_str, []))

    # 1. Process any pending direct bot messages/commands first
    process_pending_messages()

    # 2. Check manual slot trigger or matching IST schedule window (handles GitHub cron delays up to 45 mins)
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
            slot_mins = sh * 60 + sm
            diff = now_mins - slot_mins
            if 0 <= diff <= 45:
                slot_to_run = s_type
                slot_key = time_str
                break

    if slot_to_run:
        ok = run_slot(slot_to_run)
        if ok and slot_key in dict(SCHEDULE):
            posted_today.add(slot_key)
            state["posted_slots"][today_str] = sorted(posted_today)
            print(f"Completed scheduled slot {slot_key} ({slot_to_run})")
    else:
        print(f"[{now.strftime('%H:%M')} IST] No due channel slot right now.")

    save_state(state)

if __name__ == "__main__":
    main()
