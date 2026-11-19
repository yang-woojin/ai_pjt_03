"""F3009 후보 대안 탐색과 재계획 상한."""

from typing import Literal

from pydantic import BaseModel, Field

from evaluator import ConstraintEvaluation
from planner import ExecutionPlan


class PlanningResult(BaseModel):
    status: Literal["satisfied", "limit_reached", "needs_review", "stopped"]
    replan_count: int
    reason: str
    attempts: list[ConstraintEvaluation] = Field(default_factory=list)


def run_with_replanning(plan: ExecutionPlan | dict, *, max_replans: int = 3) -> PlanningResult:
    from workflow import run_agent

    return run_agent(initial_plan=plan, max_replans=max_replans)["planning"]
