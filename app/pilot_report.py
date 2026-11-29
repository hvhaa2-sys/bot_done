"""Агрегаты пилота по неделе первого сообщения клиента, в местном времени."""
from __future__ import annotations

import csv
import io
import statistics
from collections import Counter
from datetime import date, datetime, time, timedelta

from . import db as D
from .channels.flow import REASONS, human_reason


def week_bounds(start: str, end: str, now: datetime):
    """Понедельник первой недели и исключённая правая граница последней."""
    current = now.date().strftime("%G-W%V")
    first = date.fromisoformat((start or end or current) + "-1")
    last = date.fromisoformat((end or start or current) + "-1")
    if first.weekday() or last.weekday() or last < first:
        raise ValueError("Проверьте порядок недель.")
    bounds = [datetime.combine(day, time.min, now.tzinfo).timestamp() for day in (first, last + timedelta(days=7))]
    return first.strftime("%G-W%V"), last.strftime("%G-W%V"), *bounds


def pilot_rows(db: D.Database, lo: float, hi: float) -> list[tuple[str, int | float | None]]:
    statuses, reasons = Counter(), Counter()
    delivery = []
    for row in db.conn.execute(
        """SELECT status, decision, reason, reply_after_s FROM dialogs
           WHERE COALESCE(received_at, created_at)>=? AND COALESCE(received_at, created_at)<? AND status!=?""",
        (lo, hi, D.SANDBOX),
    ):
        status = row["status"]
        statuses[status] += 1
        if status == D.ESCALATED or row["decision"] == "escalate" and status != D.WATCH:
            key = (row["reason"] or "").partition(":")[0]
            reason = human_reason(key) if key in REASONS else "Другая причина"
            reasons[reason] += 1
        if status in (D.SENT_AUTO, D.DRAFT_SENT, D.DRAFT_EDITED) and row["reply_after_s"] is not None:
            delivery.append(row["reply_after_s"])

    # Как в watch_question / watch_reply: куски до первого ответа составляют одно обращение.
    # Сначала находим границы по всей переписке, затем выбираем неделю начала ожидания.
    waits = db.conn.execute("""
        WITH messages AS (
            SELECT connection_id, chat_id, id, role, sent_at,
                   LAG(role) OVER (PARTITION BY connection_id, chat_id ORDER BY sent_at, id) AS previous
            FROM observed_messages
        ), turns AS (
            SELECT role, sent_at, LEAD(sent_at) OVER (PARTITION BY connection_id, chat_id ORDER BY sent_at, id) AS next_at
            FROM messages WHERE previous IS NULL OR role!=previous
        )
        SELECT next_at-sent_at FROM turns WHERE role='client' AND sent_at>=? AND sent_at<? AND next_at IS NOT NULL
    """, (lo, hi))
    observation = [r[0] for r in waits]

    def median(samples):
        return round(statistics.median(samples), 1) if samples else None

    return [
        ("Всего обращений клиентов", statuses.total()),
        ("Бот ответил сам", statuses[D.SENT_AUTO]),
        ("Черновик отправлен без правки", statuses[D.DRAFT_SENT]),
        ("Черновик отправлен с правкой", statuses[D.DRAFT_EDITED]),
        ("Черновик пропущен", statuses[D.DRAFT_REJECTED]),
        ("Передано менеджеру", reasons.total()),
        *[(f"Передано менеджеру — {name}", count) for name, count in sorted(reasons.items())],
        ("Медиана ожидания в наблюдении, с", median(observation)),
        ("Медиана ожидания с ботом, с", median(delivery)),
    ]


def report_csv(rows, start: str, end: str) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(("Первая неделя", "Последняя неделя", "Показатель", "Значение"))
    writer.writerows((start, end, label, value) for label, value in rows)
    return output.getvalue()
