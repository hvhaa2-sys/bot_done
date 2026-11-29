from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.placements import Placements
from app.placements_query import calendar_reply
from app.registry_reader import reader_app


@pytest.fixture
def calendar(tmp_path):
    registry = Placements(tmp_path / "test.db")
    registry.seed()
    registry.verify("ДП-Ф2", "2026-12-17", "2026-12-20", "Тест", date(2026, 11, 29))
    registry.save("ДП-Ф2", "2026-12-17", "2026-12-19", "hold", "Закрытое имя", "Тест", today=date(2026, 11, 29))
    return registry


def ask(calendar, text, history=()):
    kb = SimpleNamespace(matched_stop_topic=lambda q: "скидк" if "скидк" in q else None)
    return calendar_reply(calendar, text, history, datetime(2026, 11, 29), SimpleNamespace(kb=kb, holding_message="Уточню"))


def test_place_and_month_followups(calendar):
    question = "На 17–19.12 можно взять?"
    prompt = ask(calendar, question)
    assert prompt.reason == "calendar_place"
    name = "ДП-Ф2"
    busy = ask(calendar, name, [(question, prompt.text)])
    assert "уже занят" in busy.text
    next_day = ask(calendar, "а на 20-е?", [(name, busy.text)])
    assert "20.12.2026" in next_day.text and "место свободно" in next_day.text
    long = "Баннер № 2 на фуд-корте в ДЕПО на 17–19.12 ещё можно взять?"
    assert "уже занят" in ask(calendar, long).text
    other = ask(calendar, "А свободен ВР-Э2 на 20 декабря?", [(long, busy.text)])
    assert other.reason == "calendar_unverified"
    assert ask(calendar, "А на 20-е?", [("Где офис?", "В Екатеринбурге.")]) is None
    assert ask(calendar, "На 20-е дадите скидку?", [(name, busy.text)]) is None


def test_date_prompt_and_invalid_range(calendar):
    first = ask(calendar, "Свободен ли ДП-Ф2?")
    actual = ask(calendar, "на 17–19.12 можно взять?", [("Свободен ли ДП-Ф2?", first.text)])
    assert "уже занят" in actual.text
    for text in ("ДП-Ф2 на 31–32.12 можно взять?", "ДП-Ф2 на 19–17.12 можно взять?"):
        assert not ask(calendar, text).is_answer
    assert ask(calendar, "ДП-Ф2 на 17–19.12 можно взять со скидкой?") is None


def test_read_only_projection(calendar):
    client = TestClient(reader_app(calendar.path))
    listing = client.get("/places").json()
    assert len(listing) == 10 and set(listing[0]) == {"code", "title", "venue", "medium"}
    params = dict(code="ДП-Ф2", first="2026-12-17", last="2026-12-19")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("app.registry_reader.local_today", lambda: date(2026, 11, 29))
        before = client.get("/availability", params=params)
        assert before.json()[0] == 0 and "Закрытое имя" not in before.text
        row, = calendar.entries("ДП-Ф2")
        calendar.save("ДП-Ф2", row["starts"], row["ends"], "cancelled", row["reference"], "Тест",
                      row["id"], row["revision"], today=date(2026, 11, 29))
        assert client.get("/availability", params=params).json() == [1, None]
    assert client.post("/availability", json=params).status_code == 405
    assert client.get("/bookings").status_code == 404


def test_reader_down_never_reports_free(calendar):
    import sqlite3
    offline = Mock()
    offline.places.side_effect = sqlite3.OperationalError("offline")
    assert ask(offline, "ДП-Ф2 на 17–19.12 можно взять?").reason == "calendar_unavailable"


def remember(*questions):
    from app.core.conversation import Conversation
    from app.core.knowledge import KnowledgeBase, PriceRow

    rows = [PriceRow("Цифровой экран", "Бутово Молл, Москва — infodesk", "1 месяц", 30000, ""),
            PriceRow("Цифровой экран", "ВЕЕР Молл, Екатеринбург — атриум", "1 месяц", 30000, ""),
            PriceRow("Баннер", "ДЕПО Молл, Нижний Тагил — фуд-корт", "1 месяц", 20000, ""),
            PriceRow("Лайтбокс", "ТРЦ «Фан-Фан», Екатеринбург — вход", "1 месяц", 15000, "")]
    kb = KnowledgeBase([], rows, [])
    state = Conversation()
    for question in questions:
        state.observe(kb, question)
    return state


def test_free_question_without_place_or_dates_asks_both(calendar):
    question = "а свободно ли место?"
    prompt = ask(calendar, question)
    assert prompt.is_answer and prompt.reason == "calendar_place"
    assert prompt.text.startswith("Какое рекламное место и на какие даты проверить?")
    assert ask(calendar, "свободно?").reason == "calendar_place"
    history = [(question, prompt.text)]
    assert "уже занят" in ask(calendar, "ДП-Ф2 с 17 по 19 декабря", history).text
    dates_prompt = ask(calendar, "ДП-Ф2", history)
    assert dates_prompt.reason == "calendar_period"
    assert "место свободно" in ask(calendar, "на 20 декабря", [("ДП-Ф2", dates_prompt.text)]).text
    place_prompt = ask(calendar, "на 20 декабря", history)
    assert place_prompt.reason == "calendar_place" and "20.12.2026 — 20.12.2026" in place_prompt.text
    assert "место свободно" in ask(calendar, "ДП-Ф2", [("на 20 декабря", place_prompt.text)]).text
    assert ask(calendar, "а сколько стоит?", history) is None
    assert ask(calendar, "а свободно ли место со скидкой?") is None


def test_free_question_uses_place_named_earlier(calendar):
    def reply(question, *earlier):
        kb = SimpleNamespace(matched_stop_topic=lambda q: None)
        return calendar_reply(calendar, question, [], datetime(2026, 11, 29), SimpleNamespace(
            kb=kb, holding_message="Уточню"), remember(*earlier))

    one = reply("а свободно ли место?", "сколько стоит экран в Бутово Молл?")
    assert one.reason == "calendar_period" and "Бутово Молл · экран infodesk" in one.text
    several = reply("а свободно?", "баннер на фуд-корте в ДЕПО сколько?")
    assert several.reason == "calendar_place" and all(f"ДП-Ф{i}" in several.text for i in range(1, 5))
    assert "ДП-Э1" not in several.text and "ВР-Э5" not in several.text
    calendar.verify("БМ-Э1", "2026-12-01", "2026-12-31", "Тест", date(2026, 11, 29), capacity=3)
    direct = reply("а на 20–21 декабря свободно?", "сколько стоит экран в Бутово Молл?")
    assert direct.reason == "placement_calendar" and "Бутово Молл · экран infodesk, 20.12.2026" in direct.text
    unlisted = reply("а свободно ли место?", "лайтбокс в Фан-Фане сколько?")
    assert not unlisted.is_answer and unlisted.reason == "calendar_unlisted"


def test_free_question_with_unclear_place_lists_options(calendar):
    screens = ask(calendar, "экран в ВЕЕРе свободен?")
    assert screens.reason == "calendar_place" and "ВР-Э2" in screens.text and "ВР-Э5" in screens.text
    with_dates = ask(calendar, "экран в ВЕЕРе свободен с 1 по 7 декабря?")
    assert with_dates.text.startswith("Какое рекламное место проверить на 01.12.2026 — 07.12.2026?")
    assert ask(calendar, "свободна ли Катя?") is None


@pytest.mark.parametrize(("period", "reason", "reply"), [
    ("с 17 декабря", "missing_period_end", "до 19 декабря"),
    ("до 19 декабря", "missing_period_start", "17.12.2026"),
    ("на месяц с 17 декабря", "missing_period_end", "19 декабря"),
])
def test_open_period_requires_other_date(calendar, period, reason, reply):
    q = f"ДП-Ф2 свободен {period}?"
    prompt = ask(calendar, q)
    assert prompt.is_answer and prompt.reason == reason and "ДП-Ф2" in prompt.text
    assert "17.12.2026 — 19.12.2026" in ask(calendar, reply, [(q, prompt.text)]).text


@pytest.mark.parametrize(("duration", "last"), [("на неделю", 7), ("на две недели", 14), ("на 3 дня", 3)])
def test_inclusive_duration(calendar, duration, last):
    calendar.verify("ДП-Ф2", "2026-12-01", "2026-12-16", "Тест", date(2026, 11, 29))
    assert f"01.12.2026 — {last:02}.12.2026" in ask(calendar, f"ДП-Ф2 свободен {duration} с 1 декабря?").text


def test_cube_selected_before_handoff_then_switch_to_foodcourt(calendar):
    from app.config import ROOT
    from app.core.conversation import Conversation
    from app.core.knowledge import KnowledgeBase

    kb = KnowledgeBase.load(ROOT / "data/kb")
    assistant = SimpleNamespace(kb=kb, holding_message="Уточню")
    picked = "давайте цифровой медиа куб расскажите про него подробнее"
    first = "а сможете подсказать свободен ли экран с 30 ноября на меся"
    turns = [dict(question="Какие экраны есть в ВЕЕР Молле?", answer="", decision="answer", reason="", status="sandbox"),
             dict(question=picked, answer="Неотправленный черновик", decision="escalate",
                  reason="ungrounded", status="sandbox")]
    calendar.add("ВР-Э3", "медиа-куб V3", "ВЕЕР Молл", "screen")
    context = Conversation.replay(kb, turns)
    def query(text, history=()):
        return calendar_reply(calendar, text, history, datetime(2026, 11, 29), assistant, context)

    prompt = query(first)
    assert prompt.reason == "missing_period_end" and "ВР-Э3" in prompt.text
    context.observe(kb, first)
    assert "куб" in context.format
    calendar.verify("ВР-Э3", "2026-11-30", "2026-12-30", "Тест", date(2026, 11, 29), capacity=3)
    verified = query("до 29 декабря", [(first, prompt.text)])
    assert verified.sources == ["Календарь мест · ВР-Э3"] and "3" in verified.text
    assert "медиа-куб" in query("Свободен ли этот экран?").text
    assert query("а другой экран свободен?").reason == "calendar_place"
    other = query("а свободен экран на фуд-корте?", [(first, verified.text)])
    assert other.reason == "calendar_period" and "фуд-корт" in other.text
    context.observe(kb, "а свободен экран на фуд-корте?")
    assert "фуд-корт" in context.place
    assert query("а свободен ли экран?").text == other.text
