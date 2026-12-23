"""Local TCP upload and result-download regression tests. No server is started."""
import asyncio
import io
import json
import os
from pathlib import Path
import struct
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import uuid
import zipfile

import aiosqlite
from quart import Quart, session

from routes import api, api_v1, jobs
from services import tcp_worker


class Writer:
    def __init__(self):
        self.output = bytearray()

    def write(self, data):
        self.output.extend(data)

    async def drain(self):
        pass

    def get_extra_info(self, name):
        return None

    def ack(self):
        if not self.output:
            return None
        size = struct.unpack('>I', self.output[:4])[0]
        return json.loads(self.output[4:4 + size])


class ResultUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.temp.name)
        self.db_path = str(Path(self.temp.name) / 'jobs.sqlite')
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, user_id INTEGER, operation TEXT, '
                             'status TEXT, result_path TEXT, error TEXT, params TEXT)')
            await db.commit()
        self.db_patch = patch.object(tcp_worker, 'get_db', new=self.get_db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.app = Quart(__name__)
        self.app.secret_key = 'local-test-only'

    async def asyncTearDown(self):
        os.chdir(self.old_cwd)
        self.temp.cleanup()

    async def get_db(self):
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        return db

    async def add_job(self, operation):
        job_id = str(uuid.uuid4())
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute('INSERT INTO jobs VALUES (?, 1, ?, ?, NULL, NULL, ?)',
                             (job_id, operation, 'running', '{}'))
            await db.commit()
        return job_id

    async def row(self, job_id):
        db = await self.get_db()
        try:
            cursor = await db.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
            return await cursor.fetchone()
        finally:
            await db.close()

    async def upload(self, job_id, payload, size=None):
        reader = asyncio.StreamReader()
        reader.feed_data(payload)
        reader.feed_eof()
        writer = Writer()
        worker = tcp_worker.TCPWorker(reader, writer, 'ps5', 'test-key')
        await tcp_worker._handle_result_upload(worker,
                                               {'job_id': job_id, 'size': len(payload) if size is None else size})
        return writer

    @staticmethod
    def ppr_payload():
        return json.dumps({'key1': 'a' * 32, 'key2': 'b' * 32,
                           'nonce1': 'c' * 8, 'nonce2': 'd' * 8}).encode()

    @staticmethod
    def zip_payload():
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w') as archive:
            archive.writestr('save', b'data')
        return output.getvalue()

    async def test_ppr_json_success_and_both_download_routes(self):
        job_id = await self.add_job('ppr_derive')
        payload = self.ppr_payload()
        writer = await self.upload(job_id, payload)
        self.assertEqual(writer.ack(), {'type': 'result_ack', 'ok': True})
        row = await self.row(job_id)
        self.assertEqual(row['status'], 'running')  # worker sends done after acknowledgement
        self.assertEqual(Path(row['result_path']).suffix, '.json')
        self.assertEqual(Path(row['result_path']).read_bytes(), payload)
        self.assertEqual(Path(row['result_path']).stat().st_mode & 0o777, 0o644)
        await tcp_worker._handle_status({'job_id': job_id, 'status': 'done'}, '')
        self.assertEqual((await self.row(job_id))['status'], 'done')

        async with self.app.test_request_context('/jobs/x/download'):
            session['user_id'] = 1
            fake = SimpleNamespace(operation='ppr_derive', result_path=row['result_path'],
                                   params={}, completed_at=None)
            with patch.object(jobs, '_load_job_from_db', new=AsyncMock(return_value=fake)):
                response = await jobs.job_download.__wrapped__(job_id)
        self.assertEqual(response.headers['Content-Type'], 'application/json')
        self.assertEqual(response.headers['Content-Disposition'], f'attachment; filename="{job_id}.json"')

        async with self.app.test_request_context('/api/v1/jobs/x/result'):
            with patch.object(api_v1, 'get_db', new=self.get_db):
                response = await api_v1.get_result.__wrapped__(1, job_id)
        self.assertEqual(response.headers['Content-Type'], 'application/json')
        self.assertEqual(response.headers['Content-Disposition'], f'attachment; filename="{job_id}.json"')

        async with self.app.test_request_context('/api/v1/jobs/x/result'):
            with patch.object(api_v1, 'get_db', new=self.get_db), patch.dict(os.environ, {'DIRECT_FILE_DOWNLOAD': '1'}):
                response = await api_v1.get_result.__wrapped__(1, job_id)
                self.assertEqual(await response.get_data(), payload)
        self.assertTrue(response.headers['Content-Type'].startswith('application/json'))

    async def test_malformed_or_wrong_shape_ppr_json_rejected_without_material(self):
        for payload in (b'not-json', b'{"key1":"abc"}',
                        json.dumps({'key1': 'a' * 32, 'key2': 'b' * 32,
                                    'nonce1': 'c' * 8, 'nonce2': 'd' * 7}).encode()):
            job_id = await self.add_job('ppr_derive')
            writer = await self.upload(job_id, payload)
            row = await self.row(job_id)
            self.assertFalse(writer.ack()['ok'])
            self.assertEqual(row['status'], 'failed')
            self.assertIsNone(row['result_path'])
            self.assertFalse(Path('workspace/results', f'{job_id}.json').exists())
            self.assertNotIn('aaaa', row['error'])
            # The current TCP payload ignores result_ack.ok and may still report done.
            await tcp_worker._handle_status({'job_id': job_id, 'status': 'done'}, '')
            self.assertEqual((await self.row(job_id))['status'], 'failed')

    async def test_done_cannot_revive_failed_job_with_stale_result_path(self):
        job_id = await self.add_job('ppr_derive')
        path = Path('workspace/results/stale.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.ppr_payload())
        db = await self.get_db()
        try:
            await db.execute("UPDATE jobs SET status = 'failed', result_path = ? WHERE id = ?",
                             (str(path), job_id))
            await db.commit()
        finally:
            await db.close()
        await tcp_worker._handle_status({'job_id': job_id, 'status': 'done'}, '')
        self.assertEqual((await self.row(job_id))['status'], 'failed')

    async def test_rejection_between_done_check_and_update_stays_failed(self):
        job_id = await self.add_job('ppr_derive')
        writer = await self.upload(job_id, self.ppr_payload())
        self.assertTrue(writer.ack()['ok'])

        def reject_after_file_check(path):
            self.assertTrue(Path(path).is_file())
            with sqlite3.connect(self.db_path) as db:
                db.execute("UPDATE jobs SET status = 'failed', result_path = NULL "
                           "WHERE id = ?", (job_id,))
            return True

        with patch.object(tcp_worker.os.path, 'isfile', side_effect=reject_after_file_check):
            await tcp_worker._handle_status({'job_id': job_id, 'status': 'done'}, '')
        row = await self.row(job_id)
        self.assertEqual(row['status'], 'failed')
        self.assertIsNone(row['result_path'])

    async def test_normal_zip_validation(self):
        good = await self.add_job('encrypt')
        writer = await self.upload(good, self.zip_payload())
        self.assertTrue(writer.ack()['ok'])
        self.assertEqual(Path((await self.row(good))['result_path']).suffix, '.zip')
        bad = await self.add_job('decrypt')
        writer = await self.upload(bad, b'not-a-zip')
        self.assertFalse(writer.ack()['ok'])
        self.assertEqual((await self.row(bad))['status'], 'failed')
        self.assertFalse(Path('workspace/results', f'{bad}.zip').exists())

    async def test_interrupted_transfer_removes_partial_file_and_fails_job(self):
        job_id = await self.add_job('ppr_derive')
        reader = asyncio.StreamReader()
        reader.feed_data(self.ppr_payload()[:10])
        reader.feed_eof()
        writer = Writer()
        worker = tcp_worker.TCPWorker(reader, writer, 'ps5', 'test-key')
        with self.assertRaises(asyncio.IncompleteReadError):
            await tcp_worker._handle_result_upload(worker, {'job_id': job_id, 'size': 200})
        self.assertIsNone(writer.ack())
        self.assertEqual((await self.row(job_id))['status'], 'failed')
        self.assertEqual(list(Path('workspace/results').iterdir()), [])

    async def test_unknown_job_is_rejected_before_file_creation(self):
        job_id = str(uuid.uuid4())
        reader = asyncio.StreamReader()
        writer = Writer()
        worker = tcp_worker.TCPWorker(reader, writer, 'ps5', 'test-key')
        with self.assertRaises(ConnectionError):
            await tcp_worker._handle_result_upload(worker, {'job_id': job_id, 'size': 20})
        self.assertEqual(writer.ack()['error'], 'Job not found')
        self.assertFalse(Path('workspace/results').exists())

    async def test_invalid_ppr_size_fails_without_accepting_bytes(self):
        job_id = await self.add_job('ppr_derive')
        writer = Writer()
        worker = tcp_worker.TCPWorker(asyncio.StreamReader(), writer, 'ps5', 'test-key')
        with self.assertRaises(ConnectionError):
            await tcp_worker._handle_result_upload(worker, {'job_id': job_id, 'size': 4097})
        self.assertEqual(writer.ack()['error'], 'Invalid result size')
        self.assertEqual((await self.row(job_id))['status'], 'failed')
        self.assertFalse(Path('workspace/results').exists())

    async def test_http_chunked_ppr_uses_same_json_validation(self):
        for payload, expected_ok in ((self.ppr_payload(), True),
                                     (b'{"key1":"invalid"}', False),
                                     (b' ' * 4097, False)):
            job_id = await self.add_job('ppr_derive')
            upload_id = str(uuid.uuid4())
            chunk_dir = Path('workspace/chunks') / upload_id
            chunk_dir.mkdir(parents=True)
            (chunk_dir / '0.part').write_bytes(payload)
            async with self.app.test_request_context('/api/worker/jobs/x/result/complete',
                                                     method='POST', json={'upload_id': upload_id}):
                with patch.object(api, 'get_db', new=self.get_db):
                    result = await api.complete_result_upload.__wrapped__(job_id)
            row = await self.row(job_id)
            if expected_ok:
                self.assertTrue(result['ok'])
                self.assertEqual(Path(row['result_path']).suffix, '.json')
            else:
                self.assertEqual(result[1], 400)
                self.assertEqual(row['status'], 'failed')
                self.assertIsNone(row['result_path'])


if __name__ == '__main__':
    unittest.main()
