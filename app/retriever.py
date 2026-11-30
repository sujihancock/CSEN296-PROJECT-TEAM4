"""SQLite-authorized policy retrieval; Chroma is only a search index."""
import hashlib
import logging
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import config, policy_lifecycle
from app.audit import log_event
from app.vector_store import PolicyVectorStore, get_vector_store

logger = logging.getLogger(__name__)


def _tokens(text: str) -> set:
    return {w.lower() for w in re.findall(r"[A-Za-z0-9$]+", text)}


def get_store_for_conn(conn: sqlite3.Connection) -> PolicyVectorStore:
    # On hosted libSQL (Turso) there is one logical database, and PRAGMA
    # database_list reports a non-writable local path (e.g. under /data on
    # Vercel). Use the default, writable index rather than namespacing by it.
    if os.getenv("TURSO_DATABASE_URL"):
        return get_vector_store()
    for row in conn.execute('PRAGMA database_list').fetchall():
        if row[1] == 'main' and row[2]:
            db_path = Path(row[2]).resolve()
            if db_path == config.DB_PATH.resolve():
                return get_vector_store()
            # A directory can contain multiple independent databases, including
            # the configured application DB. Namespace the rebuildable index by
            # the resolved database path, not merely by the parent directory.
            db_key = hashlib.sha256(os.path.normcase(str(db_path)).encode('utf-8')).hexdigest()[:24]
            index_path = db_path.parent / ('.csidx-' + db_key)
            if index_path.resolve() == config.CHROMA_PERSIST_DIR.resolve():
                raise ValueError('Custom database index conflicts with the application store')
            return get_vector_store(persist_dir=index_path, force_new=False)
    raise ValueError('Cannot resolve a policy store for this database')


class Retriever:
    def __init__(self, vector_store: Optional[PolicyVectorStore] = None):
        self._custom_store = vector_store

    def _store(self, conn):
        return self._custom_store if self._custom_store is not None else get_store_for_conn(conn)

    def sync_from_db(self, conn, store=None):
        st = store or self._store(conn)
        rows = conn.execute("SELECT * FROM policy_versions WHERE status = 'ACTIVE'").fetchall()
        count = 0
        for row in rows:
            if not policy_lifecycle.valid(row):
                log_event(conn, 'PolicyRetriever', 'POLICY_INTEGRITY_VIOLATION', 'BLOCKED', {'policy_id': row['id'], 'version': row['version']})
                continue
            st.index_policy(row['id'], row['title'], row['content'], row['tags'], row['submitted_by'], row['version'], row['content_hash'])
            count += 1
        return count

    def search(self, conn, query: str, top_k: int = 2) -> List[Dict[str, Any]]:
        if top_k <= 0:
            return []
        active = {}
        for row in conn.execute("SELECT * FROM policy_versions WHERE status = 'ACTIVE'").fetchall():
            if policy_lifecycle.valid(row):
                active[row['id']] = dict(row)
            else:
                log_event(conn, 'PolicyRetriever', 'POLICY_INTEGRITY_VIOLATION', 'BLOCKED', {'policy_id': row['id'], 'version': row['version']})
        rejected = set()
        result = []
        try:
            store = self._store(conn)
            if store.count() == 0:
                self.sync_from_db(conn, store)
            for hit in store.search_policies(query, top_k=max(top_k, store.count())):
                row = active.get(hit.get('id'))
                expected_document = f"{row['title']}\n{row['content']}\nTags: {row['tags']}".strip() if row else None
                if row is None or any(hit.get(k) != row[k] for k in ('title', 'tags', 'version', 'content_hash')) or hit.get('document') != expected_document:
                    rejected.add(hit.get('id'))
                    log_event(conn, 'PolicyRetriever', 'POLICY_INDEX_INTEGRITY_VIOLATION', 'BLOCKED', {'policy_id': hit.get('id')})
                    continue
                result.append({**row, 'score': hit.get('score', 0)})
                if len(result) == top_k:
                    return result
        except Exception as exc:
            logger.warning('Policy vector index unavailable; using SQLite: %s', type(exc).__name__)
        # Fallback uses the same active, hash-verified SQLite records. Never return
        # a record whose vector entry was observed to be corrupt in this search.
        q = _tokens(query)
        present = {r['id'] for r in result}
        scored = []
        for row in active.values():
            if row['id'] in rejected or row['id'] in present:
                continue
            d = _tokens(f"{row['title']} {row['content']} {row['tags']}")
            overlap = len(q & d)
            score = overlap / (math.sqrt(len(q)) * math.sqrt(len(d))) if overlap else 0.0
            if score:
                scored.append({**row, 'score': round(score, 4)})
        scored.sort(key=lambda p: p['score'], reverse=True)
        return (result + scored)[:top_k]

    def get_context(self, conn, query):
        hits = self.search(conn, query, top_k=1)
        return hits[0]['content'] if hits else None

    def add_policy(self, conn, policy_id, title, content, tags, uploaded_by):
        return policy_lifecycle.submit(conn, policy_id, title, content, tags, uploaded_by)

    def list_policies(self, conn):
        return [{**dict(r), 'uploaded_by': r['submitted_by'], 'updated_at': r['submitted_at']}
                for r in conn.execute('SELECT * FROM policy_versions ORDER BY id, version DESC').fetchall()]
