"""Аварийный перезапуск настоящего диспетчера на SQLite, без сети и рабочих токенов."""
import asyncio
import os
import signal
import sqlite3
import subprocess
import sys
from unittest.mock import patch

from aiogram.types import Update
import pytest

from tests import test_telegram as tg


def open_bot(folder):
    with patch("app.config._load_dotenv", lambda _: None), patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "",
                                                                                    "MAX_BOT_TOKEN": ""}):
        services, dp, bot, sent = tg.env.__wrapped__(folder)
    assert not services.settings.telegram_bot_token and not services.settings.max_bot_token
    services.auto_allowed = lambda: True
    return services, dp, bot, sent


def event(text, mid, *, edit=False):
    body = tg.client_message(text)["business_message"]
    body["message_id"] = mid
    return {"edited_business_message" if edit else "business_message": body}


def dispatch(dp, bot, event_id, payload):
    update = Update.model_validate({"update_id": event_id, **payload}, context={"bot": bot})
    return dp.feed_update(bot, update)


def crash(folder, mode, stage):
    services, dp, bot, _ = open_bot(folder)
    tg.connect(dp, bot)
    services.db.set_mode(mode, connection_id=tg.CONN)
    if stage == "sending":
        async def interrupted_send(*args, **kwargs):
            assert kwargs.get("business_connection_id") == tg.CONN
            (folder / "client-send").write_text("one")
            os.kill(os.getpid(), signal.SIGKILL)

        bot.send_message = interrupted_send
        tg.feed(dp, bot, event("Какие требования к макету?", 11))
        raise AssertionError("до отправки ответа не дошли")

    asyncio.run(services.update_settings({"merge_seconds": "30"}))

    async def incoming():
        await dispatch(dp, bot, 1, event("Сколько стоит", 11))
        await dispatch(dp, bot, 2, event("эран в атриуме?", 12))
        await dispatch(dp, bot, 3, event("это лишнее", 13))
        await dispatch(dp, bot, 4, event("экран в атриуме?", 12, edit=True))
        await dispatch(dp, bot, 5, {"deleted_business_messages": {
            "business_connection_id": tg.CONN, "message_ids": [13], "chat": {"id": tg.CLIENT, "type": "private"}}})
        await dispatch(dp, bot, 2, event("эран в атриуме?", 12))
        os.kill(os.getpid(), signal.SIGKILL)

    asyncio.run(incoming())


def kill_bot(folder, mode, stage="typing"):
    child = subprocess.run([sys.executable, "-c",
                            "from pathlib import Path; from tests.test_telegram_restart import crash; "
                            "import sys; crash(Path(sys.argv[1]), *sys.argv[2:])", str(folder), mode, stage],
                           timeout=20, capture_output=True)
    assert child.returncode == -signal.SIGKILL, child.stderr.decode()


async def startup(dp, bot, services):
    await dp.emit_startup(bot=bot, services=services)
    await asyncio.gather(*dp["buffer"].tasks)


@pytest.mark.parametrize("mode", ["draft", "auto"])
def test_kill_while_typing_restores_one_corrected_question(tmp_path, mode):
    kill_bot(tmp_path, mode)
    services, dp, bot, sent = open_bot(tmp_path)

    async def restart():
        await startup(dp, bot, services)
        await dispatch(dp, bot, 2, event("эран в атриуме?", 12))
        await dispatch(dp, bot, 3, event("это лишнее", 13))
        await startup(dp, bot, services)

    asyncio.run(restart())
    row, = services.db.recent_dialogs(10)
    assert row["question"] == "Сколько стоит\nэкран в атриуме?"
    assert [item["chat_id"] for item in sent.sent] == [tg.CLIENT if mode == "auto" else tg.OWNER]


def test_kill_during_send_leaves_one_question_for_manual_review(tmp_path):
    kill_bot(tmp_path, "auto", "sending")
    assert (tmp_path / "client-send").read_text() == "one"
    services, dp, bot, sent = open_bot(tmp_path)
    asyncio.run(startup(dp, bot, services))
    tg.feed(dp, bot, event("Какие требования к макету?", 11))
    row, = services.db.recent_dialogs(10)
    assert row["status"] == "escalated" and row["reason"] == "telegram_delivery_unknown"
    assert not sent.sent


@pytest.mark.parametrize("change", ["observe", "off", "erase", "draft_to_auto", "stale"])
def test_recovery_respects_current_access_and_original_mode(tmp_path, change):
    kill_bot(tmp_path, "draft" if change == "draft_to_auto" else "auto")
    services, dp, bot, sent = open_bot(tmp_path)
    if change == "erase":
        services.privacy.erase(tg.CLIENT, services.watch_log)
    elif change == "stale":
        with services.db.conn:
            services.db.conn.execute("UPDATE telegram_inbox SET sent_at=sent_at-86400")
    else:
        services.db.set_mode("auto" if change == "draft_to_auto" else change, connection_id=tg.CONN)
    asyncio.run(startup(dp, bot, services))
    assert not [m for m in sent.sent if m.get("business_connection_id")]
    assert len(sent.sent) == (1 if change in ("draft_to_auto", "stale") else 0)


def test_polling_acknowledges_only_after_sqlite_commit(tmp_path, monkeypatch):
    from aiogram.methods import GetMe, GetUpdates
    from aiogram.types import User
    from app.__main__ import run_bot

    services, dp, bot, _ = open_bot(tmp_path)
    tg.connect(dp, bot)
    asyncio.run(services.update_settings({"merge_seconds": "30"}))
    inbox = services.db.telegram_inbox
    put = inbox.put
    attempts = 0

    def locked_once(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        return put(*args)

    monkeypatch.setattr(inbox, "put", locked_once)

    async def scenario():
        ack = asyncio.get_running_loop().create_future()

        async def api(bot, method, timeout=None):
            if isinstance(method, GetMe):
                return User(id=42, is_bot=True, first_name="Test", username="test", can_connect_to_business=True)
            if isinstance(method, GetUpdates):
                if method.offset is None:
                    return [Update.model_validate({"update_id": 900, **event("Тестовая заявка", 51)}, context={"bot": bot})]
                if not ack.done():
                    rows = inbox.pending((tg.CONN, tg.CLIENT))
                    ack.set_result((method.offset, [r["text"] for r in rows]))
                await asyncio.Event().wait()
            return True

        bot.session.make_request = api
        task = asyncio.create_task(run_bot(bot, dp, services))
        try:
            assert await asyncio.wait_for(ack, timeout=8) == (901, ["Тестовая заявка"])
            assert attempts == 2
        finally:
            await dp.stop_polling()
            await task

    asyncio.run(scenario())


@pytest.mark.parametrize(("error", "failures", "attempts"), [
    ("no such column", 10, 1), ("database is locked", 3, 4), ("database is busy", 50, 31),
])
def test_storage_retry_keeps_polling_and_pending_question(tmp_path, monkeypatch, error, failures, attempts):
    from app.channels import telegram_business as channel
    services, dp, bot, _ = open_bot(tmp_path)
    tg.connect(dp, bot)
    inbox = services.db.telegram_inbox
    write = inbox.put
    calls = 0

    def sometimes_locked(*args):
        nonlocal calls
        calls += 1
        if calls <= failures:
            raise sqlite3.OperationalError(error)
        return write(*args)

    async def immediate(delay):
        assert delay == 2

    monkeypatch.setattr(inbox, "put", sometimes_locked)
    monkeypatch.setattr(channel.asyncio, "sleep", immediate)
    if failures >= attempts:
        with pytest.raises(sqlite3.OperationalError, match=error):
            tg.feed(dp, bot, event("Первый вопрос", 11))
        assert any(error in msg for _, msg in services.events)
    else:
        tg.feed(dp, bot, event("Первый вопрос", 11))
        assert len(services.db.recent_dialogs(10)) == 1
    assert calls == attempts
    monkeypatch.setattr(inbox, "put", write)
    tg.feed(dp, bot, event("Второй вопрос", 12))
    assert services.db.recent_dialogs(1)[0]["question"] == "Второй вопрос"


def test_saved_question_survives_permanent_flush_error(tmp_path, monkeypatch):
    services, dp, bot, sent = open_bot(tmp_path)
    tg.connect(dp, bot)
    inbox = services.db.telegram_inbox
    with monkeypatch.context() as patcher:
        def broken(*args):
            raise sqlite3.OperationalError("no such column")
        patcher.setattr(inbox, "reconcile_delivery", broken)
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            tg.feed(dp, bot, event("Какие требования к макету?", 12))
    assert [row["mid"] for row in inbox.pending((tg.CONN, tg.CLIENT))] == [12]
    asyncio.run(startup(dp, bot, services))
    assert not inbox.pending((tg.CONN, tg.CLIENT)) and len(services.db.recent_dialogs(3)) == 1
