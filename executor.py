"""F3007 계획에 따른 Tool 호출과 실행 결과 통합."""

import json
from time import perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from planner import ExecutionPlan
from tools import TOOLS, BoxOfficeData, MovieDetailsData, Theater, fail
from events import emit


class CallRecord(BaseModel):
    step_id: str
    tool: str
    arguments: dict
    response: dict
    elapsed_ms: float
    reused: bool = False


class SkippedTask(BaseModel):
    step_id: str
    code: str
    reason: str


class ExecutionResult(BaseModel):
    status: Literal["completed", "partial", "failed", "needs_clarification", "no_tools"]
    plan: ExecutionPlan
    calls: list[CallRecord] = Field(default_factory=list)
    skipped_tasks: list[SkippedTask] = Field(default_factory=list)
    results_by_tool: dict[str, list[CallRecord]] = Field(default_factory=dict)
    candidates: BoxOfficeData | None = None
    movie_details: list[MovieDetailsData] = Field(default_factory=list)
    theaters: list[Theater] = Field(default_factory=list)


def execute_plan(plan: ExecutionPlan | dict, *, cache: dict | None = None) -> ExecutionResult:
    plan = ExecutionPlan.model_validate(plan)
    cache = cache if cache is not None else {}
    result = ExecutionResult(status="completed", plan=plan)
    if plan.status != "ready":
        result.status = plan.status
        return result

    seen = set()
    for task in plan.tasks:
        if task.step_id in seen or not set(task.depends_on) <= seen:
            raise ValueError("작업 식별자는 고유해야 하며 선행 작업은 앞에 배치해야 합니다.")
        reference = task.movie_codes_from
        if reference and (
            task.tool != "get_movie_details"
            or reference.step_id not in task.depends_on
            or reference.path != "data.movies[*].movie_code"
            or next(t for t in plan.tasks if t.step_id == reference.step_id).tool != "get_box_office"
        ):
            raise ValueError("영화 코드 참조가 계획의 후보 조회 결과와 일치하지 않습니다.")
        seen.add(task.step_id)

    step_success = {}
    step_responses = {}
    for task in plan.tasks:
        if any(not step_success[dependency] for dependency in task.depends_on):
            result.skipped_tasks.append(SkippedTask(
                step_id=task.step_id, code="DEPENDENCY_FAILED",
                reason="선행 작업이 실패하여 입력을 확보하지 못했습니다.",
            ))
            step_success[task.step_id] = False
            emit("task_skipped", step_id=task.step_id, tool=task.tool,
                 code="DEPENDENCY_FAILED", reason="선행 작업이 실패하여 입력을 확보하지 못했습니다.")
            continue

        arguments_list = [task.arguments]
        if task.movie_codes_from:
            source = step_responses[task.movie_codes_from.step_id][0]
            arguments_list = [
                {**task.arguments, "movie_code": movie["movie_code"]}
                for movie in source["data"]["movies"]
            ]

        responses = []
        for arguments in arguments_list:
            start = perf_counter()
            call_id = str(uuid4())
            cache_key = (task.tool, json.dumps(arguments, sort_keys=True, ensure_ascii=False))
            reused = cache_key in cache
            if reused:
                response = cache[cache_key]
            else:
                emit("tool_requested", call_id=call_id, step_id=task.step_id,
                     tool=task.tool, arguments=arguments)
                start = perf_counter()
                try:
                    response = TOOLS[task.tool].run(**arguments)
                except Exception:
                    response = fail("UPSTREAM_ERROR", "Tool 실행 중 오류가 발생했습니다.")
                cache[cache_key] = response
            record = CallRecord(
                step_id=task.step_id, tool=task.tool, arguments=arguments,
                response=response, elapsed_ms=round((perf_counter() - start) * 1000, 3),
                reused=reused,
            )
            emit("tool_reused" if reused else "tool_responded", call_id=call_id,
                 step_id=task.step_id, tool=task.tool, arguments=arguments,
                 response=response, elapsed_ms=record.elapsed_ms, reused=reused)
            result.calls.append(record)
            result.results_by_tool.setdefault(task.tool, []).append(record)
            responses.append(response)
            if response["ok"]:
                if task.tool == "get_box_office":
                    result.candidates = BoxOfficeData.model_validate(response["data"])
                elif task.tool == "get_movie_details":
                    result.movie_details.append(MovieDetailsData.model_validate(response["data"]))
                elif task.tool == "search_theaters":
                    result.theaters.extend(Theater.model_validate(item) for item in response["data"]["theaters"])

        step_responses[task.step_id] = responses
        step_success[task.step_id] = any(response["ok"] for response in responses)

    if result.skipped_tasks or any(not call.response["ok"] for call in result.calls):
        result.status = "partial" if any(call.response["ok"] for call in result.calls) else "failed"
    return result
