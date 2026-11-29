"""Заглушка без сети: отвечает первым фрагментом из контекста.

Нужна для тестов, разработки без ключей и демонстрации конвейера.
"""
from __future__ import annotations

import json

from .base import LLMProvider

class MockProvider(LLMProvider):
    name = "mock"

    async def complete(self, system: str, messages: list[dict]) -> str:
        try:
            sources = json.loads(messages[0]["content"])["sources"]
        except (ValueError, KeyError, IndexError, TypeError):
            sources = []
        if not sources:
            return json.dumps({"answer": "", "confidence": 0.1, "needs_manager": True}, ensure_ascii=False)
        text = sources[0].strip()
        if "Ответ:" in text:
            text = text.split("Ответ:", 1)[1].strip()
        elif text.startswith("Прайс:"):
            text = text[len("Прайс:"):].strip()
        return json.dumps({"answer": text, "confidence": 0.85, "needs_manager": False}, ensure_ascii=False)
