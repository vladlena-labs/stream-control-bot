import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import requests

def stream_url(url,quality):
    r=subprocess.run(["streamlink","--stream-url",url,quality],capture_output=True,timeout=40,text=True)
    if r.returncode or not r.stdout.startswith("https://"): raise RuntimeError("Источник видео временно недоступен.")
    return r.stdout.strip()
def cover(prompt,cfg,owner):
    key=cfg.get("openai_key")
    if not key: raise ValueError("Добавь openai_key в settings.json")
    r=requests.post("https://api.openai.com/v1/images/generations",headers={"Authorization":"Bearer "+key},json={"model":"gpt-image-1","size":"1536x1024","quality":"low","prompt":"Illustrate a gaming stream announcement, no lettering. "+prompt[:1500]},timeout=150)
    if not r.ok: raise ValueError("Сервис обложек вернул "+str(r.status_code))
    img=base64.b64decode(r.json()["data"][0]["b64_json"])
    r=requests.post("https://api.telegram.org/bot"+cfg["telegram"]+"/sendPhoto",data={"chat_id":owner},files={"photo":("cover.png",img)},timeout=40).json()
    if not r.get("ok"): raise ValueError("Telegram не принял обложку")
    return r["result"]["photo"][-1]["file_id"]
def sign(cfg,vid,exp):
    return hmac.new(cfg["telegram"].encode(),f"vod/{vid}/{exp}".encode(),hashlib.sha256).hexdigest()
def vod_link(t,cfg):
    m=re.fullmatch(r"https://(?:www\.)?twitch\.tv/videos/([0-9]+)(?:\?[^\s]*)?",t)
    if not m: raise ValueError("Нужна ссылка на запись Twitch")
    if not cfg.get("vod_base","").startswith("https://"): raise ValueError("Настрой vod_base и HTTPS на сервере.")
    vid=m[1];exp=int(time.time())+86400
    return cfg["vod_base"].rstrip("/")+f"/watch/{vid}/{exp}/"+sign(cfg,vid,exp)
def server(cfg):
    limit=threading.BoundedSemaphore(2)
    class Player(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            m=re.fullmatch(r"/(watch|media)/(\d{1,20})/(\d{1,12})/([a-f0-9]{64})",self.path)
            if not m or int(m[3])<=time.time() or not hmac.compare_digest(m[4],sign(cfg,m[2],m[3])):
                self.send_error(403);return
            if m[1]=="watch":
                self.send_response(200);self.send_header("Content-Type","text/html; charset=utf-8");self.send_header("Referrer-Policy","no-referrer");self.send_header("Cache-Control","no-store");self.end_headers()
                self.wfile.write(('<meta name="viewport" content="width=device-width"><title>Twitch VOD</title><body style="background:#181818"><video controls playsinline style="width:100%;max-height:95vh" src="'+self.path.replace("/watch/","/media/")+'"></video>').encode());return
            if not limit.acquire(False): self.send_error(503);return
            proc=None
            try:
                src=stream_url("https://www.twitch.tv/videos/"+m[2],"best")
                proc=subprocess.Popen(["ffmpeg","-nostdin","-loglevel","error","-rw_timeout","15000000","-i",src,"-map","0:v:0","-map","0:a:0?","-c","copy","-f","mp4","-movflags","frag_keyframe+empty_moov","pipe:1"],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
                self.send_response(200);self.send_header("Content-Type","video/mp4");self.send_header("Cache-Control","no-store");self.end_headers()
                self.connection.settimeout(20)
                while time.time()<int(m[3]):
                    chunk=proc.stdout.read(65536)
                    if not chunk: break
                    self.wfile.write(chunk)
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError): pass
            finally:
                if proc: proc.kill();proc.wait()
                limit.release()
    http=ThreadingHTTPServer(("127.0.0.1",int(cfg.get("vod_port",8788))),Player)
    threading.Thread(target=http.serve_forever,daemon=True).start()
    return http
