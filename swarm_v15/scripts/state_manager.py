#!/usr/bin/env python3
"""
state_manager.py — Pluggable state backend (Improvement #10)

Backends:
  STATE_BACKEND=json      → JSON file (default, zero deps)
  STATE_BACKEND=redis     → Redis (pip install redis)
  STATE_BACKEND=postgres  → PostgreSQL (pip install psycopg2-binary)

Usage:
    from state_manager import get_state_manager
    sm    = get_state_manager()
    state = sm.load("PROJ-123")
    state["status"] = "CODING"
    sm.save("PROJ-123", state)
"""
from __future__ import annotations
import abc, json, os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_TTL_DAYS = int(os.environ.get("STATE_TTL_DAYS", "30"))

# ── Abstract base ─────────────────────────────────────────────
class StateBackend(abc.ABC):
    @abc.abstractmethod
    def load(self, ticket_id: str) -> dict[str, Any]: ...
    @abc.abstractmethod
    def save(self, ticket_id: str, state: dict[str, Any]) -> None: ...
    @abc.abstractmethod
    def list_tickets(self, status: str | None = None) -> list[str]: ...
    @abc.abstractmethod
    def delete(self, ticket_id: str) -> None: ...

# ── JSON (Phase 1 default) ────────────────────────────────────
class JSONStateBackend(StateBackend):
    """Single file (agent-state.json) or per-ticket files in state/ dir."""
    SINGLE_FILE = Path("agent-state.json")
    MULTI_DIR   = Path("state")

    def __init__(self, multi: bool = False) -> None:
        self.multi = multi
        if multi: self.MULTI_DIR.mkdir(exist_ok=True)

    def _path(self, ticket_id: str) -> Path:
        return (self.MULTI_DIR / f"{ticket_id}.json") if self.multi else self.SINGLE_FILE

    def load(self, ticket_id: str) -> dict[str, Any]:
        try: return json.loads(self._path(ticket_id).read_text())
        except (FileNotFoundError, json.JSONDecodeError): return {}

    def save(self, ticket_id: str, state: dict[str, Any]) -> None:
        state["_updated"] = datetime.now(timezone.utc).isoformat()
        self._path(ticket_id).write_text(json.dumps(state, indent=2))

    def list_tickets(self, status: str | None = None) -> list[str]:
        if not self.multi:
            s = self.load("")
            return [s["ticket_id"]] if s and (not status or s.get("status") == status) else []
        result = []
        for f in self.MULTI_DIR.glob("*.json"):
            try:
                s = json.loads(f.read_text())
                if not status or s.get("status") == status:
                    result.append(s.get("ticket_id", f.stem))
            except json.JSONDecodeError: pass
        return result

    def delete(self, ticket_id: str) -> None:
        p = self._path(ticket_id)
        if p.exists(): p.unlink()

# ── Redis (Phase 2) ───────────────────────────────────────────
class RedisStateBackend(StateBackend):
    """Stores state in Redis with TTL. Requires: pip install redis"""
    KEY_PREFIX = "sdlc:state:"
    INDEX_KEY  = "sdlc:tickets"

    def __init__(self) -> None:
        try: import redis as r
        except ImportError:
            raise ImportError("Redis backend needs: pip install redis\n"
                              "Or use STATE_BACKEND=json")
        self._r   = r.from_url(os.environ.get("REDIS_URL","redis://localhost:6379/0"),
                                decode_responses=True)
        self._ttl = STATE_TTL_DAYS * 86400

    def load(self, ticket_id: str) -> dict[str, Any]:
        raw = self._r.get(f"{self.KEY_PREFIX}{ticket_id}")
        try: return json.loads(raw) if raw else {}
        except json.JSONDecodeError: return {}

    def save(self, ticket_id: str, state: dict[str, Any]) -> None:
        state["_updated"] = datetime.now(timezone.utc).isoformat()
        self._r.setex(f"{self.KEY_PREFIX}{ticket_id}", self._ttl, json.dumps(state))
        self._r.sadd(self.INDEX_KEY, ticket_id)

    def list_tickets(self, status: str | None = None) -> list[str]:
        return [t for t in (self._r.smembers(self.INDEX_KEY) or [])
                if not status or self.load(t).get("status") == status]

    def delete(self, ticket_id: str) -> None:
        self._r.delete(f"{self.KEY_PREFIX}{ticket_id}")
        self._r.srem(self.INDEX_KEY, ticket_id)

# ── PostgreSQL (Phase 3) ──────────────────────────────────────
class PostgresStateBackend(StateBackend):
    """Stores state in Postgres. Requires: pip install psycopg2-binary + DATABASE_URL"""
    CREATE_SQL = """
        CREATE TABLE IF NOT EXISTS pipeline_states (
            ticket_id   TEXT PRIMARY KEY,
            status      TEXT,
            ticket_type TEXT,
            state_json  JSONB NOT NULL,
            created_at  TIMESTAMPTZ DEFAULT NOW(),
            updated_at  TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_pipeline_status ON pipeline_states (status);
    """

    def __init__(self) -> None:
        try:
            import psycopg2
            self._psycopg2 = psycopg2
        except ImportError:
            raise ImportError("Postgres backend needs: pip install psycopg2-binary\n"
                              "Or use STATE_BACKEND=json")
        self._db_url = os.environ.get("DATABASE_URL")
        if not self._db_url:
            raise EnvironmentError("DATABASE_URL must be set for postgres backend")
        self._conn = self._connect()

    def _connect(self):
        conn = self._psycopg2.connect(self._db_url)
        conn.autocommit = True
        with conn.cursor() as c:
            c.execute(self.CREATE_SQL)
        return conn

    def _cursor(self):
        """Return a cursor, reconnecting on stale/closed connections."""
        try:
            # ping
            self._conn.cursor().execute("SELECT 1")
        except Exception:
            self._conn = self._connect()
        return self._conn.cursor()

    def load(self, ticket_id: str) -> dict[str, Any]:
        with self._cursor() as c:
            c.execute("SELECT state_json FROM pipeline_states WHERE ticket_id=%s", (ticket_id,))
            row = c.fetchone()
            return row[0] if row else {}

    def save(self, ticket_id: str, state: dict[str, Any]) -> None:
        state["_updated"] = datetime.now(timezone.utc).isoformat()
        with self._cursor() as c:
            c.execute("""
                INSERT INTO pipeline_states (ticket_id,status,ticket_type,state_json,updated_at)
                VALUES (%s,%s,%s,%s,NOW())
                ON CONFLICT (ticket_id) DO UPDATE
                  SET status=EXCLUDED.status, ticket_type=EXCLUDED.ticket_type,
                      state_json=EXCLUDED.state_json, updated_at=NOW()
            """, (ticket_id, state.get("status",""), state.get("ticket_type",""), json.dumps(state)))

    def list_tickets(self, status: str | None = None) -> list[str]:
        with self._cursor() as c:
            if status: c.execute("SELECT ticket_id FROM pipeline_states WHERE status=%s",(status,))
            else:      c.execute("SELECT ticket_id FROM pipeline_states")
            return [r[0] for r in c.fetchall()]

    def delete(self, ticket_id: str) -> None:
        with self._cursor() as c:
            c.execute("DELETE FROM pipeline_states WHERE ticket_id=%s", (ticket_id,))

# ── Factory ───────────────────────────────────────────────────
def get_state_manager() -> StateBackend:
    """Return backend based on STATE_BACKEND env var (default: json)."""
    b = os.environ.get("STATE_BACKEND","json").lower()
    if b == "redis":    return RedisStateBackend()
    if b == "postgres": return PostgresStateBackend()
    return JSONStateBackend(multi=bool(os.environ.get("MULTI_TICKET")))

# ── CLI ───────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys
    sm = get_state_manager()
    status_filter = sys.argv[sys.argv.index("--status")+1] if "--status" in sys.argv else None
    print(f"\n📋 Pipeline States  (backend: {os.environ.get('STATE_BACKEND','json')})")
    print("─"*55)
    for tid in sm.list_tickets(status=status_filter):
        s = sm.load(tid)
        print(f"  {tid:<15} {s.get('status','?'):<20} {s.get('summary','')[:35]}")
    print("─"*55)
