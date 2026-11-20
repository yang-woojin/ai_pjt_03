"""LangGraph 메인 Agent. 분석 → 계획 → 실행 → 판단 → 응답."""

from datetime import date, datetime, timedelta
from typing import Literal
from time import perf_counter

from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from agent import RequestAnalysis, analyze_request
from evaluator import ConstraintEvaluation, evaluate_constraints
from executor import ExecutionResult, execute_plan
from planner import ExecutionPlan, build_plan
from replanner import PlanningResult
from responder import generate_response
from tools import KOREA_TIME, ok
from events import EventBus, emit, event_scope, event_stage


class AgentState(TypedDict, total=False):
    message: str
    previous_context: dict | None
    reference_date: date
    initial_plan: ExecutionPlan
    analysis: RequestAnalysis
    plan: ExecutionPlan
    execution: ExecutionResult
    attempts: list[ConstraintEvaluation]
    cache: dict
    max_replans: int
    replan_count: int
    route: Literal["plan", "respond"]
    planning: PlanningResult
    result: dict
    trace: list[str]
    session_id: str
    run_id: str


def analyze(state: AgentState) -> dict:
    if "initial_plan" in state:
        return {"analysis": state["initial_plan"].analysis, "trace": ["analyze"]}
    result = analyze_request(
        state["message"], previous_context=state.get("previous_context"),
        reference_date=state.get("reference_date"),
    )
    if not result["ok"]:
        return {"result": result, "trace": ["analyze"]}
    return {"analysis": RequestAnalysis.model_validate(result["data"]), "trace": ["analyze"]}


def plan(state: AgentState) -> dict:
    count = state["replan_count"]
    if state["attempts"]:
        current = state["plan"].model_copy(deep=True)
        source = state["attempts"][-1].execution.candidates
        task = next(task for task in current.tasks if task.tool == "get_box_office")
        task.arguments["target_date"] = (source.queried_date - timedelta(days=1)).isoformat()
        count += 1
    else:
        current = state.get("initial_plan") or build_plan(state["analysis"])
    return {"plan": current, "replan_count": count, "trace": state["trace"] + ["plan"]}


def execute(state: AgentState) -> dict:
    cache = dict(state["cache"])
    execution = execute_plan(state["plan"], cache=cache)
    if state["replan_count"] and execution.candidates:
        execution.candidates.requested_date = state["analysis"].basis.viewing_date
        execution.candidates.date_notice = (
            f"관람 요청일은 {state['analysis'].basis.viewing_date}이며, 대안 탐색을 위해 "
            f"{execution.candidates.queried_date} 과거 집계로 후보를 추정했습니다. "
            "관람일의 실제 상영 여부는 별도 확인이 필요합니다."
        )
    return {"execution": execution, "cache": cache, "trace": state["trace"] + ["execute"]}


def judge(state: AgentState) -> dict:
    evaluation = evaluate_constraints(state["execution"])
    attempts = state["attempts"] + [evaluation]
    candidates = evaluation.candidates
    status, route = "stopped", "respond"
    if any(candidate.status == "satisfied" for candidate in candidates):
        status, reason = "satisfied", "제약을 충족하는 후보를 찾았습니다."
    elif not candidates or evaluation.execution.status == "failed":
        reason = "후보 또는 실행 결과를 확보하지 못해 재계획을 중단했습니다."
    elif any(candidate.status == "unknown" for candidate in candidates):
        status, reason = "needs_review", "판단 보류 후보가 있어 조건과 미확인 정보를 확인해야 합니다."
    elif state["replan_count"] == state["max_replans"]:
        status, reason = "limit_reached", "재계획 상한에 도달했습니다. 시간 제약 조정을 검토해 주세요."
    else:
        tasks = [task for task in state["plan"].tasks if task.tool == "get_box_office"]
        yesterday = state["reference_date"] - timedelta(days=1)
        viewing_date = state["analysis"].basis.viewing_date
        if len(tasks) != 1:
            reason = "대안 후보를 조회할 작업을 특정하지 못했습니다."
        elif viewing_date is None or viewing_date <= yesterday:
            reason = "과거 관람 날짜를 유지하면서 조회할 대안 API가 없습니다."
        else:
            route, reason = "plan", "시간 제약을 충족하는 대안 후보를 탐색합니다."
            emit("replan_requested", source="rule", reason=reason,
                 replan_count=state["replan_count"], next_replan_count=state["replan_count"] + 1)
    planning = PlanningResult(
        status=status, replan_count=state["replan_count"], reason=reason, attempts=attempts,
    )
    return {"attempts": attempts, "route": route, "planning": planning, "trace": state["trace"] + ["judge"]}


def respond(state: AgentState) -> dict:
    result = state.get("result")
    if result is None:
        result = ok(generate_response(state["planning"]))
    return {"result": result, "trace": state["trace"] + ["respond"]}


def _instrument_node(name, node):
    def run(state):
        with event_stage(name):
            emit("stage_started", replan_count=state.get("replan_count", 0),
                 max_replans=state["max_replans"])
            start = perf_counter()
            try:
                update = node(state)
            except Exception as error:
                emit("stage_finished", status="failed", error_type=type(error).__name__,
                     elapsed_ms=round((perf_counter() - start) * 1000, 3))
                raise
            payload = {
                "status": "failed" if update.get("result", {}).get("ok") is False else "completed",
                "elapsed_ms": round((perf_counter() - start) * 1000, 3),
                "replan_count": update.get("replan_count", state.get("replan_count", 0)),
            }
            if "plan" in update:
                payload["plan"] = update["plan"].model_dump(mode="json")
            if "analysis" in update:
                payload["analysis"] = update["analysis"].model_dump(mode="json")
            if "planning" in update:
                payload["decision"] = {"status": update["planning"].status,
                                       "route": update["route"], "reason": update["planning"].reason}
            emit("stage_finished", **payload)
            return update

    return run


def build_graph():
    graph = StateGraph(AgentState)
    graph.add_node("analyze", _instrument_node("analyze", analyze))
    graph.add_node("plan", _instrument_node("plan", plan))
    graph.add_node("execute", _instrument_node("execute", execute))
    graph.add_node("judge", _instrument_node("judge", judge))
    graph.add_node("respond", _instrument_node("respond", respond))
    graph.add_edge(START, "analyze")
    graph.add_conditional_edges("analyze", lambda state: "respond" if "result" in state else "plan", {"respond": "respond", "plan": "plan"})
    graph.add_edge("plan", "execute")
    graph.add_edge("execute", "judge")
    graph.add_conditional_edges("judge", lambda state: state["route"], {"plan": "plan", "respond": "respond"})
    graph.add_edge("respond", END)
    return graph.compile()


def run_agent(
    message: str = "", *, previous_context: dict | None = None,
    initial_plan: ExecutionPlan | dict | None = None, max_replans: int = 3,
    reference_date: date | None = None,
    session_id: str | None = None, event_bus: EventBus | None = None,
) -> AgentState:
    if isinstance(max_replans, bool) or not isinstance(max_replans, int) or not 0 <= max_replans <= 10:
        raise ValueError("재계획 상한은 0~10 사이의 정수여야 합니다.")
    state: AgentState = {
        "message": message, "previous_context": previous_context,
        "reference_date": reference_date or datetime.now(KOREA_TIME).date(),
        "max_replans": max_replans, "replan_count": 0, "attempts": [], "cache": {},
    }
    if initial_plan is not None:
        state["initial_plan"] = ExecutionPlan.model_validate(initial_plan)
    with event_scope(session_id, event_bus) as publisher:
        state.update(session_id=publisher.session_id, run_id=publisher.run_id)
        return build_graph().invoke(state, config={"recursion_limit": 5 * (max_replans + 1) + 5})


if __name__ == "__main__":
    print(build_graph().get_graph().draw_mermaid())
