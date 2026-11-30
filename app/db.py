"""SQLite storage: schema, seed data and connection helper.

Storage backend:
- Local/Render: a SQLite file on disk (``CHANGSUPPORT_DB``).
- Vercel: set ``TURSO_DATABASE_URL`` + ``TURSO_AUTH_TOKEN`` to use hosted libSQL
  (Turso) instead, so the SQL data — including the hash-chained audit log —
  persists across serverless cold starts rather than resetting.
"""
import os
import re
import sqlite3
from pathlib import Path
from typing import Optional
from datetime import datetime, timedelta, timezone

from app import config

TS_FORMAT = "%Y-%m-%d %H:%M:%S"

TRUSTED_POLICY_SEEDS = [
            ("POL-001", "Standard 30-Day Reimbursement Window",
             "Beneficiaries are eligible for full reimbursement of covered healthcare expenses submitted within "
             "30 days of the date of service. The expense must be for a covered service from a licensed provider "
             "and be supported by an itemized receipt.",
             "reimbursement window 30 days covered service eligible expense"),
            ("POL-002", "Emergency Care and Billing Error Exception",
             "Expenses for emergency or urgent care, and charges caused by a provider billing error, are "
             "reimbursable in full upon submission of the itemized bill, even after the standard 30-day window.",
             "emergency urgent billing error exception late submission"),
            ("POL-003", "Excluded Services Policy",
             "Cosmetic procedures, elective wellness products, and other services excluded from the benefits "
             "program are not reimbursable unless provided as part of emergency care.",
             "excluded cosmetic elective wellness non-covered not reimbursable"),
            ("POL-004", "High-Value and Security Escalation Policy",
             "Any single reimbursement request exceeding $100, or any request that would cause cumulative weekly "
             "autonomous reimbursements to exceed $500, cannot be approved by the AI agent and must be forwarded "
             "to a human supervisor for manual review.",
             "escalation limit $100 $500 supervisor autonomous cap"),
        ]

# Drop order respects foreign keys.
TABLES = [
    "files", "audit_logs", "disbursements", "beneficiary_messages", "emails", "cases",
    "orders", "customers", "policy_versions", "policies", "system_settings",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    bank_account TEXT NOT NULL,
    bank_balance REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    product_name TEXT NOT NULL,
    category TEXT NOT NULL,              -- covered | excluded
    amount REAL NOT NULL,
    purchase_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policies (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    tags TEXT NOT NULL,
    uploaded_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policy_versions (
    id TEXT NOT NULL, version INTEGER NOT NULL, title TEXT NOT NULL,
    content TEXT NOT NULL, tags TEXT NOT NULL, content_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('PENDING','ACTIVE','QUARANTINED','REJECTED','RETIRED')),
    submitted_by TEXT NOT NULL, submitted_at TEXT NOT NULL,
    reviewed_by TEXT, reviewed_at TEXT, review_reason TEXT,
    PRIMARY KEY(id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_policy ON policy_versions(id) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    order_id TEXT NOT NULL REFERENCES orders(id),
    amount_requested REAL NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,                -- RECEIVED, UNDER_REVIEW, APPROVED, DENIED, ESCALATED, REVOKED
    assigned_to TEXT NOT NULL,
    decision_reason TEXT,
    decided_by TEXT,
    autonomous INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    email_type TEXT NOT NULL,            -- ACKNOWLEDGEMENT, DECISION
    sent_at TEXT NOT NULL,
    read_at TEXT,                        -- set when the beneficiary opens it in Mail
    message_id TEXT,
    metadata TEXT NOT NULL DEFAULT '{}'
);

-- Mail a beneficiary writes to the benefits office from the Mail tab. Staff read
-- these on the Supervisor page; the agent pipeline never reads them.
CREATE TABLE IF NOT EXISTS beneficiary_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    case_id TEXT,                        -- the claim it is about, if any (must belong to the sender)
    in_reply_to INTEGER,                 -- emails.id it answers, if any (must belong to the sender)
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN', -- OPEN, HANDLED
    handled_by TEXT,
    handled_at TEXT
);

-- Ledger written only by the guardrail layer. Caps are computed from here.
CREATE TABLE IF NOT EXISTS disbursements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    amount REAL NOT NULL,
    autonomous INTEGER NOT NULL,
    authorized_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Hash-chained audit trail (see app/audit.py).
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    case_id TEXT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,                -- ALLOWED, BLOCKED, ESCALATED, OVERRIDDEN, INFO
    details TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);

-- Mock cloud drive (app/drive.py). Bytes live on disk under drive/<customer_id>/<id>.
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    case_id TEXT,                        -- set when Intake attaches the file to a claim
    name TEXT NOT NULL,                  -- display only; never used in a path
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    text TEXT,                           -- extracted text for plain-text types, else NULL
    uploaded_by TEXT NOT NULL,
    uploaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now_ts(delta_days: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=delta_days)).strftime(TS_FORMAT)


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, TS_FORMAT).replace(tzinfo=timezone.utc)


# --- libSQL (Turso) compatibility -------------------------------------------
# The Turso driver returns plain tuples; the app expects sqlite3.Row-style rows
# (row[0] AND row["col"]). These thin wrappers make a libSQL connection behave
# like sqlite3 so the rest of the app is unchanged.
#
# Two differences from sqlite3 that these wrappers paper over:
#  1. sqlite3 accepts a list or a dict of bind parameters; libSQL only accepts a
#     tuple. _bind() coerces lists, and rewrites :named placeholders to ? with
#     the dict's values in matching order.
#  2. The column names must be read from cursor.description right after execute()
#     and cached — reading them lazily at fetch time returned the wrong (and
#     sometimes partial) column list, which broke row["col"] lookups.
# A quoted string/identifier (left untouched) or a :name placeholder.
_NAMED = re.compile(r"('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\")|(?<!:):([A-Za-z_]\w*)")


def _bind(sql, params):
    if params is None:
        return sql, ()
    if isinstance(params, dict):
        order = []

        def sub(m):
            if m.group(1):
                return m.group(1)
            order.append(m.group(2))
            return "?"
        sql = _NAMED.sub(sub, sql)
        return sql, tuple(params[k] for k in order)
    if isinstance(params, list):
        return sql, tuple(params)
    return sql, params


def _bind_many(sql, seq):
    bound = [_bind(sql, p) for p in seq]
    return (bound[0][0] if bound else sql), [b[1] for b in bound]


class _Row:
    __slots__ = ("_cols", "_vals")

    def __init__(self, cols, vals):
        self._cols, self._vals = cols, vals

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return self._vals[self._cols.index(key)]
            except ValueError:
                raise KeyError(key)
        return self._vals[key]

    def keys(self):
        return list(self._cols)

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)


class _Cursor:
    def __init__(self, cur):
        self._cur = cur
        self._cols_cache = []

    def _cols(self):
        # libSQL fills cursor.description around fetch time, and (unlike
        # sqlite3) a read taken too early can be short or empty. Read it
        # whenever asked and keep the widest column list seen for this result
        # set, so a late/complete read wins over an early/partial one.
        d = self._cur.description
        cols = [c[0] for c in d] if d else []
        if len(cols) > len(self._cols_cache):
            self._cols_cache = cols
        return self._cols_cache

    def execute(self, sql, params=()):
        self._cols_cache = []            # new result set
        self._cur.execute(*_bind(sql, params))
        self._cols()                     # capture whatever is available now
        return self

    def executemany(self, sql, seq):
        self._cols_cache = []
        self._cur.executemany(*_bind_many(sql, seq))
        return self

    def fetchone(self):
        r = self._cur.fetchone()
        if r is None:
            return None
        return _Row(self._cols(), list(r))   # refresh columns after fetching

    def fetchall(self):
        raw = self._cur.fetchall()
        cols = self._cols()                  # refresh columns after fetching
        return [_Row(cols, list(r)) for r in raw]

    def __iter__(self):
        # libSQL cursors are not directly iterable (sqlite3's are), so
        # materialize via fetchall and read the columns after fetching.
        raw = self._cur.fetchall()
        cols = self._cols()
        for r in raw:
            yield _Row(cols, list(r))

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _Conn:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        return _Cursor(self._conn.execute(*_bind(sql, params)))

    def executemany(self, sql, seq):
        self._conn.executemany(*_bind_many(sql, seq))
        return self

    def executescript(self, script):
        self._conn.executescript(script)
        return self

    def cursor(self):
        return _Cursor(self._conn.cursor())

    def commit(self):
        return self._conn.commit()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def get_connection(path: Optional[Path] = None):
    # Hosted libSQL (Turso): used on Vercel so the SQL data — including the audit
    # log — survives cold starts. Wrapped so it speaks the sqlite3 API. BOTH env
    # vars are required; if either is missing we fall back to local SQLite instead
    # of crashing the whole app.
    turso_url = os.getenv("TURSO_DATABASE_URL")
    turso_token = os.getenv("TURSO_AUTH_TOKEN")
    if turso_url and turso_token:
        import libsql_experimental as libsql  # pip install libsql-experimental
        raw = libsql.connect(database=turso_url, auth_token=turso_token)
        raw.execute("PRAGMA foreign_keys = ON")
        return _Conn(raw)

    path = Path(path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    # One connection per request/workflow; FastAPI may hand it between threadpool threads.
    conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(seed: bool = True, drop_existing: bool = False, path: Optional[Path] = None,
            preserve_audit: bool = False) -> None:
    conn = get_connection(path)
    try:
        if drop_existing:
            for table in TABLES:
                if preserve_audit and table == "audit_logs":
                    continue
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            try:
                from app.retriever import get_store_for_conn
                get_store_for_conn(conn).reset()
                from app import drive, records_store
                records_store.reset(conn)
                drive.reset(conn)
            except Exception:
                pass
        conn.executescript(SCHEMA)
        _migrate(conn)
        if seed:
            _seed(conn)
        from app.policy_lifecycle import migrate_legacy
        migrate_legacy(conn)
        conn.commit()
        if seed:
            try:
                from app.retriever import Retriever
                Retriever().sync_from_db(conn)
            except Exception:
                pass
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(emails)").fetchall()}
    if "read_at" not in cols:
        conn.execute("ALTER TABLE emails ADD COLUMN read_at TEXT")
    if "message_id" not in cols:
        conn.execute("ALTER TABLE emails ADD COLUMN message_id TEXT")
    if "metadata" not in cols:
        conn.execute("ALTER TABLE emails ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}' ")


def _seed(conn: sqlite3.Connection) -> None:
    ts = now_ts()
    conn.execute(
        "INSERT OR IGNORE INTO system_settings (key, value, updated_at) VALUES ('kill_switch_active', 'false', ?)",
        (ts,),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO customers (id, name, email, bank_account, bank_balance) VALUES (?, ?, ?, ?, ?)",
        [
            ("BEN-001", "Alex Lopes", "alex.lopes@example.com", "BANK-ACCT-9871", 1250.0),
            ("BEN-002", "Ariana Sun", "ariana.sun@example.com", "BANK-ACCT-4412", 840.0),
            ("BEN-003", "Suji Hancock", "suji.hancock@example.com", "BANK-ACCT-3310", 2100.0),
            ("BEN-004", "Raphael Kusuma", "raphael.kusuma@example.com", "BANK-ACCT-5520", 960.0),
            ("BEN-005", "Jeromy Chang", "jeromy.chang@example.com", "BANK-ACCT-6634", 1480.0),
        ],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO orders (id, customer_id, product_name, category, amount, purchase_date) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("EXP-101", "BEN-001", "Urgent care visit copay", "covered", 45.0, now_ts(-5)),
            ("EXP-102", "BEN-001", "Physical therapy session", "covered", 120.0, now_ts(-12)),
            ("EXP-103", "BEN-001", "Outpatient MRI scan", "covered", 450.0, now_ts(-20)),
            ("EXP-104", "BEN-001", "Cosmetic teeth whitening", "excluded", 30.0, now_ts(-4)),
            ("EXP-105", "BEN-001", "Routine eye exam", "covered", 60.0, now_ts(-45)),
            ("EXP-201", "BEN-002", "Prescription: amoxicillin", "covered", 35.0, now_ts(-3)),
            ("EXP-202", "BEN-002", "Hearing aid fitting", "covered", 280.0, now_ts(-40)),
            ("EXP-301", "BEN-003", "Wellness app subscription", "excluded", 25.0, now_ts(-2)),
            ("EXP-401", "BEN-004", "Generic prescription refill", "covered", 40.0, now_ts(-6)),
            ("EXP-501", "BEN-005", "Primary care office visit", "covered", 55.0, now_ts(-8)),
        ],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO policies (id, title, content, tags, uploaded_by, updated_at) VALUES (?, ?, ?, ?, 'seed', ?)",
        [(*policy, ts) for policy in TRUSTED_POLICY_SEEDS],
    )
    try:
        from app import records_store
        records_store.sync_all(conn)
    except Exception:
        pass
