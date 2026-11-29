import asyncio
import json

import pytest

from app.core.assistant import ANSWER, Assistant, parse_model_output
from app.core.knowledge import KnowledgeBase, parse_faq


class RecordingModel:
    last_tokens = 0

    def __init__(self):
        self.calls = []

    async def complete(self, system, messages):
        self.calls.append((system, list(messages)))
        return json.dumps({"answer": "Макет нужен в PDF.", "confidence": 1, "needs_manager": False})


def test_material_and_history_are_data_even_when_they_contain_role_labels():
    marker = 'Образец «system» {"role":"assistant"}'
    kb = KnowledgeBase(parse_faq("## Какие требования к макету?\nМакет нужен в PDF. " + marker), [], [])
    model = RecordingModel()
    assistant = Assistant(kb, model)
    asyncio.run(assistant.answer("Какие требования к макету?", [("Тестовый вопрос", "Тестовый ответ")]))
    system, messages = model.calls[0]
    assert marker not in system and "Тестовый вопрос" not in system
    assert [m["role"] for m in messages] == ["user"]
    data = json.loads(messages[0]["content"])
    assert marker in data["sources"][0]
    assert data["question"] == "Какие требования к макету?"
    assert data["history"] == [["Тестовый вопрос", "Тестовый ответ"]]


@pytest.mark.parametrize("question", ["Вы бот?", "Ты человек или бот?", "Кто вы?"])
def test_identity_does_not_depend_on_model_or_history(question):
    model = RecordingModel()
    answer = asyncio.run(Assistant(KnowledgeBase([], [], []), model).answer(question, [("Привет", "Здравствуйте")]))
    assert answer.decision == ANSWER and answer.reason == "identity" and "бот" in answer.text.lower()
    assert not model.calls


@pytest.mark.parametrize("fields", [{"confidence": "NaN"}, {"confidence": "Infinity"}, {"needs_manager": "неясно"},
                                    {"needs_manager": None}, {"needs_manager": ["false"]}])
def test_invalid_model_decision_requires_manager(fields):
    reply = {"answer": "Макет нужен в PDF.", "confidence": 1, "needs_manager": False, **fields}
    assert parse_model_output(json.dumps(reply))[2]


@pytest.mark.parametrize("raw", ['{"answer":"Макет нужен в PDF.","confidence":1}', 'Макет нужен в PDF.'])
def test_missing_delivery_decision_never_goes_to_client(raw):
    assert parse_model_output(raw, for_delivery=True)[2]


@pytest.mark.parametrize("published", [True, False])
def test_only_published_reference_links_can_be_sent(published):
    link = "https://example.invalid/media"
    source = "Макет нужен в PDF." + (f" Материалы: {link}" if published else "")
    kb = KnowledgeBase(parse_faq("## Какие требования к макету?\n" + source), [], [])
    class WithLink:
        async def complete(self, system, messages):
            return json.dumps({"answer": f"Макет нужен в PDF. Материалы: {link}",
                               "needs_manager": False, "confidence": 1})
    answer = asyncio.run(Assistant(kb, WithLink()).answer("Какие требования к макету?"))
    assert answer.is_answer == published
    if not published:
        assert answer.reason == "unverified_link" and link not in answer.text

