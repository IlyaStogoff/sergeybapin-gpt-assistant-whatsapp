"""Isolated mount for the existing Dana Flask app; no network I/O at import."""
import logging
import os
import threading
import time
from .panel import Store, make_app, worker

log=logging.getLogger(__name__)
PREFIX="/notifications"
_store=None
_store_lock=threading.Lock()
_worker_lock=threading.Lock()
_worker_pid=None
_failed_until=0

def get_store():
    global _store,_failed_until
    if not os.getenv("NOTIFY_DATABASE_URL") or not os.getenv("NOTIFY_ADMIN_PASSWORD"):
        raise RuntimeError("Notification configuration missing")
    if _store is not None: return _store
    with _store_lock:
        if _store is None:
            if time.monotonic()<_failed_until: raise RuntimeError("Notification DB unavailable")
            try: _store=Store()
            except Exception:
                _failed_until=time.monotonic()+30
                raise
    return _store

def _spawn_embedded_worker(store):
    """Optional test worker for existing web process, not a durable background service."""
    global _worker_pid
    if os.getenv("NOTIFY_EMBEDDED_WORKER","0")!="1": return
    with _worker_lock:
        pid=os.getpid()
        if _worker_pid==pid: return
        def loop():
            while True:
                try: worker(store)
                except Exception as exc: log.warning("Notification worker error: %s",type(exc).__name__)
                time.sleep(5)
        threading.Thread(target=loop,name="notification-worker",daemon=True).start()
        _worker_pid=pid

def register_notifications(flask_app):
    original=flask_app.wsgi_app
    def mounted(env,start_response):
        path=env.get("PATH_INFO","")
        if path==PREFIX:
            start_response("308 Permanent Redirect",[("Location",PREFIX+"/"),("Content-Length","0"),("Cache-Control","no-store")])
            return [b""]
        if not path.startswith(PREFIX+"/"):
            return original(env,start_response)
        try:
            store=get_store()
            _spawn_embedded_worker(store)
        except Exception as exc:
            log.warning("Notification panel unavailable: %s",type(exc).__name__)
            body="Панель уведомлений пока не настроена. Проверьте переменные окружения и подключение к базе.".encode()
            start_response("503 Service Unavailable",[("Content-Type","text/plain; charset=utf-8"),("Content-Length",str(len(body))),("Cache-Control","no-store")])
            return [body]
        context=env.copy()
        context["SCRIPT_NAME"]=env.get("SCRIPT_NAME","")+PREFIX
        context["PATH_INFO"]=path[len(PREFIX):]
        return make_app(store)(context,start_response)
    flask_app.wsgi_app=mounted

def sync_customer_notifications(customer_id,conversation_id,redact):
    if not os.getenv("NOTIFY_DATABASE_URL") or os.getenv("NOTIFY_HISTORY_SYNC","1")!="1": return
    try: get_store().sync_dana_history(customer_id,conversation_id,redact=redact)
    except Exception as exc: log.warning("Notification history sync pending: %s",type(exc).__name__)
