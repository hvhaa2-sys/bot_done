"""Проверка кода выпуска на копии базы с заглушкой модели."""
import asyncio

from app.config import Settings
from app.services import Services

settings = Settings.load()
assert settings.llm_provider == "mock"
assert not settings.telegram_bot_token and not settings.max_bot_token
services = Services(settings)
try:
    assert services.db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    reply = asyncio.run(services.answer("Вы бот?"))
    assert reply.is_answer and reply.reason == "identity"
finally:
    services.db.conn.close()
