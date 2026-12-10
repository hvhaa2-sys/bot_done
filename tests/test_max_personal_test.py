import asyncio
import json
from datetime import datetime

import httpx

from app.channels.max_api import keyboard
from app.placements import Placements
from tests import test_max as mx
from tests import test_telegram as tg


CODE = "ВМ-ФЛ08-А"
QUESTION = "Можно флаги №8 в ВЕЕР на 17–19 декабря?"


def calendar(services, tmp_path, monkeypatch):
    reg = Placements(tmp_path / "calendar.db")
    reg.add(CODE, "ВЕЕР Молл · Флаги, место №8 · " + CODE, "ВЕЕР Молл")
    now = datetime(2026, 11, 29, 12)
    monkeypatch.setattr(services, "local_now", lambda: now)
    monkeypatch.setattr(services, "auto_allowed", lambda: True)
    monkeypatch.setenv("PLACEMENT_REGISTRY_URL", "https://calendar.example/placements")
    services.calendar_reader = reg
    reg.verify(CODE, "2026-12-17", "2026-12-21", "Катя", now.date())
    return reg, now.date()


def test_personal_chat_reads_live_calendar_without_customer_or_sales_writes(tmp_path, monkeypatch):
    services, bot, api = mx.env.__wrapped__(tmp_path)
    mx.connect(bot)
    reg, today = calendar(services, tmp_path, monkeypatch)
    def say(text, link=None):
        mx.feed(bot, mx.message(text, mx.MANAGER, mx.MANAGER_CHAT, link=link))
        return mx.to(api, mx.MANAGER_CHAT)[-1]["text"]
    say("/mode observe")
    api.sent.clear()
    assert "Тестовый чат" in say("/test")
    assert "место свободно" in say(QUESTION)
    identity = reg.save(CODE, "2026-12-17", "2026-12-19", "hold", "Проверка", "Катя", today=today)
    assert "уже занят" in say(QUESTION)
    assert "место свободно" in say("А на 20-е?")
    assert "Тест" in say("Забронируйте " + CODE + " на 20 декабря")
    assert "Тест" in say("Дадите скидку?", link={"type":"reply", "message":{"text":"Вопрос #1."}})
    assert not any(m["chat_id"] != mx.MANAGER_CHAT for m in api.sent)
    assert services.db.recent_dialogs(20) == [] and len(reg.entries(CODE)) == 1
    assert services.db.get_connection(mx.CONN).mode == "observe"
    reg.save(CODE, "2026-12-17", "2026-12-19", "cancelled", "Проверка", "Катя", identity, 1, today=today)
    bot = mx.MaxBot(api, services, mx.BOT)
    assert "место свободно" in say(QUESTION)
    assert "Тест завершён" in say("/exit")
    assert "Команды менеджера" in say("Дадите скидку?")
    mx.feed(bot, mx.message("/manager", 404, 4040))
    mx.feed(bot, mx.message("/test", 404, 4040))
    assert "ждёт" in mx.to(api, 4040)[-1]["text"]


def test_flash_routes_only_selected_max_connection(tmp_path, monkeypatch):
    question = "Какие требования к макету?"
    requests = []
    default_calls = []
    monkeypatch.setenv("MAX_DEEPSEEK_CONNECTION_ID", mx.CONN)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    services, bot, api = mx.env.__wrapped__(tmp_path)
    complete_default = services.llm.complete

    async def default_model(system, messages):
        default_calls.append(messages)
        return await complete_default(system, messages)

    def flash_model(request):
        requests.append(request)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps({
                "answer": "Макет нужен в PDF.", "confidence": 1, "needs_manager": False,
            })}}],
            "usage": {"total_tokens": 23},
        })

    monkeypatch.setattr(services.llm, "complete", default_model)
    headers = dict(services.max_llm.client.headers)
    asyncio.run(services.max_llm.close())
    services.max_llm.client = httpx.AsyncClient(headers=headers, transport=httpx.MockTransport(flash_model))
    try:
        mx.connect(bot)
        mx.feed(bot, mx.message(question))
        assert len(requests) == 1 and not default_calls
        assert "Макет нужен в PDF." in mx.to(api, mx.MANAGER_CHAT)[-1]["text"]
        assert not mx.to(api, mx.CLIENT_CHAT)
        mx.feed(bot, mx.message("/test", mx.MANAGER, mx.MANAGER_CHAT))
        mx.feed(bot, mx.message(question, mx.MANAGER, mx.MANAGER_CHAT))
        assert len(requests) == 2 and not default_calls
        assert mx.to(api, mx.MANAGER_CHAT)[-1]["text"].startswith("Тест · ")
        asyncio.run(services.answer(question))
        asyncio.run(services.answer(question, connection_id="max:999"))
        asyncio.run(services.answer(question, connection_id="telegram-999"))
        assert len(requests) == 2 and len(default_calls) == 3
        asyncio.run(services.answer(question, connection_id=mx.CONN, draft=True))  # проверка черновика базы в админке
        assert len(requests) == 2 and len(default_calls) == 4
        assert str(requests[0].url) == "https://api.deepseek.com/chat/completions"
        assert requests[0].headers["authorization"] == "Bearer test-key"
        body = json.loads(requests[0].content)
        assert body["model"] == "deepseek-flash" and body["thinking"] == {"type": "disabled"}
    finally:
        asyncio.run(services.close_models())


def test_flash_failure_falls_back_to_main_model_in_drafts(tmp_path, monkeypatch):
    """Кончились деньги на DeepSeek: черновик готовит основная модель, клиенту по-прежнему ничего не уходит."""
    monkeypatch.setenv("MAX_DEEPSEEK_CONNECTION_ID", mx.CONN)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    services, bot, api = mx.env.__wrapped__(tmp_path)
    requests, default_calls = [], []

    async def default_model(system, messages):
        default_calls.append(messages)
        return json.dumps({"answer": "Макет нужен в PDF.", "confidence": 1, "needs_manager": False})

    def no_money(request):
        requests.append(request)
        return httpx.Response(402, json={"error": {"message": "Insufficient Balance"}})

    monkeypatch.setattr(services.llm, "complete", default_model)
    asyncio.run(services.max_llm.close())
    services.max_llm.client = httpx.AsyncClient(transport=httpx.MockTransport(no_money))
    try:
        mx.connect(bot)
        mx.feed(bot, mx.message("Какие требования к макету?"))
        mx.feed(bot, mx.message("А к ролику какие требования?"))
        assert len(requests) == 2 and len(default_calls) == 2
        card = mx.to(api, mx.MANAGER_CHAT)[-1]["text"]
        assert "Черновик ответа" in card and "PDF" in card
        assert not mx.to(api, mx.CLIENT_CHAT)
        alerts = [text for _, text in services.events if "DeepSeek" in text]
        assert len(alerts) == 1 and "закончились деньги" in alerts[0]
    finally:
        asyncio.run(services.close_models())


def test_both_channels_provide_booking_button_only_to_manager(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    services, bot, api = mx.env.__wrapped__(tmp_path)
    mx.connect(bot)
    calendar(services, tmp_path, monkeypatch)
    mx.feed(bot, mx.message("/mode auto", mx.MANAGER, mx.MANAGER_CHAT))
    def check_url(url):
        assert parse_qs(urlsplit(url).query) == dict(view=["client"], code=[CODE], start=["2026-12-17"], end=["2026-12-19"])
    mx.feed(bot, mx.message(QUESTION))
    row = keyboard(mx.to(api, mx.MANAGER_CHAT)[-1]["buttons"])["payload"]["buttons"][-1][0]
    assert row["type"] == "link"
    check_url(row["url"])
    assert "место свободно" in mx.to(api, mx.CLIENT_CHAT)[-1]["text"]
    assert "https://" not in repr(mx.to(api, mx.CLIENT_CHAT))
    folder = tmp_path / "telegram"
    folder.mkdir()
    svc, dp, telegram, rec = tg.env.__wrapped__(folder)
    tg.connect(dp, telegram)
    calendar(svc, folder, monkeypatch)
    svc.db.set_mode("auto", connection_id=tg.CONN)
    tg.feed(dp, telegram, tg.client_message(QUESTION))
    card = [m for m in rec.sent if m["chat_id"] == tg.OWNER][-1]
    check_url(card["reply_markup"].inline_keyboard[-1][0].url)
    clients = [m for m in rec.sent if m.get("business_connection_id")]
    assert "место свободно" in clients[-1]["text"] and "https://" not in repr(clients)



def test_personal_test_asks_place_and_dates_and_says_what_client_sees(tmp_path, monkeypatch):
    import json

    services, bot, api = mx.env.__wrapped__(tmp_path)
    mx.connect(bot)
    calendar(services, tmp_path, monkeypatch)

    def say(text):
        mx.feed(bot, mx.message(text, mx.MANAGER, mx.MANAGER_CHAT))
        return mx.to(api, mx.MANAGER_CHAT)[-1]["text"]

    say("/test")
    assert "Какое рекламное место и на какие даты проверить?" in say("а свободно ли место?")
    assert "место свободно" in say(CODE + " на 17–19 декабря")
    holding = say("Дадите скидку?")
    assert "тема для менеджера" in holding and services.assistant.holding_message in holding

    async def unsure(system, messages):
        return json.dumps({"answer": "Ролик готовит рекламодатель.", "confidence": 1, "needs_manager": True},
                          ensure_ascii=False)

    monkeypatch.setattr(services.assistant.llm, "complete", unsure)
    draft = say("Кто готовит ролик для экрана?")
    assert "черновик в карточке менеджера" in draft and "Клиент этот текст не увидит" in draft
    assert not any(m["chat_id"] != mx.MANAGER_CHAT for m in api.sent)


def test_real_cards_and_timeout_in_personal_test(tmp_path, monkeypatch):
    import time
    services, bot, api = mx.env.__wrapped__(tmp_path)
    mx.connect(bot)
    mx.feed(bot, mx.message("/test", mx.MANAGER, mx.MANAGER_CHAT))
    mx.feed(bot, mx.message("Какие требования к макету?"))
    card = mx.to(api, mx.MANAGER_CHAT)[-1]["text"]
    assert card.count("Вы в тесте. Ответьте на карточку") == 1
    mx.feed(bot, mx.reply_to(card, "Макет нужен в PDF."))
    assert mx.to(api, mx.CLIENT_CHAT)[-1]["text"] == "Макет нужен в PDF."
    mx.feed(bot, mx.message("Какие требования к макету?"))
    row = services.db.recent_dialogs(1)[0]
    mx.feed(bot, mx.callback(f"send:{row['id']}", mx.to(api, mx.MANAGER_CHAT)[-1]["text"]))
    assert mx.to(api, mx.CLIENT_CHAT)[-1]["text"] == row["answer"]
    later = time.time() + 31 * 60
    monkeypatch.setattr(time, "time", lambda: later)
    mx.feed(bot, mx.message("Здравствуйте", mx.MANAGER, mx.MANAGER_CHAT))
    assert "Команды менеджера" in mx.to(api, mx.MANAGER_CHAT)[-1]["text"]
    assert "max-test:" + mx.CONN not in services.db.get_settings()
