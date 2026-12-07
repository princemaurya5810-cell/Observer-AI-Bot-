import os
import re
import json
import time
import threading
import telebot
from http.server import HTTPServer, BaseHTTPRequestHandler
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from google import genai
from google.genai import types

# ================= CONFIGURATION (Loaded from Render Environment Variables) =================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "10000"))

CHANNEL_ID = "@ObserveStatistics"
BRAND_TAG = "📊 @ObserveStatistics"
ADMIN_USERNAMES = {"ayush_4020"}
DAILY_USER_LIMIT = 15
# ============================================================================================

if not GEMINI_API_KEY or not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Missing GEMINI_API_KEY or TELEGRAM_BOT_TOKEN in Render Environment!")

client = genai.Client(api_key=GEMINI_API_KEY)
bot = telebot.TeleBot(TELEGRAM_BOT_TOKEN)
try:
    BOT_INFO = bot.get_me()
    BOT_ID = BOT_INFO.id
    BOT_USERNAME = (BOT_INFO.username or "TheObserverAI_bot").lower()
except Exception:
    BOT_ID = 9031449151
    BOT_USERNAME = "theobserverai_bot"

IST = timezone(timedelta(hours=5, minutes=30))
user_daily_usage = {}
chat_memory = defaultdict(lambda: deque(maxlen=6))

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
    key = (user.id, today)
    count = user_daily_usage.get(key, 0)
    if count >= DAILY_USER_LIMIT:
        return False
    user_daily_usage[key] = count + 1
    return True

def get_user_region_hint(user):
    code = (getattr(user, "language_code", "") or "en").lower().split("-")[0]
    lang_label = LANG_NAMES.get(code, f"language code '{code}'")
    return code, lang_label

def safe_send_channel(text):
    text = clean_html(text)
    try:
        bot.send_message(CHANNEL_ID, text, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        bot.send_message(CHANNEL_ID, re.sub(r"<[^>]+>", "", text), disable_web_page_preview=True)

# ================= HEALTH SERVER FOR RENDER FREE WEB SERVICE =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Observer AI 24/7 Live Bot is running!")

    def log_message(self, format, *args):
        return

def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"Health server listening on port {PORT}")
    server.serve_forever()

# ================= DIRECT COMMANDS & PRIVATE CHAT =================
@bot.message_handler(commands=["start", "help"])
def handle_start(message):
    code, _ = get_user_region_hint(message.from_user)
    admin_note = (
        "\n\n🔐 <b>Admin Controls:</b>\n"
        "• <code>/post आपका आइडिया</code> — सीधे @ObserveStatistics पर पब्लिश करें\n"
        "• फोटो के कैप्शन में <code>/post ...</code> लिखकर सीधे चैनल पर पोस्ट करें"
        if is_admin(message.from_user) else ""
    )
    if code == "hi":
        welcome = (
            "🌌 <b>Observer AI में आपका स्वागत है!</b>\n"
            "मैं <b>@ObserveStatistics</b> का आधिकारिक AI असिस्टेंट हूँ — जहाँ <b>विज्ञान (Science), अंतरिक्ष (ISRO/NASA), गणित (Math) और असली डेटा</b> की सबसे रोचक कहानियाँ मिलती हैं।\n\n"
            "✨ <b>आप यहाँ क्या कर सकते हैं?</b>\n"
            "• 💬 कोई भी सवाल हिंदी, Hinglish या English में पूछें\n"
            "• 📸 किसी भी <b>ग्राफ़, चार्ट या अंग्रेज़ी स्क्रीनशॉट की फोटो</b> भेजकर उसका आसान मतलब समझें\n"
            "• ⚡ /fact — एक चौंकाने वाला प्रमाणित तथ्य जानें\n"
            "• ⚖️ /compare — एक दिमाग हिला देने वाली तुलना देखें\n"
            "• 🎯 /quiz — एक तेज़ साइंस/डेटा क्विज़ खेलें"
            f"{admin_note}"
        )
    else:
        welcome = (
            "🌌 <b>Welcome to Observer AI!</b>\n"
            "I am the official AI companion of <b>@ObserveStatistics</b> — turning <b>Science, Space (ISRO/NASA), Math & Real-World Data</b> into pure curiosity.\n\n"
            "✨ <b>What you can do here:</b>\n"
            "• 💬 Ask anything in your own language (English, Hindi, Hinglish, or regional languages)\n"
            "• 📸 Send any <b>chart, graph, or screenshot</b> to get a clear, instant breakdown\n"
            "• ⚡ /fact — Get a mind-blowing verified fact\n"
            "• ⚖️ /compare — Get a perspective-shifting comparison\n"
            "• 🎯 /quiz — Play a quick Science & Data quiz"
            f"{admin_note}"
        )
    bot.reply_to(message, welcome, parse_mode="HTML")

@bot.message_handler(commands=["fact"])
def handle_fact(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ki free chat limit poori ho gayi hai. Kal phir try karein!")
        return
    code, lang_label = get_user_region_hint(message.from_user)
    try:
        lang_rule = "Hindi (Devanagari script) + short English" if code == "hi" else lang_label
        fact = ask_gemini(
            f"Give 1 100% verified, timeless science or space fact in {lang_rule}, under 75 words. "
            f"Never guess recent year numbers. Include '📌 Source: ...', use HTML <b></b> for key numbers, strictly no markdown **."
        )
        bot.reply_to(message, clean_html(fact), parse_mode="HTML")
    except Exception:
        bot.reply_to(message, "Abhi thoda busy hoon, 1 minute baad phir try karein!")

@bot.message_handler(commands=["compare"])
def handle_compare(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ki free chat limit poori ho gayi hai. Kal phir try karein!")
        return
    code, lang_label = get_user_region_hint(message.from_user)
    try:
        lang_rule = "Hindi (Devanagari script) and English" if code == "hi" else lang_label
        comp = ask_gemini(
            f"Share 1 100% scientifically accurate perspective comparison (space distances, light speed, human body, or math) in {lang_rule}, under 80 words. "
            f"Use HTML <b></b> for numbers and 2 emojis, strictly no markdown **."
        )
        bot.reply_to(message, clean_html(comp), parse_mode="HTML")
    except Exception:
        bot.reply_to(message, "Abhi comparison load nahi ho paya, thodi der mein try karein.")

@bot.message_handler(commands=["quiz"])
def handle_quiz(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ki free chat limit poori ho gayi hai. Kal phir try karein!")
        return
    try:
        prompt = (
            "Create 1 100% factually verified Science, Space, or Math quiz question in English + Hindi (Devanagari). "
            'Return ONLY valid JSON: {"question": "max 250 chars", "options": ["Opt 1", "Opt 2", "Opt 3", "Opt 4"], "correct_index": 0, "explanation": "Short accurate explanation (max 150 chars)"}'
        )
        data = json.loads(re.sub(r"```json|```", "", ask_gemini(prompt)).strip())
        bot.send_poll(
            message.chat.id,
            question=data["question"][:280],
            options=[str(o)[:95] for o in data["options"][:4]],
            is_anonymous=False,
            type="quiz",
            correct_option_id=int(data["correct_index"]),
            explanation=data.get("explanation", "")[:195],
        )
    except Exception:
        bot.reply_to(message, "Quiz load karne mein dikkat aayi, thodi der mein try karein.")

@bot.message_handler(commands=["post"])
def handle_admin_post(message):
    if not is_admin(message.from_user):
        bot.reply_to(message, "Ye command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    raw_idea = message.text.replace("/post", "", 1).strip()
    if not raw_idea:
        bot.reply_to(message, "Use: <code>/post aapka topic ya rough note</code>", parse_mode="HTML")
        return
    try:
        prompt = (
            f"Turn this rough note/topic into a crisp, factually accurate Telegram post for 'Observe Statistics'. "
            f"Do NOT invent any unverified statistics—stick strictly to verified facts or the user's provided figures. "
            f"Match the language of the user's note. Under 110 words. Use HTML <b></b> tags, strictly no markdown **.\n\nNote: {raw_idea}"
        )
        safe_send_channel(f"{ask_gemini(prompt)}\n\n{BRAND_TAG}")
        bot.reply_to(message, "✅ Post @ObserveStatistics par publish ho gayi!")
    except Exception as e:
        bot.reply_to(message, f"Post bhejne mein error aaya: {e}")

@bot.message_handler(content_types=["photo"], func=lambda m: m.chat.type == "private")
def handle_photo(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ki free chat limit poori ho gayi hai. Kal phir try karein!")
        return
    code, lang_label = get_user_region_hint(message.from_user)
    try:
        file_info = bot.get_file(message.photo[-1].file_id)
        img_bytes = bot.download_file(file_info.file_path)
        user_caption = (message.caption or "").strip()
        img_part = types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg")

        if user_caption.lower().startswith("/post") and is_admin(message.from_user):
            note = user_caption[5:].strip() or "Explain this image/chart clearly."
            prompt = (
                f"Create a crisp, curiosity-driven Telegram post for 'Observe Statistics' based strictly on this image and note: '{note}'. "
                f"Use HTML <b></b> tags, strictly no markdown **, under 100 words."
            )
            post_text = clean_html(f"{ask_gemini([img_part, prompt])}\n\n{BRAND_TAG}")
            bot.send_photo(CHANNEL_ID, message.photo[-1].file_id, caption=post_text[:980], parse_mode="HTML")
            bot.reply_to(message, "✅ Photo post @ObserveStatistics par publish ho gayi!")
            return

        default_lang = "Hindi (Devanagari script) and simple English" if code == "hi" else lang_label
        ask_text = user_caption if user_caption else f"Explain what is shown in this image or chart clearly in {default_lang}."
        prompt = (
            f"You are Observer AI, assistant for 'Observe Statistics'. User's Telegram language/region setting is '{lang_label}'. "
            f"Answer clearly and concisely (under 150 words) in the exact language/script of the user's caption, or {default_lang}. "
            f"Use HTML <b></b> tags, strictly NO markdown **.\n\nUser request: {ask_text}"
        )
        reply = clean_html(ask_gemini([img_part, prompt]))
        try:
            bot.reply_to(message, reply, parse_mode="HTML")
        except Exception:
            bot.reply_to(message, re.sub(r"<[^>]+>", "", reply))
    except Exception:
        bot.reply_to(message, "Photo padhne mein dikkat aayi, ek baar phir bhej kar dekhein.")

# ================= PRIVATE CHAT + CHANNEL DISCUSSION GROUP REPLIES =================
@bot.message_handler(func=lambda m: True)
def handle_all_text(message):
    if not message.text or not message.from_user:
        return

    chat_type = message.chat.type
    text = message.text.strip()

    if chat_type in ("group", "supergroup"):
        mentioned = f"@{BOT_USERNAME}" in text.lower()
        replied_to_bot = (
            message.reply_to_message is not None
            and message.reply_to_message.from_user is not None
            and message.reply_to_message.from_user.id == BOT_ID
        )
        is_question = "?" in text or text.lower().startswith(("why ", "how ", "what ", "kya ", "kaise ", "kyon ", "explain"))
        if not (mentioned or replied_to_bot or is_question):
            return
        text = re.sub(rf"@{re.escape(BOT_USERNAME)}", "", text, flags=re.IGNORECASE).strip()
        if not text:
            return

    if not check_quota(message.from_user):
        if chat_type == "private":
            bot.reply_to(message, "Aaj ki free chat limit poori ho gayi hai. Kal phir try karein!")
        return

    code, lang_label = get_user_region_hint(message.from_user)
    uid = message.from_user.id
    history_text = "\n".join(chat_memory[uid])

    context_post = ""
    if message.reply_to_message:
        ref = message.reply_to_message.text or message.reply_to_message.caption or ""
        if ref:
            context_post = f"Replied message context:\n{ref[:350]}\n\n"

    try:
        prompt = (
            f"You are Observer AI, the friendly, sharp assistant for 'Observe Statistics' (@ObserveStatistics).\n"
            f"User's Telegram language setting: {lang_label} (code: {code}).\n"
            f"Rules:\n"
            f"1. Match the exact language and script of the user's current message (Devanagari Hindi -> Devanagari Hindi; Roman Hindi/Hinglish -> Roman Hindi; English -> English; or their regional language).\n"
            f"2. Be strictly factual—never guess unverified recent statistics.\n"
            f"3. Keep answers clear, engaging, and concise (under 140 words). Use HTML <b></b> tags, strictly NO markdown **.\n\n"
            f"{context_post}"
            f"Recent conversation:\n{history_text}\n\n"
            f"User: {text}"
        )
        reply = clean_html(ask_gemini(prompt))
        chat_memory[uid].append(f"User: {text}")
        chat_memory[uid].append(f"AI: {re.sub(r'<[^>]+>', '', reply)[:200]}")

        try:
            bot.reply_to(message, reply, parse_mode="HTML")
        except Exception:
            bot.reply_to(message, re.sub(r"<[^>]+>", "", reply))
    except Exception:
        if chat_type == "private":
            bot.reply_to(message, "Sorry, abhi jawab lane mein dikkat aayi. Thodi der mein try karein.")

if __name__ == "__main__":
    bot.remove_webhook()
    threading.Thread(target=start_health_server, daemon=True).start()
    print(f"Observer AI (@{BOT_USERNAME}) 24/7 Live Mode active!")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
