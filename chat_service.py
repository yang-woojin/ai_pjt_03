"""F3017 대화 API와 Agent·메모리·실행 로그 연결."""

import sqlite3
import asyncio
import json
from collections.abc import AsyncIterator, Callable
from threading import Event, Thread
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from events import EventBus, ExecutionEvent
from logging_agent import ExecutionLogStore, LoggingAgent
from memory import MemoryConflictError, MemoryStore
from responder import FinalResponse
from tools import NonBlankString
from workflow import run_agent
from anomaly import Audit, AuditReport, Diagnosis, evaluate_run


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: NonBlankString
    session_id: NonBlankString | None = None
    max_replans: int = Field(default=3, strict=True, ge=0, le=10)


class ChatResponse(BaseModel):
    session_id: str
    run_id: str
    response: FinalResponse
    trace: list[str]
    warnings: list[str]
    audit: AuditReport | None = None


class ChatErrorDetail(BaseModel):
    code: str
    message: str
    session_id: str
    run_id: str | None = None


class ChatErrorResponse(BaseModel):
    detail: ChatErrorDetail


class ChatFailure(Exception):
    def __init__(self, status_code: int, detail: ChatErrorDetail):
        self.status_code = status_code
        self.detail = detail


class ChatService:
    def __init__(self, log_store: ExecutionLogStore, memory: MemoryStore | None = None):
        self.log_store = log_store
        self.memory = memory

    def send(self, request: ChatRequest, on_event: Callable[[ExecutionEvent], None] | None = None) -> ChatResponse:
        session_id = request.session_id or str(uuid4())
        try:
            memory = self.memory if self.memory is not None else MemoryStore()
            version, context = memory.load(session_id)
        except (sqlite3.Error, OSError, ValueError):
            raise ChatFailure(503, ChatErrorDetail(
                code="MEMORY_UNAVAILABLE", message="대화 맥락을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.",
                session_id=session_id,
            )) from None
        bus = EventBus()
        logger = LoggingAgent(self.log_store)
        bus.subscribe(logger)
        if on_event is not None:
            bus.subscribe(on_event)
        run_metadata = {}
        bus.subscribe(lambda event: run_metadata.setdefault("run_id", event.run_id))
        try:
            state = run_agent(request.message, previous_context=context, session_id=session_id,
                              event_bus=bus, max_replans=request.max_replans)
        except Exception:
            raise ChatFailure(500, ChatErrorDetail(
                code="AGENT_ERROR", message="요청 처리 중 오류가 발생했습니다. 다시 시도해 주세요.",
                session_id=session_id, run_id=run_metadata.get("run_id"),
            )) from None
        result = state["result"]
        try:
            audit = evaluate_run(self.log_store, session_id, state["run_id"])
        except (sqlite3.Error, OSError):
            audit = AuditReport(verdict=Audit(status="indeterminate", missing_evidence=["실행 로그 저장소를 읽지 못했습니다."]),
                                diagnosis=Diagnosis(status="not_needed"))
        # 메인 Agent를 호출한 서비스에서도 규칙 판정과 진단을 각각 참조한다.
        state["audit"] = audit
        if not result["ok"]:
            error = result["error"]
            status_code = 503 if error["code"] in ("LLM_CONFIG_ERROR", "INVALID_KEY", "LLM_RATE_LIMITED") else 502
            raise ChatFailure(status_code, ChatErrorDetail(
                code=error["code"], message=error["message"], session_id=session_id, run_id=state["run_id"],
            ))

        warnings = []
        if logger.failed_count:
            warnings.append("일부 실행 로그를 저장하지 못했습니다.")
        try:
            memory.save_turn(session_id, version, request.message, state["analysis"].model_dump(mode="json"), result, context)
        except MemoryConflictError:
            raise ChatFailure(409, ChatErrorDetail(
                code="MEMORY_CONFLICT", message="같은 세션이 다른 요청에서 갱신되었습니다. 다시 요청해 주세요.",
                session_id=session_id, run_id=state["run_id"],
            )) from None
        except (sqlite3.Error, OSError):
            warnings.append("대화 맥락을 저장하지 못했습니다. 다음 요청에 조건을 다시 알려 주세요.")
        return ChatResponse(session_id=session_id, run_id=state["run_id"], response=result["data"],
                            trace=state["trace"], warnings=warnings, audit=audit)

    async def stream(self, request: ChatRequest) -> AsyncIterator[str]:
        request = request.model_copy(update={"session_id": request.session_id or str(uuid4())})
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        closed = Event()

        def publish(kind, data):
            if closed.is_set():
                return
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (kind, data))
            except RuntimeError:
                # 연결이 닫힌 뒤에도 이미 시작한 실행은 로그·메모리 저장을 마친다.
                pass

        def work():
            try:
                result = self.send(request, on_event=lambda event: publish("progress", event.model_dump(mode="json")))
                publish("result", result.model_dump(mode="json"))
            except ChatFailure as error:
                publish("error", {"status_code": error.status_code, "detail": error.detail.model_dump(mode="json")})
            except Exception:
                publish("error", {"status_code": 500, "detail": {
                    "code": "AGENT_ERROR", "message": "요청 처리 중 오류가 발생했습니다. 다시 시도해 주세요.",
                    "session_id": request.session_id, "run_id": None,
                }})

        try:
            yield f"event: session\ndata: {json.dumps({'session_id': request.session_id})}\n\n"
            Thread(target=work, daemon=True).start()
            while True:
                try:
                    kind, data = await asyncio.wait_for(queue.get(), timeout=10)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                if kind in ("result", "error"):
                    return
        finally:
            closed.set()
