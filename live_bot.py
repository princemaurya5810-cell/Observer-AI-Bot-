import os
import io
import re
import json
import time
import random
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from collections import defaultdict
from datetime import datetime, timezone, timedelta
import telebot
from telebot import types as tg_types
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types as genai_types

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "10000"))

CHANNEL_ID = "@ObserveStatistics"
ADMIN_USERNAME = "Ayush_4020"
BOT_USERNAME = "TheObserverAI_bot"
DAILY_USER_LIMIT = 15
MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]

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
    raise RuntimeError("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN!")

client = genai.Client(api_key=GEMINI_API_KEY)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN, parse_mode=None)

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

def setup_default_menu():
    try:
        bot.set_my_commands(PUBLIC_COMMANDS, scope=tg_types.BotCommandScopeDefault())
        bot.set_chat_menu_button(menu_button=tg_types.MenuButtonCommands())
    except Exception as e:
        print(f"Default menu setup error: {e}")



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
        except Exception as e:
            print(f"Admin menu setup error: {e}")


def clean_text(text):
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"__(.*?)__", r"\1", text)
    return text.strip()


def safe_reply(message, text):
    clean = clean_text(text)
    if len(clean) > 4000:
        clean = clean[:3990] + "..."
    bot.reply_to(message, clean, disable_web_page_preview=True)


def safe_send_channel(chat_id, text):
    clean = clean_text(text)
    if len(clean) > 4000:
        clean = clean[:3990] + "..."
    bot.send_message(chat_id, clean, disable_web_page_preview=True)


def send_typing(chat_id):
    try:
        bot.send_chat_action(chat_id, "typing")
    except Exception:
        pass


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
    config = genai_types.GenerateContentConfig(**cfg_kwargs) if cfg_kwargs else None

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
            time.sleep(1)
    raise RuntimeError(f"Gemini error: {last_err}")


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
    code = (getattr(user, "language_code", "") or "en").lower()[:2]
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
    raw_corr = int(data.get("correct", 0))
    if raw_corr < 0 or raw_corr >= len(raw_opts):
        raw_corr = 0
    correct_text = raw_opts[raw_corr] if raw_opts else ""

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


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Observer AI Live OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    server.serve_forever()


@bot.message_handler(commands=["start", "help"])
def handle_start(message):
    sync_admin_menu(message)
    welcome = (
        "Namaste! Main Observer AI hoon (@ObserveStatistics ka assistant).\n\n"
        "Aap neeche diye gaye commands ya Menu button ka use kar sakte hain:\n"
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
        "• /post [topic] - Channel par bilingual text post bhejein\n"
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
        f"• Primary Model: {MODELS[0]}"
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
        f"Reply directly in {lang_rule} without self-intro. Keep it under 450 chars, crisp and engaging, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.9))
    except Exception as e:
        msg = f"Fact error: {e}" if is_admin(message) else "Abhi fact load nahi ho paaya, thodi der baad try karein."
        safe_reply(message, msg)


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
        f"Reply directly in {lang_rule}. Keep it under 500 chars, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.85))
    except Exception as e:
        msg = f"Compare error: {e}" if is_admin(message) else "Comparison load karne mein dikkat aayi, thodi der baad try karein."
        safe_reply(message, msg)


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
        f"Format cleanly with 'Myth:' and 'Reality:'. Reply in {lang_rule}. Under 500 chars, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt, temperature=0.9))
    except Exception as e:
        msg = f"Myth error: {e}" if is_admin(message) else "Abhi myth load nahi ho paaya, thodi der baad try karein."
        safe_reply(message, msg)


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
        f"Keep it under 600 chars, factually accurate, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt))
    except Exception as e:
        msg = f"Explain error: {e}" if is_admin(message) else "Abhi explain karne mein dikkat aayi, thodi der baad try karein."
        safe_reply(message, msg)


@bot.message_handler(commands=["verify", "factcheck"])
def handle_verify(message):
    if not check_quota(message):
        safe_reply(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    claim = get_command_arg(message, "verify")
    if message.text.lower().startswith("/factcheck"):
        claim = get_command_arg(message, "factcheck")
    if not claim and message.reply_to_message:
        claim = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()[:1200]
    if not claim:
        safe_reply(message, "Fact-check ke liye koi claim likhein (jaise: /verify Earth core is 5500C) ya kisi message par reply karke /verify bhejein.")
        return
    send_typing(message.chat.id)
    prompt = (
        f"Fact-check this claim strictly using established scientific/statistical consensus:\n\"\"\"\n{claim}\n\"\"\"\n\n"
        f"Start with Verdict (True / Mostly True / Misleading / False / Unverified), then give a 2-3 sentence explanation with exact numbers/source. "
        f"Reply in the same language/script as the claim. Under 600 chars, no markdown **."
    )
    try:
        safe_reply(message, ask_gemini(prompt))
    except Exception as e:
        msg = f"Verify error: {e}" if is_admin(message) else "Fact-check mein abhi dikkat aayi, thodi der baad try karein."
        safe_reply(message, msg)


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
        msg = f"Quiz error: {e}" if is_admin(message) else "Abhi quiz generate nahi ho paaya, thodi der baad try karein."
        safe_reply(message, msg)


if __name__ == "__main__":
    setup_default_menu()
    threading.Thread(target=start_health_server, daemon=True).start()
    print("Observer AI Bot started...")
    bot.infinity_polling(skip_pending=True)
