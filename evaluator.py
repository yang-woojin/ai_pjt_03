"""F3008 외부 API로 확보한 속성에 기반한 제약 판단."""

from datetime import datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from executor import ExecutionResult


class CandidateAssessment(BaseModel):
    movie_code: str
    title: str
    status: Literal["satisfied", "unsatisfied", "unknown"]
    runtime_minutes: int | None = None
    calculated_start: datetime | None = None
    calculated_finish: datetime | None = None
    latest_start: datetime | None = None
    time_fits: bool | None = None
    reasons: list[str] = Field(default_factory=list)
    unresolved_constraints: list[str] = Field(default_factory=list)


class ConstraintEvaluation(BaseModel):
    execution: ExecutionResult
    candidates: list[CandidateAssessment]
    calculation_basis: str = (
        "필요 시간은 KOBIS 러닝타임만 사용한다. 광고·이동 시간은 포함하지 않는다. "
        "종료 상한과 같은 시각에 끝나는 경우 충족으로 계산한다. "
        "계산 시각은 사용자 입력에 따른 기준이며 실제 상영 일정은 별도 확인이 필요하다."
    )


def evaluate_constraints(execution: ExecutionResult | dict) -> ConstraintEvaluation:
    execution = ExecutionResult.model_validate(execution)
    analysis = execution.plan.analysis
    details = {movie.movie_code: movie for movie in execution.movie_details}
    failures = {
        call.arguments.get("movie_code"): call.response["error"]["code"]
        for call in execution.calls
        if call.tool == "get_movie_details" and not call.response["ok"]
    }
    assessments = []
    for candidate in execution.candidates.movies if execution.candidates else []:
        assessment = CandidateAssessment(
            movie_code=candidate.movie_code, title=candidate.title, status="unknown",
        )
        movie = details.get(candidate.movie_code)
        if movie is None:
            assessment.reasons.append(
                f"영화 상세정보를 확인하지 못했습니다 ({failures.get(candidate.movie_code, 'NOT_QUERIED')})."
            )
            assessments.append(assessment)
            continue

        assessment.runtime_minutes = movie.runtime_minutes
        assessment.unresolved_constraints.extend(analysis.constraints.other_conditions)
        if analysis.constraints.max_budget_krw is not None:
            assessment.unresolved_constraints.append("관람 요금 정보가 없어 예산 상한을 확인할 수 없습니다.")
        viewing_date = analysis.basis.viewing_date
        starts = [value for value in (
            analysis.basis.preferred_time, analysis.constraints.earliest_start,
        ) if value is not None]
        if viewing_date is not None:
            if starts:
                assessment.calculated_start = datetime.combine(viewing_date, time.fromisoformat(max(starts)))
                assessment.calculated_finish = assessment.calculated_start + timedelta(minutes=movie.runtime_minutes)
            if analysis.constraints.finish_by is not None:
                deadline = datetime.combine(viewing_date, time.fromisoformat(analysis.constraints.finish_by))
                assessment.latest_start = deadline - timedelta(minutes=movie.runtime_minutes)
                if assessment.calculated_finish is not None:
                    assessment.time_fits = assessment.calculated_finish <= deadline

        if assessment.time_fits is False:
            assessment.status = "unsatisfied"
            assessment.reasons.append("시작 기준 시각에 러닝타임을 더하면 종료 상한을 초과합니다.")
        elif assessment.time_fits is True and not assessment.unresolved_constraints:
            assessment.status = "satisfied"
            assessment.reasons.append("입력한 시작 기준과 종료 상한 사이에 러닝타임이 들어갑니다.")
        else:
            assessment.reasons.append("종료 제약 판단에 필요한 조건이 없거나 확인하지 못한 제약이 있습니다.")
        assessments.append(assessment)
    return ConstraintEvaluation(execution=execution, candidates=assessments)
