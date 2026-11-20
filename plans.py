"""F3015~F3016 관람 계획 저장·조회·수정·삭제."""

import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timezone
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from tools import NonBlankString


class MoviePlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    movie_code: NonBlankString
    title: NonBlankString
    viewing_date: date
    start_time: time
    end_time: time
    end_date: date | None = None
    theater_name: NonBlankString | None = None

    @field_validator("start_time", "end_time")
    @classmethod
    def local_minute_time(cls, value):
        if value.tzinfo is not None or value.second or value.microsecond:
            raise ValueError("시각은 한국 현지 시각 HH:MM으로 입력해 주세요.")
        return value

    @model_validator(mode="after")
    def valid_interval(self):
        if self.end_date is None:
            self.end_date = self.viewing_date
        if self.ends_at <= self.starts_at:
            raise ValueError("종료 일시는 시작 일시보다 뒤여야 합니다.")
        return self

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.viewing_date, self.start_time)

    @property
    def ends_at(self) -> datetime:
        return datetime.combine(self.end_date or self.viewing_date, self.end_time)


class SavedMoviePlan(MoviePlanInput):
    plan_id: UUID
    created_at: datetime


class PlanCreated(BaseModel):
    plan: SavedMoviePlan
    overlapping_plans: list[SavedMoviePlan]
    message: str


class PlanList(BaseModel):
    items: list[SavedMoviePlan]
    total: int
    limit: int
    offset: int


class MoviePlanStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else Path(__file__).with_name("plans.sqlite3")

    @staticmethod
    def _has_plans(connection):
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='movie_plans'"
        ).fetchone() is not None

    @staticmethod
    def _find_overlaps(connection, plan: SavedMoviePlan) -> list[SavedMoviePlan]:
        rows = connection.execute(
            "SELECT plan_json FROM movie_plans WHERE starts_at < ? AND ends_at > ? "
            "AND plan_id != ? ORDER BY starts_at, plan_id",
            (plan.ends_at.isoformat(timespec="seconds"), plan.starts_at.isoformat(timespec="seconds"), str(plan.plan_id)),
        ).fetchall()
        return [SavedMoviePlan.model_validate_json(row[0]) for row in rows]

    def create(self, values: MoviePlanInput | dict) -> PlanCreated:
        values = MoviePlanInput.model_validate(values)
        plan = SavedMoviePlan(**values.model_dump(include=set(MoviePlanInput.model_fields)),
                              plan_id=uuid4(), created_at=datetime.now(timezone.utc))
        start = plan.starts_at.isoformat(timespec="seconds")
        end = plan.ends_at.isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS movie_plans (
                    plan_id TEXT PRIMARY KEY,
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL CHECK (ends_at > starts_at),
                    created_at TEXT NOT NULL,
                    plan_json TEXT NOT NULL
                )
            """)
            connection.execute("CREATE INDEX IF NOT EXISTS movie_plans_interval ON movie_plans (starts_at, ends_at)")
            overlaps = self._find_overlaps(connection, plan)
            connection.execute("INSERT INTO movie_plans VALUES (?, ?, ?, ?, ?)",
                               (str(plan.plan_id), start, end, plan.created_at.isoformat(), plan.model_dump_json()))
        message = f"계획을 저장했습니다. 시간이 겹치는 계획 {len(overlaps)}건이 있습니다." if overlaps else "계획을 저장했습니다."
        return PlanCreated(plan=plan, overlapping_plans=overlaps, message=message)

    def list_plans(self, *, limit: int = 50, offset: int = 0) -> PlanList:
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("목록 조회 범위를 확인해 주세요.")
        empty = PlanList(items=[], total=0, limit=limit, offset=offset)
        if not self.path.exists():
            return empty
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection:
            connection.execute("BEGIN")
            if not self._has_plans(connection):
                return empty
            total = connection.execute("SELECT COUNT(*) FROM movie_plans").fetchone()[0]
            rows = connection.execute(
                "SELECT plan_json FROM movie_plans ORDER BY starts_at, plan_id LIMIT ? OFFSET ?", (limit, offset)
            ).fetchall()
        return PlanList(items=[SavedMoviePlan.model_validate_json(row[0]) for row in rows],
                        total=total, limit=limit, offset=offset)

    def get(self, plan_id: str | UUID) -> SavedMoviePlan | None:
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection:
            if not self._has_plans(connection):
                return None
            row = connection.execute("SELECT plan_json FROM movie_plans WHERE plan_id = ?", (str(plan_id),)).fetchone()
        return SavedMoviePlan.model_validate_json(row[0]) if row else None

    def update(self, plan_id: str | UUID, values: MoviePlanInput | dict) -> PlanCreated | None:
        values = MoviePlanInput.model_validate(values)
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if not self._has_plans(connection):
                return None
            row = connection.execute("SELECT plan_json FROM movie_plans WHERE plan_id = ?", (str(plan_id),)).fetchone()
            if row is None:
                return None
            original = SavedMoviePlan.model_validate_json(row[0])
            plan = SavedMoviePlan(**values.model_dump(include=set(MoviePlanInput.model_fields)),
                                  plan_id=original.plan_id, created_at=original.created_at)
            overlaps = self._find_overlaps(connection, plan)
            connection.execute(
                "UPDATE movie_plans SET starts_at = ?, ends_at = ?, plan_json = ? WHERE plan_id = ?",
                (plan.starts_at.isoformat(timespec="seconds"), plan.ends_at.isoformat(timespec="seconds"),
                 plan.model_dump_json(), str(plan.plan_id)),
            )
        message = f"계획을 수정했습니다. 시간이 겹치는 계획 {len(overlaps)}건이 있습니다." if overlaps else "계획을 수정했습니다."
        return PlanCreated(plan=plan, overlapping_plans=overlaps, message=message)

    def delete(self, plan_id: str | UUID) -> bool:
        if not self.path.exists():
            return False
        with closing(sqlite3.connect(self.path, timeout=0.2)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if not self._has_plans(connection):
                return False
            deleted = connection.execute("DELETE FROM movie_plans WHERE plan_id = ?", (str(plan_id),)).rowcount
        return deleted > 0
