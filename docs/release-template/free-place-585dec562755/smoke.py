"""Репетиция на копии данных без сети: прежние сценарии /test и новые ответы этого выпуска."""
import asyncio
from datetime import datetime
from pathlib import Path
from app.config import Settings
from app.services import Services
from app.placements import Placements
from app.placements_query import BOTH_PROMPT
from app.core.assistant import OFF_TOPIC_MESSAGE, parse_model_output
from app.channels.max_bot import MaxBot

settings = Settings.load()
assert not settings.telegram_bot_token and not settings.max_bot_token and settings.llm_provider == "mock"
s = Services(settings)
when = datetime(2026,11,29,12)
s.local_now = lambda: when
reg = Placements(Path("/tmp/copy.db"))
code = "ВМ-ФЛ08-А"
reg.add(code, "ВЕЕР Молл · Флаги, место №8 · "+code, "ВЕЕР Молл")
s.calendar_reader = reg
conn_id = "max:9100000001"
assert not s.db.get_connection(conn_id)
s.db.upsert_connection(conn_id,9100000001,9100000002,True,True,"observe")
s.db.approve_connection(conn_id)
b = MaxBot(None,s)
sent = []
async def record(dest,text,*args,**kwargs):
    assert dest == 9100000002
    sent.append(text)
    return True
b.send = record
async def say(text):
    await b.on_message(dict(sender={"user_id":9100000001}, recipient={"chat_type":"dialog","chat_id":9100000002},body={"text":text}))
    return sent[-1]
async def run():
    q = "Можно флаги №8 в ВЕЕР на 17–19 декабря?"
    before = s.db.count_dialogs()
    assert "Тестовый чат" in await say("/test")
    assert "менеджеру" in await say(q)
    reg.verify(code,"2026-12-17","2026-12-21","Тест",when.date())
    assert "место свободно" in await say(q)
    i=reg.save(code,"2026-12-17","2026-12-19","hold","Копия","Тест",today=when.date())
    assert "уже занят" in await say(q)
    assert "20.12.2026" in await say("А на 20-е?")
    reg.save(code,"2026-12-17","2026-12-19","cancelled","Копия","Тест",i,1,today=when.date())
    assert "место свободно" in await say(q)
    assert "Тестовый чат" in await say("/test")  # новый разговор: без места и дат в истории
    assert BOTH_PROMPT in await say("а свободно ли место?")
    assert "место свободно" in await say(code + " на 17–19 декабря")
    assert OFF_TOPIC_MESSAGE in await say("напиши кальякулятор на питне")
    skip = await say("Дадите скидку?")
    assert "тема для менеджера" in skip and s.assistant.holding_message in skip
    assert "Тест завершён" in await say("/exit")
    assert before == s.db.count_dialogs() and s.db.get_connection(conn_id).mode=="observe"
    raw = '{"answer": "Экран — 20 000 рублей.\nРолик до 15 секунд.", "confidence": 1, "needs_manager": false}'
    assert parse_model_output(raw, for_delivery=True)[2] is False
    print("MAX /test: прежние 4 состояния, вопрос места и дат, отказ не по теме, причины, разбор ответа — ок")
asyncio.run(run())
