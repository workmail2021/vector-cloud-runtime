#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ИИ-ВЕКТОР: ДВУСТОРОННЯЯ СИНХРОНИЗАЦИЯ ЕЖЕДНЕВНИКА (DIARY SYNC 1.0)
Безопасно объединяет локальный diary.json с облачным Render (/api/sync_diary)
с учетом tombstones и без перезаписи более новых правок с телефона.
"""

import json
import os
import ssl
import threading
import time
import urllib.request

import diary_engine
from json_store import locked

DEFAULT_REMOTE_URL = "https://vector-ai-assistant-u73o.onrender.com"
_sync_lock = threading.Lock()


def resolve_remote_url() -> str:
    return (os.environ.get("VECTOR_REMOTE_URL") or DEFAULT_REMOTE_URL).strip().rstrip("/")


def resolve_sync_secret() -> str | None:
    env_sec = (os.environ.get("VECTOR_SYNC_SECRET") or "").strip()
    if env_sec:
        return env_sec
    # Fallback совместимости с auto_sync_3h.py / vector_cloud_entrypoint.py при отсутствии env
    try:
        import sync_vector_data
        sec = getattr(sync_vector_data, "SYNC_SECRET", None)
        if sec:
            return str(sec).strip()
    except Exception:
        pass
    return None


def sync_diary_bidirectional(
    diary_path: str | None = None,
    remote_url: str | None = None,
    sync_secret: str | None = None,
    timeout_sec: int = 12,
    retries: int = 1,
) -> tuple[bool, str]:
    """
    Двусторонняя синхронизация с сервером Render (/api/sync_diary):
    1. Загружает локальный store.
    2. Отправляет его на POST /api/sync_diary (сервер атомарно объединяет локальный и облачный store
       через merge_stores и сохраняет в Redis + диск).
    3. Записывает объединенный store обратно в локальный diary.json под блокировкой (только если есть изменения).
    """
    secret = sync_secret or resolve_sync_secret()
    if not secret:
        return False, "sync_secret_missing"

    url_base = (remote_url or resolve_remote_url()).rstrip("/")
    target = diary_path or diary_engine.DIARY_FILE
    endpoint = f"{url_base}/api/sync_diary"
    attempts = max(1, int(retries or 1))
    ctx = ssl.create_default_context()

    with _sync_lock:
        with locked(target):
            local_store = diary_engine.load_store(target)

        payload = json.dumps({"store": local_store}, ensure_ascii=False).encode("utf-8")
        res = None
        last_err = None
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(
                endpoint,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "VectorDiarySync/1.0",
                    "X-Sync-Secret": secret,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, context=ctx, timeout=timeout_sec) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:
                last_err = exc
                if attempt < attempts:
                    time.sleep(3)

        if res is None:
            return False, f"network_error:{type(last_err).__name__}" if last_err else "network_error"

        if not isinstance(res, dict) or not res.get("ok") or not isinstance(res.get("store"), dict):
            return False, "bad_remote_response"

        remote_merged = res["store"]
        with locked(target):
            latest_local = diary_engine.load_store(target)
            final_store = diary_engine.merge_stores(latest_local, remote_merged)
            if not os.path.exists(target) or final_store != latest_local:
                diary_engine.save_store(final_store, target)

        if res.get("warning") == "redis_sync_pending":
            return True, "redis_sync_pending"
        return True, f"synced:{len(final_store.get('entries', []))}"
