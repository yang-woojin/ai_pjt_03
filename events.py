"""메인 Agent와 구독자를 분리하는 동기식 실행 이벤트 발행기."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from threading import RLock
from typing import Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class ExecutionEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str = Field(default_factory=lambda: str(uuid4()))
    session_id: str
    run_id: str
    sequence: int
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    type: Literal[
        "stage_started", "stage_finished", "tool_requested", "tool_responded",
        "tool_reused", "task_skipped", "llm_decision", "replan_requested",
    ]
    stage: str | None
    payload: dict


class EventBus:
    def __init__(self):
        self._subscribers: list[Callable[[ExecutionEvent], None]] = []
        self._lock = RLock()
        self.delivery_errors = 0

    def subscribe(self, subscriber: Callable[[ExecutionEvent], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(subscriber)

        def unsubscribe():
            with self._lock:
                if subscriber in self._subscribers:
                    self._subscribers.remove(subscriber)

        return unsubscribe

    def publish(self, event: ExecutionEvent) -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
        for subscriber in subscribers:
            try:
                # 한 구독자가 payload를 수정해도 다음 구독자의 원본에 영향을 주지 않는다.
                subscriber(event.model_copy(deep=True))
            except Exception:
                with self._lock:
                    self.delivery_errors += 1


class EventPublisher:
    def __init__(self, bus: EventBus, session_id: str | None):
        self.bus = bus
        self.session_id = session_id if session_id is not None else str(uuid4())
        self.run_id = str(uuid4())
        self._sequence = 0
        self._lock = RLock()

    def emit(self, event_type: str, payload: dict) -> None:
        with self._lock:
            self._sequence += 1
            event = ExecutionEvent(
                session_id=self.session_id, run_id=self.run_id, sequence=self._sequence,
                type=event_type, stage=_stage.get(), payload=payload,
            )
            self.bus.publish(event)


_publisher: ContextVar[EventPublisher | None] = ContextVar("event_publisher", default=None)
_stage: ContextVar[str | None] = ContextVar("event_stage", default=None)


@contextmanager
def event_scope(session_id: str | None = None, bus: EventBus | None = None):
    publisher = EventPublisher(bus if bus is not None else EventBus(), session_id)
    token = _publisher.set(publisher)
    stage_token = _stage.set(None)
    try:
        yield publisher
    finally:
        _stage.reset(stage_token)
        _publisher.reset(token)


@contextmanager
def event_stage(name: str):
    token = _stage.set(name)
    try:
        yield
    finally:
        _stage.reset(token)


def emit(event_type: str, **payload) -> None:
    publisher = _publisher.get()
    if publisher is not None:
        publisher.emit(event_type, payload)
