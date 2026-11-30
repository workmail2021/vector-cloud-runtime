#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ИИ-ВЕКТОР: ЯДРО ЕЖЕДНЕВНИКА И ПЛАНИРОВЩИКА (DIARY ENGINE 1.0)
Обеспечивает:
- Хранение плавающих тренировок ('training') и личных/рабочих дел ('event') с временем и длительностью.
- Расчет расписания дня, свободных окон и недельной ленты в часовом поясе Europe/Moscow.
- Детектор пересечений интервалов (Conflict Check) и подбор ближайшего свободного слота.
- Двустороннюю синхронизацию (merge с tombstones) между локальным ПК и Render/Redis.
- Детерминированный NLP-парсер голосовых и текстовых фраз на русском языке.
- Генерацию карточек для Telegram в стандарте Zero-Emoji Tier-1 и Одно Карточное Окно.
"""

import datetime
import html
import os
import re
import secrets
import time
from zoneinfo import ZoneInfo

from json_store import JsonStoreError, atomic_write_json, daily_backup, locked, read_json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIARY_FILE = os.path.join(BASE_DIR, "diary.json")
LOCAL_TZ = ZoneInfo("Europe/Moscow")

VALID_KINDS = ("training", "event")
VALID_STATUSES = ("planned", "done")
DEFAULT_DURATION_BY_KIND = {
    "training": 60,
    "event": 30,
}
MIN_DURATION_MIN = 5
MAX_DURATION_MIN = 720
MAX_TITLE_LEN = 140
MAX_NOTES_LEN = 500
DAY_WINDOW_START_MIN = 7 * 60   # 07:00
DAY_WINDOW_END_MIN = 23 * 60    # 23:00
MIN_FREE_GAP_MIN = 30
TOMBSTONE_MAX_AGE_DAYS = 90

WEEKDAYS_RU_FULL = [
    "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"
]
WEEKDAYS_RU_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS_RU_GEN = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"
]


class DiaryValidationError(ValueError):
    """Ошибка валидации входных данных ежедневника."""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class DiaryConflictError(Exception):
    """Исключение при пересечении времени с существующими записями."""
    def __init__(self, conflicts: list, suggested_time: str | None = None):
        super().__init__("time_conflict")
        self.conflicts = conflicts
        self.suggested_time = suggested_time


def now_local() -> datetime.datetime:
    """Возвращает текущее локальное время (Europe/Moscow)."""
    return datetime.datetime.now(LOCAL_TZ).replace(tzinfo=None)


def today_iso() -> str:
    return now_local().strftime("%Y-%m-%d")


def _default_store() -> dict:
    return {
        "version": 1,
        "next_seq": 1,
        "entries": [],
        "deleted": {},
    }


def _chmod_owner_only(path: str):
    try:
        if os.path.exists(path):
            os.chmod(path, 0o600)
    except OSError:
        pass


def validate_date_str(value: str) -> str:
    if not isinstance(value, str):
        raise DiaryValidationError("invalid_date", "Дата должна быть строкой YYYY-MM-DD")
    raw = value.strip()
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
        raise DiaryValidationError("invalid_date", "Некорректный формат даты (ожидается YYYY-MM-DD)")
    try:
        datetime.date.fromisoformat(raw)
    except ValueError as exc:
        raise DiaryValidationError("invalid_date", "Несуществующая дата") from exc
    return raw


def validate_time_str(value: str) -> str:
    if not isinstance(value, str):
        raise DiaryValidationError("invalid_time", "Время должно быть строкой HH:MM")
    raw = value.strip()
    m = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", raw)
    if not m:
        raise DiaryValidationError("invalid_time", "Некорректный формат времени (ожидается HH:MM)")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise DiaryValidationError("invalid_time", "Часы (0..23) или минуты (0..59) вне диапазона")
    return f"{hh:02d}:{mm:02d}"


def validate_kind(value: str) -> str:
    if not isinstance(value, str):
        raise DiaryValidationError("invalid_kind", "Тип записи должен быть строкой")
    clean = value.strip().lower()
    if clean not in VALID_KINDS:
        raise DiaryValidationError("invalid_kind", "Тип записи должен быть 'training' или 'event'")
    return clean


def validate_status(value: str) -> str:
    if not isinstance(value, str):
        raise DiaryValidationError("invalid_status", "Статус должен быть строкой")
    clean = value.strip().lower()
    if clean not in VALID_STATUSES:
        raise DiaryValidationError("invalid_status", "Статус должен быть 'planned' или 'done'")
    return clean


def validate_title(value: str) -> str:
    if not isinstance(value, str):
        raise DiaryValidationError("invalid_title", "Название должно быть строкой")
    clean = re.sub(r"\s+", " ", value).strip()
    if not clean:
        raise DiaryValidationError("invalid_title", "Название не может быть пустым")
    if len(clean) > MAX_TITLE_LEN:
        clean = clean[:MAX_TITLE_LEN].rstrip()
    return clean


def validate_notes(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise DiaryValidationError("invalid_notes", "Примечание должно быть строкой")
    clean = re.sub(r"\s+", " ", value).strip()
    if len(clean) > MAX_NOTES_LEN:
        clean = clean[:MAX_NOTES_LEN].rstrip()
    return clean


def validate_duration(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise DiaryValidationError("invalid_duration", "Длительность должна быть числом минут")
    if isinstance(value, float) and not value.is_integer():
        raise DiaryValidationError("invalid_duration", "Длительность должна быть целым числом минут")
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise DiaryValidationError("invalid_duration", "Длительность должна быть целым числом минут") from exc
    if num < MIN_DURATION_MIN or num > MAX_DURATION_MIN:
        raise DiaryValidationError(
            "invalid_duration",
            f"Длительность должна быть от {MIN_DURATION_MIN} до {MAX_DURATION_MIN} мин",
        )
    return num


def _time_to_min(hhmm: str) -> int:
    hh, mm = hhmm.split(":")
    return int(hh) * 60 + int(mm)


def _min_to_time(total_min: int) -> str:
    wrapped = total_min % (24 * 60)
    return f"{wrapped // 60:02d}:{wrapped % 60:02d}"


def format_end_time(start_time: str, duration_min: int | None) -> str | None:
    if duration_min is None:
        return None
    return _min_to_time(_time_to_min(start_time) + int(duration_min))


def format_human_date(date_str: str) -> str:
    d = datetime.date.fromisoformat(date_str)
    wd = WEEKDAYS_RU_FULL[d.weekday()]
    return f"{wd}, {d.strftime('%d.%m.%Y')}"


def format_short_date(date_str: str) -> str:
    d = datetime.date.fromisoformat(date_str)
    wd = WEEKDAYS_RU_SHORT[d.weekday()]
    return f"{wd} {d.strftime('%d.%m')}"


def _new_entry_id() -> str:
    return f"e_{int(time.time() * 1000)}_{secrets.token_hex(3)}"


def _parse_ts_epoch(ts_str: str) -> float:
    s = str(ts_str or "").strip()
    if not s:
        return 0.0
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt.timestamp()


def _safe_date_or_today(value) -> str:
    try:
        return validate_date_str(str(value or ""))
    except DiaryValidationError:
        return today_iso()


def _safe_time_or_default(value) -> str:
    try:
        return validate_time_str(str(value or ""))
    except DiaryValidationError:
        return "09:00"


def _safe_duration_or_none(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        num = validate_duration(value)
        return num
    except DiaryValidationError:
        return None


def _normalize_store(raw) -> dict:
    if not isinstance(raw, dict):
        return _default_store()
    entries = raw.get("entries")
    if not isinstance(entries, list):
        entries = []
    deleted = raw.get("deleted")
    if not isinstance(deleted, dict):
        deleted = {}
    clean_deleted = {str(k).strip(): str(v or "").strip() for k, v in deleted.items() if str(k or "").strip()}
    by_id = {}
    max_seq = 0
    for item in entries:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("id") or "").strip()
        if not eid or eid in clean_deleted:
            continue
        seq_raw = item.get("seq")
        seq = int(seq_raw) if isinstance(seq_raw, int) and not isinstance(seq_raw, bool) and seq_raw > 0 else 0
        if seq > max_seq:
            max_seq = seq
        clean_title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()[:MAX_TITLE_LEN] or "Запись"
        clean_notes = re.sub(r"\s+", " ", str(item.get("notes") or "")).strip()[:MAX_NOTES_LEN]
        norm_item = {
            "id": eid,
            "seq": seq,
            "kind": item.get("kind") if item.get("kind") in VALID_KINDS else "event",
            "title": clean_title,
            "date": _safe_date_or_today(item.get("date")),
            "start_time": _safe_time_or_default(item.get("start_time")),
            "duration_min": _safe_duration_or_none(item.get("duration_min")),
            "status": item.get("status") if item.get("status") in VALID_STATUSES else "planned",
            "notes": clean_notes,
            "created_at": str(item.get("created_at") or ""),
            "updated_at": str(item.get("updated_at") or ""),
        }
        prev = by_id.get(eid)
        if not prev:
            by_id[eid] = norm_item
        else:
            cur_ep = _parse_ts_epoch(norm_item["updated_at"] or norm_item["created_at"])
            prev_ep = _parse_ts_epoch(prev["updated_at"] or prev["created_at"])
            if cur_ep >= prev_ep:
                by_id[eid] = norm_item

    clean_entries = list(by_id.values())
    next_seq_raw = raw.get("next_seq")
    next_seq = int(next_seq_raw) if isinstance(next_seq_raw, int) and not isinstance(next_seq_raw, bool) else 1
    if next_seq <= max_seq:
        next_seq = max_seq + 1
    for item in clean_entries:
        if item["seq"] <= 0:
            item["seq"] = next_seq
            next_seq += 1
    return {
        "version": 1,
        "next_seq": next_seq,
        "entries": clean_entries,
        "deleted": clean_deleted,
    }


def _prune_old_tombstones(store: dict):
    deleted = store.get("deleted", {})
    if not deleted:
        return
    cutoff_epoch = (
        now_local().replace(tzinfo=LOCAL_TZ) - datetime.timedelta(days=TOMBSTONE_MAX_AGE_DAYS)
    ).timestamp()
    store["deleted"] = {k: v for k, v in deleted.items() if _parse_ts_epoch(str(v)) >= cutoff_epoch}


def load_store(path: str | None = None) -> dict:
    target = path or DIARY_FILE
    if not os.path.exists(target):
        return _default_store()
    raw = read_json(target, _default_store)
    return _normalize_store(raw)


def save_store(store: dict, path: str | None = None):
    target = path or DIARY_FILE
    norm = _normalize_store(store)
    _prune_old_tombstones(norm)
    with locked(target):
        atomic_write_json(target, norm)
        _chmod_owner_only(target)
    try:
        daily_backup(target, keep=7, today=today_iso())
    except Exception:
        pass
    return norm


def _intervals_conflict(start_a: int, dur_a: int | None, start_b: int, dur_b: int | None) -> bool:
    if dur_a is not None and dur_b is not None:
        end_a = start_a + dur_a
        end_b = start_b + dur_b
        return start_a < end_b and start_b < end_a
    if dur_a is None and dur_b is None:
        return start_a == start_b
    if dur_a is None:
        return start_b <= start_a < (start_b + dur_b)
    return start_a <= start_b < (start_a + dur_a)


def find_conflicts_in_entries(
    entries: list,
    date_str: str,
    start_time: str,
    duration_min: int | None,
    exclude_id: str | None = None,
) -> list:
    target_date = validate_date_str(date_str)
    target_time = validate_time_str(start_time)
    target_dur = validate_duration(duration_min)
    s_new = _time_to_min(target_time)
    prev_date = (datetime.date.fromisoformat(target_date) - datetime.timedelta(days=1)).isoformat()

    conflicts = []
    for item in entries:
        if exclude_id and str(item.get("id")) == str(exclude_id):
            continue
        if item.get("status", "planned") != "planned":
            continue
        item_date = item.get("date")
        s_ex = _time_to_min(item.get("start_time", "00:00"))
        d_ex = item.get("duration_min")
        if item_date == target_date:
            if _intervals_conflict(s_new, target_dur, s_ex, d_ex):
                conflicts.append(item)
        elif item_date == prev_date and d_ex is not None and (s_ex + d_ex) > 24 * 60:
            spill_dur = (s_ex + d_ex) - 24 * 60
            if _intervals_conflict(s_new, target_dur, 0, spill_dur):
                conflicts.append(item)
    conflicts.sort(key=lambda x: (x.get("date", ""), x.get("start_time", "00:00")))
    return conflicts


def suggest_next_free_slot_in_entries(
    entries: list,
    date_str: str,
    start_time: str,
    duration_min: int | None,
    exclude_id: str | None = None,
) -> str | None:
    target_date = validate_date_str(date_str)
    s_start = _time_to_min(validate_time_str(start_time))
    dur_check = validate_duration(duration_min)

    day_planned = [
        item for item in entries
        if item.get("date") == target_date
        and item.get("status", "planned") == "planned"
        and (not exclude_id or str(item.get("id")) != str(exclude_id))
    ]

    candidate_starts = sorted({
        _time_to_min(item["start_time"]) + (item["duration_min"] if item.get("duration_min") is not None else 30)
        for item in day_planned
    } | {s_start})

    for cand in candidate_starts:
        if cand < s_start or cand >= 23 * 60:
            continue
        cand_time = _min_to_time(cand)
        if not find_conflicts_in_entries(day_planned, target_date, cand_time, dur_check):
            return cand_time
    return None


def detect_time_conflicts(
    date_str: str,
    start_time: str,
    duration_min: int | None,
    exclude_id: str | None = None,
    path: str | None = None,
) -> tuple[list, str | None]:
    store = load_store(path)
    conflicts = find_conflicts_in_entries(store["entries"], date_str, start_time, duration_min, exclude_id=exclude_id)
    suggested = None
    if conflicts:
        suggested = suggest_next_free_slot_in_entries(
            store["entries"], date_str, start_time, duration_min, exclude_id=exclude_id
        )
    return conflicts, suggested


def compute_free_windows(day_entries: list) -> list:
    occupied = []
    for item in day_entries:
        if item.get("status", "planned") != "planned":
            continue
        st = _time_to_min(item.get("start_time", "09:00"))
        dur = item.get("duration_min")
        en = st + (dur if dur is not None else 30)
        s_clamped = max(DAY_WINDOW_START_MIN, min(DAY_WINDOW_END_MIN, st))
        e_clamped = max(DAY_WINDOW_START_MIN, min(DAY_WINDOW_END_MIN, en))
        if e_clamped > s_clamped:
            occupied.append((s_clamped, e_clamped))

    if not occupied:
        return [{
            "start": _min_to_time(DAY_WINDOW_START_MIN),
            "end": _min_to_time(DAY_WINDOW_END_MIN),
            "minutes": DAY_WINDOW_END_MIN - DAY_WINDOW_START_MIN,
        }]

    occupied.sort()
    merged = [occupied[0]]
    for s, e in occupied[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))

    windows = []
    cursor = DAY_WINDOW_START_MIN
    for s, e in merged:
        if s - cursor >= MIN_FREE_GAP_MIN:
            windows.append({
                "start": _min_to_time(cursor),
                "end": _min_to_time(s),
                "minutes": s - cursor,
            })
        cursor = max(cursor, e)
    if DAY_WINDOW_END_MIN - cursor >= MIN_FREE_GAP_MIN:
        windows.append({
            "start": _min_to_time(cursor),
            "end": _min_to_time(DAY_WINDOW_END_MIN),
            "minutes": DAY_WINDOW_END_MIN - cursor,
        })
    return windows


def add_entry(
    kind: str,
    title: str,
    date_str: str,
    start_time: str,
    duration_min: int | None = None,
    notes: str = "",
    force: bool = False,
    use_default_duration: bool = False,
    path: str | None = None,
) -> dict:
    clean_kind = validate_kind(kind)
    clean_title = validate_title(title)
    clean_date = validate_date_str(date_str)
    clean_time = validate_time_str(start_time)
    if duration_min is None and use_default_duration:
        clean_dur = DEFAULT_DURATION_BY_KIND.get(clean_kind, 30)
    else:
        clean_dur = validate_duration(duration_min)
    clean_notes = validate_notes(notes)

    target = path or DIARY_FILE
    with locked(target):
        store = load_store(target)
        conflicts = find_conflicts_in_entries(store["entries"], clean_date, clean_time, clean_dur)
        if conflicts and not force:
            suggested = suggest_next_free_slot_in_entries(store["entries"], clean_date, clean_time, clean_dur)
            raise DiaryConflictError(conflicts, suggested)

        now_iso = now_local().isoformat(timespec="seconds")
        seq = store["next_seq"]
        store["next_seq"] = seq + 1
        entry = {
            "id": _new_entry_id(),
            "seq": seq,
            "kind": clean_kind,
            "title": clean_title,
            "date": clean_date,
            "start_time": clean_time,
            "duration_min": clean_dur,
            "status": "planned",
            "notes": clean_notes,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        store["entries"].append(entry)
        save_store(store, target)
        return entry


def get_entry_by_ref(ref: str | int, path: str | None = None) -> dict | None:
    store = load_store(path)
    ref_str = str(ref).strip()
    for item in store["entries"]:
        if item.get("id") == ref_str:
            return item
    if ref_str.isdigit():
        seq_target = int(ref_str)
        for item in store["entries"]:
            if item.get("seq") == seq_target:
                return item
    return None


def update_entry(
    entry_id: str,
    updates: dict,
    force: bool = False,
    path: str | None = None,
) -> dict | None:
    if not isinstance(updates, dict):
        raise DiaryValidationError("invalid_payload", "Ожидался словарь обновлений")

    target = path or DIARY_FILE
    with locked(target):
        store = load_store(target)
        item = next((e for e in store["entries"] if e.get("id") == str(entry_id)), None)
        if not item:
            return None

        new_kind = validate_kind(updates["kind"]) if "kind" in updates else item["kind"]
        new_title = validate_title(updates["title"]) if "title" in updates else item["title"]
        new_date = validate_date_str(updates["date"]) if "date" in updates else item["date"]
        new_time = validate_time_str(updates["start_time"]) if "start_time" in updates else item["start_time"]
        new_dur = validate_duration(updates["duration_min"]) if "duration_min" in updates else item["duration_min"]
        new_status = validate_status(updates["status"]) if "status" in updates else item["status"]
        new_notes = validate_notes(updates["notes"]) if "notes" in updates else item.get("notes", "")

        time_changed = (
            new_date != item["date"]
            or new_time != item["start_time"]
            or new_dur != item["duration_min"]
            or (item["status"] != "planned" and new_status == "planned")
        )
        if time_changed and new_status == "planned" and not force:
            conflicts = find_conflicts_in_entries(
                store["entries"], new_date, new_time, new_dur, exclude_id=item["id"]
            )
            if conflicts:
                suggested = suggest_next_free_slot_in_entries(
                    store["entries"], new_date, new_time, new_dur, exclude_id=item["id"]
                )
                raise DiaryConflictError(conflicts, suggested)

        item["kind"] = new_kind
        item["title"] = new_title
        item["date"] = new_date
        item["start_time"] = new_time
        item["duration_min"] = new_dur
        item["status"] = new_status
        item["notes"] = new_notes
        item["updated_at"] = now_local().isoformat(timespec="seconds")
        save_store(store, target)
        return dict(item)


def toggle_entry_done(entry_id: str, path: str | None = None) -> dict | None:
    target = path or DIARY_FILE
    with locked(target):
        store = load_store(target)
        item = next((e for e in store["entries"] if e.get("id") == str(entry_id)), None)
        if not item:
            return None
        item["status"] = "planned" if item.get("status") == "done" else "done"
        item["updated_at"] = now_local().isoformat(timespec="seconds")
        save_store(store, target)
        return dict(item)


def delete_entry(entry_id: str, path: str | None = None) -> bool:
    target = path or DIARY_FILE
    eid = str(entry_id).strip()
    with locked(target):
        store = load_store(target)
        orig_len = len(store["entries"])
        store["entries"] = [e for e in store["entries"] if e.get("id") != eid]
        if len(store["entries"]) == orig_len:
            return False
        store["deleted"][eid] = now_local().isoformat(timespec="seconds")
        save_store(store, target)
        return True


def _sort_entries(entries: list) -> list:
    return sorted(
        entries,
        key=lambda e: (e.get("date", ""), e.get("start_time", "00:00"), e.get("seq", 0)),
    )


def get_day_schedule(date_str: str | None = None, kind_filter: str = "all", path: str | None = None) -> dict:
    target_date = validate_date_str(date_str) if date_str else today_iso()
    store = load_store(path)
    day_all = [e for e in store["entries"] if e.get("date") == target_date]
    day_all = _sort_entries(day_all)

    if kind_filter in VALID_KINDS:
        filtered = [e for e in day_all if e.get("kind") == kind_filter]
    else:
        filtered = day_all

    free_windows = compute_free_windows(day_all)
    trainings_cnt = sum(1 for e in day_all if e.get("kind") == "training")
    events_cnt = sum(1 for e in day_all if e.get("kind") == "event")
    done_cnt = sum(1 for e in day_all if e.get("status") == "done")

    return {
        "date": target_date,
        "label": format_human_date(target_date),
        "entries": filtered,
        "all_day_entries": day_all,
        "free_windows": free_windows,
        "counts": {
            "total": len(day_all),
            "training": trainings_cnt,
            "event": events_cnt,
            "done": done_cnt,
        },
    }


def get_week_schedule(
    start_date_str: str | None = None,
    kind_filter: str = "all",
    path: str | None = None,
    align_monday: bool = True,
) -> dict:
    if start_date_str:
        anchor_d = datetime.date.fromisoformat(validate_date_str(start_date_str))
        start_d = (anchor_d - datetime.timedelta(days=anchor_d.weekday())) if align_monday else anchor_d
    else:
        t = now_local().date()
        start_d = t - datetime.timedelta(days=t.weekday())
    store = load_store(path)

    days = []
    for offset in range(7):
        d = start_d + datetime.timedelta(days=offset)
        d_iso = d.isoformat()
        day_all = _sort_entries([e for e in store["entries"] if e.get("date") == d_iso])
        if kind_filter in VALID_KINDS:
            day_filtered = [e for e in day_all if e.get("kind") == kind_filter]
        else:
            day_filtered = day_all
        days.append({
            "date": d_iso,
            "weekday_short": WEEKDAYS_RU_SHORT[d.weekday()],
            "day_num": d.day,
            "label": format_short_date(d_iso),
            "entries": day_filtered,
            "training_count": sum(1 for e in day_all if e.get("kind") == "training"),
            "event_count": sum(1 for e in day_all if e.get("kind") == "event"),
        })

    end_d = start_d + datetime.timedelta(days=6)
    return {
        "week_start": start_d.isoformat(),
        "week_end": end_d.isoformat(),
        "days": days,
    }


def get_upcoming_entries(from_date: str | None = None, include_done: bool = True, kind_filter: str = "all", path: str | None = None) -> list:
    start_iso = validate_date_str(from_date) if from_date else today_iso()
    store = load_store(path)
    items = [
        e for e in store["entries"]
        if e.get("date", "") >= start_iso
        and (include_done or e.get("status") != "done")
        and (kind_filter not in VALID_KINDS or e.get("kind") == kind_filter)
    ]
    return _sort_entries(items)


def merge_stores(local_store: dict, remote_store: dict) -> dict:
    """Объединяет локальную и облачную базы без потери записей и с учетом tombstones."""
    loc = _normalize_store(local_store)
    rem = _normalize_store(remote_store)

    merged_deleted = {}
    for src_del in (loc.get("deleted", {}), rem.get("deleted", {})):
        for eid, ts in src_del.items():
            ts_str = str(ts or "")
            prev = merged_deleted.get(eid)
            if prev is None:
                merged_deleted[eid] = ts_str
            else:
                ts_ep = _parse_ts_epoch(ts_str)
                prev_ep = _parse_ts_epoch(prev)
                if ts_ep > prev_ep or (ts_ep == prev_ep and ts_str > prev):
                    merged_deleted[eid] = ts_str

    by_id = {}
    for item in loc["entries"] + rem["entries"]:
        eid = item["id"]
        del_ts = merged_deleted.get(eid)
        item_ts = str(item.get("updated_at") or item.get("created_at") or "")
        item_ep = _parse_ts_epoch(item_ts)
        if del_ts is not None:
            del_ep = _parse_ts_epoch(del_ts)
            if del_ep >= item_ep:
                continue
            merged_deleted.pop(eid, None)

        existing = by_id.get(eid)
        if not existing:
            by_id[eid] = dict(item)
        else:
            ex_ts = str(existing.get("updated_at") or existing.get("created_at") or "")
            ex_ep = _parse_ts_epoch(ex_ts)
            if item_ep > ex_ep or (item_ep == ex_ep and item_ts > ex_ts):
                by_id[eid] = dict(item)

    merged_entries = _sort_entries(list(by_id.values()))
    used_seqs = set()
    next_seq = max(loc["next_seq"], rem["next_seq"], 1)
    for item in merged_entries:
        s_val = item.get("seq", 0)
        if not isinstance(s_val, int) or s_val <= 0 or s_val in used_seqs:
            item["seq"] = next_seq
            used_seqs.add(next_seq)
            next_seq += 1
        else:
            used_seqs.add(s_val)
            if s_val >= next_seq:
                next_seq = s_val + 1

    res = {
        "version": 1,
        "next_seq": next_seq,
        "entries": merged_entries,
        "deleted": merged_deleted,
    }
    _prune_old_tombstones(res)
    return res


_TRAINING_MARKER_RE = re.compile(
    r"(?:трениров\w*|плавающ\w*|спарринг\w*|персоналк\w*|индивидуалк\w*|"
    r"\bофп\b|\bсфп\b|\bна\s+лапах\b|\bлапы\b|\bбокс\w*|\b(?:в\s+)?зал[аеу]?\b|"
    r"\bмешок\b|\bмешк[еау]\b|разминк\w*)",
    re.IGNORECASE,
)


def parse_diary_text(
    raw_text: str,
    default_kind: str | None = None,
    now_dt: datetime.datetime | None = None,
    default_date: str | None = None,
) -> dict:
    """
    Парсер естественного текста/голоса в структуру ежедневника:
    - Тип ('training' | 'event')
    - Дата (сегодня, завтра, послезавтра, дни недели, YYYY-MM-DD, ДД.ММ[.ГГГГ], '3 декабря', '20 числа')
    - Время начала ('18:30', '18.30', 'в 2 часа', 'в 7 часов вечера', '18:00-19:30')
    - Длительность ('на час', 'полтора часа', '45 мин', '90 минут', '2 часа')
    - Очищенное название события и флаги явного указания полей
    """
    text = re.sub(r"\s+", " ", str(raw_text or "")).strip()
    if not text:
        raise DiaryValidationError("invalid_title", "Пустой текст записи")

    now = now_dt or now_local()
    lower_orig = text.lower()
    clean = text

    # 1. Определение типа
    if re.match(r"^(?:добавь|запиши|поставь|внеси|создай|запланируй)\s+(?:новое\s+)?(?:дело|встречу|событие)\b", lower_orig):
        kind = "event"
    elif re.match(r"^(?:добавь|запиши|поставь|внеси|создай|запланируй)\s+(?:новую\s+)?(?:плавающую\s+)?тренировк", lower_orig):
        kind = "training"
    elif _TRAINING_MARKER_RE.search(lower_orig):
        kind = "training"
    elif default_kind in VALID_KINDS:
        kind = default_kind
    else:
        kind = "event"

    # Срезаем стартовые маркеры команд ('добавь в ежедневник', 'запиши тренировку', 'добавь дело')
    clean = re.sub(
        r"^(?:(?:добавь|запиши|поставь|внеси|создай|запланируй)\s+)?(?:в\s+)?(?:ежедневник|расписание|планировщик)\s*:?\s*",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()
    clean = re.sub(
        r"^(?:(?:добавь|запиши|поставь|внеси|создай|запланируй)\s+)?(?:нов(?:ую|ое)\s+)?(?:плавающ(?:ая|ую|ей)\s+)?(?:тренировк[ауе]?|дел[оа]|событи[ея])(?=\s|$|:)\s*:?\s*",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()
    clean = re.sub(
        r"^(?:добавь|запиши|поставь|внеси|создай|запланируй)\s+(?=встреч[уае]\b)",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()

    parsed_date = None
    parsed_time = None
    parsed_dur = None

    # 2. Длительность из диапазона '18:00-19:30', 'с 18:00 до 19:30', '23:00-00:30'
    m_range = re.search(
        r"\b(?:с\s+)?(\d{1,2})[:.](\d{2})\s*(?:[-—–]+|до|по)\s*(\d{1,2})[:.](\d{2})\b",
        clean,
        flags=re.I,
    )
    if m_range:
        h1, m1 = int(m_range.group(1)), int(m_range.group(2))
        h2, m2 = int(m_range.group(3)), int(m_range.group(4))
        if 0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59:
            parsed_time = f"{h1:02d}:{m1:02d}"
            diff = (h2 * 60 + m2) - (h1 * 60 + m1)
            if diff <= 0:
                diff += 24 * 60
            if MIN_DURATION_MIN <= diff <= MAX_DURATION_MIN:
                parsed_dur = diff
            clean = clean[:m_range.start()] + " " + clean[m_range.end():]

    # 3. Явная длительность ('на 1.5 часа', '1 час 30 минут', 'полтора часа', '90 минут', 'на час')
    if parsed_dur is None:
        if re.search(r"\b(?:на\s+)?полтора\s+часа\b", clean, flags=re.I):
            parsed_dur = 90
            clean = re.sub(r"\b(?:на\s+)?полтора\s+часа\b", " ", clean, flags=re.I)
        elif re.search(r"\b(?:на\s+)?полчаса\b", clean, flags=re.I):
            parsed_dur = 30
            clean = re.sub(r"\b(?:на\s+)?полчаса\b", " ", clean, flags=re.I)
        else:
            for m_dur_h in re.finditer(
                r"\b(?:на\s+)?(\d+(?:[.,]\d+)?)\s*(?:часа|часов|час|ч\b)(?:\s+(?:и\s+)?(\d{1,2})\s*(?:минут\w*|мин\b))?",
                clean,
                flags=re.I,
            ):
                chunk_before = clean[max(0, m_dur_h.start() - 3):m_dur_h.start()].lower()
                is_start_time_phrase = bool(re.search(r"\bв\s*$", chunk_before)) and not m_dur_h.group(0).lower().startswith("на ")
                if is_start_time_phrase:
                    continue
                val_h = float(m_dur_h.group(1).replace(",", "."))
                extra_m = int(m_dur_h.group(2)) if m_dur_h.group(2) else 0
                cand_min = int(round(val_h * 60)) + extra_m
                if MIN_DURATION_MIN <= cand_min <= MAX_DURATION_MIN:
                    parsed_dur = cand_min
                    clean = clean[:m_dur_h.start()] + " " + clean[m_dur_h.end():]
                    break
            if parsed_dur is None and re.search(r"\bна\s+час\b", clean, flags=re.I):
                parsed_dur = 60
                clean = re.sub(r"\bна\s+час\b", " ", clean, flags=re.I)

    if parsed_dur is None:
        for m_dur_m in re.finditer(r"\b(?:на\s+)?(\d{1,3})\s*(?:минут\w*|мин\b)", clean, flags=re.I):
            cand_min = int(m_dur_m.group(1))
            if MIN_DURATION_MIN <= cand_min <= MAX_DURATION_MIN:
                parsed_dur = cand_min
                clean = clean[:m_dur_m.start()] + " " + clean[m_dur_m.end():]
                break

    # 4a. Дата: ISO YYYY-MM-DD (до парсинга времени, чтобы '2026-12-05' не превращалось в 12:05)
    m_iso_d = re.search(r"\b(?:(?:в|на)\s+)?([0-9]{4})-([0-9]{2})-([0-9]{2})\b", clean)
    if m_iso_d:
        try:
            parsed_date = datetime.date(int(m_iso_d.group(1)), int(m_iso_d.group(2)), int(m_iso_d.group(3)))
            clean = clean[:m_iso_d.start()] + " " + clean[m_iso_d.end():]
        except ValueError:
            pass

    # 4b. Дата: ДД.ММ(.ГГГГ) или ДД/ММ(/ГГГГ), не путая 'в 10.05' со временем
    if parsed_date is None:
        for m_dmy in re.finditer(r"\b([0-9]{1,2})([./])([0-9]{1,2})(?:\2([0-9]{2,4}))?\b", clean):
            day = int(m_dmy.group(1))
            sep = m_dmy.group(2)
            month = int(m_dmy.group(3))
            if sep == "." and not m_dmy.group(4):
                chunk_before = clean[max(0, m_dmy.start() - 3):m_dmy.start()].lower()
                if re.search(r"\bв\s*$", chunk_before) and 0 <= day <= 23 and 0 <= month <= 59:
                    continue
            year = int(m_dmy.group(4)) if m_dmy.group(4) else now.year
            if year < 100:
                year += 2000
            try:
                cand_d = datetime.date(year, month, day)
                if not m_dmy.group(4) and cand_d < now.date():
                    cand_d = datetime.date(year + 1, month, day)
                parsed_date = cand_d
                clean = clean[:m_dmy.start()] + " " + clean[m_dmy.end():]
                break
            except ValueError:
                pass

    # 5. Дата: '3 декабря', '20-го декабря', '10 мая' (без ложного срабатывания '2 матча')
    if parsed_date is None:
        month_words = {
            "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "июн": 6,
            "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
        }
        for m_mon in re.finditer(r"\b([0-9]{1,2})(?:-(?:го|е))?\s+([а-яё]+)\b", clean, flags=re.I):
            d_num = int(m_mon.group(1))
            m_word = m_mon.group(2).lower()
            m_num = 5 if m_word in ("май", "мая", "мае", "маю", "маем") else None
            if m_num is None:
                for stem, val in month_words.items():
                    if m_word.startswith(stem):
                        m_num = val
                        break
            if m_num is not None:
                try:
                    cand_d = datetime.date(now.year, m_num, d_num)
                    if cand_d < now.date():
                        cand_d = datetime.date(now.year + 1, m_num, d_num)
                    parsed_date = cand_d
                    clean = clean[:m_mon.start()] + " " + clean[m_mon.end():]
                    break
                except ValueError:
                    pass

    # 6. Дата: '20 числа', '20-го числа', '31 числа' (с переходом в ближайший месяц с таким днем)
    if parsed_date is None:
        m_num_day = re.search(r"\b(?:(?:в|на)\s+)?([0-9]{1,2})(?:-(?:го|е))?\s*(?:числа|число)\b", clean, flags=re.I)
        if m_num_day:
            day_v = int(m_num_day.group(1))
            cand_d = None
            for m_off in range(0, 13):
                tot_m = (now.month - 1) + m_off
                ny = now.year + (tot_m // 12)
                nm = (tot_m % 12) + 1
                try:
                    test_d = datetime.date(ny, nm, day_v)
                except ValueError:
                    continue
                if test_d >= now.date():
                    cand_d = test_d
                    break
            if cand_d is not None:
                parsed_date = cand_d
                clean = clean[:m_num_day.start()] + " " + clean[m_num_day.end():]

    # 7. Дата: 'сегодня', 'завтра', 'послезавтра'
    if parsed_date is None:
        m_rel_d = re.search(r"\b(?:на\s+)?(сегодня|завтра|послезавтра)\b", clean, flags=re.I)
        if m_rel_d:
            word = m_rel_d.group(1).lower()
            offset = 0 if word == "сегодня" else (1 if word == "завтра" else 2)
            parsed_date = now.date() + datetime.timedelta(days=offset)
            clean = clean[:m_rel_d.start()] + " " + clean[m_rel_d.end():]

    # 8. Время начала: '18:30', '18.30', 'в 18-30', 'в 18 00' (STT), 'в 2 часа', 'в 18 ч', 'в 18 ...'
    if parsed_time is None:
        m_t = re.search(r"\b(?:в\s+)?([0-9]{1,2})[:.]([0-9]{2})\b", clean, flags=re.I)
        if not m_t:
            m_t = re.search(r"\bв\s+([0-9]{1,2})-([0-9]{2})\b", clean, flags=re.I)
        if not m_t:
            m_t = re.search(r"\bв\s+([0-9]{1,2})\s+([0-9]{2})\b(?!(?:\s*(?:мин|числ|дн|час|ч\b|м\b|кг|руб)))", clean, flags=re.I)
        if m_t:
            hh, mm = int(m_t.group(1)), int(m_t.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                parsed_time = f"{hh:02d}:{mm:02d}"
                clean = clean[:m_t.start()] + " " + clean[m_t.end():]
        else:
            m_h = re.search(
                r"\bв\s+([0-9]{1,2})\s*(?:(?:часа|часов|час|ч\b)\s*(утра|дня|вечера|ночи)?\b|(утра|дня|вечера|ночи)\b)",
                clean,
                flags=re.I,
            ) or re.search(
                r"\bв\s+([0-9]{1,2})\s*(?=$|[,;.]|\s+(?:с|на|по|к|в|во|для|до|после)\b)()",
                clean,
                flags=re.I,
            )
            if m_h:
                hh = int(m_h.group(1))
                unit = (m_h.group(2) or m_h.group(3) or "").lower()
                if 0 <= hh <= 23:
                    if unit == "ночи":
                        if hh == 12:
                            hh = 0
                    elif unit == "вечера" and hh < 12:
                        hh += 12
                    elif unit == "дня" and 1 <= hh <= 6:
                        hh += 12
                    elif unit != "утра" and 1 <= hh <= 7:
                        hh += 12
                    parsed_time = f"{hh:02d}:00"
                    clean = clean[:m_h.start()] + " " + clean[m_h.end():]

    # 9. Дни недели ('в среду', 'во вторник', 'пн'...)
    if parsed_date is None:
        weekdays_map = {
            "понедельник": 0, "пн": 0,
            "вторник": 1, "вт": 1,
            "среду": 2, "среда": 2, "ср": 2,
            "четверг": 3, "чт": 3,
            "пятницу": 4, "пятница": 4, "пт": 4,
            "субботу": 5, "суббота": 5, "сб": 5,
            "воскресенье": 6, "воскресение": 6, "вс": 6,
        }
        for w_name, w_idx in weekdays_map.items():
            pat = rf"\b(?:(?:в|во|на)\s+)?{w_name}\b"
            m_wd = re.search(pat, clean, flags=re.I)
            if m_wd:
                cur_wd = now.weekday()
                days_ahead = (w_idx - cur_wd) % 7
                if days_ahead == 0:
                    if parsed_time:
                        hh, mm = map(int, parsed_time.split(":"))
                        if (hh, mm) <= (now.hour, now.minute):
                            days_ahead = 7
                    else:
                        days_ahead = 7
                parsed_date = now.date() + datetime.timedelta(days=days_ahead)
                clean = clean[:m_wd.start()] + " " + clean[m_wd.end():]
                break

    date_explicit = parsed_date is not None
    time_explicit = parsed_time is not None
    dur_explicit = parsed_dur is not None

    # Fallback даты и времени
    if parsed_date is None:
        if default_date:
            parsed_date = datetime.date.fromisoformat(validate_date_str(default_date))
        elif parsed_time is not None:
            hh, mm = map(int, parsed_time.split(":"))
            parsed_date = now.date() if (hh, mm) > (now.hour, now.minute) else (now.date() + datetime.timedelta(days=1))
        elif now.hour >= 23:
            parsed_date = now.date() + datetime.timedelta(days=1)
        else:
            parsed_date = now.date()

    if parsed_time is None:
        if parsed_date == now.date():
            if now.hour >= 23:
                parsed_time = f"23:{min(55, max(now.minute + 5, 55)):02d}"
            else:
                parsed_time = f"{now.hour + 1:02d}:00"
        else:
            parsed_time = "10:00"

    if parsed_dur is None:
        parsed_dur = DEFAULT_DURATION_BY_KIND.get(kind, 30)

    # Финальная очистка названия
    clean = re.sub(r"\b(?:в|во|на|с|до|по|к)\s*$", "", clean, flags=re.I)
    clean = re.sub(r"^[\s,.:;-]+|[\s,.:;-]+$", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        clean = "Плавающая тренировка" if kind == "training" else "Дело"
    else:
        clean = clean[0].upper() + clean[1:]

    return {
        "kind": kind,
        "title": clean[:MAX_TITLE_LEN],
        "date": parsed_date.isoformat(),
        "start_time": parsed_time,
        "duration_min": parsed_dur,
        "date_explicit": date_explicit,
        "time_explicit": time_explicit,
        "duration_explicit": dur_explicit,
    }


def _kind_badge(kind: str) -> str:
    return "[ТРЕН]" if kind == "training" else "[ДЕЛО]"


def _kind_label(kind: str) -> str:
    return "Плавающая тренировка" if kind == "training" else "Дело"


def _format_time_range(entry: dict) -> str:
    st = entry.get("start_time", "00:00")
    dur = entry.get("duration_min")
    if dur:
        return f"{st} - {format_end_time(st, dur)}"
    return st


def _safe_cb_ref(prefix: str, item: dict) -> str:
    eid = str(item.get("id") or "")
    cand = f"{prefix}{eid}"
    if len(cand.encode("utf-8")) <= 64:
        return cand
    seq = item.get("seq")
    return f"{prefix}{seq}" if seq is not None else cand[:64]


def _join_lines_bounded(lines: list[str], max_chars: int = 3850) -> str:
    kept = []
    cur_len = 0
    for idx, line in enumerate(lines):
        add_len = len(line) + (1 if kept else 0)
        if cur_len + add_len > max_chars:
            kept.append("<i>...список сокращен (полный вид в Mini App)</i>")
            break
        kept.append(line)
        cur_len += add_len
    return "\n".join(kept)


def _mini_app_url_with_date(mini_app_url: str | None, date_str: str | None) -> str | None:
    if not mini_app_url or not str(mini_app_url).startswith("https://"):
        return None
    url = str(mini_app_url).strip()
    if not date_str or "date=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}date={date_str}"


def get_diary_day_card(date_str: str | None = None, mini_app_url: str | None = None, path: str | None = None) -> tuple[str, dict]:
    sched = get_day_schedule(date_str, path=path)
    target_date = sched["date"]
    d_obj = datetime.date.fromisoformat(target_date)
    prev_iso = (d_obj - datetime.timedelta(days=1)).isoformat()
    next_iso = (d_obj + datetime.timedelta(days=1)).isoformat()
    today_d = now_local().date()
    today_str = today_d.isoformat()
    tomorrow_str = (today_d + datetime.timedelta(days=1)).isoformat()

    lines = [
        f"<b>ЕЖЕДНЕВНИК // {html.escape(sched['label'].upper())}</b>",
        "<i>Только плавающие тренировки и дела</i>",
        "────────────────────────────────────────",
    ]

    entries = sched["entries"]
    if not entries:
        lines.append("<i>На этот день записей пока нет.</i>")
    else:
        for item in entries[:20]:
            mark = "[✓]" if item.get("status") == "done" else _kind_badge(item.get("kind", "event"))
            t_range = _format_time_range(item)
            title_esc = html.escape(item.get("title", ""))
            if item.get("status") == "done":
                lines.append(f"<code>{t_range:13}</code> {mark} <s>{title_esc}</s>")
            else:
                lines.append(f"<code>{t_range:13}</code> <b>{mark}</b> {title_esc}")
        if len(entries) > 20:
            lines.append(f"<i>...и еще {len(entries) - 20} (откройте Mini App)</i>")

    windows = sched["free_windows"]
    if windows:
        win_str = " • ".join(f"{w['start']}-{w['end']}" for w in windows[:3])
        lines.append("")
        lines.append(f"<b>Свободные окна:</b> <code>{win_str}</code>")

    cnt = sched["counts"]
    lines.extend([
        "────────────────────────────────────────",
        f"Всего: <b>{cnt['total']}</b> (Тренировки: {cnt['training']} • Дела: {cnt['event']})",
        "<i>Нажмите кнопку ниже или напишите/надиктуйте: «Тренировка завтра 18:00 спарринги»</i>",
    ])

    rows = []
    app_day_url = _mini_app_url_with_date(mini_app_url, target_date)
    if app_day_url:
        rows.append([{"text": "Открыть Планировщик (Mini App)", "web_app": {"url": app_day_url}}])

    rows.append([
        {"text": "• Сегодня •" if target_date == today_str else "Сегодня", "callback_data": f"diary_day_{today_str}"},
        {"text": "• Завтра •" if target_date == tomorrow_str else "Завтра", "callback_data": f"diary_day_{tomorrow_str}"},
        {"text": "Неделя", "callback_data": f"diary_week_{target_date}"},
    ])
    rows.append([
        {"text": "< Пред. день", "callback_data": f"diary_day_{prev_iso}"},
        {"text": "След. день >", "callback_data": f"diary_day_{next_iso}"},
    ])
    rows.append([
        {"text": "+ Тренировка", "callback_data": f"diary_add_training_{target_date}"},
        {"text": "+ Дело", "callback_data": f"diary_add_event_{target_date}"},
    ])

    if entries:
        item_row = []
        for item in entries[:6]:
            short_t = item.get("title", "")
            if len(short_t) > 14:
                short_t = short_t[:12] + ".."
            btn_lbl = f"{item.get('start_time', '')} {short_t}"
            item_row.append({"text": btn_lbl, "callback_data": _safe_cb_ref("diary_detail_", item)})
            if len(item_row) == 2:
                rows.append(item_row)
                item_row = []
        if item_row:
            rows.append(item_row)

    rows.append([{"text": "« В Главное Меню", "callback_data": "nav_main"}])
    return _join_lines_bounded(lines), {"inline_keyboard": rows}


def get_diary_week_card(start_date_str: str | None = None, mini_app_url: str | None = None, path: str | None = None) -> tuple[str, dict]:
    week = get_week_schedule(start_date_str, path=path)
    s_d = datetime.date.fromisoformat(week["week_start"])
    e_d = datetime.date.fromisoformat(week["week_end"])
    prev_w = (s_d - datetime.timedelta(days=7)).isoformat()
    next_w = (s_d + datetime.timedelta(days=7)).isoformat()

    lines = [
        f"<b>ЕЖЕДНЕВНИК // НЕДЕЛЯ ({s_d.strftime('%d.%m')} — {e_d.strftime('%d.%m')})</b>",
        "────────────────────────────────────────",
    ]
    day_btns = []
    for day in week["days"]:
        lines.append(f"<b>{html.escape(day['label'])}</b>")
        if not day["entries"]:
            lines.append("  <i>записей нет</i>")
        else:
            for item in day["entries"][:5]:
                mark = "[✓]" if item.get("status") == "done" else _kind_badge(item.get("kind", "event"))
                t_range = _format_time_range(item)
                lines.append(f"  • <code>{t_range}</code> {mark} {html.escape(item.get('title', ''))}")
            if len(day["entries"]) > 5:
                lines.append(f"  <i>...и еще {len(day['entries']) - 5}</i>")
        day_btns.append({"text": f"{day['weekday_short']} {day['day_num']}", "callback_data": f"diary_day_{day['date']}"})

    rows = []
    app_week_url = _mini_app_url_with_date(mini_app_url, week["week_start"])
    if app_week_url:
        rows.append([{"text": "Открыть Планировщик (Mini App)", "web_app": {"url": app_week_url}}])
    rows.append(day_btns[:4])
    rows.append(day_btns[4:])
    rows.append([
        {"text": "< Пред. неделя", "callback_data": f"diary_week_{prev_w}"},
        {"text": "След. неделя >", "callback_data": f"diary_week_{next_w}"},
    ])
    rows.append([
        {"text": "Сегодня", "callback_data": f"diary_day_{today_iso()}"},
        {"text": "« В Главное Меню", "callback_data": "nav_main"},
    ])
    return _join_lines_bounded(lines), {"inline_keyboard": rows}


def get_diary_preview_card(draft_id: str, draft: dict, conflicts: list, suggested_time: str | None = None) -> tuple[str, dict]:
    kind = draft.get("kind", "event")
    dur = draft.get("duration_min")
    dur_str = f" ({dur} мин)" if dur else ""
    t_range = _format_time_range(draft)
    lines = [
        "<b>ПОДТВЕРЖДЕНИЕ ЗАПИСИ В ЕЖЕДНЕВНИК</b>",
        "────────────────────────────────────────",
        f"<b>Тип:</b> {_kind_badge(kind)} {_kind_label(kind)}",
        f"<b>Что:</b> {html.escape(draft.get('title', ''))}",
        f"<b>Когда:</b> {html.escape(format_human_date(draft['date']))}",
        f"<b>Время:</b> <code>{t_range}</code>{dur_str}",
    ]

    rows = []
    if conflicts:
        lines.append("")
        lines.append("<b>[!] НАКЛАДКА ПО ВРЕМЕНИ:</b>")
        for c in conflicts[:3]:
            lines.append(
                f"  • <code>{_format_time_range(c)}</code> {_kind_badge(c.get('kind', 'event'))} {html.escape(c.get('title', ''))}"
            )
        row1 = [{"text": "Сохранить всё равно", "callback_data": f"diary_draft_force_{draft_id}"}]
        if suggested_time:
            row1.append({"text": f"Сдвинуть на {suggested_time}", "callback_data": f"diary_draft_shift_{draft_id}"})
        rows.append(row1)
    else:
        rows.append([{"text": "Сохранить", "callback_data": f"diary_draft_save_{draft_id}"}])

    flip_label = "Сменить тип: Дело" if kind == "training" else "Сменить тип: Тренировка"
    rows.append([
        {"text": flip_label, "callback_data": f"diary_draft_flip_{draft_id}"},
        {"text": "Отмена", "callback_data": f"diary_draft_cancel_{draft_id}"},
    ])
    return "\n".join(lines), {"inline_keyboard": rows}


def get_diary_detail_card(entry_id: str, mini_app_url: str | None = None, path: str | None = None) -> tuple[str, dict]:
    item = get_entry_by_ref(entry_id, path=path)
    if not item:
        return "<b>Запись не найдена или удалена.</b>", {
            "inline_keyboard": [[{"text": "« В Ежедневник", "callback_data": "nav_diary"}]]
        }

    kind = item.get("kind", "event")
    status_str = "Выполнено" if item.get("status") == "done" else "Запланировано"
    dur_str = f" ({item['duration_min']} мин)" if item.get("duration_min") else ""
    lines = [
        f"<b>ЗАПИСЬ #{item.get('seq', '?')} // {_kind_badge(kind)} {_kind_label(kind).upper()}</b>",
        "────────────────────────────────────────",
        f"<b>Название:</b> {html.escape(item.get('title', ''))}",
        f"<b>Дата:</b> {html.escape(format_human_date(item['date']))}",
        f"<b>Время:</b> <code>{_format_time_range(item)}</code>{dur_str}",
        f"<b>Статус:</b> {status_str}",
    ]
    if item.get("notes"):
        lines.append(f"<b>Заметка:</b> {html.escape(item['notes'])}")

    done_lbl = "Вернуть в план" if item.get("status") == "done" else "Выполнено"
    flip_lbl = "Тип: Дело" if kind == "training" else "Тип: Тренировка"
    rows = []
    app_detail_url = _mini_app_url_with_date(mini_app_url, item.get("date"))
    if app_detail_url:
        rows.append([{"text": "Открыть в Планировщике", "web_app": {"url": app_detail_url}}])
    rows.extend([
        [
            {"text": done_lbl, "callback_data": _safe_cb_ref("diary_done_", item)},
            {"text": "Сдвинуть +1 день", "callback_data": _safe_cb_ref("diary_nextday_", item)},
        ],
        [
            {"text": "Перенести", "callback_data": _safe_cb_ref("diary_move_", item)},
            {"text": "Напомнить за 30 мин", "callback_data": _safe_cb_ref("diary_remind30_", item)},
        ],
        [
            {"text": flip_lbl, "callback_data": _safe_cb_ref("diary_flip_", item)},
            {"text": "Удалить", "callback_data": _safe_cb_ref("diary_del_", item)},
        ],
        [
            {"text": "« К дню", "callback_data": f"diary_day_{item['date']}"},
            {"text": "« В Меню", "callback_data": "nav_main"},
        ],
    ])
    return "\n".join(lines), {"inline_keyboard": rows}


def get_diary_prompt_card(kind: str, date_str: str | None = None, mini_app_url: str | None = None) -> tuple[str, dict]:
    target_date = date_str or today_iso()
    title = "ДОБАВЛЕНИЕ ПЛАВАЮЩЕЙ ТРЕНИРОВКИ" if kind == "training" else "ДОБАВЛЕНИЕ ДЕЛА В ЕЖЕДНЕВНИК"
    examples = (
        "• <code>Персоналка с Давидом завтра в 11:30 на час</code>\n"
        "• <code>Спарринги в среду 19:00-20:30</code>\n"
        "• <code>ОФП в зале 3 декабря в 17:00</code>"
        if kind == "training"
        else "• <code>Стоматолог завтра в 14:00</code>\n"
             "• <code>Созвон по документам в пятницу 10:30 на 45 мин</code>\n"
             "• <code>Заехать на почту сегодня в 18:00</code>"
    )
    lines = [
        f"<b>{title}</b>",
        f"<i>Дата по умолчанию: {format_human_date(target_date)}</i>",
        "────────────────────────────────────────",
        "Отправьте текстовое сообщение или надиктуйте голосом:",
        "",
        examples,
    ]
    rows = []
    app_prompt_url = _mini_app_url_with_date(mini_app_url, target_date)
    if app_prompt_url:
        rows.append([{"text": "Открыть Планировщик (Mini App)", "web_app": {"url": app_prompt_url}}])
    rows.append([{"text": "« Назад к дню", "callback_data": f"diary_day_{target_date}"}])
    return "\n".join(lines), {"inline_keyboard": rows}
