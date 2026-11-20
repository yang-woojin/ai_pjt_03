"""F3017 대화·계획·로그 API 연결과 세션·오류 처리 검증."""

import copy
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import create_app
from logging_agent import ExecutionLogStore
from memory import MemoryStore
from plans import MoviePlanStore
import verify_events
from workflow import run_agent


class ChatApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.logs = ExecutionLogStore(self.root / "logs.sqlite3")
        self.memory = MemoryStore(self.root / "memory.sqlite3")
        self.plans = MoviePlanStore(self.root / "plans.sqlite3")
        self.client = TestClient(create_app(self.logs, plan_store=self.plans, memory_store=self.memory))
        self.addCleanup(self.client.close)
        fixture = verify_events.EventTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.analysis = fixture.analysis
        configuration = patch.dict("os.environ", {"LLM_API_KEY": "fixture-secret", "LLM_BASE_URL": "https://example.com/v1", "LLM_MODEL": "fixture"})
        configuration.start()
        self.addCleanup(configuration.stop)
        post = patch("agent.requests.post", side_effect=self.llm_response)
        self.post = post.start()
        self.addCleanup(post.stop)

    def llm_response(self, *args, **kwargs):
        import json

        analysis = copy.deepcopy(self.analysis)
        message = kwargs["json"]["messages"][-1]["content"]
        if "홍대" in message:
            analysis["preferences"]["region"] = "홍대"
        if "안녕" in message:
            analysis["intent"] = "other"
        if message == "영화 추천해줘":
            analysis["basis"] = {"viewing_date": None, "preferred_time": None}
            analysis["constraints"]["earliest_start"] = None
            analysis["clarification_questions"] = ["관람 날짜와 시작 시각을 알려 주세요."]
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(analysis, ensure_ascii=False),
        }}]}
        return response

    def test_chat_to_plan_and_logs_normal_entry_points(self):
        response = self.client.post("/api/chat", json={"message": "관람 계획을 추천해줘"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["session_id"] and data["run_id"])
        self.assertEqual(data["trace"], ["analyze", "plan", "execute", "judge", "respond"])
        self.assertEqual(data["warnings"], [])
        movie = data["response"]["recommendations"][0]
        saved = self.client.post("/api/plans", json={
            "movie_code": movie["movie_code"], "title": movie["title"],
            "viewing_date": movie["calculated_start"][:10], "start_time": movie["calculated_start"][11:16],
            "end_date": movie["calculated_finish"][:10], "end_time": movie["calculated_finish"][11:16],
        })
        self.assertEqual(saved.status_code, 201)
        self.assertEqual(self.client.get("/api/plans").json()["total"], 1)
        logs = self.client.get(f"/api/logs/{data['session_id']}?run_id={data['run_id']}")
        self.assertEqual(logs.status_code, 200)
        self.assertTrue(any(event["type"] == "llm_decision" for event in logs.json()["events"]))
        version, context = self.memory.load(data["session_id"])
        self.assertEqual(version, 1)
        self.assertTrue(context["response_summary"]["movies"])

    def test_followup_memory_and_greeting_preservation(self):
        self.client.post("/api/chat", json={"message": "관람 계획", "session_id": "A"})
        _, original = self.memory.load("A")
        followup = self.client.post("/api/chat", json={"message": "지역만 홍대로 바꿔줘", "session_id": "A"})
        self.assertEqual(followup.status_code, 200)
        version, current = self.memory.load("A")
        self.assertEqual(version, 2)
        self.assertEqual(current["analysis"]["basis"], original["analysis"]["basis"])
        self.assertEqual(current["analysis"]["constraints"], original["analysis"]["constraints"])
        self.assertEqual(current["analysis"]["preferences"]["region"], "홍대")
        greeting = self.client.post("/api/chat", json={"message": "안녕", "session_id": "A"})
        self.assertEqual(greeting.status_code, 200)
        self.assertEqual(self.memory.load("A")[1]["analysis"], current["analysis"])
        self.assertEqual(self.memory.load("B"), (0, None))
        messages = self.post.call_args_list[1].kwargs["json"]["messages"]
        self.assertTrue(any("이전 대화" in message["content"] for message in messages))

    def test_clarification_and_request_validation(self):
        response = self.client.post("/api/chat", json={"message": "영화 추천해줘"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["response"]["clarification_questions"])
        self.assertFalse(response.json()["response"]["recommendations"])
        count = self.post.call_count
        for request in ({"message": " "}, {"message": "요청", "max_replans": 11},
                        {"message": "요청", "max_replans": True}, {"message": "요청", "initial_plan": {}}):
            self.assertEqual(self.client.post("/api/chat", json=request).status_code, 422)
        self.assertEqual(self.post.call_count, count)

    def test_upstream_error_is_safe_and_does_not_update_memory(self):
        self.post.side_effect = None
        for upstream_status, api_status, code in [(500, 502, "LLM_ERROR"), (429, 503, "LLM_RATE_LIMITED")]:
            self.post.return_value = Mock(status_code=upstream_status)
            response = self.client.post("/api/chat", json={"message": "관람 계획", "session_id": "failed"})
            self.assertEqual(response.status_code, api_status)
            detail = response.json()["detail"]
            self.assertEqual(detail["code"], code)
            self.assertNotIn("fixture-secret", response.text)
            self.assertTrue(detail["run_id"])
            self.assertEqual(self.memory.load("failed"), (0, None))
            self.assertTrue(self.logs.read_events("failed", detail["run_id"]))

    def test_missing_configuration_and_memory_read_failure(self):
        with patch.dict("os.environ", {"LLM_API_KEY": ""}):
            response = self.client.post("/api/chat", json={"message": "관람 계획"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "LLM_CONFIG_ERROR")
        with patch.object(self.memory, "load", side_effect=sqlite3.OperationalError("private path")):
            response = self.client.post("/api/chat", json={"message": "관람 계획"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "MEMORY_UNAVAILABLE")
        self.assertNotIn("private path", response.text)

    def test_logging_and_memory_save_failures_warn_without_losing_answer(self):
        broken_logs = ExecutionLogStore(self.root / "missing" / "logs.sqlite3")
        with TestClient(create_app(broken_logs, plan_store=self.plans, memory_store=self.memory)) as client:
            response = client.post("/api/chat", json={"message": "관람 계획"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["warnings"])
        self.assertTrue(response.json()["response"]["recommendations"])
        with patch.object(self.memory, "save_turn", side_effect=sqlite3.OperationalError("private details")):
            response = self.client.post("/api/chat", json={"message": "관람 계획"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["warnings"])
        self.assertNotIn("private details", response.text)

    def test_concurrent_same_session_does_not_overwrite_context(self):
        barrier = Barrier(2)

        def synchronized_run(*args, **kwargs):
            barrier.wait(timeout=10)
            return run_agent(*args, **kwargs)

        with patch("chat_service.run_agent", side_effect=synchronized_run):
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(pool.map(lambda _: self.client.post("/api/chat", json={"message": "관람 계획", "session_id": "shared"}), range(2)))
        self.assertEqual(sorted(reply.status_code for reply in replies), [200, 409])
        self.assertEqual(self.memory.load("shared")[0], 1)
        self.assertEqual(self.logs.list_sessions()["items"][0]["run_count"], 2)

    def test_unexpected_agent_error_does_not_expose_exception(self):
        with patch("chat_service.run_agent", side_effect=RuntimeError("private endpoint and key")):
            response = self.client.post("/api/chat", json={"message": "관람 계획"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["detail"]["code"], "AGENT_ERROR")
        self.assertNotIn("private endpoint", response.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
