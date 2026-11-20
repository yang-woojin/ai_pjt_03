"""F3020 규칙/진단 분리와 증거 부족 검증. 외부 API 호출 없음."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from anomaly import judge_events, evaluate_run
from events import EventBus
from logging_agent import ExecutionLogStore
from planner import build_plan
from workflow import run_agent
from verify_events import EventTests


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.fixture = EventTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.events = []
        bus = EventBus()
        bus.subscribe(self.events.append)
        run_agent(initial_plan=build_plan(self.fixture.analysis), event_bus=bus)

    def renumber(self, events):
        return [e.model_copy(update={"sequence": n}) for n, e in enumerate(events, 1)]

    def repeated(self):
        request = next(e for e in self.events if e.type == "tool_requested")
        response = next(e for e in self.events if e.type == "tool_responded")
        call_id = str(uuid4())
        copies = [e.model_copy(update={"event_id": str(uuid4()), "payload": {**e.payload, "call_id": call_id}})
                  for e in (request, response)]
        return self.renumber(self.events[:-1] + copies + self.events[-1:])

    def store(self, events, path):
        store = ExecutionLogStore(path)
        for event in events:
            store.append(event)
        return store

    def test_normal_no_diagnosis(self):
        with tempfile.TemporaryDirectory() as root, patch("anomaly.requests.post") as post:
            store = self.store(self.events, Path(root) / "logs.db")
            report = evaluate_run(store, self.events[0].session_id, self.events[0].run_id)
            self.assertEqual(report.verdict.status, "normal")
            self.assertEqual(report.diagnosis.status, "not_needed")
            post.assert_not_called()

    def test_duplicate_and_cache(self):
        events = self.repeated()
        self.assertEqual([f.rule for f in judge_events(events).findings], ["duplicate_tool_call"])
        cached = [e.model_copy(update={"type": "tool_reused"}) if e in events[-3:-1] else e for e in events]
        self.assertEqual(judge_events(cached).status, "normal")

    def test_unplanned_call(self):
        events = [e.model_copy(update={"payload": {**e.payload, "tool": "unplanned"}})
                  if e.type in ("tool_requested", "tool_responded") else e for e in self.events]
        self.assertEqual({f.rule for f in judge_events(events).findings}, {"unplanned_tool_call"})

    def test_excess_replanning_and_configured_limit(self):
        anchor = self.events[-1]
        requests = [anchor.model_copy(update={"event_id": str(uuid4()), "type": "replan_requested", "stage": "judge", "payload": {}}) for _ in range(4)]
        report = judge_events(self.renumber(self.events[:-1] + requests + self.events[-1:]))
        self.assertIn("excessive_replanning", [f.rule for f in report.findings])

    def test_missing_evidence_never_normal(self):
        cases = [[], self.events[1:], self.events[:-1],
                 [e for e in self.events if e.type != "tool_responded"],
                 [e.model_copy(update={"payload": {k: v for k, v in e.payload.items() if k != "max_replans"}}) for e in self.events],
                 [e for e in self.events if not(e.stage == "plan" and e.type == "stage_finished")]]
        for events in cases:
            with self.subTest(size=len(events)):
                self.assertEqual(judge_events(events).status, "indeterminate")

    def test_diagnosis_failure_preserves_verdict_and_raw_events(self):
        events = self.repeated()
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {
            "LLM_API_KEY": "test", "LLM_BASE_URL": "https://example.com/v1", "LLM_MODEL": "test"
        }), patch("anomaly.requests.post", side_effect=__import__("requests").Timeout) as post:
            store = self.store(events, Path(root) / "logs.db")
            report = evaluate_run(store, events[0].session_id, events[0].run_id)
            self.assertEqual(report.verdict.status, "anomaly")
            self.assertEqual(report.diagnosis.status, "failed")
            self.assertEqual(store.read_events(events[0].session_id, events[0].run_id), events)
            self.assertEqual(evaluate_run(store, events[0].session_id, events[0].run_id), report)
            self.assertEqual(post.call_count, 1)
            store.delete_session(events[0].session_id)
            self.assertEqual(evaluate_run(store, events[0].session_id, events[0].run_id).verdict.status, "indeterminate")

    def test_diagnosis_separate_from_warning_count(self):
        events = self.repeated()
        response = Mock()
        response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"sentences": ["실행 Agent의 중복 호출을 확인하세요.", "캐시 키와 실행 여부를 검사하세요."]})}}]}
        with tempfile.TemporaryDirectory() as root, patch.dict("os.environ", {
            "LLM_API_KEY": "test", "LLM_BASE_URL": "https://example.com/v1", "LLM_MODEL": "test"
        }), patch("anomaly.requests.post", return_value=response):
            store = self.store(events, Path(root) / "logs.db")
            report = evaluate_run(store, events[0].session_id, events[0].run_id)
            self.assertEqual(report.diagnosis.status, "completed")
            self.assertEqual(len(report.verdict.findings), 1)

    def test_api_exposes_verdict_and_retains_idempotence(self):
        from fastapi.testclient import TestClient
        from app import create_app
        with tempfile.TemporaryDirectory() as root, patch("anomaly.diagnose") as diagnostic:
            store = self.store(self.events, Path(root) / "logs.db")
            client = TestClient(create_app(store))
            url = f"/api/logs/{self.events[0].session_id}/runs/{self.events[0].run_id}/audit"
            first = client.post(url)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json()["verdict"]["status"], "normal")
            self.assertEqual(client.post(url).json(), first.json())
            self.assertEqual(client.post(url.replace(self.events[0].run_id, "missing")).status_code, 404)
            diagnostic.assert_not_called()


if __name__ == "__main__":
    unittest.main()
