"""Файлы рекламы, доступные сотруднику после личного входа в реестр."""
import json
import re
from datetime import date
from html import escape
from itertools import groupby
from urllib.parse import urlencode

from fastapi.responses import FileResponse, Response


def file_list(folder, admin):
    path = folder / "index.json"
    if not path.is_file():
        return []
    return [item for item in json.loads(path.read_text()) if admin or not item.get("admin_only")]


def download(folder, key, files):
    for item in files:
        if item["id"] == key and re.fullmatch(r"[0-9a-f]{32}\.(pdf|docx|xlsx|pptx|csv|jpg|jpeg|png)", item["file"]):
            path = folder / item["file"]
            if path.is_file():
                return FileResponse(path, filename=item["name"], headers={"Cache-Control": "private, no-store",
                                                                          "X-Content-Type-Options": "nosniff"})
    return Response(status_code=404)


def library(files):
    body = ['<section style="min-width:0;overflow-wrap:anywhere"><a href="/placements">← К рекламным местам</a><h1>Материалы по рекламе</h1>',
            '<p>Прайсы, фотографии, требования к макетам и исходный список мест. Даты брони проверяйте в календаре.</p>']
    for group, items in groupby(sorted(files, key=lambda x: (x["group"], x["name"])), key=lambda x: x["group"]):
        gallery = group.startswith("Фото и схемы")
        body.append(f'<details><summary>{escape(group)}</summary><ul>' if gallery else f'<h2>{escape(group)}</h2><ul>')
        for item in items:
            query = escape(urlencode({"view": "materials", "file": item["id"]}))
            body.append(f'<li><a href="/placements?{query}" download>{escape(item["name"])}</a></li>')
        body.append('</ul></details>' if gallery else '</ul>')
    return "".join(body) + "</section>"


def source_note(folder, code):
    path = folder / "inventory.json"
    if not code or not path.is_file():
        return ""
    item = json.loads(path.read_text()).get(code)
    if not item:
        return ""
    fields = [f'Код в исходном реестре — {escape(item["gid"])}']
    if item["status"]:
        fields.append(f'статус в файле — «{escape(item["status"])}»')
    if item["until"]:
        fields.append("занято до " + date.fromisoformat(item["until"]).strftime("%d.%m.%Y"))
    return '<p class="muted">' + ', '.join(fields) + '. Актуальные даты показывает сверка в календаре.</p>'

