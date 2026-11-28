"""Route-level smoke test for reconciliation API endpoints."""

import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('AUTH_KEY', 'test-key')
os.environ.setdefault('DB_DRIVER', 'sqlite')
os.environ.setdefault('DB_HOST', '')
os.environ.setdefault('DB_USER', '')
os.environ.setdefault('DB_PASSWORD', '')
os.environ.setdefault('DB_NAME', os.path.join(tempfile.gettempdir(), 'recon-api-unused.sqlite'))

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from src.config import settings
from src.models.tables import cases, schema
import src.services.workflow as workflow_module
import src.services.reconciliation as reconciliation_module

MEMORY = create_engine('sqlite:///:memory:',
                       connect_args={'check_same_thread': False},
                       poolclass=StaticPool)
settings.engine = MEMORY
workflow_module.engine = MEMORY
reconciliation_module.engine = MEMORY
schema.create_all(MEMORY)

from src.main import app  # noqa: E402
from src.constants.workflow import Role  # noqa: E402

PAYLOAD = {'page_capacity': 3, 'range_start': 100, 'range_end': 300,
           'scores': [{'number': 101, 'title': '纸鸢圆舞曲', 'available_copies': 2},
                      {'number': 201, 'title': '江湾晨曲', 'available_copies': 1}]}
PAYLOAD2 = {'page_capacity': 3, 'range_start': 100, 'range_end': 300,
            'scores': [{'number': 101, 'title': '纸鸢圆舞曲', 'available_copies': 2},
                       {'number': 202, 'title': '晚汐重奏', 'available_copies': 3}]}


def token(role):
    return jwt.encode({'sub': role.value, 'role': role.value, 'exp': 9_999_999_999},
                      'test-key', algorithm='HS256')


class ReconApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.headers = {'Authorization': f"Bearer {token(Role.OPERATOR)}"}
        cls.viewer_headers = {'Authorization': f"Bearer {token(Role.VIEWER)}"}
        with MEMORY.begin() as conn:
            cls.base_id = conn.execute(cases.insert().values(
                slug='base', title='旧批', payload=PAYLOAD, author='operator',
                created_at='2026-11-28T00:00:00+00:00')).inserted_primary_key[0]
            cls.target_id = conn.execute(cases.insert().values(
                slug='target', title='新批', payload=PAYLOAD2, author='operator',
                created_at='2026-11-28T00:00:00+00:00')).inserted_primary_key[0]

    def test_01_requires_auth(self):
        response = self.client.get('/reconciliations')
        self.assertEqual(response.status_code, 401)

    def test_02_viewer_cannot_create(self):
        response = self.client.post('/reconciliations', headers=self.viewer_headers, json={
            'base_case_id': self.base_id, 'target_case_id': self.target_id,
            'segment_width': 100})
        self.assertEqual(response.status_code, 403)

    def test_03_create_and_run_end_to_end(self):
        response = self.client.post('/reconciliations', headers=self.headers, json={
            'base_case_id': self.base_id, 'target_case_id': self.target_id,
            'segment_width': 100})
        self.assertEqual(response.status_code, 201, response.text)
        recon_id = response.json()['id']
        self.assertEqual(response.json()['status'], 'queued')

        job = reconciliation_module.claim_reconciliation()
        self.assertEqual(job[0], recon_id)
        reconciliation_module.run_reconciliation(recon_id, job[1])

        detail = self.client.get(f'/reconciliations/{recon_id}', headers=self.headers)
        self.assertEqual(detail.status_code, 200)
        body = detail.json()
        self.assertEqual(body['status'], 'complete')
        self.assertEqual(body['total_differences'], 2)  # 201 withdrawn, 202 new
        self.assertTrue(body['report']['sections'])
        sources = body['report']['sections'][0]
        self.assertEqual(sources['title'], '两批来源')

        listing = self.client.get('/reconciliations', headers=self.headers).json()
        self.assertEqual(len(listing), 1)

    def test_04_validation_errors(self):
        response = self.client.post('/reconciliations', headers=self.headers, json={
            'base_case_id': self.base_id, 'target_case_id': self.base_id,
            'segment_width': 100})
        self.assertEqual(response.status_code, 422)
        response = self.client.post('/reconciliations', headers=self.headers, json={
            'base_case_id': self.base_id, 'target_case_id': 9999,
            'segment_width': 100})
        self.assertEqual(response.status_code, 422)
        response = self.client.post('/reconciliations', headers=self.headers, json={
            'base_case_id': self.base_id, 'target_case_id': self.target_id,
            'segment_width': 0})
        self.assertEqual(response.status_code, 422)

    def test_05_retry_route_on_paused_job(self):
        created = self.client.post('/reconciliations', headers=self.headers, json={
            'base_case_id': self.base_id, 'target_case_id': self.target_id,
            'segment_width': 100, 'segment_budget': 1}).json()
        job = reconciliation_module.claim_reconciliation()
        reconciliation_module.run_reconciliation(created['id'], job[1])
        response = self.client.post(f"/reconciliations/{created['id']}/retry",
                                    headers=self.headers)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['status'], 'queued')


if __name__ == '__main__':
    unittest.main(verbosity=2)
