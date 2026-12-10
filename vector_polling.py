#!/usr/bin/env python3
"""
Фоновый слушатель (Polling Daemon) для бота ВЕКТОР в Telegram.
Оснащен:
- Блокировкой одиночного экземпляра (Single Instance Lock via fcntl)
- 24/7 Фоновым стражем умных напоминаний (Reminders Watchdog Thread)
- Авто-переподключением при смене Wi-Fi и перезагрузке
"""

import sys
import os
import time
import json
import urllib.request
import urllib.parse
import urllib.error
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import sqlite3
from contextlib import closing
import http.client
import socket
import ssl
import fcntl
import threading
import html
import logging
from vector_bot import process_single_update, load_config, setup_bot_commands, AUTHORIZED_CHAT_ID
from reminders_module import acknowledge_reminder_delivery, check_and_get_triggered_reminders
from logger_engine import log_info, log_warning, log_error, get_recent_errors

# Подавление избыточных логов urllib3 при штатных таймаутах long polling
logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

LOCK_FILE = "/tmp/vector_bot.lock"

def handle_telegram_api_error(status_code: int, response_json: dict) -> float:
    """
    Интеллектуальная обработка кодов ответа Telegram Bot API.
    Предотвращает спин-луп при конфликтах сессий, лимитах и падениях серверов Telegram.
    Возвращает рекомендуемую задержку в секундах.
    """
    desc = response_json.get("description", "")
    if status_code == 409:
        log_warning("VectorPolling", "api_conflict", f"Telegram API 409 Conflict: {desc}. Ожидание 5с...")
        return 5.0
    elif status_code == 429:
        retry_after = response_json.get("parameters", {}).get("retry_after", 10)
        delay = float(max(retry_after, 5.0))
        log_warning("VectorPolling", "rate_limit", f"Telegram API 429 Too Many Requests: retry_after={delay}с.")
        return delay
    elif status_code in (502, 503, 504):
        log_warning("VectorPolling", "server_error", f"Telegram API {status_code} Server Error. Ожидание 3с...")
        return 3.0
    elif status_code == 401:
        log_error("VectorPolling", "unauthorized", f"Telegram API 401 Unauthorized: неверный токен бота. Ожидание 30с...")
        return 30.0
    else:
        log_warning("VectorPolling", "http_error", f"Telegram API HTTP {status_code}: {desc}. Пауза 2с.")
        return 2.0

def acquire_single_instance_lock():
    lock_file_fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_file_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_file_fd.write(str(os.getpid()))
        lock_file_fd.flush()
        return lock_file_fd
    except (IOError, OSError):
        try:
            lock_file_fd.close()
        except Exception:
            pass
        print("[!] [ВЕКТОР] Экземпляр бота уже активен в системе (PID lock удержан). Завершение дублирующего процесса.")
        sys.exit(0)

def wait_for_network_connectivity(max_wait_seconds=60):
    """
    Ожидает готовности сетевого соединения после старта ПК,
    чтобы бот гарантированно подключился при загрузке системы.
    """
    start_t = time.time()
    print("[*] [ВЕКТОР] Проверка интернет-соединения...")
    while time.time() - start_t < max_wait_seconds:
        try:
            req = urllib.request.Request("https://api.telegram.org", headers={"User-Agent": "VectorBot/2.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                print("[+] [ВЕКТОР] Сеть активна, доступ к Telegram API подтвержден!")
                return True
        except Exception:
            time.sleep(2)
    print("[!] [ВЕКТОР] Сеть не ответила вовремя, запуск в фоновом режиме с авто-повтором.")
    return False

def reminders_watchdog_loop(token):
    """ Фоновый поток 24/7: проверяет наступление времени напоминаний и шлет срочные алармы """
    print("[*] [ВЕКТОР] Фоновый страж напоминаний 24/7 активирован!")
    while True:
        try:
            triggered = check_and_get_triggered_reminders(include_pending=True)
            if triggered:
                for r in triggered:
                    task = html.escape(r.get("text", "Без названия"))
                    dt = r.get("target_datetime", "")
                    ev_dt = r.get("event_datetime", dt)
                    adv = r.get("advance_desc", "")
                    r_id = r.get("id")
                    
                    if adv:
                        alert_text = (
                            f"<b>ВНИМАНИЕ! ЗАБЛАГОВРЕМЕННОЕ НАПОМИНАНИЕ ({adv})!</b>\n\n"
                            f"<b>Событие:</b> <code>{task}</code>\n"
                            f"<b>Начало:</b> <b>{ev_dt}</b> (<i>через {adv.replace('за ','')}</i>)\n\n"
                            f"<i>Пора выезжать / готовиться! Выберите действие:</i>"
                        )
                        btn_rows = [
                            [
                                {"text": "Выполнено", "callback_data": f"remind_done_{r_id}"},
                                {"text": "Напомнить в начале", "callback_data": f"remind_at_event_{r_id}"}
                            ],
                            [
                                {"text": "Отложить на 1 час", "callback_data": f"remind_snooze_60_{r_id}"},
                                {"text": "На завтра утро", "callback_data": f"remind_snooze_tomorrow_{r_id}"}
                            ]
                        ]
                    else:
                        alert_text = (
                            f"<b>ВНИМАНИЕ! СРАБОТАЛО НАПОМИНАНИЕ!</b>\n\n"
                            f"<b>Задача:</b> <code>{task}</code>\n"
                            f"<b>Время:</b> <b>{dt}</b> (<i>прямо сейчас!</i>)\n\n"
                            f"<i>Что сделать с напоминанием?</i>"
                        )
                        btn_rows = [
                            [
                                {"text": "Выполнено", "callback_data": f"remind_done_{r_id}"},
                                {"text": "Отложить на 1 час", "callback_data": f"remind_snooze_60_{r_id}"}
                            ],
                            [
                                {"text": "На завтра утро (09:00)", "callback_data": f"remind_snooze_tomorrow_{r_id}"},
                                {"text": "Удалить", "callback_data": f"remind_del_{r_id}"}
                            ]
                        ]
                    markup = {"inline_keyboard": btn_rows}
                    data = {
                        "chat_id": AUTHORIZED_CHAT_ID,
                        "text": alert_text,
                        "parse_mode": "HTML",
                        "reply_markup": json.dumps(markup)
                    }
                    post_data = urllib.parse.urlencode(data).encode("utf-8")
                    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=post_data)
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        if not json.load(resp).get("ok"):
                            continue
                    acknowledge_reminder_delivery(r)
                    log_info("RemindersWatchdog", "trigger", f"Напоминание #{r_id} отправлено: {r.get('text')}")
                    print(f"[*] [ВЕКТОР] Сработало напоминание #{r_id}: '{r.get('text')}' — аларм отправлен в Telegram!")
        except Exception as err:
            log_error("RemindersWatchdog", "reminders_watchdog_loop", f"Ошибка проверки напоминаний: {err}", exc=err)
        time.sleep(5)


def ai_model_health_watchdog_loop():
    """ Фоновый поток: периодически проверяет статус доступности модели OpenAI GPT-5 (каждые 15 минут) """
    time.sleep(10)
    while True:
        try:
            from chatgpt_engine import check_openai_api_health
            check_openai_api_health()
        except Exception:
            pass
        time.sleep(900)

def autonomous_scheduler_247():
    """
    Автономный планировщик задач 24/7:
    - Ежедневный отчет в 20:00 (daily_bot_audit)
    - Еженедельный аудит в Пн в 10:00 (weekly_bot_audit)
    - Автоматический мастер-бэкап каждые 12 часов (backup_all_project_data)
    - Авто-очистка мусора каждые 6 часов (pc_maintenance)
    """
    print("[*] [ВЕКТОР] Автономный планировщик регулярных задач 24/7 запущен...")
    last_daily_date = ""
    last_weekly_week = ""
    last_backup_time = time.time()
    last_cleanup_time = time.time()
    last_diary_sync_time = 0.0
    last_chat_sort_slot = ''

    time.sleep(15) # Пауза при запуске

    while True:
        try:
            now = time.localtime()
            today_str = time.strftime("%Y-%m-%d", now)
            current_hour = now.tm_hour
            current_min = now.tm_min
            weekday = now.tm_wday # 0 = Понедельник
            week_str = f"{now.tm_year}-W{time.strftime('%V', now)}"

            # 1. Ежедневный тематический отчет (20:00) - отключен по директиве владельца
            # if current_hour == 20 and current_min >= 0 and today_str != last_daily_date:
            #     try:
            #         from daily_bot_audit import generate_daily_topic_report
            #         generate_daily_topic_report()
            #         last_daily_date = today_str
            #         log_info("AutonomousScheduler", "daily_report", f"Ежедневный отчет за {today_str} успешно сформирован и отправлен.")
            #     except Exception as e:
            #         log_error("AutonomousScheduler", "daily_report", f"Ошибка отправки ежедневного отчета: {e}", exc=e)

            # 2. Еженедельный тематический аудит (Понедельник, 10:00)
            if weekday == 0 and current_hour == 10 and current_min >= 0 and week_str != last_weekly_week:
                try:
                    from weekly_bot_audit import generate_weekly_topic_report
                    generate_weekly_topic_report()
                    last_weekly_week = week_str
                    log_info("AutonomousScheduler", "weekly_audit", f"Еженедельный аудит за неделю {week_str} успешно сформирован.")
                except Exception as e:
                    log_error("AutonomousScheduler", "weekly_audit", f"Ошибка отправки еженедельного аудита: {e}", exc=e)

            # 3. Периодический мастер-бэкап (каждые 12 часов)
            if time.time() - last_backup_time >= 43200:
                try:
                    from backup_all_project_data import backup_all_data
                    backup_all_data()
                    last_backup_time = time.time()
                    log_info("AutonomousScheduler", "auto_backup", "Плановый мастер-бэкап успешно обновлен.")
                except Exception as e:
                    log_error("AutonomousScheduler", "auto_backup", f"Ошибка авто-бэкапа: {e}", exc=e)

            # 4. Периодическая очистка мусора ПК (каждые 6 часов)
            if time.time() - last_cleanup_time >= 21600:
                try:
                    from pc_maintenance import clean_system_junk
                    cleaned = clean_system_junk()
                    last_cleanup_time = time.time()
                    log_info("AutonomousScheduler", "auto_cleanup", f"Плановая очистка ПК выполнена ({cleaned} файлов очищено).")
                except Exception as e:
                    log_error("AutonomousScheduler", "auto_cleanup", f"Ошибка очистки мусора: {e}", exc=e)

            # 5. Фоновая синхронизация Ежедневника с облаком (каждые 15 минут)
            if os.environ.get("VECTOR_DISABLE_CLOUD_SYNC") != "1" and time.time() - last_diary_sync_time >= 900:
                try:
                    import diary_sync
                    ok_sync, info_sync = diary_sync.sync_diary_bidirectional(timeout_sec=25, retries=1)
                    last_diary_sync_time = time.time()
                    if ok_sync:
                        log_info("AutonomousScheduler", "diary_sync", f"Фоновая синхронизация ежедневника: {info_sync}")
                except Exception as e:
                    last_diary_sync_time = time.time()
                    log_warning("AutonomousScheduler", "diary_sync", f"Ошибка синхронизации ежедневника: {e}")

            # 6. Автоматический разбор и зачистка чата Telegram (ОТКЛЮЧЕНО)
            # Примечание: фоновая зачистка чата по расписанию отключена, чтобы не удалять диалог
            # и не сбрасывать бота в экран со кнопкой "Старт".
            pass

        except Exception as sched_err:
            log_error("AutonomousScheduler", "loop", f"Ошибка цикла планировщика: {sched_err}", exc=sched_err)

        time.sleep(30)

def open_update_inbox(path):
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS updates (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS cursor (offset INTEGER NOT NULL)")
    return db


def enqueue_updates(db, updates):
    with db:
        db.executemany(
            "INSERT OR IGNORE INTO updates (id, payload) VALUES (?, ?)",
            [(update["update_id"], json.dumps(update)) for update in updates],
        )
        db.execute("DELETE FROM cursor")
        db.execute("INSERT INTO cursor (offset) VALUES (?)", (max(update["update_id"] for update in updates) + 1,))


def drain_update_inbox(db, process_update):
    while True:
        row = db.execute("SELECT id, payload FROM updates ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return
        update_id, payload = row
        process_update(json.loads(payload))
        with db:
            db.execute("DELETE FROM updates WHERE id = ?", (update_id,))


def main_polling_loop():
    lock_fd = acquire_single_instance_lock()
    config = load_config()
    token = config.get("telegram_bot_token")
    offset = None

    if not token:
        print("Ошибка: Токен Telegram не найден в конфигурации.")
        return

    # ────────────────────────────────────────────────────────────────
    # ПРИМЕЧАНИЕ: Напоминания (reminders) обрабатываются исключительно
    # в background_engine.py (worker_reminders) для исключения двойных
    # уведомлений. Здесь watchdog НЕ запускается.
    # ────────────────────────────────────────────────────────────────

    # Запуск фонового стража доступности ИИ-моделей (GPT-5 / Gemini)
    t_ai = threading.Thread(target=ai_model_health_watchdog_loop, daemon=True)
    t_ai.start()

    # Запуск автономного планировщика регулярных задач 24/7
    t_sched = threading.Thread(target=autonomous_scheduler_247, daemon=True)
    t_sched.start()

    # Обновление команд бота в Telegram API при каждом старте (Zero-Emoji Tier-1)
    try:
        setup_bot_commands()
        print("[+] [ВЕКТОР] Команды бота обновлены в Telegram API (Zero-Emoji)")
    except Exception as e:
        print(f"[!] [ВЕКТОР] Ошибка обновления команд: {e}")

    # Высокоскоростная сессия с Keep-Alive для Long Polling
    poll_session = requests.Session()
    adapter = HTTPAdapter(pool_connections=15, pool_maxsize=25, max_retries=Retry(total=2, backoff_factor=0.1))
    poll_session.mount("https://", adapter)
    poll_session.mount("http://", adapter)

    print("[*] [ВЕКТОР] Бот запущен на Keep-Alive с очередью обновлений 24/7...")

    def _worker_process_update(up):
        up_id = up.get("update_id", 0)
        try:
            process_single_update(up)
        except Exception as up_err:
            log_error("VectorPolling", "process_single_update", f"Ошибка обработки update_id={up_id}: {up_err}", exc=up_err)
            # Аварийное уведомление владельцу о сбое обработки
            try:
                chat_id = None
                msg = up.get("message") or up.get("callback_query", {}).get("message")
                if msg:
                    chat_id = msg.get("chat", {}).get("id")
                if chat_id:
                    err_text = f"[!] <b>Сбой обработки запроса:</b>\n<code>{html.escape(str(up_err)[:500])}</code>\n\n<i>Повторите попытку или вернитесь в главное меню.</i>"
                    import urllib.request as _ur
                    _ur.urlopen(_ur.Request(
                        f"https://api.telegram.org/bot{token}/sendMessage",
                        data=json.dumps({"chat_id": chat_id, "text": err_text, "parse_mode": "HTML"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"}
                    ), timeout=5)
            except Exception:
                pass  # Не даём аварийному уведомлению уронить воркер

    inbox_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".telegram_updates.db")
    with closing(open_update_inbox(inbox_path)) as inbox:
        saved_cursor = inbox.execute("SELECT offset FROM cursor").fetchone()
        if saved_cursor:
            offset = saved_cursor[0]
        while True:
            try:
                drain_update_inbox(inbox, _worker_process_update)
                params = {"timeout": 20}
                if offset:
                    params["offset"] = offset

                url = f"https://api.telegram.org/bot{token}/getUpdates"
                resp = poll_session.get(url, params=params, timeout=35)
                if resp.status_code == 200:
                    res = resp.json()
                    if res.get("ok") and res.get("result"):
                        updates = res["result"]
                        enqueue_updates(inbox, updates)
                        offset = max(update["update_id"] for update in updates) + 1
                else:
                    try:
                        err_json = resp.json()
                    except Exception:
                        err_json = {"description": resp.text[:200]}
                    delay = handle_telegram_api_error(resp.status_code, err_json)
                    time.sleep(delay)

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, socket.timeout, ConnectionResetError) as net_e:
                time.sleep(0.1)
            except Exception as e:
                err_str = str(e).lower()
                if "timed out" not in err_str and "temporary failure" not in err_str and "handshake" not in err_str:
                    log_error("VectorPolling", "main_polling_loop", f"Ошибка в цикле опроса: {e}", exc=e)
                time.sleep(1)

if __name__ == "__main__":
    main_polling_loop()
