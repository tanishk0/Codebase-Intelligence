from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock, patch
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingestion.jobs import IndexJobStore
import main


class Query:
    def __init__(self, db):
        self.db, self.filters, self.payload = db, [], None

    def update(self, payload):
        self.payload = payload
        return self

    def eq(self, key, value):
        self.filters.append(lambda row: row.get(key) == value)
        return self

    def lt(self, key, value):
        self.filters.append(lambda row: row.get(key) is not None and row[key] < value)
        return self

    def gt(self, key, value):
        self.filters.append(lambda row: row.get(key) is not None and row[key] > value)
        return self

    def gte(self, key, value):
        self.filters.append(lambda row: row.get(key) is not None and row[key] >= value)
        return self

    def execute(self):
        if self.db.before_update:
            callback, self.db.before_update = self.db.before_update, None
            callback()
        changed = []
        for row in self.db.rows:
            if all(test(row) for test in self.filters):
                row.update(self.payload)
                changed.append(dict(row))
        return SimpleNamespace(data=changed)


class Database:
    def __init__(self, *rows):
        self.rows, self.before_update = list(rows), None
        self.rpc = MagicMock()

    def table(self, _name):
        return Query(self)


def job(attempt=1, expired=False):
    return {"id": "job-1", "worker_id": "worker-B", "attempt": attempt, "status": "running",
            "lease_expires_at": (datetime.now(timezone.utc) + timedelta(seconds=-10 if expired else 900)).isoformat()}


class TestJobClaims(unittest.TestCase):
    def test_stale_worker_cannot_heartbeat_finish_or_fail_new_claim(self):
        row = job(attempt=2)
        database = Database(row)
        store = IndexJobStore(client=database)
        self.assertFalse(store.heartbeat("job-1", worker_id="worker-A", attempt=1))
        self.assertFalse(store.succeed("job-1", worker_id="worker-A", attempt=1))
        self.assertFalse(store.fail("job-1", "stale", worker_id="worker-A", attempt=1))
        self.assertEqual(row["status"], "running")
        database.rpc.assert_not_called()

    def test_expired_claim_cannot_resurrect_itself(self):
        row = job(expired=True)
        self.assertFalse(IndexJobStore(client=Database(row)).heartbeat("job-1", worker_id="worker-B", attempt=1))

    def test_expiry_update_rechecks_a_concurrently_renewed_lease(self):
        row = job(expired=True)
        db = Database(row)
        db.before_update = lambda: row.update(lease_expires_at=job()["lease_expires_at"])
        self.assertEqual(IndexJobStore(client=db).sweep_expired(), {"requeued": 0, "failed": 0})
        self.assertEqual(row["status"], "running")

    def test_expired_attempts_are_retried_once_then_failed(self):
        first, last = job(expired=True), {**job(attempt=2, expired=True), "id": "job-2"}
        result = IndexJobStore(client=Database(first, last)).sweep_expired()
        self.assertEqual(result, {"requeued": 1, "failed": 1})
        self.assertEqual((first["status"], last["status"]), ("queued", "failed"))

    def test_retryable_failure_is_bounded_by_claim_attempt(self):
        for attempt, expected in ((1, "queued"), (2, "failed")):
            row = job(attempt=attempt)
            database = Database(row)
            IndexJobStore(client=database).fail("job-1", "timeout", worker_id="worker-B", attempt=attempt, retry=True)
            self.assertEqual(row["status"], expected)
            self.assertEqual(database.rpc.call_count, int(expected == "failed"))

    def test_permanent_failure_requests_fenced_empty_repository_cleanup(self):
        database = Database(job())
        IndexJobStore(client=database).fail("job-1", "chunking failed", worker_id="worker-B", attempt=1)
        database.rpc.assert_called_once_with("discard_empty_repository", {
            "p_job_id": "job-1", "p_worker_id": "worker-B", "p_attempt": 1,
        })


class TestWorkerFailures(unittest.IsolatedAsyncioTestCase):
    async def test_transient_database_failure_requeues_the_current_claim(self):
        record = {**job(), "repo_id": "repo-1", "repo_url": "https://github.com/org/repo"}
        store = MagicMock()
        with patch("main.SupabaseVectorStore") as vectors, \
             patch("main._execute_ingest", side_effect=httpx.ReadTimeout("database timeout")), \
             self.assertLogs("main", level="ERROR"):
            vectors.return_value.get_repository.return_value = {"owner_id": "user"}
            await main._run_job_record(record, store)
        self.assertTrue(store.fail.call_args.kwargs["retry"])
        self.assertEqual(store.fail.call_args.kwargs["worker_id"], "worker-B")
        store.succeed.assert_not_called()
