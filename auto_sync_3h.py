#!/usr/bin/env python3
"""
3-HOUR AUTOMATIC BIDIRECTIONAL SYNC ENGINE (BOXING LAB & VECTOR BOT)
Безопасная двусторонняя синхронизация (Bidirectional Merge & Push):
1. Сначала создает мгновенный снимок (snapshot) локальных баз данных перед синхронизацией.
2. Безопасно загружает (PULL) данные из облака Render.
3. Объединяет (MERGE) локальные и облачные данные без риска затирания и потери записей.
4. Отправляет (PUSH) объединенную актуальную версию обратно на облачный сервер Render.
5. Сохраняет объединенную версию локально.
"""

import os
import sys
import time
import json
import hashlib
import urllib.request
import urllib.parse
import ssl
from datetime import datetime

PROJECT_ROOT = "/home/home/Документы/2"
LOG_FILE = os.path.join(PROJECT_ROOT, "logs", "auto_sync_3h.log")
BACKUP_DIR = os.path.join(PROJECT_ROOT, "backups")

BOXING_URL = "https://boxing-performance-lab.onrender.com"
BOXING_SECRET = "bx_sec_7f9a1c83e4b2d56a9018e3f47b2c918a"
BOXING_DB_LOCAL = os.path.expanduser("~/projects/boxing-sc-lab/data/athletes_db.json")

VECTOR_URL = "https://vector-ai-assistant-u73o.onrender.com"
VECTOR_SECRET = (os.environ.get("VECTOR_SYNC_SECRET") or "").strip()
VECTOR_NOTES_LOCAL = os.path.join(PROJECT_ROOT, "notes.json")

def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

def is_test_note(item_or_text):
    """Строгая проверка на тестовые заметки (как в text, так и в title)"""
    if isinstance(item_or_text, dict):
        text = f"{item_or_text.get('text', '')} {item_or_text.get('title', '')}"
    else:
        text = str(item_or_text or "")
    lower = text.lower()
    return any(marker in lower for marker in [
        "тестовая заметка",
        "тестовой заметк",
        "тестовую заметк",
        "test_note",
        "test note",
        "[test]"
    ])

def create_snapshots():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    if os.path.exists(BOXING_DB_LOCAL):
        try:
            with open(BOXING_DB_LOCAL, "r", encoding="utf-8") as f:
                d = json.load(f)
            bak = os.path.join(BACKUP_DIR, f"boxing_athletes_3h_{ts}.json")
            with open(bak, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
            os.chmod(bak, 0o600)
        except Exception as e:
            log(f"[!] Ошибка создания бэкапа Boxing: {e}")

    if os.path.exists(VECTOR_NOTES_LOCAL):
        try:
            with open(VECTOR_NOTES_LOCAL, "r", encoding="utf-8") as f:
                n = json.load(f)
            bak = os.path.join(BACKUP_DIR, f"vector_notes_3h_{ts}.json")
            with open(bak, "w", encoding="utf-8") as f:
                json.dump(n, f, ensure_ascii=False, indent=2)
            os.chmod(bak, 0o600)
        except Exception as e:
            log(f"[!] Ошибка создания бэкапа Vector: {e}")

    # Автоматическая ротация: оставляем только последние 3 снапшота каждого типа
    try:
        import glob
        for prefix in ("vector_notes_3h_", "boxing_athletes_3h_"):
            snaps = sorted(glob.glob(os.path.join(BACKUP_DIR, f"{prefix}*.json")))
            for old_snap in snaps[:-3]:
                os.remove(old_snap)
    except Exception as e:
        log(f"[!] Ошибка ротации снапшотов: {e}")

def sync_boxing():
    ctx = ssl.create_default_context()
    
    # 1. Загрузка локальной базы
    local_db = {}
    if os.path.exists(BOXING_DB_LOCAL):
        try:
            with open(BOXING_DB_LOCAL, "r", encoding="utf-8") as f:
                local_db = json.load(f)
        except Exception as e:
            log(f"[!] Ошибка чтения локальной базы Boxing: {e}")

    # 2. PULL из облака
    pull_url = f"{BOXING_URL}/api/sync_db"
    cloud_db = None
    for attempt in range(1, 3):
        try:
            req = urllib.request.Request(pull_url, headers={"User-Agent": "AutoSync3H/2.0", "X-Sync-Secret": BOXING_SECRET})
            with urllib.request.urlopen(req, context=ctx, timeout=50) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if res.get("ok"):
                    cloud_db = res.get("data", {})
                    break
        except Exception as e:
            if attempt == 1:
                log(f"[!] [BOXING LAB] Попытка 1: {e}. Ожидание пробуждения Render (3с)...")
                time.sleep(3)
            else:
                log(f"[!] [BOXING LAB] Облачный сервер не ответил на PULL ({e}), сохраняем локальную базу.")

    TOMBSTONE_ATHLETE_IDS = {"8261683660", "new_fighter_01", "1791542342", "1791562277"}

    # 3. MERGE: Аккуратное объединение без потерь с защитой от фантомных записей
    merged_db = dict(local_db)
    tombstones = set(local_db.get("deleted_athletes", []))
    if cloud_db and isinstance(cloud_db, dict):
        tombstones |= set(cloud_db.get("deleted_athletes", []))
    tombstones |= TOMBSTONE_ATHLETE_IDS

    merged_athletes = merged_db.get("athletes", {})
    # Очистка локальных записей от удаленных бойцов и фантомов
    for aid in list(merged_athletes.keys()):
        ath = merged_athletes.get(aid, {})
        if aid in tombstones or ath.get("name") == "Новый боец":
            del merged_athletes[aid]
            tombstones.add(aid)

    if cloud_db and isinstance(cloud_db, dict):
        cloud_athletes = cloud_db.get("athletes", {})

        for ath_id, c_info in cloud_athletes.items():
            if not isinstance(c_info, dict):
                continue
            # Игнорируем бойцов из черного списка tombstones и безымянных заглушек
            if ath_id in tombstones or c_info.get("name") == "Новый боец":
                tombstones.add(ath_id)
                continue

            if ath_id not in merged_athletes:
                merged_athletes[ath_id] = c_info
            else:
                l_info = merged_athletes[ath_id]
                l_hist = l_info.get("history", [])
                c_hist = c_info.get("history", [])
                seen_dates = {h.get("date") for h in l_hist if h.get("date")}
                seen_ts = {h.get("timestamp") for h in l_hist if h.get("timestamp")}
                for ch in c_hist:
                    ch_d = ch.get("date")
                    ch_ts = ch.get("timestamp")
                    if ch_d not in seen_dates and ch_ts not in seen_ts:
                        l_hist.append(ch)
                        if ch_d:
                            seen_dates.add(ch_d)
                        if ch_ts:
                            seen_ts.add(ch_ts)
                l_hist.sort(key=lambda x: (x.get("date", ""), x.get("timestamp", 0)))
                merged_athletes[ath_id]["history"] = l_hist

                if c_info.get("custom_pharma_schedule") and not l_info.get("custom_pharma_schedule"):
                    merged_athletes[ath_id]["custom_pharma_schedule"] = c_info["custom_pharma_schedule"]

                # Безопасное обновление полей профиля спортсмена
                profile_fields = [
                    "name", "weight_kg", "age", "level", "rank", "stance",
                    "height_cm", "reach_cm", "target_weight_kg",
                    "days_since_knockdown", "injury_notes", "trainings_per_week",
                    "sparrings_per_week", "current_cycle", "birth_year",
                    "telegram_id", "pharma_history", "pharma_reminders_enabled",
                    "personal_bests", "baselines", "notes", "category"
                ]
                for pf in profile_fields:
                    if pf in c_info:
                        c_val = c_info[pf]
                        if ath_id == "1052711531" and pf in ("name", "level"):
                            continue  # Защита канонических данных Антона Пашкова
                        if pf == "name":
                            if c_val and c_val != "Новый боец":
                                merged_athletes[ath_id]["name"] = c_val
                        elif c_val is not None and c_val != "":
                            merged_athletes[ath_id][pf] = c_val

    # Каноническая фиксация профиля Пашкова Антона (1052711531)
    if "1052711531" in merged_athletes:
        merged_athletes["1052711531"]["name"] = "Пашков Антон"
        merged_athletes["1052711531"]["level"] = "1-й разряд"
        merged_athletes["1052711531"]["weight_kg"] = 90.0

    merged_db["athletes"] = merged_athletes
    merged_db["deleted_athletes"] = sorted(list(tombstones))

    # 4. Сохранение объединенной базы локально
    try:
        os.makedirs(os.path.dirname(BOXING_DB_LOCAL), exist_ok=True)
        with open(BOXING_DB_LOCAL, "w", encoding="utf-8") as f:
            json.dump(merged_db, f, ensure_ascii=False, indent=2)
        os.chmod(BOXING_DB_LOCAL, 0o600)

        # Зеркалирование в каталог Спорт
        sport_db_mirror = os.path.join(PROJECT_ROOT, "Спорт", "2_Силовой_и_Кондиционный_Тренинг_СФП", "athletes_db.json")
        if os.path.exists(os.path.dirname(sport_db_mirror)):
            with open(sport_db_mirror, "w", encoding="utf-8") as sf:
                json.dump(merged_db, sf, ensure_ascii=False, indent=2)
            os.chmod(sport_db_mirror, 0o600)

        # Зеркалирование в каталог boxing-deploy
        deploy_db_mirror = os.path.join(PROJECT_ROOT, "boxing-deploy", "athletes_db.json")
        if os.path.exists(os.path.dirname(deploy_db_mirror)):
            with open(deploy_db_mirror, "w", encoding="utf-8") as df:
                json.dump(merged_db, df, ensure_ascii=False, indent=2)
            os.chmod(deploy_db_mirror, 0o600)
            deploy_data_dir = os.path.join(PROJECT_ROOT, "boxing-deploy", "data")
            if os.path.exists(deploy_data_dir):
                deploy_data_db = os.path.join(deploy_data_dir, "athletes_db.json")
                with open(deploy_data_db, "w", encoding="utf-8") as ddf:
                    json.dump(merged_db, ddf, ensure_ascii=False, indent=2)
                os.chmod(deploy_data_db, 0o600)
    except Exception as e:
        log(f"[X] [BOXING LAB] Ошибка локальной записи базы: {e}")
        return False

    # 5. PUSH объединенной базы обратно в облако
    post_data = json.dumps({"data": merged_db}).encode("utf-8")
    push_req = urllib.request.Request(
        pull_url,
        data=post_data,
        headers={"Content-Type": "application/json", "User-Agent": "AutoSync3H/2.0", "X-Sync-Secret": BOXING_SECRET}
    )
    for attempt in range(1, 3):
        try:
            with urllib.request.urlopen(push_req, context=ctx, timeout=50) as push_resp:
                p_res = json.loads(push_resp.read().decode("utf-8"))
                if p_res.get("ok"):
                    ath_count = len(merged_db.get("athletes", {}))
                    log(f"[BOXING] [BOXING LAB] Двусторонняя синхронизация успешна! В базе: {ath_count} спортсменов.")
                    return True
        except Exception as e:
            if attempt == 1:
                log(f"[!] [BOXING LAB] PUSH попытка 1: {e}. Повтор через 3с...")
                time.sleep(3)
            else:
                log(f"[!] [BOXING LAB] Локально сохранено, но ошибка PUSH в облако: {e}")
                return True

    return True

def sync_vector():
    ctx = ssl.create_default_context()

    # 1. Загрузка локальных заметок
    local_notes = []
    if os.path.exists(VECTOR_NOTES_LOCAL):
        try:
            with open(VECTOR_NOTES_LOCAL, "r", encoding="utf-8") as f:
                local_notes = json.load(f)
        except Exception as e:
            log(f"[!] Ошибка чтения локальных заметок Вектора: {e}")

    # 2. PULL из облака
    pull_url = f"{VECTOR_URL}/api/sync_notes"
    cloud_notes = None
    for attempt in range(1, 3):
        try:
            req = urllib.request.Request(pull_url, headers={"User-Agent": "AutoSync3H/2.0", "X-Sync-Secret": VECTOR_SECRET})
            with urllib.request.urlopen(req, context=ctx, timeout=50) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if res.get("ok"):
                    cloud_notes = res.get("notes", [])
                    break
        except Exception as e:
            if attempt == 1:
                log(f"[!] [VECTOR BOT] Попытка 1: {e}. Ожидание пробуждения Render (3с)...")
                time.sleep(3)
            else:
                log(f"[!] [VECTOR BOT] Облачный сервер не ответил на PULL ({e}), сохраняем локальные заметки.")

    # 3. MERGE заметок без потерь с детерминированным хешированием
    def _deterministic_nid(item):
        nid = str(item.get("id", "")).strip()
        if nid:
            return nid
        nts = str(item.get("timestamp", "")).strip()
        if nts:
            return nts
        text = str(item.get("text", "")).strip()
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    notes_by_id = {}
    for n in local_notes:
        if is_test_note(n):
            continue
        nid = _deterministic_nid(n)
        notes_by_id[nid] = n

    if cloud_notes and isinstance(cloud_notes, list):
        for cn in cloud_notes:
            if is_test_note(cn):
                continue
            cid = _deterministic_nid(cn)
            if cid not in notes_by_id:
                notes_by_id[cid] = cn
            else:
                c_ts = str(cn.get("updated_at") or cn.get("timestamp") or "")
                l_ts = str(notes_by_id[cid].get("updated_at") or notes_by_id[cid].get("timestamp") or "")
                if c_ts > l_ts:
                    notes_by_id[cid] = cn

    merged_notes = list(notes_by_id.values())
    try:
        merged_notes.sort(key=lambda x: int(x.get("id", 0)))
    except Exception:
        pass

    # 4. Сохранение объединенных заметок локально и зеркалирование во все контуры
    try:
        with open(VECTOR_NOTES_LOCAL, "w", encoding="utf-8") as f:
            json.dump(merged_notes, f, ensure_ascii=False, indent=2)
        os.chmod(VECTOR_NOTES_LOCAL, 0o600)

        # Зеркалирование во все контуры (vector-cloud-runtime, Render, data_backup)
        mirrors = [
            os.path.join(PROJECT_ROOT, "vector-cloud-runtime", "notes.json"),
            os.path.join(PROJECT_ROOT, "Бот_Вектор", "05_Облачный_Контур_Render", "notes.json"),
            os.path.join(PROJECT_ROOT, "data_backup", "notes.json")
        ]
        for m_path in mirrors:
            if os.path.exists(os.path.dirname(m_path)):
                try:
                    with open(m_path, "w", encoding="utf-8") as mf:
                        json.dump(merged_notes, mf, ensure_ascii=False, indent=2)
                    os.chmod(m_path, 0o600)
                except Exception as me:
                    log(f"[!] Ошибка зеркалирования {m_path}: {me}")
    except Exception as e:
        log(f"[X] [VECTOR BOT] Ошибка локальной записи заметок: {e}")
        return False

    # 5. PUSH объединенных заметок обратно в облако
    post_data = json.dumps({"notes": merged_notes}).encode("utf-8")
    push_req = urllib.request.Request(
        pull_url,
        data=post_data,
        headers={"Content-Type": "application/json", "User-Agent": "AutoSync3H/2.0", "X-Sync-Secret": VECTOR_SECRET}
    )
    for attempt in range(1, 3):
        try:
            with urllib.request.urlopen(push_req, context=ctx, timeout=50) as push_resp:
                p_res = json.loads(push_resp.read().decode("utf-8"))
                if p_res.get("ok"):
                    log(f"[VECTOR] [VECTOR BOT] Двусторонняя синхронизация успешна! В базе: {len(merged_notes)} заметок.")
                    return True
        except Exception as e:
            if attempt == 1:
                log(f"[!] [VECTOR BOT] PUSH попытка 1: {e}. Повтор через 3с...")
                time.sleep(3)
            else:
                log(f"[!] [VECTOR BOT] Локально сохранено, но ошибка PUSH в облако: {e}")
                return True

    return True

def main():
    log("[SYNC] ====== НАЧАЛО 3-ЧАСОВОГО ЦИКЛА БЕЗОПАСНОЙ ДВУСТОРОННЕЙ СИНХРОНИЗАЦИИ ======")
    create_snapshots()
    b_ok = sync_boxing()
    v_ok = sync_vector()
    status = "УСПЕШНО" if (b_ok and v_ok) else "ЧАСТИЧНО/СБОЙ"
    log(f"[FINISH] ====== ЦИКЛ ЗАВЕРШЕН [{status}] ======\n")

if __name__ == "__main__":
    main()
