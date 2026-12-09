"""Private Telegram console and persistent Twitch notification worker."""
import os
import json
import re
import time
import sqlite3
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
os.umask(0o077)
DATA = Path("data")
CFG = json.loads((DATA/"settings.json").read_text())
OWNER = int(CFG["owner"])
LOGIN = CFG["login"].strip().lower()
DB = sqlite3.connect(DATA/"streamcontrol.sqlite",timeout=30)
DB.row_factory = sqlite3.Row
DB.executescript("""
pragma journal_mode=WAL;
create table if not exists prefs(k text primary key,v text);
create table if not exists subs(login text primary key,origin text default 'manual',deleted int default 0,live text default '{}',draft text default '{}',miss int default 0);
create table if not exists jobs(id integer primary key, key text unique,login text,event text,slot text,chat text,body text,due int,status text default 'wait',msg int,reason text default '',created int);
create table if not exists samples(login text,stamp int,viewers int,game text,sid text);
create table if not exists clipjobs(sid text primary key,start int,due int,tries int);
create table if not exists marks(t int, cue int);
create table if not exists follows(id text primary key,name text);
create table if not exists changes(stamp int,kind text,name text);
""")
DB.execute("insert or ignore into subs(login) values(?)",(LOGIN,))
if "paused" not in [r[1] for r in DB.execute("pragma table_info(subs)")]:
    DB.execute("alter table subs add column paused integer default 0")
DB.commit()
def now(): return int(time.time())
def rows(q,*args): return list(DB.execute(q,args))
def pref(k,default=None):
    r=rows("select v from prefs where k=?",k)
    return json.loads(r[0][0]) if r else default
def put(k,v):
    DB.execute("insert or replace into prefs values(?,?)",(k,json.dumps(v)))
def tg(method,**data):
    r=requests.post("https://api.telegram.org/bot"+CFG["telegram"]+"/"+method,json=data,timeout=20).json()
    if not r.get("ok"): raise ValueError(r.get("description","Telegram"),r.get("parameters",{}).get("retry_after",60))
    return r["result"]
def buttons(*pairs):
    return {"inline_keyboard":[[{"text":t,"callback_data":v}] for t,v in pairs]}
def say(s,**kw): return tg("sendMessage",chat_id=OWNER,text=s[:4000],**kw)
def ask(key,prompt):
    put("form",key)
    say(prompt+"\n/start — выйти.")
EVENTS={"start":"🔴 Начало эфира","end":"🌙 Конец эфира","game":"🎮 Новая категория","soon":"🗓 Скоро эфир","cancel":"✖ Отмена слота","drops":"🎁 Drops по тегу","repeat":"🔔 Напоминание"}
SLOTS={"main":"Канал","g1":"Группа 1","g2":"Группа 2","dm":"Личка"}
def flags(slot):
    return pref("flags:"+slot,["start"])
def menu():
    say("Пульт эфира · "+pref("selected",LOGIN),reply_markup=buttons(("🖼 Подготовить анонс","draft"),("👁 Посмотреть черновик","view"),("🗑 Снять превью","clear"),("📣 Куда и что публиковать","routes"),("🎛 Дополнительно","opts"),("📺 Twitch-каналы","subs"),("📅 Расписание","schedule"),("📊 Статистика","stats"),("👥 Фолловеры","followers"),("🧾 История доставки","history"),("🎬 Клипы и VOD","media")))
def route(slot):
    opts=[("📍 "+str(pref("dest:"+slot,OWNER if slot=="dm" else "Выбрать чат")),"bind:"+slot)]
    opts += [(("✅ " if e in flags(slot) else "▫️ ")+label,"flag:"+slot+":"+e) for e,label in EVENTS.items()]
    if slot=="dm": opts.append((("✅ Топик · отключить" if pref("topic:"+pref("selected",LOGIN)) else "▫️ Создать топик"),"topic"))
    say(SLOTS[slot],reply_markup=buttons(*opts,("← В меню","home")))
APP={}
def helix(path,params=None,method="GET",body=None,user=False):
    for attempt in range(2):
        auth=pref("oauth",{}) if user else APP
        if not auth or auth.get("until",0)<now()+60 or attempt:
            if user:
                if not auth: raise ValueError("Подключи аккаунт через /connect")
                data={"grant_type":"refresh_token","refresh_token":auth["refresh_token"]}
            else: data={"grant_type":"client_credentials"}
            resp=requests.post("https://id.twitch.tv/oauth2/token",data=dict(data,client_id=CFG["client_id"],client_secret=CFG["secret"]),timeout=12)
            if not resp.ok: raise ValueError("Twitch OAuth "+str(resp.status_code))
            auth=resp.json()
            auth["until"]=now()+auth["expires_in"]
            if user: put("oauth",auth)
            else: APP.update(auth)
        r=requests.request(method,"https://api.twitch.tv/helix/"+path,params=params,json=body,headers={"Client-Id":CFG["client_id"],"Authorization":"Bearer "+auth["access_token"]},timeout=12)
        if r.status_code!=401: break
    if not r.ok: raise ValueError("Twitch "+str(r.status_code)+" "+r.json().get("message",""))
    return r.json() if r.content else {}
def identify(login):
    a=helix("users",{"login":login})["data"]
    if not a: raise ValueError("Канал Twitch не найден")
    return a[0]["id"]
def stamp(s): return int(datetime.fromisoformat(s.replace("Z","+00:00")).timestamp())
def local(t): return (datetime.fromtimestamp(t,timezone.utc)+timedelta(hours=3)).strftime("%d.%m %H:%M")
def queue(login,e,key,body,delay=0):
    for slot in SLOTS:
        chat=pref("dest:"+slot)
        if not chat or e not in flags(slot): continue
        DB.execute("insert or ignore into jobs(key,login,event,slot,chat,body,due,created) values(?,?,?,?,?,?,?,?)",(key+"|"+slot,login,e,slot,str(chat),json.dumps(body),now()+delay,now()))
def content(login,s,e,draft=None):
    d=draft or {}
    text=d.get("caption") if e=="start" else None
    text=text or (EVENTS[e]+" · "+login+"\n"+s.get("title","")+"\n"+s.get("game_name",""))
    url="https://twitch.tv/"+login
    text=text.encode("utf-16-le")[:(1022-len(url))*2].decode("utf-16-le",errors="ignore")
    return dict(text=text+"\n"+url,photo=d.get("photo") if e=="start" else None,url=url,sid=s.get("id",""),button=pref("button","Смотреть эфир"),link=pref("link","") or url,extra=pref("extra",[]))
def observe(row,s):
    login=row["login"]
    old=json.loads(row["live"])
    if old and s and pref("restart") and (s["id"]==old.get("raw_id") or row["miss"] and now()-row["miss"]<=300):
        s=dict(s,raw_id=s["id"],id=old["id"])
    if old and not s and (not row["miss"] or pref("restart") and now()-row["miss"]<300):
        DB.execute("update subs set miss=case when miss=0 then ? else miss end where login=?",(now(),login))
        return
    if old and (not s or s["id"]!=old["id"]):
        DB.execute("update jobs set status='expired' where login=? and status='wait' and json_extract(body,'$.sid')=? and event in ('start','repeat','game','drops')",(login,old["id"]))
        if not old.get("mute"):
            queue(login,"end",old["id"]+"/end",content(login,old,"end"))
        for j in rows("select * from jobs where login=? and event='start' and msg is not null and json_extract(body,'$.sid')=?",login,old["id"]):
            if pref("pin",False):
                try: tg("unpinChatMessage",chat_id=j["chat"],message_id=j["msg"])
                except ValueError: pass
        if login==LOGIN and pref("clips"): DB.execute("insert or ignore into clipjobs values(?,?,?,0)",(old.get("raw_id",old["id"]),stamp(old["started_at"]),now()+120))
        old={}
    if s:
        sid=s["id"]
        if not old:
            s["mute"]=any(w.strip().casefold() in (s["title"]+" "+s["game_name"]).casefold() for w in pref("ignore","").split(",") if w.strip())
            if not s["mute"]:
                d=json.loads(row["draft"])
                if d.get("expires",0)<now(): d={}
                b=content(login,s,"start",d)
                queue(login,"start",sid+"/start",b,pref("delay",0)*60)
                DB.execute("update subs set draft='{}' where login=?",(login,))
        else:
            s["mute"]=old.get("mute",False)
            if not s["mute"] and old["game_id"]!=s["game_id"]:
                queue(login,"game",sid+"/game/"+str(now()),content(login,s,"game"))
        if not s["mute"]:
            if any(t.casefold() in ("dropsenabled","drops","дропсы") for t in s.get("tags",[])):
                queue(login,"drops",sid+"/drops",content(login,s,"drops"))
            n=pref("repeat",0)
            i=(now()-stamp(s["started_at"]))//(60*n) if n else 0
            if i>0: queue(login,"repeat",sid+"/repeat/"+str(i),content(login,s,"repeat"))
        DB.execute("insert into samples values(?,?,?,?,?)",(login,now(),s["viewer_count"],s["game_name"],sid))
    DB.execute("update subs set live=?,miss=0 where login=?",(json.dumps(s or {}),login))
def poll():
    subs=rows("select * from subs where deleted=0 and paused=0")
    for pos in range(0,len(subs),100):
        batch=subs[pos:pos+100]
        online={s["user_login"]:s for s in helix("streams",[("first","100")]+[("user_login",r["login"]) for r in batch])["data"]}
        with DB:
            for r in batch: observe(r,online.get(r["login"]))
def deliver():
    for j in rows("select * from jobs where status='wait' and due<=? order by id limit 25",now()):
        b=json.loads(j["body"]); slot=j["slot"]; e=j["event"]; chat=j["chat"]
        if str(pref("dest:"+slot))!=chat or e not in flags(slot):
            DB.execute("update jobs set status='disabled' where id=?",(j["id"],));continue
        if e=="start" and pref("overlap") and rows("select 1 from jobs j join subs s on s.login=j.login where j.chat=? and j.event='start' and j.status='sent' and s.login!=? and json_extract(j.body,'$.sid')=json_extract(s.live,'$.id')",chat,j["login"]):
            DB.execute("update jobs set status='overlap' where id=?",(j["id"],));continue
        if e=="start" and pref("youtube","") and now()-j["created"]<900:
            if not youtube_live():
                DB.execute("update jobs set due=? where id=?",(now()+30,j["id"]));continue
        source=None
        if slot in ("g1","g2") and e=="start":
            source=next(iter(rows("select * from jobs where key=?",j["key"].rsplit("|",1)[0]+"|main")),None)
            if source and source["status"]=="wait": continue
        args={"chat_id":chat}
        topic=pref("topic:"+j["login"])
        if slot=="dm" and topic: args["message_thread_id"]=topic
        DB.execute("update jobs set status='uncertain',reason='Отправка началась' where id=?",(j["id"],))
        DB.commit()
        try:
            if source and source["status"]=="sent":
                result=tg("forwardMessage",**args,from_chat_id=source["chat"],message_id=source["msg"])
            else:
                args["reply_markup"]={"inline_keyboard":[[{"text":b["button"],"url":b["link"]}]]+[[button] for button in b.get("extra",[])]}
                result=tg("sendPhoto",**args,photo=b["photo"],caption=b["text"]) if b.get("photo") else tg("sendMessage",**args,text=b["text"])
        except ValueError as ex:
            reason=str(ex.args[0])
            permanent=any(x in reason for x in ("Bad Request","Forbidden"))
            DB.execute("update jobs set due=?,status=?,reason=? where id=?",(now()+int(ex.args[1] if len(ex.args)>1 else 60),"error" if permanent else "wait",reason,j["id"]))
            DB.commit();continue
        except requests.RequestException:
            DB.execute("update jobs set status='uncertain',reason='Ответ Telegram потерян' where id=?",(j["id"],));DB.commit();continue
        msg=result["message_id"]
        DB.execute("update jobs set status='sent',msg=?,reason='' where id=?",(msg,j["id"]));DB.commit()
        if e=="start":
            if pref("pin"):
                try: tg("pinChatMessage",chat_id=chat,message_id=msg,disable_notification=True)
                except ValueError as ex: DB.execute("update jobs set reason=? where id=?",(str(ex.args[0]),j["id"]))
            if pref("remove"):
                for prev in rows("select msg from jobs where chat=? and login=? and event='start' and status='sent' and id<? order by id desc limit 1",chat,j["login"],j["id"]):
                    try: tg("deleteMessage",chat_id=chat,message_id=prev[0])
                    except ValueError: pass
    DB.commit()
def youtube_live():
    if pref("ytchecked",0)>now()-60: return pref("ytlive",False)
    try:
        r=requests.get("https://www.googleapis.com/youtube/v3/search",params={"part":"id","channelId":pref("youtube"),"eventType":"live","type":"video","maxResults":1,"key":CFG.get("youtube_key","")},timeout=8)
        ok=bool(r.json().get("items"))
    except requests.RequestException: ok=False
    put("ytchecked",now());put("ytlive",ok)
    return ok
def pages(path,params):
    result=[]
    while True:
        r=helix(path,params,user=True)
        result.extend(r["data"])
        cursor=r.get("pagination",{}).get("cursor")
        if not cursor: return result
        params=dict(params,after=cursor)
def sync():
    uid=identify(LOGIN)
    if pref("imports"):
        logins={r["broadcaster_login"] for r in pages("channels/followed",{"user_id":uid,"first":100})}
        for login in logins: DB.execute("insert into subs(login,origin) values(?,'import') on conflict(login) do update set deleted=0 where origin='import' and deleted>0",(login,))
        for r in rows("select login from subs where origin='import' and deleted=0"):
            if r[0] not in logins: trash(r[0])
    if pref("monitor"):
        new={r["user_id"]:r["user_name"] for r in pages("channels/followers",{"broadcaster_id":uid,"first":100})}
        old=dict((r[0],r[1]) for r in rows("select * from follows"))
        if pref("baseline"):
            for kind,names,ids in [("Follow",new,new.keys()-old.keys()),("Unfollow",old,old.keys()-new.keys())]:
                DB.executemany("insert into changes values(?,?,?)",[(now(),kind,names[i]) for i in ids])
        DB.execute("delete from follows")
        DB.executemany("insert into follows values(?,?)",new.items());put("baseline",True)
    DB.commit()
def trash(login):
    DB.execute("update subs set deleted=?,live='{}',draft='{}',miss=0 where login=?",(now(),login))
    DB.execute("update jobs set status='disabled' where login=? and status='wait'",(login,))
def schedule(login,display=False):
    uid=identify(login)
    try: data=helix("schedule",{"broadcaster_id":uid,"first":10})["data"]
    except ValueError as ex:
        if "404" not in str(ex): raise
        data={"segments":[]}
    lines=[]
    for i,seg in enumerate(data["segments"],1):
        start=stamp(seg["start_time"]); vac=data.get("vacation") or {}
        canceled=bool(seg.get("canceled_until") and start<stamp(seg["canceled_until"])) or bool(vac and stamp(vac["start_time"])<=start<stamp(vac["end_time"]))
        lines.append(f"{i}. {local(start)} · {seg['title']}"+(" · отменён" if canceled else ""))
        key=login+"/"+seg["id"]+"/"+str(start)
        if 0<start-now()<=86400 and canceled or 0<start-now()<=pref("lead",15)*60:
            e="cancel" if canceled else "soon"
            b=content(login,{"title":local(start)+" МСК · "+seg["title"]},e)
            queue(login,e,key+e,b)
    if display:
        put("segments",[x["id"] for x in data["segments"]])
        say("\n".join(lines) or "Ближайших слотов нет.",reply_markup=buttons(("Добавить слот","slotadd"),("Изменить слот","slotedit"),("Отменить слот","slotcancel"),("Отпуск","vac"),("Завершить отпуск","vacoff")))
def connect():
    scopes="user:read:follows moderator:read:followers channel:manage:schedule channel:manage:clips chat:read"
    r=requests.post("https://id.twitch.tv/oauth2/device",data={"client_id":CFG["client_id"],"scopes":scopes},timeout=12).json()
    if "device_code" not in r: raise ValueError("Twitch не выдал код авторизации")
    put("device",dict(r,scopes=scopes,next=now()+r["interval"],until=now()+r["expires_in"]))
    say("Войди под аккаунтом "+LOGIN+" и введи код "+r["user_code"]+"\n"+r["verification_uri"])
def authpoll():
    d=pref("device")
    if not d or now()<d["next"]: return
    if now()>d["until"]: put("device",None);return
    r=requests.post("https://id.twitch.tv/oauth2/token",data={"client_id":CFG["client_id"],"client_secret":CFG["secret"],"device_code":d["device_code"],"scopes":d["scopes"],"grant_type":"urn:ietf:params:oauth:grant-type:device_code"},timeout=12).json()
    if "access_token" in r:
        v=requests.get("https://id.twitch.tv/oauth2/validate",headers={"Authorization":"OAuth "+r["access_token"]},timeout=12).json()
        put("device",None)
        if v.get("login")!=LOGIN: say("Нужен аккаунт "+LOGIN);return
        r["until"]=now()+r["expires_in"];put("oauth",r);say("Twitch подключён.")
    else:
        d["next"]=now()+max(8,d["interval"]);put("device",d)
OPTIONS={"ignore":"Игнор слов через запятую","delay":"Задержка старта, минут","repeat":"Повтор, минут (0 — выкл.)","lead":"Анонс расписания, минут","button":"Текст кнопки","link":"URL кнопки","youtube":"Мультистрим · YouTube Channel ID"}
TOGGLES={"pin":"Закреп до конца эфира","remove":"Удалять предыдущий старт","overlap":"Пропускать параллельный эфир","restart":"Склеивать обрыв до 5 минут","imports":"Синхронизация подписок","monitor":"Ежедневный учёт фолловеров","clips":"Клипы после эфира","video":"Видео-превью каждые 30 минут"}
def callback(c):
    login=pref("selected",LOGIN)
    if c=="home": put("form",None);menu()
    elif c=="routes": say("Выбери место публикации.",reply_markup=buttons(*[(v,"route:"+k) for k,v in SLOTS.items()]))
    elif c.startswith("route:"): route(c.split(":")[1])
    elif c.startswith("bind:"):
        s=c.split(":")[1]
        if s=="dm":
            put("dest:dm",None if pref("dest:dm") else OWNER);route(s)
        else:
            put("form",c)
            say("Выбери чат кнопкой внизу, пришли @имя или ID. Знак «-» отключает адрес.",reply_markup={"keyboard":[[{"text":"Выбрать "+SLOTS[s].lower(),"request_chat":{"request_id":{"main":1,"g1":2,"g2":3}[s],"chat_is_channel":s=="main","bot_is_member":True}}]],"resize_keyboard":True,"one_time_keyboard":True})
    elif c.startswith("flag:"):
        _,s,e=c.split(":");f=flags(s);f.remove(e) if e in f else f.append(e)
        put("flags:"+s,f);route(s)
    elif c=="topic":
        if pref("topic:"+login):
            put("topic:"+login,None);say("Следующие личные оповещения пойдут в основной диалог.");return
        if not pref("topic:"+login):
            if len(rows("select 1 from prefs where k like 'topic:%' and v!='null'"))>=5: raise ValueError("Уже создано пять топиков")
            topic=tg("createForumTopic",chat_id=OWNER,name=login);put("topic:"+login,topic["message_thread_id"])
        put("dest:dm",OWNER);say("Личные оповещения о "+login+" пойдут в его топик.")
    elif c=="draft": ask("draft","Пришли фото с подписью для следующего старта "+login+". Черновик действует 6 часов.")
    elif c in ("clear","view"):
        d=json.loads(rows("select draft from subs where login=?",login)[0][0])
        if c=="clear": DB.execute("update subs set draft='{}' where login=?",(login,));say("Черновик снят.")
        elif d.get("expires",0)>now(): tg("sendPhoto",chat_id=OWNER,photo=d["photo"],caption=content(login,{},"start",d)["text"])
        else: say("Превью на следующий эфир пока нет.")
    elif c=="opts": say("Настройки действуют для всех подключённых каналов.",reply_markup=buttons(*[(v+" · "+str(pref(k,"—")),"opt:"+k) for k,v in OPTIONS.items()],*[(("✅ " if pref(k) else "▫️ ")+v,"toggle:"+k) for k,v in TOGGLES.items()],("🔗 Дополнительные URL-кнопки","extra"),("🎨 Создать обложку по описанию","ai")))
    elif c.startswith("opt:"): ask(c,OPTIONS[c[4:]]+". Чтобы очистить значение, отправь «-».")
    elif c.startswith("toggle:"):
        k=c[7:]
        if k in ("imports","monitor","clips") and not pref("oauth"): raise ValueError("Сначала подключи Twitch командой /connect")
        put(k,not pref(k));put("nextsync",0);callback("opts")
    elif c=="pause":
        state=rows("select paused from subs where login=?",login)[0][0]
        DB.execute("update subs set paused=?,live='{}',miss=0 where login=?",(int(not state),login))
        DB.execute("update jobs set status='disabled' where login=? and status='wait'",(login,))
        say("Наблюдение возобновлено." if state else "Канал на паузе.")
    elif c=="subs":
        a=rows("select login,deleted from subs order by login")
        say("Каналы · 🗑 означает корзину.\n"+"\n".join(("🗑 " if r[1] else "📺 ")+r[0] for r in a)[:3200],reply_markup=buttons(("Выбрать / добавить","select"),("Пауза / включить выбранный канал","pause"),("Удалить в корзину","trash"),("Восстановить","restore")))
    elif c in ("select","trash","restore"): ask(c,"Введи логин Twitch.")
    elif c=="stats":
        a=rows("select count(*),round(avg(viewers),1),max(viewers) from samples where login=?",login)[0]
        if not a[0]: say("По "+login+" ещё нет замеров во время эфира.");return
        samples=rows("select stamp,game,sid from samples where login=? order by stamp",login)
        duration=sum(min(b[0]-a[0],90) for a,b in zip(samples,samples[1:]) if a[2]==b[2])
        say(f"{login} · последние 60 дней\nСредний онлайн {a[1]} · пик {a[2]}\nНаблюдалось {duration/3600:.2f} ч\nИгры: "+", ".join(sorted({r[1] for r in samples if r[1]})))
    elif c=="followers": ask("followers","Поиск по нику или * для последних изменений и списка фолловеров.")
    elif c=="history" or c.startswith("history:"):
        page=int(c.split(":")[-1]) if ":" in c else 0
        items=rows("select * from jobs order by id desc limit 16 offset ?",page*15)
        more=[("Следующие записи","history:"+str(page+1))] if len(items)>15 else []
        say("\n".join(f"{local(r['created'])} · {SLOTS[r['slot']]} · {r['login']} · {EVENTS[r['event']]} · {r['status']} {r['reason']}" for r in items[:15]) or "Доставок пока нет.",reply_markup=buttons(*more,("← В меню","home")))
    elif c=="schedule": schedule(LOGIN,True)
    elif c in ("slotadd","slotedit","slotcancel","vac","vacoff"):
        prompt={"slotadd":"Дата и время МСК | длительность в минутах | название. Пример: 2026-12-10 18:00 | 120 | Играем","slotedit":"Номер слота | дата и время МСК | минуты | название","slotcancel":"Номер слота для отмены","vac":"Начало | конец отпуска, например 2026-12-10 00:00 | 2026-12-20 23:59","vacoff":"Для завершения отпуска введи ДА"}
        ask(c,prompt[c])
    elif c=="media": say("Клипы включаются в «Дополнительно». Для плеера пришли ссылку на публичный Twitch VOD.",reply_markup=buttons(("Открыть VOD","vod"),("Создать обложку","ai")))
    elif c=="vod": ask(c,"Пришли ссылку вида https://www.twitch.tv/videos/123456789")
    elif c=="extra": ask(c,"По одной кнопке на строку: название | https://адрес. До 5 кнопок. Знак «-» убирает дополнительные кнопки.")
    elif c=="ai": ask(c,"Опиши игру и сюжет обложки. Понадобится настроенный ключ OpenAI. Генерация оплачивается с твоего API-аккаунта.")
def iso(s): return datetime.strptime(s,"%Y-%m-%d %H:%M").replace(tzinfo=timezone(timedelta(hours=3))).isoformat()
def form(k,m):
    t=m.get("text","").strip();login=pref("selected",LOGIN)
    if k=="draft" or m.get("photo") and not k:
        if not m.get("photo"): raise ValueError("Отправь изображение как фото.")
        save_draft(login,m["photo"][-1]["file_id"],m.get("caption",""));return
    if k.startswith("bind:"):
        slot=k[5:]
        if t=="-": put("dest:"+slot,None)
        else:
            chat=tg("getChat",chat_id=m.get("chat_shared",{}).get("chat_id",t))
            if chat["type"] not in (("channel",) if slot=="main" else ("group","supergroup")): raise ValueError("Тип чата не подходит")
            if slot=="main" and chat.get("has_protected_content"): raise ValueError("Для пересылки включи в канале разрешение на сохранение и пересылку сообщений.")
            cid=chat["id"]
            if any(pref("dest:"+s)==cid for s in SLOTS if s!=slot): raise ValueError("Чат уже выбран в другом месте")
            member=tg("getChatMember",chat_id=cid,user_id=tg("getMe")["id"])
            if member["status"] in ("left","kicked") or slot=="main" and not member.get("can_post_messages"): raise ValueError("Добавь бота в чат и дай право публикации")
            put("dest:"+slot,cid)
        route(slot)
    elif k.startswith("opt:"):
        n=k[4:]
        if n in ("repeat","delay","lead"):
            t=0 if t=="-" else int(t)
            if not 0<=t<=1440: raise ValueError("Допустимо от 0 до 1440 минут")
        else:
            t="" if t=="-" else t
            if n=="link" and t and not re.fullmatch(r"https://[^\s]+",t): raise ValueError("Нужна HTTPS-ссылка")
            if n=="youtube" and t and (not re.fullmatch(r"UC[\w-]{22}",t) or not CFG.get("youtube_key")): raise ValueError("Нужны YouTube Channel ID и youtube_key в settings.json")
            if n=="button": t=t[:60] or "Смотреть эфир"
        put(n,t);say("Сохранено.")
    elif k in ("select","trash","restore"):
        t=t.lower()
        if not re.fullmatch(r"[a-z0-9_]{1,25}",t): raise ValueError("Нужен логин Twitch")
        if k=="trash":
            if t==LOGIN: raise ValueError("Это основной канал")
            trash(t);DB.execute("update subs set origin='manual' where login=?",(t,))
            if pref("selected")==t: put("selected",LOGIN)
        elif k=="restore":
            if not rows("select 1 from subs where login=? and deleted>?",t,now()-30*86400): raise ValueError("Канала нет в корзине")
            DB.execute("update subs set deleted=0 where login=?",(t,))
        else:
            identify(t);DB.execute("insert into subs(login) values(?) on conflict(login) do update set deleted=0,origin='manual'",(t,));put("selected",t)
        say("Готово · "+t)
    elif k=="followers":
        pattern="%" + ("" if t=="*" else t) + "%"
        changes=rows("select * from changes where name like ? order by stamp desc limit 40",pattern)
        names=rows("select name from follows where name like ? order by name limit 50",pattern)
        say("Подписаны сейчас (до 50): "+", ".join(r[0] for r in names)+"\nИзменения:\n"+"\n".join(f"{local(r[0])} {r[1]} {r[2]}" for r in changes))
    elif k.startswith("slot") or k.startswith("vac"):
        uid=identify(LOGIN);p={"broadcaster_id":uid};parts=[v.strip() for v in t.split("|")]
        if k.startswith("slot"):
            if k!="slotadd":
                i=int(parts.pop(0))
                if not 1<=i<=len(pref("segments",[])): raise ValueError("Проверь номер в расписании")
                p["id"]=pref("segments")[i-1]
            body={"is_canceled":True} if k=="slotcancel" else {"start_time":iso(parts[0]),"timezone":"Europe/Moscow","duration":str(int(parts[1])),"title":parts[2]}
            helix("schedule/segment",p,"POST" if k=="slotadd" else "PATCH",body,user=True)
        else:
            if k=="vacoff" and t!="ДА": raise ValueError("Введи ДА")
            p["is_vacation_enabled"]="false" if k=="vacoff" else "true"
            if k=="vac": p.update(vacation_start_time=iso(parts[0]),vacation_end_time=iso(parts[1]),timezone="Europe/Moscow")
            helix("schedule/settings",p,"PATCH",user=True)
        say("Twitch принял изменение.");schedule(LOGIN,True)
    elif k=="extra":
        items=[]
        for line in ([] if t=="-" else t.splitlines()):
            label,_,url=line.partition("|")
            if not label.strip() or not re.fullmatch(r"https://[^\s]+",url.strip()): raise ValueError("Формат: название | https://адрес")
            items.append(dict(text=label.strip()[:60],url=url.strip()))
        if len(items)>5: raise ValueError("Максимум 5 дополнительных кнопок")
        put("extra",items);say("Кнопки сохранены.")
    elif k=="vod": say(media.vod_link(t,CFG))
    elif k=="ai":
        photo=media.cover(t,CFG,OWNER)
        save_draft(login,photo,"");return
    else: menu()
    put("form",None)
def save_draft(login,photo,caption):
    DB.execute("update subs set draft=? where login=?",(json.dumps(dict(photo=photo,caption=caption,expires=now()+21600)),login))
    put("form",None);say("Превью сохранено для следующего старта "+login+".",reply_markup=buttons(("Посмотреть","view"),("Заменить","draft"),("Снять","clear")))
def update(u):
    q=u.get("callback_query",{});m=u.get("message",q.get("message",{}))
    sender=(q or m).get("from",{}).get("id")
    if sender!=OWNER: return
    if m.get("chat",{}).get("id")!=OWNER:
        if m.get("text","").split("@")[0]=="/id": say("ID чата "+str(m["chat"]["id"]))
        return
    if q:
        tg("answerCallbackQuery",callback_query_id=q["id"]);put("form",None);callback(q["data"]);return
    t=m.get("text","")
    if t in ("/start","/menu","/cancel"): callback("home")
    elif t=="/connect": connect()
    elif t.startswith("https://") and "/videos/" in t and not pref("form"): form("vod",m)
    elif pref("form") or m.get("photo"): form(pref("form","") or "",m)
    else: menu()
import media
def main():
    import subprocess,sys
    tg("getMe")
    media_process=subprocess.Popen([sys.executable,"worker.py"])
    proxy=media.server(CFG) if CFG.get("vod_base") else None
    clocks={}
    try:
        while True:
            if media_process.poll() is not None: media_process=subprocess.Popen([sys.executable,"worker.py"])
            tasks=[("auth",6,authpoll),("streams",45,poll),("delivery",2,deliver)]
            if any(pref("dest:"+s) and set(flags(s))&{"soon","cancel"} for s in SLOTS):
                tasks.append(("schedule",300,lambda:[schedule(r[0]) for r in rows("select login from subs where deleted=0 and paused=0")]))
            for name,interval,fn in tasks:
                if now()<clocks.get(name,0): continue
                try:
                    with DB: fn()
                except Exception as ex: logging.warning("%s: %s",name,safe(ex))
                clocks[name]=now()+interval
            try:
                if (pref("imports") or pref("monitor")) and now()>=pref("nextsync",0):
                    try:
                        with DB: sync();put("nextsync",now()+86400)
                    except Exception as ex: put("nextsync",now()+600);say("Синхронизация: "+safe(ex))
                if now()>clocks.get("clean",0):
                    for table,col,days in (("jobs","created",60),("samples","stamp",60),("changes","stamp",60),("marks","t",7)):
                        DB.execute(f"delete from {table} where {col}<?",(now()-days*86400,))
                    DB.execute("delete from subs where deleted>0 and deleted<?",(now()-30*86400,));clocks["clean"]=now()+3600
                DB.commit()
                for u in tg("getUpdates",offset=pref("offset",0),timeout=2,allowed_updates=["message","callback_query"]):
                    try:
                        with DB: update(u)
                    except Exception as ex: say("Не удалось выполнить действие. "+safe(ex))
                    put("offset",u["update_id"]+1);DB.commit()
            except Exception as ex:
                logging.warning("Цикл: %s",safe(ex));time.sleep(3)
    finally:
        media_process.terminate()
        if proxy: proxy.shutdown()
def safe(ex):
    if isinstance(ex,requests.RequestException): return "Ошибка соединения с сервисом."
    return str(ex.args[0])[:280] if isinstance(ex,(ValueError,RuntimeError)) and ex.args else type(ex).__name__
if __name__=="__main__": main()
