"""Адаптер Telegram Business.

Как это работает:
1. Менеджер подключает бота в Telegram: Настройки → Автоматизация чатов
   (до мая 2026: Telegram для бизнеса → Чат-боты) → добавляет бота. В BotFather у бота
   должен быть включён Secretary Mode (раньше Business Mode). Premium с Bot API 10.0 не нужен.
2. Telegram присылает business_connection — сохраняем подключение.
3. Сообщения клиентов в личных чатах менеджера приходят как business_message.
4. Ответ клиенту уходит от имени менеджера через business_connection_id.

Ограничение Telegram: ответить можно только в чатах, где клиент писал
за последние 24 часа.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import re
import statistics
import sqlite3
import time
from dataclasses import replace

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import (TelegramAPIError, TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (BusinessConnection, BusinessMessagesDeleted, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

from .. import db as D
from ..placements_query import BOOKING_LABEL, manager_booking_url
from ..services import EDIT_REQUIRED_MESSAGE, Services, can_send_draft, copies_rejected_draft
from .flow import HOLDING_NOT_SENT, HOLDING_SENT, process_client_message
from .observation import observe
from . import voice

log = logging.getLogger(__name__)

_DRAFT_ID_RE = re.compile(r"(?:Черновик|Вопрос) #(\d+)")


class MessageBuffer:
    """Склейка сообщений клиента, присланных подряд: «Здравствуйте» / «сколько стоит экран» / «на месяц».

    Бот ждёт паузу в несколько секунд и отвечает на всё сразу, а не на каждый кусок отдельно.
    """
    def __init__(self) -> None:
        # (id сообщения, текст): клиент может поправить или удалить сообщение, пока бот ждёт
        self.parts: dict[tuple[str, int], list[tuple[int, str]]] = {}
        self.names: dict[tuple[str, int], str] = {}  # имя клиента для карточки менеджеру
        self.timers: dict[tuple[str, int], asyncio.Task] = {}

    def take(self, key: tuple[str, int]) -> str:
        return "\n".join(text for _, text in self.parts.pop(key, []))


def draft_keyboard(dialog_id: int, *, allow_send: bool = True) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text="Пропустить", callback_data=f"skip:{dialog_id}")]
    if allow_send:
        buttons.insert(0, InlineKeyboardButton(text="Отправить", callback_data=f"send:{dialog_id}"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


# --- подключение бота к аккаунту менеджера ---
def save_connection(bc: BusinessConnection, services: Services) -> D.Connection:
    can_reply = bool(bc.rights.can_reply) if bc.rights else bool(bc.can_reply)
    return services.db.upsert_connection(
        bc.id, bc.user.id, bc.user_chat_id, bc.is_enabled, can_reply, services.settings.default_mode,
    )


async def on_business_connection(bc: BusinessConnection, bot: Bot, services: Services) -> None:
    conn = save_connection(bc, services)
    services.owner_names[bc.user.id] = bc.user.full_name + (f" (@{bc.user.username})" if bc.user.username else "")
    can_reply = conn.can_reply
    if not conn.approved:
        # Бот публичный: подключить его может любой, кто знает имя. Чужие аккаунты ждут разрешения,
        # иначе их клиенты тратили бы нашу модель
        services.event("Новый запрос подключения бота — "
                       "ждёт разрешения: Обзор → Подключения")
        if bc.is_enabled:
            await safe_send(bot, bc.user_chat_id, "Этот бот работает только для менеджеров компании. "
                                                  "Запрос на подключение отправлен администратору.")
        return
    services.event("Менеджер " + ("отключил бота" if not bc.is_enabled else
                   "подключил бота без права отвечать" if not can_reply else f"подключил бота, режим: {mode_name(conn.mode)}"))
    if not bc.is_enabled:
        text = "Бот отключён от вашего аккаунта."
    elif conn.mode == "off":
        text = ("Бот выключен: не отвечает клиентам и не сохраняет переписку. "
                "Включить: /mode observe (наблюдение), /mode draft (черновики) или /mode auto (автоответ).")
    elif conn.mode == "observe":
        text = ("Наблюдение включено. Клиентам не отвечаю: сохраняю переписку, замеряю, через сколько вы отвечаете, "
                "и предлагаю факты в «Обучении». Выключить совсем: /mode off.")
    elif not can_reply:
        text = "Бот подключён, но без права отвечать. Разрешите ему отвечать: Настройки → Автоматизация чатов."
    else:
        text = (f"Бот подключён. Режим: {mode_name(conn.mode)}.\n"
                "Сменить режим: /mode observe (наблюдение), /mode draft (черновики), /mode auto (автоответ), "
                "/mode off (выключить).\n\n"
                "Совет: в «Автоматизации чатов» исключите контакты — тогда бот не будет "
                "отвечать друзьям и семье, только новым клиентам.")
    await safe_send(bot, bc.user_chat_id, text)


# --- сообщения в личных чатах менеджера ---
async def on_business_message(message: Message, bot: Bot, services: Services, buffer: TelegramBuffer) -> None:
    conn = services.db.get_connection(message.business_connection_id or "")
    if conn is None and message.business_connection_id:
        # Подключение было, пока бот не работал (или база пересоздана) — спросим у Telegram
        try:
            conn = save_connection(await bot.get_business_connection(message.business_connection_id), services)
        except TelegramAPIError:
            conn = None
    if not conn or not conn.enabled:
        services.event("Пришло сообщение, но бот не подключён к этому аккаунту — пропускаю")
        return
    if not conn.approved:
        return  # чужой аккаунт ещё не одобрен в админке — модель не тратим
    chat_id = message.chat.id
    chat = chat_title(message)
    # Неразрешённый чат наблюдения: имя только в памяти — по нему владелец решает, рабочий ли это чат
    if conn.mode == D.OBSERVE and not services.privacy.allowed(conn.id, chat_id):
        services.chat_names.remember(chat_id, chat)
        return
    services.chat_names[chat_id] = chat
    # Наш же ответ: Telegram присылает его обратно от имени менеджера. Без этой
    # проверки бот после каждого своего ответа ставил бы себя на паузу.
    if message.sender_business_bot:
        return
    # Приветствие и «нет на месте» Telegram шлёт сам от имени менеджера. Это не менеджер за клавиатурой:
    # пауза здесь заглушила бы бота ровно тогда, когда менеджера нет
    if message.is_from_offline:
        services.event(f"{chat}: автоответ Telegram (приветствие или «нет на месте») — не мешаю. "
                       "Совет: выключите их, пока работает автоответ бота")
        return
    # С Bot API 10.0 бизнес-бот может отвечать другим ботам — не даём двум ботам переписываться бесконечно
    if message.from_user and message.from_user.is_bot:
        return
    if conn.mode == "off":
        return  # выключен: ни ответа, ни паузы, ни записи
    if services.speech.enabled and (message.voice or message.audio):
        if not voice.allowed(services, conn.id, chat_id):
            return
        if is_stale(message.date, services.settings.stale_message_minutes) and conn.mode != D.OBSERVE:
            return
        transcript = await voice.telegram_text(services, bot, message)
        conn = voice.allowed(services, conn.id, chat_id)
        if not conn:
            return
        if transcript:
            manager_voice = bool(message.from_user and message.from_user.id == conn.owner_user_id)
            if conn.mode == D.OBSERVE or manager_voice:
                message = message.model_copy(update={"text": transcript})
            else:
                result = await voice.client_draft(services, conn.id, chat_id, transcript, client_name(message))
                if result:
                    dialog_id, card, has_draft = result
                    await safe_send(bot, conn.owner_chat_id, card,
                                    reply_markup=draft_keyboard(dialog_id) if has_draft else None,
                                    services=services, connection_id=conn.id)
                return
    if conn.mode == D.OBSERVE:
        # Наблюдение: журнал с правками и кандидаты в базу (observe), а для нового сообщения — ещё файл переписки
        # и замер, через сколько ответил менеджер. Повторная доставка того же сообщения замер не задваивает
        text = message.text or message.caption or f"[{media_kind(message) or 'нетекстовое сообщение'}]"
        if await observe(message, services, conn, text):
            record_wait(services, conn, chat, message, text)
        return
    # Пишет сам менеджер (текст, фото, голосовое — что угодно): бот замолкает в этом чате
    if message.from_user and message.from_user.id == conn.owner_user_id:
        # Пауза считается от времени сообщения: после простоя (сон ноутбука, перезапуск) старые
        # ответы менеджера приходят пачкой и не должны заново глушить бота на полчаса
        left = services.settings.manager_pause_minutes - age_minutes(message.date)
        if left > 0:
            services.db.pause_chat(conn.id, chat_id, left)
            services.event(f"{chat}: менеджер написал сам — бот молчит в этом чате "
                           f"{max(1, round(left))} мин (снять: /resume)")
        # Ответ менеджера на свежий вопрос клиента — кандидат в базу знаний (утверждает менеджер)
        question = services.db.last_question(conn.id, chat_id)
        if message.text and question and not is_stale(message.date, services.settings.stale_message_minutes):
            await collect_quietly(services, "chat", conn.id, chat_id, None, question, message.text)
        return
    # Подпись к фото или файлу — тот же вопрос, что и текст
    text = message.text or message.caption
    if not text:
        kind = media_kind(message)
        if kind and not is_stale(message.date, services.settings.stale_message_minutes) \
                and not services.db.is_paused(conn.id, chat_id):
            await hand_media_to_manager(bot, services, conn, chat_id, kind, client_name(message))
        return  # стикеры и гифки молча пропускаем
    # Сообщение пролежало в очереди, пока бот был выключен: менеджер мог уже ответить сам
    if services.db.is_paused(conn.id, chat_id):
        services.event(f"{chat}: «{short(text, 60)}» — чат на паузе, бот молчит (снять: /resume)")
        return

    key = (conn.id, chat_id)
    inbox = services.db.telegram_inbox
    if not inbox.put(key, message.message_id, text, conn.mode, message.date.timestamp()):
        if key not in buffer.timers and inbox.pending(key):
            buffer.schedule(bot, services, key, float(services.current()["merge_seconds"]))
        return
    if is_stale(message.date, services.settings.stale_message_minutes):
        # При долгом простое менеджер мог ответить вручную. Вопрос остаётся виден в админке.
        services.db.log_dialog(connection_id=conn.id, chat_id=chat_id, question=text, answer="", decision="escalate",
                               reason="telegram_backlog", confidence=0, status=D.ESCALATED, sources=[],
                               latency_ms=0, mode=conn.mode, kb_version=services.kb_version,
                               before_commit=lambda dialog: inbox.mark_delivery(key, [message.message_id], dialog))
        inbox.finish(key, [message.message_id])
        return
    buffer.live.setdefault(key, {})[message.message_id] = (text, client_name(message))
    delay = float(services.current()["merge_seconds"])
    if delay > 0:
        buffer.schedule(bot, services, key, delay)
    else:
        try:
            await flush_messages(bot, services, buffer, key)
        except sqlite3.OperationalError:
            raise  # запись уже в inbox, ошибку обработает middleware
        except Exception:
            buffer.schedule(bot, services, key, 5)
            raise


async def on_edited_business_message(message: Message, buffer: TelegramBuffer, services: Services) -> None:
    """Клиент поправил сообщение, пока бот ждал паузы, — отвечаем на исправленный текст."""
    conn = services.db.get_connection(message.business_connection_id or "")
    if conn and conn.mode == "off":
        return
    if conn and conn.enabled and conn.approved and conn.mode == "observe":
        if not message.sender_business_bot and not message.is_from_offline \
                and not (message.from_user and message.from_user.is_bot):
            await observe(message, services, conn,
                          message.text or message.caption or f"[{media_kind(message) or 'нетекстовое сообщение'}]")
        return
    key = (message.business_connection_id or "", message.chat.id)
    text = message.text or message.caption
    if text:
        async with services.chat_lock(*key):
            services.db.telegram_inbox.edit(key, message.message_id, text)
            cached = buffer.live.get(key, {})
            if message.message_id in cached:
                cached[message.message_id] = (text, cached[message.message_id][1])


async def on_deleted_business_messages(event: BusinessMessagesDeleted, buffer: TelegramBuffer, services: Services) -> None:
    """Удалённая часть не должна вернуться после повторной доставки или перезапуска."""
    key = (event.business_connection_id, event.chat.id)
    async with services.chat_lock(*key):
        services.db.delete_observations(*key, event.message_ids)
        services.db.telegram_inbox.finish(key, event.message_ids)
        for mid in event.message_ids:
            buffer.live.get(key, {}).pop(mid, None)


MEDIA_KINDS = {"voice": "голосовое сообщение", "video_note": "видеосообщение", "audio": "аудио",
               "photo": "фото", "video": "видео", "document": "файл"}


def chat_title(message: Message) -> str:
    """Имя собеседника в личном чате менеджера — для ленты событий в админке."""
    return getattr(message.chat, "full_name", "") or str(message.chat.id)


def client_name(message: Message) -> str:
    """«Иван Петров (@ivan)» — чтобы менеджер понял, в каком чате отвечать."""
    user = message.from_user or message.chat
    name = getattr(user, "full_name", "") or "клиент"
    return f"{name} (@{user.username})" if getattr(user, "username", None) else name


def media_kind(message: Message) -> str | None:
    if getattr(message, "animation", None):
        return None  # у гифки Telegram заполняет и document — это не файл, молча пропускаем
    return next((name for attr, name in MEDIA_KINDS.items() if getattr(message, attr, None)), None)


async def hand_media_to_manager(bot: Bot, services: Services, conn: D.Connection, chat_id: int, kind: str,
                                client: str = "клиент") -> None:
    """Голосовое, фото без подписи, файл: бот их не разбирает — разговор забирает менеджер."""
    current = services.db.get_connection(conn.id)
    if not current or current.mode in D.SILENT_MODES:
        return
    # Пауза — до первого await: альбом из пяти фото приходит пятью сообщениями сразу,
    # а «Уточню и вернусь» и карточка менеджеру нужны одни
    services.db.pause_chat(conn.id, chat_id, services.settings.manager_pause_minutes)
    auto = conn.mode == "auto" and services.auto_allowed()
    holding = services.assistant.holding_message
    services.db.log_dialog(connection_id=conn.id, chat_id=chat_id, question=f"[{kind}]",
                           answer=holding if auto else "", decision="escalate", reason="media",
                           confidence=0.0, status=D.ESCALATED, sources=[], latency_ms=0, mode=conn.mode,
                           kb_version=services.kb_version)
    sent = auto and conn.can_reply and await send_to_client(bot, services, conn.id, chat_id, services.sign(holding))
    current = services.db.get_connection(conn.id)
    if not current or current.mode in D.SILENT_MODES:
        return
    services.event(f"{client}: {kind} — бот такие не разбирает, передал менеджеру")
    await safe_send(bot, conn.owner_chat_id,
                    f"{client} прислал(а) {kind} — бот такие не разбирает, ответьте сами.\n"
                    f"{HOLDING_SENT + ' ' if sent else ''}"
                    f"Бот молчит в этом чате {services.settings.manager_pause_minutes} мин.",
                    services=services, connection_id=conn.id)


class TelegramBuffer:
    """Таймеры только будят обработчик. Источник вопросов — SQLite."""

    def __init__(self):
        self.timers = {}
        self.tasks = set()
        self.live = {}

    def schedule(self, bot, services, key, delay):
        old = self.timers.pop(key, None)
        if old is not None:
            old.cancel()
        task = asyncio.create_task(self._later(bot, services, key, delay))
        self.timers[key] = task
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _later(self, bot, services, key, delay):
        await asyncio.sleep(delay)
        self.timers.pop(key, None)
        try:
            await with_storage_retry(lambda: flush_messages(bot, services, self, key), services)
        except sqlite3.OperationalError:
            return  # вопрос остаётся в inbox до восстановления
        except Exception:
            log.exception("Не удалось обработать сохранённый вопрос Telegram")
            if key not in self.timers:
                self.schedule(bot, services, key, 5)

    async def restore(self, bot, services, **kwargs):
        inbox = services.db.telegram_inbox
        inbox.reconcile_delivery()
        for key in inbox.keys():
            self.schedule(bot, services, tuple(key), float(services.current()["merge_seconds"]))

    async def stop(self, **kwargs):
        tasks = list(self.tasks)
        self.timers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def flush_messages(bot, services, buffer, key):
    inbox = services.db.telegram_inbox
    async with services.chat_lock(*key):
        inbox.reconcile_delivery(key)
        rows = inbox.pending(key)
        # Только в памяти сохраняем исходный текст (например телефон для карточки).
        # После перезапуска используются маскированный вопрос и известное имя чата.
        mids = [row["mid"] for row in rows]
        live = buffer.live.pop(key, {})
        if not rows:
            return
        client = live.get(mids[-1], ("", services.chat_names.get(key[1], "")))[1]
        text = "\n".join(live.get(row["mid"], (row["text"], ""))[0] for row in rows)
        if services.db.is_paused(*key):
            services.db.log_dialog(connection_id=key[0], chat_id=key[1], question=text, answer="", decision="escalate",
                                   reason="manager_takeover", confidence=0, status=D.ESCALATED, sources=[],
                                   latency_ms=0, mode=rows[-1]["mode"], kb_version=services.kb_version,
                                   before_commit=lambda dialog: inbox.mark_delivery(key, mids, dialog))
        else:
            stale = time.time() - rows[-1]["sent_at"] > services.settings.stale_message_minutes * 60
            draft = stale or any(row["mode"] == "draft" for row in rows)
            await _answer_client(bot, services, *key, text, client, batch=(key, mids), force_draft=draft,
                                 received_at=min(r["sent_at"] for r in rows))
        inbox.finish(key, mids)


async def with_storage_retry(operation, services):
    for attempt in range(31):
        try:
            return await operation()
        except sqlite3.OperationalError as exc:
            if attempt == 30 or str(exc).lower() not in {"database is locked", "database is busy"}:
                note = f"Telegram: ошибка SQLite после {attempt + 1} попыток: {exc}"
                log.exception(note)
                services.event(note)
                raise
            await asyncio.sleep(2)


async def retry_storage(handler, event, data):
    if event.event_type in {"business_message", "edited_business_message", "deleted_business_messages"}:
        return await with_storage_retry(lambda: handler(event, data), data["services"])
    return await handler(event, data)


async def answer_client(bot: Bot, services: Services, connection_id: str, chat_id: int, text: str,
                        client: str = "") -> None:
    async with services.chat_lock(connection_id, chat_id):
        await _answer_client(bot, services, connection_id, chat_id, text, client)


async def _answer_client(bot: Bot, services: Services, connection_id: str, chat_id: int, text: str,
                         client: str = "", *, batch=None, force_draft=False, received_at=None) -> None:
    inbox = services.db.telegram_inbox

    def current():
        if batch and (chat_id in services.privacy.erased or not inbox.active(*batch)):
            return None
        return services.db.get_connection(connection_id)

    conn = current()
    if not conn or not conn.enabled or not conn.approved or conn.mode in D.SILENT_MODES:
        return
    if force_draft:
        conn = replace(conn, mode="draft")
    checkpoint = (lambda dialog_id: inbox.mark_delivery(*batch, dialog_id)) if batch else None
    out = await process_client_message(services, conn, chat_id, text, client, current_connection=current,
                                       before_commit=checkpoint, received_at=received_at if received_at is not None else time.time())
    if checkpoint and not out.dialog_id:
        with services.db.conn:
            checkpoint(None)
    conn = current()
    if not conn or not conn.enabled or not conn.approved or conn.mode in D.SILENT_MODES:
        return
    outcome = ("бот ответил сам" if out.to_client and not out.to_manager
               else "клиенту «Уточню и вернусь», вопрос — менеджеру" if out.to_client
               else "черновик менеджеру" if out.with_buttons
               else "вопрос — менеджеру" if out.to_manager else "отвечать не нужно — молчит")
    dialog = services.db.get_dialog(out.dialog_id) if out.dialog_id else None
    if dialog and dialog["reason"] == "business_operation":
        out.to_client = None
        if out.to_manager:
            out.to_manager = out.to_manager.replace(HOLDING_SENT, "")
    services.event(outcome)

    # Ответ бота, а не отправленный текст: у черновика на «Берём!» место и даты есть только в нём
    url = await manager_booking_url(services, text, dialog["answer"] or "") if dialog else ""
    link_row = [InlineKeyboardButton(text=BOOKING_LABEL, url=url)] if url else []
    link_markup = InlineKeyboardMarkup(inline_keyboard=[link_row]) if link_row else None
    sent = False
    if out.to_client:
        sent = conn.can_reply and await send_to_client(bot, services, conn.id, chat_id, out.to_client)
        if sent and out.dialog_id and not out.to_manager:
            services.db.record_delivery(out.dialog_id)
        current = services.db.get_connection(conn.id)
        if not current or current.mode in D.SILENT_MODES:
            return
        if not sent and out.dialog_id and not out.to_manager:
            # Автоответ не дошёл (нет прав, прошло 24 часа) — вопрос забирает менеджер
            services.db.set_dialog_status(out.dialog_id, D.ESCALATED)
            services.event(f"{services.chat_names.get(chat_id, chat_id)}: ответ не ушёл клиенту (нет связи "
                           "с Telegram или прошло 24 часа) — передан менеджеру")
            await safe_send(bot, conn.owner_chat_id,
                            f"Не получилось отправить ответ клиенту {client}, ответьте сами.\n\nВопрос клиента:\n«{text}»",
                            services=services, connection_id=conn.id, reply_markup=link_markup)
    if sent and link_markup and not out.to_manager and not out.notice:
        await safe_send(bot, conn.owner_chat_id, f"{client} спрашивает о размещении:\n«{text}»",
                        reply_markup=link_markup, services=services, connection_id=conn.id)
    if out.notice and sent:
        services.event(f"{services.chat_names.get(chat_id, chat_id)}: клиент готов к заказу — сообщил менеджеру")
        await safe_send(bot, conn.owner_chat_id, out.notice, reply_markup=link_markup, services=services, connection_id=conn.id)
    if out.to_manager:
        card = out.to_manager if sent or not out.to_client else out.to_manager.replace(HOLDING_SENT, HOLDING_NOT_SENT)
        markup = draft_keyboard(out.dialog_id, allow_send=out.allow_send) if out.with_buttons else None
        if link_row:
            markup = InlineKeyboardMarkup(inline_keyboard=[*(markup.inline_keyboard if markup else []), link_row])
        await safe_send(bot, conn.owner_chat_id, card, reply_markup=markup, services=services, connection_id=conn.id)


# --- решения менеджера по черновикам ---
async def on_draft_decision(cb: CallbackQuery, bot: Bot, services: Services) -> None:
    action, dialog_id = cb.data.split(":")
    dialog = services.db.get_dialog(int(dialog_id))
    if not dialog or dialog["status"] not in (D.DRAFT_PENDING, D.ESCALATED):
        await cb.answer("Черновик уже обработан.")
        return
    conn = services.db.get_connection(dialog["connection_id"])
    if not conn or not conn.approved or conn.id.startswith("max:") or cb.from_user.id != conn.owner_user_id:
        await cb.answer("Нет доступа.")
        return
    if conn.mode in D.SILENT_MODES:
        await cb.answer("Бот выключен: отправка черновиков отключена." if conn.mode == "off"
                        else "Включено наблюдение: отправка черновиков отключена.")
        return

    ok = True
    if action == "skip":
        claimed = services.db.claim_dialog(dialog["id"], D.DRAFT_REJECTED)
        note = "Пропущено."
    elif not conn.can_reply:
        claimed, ok, note = True, False, send_failure(conn)
    else:
        if not can_send_draft(dialog["status"], dialog["decision"], dialog["answer"]):
            await cb.answer(EDIT_REQUIRED_MESSAGE, show_alert=True)
            return
        # Сначала закрываем черновик, потом шлём: второе нажатие, пока идёт отправка, ничего не сделает
        claimed = services.db.claim_dialog(dialog["id"], D.DRAFT_SENT)
        if claimed:
            ok = await send_to_client(bot, services, conn.id, dialog["chat_id"], services.sign(dialog["answer"]))
            note = "Отправлено клиенту." if ok else send_failure(conn)
            if ok:
                services.db.record_delivery(dialog["id"])
            else:  # вернуть черновик: менеджер сможет нажать ещё раз
                services.db.set_dialog_status(dialog["id"], dialog["status"])
    if not claimed:
        await cb.answer("Черновик уже обработан.")
        return
    await cb.answer(note[:200])
    # Сообщение старше 48 часов Telegram отдаёт без текста (InaccessibleMessage) — его не правим
    if isinstance(cb.message, Message) and cb.message.text:
        with contextlib.suppress(TelegramAPIError):
            await cb.message.edit_text(fit(f"{cb.message.text}\n\n{note}"),
                                       reply_markup=None if ok else cb.message.reply_markup)


async def on_manager_edit(message: Message, bot: Bot, services: Services) -> None:
    """Менеджер ответил на карточку своим текстом — отправляем его клиенту."""
    # Номер карточки — последний: в тексте вопроса клиента тоже может встретиться «Вопрос #5»
    ids = _DRAFT_ID_RE.findall(message.reply_to_message.text or "")
    if not ids:
        return
    dialog = services.db.get_dialog(int(ids[-1]))
    if not dialog or dialog["status"] not in (D.DRAFT_PENDING, D.ESCALATED):
        await message.answer("Этот черновик уже обработан.")
        return
    conn = services.db.get_connection(dialog["connection_id"])
    if not conn or not conn.approved or conn.id.startswith("max:") or message.from_user.id != conn.owner_user_id:
        return
    if conn.mode in D.SILENT_MODES:
        await message.answer(("Бот выключен" if conn.mode == "off" else "Включено наблюдение")
                             + ": ответьте клиенту в его чате, отправка через бота отключена.")
        return
    if not conn.can_reply:
        await message.answer(send_failure(conn))
        return
    if copies_rejected_draft(dialog, message.text):
        await message.answer(EDIT_REQUIRED_MESSAGE)
        return
    if not services.db.claim_dialog(dialog["id"], D.DRAFT_EDITED, answer=message.text):
        await message.answer("Этот черновик уже обработан.")
        return
    if await send_to_client(bot, services, conn.id, dialog["chat_id"], message.text):
        services.db.record_delivery(dialog["id"])
        await message.answer("Ваш вариант отправлен клиенту.")
        await collect_quietly(services, "card", conn.id, dialog["chat_id"], dialog["id"], dialog["question"],
                              message.text)
    else:
        services.db.set_dialog_status(dialog["id"], dialog["status"], answer=dialog["answer"])
        await message.answer(send_failure(conn))


# --- команды в личном чате с ботом ---
async def on_start(message: Message, services: Services) -> None:
    await message.answer(
        "Привет! Я ИИ-помощник менеджера по продажам: отвечаю клиентам в ваших личных чатах "
        "по прайсу и базе знаний, а сложное передаю вам.\n\n"
        "Подключите меня: Настройки → Автоматизация чатов → добавьте бота и разрешите отвечать. "
        "Контакты лучше исключить — друзьям и семье бот отвечать не будет.\n\n"
        "Команды:\n"
        "/mode off — выключить: бот молчит и ничего не сохраняет\n"
        "/mode observe — наблюдение: собираю переписку без ответов\n"
        "/mode draft — черновики: ответ сначала приходит вам\n"
        "/mode auto — автоответ: бот отвечает клиенту сам\n"
        "/mode watch — наблюдение: бот молчит и только запоминает вопросы, ваши ответы и время ответа\n"
        "/status — статистика\n"
        f"/resume — снять паузу. Когда вы пишете клиенту сами, бот молчит в этом чате "
        f"{services.settings.manager_pause_minutes} мин."
    )


def telegram_connections(services: Services, owner: int) -> list[D.Connection]:
    return [c for c in services.db.connections()
            if c.approved and c.owner_user_id == owner and not c.id.startswith("max:")]


async def on_mode(message: Message, command: CommandObject, services: Services) -> None:
    mode = (command.args or "").strip().lower()
    mode = D.MODE_ALIASES.get(mode, mode)  # «/mode watch» — прежнее имя наблюдения
    if mode not in D.MODES:
        await message.answer("Укажите режим: /mode off, /mode observe, /mode draft или /mode auto")
        return
    n = sum(services.db.set_mode(mode, connection_id=c.id) for c in telegram_connections(services, message.from_user.id))
    if n:
        services.event(f"Менеджер включил режим: {mode_name(mode)}")
        await message.answer(f"Режим: {mode_name(mode)}." + (OBSERVE_NOTE if mode == D.OBSERVE else ""))
    else:
        await message.answer("Сначала подключите бота: Настройки → Автоматизация чатов.")


# --- вечерняя сводка: что бот ответил сам, с кнопками «Ошибка» ---
def build_summary(services: Services, conn: D.Connection, since_ts: float) -> tuple[str, InlineKeyboardMarkup | None] | None:
    rows = [r for r in services.db.dialogs_since(conn.id, since_ts) if r["status"] != D.SANDBOX]
    watched = [r for r in rows if r["status"] == D.WATCH]
    rows = [r for r in rows if r["status"] != D.WATCH]
    if not rows and not watched:
        return None
    auto = [r for r in rows if r["status"] == D.SENT_AUTO]
    escalated = sum(r["status"] == D.ESCALATED for r in rows)
    drafts = len(rows) - len(auto) - escalated
    lines = [f"Итоги дня: вопросов от клиентов — {len(rows)}.",
             f"Бот ответил сам — {len(auto)}, передал вам — {escalated}, черновиков — {drafts}."] if rows else []
    if watched:
        waits = [r["reply_after_s"] / 60 for r in watched if r["reply_after_s"] is not None]
        median = f", обычно через {wait_text(statistics.median(waits))} (медиана)" if waits else ""
        lines.append(f"Наблюдение за день: обращений клиентов — {len(watched)}, вы ответили на {len(waits)}{median}.")
    shown = auto[-10:]
    if shown:
        lines += ["", "Ответы бота:"]
        for i, r in enumerate(shown, 1):
            lines.append(f"{i}. «{short(r['question'], 80)}» → {short(r['answer'], 140)}")
        lines += ["", "Если ответ неверный, нажмите его номер: отмечу как ошибку, и бот будет на нём проверяться."]
    buttons = [InlineKeyboardButton(text=f"Ошибка {i}", callback_data=f"flag:{r['id']}") for i, r in enumerate(shown, 1)]
    markup = InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 3] for i in range(0, len(buttons), 3)]) if buttons else None
    return "\n".join(lines), markup


async def maybe_send_summaries(bot: Bot, services: Services, now: dt.datetime | None = None) -> int:
    """Раз в день после заданного времени прислать менеджерам итоги. Возвращает число сводок."""
    when = services.current()["summary_time"]
    now = now or services.local_now()
    today = now.strftime("%Y-%m-%d")
    if not when or now.strftime("%H:%M") < when or services.db.get_settings().get("summary_sent") == today:
        return 0
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    sent = 0
    for conn in services.db.connections():
        if not conn.approved or conn.mode == "off":
            continue  # в наблюдении сводка приходит: обращения за день и через сколько вы ответили
        if conn.id.startswith("max:"):
            continue  # менеджерам MAX сводку шлёт их адаптер (max_bot.py)
        summary = build_summary(services, conn, start) if conn.enabled else None
        if summary:
            await safe_send(bot, conn.owner_chat_id, summary[0], reply_markup=summary[1],
                            services=services, connection_id=conn.id, summary=True)
            sent += 1
        if conn.enabled and (proposals := build_candidates_message(services, conn)):
            await safe_send(bot, conn.owner_chat_id, proposals[0], reply_markup=proposals[1],
                            services=services, connection_id=conn.id, summary=True)
    services.db.set_settings({"summary_sent": today})
    return sent


CANDIDATES_IN_SUMMARY = 5


def build_candidates_message(services: Services, conn: D.Connection) -> tuple[str, InlineKeyboardMarkup] | None:
    """Предложения в базу знаний из ответов менеджера: утвердить или отклонить прямо из Telegram."""
    rows = [r for r in services.db.candidates() if r["connection_id"] in (conn.id, None)]
    if not rows:
        return None
    shown = rows[:CANDIDATES_IN_SUMMARY]
    lines = [f"Предложения в базу знаний из ваших ответов клиентам — {len(rows)}.",
             "Утверждённое бот начнёт использовать в ответах. Остальные — в админке, раздел «Обучение».", ""]
    for i, r in enumerate(shown, 1):
        lines.append(f"{i}. «{short(r['question'], 90)}» → {short(r['answer'], 180)}")
        if r["note"]:
            lines.append(f"   ⚠ {short(r['note'], 140)}")
    buttons = [[InlineKeyboardButton(text=f"✓ {i}", callback_data=f"cand:ok:{r['id']}"),
                InlineKeyboardButton(text=f"✗ {i}", callback_data=f"cand:no:{r['id']}")] for i, r in enumerate(shown, 1)]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def on_candidate_decision(cb: CallbackQuery, services: Services) -> None:
    _, action, candidate_id = cb.data.split(":")
    row = services.db.get_candidate(int(candidate_id))
    owned = telegram_connections(services, cb.from_user.id)
    if not row or not owned or (row["connection_id"] and not any(c.id == row["connection_id"] for c in owned)):
        await cb.answer("Нет доступа.")
        return
    if row["status"] != "new":
        await cb.answer("Уже разобрано.")
        return
    if action == "no":
        services.db.decide_candidates([row["id"]], "rejected")
        await cb.answer("Отклонено.")
        return
    _, msg = services.approve_candidates([row["id"]], row["question"], row["answer"])
    await cb.answer(msg[:200])


async def collect_quietly(services: Services, source: str, connection_id: str, chat_id: int, dialog_id: int | None,
                          question: str, manager_text: str) -> None:
    """Сбор кандидатов не должен мешать переписке: сбой модели или базы — только запись в лог."""
    try:
        await services.collect_candidates(source=source, connection_id=connection_id, chat_id=chat_id,
                                          dialog_id=dialog_id, client_question=question, manager_text=manager_text)
    except Exception:  # noqa: BLE001
        log.exception("Не удалось собрать кандидатов в базу знаний")


async def summary_loop(bot: Bot, services: Services) -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await maybe_send_summaries(bot, services)
        except Exception:  # noqa: BLE001 — сводка не должна ронять бота
            log.exception("Не удалось отправить вечернюю сводку")


async def on_flag(cb: CallbackQuery, services: Services) -> None:
    dialog = services.db.get_dialog(int(cb.data.split(":")[1]))
    conn = services.db.get_connection(dialog["connection_id"]) if dialog else None
    if not conn or not conn.approved or conn.id.startswith("max:") or cb.from_user.id != conn.owner_user_id:
        await cb.answer("Нет доступа.")
        return
    services.db.flag_dialog(dialog["id"], True)
    await cb.answer("Отметил как ошибку. Спасибо!")


def short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


async def on_resume(message: Message, services: Services) -> None:
    """Снять паузы во всех чатах менеджера: бот снова отвечает клиентам."""
    conns = telegram_connections(services, message.from_user.id)
    if not conns:
        await message.answer("Сначала подключите бота: Настройки → Автоматизация чатов.")
        return
    n = sum(services.db.resume_chats(c.id) for c in conns)
    services.event(f"Менеджер снял паузы командой /resume ({n})")
    await message.answer(f"Паузы сняты ({n}). Бот снова отвечает клиентам." if n else "Пауз не было — бот и так отвечает.")


async def on_status(message: Message, services: Services) -> None:
    if not telegram_connections(services, message.from_user.id):
        await message.answer("Статистика доступна только менеджеру, который подключил бота.")
        return
    s = services.db.stats()
    accept = f"{s['draft_accept_rate']:.0%}" if s["draft_accept_rate"] is not None else "—"
    await message.answer(
        f"Всего вопросов: {s['real']}\n"
        f"Бот ответил сам: {s['auto_share']:.0%}\n"
        f"Передал вам: {s['escalated_share']:.0%}\n"
        f"Черновики приняты без правок: {accept}\n"
        f"Отмечено ошибок: {s['flagged']}\n"
        f"Среднее время ответа: {s['avg_latency_ms']} мс"
    )


def age_minutes(sent_at: dt.datetime) -> float:
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=dt.timezone.utc)
    return (dt.datetime.now(dt.timezone.utc) - sent_at).total_seconds() / 60


def is_stale(sent_at: dt.datetime, minutes: int) -> bool:
    return age_minutes(sent_at) > minutes


def send_failure(conn: D.Connection) -> str:
    if not conn.can_reply:
        return ("Не отправлено: у бота нет права отвечать. Включите его: Настройки → Автоматизация чатов "
                "→ бот → «Отвечать на сообщения».")
    return ("Не отправлено: нет связи с Telegram или клиент писал больше 24 часов назад. "
            "Ответьте ему сами в чате.")


def mode_name(mode: str) -> str:
    return {"off": "выключен — не отвечает и не сохраняет переписку", "observe": "наблюдение без ответов",
            "auto": "автоответ", "draft": "черновики для менеджера"}.get(D.MODE_ALIASES.get(mode, mode), mode)


OBSERVE_NOTE = ("\nБот ничего не пишет клиентам и не присылает карточек: запоминает вопросы, ваши ответы и через сколько "
              "вы ответили. Ваши ответы попадут в предложения для базы знаний. Через неделю-две включите /mode auto.")


def record_wait(services: Services, conn: D.Connection, chat: str, message: Message, text: str) -> None:
    """Наблюдение: строка в файл переписки и замер, через сколько ответил менеджер (как в импорте выгрузки).
    Время — из сообщения: после простоя бота пачка старых сообщений не сдвигает замер."""
    ts = message.date.timestamp()
    manager = bool(message.from_user and message.from_user.id == conn.owner_user_id)
    services.log_watch_message(conn.id, message.chat.id, "manager" if manager else "client", text, ts)
    if manager:
        waited = services.db.watch_reply(conn.id, message.chat.id, text, ts)
        if waited is not None:
            services.event(f"{chat}: наблюдение — менеджер ответил через {wait_text(waited / 60)}")
    else:
        services.db.watch_question(conn.id, message.chat.id, text, ts, services.kb_version)


def wait_text(minutes: float) -> str:
    if minutes < 1:
        return "меньше минуты"
    return f"{minutes:.0f} мин" if minutes < 90 else f"{minutes / 60:.1f} ч".replace(".", ",")


TELEGRAM_LIMIT = 4096  # длиннее Telegram не принимает


def fit(text: str) -> str:
    return text if len(text) <= TELEGRAM_LIMIT else text[:TELEGRAM_LIMIT - 1].rstrip() + "…"


async def send_to_client(bot: Bot, services: Services, connection_id: str, chat_id: int, text: str) -> bool:
    async def send() -> bool:
        conn = services.db.get_connection(connection_id)
        if not conn or not conn.enabled or not conn.approved or not conn.can_reply or conn.mode in D.SILENT_MODES:
            return False
        await bot.send_message(chat_id, fit(text), business_connection_id=connection_id)
        return True

    try:
        return await with_retry(send)
    except TelegramAPIError as exc:
        log.warning("Не удалось отправить клиенту: %s", exc)
        return False


async def with_retry(send, *args, **kwargs):
    """Связь с Telegram бывает нестабильной: при сетевом сбое пробуем ещё раз через пару секунд."""
    try:
        return await send(*args, **kwargs)
    except TelegramRetryAfter as exc:  # Telegram просит подождать: много сообщений подряд
        await asyncio.sleep(min(exc.retry_after, 30))
        return await send(*args, **kwargs)
    except TelegramNetworkError:
        await asyncio.sleep(2)
        return await send(*args, **kwargs)


async def safe_send(bot: Bot, chat_id: int, text: str, *, services: Services | None = None,
                    connection_id: str | None = None, summary: bool = False, **kwargs) -> None:
    """Менеджеру. В «выключен» не пишем ничего, в наблюдении — только вечернюю сводку (summary), без карточек:
    режим проверяется в момент отправки, если его сменили, пока модель думала."""
    async def send():
        if services and connection_id:
            conn = services.db.get_connection(connection_id)
            if not conn or not conn.enabled or not conn.approved or conn.mode == "off" \
                    or (conn.mode in D.SILENT_MODES and not summary):
                return
        return await bot.send_message(chat_id, fit(text), **kwargs)

    try:
        await with_retry(send)
    except TelegramForbiddenError:
        log.warning("Менеджер заблокировал бота — карточки и сводки до него не дойдут (чат %s)", chat_id)
    except TelegramAPIError as exc:
        log.warning("Не удалось написать менеджеру (нет связи с Telegram?): %s", exc)


def make_router() -> Router:
    router = Router()
    router.business_connection.register(on_business_connection)
    router.business_message.register(on_business_message)
    router.edited_business_message.register(on_edited_business_message)
    router.deleted_business_messages.register(on_deleted_business_messages)
    router.callback_query.register(on_draft_decision, F.data.regexp(r"^(send|skip):(\d+)$"))
    router.callback_query.register(on_flag, F.data.regexp(r"^flag:(\d+)$"))
    router.callback_query.register(on_candidate_decision, F.data.regexp(r"^cand:(ok|no):(\d+)$"))
    router.message.register(on_manager_edit, F.chat.type == "private", F.reply_to_message, F.text, ~F.text.startswith("/"))
    router.message.register(on_start, CommandStart())
    router.message.register(on_mode, Command("mode"))
    router.message.register(on_status, Command("status"))
    router.message.register(on_resume, Command("resume"))
    return router


def make_bot(settings) -> Bot:
    """Бот Telegram. С российского сервера api.telegram.org не отвечает: TELEGRAM_API_URL ведёт через свой релей."""
    if not settings.telegram_api_url:
        return Bot(settings.telegram_bot_token)
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer

    server = TelegramAPIServer.from_base(settings.telegram_api_url.rstrip("/"))
    return Bot(settings.telegram_bot_token, session=AiohttpSession(api=server))


def build_dispatcher(services: Services) -> Dispatcher:
    dp = Dispatcher()
    dp["services"] = services
    buffer = TelegramBuffer()
    dp["buffer"] = buffer
    dp.update.outer_middleware(retry_storage)
    dp.startup.register(buffer.restore)
    dp.shutdown.register(buffer.stop)
    dp.include_router(make_router())
    return dp
