"""F3013 세션별 원본 이벤트 저장과 저장 실패 격리 검증."""

import sqlite3
import tempfile
import unittest
import io
import json
import runpy
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from events import EventBus, ExecutionEvent, emit, event_scope, event_stage
from logging_agent import ExecutionLogStore, LoggingAgent
from planner import build_plan
import verify_events
from workflow import run_agent


class LoggingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "logs.sqlite3"
        self.logger = LoggingAgent(ExecutionLogStore(self.path))
        self.bus = EventBus()
        self.bus.subscribe(self.logger)

    def publish(self, session):
        original = []
        with event_scope(session, self.bus) as publisher:
            with event_stage("analyze"):
                emit("stage_started", conditions={"region": "강남"}, values=[None, 0, False])
                emit("llm_decision", intent="plan", reason="관람 계획 요청")
                emit("stage_finished", status="completed", elapsed_ms=1.25)
            run_id = publisher.run_id
        original.extend(self.logger.store.read_events(session, run_id))
        return run_id, original

    def test_original_event_round_trip_and_restart(self):
        captured = []
        self.bus.subscribe(captured.append)
        with patch("requests.post", side_effect=AssertionError("로깅은 LLM을 호출하지 않아야 함")):
            run_id, stored = self.publish("A")
        self.assertEqual([event.model_dump(mode="json") for event in stored],
                         [event.model_dump(mode="json") for event in captured])
        reopened = ExecutionLogStore(self.path).read_events("A", run_id)
        self.assertEqual(reopened, stored)
        self.assertEqual(self.logger.saved_count, 3)
        self.assertEqual(self.logger.failed_count, 0)

    def test_sessions_runs_and_concurrent_writers(self):
        # 테이블 초기 생성 후 서로 다른 세션과 실행이 같은 저장소를 사용한다.
        self.publish("warmup")
        with ThreadPoolExecutor(max_workers=3) as pool:
            runs = list(pool.map(self.publish, ["A", "B", "A"]))
        self.assertEqual(self.logger.failed_count, 0)
        self.assertEqual(len(self.logger.store.read_events("A")), 6)
        self.assertEqual(len(self.logger.store.read_events("B")), 3)
        self.assertEqual(self.logger.store.read_events("missing"), [])
        for run_id, original in runs:
            self.assertEqual([event.sequence for event in original], [1, 2, 3])
            self.assertTrue(all(event.run_id == run_id for event in original))
            self.assertEqual(len({event.session_id for event in original}), 1)

    def test_duplicate_delivery_and_immutable_original(self):
        _, events = self.publish("A")
        event = events[0]
        self.bus.publish(event)
        self.assertEqual(self.logger.duplicate_count, 1)
        self.assertEqual(len(self.logger.store.read_events("A")), 3)
        changed = event.model_copy(update={"payload": {"changed": True}})
        self.bus.publish(changed)
        self.assertEqual(self.logger.failed_count, 1)
        self.assertEqual(self.logger.store.read_events("A")[0], event)
        collision = event.model_copy(update={"event_id": "different-id"})
        self.bus.publish(collision)
        self.assertEqual(self.logger.failed_count, 2)
        self.assertEqual(len(self.logger.store.read_events("A")), 3)

    def test_database_lock_isolated_and_recovers(self):
        run_id, events = self.publish("A")
        connection = sqlite3.connect(self.path)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            pending = ExecutionEvent(session_id="A", run_id=run_id, sequence=4,
                                     type="stage_started", stage="plan", payload={"step": "plan"})
            self.bus.publish(pending)
            self.assertEqual(self.logger.failed_count, 1)
        finally:
            connection.rollback()
            connection.close()
        self.bus.publish(pending)
        self.assertEqual(len(self.logger.store.read_events("A")), 4)
        self.assertEqual(self.bus.delivery_errors, 1)

    def test_graph_response_independent_of_logging(self):
        fixture = verify_events.EventTests()
        fixture.setUp()
        try:
            plan = build_plan(fixture.analysis)
            baseline = run_agent(initial_plan=plan)["result"]
            collected = []
            self.bus.subscribe(collected.append)
            state = run_agent(initial_plan=plan, session_id="graph", event_bus=self.bus)
            self.assertEqual(state["result"], baseline)
            persisted = self.logger.store.read_events("graph", state["run_id"])
            self.assertEqual(persisted, collected)
            self.assertTrue(any(event.type == "tool_responded" for event in persisted))
            unavailable = LoggingAgent(ExecutionLogStore(Path(self.directory.name) / "missing" / "logs.sqlite3"))
            broken_bus = EventBus()
            broken_bus.subscribe(unavailable)
            result = run_agent(initial_plan=plan, event_bus=broken_bus)["result"]
            self.assertEqual(result, baseline)
            self.assertGreater(unavailable.failed_count, 0)
        finally:
            fixture.doCleanups()

    def test_cli_saves_logs_without_events_flag(self):
        fixture = verify_events.EventTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(fixture.analysis, ensure_ascii=False),
        }}]}
        output, errors = io.StringIO(), io.StringIO()
        with patch("logging_agent.LoggingAgent", return_value=self.logger), patch.dict("os.environ", {"LLM_API_KEY": "fixture", "LLM_BASE_URL": "https://example.com/v1", "LLM_MODEL": "fixture"}), patch("agent.requests.post", return_value=response), patch.object(sys, "argv", ["agent.py", "관람 계획 요청", "--respond"]):
            with redirect_stdout(output), redirect_stderr(errors):
                with self.assertRaises(SystemExit) as finished:
                    runpy.run_path("agent.py", run_name="__main__")
        self.assertEqual(finished.exception.code, 0)
        self.assertTrue(json.loads(output.getvalue())["ok"])
        self.assertEqual(errors.getvalue(), "")
        connection = sqlite3.connect(self.path)
        try:
            session_id, run_id = connection.execute(
                "SELECT session_id, run_id FROM execution_events LIMIT 1"
            ).fetchone()
        finally:
            connection.close()
        events = self.logger.store.read_events(session_id, run_id)
        self.assertEqual(len(events), self.logger.saved_count)
        self.assertTrue(any(event.type == "llm_decision" for event in events))
        self.assertTrue(any(event.type == "tool_responded" for event in events))


if __name__ == "__main__":
    unittest.main(verbosity=2)
