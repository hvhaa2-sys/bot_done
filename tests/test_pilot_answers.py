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


def test_season_retry_uses_base_price(kb):
    _, model = replay(kb, "кино в нижнем тагиле реклама сколько")
    assert "сезонную цену" in model.calls[-1][-1]["content"]


def test_coffee_shop_base_price_of_media_cube_is_delivered(kb):
    # 68 250 ₽ — обычная цена медиа-куба ВЕЕР, а не сезонная цена куба «Глобуса» (52 500 × 1,3)
    reply, model = replay(kb, "Что лучше для кофейни: экран на фуд-корте или медиа-куб в веере?")
    assert reply.is_answer and "68 250 ₽" in reply.text and "42 000 ₽" in reply.text and len(model.calls) == 1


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


# Повторные промахи Pro после выкладки pilot-fixes-b0e76cb (29.11, вечер)
_OZON = "Мы продаём на Озоне, у нас другие условия?"
_OZON_TRUE = ('{"answer": "Да, для маркетплейсов, таких как Озон, размещение промо-зон в ВЕЕР Молл обходится в 2 раза '
              'дороже. Стандартные условия можете уточнить в прайсе, а для точного расчёта вашего предложения прошу '
              'сообщить интересующий формат и место.\\n\\nМожет потребоваться менеджер: true", "confidence": 1, '
              '"needs_manager": true}')


@pytest.mark.parametrize("tail, needs", [("Может потребоваться менеджер: true", True),
                                         ("Может потребоваться менеджер: да", True),
                                         ("Нужен менеджер: нет", False), ("Требуется менеджер — false.", False)])
def test_manager_flag_line_is_cut_and_counts_as_decision(tail, needs):
    raw = json.dumps({"answer": "Промо-зона в ВЕЕР Молл для маркетплейсов дороже в 2 раза.\n\n" + tail,
                      "confidence": 1, "needs_manager": False}, ensure_ascii=False)
    answer, _, decided = parse_model_output(raw, for_delivery=True)
    assert decided is needs and "менеджер" not in answer.lower() and "true" not in answer.lower()
    assert answer == "Промо-зона в ВЕЕР Молл для маркетплейсов дороже в 2 раза."


def test_manager_word_inside_a_sentence_is_kept():
    text = "Нужен менеджер — да, он подготовит договор и счёт."
    raw = json.dumps({"answer": text, "confidence": 1, "needs_manager": False}, ensure_ascii=False)
    assert parse_model_output(raw, for_delivery=True)[0] == text


def test_ozon_draft_goes_to_manager_without_service_word(kb):
    model = FakeLLM([_OZON_TRUE])
    result = asyncio.run(Assistant(kb, model, today=lambda: date(2026, 11, 29)).answer(_OZON))
    assert result.decision == "escalate" and not result.reason.startswith("foreign_words")
    assert "true" not in result.text and "Может потребоваться" not in result.text


def test_glad_you_chose_the_mall_is_not_an_order():
    from app.core.assistant import drop_order_talk
    text = ("Отлично, что вы выбрали ВЕЕР Молл! Для лучшего понимания ваших потребностей, уточните, пожалуйста, "
            "какой формат рекламы вас интересует, предполагаемый бюджет и сроки размещения?")
    assert drop_order_talk(text, "Цифровой экран, ВЕЕР Молл — фуд-корт: 42 000 ₽ за месяц.") == (text, False)
    assert drop_order_talk("Отлично! Вы выбрали экран.", "Экран 42 000 ₽.") == ("Отлично! Вы выбрали экран.", True)
    assert drop_order_talk("Отлично, что вы выбрали экран за 42 000 ₽. Итого к оплате 42 000 ₽.",
                           "Экран 42 000 ₽.")[1] is True


def test_cube_offer_leads_to_calendar_and_booking(kb, tmp_path):
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.core.client_intent import is_ready_to_buy
    from app.core.real_flow import BusinessAssistant
    from app.placements import Placements
    from app.placements_query import SALES_DATES
    from app.services import Services

    question = "давайте цифровой медиа куб расскажите про него подробнее"
    raw = json.dumps({"answer": "Цифровой медиа-куб в ВЕЕР Молле расположен на 1 уровне у центрального входа. "
                      "Он имеет 4 грани с общим разрешением 3072×1600 px и демонстрирует ролики длительностью до 10 секунд, "
                      "144 показа в день. Стоимость размещения — 68 250 ₽ в месяц, в ноябре–декабре — 81 900 ₽ в месяц.",
                      "confidence": 1, "needs_manager": False}, ensure_ascii=False)
    model = FakeLLM([raw])
    calendar = Placements(tmp_path / "calendar.db")
    calendar.seed()
    calendar.add("ВР-Э3", "медиа-куб V3", "ВЕЕР Молл", "screen")
    services = SimpleNamespace(calendar_reader=calendar, assistant=BusinessAssistant(kb, model),
                               llm_limit_reached=lambda: False, db=Mock(), local_now=lambda: datetime(2026, 11, 29))
    history = [("Какие форматы есть в ВЕЕР Молле?", "Есть экраны и медиа-куб.")]
    context = Conversation()
    context.observe(kb, history[0][0])

    def ask(text):
        return asyncio.run(Services.answer(services, text, history, conversation=context))

    reply = ask(question)
    assert reply.is_answer and "3072×640" in reply.text and "3072×1600" not in reply.text
    assert reply.text.endswith(SALES_DATES)
    history.append((question, reply.text))
    period = "с 30 ноября по 29 декабря"
    pending = ask(period)
    assert pending.reason == "calendar_unverified" and "берём" not in pending.text
    calendar.verify("ВР-Э3", "2026-11-30", "2026-12-29", "Тест", date(2026, 11, 29), capacity=2)
    offer = ask(period)
    assert offer.is_answer and "медиа-куб" in offer.text and "на весь период: 2" in offer.text
    assert "«берём»" in offer.text and is_ready_to_buy("берём")
    history.append((period, offer.text))
    lead = ask("Берём!")
    assert lead.reason == "lead" and "медиа-куб" in lead.text and "29.12.2026" in lead.text
    assert calendar.entries("ВР-Э3") == []
    assert len(model.calls) == 1


def test_no_resolution_repair_from_another_venue(kb):
    from app.core.answer_grounding import correct_mixed_dimensions
    from app.core.knowledge import SearchHit

    sources = [SearchHit(c, 1) for c in kb.chunks if "3072×640" in c.text]
    answer = "Медиа-куб в Глобусе с общим разрешением 3072×1600 px."
    assert correct_mixed_dimensions(kb, answer, "Медиа-куб в Глобусе", sources) == answer


# Ещё три промаха Pro (29.11, поздний вечер): кофейня, тейбл-тенты, статичные размещения
def _veer_hits(kb, prices):
    from app.core.knowledge import SearchHit
    chunks = {c.id: c for c in kb.chunks}
    return [SearchHit(chunks[f"price-{i}"], 1.0) for i, row in enumerate(kb.prices)
            if "ВЕЕР" in row.placement and row.price_rub in prices]


def test_new_format_does_not_inherit_place_of_previous_price(kb):
    from app.core.answer_grounding import check_price_periods
    hits = _veer_hits(kb, {31500, 42000, 68250})
    q = "Что лучше для кофейни: экран на фуд-корте или медиа-куб в веере?"
    ok = "Подойдет экран на фуд-корте за 42 000 ₽ в месяц или медиа-куб за 68 250 ₽ в месяц."
    assert check_price_periods(kb, ok, hits, q)[1] == []
    for wrong in ("Подойдет экран на фуд-корте за 42 000 ₽ в месяц или экран за 31 500 ₽ в месяц.",
                  "Подойдет экран на фуд-корте за 31 500 ₽ в месяц или медиа-куб за 68 250 ₽ в месяц.",
                  "Медиа-куб на фуд-корте стоит 68 250 ₽ в месяц."):
        assert check_price_periods(kb, wrong, hits, q)[1], wrong


_TABLE_TENTS = ('{"answer": "Тейбл-тенты на фуд-корте Бутово Молл размещаются на 90 столиках, формат А5, одна сторона. '
                'Обойдется это в 36 000 ₽. Стоимость включает НДС. Срок размещения не ограничен. Предусмотрены установки '
                'на 3 этаже фуд-корта.\\n\\nВас интересует еще какой-то формат рекламы?", "confidence": 1, '
                '"needs_manager": false}')


def test_unlimited_term_is_not_invented(kb):
    model = FakeLLM([_TABLE_TENTS])
    result = asyncio.run(Assistant(kb, model, today=lambda: date(2026, 11, 29)).answer(
        "тейбл-тенты на фудкорте бутово", [], conversation=Conversation()))
    assert result.decision == "answer" and "36 000 ₽" in result.text
    assert "не ограничен" not in result.text and "срок в прайсе не указан" in result.text


def test_unlimited_term_from_sources_is_kept():
    from app.core.assistant import drop_unlimited_term
    text = "Ролик на радио — 18 000 ₽. Срок размещения не ограничен."
    assert drop_unlimited_term(text, "Радио: 18 000 ₽ в месяц.") == "Ролик на радио — 18 000 ₽."
    assert drop_unlimited_term(text, "Радио: 18 000 ₽, срок размещения не ограничен.") == text


def test_static_placements_bring_static_price_rows(kb):
    state = Conversation()
    state.observe(kb, "Давайте веер Молл рассмотрим")
    question = "А статичные размещения есть?"
    state.observe(kb, question)
    hits = kb.retrieve(state.query(question), 8, 0)
    assert hits and hits[0].chunk.kind == "price" and "статичн" in hits[0].chunk.title.lower()
    assert all("ВЕЕР" in kb.prices[int(h.chunk.id.split("-")[1])].placement
               for h in hits if h.chunk.kind == "price" and "статичн" in h.chunk.title.lower())


# Сценарий «медиа-куб до «берём»» из живого теста 29.11 (вечер)
@pytest.mark.parametrize(("text", "ready"), [
    ("Пока не бронируйте", False), ("пока не бронируйте, я подумаю", False), ("Не бронируйте пока", False),
    ("не надо бронировать", False), ("Пока не заказываем", False),
    ("Берём!", True), ("бронируйте", True), ("давайте бронируйте", True), ("Давайте бронируйте, не тяните", True),
])
def test_negated_booking_is_not_readiness(text, ready):
    from app.core.client_intent import is_ready_to_buy
    assert is_ready_to_buy(text) is ready


@pytest.mark.parametrize("phrase", ["Вы взяли размещение медиа-куба на декабрь.", "Отлично, вы берёте медиа-куб на декабрь.",
                                    "Вы забронировали медиа-куб.", "Бронь ваша.", "Место за вами.",
                                    "Закрепили за вами медиа-куб."])
def test_bot_never_confirms_a_deal_itself(phrase):
    from app.core.assistant import drop_order_talk
    answer = "Медиа-куб в ВЕЕР Молл — 68 250 ₽ за месяц."
    assert drop_order_talk(f"{answer} {phrase}", "Медиа-куб ВЕЕР: 68 250 ₽ за месяц.") == (answer, False)
    assert drop_order_talk(phrase, "Медиа-куб ВЕЕР: 68 250 ₽ за месяц.")[1] is True


@pytest.mark.parametrize("phrase", ["Если вы берёте на 3 месяца, цена 111 000 ₽ в месяц.", "Какой экран вы берёте?"])
def test_conditional_or_question_is_not_a_deal(phrase):
    from app.core.assistant import drop_order_talk
    assert drop_order_talk(phrase, "Экран: 111 000 ₽ в месяц.") == (phrase, False)


def test_take_it_after_cube_goes_to_manager_not_confirmed_by_bot(kb):
    answer = json.dumps({"answer": "Отлично! Вы взяли размещение медиа-куба в ВЕЕР Молл на декабрь.", "confidence": 1,
                         "needs_manager": False}, ensure_ascii=False)
    history = [("Сколько стоит медиа-куб в ВЕЕР?", "Медиа-куб в ВЕЕР Молл — 68 250 ₽ за месяц (с НДС 5%, уже в цене).")]
    state = Conversation()
    for q, _ in history:
        state.observe(kb, q)
    result = asyncio.run(Assistant(kb, FakeLLM([answer]), today=lambda: date(2026, 11, 29)).answer(
        "Берём!", history, conversation=state))
    assert result.decision == "escalate" and result.reason == "order_talk"


@pytest.mark.parametrize(("question", "prior"), [
    ("Хочу разместить рекламу в ВЕЕР Молле. Какие у вас есть экраны?", []),
    ("А какие экраны есть?", [("Интересует реклама в ВЕЕР Молле", "Какой формат интересует?")]),
    ("Какие экраны есть в ВЕЕР Молле?", []),
])
def test_veer_screen_list_uses_individual_price_rows(kb, question, prior):
    model = FakeLLM(['{"answer":"Экраны стоят 111 000 ₽ в месяц.", "confidence":1, "needs_manager":false}'])
    reply = asyncio.run(Assistant(kb, model).answer(question, prior))
    assert reply.is_answer and not model.calls
    assert len(reply.sources) == 5
    for fragment in ("центральный вход", "центральный атриум", "фуд-корт", "медиа-куб", "терминалах",
                     "31 500", "37 800", "42 000", "50 400", "68 250", "81 900", "17 325", "20 790"):
        assert fragment in reply.text
    assert "111 000" not in reply.text and "129 500" not in reply.text


@pytest.mark.parametrize("question", [
    "Какие экраны есть в ВЕЕР Молле на фуд-корте?",
    "Хочу рекламу в ВЕЕР Молле до 50 000. Какие у вас есть экраны?",
    "Какие экраны есть в ВЕЕР Молле? Сколько стоит пакет на всех сразу?",
    "Какие требования к ролику для экрана ВЕЕР?",
    "Какие у вас есть экраны?",
])
def test_veer_screen_list_keeps_question_constraints(kb, question):
    reply = asyncio.run(Assistant(kb, FakeLLM([])).answer(question, allow_llm=False))
    assert reply.reason != "screen_list"
