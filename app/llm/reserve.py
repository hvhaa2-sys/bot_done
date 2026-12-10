"""Модель с запасной: отдельное подключение отвечает своей моделью, а при её сбое — основной.

Так Flash у одного подключения MAX не оставляет менеджера без черновиков, когда у DeepSeek
кончились деньги, ключ отозван или API недоступен: тот же запрос уходит в основную модель.
"""
from __future__ import annotations

import logging
from collections.abc import Callable

import httpx

from .base import LLMProvider

log = logging.getLogger(__name__)

_STATUS_TEXT = {401: "ключ не принят", 402: "на счёте закончились деньги", 429: "превышен лимит запросов"}


def failure_text(exc: Exception) -> str:
    """Причина сбоя для журнала событий — без текста ответа API."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return _STATUS_TEXT.get(code, f"ошибка API {code}")
    return type(exc).__name__


class ReserveProvider(LLMProvider):
    """Сначала primary; сбой сети, ключа, баланса или API — тот же запрос в reserve().
    reserve — функция: основную модель пересоздают при смене настроек в админке."""

    def __init__(self, primary: LLMProvider, reserve: Callable[[], LLMProvider],
                 on_failure: Callable[[Exception], None] | None = None):
        self.primary, self.reserve, self.on_failure = primary, reserve, on_failure
        self.name = primary.name

    async def complete(self, system: str, messages: list[dict]) -> str:
        try:
            text = await self.primary.complete(system, messages)
        except Exception as exc:  # noqa: BLE001 — любой сбой основной модели: отвечает запасная
            log.warning("Модель %s не ответила (%s), отвечает запасная", self.primary.name, failure_text(exc))
            if self.on_failure is not None:
                self.on_failure(exc)
            reserve = self.reserve()
            text = await reserve.complete(system, messages)
            self.last_tokens = getattr(reserve, "last_tokens", 0)
            return text
        self.last_tokens = getattr(self.primary, "last_tokens", 0)
        return text
