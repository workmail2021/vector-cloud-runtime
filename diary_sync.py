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
import urllib.request

import diary_engine
from json_store import locked

DEFAULT_REMOTE_URL = "https://vector-ai-assistant-u73o.onrender.com"


def resolve_remote_url() -> str:
    return (os.environ.get("VECTOR_REMOTE_URL") or DEFAULT_REMOTE_URL).strip().rstrip("/")


def resolve_sync_secret() -> str | None:
    env_sec = (os.environ.get("VECTOR_SYNC_SECRET") or "").strip()
    if env_sec:
        return env_sec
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
) -> tuple[bool, str]:
    secret = sync_secret or resolve_sync_secret()
    if not secret:
        return False, "sync_secret_missing"

    url_base = (remote_url or resolve_remote_url()).rstrip("/")
    target = diary_path or diary_engine.DIARY_FILE
    endpoint = f"{url_base}/api/sync_diary"

    with locked(target):
        local_store = diary_engine.load_store(target)

    payload = json.dumps({"store": local_store}, ensure_ascii=False).encode("utf-8")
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
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout_sec) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return False, f"network_error:{type(exc).__name__}"

    if not isinstance(res, dict) or not res.get("ok") or not isinstance(res.get("store"), dict):
        return False, "bad_remote_response"

    remote_merged = res["store"]
    with locked(target):
        latest_local = diary_engine.load_store(target)
        final_store = diary_engine.merge_stores(latest_local, remote_merged)
        diary_engine.save_store(final_store, target)

    return True, f"synced:{len(final_store.get('entries', []))}"
