import os
import re
import json
import time
import random
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from collections import defaultdict
from datetime import datetime, timezone, timedelta
import telebot
from google import genai
from google.genai import types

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
user_daily_usage = defaultdict(int)
usage_date = datetime.now(IST).strftime("%Y-%m-%d")
chat_memory = defaultdict(list)
recent_quizzes = defaultdict(list)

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
            time.sleep(1)
    raise RuntimeError(f"Gemini error: {last_err}")


def is_admin(user):
    if not user:
        return False
    uname = (user.username or "").lstrip("@").lower()
    return uname == ADMIN_USERNAME.lstrip("@").lower()


def check_quota(user):
    global usage_date
    if is_admin(user):
        return True
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if today != usage_date:
        user_daily_usage.clear()
        usage_date = today
    uid = user.id
    if user_daily_usage[uid] >= DAILY_USER_LIMIT:
        return False
    user_daily_usage[uid] += 1
    return True


def get_user_region_hint(user):
    code = (getattr(user, "language_code", "") or "en").lower()[:2]
    return LANG_NAMES.get(code, "the exact same language and script as the user's message")


def safe_send_channel(chat_id, text):
    clean = clean_text(text)
    bot.send_message(chat_id, clean, disable_web_page_preview=True)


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
    welcome = (
        "Namaste! Main Observer AI hoon (@ObserveStatistics ka assistant).\n\n"
        "Aap mujhse kisi bhi language (Hindi, Hinglish, English) mein sawal pooch sakte hain:\n"
        "• /quiz - Interactive Science, Math ya Space Quiz khelein\n"
        "• /fact - Ek verified rochak tathya paayein\n"
        "• /compare - Do cheezon ka data comparison dekhein\n"
        "• Koi bhi photo bhej kar uske peeche ka science ya fact samjhein!"
    )
    bot.reply_to(message, welcome)


@bot.message_handler(commands=["fact"])
def handle_fact(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    lang_rule = get_user_region_hint(message.from_user)
    category = random.choice(QUIZ_CATEGORIES)
    prompt = (
        f"Share 1 surprising, 100% factually verified fact about {category}. "
        f"Reply in {lang_rule}. Keep it under 450 chars, crisp and engaging, no markdown **."
    )
    try:
        ans = ask_gemini(prompt, temperature=0.9)
        bot.reply_to(message, clean_text(ans))
    except Exception:
        bot.reply_to(message, "Abhi fact load nahi ho paaya, thodi der baad try karein.")


@bot.message_handler(commands=["compare"])
def handle_compare(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    lang_rule = get_user_region_hint(message.from_user)
    category = random.choice(QUIZ_CATEGORIES)
    prompt = (
        f"Give a crisp, 100% factually verified 2-item statistical comparison in {category} with exact numbers. "
        f"Reply in {lang_rule}. Keep it under 450 chars, no markdown **."
    )
    try:
        ans = ask_gemini(prompt, temperature=0.9)
        bot.reply_to(message, clean_text(ans))
    except Exception:
        bot.reply_to(message, "Comparison load karne mein dikkat aayi, thodi der baad try karein.")


@bot.message_handler(commands=["quiz"])
def handle_quiz(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    cid = message.chat.id
    category = random.choice(QUIZ_CATEGORIES)
    avoid_list = "; ".join(recent_quizzes[cid][-15:])
    prompt = (
        f"Generate 1 interesting, 100% factually verified multiple-choice quiz question specifically about '{category}' in simple English. "
        f"Avoid cliché elementary questions (like Mercury/closest planet or Mars/Red Planet). "
        f"Do NOT repeat any of these recently asked questions: [{avoid_list}]. "
        f"Return a single JSON object with exact keys: "
        f'{{"question": "under 200 chars", "options": ["opt1", "opt2", "opt3", "opt4"], "correct": 0, "explanation": "under 160 chars"}}'
    )
    try:
        raw = ask_gemini(prompt, json_mode=True, temperature=0.95)
        data = parse_json_safe(raw)
        q = str(data["question"]).strip()[:250]
        opts = [str(o).strip()[:95] for o in data["options"] if str(o).strip()][:4]
        if len(opts) < 2:
            raise ValueError("Quiz options kam aaye")
        corr = int(data["correct"])
        if corr < 0 or corr >= len(opts):
            corr = 0
        exp = str(data.get("explanation", "")).strip()[:190]
        bot.send_poll(
            cid,
            question=q,
            options=opts,
            type="quiz",
            correct_option_id=corr,
            explanation=exp,
            is_anonymous=(message.chat.type != "private"),
        )
        recent_quizzes[cid].append(q)
        recent_quizzes[cid] = recent_quizzes[cid][-20:]
    except Exception as e:
        bot.reply_to(message, f"Quiz load karne mein dikkat aayi: {e}")


@bot.message_handler(commands=["post"])
def handle_post(message):
    if not is_admin(message.from_user):
        bot.reply_to(message, "Yeh command sirf @ObserveStatistics ke admin ke liye hai.")
        return
    topic = re.sub(r"^/post(@\w+)?", "", message.text or "", count=1).strip()
    if topic:
        topic_instruction = f"on the topic: {topic}"
    else:
        topic_instruction = f"sharing 1 astonishing, 100% verified fact in {random.choice(QUIZ_CATEGORIES)}"
    prompt = (
        f"Write a short, verified, crisp Telegram post for 'Observe Statistics' {topic_instruction}. "
        f"Include both English and Hindi (Devanagari) versions. Keep total length under 850 chars, no markdown **, no ask for likes/subscribes."
    )
    try:
        post_text = ask_gemini(prompt, temperature=0.85)
        safe_send_channel(CHANNEL_ID, f"{post_text}\n\n@ObserveStatistics")
        bot.reply_to(message, "✅ Post @ObserveStatistics par publish ho gaya!")
    except Exception as e:
        bot.reply_to(message, f"Post bhejne mein error aaya: {e}")


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return
    try:
        file_info = bot.get_file(message.photo[-1].file_id)
        img_bytes = bot.download_file(file_info.file_path)
        user_cap = (message.caption or "").strip()
        lang_rule = get_user_region_hint(message.from_user)
        prompt = (
            f"Analyze this image accurately and verify any numbers, charts, or claims shown. "
            f"User question: {user_cap if user_cap else 'Explain what is shown in this image.'}. "
            f"Reply in {lang_rule}. Keep it concise (under 600 chars), no markdown **."
        )
        ans = None
        for model_name in MODELS:
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=[
                        types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
                        prompt,
                    ],
                )
                if resp and resp.text:
                    ans = resp.text
                    break
            except Exception:
                continue
        if not ans:
            raise RuntimeError("No response from Gemini vision")
        bot.reply_to(message, clean_text(ans))
    except Exception:
        bot.reply_to(message, "Is photo ko abhi samajhne mein dikkat aayi, thodi der baad try karein.")


@bot.message_handler(func=lambda m: True, content_types=["text"])
def handle_all_text(message):
    if not message.text or message.text.startswith("/"):
        return

    chat_type = message.chat.type
    text = message.text.strip()

    if chat_type in ["group", "supergroup"]:
        is_reply_to_bot = (
            message.reply_to_message
            and message.reply_to_message.from_user
            and message.reply_to_message.from_user.is_bot
        )
        is_tagged = f"@{BOT_USERNAME.lower()}" in text.lower()
        is_channel_post_discussion = (
            message.reply_to_message
            and getattr(message.reply_to_message, "is_automatic_forward", False)
        )
        if not (is_reply_to_bot or is_tagged or is_channel_post_discussion):
            return

    if not check_quota(message.from_user):
        bot.reply_to(message, "Aaj ka free limit pura ho gaya hai. Kal phir try karein!")
        return

    uid = message.from_user.id
    history = chat_memory[uid][-4:]
    context_str = "\n".join(history)

    prompt = (
        f"You are Observer AI, the smart, friendly assistant for '@ObserveStatistics' (founded by Ayush). "
        f"Reply in the EXACT same language and script as the user's latest message (if Hinglish/Roman Hindi, reply in Roman Hindi; if Devanagari Hindi, reply in Devanagari; if English, reply in English). "
        f"If the user asks for an interactive clickable poll quiz, remind them to send the /quiz command. "
        f"Be factually accurate, warm, and concise (under 550 chars). Do not use markdown **.\n\n"
        f"Recent context:\n{context_str}\n\n"
        f"User message: {text}"
    )

    try:
        reply = clean_text(ask_gemini(prompt))
        chat_memory[uid].append(f"User: {text}")
        chat_memory[uid].append(f"AI: {reply}")
        chat_memory[uid] = chat_memory[uid][-10:]
        bot.reply_to(message, reply)
    except Exception:
        bot.reply_to(message, "Abhi network thoda busy hai, ek minute baad phir try karein.")


if __name__ == "__main__":
    threading.Thread(target=start_health_server, daemon=True).start()
    print("Observer AI Live Bot starting...")
    bot.infinity_polling(timeout=60, long_polling_timeout=60, skip_pending=True)
