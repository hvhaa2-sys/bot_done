import asyncio
import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.config import ROOT
from app.core.client_intent import is_ready_to_buy
from app.core.conversation import Conversation
from app.core.knowledge import KnowledgeBase
from app.core.real_flow import BusinessAssistant
from app.placements import Placements
from app.placements_query import calendar_reply


class Model:
    def __init__(self, answer):
        self.raw = json.dumps(dict(answer=answer, confidence=1, needs_manager=False), ensure_ascii=False)

    async def complete(self, system, messages):
        return self.raw


@pytest.fixture(scope="module")
def kb():
    return KnowledgeBase.load(ROOT / "data/kb")


def test_end_date_with_inclusive_stays_in_calendar(tmp_path, kb):
    registry = Placements(tmp_path / "registry.db")
    registry.add("ВМ-V3-А", "Медиа-куб", "ВЕЕР Молл", "screen")
    now = datetime(2026, 11, 29)
    assistant = SimpleNamespace(kb=kb, holding_message="Уточню")
    q = "Свободен ли ВМ-V3-А с 30 ноября?"
    prompt = calendar_reply(registry, q, [], now, assistant)
    follow = calendar_reply(registry, "До 29 декабря включительно.", [(q, prompt.text)], now, assistant)
    assert follow and follow.reason == "calendar_unverified"
    lead = calendar_reply(registry, "Берём!", [], now, assistant)
    assert lead.reason == "lead" and "менеджер" in lead.text.lower()
    assert not registry.entries("ВМ-V3-А")


def test_acceptance_without_verified_offer_never_confirms(kb):
    model = Model("Отлично! Вы взяли размещение на медиа-кубе за 81 900 ₽.")
    assistant = BusinessAssistant(kb, model)
    state = Conversation()
    state.observe(kb, "Интересует медиа-куб в ВЕЕР Молле")
    reply = asyncio.run(assistant.answer("Берём!", conversation=state))
    assert not reply.is_answer and reply.reason == "order_talk"
    assert "вы взяли" not in reply.text.lower()


@pytest.mark.parametrize("q,buy", [("Пока не бронируйте, я уточню у коллег.", False),
    ("Не надо ничего бронировать.", False), ("Пока не берём, дорого.", False), ("Берём!", True)])
def test_manager_purchase_signal(q, buy):
    assert is_ready_to_buy(q) is buy


@pytest.mark.parametrize("limit,food", [(50000, False), (50400, True)])
def test_december_screen_shortlist_uses_actual_ceiling(kb, limit, food):
    model = Model("Рекомендую фуд-корт за 50 400 ₽ или экран у входа за 37 800 ₽. Эти варианты подходят по стоимости.")
    q = (f"У меня кофейня, ищу рекламу в ВЕЕР Молле на декабрь. Бюджет до {limit} рублей в месяц. "
         "Подойдёт медиа-куб? Если дорого, предложите экран дешевле.")
    reply = asyncio.run(BusinessAssistant(kb, model, today=lambda: date(2026, 11, 29)).answer(q, conversation=Conversation()))
    assert reply.is_answer and "37 800" in reply.text
    assert ("50 400" in reply.text) is food

def test_recommendation_after_list_still_checks_each_price(kb):
    from app.core.answer_grounding import budget_issues

    text = "У входа — 37 800 ₽. На фуд-корте — 50 400 ₽. Эти варианты подходят по стоимости."
    assert budget_issues(kb, text, [], total=50000, placement=None, preparation=None) == "общий бюджет"
    assert not budget_issues(kb, text, [], total=50400, placement=None, preparation=None)
