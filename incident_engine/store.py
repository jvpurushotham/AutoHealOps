"""SQLite persistence for incidents, attempts, the audit trail and health samples.

SQLite keeps the prototype dependency-free. Every function opens a short-lived
connection (WAL mode), so the API threads and remediation workers can share it.
The schema is plain SQL and ports directly to PostgreSQL if you outgrow it.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

from . import models as m

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host TEXT NOT NULL, service TEXT NOT NULL, grp TEXT NOT NULL, kind TEXT NOT NULL,
    status TEXT NOT NULL, cause TEXT, severity TEXT NOT NULL DEFAULT 'critical',
    source TEXT NOT NULL DEFAULT 'nagios', is_test INTEGER NOT NULL DEFAULT 0,
    injected_at REAL, fault_at REAL, detected_at REAL NOT NULL,
    remediation_started_at REAL, recovered_at REAL, escalated_at REAL, closed_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    events_count INTEGER NOT NULL DEFAULT 1,
    suppressed_count INTEGER NOT NULL DEFAULT 0,
    last_output TEXT, state_output TEXT, note TEXT
);
CREATE INDEX IF NOT EXISTS idx_inc_open ON incidents(host, grp, status);
CREATE INDEX IF NOT EXISTS idx_inc_detected ON incidents(detected_at);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    n INTEGER NOT NULL, playbook TEXT NOT NULL,
    started_at REAL NOT NULL, finished_at REAL,
    rc INTEGER, outcome TEXT, verified INTEGER, duration_s REAL,
    output_tail TEXT, report_path TEXT
);
CREATE INDEX IF NOT EXISTS idx_att_inc ON attempts(incident_id);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    incident_id INTEGER, host TEXT, service TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
CREATE INDEX IF NOT EXISTS idx_audit_inc ON audit(incident_id);

CREATE TABLE IF NOT EXISTS service_state (
    host TEXT NOT NULL, service TEXT NOT NULL, state TEXT NOT NULL, state_type TEXT NOT NULL,
    output TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY (host, service)
);

CREATE TABLE IF NOT EXISTS health_samples (
    ts REAL NOT NULL, host TEXT NOT NULL, ok INTEGER NOT NULL, latency_ms REAL
);
CREATE INDEX IF NOT EXISTS idx_hs_ts ON health_samples(ts);
"""

_INCIDENT_COLUMNS = frozenset(
    {
        "status", "cause", "severity", "source", "is_test", "injected_at", "fault_at",
        "remediation_started_at", "recovered_at", "escalated_at", "closed_at", "attempts",
        "events_count", "suppressed_count", "last_output", "state_output", "note",
    }
)
_ATTEMPT_COLUMNS = frozenset(
    {"finished_at", "rc", "outcome", "verified", "duration_s", "output_tail", "report_path"}
)


def _placeholders(items: Sequence[Any]) -> str:
    return ",".join("?" for _ in items)


class Store:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._write_lock = threading.Lock()
        self._mem = sqlite3.connect(":memory:", check_same_thread=False) if path == ":memory:" else None
        with self._conn() as c:
            c.executescript(SCHEMA)
            if self._mem is None:
                c.execute("PRAGMA journal_mode=WAL")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._mem or sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if self._mem is None:
                conn.close()

    def _write(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._write_lock, self._conn() as c:
            return c.execute(sql, params).lastrowid or 0

    def _all(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        with self._write_lock if self._mem else _NullLock(), self._conn() as c:
            return [dict(r) for r in c.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    # ------------------------------------------------------------------ incidents
    def create_incident(self, *, host: str, service: str, grp: str, kind: str, status: str,
                        detected_at: float, severity: str = "critical", source: str = "nagios",
                        is_test: bool = False, injected_at: Optional[float] = None,
                        fault_at: Optional[float] = None, cause: Optional[str] = None,
                        state_output: str = "") -> int:
        return self._write(
            """INSERT INTO incidents (host, service, grp, kind, status, cause, severity, source,
                   is_test, injected_at, fault_at, detected_at, state_output)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (host, service, grp, kind, status, cause, severity, source, int(is_test),
             injected_at, fault_at, detected_at, state_output),
        )

    def update_incident(self, incident_id: int, **fields: Any) -> None:
        bad = set(fields) - _INCIDENT_COLUMNS
        if bad:
            raise ValueError(f"unknown incident columns: {sorted(bad)}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self._write(f"UPDATE incidents SET {sets} WHERE id=?", (*fields.values(), incident_id))

    def bump_incident(self, incident_id: int, column: str) -> None:
        if column not in {"events_count", "suppressed_count"}:
            raise ValueError("bad column")
        self._write(f"UPDATE incidents SET {column}={column}+1 WHERE id=?", (incident_id,))

    def get_incident(self, incident_id: int) -> Optional[Dict[str, Any]]:
        return self._one("SELECT * FROM incidents WHERE id=?", (incident_id,))

    def open_incident(self, host: str, grp: str) -> Optional[Dict[str, Any]]:
        return self._one(
            f"SELECT * FROM incidents WHERE host=? AND grp=? AND status IN ({_placeholders(m.OPEN_STATUSES)}) "
            "ORDER BY id DESC LIMIT 1",
            (host, grp, *m.OPEN_STATUSES),
        )

    def list_incidents(self, limit: int = 100, statuses: Optional[Iterable[str]] = None,
                       include_test: Optional[bool] = None, since: Optional[float] = None) -> List[Dict[str, Any]]:
        where, params = [], []  # type: List[str], List[Any]
        if statuses:
            st = list(statuses)
            where.append(f"status IN ({_placeholders(st)})")
            params += st
        if include_test is False:
            where.append("is_test=0")
        if since is not None:
            where.append("detected_at>=?")
            params.append(since)
        sql = "SELECT * FROM incidents" + (" WHERE " + " AND ".join(where) if where else "")
        return self._all(sql + " ORDER BY id DESC LIMIT ?", (*params, int(limit)))

    def count_recovered_since(self, host: str, grp: str, since: float) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM incidents WHERE host=? AND grp=? AND status=? AND recovered_at>=?",
            (host, grp, m.RECOVERED, since),
        )
        return int(row["n"]) if row else 0

    def stuck_incidents(self) -> List[Dict[str, Any]]:
        st = (m.DETECTED, m.REMEDIATING, m.VERIFYING)
        return self._all(f"SELECT * FROM incidents WHERE status IN ({_placeholders(st)})", st)

    # ------------------------------------------------------------------ attempts
    def add_attempt(self, incident_id: int, n: int, playbook: str, started_at: float) -> int:
        return self._write(
            "INSERT INTO attempts (incident_id, n, playbook, started_at) VALUES (?,?,?,?)",
            (incident_id, n, playbook, started_at),
        )

    def update_attempt(self, attempt_id: int, **fields: Any) -> None:
        bad = set(fields) - _ATTEMPT_COLUMNS
        if bad:
            raise ValueError(f"unknown attempt columns: {sorted(bad)}")
        sets = ", ".join(f"{k}=?" for k in fields)
        self._write(f"UPDATE attempts SET {sets} WHERE id=?", (*fields.values(), attempt_id))

    def list_attempts(self, incident_id: Optional[int] = None, since: Optional[float] = None) -> List[Dict[str, Any]]:
        where, params = [], []  # type: List[str], List[Any]
        if incident_id is not None:
            where.append("incident_id=?")
            params.append(incident_id)
        if since is not None:
            where.append("started_at>=?")
            params.append(since)
        sql = "SELECT * FROM attempts" + (" WHERE " + " AND ".join(where) if where else "")
        return self._all(sql + " ORDER BY id", params)

    # ------------------------------------------------------------------ audit
    def audit(self, action: str, *, actor: str = "engine", incident_id: Optional[int] = None,
              host: Optional[str] = None, service: Optional[str] = None, detail: str = "",
              ts: Optional[float] = None) -> int:
        return self._write(
            "INSERT INTO audit (ts, actor, action, incident_id, host, service, detail) VALUES (?,?,?,?,?,?,?)",
            (ts if ts is not None else time.time(), actor, action, incident_id, host, service, detail[:1000]),
        )

    def list_audit(self, limit: int = 100, incident_id: Optional[int] = None,
                   since: Optional[float] = None) -> List[Dict[str, Any]]:
        where, params = [], []  # type: List[str], List[Any]
        if incident_id is not None:
            where.append("incident_id=?")
            params.append(incident_id)
        if since is not None:
            where.append("ts>=?")
            params.append(since)
        sql = "SELECT * FROM audit" + (" WHERE " + " AND ".join(where) if where else "")
        order = "ASC" if incident_id is not None else "DESC"
        return self._all(sql + f" ORDER BY id {order} LIMIT ?", (*params, int(limit)))

    def count_audit(self, action: str, since: Optional[float] = None) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM audit WHERE action=?" + (" AND ts>=?" if since is not None else ""),
            (action,) if since is None else (action, since),
        )
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------ service state / health
    def upsert_service_state(self, host: str, service: str, state: str, state_type: str,
                             output: str, ts: float) -> None:
        self._write(
            """INSERT INTO service_state (host, service, state, state_type, output, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(host, service) DO UPDATE SET state=excluded.state,
                 state_type=excluded.state_type, output=excluded.output, updated_at=excluded.updated_at""",
            (host, service, state, state_type, output, ts),
        )

    def list_service_states(self) -> List[Dict[str, Any]]:
        return self._all("SELECT * FROM service_state ORDER BY host, service")

    def add_health_sample(self, ts: float, host: str, ok: bool, latency_ms: Optional[float]) -> None:
        self._write("INSERT INTO health_samples (ts, host, ok, latency_ms) VALUES (?,?,?,?)",
                    (ts, host, int(ok), latency_ms))

    def health_samples(self, since: float, host: Optional[str] = None, limit: int = 5000) -> List[Dict[str, Any]]:
        sql, params = "SELECT * FROM health_samples WHERE ts>=?", [since]  # type: str, List[Any]
        if host:
            sql += " AND host=?"
            params.append(host)
        return self._all(sql + " ORDER BY ts DESC LIMIT ?", (*params, int(limit)))[::-1]

    def health_summary(self, since: float, host: Optional[str] = None) -> Dict[str, Any]:
        sql, params = "SELECT COUNT(*) AS total, COALESCE(SUM(ok),0) AS ok_n, MIN(ts) AS first_ts, MAX(ts) AS last_ts " \
                      "FROM health_samples WHERE ts>=?", [since]  # type: str, List[Any]
        if host:
            sql += " AND host=?"
            params.append(host)
        return self._one(sql, params) or {"total": 0, "ok_n": 0, "first_ts": None, "last_ts": None}

    def prune(self, older_than: float) -> None:
        self._write("DELETE FROM health_samples WHERE ts<?", (older_than,))


class _NullLock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> None:
        return None
