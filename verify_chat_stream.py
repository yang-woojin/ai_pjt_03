"""F3019 SSE 진행 이벤트·최종 응답·오류·재계획 검증."""

import asyncio
import json
import unittest
from threading import Event
from unittest.mock import Mock, patch

from chat_service import ChatRequest, ChatService
from tools import fail
import verify_chat_api


def parse_events(text):
    parsed = []
    for block in text.split("\n\n"):
        lines = block.splitlines()
        event_type = next((line[7:] for line in lines if line.startswith("event: ")), None)
        data = next((line[6:] for line in lines if line.startswith("data: ")), None)
        if event_type and data:
            parsed.append((event_type, json.loads(data)))
    return parsed


class ChatStreamTests(unittest.TestCase):
    def setUp(self):
        self.fixture = verify_chat_api.ChatApiTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_ordered_stream_matches_persisted_events(self):
        response = self.fixture.client.post("/api/chat/stream", json={"message": "관람 계획", "session_id": "stream"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        events = parse_events(response.text)
        self.assertEqual(events[0][0], "session")
        self.assertEqual(events[-1][0], "result")
        progress = [data for kind, data in events if kind == "progress"]
        self.assertEqual([event["sequence"] for event in progress], list(range(1, len(progress) + 1)))
        result = events[-1][1]
        stored = self.fixture.logs.read_events("stream", result["run_id"])
        self.assertEqual(progress, [event.model_dump(mode="json") for event in stored])
        self.assertTrue(result["response"]["recommendations"])

    def test_progress_arrives_before_blocked_llm_finishes(self):
        release = Event()
        normal = self.fixture.llm_response

        def delayed(*args, **kwargs):
            if not release.wait(timeout=5):
                raise TimeoutError("test timeout")
            return normal(*args, **kwargs)

        self.fixture.post.side_effect = delayed

        async def consume():
            stream = ChatService(self.fixture.logs, self.fixture.memory).stream(ChatRequest(message="관람 계획"))
            try:
                self.assertEqual(parse_events(await anext(stream))[0][0], "session")
                packet = parse_events(await asyncio.wait_for(anext(stream), timeout=3))[0]
                self.assertEqual(packet[0], "progress")
                self.assertEqual(packet[1]["type"], "stage_started")
                self.assertEqual(packet[1]["stage"], "analyze")
                release.set()
                remaining = [packet async for packet in stream]
                self.assertEqual(parse_events(remaining[-1])[0][0], "result")
            finally:
                release.set()
                await stream.aclose()

        asyncio.run(consume())

    def test_upstream_key_failure_and_limit_are_terminal_errors(self):
        self.fixture.post.side_effect = None
        for status, code in [(401, "INVALID_KEY"), (429, "LLM_RATE_LIMITED")]:
            self.fixture.post.return_value = Mock(status_code=status)
            response = self.fixture.client.post("/api/chat/stream", json={"message": "관람 계획"})
            events = parse_events(response.text)
            self.assertEqual(events[-1][0], "error")
            self.assertEqual(events[-1][1]["detail"]["code"], code)
            self.assertNotIn("fixture-secret", response.text)
        self.assertEqual(self.fixture.client.post("/api/chat/stream", json={"message": " "}).status_code, 422)

    def test_replan_and_cache_events(self):
        self.fixture.analysis["constraints"]["finish_by"] = "15:30"
        response = self.fixture.client.post("/api/chat/stream", json={"message": "짧은 일정", "max_replans": 1})
        events = parse_events(response.text)
        progress = [data for kind, data in events if kind == "progress"]
        self.assertEqual(sum(event["type"] == "replan_requested" for event in progress), 1)
        self.assertEqual(sum(event["type"] == "tool_reused" for event in progress), 2)
        self.assertEqual(events[-1][1]["response"]["status"], "limit_reached")

    def test_tool_failure_is_recorded_and_other_steps_continue(self):
        broken = Mock()
        broken.run.return_value = fail("INVALID_KEY", "키 없음")
        with patch.dict("executor.TOOLS", get_movie_details=broken):
            response = self.fixture.client.post("/api/chat/stream", json={"message": "관람 계획"})
        events = parse_events(response.text)
        completed = [data["payload"] for kind, data in events if kind == "progress" and data["type"] == "tool_responded"]
        self.assertTrue(any(not call["response"]["ok"] and call["response"]["error"]["code"] == "INVALID_KEY" for call in completed))
        self.assertTrue(any(call["tool"] == "search_theaters" and call["response"]["ok"] for call in completed))
        self.assertEqual(events[-1][0], "result")

    def test_live_progress_survives_log_storage_failure(self):
        with patch.object(self.fixture.logs, "append", side_effect=OSError("private path")):
            response = self.fixture.client.post("/api/chat/stream", json={"message": "관람 계획"})
        events = parse_events(response.text)
        self.assertTrue(any(kind == "progress" for kind, data in events))
        self.assertEqual(events[-1][0], "result")
        self.assertTrue(events[-1][1]["warnings"])
        self.assertNotIn("private path", response.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
