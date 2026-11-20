"""영화 관람 플래너의 로그 및 관람 계획 관리 API."""

import sqlite3
from datetime import datetime
from uuid import UUID
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from events import ExecutionEvent
from logging_agent import ExecutionLogStore
from plans import MoviePlanInput, MoviePlanStore, PlanCreated, PlanList, SavedMoviePlan
from chat_service import ChatErrorResponse, ChatFailure, ChatRequest, ChatResponse, ChatService
from memory import MemoryStore
from anomaly import AuditReport, evaluate_run


class LogSessionSummary(BaseModel):
    session_id: str
    run_count: int
    event_count: int
    first_event_at: datetime
    last_event_at: datetime


class LogSessionList(BaseModel):
    items: list[LogSessionSummary]
    total: int
    limit: int
    offset: int


class LogSessionDetail(BaseModel):
    session_id: str
    run_id: str | None
    event_count: int
    events: list[ExecutionEvent]


class DeletedLogSession(BaseModel):
    session_id: str
    deleted_events: int
    deleted_runs: int


def create_app(store: ExecutionLogStore | None = None, *, plan_store: MoviePlanStore | None = None,
               memory_store: MemoryStore | None = None) -> FastAPI:
    app = FastAPI(title="Movie Planner", description="영화 관람 대화·계획 관리·실행 로그 API")
    log_store = store if store is not None else ExecutionLogStore()
    plans = plan_store if plan_store is not None else MoviePlanStore()
    chat = ChatService(log_store, memory_store)
    frontend = Path(__file__).with_name("frontend")
    @app.get("/assets/app.js", include_in_schema=False)
    def frontend_script():
        return FileResponse(frontend / "app.js", media_type="text/javascript")

    @app.get("/assets/stream.mjs", include_in_schema=False)
    def stream_script():
        return FileResponse(frontend / "stream.mjs", media_type="text/javascript")

    app.mount("/assets", StaticFiles(directory=frontend), name="frontend")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(frontend / "index.html")

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    async def storage_error(request: Request, error: Exception):
        name = "계획" if request.url.path.startswith("/api/plans") else "실행 로그"
        if request.url.path == "/api/chat":
            name = "대화 맥락"
        return JSONResponse(status_code=503, content={"detail": f"{name} 저장소를 사용할 수 없습니다. 잠시 후 다시 시도해 주세요."})

    @app.exception_handler(ChatFailure)
    async def chat_error(request: Request, error: ChatFailure):
        return JSONResponse(status_code=error.status_code, content={"detail": error.detail.model_dump(mode="json")})

    @app.post("/api/chat", response_model=ChatResponse, tags=["대화"], responses={
        409: {"model": ChatErrorResponse}, 500: {"model": ChatErrorResponse},
        502: {"model": ChatErrorResponse}, 503: {"model": ChatErrorResponse},
    })
    def send_chat(request: ChatRequest):
        return chat.send(request)

    @app.post("/api/chat/stream", tags=["대화"], response_class=StreamingResponse,
              responses={200: {"content": {"text/event-stream": {}}, "description": "실시간 실행 이벤트와 최종 응답"}})
    def stream_chat(request: ChatRequest):
        return StreamingResponse(chat.stream(request), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/logs", response_model=LogSessionList, tags=["실행 로그"])
    def list_logs(limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0)):
        return log_store.list_sessions(limit=limit, offset=offset)

    @app.get("/api/logs/{session_id}", response_model=LogSessionDetail, tags=["실행 로그"])
    def get_log(session_id: str, run_id: str | None = Query(default=None, min_length=1)):
        events = log_store.read_events(session_id, run_id)
        if not events:
            raise HTTPException(status_code=404, detail="해당 실행 로그를 찾을 수 없습니다.")
        return {"session_id": session_id, "run_id": run_id, "event_count": len(events), "events": events}

    @app.delete("/api/logs/{session_id}", response_model=DeletedLogSession, tags=["실행 로그"])
    def delete_log(session_id: str):
        deleted = log_store.delete_session(session_id)
        if not deleted["deleted_events"]:
            raise HTTPException(status_code=404, detail="해당 실행 로그를 찾을 수 없습니다.")
        return deleted

    @app.post("/api/logs/{session_id}/runs/{run_id}/audit", response_model=AuditReport, tags=["실행 로그"])
    def audit_log(session_id: str, run_id: str):
        if not log_store.read_events(session_id, run_id):
            raise HTTPException(status_code=404, detail="해당 실행 로그를 찾을 수 없습니다.")
        return evaluate_run(log_store, session_id, run_id)

    @app.post("/api/plans", response_model=PlanCreated, status_code=201, tags=["관람 계획"])
    def save_plan(plan: MoviePlanInput):
        return plans.create(plan)

    @app.get("/api/plans", response_model=PlanList, tags=["관람 계획"])
    def list_plans(limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0)):
        return plans.list_plans(limit=limit, offset=offset)

    @app.get("/api/plans/{plan_id}", response_model=SavedMoviePlan, tags=["관람 계획"])
    def get_plan(plan_id: UUID):
        plan = plans.get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail="해당 관람 계획을 찾을 수 없습니다.")
        return plan

    @app.put("/api/plans/{plan_id}", response_model=PlanCreated, tags=["관람 계획"])
    def update_plan(plan_id: UUID, values: MoviePlanInput):
        saved = plans.update(plan_id, values)
        if saved is None:
            raise HTTPException(status_code=404, detail="해당 관람 계획을 찾을 수 없습니다.")
        return saved

    @app.delete("/api/plans/{plan_id}", status_code=204, tags=["관람 계획"])
    def delete_plan(plan_id: UUID):
        if not plans.delete(plan_id):
            raise HTTPException(status_code=404, detail="해당 관람 계획을 찾을 수 없습니다.")
        return Response(status_code=204)

    return app


app = create_app()
