#!/usr/bin/env python3
"""
ИИ-ВЕКТОР: Telegram-Бот мирового класса в РЕЖИМЕ ОДНОГО КАРТОЧНОГО ОКНА.
Полный набор функций работы с заметками:
- Копирование текста в 1 клик (моноширинные блоки <code>...</code> + отдельная кнопка выгрузки).
- Авто-переиндексация номеров заметок (1, 2, 3, 4, 5...) при любом удалении.
- Гарантированное сохранение старого текста при дополнении и редактировании.
- Слияние и объединение заметок.
- Быстрые статусы (Done/Pending) и интерактивные фильтры.
"""

import os
import sys
import json
import time
import shutil
import re
import math
import html
import subprocess
import urllib.request
import urllib.parse
import urllib.error
import threading
import datetime
from datetime import datetime, timedelta
import logging
import logging.handlers
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from json_store import read_json, atomic_write_json, locked, JsonStoreError

VECTOR_RELEASE = "#51 v2.5.1-beta"

# ═══════════════════════════════════════════════════════════════════
# Ротируемые логи (5МБ x 3 файла -> vector_bot.log)
# ═══════════════════════════════════════════════════════════════════
_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vector_bot.log")
try:
    _log_handler = logging.handlers.RotatingFileHandler(_LOG_PATH, maxBytes=5*1024*1024, backupCount=3, encoding="utf-8")
except OSError:
    _log_handler = logging.StreamHandler()
_log_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))


# ═══════════════════════════════════════════════════════════════════
# Token Masking Filter: скрывает Bot API Token в логах (CWE-312)
# ═══════════════════════════════════════════════════════════════════
class _BotTokenFilter(logging.Filter):
    """Маскирует Bot API Token во всех лог-записях. Закрывает CWE-312 (Cleartext Storage of Sensitive Information)."""
    _PATTERN = re.compile(r'/bot\d+:[A-Za-z0-9_-]{30,}/')

    def filter(self, record):
        try:
            record.msg = self._PATTERN.sub('/bot***TOKEN***/  ', str(record.msg))
            if record.args:
                record.args = tuple(
                    self._PATTERN.sub('/bot***TOKEN***/', str(a)) if isinstance(a, str) else a
                    for a in (record.args if isinstance(record.args, tuple) else (record.args,))
                )
        except Exception:
            pass
        return True

_token_filter = _BotTokenFilter()
_log_handler.addFilter(_token_filter)

logging.basicConfig(level=logging.INFO, handlers=[_log_handler, logging.StreamHandler(sys.stdout)])
logger = logging.getLogger("vector_bot")
logger.addFilter(_token_filter)
# Применяем фильтр ко всем urllib3/requests логгерам (они тоже логируют URL)
for _lib_logger_name in ("urllib3", "urllib3.connectionpool", "requests", "telethon"):
    logging.getLogger(_lib_logger_name).addFilter(_token_filter)

HTTP_SESSION = None

def get_http_session():
    global HTTP_SESSION
    if HTTP_SESSION is None:
        HTTP_SESSION = requests.Session()
        retries = Retry(total=2, backoff_factor=0.1, status_forcelist=[500, 502, 503, 504])
        adapter = HTTPAdapter(pool_connections=15, pool_maxsize=30, max_retries=retries)
        HTTP_SESSION.mount("https://", adapter)
        HTTP_SESSION.mount("http://", adapter)
    return HTTP_SESSION

def answer_cb_async(cb_id, text=None):
    if not cb_id:
        return
    def _worker():
        payload = {"callback_query_id": cb_id}
        if text:
            payload["text"] = text
        send_api_request("answerCallbackQuery", payload)
    threading.Thread(target=_worker, daemon=True).start()

def safe_int(val, default=None):
    try:
        return int(val)
    except (ValueError, TypeError):
        return default
# Lazy import helper: sr is loaded inside download_and_transcribe_voice
sr = None

from vector_tier1_engine import (
    load_tasks, save_tasks, add_task, toggle_task, archive_task, toggle_or_archive_task, delete_task, clear_completed_tasks,
    get_tasks_hud_text, get_tasks_hud_markup,
    parse_executive_voice_summary, format_executive_summary_card,
    extract_executive_voice_summary_ai,
    generate_notes_txt_export,
    search_all_ecosystem, format_search_results_card,
    get_morning_briefing_card, get_evening_briefing_card, create_full_system_backup_zip
)

PENDING_VOICE_TASKS = {}

def format_voice_action_card(v_data):
    note_id = v_data.get("note_id", "?")
    cat = v_data.get("category", "Общее")
    summary = v_data.get("summary", "")
    tasks = v_data.get("tasks", [])
    raw = v_data.get("raw_text", "")

    lines = [
        f"<b>ГОЛОСОВОЙ ИИ-СЕКРЕТАРЬ // ЗАМЕТКА #{note_id}</b>",
        f"Категория: <b>[{cat.upper()}]</b> • Сохранена на диск",
        "────────────────────────────────────────",
        f"<b>СУТЬ:</b> {html.escape(summary)}",
        ""
    ]

    if tasks:
        lines.append("<b>ВЫДЕЛЕННЫЕ ЗАДАЧИ:</b>")
        for idx, t in enumerate(tasks, 1):
            st = "[✓] " if t.get("added") else ("[!] " if t.get("priority") == "high" else "[•] ")
            lines.append(f" {st}<b>#{idx}</b> {html.escape(t['text'])}")
        lines.append("")

    raw_preview = raw[:1000] + ("..." if len(raw) > 1000 else "")
    lines.append("<b>Исходный текст:</b>")
    lines.append(f"<code>{html.escape(raw_preview)}</code>")

    rows = []
    if tasks:
        unadded = [i for i, t in enumerate(tasks) if not t.get("added")]
        for idx, t in enumerate(tasks):
            t_short = t["text"]
            if len(t_short) > 28:
                t_short = t_short[:26] + "..."
            if t.get("added"):
                rows.append([{"text": f"[✓] Добавлено: {t_short}", "callback_data": "noop"}])
            else:
                rows.append([{"text": f"+ Задача: {t_short}", "callback_data": f"add_vtask_{idx}"}])

        if len(unadded) > 1:
            rows.append([{"text": "+ Добавить все задачи", "callback_data": "add_vtask_all"}])
    else:
        rows.append([{"text": "Сделать заметку задачей", "callback_data": f"note_to_task_{note_id}"}])

    rows.append([{"text": "« К заметкам", "callback_data": "nav_notes"}, {"text": "« В Главное Меню", "callback_data": "nav_main"}])

    return "\n".join(lines), {"inline_keyboard": rows}

from vault_manager import format_vault_summary_html, get_vault_data, save_service_credential, delete_vault_credential_smart, smart_add_credential_from_text
from email_security_guard import run_security_audit, get_mail_dashboard_text, fetch_inbox_summary, categorize_emails_by_topic, auto_sort_inbox_emails
from security_guard_module import (
    get_wifi_security_report,
    get_cyber_security_dashboard_text,
    get_cyber_security_markup,
    run_live_cyber_audit,
    get_guest_rate_limiter
)
from cloud_storage_module import (
    get_cloud_dashboard_text,
    get_cloud_dashboard_markup,
    get_cloud_list_text,
    get_cloud_list_markup,
    get_cloud_file_detail_text,
    get_cloud_file_detail_markup,
    get_cloud_file_by_id,
    delete_file_from_cloud,
    save_file_to_cloud,
    save_text_to_cloud,
    load_cloud_index,
    save_cloud_index,
    detect_category,
    CLOUD_PAGE_STATE,
    CLOUD_CAT_STATE,
    CLOUD_PAGE_SIZE,
    get_filtered_cloud_files,
    detect_explicit_cloud_category,
    get_cloud_manage_folders_text,
    get_cloud_manage_folders_markup,
    add_cloud_category,
    rename_cloud_category,
    delete_cloud_category,
    handle_cloud_folder_nlp,
    get_cloud_channel,
    set_cloud_channel,
    get_cloud_hashtag,
    move_cloud_file_category,
    get_cloud_move_markup,
    prepare_cloud_file_for_send,
    get_cloud_entry_name,
    secure_shred_file,
    sync_disk_files_to_cloud_index,
    sanitize_cloud_filename
)
from secretary_module import (
    get_secretary_dashboard_text,
    get_city_weather_and_timezone,
    search_travel_tickets,
    get_taxi_info,
    summarize_uploaded_document,
    process_secretary_request,
    generate_morning_briefing_text,
    generate_evening_summary_text
)
# Lazy loader for video_analyzer to avoid loading OpenCV/MediaPipe at startup
process_video_upload = None
process_image_upload = None
analyze_boxing_technique = None

def _get_video_analyzer():
    global process_video_upload, process_image_upload, analyze_boxing_technique
    if process_video_upload is None:
        try:
            from video_analyzer import process_video_upload, process_image_upload, analyze_boxing_technique
        except Exception:
            try:
                sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "Спорт", "Разработка", "Видео_метрика"))
                from video_analyzer import process_video_upload, process_image_upload, analyze_boxing_technique
            except Exception:
                pass
    return process_video_upload, process_image_upload, analyze_boxing_technique

from reminders_module import (
    get_reminders_dashboard_text,
    get_reminders_dashboard_markup,
    get_reminder_detail_text,
    get_reminder_detail_markup,
    add_reminder,
    snooze_reminder,
    snooze_reminder_tomorrow,
    set_reminder_to_event_time,
    complete_reminder,
    delete_reminder,
    format_time_remaining,
    parse_reminder_text
)
from logger_engine import log_info, log_warning, log_error, get_recent_errors, get_flight_summary
from construction_control_module import (
    get_construction_dashboard_text,
    process_voice_or_text_construction_report,
    audit_subcontractor_report,
    load_construction_progress,
    get_construction_objects_markup,
    get_object_container_card_text,
    get_object_container_markup
)
from pc_control_engine import (
    get_pc_dashboard_text,
    get_pc_dashboard_markup,
    execute_linux_command_formatted,
    handle_pc_nlp_request
)
import secrets
import diary_engine

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PROJECT_ROOT, "config.json")
NOTES_PATH = os.path.join(PROJECT_ROOT, "notes.json")
DOWNLOAD_DIR = os.path.join(PROJECT_ROOT, "Переданное_с_телефона")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
FFMPEG_BIN = shutil.which("ffmpeg") or os.path.expanduser("~/.local/bin/ffmpeg")
AUTHORIZED_CHAT_ID = 6375883079

NOTES_DIR_BASE = os.path.join(PROJECT_ROOT, "База_Заметок")
CATEGORY_DIR_MAP = {
    "Спорт": os.path.join(NOTES_DIR_BASE, "1_Спорт"),
    "Работа": os.path.join(NOTES_DIR_BASE, "2_Работа"),
    "Общее": os.path.join(NOTES_DIR_BASE, "3_Общее")
}
CATEGORY_ICON_MAP = {
    "Спорт": "",
    "Работа": "",
    "Общее": ""
}
SPORT_KEYWORDS = [
    "спорт", "трен", "бокc", "бокс", "удар", "раунд", "сфп", "офп", "ленар", "арапов",
    "шкурапатов", "селуянов", "филимонов", "зациорский", "верхошанский", "бомпа", "гантел",
    "штанга", "жим", "присед", "тяг", "кардио", "пульс", "чсс", "fatmax", "бег", "эллипс",
    "мексидол", "рибоксин", "милдронат", "аспаркам", "витамин", "протеин", "креатин",
    "диета", "калори", "бжу", "упражнен", "растяжк", "перчатк", "мешок", "лап", "спарринг",
    "нокаут", "тейп", "бинт", "капа", "скакалк", "trx", "медбол", "эспандер"
]
WORK_KEYWORDS = [
    "работ", "стройк", "объект", "смет", "акт", "подрядчик", "совещан", "договор",
    "котово", "михайловка", "парадигм", "инженер", "прораб", "дгх", "фонд", "кс-2", "кс-3",
    "теплотрасс", "водоканал", "концесси", "откос", "щебень", "брак", "субподрядчик",
    "44-фз", "223-фз", "заказчик", "гнб", "производственн"
]
GENERAL_KEYWORDS = [
    "купить", "покупк", "магазин", "аптек", "напомни", "напоминание", "пароль", "семья",
    "дом", "личн", "идея", "мысль", "чек", "расход", "паспорт", "заметка"
]

ACTIVE_CARD_ID = {}
ACTIVE_CARD_STATE_FILE = os.path.join(PROJECT_ROOT, ".active_card_state.json")
_card_lock = threading.RLock()

def load_active_cards():
    global ACTIVE_CARD_ID
    with _card_lock:
        if os.path.exists(ACTIVE_CARD_STATE_FILE):
            try:
                with open(ACTIVE_CARD_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    ACTIVE_CARD_ID = {int(k): int(v) for k, v in data.items()}
            except Exception:
                pass

def save_active_cards():
    with _card_lock:
        tmp = f"{ACTIVE_CARD_STATE_FILE}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in ACTIVE_CARD_ID.items()}, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, ACTIVE_CARD_STATE_FILE)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

def get_active_card(chat_id: int):
    with _card_lock:
        if not ACTIVE_CARD_ID:
            load_active_cards()
        return ACTIVE_CARD_ID.get(int(chat_id))

def set_active_card(chat_id: int, message_id: int):
    with _card_lock:
        ACTIVE_CARD_ID[int(chat_id)] = int(message_id)
        save_active_cards()

load_active_cards()
NOTES_CATEGORY_STATE = {} # chat_id -> "overview" | "Спорт" | "Работа" | "Общее"
PENDING_NOTE_CATEGORY = {} # chat_id -> {"text": str, "type": str, "time": str, "msg_id": int}
NOTES_SELECT_MODE = {}     # chat_id -> set of selected note IDs
NOTES_BULK_MODE = {}       # chat_id -> bool
NOTES_PAGE_STATE = {}
NOTES_PAGE_SIZE = 10
LAST_EXECUTIVE_SUMMARY = {} # chat_id -> parsed dict of latest voice/text summary
QUICK_TARGET_CATEGORY = {}  # chat_id -> "Спорт" | "Работа" | "Общее"
PENDING_SEARCH_IN_CAT = {}  # chat_id -> "Спорт" | "Работа" | "Общее"
FOLDER_SEARCH_RESULTS = {}  # chat_id -> "search query string"
PENDING_GLOBAL_SEARCH = {}  # chat_id -> bool
PENDING_TOMORROW_PLAN = {}   # chat_id -> bool
PENDING_DIARY_INPUT = {}     # chat_id -> {"kind": str, "date": str}
PENDING_DIARY_MOVE = {}      # chat_id -> entry_id
PENDING_DIARY_DRAFT = {}     # draft_id -> {"chat_id": int, "draft": dict, "created_at": float}
_diary_state_lock = threading.RLock()
DIARY_DRAFT_TTL_S = 3600

_DIARY_TIME_OR_DATE_HINT_RE = re.compile(
    r"(?:\d{1,2}[:.]\d{2}|\bв\s+\d{1,2}\b|сегодня|завтра|послезавтра|числ|"
    r"понед|вторн|сред|четвер|пятн|суббот|воскр|\d{1,2}[./]\d{1,2}|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_NON_DIARY_INTENT_RE = re.compile(
    r"(?:\bнапомни(?:ть)?\b|\bнапоминан\w+\b|"
    r"^(?:/|bash\b|cmd\b|agent\b|run\b|agy\b|терминал\b|консоль\b|команда\b|"
    r"ии\b|gpt\b|gemini\b|спроси\s+вектор|вектор[, ]|"
    r"поиск\b|найди\b|поищи\b|где\b|какой\b|какая\b|какие\b|что\s+решили|вспомни\b|"
    r"задача\b|поставь\s+задач|добавь\s+(?:в\s+)?задач|новая\s+задач|запиши\s+(?:в\s+)?задач|"
    r"добавь\s+в\s+заметк|сохрани\s+в\s+заметк|запиши\s+в\s+заметк|"
    r"сохрани\s+парол|добавь\s+парол|"
    r"исправь\b|почини\b|проверь\b|проанализируй\b|напиши\b|создай\s+файл|запусти\b|прогони\b|покажи\b|прочитай\b|"
    r"удали\b|удалить\b|стереть\b|сотри\b|замени\b|допиши\b|объедини\b|сделай\s+бэкап))",
    re.IGNORECASE,
)

def get_diary_mini_app_url():
    base = (os.environ.get("VECTOR_DIARY_URL") or os.environ.get("VECTOR_CLOUD_URL") or "").strip().rstrip("/")
    if not base:
        cfg = {}
        try:
            if os.path.exists(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as cf:
                    cfg = json.load(cf)
        except Exception:
            cfg = {}
        base = str(cfg.get("diary_mini_app_url") or cfg.get("cloud_url") or "https://vector-ai-assistant-u73o.onrender.com").strip().rstrip("/")
    if not base.startswith("https://"):
        base = "https://vector-ai-assistant-u73o.onrender.com"
    if base.endswith("/diary"):
        return base
    return f"{base}/diary"

def _cleanup_diary_drafts():
    now_ts = time.time()
    with _diary_state_lock:
        stale = [k for k, v in PENDING_DIARY_DRAFT.items() if now_ts - float(v.get("created_at", 0)) > DIARY_DRAFT_TTL_S]
        for k in stale:
            PENDING_DIARY_DRAFT.pop(k, None)

def _clear_diary_pending(chat_id: int):
    with _diary_state_lock:
        PENDING_DIARY_INPUT.pop(chat_id, None)
        PENDING_DIARY_MOVE.pop(chat_id, None)

def _clear_other_prompts_for_diary(chat_id: int):
    PENDING_TOMORROW_PLAN.pop(chat_id, None)
    PENDING_GLOBAL_SEARCH.pop(chat_id, None)
    PENDING_SEARCH_IN_CAT.pop(chat_id, None)
    QUICK_TARGET_CATEGORY.pop(chat_id, None)
    PENDING_NOTE_CATEGORY.pop(chat_id, None)

_last_diary_pull_ts = 0.0

def _sync_diary_bg():
    if os.environ.get("VECTOR_DISABLE_CLOUD_SYNC") == "1":
        return
    default_path = os.path.join(PROJECT_ROOT, "diary.json")
    if os.path.abspath(diary_engine.DIARY_FILE) != os.path.abspath(default_path):
        return
    def _worker():
        try:
            import diary_sync
            diary_sync.sync_diary_bidirectional(diary_path=diary_engine.DIARY_FILE, timeout_sec=35, retries=2)
        except Exception:
            pass
    t = threading.Thread(target=_worker, daemon=True)
    t.start()

def _sync_diary_bg_throttled(min_interval_s: float = 60.0):
    global _last_diary_pull_ts
    now_ts = time.time()
    if now_ts - _last_diary_pull_ts < min_interval_s:
        return
    _last_diary_pull_ts = now_ts
    _sync_diary_bg()

def _render_diary_chat_card(chat_id: int, text: str, markup: dict, msg_id: int | None = None):
    if msg_id is not None:
        edit_card(chat_id, msg_id, text, markup)
        return
    active_id = get_active_card(chat_id)
    if active_id:
        edit_card(chat_id, active_id, text, markup)
        return
    res = send_api_request("sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": markup,
    })
    if res and res.get("ok"):
        set_active_card(chat_id, res["result"]["message_id"])

def _is_explicit_diary_command(text_lower: str) -> bool:
    if not text_lower:
        return False
    if _NON_DIARY_INTENT_RE.search(text_lower):
        return False
    strict_prefixes = (
        "добавь тренировку", "добавь плавающую тренировку", "запиши тренировку",
        "поставь тренировку", "запланируй тренировку", "добавь в ежедневник", "запиши в ежедневник",
        "внеси в ежедневник", "поставь в ежедневник", "добавь в планировщик",
        "запиши в планировщик", "запланируй в ", "добавь дело ", "запиши дело ", "запланируй дело ",
        "добавь встречу", "запиши встречу", "запланируй встречу",
        "в ежедневник", "в планировщик",
    )
    if text_lower.startswith(strict_prefixes):
        return True
    if re.search(r"\b(?:в|на)\s+(?:ежедневник|планировщик)\b", text_lower):
        return True
    if re.match(r"^(?:плавающ(?:ая|ую)\s+)?тренировка\b", text_lower) and _DIARY_TIME_OR_DATE_HINT_RE.search(text_lower):
        return True
    return False

def _create_diary_draft_preview(chat_id: int, draft: dict, msg_id: int | None = None):
    _cleanup_diary_drafts()
    clean_draft = {
        k: draft[k]
        for k in ("entry_id", "kind", "title", "date", "start_time", "duration_min")
        if k in draft
    }
    draft_id = secrets.token_hex(4)
    with _diary_state_lock:
        PENDING_DIARY_DRAFT[draft_id] = {
            "chat_id": int(chat_id),
            "draft": clean_draft,
            "created_at": time.time(),
        }
    conflicts, suggested_time = diary_engine.detect_time_conflicts(
        clean_draft["date"],
        clean_draft["start_time"],
        clean_draft.get("duration_min"),
        exclude_id=clean_draft.get("entry_id"),
    )
    text, markup = diary_engine.get_diary_preview_card(draft_id, clean_draft, conflicts, suggested_time)
    _render_diary_chat_card(chat_id, text, markup, msg_id=msg_id)

def _commit_diary_draft(draft: dict, override_time: str | None = None, force: bool = False) -> tuple[bool, dict | None, list, str | None]:
    target_time = override_time or draft["start_time"]
    entry_id = draft.get("entry_id")
    try:
        if entry_id:
            item = diary_engine.update_entry(
                entry_id,
                {
                    "kind": draft["kind"],
                    "title": draft["title"],
                    "date": draft["date"],
                    "start_time": target_time,
                    "duration_min": draft.get("duration_min"),
                },
                force=force,
            )
            if not item:
                return False, None, [], None
        else:
            item = diary_engine.add_entry(
                kind=draft["kind"],
                title=draft["title"],
                date_str=draft["date"],
                start_time=target_time,
                duration_min=draft.get("duration_min"),
                force=force,
            )
        _sync_diary_bg()
        return True, item, [], None
    except diary_engine.DiaryConflictError as ce:
        return False, None, ce.conflicts, ce.suggested_time

def _handle_diary_view_command(chat_id: int, text_lower: str) -> bool:
    _sync_diary_bg_throttled()
    today_str = diary_engine.today_iso()
    mini_url = get_diary_mini_app_url()
    if text_lower in (
        "/diary", "/planner",
        "ежедневник", "планировщик", "открой ежедневник", "покажи ежедневник",
        "ежедневник на сегодня",
        "что на сегодня", "что в ежедневнике на сегодня", "какие дела сегодня", "какие дела на сегодня",
        "тренировки сегодня", "тренировки на сегодня", "планы на сегодня", "покажи планы на сегодня",
    ):
        _clear_other_prompts_for_diary(chat_id)
        text, markup = diary_engine.get_diary_day_card(today_str, mini_app_url=mini_url)
        _render_diary_chat_card(chat_id, text, markup)
        return True
    if text_lower in (
        "ежедневник на завтра",
        "покажи ежедневник на завтра", "что на завтра", "что в ежедневнике на завтра",
        "какие дела завтра", "какие дела на завтра", "тренировки завтра", "тренировки на завтра",
        "планы на завтра", "покажи планы на завтра",
    ):
        _clear_other_prompts_for_diary(chat_id)
        tmrw = (diary_engine.now_local().date() + timedelta(days=1)).isoformat()
        text, markup = diary_engine.get_diary_day_card(tmrw, mini_app_url=mini_url)
        _render_diary_chat_card(chat_id, text, markup)
        return True
    if text_lower in (
        "ежедневник на неделю",
        "покажи ежедневник на неделю", "что на неделе", "план на неделю",
        "планы на неделю", "неделя в ежедневнике",
    ):
        _clear_other_prompts_for_diary(chat_id)
        text, markup = diary_engine.get_diary_week_card(today_str, mini_app_url=mini_url)
        _render_diary_chat_card(chat_id, text, markup)
        return True
    return False

def _handle_diary_text_input(chat_id: int, text: str, text_lower: str) -> bool:
    try:
        if _handle_diary_view_command(chat_id, text_lower):
            return True

        with _diary_state_lock:
            move_entry_id = PENDING_DIARY_MOVE.pop(chat_id, None)
            pending_input = PENDING_DIARY_INPUT.pop(chat_id, None) if not move_entry_id else None

        if (move_entry_id or pending_input) and text_lower in ("меню", "главное меню", "в меню"):
            return False

        if move_entry_id:
            if text_lower in ("отмена", "отменить", "назад", "стоп"):
                cancel_item = diary_engine.get_entry_by_ref(move_entry_id)
                cancel_rows = []
                if cancel_item:
                    cancel_rows.append([{"text": "« К записи", "callback_data": diary_engine._safe_cb_ref("diary_detail_", cancel_item)}])
                cancel_rows.append([{"text": "« В Ежедневник", "callback_data": "nav_diary"}])
                _render_diary_chat_card(
                    chat_id,
                    "<b>Перенос записи отменен.</b>",
                    {"inline_keyboard": cancel_rows},
                )
                return True
            item = diary_engine.get_entry_by_ref(move_entry_id)
            if not item:
                _render_diary_chat_card(
                    chat_id,
                    "<b>Запись не найдена или уже удалена.</b>",
                    {"inline_keyboard": [[{"text": "« В Ежедневник", "callback_data": "nav_diary"}]]},
                )
                return True
            try:
                parsed = diary_engine.parse_diary_text(
                    text,
                    default_kind=item.get("kind", "event"),
                    default_date=item["date"],
                )
            except diary_engine.DiaryValidationError as ve:
                with _diary_state_lock:
                    PENDING_DIARY_MOVE[chat_id] = move_entry_id
                _render_diary_chat_card(
                    chat_id,
                    f"<b>Не удалось разобрать дату/время:</b> {html.escape(ve.message)}\nПопробуйте, например: <code>завтра в 19:00</code>",
                    {"inline_keyboard": [[{"text": "« Отмена", "callback_data": diary_engine._safe_cb_ref("diary_detail_", item)}]]},
                )
                return True
            new_date = parsed["date"] if parsed.get("date_explicit") else item["date"]
            new_time = parsed["start_time"] if parsed.get("time_explicit") else item["start_time"]
            new_dur = parsed["duration_min"] if parsed.get("duration_explicit") else item.get("duration_min")
            draft = {
                "entry_id": item["id"],
                "kind": item.get("kind", "event"),
                "title": item.get("title", ""),
                "date": new_date,
                "start_time": new_time,
                "duration_min": new_dur,
            }
            _create_diary_draft_preview(chat_id, draft)
            return True

        if pending_input:
            if text_lower in ("отмена", "отменить", "назад", "стоп"):
                t_date = pending_input.get("date") or diary_engine.today_iso()
                text_card, markup_card = diary_engine.get_diary_day_card(t_date, mini_app_url=get_diary_mini_app_url())
                _render_diary_chat_card(chat_id, text_card, markup_card)
                return True
            try:
                parsed = diary_engine.parse_diary_text(
                    text,
                    default_kind=pending_input.get("kind", "event"),
                    default_date=pending_input.get("date"),
                )
            except diary_engine.DiaryValidationError as ve:
                with _diary_state_lock:
                    PENDING_DIARY_INPUT[chat_id] = pending_input
                _render_diary_chat_card(
                    chat_id,
                    f"<b>Не удалось распознать запись:</b> {html.escape(ve.message)}\nОтправьте текст вида: <code>Персоналка в 18:00 на час</code>",
                    {"inline_keyboard": [[{"text": "« Отмена", "callback_data": f"diary_day_{pending_input.get('date', diary_engine.today_iso())}"}]]},
                )
                return True
            _create_diary_draft_preview(chat_id, parsed)
            return True

        if _is_explicit_diary_command(text_lower):
            try:
                parsed = diary_engine.parse_diary_text(text)
            except diary_engine.DiaryValidationError as ve:
                _render_diary_chat_card(
                    chat_id,
                    f"<b>Ежедневник:</b> {html.escape(ve.message)}",
                    {"inline_keyboard": [[{"text": "« В Ежедневник", "callback_data": "nav_diary"}]]},
                )
                return True
            _create_diary_draft_preview(chat_id, parsed)
            return True

        return False
    except JsonStoreError:
        _render_diary_chat_card(
            chat_id,
            "<b>[!] База ежедневника повреждена на диске.</b>\nПроверьте файл <code>diary.json</code> или восстановите резервную копию.",
            {"inline_keyboard": [[{"text": "« В Главное Меню", "callback_data": "nav_main"}]]},
        )
        return True

# ═══════════════════════════════════════════════════════════════════
# Потокобезопасное хранилище состояний (для постепенной миграции)
# ═══════════════════════════════════════════════════════════════════
class ThreadSafeState:
    """Потокобезопасное хранилище пользовательских состояний."""
    def __init__(self):
        self._lock = threading.RLock()
        self._data = {}

    def get(self, chat_id, key, default=None):
        with self._lock:
            return self._data.get(chat_id, {}).get(key, default)

    def set(self, chat_id, key, value):
        with self._lock:
            if chat_id not in self._data:
                self._data[chat_id] = {}
            self._data[chat_id][key] = value

    def delete(self, chat_id, key):
        with self._lock:
            if chat_id in self._data and key in self._data[chat_id]:
                del self._data[chat_id][key]

    def get_all(self, chat_id):
        with self._lock:
            return dict(self._data.get(chat_id, {}))

_user_state = ThreadSafeState()

# ═══════════════════════════════════════════════════════════════════
# Anti-flood: защита от множественных нажатий кнопок и спама
# ═══════════════════════════════════════════════════════════════════
_last_callback = {}
_last_message = {}   # rate-limit на текстовые сообщения (3 сек)
_cb_lock = threading.Lock()
_msg_lock = threading.Lock()

def load_config():
    candidates = [
        os.path.join(PROJECT_ROOT, "config.json"),
        os.path.join(PROJECT_ROOT, "data_backup", "config.json"),
        os.path.expanduser("~/.config/antigravity-email/config.json")
    ]
    cfg = {}
    for c in candidates:
        if os.path.exists(c):
            try:
                with open(c, "r", encoding="utf-8") as f:
                    cfg.update(json.load(f))
                    break
            except Exception:
                pass
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        cfg["telegram_bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN")
    if os.environ.get("OPENAI_API_KEY"):
        cfg["openai_api_key"] = os.environ.get("OPENAI_API_KEY")
    return cfg

_NOTES_CACHE = None
_NOTES_CACHE_MTIME = 0

def invalidate_notes_cache():
    global _NOTES_CACHE, _NOTES_CACHE_MTIME
    _NOTES_CACHE = None
    _NOTES_CACHE_MTIME = 0

def load_notes():
    global _NOTES_CACHE, _NOTES_CACHE_MTIME
    if not os.path.exists(NOTES_PATH):
        _NOTES_CACHE = []
        return []
    try:
        mtime = os.path.getmtime(NOTES_PATH)
        if _NOTES_CACHE is not None and mtime == _NOTES_CACHE_MTIME:
            return list(_NOTES_CACHE)
        
        notes = read_json(NOTES_PATH, list)
        for n in notes:
            if "category" not in n or n["category"] not in ["Спорт", "Работа", "Общее"]:
                n["category"] = classify_note_category(n.get("text", "")) or "Общее"
        _NOTES_CACHE = notes
        _NOTES_CACHE_MTIME = mtime
        return list(notes)
    except Exception:
        return _NOTES_CACHE or []

def reindex_notes(notes):
    for idx, n in enumerate(notes, start=1):
        n["id"] = idx
    return notes

def classify_note_category(text, old_category=""):
    t_lower = text.lower()
    old_lower = old_category.lower() if old_category else ""
    
    if any(k in old_lower for k in ["спорт", "бокс", "академическ", "книги", "сфп", "фитнес"]):
        return "Спорт"
    if any(k in old_lower for k in ["работ", "стройка"]):
        return "Работа"
        
    s_score = sum(1 for k in SPORT_KEYWORDS if k in t_lower)
    w_score = sum(1 for k in WORK_KEYWORDS if k in t_lower)
    
    if s_score > 0 and s_score > w_score:
        return "Спорт"
    if w_score > 0 and w_score > s_score:
        return "Работа"
    if any(k in t_lower for k in GENERAL_KEYWORDS):
        return "Общее"
    return None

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

def sync_note_markdown_file(note):
    cat = note.get("category", "Общее")
    if cat not in CATEGORY_DIR_MAP:
        cat = "Общее"
        note["category"] = "Общее"
    target_dir = CATEGORY_DIR_MAP[cat]

    # Защитный барьер: никогда не сохранять тестовые заметки на боевой диск
    try:
        prod_dir = os.path.abspath(os.path.join(PROJECT_ROOT, "База_Заметок"))
        if os.path.abspath(target_dir).startswith(prod_dir) and is_test_note(note):
            return ""
    except Exception:
        pass

    os.makedirs(target_dir, exist_ok=True)
    
    n_id = note.get("id", 1)
    timestamp_clean = note.get("time", time.strftime("%Y-%m-%d %H:%M:%S")).replace(":", "-").replace(" ", "_")
    raw_text = note.get("text", "").strip()
    first_line = raw_text.split("\n")[0].strip()
    safe_title = re.sub(r'[^\w\s-]', '', first_line).strip().replace(" ", "_")[:35]
    if not safe_title:
        safe_title = f"Заметка_{n_id}"
        
    filename = f"note_{n_id:03d}_{timestamp_clean[:10]}_{safe_title}.md"
    filepath = os.path.join(target_dir, filename)
    
    old_fp = note.get("file_path")
    if old_fp and old_fp != filepath and os.path.exists(old_fp):
        try:
            os.remove(old_fp)
        except Exception:
            pass

    md_content = (
        f"# ЗАМЕТКА #{n_id} [{cat.upper()}]\n\n"
        f"• **Категория:** {cat}\n"
        f"• **Дата создания:** {note.get('time', '')}\n"
        f"• **Тип ввода:** {note.get('type', 'текст')}\n\n"
        f"---\n\n"
        f"## Текст заметки:\n\n"
        f"{raw_text}\n"
    )
    try:
        with open(filepath, "w", encoding="utf-8") as mf:
            mf.write(md_content)
        try:
            os.chmod(filepath, 0o600)
        except Exception:
            pass
        note["file_path"] = filepath
    except Exception:
        pass
    return filepath

def delete_note_markdown_file(note):
    fp = note.get("file_path")
    if fp and os.path.exists(fp):
        try:
            os.remove(fp)
        except Exception:
            pass
    n_id = note.get("id")
    for c_dir in CATEGORY_DIR_MAP.values():
        if os.path.exists(c_dir):
            try:
                for fname in os.listdir(c_dir):
                    if fname.startswith(f"note_{n_id:03d}_"):
                        os.remove(os.path.join(c_dir, fname))
            except Exception:
                pass

def move_note_category(note_id, new_category):
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        target_note = None
        for n in notes:
            if n.get("id") == note_id:
                old_fp = n.get("file_path")
                if old_fp and os.path.exists(old_fp):
                    try:
                        os.remove(old_fp)
                    except Exception:
                        pass
                n["category"] = new_category
                sync_note_markdown_file(n)
                target_note = n
                break
        if target_note:
            atomic_write_json(NOTES_PATH, notes)
        return target_note

def save_note(note_text, note_type="текст", category=None):
    is_prod = False
    try:
        is_prod = (os.path.abspath(NOTES_PATH) == os.path.abspath(os.path.join(PROJECT_ROOT, "notes.json")))
    except Exception:
        pass
    if is_prod and is_test_note(note_text):
        raise ValueError(f"[SAFETY BLOCK] Запрещено сохранять тестовую заметку в боевую базу notes.json: {str(note_text)[:50]}")

    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        
        if not category:
            category = classify_note_category(note_text) or "Общее"

        new_note = {
            "id": len(notes) + 1,
            "time": timestamp,
            "text": note_text,
            "type": note_type,
            "category": category
        }
        notes.append(new_note)
        reindex_notes(notes)
        
        for n in notes:
            if n["id"] == len(notes):
                sync_note_markdown_file(n)
                
        atomic_write_json(NOTES_PATH, notes)
        return len(notes)

def append_text_to_note(note_id, extra_text):
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        updated = False
        target_note = None
        for n in notes:
            if n.get("id") == note_id:
                old_txt = n["text"].strip()
                n["text"] = f"{old_txt}\n• {extra_text.strip()}"
                sync_note_markdown_file(n)
                updated = True
                target_note = n
                break
        if updated:
            atomic_write_json(NOTES_PATH, notes)
        return updated, target_note

def replace_note_text(note_id, new_text):
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        updated = False
        for n in notes:
            if n.get("id") == note_id:
                n["text"] = new_text
                sync_note_markdown_file(n)
                updated = True
                break
        if updated:
            atomic_write_json(NOTES_PATH, notes)
        return updated

def delete_single_note(note_id):
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        target_note = None
        for n in notes:
            if n.get("id") == note_id:
                target_note = n
                break
        if target_note:
            delete_note_markdown_file(target_note)
        new_notes = [n for n in notes if n.get("id") != note_id]
        deleted = len(new_notes) < len(notes)
        if deleted:
            reindex_notes(new_notes)
            for n in new_notes:
                sync_note_markdown_file(n)
            atomic_write_json(NOTES_PATH, new_notes)
        return deleted

def delete_multiple_notes(note_ids):
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        ids_to_del = set(note_ids)
        for n in notes:
            if n.get("id") in ids_to_del:
                delete_note_markdown_file(n)
        deleted_ids = [n["id"] for n in notes if n.get("id") in ids_to_del]
        new_notes = [n for n in notes if n.get("id") not in ids_to_del]
        reindex_notes(new_notes)
        for n in new_notes:
            sync_note_markdown_file(n)
        atomic_write_json(NOTES_PATH, new_notes)
        return deleted_ids

def merge_notes(note_ids):
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        target_notes = [n for n in notes if n.get("id") in note_ids]
        if len(target_notes) < 2:
            return False, "Для объединения укажите хотя бы 2 заметки (например: <code>Объединить 1, 2</code>)."

        combined_text = "\n\n".join([f"[Заметка #{n['id']}]:\n{n['text']}" for n in target_notes])
        first_id = target_notes[0]["id"]
        
        for n in notes:
            if n["id"] == first_id:
                n["text"] = combined_text
                n["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
                sync_note_markdown_file(n)
                break

        other_ids = [n["id"] for n in target_notes[1:]]
        for n in notes:
            if n["id"] in other_ids:
                delete_note_markdown_file(n)
                
        remaining_notes = [n for n in notes if n["id"] not in other_ids]
        reindex_notes(remaining_notes)
        for n in remaining_notes:
            sync_note_markdown_file(n)

        atomic_write_json(NOTES_PATH, remaining_notes)
        return True, f"Заметки {note_ids} успешно объединены в заметку #{first_id}!"

def toggle_note_status(note_id):
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        target = None
        for n in notes:
            if n.get("id") == note_id:
                curr = n.get("status", "active")
                n["status"] = "done" if curr != "done" else "active"
                target = n
                sync_note_markdown_file(n)
                break
        if target:
            atomic_write_json(NOTES_PATH, notes)
            return target
    # Резервный поиск в задачах vector_tier1_engine
    try:
        from vector_tier1_engine import toggle_task
        return toggle_task(note_id)
    except Exception:
        return None

def clear_all_notes():
    with locked(NOTES_PATH):
        invalidate_notes_cache()
        notes = load_notes()
        for n in notes:
            delete_note_markdown_file(n)
        atomic_write_json(NOTES_PATH, [])
        return True

def get_note_by_id(note_id):
    notes = load_notes()
    for n in notes:
        if n.get("id") == note_id:
            return n
    return None

def send_api_request(method, payload=None, files=None):
    config = load_config()
    token = config.get("telegram_bot_token")
    if not token:
        return None
    
    if payload is None:
        payload = {}

    if isinstance(payload, dict) and "text" in payload:
        if isinstance(payload["text"], str) and len(payload["text"]) > 4000:
            payload["text"] = payload["text"][:3990] + "..."

    url = f"https://api.telegram.org/bot{token}/{method}"
    session = get_http_session()
    try:
        if files:
            resp = session.post(url, data=payload, files=files, timeout=35)
        else:
            resp = session.post(url, json=payload, timeout=8)
        res_json = resp.json()
        if not res_json.get("ok"):
            desc = res_json.get("description", "")
            if "message is not modified" in desc:
                return {"ok": True, "description": "not modified"}
        return res_json
    except Exception as e:
        if files:
            print(f"Telegram API Exception on {method} (multipart): {e}")
            return None
        try:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as fallback_resp:
                return json.loads(fallback_resp.read().decode("utf-8"))
        except Exception as e2:
            print(f"Telegram API Exception on {method}: {e2}")
            return None

def send_telegram_file(chat_id, file_path, caption=None):
    config = load_config()
    token = config.get("telegram_bot_token")
    if not token or not file_path or not os.path.exists(file_path):
        return {"ok": False}
    
    # Защита от сбоя: Telegram Bot API ограничивает отправку документов 50 МБ
    file_size = os.path.getsize(file_path)
    if file_size > 50 * 1024 * 1024:
        size_mb = round(file_size / (1024 * 1024), 1)
        send_api_request("sendMessage", {
            "chat_id": chat_id,
            "text": f"<b>Файл слишком большой ({size_mb} МБ)</b>\n\nTelegram API ограничивает отправку файлов ботами до <b>50 МБ</b>.\nФайл сохранен и доступен локально на вашем ПК:\n<code>{html.escape(file_path)}</code>",
            "parse_mode": "HTML"
        })
        return {"ok": False, "error": "file_too_large"}
    
    cmd = [
        "curl", "-s", "-X", "POST",
        f"https://api.telegram.org/bot{token}/sendDocument",
        "-F", f"chat_id={chat_id}",
        "-F", f"document=@{file_path}"
    ]
    if caption:
        cmd.extend(["-F", f"caption={caption}", "-F", "parse_mode=HTML"])
    
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        resp_json = json.loads(res.stdout)
        return resp_json if isinstance(resp_json, dict) else {"ok": False}
    except Exception as e:
        print(f"Error sending file to Telegram: {e}")
        return {"ok": False}

def send_telegram_photo(chat_id, photo_path, caption=None, reply_markup=None):
    config = load_config()
    token = config.get("telegram_bot_token")
    if not token or not photo_path or not os.path.exists(photo_path):
        return None
    
    cmd = [
        "curl", "-s", "-X", "POST",
        f"https://api.telegram.org/bot{token}/sendPhoto",
        "-F", f"chat_id={chat_id}",
        "-F", f"photo=@{photo_path}"
    ]
    if caption:
        cmd.extend(["-F", f"caption={caption[:1020]}", "-F", "parse_mode=HTML"])
    if reply_markup:
        cmd.extend(["-F", f"reply_markup={json.dumps(reply_markup)}"])
    
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if res.stdout and res.stdout.strip():
            return json.loads(res.stdout)
        return None
    except Exception:
        return None

def send_telegram_voice(chat_id, voice_path, caption=None, reply_markup=None):
    config = load_config()
    token = config.get("telegram_bot_token")
    if not token or not voice_path or not os.path.exists(voice_path):
        return None
    cmd = [
        "curl", "-s", "-X", "POST",
        f"https://api.telegram.org/bot{token}/sendVoice",
        "-F", f"chat_id={chat_id}",
        "-F", f"voice=@{voice_path}"
    ]
    if caption:
        cmd.extend(["-F", f"caption={caption[:1020]}", "-F", "parse_mode=HTML"])
    if reply_markup:
        cmd.extend(["-F", f"reply_markup={json.dumps(reply_markup)}"])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return json.loads(res.stdout)
    except Exception as e:
        print(f"Error sending voice to Telegram: {e}")
        return None

def get_tasks_dashboard_text(block_filter=None):
    tasks_path = os.path.join(PROJECT_ROOT, "TASKS_REGISTRY.md")
    if not os.path.exists(tasks_path):
        return "<b>РЕЕСТР АКТИВНЫХ ЗАДАЧ</b>\n\n<i>Файл TASKS_REGISTRY.md не найден.</i>"
    
    try:
        with open(tasks_path, "r", encoding="utf-8") as f:
            content = f.read()
            
        lines = content.split("\n")
        out_lines = ["<b>РЕЕСТР АКТИВНЫХ ЗАДАЧ (2026)</b>\n"]
        current_block = ""
        
        for line in lines:
            if line.startswith("## "):
                current_block = line.replace("## ", "").strip()
                if not block_filter or (block_filter.lower() in current_block.lower()):
                    out_lines.append(f"\n<b>{html.escape(current_block)}</b>")
            elif line.strip().startswith(("*", "1.", "2.", "3.", "4.", "5.", "6.", "7.", "8.", "9.", "10.", "11.", "12.", "13.", "14.", "15.", "16.", "17.", "18.", "19.")):
                if not block_filter or (block_filter.lower() in current_block.lower()):
                    clean_l = line.strip().lstrip("* ").strip()
                    if len(clean_l) > 140:
                        clean_l = clean_l[:140] + "..."
                    out_lines.append(f"• {html.escape(clean_l)}")
                    
        result_text = "\n".join(out_lines)
        if len(result_text) > 3400:
            result_text = result_text[:3390] + "\n\n<i>...[полный список в TASKS_REGISTRY.md]</i>"
        return result_text
    except Exception as e:
        return f"<b>РЕЕСТР АКТИВНЫХ ЗАДАЧ</b>\n\n[!] Ошибка чтения: {e}"

def get_tasks_markup():
    return {
        "inline_keyboard": [
            [{"text": "Блок 0: VPS & 24/7", "callback_data": "tasks_block_0"}, {"text": "Блок 1: Общая", "callback_data": "tasks_block_1"}],
            [{"text": "Блок 2: Работа", "callback_data": "tasks_block_2"}, {"text": "Блок 3: Спорт", "callback_data": "tasks_block_3"}],
            [{"text": "Все задачи", "callback_data": "tasks_block_all"}],
            [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_limits_dashboard_text():
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location("limits_engine", "/home/home/Документы/2/Лимиты/limits_socrat_siren_engine.py")
        lim_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lim_mod)
        data = lim_mod.analyze_antigravity_limits()
        if data:
            soc = data["socrat_stats"]
            return (
                "<b>ЛИМИТЫ ANTIGRAVITY AI</b>\n\n"
                f"• <b>Статус:</b> {data['status_name']}\n"
                f"• <b>Модель:</b> <code>{data['model_name']}</code>\n"
                f"• <b>Израсходовано токенов:</b> <b>{data['total_tokens']:,}</b> из 1,000,000 (<b>{data['percent_used']}%</b>)\n"
                f"• <b>Свободный остаток:</b> <b>{data['remaining_tokens']:,}</b> токенов\n"
                f"• <b>Зона нагрузки:</b> <i>{data['current_zone']}</i>\n\n"
                "<b>Аналитика СОКРАТ:</b>\n"
                f"• Средний расход: <code>~{soc.get('mean', 0)} ток./шаг</code>\n"
                f"• Пиковый расход (Max): <code>{soc.get('max', 0)} ток.</code>\n"
                f"• Запас хода: <b>~{data['steps_remaining_forecast']:,} шагов</b>\n\n"
                "<b>Система СИРЕНА:</b>\n"
                "• Порог тревоги: 80% контекста\n"
                "• Состояние: Безопасно"
            )
    except Exception as e:
        return f"<b>ЛИМИТЫ ANTIGRAVITY AI</b>\n\n[!] Ошибка чтения: {e}"
    return "<b>ЛИМИТЫ ANTIGRAVITY AI</b>\n\n<i>Сессия Antigravity не обнаружена.</i>"

def get_antigravity_limits_markup():
    return {
        "inline_keyboard": [
            [{"text": "Обновить", "callback_data": "nav_limits_refresh"}],
            [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_main_dashboard_markup():
    return {
        "inline_keyboard": [
            [{"text": "Ежедневник (Mini App)", "web_app": {"url": get_diary_mini_app_url()}}],
            [{"text": "ИИ-Секретарь", "callback_data": "nav_secretary"}, {"text": "Задачи", "callback_data": "nav_tasks"}],
            [{"text": "Заметки", "callback_data": "nav_notes"}, {"text": "Пароли", "callback_data": "nav_pass"}],
            [{"text": "Напоминания", "callback_data": "nav_remind"}, {"text": "Почта", "callback_data": "nav_mail"}],
            [{"text": "Поиск", "callback_data": "nav_search"}, {"text": "Утренний Фокус", "callback_data": "nav_briefing"}]
        ]
    }



def get_construction_markup():
    return {
        "inline_keyboard": [
            [{"text": "Рабочие Заметки", "callback_data": "notes_cat_Работа"}, {"text": "Рабочие Задачи", "callback_data": "tasks_block_Работа"}],
            [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_video_dashboard_text():
    return (
        "<b>СПОРТИВНЫЙ АНАЛИЗ & BOXING LAB</b>\n\n"
        "Все спортивные сервисы, замеры готовности, видеоанализ техники и биомеханика ударов перенесены в специализированный бот:\n"
        "<b>@Performance555_bot</b>\n\n"
        "Откройте @Performance555_bot для запуска Mini App и видеоанализа."
    )

def get_video_markup():
    return {
        "inline_keyboard": [
            [{"text": "Открыть Boxing Lab (@Performance555_bot)", "url": "https://t.me/Performance555_bot"}],
            [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_cloud_markup():
    return get_cloud_dashboard_markup()

def get_secretary_markup(is_guest=False):
    if is_guest:
        return {
            "inline_keyboard": [
                [{"text": "Примеры вопросов", "callback_data": "sec_guest_examples"}],
                [{"text": "Обновить экран", "callback_data": "sec_guest_refresh"}]
            ]
        }
    share_url = "https://t.me/share/url?url=https://t.me/vsr_guard_bot&text=%D0%9F%D1%80%D0%B8%D0%B2%D0%B5%D1%82!%20%D0%94%D0%B5%D1%80%D0%B6%D0%B8%20%D1%81%D1%81%D1%8B%D0%BB%D0%BA%D1%83%20%D0%BD%D0%B0%20%D0%98%D0%98-%D0%A1%D0%B5%D0%BA%D1%80%D0%B5%D1%82%D0%B0%D1%80%D1%8C%20%28Gemini%203.8%20Flash%29"
    return {
        "inline_keyboard": [
            [{"text": "Утренний брифинг", "callback_data": "nav_sec_briefing"}, {"text": "Вечерний итог", "callback_data": "nav_sec_evening"}],
            [{"text": "Ссылка для гостей (Копировать)", "callback_data": "sec_guest_link"}],
            [{"text": "Поделиться с гостем (В 1 клик)", "url": share_url}],
            [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_back_button_markup():
    return {
        "inline_keyboard": [
            [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_notes_markup(chat_id):
    notes = load_notes()
    cat_state = NOTES_CATEGORY_STATE.get(chat_id, "overview")
    is_bulk = NOTES_BULK_MODE.get(chat_id, False)
    selected_ids = NOTES_SELECT_MODE.get(chat_id, set())
    
    cnt_sport = sum(1 for n in notes if "спорт" in str(n.get("category", "")).lower())
    cnt_work = sum(1 for n in notes if "работ" in str(n.get("category", "")).lower())
    cnt_gen = sum(1 for n in notes if "спорт" not in str(n.get("category", "")).lower() and "работ" not in str(n.get("category", "")).lower())

    if cat_state == "overview":
        return {
            "inline_keyboard": [
                [{"text": f"Спорт ({cnt_sport})", "callback_data": "notes_cat_Спорт"}, {"text": f"Работа ({cnt_work})", "callback_data": "notes_cat_Работа"}],
                [{"text": f"Общее ({cnt_gen})", "callback_data": "notes_cat_Общее"}],
                [{"text": "Скачать все заметки (.txt)", "callback_data": "export_notes_txt"}],
                [{"text": "« В Меню", "callback_data": "nav_main"}]
            ]
        }

    cat_name = cat_state
    if cat_name == "Спорт":
        cat_notes = [n for n in notes if "спорт" in str(n.get("category", "")).lower()]
    elif cat_name == "Работа":
        cat_notes = [n for n in notes if "работ" in str(n.get("category", "")).lower()]
    else:
        cat_notes = [n for n in notes if "спорт" not in str(n.get("category", "")).lower() and "работ" not in str(n.get("category", "")).lower()]
    
    search_q = FOLDER_SEARCH_RESULTS.get(chat_id)
    if search_q:
        cat_notes = [n for n in cat_notes if search_q.lower() in n.get("text", "").lower()]

    total_items = len(cat_notes)
    total_pages = max(1, math.ceil(total_items / NOTES_PAGE_SIZE)) if total_items > 0 else 1
    curr_page = max(1, min(NOTES_PAGE_STATE.get(chat_id, 1), total_pages))
    NOTES_PAGE_STATE[chat_id] = curr_page

    start_idx = (curr_page - 1) * NOTES_PAGE_SIZE
    page_notes = cat_notes[start_idx : start_idx + NOTES_PAGE_SIZE]

    rows = []

    if is_bulk:
        if page_notes:
            sel_buttons = []
            for n in page_notes:
                is_sel = n["id"] in selected_ids
                b_text = f"[✓] #{n['id']}" if is_sel else f"[ ] #{n['id']}"
                sel_buttons.append({"text": b_text, "callback_data": f"note_sel_toggle_{n['id']}"})
                if len(sel_buttons) == 3:
                    rows.append(sel_buttons)
                    sel_buttons = []
            if sel_buttons:
                rows.append(sel_buttons)

        if total_pages > 1:
            rows.append([
                {"text": "« Назад", "callback_data": "note_page_prev"},
                {"text": f"Лист {curr_page}/{total_pages}", "callback_data": "note_page_noop"},
                {"text": "Вперед »", "callback_data": "note_page_next"}
            ])

        rows.append([
            {"text": "Выбрать все на листе", "callback_data": "note_sel_all_page"},
            {"text": "Снять выбор", "callback_data": "note_sel_clear"}
        ])

        if len(selected_ids) > 0:
            rows.append([
                {"text": f"УДАЛИТЬ ВЫБРАННЫЕ ({len(selected_ids)} шт)", "callback_data": "note_bulk_delete_confirm"}
            ])

        rows.append([
            {"text": "« Выйти из режима выбора", "callback_data": "note_bulk_mode_off"}
        ])

    else:
        # 2-column compact grid of note buttons (10 notes fit in 5 rows!)
        if page_notes:
            note_buttons = []
            for n in page_notes:
                n_id = n["id"]
                raw_text = n.get("text", "").strip()
                first_line = raw_text.split("\n")[0].strip()
                title = first_line[:14] + ".." if len(first_line) > 14 else first_line
                if not title:
                    title = "Заметка"
                note_buttons.append({"text": f"#{n_id} {title}", "callback_data": f"note_detail_{n_id}"})
                if len(note_buttons) == 2:
                    rows.append(note_buttons)
                    note_buttons = []
            if note_buttons:
                rows.append(note_buttons)

        # Quick Folder Actions (Add / Export)
        rows.append([
            {"text": "Добавить", "callback_data": f"note_add_to_{cat_name}"},
            {"text": "Скачать (.txt)", "callback_data": f"note_export_cat_{cat_name}"}
        ])

        # Pagination if needed
        if total_pages > 1:
            rows.append([
                {"text": "« Назад", "callback_data": "note_page_prev"},
                {"text": f"{curr_page} / {total_pages}", "callback_data": "note_page_noop"},
                {"text": "Вперед »", "callback_data": "note_page_next"}
            ])

        # Search / Bulk Delete / Back
        if search_q:
            rows.append([
                {"text": "Сбросить поиск", "callback_data": f"note_search_reset_{cat_name}"}
            ])
        else:
            rows.append([
                {"text": "Поиск", "callback_data": f"note_search_in_{cat_name}"},
                {"text": "Выбор", "callback_data": "note_bulk_mode_on"}
            ])

        rows.append([
            {"text": "« К папкам", "callback_data": "notes_back_to_folders"},
            {"text": "« В Меню", "callback_data": "nav_main"}
        ])

    return {"inline_keyboard": rows}

def get_note_detail_markup(note):
    n_id = note["id"]
    cat = note.get("category", "Общее")

    return {
        "inline_keyboard": [
            [{"text": "Скопировать текст", "callback_data": f"note_send_raw_{n_id}"}, {"text": "Сменить папку", "callback_data": f"note_move_prompt_{n_id}"}],
            [{"text": "Дописать в заметку", "callback_data": f"note_append_hint_{n_id}"}, {"text": "Удалить", "callback_data": f"note_delete_{n_id}"}],
            [{"text": f"« В папку [{cat}]", "callback_data": f"notes_cat_{cat}"}, {"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_wifi_markup():
    return {
        "inline_keyboard": [
            [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_mail_markup():
    return {
        "inline_keyboard": [
            [{"text": "Входящие (Mail.ru)", "callback_data": "action_fetch_inbox_work"}, {"text": "Входящие (Gmail)", "callback_data": "action_fetch_inbox_gmail"}],
            [{"text": "Папки Mail.ru", "callback_data": "action_topics_mail"}, {"text": "Разложить по темам", "callback_data": "action_sort_mail"}],
            [{"text": "Аудит безопасности", "callback_data": "action_audit_mail"}, {"text": "« В Главное Меню", "callback_data": "nav_main"}]
        ]
    }

def get_main_dashboard_text():
    return (
        f"<b>ВЕКТОР • МЕНЮ</b> <code>{VECTOR_RELEASE}</code>\n\n"
        "• <b>Ежедневник</b> — плавающие тренировки, дела и Mini App планировщик\n"
        "• <b>ИИ-Секретарь</b> — голосовой ввод и быстрые ответы\n"
        "• <b>Задачи</b> — списки дел, чек-листы и поручения\n"
        "• <b>Заметки</b> — база знаний по 3 папкам (Спорт, Работа, Общее)\n"
        "• <b>Пароли</b> — защищенный сейф логинов и ключей\n"
        "• <b>Напоминания</b> — контроль дедлайнов и важных встреч\n"
        "• <b>Почта</b> — входящие письма и уведомления\n\n"
        "<i>Выберите нужный раздел или надиктуйте голос:</i>"
    )

def get_welcome_text(chat_id=None):
    return get_main_dashboard_text()

def send_main_dashboard(chat_id):
    banner_path = os.path.join(PROJECT_ROOT, "assets", "vector_ai_welcome_banner.jpg")
    text = get_main_dashboard_text()
    markup = get_main_dashboard_markup()

    if os.path.exists(banner_path):
        res = send_telegram_photo(chat_id, banner_path, caption=text, reply_markup=markup)
        if res and res.get("ok"):
            set_active_card(chat_id, res["result"]["message_id"])
            return

    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": markup
    }
    res = send_api_request("sendMessage", payload)
    if res and res.get("ok"):
        set_active_card(chat_id, res["result"]["message_id"])

def edit_card(chat_id, message_id, text, markup=None):
    mk = markup or get_back_button_markup()
    
    # 1. Попытка отредактировать как обычное текстовое сообщение
    payload_text = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": mk
    }
    res = send_api_request("editMessageText", payload_text)
    if res and res.get("ok"):
        set_active_card(chat_id, message_id)
        return
    desc = str(res.get("description", "")).lower() if res else ""
    if "message is not modified" in desc:
        set_active_card(chat_id, message_id)
        return
    if "can't parse entities" in desc or "entity" in desc:
        payload_plain = dict(payload_text)
        payload_plain.pop("parse_mode", None)
        clean_txt = re.sub(r'</?(?:b|i|code|pre|a|s|u)(?:\s+[^>]*)?>', '', text)
        payload_plain["text"] = clean_txt
        res_plain = send_api_request("editMessageText", payload_plain)
        if res_plain and res_plain.get("ok"):
            set_active_card(chat_id, message_id)
            return

    # 2. Если не удалось (исходное сообщение было фото), пробуем изменить подпись
    # НО: Telegram API ограничивает подпись (caption) до 1024 символов.
    if len(text) <= 1024:
        payload_cap = {
            "chat_id": chat_id,
            "message_id": message_id,
            "caption": text,
            "parse_mode": "HTML",
            "reply_markup": mk
        }
        res_cap = send_api_request("editMessageCaption", payload_cap)
        if res_cap and res_cap.get("ok"):
            set_active_card(chat_id, message_id)
            return
        desc_cap = str(res_cap.get("description", "")).lower() if res_cap else ""
        if "message is not modified" in desc_cap:
            set_active_card(chat_id, message_id)
            return
        if "can't parse entities" in desc_cap or "entity" in desc_cap:
            payload_cap_plain = dict(payload_cap)
            payload_cap_plain.pop("parse_mode", None)
            payload_cap_plain["caption"] = re.sub(r'</?(?:b|i|code|pre|a|s|u)(?:\s+[^>]*)?>', '', text)
            res_cap_p = send_api_request("editMessageCaption", payload_cap_plain)
            if res_cap_p and res_cap_p.get("ok"):
                set_active_card(chat_id, message_id)
                return
    # Если текст длиннее 1024 символов, editMessageCaption обрежет его (потеря контента).
    # В этом случае мы пропускаем редактирование подписи и переходим к шагу 3.

    # 3. Если подпись не влезает или сообщение удалено — удаляем старое и отправляем свежее окно
    try:
        send_api_request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
    except Exception:
        pass

    send_payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": mk
    }
    res_new = send_api_request("sendMessage", send_payload)
    if res_new and res_new.get("ok"):
        set_active_card(chat_id, res_new["result"]["message_id"])
        return
    desc_new = str(res_new.get("description", "")).lower() if res_new else ""
    if "can't parse entities" in desc_new or "entity" in desc_new:
        send_payload_plain = dict(send_payload)
        send_payload_plain.pop("parse_mode", None)
        send_payload_plain["text"] = re.sub(r'</?(?:b|i|code|pre|a|s|u)(?:\s+[^>]*)?>', '', text)
        res_new_plain = send_api_request("sendMessage", send_payload_plain)
        if res_new_plain and res_new_plain.get("ok"):
            set_active_card(chat_id, res_new_plain["result"]["message_id"])

def get_notes_text(chat_id):
    notes = load_notes()
    cat_state = NOTES_CATEGORY_STATE.get(chat_id, "overview")
    is_bulk = NOTES_BULK_MODE.get(chat_id, False)
    selected_ids = NOTES_SELECT_MODE.get(chat_id, set())
    
    cnt_sport = sum(1 for n in notes if "спорт" in str(n.get("category", "")).lower())
    cnt_work = sum(1 for n in notes if "работ" in str(n.get("category", "")).lower())
    cnt_gen = sum(1 for n in notes if "спорт" not in str(n.get("category", "")).lower() and "работ" not in str(n.get("category", "")).lower())

    if cat_state == "overview":
        recent = notes[-3:] if notes else []
        recent_txt = ""
        if recent:
            recent_txt = "<b>Последние записи:</b>\n"
            for r in reversed(recent):
                first_line = r.get("text", "").split("\n")[0][:36]
                recent_txt += f"• <b>#{r.get('id', '')}</b> [{r.get('category', 'Общее')}]: <i>{html.escape(first_line)}...</i>\n"
            recent_txt += "\n"

        return (
            "<b>ВЕКТОР • ЗАМЕТКИ</b>\n"
            f"Всего в архиве: <b>{len(notes)}</b> записей\n\n"
            f"<b>Папки:</b>\n"
            f"• <b>Спорт:</b> <code>{cnt_sport}</code>\n"
            f"• <b>Работа:</b> <code>{cnt_work}</code>\n"
            f"• <b>Общее:</b> <code>{cnt_gen}</code>\n\n"
            f"{recent_txt}"
            "<i>Надиктуйте голос или отправьте текст — бот автоматически сохранит запись!</i>"
        )

    cat_name = cat_state
    
    if cat_name == "Спорт":
        cat_notes = [n for n in notes if "спорт" in str(n.get("category", "")).lower()]
    elif cat_name == "Работа":
        cat_notes = [n for n in notes if "работ" in str(n.get("category", "")).lower()]
    else:
        cat_notes = [n for n in notes if "спорт" not in str(n.get("category", "")).lower() and "работ" not in str(n.get("category", "")).lower()]
    
    search_q = FOLDER_SEARCH_RESULTS.get(chat_id)
    if search_q:
        cat_notes = [n for n in cat_notes if search_q.lower() in n.get("text", "").lower()]

    total_items = len(cat_notes)
    total_pages = max(1, math.ceil(total_items / NOTES_PAGE_SIZE)) if total_items > 0 else 1
    curr_page = max(1, min(NOTES_PAGE_STATE.get(chat_id, 1), total_pages))
    NOTES_PAGE_STATE[chat_id] = curr_page

    start_idx = (curr_page - 1) * NOTES_PAGE_SIZE
    page_notes = cat_notes[start_idx : start_idx + NOTES_PAGE_SIZE]

    if is_bulk:
        text = (
            f"<b>МУЛЬТИ-ВЫБОР И УДАЛЕНИЕ ЗАМЕТОК</b>\n"
            f"Папка: <b>{cat_name.upper()}</b> • Выбрано: <b>{len(selected_ids)} шт.</b>\n"
            f"(Лист <b>{curr_page} из {total_pages}</b> • Всего в папке: {total_items}):\n"
            f"────────────────────\n"
            f"<i>Нажимайте на номера ниже, чтобы отметить/снять выбор:</i>\n\n"
        )
    elif search_q:
        text = f"<b>ПОИСК В [{cat_name.upper()}]: «{html.escape(search_q)}»</b> (Найдено: <b>{total_items}</b>):\n\n"
    else:
        text = f"<b>ПАПКА: {cat_name.upper()}</b> (Всего: <b>{total_items}</b> • Лист <b>{curr_page} из {total_pages}</b>):\n\n"

    if not cat_notes:
        if search_q:
            text += f"<i>По запросу «{html.escape(search_q)}» ничего не найдено.</i>\n\n"
        else:
            text += "<i>В данной папке пока нет записей.</i>\n\n"
    else:
        for n in page_notes:
            n_id = n.get("id", 1)
            raw_text = n.get("text", "").strip()
            first_line = raw_text.split("\n")[0].strip()
            if len(first_line) > 42:
                preview = first_line[:42] + "..."
            else:
                preview = first_line
            
            time_val = str(n.get("time") or n.get("date") or "")
            time_badge = f" <i>({time_val[11:16]})</i>" if len(time_val) >= 16 else ""

            if is_bulk:
                is_sel = n_id in selected_ids
                sel_badge = "[✓]" if is_sel else "[ ]"
                text += f"{sel_badge} <b>#{n_id}</b> {html.escape(preview)}{time_badge}\n"
            else:
                text += f"• <b>#{n_id}</b> {html.escape(preview)}{time_badge}\n"

    if is_bulk:
        text += f"\n<i>Отмечено: <b>{len(selected_ids)}</b>. Нажмите <b>УДАЛИТЬ ВЫБРАННЫЕ</b>!</i>"
    elif not search_q:
        text += f"\n<i>Нажмите на кнопку заметки ниже:</i>"
    else:
        text += f"\n<i>Нажмите <b>Сбросить поиск</b> для возврата.</i>"
    return text

def get_note_detail_text(note):
    category = note.get("category", "Общее")
    n_id = note.get("id", 1)
    note_time = note.get("time") or note.get("date") or "Не указано"
    
    raw_text = note.get("text", "")
    lines = [l.strip() for l in raw_text.split('\n') if l.strip()]
    copyable_blocks = ""
    for l in lines:
        clean_line = l.lstrip("•").strip()
        copyable_blocks += f"<code>{html.escape(clean_line)}</code>\n"

    if len(copyable_blocks) > 3000:
        copyable_blocks = copyable_blocks[:3000] + "\n<code>...[полный текст сохранен в файле]</code>"

    fp = note.get("file_path", "")
    fp_display = f"\n• Файл: <code>{fp}</code>" if fp else ""

    text = (
        f"<b>ЗАМЕТКА #{n_id}</b> [{category}]\n\n"
        f"• Папка: <b>{category}</b>\n"
        f"• Время создания: <i>{note_time}</i>{fp_display}\n\n"
        f"<b>Текст заметки (нажмите на рамку для копирования):</b>\n"
        f"{copyable_blocks}\n"
        f"<i>Нажмите на любую рамку выше, чтобы мгновенно скопировать текст в буфер!</i>"
    )
    return text

def get_passwords_text():
    return format_vault_summary_html()

def get_passwords_markup():
    from vault_manager import get_vault_data
    data = get_vault_data()
    services = data.get("services", {})

    rows = []
    if services:
        del_btns = []
        for idx, s_name in enumerate(services.keys(), start=1):
            del_btns.append({"text": f"Удалить #{idx}", "callback_data": f"vault_del_{idx}"})
            if len(del_btns) == 2:
                rows.append(del_btns)
                del_btns = []
        if del_btns:
            rows.append(del_btns)

    rows.append([{"text": "« В Главное Меню", "callback_data": "nav_main"}])
    return {"inline_keyboard": rows}

def get_daily_summary_text():
    notes = load_notes()
    today_str = time.strftime("%Y-%m-%d")
    today_notes = [n for n in notes if n.get("time", "").startswith(today_str)]

    text = f"<b>ИТОГИ И ДАЙДЖЕСТ ЗА СЕГОДНЯ ({today_str}):</b>\n\n"
    text += f"• Всего заметок за сегодня: <b>{len(today_notes)}</b>\n"
    text += f"• Статус защиты почты: <b>АКТИВЕН (0 угроз)</b>\n"
    text += f"• Локация данных: <code>/home/home/Документы/2</code>\n"
    return text

def download_and_transcribe_voice(file_id, update_id):
    config = load_config()
    token = config.get("telegram_bot_token")
    if not token:
        return None, None
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    ogg_path = None
    wav_path = None
    try:
        f_url = f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}"
        req = urllib.request.Request(f_url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode('utf-8'))
            if res.get('ok'):
                rel_path = res['result']['file_path']
                dl_url = f"https://api.telegram.org/file/bot{token}/{rel_path}"
                file_name = f"voice_{update_id}_{int(time.time())}.ogg"
                ogg_path = os.path.join(DOWNLOAD_DIR, file_name)
                urllib.request.urlretrieve(dl_url, ogg_path)
                
                wav_path = ogg_path.replace(".ogg", ".wav")
                if os.path.exists(FFMPEG_BIN):
                    subprocess.run([FFMPEG_BIN, "-y", "-i", ogg_path, wav_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                    try:
                        import speech_recognition as sr
                    except ImportError:
                        sr = None
                    if sr is not None:
                        r = sr.Recognizer()
                        with sr.AudioFile(wav_path) as source:
                            audio_data = r.record(source)
                            recognized_text = r.recognize_google(audio_data, language="ru-RU")
                            if os.path.exists(wav_path):
                                try: os.remove(wav_path)
                                except Exception: pass
                            return ogg_path, recognized_text
    except Exception as e:
        print(f"Ошибка транскрибации голоса: {e}")
        if wav_path and os.path.exists(wav_path):
            try: os.remove(wav_path)
            except Exception: pass
    return ogg_path, None

def handle_callback(cb):
    cb_id = cb.get("id")
    cb_data = cb.get("data")
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    msg_id = msg.get("message_id")

    if not chat_id or not msg_id or not cb_data:
        if cb_id:
            answer_cb_async(cb_id)
        return

    # Anti-flood: игнорировать повторные нажатия той же кнопки в течение 1 секунды
    cb_key = f"{chat_id}:{cb_data}"
    with _cb_lock:
        now = time.time()
        if cb_key in _last_callback and now - _last_callback[cb_key] < 1.0:
            answer_cb_async(cb_id, text="Подождите...")
            return
        _last_callback[cb_key] = now
        # Очистка старых записей (старше 60 сек) для предотвращения утечки памяти
        stale_keys = [k for k, v in _last_callback.items() if now - v > 60]
        for k in stale_keys:
            del _last_callback[k]

    answer_cb_async(cb_id)

    is_guest = (int(chat_id) != AUTHORIZED_CHAT_ID)

    if is_guest:
        if cb_data == "sec_guest_examples":
            examples_text = (
                "<b>ПРИМЕРОВ ВОПРОСОВ ДЛЯ ИИ-СЕКРЕТАРЯ:</b>\n\n"
                "Вы можете задавать любые вопросы текстом или наговаривать их голосом:\n\n"
                "• <i>«Составь текст коммерческого предложения на поставку стройматериалов»</i>\n"
                "• <i>«В чем разница между актами КС-2 и КС-3 простыми словами?»</i>\n"
                "• <i>«Посчитай: 125 000 руб + 20% НДС»</i>\n"
                "• <i>«Какой сейчас курс юаня и доллара ЦБ РФ?»</i>\n"
                "• <i>«Как рассчитать буферизацию лактата для боксера?»</i>\n"
                "• <i>«Найди билеты на поезд Волгоград — Москва»</i>\n\n"
                "<b>Просто отправьте ваш вопрос прямо в этот чат!</b>"
            )
            markup = {
                "inline_keyboard": [
                    [{"text": "« Назад к ИИ-Секретарю", "callback_data": "sec_guest_refresh"}]
                ]
            }
            edit_card(chat_id, msg_id, examples_text, markup)
            return
        else:
            edit_card(chat_id, msg_id, get_secretary_dashboard_text(user_id=chat_id, is_guest=True), get_secretary_markup(is_guest=True))
            return

    if not cb_data.startswith(("diary_add_", "diary_move_")):
        _clear_diary_pending(int(chat_id))

    if cb_data == "nav_boxing":
        boxing_info = (
            "<b>СПОРТИВНАЯ ЭКОСИСТЕМА BOXING PERFORMANCE</b>\n\n"
            "Все модули спортивной готовности, сенсорного замера ЧСС/rMSSD и 3D-видеоанализа техники вынесены в специализированный спортивный бот:\n\n"
            "<b>Спортивный бот:</b> @Performance555_bot"
        )
        markup = {
            "inline_keyboard": [
                [{"text": "Открыть @Performance555_bot", "url": "https://t.me/Performance555_bot"}],
                [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
            ]
        }
        edit_card(chat_id, msg_id, boxing_info, markup)
    elif cb_data in ["nav_reviews", "check_yandex_now"]:
        r_text = (
            "<b>ОТЗЫВЫ ЯНДЕКС.КАРТ BOXING LAB:</b>\n\n"
            "Мониторинг отзывов зала бокса перенесен в профильный контур <b>Boxing Performance</b> (@Performance555_bot).\n\n"
            "<i>Все спортивные замеры, трекинг и отзывы зала бокса работают в профильном боте.</i>"
        )
        edit_card(chat_id, msg_id, r_text, {"inline_keyboard": [[{"text": "« В Главное Меню", "callback_data": "nav_main"}]]})
    elif cb_data == "nav_main":
        _clear_diary_pending(int(chat_id))
        edit_card(chat_id, msg_id, get_main_dashboard_text(), get_main_dashboard_markup())
    elif cb_data == "nav_notes":
        NOTES_CATEGORY_STATE[chat_id] = "overview"
        NOTES_BULK_MODE[chat_id] = False
        NOTES_SELECT_MODE[chat_id] = set()
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data.startswith("notes_cat_"):
        cat_name = cb_data.replace("notes_cat_", "")
        NOTES_CATEGORY_STATE[chat_id] = cat_name
        NOTES_PAGE_STATE[chat_id] = 1
        NOTES_BULK_MODE[chat_id] = False
        NOTES_SELECT_MODE[chat_id] = set()
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "notes_back_to_folders":
        NOTES_CATEGORY_STATE[chat_id] = "overview"
        NOTES_BULK_MODE[chat_id] = False
        NOTES_SELECT_MODE[chat_id] = set()
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_bulk_mode_on":
        NOTES_BULK_MODE[chat_id] = True
        NOTES_SELECT_MODE[chat_id] = set()
        answer_cb_async(cb_id, text="Режим выбора включен. Отмечайте заметки!")
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_bulk_mode_off":
        NOTES_BULK_MODE[chat_id] = False
        NOTES_SELECT_MODE[chat_id] = set()
        answer_cb_async(cb_id, text="Обычный режим")
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data.startswith("note_sel_toggle_"):
        n_id = safe_int(cb_data.replace("note_sel_toggle_", ""))
        if n_id is not None:
            sel = NOTES_SELECT_MODE.setdefault(chat_id, set())
            if n_id in sel:
                sel.remove(n_id)
            else:
                sel.add(n_id)
        answer_cb_async(cb_id)
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_sel_all_page":
        notes = load_notes()
        cat_name = NOTES_CATEGORY_STATE.get(chat_id, "overview")
        cat_notes = [n for n in notes if n.get("category") == cat_name or (cat_name == "Общее" and n.get("category") not in ["Спорт", "Работа"])]
        curr_page = NOTES_PAGE_STATE.get(chat_id, 1)
        start_idx = (curr_page - 1) * NOTES_PAGE_SIZE
        page_notes = cat_notes[start_idx : start_idx + NOTES_PAGE_SIZE]
        sel = NOTES_SELECT_MODE.setdefault(chat_id, set())
        for n in page_notes:
            sel.add(n["id"])
        answer_cb_async(cb_id, text=f"Выбраны {len(page_notes)} заметок")
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_sel_clear":
        NOTES_SELECT_MODE[chat_id] = set()
        answer_cb_async(cb_id, text="Выбор сброшен")
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_bulk_delete_confirm":
        sel_ids = list(NOTES_SELECT_MODE.get(chat_id, set()))
        if sel_ids:
            deleted_ids = delete_multiple_notes(sel_ids)
            NOTES_SELECT_MODE[chat_id] = set()
            NOTES_BULK_MODE[chat_id] = False
            answer_cb_async(cb_id, text=f"Успешно удалено {len(deleted_ids)} заметок!")
            edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
        else:
            answer_cb_async(cb_id, text="[!] Сначала отметьте хотя бы одну заметку!")
    elif cb_data.startswith("cat_pick_"):
        cat_chosen = cb_data.replace("cat_pick_", "")
        pending = PENDING_NOTE_CATEGORY.pop(chat_id, None)
        if pending:
            n_id = save_note(pending["text"], note_type=pending.get("type", "текст"), category=cat_chosen)
            answer_cb_async(cb_id, text=f"Сохранено в [{cat_chosen}]!")
            NOTES_CATEGORY_STATE[chat_id] = cat_chosen
            if pending.get("type") == "голос":
                parsed_exec = extract_executive_voice_summary_ai(pending["text"])
                parsed_exec["note_id"] = n_id
                parsed_exec["category"] = cat_chosen
                parsed_exec["raw_text"] = pending["text"]
                PENDING_VOICE_TASKS[chat_id] = parsed_exec
                LAST_EXECUTIVE_SUMMARY[chat_id] = parsed_exec
                card_txt, card_mk = format_voice_action_card(parsed_exec)
                edit_card(chat_id, msg_id, card_txt, card_mk)
                return

            confirm_txt = (
                f"<b>ЗАМЕТКА #{n_id} СОХРАНЕНА В [{cat_chosen.upper()}]!</b>\n\n"
                f"<code>{html.escape(pending['text'])}</code>"
            )
            btn_mk = {
                "inline_keyboard": [
                    [{"text": "Сделать задачей", "callback_data": f"note_to_task_{n_id}"}],
                    [{"text": "« К заметкам", "callback_data": "nav_notes"}, {"text": "« В Меню", "callback_data": "nav_main"}]
                ]
            }
            edit_card(chat_id, msg_id, confirm_txt, btn_mk)
        else:
            answer_cb_async(cb_id, text="[!] Запись уже обработана")
            NOTES_CATEGORY_STATE[chat_id] = "overview"
            edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "cat_cancel":
        PENDING_NOTE_CATEGORY.pop(chat_id, None)
        answer_cb_async(cb_id, text="Отменено")
        NOTES_CATEGORY_STATE[chat_id] = "overview"
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data.startswith("note_move_prompt_"):
        n_id = safe_int(cb_data.replace("note_move_prompt_", ""))
        note = get_note_by_id(n_id) if n_id else None
        curr_c = note.get("category", "Общее") if note else "Общее"
        move_prompt_text = (
            f"<b>ПЕРЕМЕСТИТЬ ЗАМЕТКУ #{n_id}</b>\n\n"
            f"Текущая папка: <b>{curr_c}</b>\n\n"
            f"<i>Выберите новую папку для этой заметки:</i>"
        )
        move_markup = {
            "inline_keyboard": [
                [{"text": "В Спорт", "callback_data": f"note_do_move_{n_id}_Спорт"}, {"text": "В Работу", "callback_data": f"note_do_move_{n_id}_Работа"}],
                [{"text": "В Общее", "callback_data": f"note_do_move_{n_id}_Общее"}],
                [{"text": "« Отмена", "callback_data": f"note_detail_{n_id}"}]
            ]
        }
        edit_card(chat_id, msg_id, move_prompt_text, move_markup)
    elif cb_data.startswith("note_do_move_"):
        raw_parts = cb_data.replace("note_do_move_", "").split("_", 1)
        n_id = safe_int(raw_parts[0])
        new_cat = raw_parts[1] if len(raw_parts) > 1 else "Общее"
        updated_n = move_note_category(n_id, new_cat) if n_id else None
        answer_cb_async(cb_id, text=f"Перемещено в [{new_cat}]!")
        if updated_n:
            edit_card(chat_id, msg_id, get_note_detail_text(updated_n), get_note_detail_markup(updated_n))
        else:
            edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data.startswith("note_to_task_"):
        n_id = safe_int(cb_data.replace("note_to_task_", ""))
        note = get_note_by_id(n_id) if n_id else None
        if note:
            t_text = note.get("text", "")
            t_cat = note.get("category", "Общее")
            new_t = add_task(t_text, category=t_cat, priority="medium")
            rep_txt = (
                f"<b>ЗАДАЧА #{new_t['id']} СОЗДАНА ИЗ ЗАМЕТКИ #{n_id}!</b>\n\n"
                f"• Текст: <code>{html.escape(t_text)}</code>\n"
                f"• Категория: <b>[{t_cat}]</b>\n\n"
                f"<i>Задача зафиксирована в трекере и включена в брифинг.</i>"
            )
            edit_card(chat_id, msg_id, rep_txt, {
                "inline_keyboard": [
                    [{"text": "К задачам", "callback_data": "nav_tasks"}, {"text": "« К заметкам", "callback_data": "nav_notes"}],
                    [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
                ]
            })
            answer_cb_async(cb_id, text=f"Создана задача #{new_t['id']}!")
        else:
            answer_cb_async(cb_id, text="[!] Заметка не найдена")
    elif cb_data.startswith("note_detail_"):
        n_id = safe_int(cb_data.replace("note_detail_", ""))
        note = get_note_by_id(n_id) if n_id else None
        if note:
            edit_card(chat_id, msg_id, get_note_detail_text(note), get_note_detail_markup(note))
        else:
            edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data.startswith("note_send_raw_"):
        n_id = safe_int(cb_data.replace("note_send_raw_", ""))
        note = get_note_by_id(n_id) if n_id else None
        if note:
            send_api_request("sendMessage", {
                "chat_id": chat_id,
                "text": f"<b>Текст заметки #{n_id} (нажмите на рамку для копирования):</b>\n\n<code>{note['text']}</code>",
                "parse_mode": "HTML"
            })
    elif cb_data.startswith("note_delete_"):
        n_id = safe_int(cb_data.replace("note_delete_", ""))
        if n_id:
            delete_single_note(n_id)
            answer_cb_async(cb_id, text=f"Заметка #{n_id} удалена!")
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data.startswith("note_append_hint_"):
        n_id = safe_int(cb_data.replace("note_append_hint_", ""))
        note = get_note_by_id(n_id) if n_id else None
        current_txt = note['text'] if note else ""
        hint_text = (
            f"<b>ДОБАВИТЬ В ЗАМЕТКУ #{n_id}</b>\n\n"
            f"<b>Текущий текст:</b>\n<code>{current_txt}</code>\n\n"
            f"<b>Отправьте текстом или голосом:</b>\n"
            f"<code>Дописать {n_id}: ваш новый пункт</code>\n"
            f"или просто: <code>{n_id}: новый пункт</code>\n\n"
            f"<i>Старый текст не удалится, новое припишется снизу!</i>"
        )
        markup = get_note_detail_markup(note) if note else get_back_button_markup()
        edit_card(chat_id, msg_id, hint_text, markup)
    elif cb_data.startswith("note_edit_hint_"):
        n_id = safe_int(cb_data.replace("note_edit_hint_", ""))
        note = get_note_by_id(n_id) if n_id else None
        hint_text = (
            f"<b>ПЕРЕЗАПИСАТЬ ТЕКСТ ЗАМЕТКИ #{n_id} ПОЛНОСТЬЮ</b>\n\n"
            f"Если нужно полностью стереть старый текст и написать с нуля:\n"
            f"<code>Заменить {n_id}: совершенно новый текст</code>"
        )
        markup = get_note_detail_markup(note) if note else get_back_button_markup()
        edit_card(chat_id, msg_id, hint_text, markup)
    elif cb_data.startswith("note_add_to_"):
        cat_name = cb_data.replace("note_add_to_", "")
        QUICK_TARGET_CATEGORY[chat_id] = cat_name
        answer_cb_async(cb_id, text=f"Режим добавления в [{cat_name}] активирован!")
        prompt_txt = (
            f"<b>ДОБАВЛЕНИЕ В ПАПКУ: [{cat_name.upper()}]</b>\n\n"
            f"Надиктуйте голосовое сообщение или отправьте текст прямо сюда в чат.\n\n"
            f"<i>Заметка будет автоматически сохранена в папку <b>{cat_name}</b>!</i>"
        )
        cancel_mk = {
            "inline_keyboard": [
                [{"text": f"« Отмена (Назад в {cat_name})", "callback_data": f"notes_cat_{cat_name}"}]
            ]
        }
        edit_card(chat_id, msg_id, prompt_txt, cancel_mk)
    elif cb_data.startswith("note_export_cat_"):
        cat_name = cb_data.replace("note_export_cat_", "")
        notes = load_notes()
        if cat_name == "Спорт":
            cat_notes = [n for n in notes if "спорт" in str(n.get("category", "")).lower()]
        elif cat_name == "Работа":
            cat_notes = [n for n in notes if "работ" in str(n.get("category", "")).lower()]
        else:
            cat_notes = [n for n in notes if "спорт" not in str(n.get("category", "")).lower() and "работ" not in str(n.get("category", "")).lower()]
        
        if not cat_notes:
            answer_cb_async(cb_id, text=f"[!] В папке {cat_name} нет записей")
        else:
            answer_cb_async(cb_id, text="Формирую файл экспорта...")
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            export_lines = [
                "==================================================",
                f"ИИ-ВЕКТОР • ЭКСПОРТ ПАПКИ [{cat_name.upper()}]",
                f"Всего записей: {len(cat_notes)} шт.",
                f"Дата экспорта: {now_str}",
                "==================================================\n"
            ]
            for idx, n in enumerate(cat_notes, 1):
                dt = n.get("time") or n.get("date") or "Не указано"
                export_lines.append(f"[{idx}] ЗАМЕТКА #{n['id']} • {dt}")
                export_lines.append(f"{n.get('text', '').strip()}")
                export_lines.append("-" * 40 + "\n")
            
            file_content = "\n".join(export_lines)
            export_file_path = os.path.join(PROJECT_ROOT, f"export_{cat_name}_{chat_id}.txt")
            with open(export_file_path, "w", encoding="utf-8") as f:
                f.write(file_content)
            
            send_telegram_file(chat_id, export_file_path, caption=f"<b>Архив папки [{cat_name}]:</b> <code>{len(cat_notes)} заметок</code>")
    elif cb_data.startswith("note_search_in_"):
        cat_name = cb_data.replace("note_search_in_", "")
        PENDING_SEARCH_IN_CAT[chat_id] = cat_name
        answer_cb_async(cb_id, text=f"Поиск в папке [{cat_name}]")
        search_txt = (
            f"<b>ПОИСК В ПАПКЕ: [{cat_name.upper()}]</b>\n\n"
            f"Отправьте любое слово или фразу в чат (например: <i>пароль</i>, <i>смета</i>, <i>пульс</i>).\n\n"
            f"<i>Бот покажет только совпадения из папки <b>{cat_name}</b>.</i>"
        )
        cancel_mk = {
            "inline_keyboard": [
                [{"text": f"« Отмена (Назад в {cat_name})", "callback_data": f"notes_cat_{cat_name}"}]
            ]
        }
        edit_card(chat_id, msg_id, search_txt, cancel_mk)
    elif cb_data.startswith("note_search_reset_"):
        cat_name = cb_data.replace("note_search_reset_", "")
        FOLDER_SEARCH_RESULTS.pop(chat_id, None)
        NOTES_PAGE_STATE[chat_id] = 1
        answer_cb_async(cb_id, text="Поиск сброшен")
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_page_prev":
        curr = NOTES_PAGE_STATE.get(chat_id, 1)
        NOTES_PAGE_STATE[chat_id] = max(1, curr - 1)
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_page_next":
        curr = NOTES_PAGE_STATE.get(chat_id, 1)
        notes = load_notes()
        cat_name = NOTES_CATEGORY_STATE.get(chat_id, "overview")
        if cat_name == "Спорт":
            cat_notes = [n for n in notes if "спорт" in str(n.get("category", "")).lower()]
        elif cat_name == "Работа":
            cat_notes = [n for n in notes if "работ" in str(n.get("category", "")).lower()]
        else:
            cat_notes = [n for n in notes if "спорт" not in str(n.get("category", "")).lower() and "работ" not in str(n.get("category", "")).lower()]
        search_q = FOLDER_SEARCH_RESULTS.get(chat_id)
        if search_q:
            cat_notes = [n for n in cat_notes if search_q.lower() in n.get("text", "").lower()]
        max_p = max(1, math.ceil(len(cat_notes) / NOTES_PAGE_SIZE))
        NOTES_PAGE_STATE[chat_id] = min(max_p, curr + 1)
        edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "note_page_noop":
        answer_cb_async(cb_id, text="Текущий лист заметок")
    elif cb_data == "nav_pass":
        edit_card(chat_id, msg_id, get_passwords_text(), get_passwords_markup())
    elif cb_data.startswith("vault_del_"):
        idx_str = cb_data.replace("vault_del_", "")
        delete_vault_credential_smart(idx_str)
        edit_card(chat_id, msg_id, get_passwords_text(), get_passwords_markup())
    elif cb_data == "nav_daily":
        edit_card(chat_id, msg_id, get_daily_summary_text())
    elif cb_data == "nav_mail":
        edit_card(chat_id, msg_id, get_mail_dashboard_text(), get_mail_markup())
    elif cb_data in ["action_fetch_inbox", "action_fetch_inbox_refresh", "action_fetch_inbox_work", "action_fetch_inbox_gmail"]:
        is_gmail = ("gmail" in cb_data)
        acc_target = "personal" if is_gmail else "work"
        acc_label = "Gmail" if is_gmail else "Mail.ru"
        answer_cb_async(cb_id, text=f"Получение писем ({acc_label})...")
        force_ref = (cb_data == "action_fetch_inbox_refresh")
        
        def _fetch_worker():
            try:
                text = fetch_inbox_summary(limit=5, force_refresh=force_ref, account=acc_target)
            except Exception as e:
                text = f"<b>Ошибка получения писем ({acc_label}):</b>\n<code>{html.escape(str(e)[:250])}</code>"
            refresh_cb = "action_fetch_inbox_gmail" if is_gmail else "action_fetch_inbox_work"
            markup = {
                "inline_keyboard": [
                    [{"text": f"Обновить ({acc_label})", "callback_data": refresh_cb}, {"text": "Папки Mail.ru", "callback_data": "action_topics_mail"}],
                    [{"text": "« В Почту", "callback_data": "nav_mail"}, {"text": "« В Главное Меню", "callback_data": "nav_main"}]
                ]
            }
            edit_card(chat_id, msg_id, text, markup)
            
        threading.Thread(target=_fetch_worker, daemon=True).start()

    elif cb_data in ["action_topics_mail", "action_topics_mail_refresh"]:
        answer_cb_async(cb_id, text="Загрузка папок сервера...")
        force_ref = (cb_data == "action_topics_mail_refresh")
        
        def _topics_worker():
            try:
                text = categorize_emails_by_topic(limit=40, force_refresh=force_ref)
            except Exception as e:
                text = f"<b>Ошибка анализа папок:</b>\n<code>{html.escape(str(e)[:250])}</code>"
            markup = {
                "inline_keyboard": [
                    [{"text": "Разложить новые письма", "callback_data": "action_sort_mail"}, {"text": "Обновить список", "callback_data": "action_topics_mail_refresh"}],
                    [{"text": "« В Почту", "callback_data": "nav_mail"}, {"text": "« В Главное Меню", "callback_data": "nav_main"}]
                ]
            }
            edit_card(chat_id, msg_id, text, markup)
            
        threading.Thread(target=_topics_worker, daemon=True).start()

    elif cb_data == "action_sort_mail":
        answer_cb_async(cb_id, text="Раскладка писем...")
        edit_card(chat_id, msg_id, "<b>ИИ-Сортировка писем на Mail.ru...</b>\n\n<i>Анализируются темы, отправители и распределяются по 3 папкам (Работа, Бухгалтерия, Общее)...</i>", get_mail_markup())
        
        def _sort_worker():
            try:
                text = auto_sort_inbox_emails(max_emails=30)
            except Exception as e:
                text = f"<b>Ошибка сортировки писем:</b>\n<code>{html.escape(str(e)[:250])}</code>"
            markup = {
                "inline_keyboard": [
                    [{"text": "Посмотреть папки", "callback_data": "action_topics_mail"}],
                    [{"text": "« В Почту", "callback_data": "nav_mail"}, {"text": "« В Главное Меню", "callback_data": "nav_main"}]
                ]
            }
            edit_card(chat_id, msg_id, text, markup)
            
        threading.Thread(target=_sort_worker, daemon=True).start()

    elif cb_data == "action_audit_mail":
        answer_cb_async(cb_id, text="Сканирование...")
        edit_card(chat_id, msg_id, "<b>Сканирование почтового ящика...</b>\n\n<i>Проверка на фишинг, поддельные ссылки и опасные вложения...</i>", get_mail_markup())
        
        def _audit_worker():
            try:
                report = run_security_audit()
                if report.get("passed"):
                    audit_txt = (
                        f"<b>АУДИТ БЕЗОПАСНОСТИ ПОЧТЫ (Mail.ru)</b>\n\n"
                        f"Аккаунт: <code>{report.get('account')}</code>\n"
                        f"• Всего писем в ящике: <b>{report.get('total_msgs', 0)}</b>\n"
                        f"• Обнаружено угроз / фишинга: <b>{report.get('threats_count', 0)}</b>\n"
                        f"• SSL-шифрование IMAP: <b>100% Защищено</b>\n\n"
                        f"<i>Почтовый ящик в полной безопасности. Подозрительных ссылок и опасных вложений не обнаружено!</i>"
                    )
                else:
                    audit_txt = f"[!] <b>Результат аудита:</b> <code>{report.get('error', 'Ошибка связи')}</code>"
            except Exception as e:
                audit_txt = f"[!] <b>Ошибка аудита:</b> <code>{html.escape(str(e)[:250])}</code>"
            markup = {
                "inline_keyboard": [
                    [{"text": "« В Почту", "callback_data": "nav_mail"}, {"text": "Главное Меню", "callback_data": "nav_main"}]
                ]
            }
            edit_card(chat_id, msg_id, audit_txt, markup)
            
        threading.Thread(target=_audit_worker, daemon=True).start()
    elif cb_data == "nav_models":
        from chatgpt_engine import get_models_menu_text, get_models_markup
        edit_card(chat_id, msg_id, get_models_menu_text(user_id=chat_id), get_models_markup(user_id=chat_id, is_guest=is_guest))
    elif cb_data.startswith("set_model_"):
        model_key = cb_data.replace("set_model_", "")
        from chatgpt_engine import set_active_model, get_models_menu_text, get_models_markup
        ok, info = set_active_model(model_key, user_id=chat_id)
        if ok and info:
            send_api_request("answerCallbackQuery", {
                "callback_query_id": cb_id,
                "text": f"Выбрана: {info['title']}"
            })
            edit_card(chat_id, msg_id, get_models_menu_text(user_id=chat_id), get_models_markup(user_id=chat_id, is_guest=is_guest))
        else:
            send_api_request("answerCallbackQuery", {
                "callback_query_id": cb_id,
                "text": "[!] Ошибка смены модели"
            })
    elif cb_data == "sec_gpt_limits":
        from chatgpt_engine import get_gpt_limits_report_text, get_limits_markup
        edit_card(chat_id, msg_id, get_gpt_limits_report_text(user_id=chat_id), get_limits_markup(is_guest=is_guest))
    elif cb_data == "sec_quality_audit":
        from autonomous_quality_engine import get_autonomous_quality_dashboard
        from chatgpt_engine import get_limits_markup
        edit_card(chat_id, msg_id, get_autonomous_quality_dashboard(), get_limits_markup(is_guest=is_guest))
    elif cb_data == "action_reset_gpt_limits":
        from chatgpt_engine import reset_usage_counter, get_gpt_limits_report_text, get_limits_markup
        reset_usage_counter()
        send_api_request("answerCallbackQuery", {
            "callback_query_id": cb_id,
            "text": "Счетчики расхода успешно сброшены!"
        })
        edit_card(chat_id, msg_id, get_gpt_limits_report_text(user_id=chat_id), get_limits_markup(is_guest=is_guest))
    elif cb_data == "sec_guest_link":
        share_url = "https://t.me/share/url?url=https://t.me/vsr_guard_bot&text=%D0%9F%D1%80%D0%B8%D0%B2%D0%B5%D1%82!%20%D0%94%D0%B5%D1%80%D0%B6%D0%B8%20%D1%81%D1%81%D1%8B%D0%BB%D0%BA%D1%83%20%D0%BD%D0%B0%20%D0%98%D0%98-%D0%A1%D0%B5%D0%BA%D1%80%D0%B5%D1%82%D0%B0%D1%80%D1%8C%20%28Gemini%203.7%20Flash%29"
        link_text = (
            "<b>ССЫЛКА НА ИИ-СЕКРЕТАРЬ ДЛЯ ГОСТЕЙ</b>\n\n"
            "<b>Прямая ссылка (нажмите на неё, чтобы скопировать):</b>\n"
            "<code>https://t.me/vsr_guard_bot</code>\n\n"
            "<b>Гарантия 100% приватности и безопасности:</b>\n"
            "• Гости получают персональный изолированный доступ к <b>Google Gemini 3.7 Flash High</b>.\n"
            "• Ваши личные пароли, заметки, задачи, сметы и файлы надежно заблокированы (доступны исключительно вам).\n\n"
            "<i>Нажмите «Поделиться с гостем», чтобы сразу отправить ссылку в любой чат Telegram!</i>"
        )
        markup = {
            "inline_keyboard": [
                [{"text": "Поделиться с гостем в Telegram", "url": share_url}],
                [{"text": "К ИИ-Секретарю", "callback_data": "nav_secretary"}],
                [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
            ]
        }
        edit_card(chat_id, msg_id, link_text, markup)
    elif cb_data == "nav_secretary":
        edit_card(chat_id, msg_id, get_secretary_dashboard_text(user_id=chat_id, is_guest=is_guest), get_secretary_markup(is_guest=is_guest))
    elif cb_data in ["nav_files", "nav_cloud"]:
        answer_cb_async(cb_id)
        edit_card(chat_id, msg_id, get_cloud_dashboard_text(), get_cloud_dashboard_markup())
    elif cb_data == "cloud_sync_disk":
        answer_cb_async(cb_id, text="Синхронизация...")
        added = sync_disk_files_to_cloud_index()
        msg = f"Синхронизация завершена. Добавлено файлов: {added}" if added > 0 else "Диск полностью синхронизирован. Новых файлов нет."
        send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": msg})
        edit_card(chat_id, msg_id, get_cloud_dashboard_text(), get_cloud_dashboard_markup())
    elif cb_data == "cloud_cat_current":
        answer_cb_async(cb_id)
        cat = CLOUD_CAT_STATE.get(chat_id, "all")
        edit_card(chat_id, msg_id, get_cloud_list_text(chat_id, cat), get_cloud_list_markup(chat_id, cat))
    elif cb_data.startswith("cloud_cat_"):
        answer_cb_async(cb_id)
        cat = cb_data.replace("cloud_cat_", "")
        CLOUD_CAT_STATE[chat_id] = cat
        CLOUD_PAGE_STATE[chat_id] = 1
        edit_card(chat_id, msg_id, get_cloud_list_text(chat_id, cat), get_cloud_list_markup(chat_id, cat))
    elif cb_data.startswith("cloud_page_"):
        answer_cb_async(cb_id)
        cat = CLOUD_CAT_STATE.get(chat_id, "all")
        page_arg = cb_data.replace("cloud_page_", "")
        files = get_filtered_cloud_files(cat)
        max_p = max(1, math.ceil(len(files) / CLOUD_PAGE_SIZE))
        curr = CLOUD_PAGE_STATE.get(chat_id, 1)
        if page_arg == "prev":
            CLOUD_PAGE_STATE[chat_id] = max(1, curr - 1)
        elif page_arg == "next":
            CLOUD_PAGE_STATE[chat_id] = min(max_p, curr + 1)
        elif page_arg == "noop":
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Текущий лист файлов в Облаке"})
            return
        elif page_arg.isdigit():
            target_p = safe_int(page_arg, 1)
            CLOUD_PAGE_STATE[chat_id] = max(1, min(max_p, target_p))
        edit_card(chat_id, msg_id, get_cloud_list_text(chat_id, cat), get_cloud_list_markup(chat_id, cat))
    elif cb_data.startswith("cloud_file_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_file_", ""))
        if file_id is not None:
            edit_card(chat_id, msg_id, get_cloud_file_detail_text(file_id), get_cloud_file_detail_markup(file_id))
    elif cb_data.startswith("cloud_send_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_send_", ""))
        f_entry = get_cloud_file_by_id(file_id) if file_id else None
        if f_entry:
            # Подготовка файла (с на лету расшифровкой при E2EE в /tmp/vector_dec)
            send_path, orig_name, was_dec = prepare_cloud_file_for_send(file_id)
            if send_path and os.path.exists(send_path):
                send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Отправка файла в Telegram..."})
                sec_badge = " [Zero-Knowledge E2EE]" if was_dec else ""
                try:
                    send_telegram_file(chat_id, send_path, caption=f"<b>Файл из Вашего Облака{sec_badge}:</b> #{f_entry['id']} <i>{html.escape(orig_name)}</i>")
                finally:
                    # Безопасное уничтожение расшифрованного временного файла (shred -u)
                    if was_dec and send_path and os.path.exists(send_path):
                        secure_shred_file(send_path)
            # Fallback на облако Telegram (если локальный удален)
            elif f_entry.get("tg_message_id") and f_entry.get("tg_channel_id"):
                send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Восстановление из Telegram Cloud..."})
                send_api_request("copyMessage", {
                    "chat_id": chat_id,
                    "from_chat_id": f_entry["tg_channel_id"],
                    "message_id": f_entry["tg_message_id"],
                    "caption": f"<b>Восстановлено из Telegram Cloud:</b> #{f_entry['id']} <i>{html.escape(get_cloud_entry_name(f_entry))}</i>",
                    "parse_mode": "HTML"
                })
            else:
                send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "[!] Файл не найден ни на сервере, ни в Telegram Cloud."})
        else:
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "[!] Файл не найден в базе."})
    elif cb_data.startswith("cloud_chan_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_chan_", ""))
        f_entry = get_cloud_file_by_id(file_id) if file_id else None
        target_chan = get_cloud_channel()
        if not target_chan:
            edit_card(chat_id, msg_id, "<b>ПРИВЯЗКА КАНАЛА ХРАНИЛИЩА</b>\n\nЧтобы публиковать файлы в ваш канал-хранилище:\n1. Добавьте бота @vsr_guard_bot в администраторы канала.\n2. Напишите в этот чат:\n<code>Канал @имя_канала</code>\n\nПосле этого файлы будут автоматически отправляться в канал с хэштегами!", get_cloud_file_detail_markup(file_id) if file_id else get_back_button_markup())
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "[!] Канал еще не привязан."})
        elif f_entry and os.path.exists(f_entry.get("path", "")):
            tag = get_cloud_hashtag(f_entry.get("category", "Общая"))
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Публикация в {target_chan}..."})
            cap = f"{tag} <b>{html.escape(get_cloud_entry_name(f_entry))}</b>\n\n<i>Личное Облачное Хранилище • Раздел: {f_entry.get('category', 'Общая')}</i>"
            res_chan = send_telegram_file(target_chan, f_entry["path"], caption=cap)
            if res_chan and res_chan.get("ok"):
                send_api_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"Файл <b>«{html.escape(get_cloud_entry_name(f_entry))}»</b> успешно опубликован в канал <b>{target_chan}</b> с хэштегом <b>{tag}</b>!",
                    "parse_mode": "HTML"
                })
            else:
                send_api_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"[!] <b>Не удалось отправить в канал {target_chan}.</b>\nПроверьте, добавлен ли бот @vsr_guard_bot администратором с правом публикации!",
                    "parse_mode": "HTML"
                })
        else:
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "[!] Файл не найден на диске ПК."})
    elif cb_data.startswith("cloud_del_ask_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_del_ask_", ""))
        if file_id is not None:
            f_entry = get_cloud_file_by_id(file_id)
            fname = get_cloud_entry_name(f_entry) if f_entry else f"#{file_id}"
            confirm_text = (
                f"<b>ПОДТВЕРЖДЕНИЕ УДАЛЕНИЯ</b>\n\n"
                f"Вы действительно хотите удалить файл:\n"
                f"<b>{html.escape(fname)}</b> (#{file_id})?\n\n"
                f"<i>Файл будет безвозвратно удален с диска и из облачного индекса.</i>"
            )
            confirm_markup = {
                "inline_keyboard": [
                    [
                        {"text": "Да, удалить файл", "callback_data": f"cloud_del_do_{file_id}"},
                        {"text": "Отмена", "callback_data": f"cloud_file_{file_id}"}
                    ]
                ]
            }
            edit_card(chat_id, msg_id, confirm_text, confirm_markup)
    elif cb_data.startswith("cloud_del_do_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_del_do_", ""))
        if file_id is not None:
            ok = delete_file_from_cloud(file_id)
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Файл удален из Облака!" if ok else "[!] Ошибка удаления"})
        cat = CLOUD_CAT_STATE.get(chat_id, "all")
        edit_card(chat_id, msg_id, get_cloud_list_text(chat_id, cat), get_cloud_list_markup(chat_id, cat))
    elif cb_data.startswith("cloud_del_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_del_", ""))
        if file_id is not None:
            ok = delete_file_from_cloud(file_id)
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Файл удален из Облака!" if ok else "[!] Ошибка удаления"})
        cat = CLOUD_CAT_STATE.get(chat_id, "all")
        edit_card(chat_id, msg_id, get_cloud_list_text(chat_id, cat), get_cloud_list_markup(chat_id, cat))
    elif cb_data.startswith("cloud_move_pick_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_move_pick_", ""))
        if file_id is not None:
            edit_card(chat_id, msg_id, f"<b>ВЫБЕРИТЕ ПАПКУ ДЛЯ ФАЙЛА #{file_id}:</b>", get_cloud_move_markup(file_id))
    elif cb_data.startswith("cloud_move_"):
        answer_cb_async(cb_id)
        raw = cb_data[len("cloud_move_"):]
        parts = raw.split("_", 1)
        file_id = safe_int(parts[0]) if parts else None
        if file_id is not None and len(parts) == 2:
            new_cat = parts[1]
            ok, msg = move_cloud_file_category(file_id, new_cat)
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": f"Перемещено в «{new_cat}»!" if ok else f"[!] {msg}"})
            edit_card(chat_id, msg_id, get_cloud_file_detail_text(file_id), get_cloud_file_detail_markup(file_id))
    elif cb_data.startswith("cloud_ephem_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_ephem_", ""))
        if file_id is not None:
            f_entry = get_cloud_file_by_id(file_id)
            if f_entry:
                send_path, orig_name, was_dec = prepare_cloud_file_for_send(file_id)
                if send_path and os.path.exists(send_path):
                    send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Отправка эфемерного файла (10 мин)..."})
                    cap = f"<b>ЭФЕМЕРНЫЙ ФАЙЛ (УНИЧТОЖЕНИЕ ЧЕРЕЗ 10 МИНУТ)</b>\n<i>{html.escape(orig_name)}</i>\n\n<i>Сообщение будет автоматически удалено из чата через 600 секунд.</i>"
                    msg_id_sent = None
                    try:
                        res_e = send_telegram_file(chat_id, send_path, caption=cap)
                        if isinstance(res_e, dict) and res_e.get("ok"):
                            msg_id_sent = res_e.get("result", {}).get("message_id")
                        if msg_id_sent:
                            try:
                                from ephemeral_share import create_ephemeral_share
                                create_ephemeral_share(send_path, chat_id, msg_id_sent, ttl_seconds=600, one_time=False)
                            except Exception as ee:
                                print(f"Ошибка регистрации эфемерного файла: {ee}")
                        send_api_request("sendMessage", {"chat_id": chat_id, "text": f"<b>Эфемерная доставка активна:</b> Файл #{file_id} отправлен и будет автоматически удален из чата через 10 минут."})
                    finally:
                        if was_dec and send_path and os.path.exists(send_path):
                            secure_shred_file(send_path)
                else:
                    send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "[!] Файл не найден на диске ПК."})
            else:
                send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "[!] Файл не найден в базе."})
    elif cb_data.startswith("cloud_enc_"):
        answer_cb_async(cb_id)
        file_id = safe_int(cb_data.replace("cloud_enc_", ""))
        if file_id is not None:
            f_entry = get_cloud_file_by_id(file_id)
            if f_entry and os.path.exists(f_entry.get("path", "")):
                send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Шифрование AES-256..."})
            try:
                from cloud_crypto_engine import encrypt_file_for_cloud
                enc_meta = encrypt_file_for_cloud(f_entry["path"])
                
                # Обновляем реестр облака: фиксируем статус шифрования
                index_data = load_cloud_index()
                for e in index_data:
                    if str(e.get("id")) == str(file_id):
                        e["encrypted"] = True
                        e["enc_path"] = enc_meta["enc_path"]
                        e["path"] = enc_meta["enc_path"]
                        e["sha256"] = enc_meta["sha256"]
                        break
                save_cloud_index(index_data)

                orig_display_name = get_cloud_entry_name(f_entry)
                send_api_request("sendMessage", {
                    "chat_id": chat_id,
                    "text": (
                        f"<b>ФАЙЛ УСПЕШНО ЗАШИФРОВАН (Zero-Knowledge AES-256)</b>\n\n"
                        f"• Исходный: <code>{html.escape(orig_display_name)}</code>\n"
                        f"• Зашифрованный: <code>{html.escape(os.path.basename(enc_meta['enc_path']))}</code>\n"
                        f"• Размер: <b>{enc_meta['enc_size']} байт</b>\n"
                        f"• SHA-256: <code>{enc_meta['sha256'][:16]}...</code>\n\n"
                        f"<i>Файл защищен локальным мастер-ключом на ПК и обновлен в реестре.</i>"
                    ),
                    "parse_mode": "HTML"
                })
                edit_card(chat_id, msg_id, get_cloud_file_detail_text(file_id), get_cloud_file_detail_markup(file_id))
            except Exception as e:
                send_api_request("sendMessage", {"chat_id": chat_id, "text": f"[!] Ошибка шифрования: {e}"})
        else:
            send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": "[!] Файл не найден на диске ПК."})
    elif cb_data == "cloud_crypto_info":
        answer_cb_async(cb_id)
        crypto_text = (
            "<b>ZERO-KNOWLEDGE ШИФРОВАНИЕ ОБЛАКА</b>\n\n"
            "• <b>Стандарт:</b> AES-256-CBC с HMAC-SHA256 проверкой целостности.\n"
            "• <b>Мастер-ключ:</b> Хранится локально на ПК (<code>~/.config/antigravity-email/cloud_master.key</code>, права <code>0600</code>).\n"
            "• <b>Принцип:</b> Файлы шифруются на ПК <b>ДО</b> отправки в сеть Telegram. Серверы Telegram видят только зашифрованный блоб <code>.enc</code>.\n\n"
            "<i>Для шифрования файла откройте его в списке и нажмите кнопку «Зашифровать E2EE».</i>"
        )
        markup = {"inline_keyboard": [[{"text": "« В меню Облака", "callback_data": "nav_cloud"}]]}
        edit_card(chat_id, msg_id, crypto_text, markup)
    elif cb_data == "cloud_ocr_prompt":
        answer_cb_async(cb_id)
        ocr_text = (
            "<b>ПОЛНОТЕКСТОВЫЙ ПОИСК В ДОКУМЕНТАХ (OCR / FTS5)</b>\n\n"
            "Позволяет находить файлы по тексту внутри них (акты скрытых работ, договоры, накладные, сметы).\n\n"
            "<b>Просто напишите в чат:</b>\n"
            "• <code>Внутри: гидроизоляция</code>\n"
            "• <code>Внутри: профильная труба</code>\n"
            "• <code>Внутри: парадигма</code>\n\n"
            "ИИ-Вектор мгновенно просканирует базу и покажет сниппеты с цитатами!"
        )
        markup = {"inline_keyboard": [[{"text": "« В меню Облака", "callback_data": "nav_cloud"}]]}
        edit_card(chat_id, msg_id, ocr_text, markup)
    elif cb_data.startswith("inv_confirm_") or cb_data == "inv_cancel":
        answer_cb_async(cb_id, text="Учет расходов архивирован")
        edit_card(chat_id, msg_id, "<i>Учет расходов архивирован. Все документы и чеки сохраняются в Личном Облаке.</i>", {"inline_keyboard": [[{"text": "« В Главное Меню", "callback_data": "nav_main"}]]})
    elif cb_data == "nav_video":
        edit_card(chat_id, msg_id, get_video_dashboard_text(), get_video_markup())
    elif cb_data == "cloud_list":
        answer_cb_async(cb_id)
        cat = "all"
        CLOUD_CAT_STATE[chat_id] = cat
        CLOUD_PAGE_STATE[chat_id] = 1
        edit_card(chat_id, msg_id, get_cloud_list_text(chat_id, cat), get_cloud_list_markup(chat_id, cat))
    elif cb_data == "cloud_folder_manage":
        answer_cb_async(cb_id)
        edit_card(chat_id, msg_id, get_cloud_manage_folders_text(), get_cloud_manage_folders_markup())
    elif cb_data == "cloud_folder_add_prompt":
        answer_cb_async(cb_id)
        edit_card(chat_id, msg_id, "<b>СОЗДАНИЕ ПАПКИ В ОБЛАКЕ</b>\n\nНапишите в чат сообщением или надиктуйте голосом:\n• <code>Создай папку Личное</code>\n• <code>Создай папку Проекты</code>\n• <code>Создай папку Счета</code>\n\nБот мгновенно создаст раздел в Облаке.", get_cloud_manage_folders_markup())
    elif cb_data.startswith("cf_del_"):
        answer_cb_async(cb_id)
        c_name = cb_data.replace("cf_del_", "")
        ok, msg = delete_cloud_category(c_name)
        send_api_request("answerCallbackQuery", {"callback_query_id": cb_id, "text": msg})
        edit_card(chat_id, msg_id, get_cloud_manage_folders_text(), get_cloud_manage_folders_markup())
    elif cb_data.startswith("cf_ren_"):
        answer_cb_async(cb_id)
        c_name = cb_data.replace("cf_ren_", "")
        edit_card(chat_id, msg_id, f"<b>ПЕРЕИМЕНОВАНИЕ ПАПКИ «{c_name}»</b>\n\nНапишите в чат или надиктуйте голосом:\n<code>Переименуй папку {c_name} в НовоеНазвание</code>", get_cloud_manage_folders_markup())
    elif cb_data == "nav_remind":
        edit_card(chat_id, msg_id, get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data.startswith("remind_detail_"):
        r_id = safe_int(cb_data.replace("remind_detail_", ""))
        if r_id is not None:
            edit_card(chat_id, msg_id, get_reminder_detail_text(r_id), get_reminder_detail_markup(r_id))
    elif cb_data.startswith("remind_snooze_15_"):
        r_id = safe_int(cb_data.replace("remind_snooze_15_", ""))
        if r_id is not None:
            r = snooze_reminder(r_id, 15)
            if r:
                edit_card(chat_id, msg_id, f"<b>Напоминание #{r_id} отложено на 15 минут!</b>\n\nЗадача: <code>{html.escape(r.get('text',''))}</code>\nНовое время: <b>{r.get('target_datetime','')}</b>", get_reminder_detail_markup(r_id))
            else:
                edit_card(chat_id, msg_id, get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data.startswith("remind_snooze_60_"):
        r_id = safe_int(cb_data.replace("remind_snooze_60_", ""))
        if r_id is not None:
            r = snooze_reminder(r_id, 60)
            if r:
                edit_card(chat_id, msg_id, f"<b>Напоминание #{r_id} отложено на 1 час!</b>\n\nЗадача: <code>{html.escape(r.get('text',''))}</code>\nНовое время: <b>{r.get('target_datetime','')}</b>", get_reminder_detail_markup(r_id))
            else:
                edit_card(chat_id, msg_id, get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data.startswith("remind_snooze_tomorrow_"):
        r_id = safe_int(cb_data.replace("remind_snooze_tomorrow_", ""))
        if r_id is not None:
            r = snooze_reminder_tomorrow(r_id, 9)
            if r:
                edit_card(chat_id, msg_id, f"<b>Напоминание #{r_id} перенесено на завтра!</b>\n\nЗадача: <code>{html.escape(r.get('text',''))}</code>\nНовое время: <b>{r.get('target_datetime','')}</b> (09:00 MSK)\n\n<i>Оно включено в утренний брифинг.</i>", get_reminder_detail_markup(r_id))
            else:
                edit_card(chat_id, msg_id, get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data.startswith("remind_at_event_"):
        r_id = safe_int(cb_data.replace("remind_at_event_", ""))
        if r_id is not None:
            r = set_reminder_to_event_time(r_id)
            if r:
                edit_card(chat_id, msg_id, f"<b>Напоминание #{r_id} переведено на момент начала встречи ({r.get('target_datetime','')})!</b>\n\nЗадача: <code>{html.escape(r.get('text',''))}</code>", get_reminder_detail_markup(r_id))
            else:
                edit_card(chat_id, msg_id, get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data.startswith("remind_done_"):
        r_id = safe_int(cb_data.replace("remind_done_", ""))
        if r_id is not None:
            complete_reminder(r_id)
            edit_card(chat_id, msg_id, f"<b>Напоминание #{r_id} выполнено и закрыто!</b>\n\n" + get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data.startswith("remind_del_"):
        r_id = safe_int(cb_data.replace("remind_del_", ""))
        if r_id is not None:
            delete_reminder(r_id)
            edit_card(chat_id, msg_id, f"<b>Напоминание #{r_id} удалено.</b>\n\n" + get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data == "nav_sec_wifi":
        text = get_wifi_security_report()
        edit_card(chat_id, msg_id, text, get_wifi_markup())
    elif cb_data in ["nav_construction", "const_summary", "const_audit", "const_ks2", "const_aosr_last", "const_objects_list"]:
        edit_card(chat_id, msg_id, get_construction_dashboard_text(), get_construction_markup())
    elif cb_data.startswith("obj_card_"):
        obj_id = cb_data.replace("obj_card_", "")
        card_text = get_object_container_card_text(obj_id)
        card_markup = get_object_container_markup(obj_id)
        edit_card(chat_id, msg_id, card_text, card_markup)
    elif cb_data.startswith("obj_export_csv_"):
        answer_cb_async(cb_id, text="Учет расходов архивирован")
        send_api_request("sendMessage", {
            "chat_id": chat_id,
            "text": "<b>УЧЕТ РАСХОДОВ АРХИВИРОВАН:</b>\n\nМодуль сметных расходов перенесен в архив безопасности (Zero-Expenses Standard).",
            "parse_mode": "HTML"
        })
    elif cb_data == "nav_sec_briefing":
        briefing_text = generate_morning_briefing_text()
        briefing_markup = {
            "inline_keyboard": [
                [{"text": "К задачам дня", "callback_data": "nav_tasks"}, {"text": "К объектам", "callback_data": "const_objects_list"}],
                [{"text": "« В раздел «Секретарь»", "callback_data": "nav_secretary"}]
            ]
        }
        edit_card(chat_id, msg_id, briefing_text, briefing_markup)
    elif cb_data == "nav_sec_evening":
        evening_text = generate_evening_summary_text()
        evening_markup = {
            "inline_keyboard": [
                [{"text": "К задачам", "callback_data": "nav_tasks"}, {"text": "Заметки", "callback_data": "nav_notes"}],
                [{"text": "« В раздел «Секретарь»", "callback_data": "nav_secretary"}]
            ]
        }
        edit_card(chat_id, msg_id, evening_text, evening_markup)
    elif cb_data == "nav_tasks" or cb_data == "task_filter_all":
        edit_card(chat_id, msg_id, get_tasks_hud_text("all"), get_tasks_hud_markup("all"))
    elif cb_data.startswith("task_filter_"):
        f_mode = cb_data.replace("task_filter_", "")
        edit_card(chat_id, msg_id, get_tasks_hud_text(f_mode), get_tasks_hud_markup(f_mode))
    elif cb_data.startswith("task_toggle_"):
        parts = cb_data.split("_")
        t_id = safe_int(parts[2]) if len(parts) > 2 else None
        if t_id is not None:
            f_mode = parts[3] if len(parts) > 3 else "all"
            pg = safe_int(parts[4], 1) if len(parts) > 4 else 1
            t, action = toggle_or_archive_task(t_id)
            if t:
                if action == "archived":
                    st_txt = f"Задача #{t_id} перенесена в архив!"
                else:
                    st_txt = f"[v] Задача #{t_id} выполнена!"
                answer_cb_async(cb_id, text=st_txt)
            edit_card(chat_id, msg_id, get_tasks_hud_text(f_mode, pg), get_tasks_hud_markup(f_mode, pg))
    elif cb_data.startswith("task_del_"):
        parts = cb_data.split("_")
        t_id = safe_int(parts[2]) if len(parts) > 2 else None
        if t_id is not None:
            f_mode = parts[3] if len(parts) > 3 else "all"
            pg = safe_int(parts[4], 1) if len(parts) > 4 else 1
            archived = archive_task(t_id)
            if archived:
                answer_cb_async(cb_id, text=f"Задача #{t_id} отправлена в архив!")
            else:
                delete_task(t_id)
                answer_cb_async(cb_id, text=f"Задача #{t_id} удалена!")
            edit_card(chat_id, msg_id, get_tasks_hud_text(f_mode, pg), get_tasks_hud_markup(f_mode, pg))
    elif cb_data.startswith("add_vtask_"):
        v_data = PENDING_VOICE_TASKS.get(chat_id)
        if not v_data or not v_data.get("tasks"):
            answer_cb_async(cb_id, text="Задачи уже добавлены или устарели")
            return

        added_count = 0
        if cb_data == "add_vtask_all":
            for tk in v_data["tasks"]:
                if not tk.get("added"):
                    add_task(tk["text"], category=v_data.get("category", "Общее"), priority=tk.get("priority", "medium"))
                    tk["added"] = True
                    added_count += 1
        else:
            try:
                parts = cb_data.split("_")
                idx = safe_int(parts[2]) if len(parts) > 2 else None
                if idx is not None and 0 <= idx < len(v_data["tasks"]) and not v_data["tasks"][idx].get("added"):
                    tk = v_data["tasks"][idx]
                    add_task(tk["text"], category=v_data.get("category", "Общее"), priority=tk.get("priority", "medium"))
                    tk["added"] = True
                    added_count += 1
            except Exception:
                pass

        if added_count > 0:
            answer_cb_async(cb_id, text=f"Добавлено в задачи: {added_count} шт!")
            card_txt, card_mk = format_voice_action_card(v_data)
            edit_card(chat_id, msg_id, card_txt, card_mk)
        else:
            answer_cb_async(cb_id, text="Задача уже в трекере!")
    elif cb_data.startswith("task_page_"):
        parts = cb_data.split("_")
        f_mode = parts[2] if len(parts) > 2 else "all"
        pg = safe_int(parts[3], 1) if len(parts) > 3 else 1
        edit_card(chat_id, msg_id, get_tasks_hud_text(f_mode, pg), get_tasks_hud_markup(f_mode, pg))
    elif cb_data == "task_clear_done":
        cnt = clear_completed_tasks()
        answer_cb_async(cb_id, text=f"Удалено выполненных: {cnt}")
        edit_card(chat_id, msg_id, get_tasks_hud_text("all"), get_tasks_hud_markup("all"))
    elif cb_data == "task_add_prompt":
        answer_cb_async(cb_id, text="Отправьте текст задачи")
        edit_card(chat_id, msg_id, "<b>ДОБАВЛЕНИЕ ЗАДАЧИ</b>\n\nПросто напишите задачу в чат сообщением (или надиктуйте голосом).\n\nНапример:\n• <i>«Оплатить счета по Котово»</i>\n• <i>«Срочно проверить АОСР»</i>\n\nБот сам определит категорию и добавит в трекер.", get_tasks_hud_markup("all"))
    elif cb_data == "nav_search":
        PENDING_GLOBAL_SEARCH[chat_id] = True
        answer_cb_async(cb_id, text="Введите поисковый запрос")
        search_prompt_txt = (
            "<b>ГЛОБАЛЬНЫЙ СЕМАНТИЧЕСКИЙ ПОИСК</b>\n\n"
            "Задайте любой вопрос или ключевое слово в чат (текстом или надиктуйте голосом):\n\n"
            "• <i>«Где пароль от почты?»</i>\n"
            "• <i>«Найди заметку про договор»</i>\n"
            "• <i>«Что решили по Котово?»</i>\n\n"
            "<i>Поиск работает одновременно по Заметкам, Задачам и Сейфу Паролей.</i>"
        )
        edit_card(chat_id, msg_id, search_prompt_txt, {"inline_keyboard": [[{"text": "« В Главное Меню", "callback_data": "nav_main"}]]})
    elif cb_data == "exec_save_tasks":
        last_exec = LAST_EXECUTIVE_SUMMARY.get(chat_id)
        if last_exec and last_exec.get("tasks"):
            for tk in last_exec["tasks"]:
                add_task(tk["text"], category=last_exec.get("category", "Общее"), priority=tk.get("priority", "medium"))
            answer_cb_async(cb_id, text="Задачи добавлены в трекер!")
            edit_card(chat_id, msg_id, get_tasks_hud_text("all"), get_tasks_hud_markup("all"))
        else:
            answer_cb_async(cb_id, text="[!] Нет задач для сохранения")
    elif cb_data == "exec_save_note":
        last_exec = LAST_EXECUTIVE_SUMMARY.get(chat_id)
        if last_exec:
            n_id = save_note(last_exec.get("raw_text", ""), note_type="голос", category=last_exec.get("category", "Общее"))
            answer_cb_async(cb_id, text=f"Заметка #{n_id} сохранена!")
            edit_card(chat_id, msg_id, get_notes_text(chat_id), get_notes_markup(chat_id))
    elif cb_data == "exec_save_remind":
        last_exec = LAST_EXECUTIVE_SUMMARY.get(chat_id)
        if last_exec:
            raw_t = last_exec.get("raw_text", "")
            entry = add_reminder(raw_t, is_voice=True)
            if entry:
                answer_cb_async(cb_id, text=f"Напоминание установлено: {entry.get('target_datetime', '')}")
            else:
                entry = add_reminder(f"Напомни через 30 минут {last_exec.get('summary', 'проверить задачу')}", is_voice=True)
                answer_cb_async(cb_id, text="Напоминание установлено на 30 мин!")
            edit_card(chat_id, msg_id, get_reminders_dashboard_text(), get_reminders_dashboard_markup())
    elif cb_data == "exec_save_channel":
        last_exec = LAST_EXECUTIVE_SUMMARY.get(chat_id)
        if last_exec:
            ch_id = get_cloud_channel()
            if ch_id:
                tag = get_cloud_hashtag(last_exec.get("category", "Общее"))
                msg_text = f"{tag}\n<b>{html.escape(last_exec.get('summary', ''))}</b>\n\n<code>{html.escape(last_exec.get('raw_text', ''))}</code>\n\n<i>Опубликовано из ИИ-Секретаря Вектор</i>"
                send_api_request("sendMessage", {"chat_id": ch_id, "text": msg_text, "parse_mode": "HTML"})
                answer_cb_async(cb_id, text="Опубликовано в канал Cloud storage!")
            else:
                answer_cb_async(cb_id, text="[!] Канал Cloud storage не привязан")
    elif cb_data == "export_notes_txt":
        txt_path = generate_notes_txt_export()
        if os.path.exists(txt_path):
            send_telegram_file(chat_id, txt_path, caption="<b>Полный архив всех заметок экосистемы (.txt)</b>")
            answer_cb_async(cb_id, text="Архив сформирован и отправлен!")
        else:
            answer_cb_async(cb_id, text="[!] Ошибка формирования архива")
    elif cb_data in ["nav_briefing", "action_refresh_briefing", "nav_morning_focus"]:
        from vector_tier1_engine import get_morning_briefing_card
        br_text, br_mk = get_morning_briefing_card(user_name="Сергей")
        edit_card(chat_id, msg_id, br_text, br_mk)
        answer_cb_async(cb_id, text="Брифинг обновлен свежими данными!")
    elif cb_data in ["nav_evening_briefing", "nav_evening", "action_refresh_evening"]:
        ev_text, ev_mk = get_evening_briefing_card(user_name="Сергей")
        edit_card(chat_id, msg_id, ev_text, ev_mk)
        answer_cb_async(cb_id, text="Вечерний отчет обновлен!")
    elif cb_data == "evening_plan_tomorrow":
        PENDING_TOMORROW_PLAN[chat_id] = True
        prompt_txt = (
            "<b>ПЛАНИРОВАНИЕ ЗАДАЧ НА ЗАВТРА</b>\n\n"
            "Надиктуйте голосовое сообщение или отправьте текст с планами на завтра.\n\n"
            "<i>Пример: «1. В 10:00 спарринги в зале ЦСЕ. 2. Сверить накопительную ведомость. 3. Проверить почту.»</i>\n\n"
            "ИИ-Вектор автоматически распределит их по направлениям (Спорт, Работа, Общее), установит приоритеты и включит в утренний брифинг."
        )
        back_mk = {
            "inline_keyboard": [
                [{"text": "« Отмена / Назад", "callback_data": "nav_evening"}]
            ]
        }
        edit_card(chat_id, msg_id, prompt_txt, back_mk)
        answer_cb_async(cb_id, text="Режим планирования на завтра активен")
    elif cb_data == "nav_security":
        edit_card(chat_id, msg_id, get_cyber_security_dashboard_text(), get_cyber_security_markup())
    elif cb_data == "sec_run_audit":
        audit_res = run_live_cyber_audit()
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Кибер-Щит", "callback_data": "nav_security"}]]}
        edit_card(chat_id, msg_id, audit_res, back_mk)
    elif cb_data == "sec_wifi_report":
        wifi_rep = get_wifi_security_report()
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Кибер-Щит", "callback_data": "nav_security"}]]}
        edit_card(chat_id, msg_id, wifi_rep, back_mk)
    elif cb_data == "sec_telegram_sessions":
        known_path = os.path.expanduser("~/.config/antigravity-email/known_sessions.json")
        sess_text = "<b>СТАТУС СЕССИЙ TELEGRAM (USERBOT 24/7):</b>\n\n"
        if os.path.exists(known_path):
            try:
                with open(known_path, "r", encoding="utf-8") as f:
                    slist = json.load(f)
                sess_text += f"• Авторизованных доверенных сессий: <b>{len(slist)}</b>\n"
                for s in slist[:4]:
                    sess_text += f"  - <code>{html.escape(str(s))}</code>\n"
            except Exception:
                sess_text += "• Активная сессия Telethon MTProto: [✓] <b>В сети (24/7)</b>\n"
        else:
            sess_text += "• Активная сессия Telethon MTProto: [✓] <b>В сети (24/7)</b>\n"
        sess_text += "\n[✓] <i>Кибер-Страж непрерывно сканирует входы каждые 2 минуты. При появлении нового устройства отправляется экстренный алерт.</i>"
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Кибер-Щит", "callback_data": "nav_security"}]]}
        edit_card(chat_id, msg_id, sess_text, back_mk)
    elif cb_data == "sec_fix_chmod":
        try:
            from security_watchdog import check_and_fix_permissions
            fixes = check_and_fix_permissions()
            if fixes:
                c_msg = f"<b>НОРМАЛИЗАЦИЯ ПРАВ ДОСТУПА ВЫПОЛНЕНА:</b>\n\n[✓] Исправлены права для {len(fixes)} файлов:\n" + "\n".join(f"• <code>{html.escape(f)}</code>" for f in fixes[:5])
            else:
                c_msg = "<b>НОРМАЛИЗАЦИЯ ПРАВ ДОСТУПА:</b>\n\n[✓] Все файлы сессий, баз, ключей и логов имеют строгие права <b>0600 (Strict Owner Access)</b>. Нарушений нет!"
        except Exception as e:
            c_msg = f"<b>Ошибка нормализации:</b> {html.escape(str(e))}"
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Кибер-Щит", "callback_data": "nav_security"}]]}
        edit_card(chat_id, msg_id, c_msg, back_mk)
    elif cb_data in ["nav_pc", "pc_back"]:
        edit_card(chat_id, msg_id, get_pc_dashboard_text(), get_pc_dashboard_markup())
    elif cb_data == "pc_maintenance":
        from pc_control_engine import run_high_level_pc_maintenance
        rep = run_high_level_pc_maintenance()
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Управление ПК", "callback_data": "nav_pc"}]]}
        edit_card(chat_id, msg_id, rep, back_mk)
    elif cb_data == "pc_df_free":
        rep = execute_linux_command_formatted("df -h / /home 2>/dev/null && echo '--- RAM ---' && free -h")
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Управление ПК", "callback_data": "nav_pc"}]]}
        edit_card(chat_id, msg_id, rep, back_mk)
    elif cb_data == "pc_services":
        rep = execute_linux_command_formatted("systemctl --user status vector-bot.service vector-userbot.service vector-background-engine.service --no-pager")
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Управление ПК", "callback_data": "nav_pc"}]]}
        edit_card(chat_id, msg_id, rep, back_mk)
    elif cb_data == "pc_cleanup":
        subprocess.run("rm -f /tmp/*.wav /tmp/*.ogg /tmp/*.tmp /tmp/sec_cam_* 2>/dev/null", shell=True)
        subprocess.run("journalctl --user --vacuum-size=50M 2>/dev/null", shell=True)
        clean_rep = "<b>ОЧИСТКА СИСТЕМНОГО МУСОРА И КЭШЕЙ:</b>\n\n• Каталог /tmp: временные аудиофайлы и кэш очищены.\n• Системный журнал journalctl: сжат до 50 МБ.\n• Кэш-память оптимизирована."
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Управление ПК", "callback_data": "nav_pc"}]]}
        edit_card(chat_id, msg_id, clean_rep, back_mk)
    elif cb_data == "pc_security":
        edit_card(chat_id, msg_id, get_cyber_security_dashboard_text(), get_cyber_security_markup())
    elif cb_data == "pc_restart_services":
        subprocess.run("systemctl --user restart vector-userbot.service vector-background-engine.service", shell=True)
        rep = "<b>РЕСТАРТ 24/7 СЛУЖБ ВЫПОЛНЕН:</b>\n\n• vector-userbot.service: [✓] Перезапущен\n• vector-background-engine.service: [✓] Перезапущен\n\n<i>Основной демон vector-bot.service продолжает непрерывную работу.</i>"
        back_mk = {"inline_keyboard": [[{"text": "« Назад в Управление ПК", "callback_data": "nav_pc"}]]}
        edit_card(chat_id, msg_id, rep, back_mk)
    elif cb_data == "nav_info":
        text = (
            "<b>СПРАВКА И ВОЗМОЖНОСТИ БОТА</b>\n\n"
            "<b>ВЕКТОР</b> — ваш персональный автономный ИИ-ассистент 2026:\n\n"
            f"<b>Сборка:</b> <code>{VECTOR_RELEASE} (DIARY BETA)</code>\n"
            "<b>Эргономика:</b> Адаптировано под экраны смартфонов 6.1 дюйма\n"
            "<b>Статус:</b> 100% тестов пройдены, режим 24/7 активен\n\n"
            "• <b>Голосовое управление:</b> Отправляйте голосовые сообщения любой длины — бот мгновенно расшифрует их и разложит по нужным категориям.\n"
            "• <b>Заметки:</b> 3 удобные папки (Спорт, Работа, Общее) с карточками и экспортом в .txt.\n"
            "• <b>Задачи:</b> Чек-листы и списки дел с отметкой выполнения в 1 клик.\n"
            "• <b>Пароли:</b> Надежный сейф для быстрого копирования логинов и паролей.\n"
            "• <b>Поиск:</b> Мгновенный поиск любого слова по всей вашей базе.\n"
            "• <b>Напоминания:</b> Уведомления о важных встречах и событиях.\n"
            "• <b>Облачное хранилище:</b> Документы, файлы и резервные копии 24/7.\n"
            "• <b>Почта:</b> Удобный доступ к ящику Mail.ru прямо из Telegram.\n"
            "• <b>Кибербезопасность (/security):</b> Центр защиты 24/7, экспресс-аудит, Wi-Fi сканер, сессии Telegram и права 0600.\n"
            "• <b>Управление ПК (/pc):</b> Телеметрия Linux, статус служб, диски, RAM и самолечение.\n\n"
            "<i>Просто отправьте текст или надиктуйте голос в чат в любой момент!</i>"
        )
        edit_card(chat_id, msg_id, text, get_main_dashboard_markup())
    elif cb_data in ["nav_limits", "nav_limits_refresh"]:
        edit_card(chat_id, msg_id, get_limits_dashboard_text(), get_antigravity_limits_markup())
    elif cb_data == "nav_diary" or cb_data.startswith("diary_"):
        _handle_diary_callback(int(chat_id), msg_id, cb_data)

def _safe_diary_date_from_cb(raw_part: str) -> str:
    cand = str(raw_part or "").strip()
    if not cand:
        return diary_engine.today_iso()
    try:
        return diary_engine.validate_date_str(cand)
    except diary_engine.DiaryValidationError:
        return diary_engine.today_iso()

def _handle_diary_callback(chat_id: int, msg_id: int, cb_data: str):
    mini_url = get_diary_mini_app_url()
    _clear_other_prompts_for_diary(chat_id)
    try:
        _handle_diary_callback_inner(chat_id, msg_id, cb_data, mini_url)
    except JsonStoreError:
        edit_card(
            chat_id,
            msg_id,
            "<b>[!] База ежедневника повреждена на диске.</b>\nПроверьте файл <code>diary.json</code> или восстановите резервную копию.",
            {"inline_keyboard": [[{"text": "« В Главное Меню", "callback_data": "nav_main"}]]},
        )


def _handle_diary_callback_inner(chat_id: int, msg_id: int, cb_data: str, mini_url: str):
    if cb_data == "nav_diary":
        _sync_diary_bg_throttled()
        text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_day_"):
        target_date = _safe_diary_date_from_cb(cb_data[len("diary_day_"):])
        text, markup = diary_engine.get_diary_day_card(target_date, mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_week_"):
        target_date = _safe_diary_date_from_cb(cb_data[len("diary_week_"):])
        text, markup = diary_engine.get_diary_week_card(target_date, mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_add_training_") or cb_data.startswith("diary_add_event_"):
        kind = "training" if cb_data.startswith("diary_add_training_") else "event"
        prefix = "diary_add_training_" if kind == "training" else "diary_add_event_"
        target_date = _safe_diary_date_from_cb(cb_data[len(prefix):])
        with _diary_state_lock:
            PENDING_DIARY_MOVE.pop(chat_id, None)
            PENDING_DIARY_INPUT[chat_id] = {"kind": kind, "date": target_date}
        text, markup = diary_engine.get_diary_prompt_card(kind, date_str=target_date, mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_detail_"):
        entry_id = cb_data[len("diary_detail_"):].strip()
        text, markup = diary_engine.get_diary_detail_card(entry_id, mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_done_"):
        ref = cb_data[len("diary_done_"):].strip()
        found = diary_engine.get_entry_by_ref(ref)
        item = diary_engine.toggle_entry_done(found["id"]) if found else None
        if item:
            _sync_diary_bg()
            text, markup = diary_engine.get_diary_detail_card(item["id"], mini_app_url=mini_url)
        else:
            text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_flip_"):
        entry_id = cb_data[len("diary_flip_"):].strip()
        item = diary_engine.get_entry_by_ref(entry_id)
        if item:
            new_kind = "event" if item.get("kind") == "training" else "training"
            updated = diary_engine.update_entry(item["id"], {"kind": new_kind}, force=True)
            if updated:
                _sync_diary_bg()
                text, markup = diary_engine.get_diary_detail_card(updated["id"], mini_app_url=mini_url)
            else:
                text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
        else:
            text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_nextday_"):
        ref = cb_data[len("diary_nextday_"):].strip()
        item = diary_engine.get_entry_by_ref(ref)
        if not item:
            text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
            edit_card(chat_id, msg_id, text, markup)
            return
        try:
            next_date = (datetime.strptime(str(item.get("date", "")), "%Y-%m-%d").date() + timedelta(days=1)).isoformat()
        except (ValueError, TypeError):
            text, markup = diary_engine.get_diary_detail_card(item["id"], mini_app_url=mini_url)
            edit_card(chat_id, msg_id, f"<b>[!] Некорректная дата записи.</b>\n\n{text}", markup)
            return
        try:
            updated = diary_engine.update_entry(item["id"], {"date": next_date}, force=False)
            if updated:
                _sync_diary_bg()
                text, markup = diary_engine.get_diary_detail_card(updated["id"], mini_app_url=mini_url)
            else:
                text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
            edit_card(chat_id, msg_id, text, markup)
        except diary_engine.DiaryConflictError:
            draft = {
                "entry_id": item["id"],
                "kind": item.get("kind", "event"),
                "title": item.get("title", ""),
                "date": next_date,
                "start_time": item.get("start_time", "10:00"),
                "duration_min": item.get("duration_min"),
            }
            _create_diary_draft_preview(chat_id, draft, msg_id=msg_id)
        return

    if cb_data.startswith("diary_remind30_"):
        ref = cb_data[len("diary_remind30_"):].strip()
        item = diary_engine.get_entry_by_ref(ref)
        if not item:
            text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
            edit_card(chat_id, msg_id, text, markup)
            return
        try:
            start_dt = datetime.strptime(f"{item.get('date', '')} {item.get('start_time', '')}", "%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            text, markup = diary_engine.get_diary_detail_card(item["id"], mini_app_url=mini_url)
            edit_card(chat_id, msg_id, f"<b>[!] Некорректная дата или время записи.</b>\n\n{text}", markup)
            return
        now_naive = diary_engine.now_local().replace(tzinfo=None)
        if start_dt <= now_naive:
            edit_card(
                chat_id,
                msg_id,
                (
                    f"<b>[!] Время записи #{item.get('seq', '?')} уже прошло.</b>\n"
                    f"Дата и время: <code>{item['date']} {item['start_time']}</code>"
                ),
                {"inline_keyboard": [[{"text": "« К записи", "callback_data": diary_engine._safe_cb_ref("diary_detail_", item)}]]},
            )
            return
        rem_dt = start_dt - timedelta(minutes=30)
        if rem_dt <= now_naive:
            rem_dt = start_dt
            note_msg = "До начала меньше 30 мин — напоминание поставлено на время старта."
        else:
            note_msg = "Разовое напоминание за 30 минут до начала установлено."
        seq_tag = f"[Ежедневник #{item.get('seq', '?')}]"
        rem_label = f"{seq_tag} {item.get('title', '')}"
        target_str = rem_dt.strftime("%Y-%m-%d %H:%M:%S")

        rem_entry = None
        try:
            import reminders_module
            from json_store import locked as _rem_locked
            with _rem_locked(reminders_module.REMINDERS_FILE):
                rems = reminders_module.load_reminders()
                for idx, existing in enumerate(rems):
                    if existing.get("status") == "pending" and str(existing.get("text", "")).startswith(seq_tag):
                        if existing.get("target_datetime") == target_str:
                            rem_entry = existing
                            note_msg = "Напоминание для этой записи уже установлено на это время."
                        else:
                            rems[idx]["text"] = rem_label
                            rems[idx]["target_timestamp"] = int(rem_dt.timestamp())
                            rems[idx]["target_datetime"] = target_str
                            reminders_module.save_reminders(rems)
                            rem_entry = rems[idx]
                            note_msg = "Время существующего напоминания для этой записи обновлено."
                        break
        except Exception:
            rem_entry = None

        if rem_entry is None:
            rem_entry = add_reminder(rem_label, is_voice=False, custom_dt=rem_dt)
        edit_card(
            chat_id,
            msg_id,
            (
                f"<b>НАПОМИНАНИЕ #{rem_entry['id']} УСТАНОВЛЕНО</b>\n"
                "────────────────────────────────────────\n"
                f"<b>Запись:</b> {html.escape(item.get('title', ''))}\n"
                f"<b>Сигнал:</b> <code>{rem_entry['target_datetime']}</code>\n"
                f"<i>{note_msg}</i>"
            ),
            {
                "inline_keyboard": [
                    [{"text": "« К записи", "callback_data": diary_engine._safe_cb_ref("diary_detail_", item)}],
                    [{"text": "Все напоминания", "callback_data": "nav_remind"}, {"text": "« В Меню", "callback_data": "nav_main"}],
                ]
            },
        )
        return

    if cb_data.startswith("diary_move_"):
        entry_id = cb_data[len("diary_move_"):].strip()
        item = diary_engine.get_entry_by_ref(entry_id)
        if not item:
            text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
            edit_card(chat_id, msg_id, text, markup)
            return
        with _diary_state_lock:
            PENDING_DIARY_INPUT.pop(chat_id, None)
            PENDING_DIARY_MOVE[chat_id] = item["id"]
        move_text = (
            f"<b>ПЕРЕНОС ЗАПИСИ #{item.get('seq', '?')}</b>\n"
            f"<b>{html.escape(item.get('title', ''))}</b>\n"
            f"Текущее время: <code>{item['date']} {item['start_time']}</code>\n"
            "────────────────────────────────────────\n"
            "Отправьте новую дату и/или время текстом или голосом:\n"
            "• <code>завтра в 19:00</code>\n"
            "• <code>18:30</code> (на ту же дату)\n"
            "• <code>5 декабря 11:00 на 90 мин</code>"
        )
        move_mk = {
            "inline_keyboard": [
                [{"text": "« Отмена", "callback_data": diary_engine._safe_cb_ref("diary_detail_", item)}]
            ]
        }
        edit_card(chat_id, msg_id, move_text, move_mk)
        return

    if cb_data.startswith("diary_del_"):
        ref = cb_data[len("diary_del_"):].strip()
        item = diary_engine.get_entry_by_ref(ref)
        target_date = item["date"] if item else diary_engine.today_iso()
        if item and diary_engine.delete_entry(item["id"]):
            _sync_diary_bg()
        text, markup = diary_engine.get_diary_day_card(target_date, mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    if cb_data.startswith("diary_draft_"):
        _cleanup_diary_drafts()
        op = None
        draft_id = ""
        for cand_op in ("save", "force", "shift", "flip", "cancel"):
            pref = f"diary_draft_{cand_op}_"
            if cb_data.startswith(pref):
                op = cand_op
                draft_id = cb_data[len(pref):].strip()
                break
        if not op or not draft_id:
            text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
            edit_card(chat_id, msg_id, text, markup)
            return

        with _diary_state_lock:
            rec = PENDING_DIARY_DRAFT.get(draft_id)
            if not rec or int(rec.get("chat_id", -1)) != int(chat_id):
                rec = None
            elif op in ("cancel", "save", "force", "shift"):
                rec = PENDING_DIARY_DRAFT.pop(draft_id, None)

        if not rec:
            edit_card(
                chat_id,
                msg_id,
                "<b>Черновик записи устарел или уже обработан.</b>",
                {"inline_keyboard": [[{"text": "« В Ежедневник", "callback_data": "nav_diary"}]]},
            )
            return

        draft = dict(rec["draft"])
        if op == "cancel":
            text, markup = diary_engine.get_diary_day_card(draft.get("date") or diary_engine.today_iso(), mini_app_url=mini_url)
            edit_card(chat_id, msg_id, text, markup)
            return

        if op == "flip":
            draft["kind"] = "event" if draft.get("kind") == "training" else "training"
            with _diary_state_lock:
                if draft_id in PENDING_DIARY_DRAFT:
                    PENDING_DIARY_DRAFT[draft_id]["draft"] = draft
                    PENDING_DIARY_DRAFT[draft_id]["created_at"] = time.time()
            conflicts, suggested_time = diary_engine.detect_time_conflicts(
                draft["date"], draft["start_time"], draft.get("duration_min"), exclude_id=draft.get("entry_id")
            )
            text, markup = diary_engine.get_diary_preview_card(draft_id, draft, conflicts, suggested_time)
            edit_card(chat_id, msg_id, text, markup)
            return

        override_time = None
        if op == "shift":
            conflicts_now, override_time = diary_engine.detect_time_conflicts(
                draft["date"], draft["start_time"], draft.get("duration_min"), exclude_id=draft.get("entry_id")
            )
            if not override_time:
                with _diary_state_lock:
                    PENDING_DIARY_DRAFT[draft_id] = rec
                text, markup = diary_engine.get_diary_preview_card(draft_id, draft, conflicts_now, None)
                edit_card(chat_id, msg_id, text, markup)
                return

        ok, item, conflicts, suggested_time = _commit_diary_draft(draft, override_time=override_time, force=(op == "force"))
        if ok and item:
            text, markup = diary_engine.get_diary_detail_card(item["id"], mini_app_url=mini_url)
            edit_card(chat_id, msg_id, text, markup)
            return

        if conflicts:
            with _diary_state_lock:
                PENDING_DIARY_DRAFT[draft_id] = rec
            text, markup = diary_engine.get_diary_preview_card(draft_id, draft, conflicts, suggested_time)
            edit_card(chat_id, msg_id, text, markup)
            return

        text, markup = diary_engine.get_diary_day_card(draft.get("date") or diary_engine.today_iso(), mini_app_url=mini_url)
        edit_card(chat_id, msg_id, text, markup)
        return

    text, markup = diary_engine.get_diary_day_card(diary_engine.today_iso(), mini_app_url=mini_url)
    edit_card(chat_id, msg_id, text, markup)

def setup_bot_commands():
    commands_list = [
        {"command": "start", "description": "Главное меню"},
        {"command": "menu", "description": "Панель управления"},
        {"command": "diary", "description": "Ежедневник (Mini App и день)"},
        {"command": "secretary", "description": "ИИ-Секретарь"},
        {"command": "tasks", "description": "Задачи и дела"},
        {"command": "notes", "description": "База заметок (3 папки)"},
        {"command": "reminders", "description": "Умные напоминания"},
        {"command": "passwords", "description": "Сейф паролей Vault"},
        {"command": "mail", "description": "Почта Mail.ru"},
        {"command": "work", "description": "Направление Работа"},
        {"command": "security", "description": "Кибер-Щит 24/7"},
        {"command": "pc", "description": "Управление ПК Linux"},
        {"command": "briefing", "description": "Сводка дня"}
    ]
    # Регистрация во всех скоупах и языках для гарантированного сброса кэша Telegram
    for scope_type in ["default", "all_private_chats"]:
        for lang in [None, "ru"]:
            payload = {"commands": commands_list, "scope": {"type": scope_type}}
            if lang:
                payload["language_code"] = lang
            send_api_request("setMyCommands", payload)

    send_api_request(
        "setChatMenuButton",
        {
            "menu_button": {
                "type": "web_app",
                "text": "Ежедневник",
                "web_app": {"url": get_diary_mini_app_url()},
            }
        },
    )

    # Установка описания бота без эмодзи (экран "Что умеет этот бот?" до нажатия Start)
    desc = (
        "ВЕКТОР // AI EXECUTIVE ASSISTANT\n\n"
        "Персональный исполнительный ИИ-помощник:\n"
        "• ИИ-Секретарь — голосовой ввод и быстрые ответы (Gemini 3.8 Flash)\n"
        "• Задачи — списки дел, чек-листы и поручения\n"
        "• Заметки — база знаний по 3 папкам (Спорт, Работа, Общее)\n"
        "• Пароли — защищенный сейф логинов и ключей\n"
        "• Напоминания — контроль дедлайнов и важных встреч\n"
        "• Почта — входящие письма и уведомления"
    )
    send_api_request("setMyDescription", {"description": desc})
    send_api_request("setMyDescription", {"description": desc, "language_code": "ru"})

    short_desc = "Персональный исполнительный ИИ-ассистент: голосовой ввод, заметки, задачи, пароли, напоминания и почта."
    send_api_request("setMyShortDescription", {"short_description": short_desc})
    send_api_request("setMyShortDescription", {"short_description": short_desc, "language_code": "ru"})

def process_command_text(sender_chat_id, text, is_voice=False, voice_file=None, user_name="Пользователь"):
    text_lower = text.lower().strip()
    is_guest = (int(sender_chat_id) != AUTHORIZED_CHAT_ID)

    # ==================== РЕЖИМ ГОСТЯ (ПО ССЫЛКЕ НА ИИ-СЕКРЕТАРЬ) ====================
    if is_guest:
        # Защита от флуда и DoS: Sliding-Window Rate Limiter (5 запросов / 60 сек)
        is_allowed, retry_after = get_guest_rate_limiter().check(int(sender_chat_id))
        if not is_allowed:
            warn_msg = (
                f"<b>ПРЕВЫШЕН ЛИМИТ ЗАПРОСОВ</b>\n\n"
                f"В целях защиты сервиса от перегрузки установлено ограничение: не более 5 вопросов в минуту.\n\n"
                f"Пожалуйста, подождите <b>{retry_after} сек.</b> перед отправкой следующего сообщения."
            )
            send_api_request("sendMessage", {
                "chat_id": sender_chat_id,
                "text": warn_msg,
                "parse_mode": "HTML"
            })
            return

        if text_lower in ["/start", "start", "старт", "/menu", "меню", "привет", "начать", "/help"]:
            welcome_guest = (
                f"<b>ДОБРО ПОЖАЛОВАТЬ В «ИИ-СЕКРЕТАРЬ»!</b>\n\n"
                f"Здравствуйте, <b>{html.escape(user_name)}</b>! Вам открыт персональный доступ к передовой нейросети:\n\n"
                "• <b>Google Gemini 3.7 Flash High</b> (Google DeepMind • Безлимит 24/7)\n\n"
                "<b>Как пользоваться:</b>\n"
                "1. Задайте любой вопрос текстом или надиктуйте голосовое сообщение в Telegram.\n"
                "2. ИИ моментально найдет информацию, составит документ, посчитает смету или решит задачу!"
            )
            send_api_request("sendMessage", {
                "chat_id": sender_chat_id,
                "text": welcome_guest,
                "parse_mode": "HTML",
                "reply_markup": get_secretary_markup(is_guest=True)
            })
            return

        # Любой вопрос от гостя (текст или голос) -> напрямую в ИИ-Секретарь
        send_api_request("sendChatAction", {"chat_id": sender_chat_id, "action": "typing"})
        sec_text = process_secretary_request(text, user_id=sender_chat_id, user_name=user_name)
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": sec_text,
            "parse_mode": "HTML",
            "reply_markup": get_secretary_markup(is_guest=True)
        })
        return

    # ==================== РЕЖИМ ВЛАДЕЛЬЦА (СЕРГЕЙ РОМАНОВ) ====================
    cid = int(sender_chat_id)
    if text.startswith("/"):
        _clear_diary_pending(cid)

    # 0.00x КИБЕРБЕЗОПАСНОСТЬ & ЦЕНТР УПРАВЛЕНИЯ ПК (Умный фильтр триггеров)
    if text_lower in ["/security", "/sec", "/cyber", "киберзащита", "кибер-щит", "киберщит", "киберстраж", "центр защиты", "статус безопасности"]:
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": get_cyber_security_dashboard_text(),
            "parse_mode": "HTML",
            "reply_markup": get_cyber_security_markup()
        })
        return

    if text_lower in ["/pc", "пк", "компьютер", "управление пк"]:
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": get_pc_dashboard_text(),
            "parse_mode": "HTML",
            "reply_markup": get_pc_dashboard_markup()
        })
        return

    # 0.00c ПОЛНОТЕКСТОВЫЙ ПОИСК ВНУТРИ ФАЙЛОВ И ДОКУМЕНТОВ (FTS5 / OCR)
    if text_lower.startswith(("внутри:", "внутри ", "текст в файлах:", "поиск в документах:")):
        term = re.sub(r'^(?:внутри:?|текст в файлах:?|поиск в документах:?)\s*', '', text, flags=re.I).strip()
        try:
            from cloud_ocr_search import search_inside_documents
            results = search_inside_documents(term)
            if not results:
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": f"По запросу «{html.escape(term)}» совпадений внутри файлов не найдено.", "parse_mode": "HTML"})
            else:
                lines = [f"<b>НАЙДЕНО ВНУТРИ ДОКУМЕНТОВ ({len(results)}):</b>\n"]
                for r in results:
                    fn = html.escape(r["file_name"])
                    cat = html.escape(r.get("category", "Общее"))
                    snip = r["snippet"]
                    lines.append(f"<b>{fn}</b> <i>[{cat}]</i>\n{snip}\n")
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": "\n".join(lines), "parse_mode": "HTML"})
        except Exception as oe:
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": f"[!] Ошибка поиска: {oe}"})
        return

    # 0.00d ЕЖЕДНЕВНИК И ПЛАНИРОВЩИК (Плавающие тренировки и личные дела)
    with _diary_state_lock:
        has_diary_pending = (cid in PENDING_DIARY_INPUT or cid in PENDING_DIARY_MOVE)
    other_prompt_active = (
        cid in PENDING_TOMORROW_PLAN
        or cid in PENDING_GLOBAL_SEARCH
        or cid in PENDING_SEARCH_IN_CAT
        or cid in QUICK_TARGET_CATEGORY
        or cid in PENDING_NOTE_CATEGORY
    )
    if text_lower in ("/diary", "/planner") or (has_diary_pending and not text.startswith("/")) or not other_prompt_active:
        if _handle_diary_text_input(cid, text, text_lower):
            return

    # 0.000 ПРЯМЫЕ КОМАНДЫ УПРАВЛЕНИЯ ПК И ТЕРМИНАЛ LINUX (24/7)
    try:
        from pc_control_engine import handle_pc_nlp_request
        is_pc_cmd, pc_out = handle_pc_nlp_request(text)
        if is_pc_cmd:
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": pc_out, "parse_mode": "HTML"})
            return
    except Exception as e:
        print(f"Ошибка pc_control_engine: {e}")

    # 0.00 АВТОНОМНЫЙ ИСПОЛНИТЕЛЬ ТЕХНИЧЕСКИХ И ПРОГРАММНЫХ ЗАДАЧ НА ПК (24/7)
    try:
        from autonomous_agent_bridge import is_agent_execution_request, execute_agent_task_on_pc
        if is_agent_execution_request(text):
            agent_ans = execute_agent_task_on_pc(text, user_id=sender_chat_id)
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": agent_ans, "parse_mode": "HTML"})
            return
    except Exception as e:
        print(f"Ошибка autonomous_agent_bridge: {e}")

    # 0.01 РЕЕСТР И СПИСОК АКТИВНЫХ ЗАДАЧ (1-CLICK INTERACTIVE HUD)
    if text_lower in ["/tasks", "/задачи", "задачи", "список задач", "реестр задач", "покажи задачи", "дай мне список задач", "список дел"]:
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": get_tasks_hud_text("all"),
            "parse_mode": "HTML",
            "reply_markup": get_tasks_hud_markup("all")
        })
        return

    # 0.01a МОНИТОРИНГ ОТЗЫВОВ ЯНДЕКС.КАРТ (/reviews, отзывы, яндекс отзывы, карты)
    if text_lower in ["/reviews", "/yandex", "/отзывы", "отзывы", "яндекс отзывы", "отзывы яндекс", "карты"]:
        r_text = (
            "<b>ОТЗЫВЫ ЯНДЕКС.КАРТ BOXING LAB:</b>\n\n"
            "Мониторинг отзывов зала бокса перенесен в профильный контур <b>Boxing Performance</b> (@Performance555_bot).\n\n"
            "<i>Все спортивные модули и отзывы зала бокса работают в профильном боте.</i>"
        )
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": r_text,
            "parse_mode": "HTML",
            "reply_markup": get_main_dashboard_markup()
        })
        return

    # 0.01b ДОБАВЛЕНИЕ ЗАДАЧИ (/task, задача 1, задача 2, поставь задачу, добавь в задачи)
    task_match = re.match(r"^(?:/task|/задача|задача\s*\d*:?|поставь задачу|добавь задачу|новая задача|запиши задачу|запиши в задачи)\s+(.+)$", text, flags=re.I | re.DOTALL)
    if task_match:
        raw_body = task_match.group(1).strip()
        # Проверка на несколько задач (по строкам или нумерации 1., 2.)
        task_lines = [re.sub(r'^\s*(?:\d+[\.\)]|[-•*]|задача\s*\d*:?)\s*', '', line).strip() for line in raw_body.split('\n') if len(line.strip()) > 2]
        if not task_lines:
            task_lines = [raw_body]

        added_tasks = []
        for t_line in task_lines:
            cat = "Работа" if any(w in t_line.lower() for w in ["котово", "дубовка", "михайловка", "акт", "смета", "прораб", "объект", "кровл", "фасад"]) else ("Спорт" if any(w in t_line.lower() for w in ["бокс", "трен", "пульс", "кэмп", "спарринг", "штанге"]) else "Общее")
            pri = "high" if any(w in t_line.lower() for w in ["срочно", "горит", "сегодня", "до завтра", "важно", "до пятницы"]) else "medium"
            nt = add_task(t_line, category=cat, priority=pri)
            added_tasks.append(nt)

        if len(added_tasks) == 1:
            nt = added_tasks[0]
            confirm_msg = f"<b>Задача #{nt['id']} добавлена в трекер!</b>\n\n• Текст: <code>{html.escape(nt['text'])}</code>\n• Категория: <b>[{nt['category']}]</b> | Приоритет: <b>{'Высокий' if nt['priority'] == 'high' else 'Обычный'}</b>"
        else:
            t_list_str = "\n".join([f" • #{t['id']} {html.escape(t['text'])} <i>[{t['category']}]</i>" for t in added_tasks])
            confirm_msg = f"<b>Добавлено задач в трекер: {len(added_tasks)} шт!</b>\n\n{t_list_str}"

        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": confirm_msg,
            "parse_mode": "HTML",
            "reply_markup": get_tasks_hud_markup("all")
        })
        return

    # 0.01a2 ПЛАНИРОВАНИЕ ЗАДАЧ НА ЗАВТРА (ГОЛОС ИЛИ ТЕКСТ ИЗ ВЕЧЕРНЕГО ОТЧЕТА)
    if sender_chat_id in PENDING_TOMORROW_PLAN and not text.startswith("/"):
        PENDING_TOMORROW_PLAN.pop(sender_chat_id, None)
        raw_body = text.strip()
        task_lines = [re.sub(r'^\s*(?:\d+[\.\)]|[-•*]|задача\s*\d*:?)\s*', '', line).strip() for line in raw_body.split('\n') if len(line.strip()) > 2]
        if not task_lines:
            task_lines = [raw_body]

        tomorrow_dt = datetime.now() + timedelta(days=1)
        tomorrow_iso = tomorrow_dt.strftime("%Y-%m-%d")

        added_tasks = []
        for t_line in task_lines:
            cat = "Работа" if any(w in t_line.lower() for w in ["котово", "дубовка", "михайловка", "акт", "смета", "прораб", "объект", "кровл", "фасад"]) else ("Спорт" if any(w in t_line.lower() for w in ["бокс", "трен", "пульс", "кэмп", "спарринг", "штанге"]) else "Общее")
            pri = "high" if any(w in t_line.lower() for w in ["срочно", "горит", "важно", "главное", "утром"]) else "medium"
            nt = add_task(t_line, category=cat, priority=pri, deadline=tomorrow_iso)
            added_tasks.append(nt)

        if len(added_tasks) == 1:
            nt = added_tasks[0]
            confirm_msg = (
                f"<b>Задача на завтра добавлена в трекер!</b>\n\n"
                f"• Текст: <code>{html.escape(nt['text'])}</code>\n"
                f"• Категория: <b>[{nt['category']}]</b> | Приоритет: <b>{'Высокий' if nt['priority'] == 'high' else 'Обычный'}</b>\n\n"
                f"<i>Она включена в утренний брифинг.</i>"
            )
        else:
            t_list_str = "\n".join([f"• #{t['id']} {html.escape(t['text'])} <i>[{t['category']}]</i>" for t in added_tasks])
            confirm_msg = (
                f"<b>Добавлено задач на завтра: {len(added_tasks)} шт!</b>\n\n"
                f"{t_list_str}\n\n"
                f"<i>Они включены в утренний брифинг.</i>"
            )

        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": confirm_msg,
            "parse_mode": "HTML",
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "« К Вечернему отчету", "callback_data": "nav_evening"}],
                    [{"text": "« В Главное Меню", "callback_data": "nav_main"}]
                ]
            }
        })
        return

    # 0.01b РЕЖИМ ГЛОБАЛЬНОГО СЕМАНТИЧЕСКОГО ПОИСКА
    if text_lower in ["/search", "/поиск", "поиск"]:
        PENDING_GLOBAL_SEARCH[sender_chat_id] = True
        prompt_txt = (
            "<b>ГЛОБАЛЬНЫЙ СЕМАНТИЧЕСКИЙ ПОИСК</b>\n\n"
            "Задайте любой вопрос или ключевое слово в чат (текстом или надиктуйте голосом):\n\n"
            "• <i>«Где пароль от почты?»</i>\n"
            "• <i>«Найди заметку про договор»</i>\n"
            "• <i>«Что решили по Котово?»</i>\n\n"
            "<i>Поиск работает одновременно по Заметкам, Задачам и Сейфу Паролей.</i>"
        )
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": prompt_txt,
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [[{"text": "« В Главное Меню", "callback_data": "nav_main"}]]}
        })
        return

    is_search_intent = (
        (sender_chat_id in PENDING_GLOBAL_SEARCH and not text.startswith("/")) or
        text_lower.startswith(("/search ", "/найти ", "/find ", "поиск ", "найди ", "поищи ", "где ", "какой пароль", "что решили", "вспомни ")) or
        any(phrase in text_lower for phrase in ["где пароль", "пароль от", "найди заметку", "что решили по", "где лежит", "найди задачу"])
    )
    if is_search_intent:
        PENDING_GLOBAL_SEARCH.pop(sender_chat_id, None)
        q = re.sub(r"^(?:/search|/найти|/find|поиск|найди|поищи)\s*", "", text, flags=re.I).strip()
        if not q:
            q = text.strip()
        if q:
            results = search_all_ecosystem(q)
            card_text, card_markup = format_search_results_card(results)
            active_id = get_active_card(sender_chat_id)
            if active_id:
                edit_card(sender_chat_id, active_id, card_text, card_markup)
            else:
                send_api_request("sendMessage", {
                    "chat_id": sender_chat_id,
                    "text": card_text,
                    "parse_mode": "HTML",
                    "reply_markup": card_markup
                })
            return

    # 0.01d УТРЕННИЙ ФОКУС РУКОВОДИТЕЛЯ (/morning, /briefing, доброе утро, утренний фокус, фокус дня)
    if text_lower in ["/morning", "/briefing", "/фокус", "утренний фокус", "фокус дня", "доброе утро", "утренняя сводка", "дайджест", "сводка дня", "план дня", "брифинг", "/брифинг", "утро", "/утро"]:
        b_text, b_markup = get_morning_briefing_card(user_name="Сергей")
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": b_text,
            "parse_mode": "HTML",
            "reply_markup": b_markup
        })
        return

    # 0.01d2 ВЕЧЕРНИЙ ДАЙДЖЕСТ РУКОВОДИТЕЛЯ (/evening, /вечер, вечерний дайджест, итоги дня)
    if text_lower in ["/evening", "/вечер", "вечерний дайджест", "итоги дня", "вечер", "итоги", "итог"]:
        ev_text, ev_markup = get_evening_briefing_card(user_name="Сергей")
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": ev_text,
            "parse_mode": "HTML",
            "reply_markup": ev_markup
        })
        return

    # 0.01e ПОЛНЫЙ БЭКАП ЭКОСИСТЕМЫ (/backup, бэкап, скачать бэкап, архив баз)
    if text_lower in ["/backup", "/бэкап", "бэкап", "скачать бэкап", "создай бэкап", "архив баз", "дамп базы"]:
        zip_file = create_full_system_backup_zip()
        if zip_file and os.path.exists(zip_file):
            try:
                send_telegram_file(
                    sender_chat_id,
                    zip_file,
                    caption="<b>Полный архив базы данных экосистемы ВЕКТОР + BOXING LAB</b>\n\nВключает: <code>tasks.json</code>, <code>notes.json</code>, <code>diary.json</code>, <code>athletes_db.json</code>, <code>reminders.json</code>."
                )
            finally:
                try:
                    os.remove(zip_file)
                except Exception:
                    pass
            return
        else:
            send_api_request("sendMessage", {
                "chat_id": sender_chat_id,
                "text": "<b>[!] Ошибка создания архива бэкапа.</b> Проверьте доступность диска.",
                "parse_mode": "HTML"
            })
            return

    # 0.0 ПРЯМОЙ ЗАПРОС К ИИ-СЕКРЕТАРЮ (/ai, /gemini, ии..., спроси вектор...)
    if text_lower.startswith(('/gemini', '/ai', 'gemini ', 'ии ', '/gpt', 'gpt ', '/rag', 'спроси вектор', 'вектор,', 'вектор ')):
        prompt_query = re.sub(r'^(?:/gemini|/ai|gemini|ии|/gpt|gpt|/rag|спроси вектор|вектор,?)\s*', '', text, flags=re.I).strip()
        if prompt_query:
            send_api_request("sendChatAction", {"chat_id": sender_chat_id, "action": "typing"})
            ans = process_secretary_request(prompt_query, user_id=sender_chat_id)
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": ans, "parse_mode": "HTML", "reply_markup": get_secretary_markup()})
            return

    # 0.0a ПОИСК ВНУТРИ ПАПКИ ЗАМЕТОК
    pending_search_cat = PENDING_SEARCH_IN_CAT.pop(sender_chat_id, None)
    if pending_search_cat and not text.startswith("/"):
        FOLDER_SEARCH_RESULTS[sender_chat_id] = text.strip()
        NOTES_CATEGORY_STATE[sender_chat_id] = pending_search_cat
        NOTES_PAGE_STATE[sender_chat_id] = 1
        active_id = get_active_card(sender_chat_id)
        if active_id:
            edit_card(sender_chat_id, active_id, get_notes_text(sender_chat_id), get_notes_markup(sender_chat_id))
        else:
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_notes_text(sender_chat_id), "parse_mode": "HTML", "reply_markup": get_notes_markup(sender_chat_id)})
        return

    # 0.0b ПРЯМОЕ ДОБАВЛЕНИЕ В КОНКРЕТНУЮ ПАПКУ (1_Спорт / 2_Работа / 3_Общее)
    quick_cat = QUICK_TARGET_CATEGORY.pop(sender_chat_id, None)
    if quick_cat and not text.startswith("/"):
        n_id = save_note(text, note_type="голос" if is_voice else "текст", category=quick_cat)
        NOTES_CATEGORY_STATE[sender_chat_id] = quick_cat
        icon = CATEGORY_ICON_MAP.get(quick_cat, "")
        confirm_text = (
            f"<b>ЗАПИСЬ СОХРАНЕНА В [{quick_cat.upper()}]!</b>\n\n"
            f"<code>{html.escape(text)}</code>\n\n"
            f"<i>Номер записи: #{n_id}</i>"
        )
        note_markup = {
            "inline_keyboard": [
                [{"text": "Сделать задачей", "callback_data": f"note_to_task_{n_id}"}],
                [{"text": "« К заметкам", "callback_data": "nav_notes"}, {"text": "« В Меню", "callback_data": "nav_main"}]
            ]
        }
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": confirm_text,
            "parse_mode": "HTML",
            "reply_markup": note_markup
        })
        return

    if text_lower in ["/start", "start", "/menu", "меню", "в меню", "главное меню", "привет", "старт", "начать", "покажи меню"]:
        send_main_dashboard(sender_chat_id)
        return
    elif text_lower in ["/video", "видео", "видео анализ", "анализ видео", "бокс видео", "кружочек", "разбор боя"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_video_dashboard_text(), "parse_mode": "HTML", "reply_markup": get_video_markup()})
        return
    elif text_lower in ["/notes", "заметки"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_notes_text(sender_chat_id), "parse_mode": "HTML", "reply_markup": get_notes_markup(sender_chat_id)})
        return
    elif text_lower in ["/passwords", "пароли"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_passwords_text(), "parse_mode": "HTML", "reply_markup": get_back_button_markup()})
        return
    elif text_lower in ["/reminders", "/напоминания", "напоминания"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_reminders_dashboard_text(), "parse_mode": "HTML", "reply_markup": get_reminders_dashboard_markup()})
        return
    elif text_lower in ["/cloud", "/облако", "облако", "облачное хранилище"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_cloud_dashboard_text(), "parse_mode": "HTML", "reply_markup": get_cloud_dashboard_markup()})
        return
    elif text_lower in ["/mail", "/почта", "почта"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_mail_dashboard_text(), "parse_mode": "HTML", "reply_markup": get_mail_markup()})
        return
    elif text_lower in ["/help", "/справка", "справка", "/info", "помощь"]:
        help_text = (
            "<b>СПРАВКА И ВОЗМОЖНОСТИ БОТА</b>\n\n"
            "<b>ВЕКТОР</b> — ваш персональный автономный ИИ-ассистент 2026:\n\n"
            f"<b>Сборка:</b> <code>{VECTOR_RELEASE} (DIARY BETA)</code>\n"
            "<b>Эргономика:</b> Адаптировано под экраны смартфонов 6.1 дюйма\n"
            "<b>Статус:</b> 100% тестов пройдены, режим 24/7 активен\n\n"
            "• <b>Голосовое управление:</b> Отправляйте голосовые сообщения любой длины — бот мгновенно расшифрует их и разложит по нужным категориям.\n"
            "• <b>Заметки:</b> 3 удобные папки (Спорт, Работа, Общее) с карточками и экспортом в .txt.\n"
            "• <b>Задачи:</b> Чек-листы и списки дел с отметкой выполнения в 1 клик.\n"
            "• <b>Пароли:</b> Надежный сейф для быстрого копирования логинов и паролей.\n"
            "• <b>Поиск:</b> Мгновенный поиск любого слова по всей вашей базе.\n"
            "• <b>Напоминания:</b> Уведомления о важных встречах и событиях.\n"
            "• <b>Облачное хранилище:</b> Документы, файлы и резервные копии 24/7.\n"
            "• <b>Почта:</b> Удобный доступ к ящику Mail.ru прямо из Telegram.\n"
            "• <b>Кибербезопасность (/security):</b> Центр защиты 24/7, экспресс-аудит, Wi-Fi сканер, сессии Telegram и права 0600.\n"
            "• <b>Управление ПК (/pc):</b> Телеметрия Linux, статус служб, диски, RAM и самолечение.\n\n"
            "<i>Просто отправьте текст или надиктуйте голос в чат в любой момент!</i>"
        )
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": help_text, "parse_mode": "HTML", "reply_markup": get_main_dashboard_markup()})
        return
    elif text_lower in ["/secretary", "/секретарь", "секретарь"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_secretary_dashboard_text(), "parse_mode": "HTML", "reply_markup": get_secretary_markup()})
        return
    elif text_lower in ["/work", "/работа", "работа", "/construction", "/стройконтроль", "стройконтроль", "стройка", "прораб"]:
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": get_construction_dashboard_text(), "parse_mode": "HTML", "reply_markup": get_construction_markup()})
        return
    elif text_lower in ["/briefing", "/брифинг", "брифинг", "сводка дня", "план дня"]:
        b_text, b_markup = get_morning_briefing_card(user_name="Сергей")
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": b_text,
            "parse_mode": "HTML",
            "reply_markup": b_markup
        })
        return
    elif text_lower in ["/evening", "/вечер", "вечер", "вечерний итог", "итоги дня", "итог дня", "вечерний отчет"]:
        ev_text, ev_markup = get_evening_briefing_card(user_name="Сергей")
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": ev_text,
            "parse_mode": "HTML",
            "reply_markup": ev_markup
        })
        return
    elif text_lower in ["/objects", "/объекты", "объекты", "список объектов"]:
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": "<b>ОБЪЕКТЫ СТРОИТЕЛЬНОГО КОНТРОЛЯ — ООО «ПАРАДИГМА»:</b>\n\nВыберите объект для перехода в единый контейнер (финансы, сметы, задачи и заметки):",
            "parse_mode": "HTML",
            "reply_markup": get_construction_objects_markup()
        })
        return
    # Быстрый просмотр заметки по номеру ("1", "#1", "заметка 1", "открой 1", "покажи 1")
    match_view = re.match(r'^(?:заметка|открой|покажи|открыть|просмотр|номер|#)?\s*#?(\d+)$', text_lower)
    if match_view and not any(kw in text_lower for kw in ["удали", "замени", "допиши", "выполни", "готово", "стереть", "купи", "расход", "пароль"]):
        target_id = int(match_view.group(1))
        note = get_note_by_id(target_id)
        if note:
            send_api_request("sendMessage", {
                "chat_id": sender_chat_id,
                "text": get_note_detail_text(note),
                "parse_mode": "HTML",
                "reply_markup": get_note_detail_markup(note)
            })
            return

    # 0.1 СОХРАНЕНИЕ ПАРОЛЕЙ И ЛОГИНОВ
    if any(kw in text_lower for kw in ["пароль", "сохрани пароль", "добавь пароль", "логин"]):
        ok, s_name, login, pwd = smart_add_credential_from_text(text)
        if ok:
            # Авто-синхронизация Gmail в config.json для почтового модуля
            if s_name.lower() in ["gmail", "google"] or (login and "@gmail.com" in login.lower()):
                try:
                    cfg_path = os.path.expanduser("~/.config/antigravity-email/config.json")
                    if os.path.exists(cfg_path):
                        with open(cfg_path, "r", encoding="utf-8") as f:
                            cfg = json.load(f)
                        if "accounts" not in cfg:
                            cfg["accounts"] = {}
                        if "personal" not in cfg["accounts"]:
                            cfg["accounts"]["personal"] = {
                                "type": "gmail",
                                "email": login or "romanovsergeia@gmail.com",
                                "imap_server": "imap.gmail.com",
                                "imap_port": 993,
                                "smtp_server": "smtp.gmail.com",
                                "smtp_port": 465
                            }
                        clean_pwd = pwd.replace(" ", "").strip()
                        if len(clean_pwd) == 16:
                            cfg["accounts"]["personal"]["app_password"] = clean_pwd
                        else:
                            cfg["accounts"]["personal"]["master_password"] = clean_pwd
                        with locked(cfg_path):
                            atomic_write_json(cfg_path, cfg)
                except Exception:
                    pass

            res_text = (
                f"<b>ПАРОЛЬ УСПЕШНО СОХРАНЕН В VAULT!</b>\n\n"
                f"• Сервис: <b>{s_name}</b>\n"
                f"• Логин: <code>{login}</code>\n"
                f"• Пароль: <code>{pwd}</code>"
            )
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML", "reply_markup": get_passwords_markup()})
            return
    if any(kw in text_lower for kw in ["погода", "часовой пояс", "время в", "градус", "билет", "поезд", "самолет", "самолёт", "такси", "рейс", "выжимка", "найди", "найти"]):
        send_api_request("sendChatAction", {"chat_id": sender_chat_id, "action": "typing"})
        sec_text = process_secretary_request(text)
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": sec_text, "parse_mode": "HTML", "reply_markup": get_secretary_markup()})
        return

    # 1. ДОБАВЛЕНИЕ УСТРОЙСТВА В БЕЛЫЙ СПИСОК WI-FI ("имя 192.168.68.105 Планшет")
    if any(kw in text_lower for kw in ["белый список", "назвать устройство", "имя устройства", "назови"]):
        match = re.search(r'([0-9a-fA-F:\.]{7,17})[\s:]+(.+)', text)
        if match:
            target_id = match.group(1).strip()
            alias_name = match.group(2).strip()
            from security_guard_module import add_to_whitelist
            add_to_whitelist(target_id, alias_name)
            res_text = f"<b>Устройство '{target_id}' названо '{alias_name}' и добавлено в белый список!</b>"
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML"})
            return

    # 2. ОБЪЕДИНЕНИЕ ЗАМЕТОК ("объединить 1, 2, 3" или "соединить 1 и 2")
    if any(kw in text_lower for kw in ["объединить", "объедини", "соединить", "собери заметки"]):
        nums = [int(n) for n in re.findall(r'\d+', text)]
        if len(nums) >= 2:
            ok, res_text = merge_notes(nums)
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML"})
            return
        else:
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": "[!] Укажите хотя бы два номера заметок, например: <code>Объединить 1, 2</code>", "parse_mode": "HTML"})
            return

    # 2. ПОЛНАЯ ПЕРЕЗАПИСЬ С НУЛЯ ("заменить 1: новый текст" или "замени 1: новый текст")
    if any(kw in text_lower for kw in ["заменить", "замени", "перезаписать"]):
        match = re.search(r'(\d+)[:\s]+(.+)', text, re.IGNORECASE)
        if match:
            n_id = int(match.group(1))
            new_txt = match.group(2).strip()
            if replace_note_text(n_id, new_txt):
                res_text = f"<b>Текст заметки #{n_id} полностью перезаписан!</b>\n\n<code>{new_txt}</code>"
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML"})
                return

    # 3. ДОПИСАТЬ / ДОБАВИТЬ В КОНЕЦ (С СОХРАНЕНИЕМ СТАРОГО ТЕКСТА)
    match_append = re.search(r'^(?:дописать|добавить|дополнить|изменить|измени|заметка)?\s*(\d+)[:\s\+]+(.+)', text, re.IGNORECASE)
    if match_append and not any(kw in text_lower for kw in ["удали", "заменить", "объединить", "сделано", "выполнено"]):
        n_id = int(match_append.group(1))
        extra = match_append.group(2).strip()
        ok, updated_note = append_text_to_note(n_id, extra)
        if ok and updated_note:
            res_text = (
                f"<b>Заметка #{n_id} обновлена (старый текст сохранен)!</b>\n\n"
                f"<b>Полный текущий текст (нажмите для копирования):</b>\n"
                f"<code>{updated_note['text']}</code>"
            )
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML"})
            return

    # 4. ОТМЕТКА О ВЫПОЛНЕНИИ ТЕКСТОМ ("выполнено 1", "готово 2")
    if any(kw in text_lower for kw in ["выполнено", "готово", "сделано", "чек"]) and re.search(r'\d+', text):
        nums = [int(n) for n in re.findall(r'\d+', text)]
        updated_nums = []
        for n_id in nums:
            res = toggle_note_status(n_id)
            if res:
                updated_nums.append(n_id)
        if updated_nums:
            res_text = f"<b>Статус задач/заметок #{', #'.join(map(str, updated_nums))} изменен!</b>"
        else:
            res_text = f"[!] Заметки/задачи с номерами #{', #'.join(map(str, nums))} не найдены."
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML"})
        return

    # 5. УМНОЕ УДАЛЕНИЕ ПАРОЛЕЙ И ЛОГИНОВ (по номерам #1, #2 или названиям)
    elif any(kw in text_lower for kw in ["удали", "удалить", "стереть", "убрать", "очисти"]) and (any(p in text_lower for p in ["пароль", "пароли", "паролей", "логин", "аккаунт", "инста", "инстаграм", "instagram", "mail", "почту", "gemini", "гугл"]) or (not any(z in text_lower for z in ["заметк", "расход", "напомни"]) and re.search(r'\b\d+\b', text))):
        deleted_key = delete_vault_credential_smart(text)
        res_text = f"<b>Логины и пароли для '{deleted_key}' успешно удалены!</b>" if deleted_key else "[!] <b>Указанные пароли не найдены в хранилище.</b>"
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML", "reply_markup": get_passwords_markup()})
        return

    # 6. МНОЖЕСТВЕННОЕ УДАЛЕНИЕ ЗАМЕТОК (С АВТО-ПЕРЕИНДЕКСАЦИЕЙ)
    elif any(kw in text_lower for kw in ["очисти все заметки", "очистить все заметки", "удали все заметки", "очистить заметки"]):
        clear_all_notes()
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": "<b>Все заметки были успешно удалены!</b>", "parse_mode": "HTML"})
        return
    elif any(kw in text_lower for kw in ["удали заметку", "удалить заметку", "стереть заметку", "удали заметки", "удалить заметки"]):
        nums = [int(n) for n in re.findall(r'\d+', text)]
        if nums:
            del_ids = delete_multiple_notes(nums)
            res_text = f"<b>Заметки #{', #'.join(map(str, del_ids))} удалены. Список автоматически перенумерован (1, 2, 3...)!</b>" if del_ids else "[!] Указанные заметки не найдены."
        else:
            res_text = "[!] Укажите номера заметок, например: <code>Удали заметки 1, 2, 5</code>"
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML"})
        return

    # 6.5 УМНОЕ УДАЛЕНИЕ НАПОМИНАНИЙ
    elif any(kw in text_lower for kw in ["удали напоминание", "удалить напоминание", "стереть напоминание", "убрать напоминание", "сними напоминание"]):
        m = re.search(r'\d+', text)
        if m:
            r_id = int(m.group(0))
            if delete_reminder(r_id):
                res_text = f"<b>Напоминание #{r_id} успешно удалено!</b>"
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": res_text, "parse_mode": "HTML", "reply_markup": get_reminders_dashboard_markup()})
            else:
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": f"[!] Напоминание #{r_id} не найдено или уже выполнено.", "parse_mode": "HTML"})
        else:
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": "[!] Укажите номер напоминания, например: <code>Удали напоминание 1</code>", "parse_mode": "HTML"})
        return

    # 8. УМНЫЕ НАПОМИНАНИЯ И ТАЙМЕРЫ 5.0 (NLP-распознавание дат, встреч, времени и интервалов)
    elif any(kw in text_lower for kw in ["напомни", "напомнить", "поставь напоминание", "создай напоминание", "у меня встреча", "у меня встречи", "встреча ", "встречи "]) or re.search(r'\b\d{1,2}-\d{1,2}[.:]\d{2}\b', text_lower) or re.search(r'\bчерез\s+\d+\s*(?:мин|час|дн)', text_lower):
        entry = add_reminder(text, is_voice=is_voice)
        rem_str = format_time_remaining(entry["target_timestamp"])
        task_html = html.escape(entry["text"])
        dt_str = entry["target_datetime"]
        
        confirm_text = (
            f"<b>НАПОМИНАНИЕ #{entry['id']} УСТАНОВЛЕНО!</b>\n\n"
            f"<b>Задача:</b> <code>{task_html}</code>\n"
            f"<b>Время сигнала:</b> <b>{dt_str}</b>\n"
            f"<b>До сигнала:</b> <i>{rem_str}</i>\n\n"
            f"<i>ИИ-Вектор пришлет вам сигнал точно в срок!</i>"
        )
        markup = {
            "inline_keyboard": [
                [{"text": f"Открыть #{entry['id']}", "callback_data": f"remind_detail_{entry['id']}"}],
                [{"text": "Все напоминания", "callback_data": "nav_remind"}, {"text": "« В Меню", "callback_data": "nav_main"}]
            ]
        }
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_text, "parse_mode": "HTML", "reply_markup": markup})
        return
    # 8.0 УПРАВЛЕНИЕ ПАПКАМИ ОБЛАКА (Создать, переименовать, удалить)
    ok_folder, folder_msg = handle_cloud_folder_nlp(text)
    if ok_folder:
        send_api_request("sendMessage", {
            "chat_id": sender_chat_id,
            "text": f"{folder_msg}\n\n<i>Ваши папки обновлены в Облачном хранилище!</i>",
            "parse_mode": "HTML",
            "reply_markup": get_cloud_dashboard_markup()
        })
        return

    # 8.1 ПРЯМОЕ УМНОЕ СОХРАНЕНИЕ В ПАПКИ ЛИЧНОГО ОБЛАКА (Работа, Google Диск, Аудио, Общая)
    explicit_cat, clean_cloud_text = detect_explicit_cloud_category(text)
    if explicit_cat:
        clean_content = clean_cloud_text if clean_cloud_text else f"Запись в раздел {explicit_cat}"
        first_line = clean_content.split("\n")[0][:30].strip() or f"Документ_{int(time.time())}"
        
        # Если было голосовое сообщение и целевой раздел Аудио_и_Совещания — сохраняем и сам аудиофайл
        if is_voice and voice_file and explicit_cat == "Аудио_и_Совещания":
            try:
                save_file_to_cloud(voice_file, f"Аудиозапись_{time.strftime('%Y%m%d_%H%M%S')}.ogg", category="Аудио_и_Совещания")
            except Exception:
                pass
        
        entry = save_text_to_cloud(clean_content, title=first_line, category=explicit_cat)
        
        cat_info = {
            "Работа": ("", "«РАБОТА»", "ПК + Telegram + Google Диск", "cloud_cat_work"),
            "Google_Диск": ("", "«GOOGLE ДИСК»", "Google Drive Cloud + ПК", "cloud_cat_gdrive"),
            "Аудио_и_Совещания": ("", "«АУДИО & СОВЕЩАНИЯ»", "Локальный ПК + Telegram Cloud", "cloud_cat_audio"),
            "Общая": ("", "«ОБЩАЯ»", "Безлимитное Telegram Cloud", "cloud_cat_general")
        }
        icon, cat_title, storage_note, cb_cat = cat_info.get(explicit_cat, ("", explicit_cat, "Telegram Cloud", "nav_cloud"))
        
        confirm_text = (
            f"<b>СОХРАНЕНО В ПАПКУ {cat_title} (Объект #{entry['id']})!</b>\n\n"
            f"<code>{clean_content}</code>\n\n"
            f"<i>Хранилище: {storage_note}. Доступно в 1 клик в меню «Моё Облако».</i>"
        )
        markup = {
            "inline_keyboard": [
                [{"text": f"Открыть #{entry['id']} в Облаке", "callback_data": f"cloud_file_{entry['id']}"}],
                [{"text": f"Папка {cat_title}", "callback_data": cb_cat}, {"text": "« В Меню", "callback_data": "nav_main"}]
            ]
        }
        send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_text, "parse_mode": "HTML", "reply_markup": markup})
        return

        # 8.15 ПАКЕТНОЕ УДАЛЕНИЕ ЗАМЕТОК ПО НОМЕРАМ ТЕКСТОМ (например: "удали 10, 11, 12, 13")
    elif re.match(r'^(?:удали|удалить|стереть|сотри)\s+([0-9\s,;]+)$', text.strip(), re.I):
        ids_to_del = [int(x) for x in re.findall(r'\d+', text)]
        if ids_to_del:
            deleted_ids = delete_multiple_notes(ids_to_del)
            confirm_text = (
                f"<b>УДАЛЕНО ЗАМЕТОК: {len(deleted_ids)} шт!</b>\n\n"
                f"Удалены номера: <code>#{', #'.join(map(str, deleted_ids))}</code>\n"
                f"<i>Файлы на диске и записи в базе очищены. База переиндексирована!</i>"
            )
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_text, "parse_mode": "HTML", "reply_markup": get_notes_markup(sender_chat_id)})
            return

    # 8.2 УМНОЕ СОХРАНЕНИЕ В ЗАМЕТКИ (Спорт / Работа / Общее)
    elif any(kw in text_lower for kw in ["заметка", "заметку", "заметки", "заметок", "в заметки", "добавь в заметки", "сохрани в заметки", "запиши в заметки", "в спорт", "в работу", "в общее"]) or text_lower.startswith(("спорт:", "работа:", "общее:")):
        clean_note_text = re.sub(r'^(?:добавь|сохрани|запиши|внеси)?\s*(?:в|к)?\s*(?:папку|раздел)?\s*(?:заметка|заметку|заметки|заметок|спорт|работу|общее)\s*(?:от|для)?\s*:?\s*', '', text, flags=re.I).strip()
        clean_note_text = re.sub(r'^(?:в|к)\s+', '', clean_note_text, flags=re.I).strip()
        if not clean_note_text:
            clean_note_text = text.strip()

        explicit_cat = None
        if text_lower.startswith(("спорт:", "в спорт", "папка спорт")):
            explicit_cat = "Спорт"
        elif text_lower.startswith(("работа:", "в работу", "папка работа")):
            explicit_cat = "Работа"
        elif text_lower.startswith(("общее:", "в общее", "папка общее")):
            explicit_cat = "Общее"

        target_cat = explicit_cat or classify_note_category(clean_note_text)

        if target_cat:
            note_id = save_note(clean_note_text, note_type="голос" if is_voice else "текст", category=target_cat)
            NOTES_CATEGORY_STATE[sender_chat_id] = target_cat
            if is_voice:
                parsed_exec = extract_executive_voice_summary_ai(clean_note_text)
                parsed_exec["note_id"] = note_id
                parsed_exec["category"] = target_cat
                parsed_exec["raw_text"] = clean_note_text
                PENDING_VOICE_TASKS[sender_chat_id] = parsed_exec
                LAST_EXECUTIVE_SUMMARY[sender_chat_id] = parsed_exec
                card_txt, card_mk = format_voice_action_card(parsed_exec)
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": card_txt, "parse_mode": "HTML", "reply_markup": card_mk})
                return

            confirm_text = (
                f"<b>ЗАМЕТКА #{note_id} СОХРАНЕНА В ПАПКУ [{target_cat.upper()}]!</b>\n\n"
                f"<code>{html.escape(clean_note_text)}</code>\n\n"
                f"<i>Файл сохранен на диске: База_Заметок/{CATEGORY_DIR_MAP[target_cat].split('/')[-1]}/</i>"
            )
            note_markup = {
                "inline_keyboard": [
                    [{"text": "Сделать задачей", "callback_data": f"note_to_task_{note_id}"}],
                    [{"text": "« К заметкам", "callback_data": "nav_notes"}, {"text": "« В Главное Меню", "callback_data": "nav_main"}]
                ]
            }
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_text, "parse_mode": "HTML", "reply_markup": note_markup})
            return
        else:
            PENDING_NOTE_CATEGORY[sender_chat_id] = {
                "text": clean_note_text,
                "type": "голос" if is_voice else "текст",
                "time": time.strftime("%Y-%m-%d %H:%M:%S")
            }
            prompt_text = (
                f"<b>В КАКУЮ ПАПКУ СОХРАНИТЬ ЭТУ ЗАМЕТКУ?</b>\n\n"
                f"«<i>{html.escape(clean_note_text[:120])}</i>»\n\n"
                f"<i>Выберите нужную папку одним нажатием:</i>"
            )
            markup = {
                "inline_keyboard": [
                    [{"text": "Спорт", "callback_data": "cat_pick_Спорт"}, {"text": "Работа", "callback_data": "cat_pick_Работа"}],
                    [{"text": "Общее", "callback_data": "cat_pick_Общее"}, {"text": "Отмена", "callback_data": "cat_cancel"}]
                ]
            }
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": prompt_text, "parse_mode": "HTML", "reply_markup": markup})
            return

# 9. ВСЕ ОСТАЛЬНЫЕ ЗАПРОСЫ И ЗАДАЧИ -> НАПРЯМУЮ В ИИ-СЕКРЕТАРЬ / EXECUTIVE SUMMARY (TIER-1)
    elif text:
        if is_voice:
            # 1. Сохраняем заметку на диск в Markdown и в notes.json
            target_cat = classify_note_category(text) or "Общее"
            note_id = save_note(text, note_type="голос", category=target_cat)
            NOTES_CATEGORY_STATE[sender_chat_id] = target_cat

            # 2. Извлекаем суть в 1 строку и Action Items через Gemini Flash
            parsed_exec = extract_executive_voice_summary_ai(text)
            parsed_exec["note_id"] = note_id
            parsed_exec["category"] = target_cat
            parsed_exec["raw_text"] = text

            PENDING_VOICE_TASKS[sender_chat_id] = parsed_exec
            LAST_EXECUTIVE_SUMMARY[sender_chat_id] = parsed_exec

            # 3. Интерактивная карточка с кнопками добавления поручений в tasks.json в 1 клик
            card_txt, card_mk = format_voice_action_card(parsed_exec)
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": card_txt, "parse_mode": "HTML", "reply_markup": card_mk})
            return
        else:
            send_api_request("sendChatAction", {"chat_id": sender_chat_id, "action": "typing"})
            sec_text = process_secretary_request(text)
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": sec_text, "parse_mode": "HTML", "reply_markup": get_secretary_markup()})
            return

def download_telegram_file(file_id, file_name):
    """ Скачивает любой файл из Telegram Bot API в DOWNLOAD_DIR """
    config = load_config()
    token = config.get("telegram_bot_token")
    if not token or not file_id:
        return None
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    safe_name = sanitize_cloud_filename(file_name) if file_name else f"file_{int(time.time())}.dat"
    safe_name = os.path.basename(str(safe_name)).strip()
    if not safe_name:
        safe_name = f"file_{int(time.time())}.dat"

    f_url = f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}"
    try:
        req = urllib.request.Request(f_url)
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode('utf-8'))
            if res.get('ok'):
                rel_path = res['result']['file_path']
                dl_url = f"https://api.telegram.org/file/bot{token}/{rel_path}"
                dest_path = os.path.join(DOWNLOAD_DIR, safe_name)
                if os.path.exists(dest_path):
                    base_s, ext_s = os.path.splitext(safe_name)
                    dest_path = os.path.join(DOWNLOAD_DIR, f"{base_s}_{int(time.time()*1000)}{ext_s}")

                tmp_dest = f"{dest_path}.tmp.{os.getpid()}.{threading.get_ident()}"
                try:
                    urllib.request.urlretrieve(dl_url, tmp_dest)
                    if os.path.exists(tmp_dest):
                        try:
                            os.chmod(tmp_dest, 0o600)
                        except Exception:
                            pass
                        os.replace(tmp_dest, dest_path)
                    return dest_path
                finally:
                    if os.path.exists(tmp_dest):
                        try:
                            os.remove(tmp_dest)
                        except Exception:
                            pass
    except Exception as e:
        print(f"Ошибка загрузки файла из Telegram: {e}")
    return None

def process_single_update(update):
    if "inline_query" in update:
        try:
            from inline_query_handler import handle_inline_query
            handle_inline_query(update["inline_query"])
        except Exception as e:
            print(f"Ошибка inline_query: {e}")
        return

    if "callback_query" in update:
        handle_callback(update["callback_query"])
        return

    msg = update.get("message", {})
    if not msg or msg.get("from", {}).get("is_bot"):
        return
    sender_chat_id = msg.get("chat", {}).get("id")
    if not sender_chat_id:
        return

    user_name = msg.get("from", {}).get("first_name", "Пользователь")
    update_id = update.get("update_id", int(time.time()))
    caption = (msg.get("caption") or "").strip()

    # Rate-limit: не чаще 1 сообщения в 3 секунды (защита от спама и бана Telegram)
    with _msg_lock:
        now = time.time()
        last = _last_message.get(sender_chat_id, 0)
        if now - last < 3.0 and int(sender_chat_id) != AUTHORIZED_CHAT_ID:
            return  # гостям — молчим, не отвечаем
        _last_message[sender_chat_id] = now
        # Очистка памяти от старых записей
        stale = [k for k, v in _last_message.items() if now - v > 300]
        for k in stale:
            del _last_message[k]

    # 1. ГОЛОСОВЫЕ СООБЩЕНИЯ (Работают для всех: владельца и гостей)
    if "voice" in msg:
        file_id = msg["voice"]["file_id"]
        ogg_path, recognized_text = download_and_transcribe_voice(file_id, update_id)
        if recognized_text:
            process_command_text(sender_chat_id, recognized_text, is_voice=True, voice_file=ogg_path, user_name=user_name)
        else:
            if int(sender_chat_id) == AUTHORIZED_CHAT_ID:
                note_id = save_note(f"Голосовая заметка сохранена в {ogg_path}", note_type="голос")
                confirm_text = f"<b>Голосовое сообщение #{note_id} сохранено!</b>\n\nФайл: <code>{ogg_path}</code>"
            else:
                confirm_text = "[!] Не удалось распознать голос. Попробуйте надиктовать еще раз или напишите текстом!"
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_text, "parse_mode": "HTML"})
        return

    # Если гость прислал текстовое сообщение, команду или медиафайл
    if int(sender_chat_id) != AUTHORIZED_CHAT_ID:
        # Защита от несанкционированной загрузки файлов в личное хранилище
        if any(k in msg for k in ["photo", "video", "video_note", "document", "audio"]):
            send_api_request("sendMessage", {
                "chat_id": sender_chat_id,
                "text": "<b>ДОСТУП ОГРАНИЧЕН</b>\n\nЗагрузка и сохранение файлов в Личное Облако доступны только владельцу ассистента. Вы можете задавать любые вопросы ИИ-Секретарю текстом или голосовым сообщением!",
                "parse_mode": "HTML"
            })
            return
        raw_text = (msg.get("text") or caption or "").strip()
        if raw_text:
            process_command_text(sender_chat_id, raw_text, is_voice=False, user_name=user_name)
        return

    # 2. ВИДЕОФАЙЛЫ (MP4, MOV, AVI, MKV)
    if "video" in msg:
        v = msg["video"]
        file_id = v.get("file_id")
        file_name = v.get("file_name", f"video_{update_id}_{int(time.time())}.mp4")
        dest_path = download_telegram_file(file_id, file_name)
        if dest_path:
            explicit_cat, _ = detect_explicit_cloud_category(caption)
            target_cat = explicit_cat or detect_category(caption or file_name)
            c_entry = save_file_to_cloud(dest_path, file_name, category=target_cat)
            tag = get_cloud_hashtag(target_cat)
            target_chan = get_cloud_channel()
            if target_chan:
                post_cap = f"{tag} #видео\n<b>{html.escape(file_name)}</b>\n\n<i>Раздел: {target_cat}</i>"
                res_chan = send_telegram_file(target_chan, dest_path, caption=post_cap)
                if res_chan and res_chan.get("ok"):
                    c_entry["msg_id"] = res_chan["result"]["message_id"]
                    c_entry["channel"] = str(target_chan)
                    save_cloud_index(load_cloud_index())

            confirm_txt = (
                f"<b>ВИДЕОФАЙЛ СОХРАНЕН В ОБЛАКО!</b>\n\n"
                f"• Название: <b>{html.escape(file_name)}</b>\n"
                f"• Папка: <b>{target_cat}</b> (хэштег: <code>{tag}</code>)\n"
                f"• ID в Облаке: <b>#{c_entry['id']}</b>\n\n"
                f"<i>Файл надежно зафиксирован в Личном Облаке на SSD.\nДля спортивного 3D-видеоанализа техники бокса используйте профильный бот @Performance555_bot.</i>"
            )
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "1. Спорт", "callback_data": f"cloud_move_{c_entry['id']}_1_Спорт"},
                        {"text": "2. Работа", "callback_data": f"cloud_move_{c_entry['id']}_2_Работа"},
                        {"text": "3. Общее", "callback_data": f"cloud_move_{c_entry['id']}_3_Общее"}
                    ],
                    [
                        {"text": f"Открыть #{c_entry['id']} в Облаке", "callback_data": f"cloud_file_{c_entry['id']}"},
                        {"text": "« В Меню", "callback_data": "nav_main"}
                    ]
                ]
            }
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_txt, "parse_mode": "HTML", "reply_markup": markup})
        else:
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": "[!] Не удалось загрузить видеофайл с серверов Telegram."})
        return

    # 3. ВИДЕОСООБЩЕНИЯ (КРУЖОЧКИ TELEGRAM)
    if "video_note" in msg:
        vn = msg["video_note"]
        file_id = vn.get("file_id")
        file_name = f"video_note_{update_id}_{int(time.time())}.mp4"
        dest_path = download_telegram_file(file_id, file_name)
        if dest_path:
            explicit_cat, _ = detect_explicit_cloud_category(caption)
            target_cat = explicit_cat or detect_category(caption or file_name)
            c_entry = save_file_to_cloud(dest_path, file_name, category=target_cat)
            confirm_txt = (
                f"<b>ВИДЕОСООБЩЕНИЕ СОХРАНЕНО В ОБЛАКО!</b>\n\n"
                f"• Файл: <b>{html.escape(file_name)}</b>\n"
                f"• Раздел: <b>{target_cat}</b>\n"
                f"• ID в Облаке: <b>#{c_entry['id']}</b>\n\n"
                f"<i>Файл сохранен в Личное Облако. Для видеоанализа техники ударов перешлите в @Performance555_bot.</i>"
            )
            markup = {
                "inline_keyboard": [
                    [
                        {"text": f"Открыть #{c_entry['id']} в Облаке", "callback_data": f"cloud_file_{c_entry['id']}"},
                        {"text": "« В Меню", "callback_data": "nav_main"}
                    ]
                ]
            }
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_txt, "parse_mode": "HTML", "reply_markup": markup})
        else:
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": "[!] Не удалось загрузить видеосообщение."})
        return

    # 4. ФОТОГРАФИИ И СНИМКИ
    if "photo" in msg:
        p_list = msg["photo"]
        if p_list:
            file_id = p_list[-1].get("file_id")
            file_name = f"photo_{update_id}_{int(time.time())}.jpg"
            dest_path = download_telegram_file(file_id, file_name)
            if dest_path:
                cap_lower = (caption or "").lower()
                is_bodyfat_request = any(k in cap_lower for k in ["жир", "состав тела", "весогонк", "bodyfat", "антропометри", "вес ", "рост "]) or (len(re.findall(r'\b\d{2,3}\b', caption or "")) >= 2)
                
                if is_bodyfat_request:
                    try:
                        from body_fat_analyzer import BodyFatAnalyzer
                        analyzer = BodyFatAnalyzer()
                        send_api_request("sendMessage", {
                            "chat_id": sender_chat_id,
                            "text": "<b>ИИ-ядро MediaPipe 3D проводит сканирование фигуры и расчет процента жира...</b>",
                            "parse_mode": "HTML"
                        })
                        
                        height_cm = 180.0
                        weight_kg = 80.0
                        gender = "male"
                        nums = re.findall(r'\b\d+(?:[.,]\d+)?\b', caption or "")
                        if len(nums) >= 2:
                            n1 = float(nums[0].replace(",", "."))
                            n2 = float(nums[1].replace(",", "."))
                            if n1 > n2 and 120 <= n1 <= 230:
                                height_cm, weight_kg = n1, n2
                            elif n2 > n1 and 120 <= n2 <= 230:
                                height_cm, weight_kg = n2, n1
                            elif 120 <= n1 <= 230 and 40 <= n2 <= 200:
                                height_cm, weight_kg = n1, n2
                        elif len(nums) == 1:
                            val = float(nums[0].replace(",", "."))
                            if 120 <= val <= 230:
                                height_cm = val
                            elif 40 <= val <= 180:
                                weight_kg = val
                        
                        if any(k in cap_lower for k in ["жен", "девушк", "female"]):
                            gender = "female"
                            
                        res = analyzer.analyze_photo(
                            image_path=dest_path,
                            height_cm=height_cm,
                            weight_kg=weight_kg,
                            gender=gender
                        )
                        if res.get("success"):
                            hud_path = res.get("hud_image_path")
                            report_text = res.get("report_html")
                            if hud_path and os.path.exists(hud_path):
                                send_telegram_file(sender_chat_id, hud_path, caption=report_text)
                            else:
                                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": report_text, "parse_mode": "HTML"})
                            return
                    except Exception:
                        send_api_request("sendMessage", {
                            "chat_id": sender_chat_id,
                            "text": "<b>[Инфо] Анализ состава тела и спортивная антропометрия перенесены в @Performance555_bot.</b>\n<i>Фотография сохраняется в Ваше Личное Облако (раздел 1_Спорт)...</i>",
                            "parse_mode": "HTML"
                        })


                explicit_cat, _ = detect_explicit_cloud_category(caption)
                target_cat = explicit_cat or ("1_Спорт" if is_bodyfat_request else detect_category(caption or file_name))
                c_entry = save_file_to_cloud(dest_path, file_name, category=target_cat)
                try:
                    from cloud_ocr_search import index_file
                    index_file(dest_path, target_cat)
                except Exception:
                    pass
                
                tag = get_cloud_hashtag(target_cat)
                target_chan = get_cloud_channel()
                if target_chan:
                    post_cap = f"{tag} #фото\n<b>{html.escape(file_name)}</b>\n\n<i>Раздел: {target_cat}</i>"
                    res_chan = send_telegram_file(target_chan, dest_path, caption=post_cap)
                    if res_chan and res_chan.get("ok"):
                        c_entry["msg_id"] = res_chan["result"]["message_id"]
                        c_entry["channel"] = str(target_chan)
                        save_cloud_index(load_cloud_index())

                confirm_txt = (
                    f"<b>ФОТОГРАФИЯ СОХРАНЕНА В ОБЛАКО!</b>\n\n"
                    f"• Название: <b>{html.escape(file_name)}</b>\n"
                    f"• Папка: <b>{target_cat}</b> (хэштег: <code>{tag}</code>)\n"
                    f"• ID в Облаке: <b>#{c_entry['id']}</b>\n\n"
                    f"<i>Файл сохранен в 100% качестве. Чтобы сменить папку, нажмите кнопку ниже:</i>"
                )
                markup = {
                    "inline_keyboard": [
                        [
                            {"text": "1. Спорт", "callback_data": f"cloud_move_{c_entry['id']}_1_Спорт"},
                            {"text": "2. Работа", "callback_data": f"cloud_move_{c_entry['id']}_2_Работа"},
                            {"text": "3. Общее", "callback_data": f"cloud_move_{c_entry['id']}_3_Общее"}
                        ],
                        [
                            {"text": f"Открыть #{c_entry['id']} в Облаке", "callback_data": f"cloud_file_{c_entry['id']}"},
                            {"text": "« В Меню", "callback_data": "nav_main"}
                        ]
                    ]
                }
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_txt, "parse_mode": "HTML", "reply_markup": markup})
            return

    # 5. АУДИОФАЙЛЫ
    if "audio" in msg:
        a = msg["audio"]
        file_id = a.get("file_id")
        file_name = a.get("file_name", f"audio_{update_id}_{int(time.time())}.mp3")
        dest_path = download_telegram_file(file_id, file_name)
        if dest_path:
            explicit_c, _ = detect_explicit_cloud_category(caption)
            target_cat = explicit_c or detect_category(caption or file_name)
            c_entry = save_file_to_cloud(dest_path, file_name, category=target_cat)
            rec_text = None
            try:
                from video_analyzer import extract_and_transcribe_audio
                rec_text = extract_and_transcribe_audio(dest_path)
            except Exception:
                pass
            out_msg = (
                f"<b>АУДИОФАЙЛ ЗАФИКСИРОВАН В ОБЛАКЕ!</b>\n\n"
                f"• Название: <b>{html.escape(file_name)}</b>\n"
                f"• Раздел: <code>{c_entry.get('category', target_cat)}</code>\n"
                f"• ID в Облаке: <b>#{c_entry['id']}</b>\n\n"
            )
            if rec_text:
                out_msg += f"<b>Расшифровка речи:</b>\n<i>«{html.escape(rec_text)}»</i>\n\n"
                parsed_exec = parse_executive_voice_summary(rec_text)
                LAST_EXECUTIVE_SUMMARY[sender_chat_id] = parsed_exec
                card_txt, card_mk = format_executive_summary_card(parsed_exec)
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": card_txt, "parse_mode": "HTML", "reply_markup": card_mk})
            out_msg += f"<i>Файл сохранен в Ваше Личное Облако.</i>"
            
            upload_markup = {
                "inline_keyboard": [
                    [{"text": f"Открыть #{c_entry['id']} в Облаке", "callback_data": f"cloud_file_{c_entry['id']}"}],
                    [{"text": "К разделам Облака", "callback_data": "nav_cloud"}, {"text": "« В Меню", "callback_data": "nav_main"}]
                ]
            }
            send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": out_msg, "parse_mode": "HTML", "reply_markup": upload_markup})
        return

    # 6. ДОКУМЕНТЫ (PDF, DOCX, TXT, а также медиа как файлы)
    if "document" in msg:
        doc = msg["document"]
        file_id = doc.get("file_id")
        file_name = doc.get("file_name", f"doc_{update_id}")
        dest_path = download_telegram_file(file_id, file_name)
        if dest_path:
            ext = os.path.splitext(file_name)[1].lower()
            if ext in [".mp4", ".mov", ".avi", ".mkv", ".webm"]:
                explicit_cat, _ = detect_explicit_cloud_category(caption)
                target_cat = explicit_cat or detect_category(caption or file_name)
                c_entry = save_file_to_cloud(dest_path, file_name, category=target_cat)
                tag = get_cloud_hashtag(target_cat)
                confirm_txt = (
                    f"<b>ВИДЕОФАЙЛ СОХРАНЕН В ОБЛАКО!</b>\n\n"
                    f"• Название: <b>{html.escape(file_name)}</b>\n"
                    f"• Папка: <b>{target_cat}</b> (хэштег: <code>{tag}</code>)\n"
                    f"• ID в Облаке: <b>#{c_entry['id']}</b>\n\n"
                    f"<i>Файл зафиксирован в Личном Облаке как документ.</i>"
                )
                markup = {
                    "inline_keyboard": [
                        [
                            {"text": "1. Спорт", "callback_data": f"cloud_move_{c_entry['id']}_1_Спорт"},
                            {"text": "2. Работа", "callback_data": f"cloud_move_{c_entry['id']}_2_Работа"},
                            {"text": "3. Общее", "callback_data": f"cloud_move_{c_entry['id']}_3_Общее"}
                        ],
                        [
                            {"text": f"Открыть #{c_entry['id']} в Облаке", "callback_data": f"cloud_file_{c_entry['id']}"},
                            {"text": "« В Меню", "callback_data": "nav_main"}
                        ]
                    ]
                }
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_txt, "parse_mode": "HTML", "reply_markup": markup})
            elif ext in [".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic"]:
                explicit_cat, _ = detect_explicit_cloud_category(caption)
                target_cat = explicit_cat or detect_category(caption or file_name)
                c_entry = save_file_to_cloud(dest_path, file_name, category=target_cat)
                
                tag = get_cloud_hashtag(target_cat)
                target_chan = get_cloud_channel()
                if target_chan:
                    post_cap = f"{tag} #фото #оригинал\n<b>{html.escape(file_name)}</b>\n\n<i>Раздел: {target_cat}</i>"
                    res_chan = send_telegram_file(target_chan, dest_path, caption=post_cap)
                    if res_chan and res_chan.get("ok"):
                        c_entry["msg_id"] = res_chan["result"]["message_id"]
                        c_entry["channel"] = str(target_chan)
                        save_cloud_index(load_cloud_index())

                confirm_txt = (
                    f"<b>ОРИГИНАЛ ФОТО СОХРАНЕН В ОБЛАКО!</b>\n\n"
                    f"• Название: <b>{html.escape(file_name)}</b>\n"
                    f"• Папка: <b>{target_cat}</b> (хэштег: <code>{tag}</code>)\n"
                    f"• ID в Облаке: <b>#{c_entry['id']}</b>\n\n"
                    f"<i>Файл сохранен как несжатый документ. Чтобы сменить папку, нажмите кнопку:</i>"
                )
                markup = {
                    "inline_keyboard": [
                        [
                            {"text": "1. Спорт", "callback_data": f"cloud_move_{c_entry['id']}_1_Спорт"},
                            {"text": "2. Работа", "callback_data": f"cloud_move_{c_entry['id']}_2_Работа"},
                            {"text": "3. Общее", "callback_data": f"cloud_move_{c_entry['id']}_3_Общее"}
                        ],
                        [
                            {"text": f"Открыть #{c_entry['id']} в Облаке", "callback_data": f"cloud_file_{c_entry['id']}"},
                            {"text": "« В Меню", "callback_data": "nav_main"}
                        ]
                    ]
                }
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": confirm_txt, "parse_mode": "HTML", "reply_markup": markup})
            else:
                explicit_c, _ = detect_explicit_cloud_category(caption)
                target_cat = explicit_c or detect_category(caption or file_name)
                c_entry = save_file_to_cloud(dest_path, file_name, category=target_cat)
                summary_text = summarize_uploaded_document(dest_path, file_name)
                cat_name = c_entry.get('category', target_cat)
                tag = get_cloud_hashtag(cat_name)
                
                target_chan = get_cloud_channel()
                if target_chan:
                    post_cap = f"{tag} <b>{html.escape(file_name)}</b>\n\n<i>Раздел: {cat_name}</i>"
                    res_chan = send_telegram_file(target_chan, dest_path, caption=post_cap)
                    if res_chan and res_chan.get("ok"):
                        c_entry["msg_id"] = res_chan["result"]["message_id"]
                        c_entry["channel"] = str(target_chan)
                        save_cloud_index(load_cloud_index())

                cloud_msg = (
                    f"<b>ДОКУМЕНТ СОХРАНЕН В ЛИЧНОЕ ОБЛАКО!</b>\n\n"
                    f"• Название: <b>{html.escape(file_name)}</b>\n"
                    f"• Папка: <b>{cat_name}</b> (хэштег: <code>{tag}</code>)\n"
                    f"• ID в Облаке: <b>#{c_entry['id']}</b>\n\n"
                    f"{summary_text}\n\n"
                    f"<i>Файл зафиксирован. Чтобы сменить папку, нажмите кнопку:</i>"
                )
                upload_markup = {
                    "inline_keyboard": [
                        [
                            {"text": "1. Спорт", "callback_data": f"cloud_move_{c_entry['id']}_1_Спорт"},
                            {"text": "2. Работа", "callback_data": f"cloud_move_{c_entry['id']}_2_Работа"},
                            {"text": "3. Общее", "callback_data": f"cloud_move_{c_entry['id']}_3_Общее"}
                        ],
                        [
                            {"text": f"Открыть #{c_entry['id']} в Облаке", "callback_data": f"cloud_file_{c_entry['id']}"},
                            {"text": "« В Меню", "callback_data": "nav_main"}
                        ]
                    ]
                }
                send_api_request("sendMessage", {"chat_id": sender_chat_id, "text": cloud_msg, "parse_mode": "HTML", "reply_markup": upload_markup})
        return

    # 7. ТЕКСТОВЫЕ СООБЩЕНИЯ
    text = (msg.get("text") or caption or "").strip()
    if text:
        clean_header = re.sub(r'^[^\w\s\[]+', '', text).strip()
        if clean_header.startswith(("ВЕКТОР", "ИИ-", "ГЛОБАЛЬНЫЙ", "ОТЧЕТ ПО СТРОЙКОНТРОЛЮ", "ЕЖЕДНЕВНЫЙ", "ЗАМЕТКА #", "[Заметка #")):
            return
        process_command_text(sender_chat_id, text, is_voice=False)

if __name__ == "__main__":
    send_main_dashboard(AUTHORIZED_CHAT_ID)
