from datetime import datetime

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
