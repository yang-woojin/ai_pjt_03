"""F3014 실행 로그 API와 삭제 중 이벤트 재발행 검증."""

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import create_app
from events import ExecutionEvent
from logging_agent import ExecutionLogStore, LoggingAgent


class LogApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = ExecutionLogStore(Path(self.directory.name) / "logs.sqlite3")
        self.client = TestClient(create_app(self.store))
        self.addCleanup(self.client.close)

    def add(self, session, run, sequence, offset=0):
        event = ExecutionEvent(
            session_id=session, run_id=run, sequence=sequence, type="stage_started", stage="analyze",
            timestamp=datetime(2026, 11, 20, tzinfo=timezone.utc) + timedelta(seconds=offset),
            payload={"region": "강남", "original": [None, 0, False]},
        )
        self.store.append(event)
        return event

    def test_empty_store_and_unknown_sessions(self):
        result = self.client.get("/api/logs")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"items": [], "total": 0, "limit": 50, "offset": 0})
        self.assertEqual(self.client.get("/api/logs/missing").status_code, 404)
        self.assertEqual(self.client.delete("/api/logs/missing").status_code, 404)
        self.assertFalse(self.store.path.exists())

    def test_session_list_pagination(self):
        self.add("A", "A1", 1)
        self.add("A", "A2", 1, offset=10)
        self.add("B", "B1", 1, offset=20)
        result = self.client.get("/api/logs?limit=1").json()
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["items"][0]["session_id"], "B")
        page2 = self.client.get("/api/logs?limit=1&offset=1").json()
        self.assertEqual(page2["items"][0]["run_count"], 2)
        self.assertEqual(page2["items"][0]["event_count"], 2)
        self.assertEqual(self.client.get("/api/logs?offset=10").json()["items"], [])
        self.assertEqual(self.client.get("/api/logs?limit=0").status_code, 422)
        self.assertEqual(self.client.get("/api/logs?offset=-1").status_code, 422)

    def test_original_detail_order_and_session_isolation(self):
        third = self.add("A", "A1", 3, offset=0)
        first = self.add("A", "A1", 1, offset=2)
        second = self.add("A", "A1", 2, offset=1)
        next_run = self.add("A", "A2", 1, offset=10)
        self.add("B", "B1", 1)
        result = self.client.get("/api/logs/A")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["event_count"], 4)
        expected = [event.model_dump(mode="json") for event in [first, second, third, next_run]]
        self.assertEqual(result.json()["events"], expected)
        filtered = self.client.get("/api/logs/A?run_id=A2").json()
        self.assertEqual(filtered["events"], [next_run.model_dump(mode="json")])
        self.assertEqual(self.client.get("/api/logs/A?run_id=B1").status_code, 404)

    def test_delete_is_scoped_and_late_events_do_not_reappear(self):
        original = self.add("A", "A1", 1)
        self.add("A", "A2", 1)
        self.add("B", "B1", 1)
        deleted = self.client.delete("/api/logs/A")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json(), {"session_id": "A", "deleted_events": 2, "deleted_runs": 2})
        self.assertEqual(self.client.get("/api/logs/A").status_code, 404)
        self.assertEqual(self.client.get("/api/logs/B").status_code, 200)
        self.assertEqual(self.client.delete("/api/logs/A").status_code, 404)
        logger = LoggingAgent(self.store)
        logger(original.model_copy(update={"event_id": "late-id", "sequence": 2}))
        self.assertEqual(logger.suppressed_count, 1)
        self.assertEqual(logger.failed_count, 0)
        self.assertEqual(self.client.get("/api/logs/A").status_code, 404)
        self.add("A", "A3", 1)
        self.assertEqual(self.client.get("/api/logs/A").json()["event_count"], 1)

    def test_no_update_routes_or_event_edit(self):
        event = self.add("A", "A1", 1)
        self.assertEqual(self.client.put("/api/logs/A", json={"events": []}).status_code, 405)
        self.assertEqual(self.client.patch("/api/logs/A", json={"events": []}).status_code, 405)
        schema = self.client.get("/openapi.json").json()
        methods = set(schema["paths"]["/api/logs/{session_id}"])
        self.assertEqual(methods, {"get", "delete"})
        self.assertEqual(self.client.get("/api/logs/A").json()["events"], [event.model_dump(mode="json")])

    def test_locked_database_returns_safe_error(self):
        self.add("A", "A1", 1)
        connection = sqlite3.connect(self.store.path)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            for method, url in [("get", "/api/logs"), ("get", "/api/logs/A"), ("delete", "/api/logs/A")]:
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(str(self.store.path), response.text)
                self.assertNotIn("database is locked", response.text)
        finally:
            connection.rollback()
            connection.close()
        self.assertEqual(self.client.get("/api/logs/A").status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
