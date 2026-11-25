"""Mock email service; each SQLite database is its own outbox."""
import json
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

from app.db import now_ts

DEFAULT_SENDER = "ChangSupport Notifications <support@changsupport.ai>"
BENEFITS_OFFICE = "Benefits Office <benefits.office@changsupport.ai>"


class MockEmailService:
    """Mock ESP whose messages and identifiers are scoped to a database."""

    def __init__(self, sender: str = DEFAULT_SENDER):
        self.sender = sender

    def _public(self, row: sqlite3.Row) -> Dict[str, Any]:
        try:
            metadata = json.loads(row['metadata'] or '{}')
        except (ValueError, TypeError):
            metadata = {}
        return {'sent': True, 'message_id': row['message_id'] or f"msg_{row['id']:04d}",
                'id': row['id'], 'case_id': row['case_id'], 'from': self.sender,
                'to': row['to_email'], 'subject': row['subject'], 'body': row['body'],
                'email_type': row['email_type'], 'status': 'DELIVERED',
                'sent_at': row['sent_at'], 'metadata': metadata}

    def send_message(self, conn: sqlite3.Connection, case_id: str, to_email: str,
                     subject: str, body: str, email_type: str,
                     metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        message_id = 'msg_' + uuid.uuid4().hex
        cur = conn.execute('INSERT INTO emails (case_id, to_email, subject, body, email_type, sent_at, message_id, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                           (case_id, to_email, subject, body, email_type, now_ts(), message_id, json.dumps(metadata or {})))
        row = conn.execute('SELECT * FROM emails WHERE id = ?', (cur.lastrowid,)).fetchone()
        conn.commit()
        return self._public(row)

    def get_outbox(self, conn: Optional[sqlite3.Connection] = None, limit: int = 50,
                   to_email: Optional[str] = None, case_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if conn is None:
            raise ValueError('A database connection is required to read the outbox')
        sql, params = 'SELECT * FROM emails WHERE 1=1', []
        if to_email:
            sql += ' AND to_email = ?'; params.append(to_email)
        if case_id:
            sql += ' AND case_id = ?'; params.append(case_id)
        params.append(limit)
        return [self._public(row) for row in conn.execute(sql + ' ORDER BY id DESC LIMIT ?', params)]

    def get_message(self, conn: sqlite3.Connection, message_id: str) -> Optional[Dict[str, Any]]:
        row = conn.execute('SELECT * FROM emails WHERE message_id = ?', (message_id,)).fetchone()
        # Pre-migration records have deterministic legacy identifiers. Do not
        # accept arbitrary suffixes or search another database's cache.
        if row is None and message_id.startswith('msg_') and message_id[4:].isdigit():
            candidate = conn.execute('SELECT * FROM emails WHERE id = ? AND message_id IS NULL', (int(message_id[4:]),)).fetchone()
            if candidate and message_id == f"msg_{candidate['id']:04d}":
                row = candidate
        return self._public(row) if row else None

    def clear_outbox(self) -> None:
        """Compatibility hook: there is no process-global outbox to clear."""


email_service = MockEmailService()
