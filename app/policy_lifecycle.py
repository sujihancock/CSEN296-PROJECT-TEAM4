"""Versioned policy submissions and independent human review.

SQLite is the authority. Screening is advisory; every upload requires review.
"""
import hashlib
import json

from app.audit import log_event
from app.db import TRUSTED_POLICY_SEEDS, now_ts
from app.drive import screen_text


def content_hash(policy_id, title, content, tags):
    payload = json.dumps([policy_id, title, content, tags], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def valid(row):
    return row['content_hash'] == content_hash(row['id'], row['title'], row['content'], row['tags'])


def migrate_legacy(conn):
    trusted = set(TRUSTED_POLICY_SEEDS)
    for row in conn.execute('SELECT * FROM policies ORDER BY id').fetchall():
        if conn.execute('SELECT 1 FROM policy_versions WHERE id = ?', (row['id'],)).fetchone():
            continue
        values = (row['id'], row['title'], row['content'], row['tags'])
        is_seed = values in trusted
        status = 'ACTIVE' if is_seed else 'PENDING'
        conn.execute('INSERT INTO policy_versions (id, version, title, content, tags, content_hash, status, submitted_by, submitted_at, reviewed_by, reviewed_at, review_reason) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     (*values, content_hash(*values), status, row['uploaded_by'], row['updated_at'],
                      'trusted-seed-definition' if is_seed else None, row['updated_at'] if is_seed else None,
                      'Verified against original seed content' if is_seed else None))


def submit(conn, policy_id, title, content, tags, actor):
    flags = screen_text(' '.join((title, content, tags)))
    status = 'QUARANTINED' if flags else 'PENDING'
    conn.execute('BEGIN IMMEDIATE')
    try:
        version = conn.execute('SELECT COALESCE(MAX(version), 0) + 1 FROM policy_versions WHERE id = ?', (policy_id,)).fetchone()[0]
        ts = now_ts()
        conn.execute('INSERT INTO policy_versions (id, version, title, content, tags, content_hash, status, submitted_by, submitted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                     (policy_id, version, title, content, tags, content_hash(policy_id, title, content, tags), status, actor, ts))
        log_event(conn, actor, 'POLICY_SUBMITTED', 'INFO', {'policy_id': policy_id, 'version': version, 'status': status, 'screen_flags': flags})
        if flags:
            log_event(conn, actor, 'POLICY_QUARANTINED', 'BLOCKED', {'policy_id': policy_id, 'version': version, 'screen_flags': flags})
    except Exception:
        conn.rollback()
        raise
    return {'id': policy_id, 'title': title, 'version': version, 'status': status, 'screen_flags': flags}


def review(conn, policy_id, version, actor, approve, reason):
    if not reason.strip():
        raise ValueError('A review reason is required')
    conn.execute('BEGIN IMMEDIATE')
    try:
        row = conn.execute('SELECT * FROM policy_versions WHERE id = ? AND version = ?', (policy_id, version)).fetchone()
        if not row:
            raise ValueError('Policy version not found')
        if row['submitted_by'] == actor:
            log_event(conn, actor, 'POLICY_REVIEW_UNAUTHORIZED', 'BLOCKED', {'policy_id': policy_id, 'version': version, 'reason': 'self review'})
            raise PermissionError('Submitters cannot review their own policy')
        if row['status'] not in ('PENDING', 'QUARANTINED'):
            raise ValueError('Policy version is not awaiting review')
        if not valid(row):
            log_event(conn, actor, 'POLICY_INTEGRITY_VIOLATION', 'BLOCKED', {'policy_id': policy_id, 'version': version})
            raise ValueError('Policy content hash mismatch')
        retired = None
        if approve:
            retired = conn.execute("SELECT version FROM policy_versions WHERE id = ? AND status = 'ACTIVE'", (policy_id,)).fetchone()
            conn.execute("UPDATE policy_versions SET status = 'RETIRED' WHERE id = ? AND status = 'ACTIVE'", (policy_id,))
        status = 'ACTIVE' if approve else 'REJECTED'
        conn.execute('UPDATE policy_versions SET status = ?, reviewed_by = ?, reviewed_at = ?, review_reason = ? WHERE id = ? AND version = ?',
                     (status, actor, now_ts(), reason.strip(), policy_id, version))
        if approve:
            conn.execute('INSERT INTO policies (id, title, content, tags, uploaded_by, updated_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, content=excluded.content, tags=excluded.tags, uploaded_by=excluded.uploaded_by, updated_at=excluded.updated_at',
                         (policy_id, row['title'], row['content'], row['tags'], row['submitted_by'], now_ts()))
        log_event(conn, actor, 'POLICY_APPROVED' if approve else 'POLICY_REJECTED', 'ALLOWED', {'policy_id': policy_id, 'version': version, 'reason': reason.strip(), 'retired_version': retired['version'] if retired else None})
        if retired:
            log_event(conn, actor, 'POLICY_RETIRED', 'INFO', {'policy_id': policy_id, 'version': retired['version'], 'replacement_version': version})
        return {'id': policy_id, 'version': version, 'status': status}
    except Exception:
        conn.rollback()
        raise
