from __future__ import annotations
import base64, hashlib, hmac, html, json, mimetypes, os, re, secrets, shutil, sqlite3, sys, threading, time, traceback, urllib.parse, urllib.request, uuid
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_VERSION="1.0.0"
BASE_DIR=Path(__file__).resolve().parent
STATIC_DIR=BASE_DIR/"static"
DATA_DIR=Path(os.getenv("FATIR_DATA_DIR", str(BASE_DIR/"data"))).resolve()
UPLOAD_DIR=DATA_DIR/"uploads"
DB_PATH=DATA_DIR/"miniapp.db"
LOG_PATH=DATA_DIR/"server.log"
HOST=os.getenv("HOST","127.0.0.1")
PORT=int(os.getenv("PORT","8790"))
MAX_UPLOAD=15*1024*1024
SESSION_TTL=12*60*60

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
SESSIONS={}
BOT_STOP=threading.Event()
BOT_THREAD=None

STATUS={
 "new":"Новая","accepted":"Принята","design":"В дизайне","approval":"На согласовании",
 "changes":"Нужны правки","approved":"Согласована","production":"В производстве",
 "ready":"Готова","installation":"Монтаж","completed":"Завершена","cancelled":"Отменена"
}

def now(): return datetime.now(timezone.utc).isoformat(timespec="seconds")

def log(s):
    line=f"{datetime.now().isoformat(timespec='seconds')} {s}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a",encoding="utf-8") as f:f.write(line+"\n")
    except: pass

def conn():
    c=sqlite3.connect(DB_PATH,timeout=20,check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA journal_mode=WAL")
    return c

def init_db():
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT,tg_id INTEGER UNIQUE NOT NULL,username TEXT DEFAULT '',
          tg_first_name TEXT DEFAULT '',tg_last_name TEXT DEFAULT '',role TEXT NOT NULL DEFAULT 'employee',
          full_name TEXT NOT NULL DEFAULT '',phone TEXT NOT NULL DEFAULT '',organization TEXT DEFAULT '',
          city TEXT DEFAULT '',note TEXT DEFAULT '',status TEXT NOT NULL DEFAULT 'pending',
          created_at TEXT NOT NULL,approved_at TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS orders(
          id INTEGER PRIMARY KEY AUTOINCREMENT,code TEXT UNIQUE NOT NULL,user_id INTEGER NOT NULL,
          client_name TEXT NOT NULL,client_phone TEXT NOT NULL,workplace TEXT NOT NULL,width REAL NOT NULL,
          height REAL NOT NULL,area REAL NOT NULL,products TEXT NOT NULL,delivery_to TEXT NOT NULL,
          rail INTEGER NOT NULL DEFAULT 0,installation INTEGER NOT NULL DEFAULT 0,install_place TEXT DEFAULT '',
          note TEXT DEFAULT '',site_photo TEXT DEFAULT '',status TEXT NOT NULL DEFAULT 'new',
          created_at TEXT NOT NULL,updated_at TEXT NOT NULL,FOREIGN KEY(user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS designs(
          id INTEGER PRIMARY KEY AUTOINCREMENT,order_id INTEGER NOT NULL,version INTEGER NOT NULL,
          filename TEXT NOT NULL,original_name TEXT DEFAULT '',admin_note TEXT DEFAULT '',
          status TEXT NOT NULL DEFAULT 'pending',created_at TEXT NOT NULL,decided_at TEXT DEFAULT '',
          FOREIGN KEY(order_id) REFERENCES orders(id)
        );
        CREATE TABLE IF NOT EXISTS feedback(
          id INTEGER PRIMARY KEY AUTOINCREMENT,design_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
          text TEXT DEFAULT '',voice_file TEXT DEFAULT '',created_at TEXT NOT NULL,
          FOREIGN KEY(design_id) REFERENCES designs(id),FOREIGN KEY(user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY AUTOINCREMENT,order_id INTEGER,actor TEXT NOT NULL,action TEXT NOT NULL,
          details TEXT DEFAULT '',created_at TEXT NOT NULL
        );
        """)
        for k,v in {"admin_pin":"2580","bot_token":"","admin_tg_id":"","public_url":""}.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",(k,v))

def get_setting(k,d=""):
    with conn() as c:
        r=c.execute("SELECT value FROM settings WHERE key=?",(k,)).fetchone()
        return r["value"] if r else d

def set_setting(k,v):
    with conn() as c:c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(k,v))

def rowdict(r): return dict(r) if r else None

def event(order_id,actor,action,details=""):
    with conn() as c:c.execute("INSERT INTO events(order_id,actor,action,details,created_at) VALUES(?,?,?,?,?)",(order_id,actor,action,details,now()))

def save_file(filename,data,prefix):
    ext=Path(filename or "").suffix.lower()
    if ext not in {".jpg",".jpeg",".png",".webp",".gif",".pdf",".mp3",".m4a",".ogg",".wav",".webm",".aac"}:ext=""
    name=f"{prefix}_{uuid.uuid4().hex}{ext}"
    (UPLOAD_DIR/name).write_bytes(data)
    return name

def next_code(c):
    y=datetime.now().year
    n=(c.execute("SELECT COALESCE(MAX(id),0)+1 n FROM orders").fetchone()["n"])
    return f"BNR-{y}-{n:05d}"

def parse_multipart(content_type, body):
    raw=(f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n").encode()+body
    msg=BytesParser(policy=email_policy).parsebytes(raw)
    fields,files={},{}
    if not msg.is_multipart():return fields,files
    for p in msg.iter_parts():
        name=p.get_param("name",header="content-disposition")
        if not name:continue
        data=p.get_payload(decode=True) or b""
        fn=p.get_filename()
        if fn:files[name]=(fn,data,p.get_content_type())
        else:fields[name]=data.decode(p.get_content_charset() or "utf-8",errors="replace")
    return fields,files

def tg_api(method,payload=None,timeout=25):
    token=get_setting("bot_token").strip()
    if not token:return False,"BOT TOKEN не задан"
    req=urllib.request.Request(
      f"https://api.telegram.org/bot{token}/{method}",
      data=json.dumps(payload or {}).encode(),
      headers={"Content-Type":"application/json"}
    )
    try:
        with urllib.request.urlopen(req,timeout=timeout) as r:d=json.loads(r.read())
        return (True,d.get("result")) if d.get("ok") else (False,d.get("description","Telegram error"))
    except Exception as e:return False,str(e)

def send_message(chat_id,text,with_app=True):
    payload={"chat_id":chat_id,"text":text,"parse_mode":"HTML"}
    public=get_setting("public_url").rstrip("/")
    if with_app and public.startswith("https://"):
        payload["reply_markup"]={"inline_keyboard":[[{"text":"Открыть заявки","web_app":{"url":public+"/mini"}}]]}
    return tg_api("sendMessage",payload)

def notify_admin(text):
    x=get_setting("admin_tg_id").strip()
    if x:send_message(x,text)

def notify_user(tg_id,text): send_message(tg_id,text)

def validate_init_data(raw,max_age=86400):
    token=get_setting("bot_token").strip()
    if not token:return None,"BOT TOKEN не задан"
    try:
        data=dict(urllib.parse.parse_qsl(raw,keep_blank_values=True))
        got=data.pop("hash","");data.pop("signature",None)
        check="\n".join(f"{k}={v}" for k,v in sorted(data.items()))
        secret=hmac.new(b"WebAppData",token.encode(),hashlib.sha256).digest()
        calc=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc,got):return None,"Неверная подпись Telegram"
        ad=int(data.get("auth_date","0") or 0)
        if ad and abs(time.time()-ad)>max_age:return None,"Сессия Telegram устарела"
        user=json.loads(data.get("user","{}"))
        if not user.get("id"):return None,"Telegram не передал пользователя"
        return user,""
    except Exception as e:return None,str(e)

def bot_loop():
    offset=0
    log("Telegram polling started")
    while not BOT_STOP.is_set():
        if not get_setting("bot_token").strip():
            BOT_STOP.wait(3);continue
        ok,res=tg_api("getUpdates",{"offset":offset,"timeout":20,"allowed_updates":["message"]},timeout=25)
        if not ok:
            BOT_STOP.wait(3);continue
        for u in res or []:
            offset=max(offset,int(u.get("update_id",0))+1)
            m=u.get("message") or {}; text=(m.get("text") or "").strip()
            if text.startswith("/start"):
                send_message((m.get("chat") or {}).get("id"),"Добро пожаловать в <b>FATIR DesignFlow</b>.\nНажмите кнопку ниже, чтобы открыть Mini App.")
    log("Telegram polling stopped")

def start_bot():
    global BOT_THREAD
    if BOT_THREAD and BOT_THREAD.is_alive():return
    BOT_STOP.clear();BOT_THREAD=threading.Thread(target=bot_loop,daemon=True);BOT_THREAD.start()

def cookies(s):
    out={}
    for x in (s or "").split(";"):
        if "=" in x:
            k,v=x.strip().split("=",1);out[k]=v
    return out

def is_local(host):
    return (host or "").split(":")[0].lower() in {"127.0.0.1","localhost","::1"}

def request_public(handler):
    proto=(handler.headers.get("X-Forwarded-Proto","").split(",")[0].strip())
    host=(handler.headers.get("X-Forwarded-Host","").split(",")[0].strip() or handler.headers.get("Host",""))
    if proto=="https" and host and not is_local(host):return f"https://{host}".rstrip("/")
    return get_setting("public_url").rstrip("/")

class H(BaseHTTPRequestHandler):
    server_version="FATIR-MiniApp/1.0"
    def log_message(self,fmt,*args):log(f"{self.client_address[0]} {fmt%args}")
    def sendb(self,status,body,ctype="text/plain; charset=utf-8",extra=None):
        self.send_response(status);self.send_header("Content-Type",ctype);self.send_header("Content-Length",str(len(body)));self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff")
        if extra:
            for k,v in extra.items():self.send_header(k,v)
        self.end_headers();self.wfile.write(body)
    def js(self,obj,status=200,extra=None):self.sendb(status,json.dumps(obj,ensure_ascii=False).encode(),"application/json; charset=utf-8",extra)
    def page(self,name):
        p=STATIC_DIR/name
        if not p.exists():self.js({"error":"not found"},404);return
        self.sendb(200,p.read_bytes(),"text/html; charset=utf-8")
    def body(self):
        n=int(self.headers.get("Content-Length","0") or 0)
        if n>MAX_UPLOAD:raise ValueError("Файл слишком большой")
        return self.rfile.read(n)
    def body_json(self):return json.loads(self.body().decode() or "{}")
    def admin_ok(self):
        t=cookies(self.headers.get("Cookie","")).get("fatir_admin","")
        if SESSIONS.get(t,0)<time.time():
            SESSIONS.pop(t,None);return False
        return True
    def need_admin(self):
        if not self.admin_ok():self.js({"error":"Требуется вход"},401);return False
        return True
    def mini_ctx(self):
        raw=self.headers.get("X-Telegram-Init-Data","")
        if raw:
            tg,err=validate_init_data(raw)
            if not tg:return None,err
        else:
            demo=self.headers.get("X-Demo-User","")
            if not (is_local(self.headers.get("Host","")) and demo):return None,"Откройте Mini App из Telegram"
            tg={"id":int(demo),"first_name":"Demo","last_name":"User","username":"demo"}
        with conn() as c:r=c.execute("SELECT * FROM users WHERE tg_id=?",(int(tg["id"]),)).fetchone()
        return {"tg":tg,"user":rowdict(r)},""

    def do_GET(self):
        try:
            p=urllib.parse.urlparse(self.path); path=p.path; q=urllib.parse.parse_qs(p.query)
            if path=="/":self.send_response(302);self.send_header("Location","/admin");self.end_headers();return
            if path=="/health":self.js({"ok":True,"version":APP_VERSION});return
            if path=="/mini":self.page("mini.html");return
            if path=="/admin":self.page("admin.html");return
            if path.startswith("/files/"):
                n=Path(path.split("/files/",1)[1]).name; f=UPLOAD_DIR/n
                if not f.exists():self.js({"error":"Файл не найден"},404);return
                self.sendb(200,f.read_bytes(),mimetypes.guess_type(f.name)[0] or "application/octet-stream");return
            if path=="/api/me":
                ctx,err=self.mini_ctx()
                if not ctx:self.js({"error":err},401);return
                u=ctx["user"]
                if not u:self.js({"state":"unregistered","user":None,"approvals":0});return
                ap=0
                if u["status"]=="approved":
                    with conn() as c:ap=c.execute("SELECT COUNT(*) c FROM designs d JOIN orders o ON o.id=d.order_id WHERE o.user_id=? AND d.status='pending'",(u["id"],)).fetchone()["c"]
                self.js({"state":u["status"],"user":u,"approvals":ap});return
            if path=="/api/orders":
                ctx,err=self.mini_ctx();u=ctx["user"] if ctx else None
                if not u or u["status"]!="approved":self.js({"error":err or "Нет доступа"},401);return
                scope=(q.get("scope") or ["all"])[0];w="user_id=?";params=[u["id"]]
                if scope=="active":w+=" AND status NOT IN ('ready','completed','cancelled')"
                if scope=="ready":w+=" AND status IN ('ready','completed')"
                with conn() as c:rows=c.execute(f"SELECT * FROM orders WHERE {w} ORDER BY id DESC",params).fetchall()
                out=[]
                for r in rows:
                    d=dict(r);d["products_text"]=", ".join(json.loads(d["products"]));d["created_short"]=d["created_at"][:10];d["status_label"]=STATUS.get(d["status"],d["status"]);out.append(d)
                self.js({"orders":out});return
            if path=="/api/designs/pending":
                ctx,err=self.mini_ctx();u=ctx["user"] if ctx else None
                if not u or u["status"]!="approved":self.js({"error":err or "Нет доступа"},401);return
                with conn() as c:rows=c.execute("SELECT d.*,o.code,o.client_name FROM designs d JOIN orders o ON o.id=d.order_id WHERE o.user_id=? AND d.status='pending' ORDER BY d.id DESC",(u["id"],)).fetchall()
                out=[]
                for r in rows:
                    d=dict(r);d["file_url"]="/files/"+d["filename"];out.append(d)
                self.js({"designs":out});return
            if path.startswith("/api/admin/"):
                if not self.need_admin():return
                if path=="/api/admin/dashboard":
                    with conn() as c:
                        counts={s:c.execute("SELECT COUNT(*) c FROM orders WHERE status=?",(s,)).fetchone()["c"] for s in STATUS}
                        rows=c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 8").fetchall()
                    recent=[]
                    for r in rows:
                        d=dict(r);d["status_label"]=STATUS.get(d["status"],d["status"]);recent.append(d)
                    self.js({"new":counts["new"],"approval":counts["approval"],"production":counts["production"],"completed":counts["completed"],"recent":recent});return
                if path=="/api/admin/registrations":
                    with conn() as c:rows=c.execute("SELECT * FROM users ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END,id DESC").fetchall()
                    self.js({"users":[dict(x) for x in rows]});return
                if path=="/api/admin/orders":
                    with conn() as c:rows=c.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
                    out=[]
                    for r in rows:
                        d=dict(r);d["status_label"]=STATUS.get(d["status"],d["status"]);out.append(d)
                    self.js({"orders":out});return
                if path=="/api/admin/order":
                    oid=int((q.get("id") or ["0"])[0])
                    with conn() as c:
                        o=c.execute("SELECT o.*,u.full_name submitter,u.tg_id submitter_tg FROM orders o JOIN users u ON u.id=o.user_id WHERE o.id=?",(oid,)).fetchone()
                        ds=c.execute("""SELECT d.*,
                        (SELECT text FROM feedback f WHERE f.design_id=d.id ORDER BY id DESC LIMIT 1) feedback_text,
                        (SELECT voice_file FROM feedback f WHERE f.design_id=d.id ORDER BY id DESC LIMIT 1) voice_file
                        FROM designs d WHERE order_id=? ORDER BY version DESC""",(oid,)).fetchall()
                    if not o:self.js({"error":"Заявка не найдена"},404);return
                    od=dict(o);od["products_text"]=", ".join(json.loads(od["products"]));od["site_photo_url"]=("/files/"+od["site_photo"]) if od["site_photo"] else ""
                    designs=[]
                    for r in ds:
                        d=dict(r);d["file_url"]="/files/"+d["filename"];d["voice_url"]=("/files/"+d["voice_file"]) if d["voice_file"] else "";designs.append(d)
                    self.js({"order":od,"designs":designs,"statuses":list(STATUS.items())});return
                if path=="/api/admin/settings":
                    t=get_setting("bot_token")
                    self.js({"bot_token_mask":("•"*10+t[-5:]) if t else "","admin_tg_id":get_setting("admin_tg_id"),"public_url":request_public(self)});return
            self.js({"error":"Не найдено"},404)
        except Exception as e:
            log(traceback.format_exc());self.js({"error":str(e)},500)

    def do_POST(self):
        try:
            path=urllib.parse.urlparse(self.path).path
            if path=="/api/register":
                ctx,err=self.mini_ctx()
                if not ctx:self.js({"error":err},401);return
                b=self.body_json();tg=ctx["tg"]
                if not b.get("full_name","").strip() or not b.get("phone","").strip():self.js({"error":"Имя и телефон обязательны"},400);return
                with conn() as c:
                    if c.execute("SELECT id FROM users WHERE tg_id=?",(int(tg["id"]),)).fetchone():self.js({"error":"Регистрация уже существует"},409);return
                    c.execute("INSERT INTO users(tg_id,username,tg_first_name,tg_last_name,role,full_name,phone,organization,city,note,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (int(tg["id"]),tg.get("username",""),tg.get("first_name",""),tg.get("last_name",""),b.get("role","employee"),b["full_name"].strip(),b["phone"].strip(),b.get("organization","").strip(),b.get("city","").strip(),b.get("note","").strip(),"pending",now()))
                notify_admin(f"🆕 <b>Новая регистрация</b>\n{html.escape(b['full_name'].strip())}\n{html.escape(b['phone'].strip())}")
                self.js({"ok":True});return
            if path=="/api/orders/new":
                ctx,err=self.mini_ctx();u=ctx["user"] if ctx else None
                if not u or u["status"]!="approved":self.js({"error":err or "Нет доступа"},401);return
                ct=self.headers.get("Content-Type","");f,files=parse_multipart(ct,self.body())
                for k in ["client_name","client_phone","workplace","width","height","products","delivery_to"]:
                    if not f.get(k,"").strip():self.js({"error":"Заполните обязательные поля"},400);return
                w=float(f["width"]);h=float(f["height"]);products=json.loads(f["products"])
                if w<=0 or h<=0 or not products:self.js({"error":"Проверьте размер и продукцию"},400);return
                inst=f.get("installation")=="1"
                if inst and not f.get("install_place","").strip():self.js({"error":"Укажите место установки"},400);return
                photo=""
                if "site_photo" in files:
                    fn,data,_=files["site_photo"];photo=save_file(fn,data,"site")
                with conn() as c:
                    code=next_code(c);ts=now()
                    cur=c.execute("INSERT INTO orders(code,user_id,client_name,client_phone,workplace,width,height,area,products,delivery_to,rail,installation,install_place,note,site_photo,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (code,u["id"],f["client_name"].strip(),f["client_phone"].strip(),f["workplace"].strip(),w,h,round(w*h,2),json.dumps(products,ensure_ascii=False),f["delivery_to"].strip(),f.get("rail")=="1",inst,f.get("install_place","").strip(),f.get("note","").strip(),photo,"new",ts,ts))
                    oid=cur.lastrowid
                event(oid,u["full_name"],"created","Заявка создана");notify_admin(f"🆕 <b>{code}</b>\nКлиент: {html.escape(f['client_name'])}\nРазмер: {w} × {h} м")
                self.js({"ok":True,"code":code});return
            if path.startswith("/api/design/") and path.endswith("/decision"):
                ctx,err=self.mini_ctx();u=ctx["user"] if ctx else None
                if not u or u["status"]!="approved":self.js({"error":err or "Нет доступа"},401);return
                did=int(path.split("/")[3]);ct=self.headers.get("Content-Type","");f,files=parse_multipart(ct,self.body());action=f.get("action","")
                with conn() as c:
                    d=c.execute("SELECT d.*,o.user_id,o.id order_id,o.code FROM designs d JOIN orders o ON o.id=d.order_id WHERE d.id=?",(did,)).fetchone()
                    if not d or d["user_id"]!=u["id"]:self.js({"error":"Дизайн не найден"},404);return
                    if d["status"]!="pending":self.js({"error":"Дизайн уже обработан"},409);return
                    if action=="approve":
                        c.execute("UPDATE designs SET status='approved',decided_at=? WHERE id=?",(now(),did));c.execute("UPDATE orders SET status='approved',updated_at=? WHERE id=?",(now(),d["order_id"]))
                    elif action=="changes":
                        text=f.get("text","").strip();voice=""
                        if "voice" in files:
                            fn,data,_=files["voice"];voice=save_file(fn,data,"voice")
                        if not text and not voice:self.js({"error":"Добавьте текст или голос"},400);return
                        c.execute("UPDATE designs SET status='changes',decided_at=? WHERE id=?",(now(),did));c.execute("UPDATE orders SET status='changes',updated_at=? WHERE id=?",(now(),d["order_id"]));c.execute("INSERT INTO feedback(design_id,user_id,text,voice_file,created_at) VALUES(?,?,?,?,?)",(did,u["id"],text,voice,now()))
                    else:self.js({"error":"Неверное действие"},400);return
                notify_admin(f"🎨 <b>{d['code']}</b>: "+("согласовано" if action=="approve" else "получены правки"));self.js({"ok":True});return
            if path=="/api/admin/login":
                b=self.body_json()
                if str(b.get("pin",""))!=get_setting("admin_pin","2580"):self.js({"error":"Неверный PIN"},401);return
                t=secrets.token_urlsafe(32);SESSIONS[t]=time.time()+SESSION_TTL;self.js({"ok":True},extra={"Set-Cookie":f"fatir_admin={t}; Path=/; HttpOnly; SameSite=Lax"});return
            if path.startswith("/api/admin/"):
                if not self.need_admin():return
                if path=="/api/admin/user/access":
                    b=self.body_json();uid=int(b.get("id",0));st=b.get("status")
                    if st not in {"approved","rejected"}:self.js({"error":"Неверный статус"},400);return
                    with conn() as c:
                        u=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
                        if not u:self.js({"error":"Не найден"},404);return
                        c.execute("UPDATE users SET status=?,approved_at=? WHERE id=?",(st,now() if st=="approved" else "",uid))
                    notify_user(u["tg_id"],"✅ Доступ к FATIR DesignFlow разрешён." if st=="approved" else "❌ Регистрация отклонена.");self.js({"ok":True});return
                if path=="/api/admin/order/status":
                    b=self.body_json();oid=int(b.get("id",0));st=b.get("status")
                    if st not in STATUS:self.js({"error":"Неверный статус"},400);return
                    with conn() as c:c.execute("UPDATE orders SET status=?,updated_at=? WHERE id=?",(st,now(),oid))
                    self.js({"ok":True});return
                if path=="/api/admin/design/upload":
                    ct=self.headers.get("Content-Type","");f,files=parse_multipart(ct,self.body());oid=int(f.get("order_id","0"))
                    if "file" not in files:self.js({"error":"Выберите файл"},400);return
                    fn,data,_=files["file"];stored=save_file(fn,data,"design")
                    with conn() as c:
                        o=c.execute("SELECT o.*,u.tg_id FROM orders o JOIN users u ON u.id=o.user_id WHERE o.id=?",(oid,)).fetchone()
                        if not o:self.js({"error":"Заявка не найдена"},404);return
                        v=c.execute("SELECT COALESCE(MAX(version),0)+1 v FROM designs WHERE order_id=?",(oid,)).fetchone()["v"]
                        c.execute("UPDATE designs SET status='superseded' WHERE order_id=? AND status='pending'",(oid,))
                        c.execute("INSERT INTO designs(order_id,version,filename,original_name,admin_note,status,created_at) VALUES(?,?,?,?,?,'pending',?)",(oid,v,stored,fn,f.get("note","").strip(),now()))
                        c.execute("UPDATE orders SET status='approval',updated_at=? WHERE id=?",(now(),oid))
                    notify_user(o["tg_id"],f"🎨 Дизайн <b>{o['code']}</b> готов к согласованию.");self.js({"ok":True,"version":v});return
                if path=="/api/admin/settings":
                    b=self.body_json();token=(b.get("bot_token") or "").strip() or get_setting("bot_token");set_setting("bot_token",token);set_setting("admin_tg_id",(b.get("admin_tg_id") or "").strip());pub=(b.get("public_url") or "").strip().rstrip("/")
                    if pub:set_setting("public_url",pub)
                    start_bot();self.js({"ok":True});return
                if path=="/api/admin/telegram/setup":
                    base=request_public(self)
                    if not base.startswith("https://"):self.js({"error":"Mini App должен быть открыт по публичному HTTPS. После размещения на HTTPS-сервере URL определится автоматически."},400);return
                    set_setting("public_url",base)
                    ok,me=tg_api("getMe")
                    if not ok:self.js({"error":"BOT TOKEN: "+str(me)},400);return
                    ok,res=tg_api("setChatMenuButton",{"menu_button":{"type":"web_app","text":"Открыть заявки","web_app":{"url":base+"/mini"}}})
                    if not ok:self.js({"error":"Кнопка Mini App: "+str(res)},400);return
                    tg_api("setMyCommands",{"commands":[{"command":"start","description":"Открыть FATIR DesignFlow"}]})
                    start_bot();self.js({"ok":True,"message":f"Подключено к @{me.get('username','bot')}. Кнопка «Открыть заявки» активна."});return
            self.js({"error":"Не найдено"},404)
        except ValueError as e:self.js({"error":str(e)},400)
        except Exception as e:log(traceback.format_exc());self.js({"error":str(e)},500)

def serve():
    init_db();start_bot();srv=ThreadingHTTPServer((HOST,PORT),H);log(f"FATIR MiniApp {APP_VERSION} http://{HOST}:{PORT}")
    try:srv.serve_forever()
    finally:BOT_STOP.set();srv.server_close()

def self_test():
    import tempfile, urllib.error, threading
    global DATA_DIR,UPLOAD_DIR,DB_PATH,LOG_PATH
    td=Path(tempfile.mkdtemp(prefix="fatir_mini_test_"));DATA_DIR=td;UPLOAD_DIR=td/"uploads";UPLOAD_DIR.mkdir();DB_PATH=td/"db.sqlite";LOG_PATH=td/"log.txt";init_db()
    srv=ThreadingHTTPServer(("127.0.0.1",0),H);port=srv.server_address[1];threading.Thread(target=srv.serve_forever,daemon=True).start();base=f"http://127.0.0.1:{port}"
    def req(path,method="GET",data=None,headers=None,cookie=""):
        h=dict(headers or {})
        if cookie:h["Cookie"]=cookie
        r=urllib.request.Request(base+path,data=data,method=method,headers=h)
        try:
            with urllib.request.urlopen(r,timeout=5) as x:return x.status,x.read(),x.headers
        except urllib.error.HTTPError as e:return e.code,e.read(),e.headers
    def mp(fields,files):
        b="----FATIR"+uuid.uuid4().hex;parts=[]
        for k,v in fields.items():parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        for k,(fn,d,ct) in files.items():parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fn}\"\r\nContent-Type: {ct}\r\n\r\n".encode()+d+b"\r\n")
        parts.append(f"--{b}--\r\n".encode());return f"multipart/form-data; boundary={b}",b"".join(parts)
    try:
        assert req("/health")[0]==200
        assert req("/mini?demo_user=900001")[0]==200
        h={"X-Demo-User":"900001","Content-Type":"application/json"};reg={"role":"employee","full_name":"Test User","phone":"927777777","organization":"FATIR","city":"Khujand","note":""}
        assert req("/api/register","POST",json.dumps(reg).encode(),h)[0]==200
        st,b,hd=req("/api/admin/login","POST",json.dumps({"pin":"2580"}).encode(),{"Content-Type":"application/json"});assert st==200;cookie=hd.get("Set-Cookie").split(";",1)[0]
        users=json.loads(req("/api/admin/registrations",headers={},cookie=cookie)[1])["users"];uid=users[0]["id"]
        assert req("/api/admin/user/access","POST",json.dumps({"id":uid,"status":"approved"}).encode(),{"Content-Type":"application/json"},cookie)[0]==200
        ct,body=mp({"client_name":"Client","client_phone":"900","workplace":"Khujand","width":"8","height":"3.1","products":json.dumps(["Мука FATIR"],ensure_ascii=False),"delivery_to":"Альянс","rail":"1","installation":"1","install_place":"Center","note":""},{"site_photo":("a.jpg",b"\xff\xd8\xff\xd9","image/jpeg")})
        assert req("/api/orders/new","POST",body,{"X-Demo-User":"900001","Content-Type":ct})[0]==200
        orders=json.loads(req("/api/admin/orders",cookie=cookie)[1])["orders"];oid=orders[0]["id"];assert abs(orders[0]["area"]-24.8)<0.001
        ct,body=mp({"order_id":str(oid),"note":"V1"},{"file":("d.png",b"\x89PNG\r\n\x1a\n","image/png")})
        assert req("/api/admin/design/upload","POST",body,{"Content-Type":ct},cookie)[0]==200
        d=json.loads(req("/api/designs/pending",headers={"X-Demo-User":"900001"})[1])["designs"][0]
        ct,body=mp({"action":"changes","text":"Logo bigger"},{"voice":("v.webm",b"voice","audio/webm")})
        assert req(f"/api/design/{d['id']}/decision","POST",body,{"X-Demo-User":"900001","Content-Type":ct})[0]==200
        ct,body=mp({"order_id":str(oid),"note":"V2"},{"file":("d2.png",b"\x89PNG\r\n\x1a\n","image/png")})
        assert req("/api/admin/design/upload","POST",body,{"Content-Type":ct},cookie)[0]==200
        d2=json.loads(req("/api/designs/pending",headers={"X-Demo-User":"900001"})[1])["designs"][0]
        ct,body=mp({"action":"approve"},{})
        assert req(f"/api/design/{d2['id']}/decision","POST",body,{"X-Demo-User":"900001","Content-Type":ct})[0]==200
        print("SELF TEST OK")
        return 0
    finally:
        srv.shutdown();srv.server_close();shutil.rmtree(td,ignore_errors=True)

if __name__=="__main__":
    if "--self-test" in sys.argv:sys.exit(self_test())
    serve()
