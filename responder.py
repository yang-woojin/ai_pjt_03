"""F3011 Tool 근거와 제약 판단을 사용자 응답으로 정리한다."""

from pydantic import BaseModel, Field

from replanner import PlanningResult


class FinalResponse(BaseModel):
    status: str
    message: str
    recommendations: list[dict] = Field(default_factory=list)
    excluded: list[dict] = Field(default_factory=list)
    pending: list[dict] = Field(default_factory=list)
    theaters: list[dict] = Field(default_factory=list)
    evidence: list[dict] = Field(default_factory=list)
    clarification_questions: list[str] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)
    replan_count: int


def generate_response(planning: PlanningResult | dict) -> FinalResponse:
    planning = PlanningResult.model_validate(planning)
    response = FinalResponse(
        status=planning.status, message=planning.reason, replan_count=planning.replan_count,
    )
    if not planning.attempts:
        return response

    final = planning.attempts[-1]
    plan = final.execution.plan
    response.clarification_questions = plan.clarification_questions
    if plan.status == "no_tools":
        response.message = "관람 날짜·시작 가능한 시각·지역·종료 제한을 알려주시면 영화 관람 계획을 만들 수 있습니다."
        return response
    if response.clarification_questions:
        response.message = "계획에 필요한 조건을 확인해 주세요."
        return response

    latest = {}
    for attempt_index, attempt in enumerate(planning.attempts):
        execution = attempt.execution
        for candidate in attempt.candidates:
            latest[candidate.movie_code] = (attempt_index, candidate, attempt)
        if execution.theaters:
            response.theaters = [theater.model_dump(mode="json") for theater in execution.theaters]
        if execution.candidates and execution.candidates.date_notice:
            response.notices.append(execution.candidates.date_notice)
        for call_index, call in enumerate(execution.calls):
            response.evidence.append({
                "id": f"attempt-{attempt_index}-call-{call_index}",
                "tool": call.tool,
                "arguments": call.arguments,
                "result": call.response,
                "reused": call.reused,
            })

    for attempt_index, candidate, attempt in latest.values():
        item = candidate.model_dump(mode="json")
        item["evidence_ids"] = [
            f"attempt-{attempt_index}-call-{index}"
            for index, call in enumerate(attempt.execution.calls)
            if call.tool == "get_box_office"
            or (call.tool == "get_movie_details" and call.arguments.get("movie_code") == candidate.movie_code)
        ]
        details = next((movie for movie in attempt.execution.movie_details if movie.movie_code == candidate.movie_code), None)
        if details:
            item.update(genres=details.genres, age_rating=details.age_rating)
        if candidate.status == "satisfied":
            response.recommendations.append(item)
        elif candidate.status == "unsatisfied":
            response.excluded.append(item)
        else:
            response.pending.append(item)

    response.notices.extend([
        final.calculation_basis,
        "영화 후보·상세정보 출처는 영화진흥위원회 KOBIS 통합전산망 오픈 API이며, 영화관 위치 출처는 카카오 로컬 API입니다.",
        "영화관 정보는 위치 안내입니다. 추천 영화의 해당 영화관 상영 여부와 실제 시간표를 확인해 주세요.",
    ])
    if plan.analysis.preferences.genres:
        response.notices.append("장르 선호는 표시된 장르와 비교해 주세요. 현재 추천의 충족 판단은 명시된 제약을 기준으로 합니다.")
    if plan.analysis.preferences.budget_krw is not None:
        response.notices.append("희망 예산은 기억하고 있으나 관람 요금은 조회되지 않았습니다.")
    if any(not evidence["result"]["ok"] for evidence in response.evidence):
        response.notices.append("일부 Tool 조회가 실패했습니다. evidence의 실패 코드와 후보별 판단 보류 사유를 확인해 주세요.")
    response.notices = list(dict.fromkeys(response.notices))
    if response.recommendations:
        response.message = f"입력한 제약을 충족하는 영화 후보 {len(response.recommendations)}편을 찾았습니다."
    elif response.pending:
        response.message = "현재 정보로 추천을 확정할 수 없습니다. 후보별 판단 보류 사유를 확인해 주세요."
    return response
