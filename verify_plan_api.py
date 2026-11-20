"""F3015 관람 계획 저장·조회·시간 겹침 검증."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from app import create_app
from logging_agent import ExecutionLogStore
from plans import MoviePlanStore


class PlanApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.store = MoviePlanStore(root / "plans.sqlite3")
        self.client = TestClient(create_app(ExecutionLogStore(root / "logs.sqlite3"), plan_store=self.store))
        self.addCleanup(self.client.close)
        self.payload = {
            "movie_code": "20264957", "title": "검증 영화", "viewing_date": "2026-11-21",
            "start_time": "15:00", "end_time": "16:38", "theater_name": "선택한 영화관",
        }

    def test_save_list_detail_and_restart(self):
        self.assertEqual(self.client.get("/api/plans").json()["items"], [])
        saved = self.client.post("/api/plans", json=self.payload)
        self.assertEqual(saved.status_code, 201)
        data = saved.json()
        self.assertEqual(data["overlapping_plans"], [])
        plan = data["plan"]
        self.assertTrue(plan["created_at"].endswith("Z"))
        self.assertEqual(plan["end_date"], self.payload["viewing_date"])
        self.assertEqual(plan["start_time"], "15:00:00")
        self.assertEqual(plan["end_time"], "16:38:00")
        detail = self.client.get(f"/api/plans/{plan['plan_id']}")
        self.assertEqual(detail.json(), plan)
        listing = self.client.get("/api/plans").json()
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"], [plan])
        reopened = MoviePlanStore(self.store.path)
        self.assertEqual(reopened.get(plan["plan_id"]).model_dump(mode="json"), plan)

    def test_overlap_is_saved_and_boundary_is_allowed(self):
        first = self.client.post("/api/plans", json={**self.payload, "end_time": "17:00"}).json()["plan"]
        second = self.client.post("/api/plans", json={**self.payload, "start_time": "16:00", "end_time": "18:00"})
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.json()["overlapping_plans"], [first])
        self.assertIn("겹치는", second.json()["message"])
        adjacent = self.client.post("/api/plans", json={**self.payload, "start_time": "18:00", "end_time": "19:00"})
        self.assertEqual(adjacent.json()["overlapping_plans"], [])
        next_day = self.client.post("/api/plans", json={**self.payload, "viewing_date": "2026-11-22"})
        self.assertEqual(next_day.json()["overlapping_plans"], [])
        self.assertEqual(self.client.get("/api/plans").json()["total"], 4)

    def test_overnight_overlap(self):
        first = self.client.post("/api/plans", json={**self.payload, "start_time": "23:30", "end_date": "2026-11-22", "end_time": "01:08"})
        self.assertEqual(first.status_code, 201)
        second = self.client.post("/api/plans", json={**self.payload, "viewing_date": "2026-11-22", "start_time": "00:30", "end_time": "02:00"})
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.json()["overlapping_plans"], [first.json()["plan"]])

    def test_invalid_inputs_do_not_create_plans(self):
        invalid = [
            {**self.payload, "title": " "}, {**self.payload, "viewing_date": "2026-02-30"},
            {**self.payload, "end_time": "15:00"}, {**self.payload, "end_time": "14:00"},
            {**self.payload, "start_time": "15:00+09:00"}, {**self.payload, "start_time": "15:00:30"},
            {**self.payload, "end_date": "2026-11-20"}, {**self.payload, "unknown": 1},
            {name: value for name, value in self.payload.items() if name != "viewing_date"},
        ]
        for body in invalid:
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/api/plans", json=body).status_code, 422)
        self.assertEqual(self.client.get("/api/plans").json()["total"], 0)
        self.assertFalse(self.store.path.exists())

    def test_pagination_and_missing_detail(self):
        self.client.post("/api/plans", json=self.payload)
        self.client.post("/api/plans", json={**self.payload, "viewing_date": "2026-11-22"})
        page = self.client.get("/api/plans?limit=1&offset=1").json()
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["items"][0]["viewing_date"], "2026-11-22")
        self.assertEqual(self.client.get(f"/api/plans/{uuid4()}").status_code, 404)
        self.assertEqual(self.client.get("/api/plans?limit=0").status_code, 422)

    def test_locked_storage_has_no_partial_save(self):
        first = self.client.post("/api/plans", json=self.payload).json()["plan"]
        connection = sqlite3.connect(self.store.path)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            for method, path, options in [
                ("post", "/api/plans", {"json": self.payload}),
                ("get", "/api/plans", {}),
                ("get", f"/api/plans/{first['plan_id']}", {}),
            ]:
                result = getattr(self.client, method)(path, **options)
                self.assertEqual(result.status_code, 503)
                self.assertNotIn(str(self.store.path), result.text)
                self.assertNotIn("database is locked", result.text)
        finally:
            connection.rollback()
            connection.close()
        self.assertEqual(self.client.get("/api/plans").json()["total"], 1)

    def test_concurrent_saves_report_overlap(self):
        self.store.create({**self.payload, "viewing_date": "2026-11-20"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            saved = list(pool.map(self.store.create, [self.payload, self.payload]))
        self.assertEqual(sorted(len(item.overlapping_plans) for item in saved), [0, 1])
        self.assertNotEqual(saved[0].plan.plan_id, saved[1].plan.plan_id)
        self.assertEqual(self.store.list_plans().total, 3)

    def test_update_core_fields_preserves_identity_and_creation_time(self):
        original = self.client.post("/api/plans", json=self.payload).json()["plan"]
        changed = {**self.payload, "movie_code": "2", "title": "수정한 영화", "viewing_date": "2026-11-22",
                   "start_time": "17:00", "end_time": "18:30", "theater_name": None}
        result = self.client.put(f"/api/plans/{original['plan_id']}", json=changed)
        self.assertEqual(result.status_code, 200)
        updated = result.json()["plan"]
        self.assertEqual(updated["plan_id"], original["plan_id"])
        self.assertEqual(updated["created_at"], original["created_at"])
        self.assertEqual(updated["title"], changed["title"])
        self.assertEqual(updated["viewing_date"], "2026-11-22")
        self.assertEqual(updated["end_date"], "2026-11-22")
        self.assertEqual(updated["start_time"], "17:00:00")
        self.assertIsNone(updated["theater_name"])
        self.assertEqual(self.client.get("/api/plans").json()["items"], [updated])
        self.assertEqual(MoviePlanStore(self.store.path).get(original["plan_id"]).model_dump(mode="json"), updated)

    def test_update_rechecks_overlap_and_excludes_itself(self):
        first = self.client.post("/api/plans", json=self.payload).json()["plan"]
        second = self.client.post("/api/plans", json={**self.payload, "start_time": "18:00", "end_time": "20:00"}).json()["plan"]
        same = self.client.put(f"/api/plans/{first['plan_id']}", json=self.payload).json()
        self.assertEqual(same["overlapping_plans"], [])
        changed = {**self.payload, "start_time": "18:30", "end_time": "20:30"}
        result = self.client.put(f"/api/plans/{first['plan_id']}", json=changed)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["overlapping_plans"], [second])
        self.assertIn("겹치는", result.json()["message"])
        self.assertEqual(self.client.get("/api/plans").json()["total"], 2)

    def test_invalid_update_is_atomic(self):
        original = self.client.post("/api/plans", json=self.payload).json()["plan"]
        path = f"/api/plans/{original['plan_id']}"
        for body in [
            {**self.payload, "end_time": "14:00"}, {**self.payload, "title": " "},
            {**self.payload, "plan_id": str(uuid4())}, {"title": "부분 입력"},
        ]:
            self.assertEqual(self.client.put(path, json=body).status_code, 422)
            self.assertEqual(self.client.get(path).json(), original)

    def test_delete_updates_list_and_detail(self):
        first = self.client.post("/api/plans", json=self.payload).json()["plan"]
        other = self.client.post("/api/plans", json={**self.payload, "viewing_date": "2026-11-22"}).json()["plan"]
        path = f"/api/plans/{first['plan_id']}"
        result = self.client.delete(path)
        self.assertEqual(result.status_code, 204)
        self.assertEqual(result.content, b"")
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get("/api/plans").json()["items"], [other])
        self.assertEqual(self.client.delete(path).status_code, 404)
        self.assertEqual(self.client.put(path, json=self.payload).status_code, 404)
        self.assertEqual(self.client.get("/api/plans").json()["total"], 1)

    def test_locked_update_and_delete_leave_original_unchanged(self):
        original = self.client.post("/api/plans", json=self.payload).json()["plan"]
        path = f"/api/plans/{original['plan_id']}"
        connection = sqlite3.connect(self.store.path)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.client.put(path, json={**self.payload, "title": "실패할 수정"}).status_code, 503)
            self.assertEqual(self.client.delete(path).status_code, 503)
        finally:
            connection.rollback()
            connection.close()
        self.assertEqual(self.client.get(path).json(), original)

    def test_concurrent_update_and_delete_do_not_recreate_plan(self):
        original = self.store.create(self.payload).plan
        with ThreadPoolExecutor(max_workers=2) as pool:
            updating = pool.submit(self.store.update, original.plan_id, {**self.payload, "title": "수정"})
            deleting = pool.submit(self.store.delete, original.plan_id)
            updating.result()
            self.assertTrue(deleting.result())
        self.assertIsNone(self.store.get(original.plan_id))
        self.assertEqual(self.store.list_plans().total, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
