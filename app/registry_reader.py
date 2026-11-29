"""Приватное чтение доступности через Unix-сокет. Имена клиентов и суммы сюда не попадают."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI

from .placements import Placements


def local_today():
    return datetime.now(ZoneInfo("Asia/Yekaterinburg")).date()


def reader_app(path: Path):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    uri = path.resolve().as_uri() + "?mode=ro"

    @app.get("/places")
    def places():
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT code,title,venue,medium FROM placement_places ORDER BY title")]

    @app.get("/availability")
    def availability(code: str, first: date, last: date):
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            return Placements._period_options(db, code, first, last, local_today())

    return app


def from_environment():
    return reader_app(Path(os.environ["REGISTRY_DB"]))


class RegistryReader:
    def __init__(self, socket: str):
        self.socket = socket

    def _get(self, url, **params):
        try:
            with httpx.Client(transport=httpx.HTTPTransport(uds=self.socket), base_url="http://registry",
                              timeout=2, trust_env=False) as client:
                response = client.get(url, params=params)
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise sqlite3.OperationalError("Нет ответа реестра") from error

    def places(self):
        return self._get("/places")

    def period_options(self, code, first, last, today):
        free, alternative = self._get("/availability", code=code, first=first.isoformat(), last=last.isoformat())
        return free, tuple(map(date.fromisoformat, alternative)) if alternative else None
