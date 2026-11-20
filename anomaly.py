"""F3020: 규칙 판정과 선택적 LLM 진단. 원본 이벤트는 변경하지 않는다."""

import json
import os
import sqlite3
from contextlib import closing
from typing import Literal

import requests
from pydantic import BaseModel, Field

from events import ExecutionEvent


class Finding(BaseModel):
    rule: str
    message: str
    event_ids: list[str]


class Audit(BaseModel):
    status: Literal["normal", "anomaly", "indeterminate"]
    findings: list[Finding] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)


class Diagnosis(BaseModel):
    status: Literal["not_needed", "completed", "failed"]
    sentences: list[str] = Field(default_factory=list, max_length=3)


class AuditReport(BaseModel):
    verdict: Audit
    diagnosis: Diagnosis


def judge_events(events: list[ExecutionEvent]) -> Audit:
    """오직 이벤트 근거로 판정한다. 캐시 적중은 외부 호출이 아니다."""
    events = sorted(events, key=lambda event: event.sequence)
    missing, findings = [], []
    if not events or len({(e.session_id, e.run_id) for e in events}) != 1:
        return Audit(status="indeterminate", missing_evidence=["단일 실행의 이벤트가 필요합니다."])
    if [e.sequence for e in events] != list(range(1, len(events) + 1)):
        missing.append("실행 이벤트 순번이 누락되거나 중복되었습니다.")
    if events[0].type != "stage_started" or events[0].stage != "analyze":
        missing.append("분석 시작 이벤트가 없습니다.")
    if events[-1].type != "stage_finished" or events[-1].stage != "respond":
        missing.append("최종 응답 종료 이벤트가 없습니다.")
    finished_stages = {e.stage for e in events if e.type == "stage_finished"}
    analysis_failed = any(e.stage == "analyze" and e.type == "stage_finished" and e.payload.get("status") == "failed" for e in events)
    required_stages = {"analyze", "respond"} if analysis_failed else {"analyze", "plan", "execute", "judge", "respond"}
    if required_stages - finished_stages:
        missing.append("필수 실행 단계의 종료 근거가 누락되었습니다.")
    active, requested, responded, seen = [], {}, set(), {}
    plan = None
    limits = set()
    replan_requests = 0
    plan_count = 0
    for event in events:
        p = event.payload
        if event.type == "stage_started":
            active.append(event.stage)
            limit = p.get("max_replans")
            if type(limit) is int and limit >= 0:
                limits.add(limit)
        elif event.type == "stage_finished":
            if p.get("status") not in ("completed", "failed"):
                missing.append("단계 종료 상태가 없습니다.")
            if not active or active.pop() != event.stage:
                missing.append("단계 시작·종료가 대응하지 않습니다.")
            if event.stage == "plan":
                plan = p.get("plan")
                plan_count += 1
                if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
                    plan = None
                    missing.append("Tool 실행 계획이 없습니다.")
        elif event.type == "replan_requested":
            replan_requests += 1
        elif event.type == "tool_requested":
            call_id = p.get("call_id")
            if not call_id or call_id in requested or not isinstance(p.get("arguments"), dict) or not p.get("tool"):
                missing.append("Tool 요청의 식별자·입력 근거가 부족합니다.")
                continue
            requested[call_id] = event
            key = (p["tool"], json.dumps(p["arguments"], sort_keys=True, ensure_ascii=False))
            if key in seen:
                findings.append(Finding(rule="duplicate_tool_call", message="같은 Tool을 동일 입력으로 다시 호출했습니다.",
                                        event_ids=[seen[key], event.event_id]))
            else:
                seen[key] = event.event_id
            if plan is None:
                missing.append("호출 당시의 계획이 없어 계획 외 호출을 판정할 수 없습니다.")
            elif not any(t.get("tool") == p["tool"] and t.get("step_id") == p.get("step_id")
                         for t in plan["tasks"] if isinstance(t, dict)):
                findings.append(Finding(rule="unplanned_tool_call", message="실행 계획에 없는 Tool 단계가 호출되었습니다.",
                                        event_ids=[event.event_id]))
        elif event.type == "tool_responded":
            call_id = p.get("call_id")
            request = requested.get(call_id)
            if request is None or call_id in responded or any(
                request.payload.get(k) != p.get(k) for k in ("tool", "step_id", "arguments")
            ):
                missing.append("Tool 요청·응답이 대응하지 않습니다.")
            responded.add(call_id)
    if active:
        missing.append("종료되지 않은 단계가 있습니다.")
    if set(requested) - responded:
        missing.append("응답이 누락된 Tool 호출이 있습니다.")
    if len(limits) != 1:
        missing.append("일관된 재계획 상한 근거가 없습니다.")
    else:
        limit = next(iter(limits))
        counts = [e.payload.get("replan_count", 0) for e in events if e.type in ("stage_started", "stage_finished")]
        if replan_requests > limit or max(0, plan_count - 1) > limit or any(type(n) is int and n > limit for n in counts):
            findings.append(Finding(rule="excessive_replanning", message=f"재계획이 설정 상한 {limit}회를 초과했습니다.",
                                    event_ids=[e.event_id for e in events if e.type == "replan_requested" or e.stage == "plan"]))
    missing = list(dict.fromkeys(missing))
    # 확인된 이상은 유지하되, 근거 부족을 함께 명시한다.
    return Audit(status="anomaly" if findings else "indeterminate" if missing else "normal",
                 findings=findings, missing_evidence=missing)


def diagnose(verdict: Audit) -> Diagnosis:
    if verdict.status != "anomaly":
        return Diagnosis(status="not_needed")
    try:
        key, base, model = (os.environ.get(k) for k in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"))
        if not all((key, base, model)):
            return Diagnosis(status="failed")
        response = requests.post(base.rstrip("/") + "/chat/completions", headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "messages": [
                {"role": "system", "content": "실행 감사 진단자다. 아래 규칙 판정을 변경하지 말고 책임 Agent와 수정 방법을 한국어 최대 3문장으로 설명하라. 근거가 부족하면 단정하지 마라. JSON {\"sentences\":[\"한 문장\"]}만 반환하라. 각 항목은 하나의 문장이다."},
                {"role": "user", "content": verdict.model_dump_json()}],
                "response_format": {"type": "json_object"}}, timeout=30)
        response.raise_for_status()
        choice = response.json()["choices"][0]
        if choice.get("finish_reason") != "stop":
            raise ValueError("incomplete diagnosis")
        values = json.loads(choice["message"]["content"])["sentences"]
        if not isinstance(values, list) or not 1 <= len(values) <= 3 or any(
            not isinstance(s, str) or not s.strip() or len(s) > 350 or any(c in s.rstrip(".!?。 ") for c in ".!?。\n")
            for s in values
        ):
            raise ValueError("diagnosis must contain at most three sentences")
        return Diagnosis(status="completed", sentences=values)
    except Exception:
        # 진단은 부가 기능이다. 공급자/응답 장애가 이미 저장한 규칙 판정을 훼손하면 안 된다.
        return Diagnosis(status="failed")


def evaluate_run(store, session_id: str, run_id: str) -> AuditReport:
    """규칙 판정을 먼저 커밋한다. 진단 장애가 판정/원본 로그를 지우지 않는다."""
    events = store.read_events(session_id, run_id)
    verdict = judge_events(events)
    if not events or events[-1].type != "stage_finished" or events[-1].stage != "respond":
        return AuditReport(verdict=verdict, diagnosis=Diagnosis(status="not_needed"))
    with closing(sqlite3.connect(store.path, timeout=0.2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        store._initialize(db)
        if not db.execute("SELECT 1 FROM execution_events WHERE session_id=? AND run_id=?", (session_id, run_id)).fetchone():
            return AuditReport(verdict=verdict, diagnosis=Diagnosis(status="not_needed"))
        existing = db.execute("SELECT verdict_json, diagnosis_json FROM execution_audits WHERE run_id=?", (run_id,)).fetchone()
        if existing:
            return AuditReport(verdict=Audit.model_validate_json(existing[0]),
                               diagnosis=Diagnosis.model_validate_json(existing[1]) if existing[1] else Diagnosis(status="failed"))
        db.execute("INSERT INTO execution_audits VALUES (?, ?, ?, NULL)", (run_id, session_id, verdict.model_dump_json()))
    diagnosis = diagnose(verdict) if verdict.status == "anomaly" else Diagnosis(status="not_needed")
    with closing(sqlite3.connect(store.path, timeout=0.2)) as db, db:
        db.execute("UPDATE execution_audits SET diagnosis_json=? WHERE run_id=? AND session_id=?",
                   (diagnosis.model_dump_json(), run_id, session_id))
    return AuditReport(verdict=verdict, diagnosis=diagnosis)
