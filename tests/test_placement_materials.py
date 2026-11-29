import json

import pytest

from app.placements import Placements
from tests.admin_client import AdminClient
from tests.test_admin import make_client
from tests.test_placements import login_editor
from tools.import_placement_catalog import import_places


def test_documents_respect_registry_profile(tmp_path):
    admin, services = make_client(tmp_path)
    folder = tmp_path / "placement_materials"
    folder.mkdir()
    staff, private = "1" * 32, "2" * 32
    docs = [{"id": key, "name": name, "group": "ДЕПО", "file": key + ".pdf", "admin_only": only}
            for key, name, only in [(staff, "Рекламные места.pdf", False), (private, "Исходные записи.pdf", True)]]
    for doc in docs:
        (folder / doc["file"]).write_bytes(b"test")
    (folder / "index.json").write_text(json.dumps(docs))
    path = "/placements?view=materials"
    editor = login_editor(admin, "Катя")
    assert "Рекламные места.pdf" in editor.get(path).text and "Исходные записи.pdf" not in editor.get(path).text
    assert editor.get(path + "&file=" + staff).content == b"test"
    assert editor.get(path + "&file=" + private).status_code == 404
    assert admin.get(path + "&file=" + private).content == b"test"
    assert AdminClient(admin.app).get(path + "&file=" + staff).status_code == 401


def test_import_is_atomic_and_keeps_source_status_out_of_live_calendar(tmp_path):
    db = Placements(tmp_path / "registry.db")
    db.seed()
    src = tmp_path / "source.json"
    one = dict(code="ВМ-Т1", title="ВЕЕР Молл · Тест", venue="ВЕЕР Молл", medium="static", status="Свободно")
    src.write_text(json.dumps({one["code"]: one}))
    assert import_places(db.path, src) == (1, 0)
    assert import_places(db.path, src) == (0, 1)
    original = db.places()
    existing = next(p for p in original if p["code"] == one["code"])
    assert existing["checked_from"] is None and not db.entries(one["code"])
    second = dict(one, code="ВМ-Т2", title="ВЕЕР · Тест 2")
    src.write_text(json.dumps({second["code"]: second, one["code"]: dict(one, venue="Другой ТЦ")}))
    with pytest.raises(ValueError):
        import_places(db.path, src)
    assert db.places() == original

