import csv
import io
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from app import db as D
from app.pilot_report import pilot_rows, week_bounds
from tests.test_admin_workplace import setup


def test_selected_weeks_medians_privacy_and_csv(tmp_path):
    client, svc, _ = setup(tmp_path)
    db = svc.db
    zone = ZoneInfo("Asia/Yekaterinburg")
    _, _, lo, hi = week_bounds("2026-W48", "2026-W48", datetime.now(zone))
    for i, status in enumerate((D.SENT_AUTO, D.DRAFT_SENT, D.DRAFT_EDITED, D.DRAFT_REJECTED,
                                D.ESCALATED, D.ESCALATED, D.WATCH, D.SANDBOX)):
        reason = "stop_topic:частный текст" if i == 4 else "частный текст"
        idx = db.log_dialog(connection_id="tg:1", chat_id=1001, question="Секретный вопрос",
                            answer="Личный ответ", decision="escalate" if status == D.ESCALATED else "answer",
                            reason=reason, confidence=1, status=status, sources=[], latency_ms=42, mode="draft",
                            received_at=lo)
        if i < 3:
            with db.conn:
                db.conn.execute("UPDATE dialogs SET reply_after_s=? WHERE id=?", ((12, 85, 40)[i], idx))
    for chat, moment, role in [(10, lo-20, "client"), (10, lo+9, "client"), (10, lo+10, "manager"),
                               (11, lo, "client"), (11, lo+1, "client"), (11, lo+20, "manager"),
                               (12, hi-8, "client"), (12, hi+42, "manager")]:
        db.observe_message(connection_id="tg:1", chat_id=chat, message_id=int(moment), role=role,
                           text="Секретное сообщение", sent_at=moment)
    rows = pilot_rows(db, lo, hi)
    assert [v for _, v in rows[:6]] == [7, 1, 1, 1, 1, 2]
    assert [v for _, v in rows[-2:]] == [35, 40]
    assert sorted(v for _, v in rows[6:-2]) == [1, 1]
    query = "?start=2026-W48&end=2026-W48"
    page = client.get("/pilot" + query).text
    response = client.get("/pilot.csv" + query)
    assert response.status_code == 200
    data = list(csv.reader(io.StringIO(response.text)))[1:]
    assert data == [["2026-W48", "2026-W48", label, str(value)] for label, value in rows]
    for label, value in rows:
        assert f"<td>{escape(label)}</td><td>{value}</td>" in page
    for secret in ("Личный ответ", "Секретный вопрос", "Секретное сообщение", "частный текст"):
        assert secret not in page + response.text
    assert "Данных пока нет" in client.get("/pilot?start=2026-W40").text
    assert client.get("/pilot?start=2026-W49&end=2026-W48").status_code == 422


def test_empty_report_and_measured_delivery(tmp_path, monkeypatch):
    import asyncio
    import time

    client, svc, _ = setup(tmp_path)
    assert "Данных пока нет" in client.get("/pilot").text
    now = time.time()
    idx = svc.db.log_dialog(connection_id="tg:1", chat_id=3, question="q", answer="a", decision="answer",
                            reason="", confidence=1, status=D.DRAFT_PENDING, sources=[], latency_ms=1000,
                            mode="draft", received_at=now-40)
    monkeypatch.setattr(time, "time", lambda: now)
    assert asyncio.run(svc.decide_draft(idx, "send")) == "sent"
    assert svc.db.get_dialog(idx)["reply_after_s"] == 40
    monkeypatch.setattr(time, "time", lambda: now+30)
    svc.db.record_delivery(idx)
    assert svc.db.get_dialog(idx)["reply_after_s"] == 40
    client.cookies.clear()
    assert "Медиана ожидания" not in client.get("/pilot").text
    assert "Показатель,Значение" not in client.get("/pilot.csv").text


def test_both_transports_measure_from_client_message(tmp_path, monkeypatch):
    import time
    from tests import test_max as mx
    from tests import test_telegram as tg

    for adapter in ("max", "telegram"):
        directory = tmp_path / adapter
        directory.mkdir()
        if adapter == "max":
            services, bot, _ = mx.env.__wrapped__(directory)
            mx.connect(bot)
            monkeypatch.setattr(services, "auto_allowed", lambda: True)
            services.db.set_mode("auto", connection_id=mx.CONN)
            mx.feed(bot, mx.message("Какие требования к макету?", age_s=30))
        else:
            services, dp, bot, _ = tg.env.__wrapped__(directory)
            tg.connect(dp, bot)
            monkeypatch.setattr(services, "auto_allowed", lambda: True)
            services.db.set_mode("auto", connection_id=tg.CONN)
            event = tg.client_message("Какие требования к макету?")
            event["business_message"]["date"] = int(time.time()) - 30
            tg.feed(dp, bot, event)
        row = services.db.recent_dialogs(1)[0]
        assert row["status"] == D.SENT_AUTO and 29 <= row["reply_after_s"] < 40
