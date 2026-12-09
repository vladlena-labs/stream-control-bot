"""Optional media work runs outside the announcement loop."""
from array import array
import math
import sys
import json
import logging
import re
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path
import requests
import bot as b
from media import stream_url

def chat():
    db=sqlite3.connect(b.DATA/"streamcontrol.sqlite",timeout=20)
    while True:
        try:
            cfg=dict(db.execute("select k,v from prefs where k in ('clips','oauth')"))
            if not json.loads(cfg.get("clips","false")): time.sleep(20);continue
            token=json.loads(cfg["oauth"])["access_token"]
            with ssl.create_default_context().wrap_socket(socket.create_connection(("irc.chat.twitch.tv",6697),12),server_hostname="irc.chat.twitch.tv") as sock:
                sock.settimeout(360)
                with sock.makefile("rb") as reader:
                    sock.sendall(f"PASS oauth:{token}\r\nNICK {b.LOGIN}\r\nJOIN #{b.LOGIN}\r\n".encode())
                    for raw in reader:
                        line=raw.decode(errors="replace").strip()
                        if line.startswith("PING"):
                            sock.sendall((line.replace("PING","PONG",1)+"\r\n").encode())
                        if " PRIVMSG #" in line:
                            if not json.loads(dict(db.execute("select k,v from prefs where k='clips'")).get("clips","false")): break
                            msg=line.split(" PRIVMSG #",1)[1].partition(" :")[2]
                            cue=bool(re.search(r"\b(clip|клип)\b",msg,re.I))
                            with db: db.execute("insert into marks values(?,?)",(b.now(),int(cue)))
        except Exception: pass
        time.sleep(15)
def loudness(sample):
    pcm=array("h")
    pcm.frombytes(sample)
    if sys.byteorder!="little": pcm.byteswap()
    values=pcm[::8]
    return math.isqrt(sum(v*v for v in values)//max(1,len(values)))
def candidates(start,duration,vid,tmp):
    ranked=[]
    for r in b.rows("select (t-?)/30,count(*),sum(cue),max(t)-? from marks where t between ? and ? group by 1",start,start,start,start+duration):
        if r[2]: ranked.append((4,r[2],r[3]+5))
        if r[1]>=3: ranked.append((2,r[1],r[0]*30+30))
    if len(choose(ranked,duration))>=5 and sum(r[0]==4 for r in ranked)>=5: return ranked
    src=stream_url("https://www.twitch.tv/videos/"+vid,"audio_only,worst")
    # Decode once in 5-minute chunks. RMS is measured for each 30-second window.
    proc=subprocess.Popen(["ffmpeg","-nostdin","-loglevel","error","-rw_timeout","20000000","-i",src,"-vn","-ac","1","-ar","16000","-f","s16le","pipe:1"],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    try:
        offset=0
        while offset<duration:
            raw=proc.stdout.read(16000*2*300)
            if not raw: break
            for i in range(0,len(raw),960000):
                sample=raw[i:i+960000]
                if len(sample)>=2: ranked.append((1,loudness(sample),offset+(i+len(sample))//32000))
            if b.CFG.get("groq_key"):
                import wave
                wav=Path(tmp)/"speech.wav"
                with wave.open(str(wav),"wb") as w:
                    w.setparams((1,2,16000,0,"NONE",""));w.writeframes(raw)
                with wav.open("rb") as f:
                    r=requests.post("https://api.groq.com/openai/v1/audio/transcriptions",headers={"Authorization":"Bearer "+b.CFG["groq_key"]},data={"model":"whisper-large-v3-turbo","response_format":"verbose_json"},files={"file":("speech.wav",f)},timeout=90)
                if r.ok:
                    for part in r.json().get("segments",[]):
                        if re.search(r"\b(клип\w*|clip\w*)\b",part["text"],re.I):
                            ranked.append((3,1,offset+int(part["end"])+3))
            offset+=len(raw)/32000
    finally: proc.kill();proc.wait()
    return ranked
def choose(ranked,duration):
    chosen=[]
    for _,__,end in sorted(ranked,reverse=True):
        end=max(30,min(int(end),duration))
        if duration>=30 and all(abs(v-end)>=30 for v in chosen): chosen.append(end)
        if len(chosen)==5: break
    return chosen
def clips(job):
    uid=b.identify(b.LOGIN)
    vod=next((v for v in b.helix("videos",{"user_id":uid,"type":"archive","first":30})["data"] if v["stream_id"]==job["sid"]),None)
    if not vod: raise ValueError("Архив не появился на Twitch")
    duration=sum(int(n)*{"h":3600,"m":60,"s":1}[u] for n,u in re.findall(r"(\d+)([hms])",vod["duration"]))
    key="moments:"+job["sid"]
    moments=b.pref(key)
    if moments is None:
        with tempfile.TemporaryDirectory() as tmp: moments=choose(candidates(job["start"],duration,vod["id"],tmp),duration)
        b.put(key,moments);b.DB.commit()
    for i,end in enumerate(moments,1):
        key="clip:"+vod["id"]+":"+str(end)
        if b.pref(key): continue
        r=b.helix("videos/clips",{"broadcaster_id":uid,"editor_id":uid,"vod_id":vod["id"],"vod_offset":end,"duration":30,"title":vod["title"][:80]+f" · {i}"},"POST",user=True)
        clip=r["data"][0]["id"];b.put(key,clip);b.DB.commit();b.say("🎬 https://clips.twitch.tv/"+clip)
def videos():
    if not b.pref("video"): return
    for sub in b.rows("select login,live from subs where deleted=0 and live!='{}'"):
        login,raw=sub;live=json.loads(raw);sid=live["id"]
        jobs=[j for j in b.rows("select * from jobs where login=? and event='start' and status='sent' and json_extract(body,'$.sid')=?",login,sid) if str(b.pref("dest:"+j["slot"]))==j["chat"] and "start" in b.flags(j["slot"])]
        key="video:"+sid
        if not jobs or b.pref(key,0)>b.now()-1800: continue
        src=stream_url("https://www.twitch.tv/"+login,"480p,worst")
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/"preview.mp4"
            subprocess.run(["ffmpeg","-nostdin","-loglevel","error","-rw_timeout","20000000","-i",src,"-t","30","-vf","scale=-2:360","-c:v","libx264","-preset","veryfast","-c:a","aac","-movflags","+faststart",str(out)],check=True,timeout=100,stderr=subprocess.DEVNULL)
            file_id=None
            for j in jobs:
                dest=j["chat"];midkey="video-msg:"+sid+":"+dest;old=b.pref(midkey)
                data={"chat_id":dest}
                if j["slot"]=="dm" and b.pref("topic:"+login): data["message_thread_id"]=b.pref("topic:"+login)
                method="editMessageMedia" if old else "sendVideo"
                if old: data.update(message_id=old,media=json.dumps({"type":"video","media":file_id or "attach://video","caption":"🎥 "+login}))
                else: data.update(caption="🎥 "+login,supports_streaming="true")
                if file_id and not old: data["video"]=file_id
                with out.open("rb") as f:
                    r=requests.post("https://api.telegram.org/bot"+b.CFG["telegram"]+"/"+method,data=data,files=None if file_id else {"video":("preview.mp4",f,"video/mp4")},timeout=50).json()
                if r.get("ok"):
                    file_id=r["result"]["video"]["file_id"];b.put(midkey,r["result"]["message_id"]);b.DB.commit()
        b.put(key,b.now());b.DB.commit()
def main():
    threading.Thread(target=chat,daemon=True).start()
    while True:
        try: videos()
        except Exception as ex: logging.warning("Видео: %s",b.safe(ex))
        for job in b.rows("select * from clipjobs where due<=?",b.now()):
            try:
                if b.pref("clips"): clips(job)
                b.DB.execute("delete from clipjobs where sid=?",(job["sid"],))
            except Exception as ex:
                if job["tries"]>=4:
                    b.DB.execute("delete from clipjobs where sid=?",(job["sid"],));b.say("Клипы: "+b.safe(ex))
                else: b.DB.execute("update clipjobs set tries=tries+1,due=? where sid=?",(b.now()+300,job["sid"]))
            b.DB.commit()
        time.sleep(20)
if __name__=="__main__": main()
