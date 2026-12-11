"""Local routing tests; no TCP listener, uploaded saves, or live jobs."""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from quart import Quart

import models
from routes import api
from services import jobs, tcp_worker, workers


class FakeWriter:
    def get_extra_info(self, name):
        return None


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(models, "DATABASE_PATH",
                                       str(Path(self.temp.name) / "jobs.sqlite"))
        self.path_patch.start()
        await models.init_db()

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.temp.cleanup()

    async def add_job(self, job_id, operation, platform):
        db = await models.get_db()
        try:
            await db.execute(
                "INSERT INTO jobs (id, user_id, operation, status, params) "
                "VALUES (?, 1, ?, 'queued', ?)",
                (job_id, operation, json.dumps({"platform": platform})),
            )
            await db.commit()
        finally:
            await db.close()

    async def status(self, job_id):
        db = await models.get_db()
        try:
            row = await (await db.execute(
                "SELECT status FROM jobs WHERE id = ?", (job_id,))).fetchone()
            return row["status"]
        finally:
            await db.close()

    async def http_claim(self, platform):
        app = Quart(__name__)
        with patch.object(api, "enforce_job_rate_limit",
                          new=AsyncMock(return_value=(None, 0))):
            async with app.test_request_context(
                f"/api/worker/next?platform={platform}",
                headers={"User-Agent": "garlic-worker/v1.7.9"},
            ):
                return await api.next_job.__wrapped__()

    async def test_tcp_ps5_claims_ps4_decrypt(self):
        await self.add_job("ps4-dec", "decrypt", "ps4")
        job = await tcp_worker._get_next_job("ps5")
        self.assertEqual(job["id"], "ps4-dec")
        self.assertEqual(await self.status("ps4-dec"), "running")

    async def test_tcp_ps4_cannot_claim_ps5(self):
        await self.add_job("ps5-dec", "decrypt", "ps5")
        self.assertIsNone(await tcp_worker._get_next_job("ps4"))
        self.assertEqual((await tcp_worker._get_next_job("ps5"))["id"], "ps5-dec")

    async def test_tcp_ppr_only_slot_skips_save(self):
        await self.add_job("ps4-dec", "decrypt", "ps4")
        await self.add_job("ppr", "ppr_derive", "ps5")
        job = await tcp_worker._get_next_job("ps5", operations=("ppr_derive",))
        self.assertEqual(job["id"], "ppr")
        self.assertEqual(await self.status("ps4-dec"), "queued")
        self.assertEqual((await tcp_worker._get_next_job("ps5"))["id"], "ps4-dec")

    async def test_tcp_ps5_skips_unverified_ps4_encrypt(self):
        await self.add_job("ps4-enc", "encrypt", "ps4")
        self.assertIsNone(await tcp_worker._get_next_job("ps5"))
        self.assertEqual((await tcp_worker._get_next_job("ps4"))["id"], "ps4-enc")

    async def test_tcp_search_reaches_eligible_job_after_other_formats(self):
        for index in range(21):
            await self.add_job(f"ps4-enc-{index}", "encrypt", "ps4")
        await self.add_job("ps4-dec", "decrypt", "ps4")
        self.assertEqual((await tcp_worker._get_next_job("ps5"))["id"], "ps4-dec")

    async def test_tcp_search_reaches_eligible_job_after_multiple_batches(self):
        for index in range(130):
            await self.add_job(f"ps4-enc-batch-{index}", "encrypt", "ps4")
        await self.add_job("ps4-dec-last", "decrypt", "ps4")
        self.assertEqual((await tcp_worker._get_next_job("ps5"))["id"],
                         "ps4-dec-last")

    async def test_http_ps5_claims_ps4_decrypt(self):
        await self.add_job("ps4-dec", "decrypt", "ps4")
        self.assertEqual((await self.http_claim("ps5"))["id"], "ps4-dec")

    async def test_http_ps4_cannot_claim_ps5(self):
        await self.add_job("ps5-dec", "decrypt", "ps5")
        self.assertEqual((await self.http_claim("ps4")).status_code, 204)
        self.assertEqual((await self.http_claim("ps5"))["id"], "ps5-dec")

    async def test_http_ps5_save_routing_remains_available(self):
        await self.add_job("ps5-enc", "encrypt", "ps5")
        self.assertEqual((await self.http_claim("ps5"))["id"], "ps5-enc")

    async def test_http_ps4_worker_still_claims_ps4_save(self):
        await self.add_job("ps4-dec", "decrypt", "ps4")
        self.assertEqual((await self.http_claim("ps4"))["id"], "ps4-dec")

    async def test_recent_tcp_ps5_heartbeat_satisfies_ps5_availability(self):
        db = await models.get_db()
        try:
            await db.execute(
                "INSERT INTO worker_keys (key, is_active, last_platform, last_used) "
                "VALUES ('key', 1, 'ps5', CURRENT_TIMESTAMP)"
            )
            await db.commit()
        finally:
            await db.close()
        self.assertTrue(await workers.ps5_workers_online())

    async def test_website_queue_wakes_ps5_save_slot(self):
        ppr = tcp_worker.TCPWorker(None, FakeWriter(), "ps5", "key")
        ppr.ready_operations = ("ppr_derive",)
        save = tcp_worker.TCPWorker(None, FakeWriter(), "ps5", "key")
        with patch.object(tcp_worker, "_lock", new=asyncio.Lock()), patch.object(
            tcp_worker, "_idle_workers", new={"ps4": [], "ps5": [ppr, save]}
        ):
            job = await jobs.create_job(1, "decrypt", {}, ready=False)
            await job.update_params({"platform": "ps4"})
            await job.set_status("queued")
            self.assertTrue(save.wake_event.is_set())
            self.assertFalse(ppr.wake_event.is_set())
            self.assertEqual(tcp_worker._idle_workers["ps5"], [ppr])


if __name__ == "__main__":
    unittest.main()
