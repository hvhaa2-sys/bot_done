import json
import re
from datetime import date, datetime

from tests.admin_client import AdminClient
from tests.test_admin import make_client
from tests.test_placements import login_editor


def test_paper_review_only_verifies_selected_dates_and_preserves_audit(tmp_path, monkeypatch):
    admin, services = make_client(tmp_path)
    today = date(2026, 11, 29)
    monkeypatch.setattr(services, "local_now", lambda: datetime.combine(today, datetime.min.time()))
    reg = services.placements
    mall, code = "ВЕЕР Молл", "ВМ-ФЛ08-А"
    reg.add(code, mall + " · Флаги, место №8 · " + code, mall)
    folder = tmp_path / "placement_materials"
    folder.mkdir()
    (folder / "inventory.json").write_text(json.dumps({code: dict(venue=mall, gid="test-8", status="Продано", until="2026-12-05")}))
    katya, anna = login_editor(admin, "Катя"), login_editor(admin, "Аня")
    anon = AdminClient(admin.app)
    base = dict(code=code, venue=mall, month="2026-12")
    path = "/placements/review"
    def page(user):
        return user.get("/placements", params={**base, "view": "review"})
    def slots(day):
        d = date(2026, 12, day)
        return reg.free_slots(code, d, d, today)
    assert page(anon).status_code == 401
    assert "Сверка с листком" in katya.get("/placements").text
    key = re.search(r'name="request_key" value="([^"]+)"', page(katya).text)[1]
    assert 'name="start" required value=""' in page(katya).text
    period = dict(**base, start="2026-12-01", end="2026-12-21", action="verify")
    assert katya.post(path, data=period).status_code == 400
    assert katya.post(path, data={**period, "confirmed":"1"}).status_code == 400
    assert katya.post(path, data={**base, "action":"skip"}).status_code == 200
    assert "Пропущено" in page(anna).text and slots(1) is None
    assert anna.post(path, data={**base, "action":"resume"}).status_code == 200
    sale = dict(**base, action="book", kind="booked", reference="Бумажная кампания", start="2026-12-01",
                end="2026-12-05", request_key=key)
    assert katya.post(path, data=sale).status_code == 200
    assert katya.post(path, data=sale).status_code == 200
    assert anna.post(path, data={**sale, "request_key":"another_request_key_8"}).status_code == 400
    assert slots(1) is None and len(reg.entries(code)) == 1
    assert katya.post(path, data={**period, "confirmed":"1"}).status_code == 200
    assert slots(1) == 0 and slots(17) == 1 and slots(22) is None

    client = dict(view="client", code=code, start="2026-12-17", end="2026-12-19")
    form = katya.get("/placements", params=client).text
    assert 'name="transfer"' not in form and 'value="2026-12-17"' in form
    save = dict(**client, reference="Заявка из MAX", kind="hold", request_key="manager_request_123")
    assert katya.post("/placements/save", data=save).status_code == 200
    assert slots(17) == 0
    assert anna.post("/placements/save", data={**save, "request_key":"colleague_request_123", "transfer":"1"}).status_code == 409
    assert anna.post("/placements/save", data={**save, "start":"2026-12-23", "end":"2026-12-24",
                                              "transfer":"1", "request_key":"out_of_range_key1"}).status_code == 409
    entry = next(r for r in reg.entries(code) if r["reference"] == save["reference"])
    edit = {**save, "entry_id":entry["id"], "start":"2026-12-20", "end":"2026-12-21", "revision":1}
    assert anna.post("/placements/save", data=edit).status_code == 200
    assert slots(17) == 1 and slots(20) == 0
    assert katya.post("/placements/save", data={**edit, "kind":"cancelled", "revision":2}).status_code == 200
    assert slots(20) == 1
    history = anna.get("/placements", params={**base, "edit":entry["id"]}).text
    assert all(x in history for x in ("Создание · Катя", "Перенос · Аня", "Отмена · Катя", "17.12.2026", "20.12.2026"))
    assert len(reg.history(entry["id"])) == 3

