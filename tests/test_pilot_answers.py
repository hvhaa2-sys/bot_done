"""Повтор промахов Pro от 29 ноября на сохранённых строках ответа, без сети."""
import asyncio
import csv
import json
from datetime import date

import pytest

from app.config import ROOT
from app.core.assistant import Assistant, parse_model_output
from app.core.conversation import Conversation
from app.core.knowledge import KnowledgeBase

RAW = {r["q"]: r for line in (ROOT / "docs/superpowers/plans/2026-11-29-сырые-ответы.jsonl").read_text().splitlines()
       if (r := json.loads(line))}


class FakeLLM:
    def __init__(self, raw):
        self.raw = raw
        self.calls = []

    async def complete(self, system, messages):
        self.calls.append(list(messages))
        return self.raw[min(len(self.calls), len(self.raw)) - 1]


@pytest.fixture(scope="module")
def kb():
    return KnowledgeBase.load(ROOT / "data/kb")


def replay(kb, question, previous=()):
    r = RAW[question]
    model = FakeLLM(r["raw"] or ['{"answer":"", "needs_manager":true}'])
    history = list(zip(previous, r["history"]))
    result = asyncio.run(Assistant(kb, model, today=lambda: date(2026, 11, 29)).answer(question, history))
    return result, model


@pytest.mark.parametrize(("prefix", "manager", "fragment"), [
    ("а в ноябре", False, "226 800"), ("ок а тейбл", False, "36 000"),
    ("а можно ли будет", True, "электричество"), ("нужен пропуск", False, "инструктаж"),
    ("сколько стоит экран у центрального", False, "31 500"),
])
def test_raw_decisions(prefix, manager, fragment):
    raw = next(r["raw"][-1] for q, r in RAW.items() if q.startswith(prefix))
    answer, _, needs = parse_model_output(raw, for_delivery=True)
    assert needs == manager and fragment in answer and "needs_manager" not in answer


@pytest.mark.parametrize("raw", [
    '{"answer":"Первая строка\\нВторая.", "needs_manager":false}',
    '{"answer":"Первая строка\\нВторая.", "confidence":1}',
])
def test_cyrillic_newline_requires_explicit_decision(raw):
    answer, _, needs = parse_model_output(raw, for_delivery=True)
    assert needs == ("needs_manager" not in raw)
    if not needs:
        assert answer == "Первая строка\nВторая."


def test_traffic_and_new_year_preface(kb):
    for question in ["Какая проходимость у ВЕЕР Молл?", "Есть наценки на новый год?"]:
        reply, _ = replay(kb, question)
        assert reply.is_answer, reply.reason


@pytest.mark.parametrize("q", ["сколько стоит разместиться сразу на всех экранах веера?",
                               "а все экраны сразу пакетом если на три месяца? мы не арендаторы"])
def test_screen_packages_have_tariff_sources(kb, q):
    state = Conversation()
    state.observe(kb, "экран в ВЕЕР")
    state.observe(kb, q)
    assert {111000, 129500} <= {h.chunk.price for h in kb.retrieve(state.query(q))}


def test_budget_and_bare_price_question(kb):
    q = "что можно в бутово до 40 тысяч?"
    assert any(h.chunk.price == 36000 and "Тейбл" in h.chunk.title for h in kb.retrieve(q))
    q = next(q for q in RAW if q.startswith("Бюджет 25 000"))
    assert "31 500" in replay(kb, q)[0].text
    _, model = replay(kb, "добрый вечер сколько экран в атриуме веер")
    assert "цен" in json.loads(model.calls[0][0]["content"])["parameters"]


def test_followup_keeps_venue_and_client_type(kb):
    _, model = replay(kb, "а для внешних?", ["радио в веере для арендаторов сколько?"])
    data = json.loads(model.calls[0][0]["content"])
    assert "внешние рекламодатели" in data["parameters"]
    assert all(any(price in source for source in data["sources"]) for price in ["38 000", "30 000"])
    state = Conversation()
    with (ROOT / "eval/questions_real_style.csv").open() as f:
        for r in csv.DictReader(f):
            if r["dialog"] == "rs4":
                state.observe(kb, r["question"])
    assert "ДЕПО" in state.venue


@pytest.mark.parametrize(("q", "prior", "needle"), [
    ("а второй вариант где именно висит и сколько раз в день показывают ролик?",
     "Какие экраны в Радуга парк?", "ХОФФ"),
    ("а второй вариант на сколько дней?", "брендирование парковочных талонов в веере", "30 дней"),
])
def test_ordinal_resolves_against_current_price_rows(kb, q, prior, needle):
    reply, _ = replay(kb, q, [prior])
    assert reply.is_answer and needle.lower() in reply.text.lower()


@pytest.mark.parametrize("q", ["кино в нижнем тагиле реклама сколько",
                               "Что лучше для кофейни: экран на фуд-корте или медиа-куб в веере?"])
def test_season_retry_uses_base_price(kb, q):
    _, model = replay(kb, q)
    assert "сезонную цену" in model.calls[-1][-1]["content"]


@pytest.mark.parametrize(("prefix", "previous", "allowed"), [
    ("а в ноябре?", ["Академический: фасад и экран над траволатором — ставки?"], True),
    ("ок а тейбл", ["здрасте а в бутово моле в москве лайтбоксы на парковке есть?"], True),
    ("нужен пропуск", [], True), ("сколько стоит экран у центрального", [], True),
    ("а можно ли будет", [], False),
])
def test_raw_replies_through_delivery(kb, prefix, previous, allowed):
    q = next(q for q in RAW if q.startswith(prefix))
    reply, _ = replay(kb, q, previous)
    assert reply.is_answer == allowed, reply.reason
    assert "needs_manager" not in reply.text and "confidence" not in reply.text


def test_visitor_rounding_never_authenticates_a_price_or_customer_number():
    from app.core.price_guard import ungrounded_numbers, unknown_amounts
    source = "Трафик за месяц — 718 317 посетителей."
    for claim in ["718 тысяч ₽", "Цена 718 тысяч", "718 тысяч рублей"]:
        assert ungrounded_numbers(claim, source, traffic_context=source) == [718000]
    assert unknown_amounts("Трафик 718 тысяч человек. Цена 718 тысяч ₽.", set()) == [718000]
    assert ungrounded_numbers("720 тысяч человек", source, traffic_context=source) == [720000]
    assert ungrounded_numbers("718 тысяч человек", "Клиент сказал 718 317", traffic_context="") == [718000]


def test_service_decision_inside_an_answer_requires_review():
    text = json.dumps({"answer": 'Макет нужен в PDF. needs_manager": true', "needs_manager": False})
    answer, _, needs = parse_model_output(text, for_delivery=True)
    assert needs and answer == "Макет нужен в PDF."
