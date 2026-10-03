import asyncio
import os
import re
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

from telethon import TelegramClient, events, Button, errors
from telethon.sessions import StringSession
from telethon.tl.types import PeerChannel

# FIX: Python 3.14 me automatic event loop nahi banta, isliye pehle khud banao
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

# =========================================================
# CONFIG (sab Render Environment Variables se aata hai)
# =========================================================
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
USER_SESSION = os.environ["USER_SESSION"]

# Sirf ye Telegram user IDs bot use kar sakte hain (comma separated)
ALLOWED_USERS = {
    int(x) for x in os.environ["ALLOWED_USERS"].split(",") if x.strip()
}

MAX_MESSAGES = int(os.environ.get("MAX_MESSAGES", "100"))
DELAY = float(os.environ.get("DELAY", "2.5"))
DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# user = aapka account (channels READ karta hai)
# bot  = bot token (aapko SEND karta hai)
user = TelegramClient(StringSession(USER_SESSION), API_ID, API_HASH)
bot = TelegramClient(StringSession(), API_ID, API_HASH)

running_tasks = {}


# =========================================================
# RENDER WEB SERVER (port check ke liye)
# =========================================================
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Telegram Bot is Running!")

    def log_message(self, format, *args):
        pass


def run_web_server():
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


# =========================================================
# BUTTONS
# =========================================================
MAIN_BUTTONS = [[
    Button.text("📥 Download", resize=True),
    Button.text("❓ Help", resize=True),
]]
STOP_BUTTON = [[Button.inline("🛑 Stop", data=b"stop_download")]]


def allowed(event):
    return event.sender_id in ALLOWED_USERS


# =========================================================
# LINK PARSER
# =========================================================
def parse_telegram_link(text):
    text = text.strip()

    # Private: t.me/c/4452825164/669  (ya t.me/c/ID/topic/669)
    m = re.search(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)?/(\d+)", text)
    if m:
        return PeerChannel(int(m.group(1))), int(m.group(2))

    # Public: t.me/HackWhiz/3457
    m = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]+)(?:/\d+)?/(\d+)", text)
    if m:
        return m.group(1), int(m.group(2))

    return None, None


# =========================================================
# HANDLERS
# =========================================================
@bot.on(events.NewMessage(pattern=r"^/start$"))
async def start_handler(event):
    if not allowed(event):
        return await event.reply(
            f"⛔ Access nahi hai.\nAapki ID: `{event.sender_id}`"
        )
    await event.reply(
        f"👋 **Welcome!**\n\nTelegram message link भेजें।\n"
        f"Bot उस message से शुरू करके अधिकतम **{MAX_MESSAGES}** "
        f"messages/files process करेगा।",
        buttons=MAIN_BUTTONS,
    )


@bot.on(events.NewMessage(func=lambda e: e.text == "❓ Help"))
async def help_handler(event):
    if not allowed(event):
        return
    await event.reply(
        "📖 **How to use**\n\n"
        "1. Message link भेजें (public या private).\n"
        "2. Bot अगले messages/files भेजेगा.\n"
        "3. बीच में 🛑 Stop दबा सकते हैं.\n\n"
        "Private channel तभी चलेगा जब आपका account उसमें joined हो."
    )


@bot.on(events.NewMessage(func=lambda e: e.text == "📥 Download"))
async def download_button_handler(event):
    if not allowed(event):
        return
    await event.reply(
        "📎 **Telegram message link भेजें।**\n\n"
        "`https://t.me/HackWhiz/3457`\n"
        "`https://t.me/c/4452825164/669`"
    )


@bot.on(events.CallbackQuery(data=b"stop_download"))
async def stop_download(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    task = running_tasks.get(event.sender_id)
    if task is None or task.done():
        return await event.answer("No download is running.", alert=True)
    await event.answer("Stopping...")
    task.cancel()


# =========================================================
# PROCESS MESSAGES
# =========================================================
async def fetch_one(chat, msg_id, target_chat):
    """Return 'sent' or 'skipped'."""
    message = await user.get_messages(chat, ids=msg_id)
    if not message:
        return "skipped"

    if message.media:
        path = None
        try:
            path = await user.download_media(message, file=DOWNLOAD_DIR + "/")
            if not path:
                return "skipped"
            await bot.send_file(
                target_chat, path, caption=message.text or ""
            )
            return "sent"
        finally:
            if path and os.path.exists(path):
                os.remove(path)

    if message.text:
        await bot.send_message(target_chat, message.text)
        return "sent"

    return "skipped"


async def process_messages(event, chat, start_id, status):
    processed = sent = skipped = 0
    first_error_shown = False

    try:
        for i in range(MAX_MESSAGES):
            current_id = start_id + i
            processed += 1

            try:
                try:
                    result = await fetch_one(chat, current_id, event.chat_id)
                except errors.FloodWaitError as fw:
                    await asyncio.sleep(fw.seconds + 1)
                    result = await fetch_one(chat, current_id, event.chat_id)

                if result == "sent":
                    sent += 1
                else:
                    skipped += 1

            except asyncio.CancelledError:
                raise
            except Exception as error:
                skipped += 1
                print(f"Message {current_id} failed: "
                      f"{type(error).__name__}: {error}")
                if not first_error_shown:
                    first_error_shown = True
                    try:
                        await event.reply(
                            f"⚠️ Error: `{type(error).__name__}: {str(error)[:300]}`"
                        )
                    except Exception:
                        pass

            if processed == 1 or processed % 5 == 0:
                try:
                    await status.edit(
                        f"🚀 **Downloading...**\n\n"
                        f"📊 Processed: **{processed}/{MAX_MESSAGES}**\n"
                        f"📁 Sent: **{sent}**\n"
                        f"⏭ Skipped: **{skipped}**",
                        buttons=STOP_BUTTON,
                    )
                except Exception:
                    pass

            await asyncio.sleep(DELAY)

        await status.edit(
            f"✅ **Download Completed!**\n\n"
            f"📊 Processed: **{processed}**\n"
            f"📁 Sent: **{sent}**\n"
            f"⏭ Skipped: **{skipped}**"
        )

    except asyncio.CancelledError:
        try:
            await status.edit(
                f"🛑 **Download Stopped!**\n\n"
                f"📊 Processed: **{processed}**\n"
                f"📁 Sent: **{sent}**\n"
                f"⏭ Skipped: **{skipped}**"
            )
        except Exception:
            pass
        raise

    except Exception as error:
        print("Download error:", type(error).__name__, error)
        try:
            await status.edit(f"❌ **Error**\n\n`{str(error)[:500]}`")
        except Exception:
            pass


@bot.on(events.NewMessage(pattern=r"^(?:https?://)?t\.me/"))
async def link_handler(event):
    if not allowed(event):
        return await event.reply("⛔ Access nahi hai.")

    user_id = event.sender_id
    old = running_tasks.get(user_id)
    if old and not old.done():
        return await event.reply("⚠️ **Download already running!**\n\nपहले 🛑 Stop दबाएँ।")

    chat, message_id = parse_telegram_link(event.text)
    if chat is None:
        return await event.reply("❌ Invalid Telegram link.")

    status = await event.reply(
        f"🚀 **Downloading Started!**\n\nPreparing next {MAX_MESSAGES} messages...",
        buttons=STOP_BUTTON,
    )

    task = asyncio.create_task(
        process_messages(event, chat, message_id, status)
    )
    running_tasks[user_id] = task

    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        if running_tasks.get(user_id) is task:
            del running_tasks[user_id]


# =========================================================
# MAIN
# =========================================================
async def main():
    print("🚀 Starting...")
    await user.start()
    await user.get_dialogs()  # private channels ka cache bharne ke liye
    await bot.start(bot_token=BOT_TOKEN)
    print("✅ Connected!")
    await bot.run_until_disconnected()


if __name__ == "__main__":
    threading.Thread(target=run_web_server, daemon=True).start()
    # FIX: asyncio.run() naya loop banata hai; upar wala hi loop use karo
    loop.run_until_complete(main())
    
