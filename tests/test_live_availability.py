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

