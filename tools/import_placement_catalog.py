"""Импорт нормализованных носителей из материалов Кати. Сверки, брони и цены живут отдельно."""
import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


def import_places(database: Path, inventory: Path) -> tuple[int, int]:
    rows = json.loads(inventory.read_text())
    added = 0
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for code, row in rows.items():
            if (not re.fullmatch(r"[А-ЯЁA-Z0-9]+(?:-[А-ЯЁA-Z0-9]+)+", code) or row["code"] != code
                    or len(code) > 24 or row["medium"] not in {"static", "screen"}
                    or not 3 <= len(row["title"]) <= 120 or not 1 <= len(row["venue"]) <= 80):
                raise ValueError(f"Проверьте данные носителя {code}")
            existing = conn.execute("SELECT venue,medium FROM placement_places WHERE code=?", (code,)).fetchone()
            if existing:
                if existing != (row["venue"], row["medium"]):
                    raise ValueError(f"Код уже относится к другому носителю: {code}")
                continue
            conn.execute("INSERT INTO placement_places(code,title,venue,medium) VALUES(?,?,?,?)",
                         (code, row["title"], row["venue"], row["medium"]))
            added += 1
    return added, len(rows) - added


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("inventory", type=Path)
    args = parser.parse_args()
    added, known = import_places(args.database, args.inventory)
    print(f"Добавлено носителей: {added}. Совпали по коду: {known}.")

