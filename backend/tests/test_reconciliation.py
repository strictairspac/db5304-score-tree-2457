"""End-to-end checks for the month-end reconciliation workflow.

Run from backend/ with: PYTHONPATH=. python tests/test_reconciliation.py
Uses an in-memory SQLite engine patched into src.config.settings.
"""

import os
import sys
import tempfile
import unittest

os.environ.setdefault('AUTH_KEY', 'test-key')
# Import-time engine uses an unused SQLite file; tests patch in an in-memory one.
os.environ.setdefault('DB_DRIVER', 'sqlite')
os.environ.setdefault('DB_HOST', '')
os.environ.setdefault('DB_USER', '')
os.environ.setdefault('DB_PASSWORD', '')
os.environ.setdefault('DB_NAME', os.path.join(tempfile.gettempdir(), 'recon-test-unused.sqlite'))

from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from src.config import settings
from src.constants.workflow import SegmentStatus, Status
from src.models.tables import (cases, evidence, recon_segments,
                               reconciliations, runs, schema)
from src.services import reconciliation
from src.services import recon as recon_domain

MEMORY_ENGINE = create_engine('sqlite:///:memory:',
                              connect_args={'check_same_thread': False},
                              poolclass=StaticPool)
settings.engine = MEMORY_ENGINE
import src.services.workflow as workflow_module  # noqa: E402
workflow_module.engine = MEMORY_ENGINE
reconciliation.engine = MEMORY_ENGINE

schema.create_all(MEMORY_ENGINE)


def batch_payload(scores, capacity=3):
    return {'page_capacity': capacity, 'range_start': 1, 'range_end': 999_999_999,
            'scores': scores}


BASE_BATCH = batch_payload([
    {'number': 101, 'title': '纸鸢圆舞曲', 'available_copies': 2},
    {'number': 102, 'title': '松影三重奏', 'available_copies': 3},
    {'number': 103, 'title': '旧街进行曲', 'available_copies': 2},
    {'number': 104, 'title': '溪畔变奏曲', 'available_copies': 0},
    {'number': 105, 'title': '竹桥间奏', 'available_copies': 1},
    {'number': 201, 'title': '江湾晨曲', 'available_copies': 4},
    {'number': 202, 'title': '北窗练习曲', 'available_copies': 1},
])

# Target batch: 103 withdrawn, 106 new, 104 title changed, 105 copies changed,
# 101/102 identical, 201/202 identical but inserted in a different order so the
# B+ tree page boundaries can move while content stays the same.
TARGET_BATCH = batch_payload([
    {'number': 202, 'title': '北窗练习曲', 'available_copies': 1},
    {'number': 201, 'title': '江湾晨曲', 'available_copies': 4},
    {'number': 106, 'title': '远山终曲', 'available_copies': 2},
    {'number': 105, 'title': '竹桥间奏', 'available_copies': 6},
    {'number': 104, 'title': '溪畔变奏曲（修订版）', 'available_copies': 0},
    {'number': 102, 'title': '松影三重奏', 'available_copies': 3},
    {'number': 101, 'title': '纸鸢圆舞曲', 'available_copies': 2},
])


def make_case(payload, title):
    with MEMORY_ENGINE.begin() as conn:
        case_id = conn.execute(cases.insert().values(
            slug=f'slug-{case_id_holder()}', title=title, payload=payload,
            author='tester', created_at='2026-11-27T00:00:00+00:00')).inserted_primary_key[0]
    return case_id


_counter = {'n': 0}


def case_id_holder():
    _counter['n'] += 1
    return _counter['n']


class ReconciliationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_case = make_case(BASE_BATCH, '旧批目录')
        cls.target_case = make_case(TARGET_BATCH, '新批目录')

    def test_01_segment_plan_is_fixed_width_and_deterministic(self):
        base = recon_domain.Material(BASE_BATCH)
        target = recon_domain.Material(TARGET_BATCH)
        plan = recon_domain.plan_segments(base, target, 100)
        self.assertEqual(plan, [(0, 101, 199), (1, 200, 202)])
        plan_again = recon_domain.plan_segments(base, target, 100)
        self.assertEqual(plan, plan_again)

    def test_02_digest_skips_title_read_when_content_equal(self):
        base = recon_domain.Material(BASE_BATCH)
        target = recon_domain.Material(TARGET_BATCH)
        outcome = recon_domain.compare_segment(base, target, 201, 299)
        self.assertEqual(outcome['result_kind'], 'skipped')
        self.assertEqual(outcome['base_digest'], outcome['target_digest'])
        self.assertEqual(outcome['differences'], [])

    def test_03_identical_segment_with_moved_page_boundaries_is_skipped(self):
        # Same records, different insertion order and page capacity -> different
        # leaf pages, identical digest.
        reordered = batch_payload(list(reversed(BASE_BATCH['scores'])), capacity=4)
        base = recon_domain.Material(BASE_BATCH)
        target = recon_domain.Material(reordered)
        outcome = recon_domain.compare_segment(base, target, 101, 199)
        self.assertEqual(outcome['result_kind'], 'skipped')
        self.assertNotEqual(outcome['base_pages'], outcome['target_pages'])

    def test_04_difference_classification(self):
        base = recon_domain.Material(BASE_BATCH)
        target = recon_domain.Material(TARGET_BATCH)
        outcome = recon_domain.compare_segment(base, target, 101, 199)
        self.assertEqual(outcome['result_kind'], 'different')
        kinds = {(row['差异类型'], row['曲谱编号']) for row in outcome['differences']}
        self.assertIn(('下架', 103), kinds)
        self.assertIn(('新登', 106), kinds)
        self.assertIn(('谱名变化', 104), kinds)
        self.assertIn(('份数变化', 105), kinds)
        self.assertNotIn(('下架', 101), kinds)
        self.assertNotIn(('份数变化', 101), kinds)

    def test_05_full_run_creates_resumable_segments_and_report(self):
        form = {'base_case_id': self.base_case, 'target_case_id': self.target_case,
                'segment_width': 100}
        record = reconciliation.create_reconciliation(form, 'operator')
        recon_id = record['id']
        job = reconciliation.claim_reconciliation()
        self.assertEqual(job[0], recon_id)
        reconciliation.run_reconciliation(recon_id, job[1])

        detail = reconciliation.get_reconciliation(recon_id)
        self.assertEqual(detail['status'], Status.COMPLETE)
        self.assertEqual(len(detail['segments']), 2)
        statuses = {segment['range_start']: segment['status'] for segment in detail['segments']}
        self.assertEqual(statuses[101], SegmentStatus.VERIFIED)
        self.assertEqual(statuses[200], SegmentStatus.SKIPPED)
        self.assertEqual(detail['verified_segments'], 1)
        self.assertEqual(detail['skipped_segments'], 1)
        self.assertEqual(detail['total_differences'], 4)

        report = detail['report']
        self.assertEqual(report['metrics']['新登'], 1)
        self.assertEqual(report['metrics']['下架'], 1)
        self.assertEqual(report['metrics']['谱名变化'], 1)
        self.assertEqual(report['metrics']['份数变化'], 1)
        titles = [section['title'] for section in report['sections']]
        self.assertIn('两批来源', titles)
        # Verified rows come before any pending rows.
        table = next(section for section in report['sections']
                     if section['title'].startswith('号段核对结果'))
        self.assertEqual(table['rows'][0]['核对状态'], '已核实')
        skip_section = next(section for section in report['sections']
                            if section['title'].startswith('跳过号段'))
        self.assertEqual(len(skip_section['rows']), 1)
        self.assertIn('不读取谱名', skip_section['rows'][0]['跳过原因'])

    def test_06_budget_pauses_then_retry_resumes_without_duplicates(self):
        form = {'base_case_id': self.base_case, 'target_case_id': self.target_case,
                'segment_width': 100, 'segment_budget': 1}
        record = reconciliation.create_reconciliation(form, 'operator')
        recon_id = record['id']
        job = reconciliation.claim_reconciliation()
        reconciliation.run_reconciliation(recon_id, job[1])

        detail = reconciliation.get_reconciliation(recon_id)
        self.assertEqual(detail['status'], Status.PAUSED)
        self.assertEqual(len(detail['segments']), 2)
        self.assertEqual(sum(s['status'] == SegmentStatus.PENDING for s in detail['segments']), 1)

        # Retry resumes: previously recorded differences must not be duplicated.
        reconciliation.retry_reconciliation(recon_id, 'operator')
        job2 = reconciliation.claim_reconciliation()
        reconciliation.run_reconciliation(recon_id, job2[1])
        detail = reconciliation.get_reconciliation(recon_id)
        self.assertEqual(detail['status'], Status.COMPLETE)
        self.assertEqual(detail['total_differences'], 4)
        with MEMORY_ENGINE.connect() as conn:
            segment_count = conn.execute(
                select(__import__('sqlalchemy').func.count()).select_from(recon_segments)
                .where(recon_segments.c.recon_id == recon_id)).scalar_one()
        self.assertEqual(segment_count, 2)

    def test_07_backfill_material_for_batch_without_evidence(self):
        bare_case = make_case(BASE_BATCH, '缺材料旧批')
        form = {'base_case_id': bare_case, 'target_case_id': self.target_case,
                'segment_width': 100, 'segment_budget': 1}
        record = reconciliation.create_reconciliation(form, 'operator')
        recon_id = record['id']
        job = reconciliation.claim_reconciliation()
        reconciliation.run_reconciliation(recon_id, job[1])
        with MEMORY_ENGINE.connect() as conn:
            backfill_run = conn.execute(select(runs).where(
                runs.c.case_id == bare_case)).mappings().all()
            self.assertTrue(backfill_run)
            evidence_rows = conn.execute(select(evidence).where(
                evidence.c.run_id == backfill_run[0]['id'])).mappings().all()
            self.assertEqual(len(evidence_rows), 1)
        detail = reconciliation.get_reconciliation(recon_id)
        self.assertEqual(detail['backfill_runs'][0]['case_id'], bare_case)
        # Second attempt must not backfill again.
        reconciliation.retry_reconciliation(recon_id, 'operator')
        job2 = reconciliation.claim_reconciliation()
        reconciliation.run_reconciliation(recon_id, job2[1])
        detail = reconciliation.get_reconciliation(recon_id)
        backfilled = [row for row in detail['backfill_runs'] if row['case_id'] == bare_case]
        self.assertEqual(len(backfilled), 1)

    def test_08_same_case_rejected(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            reconciliation.create_reconciliation(
                {'base_case_id': self.base_case, 'target_case_id': self.base_case,
                 'segment_width': 100}, 'operator')

    def test_09_retry_complete_is_conflict(self):
        from fastapi import HTTPException
        form = {'base_case_id': self.base_case, 'target_case_id': self.target_case,
                'segment_width': 100}
        record = reconciliation.create_reconciliation(form, 'operator')
        recon_id = record['id']
        job = reconciliation.claim_reconciliation()
        reconciliation.run_reconciliation(recon_id, job[1])
        with self.assertRaises(HTTPException):
            reconciliation.retry_reconciliation(recon_id, 'operator')


if __name__ == '__main__':
    unittest.main(verbosity=2)
