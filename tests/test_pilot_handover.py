import asyncio
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import db as D
from app.channels.telegram_business import on_mode, on_resume
from app.core.assistant import Reply
from app.core.real_flow import BusinessAssistant
from app.config import ROOT
from app.core.knowledge import KnowledgeBase
from app.llm.mock import MockProvider
from tests.test_max import (CLIENT_CHAT, CONN, MANAGER, MANAGER_CHAT, connect, consent_ready, feed,
                            message, press, to)
from tests import test_max, test_telegram

max_env = test_max.env
telegram_env = test_telegram.env


def test_telegram_owner_manages_only_approved_telegram_connections(max_env):
    services, bot, _ = max_env
    connect(bot)
    for cid in ("telegram-a", "telegram-b"):
        services.db.upsert_connection(cid, MANAGER, MANAGER, True, True, "draft")
        services.db.approve_connection(cid)
    services.db.set_mode("observe", connection_id=CONN)
    for cid in ("telegram-a", "telegram-b", CONN):
        services.db.pause_chat(cid, 77, 10)
    operator = SimpleNamespace(from_user=SimpleNamespace(id=MANAGER), answer=AsyncMock())
    asyncio.run(on_mode(operator, SimpleNamespace(args="auto"), services))
    asyncio.run(on_resume(operator, services))
    for cid in ("telegram-a", "telegram-b"):
        assert services.db.get_connection(cid).mode == "auto" and not services.db.is_paused(cid, 77)
    assert services.db.get_connection(CONN).mode == "observe" and services.db.is_paused(CONN, 77)


@pytest.mark.parametrize("after", ["draft", "observe", "off", "disabled", "other_manager"])
def test_max_switch_during_generation(max_env, after):
    services, bot, api = max_env
    connect(bot)
    services.db.set_mode("auto", connection_id=CONN)

    async def answer(*args, **kwargs):
        if after == "other_manager":
            services.db.upsert_connection("max:200", 200, 2200, True, True, "auto")
            services.db.approve_connection("max:200")
        elif after == "disabled":
            services.db.upsert_connection(CONN, MANAGER, MANAGER_CHAT, False, True, "auto")
        else:
            services.db.set_mode(after, connection_id=CONN)
        return Reply("answer", "Ответ о макете", 1)

    services.answer = answer
    api.sent.clear()
    feed(bot, message("Какие требования к макету?"))
    assert not to(api, CLIENT_CHAT)
    rows = services.db.recent_dialogs(10)
    assert all(row["status"] != D.SENT_AUTO for row in rows)
    if after == "draft":
        assert len(rows) == 1 and rows[0]["status"] == D.DRAFT_PENDING
        assert "Ответ о макете" in to(api, MANAGER_CHAT)[0]["text"]


@pytest.mark.parametrize("old_kind", ["показанная", "до обновления бота"])
def test_max_requires_current_displayed_consent_before_contact(max_env, old_kind):
    services, bot, api = max_env
    connect(bot)
    consent_ready(services)
    press(bot, "menu:lead")
    old_button = to(api, CLIENT_CHAT)[-1]["buttons"][0][0][1] if old_kind == "показанная" else "consent:yes"
    new = consent_ready(services, short="Новая редакция для тестового отдела рекламы.")
    press(bot, old_button)
    assert not services.consents.given(CLIENT_CHAT, new.version)
    shown = to(api, CLIENT_CHAT)[-1]
    assert new.short in shown["text"]
    press(bot, shown["buttons"][0][0][1])
    assert services.consents.given(CLIENT_CHAT, new.version)


@pytest.mark.parametrize("period", ["в январе", "в январе 2027", "с декабря по январь", "с декабря 2026 по январь", "на 17.01"])
def test_unapproved_price_year_goes_to_manager(period):
    kb = KnowledgeBase.load(ROOT / "data" / "kb")
    assistant = BusinessAssistant(kb, MockProvider(), today=lambda: date(2026, 11, 29))
    out = asyncio.run(assistant.answer(f"Сколько стоит экран в атриуме ВЕЕР Молл {period}?"))
    assert out.reason == "stop_topic:2027" and not out.is_answer
    assert "₽" not in out.text


def test_price_year_on_followup_and_current_month():
    kb = KnowledgeBase.load(ROOT / "data" / "kb")
    assistant = BusinessAssistant(kb, MockProvider(), today=lambda: date(2026, 11, 29))
    q = "Сколько стоит экран в атриуме ВЕЕР Молл в декабре?"
    first = asyncio.run(assistant.answer(q))
    assert first.is_answer
    jan = asyncio.run(assistant.answer("а в январе?", [(q, first.text)]))
    assert jan.reason == "stop_topic:2027" and "₽" not in jan.text



def test_park_name_does_not_set_month():
    kb = KnowledgeBase.load(ROOT / "data" / "kb")
    assistant = BusinessAssistant(kb, MockProvider(), today=lambda: date(2026, 11, 29))
    reply = asyncio.run(assistant.answer("Сколько стоит уличный экран в парке Маяковского за месяц?"))
    assert reply.is_answer and "42 000" in reply.text


@pytest.mark.parametrize("channel", ["max", "telegram"])
def test_registry_booking_and_cancellation_reach_customer(channel, max_env, telegram_env, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.placements import Placements
    from app.registry_reader import RegistryReader, reader_app

    now = datetime(2026, 11, 29, 12)
    if channel == "max":
        services, bot, api = max_env
        connect(bot)
        cid = CONN

        def ask(text):
            before = len(to(api, CLIENT_CHAT))
            feed(bot, message(text))
            sent = to(api, CLIENT_CHAT)[before:]
            assert len(sent) == 1
            return sent[0]["text"]
    else:
        services, dp, bot, rec = telegram_env
        test_telegram.connect(dp, bot)
        cid = test_telegram.CONN

        def ask(text):
            rec.sent.clear()
            test_telegram.feed(dp, bot, test_telegram.client_message(text))
            sent = [m for m in rec.sent if m.get("business_connection_id") == cid]
            assert len(sent) == 1
            return sent[0]["text"]

    monkeypatch.setattr(services, "local_now", lambda: now)
    monkeypatch.setattr("app.registry_reader.local_today", now.date)
    services.db.set_mode("auto", connection_id=cid)
    calendar = Placements(tmp_path / "separate-registry.sqlite")
    calendar.seed()
    services.calendar_reader = RegistryReader("test")
    with TestClient(reader_app(calendar.path)) as reader:
        def get(path, **params):
            result = reader.get(path, params=params)
            result.raise_for_status()
            return result.json()
        monkeypatch.setattr(services.calendar_reader, "_get", get)
        question = "ДП-Ф2 на 17–19.12 можно взять?"
        assert "свободно" not in ask(question).lower()
        assert services.db.recent_dialogs(1)[0]["reason"] == "calendar_unverified"
        calendar.verify("ДП-Ф2", "2026-12-17", "2026-12-20", "Тест", now.date())
        assert "место свободно" in ask(question)
        calendar.save("ДП-Ф2", "2026-12-17", "2026-12-19", "hold", "Тестовая бронь", "Тест", today=now.date())
        assert "уже занят" in ask(question)
        followup = ask("а на 20-е?")
        assert "20.12.2026" in followup and "место свободно" in followup
        row, = calendar.entries("ДП-Ф2")
        calendar.save("ДП-Ф2", row["starts"], row["ends"], "cancelled", row["reference"], "Тест",
                      row["id"], row["revision"], today=now.date())
        assert "место свободно" in ask(question)
