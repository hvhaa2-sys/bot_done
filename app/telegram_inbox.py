"""Очередь текстовых вопросов Telegram Business и их повторных доставок."""
from __future__ import annotations

import time

from .core.pii import mask_pd


class TelegramInbox:
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS telegram_inbox (
                connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL, mid INTEGER NOT NULL,
                text TEXT NOT NULL, mode TEXT NOT NULL, sent_at REAL NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', dialog_id INTEGER,
                PRIMARY KEY(connection_id,chat_id,mid));
            CREATE INDEX IF NOT EXISTS telegram_pending ON telegram_inbox(state,connection_id,chat_id);
            CREATE TRIGGER IF NOT EXISTS telegram_disable_queue AFTER UPDATE ON connections
            WHEN NEW.mode IN ('off','observe') OR NEW.approved=0 OR NEW.enabled=0 BEGIN
                UPDATE telegram_inbox SET text='',state='done'
                WHERE connection_id=NEW.id AND state='pending';
            END;
            CREATE TRIGGER IF NOT EXISTS telegram_remove_queue AFTER DELETE ON connections BEGIN
                DELETE FROM telegram_inbox WHERE connection_id=OLD.id;
            END;
        """)

    def put(self, key, mid, text, mode, sent_at):
        with self.conn:
            self.conn.execute("DELETE FROM telegram_inbox WHERE state='done' AND sent_at<?", (time.time()-172800,))
            return self.conn.execute(
                """INSERT INTO telegram_inbox(connection_id,chat_id,mid,text,mode,sent_at)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(connection_id,chat_id,mid) DO NOTHING""",
                (*key, mid, mask_pd(text), mode, sent_at)).rowcount == 1

    def edit(self, key, mid, text):
        with self.conn:
            self.conn.execute("""UPDATE telegram_inbox SET text=? WHERE connection_id=? AND chat_id=?
                                 AND mid=? AND state='pending'""", (mask_pd(text), *key, mid))

    def pending(self, key):
        return self.conn.execute("""SELECT mid,text,mode,sent_at FROM telegram_inbox
                                   WHERE connection_id=? AND chat_id=? AND state='pending' ORDER BY mid""", key).fetchall()

    def keys(self):
        return self.conn.execute("""SELECT DISTINCT connection_id,chat_id FROM telegram_inbox
                                   WHERE state='pending'""").fetchall()

    def active(self, key, mids):
        return self.conn.execute("""SELECT 1 FROM telegram_inbox WHERE connection_id=? AND chat_id=?
                                    AND mid=? AND state!='done'""", (*key, mids[0])).fetchone() is not None

    def mark_delivery(self, key, mids, dialog_id):
        # Вызывается внутри той же транзакции, которая создаёт диалог.
        self.conn.executemany("""UPDATE telegram_inbox SET state='delivery',dialog_id=?,text=''
                                 WHERE connection_id=? AND chat_id=? AND mid=? AND state='pending'""",
                              ((dialog_id, *key, mid) for mid in mids))

    def finish(self, key, mids):
        with self.conn:
            self.conn.executemany("""UPDATE telegram_inbox SET state='done',text=''
                                     WHERE connection_id=? AND chat_id=? AND mid=?""",
                                  ((*key, mid) for mid in mids))

    def reconcile_delivery(self, key=None):
        # Telegram не даёт ключа идемпотентности для sendMessage. После сбоя
        # сохраняем вопрос для проверки менеджером, не повторяем отправку клиенту.
        condition = "state='delivery'"
        if key is not None:
            condition += " AND connection_id=? AND chat_id=?"
        with self.conn:
            self.conn.execute(f"""UPDATE dialogs SET status='escalated',reason='telegram_delivery_unknown'
                                  WHERE status='sent_auto' AND id IN
                                  (SELECT dialog_id FROM telegram_inbox WHERE {condition})""", key or ())
            self.conn.execute(f"UPDATE telegram_inbox SET state='done',text='' WHERE {condition}", key or ())
