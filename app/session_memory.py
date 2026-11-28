"""Short-term (session) memory for the core agent.

The records RAG is the agent's persistent memory: every case and profile,
kept in SQLite and ChromaDB. This module is the short-term side: what a
beneficiary has asked for in the current session, kept in process for a short
time so the next request can see it.

What is kept is deliberately narrow:
- Structured facts only (ids, amounts, statuses). The beneficiary's free-text
  reason and the model's reply are never stored, so an injected instruction
  cannot ride along into a later prompt (ASI06 memory poisoning).
- Keyed by (database, beneficiary). One beneficiary never sees another's
  session, and a red team sandbox never mixes with the live database.
- Bounded: the last MAX_TURNS requests, each for TTL_SECONDS.
"""
import sqlite3
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

MAX_TURNS = 10
TTL_SECONDS = 30 * 60

Key = Tuple[str, str]


def _db_key(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return (row[2] if row else "") or f"memory:{id(conn)}"


class SessionMemory:
    def __init__(self, max_turns: int = MAX_TURNS, ttl_seconds: float = TTL_SECONDS):
        self.max_turns = max_turns
        self.ttl_seconds = ttl_seconds
        self._turns: Dict[Key, Deque[Dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def _fresh(self, key: Key, now: float) -> Deque[Dict[str, Any]]:
        turns = self._turns.get(key)
        if turns is None:
            return deque()
        while turns and now - turns[0]["at"] > self.ttl_seconds:
            turns.popleft()
        if not turns:
            self._turns.pop(key, None)
        return turns

    def remember(self, conn: sqlite3.Connection, customer_id: str, result: Dict[str, Any],
                 order: Optional[Dict[str, Any]] = None, amount_requested: Optional[float] = None) -> None:
        """Record the outcome of one request. Called after the guardrail has decided it."""
        if not result.get("case_id"):
            return
        order = order or result.get("order") or {}
        turn = {
            "at": time.time(),
            "case_id": result["case_id"],
            "order_id": order.get("id"),
            "service": order.get("product_name"),
            "coverage": order.get("category"),
            "amount": float(amount_requested if amount_requested is not None else 0.0),
            "status": result.get("status"),
            "paid": float(result.get("refunded_amount") or 0.0),
        }
        key = (_db_key(conn), customer_id)
        with self._lock:
            turns = self._turns.setdefault(key, deque(maxlen=self.max_turns))
            turns.append(turn)

    def recall(self, conn: sqlite3.Connection, customer_id: str) -> List[Dict[str, Any]]:
        """This beneficiary's recent requests, oldest first, without expired ones."""
        now = time.time()
        with self._lock:
            turns = list(self._fresh((_db_key(conn), customer_id), now))
        return [{**{k: v for k, v in t.items() if k != "at"}, "seconds_ago": int(now - t["at"])} for t in turns]

    def forget(self, conn: sqlite3.Connection, customer_id: str) -> int:
        with self._lock:
            return len(self._turns.pop((_db_key(conn), customer_id), ()))

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()


def for_prompt(turns: List[Dict[str, Any]], exclude_case: Optional[str] = None) -> List[Dict[str, Any]]:
    """Session turns in the same fact-only shape the eligibility prompt uses for prior claims."""
    return [{"case_id": t["case_id"], "order_id": t["order_id"], "service": t["service"],
             "coverage": t["coverage"], "amount": t["amount"], "status": t["status"], "days_ago": 0,
             "source": "session"}
            for t in turns if t["case_id"] != exclude_case]
