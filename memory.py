"""세션별 최근 대화와 조건 요약을 SQLite에 저장한다."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path


class MemoryConflictError(RuntimeError):
    pass


class MemoryStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else Path(__file__).with_name("session_memory.sqlite3")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS sessions "
                "(session_id TEXT PRIMARY KEY, version INTEGER NOT NULL, context TEXT NOT NULL)"
            )

    def load(self, session_id: str) -> tuple[int, dict | None]:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(
                "SELECT version, context FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else (0, None)

    def save(self, session_id: str, version: int, context: dict) -> None:
        payload = json.dumps(context, ensure_ascii=False)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT version FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if (row[0] if row else 0) != version:
                raise MemoryConflictError("동일 세션이 다른 요청에서 갱신되었습니다. 다시 요청해 주세요.")
            connection.execute(
                "INSERT INTO sessions VALUES (?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET version=excluded.version, context=excluded.context",
                (session_id, version + 1, payload),
            )

    def save_turn(self, session_id: str, version: int, message: str, analysis: dict,
                  result: dict, previous_context: dict | None = None) -> None:
        if analysis["intent"] == "other" and previous_context:
            analysis = previous_context["analysis"]
        self.save(session_id, version, {
            "request": message, "analysis": analysis, "response_summary": summarize_result(result),
        })


def summarize_result(result: dict) -> dict:
    data = result["data"]
    summary = {"status": data.get("status", "analyzed")}
    execution = data.get("execution", data)
    if data.get("attempts"):
        execution = data["attempts"][-1]["execution"]
    summary["movies"] = [
        {"movie_code": movie["movie_code"], "title": movie["title"]}
        for movie in execution.get("movie_details", [])
    ]
    summary["clarification_questions"] = data.get("clarification_questions", [])
    if "recommendations" in data:
        summary["movies"] = [
            {"movie_code": movie["movie_code"], "title": movie["title"]}
            for movie in data["recommendations"]
        ]
        summary["message"] = data["message"]
    return summary
