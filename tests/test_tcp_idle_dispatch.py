"""Local TCP idle dispatch tests; no network listener or live jobs."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiosqlite

from services import jobs, rate_limit, tcp_worker


class FakeWriter:
    def get_extra_info(self, name):
        return None


class IdleDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "jobs.sqlite")
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "CREATE TABLE jobs (id TEXT PRIMARY KEY, user_id INTEGER, operation TEXT, "
                "status TEXT, params TEXT, submitter_key_id INTEGER, result_path TEXT, "
                "error TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, worker_key_id INTEGER)"
            )
            await db.execute(
                "CREATE TABLE worker_keys (id INTEGER PRIMARY KEY, key TEXT, job_rate_limit INTEGER)"
            )
            await db.commit()
        self.patches = [
            patch.object(jobs, "get_db", new=self.get_db),
            patch.object(tcp_worker, "get_db", new=self.get_db),
            patch.object(rate_limit, "get_db", new=self.get_db),
            patch.object(tcp_worker, "_lock", new=asyncio.Lock()),
            patch.object(tcp_worker, "_idle_workers", new={"ps4": [], "ps5": []}),
            patch.object(tcp_worker, "_update_worker_heartbeat", new=AsyncMock()),
            patch.object(tcp_worker, "IDLE_WAKE_TIMEOUT", new=0.5),
        ]
        for item in self.patches:
            item.start()
        self.queue = []

        async def claim(platform, worker_key):
            return self.queue.pop(0) if self.queue else None

        self.real_get_next_job = tcp_worker._get_next_job
        self.claim_patch = patch.object(tcp_worker, "_get_next_job", new=claim)
        self.claim_patch.start()

    async def asyncTearDown(self):
        self.claim_patch.stop()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    async def get_db(self):
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        return db

    def worker(self):
        return tcp_worker.TCPWorker(None, FakeWriter(), "ps5", "test-key")

    async def wait_for_idle(self, count):
        async def registered():
            while len(tcp_worker._idle_workers["ps5"]) != count:
                await asyncio.sleep(0)
        await asyncio.wait_for(registered(), 0.3)

    async def test_pending_website_or_api_job_wakes_immediately_when_queued(self):
        waiter = asyncio.create_task(tcp_worker._next_job_or_wait(self.worker()))
        await self.wait_for_idle(1)
        job = await jobs.create_job(1, "decrypt", {}, ready=False)
        await job.update_params({"platform": "ps5"})
        self.queue.append({"id": job.job_id})
        await job.set_status("queued")
        self.assertEqual((await asyncio.wait_for(waiter, 0.2))["id"], job.job_id)
        self.assertEqual(tcp_worker._idle_workers["ps5"], [])

    async def test_ready_job_wakes_immediately(self):
        waiter = asyncio.create_task(tcp_worker._next_job_or_wait(self.worker()))
        await self.wait_for_idle(1)
        # The mocked claim sees this job after create_job commits and notifies.
        self.queue.append({"id": "ready-job"})
        await jobs.create_job(1, "ppr_derive", {"platform": "ps5"}, ready=True)
        self.assertEqual((await asyncio.wait_for(waiter, 0.2))["id"], "ready-job")

    async def test_notification_during_initial_lookup_is_not_lost(self):
        lookup_started = asyncio.Event()
        release_lookup = asyncio.Event()
        calls = 0

        async def racing_claim(platform, worker_key):
            nonlocal calls
            calls += 1
            if calls == 1:
                lookup_started.set()
                await release_lookup.wait()
                return None
            return self.queue.pop(0) if self.queue else None

        with patch.object(tcp_worker, "_get_next_job", new=racing_claim):
            waiter = asyncio.create_task(tcp_worker._next_job_or_wait(self.worker()))
            await lookup_started.wait()
            self.queue.append({"id": "raced-job"})
            notifier = asyncio.create_task(tcp_worker.notify_job_available("ps5"))
            release_lookup.set()
            self.assertTrue(await asyncio.wait_for(notifier, 0.2))
            self.assertEqual((await asyncio.wait_for(waiter, 0.2))["id"], "raced-job")

    async def test_concurrent_registration_and_notifications(self):
        waiters = [asyncio.create_task(tcp_worker._next_job_or_wait(self.worker()))
                   for _ in range(8)]
        await self.wait_for_idle(8)
        self.queue.extend({"id": str(i)} for i in range(8))
        awakened = await asyncio.gather(
            *(tcp_worker.notify_job_available("ps5") for _ in range(8))
        )
        results = await asyncio.wait_for(asyncio.gather(*waiters), 0.2)
        self.assertEqual(awakened, [True] * 8)
        self.assertEqual({result["id"] for result in results}, {str(i) for i in range(8)})
        self.assertEqual(tcp_worker._idle_workers["ps5"], [])

    async def test_fallback_removes_idle_registration(self):
        with patch.object(tcp_worker, "IDLE_WAKE_TIMEOUT", new=0.01):
            self.assertIsNone(await tcp_worker._next_job_or_wait(self.worker()))
        self.assertEqual(tcp_worker._idle_workers["ps5"], [])

    async def test_fallback_rechecks_unnotified_queue_change(self):
        with patch.object(tcp_worker, "IDLE_WAKE_TIMEOUT", new=0.01):
            waiter = asyncio.create_task(tcp_worker._next_job_or_wait(self.worker()))
            await self.wait_for_idle(1)
            self.queue.append({"id": "unnotified-job"})
            self.assertEqual((await waiter)["id"], "unnotified-job")
        self.assertEqual(tcp_worker._idle_workers["ps5"], [])

    async def test_submission_limit_does_not_block_claim(self):
        job = await jobs.create_job(1, "decrypt", {"platform": "ps5"},
                                    ready=True, submitter_key_id=1)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT INTO worker_keys VALUES (1, 'test-key', 1)")
            await db.commit()
        self.assertEqual((await rate_limit.enforce_job_rate_limit("test-key"))[1], 60)
        # A submission limit is checked at the API boundary. Claiming an
        # already accepted job must not consult it again.
        with patch.object(tcp_worker, "_get_next_job", new=self.real_get_next_job):
            claimed = await tcp_worker._get_next_job("ps5", "test-key")
        self.assertEqual(claimed["id"], job.job_id)


if __name__ == "__main__":
    unittest.main()
