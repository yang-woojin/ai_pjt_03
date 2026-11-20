"""F3018 화면 리소스 검증과 임시 저장소를 사용하는 브라우저 검증 서버."""

import argparse
import unittest
from unittest.mock import Mock

from fastapi.testclient import TestClient

from app import create_app


class FrontendTests(unittest.TestCase):
    def test_pages_and_assets(self):
        with TestClient(create_app()) as client:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="chat-view"', page.text)
            self.assertIn('id="plans-view"', page.text)
            self.assertIn('id="plan-dialog"', page.text)
            self.assertIn('src="/assets/app.js"', page.text)
            self.assertIn('href="/assets/styles.css"', page.text)
            self.assertIn("text/css", client.get("/assets/styles.css").headers["content-type"])
            script = client.get("/assets/app.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn("javascript", script.headers["content-type"])
            self.assertIn('"/api/chat/stream"', script.text)
            stream_module = client.get("/assets/stream.mjs")
            self.assertEqual(stream_module.status_code, 200)
            self.assertIn("javascript", stream_module.headers["content-type"])
            self.assertEqual(client.get("/assets/.env").status_code, 404)


def serve_browser_fixture():
    import uvicorn
    import verify_chat_api

    fixture = verify_chat_api.ChatApiTests()
    fixture.setUp()
    normal_response = fixture.llm_response

    def respond(*args, **kwargs):
        message = kwargs["json"]["messages"][-1]["content"]
        from tools import TOOLS, fail
        TOOLS["get_movie_details"].run.side_effect = None
        if "키 누락 확인" in message:
            TOOLS["get_movie_details"].run.side_effect = lambda **values: fail("INVALID_KEY", "키 누락")
        if "오류 확인" in message:
            return Mock(status_code=429)
        response = normal_response(*args, **kwargs)
        if "재계획 확인" in message:
            import json
            analysis = json.loads(response.json.return_value["choices"][0]["message"]["content"])
            analysis["constraints"]["finish_by"] = "15:30"
            response.json.return_value["choices"][0]["message"]["content"] = json.dumps(analysis, ensure_ascii=False)
        return response

    fixture.post.side_effect = respond
    fixture.plans.create({
        "movie_code": "overlap-test", "title": "겹침 확인용 계획", "viewing_date": fixture.analysis["basis"]["viewing_date"],
        "start_time": "16:00", "end_time": "18:00", "theater_name": "검증 영화관",
    })
    try:
        uvicorn.run(create_app(fixture.logs, plan_store=fixture.plans, memory_store=fixture.memory),
                    host="127.0.0.1", port=8001)
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="8001번 포트에서 모의 응답·임시 DB로 화면을 검증한다.")
    args = parser.parse_args()
    if args.serve:
        serve_browser_fixture()
    else:
        unittest.main(argv=[__file__], verbosity=2)
