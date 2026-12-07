"""Private notification panel, WSGI application. Python 3.10+."""
import base64, csv, hmac, io, json, logging, os, re, sqlite3, time, uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlsplit,parse_qs
from wsgiref.simple_server import make_server

ROOT = Path(__file__).resolve().parent
INTERVAL = 180
DEVICE_TIMEOUT = 120
LANGS = {"ru", "kk"}
SCHEMA = [
"""CREATE TABLE IF NOT EXISTS notify_contacts (
phone TEXT PRIMARY KEY, name TEXT NOT NULL, language TEXT NOT NULL, consent INTEGER NOT NULL DEFAULT 0)""",
"""CREATE TABLE IF NOT EXISTS notify_control (
id INTEGER PRIMARY KEY, campaign TEXT, next_at DOUBLE PRECISION NOT NULL DEFAULT 0)""",
"""CREATE TABLE IF NOT EXISTS notify_campaigns (
id TEXT PRIMARY KEY, mode TEXT NOT NULL, status TEXT NOT NULL, ru TEXT NOT NULL, kk TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS notify_jobs (
id TEXT PRIMARY KEY, campaign TEXT NOT NULL, phone TEXT NOT NULL, language TEXT NOT NULL,
message TEXT NOT NULL, status TEXT NOT NULL, seq INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '')""",
"""CREATE TABLE IF NOT EXISTS notify_history_events (
job_id TEXT PRIMARY KEY, phone TEXT NOT NULL, message TEXT NOT NULL, event_at DOUBLE PRECISION NOT NULL,
linked_conversation TEXT)""",
"INSERT INTO notify_control(id, next_at) VALUES (1,0) ON CONFLICT(id) DO NOTHING",
]
class PanelError(Exception): pass

class Store:
    def __init__(self, path=None, database_url=None):
        self.url = database_url or os.getenv("NOTIFY_DATABASE_URL")
        self.path = str(path or os.getenv("NOTIFY_SQLITE_PATH", ROOT / "notifications.sqlite3"))
        with self.tx() as q:
            if self.url:
                q("SELECT pg_advisory_xact_lock(748132011)")
                q("CREATE SCHEMA IF NOT EXISTS sticker_notify_private")
                q("REVOKE ALL ON SCHEMA sticker_notify_private FROM PUBLIC")
            for sql in SCHEMA: q(sql)

    @contextmanager
    def tx(self, lock=False):
        if self.url:
            import psycopg
            from psycopg.rows import dict_row
            conn = psycopg.connect(self.url, row_factory=dict_row, connect_timeout=5, prepare_threshold=None)
        else:
            conn = sqlite3.connect(self.path, timeout=20)
            conn.row_factory = sqlite3.Row
        def q(sql, args=()):
            return conn.execute(sql.replace("?", "%s") if self.url else sql, args)
        try:
            if not self.url: conn.execute("BEGIN IMMEDIATE" if lock else "BEGIN")
            else:
                q("SET LOCAL search_path TO sticker_notify_private")
                if lock: q("SELECT id FROM notify_control WHERE id=1 FOR UPDATE")
            yield q
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def import_csv(self, content):
        rows = csv.DictReader(io.StringIO(content.lstrip("\ufeff")))
        if not {"phone","name","language"}.issubset(rows.fieldnames or []):
            raise PanelError("CSV должен содержать phone, name, language.")
        count=0
        with self.tx(True) as q:
            for r in rows:
                p=(r.get("phone") or "").strip()
                l=(r.get("language") or "").strip().lower()
                name=(r.get("name") or "").strip()
                if not re.fullmatch(r"7\d{10}",p) or l not in LANGS or not name:
                    raise PanelError("Некорректная строка CSV; импорт отменён.")
                q("""INSERT INTO notify_contacts(phone,name,language,consent) VALUES (?,?,?,0)
                ON CONFLICT(phone) DO UPDATE SET name=excluded.name, language=excluded.language""",(p,name,l))
                count+=1
        return count
    def add_contact(self, phone, name, language, consent):
        if not isinstance(phone,str) or not re.fullmatch(r"[+0-9 ()-]+",phone):
            raise PanelError("Введите номер в международном формате.")
        phone=re.sub(r"[^0-9]","",phone)
        if len(phone)==11 and phone.startswith("8"): phone="7"+phone[1:]
        if not re.fullmatch(r"7[0-9]{10}",phone):
            raise PanelError("Нужен номер Казахстана/России: +7 и 10 цифр.")
        if not isinstance(name,str) or not name.strip() or len(name)>200 or language not in LANGS or type(consent) is not bool:
            raise PanelError("Проверьте имя, язык и согласие.")
        with self.tx(True) as q:
            if q("SELECT phone FROM notify_contacts WHERE phone=?",(phone,)).fetchone():
                raise PanelError("Этот номер уже есть в базе.")
            q("INSERT INTO notify_contacts(phone,name,language,consent) VALUES (?,?,?,?)",(phone,name.strip(),language,int(consent)))
        return phone
    def update(self, phone, language, consent):
        if language not in LANGS or type(consent) is not bool: raise PanelError("Некорректные данные.")
        with self.tx(True) as q:
            if not q("SELECT phone FROM notify_contacts WHERE phone=?",(phone,)).fetchone(): raise PanelError("Контакт не найден.")
            q("UPDATE notify_contacts SET language=?,consent=? WHERE phone=?",(language,int(consent),phone))
    def state(self):
        with self.tx() as q:
            c=q("SELECT * FROM notify_control WHERE id=1").fetchone()
            campaign=q("SELECT * FROM notify_campaigns WHERE id=?",(c["campaign"],)).fetchone()
            jobs=q("SELECT * FROM notify_jobs WHERE campaign=? ORDER BY seq",(c["campaign"],)).fetchall()
            contacts=q("SELECT * FROM notify_contacts ORDER BY name,phone").fetchall()
        return {"contacts":[dict(x) for x in contacts], "campaign":dict(campaign) if campaign else None,
                "jobs":[dict(x) for x in jobs], "next_at":c["next_at"], "live_available":live_ready()}
    def start(self, phones, ru, kk, mode):
        if mode not in ("demo","live"): raise PanelError("Неизвестный режим.")
        if not isinstance(phones,list) or not phones or len(phones)>10000 or any(not isinstance(p,str) for p in phones): raise PanelError("Выберите получателей.")
        if any(not isinstance(t,str) or len(t)>4096 for t in (ru,kk)): raise PanelError("Максимум 4096 символов в каждом поле.")
        if mode=="live" and not live_ready(): raise PanelError("Tasker ещё не подключён.")
        with self.tx(True) as q:
            c=q("SELECT * FROM notify_control WHERE id=1").fetchone()
            if q("SELECT id FROM notify_jobs WHERE status IN ('waking','dispatching')").fetchone(): raise PanelError("Есть отправка с неподтверждённым результатом; проверьте журнал перед новой кампанией.")
            if c["campaign"] and q("SELECT id FROM notify_jobs WHERE campaign=? AND status='pending'",(c["campaign"],)).fetchone():
                raise PanelError("Сначала завершите или остановите текущую очередь.")
            selected=[]
            for phone in dict.fromkeys(phones):
                x=q("SELECT * FROM notify_contacts WHERE phone=?",(phone,)).fetchone()
                if not x: raise PanelError("Контакт не найден.")
                if mode=="live" and not x["consent"]: raise PanelError("Не для всех выбранных контактов подтверждено согласие.")
                message=ru if x["language"]=="ru" else kk
                if not message.strip(): raise PanelError("Заполните текст для каждого выбранного языка.")
                selected.append((phone,x["language"],message))
            cid=uuid.uuid4().hex
            now=time.time()
            q("INSERT INTO notify_campaigns VALUES (?,?,?,?,?,?)",(cid,mode,"running",ru,kk,now))
            for i,(p,l,m) in enumerate(selected):
                q("INSERT INTO notify_jobs(id,campaign,phone,language,message,status,seq) VALUES (?,?,?,?,?,?,?)",(uuid.uuid4().hex,cid,p,l,m,"pending",i))
            q("UPDATE notify_control SET campaign=?,next_at=? WHERE id=1",(cid,max(now,c["next_at"])))
        return cid
    def stop(self):
        with self.tx(True) as q:
            c=q("SELECT campaign FROM notify_control WHERE id=1").fetchone()["campaign"]
            q("UPDATE notify_jobs SET status='cancelled' WHERE campaign=? AND status IN ('pending','waking')",(c,))
            q("UPDATE notify_campaigns SET status='stopped' WHERE id=? AND status='running'",(c,))
    def claim(self, now=None):
        now=time.time() if now is None else now
        with self.tx(True) as q:
            c=q("SELECT * FROM notify_control WHERE id=1").fetchone()
            if not c["campaign"] or c["next_at"]>now: return None
            campaign=q("SELECT * FROM notify_campaigns WHERE id=?",(c["campaign"],)).fetchone()
            if not campaign or campaign["status"]!="running": return None
            if q("SELECT id FROM notify_jobs WHERE status IN ('waking','dispatching')").fetchone(): return None
            job=q("SELECT * FROM notify_jobs WHERE campaign=? AND status='pending' ORDER BY seq LIMIT 1",(c["campaign"],)).fetchone()
            if not job:
                q("UPDATE notify_campaigns SET status='finished' WHERE id=?",(c["campaign"],));return None
            if campaign["mode"]=="live":
                x=q("SELECT consent FROM notify_contacts WHERE phone=?",(job["phone"],)).fetchone()
                if not x or not x["consent"]:
                    q("UPDATE notify_jobs SET status='cancelled',detail='Отозвано согласие' WHERE id=?",(job["id"],))
                    return None
            status="waking" if campaign["mode"]=="live" else "dispatching"
            q("UPDATE notify_jobs SET status=? WHERE id=?",(status,job["id"]))
            q("UPDATE notify_control SET next_at=? WHERE id=1",(now+INTERVAL,))
            return dict(job)|{"mode":campaign["mode"]}
    def _finish_locked(self,q,job,status,detail,expected):
        changed=q("UPDATE notify_jobs SET status=?,detail=? WHERE id=? AND status=?",
                  (status,detail,job["id"],expected)).rowcount
        if not changed: return False
        if status=="clicked":
            q("INSERT INTO notify_history_events(job_id,phone,message,event_at) VALUES (?,?,?,?) ON CONFLICT(job_id) DO NOTHING",
              (job["id"],job["phone"],job["message"],time.time()))
        if status in ("error","unknown"):
            q("UPDATE notify_campaigns SET status='stopped' WHERE id=?",(job["campaign"],))
            q("UPDATE notify_jobs SET status='cancelled' WHERE campaign=? AND status IN ('pending','waking')",(job["campaign"],))
        elif not q("SELECT id FROM notify_jobs WHERE campaign=? AND status IN ('pending','waking','dispatching')",(job["campaign"],)).fetchone():
            q("UPDATE notify_campaigns SET status='finished' WHERE id=? AND status='running'",(job["campaign"],))
        return True

    def finish(self, job, status, detail, expected="dispatching"):
        with self.tx(True) as q:
            return self._finish_locked(q,job,status,detail,expected)

    def expire(self, now=None):
        now=time.time() if now is None else now
        with self.tx(True) as q:
            c=q("SELECT * FROM notify_control WHERE id=1").fetchone()
            if now < c["next_at"]-INTERVAL+DEVICE_TIMEOUT: return
            job=q("SELECT * FROM notify_jobs WHERE campaign=? AND status IN ('waking','dispatching')",(c["campaign"],)).fetchone()
            if job:
                self._finish_locked(q,job,"unknown","Нет подтверждения телефона; проверьте чат вручную.",job["status"])

    def device_claim(self):
        now=time.time()
        with self.tx(True) as q:
            c=q("SELECT * FROM notify_control WHERE id=1").fetchone()
            campaign=q("SELECT * FROM notify_campaigns WHERE id=?",(c["campaign"],)).fetchone()
            if not campaign or campaign["status"]!="running" or campaign["mode"]!="live":
                return {"has_job":False}
            job=q("SELECT * FROM notify_jobs WHERE campaign=? AND status='waking'",(c["campaign"],)).fetchone()
            if not job: return {"has_job":False}
            if now>=c["next_at"]-INTERVAL+DEVICE_TIMEOUT:
                self._finish_locked(q,job,"unknown","Команда устарела.",'waking')
                return {"has_job":False}
            contact=q("SELECT consent FROM notify_contacts WHERE phone=?",(job["phone"],)).fetchone()
            if not contact or not contact["consent"]:
                self._finish_locked(q,job,"cancelled","Отозвано согласие.",'waking')
                return {"has_job":False}
            q("UPDATE notify_jobs SET status='dispatching' WHERE id=?",(job["id"],))
            q("UPDATE notify_control SET next_at=? WHERE id=1",(now+INTERVAL,))
            return {"has_job":True,"id":job["id"],"phone":job["phone"],"message":job["message"]}

    def device_result(self, job_id, status):
        if not isinstance(job_id,str) or not re.fullmatch(r"[0-9a-f]{32}",job_id) or status not in ("clicked","error","unknown"):
            raise PanelError("Некорректный результат.")
        detail={"clicked":"Tasker сообщил о нажатии кнопки. Доставка не проверена.",
                "error":"Телефон сообщил об ошибке; очередь остановлена.",
                "unknown":"Результат не подтверждён; очередь остановлена."}[status]
        with self.tx(True) as q:
            job=q("SELECT * FROM notify_jobs WHERE id=?",(job_id,)).fetchone()
            if not job: raise PanelError("Задание не найдено.")
            camp=q("SELECT mode FROM notify_campaigns WHERE id=?",(job["campaign"],)).fetchone()
            if not camp or camp["mode"]!="live": raise PanelError("Это не задание телефона.")
            if job["status"]==status: return True
            if not self._finish_locked(q,job,status,detail,"dispatching"):
                raise PanelError("Задание не ожидает результата.")
            return True

    def sync_dana_history(self, customer_id=None, conversation_id=None, job_id=None, redact=None):
        """Link a confirmed click to the exact existing Dana conversation, once.
        Unknown phones/conversations remain in the private event ledger.
        Never link a demo job or invent a WhatsApp chat ID.
        """
        if not self.url or os.getenv("NOTIFY_HISTORY_SYNC","1")!="1":
            return 0
        if redact is None:
            redact=lambda v: re.sub(r"https?://[^\s<>]+/order-draft\#token=[0-9a-f]{64}","[ссылка на черновик]",v,flags=re.I)
        normal="regexp_replace(COALESCE(phone::text,''),'[^0-9]','','g')"
        with self.tx(True) as q:
            args=[]
            sql="SELECT * FROM notify_history_events WHERE linked_conversation IS NULL"
            if job_id:
                sql+=" AND job_id=?";args.append(job_id)
            if customer_id is not None:
                row=q("SELECT phone FROM public.customers WHERE id::text=?",(str(customer_id),)).fetchone()
                if not row: return 0
                phone=re.sub(r"[^0-9]","",str(row["phone"] or ""))
                if len(phone)==11 and phone.startswith("8"): phone="7"+phone[1:]
                if not re.fullmatch(r"7[0-9]{10}",phone): return 0
                sql+=" AND phone=?";args.append(phone)
            sql+=" ORDER BY event_at LIMIT 200"
            events=q(sql,tuple(args)).fetchall()
            linked=0
            for e in events:
                candidates=q(f"SELECT id FROM public.customers WHERE {normal} IN (?,?) LIMIT 2",
                             (e["phone"],"8"+e["phone"][1:])).fetchall()
                if len(candidates)!=1: continue
                cid=candidates[0]["id"]
                if customer_id is not None and str(cid)!=str(customer_id): continue
                if conversation_id is not None:
                    conv=q("SELECT id FROM public.conversations WHERE id::text=? AND customer_id=? AND status='active'",
                           (str(conversation_id),cid)).fetchone()
                else:
                    conv=q("SELECT id FROM public.conversations WHERE customer_id=? AND status='active' ORDER BY created_at DESC LIMIT 1",(cid,)).fetchone()
                if not conv: continue
                ts=datetime.fromtimestamp(e["event_at"],timezone.utc)
                message="[Уведомление Tasker; нажатие подтверждено, доставка не проверена] "+redact(e["message"])
                q("INSERT INTO public.conversation_history(conversation_id,direction,message_type,message_text,created_at) VALUES (?,?,?,?,?)",
                  (conv["id"],"outbound","text",message,ts))
                q("UPDATE public.conversations SET last_message_at=? WHERE id=? AND (last_message_at IS NULL OR last_message_at<?)",(ts,conv["id"],ts))
                q("UPDATE notify_history_events SET linked_conversation=? WHERE job_id=?",(str(conv["id"]),e["job_id"]))
                linked+=1
            return linked


def wake_url():
    raw=os.getenv("NOTIFY_AUTOREMOTE_URL","")
    try:
        u=urlsplit(raw)
        q=parse_qs(u.query)
        if u.scheme=="https" and u.netloc=="autoremotejoaomgcd.appspot.com" and u.path=="/sendmessage" and q.get("message")==["nt"] and len(q.get("key",[]))==1 and q["key"][0]: return raw
    except Exception: pass
    return ""

def live_ready():
    return bool(wake_url() and len(os.getenv("NOTIFY_DEVICE_TOKEN",""))>=32)

def wake_device():
    url=wake_url()
    if not url: return False
    try:
        with urlopen(Request(url,method="GET"),timeout=15) as res:
            return 200<=res.status<300
    except Exception: return False

def worker(store):
    store.expire()
    job=store.claim()
    if not job: return False
    if job["mode"]=="demo":
        store.finish(job,"simulated","Тест: реальной отправки не было.")
    elif not live_ready() or not wake_device():
        store.finish(job,"unknown","Не подтверждена передача команды AutoRemote.",expected="waking")
    return True

def make_app(store):
    def app(env, respond):
        def result(code,obj,ctype="application/json",headers=()):
            data=json.dumps(obj,ensure_ascii=False).encode() if ctype=="application/json" else obj
            respond(code,[("Content-Type",ctype),("Content-Length",str(len(data))),("Cache-Control","no-store"),("X-Content-Type-Options","nosniff"),("X-Frame-Options","DENY"),("Referrer-Policy","no-referrer"),*headers]);return [data]
        path=env.get("PATH_INFO","/")
        method=env.get("REQUEST_METHOD")
        auth=env.get("HTTP_AUTHORIZATION","")
        if path in ("/api/device/claim","/api/device/result"):
            token=os.getenv("NOTIFY_DEVICE_TOKEN","")
            if len(token)<32 or not hmac.compare_digest(auth.encode(),("Bearer "+token).encode()):
                return result("401 Unauthorized",{"error":"Требуется токен телефона."})
            if method!="POST": return result("405 Method Not Allowed",{"error":"POST required"})
            try:
                n=int(env.get("CONTENT_LENGTH") or 0)
                if not 0<=n<=4096: raise PanelError("Неверный размер.")
                d=json.loads(env["wsgi.input"].read(n) or b"{}")
                if path.endswith("/claim"): return result("200 OK",store.device_claim())
                ok=store.device_result(d["id"],d["status"])
                if d["status"]=="clicked":
                    try: store.sync_dana_history(job_id=d["id"])
                    except Exception as exc:
                        logging.getLogger(__name__).warning("Notification history sync pending: %s",type(exc).__name__)
                return result("200 OK",{"ok":ok})
            except (PanelError,ValueError,TypeError,KeyError) as exc:
                return result("400 Bad Request",{"error":str(exc) if isinstance(exc,PanelError) else "Некорректный запрос."})
            except Exception:
                return result("500 Internal Server Error",{"error":"Ошибка сервера."})
        password=os.getenv("NOTIFY_ADMIN_PASSWORD","")
        if not password: return result("503 Service Unavailable",{"error":"Установите NOTIFY_ADMIN_PASSWORD."})
        try:
            u,p=base64.b64decode(auth.split(" ",1)[1],validate=True).decode().split(":",1)
            ok=auth.startswith("Basic ") and hmac.compare_digest(u,"admin") and hmac.compare_digest(p.encode(),password.encode())
        except Exception: ok=False
        if not ok: return result("401 Unauthorized",{"error":"Вход необходим."},headers=[("WWW-Authenticate",'Basic realm="Sticker Food Notifications", charset="UTF-8"')])
        path=env.get("PATH_INFO","/");method=env.get("REQUEST_METHOD")
        try:
            if method=="GET" and path in ("","/"):
                return result("200 OK",(ROOT/"index.html").read_bytes(),"text/html; charset=utf-8")
            if method=="GET" and path=="/api/state": return result("200 OK",store.state())
            if method!="POST" or env.get("HTTP_X_NOTIFY")!="1":
                return result("404 Not Found",{"error":"Не найдено."})
            n=int(env.get("CONTENT_LENGTH") or 0)
            if n<1 or n>2_000_000: raise PanelError("Неверный размер запроса.")
            d=json.loads(env["wsgi.input"].read(n))
            if path=="/api/import": data={"count":store.import_csv(d["csv"])}
            elif path=="/api/add": data={"phone":store.add_contact(d["phone"],d["name"],d["language"],d["consent"])}
            elif path=="/api/contact": store.update(d["phone"],d["language"],d["consent"]);data={"ok":True}
            elif path=="/api/start": data={"id":store.start(d["phones"],d["ru"],d["kk"],d["mode"])}
            elif path=="/api/stop": store.stop();data={"ok":True}
            else: return result("404 Not Found",{"error":"Не найдено."})
            return result("200 OK",data)
        except (PanelError,KeyError,ValueError,TypeError) as exc:
            return result("400 Bad Request",{"error":str(exc) if isinstance(exc,PanelError) else "Некорректный запрос."})
        except Exception:
            return result("500 Internal Server Error",{"error":"Ошибка сервера. Проверьте журнал приложения."})
    return app

if __name__=="__main__":
    import sys,threading
    store=Store()
    def run_worker():
        while True:
            try: worker(store)
            except Exception as exc: print("Worker error:",type(exc).__name__,flush=True)
            time.sleep(5)
    if "--worker" in sys.argv: run_worker()
    else:
        if not os.getenv("NOTIFY_ADMIN_PASSWORD"): raise SystemExit("Set NOTIFY_ADMIN_PASSWORD first")
        threading.Thread(target=run_worker,daemon=True).start()
        print("Local panel: http://127.0.0.1:8765/ (admin)",flush=True)
        make_server("127.0.0.1",8765,make_app(store)).serve_forever()
