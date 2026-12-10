"""Действия менеджера в реестре через его сайт (код реестра из main = закрытый пилот Кати).

Запуск: PYTHONPATH=<registry-src> python registry_ops.py '<json>'. База — синтетическая копия каталога, не рабочая.
"""
import json
import os
import re
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app import config

config._load_dotenv = lambda *_: None  # никаких .env: только переменные контейнера
from app.admin import create_app  # noqa: E402
from app.services import Services  # noqa: E402

op = json.loads(sys.argv[1])
db = Path(op["db"])
work = db.parent
settings = replace(config.Settings.load(), db_path=db, kb_dir=Path(os.environ["REG_KB"]), llm_provider="mock",
                   admin_token="e2e-admin", max_bot_token="", telegram_bot_token="", exam_files="")
assert not settings.telegram_bot_token and not settings.max_bot_token
svc = Services(settings)
svc.local_now = lambda: datetime(2026, 11, 29, 21)
app = create_app(svc)
headers = {"Origin": "http://testserver"}
keys_file = work / "editor-keys.json"


def editor(name):
    client = TestClient(app, headers=headers)
    keys = json.loads(keys_file.read_text())
    response = client.post("/placements/login", data={"key": keys[name]})
    assert response.status_code == 200, (name, response.status_code)
    return client


def rows(code):
    return [{"id": r["id"], "kind": r["kind"], "starts": r["starts"], "ends": r["ends"], "revision": r["revision"],
             "reference": r["reference"]} for r in svc.placements.entries(code)]


def message(response):
    text = re.sub(r"<[^>]+>", " ", response.text)
    found = re.search(r"(Эта форма[^.]*\.|[^.]*(?:занят|не хватает|нет свободн|сверьте|уже перенесли|конфликт)[^.]*\.)", text, re.I)
    return found.group(0).strip()[:200] if found else ""


action = op["action"]
result = {"action": action}
if action == "init":
    admin = TestClient(app, headers=headers)
    admin.cookies.set("admin_token", "e2e-admin")
    for place in json.loads(Path(op["places"]).read_text()):
        title = place["title"]
        svc.placements.add(place["code"], title, place["venue"], place["medium"])
    keys = {}
    for name in ("Катя", "Менеджер 2"):
        issued = admin.post("/placements/issue", data={"name": name})
        keys[name] = re.search(r"<code>([A-Za-z0-9_-]+)</code>", issued.text)[1]
    keys_file.write_text(json.dumps(keys, ensure_ascii=False))
    result["places"] = len(svc.placements.places())
elif action == "verify":
    response = editor(op.get("as", "Катя")).post("/placements/verify", data={
        "code": op["code"], "start": op["start"], "end": op["end"], **({"capacity": op["capacity"]} if "capacity" in op else {})})
    result.update(http=response.status_code, note=message(response))
elif action == "save":
    client = editor(op.get("as", "Катя"))
    data = {"code": op["code"], "start": op["start"], "end": op["end"], "kind": op["kind"],
            "reference": op.get("reference", "Тестовая кампания"), "request_key": op.get("key", os.urandom(12).hex())}
    if op.get("entry") == "latest":
        latest = max(rows(op["code"]), key=lambda r: r["id"])
        data.update(entry_id=latest["id"], revision=latest["revision"], reference=latest["reference"])
        data.pop("request_key")
    else:
        data["view"] = "client"  # менеджер пришёл по ссылке «Открыть бронь в реестре» из карточки
    response = client.post("/placements/save", data=data, follow_redirects=False)
    result.update(http=response.status_code, note=message(response))
elif action == "snapshot":
    pass
result["rows"] = rows(op["code"]) if "code" in op else []
print(json.dumps(result, ensure_ascii=False))
