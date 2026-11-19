"""명세서 4.2 검증. --live는 설정된 LLM에 실제 요청을 보낸다."""

import argparse
import json
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from agent import RequestAnalysis, _apply_explicit_time_constraints, analyze_request
from evaluator import evaluate_constraints
from executor import execute_plan
from memory import MemoryConflictError, MemoryStore
from planner import build_plan
from replanner import PlanningResult
from responder import generate_response
from tools import KOREA_TIME, fail
from workflow import build_graph, run_agent


def verify(live=False):
    checks = []
    observations = {}

    def check(name, action):
        try:
            evidence = action()
            checks.append({"name": name, "status": "PASS", "evidence": evidence})
        except Exception as error:
            # 네트워크 예외 원문이나 인증 정보는 보고서에 포함하지 않는다.
            checks.append({"name": name, "status": "FAIL", "error_type": type(error).__name__})
        print(checks[-1]["status"], name, flush=True)

    tomorrow = (datetime.now(KOREA_TIME).date() + timedelta(days=1)).isoformat()
    analysis = {
        "intent": "plan", "basis": {"viewing_date": tomorrow, "preferred_time": "15:00"},
        "preferences": {"region": "강남", "genres": [], "movie_title": None, "budget_krw": None},
        "constraints": {"earliest_start": "15:00", "finish_by": "19:00", "max_budget_krw": None, "other_conditions": []},
        "clarification_questions": [], "reason": "검증 요청",
    }

    def graph_structure():
        graph = build_graph().get_graph()
        assert {"analyze", "plan", "execute", "judge", "respond"} <= set(graph.nodes)
        edges = {(edge.source, edge.target) for edge in graph.edges}
        assert {("analyze", "plan"), ("plan", "execute"), ("execute", "judge"), ("judge", "respond"), ("judge", "plan")} <= edges
        mermaid = graph.draw_mermaid()
        (Path(__file__).parent / "docs" / "agent-graph.mmd").write_text(mermaid, encoding="utf-8")
        return mermaid

    check("LangGraph 그래프", graph_structure)

    def explicit_times():
        extracted = RequestAnalysis.model_validate(analysis)
        extracted.basis.preferred_time = "15:15"
        extracted.constraints.earliest_start = "15:15"
        extracted.constraints.finish_by = None
        extracted.constraints.other_conditions = ["오후 3시 1분까지 끝내야 함", "휠체어 좌석 필요"]
        _apply_explicit_time_constraints("오후 3시 이후 시작해서 오후 3시 1분까지 끝내야 해", extracted)
        assert extracted.basis.preferred_time == "15:00" and extracted.constraints.finish_by == "15:01"
        assert extracted.constraints.other_conditions == ["휠체어 좌석 필요"]
        return extracted.model_dump(mode="json")

    check("명시 시각 원문 유지·중복 제약 정리", explicit_times)

    box, detail, theater = Mock(), Mock(), Mock()
    queried_dates = []

    def box_response(**kwargs):
        day = min(date.fromisoformat(kwargs["target_date"]), datetime.now(KOREA_TIME).date() - timedelta(days=1))
        queried_dates.append(str(day))
        return {"ok": True, "data": {"requested_date": kwargs["target_date"], "queried_date": str(day),
            "movies": [{"movie_code": "1", "title": "짧은 영화"}, {"movie_code": "2", "title": "긴 영화"}]}}

    box.run.side_effect = box_response
    theater.run.return_value = {"ok": True, "data": {"theaters": [{"name": "검증 영화관", "address": "검증 주소", "url": "https://place.map.kakao.com/1"}]}}

    def details(**kwargs):
        code = kwargs["movie_code"]
        return {"ok": True, "data": {"movie_code": code, "title": "짧은 영화" if code == "1" else "긴 영화",
            "runtime_minutes": 98 if code == "1" else 241, "genres": [], "age_rating": None}}

    detail.run.side_effect = details
    with patch.dict("executor.TOOLS", get_box_office=box, get_movie_details=detail, search_theaters=theater):
        def calculation():
            state = run_agent(initial_plan=build_plan(analysis))
            assert state["trace"] == ["analyze", "plan", "execute", "judge", "respond"]
            execution = state["execution"]
            assert [call.arguments["movie_code"] for call in execution.calls if call.tool == "get_movie_details"] == ["1", "2"]
            evaluation = evaluate_constraints(execution)
            short, long = evaluation.candidates
            assert short.calculated_finish.strftime("%H:%M") == "16:38"
            assert short.latest_start.strftime("%H:%M") == "17:22"
            assert short.status == "satisfied" and long.status == "unsatisfied"
            final = generate_response(PlanningResult(status="satisfied", replan_count=0, reason="검증", attempts=[evaluation]))
            assert final.recommendations and final.theaters and final.notices and final.evidence
            assert final.excluded[0]["reasons"]
            for item in final.recommendations + final.excluded:
                assert item["evidence_ids"] and set(item["evidence_ids"]) <= {e["id"] for e in final.evidence}
            return final.model_dump(mode="json")

        check("결과 전달·시간 계산·역산·응답 근거·제외 사유", calculation)

        def partial_failure():
            def broken(**kwargs):
                return fail("NO_RUNTIME", "러닝타임 없음") if kwargs["movie_code"] == "1" else details(**kwargs)
            detail.run.side_effect = broken
            state = run_agent(initial_plan=build_plan(analysis))
            execution = state["execution"]
            assert execution.status == "partial" and len(execution.movie_details) == 1 and execution.theaters
            evaluation = evaluate_constraints(execution)
            assert evaluation.candidates[0].status == "unknown"
            detail.run.side_effect = details
            return {"status": execution.status, "calls": [c.tool for c in execution.calls], "failed_candidate": evaluation.candidates[0].model_dump(mode="json")}

        check("Tool 일부 실패 후 나머지 진행", partial_failure)

        def replan_limit():
            restrictive = json.loads(json.dumps(analysis))
            restrictive["constraints"]["finish_by"] = "15:30"
            detail.reset_mock()
            theater.reset_mock()
            queried_dates.clear()
            state = run_agent(initial_plan=build_plan(restrictive), max_replans=2)
            result = state["planning"]
            assert result.status == "limit_reached" and result.replan_count == 2 and len(result.attempts) == 3
            assert len(set(queried_dates)) == 3
            assert detail.run.call_count == 2 and theater.run.call_count == 1
            assert state["trace"].count("plan") == 3 and state["trace"].count("judge") == 3
            assert all(attempt.execution.plan.analysis.constraints.finish_by == "15:30" for attempt in result.attempts)
            final = generate_response(result)
            assert "상한" in final.message
            return {"status": result.status, "reason": final.message, "query_dates": queried_dates.copy(),
                "detail_api_calls": detail.run.call_count, "theater_api_calls": theater.run.call_count,
                "attempts": len(result.attempts), "trace": state["trace"]}

        check("재계획·캐시 재사용·상한 종료", replan_limit)

        def no_tools():
            other = json.loads(json.dumps(analysis))
            other["intent"] = "other"
            plan = build_plan(other)
            execution = execute_plan(plan)
            assert plan.status == "no_tools" and not plan.tasks and not execution.calls
            return {"normal_tasks": [t.tool for t in build_plan(analysis).tasks], "other_tasks": []}

        check("Tool 필요·불필요 계획 구분", no_tools)

    def persistence():
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sessions.sqlite3"
            store = MemoryStore(path)
            context = {"request": "원래 요청", "analysis": analysis, "response_summary": {"status": "ready"}}
            store.save("A", 0, context)
            assert MemoryStore(path).load("A") == (1, context)
            assert store.load("B") == (0, None)
            try:
                store.save("A", 0, context)
            except MemoryConflictError:
                pass
            else:
                raise AssertionError("동시 갱신 충돌 누락")
        return "재시작 후 지속성, 세션 분리, 오래된 요청의 덮어쓰기 방지 확인"

    check("Memory 저장·분리", persistence)

    if live:
        def live_analysis():
            initial_message = "2026년 11월 21일 오후 3시 이후 강남에서 오후 7시 전에 끝나는 영화 추천"
            state = run_agent(initial_message, reference_date=date(2026, 11, 19))
            result = state["result"]
            observations["initial_graph"] = {
                "trace": state["trace"], "result": result,
                "analysis": state["analysis"].model_dump(mode="json") if "analysis" in state else None,
            }
            assert result["ok"], "LLM 분석 실패"
            extracted = state["analysis"].model_dump(mode="json")
            assert extracted["basis"] == {"viewing_date": "2026-11-21", "preferred_time": "15:00"}
            assert extracted["preferences"]["region"] == "강남"
            assert extracted["preferences"]["budget_krw"] is None and extracted["preferences"]["genres"] == []
            assert extracted["constraints"]["finish_by"] == "19:00"
            assert extracted["constraints"]["other_conditions"] == []
            assert state["planning"].status == "satisfied" and result["data"]["recommendations"]
            assert result["data"]["theaters"] and result["data"]["evidence"]
            with tempfile.TemporaryDirectory() as directory:
                store = MemoryStore(Path(directory) / "sessions.sqlite3")
                from memory import summarize_result
                store.save("live", 0, {"request": initial_message, "analysis": extracted, "response_summary": summarize_result(result)})
                _, context = MemoryStore(Path(directory) / "sessions.sqlite3").load("live")
                followup_state = run_agent("같은 조건에서 지역만 홍대로 바꿔줘", previous_context=context)
                observations["followup_graph"] = {
                    "trace": followup_state["trace"], "result": followup_state["result"],
                    "analysis": followup_state["analysis"].model_dump(mode="json") if "analysis" in followup_state else None,
                }
            assert followup_state["result"]["ok"]
            followup = followup_state["analysis"].model_dump(mode="json")
            assert followup["basis"] == extracted["basis"]
            assert followup["constraints"] == extracted["constraints"]
            assert "홍대" in followup["preferences"]["region"]
            assert followup_state["result"]["data"]["recommendations"]
            return {"initial": extracted, "followup": followup, "trace": state["trace"], "response": result["data"]}

        check("실제 LLM 조건 추출·후속 조건 변경", live_analysis)

        def missing_conditions():
            result = analyze_request("영화 추천해줘")
            assert result["ok"]
            a = result["data"]
            assert a["basis"]["viewing_date"] is None and a["basis"]["preferred_time"] is None
            assert a["preferences"]["region"] is None and a["preferences"]["budget_krw"] is None
            assert build_plan(a).status == "needs_clarification"
            return a

        check("실제 LLM 누락 조건 임의 보충 방지", missing_conditions)

        def greeting():
            result = analyze_request("안녕! 이 서비스 어떻게 써?")
            assert result["ok"]
            plan = build_plan(result["data"])
            assert plan.status == "no_tools" and not plan.tasks
            return plan.model_dump(mode="json")

        check("실제 LLM 인사·사용법", greeting)

        def live_replan():
            target = (datetime.now(KOREA_TIME).date() + timedelta(days=1)).isoformat()
            state = run_agent(f"{target} 오후 3시 이후 강남에서 영화를 보고 오후 3시 1분까지 끝내야 해", max_replans=1)
            observations["replan_graph"] = {
                "trace": state["trace"], "result": state["result"],
                "analysis": state["analysis"].model_dump(mode="json") if "analysis" in state else None,
            }
            assert state["result"]["ok"]
            assert state["planning"].status == "limit_reached" and state["replan_count"] == 1
            assert state["trace"].count("plan") == 2
            assert any(call.reused for call in state["attempts"][-1].execution.calls)
            from collections import Counter
            calls = [call for attempt in state["attempts"] for call in attempt.execution.calls]
            actual = Counter((call.tool, json.dumps(call.arguments, sort_keys=True)) for call in calls if not call.reused)
            assert all(count == 1 for count in actual.values())
            assert state["result"]["data"]["excluded"]
            return {"trace": state["trace"], "status": state["planning"].status, "actual_calls": len(actual),
                "reused_calls": sum(call.reused for call in calls), "response": state["result"]["data"]}

        check("실제 API 재계획·상한·재사용", live_replan)

    else:
        for name in ("실제 LLM 조건 추출·후속 조건 변경", "실제 LLM 누락 조건 임의 보충 방지", "실제 LLM 인사·사용법", "실제 API 재계획·상한·재사용"):
            checks.append({"name": name, "status": "NOT_RUN", "evidence": "이번 검증에서 외부 API 호출을 실행하지 않음"})

    checks.append({"name": "위험 도메인 안내", "status": "N/A", "evidence": "영화 도메인으로 건강·금융 전문가 안내 적용 대상에 해당하지 않음"})
    return {"checked_at": datetime.now(KOREA_TIME).isoformat(), "live_llm": live, "checks": checks, "observations": observations}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    report = verify(args.live)
    output = Path(__file__).parent / "docs" / "verification-f3005-f3011.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("보고서 저장 완료", flush=True)
    raise SystemExit(1 if any(check["status"] == "FAIL" for check in report["checks"]) else 0)
