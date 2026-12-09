"""One-time owner pairing without third-party ID bots."""
import getpass,json,os,secrets,time
from pathlib import Path
import requests
os.chdir(Path(__file__).resolve().parent)
os.umask(0o077)
dest=Path("data/settings.json")
if dest.exists(): raise SystemExit("Уже настроено. Открой бота и отправь /start.")
token=getpass.getpass("Токен нового бота из @BotFather: ").strip()
api="https://api.telegram.org/bot"+token+"/"
def tg(name,**args):
    try:
        r=requests.post(api+name,json=args,timeout=22).json()
    except requests.RequestException: raise SystemExit("Нет соединения с Telegram")
    if not r.get("ok"): raise SystemExit(r.get("description","Ошибка Telegram"))
    return r["result"]
username=tg("getMe")["username"]
client=input("Twitch Client ID: ").strip()
secret=getpass.getpass("Twitch Client Secret: ").strip()
r=requests.post("https://id.twitch.tv/oauth2/token",data={"client_id":client,"client_secret":secret,"grant_type":"client_credentials"},timeout=15)
if not r.ok: raise SystemExit("Проверь Client ID и Client Secret.")
login=input("Twitch-канал: ").strip().lower()
if not login: raise SystemExit("Укажи название канала.")
code="/pair "+secrets.token_urlsafe(12)
print(f"Открой https://t.me/{username} и отправь в личку боту:\n{code}",flush=True)
offset=0
while True:
    for u in tg("getUpdates",offset=offset,timeout=10):
        offset=u["update_id"]+1
        m=u.get("message",{})
        if m.get("text")==code and m["chat"]["type"]=="private":
            dest.parent.mkdir(exist_ok=True)
            with dest.open("x") as f: json.dump({"telegram":token,"owner":m["from"]["id"],"client_id":client,"secret":secret,"login":login,"youtube_key":"","openai_key":"","groq_key":"","vod_base":"","vod_port":8788},f,indent=2)
            print("Привязка завершена. После запуска отправь /start.");raise SystemExit()
