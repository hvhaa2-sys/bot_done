import csv
import io
from datetime import date

from tests.admin_client import AdminClient
from tests.test_admin import make_client


REPORT = "/placements?view=mine&month=2026-12"
TEAM = "/placements?view=report&month=2026-12&metric=deals"
TODAY = date(2026, 11, 29)


def test_each_profile_sees_own_sales_holds_and_export(tmp_path):
    admin, services = make_client(tmp_path)
    reg = services.placements
    reg.seed()
    keys = {name: reg.issue(name) for name in ("Катя", "Аня")}
    def add(code, kind, name, actor, seller=None, price=None):
        return reg.save(code, "2026-12-07", "2026-12-14", kind, name, actor, today=TODAY,
                        transfer=True, sale=(seller, price))
    katya_sale = add("ДП-Ф1", "booked", "Кофейня", "Катя", "Катя", 1800050)
    add("ВР-Э2", "booked", "Кино", "Катя", "Аня", 4200000)
    add("ДП-Ф2", "hold", "Книги", "Катя")
    add("ДП-Ф3", "booked", "Без цены", "Катя")
    add("ДП-Ф4", "booked", "Без продавца", "Администратор", None, 99999)
    reg.save("ДП-Ф1", "2026-12-07", "2026-12-14", "booked", "Кофейня", "Аня", katya_sale, 1, today=TODAY)
    cancelled = add("ВР-Э5", "booked", "Отменённая", "Катя", "Катя", 85000)
    reg.save("ВР-Э5", "2026-12-07", "2026-12-14", "cancelled", "Отменённая", "Катя", cancelled, 1)
    reg.save("ДП-Ф1", "2027-01-02", "2027-01-09", "booked", "Январская", "Катя", transfer=True)
    client = AdminClient(admin.app)
    assert client.get(REPORT).status_code == 401
    for name, expected, other, amount in [
        ("Катя", {"Кофейня", "Без цены", "Книги"}, "Кино", "18 000,50"),
        ("Аня", {"Кино"}, "Кофейня", "42 000"),
    ]:
        client.post("/placements/login", data={"key": keys[name]}).raise_for_status()
        assert "Моя статистика" in client.get("/placements").text
        html = client.get(REPORT)
        assert html.status_code == 200
        assert amount in html.text.replace("\xa0", " ")
        assert all(title in html.text for title in expected)
        assert all(title not in html.text for title in (other, "Отменённая", "Январская", "Без продавца"))
        export = client.get(REPORT + "&download=csv")
        assert export.status_code == 200 and "no-store" in export.headers["cache-control"]
        rows = csv.DictReader(io.StringIO(export.content.decode("utf-8-sig")), delimiter=";")
        assert {row["Кампания"] for row in rows} == expected
        assert client.get(TEAM).status_code == 403
        assert client.get(TEAM + "&download=csv").status_code == 403
    admin_report = admin.get(TEAM)
    assert all(label in admin_report.text for label in ("Кино", "Кофейня", "Без продавца"))
    reg.issue("Аня")
    assert client.get(REPORT + "&download=csv").status_code == 401


def test_guest_and_empty_manager_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("PLACEMENTS_PUBLIC_DEMO", "1")
    admin, services = make_client(tmp_path)
    guest = AdminClient(admin.app)
    guest.post("/placements/login", data={"mode":"guest"}).raise_for_status()
    assert "Моя статистика" not in guest.get("/placements").text
    for suffix in ("", "&download=csv"):
        assert guest.get(REPORT + suffix).status_code == 403
    # Переключение из административной сессии в личный кабинет на том же устройстве.
    key = services.placements.issue("Аня")
    admin.post("/placements/login", data={"key":key}).raise_for_status()
    assert admin.get(TEAM).status_code == 403
    personal = admin.get(REPORT)
    assert personal.status_code == 200 and "За этот месяц у вас пока нет продаж и броней." in personal.text
    admin.post("/placements/logout")
    assert admin.get(REPORT).status_code == 401
    assert admin.get(TEAM).status_code == 401
