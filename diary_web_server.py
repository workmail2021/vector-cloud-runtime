#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ИИ-ВЕКТОР: ЗАЩИЩЕННЫЙ HTTP/REST СЕРВЕР И РОУТЕР MINI APP ЕЖЕДНЕВНИКА
Обеспечивает:
- Отдачу Mini App diary_app.html по GET /diary с жесткими заголовками безопасности и CSP.
- Криптографическую проверку Telegram WebApp X-Telegram-Init-Data (HMAC-SHA256)
  с допуском строго владельца (AUTHORIZED_CHAT_ID).
- Ограничитель частоты запросов (SlidingWindowRateLimiter) и лимит тела запроса (256 КБ).
- Проверку секрета синхронизации X-Sync-Secret через hmac.compare_digest.
- Интеграцию как со встроенным сервером, так и с vector_cloud_entrypoint.py (Render + Redis).
"""

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.parse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import diary_engine
from json_store import JsonStoreError, atomic_write_json, locked

logger = logging.getLogger("diary_web_server")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIARY_HTML_FILE = os.path.join(BASE_DIR, "diary_app.html")
DEFAULT_OWNER_ID = 6375883079
INIT_DATA_HEADER = "X-Telegram-Init-Data"
SYNC_SECRET_HEADER = "X-Sync-Secret"
MAX_PAYLOAD_SIZE = 256 * 1024  # 256 KB
MAX_SYNC_PAYLOAD_SIZE = 1024 * 1024  # 1 MB for /api/sync_diary
MAX_INIT_DATA_LEN = 16384
MAX_INIT_DATA_AGE_S = 86400
MAX_CLOCK_SKEW_S = 300

CSP_HTML = (
    "default-src 'self' https://telegram.org; "
    "script-src 'self' 'unsafe-inline' https://telegram.org; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org https://telegram.org;"
)
CSP_API = "default-src 'none'; frame-ancestors 'none'"


class SlidingWindowRateLimiter:
    """Потокобезопасный ограничитель частоты запросов."""
    def __init__(self, window_seconds: int = 60, max_requests: int = 90):
        self.window = window_seconds
        self.max_requests = max_requests
        self.history = defaultdict(list)
        self.lock = threading.Lock()

    def is_allowed(self, client_ip: str) -> tuple[bool, int]:
        now = time.time()
        with self.lock:
            valid = [t for t in self.history[client_ip] if now - t < self.window]
            if not valid:
                self.history.pop(client_ip, None)
            else:
                self.history[client_ip] = valid
            if len(valid) >= self.max_requests:
                retry = max(1, int(self.window - (now - valid[0])))
                return False, retry
            self.history[client_ip].append(now)
            return True, 0

    def cleanup(self):
        now = time.time()
        with self.lock:
            stale = [ip for ip, ts in self.history.items() if not any(now - t < self.window for t in ts)]
            for ip in stale:
                del self.history[ip]


diary_api_limiter = SlidingWindowRateLimiter(window_seconds=60, max_requests=120)
diary_sync_limiter = SlidingWindowRateLimiter(window_seconds=60, max_requests=30)


def get_bot_token() -> str | None:
    env_tok = (os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    candidates = [
        os.path.join(BASE_DIR, "vector_core_config.json"),
        os.path.join(BASE_DIR, "config.json"),
        os.path.join(BASE_DIR, "data_backup", "config.json"),
        os.path.expanduser("~/.config/antigravity-email/config.json"),
    ]
    for cfg_path in candidates:
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    tok = str(json.load(f).get("telegram_bot_token") or "").strip()
                    if tok:
                        return tok
            except Exception:
                pass
    return None


def get_owner_chat_id() -> int:
    raw = (os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("DIARY_OWNER_ID") or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return DEFAULT_OWNER_ID


def get_sync_secret() -> str | None:
    raw = (os.environ.get("VECTOR_SYNC_SECRET") or "").strip()
    return raw or None


def validate_init_data(init_data: str, bot_token: str, max_age_s: int = MAX_INIT_DATA_AGE_S, now: float | None = None):
    """Проверка подписи Telegram WebApp initData (HMAC-SHA256)."""
    if not isinstance(init_data, str) or not init_data or len(init_data) > MAX_INIT_DATA_LEN:
        return None
    if not isinstance(bot_token, str) or not bot_token:
        return None
    try:
        pairs = urllib.parse.parse_qsl(
            init_data, keep_blank_values=True, strict_parsing=True, encoding="utf-8", errors="strict"
        )
    except (ValueError, UnicodeDecodeError):
        return None

    fields = {}
    for k, v in pairs:
        if k in fields:
            return None
        fields[k] = v

    received_hash = fields.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash.encode("ascii"), received_hash.encode("utf-8")):
        return None

    auth_date_raw = fields.get("auth_date", "")
    if not auth_date_raw.isdigit():
        return None
    auth_date = int(auth_date_raw)
    current = time.time() if now is None else float(now)
    if current - auth_date > max_age_s or auth_date - current > MAX_CLOCK_SKEW_S:
        return None

    try:
        user = json.loads(fields.get("user", ""))
    except ValueError:
        return None
    if not isinstance(user, dict):
        return None
    user_id = user.get("id")
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        return None

    return {"user": user, "auth_date": auth_date, "start_param": fields.get("start_param") or None}


def _client_ip(handler) -> str:
    if os.environ.get("TRUST_PROXY") == "1" or os.environ.get("RENDER"):
        fwd = handler.headers.get("X-Forwarded-For")
        if fwd:
            return fwd.split(",")[0].strip()
        real = handler.headers.get("X-Real-IP")
        if real:
            return real.strip()
    return handler.client_address[0] if getattr(handler, "client_address", None) else "127.0.0.1"


def _write_headers(handler, content_type: str, csp: str):
    handler.send_header("Content-Type", content_type)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-XSS-Protection", "1; mode=block")
    handler.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
    handler.send_header("Content-Security-Policy", csp)
    handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")


def send_json(handler, payload: dict, status: int = 200):
    handler.send_response(status)
    _write_headers(handler, "application/json; charset=utf-8", CSP_API)
    handler.end_headers()
    handler.wfile.write(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def send_html_file(handler, html_path: str):
    if not os.path.exists(html_path):
        send_json(handler, {"ok": False, "error": "diary_app_missing"}, 404)
        return
    with open(html_path, "rb") as f:
        body = f.read()
    handler.send_response(200)
    _write_headers(handler, "text/html; charset=utf-8", CSP_HTML)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _require_owner(handler) -> dict | None:
    token = get_bot_token()
    if not token:
        send_json(handler, {"ok": False, "error": "bot_token_unconfigured"}, 503)
        return None
    init_data = handler.headers.get(INIT_DATA_HEADER, "")
    parsed = validate_init_data(init_data, token)
    if not parsed:
        send_json(handler, {"ok": False, "error": "unauthorized"}, 401)
        return None
    if parsed["user"]["id"] != get_owner_chat_id():
        send_json(handler, {"ok": False, "error": "owner_only"}, 403)
        return None
    return parsed


def _require_sync_secret(handler, query: dict, fallback_secret: str | None = None) -> bool:
    if any(k in query for k in ("secret", "sync_secret", "token")):
        send_json(handler, {"ok": False, "error": "secret_in_query_forbidden"}, 400)
        return False
    expected = get_sync_secret() or fallback_secret
    if not expected:
        send_json(handler, {"ok": False, "error": "sync_disabled"}, 503)
        return False
    provided = str(handler.headers.get(SYNC_SECRET_HEADER, "")).strip()
    if not provided or not hmac.compare_digest(provided, str(expected).strip()):
        send_json(handler, {"ok": False, "error": "unauthorized"}, 401)
        return False
    return True


def _as_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _read_json_body(handler, max_size: int = MAX_PAYLOAD_SIZE) -> dict | None:
    raw_len = handler.headers.get("Content-Length", "0")
    try:
        length = int(raw_len)
    except (TypeError, ValueError):
        send_json(handler, {"ok": False, "error": "invalid_content_length"}, 400)
        return None
    if length < 0:
        send_json(handler, {"ok": False, "error": "invalid_content_length"}, 400)
        return None
    if length > max_size:
        send_json(handler, {"ok": False, "error": "payload_too_large"}, 413)
        return None
    if length == 0:
        return {}
    try:
        raw_bytes = handler.rfile.read(length)
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        send_json(handler, {"ok": False, "error": "invalid_json"}, 400)
        return None
    if not isinstance(data, dict):
        send_json(handler, {"ok": False, "error": "invalid_payload"}, 400)
        return None
    return data


def _persist_redis(redis_client, diary_path: str | None = None, store: dict | None = None):
    if redis_client is None:
        return True
    target = diary_path or diary_engine.DIARY_FILE
    pending = target + ".redis-pending"
    atomic_write_json(pending, True)
    try:
        payload = store if store is not None else diary_engine.load_store(target)
        if not redis_client.set("vector:diary", json.dumps(payload, ensure_ascii=False)):
            return False
    except Exception as exc:
        logger.warning("Ошибка сохранения diary в Redis: %s", type(exc).__name__)
        return False
    os.unlink(pending)
    return True


def retry_diary_redis(redis_client, diary_path: str | None = None):
    target = diary_path or diary_engine.DIARY_FILE
    with locked(target):
        if not os.path.exists(target + ".redis-pending"):
            return True
        return _persist_redis(redis_client, target)



def restore_diary_from_redis(redis_client, diary_path: str | None = None) -> dict | None:
    """Восстанавливает и объединяет diary.json из Redis при холодном старте (даже если на диске пустой файл)."""
    if not redis_client:
        return None
    try:
        raw_redis = redis_client.get("vector:diary")
    except Exception as exc:
        logger.warning("Ошибка чтения diary из Redis: %s", type(exc).__name__)
        return None
    if not raw_redis:
        return None
    try:
        remote_store = json.loads(raw_redis)
    except (TypeError, ValueError):
        logger.warning("Невалидный JSON vector:diary в Redis")
        return None
    if not isinstance(remote_store, dict):
        return None

    target = diary_path or diary_engine.DIARY_FILE
    with locked(target):
        try:
            local_store = diary_engine.load_store(target)
        except JsonStoreError:
            local_store = diary_engine._default_store()
        merged = diary_engine.merge_stores(local_store, remote_store)
        saved = diary_engine.save_store(merged, target)
    return saved


def _serialize_conflict(c: dict) -> dict:
    return {
        "id": c.get("id"),
        "kind": c.get("kind"),
        "title": c.get("title"),
        "date": c.get("date"),
        "start_time": c.get("start_time"),
        "duration_min": c.get("duration_min"),
    }


def handle_diary_get(
    handler,
    parsed_url,
    diary_path: str | None = None,
    html_path: str | None = None,
    redis_client=None,
    fallback_sync_secret: str | None = None,
) -> bool:
    """Обрабатывает GET-маршруты Mini App и API ежедневника. Возвращает True, если маршрут распознан."""
    path = parsed_url.path
    query = urllib.parse.parse_qs(parsed_url.query)

    if path in ("/diary", "/diary/", "/diary_app.html"):
        allowed, retry = diary_api_limiter.is_allowed(_client_ip(handler))
        if not allowed:
            send_json(handler, {"ok": False, "error": "rate_limit", "retry_after": retry}, 429)
            return True
        send_html_file(handler, html_path or DIARY_HTML_FILE)
        return True

    if path == "/api/diary":
        allowed, retry = diary_api_limiter.is_allowed(_client_ip(handler))
        if not allowed:
            send_json(handler, {"ok": False, "error": "rate_limit", "retry_after": retry}, 429)
            return True
        if _require_owner(handler) is None:
            return True

        date_q = query.get("date", [None])[0]
        week_q = query.get("week_start", [None])[0]
        kind_q = (query.get("kind", ["all"])[0] or "all").strip().lower()
        target = diary_path or diary_engine.DIARY_FILE
        try:
            with locked(target):
                day_sched = diary_engine.get_day_schedule(date_q, kind_filter=kind_q, path=target)
                week_sched = diary_engine.get_week_schedule(week_q or day_sched["date"], kind_filter=kind_q, path=target)
                upcoming = diary_engine.get_upcoming_entries(include_done=True, kind_filter=kind_q, path=target)
                redis_pending = os.path.exists(target + ".redis-pending")
        except diary_engine.DiaryValidationError as exc:
            send_json(handler, {"ok": False, "error": exc.code, "message": exc.message}, 400)
            return True
        except JsonStoreError:
            send_json(handler, {"ok": False, "error": "storage_corrupted"}, 500)
            return True

        send_json(handler, {
            "ok": True,
            "today": diary_engine.today_iso(),
            "day": day_sched,
            "week": week_sched,
            "upcoming": upcoming,
            **({"warning": "redis_sync_pending"} if redis_pending else {}),
        })
        return True

    if path == "/api/sync_diary":
        allowed, retry = diary_sync_limiter.is_allowed(_client_ip(handler))
        if not allowed:
            send_json(handler, {"ok": False, "error": "rate_limit", "retry_after": retry}, 429)
            return True
        if not _require_sync_secret(handler, query, fallback_secret=fallback_sync_secret):
            return True
        try:
            store = diary_engine.load_store(diary_path)
        except JsonStoreError:
            send_json(handler, {"ok": False, "error": "storage_corrupted"}, 500)
            return True
        send_json(handler, {"ok": True, "entries_count": len(store.get("entries", [])), "store": store})
        return True

    return False


def handle_diary_post(
    handler,
    parsed_url,
    diary_path: str | None = None,
    redis_client=None,
    fallback_sync_secret: str | None = None,
) -> bool:
    """Обрабатывает POST-маршруты API ежедневника. Возвращает True, если маршрут распознан."""
    path = parsed_url.path
    query = urllib.parse.parse_qs(parsed_url.query)

    if path not in ("/api/diary", "/api/diary/check", "/api/diary/update", "/api/diary/delete", "/api/sync_diary"):
        return False

    if path == "/api/sync_diary":
        allowed, retry = diary_sync_limiter.is_allowed(_client_ip(handler))
        if not allowed:
            send_json(handler, {"ok": False, "error": "rate_limit", "retry_after": retry}, 429)
            return True
        if not _require_sync_secret(handler, query, fallback_secret=fallback_sync_secret):
            return True
        body = _read_json_body(handler, max_size=MAX_SYNC_PAYLOAD_SIZE)
        if body is None:
            return True
        if "store" in body:
            if not isinstance(body["store"], dict):
                send_json(handler, {"ok": False, "error": "invalid_payload"}, 400)
                return True
            incoming = body["store"]
        else:
            incoming = body
        target = diary_path or diary_engine.DIARY_FILE
        try:
            with locked(target):
                local = diary_engine.load_store(target)
                merged = diary_engine.merge_stores(local, incoming)
                saved = diary_engine.save_store(merged, target)
                redis_saved = _persist_redis(redis_client, target, store=saved)
            send_json(handler, {"ok": True, "entries_count": len(saved["entries"]), "store": saved, **({} if redis_saved else {"warning": "redis_sync_pending"})})
        except JsonStoreError:
            send_json(handler, {"ok": False, "error": "storage_corrupted"}, 500)
        return True

    allowed, retry = diary_api_limiter.is_allowed(_client_ip(handler))
    if not allowed:
        send_json(handler, {"ok": False, "error": "rate_limit", "retry_after": retry}, 429)
        return True
    if _require_owner(handler) is None:
        return True

    body = _read_json_body(handler)
    if body is None:
        return True

    target = diary_path or diary_engine.DIARY_FILE

    if path == "/api/diary/check":
        try:
            conflicts, suggested = diary_engine.detect_time_conflicts(
                body.get("date", diary_engine.today_iso()),
                body.get("start_time", "10:00"),
                body.get("duration_min"),
                exclude_id=body.get("exclude_id"),
                path=target,
            )
            send_json(handler, {
                "ok": True,
                "has_conflict": bool(conflicts),
                "conflicts": [_serialize_conflict(c) for c in conflicts],
                "suggested_time": suggested,
            })
        except diary_engine.DiaryValidationError as exc:
            send_json(handler, {"ok": False, "error": exc.code, "message": exc.message}, 400)
        except JsonStoreError:
            send_json(handler, {"ok": False, "error": "storage_corrupted"}, 500)
        return True

    if path == "/api/diary":
        try:
            with locked(target):
                entry = diary_engine.add_entry(
                    kind=body.get("kind", "event"),
                    title=body.get("title", ""),
                    date_str=body.get("date", diary_engine.today_iso()),
                    start_time=body.get("start_time", ""),
                    duration_min=body.get("duration_min"),
                    notes=body.get("notes", ""),
                    force=_as_bool(body.get("force", False)),
                    path=target,
                )
                redis_saved = _persist_redis(redis_client, target)
            send_json(handler, {"ok": True, "entry": entry, **({} if redis_saved else {"warning": "redis_sync_pending"})}, 201)
        except diary_engine.DiaryConflictError as c_err:
            send_json(handler, {
                "ok": False,
                "error": "time_conflict",
                "conflicts": [_serialize_conflict(c) for c in c_err.conflicts],
                "suggested_time": c_err.suggested_time,
            }, 409)
        except diary_engine.DiaryValidationError as exc:
            send_json(handler, {"ok": False, "error": exc.code, "message": exc.message}, 400)
        except JsonStoreError:
            send_json(handler, {"ok": False, "error": "storage_corrupted"}, 500)
        return True

    if path == "/api/diary/update":
        eid = str(body.get("id") or "").strip()
        if not eid:
            send_json(handler, {"ok": False, "error": "missing_id"}, 400)
            return True
        try:
            with locked(target):
                if _as_bool(body.get("toggle_done", False)):
                    updated = diary_engine.toggle_entry_done(eid, path=target)
                else:
                    updates = {k: body[k] for k in ("kind", "title", "date", "start_time", "duration_min", "status", "notes") if k in body}
                    updated = diary_engine.update_entry(eid, updates, force=_as_bool(body.get("force", False)), path=target)
                if not updated:
                    send_json(handler, {"ok": False, "error": "not_found"}, 404)
                    return True
                redis_saved = _persist_redis(redis_client, target)
            send_json(handler, {"ok": True, "entry": updated, **({} if redis_saved else {"warning": "redis_sync_pending"})})
        except diary_engine.DiaryConflictError as c_err:
            send_json(handler, {
                "ok": False,
                "error": "time_conflict",
                "conflicts": [_serialize_conflict(c) for c in c_err.conflicts],
                "suggested_time": c_err.suggested_time,
            }, 409)
        except diary_engine.DiaryValidationError as exc:
            send_json(handler, {"ok": False, "error": exc.code, "message": exc.message}, 400)
        except JsonStoreError:
            send_json(handler, {"ok": False, "error": "storage_corrupted"}, 500)
        return True

    if path == "/api/diary/delete":
        eid = str(body.get("id") or "").strip()
        if not eid:
            send_json(handler, {"ok": False, "error": "missing_id"}, 400)
            return True
        try:
            with locked(target):
                deleted = diary_engine.delete_entry(eid, path=target)
                if not deleted:
                    send_json(handler, {"ok": False, "error": "not_found"}, 404)
                    return True
                redis_saved = _persist_redis(redis_client, target)
        except JsonStoreError:
            send_json(handler, {"ok": False, "error": "storage_corrupted"}, 500)
            return True
        send_json(handler, {"ok": True, "deleted": True, "id": eid, **({} if redis_saved else {"warning": "redis_sync_pending"})})
        return True

    return False


class DiaryStandaloneHandler(BaseHTTPRequestHandler):
    """Автономный HTTP-обработчик для локального запуска и тестов."""
    diary_path = None
    html_path = None
    redis_client = None

    def log_message(self, format, *args):
        logger.info("%s - %s", self.address_string(), format % args)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", f"Content-Type, {INIT_DATA_HEADER}, {SYNC_SECRET_HEADER}")
        self.end_headers()

    def do_HEAD(self):
        self.send_response(200)
        _write_headers(self, "application/json; charset=utf-8", CSP_API)
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/api/status", "/api/health"):
            send_json(self, {"ok": True, "service": "Vector Diary Mini App", "status": "healthy"})
            return
        if handle_diary_get(
            self,
            parsed,
            diary_path=self.diary_path,
            html_path=self.html_path,
            redis_client=self.redis_client,
        ):
            return
        send_json(self, {"ok": False, "error": "access_denied"}, 403)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if handle_diary_post(
            self,
            parsed,
            diary_path=self.diary_path,
            redis_client=self.redis_client,
        ):
            return
        send_json(self, {"ok": False, "error": "not_found"}, 404)


def run_server(port: int = 8090, host: str = "127.0.0.1"):
    httpd = ThreadingHTTPServer((host, port), DiaryStandaloneHandler)
    logger.info("Diary Mini App Server запущен: http://%s:%s/diary", host, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.server_close()


if __name__ == "__main__":
    p = int(os.environ.get("PORT", 8090))
    run_server(port=p)
