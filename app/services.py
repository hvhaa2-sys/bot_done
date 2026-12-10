"""Общий контейнер сервисов для бота и админки."""
from __future__ import annotations

import asyncio

import datetime as dt
import json
import logging
import os
import re
import shutil
import time
from collections import deque
from pathlib import Path
from dataclasses import dataclass, replace
from zoneinfo import ZoneInfo

from .channels.observation import ObservationQueue
from .core.calendar_period import SINGLE
from .placements import Placements
from .placements_query import SALES_DATES, calendar_reply
from .registry_reader import RegistryReader
from .max_inbox import MaxInbox
from .chat_names import ChatNames
from .consent import Consents
from .privacy import ChatPrivacy
from .speech import SpeechRecognizer
from .config import ROOT, Settings
from .core.assistant import ANSWER, GREETING_MESSAGE, HOLDING_MESSAGE
from .core.real_flow import BusinessAssistant as Assistant
from .core import candidates, versions
from .core.candidate_review import NOTE_PREFIX, review_candidate
from .core.knowledge import LEARNED_NOTES, UNSCOPED_NOTE, KnowledgeBase, format_rub, venue_tokens
from .core.pii import mask_pd
from .core.text import strip_invisible
from .core.price_guard import unknown_amounts
from .core.waits import wait_summary
from . import db as D
from .db import MODE_ALIASES, Database
from .llm import make_provider
from .llm.base import LLMProvider
from .llm.openai_compat import OpenAICompatProvider
from .llm.reserve import ReserveProvider, failure_text

# Модели, которые можно выбрать в админке: значение поля → подпись
MODELS = {
    "gigachat:GigaChat-Pro": "GigaChat Pro — точнее, рекомендуем",
    "gigachat:GigaChat": "GigaChat Lite — быстрее и дешевле",
    "gigachat:GigaChat-Max": "GigaChat Max — самая сильная",
    "mock": "Заглушка — без нейросети, для проверки",
}
MODEL_NAMES = {"GigaChat": "GigaChat Lite", "GigaChat-Pro": "GigaChat Pro", "GigaChat-Max": "GigaChat Max"}

EDIT_REQUIRED_MESSAGE = "Черновик требует исправления. Напишите свой ответ."


def can_send_draft(status: str, decision: str, answer: str) -> bool:
    return status == D.DRAFT_PENDING and decision == ANSWER and bool(answer.strip())


def copies_rejected_draft(dialog, text: str) -> bool:
    # В MAX на карточку отвечают несколько раз. После правки в answer уже хранится текст менеджера.
    return (dialog["decision"] != ANSWER and dialog["status"] != D.DRAFT_EDITED
            and text.split() == dialog["answer"].split())


@dataclass(frozen=True)
class Field:
    kind: type
    low: float = 0
    high: float = 0


# Что менеджер может поменять в админке. Остальное (ключи, токены) — только в .env.
FIELDS = {
    "model": Field(str),
    "default_mode": Field(str),
    "manager_pause_minutes": Field(int, 0, 1440),
    "stale_message_minutes": Field(int, 1, 1440),
    "confidence_threshold": Field(float, 0, 1),
    "retrieval_min_score": Field(float, 0, 20),
    "holding_message": Field(str, 1, 500),
    "greeting_message": Field(str, 1, 500),
    "auto_schedule": Field(str),
    "work_start": Field(str),
    "work_end": Field(str),
    "work_days": Field(str),
    "merge_seconds": Field(float, 0, 30),
    "summary_time": Field(str),
    "address": Field(str),
    "signature": Field(str, 0, 80),
    "daily_llm_limit": Field(int, 0, 100_000),
    "chat_hourly_limit": Field(int, 0, 1000),
    "kb_publish": Field(str),
}
# Эти настройки живут в Services, а не в Settings из .env
EXTRA_KEYS = ("holding_message", "greeting_message", "auto_schedule", "work_start", "work_end", "work_days",
              "merge_seconds", "summary_time", "address", "signature", "daily_llm_limit", "chat_hourly_limit",
              "kb_publish")
DAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def model_key(settings: Settings) -> str:
    return f"gigachat:{settings.gigachat_model}" if settings.llm_provider == "gigachat" else settings.llm_provider


def model_title(settings: Settings) -> str:
    if settings.llm_provider == "gigachat":
        return MODEL_NAMES.get(settings.gigachat_model, settings.gigachat_model)
    if settings.llm_provider == "openai":
        return settings.openai_model or "OpenAI-совместимая модель"
    return "Заглушка"


def validate(values: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Проверить значения из формы. Возвращает (чистые значения, ошибки)."""
    clean, errors = {}, []
    for key, raw in values.items():
        field = FIELDS.get(key)
        if field is None:
            continue
        raw = raw.strip().replace(",", ".") if field.kind is not str else raw.strip()
        if key == "default_mode":
            raw = MODE_ALIASES.get(raw, raw)  # «watch» — прежнее имя наблюдения
        if key == "model" and raw not in MODELS:
            errors.append("Неизвестная модель.")
        elif key == "auto_schedule" and raw not in ("always", "off_hours"):
            errors.append("Неизвестное расписание автоответа.")
        elif key == "address" and raw not in ("вы", "ты"):
            errors.append("Обращение — «вы» или «ты».")
        elif key == "summary_time" and raw and not _TIME_RE.match(raw):
            errors.append(f"Время сводки в формате ЧЧ:ММ, а не «{raw}».")
        elif key in ("work_start", "work_end") and not _TIME_RE.match(raw):
            errors.append(f"Время в формате ЧЧ:ММ, а не «{raw}».")
        elif key == "work_days" and not (raw and set(raw) <= set("1234567")):
            errors.append("Отметьте хотя бы один рабочий день.")
        elif key == "kb_publish" and raw not in ("auto", "manual"):
            errors.append("Публикация базы — «сразу после проверки» или «вручную».")
        elif key == "default_mode" and raw not in ("observe", "draft", "auto"):
            errors.append("Режим должен быть «Наблюдение», «Черновики» или «Автоответ».")
        elif field.kind is str and not (field.low <= len(raw) <= (field.high or 10_000)):
            errors.append("Текст не может быть пустым или длиннее 500 символов.")
        elif field.kind in (int, float):
            try:
                number = field.kind(raw)
            except ValueError:
                errors.append(f"Нужно число: {raw or 'пусто'}.")
                continue
            if not field.low <= number <= field.high:
                errors.append(f"Значение {raw} вне допустимых границ ({field.low:g}–{field.high:g}).")
                continue
            raw = f"{number:g}" if field.kind is float else str(number)
        clean[key] = raw
    return clean, errors


def apply(settings: Settings, values: dict[str, str]) -> Settings:
    """Наложить настройки из админки на настройки из .env."""
    changes = {}
    for key, raw in values.items():
        if key == "model":
            provider, _, model = raw.partition(":")
            changes["llm_provider"] = provider
            if model:
                changes["gigachat_model"] = model
        elif key in EXTRA_KEYS:
            continue  # тексты и расписание живут в Services, не в Settings
        elif key in FIELDS:
            changes[key] = FIELDS[key].kind(raw)
    return replace(settings, **changes)


class Services:
    def __init__(self, settings: Settings, llm: LLMProvider | None = None):
        self.speech = SpeechRecognizer(settings.speech_enabled, settings.speech_python)
        socket = os.environ.get("PLACEMENT_REGISTRY_SOCKET")
        self.calendar_reader = RegistryReader(socket) if socket else None
        self.base_settings = settings
        self.db = Database(settings.db_path)
        self.placements = Placements(settings.db_path)
        self.overrides = self._load_overrides()
        self.settings = apply(settings, self.overrides)
        self._llm_fixed = llm is not None  # в тестах модель подменена — не пересоздаём
        self.llm = llm or make_provider(self.settings)
        self.max_llm = None
        if settings.max_deepseek_connection_id:
            prefix, _, manager_id = settings.max_deepseek_connection_id.partition(":")
            if prefix != "max" or not manager_id.isdecimal() or not settings.deepseek_api_key:
                raise ValueError("Для DeepSeek нужны MAX_DEEPSEEK_CONNECTION_ID (max:<id>) и DEEPSEEK_API_KEY.")
            # 20 секунд вместо 60: при сбое DeepSeek черновик готовит основная модель, менеджер не ждёт минуту
            self.max_llm = OpenAICompatProvider("https://api.deepseek.com", settings.deepseek_api_key,
                                                "deepseek-flash", thinking=False, timeout=20)
        self._flash_alert = float("-inf")
        # База знаний: data/kb — черновик менеджера, бот отвечает по опубликованному снимку
        self.versions_dir = settings.db_path.parent / "kb_versions"
        # Переписка из режима наблюдения: строка на сообщение, только на этом компьютере (data/watch в .gitignore)
        self.watch_log = settings.db_path.parent / "watch" / "messages.jsonl"
        self._exam_cache: tuple[int, frozenset[str], dict[str, list[str]]] | None = None
        self.kb_version = self._ensure_version()
        self.kb = KnowledgeBase.load(self.version_dir(self.kb_version))
        self.assistant = self._make_assistant()
        # Заполняется при запуске бота: {ok, username, business} или {ok: False, error}
        self.bot_status: dict | None = None
        self.max_inbox = MaxInbox(self.db.conn)
        self.privacy = ChatPrivacy(self.db.conn)
        self.consents = Consents(self.db.conn)
        self.max_updates: MaxInbox | None = None
        self.max_worker: asyncio.Task | None = None
        self.max_status: dict | None = None  # то же для MAX: {ok, username, name} или {ok: False, error}
        self._chat_locks: dict[tuple[str, int], asyncio.Lock] = {}
        # Лента «что делает бот» для админки (только в памяти) и имена чатов (в базе, app/chat_names.py)
        self.events: deque[tuple[str, str]] = deque(maxlen=80)
        self.chat_names = ChatNames(self.db.conn)
        self.owner_names: dict[int, str] = {}
        # Отправка клиенту из админки: канал при запуске кладёт сюда свою функцию (conn_id, chat_id, text) → bool:
        # «telegram» — __main__, «max» — run_max. Без неё ответить с сайта нельзя — админка так и скажет
        self.client_senders: dict = {}
        self.sending_dialogs: set[int] = set()
        self.observations = ObservationQueue(self)
        self._background: set[asyncio.Task] = set()
        if self.draft_changed():  # заметки правили в Obsidian или файлы заменили, пока бот был выключен
            logging.getLogger(__name__).info(self.kb_changed("Правка файлов базы вне админки"))

    def max_observation_allowed(self, update: dict) -> bool:
        message = update.get("message") or {}
        if update.get("update_type") not in ("message_created", "message_edited"):
            return True
        sender = message.get("sender") or {}
        manager = self.db.get_connection(f"max:{sender.get('user_id')}")
        if manager and manager.approved:
            return True
        conn = next((c for c in self.db.connections() if c.id.startswith("max:") and c.approved and c.enabled), None)
        chat_id = (message.get("recipient") or {}).get("chat_id")
        return not conn or conn.mode != D.OBSERVE or (chat_id is not None and self.privacy.allowed(conn.id, chat_id))

    def in_background(self, coro) -> None:
        """Долгая работа после ответа админки (кандидаты в базу из ответа менеджера): сбой — только в лог."""
        async def run() -> None:
            try:
                await coro
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).exception("Фоновая задача админки не удалась")

        task = asyncio.create_task(run())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def wait_background(self):
        """Дождаться сохранения извлечённых фактов перед чтением результатов симуляции."""
        await asyncio.gather(*self._background)

    async def decide_draft(self, dialog_id: int, action: str, text: str = "") -> str:
        """Решение по вопросу из админки — как кнопки и ответ на карточку в мессенджере. send — отправить черновик,
        edit — отправить свой текст (из него, как из ответа на карточку, собираются кандидаты в базу), skip — пропустить.
        Возвращает код итога для админки: sent, skipped, handled, no_conn, off, observe, empty, no_channel,
        cant_reply, edit_required, failed."""
        dialog = self.db.get_dialog(dialog_id)
        if not dialog or dialog["status"] not in (D.DRAFT_PENDING, D.ESCALATED):
            return "handled"
        conn = self.db.get_connection(dialog["connection_id"])
        if not conn or not conn.approved:
            return "no_conn"
        if action == "skip":
            return "skipped" if self.db.claim_dialog(dialog_id, D.DRAFT_REJECTED) else "handled"
        # В MAX наблюдение не тихое: бот и так пересылает ответы менеджера клиентам
        if conn.mode in D.SILENT_MODES and not conn.id.startswith("max:"):
            return "off" if conn.mode == "off" else "observe"
        draft = action == "send"
        if draft and not can_send_draft(dialog["status"], dialog["decision"], dialog["answer"]):
            return "edit_required"
        if action == "edit" and text.strip() and copies_rejected_draft(dialog, text):
            return "edit_required"
        text = self.sign(dialog["answer"]) if draft else text.strip() if action == "edit" else ""
        if not text:
            return "empty"
        sender = self.client_senders.get("max" if conn.id.startswith("max:") else "telegram")
        if not sender:
            return "no_channel"
        if not conn.can_reply:
            return "cant_reply"
        # Сначала закрываем вопрос, потом шлём: второе нажатие, пока идёт отправка, ничего не сделает
        if not self.db.claim_dialog(dialog_id, D.DRAFT_SENT if draft else D.DRAFT_EDITED, answer=None if draft else text):
            return "handled"
        if not await sender(conn.id, dialog["chat_id"], text):
            self.db.set_dialog_status(dialog_id, dialog["status"], answer=dialog["answer"])
            return "failed"
        self.db.record_delivery(dialog_id)
        if not draft:
            self.in_background(self.collect_candidates(
                source="card", connection_id=conn.id, chat_id=dialog["chat_id"], dialog_id=dialog_id,
                client_question=dialog["question"], manager_text=text))
            if conn.id.startswith("max:") and conn.mode == "auto":
                # Менеджер взял разговор на себя: бот не перебивает, следующие сообщения идут менеджеру
                self.db.pause_chat(conn.id, dialog["chat_id"], self.settings.manager_pause_minutes)
        self.event("Ответ клиенту отправлен из админки")
        return "sent"

    def event(self, text: str) -> None:
        """Записать решение бота: видно в админке на «Обзоре» и в логе."""
        text = mask_pd(text)
        for name in sorted({*self.chat_names.values(), *self.owner_names.values()}, key=len, reverse=True):
            if name:
                text = text.replace(name, "[собеседник]")
        text = re.sub(r"«[^»]*»", "[текст скрыт]", text)
        self.events.append((self.local_now().strftime("%H:%M:%S"), text))
        logging.getLogger("app.bot").info(text)

    def _load_overrides(self) -> dict[str, str]:
        return {k: v for k, v in self.db.get_settings().items() if k in FIELDS}

    @property
    def holding_message(self) -> str:
        return self.overrides.get("holding_message", HOLDING_MESSAGE)

    @property
    def greeting_message(self) -> str:
        return self.overrides.get("greeting_message", GREETING_MESSAGE)

    def _make_assistant(self, llm: LLMProvider | None = None) -> Assistant:
        return Assistant(self.kb, llm if llm is not None else self.llm, min_score=self.settings.retrieval_min_score,
                         confidence_threshold=self.settings.confidence_threshold,
                         holding_message=self.holding_message, greeting_message=self.greeting_message,
                         address=self.current()["address"], today=lambda: self.local_now().date())

    async def collect_candidates(self, *, source: str, connection_id: str | None, chat_id: int | None,
                                 dialog_id: int | None, client_question: str, manager_text: str,
                                 observation_id: int | None = None, source_message_ids: tuple[int, ...] = (),
                                 observed_message: int | None = None) -> int:
        """Ответ менеджера клиенту → кандидаты в базу знаний. До утверждения бот их не видит.
        Возвращает, сколько кандидатов добавлено."""
        if chat_id in self.privacy.erased:
            return 0
        if source == "observe" and not self.privacy.allowed(connection_id, chat_id):
            return 0
        if self.llm_limit_reached():  # дневной лимит модели — сохраняем пару как есть, менеджер разберёт
            facts, tokens = candidates.raw_facts(client_question, manager_text), 0
        else:
            facts, tokens = await candidates.extract(self.llm, client_question, manager_text)
        if tokens:
            self.db.add_usage(self.local_now().strftime("%Y-%m-%d"), tokens)
        if chat_id in self.privacy.erased or (source == "observe" and not self.privacy.allowed(connection_id, chat_id)):
            return 0
        if observed_message is not None and self.db.observation_context(connection_id, chat_id, observed_message) != (
                observation_id, client_question, manager_text, source_message_ids):
            return 0  # переписку успели исправить или удалить во время запроса к модели
        for fact in facts:
            notes = [candidates.review_note(self.kb, fact.question, fact.answer),
                     *(NOTE_PREFIX + warning for warning in
                       review_candidate(self.kb, fact.question, fact.answer, manager_text, client_question))]
            self.db.add_candidate(connection_id=connection_id, chat_id=chat_id, dialog_id=dialog_id, source=source,
                                  client_question=client_question, manager_text=manager_text,
                                  question=fact.question, answer=fact.answer,
                                  note="\n".join(n for n in notes if n),
                                  observation_id=observation_id, source_message_ids=source_message_ids)
        if facts:
            self.event(f"Из ответа менеджера предложено фактов для базы: {len(facts)} — утвердите в «Обучении»")
        return len(facts)

    def candidate_warnings(self, rows, question: str, answer: str) -> list[str]:
        """Сверить отредактированный факт со всеми выбранными исходниками, без модели."""
        return list(dict.fromkeys(warning for row in rows
                    for warning in review_candidate(self.kb, question, answer, row["manager_text"],
                                                    row["client_question"])))

    def approve_candidates(self, ids: list[int], question: str, answer: str, *,
                           source_reviewed: bool = False, scope: str = "") -> tuple[bool, str]:
        """Утвердить кандидата (группу похожих) — записать в заметку черновика и опубликовать по правилам
        версий. Возвращает (утверждено ли, фраза для менеджера). Цены — только из прайса: сумму из переписки
        бот назвать всё равно не сможет."""
        question, answer = question.strip(), answer.strip()
        if not ids or any(type(i) is not int or i <= 0 for i in ids):
            return False, "Выберите существующие новые кандидаты."
        rows = [self.db.get_candidate(i) for i in dict.fromkeys(ids)]
        if any(row is None or row["status"] != "new" for row in rows):
            return False, "Набор кандидатов изменился: есть отсутствующие или уже рассмотренные. Обновите страницу."
        if not question or not answer:
            return False, "Нужны и вопрос, и ответ."
        if scope == "case":
            self.db.decide_candidates(ids, "case", question, answer)
            return True, "Сохранено только для этой заявки."
        draft = self.draft_kb()
        path, venue = candidates.target_note(draft, question, answer, scope)
        title = self._fact_title(draft, venue, question)
        if error := self._fact_price_error(draft, title, answer):
            return False, error
        if warnings := self.candidate_warnings(rows, question, answer):
            if not source_reviewed:
                return False, ("Нужна сверка с исходным ответом. " + " ".join(warnings) +
                               " Исправьте факт или отметьте «Сверил с исходным ответом» после проверки.")
        if not path:
            return False, "Укажите в «Обучении», где действует факт. Выбранная площадка должна совпадать с текстом."
        candidates.add_to_note(self.settings.kb_dir / "notes" / path, venue, title, answer)
        self.db.supersede_candidates(title)
        self.db.decide_candidates(ids, "approved", title, answer)
        return True, self.kb_changed(f"Утверждён факт из переписки: «{title}»")

    @staticmethod
    def _fact_title(draft: KnowledgeBase, venue: str, question: str) -> str:
        if venue and not venue_tokens(venue) & draft._venues_in(question):
            return f"{venue} — {question}"
        return question

    @staticmethod
    def _fact_price_error(draft: KnowledgeBase, question: str, answer: str) -> str:
        if bad := unknown_amounts(answer, draft.allowed_amounts()):
            sums = ", ".join(format_rub(a) for a in bad)
            return (f"В ответе сумма {sums}, которой нет в прайсе: бот не сможет её назвать. "
                    "Добавьте позицию в прайс («База знаний») или уберите сумму из ответа.")
        if conflict := candidates.price_conflict(draft, question, answer):
            return (f"{conflict}. Клиентам бот называет цены только из прайса: исправьте прайс («База знаний») "
                    "или уберите сумму из ответа.")
        return ""

    def fact_venues(self) -> list[str]:
        return candidates.venue_names(self.draft_kb())

    def unscoped_facts(self) -> list[tuple[str, str]]:
        entries = candidates.note_entries(self.settings.kb_dir / "notes" / LEARNED_NOTES / UNSCOPED_NOTE)
        return [(q, a) for q, a in entries if not q.startswith(candidates.CASE_PREFIX)]

    def unscoped_sources(self, question: str, answer: str) -> list[tuple[str, str]]:
        matches = self.db.conn.execute("""
            SELECT DISTINCT client_question, manager_text FROM candidates
            WHERE status IN ('approved', 'superseded') AND rtrim(question, ' ?')=? AND answer=?
        """, (question.rstrip(" ?"), answer))
        return [(row[0], row[1]) for row in matches]

    def review_unscoped_fact(self, question: str, original_answer: str, scope: str, *,
                             answer: str | None = None, source_reviewed: bool = False) -> tuple[bool, str]:
        notes = self.settings.kb_dir / "notes"
        old = notes / LEARNED_NOTES / UNSCOPED_NOTE
        facts = self.unscoped_facts()
        if [a for q, a in facts if q == question] != [original_answer]:
            return False, "Факт изменился или уже разобран. Обновите страницу."
        raw = old.read_text(encoding="utf-8")
        section = rf"^## {re.escape(question)}[ \t]*\n.*?(?=^## |\Z)"
        rest, removed = re.subn(section, lambda m: "## " + candidates.CASE_PREFIX + m[0][3:] if scope == "case" else "",
                                raw, count=1, flags=re.MULTILINE | re.DOTALL)
        if not removed:
            return False, "Не удалось сопоставить раздел. Проверьте заметку в базе."
        if scope != "case":
            answer = original_answer if answer is None else answer.strip()
            if not answer:
                return False, "Нужен ответ для базы."
            draft = self.draft_kb()
            path, venue = candidates.target_note(draft, question, answer, scope)
            if not scope or not path:
                return False, "Выберите область действия факта."
            title = self._fact_title(draft, venue, question)
            if error := self._fact_price_error(draft, title, answer):
                return False, error
            if not source_reviewed:
                for client, manager in self.unscoped_sources(question, original_answer):
                    if warnings := review_candidate(draft, title, answer, manager, client):
                        return False, "Нужна сверка с исходным ответом. " + " ".join(warnings)
            if any(q.casefold() == title.casefold() and a != answer for q, a in candidates.note_entries(notes / path)):
                return False, "Для этой области уже записан другой ответ. Сверьте его в базе."
            candidates.add_to_note(notes / path, venue, title, answer)
        candidates.write_note(old, rest)
        return True, self.kb_changed(f"Проверена область действия факта: «{question}»")

    # --- версии базы знаний: черновик → проверка → публикация, откат ---
    def version_dir(self, version_id: int) -> Path:
        return self.versions_dir / f"{version_id:04d}"

    def _ensure_version(self) -> int:
        """Номер опубликованной версии. Первый запуск (или пропал снимок) — публикуем черновик как есть."""
        row = self.db.active_kb_version()
        if row is not None and self.version_dir(row["id"]).is_dir():
            return row["id"]
        return self._snapshot("Первая версия", versions.Report())

    def _snapshot(self, source: str, report: versions.Report) -> int:
        draft = self.settings.kb_dir
        version_id = self.db.add_kb_version(source, versions.fingerprint(draft), report.to_json())
        target = self.version_dir(version_id)
        shutil.rmtree(target, ignore_errors=True)
        versions.copy_kb(draft, target)
        self.db.activate_kb_version(version_id)
        return version_id

    def draft_changed(self) -> bool:
        row = self.db.get_kb_version(self.kb_version)
        return row is None or row["fingerprint"] != versions.fingerprint(self.settings.kb_dir)

    def control_questions(self) -> list[versions.Control]:
        """Экзамен перед публикацией: вопросы из EXAM_FILES (по умолчанию eval/questions*.csv)
        и проверенная разметка ошибок из журнала."""
        files = []
        for pattern in self.settings.exam_files.split(","):
            if pattern := pattern.strip():
                base = Path(pattern)
                root, rel = (Path(base.anchor), str(base.relative_to(base.anchor))) if base.is_absolute() else (ROOT, pattern)
                files += sorted(root.glob(rel))
        return versions.control_questions(files, self.db.recent_dialogs(10_000, flagged=True, reviewed=True))

    def check_draft(self) -> versions.Report:
        report, _ = self._check()
        return report

    def _check(self) -> tuple[versions.Report, dict[str, list[str]]]:
        """Итог проверки черновика и результаты его экзамена. Экзамен опубликованной версии запоминаем:
        он не меняется, пока не сменится версия или набор контрольных вопросов."""
        controls = self.control_questions()
        keys = frozenset(c.key for c in controls)
        cached = self._exam_cache[2] if self._exam_cache and self._exam_cache[:2] == (self.kb_version, keys) else None
        draft = KnowledgeBase.load(self.settings.kb_dir)
        report, result = versions.check(self.version_dir(self.kb_version), self.kb, self.settings.kb_dir, draft,
                                        controls, cached)
        return report, result

    def publish(self, source: str, force: bool = False) -> tuple[int | None, versions.Report]:
        """Проверить черновик и опубликовать. Регрессия или новое противоречие — не публикуем, если менеджер
        не подтвердил явно (force). Возвращает (номер новой версии или None, итог проверки)."""
        report, result = self._check()
        if report.blocking and not force:
            return None, report
        self.kb_version = self._snapshot(source, report)
        self._exam_cache = (self.kb_version, frozenset(c.key for c in self.control_questions()), result)
        self.reload_kb()
        self.event(f"Опубликована версия базы {self.kb_version}: {source.lower()}; {report.summary()}")
        return self.kb_version, report

    def kb_changed(self, source: str) -> str:
        """Черновик базы изменён в админке или из Telegram. В режиме «сразу после проверки» публикуем,
        если проверка пройдена. Возвращает фразу для менеджера."""
        if not self.draft_changed():
            return "Изменений в базе нет."
        if self.current()["kb_publish"] != "auto":
            return "Сохранено в черновик. Бот увидит изменение после публикации: «База знаний» → «Опубликовать»."
        version, report = self.publish(source)
        if version is not None:
            return f"Опубликована версия базы {version} ({report.summary()}) — бот уже отвечает по ней."
        return (f"Сохранено в черновик, но не опубликовано: {report.reason()}. "
                "Бот отвечает по прошлой версии; разберите на странице «База знаний».")

    def rollback(self, version_id: int) -> str:
        """Вернуть бота к прежней версии. Черновик тоже возвращается к ней, чтобы следующая правка
        не принесла обратно то, от чего откатились; неопубликованные правки сохраняются рядом."""
        row = self.db.get_kb_version(version_id)
        if row is None or not self.version_dir(version_id).is_dir():
            return "Такой версии нет."
        if self.draft_changed():
            keep = self.versions_dir / f"черновик-до-отката-{self.local_now():%Y-%m-%d-%H%M%S}"
            versions.copy_kb(self.settings.kb_dir, keep)
        versions.replace_kb(self.version_dir(version_id), self.settings.kb_dir)
        self.db.activate_kb_version(version_id)
        self.kb_version = version_id
        self.reload_kb()
        self.event(f"База знаний возвращена к версии {version_id}")
        return f"Бот снова отвечает по версии {version_id}."

    def reload_kb(self) -> None:
        """Перечитать опубликованную версию базы знаний."""
        self.kb = KnowledgeBase.load(self.version_dir(self.kb_version))
        self.assistant = self._make_assistant()

    def draft_kb(self) -> KnowledgeBase:
        """Черновик базы: его показывает и правит админка, по нему считаются разрешённые суммы."""
        return KnowledgeBase.load(self.settings.kb_dir)

    def draft_assistant(self) -> Assistant:
        """Ассистент на черновике: проверить ответ на новый факт до публикации."""
        return Assistant(self.draft_kb(), self.llm, min_score=self.settings.retrieval_min_score,
                         confidence_threshold=self.settings.confidence_threshold,
                         holding_message=self.holding_message, greeting_message=self.greeting_message,
                         address=self.current()["address"], today=lambda: self.local_now().date())

    async def update_settings(self, values: dict[str, str]) -> list[str]:
        """Сохранить настройки из админки и сразу применить. Возвращает ошибки."""
        clean, errors = validate(values)
        if errors:
            return errors
        # Совпадает с .env или текстом по умолчанию — не храним, чтобы правка .env снова работала
        defaults = self.defaults()
        keep = {k: v for k, v in clean.items() if v != defaults.get(k)}
        self.db.delete_settings([k for k in clean if k not in keep])
        self.db.set_settings(keep)
        await self._reapply()
        return []

    async def reset_settings(self) -> None:
        self.db.delete_settings(list(FIELDS))
        await self._reapply()

    def defaults(self) -> dict[str, str]:
        s = self.base_settings
        return {
            "model": model_key(s), "default_mode": s.default_mode,
            "manager_pause_minutes": str(s.manager_pause_minutes),
            "stale_message_minutes": str(s.stale_message_minutes),
            "confidence_threshold": f"{s.confidence_threshold:g}",
            "retrieval_min_score": f"{s.retrieval_min_score:g}",
            "holding_message": HOLDING_MESSAGE, "greeting_message": GREETING_MESSAGE,
            "auto_schedule": "always", "work_start": "09:00", "work_end": "19:00", "work_days": "12345",
            "merge_seconds": "4", "summary_time": "20:00", "address": "вы", "signature": "",
            "daily_llm_limit": "1000", "chat_hourly_limit": "30", "kb_publish": "auto",
        }

    def current(self) -> dict[str, str]:
        return {**self.defaults(), **self.overrides}

    # --- расписание: днём менеджер на месте, бот только готовит черновики ---
    def auto_allowed(self, now: dt.datetime | None = None) -> bool:
        """Можно ли сейчас отвечать клиентам самому (для подключений в режиме «Автоответ»)."""
        cur = self.current()
        if cur["auto_schedule"] != "off_hours":
            return True
        now = now or self.local_now()
        working_day = str(now.isoweekday()) in cur["work_days"]
        return not (working_day and cur["work_start"] <= now.strftime("%H:%M") < cur["work_end"])

    # --- ответ с учётом расхода: дневной лимит обращений к модели ---
    def chat_lock(self, connection_id: str, chat_id: int) -> asyncio.Lock:
        """Один ответ в чате за раз: следующее сообщение ждёт, пока первое не запишется в журнал."""
        return self._chat_locks.setdefault((connection_id, chat_id), asyncio.Lock())

    def usage_today(self) -> tuple[int, int]:
        return self.db.usage(self.local_now().strftime("%Y-%m-%d"))

    def llm_limit_reached(self) -> bool:
        limit = int(self.current()["daily_llm_limit"])
        return bool(limit) and self.usage_today()[0] >= limit

    async def answer(self, question: str, history: list[tuple[str, str]] | None = None, last_question: str = "",
                     conversation=None, draft: bool = False, *, connection_id: str | None = None):
        """Ответ ассистента для бота и тестового чата (draft — по черновику базы, для проверки в админке).
        Каждое обращение к модели учитывается; после дневного лимита модель не вызывается."""
        question = strip_invisible(question)
        limited = self.llm_limit_reached()
        assistant = self.draft_assistant() if draft else self.assistant
        if connection_id and not draft and self.max_llm is not None and connection_id == self.settings.max_deepseek_connection_id:
            assistant = self._make_assistant(ReserveProvider(self.max_llm, lambda: self.llm, self._flash_failed))
        # Реестр мест: на сервере — закрытый реестр через сокет, на стенде без сокета — свой, из этой же базы,
        # если в нём заведены места. Пустой реестр вопрос о занятости не разбирает: его ведёт менеджер
        registry = self.calendar_reader
        if registry is None and await asyncio.to_thread(self.placements.places):
            registry = self.placements
        calendar = None if registry is None else await asyncio.to_thread(
            calendar_reply, registry, question, history or [], self.local_now(), assistant, conversation)
        if calendar is not None:
            if conversation is not None:
                conversation.observe(assistant.kb, question)
                conversation.finish(calendar.decision, calendar.reason)
            return calendar
        reply = await assistant.answer(question, history, allow_llm=not limited, last_question=last_question,
                                            conversation=conversation)
        if (self.calendar_reader is not None and reply.is_answer and not reply.reason
                and conversation and conversation.format and not conversation.placements
                and not conversation.multiple_venues and not reply.text.rstrip().endswith("?")
                and not SINGLE.search(question.casefold())
                and re.search(r"\b(?:подробнее|интересует|понравил\w*|расскажите про)\b", question, re.I)
                and not re.search(r"\b(?:не интересует|неинтересно|подума\w*|не хочу|не надо)\b", question, re.I)
                and any(source.startswith("price-") for source in reply.sources)
                and not any(a.endswith(SALES_DATES) for _, a in (history or [])[-2:])):
            reply.text += " " + SALES_DATES
        if reply.llm_called:
            self.db.add_usage(self.local_now().strftime("%Y-%m-%d"), reply.tokens)
            if self.llm_limit_reached():
                self.event(f"Дневной лимит модели ({self.current()['daily_llm_limit']} обращений) исчерпан — "
                           "до полуночи вопросы уходят менеджеру. Поменять: Настройки → Защита")
        return reply

    def _flash_failed(self, exc: Exception) -> None:
        """Сбой Flash — в журнал событий раз в час, чтобы причину было видно в админке."""
        now = time.monotonic()
        if now - self._flash_alert >= 3600:
            self._flash_alert = now
            self.event(f"DeepSeek Flash не ответил ({failure_text(exc)}): черновики подключения MAX "
                       "пока готовит основная модель")

    async def close_models(self) -> None:
        await self.llm.close()
        if self.max_llm is not None:
            await self.max_llm.close()

    def sign(self, text: str) -> str:
        """Подпись менеджера под сообщением бота клиенту, если она задана в настройках."""
        signature = self.current()["signature"].strip()
        return f"{text}\n\n{signature}" if signature and text else text

    def log_watch_message(self, connection_id: str, chat_id: int, author: str, text: str, ts: float) -> None:
        """Наблюдение: сообщение клиента («client») или менеджера («manager») — в файл переписки. Имён нет,
        телефоны, почты и карты скрыты; время местное, как в выгрузке Telegram Desktop, — файл читает тот же импорт."""
        when = dt.datetime.fromtimestamp(ts, self.local_now().tzinfo).replace(tzinfo=None).isoformat(timespec="seconds")
        self.watch_log.parent.mkdir(parents=True, exist_ok=True)
        with self.watch_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"conn": connection_id, "chat": chat_id, "date": when, "from": author,
                                "text": mask_pd(text)}, ensure_ascii=False) + "\n")

    def watch_stats(self) -> dict | None:
        """Как было до бота по режиму наблюдения: сколько клиент ждал первого ответа менеджера.
        Считается так же, как по выгрузке переписки; рабочее время — из настроек расписания."""
        rows = self.db.watch_rows()
        if not rows:
            return None
        tz, cur = self.local_now().tzinfo, self.current()
        waits = [(dt.datetime.fromtimestamp(r["created_at"], tz), r["reply_after_s"] / 60)
                 for r in rows if r["reply_after_s"] is not None]
        unanswered = sum(r["reply_after_s"] is None for r in rows)
        return {"source": "watch", **wait_summary(waits, unanswered, cur["work_start"], cur["work_end"], cur["work_days"])}

    def local_now(self) -> dt.datetime:
        return dt.datetime.now(ZoneInfo(os.environ.get("TIMEZONE", "Asia/Yekaterinburg")))

    def schedule_text(self) -> str:
        cur = self.current()
        days = cur["work_days"]
        names = "Пн–Пт" if days == "12345" else ", ".join(DAY_NAMES[int(d) - 1] for d in sorted(days))
        return f"{names} {cur['work_start']}–{cur['work_end']}"

    async def _reapply(self) -> None:
        old_key = model_key(self.settings)
        self.overrides = self._load_overrides()
        self.settings = apply(self.base_settings, self.overrides)
        if not self._llm_fixed and model_key(self.settings) != old_key:
            old, self.llm = self.llm, make_provider(self.settings)
            await old.close()
        self.assistant = self._make_assistant()
