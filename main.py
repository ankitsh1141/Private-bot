import asyncio
import json
import os
import re
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

from telethon import TelegramClient, events, Button, errors
from telethon.sessions import StringSession
from telethon.tl.types import PeerChannel, InputPeerChannel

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

ALLOWED_USERS = {
    int(x) for x in os.environ["ALLOWED_USERS"].split(",") if x.strip()
}

MAX_MESSAGES = int(os.environ.get("MAX_MESSAGES", "100"))
DELAY = float(os.environ.get("DELAY", "2.5"))
DOWNLOAD_DIR = "downloads"
SETTINGS_FILE = "settings.json"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

user = TelegramClient(StringSession(USER_SESSION), API_ID, API_HASH)
bot = TelegramClient(StringSession(), API_ID, API_HASH)

running_tasks = {}   # user_id -> task
pause_events = {}    # user_id -> asyncio.Event (set = chal raha, clear = paused)
status_msgs = {}     # user_id -> status message
waiting_channel = set()  # jo users channel ID/link bhejne wale hain


# =========================================================
# SETTINGS (destination channel save/load)
# =========================================================
def load_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(data):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("Settings save failed:", e)


settings = load_settings()


def get_channel_info(user_id):
    return settings.get(str(user_id), {}).get("channel")


def get_dest(user_id):
    info = get_channel_info(user_id)
    if not info:
        return None
    return InputPeerChannel(info["id"], info["hash"])


def set_channel(user_id, entity):
    settings.setdefault(str(user_id), {})["channel"] = {
        "id": entity.id,
        "hash": entity.access_hash,
        "title": getattr(entity, "title", str(entity.id)),
    }
    save_settings(settings)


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
# BUTTONS (reply keyboard = permanent)
# =========================================================
BTN_DOWNLOAD = "📥 Download"
BTN_HELP = "❓ Help"
BTN_VIEW = "📺 View Channel"
BTN_ADD = "➕ Add Channel"
BTN_CHANGE = "🔄 Change Channel"
BTN_STOP = "🛑 Stop"
BTN_RESUME = "▶️ Resume"
BTN_END = "⏹ End"

ALL_BUTTON_TEXTS = {
    BTN_DOWNLOAD, BTN_HELP, BTN_VIEW, BTN_ADD,
    BTN_CHANGE, BTN_STOP, BTN_RESUME, BTN_END,
}

MAIN_BUTTONS = [
    [Button.text(BTN_DOWNLOAD, resize=True), Button.text(BTN_HELP, resize=True)],
    [Button.text(BTN_VIEW, resize=True), Button.text(BTN_ADD, resize=True),
     Button.text(BTN_CHANGE, resize=True)],
    [Button.text(BTN_STOP, resize=True), Button.text(BTN_RESUME, resize=True),
     Button.text(BTN_END, resize=True)],
]


def running_buttons(user_id):
    ev = pause_events.get(user_id)
    if ev is not None and not ev.is_set():
        return [[Button.inline("▶️ Resume", data=b"resume_download"),
                 Button.inline("⏹ End", data=b"end_download")]]
    return [[Button.inline("🛑 Stop", data=b"stop_download"),
             Button.inline("⏹ End", data=b"end_download")]]


def allowed(event):
    return event.sender_id in ALLOWED_USERS


# =========================================================
# LINK PARSER
# =========================================================
def parse_telegram_link(text):
    text = text.strip()

    m = re.search(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)?/(\d+)", text)
    if m:
        return PeerChannel(int(m.group(1))), int(m.group(2))

    m = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]+)(?:/\d+)?/(\d+)", text)
    if m:
        return m.group(1), int(m.group(2))

    return None, None


# =========================================================
# BASIC HANDLERS
# =========================================================
@bot.on(events.NewMessage(pattern=r"^/start$"))
async def start_handler(event):
    if not allowed(event):
        return await event.reply(
            f"⛔ Access nahi hai.\nAapki ID: `{event.sender_id}`"
        )
    await event.reply(
        f"👋 **Welcome!**\n\n"
        f"1️⃣ Pehle **{BTN_ADD}** se destination channel add karo.\n"
        f"2️⃣ Phir Telegram message link bhejo.\n\n"
        f"Bot us message se shuru karke maximum **{MAX_MESSAGES}** "
        f"messages/files aapke channel me bhejega.",
        buttons=MAIN_BUTTONS,
    )


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_HELP))
async def help_handler(event):
    if not allowed(event):
        return
    waiting_channel.discard(event.sender_id)
    await event.reply(
        "📖 **How to use**\n\n"
        "1. **Add Channel** se wo channel add karo jisme files bhejni hain "
        "(bot ko us channel me **admin** banao).\n"
        "2. Message link bhejo (public ya private).\n"
        "3. Files aapke channel me jayengi.\n"
        "4. **Stop** = pause, **Resume** = dobara chalu, **End** = poora band.\n"
        "5. **View Channel** se current channel dekho, **Change Channel** se badlo.\n\n"
        "Private source channel tabhi chalega jab aapka account usme joined ho.",
        buttons=MAIN_BUTTONS,
    )


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_DOWNLOAD))
async def download_button_handler(event):
    if not allowed(event):
        return
    waiting_channel.discard(event.sender_id)
    if not get_channel_info(event.sender_id):
        return await event.reply(
            "⚠️ Pehle destination channel add karo.",
            buttons=[[Button.inline("➕ Add Channel", data=b"add_channel")]],
        )
    await event.reply(
        "📎 **Telegram message link भेजें।**\n\n"
        "`https://t.me/HackWhiz/3457`\n"
        "`https://t.me/c/4452825164/669`"
    )


# =========================================================
# CHANNEL HANDLERS
# =========================================================
async def ask_for_channel(event_or_cb, user_id, changing=False):
    waiting_channel.add(user_id)
    text = (
        ("🔄 **Naya channel set karo.**\n\n" if changing else
         "➕ **Destination channel add karo.**\n\n")
        + "Ye 3 me se kuch bhi bhejo:\n"
        "• Us channel ka koi message **forward** karo (sabse easy, private ke liye best)\n"
        "• Channel ka `@username` ya `t.me/username`\n"
        "• Channel ID jaise `-1001234567890`\n\n"
        "⚠️ Bot us channel me **admin** hona chahiye (Post Messages permission ke saath)."
    )
    await bot.send_message(user_id, text)


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_VIEW))
async def view_channel_handler(event):
    if not allowed(event):
        return
    waiting_channel.discard(event.sender_id)
    info = get_channel_info(event.sender_id)
    if info:
        await event.reply(
            f"📺 **Current Channel**\n\n"
            f"Name: **{info['title']}**\n"
            f"ID: `-100{info['id']}`",
            buttons=[[Button.inline("🔄 Change Channel", data=b"change_channel")]],
        )
    else:
        await event.reply(
            "❌ Abhi koi channel add nahi hai.",
            buttons=[[Button.inline("➕ Add Channel", data=b"add_channel")]],
        )


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_ADD))
async def add_channel_handler(event):
    if not allowed(event):
        return
    info = get_channel_info(event.sender_id)
    if info:
        return await event.reply(
            f"ℹ️ Channel pehle se added hai: **{info['title']}**\n"
            f"Badalne ke liye **{BTN_CHANGE}** dabao.",
            buttons=[[Button.inline("🔄 Change Channel", data=b"change_channel")]],
        )
    await ask_for_channel(event, event.sender_id)


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_CHANGE))
async def change_channel_handler(event):
    if not allowed(event):
        return
    await ask_for_channel(event, event.sender_id, changing=True)


@bot.on(events.CallbackQuery(data=b"add_channel"))
async def add_channel_cb(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    await event.answer()
    await ask_for_channel(event, event.sender_id)


@bot.on(events.CallbackQuery(data=b"change_channel"))
async def change_channel_cb(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    await event.answer()
    await ask_for_channel(event, event.sender_id, changing=True)


async def resolve_channel(event):
    """Forward / @username / link / ID se channel entity nikalo."""
    # 1) Forwarded message
    fwd = getattr(event.message, "forward", None)
    if fwd is not None:
        chat = getattr(fwd, "chat", None)
        if chat is not None and getattr(chat, "access_hash", None):
            return chat
        raise ValueError("Forward se channel nahi mila. Channel ka @username ya ID bhejo.")

    text = (event.text or "").strip()

    # 2) Private link t.me/c/ID/...
    m = re.search(r"t\.me/c/(\d+)", text)
    if m:
        return await bot.get_entity(PeerChannel(int(m.group(1))))

    # 3) Invite link
    if re.search(r"t\.me/(\+|joinchat)", text):
        raise ValueError("Invite link kaam nahi karega. Channel ka koi message forward karo.")

    # 4) Public link / @username
    m = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{4,})", text)
    if m:
        return await bot.get_entity(m.group(1))

    # 5) Numeric ID (-100xxxxxxxxxx ya xxxxxxxxxx)
    if re.fullmatch(r"-?\d+", text):
        raw = text[4:] if text.startswith("-100") else text.lstrip("-")
        return await bot.get_entity(PeerChannel(int(raw)))

    raise ValueError("Samajh nahi aaya. Forward, @username ya channel ID bhejo.")


@bot.on(events.NewMessage(
    func=lambda e: e.sender_id in waiting_channel
    and (e.text or "") not in ALL_BUTTON_TEXTS
    and not (e.text or "").startswith("/")
))
async def channel_input_handler(event):
    if not allowed(event):
        return
    user_id = event.sender_id
    try:
        entity = await resolve_channel(event)
        if not getattr(entity, "access_hash", None):
            raise ValueError("Ye channel nahi lag raha (group/user ho sakta hai).")

        # bot admin hai ya nahi check
        warn = ""
        try:
            me = await bot.get_me()
            perms = await bot.get_permissions(entity, me)
            if not perms.is_admin:
                return await event.reply(
                    "❌ Bot is channel me **admin nahi** hai.\n"
                    "Bot ko admin banao (Post Messages ON) aur dobara bhejo."
                )
        except Exception:
            warn = "\n\n⚠️ Admin status check nahi ho paya. Agar files na jayein to bot ko admin banao."

        set_channel(user_id, entity)
        waiting_channel.discard(user_id)
        await event.reply(
            f"✅ **Channel set ho gaya!**\n\n"
            f"Name: **{getattr(entity, 'title', entity.id)}**\n"
            f"Ab link bhejo, files isi channel me jayengi.{warn}",
            buttons=MAIN_BUTTONS,
        )
    except Exception as e:
        await event.reply(
            f"❌ Channel add nahi hua.\n\n`{type(e).__name__}: {str(e)[:300]}`\n\n"
            f"Dobara try karo, ya channel ka koi message forward karo."
        )


# =========================================================
# STOP / RESUME / END
# =========================================================
async def do_pause(user_id):
    task = running_tasks.get(user_id)
    ev = pause_events.get(user_id)
    if task is None or task.done() or ev is None:
        return "No download is running."
    if not ev.is_set():
        return "Already paused."
    ev.clear()
    st = status_msgs.get(user_id)
    if st:
        try:
            await st.edit(
                "⏸ **Paused!**\n\nAbhi wali file poori hone ke baad ruk jayega.\n"
                "Aage badhne ke liye ▶️ Resume dabao.",
                buttons=running_buttons(user_id),
            )
        except Exception:
            pass
    return "Pausing..."


async def do_resume(user_id):
    task = running_tasks.get(user_id)
    ev = pause_events.get(user_id)
    if task is None or task.done() or ev is None:
        return "No download is running."
    if ev.is_set():
        return "Already running."
    ev.set()
    return "Resumed!"


async def do_end(user_id):
    task = running_tasks.get(user_id)
    if task is None or task.done():
        return "No download is running."
    ev = pause_events.get(user_id)
    if ev is not None:
        ev.set()  # paused ho to bhi cancel chale
    task.cancel()
    return "Ending..."


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_STOP))
async def stop_btn(event):
    if allowed(event):
        await event.reply(await do_pause(event.sender_id))


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_RESUME))
async def resume_btn(event):
    if allowed(event):
        await event.reply(await do_resume(event.sender_id))


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_END))
async def end_btn(event):
    if allowed(event):
        await event.reply(await do_end(event.sender_id))


@bot.on(events.CallbackQuery(data=b"stop_download"))
async def stop_cb(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    await event.answer(await do_pause(event.sender_id))


@bot.on(events.CallbackQuery(data=b"resume_download"))
async def resume_cb(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    await event.answer(await do_resume(event.sender_id))


@bot.on(events.CallbackQuery(data=b"end_download"))
async def end_cb(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    await event.answer(await do_end(event.sender_id))


# =========================================================
# PROCESS MESSAGES
# =========================================================
async def fetch_one(chat, msg_id, target_chat):
    """Return 'sent' or 'skipped'."""
    message = await user.get_messages(chat, ids=msg_id)
    if not message:
        return "skipped"

    path = None
    try:
        # link preview (webpage) ko media na samjho, sirf text bhejo
        if message.media and not getattr(message.media, "webpage", None):
            path = await user.download_media(message, file=DOWNLOAD_DIR + "/")
        if path:
            await bot.send_file(target_chat, path, caption=message.text or "")
            return "sent"
        if message.text:
            await bot.send_message(target_chat, message.text)
            return "sent"
        return "skipped"
    finally:
        if path and os.path.exists(path):
            os.remove(path)


async def process_messages(event, chat, start_id, status, dest, dest_title):
    user_id = event.sender_id
    pause = pause_events[user_id]
    processed = sent = skipped = 0
    first_error_shown = False

    try:
        for i in range(MAX_MESSAGES):
            # Pause ho to yahan ruk jao
            await pause.wait()

            current_id = start_id + i
            processed += 1

            try:
                try:
                    result = await fetch_one(chat, current_id, dest)
                except errors.FloodWaitError as fw:
                    await asyncio.sleep(fw.seconds + 1)
                    result = await fetch_one(chat, current_id, dest)

                if result == "sent":
                    sent += 1
                else:
                    skipped += 1

            except asyncio.CancelledError:
                raise
            except errors.ChannelPrivateError:
                skipped += 1
                if not first_error_shown:
                    first_error_shown = True
                    try:
                        await event.reply(
                            "⚠️ Account source channel me joined nahi hai "
                            "ya access nahi hai."
                        )
                    except Exception:
                        pass
            except (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError):
                skipped += 1
                if not first_error_shown:
                    first_error_shown = True
                    try:
                        await event.reply(
                            "⚠️ Bot destination channel me post nahi kar pa raha. "
                            "Bot ko admin banao (Post Messages ON)."
                        )
                    except Exception:
                        pass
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
                        f"📺 Channel: **{dest_title}**\n"
                        f"📊 Processed: **{processed}/{MAX_MESSAGES}**\n"
                        f"📁 Sent: **{sent}**\n"
                        f"⏭ Skipped: **{skipped}**",
                        buttons=running_buttons(user_id),
                    )
                except Exception:
                    pass

            await asyncio.sleep(DELAY)

        await status.edit(
            f"✅ **Download Completed!**\n\n"
            f"📺 Channel: **{dest_title}**\n"
            f"📊 Processed: **{processed}**\n"
            f"📁 Sent: **{sent}**\n"
            f"⏭ Skipped: **{skipped}**"
        )

    except asyncio.CancelledError:
        try:
            await status.edit(
                f"⏹ **Download Ended!**\n\n"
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

    # Agar channel add karne ka wait chal raha hai to ye link channel ke liye hai
    if user_id in waiting_channel:
        return

    old = running_tasks.get(user_id)
    if old and not old.done():
        return await event.reply(
            "⚠️ **Download already running!**\n\nपहले ⏹ End दबाएँ।"
        )

    dest = get_dest(user_id)
    if dest is None:
        return await event.reply(
            "⚠️ Pehle destination channel add karo.",
            buttons=[[Button.inline("➕ Add Channel", data=b"add_channel")]],
        )

    chat, message_id = parse_telegram_link(event.text)
    if chat is None:
        return await event.reply("❌ Invalid Telegram link.")

    dest_title = get_channel_info(user_id)["title"]

    pause_events[user_id] = asyncio.Event()
    pause_events[user_id].set()

    status = await event.reply(
        f"🚀 **Downloading Started!**\n\n"
        f"📺 Channel: **{dest_title}**\n"
        f"Preparing next {MAX_MESSAGES} messages...",
        buttons=running_buttons(user_id),
    )
    status_msgs[user_id] = status

    task = asyncio.create_task(
        process_messages(event, chat, message_id, status, dest, dest_title)
    )
    running_tasks[user_id] = task

    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        if running_tasks.get(user_id) is task:
            del running_tasks[user_id]
        pause_events.pop(user_id, None)
        status_msgs.pop(user_id, None)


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
    loop.run_until_complete(main())
