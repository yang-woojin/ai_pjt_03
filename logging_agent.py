"""F3013 이벤트 원본을 세션별 실행 로그로 저장하는 로깅 Agent."""

import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock

from events import ExecutionEvent


class ExecutionLogStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else Path(__file__).with_name("execution_logs.sqlite3")

    @staticmethod
    def _initialize(connection):
        connection.execute("CREATE TABLE IF NOT EXISTS execution_audits (run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, verdict_json TEXT NOT NULL, diagnosis_json TEXT)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS execution_events (
                event_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                sequence INTEGER NOT NULL CHECK (sequence > 0),
                occurred_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                stage TEXT,
                event_json TEXT NOT NULL,
                UNIQUE (run_id, sequence)
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS execution_events_session "
            "ON execution_events (session_id, occurred_at, run_id, sequence)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS deleted_log_runs (run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL)"
        )

    @staticmethod
    def _has_events(connection):
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'execution_events'"
        ).fetchone() is not None

    def append(self, event: ExecutionEvent) -> bool | None:
        """신규 True, 중복 False, 삭제된 실행의 후속 이벤트 None을 반환한다."""
        original = event.model_dump_json()
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._initialize(connection)
            if connection.execute("SELECT 1 FROM deleted_log_runs WHERE run_id = ?", (event.run_id,)).fetchone():
                return None
            cursor = connection.execute(
                "INSERT INTO execution_events VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(event_id) DO NOTHING",
                (event.event_id, event.session_id, event.run_id, event.sequence,
                 event.timestamp.isoformat(), event.type, event.stage, original),
            )
            if cursor.rowcount:
                return True
            existing = connection.execute(
                "SELECT event_json FROM execution_events WHERE event_id = ?", (event.event_id,)
            ).fetchone()[0]
            if existing != original:
                raise sqlite3.IntegrityError("이미 저장된 이벤트의 내용이 다릅니다.")
            return False

    def read_events(self, session_id: str, run_id: str | None = None) -> list[ExecutionEvent]:
        if not self.path.exists():
            return []
        query = "SELECT event_json FROM execution_events WHERE session_id = ?"
        parameters = [session_id]
        if run_id is not None:
            query += " AND run_id = ? ORDER BY sequence"
            parameters.append(run_id)
        else:
            query = """
                WITH session_events AS (
                    SELECT * FROM execution_events WHERE session_id = ?
                ), run_starts AS (
                    SELECT run_id, MIN(occurred_at) AS started_at FROM session_events GROUP BY run_id
                )
                SELECT e.event_json FROM session_events e JOIN run_starts r USING (run_id)
                ORDER BY r.started_at, e.run_id, e.sequence
            """
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection:
            if not self._has_events(connection):
                return []
            rows = connection.execute(query, parameters).fetchall()
        return [ExecutionEvent.model_validate_json(row[0]) for row in rows]

    def list_sessions(self, *, limit: int = 50, offset: int = 0) -> dict:
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("목록 조회 범위를 확인해 주세요.")
        empty = {"items": [], "total": 0, "limit": limit, "offset": offset}
        if not self.path.exists():
            return empty
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection:
            connection.execute("BEGIN")
            if not self._has_events(connection):
                return empty
            total = connection.execute("SELECT COUNT(DISTINCT session_id) FROM execution_events").fetchone()[0]
            rows = connection.execute("""
                SELECT session_id, COUNT(DISTINCT run_id), COUNT(*), MIN(occurred_at), MAX(occurred_at)
                FROM execution_events GROUP BY session_id
                ORDER BY MAX(occurred_at) DESC, session_id LIMIT ? OFFSET ?
            """, (limit, offset)).fetchall()
        return {
            "items": [{"session_id": row[0], "run_count": row[1], "event_count": row[2],
                       "first_event_at": row[3], "last_event_at": row[4]} for row in rows],
            "total": total, "limit": limit, "offset": offset,
        }

    def delete_session(self, session_id: str) -> dict:
        deleted = {"session_id": session_id, "deleted_events": 0, "deleted_runs": 0}
        if not self.path.exists():
            return deleted
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._initialize(connection)
            runs = connection.execute(
                "SELECT COUNT(DISTINCT run_id) FROM execution_events WHERE session_id = ?", (session_id,)
            ).fetchone()[0]
            # 삭제 도중 실행 중인 동일 run의 후속 이벤트가 로그를 되살리는 것을 방지한다.
            connection.execute(
                "INSERT OR IGNORE INTO deleted_log_runs (run_id, session_id) "
                "SELECT DISTINCT run_id, session_id FROM execution_events WHERE session_id = ?", (session_id,)
            )
            count = connection.execute("DELETE FROM execution_events WHERE session_id = ?", (session_id,)).rowcount
            connection.execute("DELETE FROM execution_audits WHERE session_id = ?", (session_id,))
        return {"session_id": session_id, "deleted_events": count, "deleted_runs": runs}


class LoggingAgent:
    def __init__(self, store: ExecutionLogStore | None = None):
        self.store = store if store is not None else ExecutionLogStore()
        self.saved_count = 0
        self.duplicate_count = 0
        self.suppressed_count = 0
        self.failed_count = 0
        self._lock = Lock()

    def __call__(self, event: ExecutionEvent) -> None:
        try:
            inserted = self.store.append(event)
        except Exception:
            with self._lock:
                self.failed_count += 1
            # EventBus가 구독자 오류를 격리한다. 메인 Agent에는 전달하지 않는다.
            raise
        with self._lock:
            if inserted is True:
                self.saved_count += 1
            elif inserted is False:
                self.duplicate_count += 1
            else:
                self.suppressed_count += 1
