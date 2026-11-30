#!/usr/bin/env python3
"""
ИИ-ВЕКТОР: УТИЛИТА СИНХРОНИЗАЦИИ ЗАМЕТОК И ДАННЫХ С ОБЛАКОМ 24/7
Использование:
  python3 sync_vector_data.py pull   - Скачать все заметки и задачи из облака на ноутбук
  python3 sync_vector_data.py push   - Отправить локальные заметки с ноутбука в облако
  python3 sync_vector_data.py status - Проверить статус облачного сервиса Вектор
"""

import os
import sys
import json
import time
import urllib.request
import ssl

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NOTES_FILE = os.path.join(BASE_DIR, "notes.json")
REMOTE_URL = os.environ.get("VECTOR_REMOTE_URL", "https://vector-ai-assistant-u73o.onrender.com").strip().rstrip("/")
SYNC_SECRET = os.environ.get("VECTOR_SYNC_SECRET", "vec_sec_99a8b7c6d5e4f3a2b1029384756").strip()

def check_status():
    ctx = ssl.create_default_context()
    url = f"{REMOTE_URL}/api/status"
    print(f"[*] Проверка статуса облачного Вектора: {url} (до 50с при холодном старте)...")
    for attempt in range(1, 3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "VectorSync/2.0"})
            with urllib.request.urlopen(req, context=ctx, timeout=50) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                print(f"[OK] [ОБЛАКО ОНЛАЙН] Статус: {data.get('status')} | Бот: {data.get('bot')} | Сервис: {data.get('service')}")
                return True
        except Exception as e:
            if attempt == 1:
                print(f"[!] Первая попытка: {e}. Повтор через 3 сек (пробуждение контейнера Render)...")
                time.sleep(3)
            else:
                print(f"[!] [ОБЛАКО НЕДОСТУПНО] {e}")
                return False

def get_local_notes_candidates():
    candidates = [
        os.path.join(BASE_DIR, "notes.json"),
        os.path.abspath(os.path.join(BASE_DIR, "..", "notes.json")),
        os.path.expanduser("~/Документы/2/notes.json"),
    ]
    seen = set()
    res = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            res.append(c)
    return res

def load_local_notes() -> tuple[list, str]:
    for p in get_local_notes_candidates():
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list) and len(data) > 0:
                        return data, p
            except Exception:
                pass
    # Если ни один не найден или пуст — возвращаем первый существующий или дефолтный
    for p in get_local_notes_candidates():
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, list) else [], p
            except Exception:
                pass
    return [], NOTES_FILE

def save_local_notes(notes: list):
    saved_any = False
    for p in get_local_notes_candidates():
        if os.path.exists(p) or p == NOTES_FILE:
            try:
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(notes, f, ensure_ascii=False, indent=2)
                os.chmod(p, 0o600)
                saved_any = True
            except Exception as e:
                print(f"[!] Предупреждение при записи в {p}: {e}")
    if not saved_any:
        with open(NOTES_FILE, "w", encoding="utf-8") as f:
            json.dump(notes, f, ensure_ascii=False, indent=2)
        os.chmod(NOTES_FILE, 0o600)

def cmd_pull():
    ctx = ssl.create_default_context()
    url = f"{REMOTE_URL}/api/sync_notes"
    print(f"[*] [PULL] Скачивание заметок из облака (до 50с)...")
    for attempt in range(1, 3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "VectorSync/2.0", "X-Sync-Secret": SYNC_SECRET})
            with urllib.request.urlopen(req, context=ctx, timeout=50) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    notes = data.get("notes", [])
                    save_local_notes(notes)
                    print(f"[+] [PULL УСПЕШНО] Заметок обновлено: {len(notes)}")
                    return True
        except Exception as e:
            if attempt == 1:
                print(f"[!] Первая попытка: {e}. Повтор через 3 сек...")
                time.sleep(3)
            else:
                print(f"[!] [PULL СБОЙ] {e}")
                return False

def cmd_push():
    ctx = ssl.create_default_context()
    url = f"{REMOTE_URL}/api/sync_notes"
    notes, src_path = load_local_notes()
    if not notes:
        print(f"[!] [PUSH ОТКЛОНЕН] Локальная база заметок пуста (проверены {get_local_notes_candidates()}).")
        print("   Отправка отменена во избежание случайного затирания данных в облаке!")
        return False

    print(f"[*] [PUSH] Отправка {len(notes)} заметок (из {src_path}) в облако (до 50с)...")
    for attempt in range(1, 3):
        try:
            payload = json.dumps({"notes": notes}).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "User-Agent": "VectorSync/2.0", "X-Sync-Secret": SYNC_SECRET})
            with urllib.request.urlopen(req, context=ctx, timeout=50) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok"):
                    print("[+] [PUSH УСПЕШНО] Данные синхронизированы в облаке!")
                    return True
        except Exception as e:
            if attempt == 1:
                print(f"[!] Первая попытка: {e}. Повтор через 3 сек...")
                time.sleep(3)
            else:
                print(f"[!] [PUSH СБОЙ] {e}")
                return False


if __name__ == "__main__":
    action = sys.argv[1].lower() if len(sys.argv) > 1 else "status"
    if action == "pull":
        cmd_pull()
    elif action == "push":
        cmd_push()
    elif action == "diary":
        import diary_sync
        ok, info = diary_sync.sync_diary_bidirectional(remote_url=REMOTE_URL, sync_secret=SYNC_SECRET, timeout_sec=45, retries=2)
        print(f"[{'OK' if ok else '!'}] [DIARY SYNC] {info}")
    else:
        check_status()
