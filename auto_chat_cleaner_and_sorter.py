#!/usr/bin/env python3
"""
ИИ-ВЕКТОР: 24/7 Автоматический Разбор и Очистка Чатов Telegram (2 раза в день: 10:00 и 20:00).
- Чистит диалоги с @vsr_guard_bot и @Performance555_bot.
- Вся поступающая информация сохраняется в соответствующие папки на ПК:
  * Вектор: 1_Спорт, 2_Работа, 3_Общее.
  * Boxing Performance: Спорт/Разное/.
- Удаляет отработанные сообщения, сохраняя строго 1 экран меню (Zero Clutter).
"""

import os
import sys
import json
import time
import asyncio
from telethon import TelegramClient

SESSION_PATH = os.path.expanduser("~/.config/antigravity-email/vektor_user.session")
API_ID = 17349
API_HASH = "344583e45741c457fe1862106095a5eb"
NOTES_PATH = "/home/home/Документы/2/notes.json"
SPORT_RAZNOE_DIR = "/home/home/Документы/2/Спорт/Разное"
os.makedirs(SPORT_RAZNOE_DIR, exist_ok=True)

def classify_text(text):
    t_lower = text.lower()
    if any(k in t_lower for k in ["бокс", "сфп", "офп", "петл", "лап", "спарринг", "тренировк", "спорт", "чсс", "пульс", "арапов", "петросян", "шкурапат", "ленар"]):
        return "1_Спорт", "Спорт"
    elif any(k in t_lower for k in ["615", "котово", "парадигм", "смет", "кс-2", "кс-3", "аоср", "прораб", "акт", "труб", "договор", "работа"]):
        return "2_Работа", "Работа"
    return "3_Общее", "Общее"

async def _clean_vector_bot(client):
    try:
        bot_entity = await client.get_entity("@vsr_guard_bot")
        messages = await client.get_messages(bot_entity, limit=50)
        
        with open(NOTES_PATH, "r", encoding="utf-8") as f:
            notes = json.load(f)
        existing_texts = {n.get("text", "").strip() for n in notes}

        to_delete = []
        card_msg = None

        # 1. Определяем актуальную карточку бота (сообщение с кнопками или заголовок Вектора)
        for m in messages:
            txt = (m.raw_text or "").strip()
            is_from_bot = not getattr(m, 'out', True)
            has_buttons = bool(getattr(m, 'buttons', None))
            if (has_buttons or is_from_bot) and any(h in txt for h in [
                "ВЕКТОР", "МЕНЮ", "ЦЕНТР УПРАВЛЕНИЯ", "РЕЕСТР", "ЗАДАЧ",
                "ЗАМЕТКИ", "ПАРОЛИ", "НАПОМИНАНИЯ", "ПОЧТА", "Одно Карточное Окно"
            ]):
                card_msg = m
                break

        # Если явная карточка не определена, защищаем последнее сообщение от бота
        if not card_msg:
            for m in messages:
                if not getattr(m, 'out', True):
                    card_msg = m
                    break

        # Если нет сообщений бота, защищаем самое свежее сообщение диалога
        if not card_msg and messages:
            card_msg = messages[0]

        card_id = card_msg.id if card_msg else None

        for m in messages:
            txt = (m.raw_text or "").strip()
            if not txt:
                continue

            # Защита: активная карточка интерфейса НИКОГДА не удаляется
            if card_id and m.id == card_id:
                continue

            # 2. Строгий фильтр: ИГНОРИРОВАТЬ любые ответы бота, системные карточки и команды
            is_outgoing = getattr(m, 'out', True)
            is_bot_echo = txt.startswith((
                "🎯 ВЕКТОР", "🤖", "🔎", "📊", "📋", "🟢 ЗАМЕТКА", "🗑",
                "☁️", "🚨", "⚠️", "🔐", "📌 БОТ ВЕКТОР", "💳", "✨", "🥊", "📖", "ВЕКТОР"
            ))
            is_command = txt.startswith(("/", "задачи", "меню", "start", "старт", "поиск", "расход"))
            is_sensitive = any(k in txt.lower() for k in ["пароль", "password", "ghp_", "rnd_"])

            # Сохраняем в заметки ТОЛЬКО реальные пользовательские мысли/сообщения
            if is_outgoing and not is_bot_echo and not is_command and not is_sensitive and len(txt) > 5:
                if txt not in existing_texts:
                    cat_key, cat_name = classify_text(txt)
                    new_id = max([n.get("id", 0) for n in notes] + [0]) + 1
                    new_note = {
                        "id": new_id,
                        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "text": txt,
                        "type": "текст",
                        "category": cat_key,
                        "category_name": cat_name
                    }
                    notes.append(new_note)
                    existing_texts.add(txt)
                    
                    cat_dir = os.path.join("/home/home/Документы/2/База_Заметок", cat_key)
                    os.makedirs(cat_dir, exist_ok=True)
                    title = txt.split("\n")[0][:30].replace("/", "_").replace(" ", "_")
                    filename = f"note_{new_id:03d}_{title}.md"
                    with open(os.path.join(cat_dir, filename), "w", encoding="utf-8") as nf:
                        nf.write(f"# ЗАМЕТКА #{new_id} [{cat_name.upper()}]\n\n{txt}\n")

            to_delete.append(m.id)

        # Гарантия безопасности: card_id никогда не должен оказаться в списке на удаление
        if card_id and card_id in to_delete:
            to_delete.remove(card_id)

        with open(NOTES_PATH, "w", encoding="utf-8") as f:
            json.dump(notes, f, ensure_ascii=False, indent=2)

        if to_delete:
            await client.delete_messages(bot_entity, to_delete, revoke=True)
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Очищен диалог @vsr_guard_bot ({len(to_delete)} сообщений, главное меню сохранено).")
    except Exception as e:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Ошибка очистки @vsr_guard_bot: {e}")

async def _clean_boxing_bot(client):
    """
    🛡 ЗАПРЕТ УДАЛЕНИЯ: Сообщения и история в диалоге с @Performance555_bot
    никогда не удаляются. Сохраняется полная история утренних замеров, рапортов и карточек.
    """
    return

async def _run_cleaner_async():
    if not os.path.exists(SESSION_PATH):
        return False
    import subprocess
    was_running = False
    try:
        chk = subprocess.run(["systemctl", "--user", "is-active", "vector-userbot.service"], capture_output=True, text=True)
        if chk.stdout.strip() == "active":
            was_running = True
            subprocess.run(["systemctl", "--user", "stop", "vector-userbot.service"], check=False)
            time.sleep(0.5)

        client = TelegramClient(SESSION_PATH, API_ID, API_HASH)
        await client.connect()
        await _clean_vector_bot(client)
        # 🥊 _clean_boxing_bot намеренно отключен навсегда (сохраняем историю Boxing Lab)
        await client.disconnect()
        return True
    except Exception as e:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Ошибка авто-очистки: {e}")
        return False
    finally:
        if was_running:
            subprocess.run(["systemctl", "--user", "start", "vector-userbot.service"], check=False)

def run_chat_sort_and_cleanup():
    return asyncio.run(_run_cleaner_async())

if __name__ == "__main__":
    run_chat_sort_and_cleanup()
