# Ye script apne PC par ek baar chalao (Render par nahi).
from telethon.sync import TelegramClient
from telethon.sessions import StringSession

API_ID = int(input("API_ID: "))
API_HASH = input("API_HASH: ").strip()

with TelegramClient(StringSession(), API_ID, API_HASH) as c:
    print("\nYOUR USER_SESSION (kisi ko share mat karna):\n")
    print(c.session.save())
  
