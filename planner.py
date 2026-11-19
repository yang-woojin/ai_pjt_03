"""F3006 요청 분석 결과를 실행 가능한 Tool 작업 목록으로 변환한다."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent import RequestAnalysis


class PlanModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResultReference(PlanModel):
    step_id: str
    path: str


class Task(PlanModel):
    step_id: str
    tool: Literal["get_box_office", "get_movie_details", "search_theaters"]
    arguments: dict[str, str | None] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    movie_codes_from: ResultReference | None = None
    reason: str


class ExecutionPlan(PlanModel):
    status: Literal["ready", "needs_clarification", "no_tools"]
    analysis: RequestAnalysis
    tasks: list[Task]
    clarification_questions: list[str]


def build_plan(analysis: RequestAnalysis | dict) -> ExecutionPlan:
    """작업은 tasks 순서대로 수행하며, 상세 조회는 참조된 후보별로 수행한다."""
    analysis = RequestAnalysis.model_validate(analysis)
    if analysis.intent == "other":
        return ExecutionPlan(status="no_tools", analysis=analysis, tasks=[], clarification_questions=[])

    questions = list(analysis.clarification_questions)
    if analysis.intent == "plan":
        if analysis.basis.viewing_date is None:
            questions.append("관람 날짜를 알려 주세요.")
        if analysis.basis.preferred_time is None and analysis.constraints.earliest_start is None:
            questions.append("관람을 시작할 수 있는 시각을 알려 주세요.")
    if questions:
        return ExecutionPlan(
            status="needs_clarification", analysis=analysis, tasks=[],
            clarification_questions=list(dict.fromkeys(questions)),
        )

    tasks = []
    # 사실 조회는 상세 질문의 종류가 현재 분석 스키마에 없으므로 추가 확인한다.
    if analysis.intent == "fact":
        return ExecutionPlan(
            status="needs_clarification", analysis=analysis, tasks=[],
            clarification_questions=["영화 후보, 영화 상세정보, 지역 영화관 중 어떤 정보를 조회할까요?"],
        )

    if analysis.preferences.movie_title:
        return ExecutionPlan(
            status="needs_clarification", analysis=analysis, tasks=[],
            clarification_questions=[
                "지정 영화의 상세 조회에는 KOBIS 영화 코드가 필요합니다. 박스오피스 후보에서 영화를 선택할까요?"
            ],
        )

    tasks.extend([
        Task(
            step_id="candidates", tool="get_box_office",
            arguments={"target_date": analysis.basis.viewing_date.isoformat()},
            reason="관람 날짜를 기준으로 영화 후보와 상세 조회용 영화 코드를 확보한다.",
        ),
        Task(
            step_id="details", tool="get_movie_details", depends_on=["candidates"],
            movie_codes_from=ResultReference(step_id="candidates", path="data.movies[*].movie_code"),
            reason="후보별 러닝타임·장르·등급을 확보하여 제약 판단에 전달한다.",
        ),
    ])
    region = analysis.preferences.region
    if region and region.strip():
        tasks.append(Task(
            step_id="theaters", tool="search_theaters", arguments={"region": region.strip()},
            reason="사용자가 지정한 지역의 영화관 위치를 안내한다.",
        ))
    return ExecutionPlan(status="ready", analysis=analysis, tasks=tasks, clarification_questions=[])
