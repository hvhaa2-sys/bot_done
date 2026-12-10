import sqlite3,os,asyncio
from datetime import datetime
from types import SimpleNamespace
from app.registry_reader import RegistryReader
from app.channels.max_bot import HELP
from app.placements_query import BOTH_PROMPT, calendar_reply, manager_booking_url
with sqlite3.connect('file:/app/data/app.db?mode=ro',uri=True) as db:
    assert db.execute('pragma integrity_check').fetchone()==('ok',)
    assert not db.execute('pragma foreign_key_check').fetchall()
    for name in ('telegram_inbox','telegram_disable_queue','telegram_remove_queue'):
        assert db.execute("select 1 from sqlite_schema where name=?",(name,)).fetchone()
    assert db.execute("select count(*) from connections where approved=1 and enabled=1 and id not like 'max:%' and mode='auto'").fetchone()[0]==0
reader=RegistryReader(os.environ['PLACEMENT_REGISTRY_SOCKET'])
n=len(reader.places())
assert n>0 and '/test' in HELP
s=SimpleNamespace(calendar_reader=reader,local_now=lambda:datetime(2026,11,29,12))
link=asyncio.run(manager_booking_url(s,'Можно флаги №8 в ВЕЕР на 17–19 декабря?'))
assert link.startswith('https://pilot-calendar.177.122.64.187.sslip.io/placements?view=client')
bot=SimpleNamespace(kb=SimpleNamespace(matched_stop_topic=lambda q:None),holding_message='Уточню')
ask=calendar_reply(reader,'а свободно ли место?',[],datetime(2026,11,29,12),bot)
assert ask.reason=='calendar_place' and ask.text.startswith(BOTH_PROMPT)
fanfan=SimpleNamespace(venue='ТРЦ «Фан-Фан», Екатеринбург',format='экран',place='',multiple_venues=False)
dates=calendar_reply(reader,'а свободно ли место?',[],datetime(2026,11,29,12),bot,fanfan)
assert dates.reason=='calendar_period' and 'Фан-Фан' in dates.text
print('Очередь и режимы на месте, мест в реестре:',n,'— бот спрашивает место и даты, Фан-Фан берёт из разговора')
