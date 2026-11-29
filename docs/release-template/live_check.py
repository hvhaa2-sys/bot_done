"""Проверка после переключения образа. Открываем базу только на чтение."""
import os
import sqlite3
from contextlib import closing
from pathlib import Path

path = Path(os.environ.get("DB_PATH", "/app/data/app.db")).resolve()
with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
    assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    for name in ("connections", "dialogs", "telegram_inbox"):
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()
