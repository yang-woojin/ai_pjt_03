"""F3012 이벤트 발행과 구독자 분리 회귀 검증."""

import json
import io
import runpy
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from events import EventBus, emit, event_scope, event_stage
from planner import build_plan
from tools import KOREA_TIME
from workflow import run_agent
from logging_agent import ExecutionLogStore, LoggingAgent


class EventTests(unittest.TestCase):
    def setUp(self):
        self.analysis = {
            "intent": "plan",
            "basis": {"viewing_date": (datetime.now(KOREA_TIME).date() + timedelta(days=1)).isoformat(), "preferred_time": "15:00"},
            "preferences": {"region": "강남", "genres": [], "movie_title": None, "budget_krw": None},
            "constraints": {"earliest_start": "15:00", "finish_by": "19:00", "max_budget_krw": None, "other_conditions": []},
            "clarification_questions": [], "reason": "날짜·시간·지역을 지정한 영화 관람 계획 요청입니다.",
        }
        box = Mock()

        def candidates(**arguments):
            yesterday = datetime.now(KOREA_TIME).date() - timedelta(days=1)
            requested = datetime.fromisoformat(arguments["target_date"]).date()
            return {"ok": True, "data": {
                "requested_date": str(requested), "queried_date": str(min(requested, yesterday)),
                "movies": [{"movie_code": "1", "title": "검증 영화"}],
            }}

        box.run.side_effect = candidates
        details = Mock()
        details.run.return_value = {"ok": True, "data": {
            "movie_code": "1", "title": "검증 영화", "runtime_minutes": 98, "genres": [], "age_rating": None,
        }}
        theaters = Mock()
        theaters.run.return_value = {"ok": True, "data": {"theaters": [
            {"name": "검증 영화관", "address": "검증 주소", "url": "https://place.map.kakao.com/1"},
        ]}}
        self.tools = {"get_box_office": box, "get_movie_details": details, "search_theaters": theaters}
        self.patcher = patch.dict("executor.TOOLS", self.tools)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_stage_order_and_call_correlation(self):
        events = []
        bus = EventBus()
        bus.subscribe(events.append)
        state = run_agent(initial_plan=build_plan(self.analysis), session_id="A", event_bus=bus)
        self.assertEqual([event.sequence for event in events], list(range(1, len(events) + 1)))
        self.assertEqual([event.stage for event in events if event.type == "stage_started"], state["trace"])
        self.assertEqual([event.stage for event in events if event.type == "stage_finished"], state["trace"])
        self.assertTrue(all(event.session_id == "A" and event.run_id == state["run_id"] for event in events))
        requested = {event.payload["call_id"] for event in events if event.type == "tool_requested"}
        responded = {event.payload["call_id"] for event in events if event.type == "tool_responded"}
        self.assertEqual(requested, responded)
        self.assertEqual(len(requested), 3)
        self.assertTrue(all(event.payload["elapsed_ms"] >= 0 for event in events if event.type in ("tool_responded", "stage_finished")))
        self.assertTrue(all(event.timestamp.tzinfo is not None for event in events))

    def test_llm_decision_contains_intent_and_reason(self):
        events = []
        bus = EventBus()
        bus.subscribe(events.append)
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(self.analysis, ensure_ascii=False),
        }}]}
        with patch.dict("os.environ", {"LLM_API_KEY": "fixture-key", "LLM_BASE_URL": "https://example.com/v1", "LLM_MODEL": "fixture"}), patch("agent.requests.post", return_value=response):
            state = run_agent("영화 관람 계획", event_bus=bus)
        decisions = [event for event in events if event.type == "llm_decision"]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].stage, "analyze")
        self.assertEqual(decisions[0].payload["intent"], "plan")
        self.assertEqual(decisions[0].payload["reason"], self.analysis["reason"])
        self.assertEqual(state["planning"].status, "satisfied")
        self.assertNotIn("fixture-key", "".join(event.model_dump_json() for event in events))

    def test_absent_broken_and_mutating_subscribers(self):
        plan = build_plan(self.analysis)
        baseline = run_agent(initial_plan=plan)["result"]
        events = []
        bus = EventBus()

        def broken(event):
            raise OSError("구독자 저장 실패")

        bus.subscribe(broken)
        bus.subscribe(lambda event: event.payload.clear())
        unsubscribe = bus.subscribe(events.append)
        actual = run_agent(initial_plan=plan, event_bus=bus)["result"]
        self.assertEqual(actual, baseline)
        self.assertEqual(bus.delivery_errors, len(events))
        self.assertTrue(all(event.payload for event in events))
        unsubscribe()
        count = len(events)
        run_agent(initial_plan=plan, event_bus=bus)
        self.assertEqual(len(events), count)

    def test_cli_keeps_final_response_and_events_separate(self):
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(self.analysis, ensure_ascii=False),
        }}]}
        output, errors = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            from pathlib import Path

            logger = LoggingAgent(ExecutionLogStore(Path(directory) / "logs.sqlite3"))
            with patch("logging_agent.LoggingAgent", return_value=logger), patch.dict("os.environ", {"LLM_API_KEY": "fixture-key", "LLM_BASE_URL": "https://example.com/v1", "LLM_MODEL": "fixture"}), patch("agent.requests.post", return_value=response), patch.object(sys, "argv", ["agent.py", "영화 관람 계획", "--respond", "--events"]):
                with redirect_stdout(output), redirect_stderr(errors):
                    with self.assertRaises(SystemExit) as finished:
                        runpy.run_path("agent.py", run_name="__main__")
            self.assertGreater(logger.saved_count, 0)
        self.assertEqual(finished.exception.code, 0)
        self.assertTrue(json.loads(output.getvalue())["ok"])
        events = [json.loads(line) for line in errors.getvalue().splitlines()]
        self.assertTrue(any(event["type"] == "llm_decision" for event in events))
        self.assertTrue(any(event["type"] == "tool_responded" for event in events))

    def test_replan_cache_is_distinct_from_external_calls(self):
        self.analysis["constraints"]["finish_by"] = "15:30"
        events = []
        bus = EventBus()
        bus.subscribe(events.append)
        state = run_agent(initial_plan=build_plan(self.analysis), max_replans=1, event_bus=bus)
        self.assertEqual(state["planning"].status, "limit_reached")
        self.assertEqual(sum(event.type == "replan_requested" for event in events), 1)
        self.assertEqual(sum(event.type == "tool_requested" for event in events), 4)
        self.assertEqual(sum(event.type == "tool_responded" for event in events), 4)
        self.assertEqual(sum(event.type == "tool_reused" for event in events), 2)
        self.assertEqual(self.tools["get_movie_details"].run.call_count, 1)
        self.assertEqual(self.tools["search_theaters"].run.call_count, 1)

    def test_tool_and_stage_failure_events(self):
        events = []
        bus = EventBus()
        bus.subscribe(events.append)
        self.tools["get_box_office"].run.side_effect = RuntimeError("internal details")
        state = run_agent(initial_plan=build_plan(self.analysis), event_bus=bus)
        responses = [event for event in events if event.type == "tool_responded"]
        self.assertTrue(any(not event.payload["response"]["ok"] for event in responses))
        self.assertTrue(any(event.type == "task_skipped" for event in events))
        self.assertTrue(state["result"]["ok"])
        with patch("workflow.execute_plan", side_effect=ValueError("private details")):
            with self.assertRaises(ValueError):
                run_agent(initial_plan=build_plan(self.analysis), event_bus=bus)
        failed = [event for event in events if event.type == "stage_finished" and event.payload["status"] == "failed"]
        self.assertTrue(failed)
        self.assertEqual(failed[-1].payload["error_type"], "ValueError")
        self.assertNotIn("private details", "".join(event.model_dump_json() for event in events))

    def test_session_and_run_isolation(self):
        events = []
        bus = EventBus()
        bus.subscribe(events.append)

        def publish(session):
            with event_scope(session, bus):
                with event_stage("analyze"):
                    emit("stage_started", marker=session)
                    emit("stage_finished", marker=session)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(publish, ["A", "B", "A"]))
        groups = {}
        for event in events:
            self.assertEqual(event.session_id, event.payload["marker"])
            groups.setdefault(event.run_id, []).append(event)
        self.assertEqual(len(groups), 3)
        self.assertTrue(all([event.sequence for event in group] == [1, 2] for group in groups.values()))
        emit("stage_started", marker="outside")
        self.assertEqual(len(events), 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
