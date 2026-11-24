import asyncio
import json
import os
import re
import shutil
import threading
import time
import urllib.request
from http.server import HTTPServer, BaseHTTPRequestHandler

# =========================================================
# RENDER WEB SERVER (sabse upar, taaki port hamesha khule)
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


def keep_alive():
    """Render free tier sleep na ho, isliye apne aap ko ping karta hai."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(url, timeout=20).read()
        except Exception:
            pass


threading.Thread(target=run_web_server, daemon=True).start()
threading.Thread(target=keep_alive, daemon=True).start()

# =========================================================
# TELETHON
# =========================================================
from telethon import TelegramClient, events, Button, errors
from telethon.sessions import StringSession
from telethon.tl.types import PeerChannel, InputPeerChannel

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

# =========================================================
# CONFIG (Render Environment Variables)
# =========================================================
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
USER_SESSION = os.environ["USER_SESSION"]

ALLOWED_USERS = {
    int(x) for x in os.environ["ALLOWED_USERS"].split(",") if x.strip()
}

MAX_MESSAGES = int(os.environ.get("MAX_MESSAGES", "100"))
DELAY = float(os.environ.get("DELAY", "0.5"))
# Ek saath kitni files (1 = order me, 3 = fast, max 5)
PARALLEL = max(1, min(int(os.environ.get("PARALLEL", "3")), 5))
# "user" = aapka account upload karega (fast), "bot" = bot upload karega
SEND_MODE = os.environ.get("SEND_MODE", "user").lower()
if SEND_MODE not in ("user", "bot"):
    SEND_MODE = "user"

DOWNLOAD_DIR = "downloads"
SETTINGS_FILE = os.environ.get("SETTINGS_FILE", "settings.json")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

user = TelegramClient(StringSession(USER_SESSION), API_ID, API_HASH)
bot = TelegramClient(StringSession(), API_ID, API_HASH)

running_tasks = {}       # user_id -> asyncio.Task
ctxs = {}                # user_id -> job context (progress, pause, status msg)
waiting_channel = set()  # jo users channel bhejne wale hain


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


def set_channel(user_id, ent, bot_ent, user_ent):
    settings.setdefault(str(user_id), {})["channel"] = {
        "id": ent.id,
        "title": getattr(ent, "title", str(ent.id)),
        "bot_hash": getattr(bot_ent, "access_hash", None),
        "user_hash": getattr(user_ent, "access_hash", None),
    }
    save_settings(settings)


def get_dest(user_id):
    """(client, InputPeer) return karta hai. Peer None ho to hash missing hai."""
    info = get_channel_info(user_id)
    if not info:
        return None, None
    if SEND_MODE == "bot":
        client, h = bot, info.get("bot_hash")
    else:
        client, h = user, info.get("user_hash")
    if not h:
        return client, None
    return client, InputPeerChannel(info["id"], h)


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
    ctx = ctxs.get(user_id)
    if ctx is not None and not ctx["pause"].is_set():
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

    # Private: t.me/c/4452825164/669 (ya t.me/c/ID/topic/669)
    m = re.search(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+)?/(\d+)", text)
    if m:
        return PeerChannel(int(m.group(1))), int(m.group(2))

    # Public: t.me/HackWhiz/3457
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
    waiting_channel.discard(event.sender_id)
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
    who = "aapka account" if SEND_MODE == "user" else "bot"
    await event.reply(
        "📖 **How to use**\n\n"
        "1. **Add Channel** se wo channel add karo jisme files bhejni hain "
        f"({who} us channel me **admin** hona chahiye).\n"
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
async def ask_for_channel(user_id, changing=False):
    waiting_channel.add(user_id)
    who = "Aapka account" if SEND_MODE == "user" else "Bot"
    text = (
        ("🔄 **Naya channel set karo.**\n\n" if changing else
         "➕ **Destination channel add karo.**\n\n")
        + "Ye 3 me se kuch bhi bhejo:\n"
        "• Us channel ka koi message **forward** karo (sabse easy)\n"
        "• Channel ka `@username` ya `t.me/username`\n"
        "• Channel ID jaise `-1001234567890`\n\n"
        f"⚠️ {who} us channel me **admin** hona chahiye (Post Messages ON)."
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
            f"ID: `-100{info['id']}`\n"
            f"Upload by: **{SEND_MODE}**",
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
    await ask_for_channel(event.sender_id)


@bot.on(events.NewMessage(func=lambda e: e.text == BTN_CHANGE))
async def change_channel_handler(event):
    if not allowed(event):
        return
    await ask_for_channel(event.sender_id, changing=True)


@bot.on(events.CallbackQuery(data=b"add_channel"))
async def add_channel_cb(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    await event.answer()
    await ask_for_channel(event.sender_id)


@bot.on(events.CallbackQuery(data=b"change_channel"))
async def change_channel_cb(event):
    if not allowed(event):
        return await event.answer("No access", alert=True)
    await event.answer()
    await ask_for_channel(event.sender_id, changing=True)


async def try_get(client, ref):
    try:
        return await client.get_entity(ref)
    except Exception:
        return None


async def resolve_channel(event):
    """Forward / link / @username / ID se channel nikalo.
    Return: (entity, bot_entity, user_entity)"""
    text = (event.text or "").strip()
    bot_ent = None
    ref = None

    fwd = getattr(event.message, "forward", None)
    if fwd is not None:
        chat = getattr(fwd, "chat", None)
        if chat is None or not getattr(chat, "access_hash", None):
            raise ValueError(
                "Forward se channel nahi mila (Hide sender ON ho sakta hai). "
                "Channel ka @username ya ID bhejo."
            )
        bot_ent = chat
        ref = PeerChannel(chat.id)
    else:
        m = re.search(r"t\.me/c/(\d+)", text)
        if m:
            ref = PeerChannel(int(m.group(1)))
        elif re.search(r"t\.me/(\+|joinchat)", text):
            raise ValueError(
                "Invite link kaam nahi karega. Channel ka koi message forward karo."
            )
        elif re.fullmatch(r"-?\d+", text):
            raw = text[4:] if text.startswith("-100") else text.lstrip("-")
            ref = PeerChannel(int(raw))
        else:
            m = re.search(r"(?:t\.me/|@)([A-Za-z0-9_]{4,})", text)
            if m:
                ref = m.group(1)
            else:
                raise ValueError(
                    "Samajh nahi aaya. Forward, @username ya channel ID bhejo."
                )

    if bot_ent is None:
        bot_ent = await try_get(bot, ref)

    uref = PeerChannel(bot_ent.id) if bot_ent is not None else ref
    user_ent = await try_get(user, uref)
    if user_ent is None:
        # shayad channel baad me join kiya, cache refresh karo
        try:
            await user.get_dialogs()
        except Exception:
            pass
        user_ent = await try_get(user, uref)

    ent = bot_ent or user_ent
    if ent is None or not getattr(ent, "access_hash", None):
        raise ValueError(
            "Channel nahi mila. Channel ka koi message forward karo, "
            "aur dhyan rakho ki account/bot us channel me ho."
        )
    if bot_ent is None and user_ent is not None:
        bot_ent = None  # bot ka hash nahi mila (SEND_MODE=bot me error dega)
    return ent, bot_ent, user_ent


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
        ent, bot_ent, user_ent = await resolve_channel(event)

        if SEND_MODE == "bot":
            sender, sender_ent = bot, bot_ent
            if sender_ent is None:
                raise ValueError(
                    "Bot is channel ko dekh nahi pa raha. Bot ko channel me admin "
                    "banao, phir channel ka koi message yahan forward karo."
                )
        else:
            sender, sender_ent = user, user_ent
            if sender_ent is None:
                raise ValueError(
                    "Aapka account is channel me joined nahi hai. "
                    "Account ko channel me add/admin karo."
                )

        warn = ""
        try:
            perms = await sender.get_permissions(sender_ent, "me")
            if not (perms.is_admin or perms.is_creator):
                who = "Bot" if SEND_MODE == "bot" else "Aapka account"
                return await event.reply(
                    f"❌ {who} is channel me **admin nahi** hai.\n"
                    "Admin banao (Post Messages ON) aur dobara bhejo."
                )
        except Exception:
            warn = ("\n\n⚠️ Admin status check nahi ho paya. "
                    "Agar files na jayein to admin permission check karo.")

        set_channel(user_id, ent, bot_ent, user_ent)
        waiting_channel.discard(user_id)
        await event.reply(
            f"✅ **Channel set ho gaya!**\n\n"
            f"Name: **{getattr(ent, 'title', ent.id)}**\n"
            f"Ab link bhejo, files isi channel me jayengi.{warn}",
            buttons=MAIN_BUTTONS,
        )
    except Exception as e:
        await event.reply(
            f"❌ Channel add nahi hua.\n\n`{type(e).__name__}: {str(e)[:300]}`\n\n"
            f"Dobara try karo, ya channel ka koi message forward karo."
        )


# =========================================================
# STATUS / PROGRESS
# =========================================================
def bar(done, total, width=10):
    filled = int(width * done / total) if total else 0
    return "▓" * filled + "░" * (width - filled)


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 60:02d}:{sec % 60:02d}"


def render_status(ctx, final=None):
    done, total = ctx["processed"], ctx["total"]
    if final:
        head = final
    elif not ctx["pause"].is_set():
        head = "⏸ **Paused**"
    else:
        head = "🚀 **Downloading...**"

    elapsed = time.time() - ctx["started"]
    text = (
        f"{head}\n\n"
        f"📺 Channel: **{ctx['title']}**\n"
        f"{bar(done, total)} {done}/{total}\n"
        f"📁 Sent: **{ctx['sent']}**\n"
        f"⏭ Skipped: **{ctx['skipped']}**\n"
        f"❌ Failed: **{len(ctx['failed'])}**\n"
        f"⏱ Time: **{fmt_time(elapsed)}**"
    )
    if not final and done > 0:
        eta = elapsed / done * (total - done)
        text += f"  |  ETA: **{fmt_time(eta)}**"
    if final and ctx["failed"]:
        ids = ", ".join(str(i) for i in ctx["failed"][:20])
        text += f"\n\nFailed IDs: `{ids}`"
    return text


async def refresh_status(user_id):
    ctx = ctxs.get(user_id)
    if not ctx:
        return
    try:
        await ctx["status"].edit(
            render_status(ctx), buttons=running_buttons(user_id)
        )
    except Exception:
        pass


async def updater(user_id):
    while True:
        await asyncio.sleep(5)
        await refresh_status(user_id)


# =========================================================
# STOP (pause) / RESUME / END
# =========================================================
async def do_pause(user_id):
    task = running_tasks.get(user_id)
    ctx = ctxs.get(user_id)
    if task is None or task.done() or ctx is None:
        return "No download is running."
    if not ctx["pause"].is_set():
        return "Already paused."
    ctx["pause"].clear()
    await refresh_status(user_id)
    return "Paused (chal rahi files poori hone ke baad ruk jayega)"


async def do_resume(user_id):
    task = running_tasks.get(user_id)
    ctx = ctxs.get(user_id)
    if task is None or task.done() or ctx is None:
        return "No download is running."
    if ctx["pause"].is_set():
        return "Already running."
    ctx["pause"].set()
    await refresh_status(user_id)
    return "Resumed!"


async def do_end(user_id):
    task = running_tasks.get(user_id)
    ctx = ctxs.get(user_id)
    if task is None or task.done():
        return "No download is running."
    if ctx is not None:
        ctx["pause"].set()  # paused ho to bhi cancel chale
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
# TRANSFER (download from source -> upload to destination)
# =========================================================
async def transfer(chat, msg_id, dest_client, dest, job_dir):
    """Return 'sent' or 'skipped'."""
    message = await user.get_messages(chat, ids=msg_id)
    if not message:
        return "skipped"

    raw = message.raw_text or ""
    ents = message.entities
    path = None
    mdir = os.path.join(job_dir, str(msg_id))

    try:
        # sirf photo/document (video, audio, file) download karo.
        # link preview, poll, location waghera ko media nahi maante.
        t0 = t1 = time.time()
        if message.photo or message.document:
            os.makedirs(mdir, exist_ok=True)
            t0 = time.time()
            path = await user.download_media(message, file=mdir + os.sep)
            t1 = time.time()

        if path:
            if len(raw) <= 1024:
                await dest_client.send_file(
                    dest, path,
                    caption=raw,
                    formatting_entities=ents,
                    supports_streaming=True,
                )
            else:
                # caption limit se bada text alag message me
                await dest_client.send_file(dest, path, supports_streaming=True)
                await dest_client.send_message(
                    dest, raw, formatting_entities=ents, link_preview=False
                )
            # SPEED LOG (Render Logs me dikhega)
            t2 = time.time()
            try:
                mb = os.path.getsize(path) / 1048576
                print(
                    f"ID {msg_id}: {mb:.1f}MB | "
                    f"down {t1 - t0:.1f}s ({mb / max(t1 - t0, 0.1):.2f} MB/s) | "
                    f"up {t2 - t1:.1f}s ({mb / max(t2 - t1, 0.1):.2f} MB/s)",
                    flush=True,
                )
            except Exception:
                pass
            return "sent"

        if raw:
            await dest_client.send_message(
                dest, raw, formatting_entities=ents, link_preview=False
            )
            return "sent"

        return "skipped"
    finally:
        shutil.rmtree(mdir, ignore_errors=True)


async def transfer_retry(chat, msg_id, dest_client, dest, job_dir):
    for attempt in range(4):
        try:
            return await transfer(chat, msg_id, dest_client, dest, job_dir)
        except errors.FloodWaitError as fw:
            if attempt == 3:
                raise
            await asyncio.sleep(fw.seconds + 1)
        except (ConnectionError, TimeoutError, OSError):
            if attempt == 3:
                raise
            await asyncio.sleep(2)


async def report_error(event, ctx, text):
    if ctx["error_shown"]:
        return
    ctx["error_shown"] = True
    try:
        await event.reply(text)
    except Exception:
        pass


async def process_messages(event, chat, start_id, ctx, dest_client, dest):
    user_id = event.sender_id
    sem = asyncio.Semaphore(PARALLEL)
    job_dir = os.path.join(DOWNLOAD_DIR, f"{user_id}_{int(time.time())}")
    os.makedirs(job_dir, exist_ok=True)

    async def worker(msg_id):
        async with sem:
            await ctx["pause"].wait()
            if ctx["fatal"]:
                return
            try:
                result = await transfer_retry(
                    chat, msg_id, dest_client, dest, job_dir
                )
                if result == "sent":
                    ctx["sent"] += 1
                else:
                    ctx["skipped"] += 1
            except asyncio.CancelledError:
                raise
            except errors.ChannelPrivateError:
                ctx["fatal"] = ("Account/bot channel me joined nahi hai "
                                "ya access nahi hai.")
                await report_error(event, ctx, f"⚠️ {ctx['fatal']}")
            except (errors.ChatAdminRequiredError,
                    errors.ChatWriteForbiddenError):
                ctx["fatal"] = ("Destination channel me post nahi kar pa raha. "
                                "Admin banao (Post Messages ON).")
                await report_error(event, ctx, f"⚠️ {ctx['fatal']}")
            except Exception as error:
                ctx["failed"].append(msg_id)
                print(f"Message {msg_id} failed: "
                      f"{type(error).__name__}: {error}")
                await report_error(
                    event, ctx,
                    f"⚠️ Error: `{type(error).__name__}: {str(error)[:300]}`"
                )
            ctx["processed"] += 1
            await asyncio.sleep(DELAY)

    tasks = [
        asyncio.create_task(worker(start_id + i)) for i in range(ctx["total"])
    ]
    upd = asyncio.create_task(updater(user_id))

    try:
        await asyncio.gather(*tasks)
        if ctx["fatal"]:
            final = f"🛑 **Stopped due to error**\n{ctx['fatal']}"
        else:
            final = "✅ **Download Completed!**"
        await ctx["status"].edit(render_status(ctx, final=final))

    except asyncio.CancelledError:
        for t in tasks:
            t.cancel()
        try:
            await ctx["status"].edit(
                render_status(ctx, final="⏹ **Download Ended!**")
            )
        except Exception:
            pass
        raise

    except Exception as error:
        print("Download error:", type(error).__name__, error)
        try:
            await ctx["status"].edit(f"❌ **Error**\n\n`{str(error)[:500]}`")
        except Exception:
            pass

    finally:
        upd.cancel()
        shutil.rmtree(job_dir, ignore_errors=True)


@bot.on(events.NewMessage(pattern=r"^(?:https?://)?t\.me/"))
async def link_handler(event):
    if not allowed(event):
        return await event.reply("⛔ Access nahi hai.")

    user_id = event.sender_id

    # Channel add karne ka wait chal raha hai to ye link channel ke liye hai
    if user_id in waiting_channel:
        return

    old = running_tasks.get(user_id)
    if old and not old.done():
        return await event.reply(
            "⚠️ **Download already running!**\n\nपहले ⏹ End दबाएँ।"
        )

    info = get_channel_info(user_id)
    if not info:
        return await event.reply(
            "⚠️ Pehle destination channel add karo.",
            buttons=[[Button.inline("➕ Add Channel", data=b"add_channel")]],
        )

    dest_client, dest = get_dest(user_id)
    if dest is None:
        return await event.reply(
            "⚠️ Is channel ka access data save nahi hai "
            f"(SEND_MODE = {SEND_MODE}).\n"
            f"**{BTN_CHANGE}** dabake channel dobara add karo "
            "(channel ka message forward karna best hai)."
        )

    chat, message_id = parse_telegram_link(event.text)
    if chat is None:
        return await event.reply("❌ Invalid Telegram link.")

    # Source channel account ko dikh raha hai ya nahi check karo
    try:
        await user.get_input_entity(chat)
    except Exception:
        try:
            await user.get_dialogs()
            await user.get_input_entity(chat)
        except Exception as e:
            return await event.reply(
                "❌ Source channel nahi mila.\n"
                "Aapka account us channel me joined hona chahiye.\n\n"
                f"`{type(e).__name__}: {str(e)[:200]}`"
            )

    ctx = {
        "total": MAX_MESSAGES,
        "processed": 0,
        "sent": 0,
        "skipped": 0,
        "failed": [],
        "fatal": None,
        "error_shown": False,
        "title": info["title"],
        "started": time.time(),
        "pause": asyncio.Event(),
        "status": None,
    }
    ctx["pause"].set()
    ctxs[user_id] = ctx

    ctx["status"] = await event.reply(
        f"🚀 **Downloading Started!**\n\n"
        f"📺 Channel: **{info['title']}**\n"
        f"Preparing next {MAX_MESSAGES} messages...",
        buttons=running_buttons(user_id),
    )

    task = asyncio.create_task(
        process_messages(event, chat, message_id, ctx, dest_client, dest)
    )
    running_tasks[user_id] = task

    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        if running_tasks.get(user_id) is task:
            del running_tasks[user_id]
        ctxs.pop(user_id, None)


# =========================================================
# MAIN
# =========================================================
async def main():
    print("🚀 Starting...")
    print(f"Mode: SEND_MODE={SEND_MODE}, PARALLEL={PARALLEL}, DELAY={DELAY}")

    await user.connect()
    if not await user.is_user_authorized():
        raise SystemExit(
            "❌ USER_SESSION galat ya expire hai. Naya session string banao."
        )
    me = await user.get_me()
    if getattr(me, "bot", False):
        raise SystemExit(
            "❌ USER_SESSION bot ka hai. Apne personal account se session banao."
        )

    try:
        await user.get_dialogs()  # private channels ka cache bharne ke liye
    except Exception as e:
        print("get_dialogs failed:", type(e).__name__, e)

    await bot.start(bot_token=BOT_TOKEN)
    print("✅ Connected!")
    await bot.run_until_disconnected()


if __name__ == "__main__":
    loop.run_until_complete(main())
