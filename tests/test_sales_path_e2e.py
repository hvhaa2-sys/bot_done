"""Пробелы календаря, найденные прогоном «от А до Я» 29.11: живые фразы клиентов на местах из каталога пилота."""
import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.placements import Placements
from app.placements_query import BOOKING_OFFER, calendar_reply, manager_booking_url

NOW = datetime(2026, 11, 29, 21)
CATALOG = [
    ("ВМ-V3-А", "ВЕЕР Молл · экран · Медиа-куб, 1 уровень, центральный вход, у лифтов · ВМ-V3-А", "ВЕЕР Молл", "screen"),
    ("ВМ-V1-А", "ВЕЕР Молл · экран · Центральный вход · ВМ-V1-А", "ВЕЕР Молл", "screen"),
    ("ВР-Э2", "ВЕЕР Молл · экран в атриуме", "ВЕЕР Молл", "screen"),
    ("ВР-Э5", "ВЕЕР Молл · экран на фуд-корте", "ВЕЕР Молл", "screen"),
    ("ГЛ-01-А", "Глобус · медиакуб у эскалаторов · ГЛ-01-А", "Глобус", "screen"),
    ("ДП-СКБ1-А", "ДЕПО · Световой короб над банкоматами №1 · ДП-СКБ1-А", "ДЕПО", "static"),
    ("ДП-СКБ2-А", "ДЕПО · Световой короб над банкоматами №2 · ДП-СКБ2-А", "ДЕПО", "static"),
]


@pytest.fixture
def registry(tmp_path):
    reg = Placements(tmp_path / "reg.db")
    for code, title, venue, medium in CATALOG:
        reg.add(code, title, venue, medium)
    for code in ("ВМ-V3-А", "ВМ-V1-А", "ВР-Э2", "ВР-Э5"):
        reg.verify(code, "2026-12-01", "2026-12-31", "Катя", NOW.date(), capacity=2)
    reg.verify("ДП-СКБ1-А", "2026-12-01", "2026-12-31", "Катя", NOW.date())
    return reg


BOT = SimpleNamespace(kb=SimpleNamespace(matched_stop_topic=lambda q: None), holding_message="Уточню")


def memory(venue="ВЕЕР Молл, Екатеринбург", fmt="", place=""):
    return SimpleNamespace(venue=venue, format=fmt, place=place, multiple_venues=False, placements=(), last_answer_hidden=False)


def ask(registry, question, history=(), conversation=None):
    return calendar_reply(registry, question, list(history), NOW, BOT, conversation)


def test_named_mall_and_unique_format_is_the_place(registry):
    edge = ask(registry, "Медиа-куб в ВЕЕР свободен с 30 ноября?")
    assert edge.reason == "missing_period_end" and "ВМ-V3-А" in edge.text
    # 30 ноября не сверено — вопрос уходит менеджеру, а не модели
    assert ask(registry, "До 29 декабря включительно.", [("…", edge.text)]).reason == "calendar_unverified"


def test_recheck_phrases_repeat_last_calendar_answer(registry):
    first = ask(registry, "Медиа-куб в ВЕЕР свободен с 1 по 14 декабря?")
    assert first.reason == "placement_calendar" and BOOKING_OFFER in first.text
    for phrase in ("А сейчас?", "А теперь?", "Проверьте ещё раз, пожалуйста"):
        again = ask(registry, phrase, [("…", first.text)])
        assert again.reason == "placement_calendar" and "01.12.2026 — 14.12.2026" in again.text, phrase
    lead = ask(registry, "Берём!", [("…", first.text)])
    assert lead.reason == "lead"
    later = ask(registry, "А ещё одно место для ролика на эти же даты есть?", [("…", first.text), ("Берём!", lead.text)])
    assert later.reason == "placement_calendar" and "01.12.2026 — 14.12.2026" in later.text


def test_check_request_with_dates_uses_chosen_mall(registry):
    reply = ask(registry, "Проверьте ещё раз: медиа-куб с 1 по 14 декабря.", conversation=memory(fmt="медиа-куб"))
    assert reply.reason == "placement_calendar" and "Медиа-куб" in reply.text


def test_box_without_light_word_is_light_box(registry):
    reply = ask(registry, "Короб над банкоматами №1 в ДЕПО свободен с 10 по 15 декабря?")
    assert reply.reason == "placement_calendar" and "банкоматами №1" in reply.text


def test_entrance_screen_is_not_media_cube_at_entrance(registry):
    reply = ask(registry, "ладно, у входа с 5 декабря свободно?", conversation=memory(fmt="экран"))
    assert reply.reason == "missing_period_end" and "ВМ-V1-А" in reply.text and "Медиа-куб" not in reply.text
    upto = ask(registry, "до 20-го", [("…", reply.text)], conversation=memory(fmt="экран"))
    assert upto.reason == "placement_calendar" and "05.12.2026 — 20.12.2026" in upto.text


def test_bare_screen_question_lists_options_instead_of_guessing(registry):
    reply = ask(registry, "экран свободен с 1 по 7 декабря?", conversation=memory())
    assert reply.reason == "calendar_place" and "ВР-Э2" in reply.text and "ВР-Э5" in reply.text


def test_take_it_notice_gets_booking_link_from_bot_answer(registry, monkeypatch):
    monkeypatch.setenv("PLACEMENT_REGISTRY_URL", "https://registry.test/placements")
    services = SimpleNamespace(calendar_reader=registry, local_now=lambda: NOW)
    first = ask(registry, "Медиа-куб в ВЕЕР свободен с 1 по 14 декабря?")
    lead = ask(registry, "Берём!", [("…", first.text)])
    url = asyncio.run(manager_booking_url(services, "Берём!", lead.text))
    assert "code=%D0%92%D0%9C-V3-%D0%90" in url and "start=2026-12-01" in url and "end=2026-12-14" in url
    assert asyncio.run(manager_booking_url(services, "Берём!", "Спасибо! Менеджер свяжется.")) == ""


@pytest.mark.parametrize("mode", ["draft", "auto"])
def test_take_it_in_telegram_gives_manager_booking_button(tmp_path, monkeypatch, mode):
    from urllib.parse import parse_qs, urlsplit

    from tests import test_telegram as tg
    from tests.test_max_personal_test import CODE, QUESTION, calendar

    svc, dp, telegram, rec = tg.env.__wrapped__(tmp_path)
    tg.connect(dp, telegram)
    calendar(svc, tmp_path, monkeypatch)
    svc.db.set_mode(mode, connection_id=tg.CONN)
    tg.feed(dp, telegram, tg.client_message(QUESTION))
    if mode == "draft":
        first = svc.db.recent_dialogs(1)[0]["id"]
        tg.feed(dp, telegram, {"callback_query": {"id": "cb", "chat_instance": "x", "data": f"send:{first}",
                                                  "from": {"id": tg.OWNER, "is_bot": False, "first_name": "Катя"}}})
    tg.feed(dp, telegram, tg.client_message("Берём!"))
    lead = svc.db.recent_dialogs(1)[0]
    assert lead["reason"] == "lead" and "17.12.2026 по 19.12.2026" in lead["answer"]
    to_manager = [m for m in rec.sent if m["chat_id"] == tg.OWNER and m.get("reply_markup")]
    urls = [b.url for line in to_manager[-1]["reply_markup"].inline_keyboard for b in line if b.url]
    assert len(urls) == 1
    assert parse_qs(urlsplit(urls[0]).query) == dict(view=["client"], code=[CODE], start=["2026-12-17"], end=["2026-12-19"])
    assert "https://" not in repr([m for m in rec.sent if m.get("business_connection_id")])


def test_registry_link_for_checked_period_and_booking_request(registry, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    monkeypatch.setenv("PLACEMENT_REGISTRY_URL", "https://registry.test/placements")
    services = SimpleNamespace(calendar_reader=registry, local_now=lambda: NOW)
    def query(question, answer=""):
        return parse_qs(urlsplit(asyncio.run(manager_booking_url(services, question, answer))).query)

    first = ask(registry, "Медиа-куб в ВЕЕР свободен с 1 по 14 декабря?")
    for question, answer in [
        ("А сейчас?", first.text),
        ("Медиа-куб в ВЕЕР свободен с 1 по 14 декабря?", ""),
        ("Можно поставить предварительную бронь на медиа-куб в ВЕЕР с 1 по 14 декабря?", ""),
    ]:
        assert query(question, answer) == dict(view=["client"], code=["ВМ-V3-А"], start=["2026-12-01"], end=["2026-12-14"])
    assert not query("Бронь на экран в ВЕЕР с 1 по 14 декабря?")


def test_first_message_selects_entrance_screen_only_with_details(registry):
    reply = ask(registry, "Экран у центрального входа в ВЕЕР свободен с 1 по 10 декабря?")
    assert reply.reason == "placement_calendar" and "ВМ-V1-А" in reply.text
    plain = ask(registry, "Экран в ВЕЕР свободен с 1 по 10 декабря?")
    assert plain.reason == "calendar_place" and "ВМ-V1-А" in plain.text and "ВМ-V3-А" in plain.text


@pytest.mark.parametrize(("month", "number"), [
    ("янв", 1), ("фев", 2), ("февр.", 2), ("мар.", 3), ("апр", 4), ("май", 5), ("июн", 6), ("июл", 7),
    ("авг.", 8), ("сен", 9), ("сент.", 9), ("окт", 10), ("ноя", 11), ("нояб.", 11), ("дек", 12),
])
def test_short_calendar_months(month, number):
    from app.core.calendar_period import dates

    period = dates(f"с 5 по 15 {month} 2027", NOW.date())
    assert (period.first.isoformat(), period.last.isoformat()) == (f"2027-{number:02}-05", f"2027-{number:02}-15")
    assert not period.rest.strip()


def test_short_december_in_followup(registry):
    first = ask(registry, "Медиа-куб в ВЕЕР свободен 01.12–14.12?")
    later = ask(registry, "а с 15 по 31 дек?", [("…", first.text)])
    assert later.reason == "placement_calendar" and "15.12.2026 — 31.12.2026" in later.text


def test_new_period_after_take_it_replaces_booking_link(registry, monkeypatch):
    first = ask(registry, "Медиа-куб в ВЕЕР свободен с 1 по 14 декабря?")
    lead = ask(registry, "Берём!", [("…", first.text)])
    changed = ask(registry, "Ой, а можно с 5 по 20 декабря вместо этого?", [("Берём!", lead.text)])
    assert changed.reason == "placement_calendar" and "05.12.2026 — 20.12.2026" in changed.text
    final = ask(registry, "Да, так берём", [("…", changed.text)])
    assert final.reason == "lead" and "05.12.2026 по 20.12.2026" in final.text
    monkeypatch.setenv("PLACEMENT_REGISTRY_URL", "https://registry.test/placements")
    services = SimpleNamespace(calendar_reader=registry, local_now=lambda: NOW)
    url = asyncio.run(manager_booking_url(services, "Да, так берём", final.text))
    assert "start=2026-12-05" in url and "end=2026-12-20" in url


@pytest.mark.parametrize("intro", ["А всё-таки", "всетаки", "таки"])
def test_box_after_change_of_mind(registry, intro):
    reply = ask(registry, f"{intro}, короб №1 в ДЕПО свободен с 1 по 7 декабря?")
    assert reply.reason == "placement_calendar" and "ДП-СКБ1-А" in reply.text


def test_second_clip_rechecks_calendar_but_price_question_does_not(registry):
    first = ask(registry, "Медиа-куб в ВЕЕР свободен с 1 по 14 декабря?")
    history = [("…", first.text), ("Берём", "Менеджер свяжется с вами.")]
    reply = ask(registry, "А второй ролик туда же на эти же даты влезет?", history)
    assert reply.reason == "placement_calendar" and "ВМ-V3-А" in reply.text and "01.12.2026 — 14.12.2026" in reply.text
    assert ask(registry, "а сколько на эти же даты?", history) is None


def test_holidays_after_calendar_require_new_dates(registry):
    first = ask(registry, "Медиа-куб в ВЕЕР свободен с 15 по 31 дек?")
    followup = ask(registry, "А на новогодние праздники?", [("…", first.text)])
    assert followup.reason == "calendar_period" and "Медиа-куб" in followup.text
    assert "31.12" not in followup.text


def test_accepting_days_requires_exact_free_period(registry):
    first = ask(registry, "Медиа-куб в ВЕЕР свободен с 16 по 25 декабря?")
    history = [("…", first.text)]
    assert ask(registry, "Хорошо, берём с 16 по 25.", history).reason == "lead"
    other = ask(registry, "Хорошо, берём с 17 по 25.", history)
    assert other is None or other.reason != "lead"


def test_model_cannot_announce_calendar_availability():
    import json

    from app.core.assistant import Assistant
    from app.core.knowledge import KnowledgeBase
    from app.llm.mock import MockProvider

    assistant = Assistant(KnowledgeBase([], [], []), MockProvider())
    answer = "На новогодние праздники медиа-куб доступен: с 1 по 14 декабря."
    raw = json.dumps(dict(answer=answer, needs_manager=False, confidence=1))
    reply = assistant._decide(raw, "А на праздники?", [], "Сезонные цены", [])
    assert reply.decision == "escalate" and reply.reason == "unverified_availability"


def test_expensive_format_prompts_for_budget_before_suggesting_alternatives():
    from pathlib import Path

    from app.core.assistant import Assistant
    from app.core.knowledge import KnowledgeBase
    from app.llm.mock import MockProvider

    kb = KnowledgeBase.load(Path(__file__).resolve().parents[1] / "data/kb")
    first = [("Сколько стоит экран в ВЕЕР?", "Экран стоит 31 500 ₽ в месяц.")]
    reply = asyncio.run(Assistant(kb, MockProvider()).answer("ну дорого чет", first))
    assert reply.reason == "clarify:budget" and not reply.llm_called
