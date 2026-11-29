import asyncio
import hashlib
import sqlite3
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

import pytest

from app.channels.flow import process_client_message
from app.placements import Placements, SCHEMA
from tests.admin_client import AdminClient
from tests.test_admin import make_client


@pytest.fixture
def setup(tmp_path, monkeypatch):
    admin, services = make_client(tmp_path)
    monkeypatch.setattr(services, "local_now", lambda: datetime(2026, 11, 25, 12))
    assert admin.post("/placements/seed").status_code == 200
    return admin, services


def login_editor(admin, name):
    issued = admin.post("/placements/issue", data={"name": name})
    code = re.search(r"<code>([A-Za-z0-9_-]+)</code>", issued.text)[1]
    client = AdminClient(admin.app)
    assert client.post("/placements/login", data={"key": code}).status_code == 200
    return client


DATES = {"code": "ДП-Ф2", "start": "2026-12-01", "end": "2026-12-31"}
BOOK = {**DATES, "start": "2026-12-10", "end": "2026-12-15", "kind": "hold", "reference": "Учебная кампания"}
QUERY = "Свободен ли баннер № 2 на фуд-корте в ДЕПО с 1 по 7 декабря?"


def test_five_editors_share_calendar_and_bot_sees_changes(setup):
    admin, services = setup
    editors = [login_editor(admin, f"Менеджер {i}") for i in range(1, 6)]
    assert asyncio.run(services.answer(QUERY)).decision == "escalate"
    assert editors[0].post("/placements/save", data={**BOOK, "transfer":"1"}).status_code == 200
    assert editors[1].post("/placements/verify", data=DATES).status_code == 200
    for client in editors:
        assert "Учебная кампания" in client.get("/placements", params={"code": "ДП-Ф2", "month": "2026-12"}).text
    assert "место свободно" in asyncio.run(services.answer(QUERY)).text
    assert "уже занят" in asyncio.run(services.answer("Свободно ДП-Ф2 с 15 по 19 декабря?")).text
    assert "Учебная кампания" not in asyncio.run(services.answer("Занят ДП-Ф2 с 10 по 14 декабря?")).text
    overlap = editors[2].post("/placements/save", data={**BOOK, "start": BOOK["end"]})
    assert overlap.status_code == 409 and "уже занята" in overlap.text
    row, = services.placements.entries("ДП-Ф2")
    update = {**BOOK, "entry_id": row["id"], "revision": 1, "kind": "booked"}
    assert editors[3].post("/placements/save", data=update).status_code == 200
    assert editors[4].post("/placements/save", data={**update, "kind": "cancelled"}).status_code == 409
    assert editors[4].post("/placements/save", data={**update, "kind": "cancelled", "revision": 2}).status_code == 200
    assert "место свободно" in asyncio.run(services.answer("Занят ДП-Ф2 с 10 по 14 декабря?")).text
    assert "Менеджер 5" in editors[0].get("/placements", params={"code": "ДП-Ф2", "month": "2026-12"}).text


def test_limit_manager_access_and_rotate(setup):
    admin, _ = setup
    anon = AdminClient(admin.app)
    assert anon.get("/placements").status_code == 401
    assert anon.post("/placements/save", data=BOOK).status_code == 401
    client = login_editor(admin, "Тест")
    assert client.get("/kb").status_code == 401
    for action in ("issue", "seed", "add"):
        assert client.post("/placements/" + action).status_code == 401
    assert client.post("/placements/save", data=BOOK, headers={"Origin": "https://other.example"}).status_code == 403
    login_editor(admin, "Тест")
    assert client.get("/placements").status_code == 401
    assert client.post("/placements/verify", data=DATES).status_code == 401


def test_range_and_freshness(setup):
    _, services = setup
    cal = services.placements
    cal.verify("ДП-Ф2", DATES["start"], DATES["end"], "Тест", date(2026, 11, 25))
    for q in ("Свободно ДП-Ф2 с 28 ноября по 2 декабря?", "Свободно ДП-Ф2 с 12 по 9 декабря?",
              "Свободно ДП-Ф2 с 11 по 59 декабря?", "Свободно ли ДП-Ф2 с 1 по 7 декабря и дадите скидку?",
              "Забронируйте ДП-Ф2 с 1 по 7 декабря", "Свободно ДП-Ф2 и ДП-Ф3 с 1 по 7 декабря?"):
        assert asyncio.run(services.answer(q)).reason != "placement_calendar"
    assert cal.availability("ДП-Ф2", date(2026, 12, 2), date(2026, 12, 9), date(2026, 12, 2)) == "unknown"
    q = "Свободен ли ДП-Ф2?"
    prompt = asyncio.run(services.answer(q))
    assert prompt.reason == "calendar_period"
    assert "место свободно" in asyncio.run(services.answer("01.12.2026 — 07.12.2026", [(q, prompt.text)])).text
    assert asyncio.run(services.answer("с 10 по 15 января 2027", [(q, prompt.text)])).decision == "escalate"


def test_concurrent_requests_and_restart(setup):
    _, services = setup
    cal = services.placements

    cal.verify("ДП-Ф1", "2026-12-10", "2026-12-11", "Тест", TODAY)

    def put(i):
        try:
            cal.save("ДП-Ф1", "2026-12-10", "2026-12-11", "booked", "Тест", str(i), today=TODAY)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(5) as pool:
        assert sum(pool.map(put, range(5))) == 1
    assert len(Placements(services.settings.db_path).entries("ДП-Ф1")) == 1


@pytest.mark.parametrize("cid", ["tg-pilot", "max:pilot"])
def test_channel_flow_modes_and_followup(setup, monkeypatch, cid):
    _, services = setup
    services.placements.verify("ДП-Ф2", DATES["start"], DATES["end"], "Тест", date(2026, 11, 25))
    monkeypatch.setattr(services, "auto_allowed", lambda: True)
    conn = services.db.upsert_connection(cid, 42, 42, True, True, "auto")
    def ask(text):
        return asyncio.run(process_client_message(services, conn, 100, text))

    assert "На какие даты" in ask("Свободен ли ДП-Ф2?").to_client
    assert "место свободно" in ask("с 5 по 6 декабря").to_client
    services.db.set_mode("observe", connection_id=cid)
    conn = services.db.get_connection(cid)
    assert ask(QUERY).dialog_id == 0


def test_custom_place_and_single_day(setup):
    admin, services = setup
    assert admin.post("/placements/add", data={"code": "РП-А2", "title": "Радуга · баннер № 2"}).status_code == 200
    services.placements.verify("РП-А2", DATES["start"], DATES["end"], "Тест", date(2026, 11, 25))
    for question in ("Свободен ли баннер № 2 в ТЦ Радуга на 2 декабря?", "Занят РП-А2 на 2 декабря?"):
        answer = asyncio.run(services.answer(question))
        assert answer.reason == "placement_calendar" and "02.12.2026" in answer.text
    q = "Занят РП-А2 на 2 декабря или на 4 декабря?"
    assert asyncio.run(services.answer(q)).reason != "placement_calendar"


def test_manager_previews_bot_before_and_after_booking(setup):
    admin, services = setup
    client = login_editor(admin, "Проверка")
    data = {k: BOOK[k] for k in ("code", "start", "end")}
    ask = "/placements/preview"
    assert AdminClient(admin.app).post(ask, data=data).status_code == 401
    assert "Вопрос перейдёт менеджеру" in client.post(ask, data=data).text
    assert client.post("/placements/verify", data=DATES).status_code == 200
    assert "место свободно" in client.post(ask, data=data).text
    assert client.post("/placements/save", data=BOOK).status_code == 200
    result = client.post(ask, data=data)
    answer = asyncio.run(services.answer("Свободно ли место ДП-Ф2 с 10.12.2026 по 15.12.2026?"))
    assert answer.text in result.text and "часть или весь период уже занят" in answer.text
    assert len(services.placements.entries("ДП-Ф2")) == 1


TODAY = date(2026, 11, 25)
SCREEN_DATES = {"code": "ВР-Э2", "start": "2026-12-01", "end": "2026-12-31"}
QUESTION = "Сколько свободных мест для роликов на экране в атриуме в ВЕЕРе с 10 по 12 декабря?"


def test_old_registry_survives_migration_and_reseeding(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("INSERT INTO placement_places(code,title,checked_on) VALUES ('ДП-Ф2','ДЕПО · фуд-корт · баннер № 2','2026-11-25')")
        db.execute("INSERT INTO placement_bookings(code,starts,ends,kind,reference,actor) VALUES ('ДП-Ф2','2026-12-10','2026-12-12','hold','Тест','М')")
        db.execute("INSERT INTO placement_editors VALUES ('М',?)", (hashlib.sha256(b"test-credential").hexdigest(),))
    cal = Placements(path)
    cal.seed()
    again = Placements(path)
    again.seed()
    place, = [p for p in again.places() if p["code"] == "ДП-Ф2"]
    assert (place["medium"], place["venue"], place["checked_on"]) == ("static", "ДЕПО", "2026-11-25")
    assert again.entries("ДП-Ф2")[0]["reference"] == "Тест"
    assert again.entries("ДП-Ф2")[0]["source"] is None
    assert again.editor("test-credential") == "М"
    assert len([p for p in again.places() if p["code"] == "ВР-Э2"]) == 1


def test_screen_peak_over_period_edits_and_parallel_managers(setup):
    _, svc = setup
    reg = svc.placements
    code = SCREEN_DATES["code"]
    def save(day, end, **edit):
        reg.save(code, f"2026-12-{day}", f"2026-12-{end}", "booked", "Ролик", "Тест", today=TODAY, **edit)
    save("10", "10", transfer=True)
    save("12", "12", transfer=True)
    def ask(q=QUESTION):
        return asyncio.run(svc.answer(q))
    assert ask().decision == "escalate"
    reg.verify(code, SCREEN_DATES["start"], SCREEN_DATES["end"], "Тест", TODAY, 2)
    assert "на весь период: 1" in ask().text
    def reserve(i):
        try:
            save("10", "12")
            return True
        except ValueError:
            return False
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(reserve, range(4))) == 1
    assert "все места для роликов заняты" in ask().text
    assert "на весь период: 1" in ask("Свободен ВР-Э2 на 11 декабря?").text
    assert "на весь период: 2" in ask("Свободен ВР-Э2 на 13 декабря?").text
    with pytest.raises(ValueError, match="одновременных"):
        reg.verify(code, SCREEN_DATES["start"], SCREEN_DATES["end"], "Тест", TODAY, 1)
    row = next(r for r in reg.entries(code) if r["starts"] != r["ends"])
    save("10", "12", entry_id=row["id"], revision=1)
    reg.save(code, row["starts"], row["ends"], "cancelled", "Ролик", "Тест", row["id"], 2)
    assert "на весь период: 1" in ask().text
    assert ask("Есть ли место для ролика на телевизоре на фуд-корте в ДЕПО на 10 декабря?").decision == "escalate"
    assert ask("Свободен экран в ВЕЕРе с 10 по 12 декабря?").reason != "placement_calendar"
    assert reg.free_slots(code, date(2026,12,10), date(2026,12,12), date(2026,12,5)) is None


def test_screen_navigation_manager_capacity_and_day_display(setup):
    admin, services = setup
    editor = login_editor(admin, "Пилот")
    page = editor.get("/placements", params={"view":"booking","venue":"ВЕЕР Молл","medium":"screen","month":"2026-12"})
    navigation = page.text.split('Рекламное место<select name="code"', 1)[1].split("</select>", 1)[0]
    assert 'value="ВР-Э2"' in navigation and 'value="ДП-Ф1"' not in navigation
    assert "Всего мест для роликов" in page.text
    assert editor.post("/placements/verify", data={**SCREEN_DATES,"capacity":0}).status_code == 400
    assert editor.post("/placements/verify", data={**SCREEN_DATES,"capacity":3}).status_code == 200
    book = {**SCREEN_DATES,"start":"2026-12-11","end":"2026-12-11","reference":"Видео А","kind":"hold"}
    response = editor.post("/placements/save", data=book)
    assert '2026-12-11, Свободных мест для роликов: 2 из 3' in response.text
    assert '2026-12-12, Свободных мест для роликов: 3 из 3' in response.text
    assert "на весь период: 2" in editor.post("/placements/preview", data=SCREEN_DATES).text
    assert services.placements.entries("ВР-Э5") == []
    empty = editor.get("/placements", params={"venue":"Бутово Молл","medium":"static"})
    assert "Для выбранных условий мест нет" in empty.text and 'name="venue"' in empty.text
    assert admin.post("/placements/add", data={"code":"КР-Э4","venue":"Кристалл","medium":"screen","title":"Экран зала"}).status_code == 200
    assert "Кристалл · Экран зала" in editor.get("/placements?code=КР-Э4").text


def test_december_catalog_lists_only_confirmed_free_days_and_updates_after_cancel(setup):
    admin, svc = setup
    reg = svc.placements
    reader = login_editor(admin, "Каталог")
    params = {"month": "2026-12", "free": "1"}
    reg.verify("ДП-Ф2", "2026-11-21", "2027-01-02", "Менеджер", TODAY)
    reg.save("ДП-Ф2", "2026-11-29", "2026-12-02", "hold", "Ноябрьская кампания", "Менеджер", today=TODAY)
    reg.save("ДП-Ф2", "2026-12-10", "2026-12-12", "booked", "Кампания", "Менеджер", today=TODAY)
    reg.verify("ВР-Э2", "2026-12-10", "2026-12-14", "Менеджер", TODAY, capacity=2)
    reg.save("ВР-Э2", "2026-12-10", "2026-12-14", "hold", "Первый ролик", "Менеджер", today=TODAY)
    reg.save("ВР-Э2", "2026-12-12", "2026-12-14", "booked", "Второй ролик", "Менеджер", today=TODAY)
    free = reader.get("/placements", params=params).text
    assert ">3–9 дек</a>" in free and ">13–31 дек</a>" in free and ">10–11 дек</a>" in free and "ВР-Э5" not in free
    assert free.count('class="cat-window"') == 3 and 'action="/placements/save"' not in free
    full = reader.get("/placements", params={"month":"2026-12"}).text
    assert "Нужна сверка" in full and "ВР-Э5" in full and "Ноябрьская кампания" not in full
    row = reg.entries("ДП-Ф2")[0]
    reg.save("ДП-Ф2", row["starts"], row["ends"], "cancelled", "Отмена", "Менеджер", row["id"], row["revision"])
    assert ">1–9 дек</a>" in reader.get("/placements", params=params).text
    reg.save("ДП-Ф2", "2026-12-01", "2026-12-09", "hold", "А", "Менеджер", today=TODAY)
    reg.save("ДП-Ф2", "2026-12-13", "2027-01-02", "booked", "Б", "Менеджер", today=TODAY)
    assert "Занято" in reader.get("/placements", params={"venue":"ДЕПО", "month":"2026-12"}).text
    assert "ДП-Ф2" not in reader.get("/placements", params=params).text


def test_catalog_login_preserves_filters_and_photos_require_access(setup):
    admin, svc = setup
    guest = AdminClient(admin.app)
    path = "/placements"
    destination = {"month":"2026-12", "venue":"ДЕПО", "free":"1"}
    signin = guest.get(path, params=destination)
    assert signin.status_code == 401 and 'name="free" value="1"' in signin.text
    assert guest.get(path, params={"photo":"ДП-Ф4"}).status_code == 401
    key = svc.placements.issue("Фотографии")
    opened = guest.post(path + "/login", data={"key":key, **destination})
    assert opened.status_code == 200 and 'aria-current="true">Свободные в декабре' in opened.text
    assert opened.url.params["venue"] == "ДЕПО"
    from app.placements_catalog import PHOTOS
    for code in PHOTOS:
        photo = guest.get(path, params={"photo":code})
        assert photo.headers["content-type"] == "image/jpeg" and photo.content.startswith(b"\xff\xd8")
    assert guest.get(path, params={"photo":"ДП-Ф99"}).status_code == 404


def test_public_demo_shared_calendar_without_code(tmp_path, monkeypatch):
    from app.admin import create_app

    monkeypatch.setenv("PLACEMENTS_PUBLIC_DEMO", "1")
    first, svc = make_client(tmp_path, login=False)
    svc.placements.seed()
    svc.local_now = lambda: datetime(2026, 11, 27, 12)
    second = AdminClient(create_app(svc))
    for visitor in (first, second):
        page = visitor.get("/placements", params={"month": "2026-12"})
        assert page.status_code == 200 and "Войти как гость" in page.text
        page = visitor.post("/placements/login", data={"mode":"guest", "month":"2026-12"})
        assert page.status_code == 200 and "Учебный календарь" in page.text and ">Отчёт</a>" not in page.text
        assert visitor.get("/placements", params={"photo": "ДП-Ф2"}).headers["content-type"] == "image/jpeg"

    assert first.post("/placements/verify", data=DATES).status_code == 200
    assert first.post("/placements/save", data=BOOK).status_code == 200
    assert BOOK["reference"] in second.get("/placements", params={"code": BOOK["code"], "month": "2026-12"}).text
    assert "уже занят" in second.post("/placements/preview", data={k:BOOK[k] for k in ("code","start","end")}).text
    assert second.post("/placements/save", data=BOOK).status_code == 409
    assert first.get("/kb").status_code == 401
    assert first.post("/placements/issue", data={"name": "Тест"}).status_code == 401
    assert first.post("/placements/save", data=BOOK, headers={"Origin": "https://other.example"}).status_code == 403


@pytest.mark.parametrize("option,value", [("max_bot_token", "test"), ("telegram_bot_token", "test"),
                                          ("llm_provider", "gigachat")])
def test_public_demo_requires_offline_channels(setup, option, value):
    from app.admin import create_app

    _, svc = setup
    svc.settings.placements_public_demo = True
    setattr(svc.settings, option, value)
    with pytest.raises(ValueError, match="Открытый учебный календарь"):
        create_app(svc)


@pytest.mark.parametrize("filters", [{"venue": "ДЕПО", "medium": "static", "free": "1"},
                                     {"view": "booking", "venue": "ВЕЕР Молл", "code": "ВР-Э2", "medium": "screen"}])
def test_month_picker_changes_year_preserving_context(setup, filters):
    from html import unescape
    from urllib.parse import parse_qsl, urlsplit

    client, _ = setup
    def arrow(page, label):
        return unescape(re.search(r'<a class="mp-arrow" href="([^"]+)" aria-label="' + label, page.text)[1])

    page = client.get("/placements", params={**filters, "month": "2026-12"})
    january = arrow(page, "Следующий месяц")
    assert dict(parse_qsl(urlsplit(january).query)) == {**filters, "month": "2027-01"}
    back = arrow(client.get(january), "Предыдущий месяц")
    assert dict(parse_qsl(urlsplit(back).query)) == {**filters, "month": "2026-12"}
    picked = client.get("/placements", params={**filters, "year": 2028, "pick": 2})
    assert dict(picked.url.params) == {**filters, "month": "2028-02"}
    assert "Февраль 2028" in picked.text and 'name="pick" value="2" aria-current="date"' in picked.text
    assert client.get("/placements", params={"year": 2027, "pick": 13}).status_code == 400


def test_month_picker_date_limits(setup):
    client, _ = setup
    assert 'aria-label="Предыдущий месяц"' not in client.get("/placements?month=0001-01").text
    assert 'aria-label="Следующий месяц"' not in client.get("/placements?month=9999-12").text


def test_report_roles_and_confirmation_dates(tmp_path, monkeypatch):
    monkeypatch.setenv("PLACEMENTS_PUBLIC_DEMO", "1")
    admin, svc = make_client(tmp_path)
    reg = svc.placements
    reg.seed()
    svc.local_now = lambda: datetime(2026, 11, 27, 12)
    guest = AdminClient(admin.app)
    manager = login_editor(admin, "Менеджер")
    reporter = AdminClient(admin.app)
    path = "/placements?view=report&month=2026-12"
    assert guest.get(path).status_code == 401
    assert guest.post("/placements/login", data={"mode":"guest","role":"admin"}).status_code == 200
    for limited in (guest, manager):
        assert ">Отчёт</a>" not in limited.get("/placements").text
        denied = limited.get(path)
        assert denied.status_code == 403 and "rep-total" not in denied.text.split("</style>")[-1]
        assert limited.post("/placements/issue", data={"name":"Новый","role":"admin"}).status_code == 401
    code = reg.issue("Отчёты", role="admin")
    assert reporter.post("/placements/login", data={"key":code, "mode":"admin"}).status_code == 200
    assert ">Отчёт</a>" in reporter.get("/placements").text
    assert reporter.get("/kb").status_code == 401
    assert reporter.post("/placements/issue", data={"name":"Ещё","role":"admin"}).status_code == 401
    reg.verify("ВР-Э2", "2026-12-15", "2026-12-20", "Менеджер", date(2026,11,27), 1)
    reg.save("ДП-Ф1","2026-12-12","2027-01-05","booked","А","Менеджер",today=date(2026,11,27), transfer=True)
    reg.save("ВР-Э2","2026-12-15","2026-12-20","hold","Б","Менеджер", today=date(2026,11,27))
    entry, = reg.entries("ВР-Э2")
    book = dict(code="ВР-Э2",start="2026-12-15",end="2026-12-20",kind="booked",
                reference="Б",entry_id=entry["id"],revision=entry["revision"])
    assert reporter.post("/placements/save",data=book).status_code == 200
    reg.save("ВР-Э5","2026-12-21","2026-12-25","hold","В","Менеджер", transfer=True)
    def counts(month, confirm):
        rows, unknown = reg.sales_report(date(2026 if month>=11 else 2027,month,1),confirm)
        return sum(row["sold"] for row in rows),sum(row["holds"] for row in rows),unknown
    assert counts(12,False)==(2,1,0) and counts(1,False)==(0,0,0)
    assert counts(11,True)==(2,0,0) and counts(12,True)==(0,0,0)
    report = reporter.get(path)
    assert 'class="rep-total"><strong>2</strong>' in report.text
    counts_html = re.sub(r"</?a\b[^>]*>", "", report.text)
    assert '<th scope="row">ДЕПО</th><td>1</td><td>0</td><td>1</td>' in counts_html
    assert '<th scope="row">ВЕЕР Молл</th><td>0</td><td>1</td><td>1</td><td>1</td>' in counts_html
    svc.local_now = lambda: datetime(2026, 12, 2, 12)
    reg.verify("ВР-Э2", "2026-12-15", "2026-12-21", "Сверка", date(2026,12,2), 1)
    assert reporter.post("/placements/save",data={**book,"revision":2,"end":"2026-12-21"}).status_code == 200
    assert counts(11,True)==(2,0,0)
    assert reporter.post("/placements/save",data={**book,"revision":3,"kind":"cancelled"}).status_code == 200
    assert counts(11,True)==(1,0,0)
    assert reporter.post("/placements/save",data={**book,"revision":4}).status_code == 200
    assert counts(12,True)==(1,0,0)
    # Для подтверждения, внесённого старым выпуском, дату продажи восстановить нельзя.
    with reg.connection(write=True) as db:
        db.execute("UPDATE placement_bookings SET confirmed_on=NULL WHERE code='ДП-Ф1'")
    assert counts(11,True)==(0,0,1) and counts(12,False)==(2,1,0)
    assert "Без даты подтверждения" in reporter.get(path+"&basis=confirmed").text
    assert reporter.post("/placements/logout").status_code == 200
    assert reporter.get(path).status_code == 401
    assert guest.post("/placements/login", data={"key":code,"mode":"admin"}).status_code == 200
    reg.issue("Отчёты")
    assert guest.get(path).status_code == 401


def test_sales_drilldown_and_csv_match_summary_and_permissions(tmp_path, monkeypatch):
    import csv
    import io
    from html import unescape

    monkeypatch.setenv("PLACEMENTS_PUBLIC_DEMO", "1")
    admin, svc = make_client(tmp_path)
    svc.placements.seed()
    svc.local_now = lambda: datetime(2026, 11, 28, 12)
    reg = svc.placements
    rows = [
        ("ДП-Ф1", "01", "04", "booked", '+Зима; "Бренд"'),
        ("ДП-Ф2", "03", "03", "hold", "Пока обсуждаем"),
        ("ДП-Э1", "29", "31", "booked", "Экран А"),
        ("ВР-Э2", "02", "20", "booked", "Экран Б"),
        ("ДП-Ф4", "08", "09", "hold", "Отмена"),
    ]
    for code, start, end, kind, campaign in rows:
        reg.save(code, f"2026-12-{start}", f"2026-12-{end}", kind, campaign, "Менеджер", today=date(2026,11,28), transfer=True)
    entry, = reg.entries("ДП-Ф4")
    reg.save("ДП-Ф4", entry["starts"], entry["ends"], "cancelled", "Отмена", "Менеджер", entry["id"], entry["revision"])
    reg.save("ВР-Э5", "2027-01-01", "2027-01-05", "booked", "Январь", "Менеджер", today=date(2026,12,5), transfer=True)
    addr = "/placements"
    params = {"view":"report", "month":"2026-12"}
    reporter = AdminClient(admin.app)
    key = reg.issue("Сверка", role="admin")
    reporter.post(addr + "/login", data={"key":key, "mode":"admin"})
    summary = reporter.get(addr, params=params)
    link, = re.findall(r'<a href="([^"]+)" aria-label="ДЕПО, Продано, 2"', summary.text)
    page = reporter.get(unescape(link))
    assert "Записей: 2" in page.text and "Экран А" in page.text and "Экран Б" not in page.text
    assert 'edit=' in page.text and 'Январь' not in page.text.split('<ul class="rep-lines">')[-1]

    def exported(**filters):
        resp = reporter.get(addr, params={**params, "download":"csv", **filters})
        assert resp.status_code == 200 and resp.content.startswith(b"\xef\xbb\xbf")
        assert "attachment" in resp.headers["Content-Disposition"] and "no-store" in resp.headers["Cache-Control"]
        return list(csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig")), delimiter=";"))

    all_rows = exported()
    assert len(all_rows) == 4 and len({r["ID записи"] for r in all_rows}) == 4
    assert {r["Кампания"] for r in exported(venue="ДЕПО",metric="sold")} == {"Экран А", '\'+Зима; "Бренд"'}
    assert [r["Кампания"] for r in exported(metric="holds")] == ["Пока обсуждаем"]
    assert [r["Кампания"] for r in exported(venue="ДЕПО",metric="screen")] == ["Экран А"]
    assert len(exported(metric="static")) == 1
    assert [r["Кампания"] for r in exported(basis="confirmed")] == ["Январь"]
    assert exported(month="2028-06")==[]
    assert exported(venue="Другой ТЦ")==[]
    guest = AdminClient(admin.app)
    manager = login_editor(admin, "Календарь")
    for attempt, status in [(guest,401),(manager,403)]:
        for extra in ({"download":"csv"}, {"metric":"sold"}):
            resp = attempt.get(addr,params={**params,**extra})
            assert resp.status_code == status and "Content-Disposition" not in resp.headers and "Экран А" not in resp.text
    guest.post(addr+"/login",data={"mode":"guest"})
    assert guest.get(addr,params={**params,"download":"csv","role":"admin"}).status_code == 403
    auth = AdminClient(admin.app)
    opened = auth.post(addr+"/login", data={**params,"mode":"admin","key":key,"metric":"holds","venue":"ДЕПО"})
    assert "Записей: 1" in opened.text and "Пока обсуждаем" in opened.text
    assert reporter.get(addr,params={**params,"metric":"другое"}).status_code == 400


def test_deal_prices_attribution_totals_and_access(tmp_path, monkeypatch):
    import csv
    import io

    monkeypatch.setenv("PLACEMENTS_PUBLIC_DEMO", "1")
    admin, svc = make_client(tmp_path)
    reg = svc.placements
    reg.seed()
    svc.local_now = lambda: datetime(2026, 11, 28, 12)
    guest, reporter = AdminClient(admin.app), AdminClient(admin.app)
    guest.post("/placements/login", data={"mode":"guest"})
    reporter.post("/placements/login", data={"mode":"admin", "key":reg.issue("Руководитель", role="admin")})
    manager = login_editor(admin, "Другой сотрудник")
    save, report = "/placements/save", "/placements?view=report&metric=deals&month=2026-12"
    deal = {**BOOK, "transfer":"1", "kind":"booked", "end":"2027-01-03", "seller":"Катя", "price":"25 000,50"}
    bad = reporter.post(save, data={**deal, "price":"25000,001"})
    assert bad.status_code == 400 and 'value="25000,001"' in bad.text and reg.entries(BOOK["code"]) == []
    assert reporter.post(save, data=deal).status_code == 200
    row, = reg.entries(BOOK["code"])
    edit = {**deal, "entry_id":row["id"], "revision":row["revision"]}
    assert row["sale_kopecks"] == 2500050
    for limited in (guest, manager):
        assert limited.get(report).status_code == 403
        assert limited.get(report+"&download=csv").status_code == 403
        html = limited.get("/placements", params={"code":BOOK["code"], "edit":row["id"]}).text
        assert 'name="price"' not in html and "25000,50" not in html and "Катя" not in html
        assert limited.post(save, data={**edit, "price":"999"}).status_code == 403
    dates = {k:v for k,v in edit.items() if k not in ("seller", "price")}
    assert guest.post(save, data={**dates, "kind":"cancelled"}).status_code == 403
    reg.verify(BOOK["code"], BOOK["start"], "2027-01-04", "Сверка", date(2026,11,28))
    assert manager.post(save, data={**dates, "end":"2027-01-04"}).status_code == 200
    assert reporter.post(save, data={**edit, "price":"888"}).status_code == 409
    for code, seller, amount, kind in [("ВР-Э2", "Катя", "10,60", "booked"), ("ВР-Э5", "Лена", "0", "booked"),
                                       ("ДП-Ф1", "", "", "booked"), ("ДП-Ф3", "Лена", "999", "hold")]:
        assert reporter.post(save, data={**deal, "code":code, "seller":seller, "price":amount, "kind":kind}).status_code == 200

    page = reporter.get(report).text.replace("\xa0", " ")
    assert "25 011,10 ₽" in page and "(без цены: 1)" in page
    sellers = reporter.get(report+"&group=seller").text.replace("\xa0", " ")
    assert "<span>Катя</span><strong>25 011,10 ₽" in sellers and "<span>Лена</span><strong>0 ₽" in sellers
    assert "<span>ДЕПО</span><strong>25 000,50 ₽" in page and "<span>ВЕЕР Молл</span><strong>10,60 ₽" in page
    assert "<span>Не указан</span><strong>Нет сумм" in sellers and ">Не указана</td>" in page
    assert "999 ₽" not in page and "Другой сотрудник" not in page
    empty = "За этот месяц подтверждённых продаж пока нет."
    assert empty in reporter.get(report.replace("2026-12","2027-01")).text
    assert empty in reporter.get(report+"&basis=confirmed").text
    assert "25 011,10 ₽" in reporter.get(report.replace("2026-12","2026-11")+"&basis=confirmed").text.replace("\xa0"," ")

    raw = reporter.get(report+"&download=csv").content.decode("utf-8-sig")
    records = list(csv.DictReader(io.StringIO(raw), delimiter=";"))
    assert len(records) == 4
    sale = next(r for r in records if r["Код места"] == deal["code"])
    assert (sale["Стоимость продажи, ₽"], sale["Менеджер продажи"], sale["Кто внёс последнее изменение"]) == (
        "25000,50", "Катя", "Другой сотрудник")
    assert reporter.post(save, data={**dates, "revision":2, "kind":"cancelled"}).status_code == 200
    after = reporter.get(report).text.replace("\xa0", " ")
    assert "25 000,50 ₽" not in after and "Итого по указанным ценам — 10,60 ₽" in after


def test_ruble_input_preserves_minor_units_and_rejects_invalid_prices():
    from app.placements import sale_details

    for text, amount in [("", None), ("0", 0), ("0,01", 1), ("1.2", 120), ("1\u202f000,99", 100099),
                         ("92 233 720 368 547 758,07", 2**63 - 1)]:
        assert sale_details("  Катя  ", text) == ("Катя", amount)
    for text in ("-1", "500,001", "1e4", "12 34", "92 233 720 368 547 758,08"):
        with pytest.raises(ValueError):
            sale_details("", text)


def test_calendar_suggests_first_verified_window_of_same_length(setup):
    _, svc = setup
    reg = svc.placements
    code = "ДП-Ф3"
    today = svc.local_now().date()
    reg.verify(code, "2026-12-01", "2027-01-04", "Проверил", today)
    reg.save(code, "2026-12-25", "2026-12-27", "booked", "Кампания", "Редактор", today=TODAY)
    reg.save(code, "2026-12-30", "2027-01-01", "hold", "Бронь", "Редактор", today=TODAY)
    def ask():
        return asyncio.run(svc.answer("Свободен ДП-Ф3 с 25 по 27 декабря?"))
    reply = ask()
    assert reply.is_answer and "02.01.2027 — 04.01.2027" in reply.text and "Бронь подтверждает менеджер" in reply.text
    assert "Кампания" not in reply.text
    entry = reg.entries(code)[1]
    reg.save(code, entry["starts"], entry["ends"], "cancelled", "Бронь", "Редактор", entry["id"], entry["revision"])
    assert "28.12.2026 — 30.12.2026" in ask().text
    reg.verify(code, "2026-12-01", "2026-12-29", "Проверил", today)
    assert "28.12.2026 — 30.12.2026" in ask().text
    reg.save(code, "2026-12-28", "2027-01-04", "hold", "Последние дни", "Редактор", today=TODAY)
    assert "свободного окна на тот же срок пока нет" in ask().text
    svc.local_now = lambda: datetime(2026, 12, 8, 12)
    assert ask().decision == "escalate"


def test_screen_suggestions_match_daily_capacity_for_every_period(setup):
    from datetime import timedelta

    _, svc = setup
    reg = svc.placements
    code = "ВР-Э2"
    first = date(2026, 12, 1)
    days = [first + timedelta(days=i) for i in range(12)]
    today = svc.local_now().date()
    reg.verify(code, days[0].isoformat(), days[-1].isoformat(), "Сверка", today, 3)
    bookings = [(0, 4), (0, 0), (0, 1), (2, 3), (3, 6), (7, 10), (8, 8), (8, 8)]
    for start, end in bookings:
        reg.save(code, days[start].isoformat(), days[end].isoformat(), "hold", "Кампания", "Менеджер", today=TODAY)
    slots = [3 - sum(a <= d <= b for a, b in bookings) for d in range(len(days))]
    for a in range(len(days)):
        for b in range(a, len(days)):
            free = min(slots[a:b+1])
            span = b-a+1
            expected = next(((days[i], days[i+span-1]) for i in range(a+1, len(days)-span+1)
                             if min(slots[i:i+span]) > 0), None) if free == 0 else None
            assert reg.period_options(code, days[a], days[b], today) == (free, expected)
    assert reg.period_options(code, days[-1], days[-1] + timedelta(days=1), today) == (None, None)


def test_overlapping_checks_keep_independent_capacity_and_freshness(setup):
    _, svc = setup
    reg = svc.placements
    code = "ВР-Э2"
    first, last = date(2026,12,31), date(2027,1,1)
    reg.verify(code, "2026-12-01", "2026-12-31", "А", TODAY, 1)
    reg.verify(code, "2027-01-01", "2027-01-31", "Б", TODAY, 3)
    reg = Placements(reg.path)
    assert reg.free_slots(code, first, last, TODAY) == 1
    reg.save(code, first.isoformat(), last.isoformat(), "booked", "Зима", "А", today=TODAY)
    with pytest.raises(ValueError, match="заняты"):
        reg.save(code, first.isoformat(), last.isoformat(), "booked", "Дубль места", "Б", today=TODAY)
    assert reg.free_slots(code, last, last, TODAY) == 2
    assert reg.period_options(code, first, last, TODAY) == (0, (last, date(2027,1,2)))
    reg.verify(code, "2026-12-20", "2026-12-25", "В", date(2026,12,1), 4)
    assert reg.free_slots(code, date(2026,12,25), date(2026,12,25), date(2026,12,2)) == 4
    assert reg.free_slots(code, first, last, date(2026,12,2)) is None


def test_migrate_existing_verified_screen_once(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
        db.execute("ALTER TABLE placement_places ADD COLUMN medium TEXT DEFAULT 'screen'")
        db.execute("ALTER TABLE placement_places ADD COLUMN capacity INTEGER")
        db.execute("""INSERT INTO placement_places(code,title,checked_from,checked_to,checked_on,checked_by,capacity)
                      VALUES ('ТЦ-1','Экран','2026-12-01','2027-01-05','2026-11-25','Менеджер',2)""")
    reg = Placements(path)
    reg.verify("ТЦ-1", "2027-01-01", "2027-01-31", "Б", TODAY, 4)
    reg = Placements(path)
    assert reg.free_slots("ТЦ-1", date(2026,12,31), date(2027,1,3), TODAY) == 2
    assert reg.free_slots("ТЦ-1", date(2027,1,1), date(2027,1,3), TODAY) == 4


def test_repeated_screen_sale_is_one_operation_and_one_amount(setup):
    admin, svc = setup
    reg = svc.placements
    code = SCREEN_DATES["code"]
    reg.verify(code, SCREEN_DATES["start"], SCREEN_DATES["end"], "А", TODAY, 3)
    form = admin.get("/placements", params={"code":code}).text
    assert 'name="from_picker"' not in form
    key = re.search(r'name="request_key" value="([^"]+)"', form)[1]
    sale = {**SCREEN_DATES,"reference":"Пробная продажа","kind":"booked","price":"12 500","seller":"А","request_key":key}
    def submit():
        return admin.post("/placements/save",data=sale).status_code
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: submit(), range(2))) == [200, 200]
    row, = reg.entries(code)
    assert row["sale_kopecks"] == 1250000
    assert admin.post("/placements/save",data={**sale,"price":"9000"}).status_code == 409
    reg.save(code,row["starts"],row["ends"],"booked","Обновлено","Коллега",row["id"],row["revision"], today=TODAY)
    assert submit() == 200
    assert len(reg.entries(code)) == 1
    fresh = re.search(r'name="request_key" value="([^"]+)"', admin.get("/placements",params={"code":code}).text)[1]
    assert admin.post("/placements/save",data={**sale,"request_key":fresh}).status_code == 200
    assert len(reg.entries(code)) == 2


def test_date_search_prefill_filter_and_race(setup):
    from html import unescape

    admin, svc = setup
    reg = svc.placements
    reg.verify("ДП-Ф1","2026-12-01","2026-12-31","А",TODAY)
    reg.save("ДП-Ф1","2026-12-10","2026-12-12","hold","Занято","А", today=TODAY)
    params = {"start":"2026-12-10","end":"2026-12-12","venue":"ДЕПО"}
    page = admin.get("/placements",params=params).text
    link = re.search(r'<a class="cat-link" href="([^"]+)">Выбрать 13.12.2026 — 15.12.2026',page)[1]
    form = admin.get(unescape(link)).text
    assert 'name="start" value="2026-12-13"' in form and 'name="end" value="2026-12-15"' in form
    assert 'name="from_picker" value="1"' in form
    empty = admin.get("/placements", params={**params, "free":1}).text
    assert "Требуют сверки: 4 из 5" in empty and "Выбрать 13.12.2026 — 15.12.2026" in empty
    assert "Окончание должно" in admin.get("/placements",params={**params,"end":"2026-12-01"}).text
    reg.save("ДП-Ф1","2026-12-14","2026-12-14","hold","Другой менеджер","Б", today=TODAY)
    result = admin.post("/placements/save",data={"code":"ДП-Ф1","reference":"Кампания А","kind":"hold",
                        "start":"2026-12-13","end":"2026-12-15","from_picker":1})
    assert result.status_code == 409 and 'value="Кампания А"' in result.text
    assert len(reg.entries("ДП-Ф1")) == 2


def test_chart_filtered_deals_match_csv_and_roles(setup):
    admin, svc = setup
    reg = svc.placements
    for code, seller, price in [("ДП-Ф1","А",1250050),("ДП-Ф3","Б",None),("ВР-Э2","Б",500000)]:
        reg.save(code,"2026-12-10","2026-12-15","booked",code,"Редактор",sale=(seller,price), transfer=True)
    params = {"view":"report","metric":"deals","group":"seller","member":"Б","month":"2026-12"}
    html = admin.get("/placements",params=params).text
    assert "Сделки · Б" in html and "5\xa0000\xa0₽" in html and "(без цены: 1)" in html
    csv = admin.get("/placements",params={**params,"download":"csv"}).content.decode("utf-8-sig")
    assert "ДП-Ф1" not in csv and "ДП-Ф3" in csv and "ВР-Э2" in csv
    manager = login_editor(admin,"Сотрудник")
    assert manager.get("/placements",params=params).status_code==403


def test_closest_window_after_new_year_returns_to_original_filtered_search(setup):
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    admin, svc = setup
    reg = svc.placements
    code = "ВР-Э2"
    reg.verify(code, "2026-12-28", "2027-01-20", "А", TODAY, capacity=1)
    reg.save(code, "2026-12-28", "2027-01-02", "hold", "Декабрь", "А", today=TODAY)
    reg.save(code, "2027-01-03", "2027-01-05", "booked", "Январь", "Б", today=TODAY)
    search = dict(venue="ВЕЕР Молл", medium="screen", start="2026-12-29", end="2026-12-31", free="1")
    empty = admin.get("/placements", params=search).text
    url = unescape(re.search(r'href="([^"]+)">Выбрать 06.01.2027 — 08.01.2027', empty)[1])
    assert "Требуют сверки: 1 из 2" in empty and url.endswith("#booking")
    form = admin.get(url).text
    origin = unescape(re.search(r'name="search" value="([^"]+)"', form)[1])
    data = dict(code=code, start="2027-01-06", end="2027-01-08", reference="Новое размещение",
                from_picker="1", kind="hold", search=origin)
    after = admin.post("/placements/save", data=data)
    assert "Запись сохранена" in after.text and "Новое размещение · ВР-Э2 · 06.01.2027 — 08.01.2027" in after.text
    link = unescape(re.search(r'<a href="([^"]+)" [^>]*>К результатам подбора', after.text)[1])
    assert parse_qs(urlsplit(link).query) == {k:[v] for k, v in {**search,"month":"2026-12"}.items()}
    assert "Выбрать 09.01.2027 — 11.01.2027" in admin.get(link).text
    assert "Запись сохранена" not in admin.get("/placements",params={"code":"ВР-Э5","saved":reg.entries(code)[0]["id"]}).text


def test_one_unchecked_place_links_directly_to_verification(setup):
    from html import unescape

    admin, _ = setup
    params = dict(venue="Глобус", medium="screen", start="2026-12-21", end="2026-12-25", free="1")
    result = admin.get("/placements", params=params).text
    assert "Даты требуют сверки" in result and "Требуют сверки: 1 из 1" in result
    link = unescape(re.search(r'href="([^"]+)">Сверить даты места', result)[1])
    assert link.endswith("#capacity")
    form = admin.get(link).text.split('action="/placements/verify"', 1)[1].split("</form>", 1)[0]
    assert 'value="2026-12-21"' in form and 'value="2026-12-25"' in form


def test_month_window_reserves_once_and_preserves_filters_after_a_race(setup):
    from html import unescape

    admin, svc = setup
    reg = svc.placements
    reg.verify("ДП-Ф3", "2026-12-03", "2026-12-12", "А", TODAY)
    reg.save("ДП-Ф3", "2026-12-05", "2026-12-06", "booked", "Другая кампания", "Б", today=TODAY)
    editor = login_editor(admin, "Катя")
    params = dict(month="2026-12", venue="ДЕПО", medium="static")
    page = editor.get("/placements", params=params).text
    assert page.index('aria-label="Забронировать 3–4 дек') < page.index('class="cat-state unknown"')
    assert 'class="cat-total">1</span>' in page
    url = unescape(re.search(r'<a class="cat-window" href="([^"]+)" aria-label="Забронировать 7–12 дек', page)[1])
    form = editor.get(url).text
    assert 'name="start" value="2026-12-07"' in form and 'name="end" value="2026-12-12"' in form
    assert 'name="price"' not in form and 'action="/placements/verify"' not in form
    fields = {n:unescape(re.search(fr'name="{n}" value="([^"]*)"', form)[1])
              for n in ("code","start","end","view","search","request_key")}
    fields.update(reference="Кампания Кати", kind="hold")
    reg.save("ДП-Ф3", "2026-12-09", "2026-12-09", "hold", "Коллега успел", "Б", today=TODAY)
    conflict = editor.post("/placements/save",data=fields)
    assert conflict.status_code == 409 and 'value="Кампания Кати"' in conflict.text
    assert 'class="reserve-panel"' in conflict.text and "Доступность изменилась" in editor.get(url).text
    fields["end"] = "2026-12-08"
    for _ in range(2):
        receipt = editor.post("/placements/save",data=fields)
        assert receipt.status_code == 200 and "Запись сохранена" in receipt.text
        assert "07.12.2026 — 08.12.2026" in receipt.text and 'action="/placements/save"' not in receipt.text
    assert sum(r["reference"] == fields["reference"] for r in reg.entries("ДП-Ф3")) == 1
    link = unescape(re.search(r'<a href="([^"]+)" [^>]*>К результатам подбора', receipt.text)[1])
    assert ">10–12 дек</a>" in editor.get(link).text


def test_move_requires_fresh_capacity_excludes_own_slot_and_keeps_original(setup):
    _, svc = setup
    reg = svc.placements
    code = "ВР-Э5"
    reg.verify(code, "2026-12-01", "2026-12-31", "А", TODAY, 1)
    entry = reg.save(code, "2026-12-22", "2026-12-29", "booked", "Зима", "Катя", today=TODAY)
    def move(start, end, revision=1, today=TODAY):
        return reg.save(code, start, end, "booked", "Зима", "Катя", entry, revision, today=today)
    with pytest.raises(ValueError, match="сверкой"):
        move("2026-12-26", "2027-01-10")
    row, = reg.entries(code)
    assert (row["ends"], row["revision"], row["confirmed_on"]) == ("2026-12-29", 1, TODAY.isoformat())
    reg.verify(code, "2027-01-01", "2027-01-31", "Б", TODAY, 1)
    reg.save(code, "2027-01-12", "2027-01-13", "hold", "Другой ролик", "Б", today=TODAY)
    with pytest.raises(ValueError, match="нет свободного"):
        move("2026-12-26", "2027-01-13")
    move("2026-12-26", "2027-01-10")
    with pytest.raises(ValueError, match="сверкой"):
        move("2026-12-26", "2027-01-11", 2, date(2027,1,3))
    reg.verify(code, "2027-01-03", "2027-01-11", "Б", date(2027,1,3), 1)
    move("2026-12-26", "2027-01-11", 2, date(2027,1,3))


def test_unpriced_sales_queue_and_concurrent_price_review(setup):
    admin, svc = setup
    reg = svc.placements
    manager = login_editor(admin, "Катя")
    other = login_editor(admin, "Анна")
    reg.verify(BOOK["code"], DATES["start"], DATES["end"], "Катя", TODAY)
    manager.post("/placements/save", data=BOOK)
    row, = reg.entries(BOOK["code"])
    info = {**BOOK, "entry_id":row["id"], "revision":1, "kind":"booked"}
    assert other.post("/placements/save", data=info).status_code == 200
    assert reg.entries(BOOK["code"])[0]["seller"] == "Катя"
    queue = "/placements?view=report&metric=unpriced&month=2026-12"
    assert "Продажи без цены (1)" in admin.get("/placements?view=report&month=2026-12").text
    assert BOOK["reference"] in admin.get(queue).text and manager.get(queue).status_code == 403
    assert manager.get(queue+"&download=csv").status_code == 403
    edit = admin.get("/placements",params={"code":BOOK["code"],"edit":row["id"]}).text
    original = dict(re.findall(r'name="(initial_[a-z]+)" value="([^"]*)"', edit))
    assert original["initial_seller"] == "Катя"
    reg.verify(BOOK["code"], "2027-01-01", "2027-01-31", "Б", TODAY)
    move = {**info, "start":"2027-01-06", "end":"2027-01-08", "revision":2}
    assert manager.post("/placements/save", data=move).status_code == 200
    price = {**info, **original, "seller":"Катя", "price":"32 500", "revision":2}
    conflict = admin.post("/placements/save", data=price)
    assert conflict.status_code == 409 and "06.01.2027 — 08.01.2027" in conflict.text
    assert 'name="start" value="2027-01-06"' in conflict.text and 'value="32 500"' in conflict.text
    assert reg.entries(BOOK["code"])[0]["sale_kopecks"] is None
    assert admin.post("/placements/save",data={**move, "revision":3, "price":"0", "seller":"Катя"}).status_code == 200
    assert not reg.sales_lines(date(2027,1,1), False, "", "unpriced")
    assert reg.entries(BOOK["code"])[0]["sale_kopecks"] == 0
    assert BOOK["reference"] in admin.get("/placements?view=report&metric=deals&month=2027-01").text


@pytest.mark.parametrize("via", [{}, {"from_picker": "1"}, {"view": "reserve"}], ids=["calendar", "picker", "quick"])
@pytest.mark.parametrize("guest", [False, True], ids=["katya", "demo"])
def test_unverified_sale_and_explicit_paper_transfer(tmp_path, monkeypatch, via, guest):
    import csv
    import io

    monkeypatch.setenv("PLACEMENTS_PUBLIC_DEMO", str(int(guest)))
    admin, svc = make_client(tmp_path)
    svc.local_now = lambda: datetime(2026, 11, 29, 12)
    reg = svc.placements
    reg.seed()
    if guest:
        katya = AdminClient(admin.app)
        katya.post("/placements/login", data={"mode":"guest"})
    else:
        katya = login_editor(admin, "Катя")
    code = "ДП-Э1"
    sale = dict(code=code, start="2026-12-07", end="2026-12-20", reference="Зимний экран",
                kind="booked", request_key="katya-test-sale-01", **via)
    form = katya.get("/placements", params={"code":code, **via}).text
    blocked = katya.post("/placements/save", data=sale)
    assert blocked.status_code == 409 and "07.12–20.12 не сверены" in blocked.text
    assert reg.entries(code) == []
    assert 'name="transfer" value="1"' in form
    assert 'value="Зимний экран"' in blocked.text
    sale["transfer"] = "1"
    for _ in range(2):
        receipt = katya.post("/placements/save", data=sale)
        assert receipt.status_code == 200 and "Запись сохранена" in receipt.text
    row, = reg.entries(code)
    assert row["source"] == "paper"
    assert row["actor"] == ("Гость" if guest else "Катя")
    assert reg.free_slots(code, date(2026,12,7), date(2026,12,20), date(2026,11,29)) is None
    calendar_page = katya.get("/placements", params={"code":code, "month":"2026-12"}).text
    assert "С бумажного листка" in calendar_page.split("Записи за месяц", 1)[1]
    report = admin.get("/placements?view=report&month=2026-12&download=csv")
    exported, = csv.DictReader(io.StringIO(report.content.decode("utf-8-sig")), delimiter=";")
    assert exported["Источник"] == "С бумажного листка"


def test_sale_requires_every_future_day_and_respects_capacity_even_for_paper(setup):
    admin, svc = setup
    katya = login_editor(admin, "Катя")
    reg = svc.placements
    code = "ДП-Э1"
    data = {**BOOK, "code":code, "kind":"booked"}
    # В середине периода два дня выпали из свежей сверки.
    reg.verify(code, "2026-12-01", "2026-12-31", "Катя", date(2026,11,15), 1)
    reg.verify(code, "2026-12-01", "2026-12-11", "Катя", TODAY, 1)
    reg.verify(code, "2026-12-14", "2026-12-31", "Катя", TODAY, 1)
    assert katya.post("/placements/save", data=data).status_code == 409
    assert reg.entries(code) == []
    reg.verify(code, "2026-12-12", "2026-12-13", "Катя", TODAY, 1)
    assert katya.post("/placements/save", data=data).status_code == 200
    sale, = reg.entries(code)
    assert sale["source"] == "registry" and sale["seller"] == "Катя"
    other = {**data, "reference":"Вторая кампания", "transfer":"1"}
    assert katya.post("/placements/save", data=other).status_code == 409
    assert len(reg.entries(code)) == 1


def test_hold_confirmation_rechecks_dates_and_paper_cannot_override_a_move(setup):
    admin, svc = setup
    reg = svc.placements
    katya = login_editor(admin, "Катя")
    reg.verify(BOOK["code"], DATES["start"], DATES["end"], "Катя", TODAY)
    katya.post("/placements/save", data=BOOK).raise_for_status()
    svc.local_now = lambda: datetime(2026, 12, 3, 12)
    row, = reg.entries(BOOK["code"])
    promotion = {**BOOK, "kind":"booked", "entry_id":row["id"], "revision":1}
    assert katya.post("/placements/save", data=promotion).status_code == 409
    assert reg.entries(BOOK["code"])[0]["kind"] == "hold"
    assert katya.post("/placements/save", data={**promotion, "transfer":"1"}).status_code == 200
    moved = {**promotion, "transfer":"1", "revision":2, "end":"2027-01-04"}
    assert katya.post("/placements/save", data=moved).status_code == 409
    sale, = reg.entries(BOOK["code"])
    assert (sale["source"], sale["ends"], sale["revision"]) == ("paper", BOOK["end"], 2)


def test_paper_history_and_period_crossing_today(setup):
    _, svc = setup
    reg = svc.placements
    def book(start, end, **kwargs):
        return reg.save("ДП-Ф1", start, end, "booked", "Ноябрь", "Катя", today=TODAY, **kwargs)
    with pytest.raises(ValueError, match="прошедший период"):
        book("2026-11-01", "2026-11-09")
    book("2026-11-01", "2026-11-09", transfer=True)
    reg.verify("ДП-Ф1", "2026-11-25", "2026-11-25", "Катя", TODAY)
    with pytest.raises(ValueError, match="не сверены"):
        book("2026-11-18", "2026-11-26")
    reg.verify("ДП-Ф1", "2026-11-26", "2026-11-26", "Катя", TODAY)
    book("2026-11-18", "2026-11-26")
    assert [r["source"] for r in Placements(reg.path).entries("ДП-Ф1")] == ["paper", "registry"]


def test_new_booking_selects_another_venue_and_checks_its_dates(setup):
    admin, svc = setup
    katya = login_editor(admin, "Катя")
    page = katya.get("/placements", params={"view":"booking", "code":BOOK["code"]}).text
    form = page.split('action="/placements/save">', 1)[1].split("</form>", 1)[0]
    assert "Где бронируем" in form and '<optgroup label="ВЕЕР Молл">' in form
    assert form.count('name="code"') == 1 and f'value="{BOOK["code"]}" selected' in form
    code = "ВР-Э2"
    svc.placements.verify(BOOK["code"], BOOK["start"], BOOK["end"], "Катя", TODAY)
    data = {**BOOK, "code":code}
    blocked = katya.post("/placements/save", data=data)
    assert blocked.status_code == 409 and f'value="{code}" selected' in blocked.text
    svc.placements.verify(code, BOOK["start"], BOOK["end"], "Катя", TODAY, 1)
    saved = katya.post("/placements/save", data=data)
    assert saved.status_code == 200 and "ВЕЕР Молл · экран в атриуме" in saved.text.split('class="reg-receipt"')[1].split("</section>")[0]
    assert svc.placements.entries(BOOK["code"]) == []
    booked, = svc.placements.entries(code)
    edit = katya.get("/placements", params={"code":code, "edit":booked["id"]}).text
    form = edit.split('action="/placements/save">', 1)[1].split("</form>", 1)[0]
    assert 'type="hidden" name="code"' in form and "Где бронируем" not in form
