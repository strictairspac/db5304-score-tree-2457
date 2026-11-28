"""Persistence and resumable execution of month-end catalog reconciliations."""

import hashlib
import uuid

from fastapi import HTTPException
from sqlalchemy import func, select

from src.config.settings import cache, engine
from src.constants.workflow import (DifferenceKind, SegmentResult, SegmentStatus,
                                    Status)
from src.models.tables import (cases, evidence, recon_segments,
                               reconciliations, runs)
from src.services import domain, recon
from src.utils.encoding import canonical
from src.utils.time import utc_time

from .workflow import found, log


def _case_map(conn) -> dict[int, dict]:
    rows = conn.execute(select(cases)).mappings().all()
    return {row['id']: dict(row) for row in rows}


def create_reconciliation(form, actor):
    width, budget = recon.validate_form(form)
    base_id = form.get('base_case_id')
    target_id = form.get('target_case_id')
    if type(base_id) is not int or type(target_id) is not int:
        raise HTTPException(422, '请选择两个已巡检的曲谱目录批')
    if base_id == target_id:
        raise HTTPException(422, '对账需要选择两个不同的目录批')
    title = str(form.get('title') or '').strip()
    with engine.begin() as conn:
        case_rows = _case_map(conn)
        if base_id not in case_rows or target_id not in case_rows:
            raise HTTPException(422, '所选目录批不存在')
        for case_id in (base_id, target_id):
            try:
                domain.validate(case_rows[case_id]['payload'])
            except (ValueError, TypeError) as exc:
                raise HTTPException(422, f'目录批 {case_id} 的资料不完整：{exc}') from None
        if not title:
            title = f'月底盘点对账 · {case_rows[base_id]["title"]} → {case_rows[target_id]["title"]}'
        if len(title) > 120:
            title = title[:120]
        now = utc_time()
        recon_id = conn.execute(reconciliations.insert().values(
            title=title, base_case_id=base_id, target_case_id=target_id,
            segment_width=width, segment_budget=budget, status=Status.QUEUED,
            owner=actor, total_segments=0, verified_segments=0, skipped_segments=0,
            total_differences=0, backfill_runs=[], report=None, error=None,
            created_at=now, updated_at=now)).inserted_primary_key[0]
        log(conn, actor, 'create_recon', recon_id)
        result = found(conn, reconciliations, recon_id)
    _wake_worker()
    return result


def _wake_worker() -> None:
    try:
        cache.lpush('worker:wake', 'queued')
        cache.ltrim('worker:wake', 0, 99)
    except Exception:
        # The durable database queue is polled even if Redis is temporarily unavailable.
        pass


def list_reconciliations():
    with engine.connect() as conn:
        rows = conn.execute(select(reconciliations).order_by(reconciliations.c.id.desc())
                            .limit(100)).mappings().all()
        return [dict(row) for row in rows]


def get_reconciliation(recon_id):
    with engine.connect() as conn:
        data = found(conn, reconciliations, recon_id)
        segments = conn.execute(select(recon_segments).where(recon_segments.c.recon_id == recon_id)
                                .order_by(recon_segments.c.segment_index)).mappings().all()
        data['segments'] = [dict(row) for row in segments]
        return data


def claim_reconciliation():
    """Claim one queued/paused reconciliation or resume a stalled attempt."""
    ready = reconciliations.c.status.in_([Status.QUEUED, Status.PAUSED])
    stalled = (reconciliations.c.status == Status.RUNNING) & (
        reconciliations.c.updated_at < utc_time(-600))
    with engine.begin() as conn:
        row = conn.execute(
            select(reconciliations).where(ready | stalled).with_for_update(skip_locked=True)
            .order_by(reconciliations.c.id).limit(1)).mappings().first()
        if row is None:
            return None
        token = str(uuid.uuid4())
        conn.execute(reconciliations.update().where(reconciliations.c.id == row['id']).values(
            status=Status.RUNNING, attempt_token=token, error=None, updated_at=utc_time()))
        return row['id'], token


def _backfill_materials(case_ids: list[int], owner: str) -> list[dict]:
    """Rebuild inspection evidence for batches missing a complete run."""
    backfills: list[dict] = []
    for case_id in case_ids:
        with engine.begin() as conn:
            complete = conn.execute(
                select(func.count()).select_from(runs).join(
                    evidence, evidence.c.run_id == runs.c.id)
                .where(runs.c.case_id == case_id, runs.c.status == Status.COMPLETE)).scalar_one()
            if complete:
                continue
            case = found(conn, cases, case_id)
            run_id = conn.execute(runs.insert().values(
                case_id=case_id, status=Status.QUEUED, owner=owner,
                created_at=utc_time())).inserted_primary_key[0]
            payload = case['payload']
        # The tree rebuild happens outside the database transaction.
        result = domain.execute(payload, engine)
        digest = hashlib.sha256(canonical(result)).hexdigest()
        now = utc_time()
        with engine.begin() as conn:
            conn.execute(runs.update().where(runs.c.id == run_id).values(
                status=Status.COMPLETE, started_at=now, finished_at=now))
            conn.execute(evidence.insert().values(run_id=run_id, report=result, digest=digest))
            log(conn, 'worker', 'backfill_run', run_id)
        backfills.append({'case_id': case_id, 'run_id': run_id,
                          'reason': '旧批缺少巡检核对材料，已按需补做'})
    return backfills


def run_reconciliation(recon_id: int, token: str) -> None:
    with engine.begin() as conn:
        row = conn.execute(select(reconciliations).where(
            reconciliations.c.id == recon_id,
            reconciliations.c.attempt_token == token)
            .with_for_update()).mappings().first()
        if row is None:
            return
        base_id, target_id = row['base_case_id'], row['target_case_id']
        width, budget = row['segment_width'], row['segment_budget']
        prior_backfills = list(row['backfill_runs'] or [])
        case_rows = _case_map(conn)
        base_case, target_case = case_rows[base_id], case_rows[target_id]

    new_backfills = _backfill_materials([base_id, target_id], row['owner'])
    base = recon.Material(base_case['payload'])
    target = recon.Material(target_case['payload'])
    plan = recon.plan_segments(base, target, width)

    with engine.begin() as conn:
        _persist_plan(conn, recon_id, plan)
        conn.execute(reconciliations.update().where(reconciliations.c.id == recon_id).values(
            total_segments=len(plan),
            backfill_runs=[*prior_backfills, *new_backfills],
            updated_at=utc_time()))

    processed = 0
    for index, first, last in plan:
        with engine.begin() as conn:
            segment = conn.execute(select(recon_segments).where(
                recon_segments.c.recon_id == recon_id,
                recon_segments.c.segment_index == index).with_for_update()).mappings().first()
            if segment is None or segment['status'] != SegmentStatus.PENDING:
                continue
            outcome = recon.compare_segment(base, target, first, last)
            _write_segment(conn, recon_id, index, outcome)
            # Heartbeat so a long reconciliation is not reclaimed as stalled.
            conn.execute(reconciliations.update().where(
                reconciliations.c.id == recon_id).values(updated_at=utc_time()))
        processed += 1
        if budget is not None and processed >= budget:
            _settle(recon_id, token, paused=True)
            return
    _settle(recon_id, token, paused=False)


def _persist_plan(conn, recon_id: int, plan: list[tuple[int, int, int]]) -> None:
    existing = {item[0] for item in conn.execute(
        select(recon_segments.c.segment_index).where(
            recon_segments.c.recon_id == recon_id)).all()}
    now = utc_time()
    for index, first, last in plan:
        if index in existing:
            continue
        conn.execute(recon_segments.insert().values(
            recon_id=recon_id, segment_index=index, range_start=first, range_end=last,
            status=SegmentStatus.PENDING, base_digest=None, target_digest=None,
            base_pages=None, target_pages=None, result_kind=None, differences=None,
            checked_at=None, created_at=now))


def _write_segment(conn, recon_id: int, index: int, outcome: dict) -> None:
    skipped = outcome['result_kind'] == SegmentResult.SKIPPED.value
    conn.execute(recon_segments.update().where(
        recon_segments.c.recon_id == recon_id,
        recon_segments.c.segment_index == index).values(
        status=SegmentStatus.SKIPPED if skipped else SegmentStatus.VERIFIED,
        base_digest=outcome['base_digest'], target_digest=outcome['target_digest'],
        base_pages=outcome['base_pages'], target_pages=outcome['target_pages'],
        result_kind=outcome['result_kind'], differences=outcome['differences'],
        checked_at=utc_time()))


def _settle(recon_id: int, token: str, paused: bool) -> None:
    with engine.begin() as conn:
        segments = [dict(item) for item in conn.execute(select(recon_segments).where(
            recon_segments.c.recon_id == recon_id)).mappings().all()]
        pending = sum(item['status'] == SegmentStatus.PENDING for item in segments)
        verified = sum(item['status'] == SegmentStatus.VERIFIED for item in segments)
        skipped = sum(item['status'] == SegmentStatus.SKIPPED for item in segments)
        total_differences = sum(len(item['differences'] or []) for item in segments)
        if pending:
            status, report = Status.PAUSED, None
        else:
            status, report = Status.COMPLETE, build_report(conn, recon_id)
        conn.execute(reconciliations.update().where(
            reconciliations.c.id == recon_id,
            reconciliations.c.attempt_token == token).values(
            status=status, report=report, verified_segments=verified,
            skipped_segments=skipped, total_differences=total_differences,
            updated_at=utc_time()))
        log(conn, 'worker', f'recon_{status.value}', recon_id)


def retry_reconciliation(recon_id: int, actor: str) -> dict:
    with engine.begin() as conn:
        row = found(conn, reconciliations, recon_id)
        if row['status'] == Status.COMPLETE:
            raise HTTPException(409, '该对账已完成，无需重试')
        if row['status'] == Status.RUNNING:
            raise HTTPException(409, '该对账正在执行中')
        # Only pending segments are picked up again; recorded differences stay untouched.
        conn.execute(reconciliations.update().where(reconciliations.c.id == recon_id).values(
            status=Status.QUEUED, attempt_token=None, error=None, updated_at=utc_time()))
        log(conn, actor, 'retry_recon', recon_id)
        result = found(conn, reconciliations, recon_id)
    _wake_worker()
    return result


def fail_reconciliation(recon_id: int, token: str, message: str) -> None:
    with engine.begin() as conn:
        count = conn.execute(reconciliations.update().where(
            reconciliations.c.id == recon_id,
            reconciliations.c.attempt_token == token).values(
            status=Status.FAILED, error=message[:500], updated_at=utc_time())).rowcount
        if count:
            log(conn, 'worker', 'recon_failed', recon_id)


def build_report(conn, recon_id: int) -> dict:
    row = found(conn, reconciliations, recon_id)
    case_rows = _case_map(conn)
    base_case, target_case = case_rows[row['base_case_id']], case_rows[row['target_case_id']]
    segments = [dict(item) for item in conn.execute(
        select(recon_segments).where(recon_segments.c.recon_id == recon_id)
        .order_by(recon_segments.c.segment_index)).mappings().all()]

    difference_rows = []
    skipped_rows = []
    kind_counts = {kind.value: 0 for kind in DifferenceKind}
    verified_first = sorted(
        segments, key=lambda item: item['status'] == SegmentStatus.PENDING)
    for segment in verified_first:
        diffs = segment['differences'] or []
        for diff in diffs:
            kind_counts[diff['差异类型']] = kind_counts.get(diff['差异类型'], 0) + 1
            difference_rows.append({'号段': _segment_label(segment), **diff})
        boundary_moved = segment['base_pages'] != segment['target_pages']
        if segment['status'] == SegmentStatus.SKIPPED:
            skipped_rows.append({
                '号段': _segment_label(segment),
                '内容指纹': segment['base_digest'],
                '旧批叶页': '、'.join(map(str, segment['base_pages'] or [])),
                '新批叶页': '、'.join(map(str, segment['target_pages'] or [])),
                '跳过原因': '页边界不同但内容一致，按口径跳过且不读取谱名原文'
                            if boundary_moved else '两批内容一致，直接跳过',
            })

    segment_rows = [{
        '号段序号': segment['segment_index'],
        '编号范围': _segment_label(segment),
        '核对状态': {'pending': '待核', 'verified': '已核实',
                   'skipped': '已跳过'}[segment['status']],
        '核对结果': {'same': '一致', 'skipped': '内容一致已跳过',
                   'different': '存在差异', None: ''}[segment['result_kind']],
        '旧批叶页': '、'.join(map(str, segment['base_pages'] or [])),
        '新批叶页': '、'.join(map(str, segment['target_pages'] or [])),
        '差异条数': len(segment['differences'] or []),
    } for segment in verified_first]

    total = len(segments)
    summary = (f"核对 {total} 个号段：新登 {kind_counts[DifferenceKind.NEW.value]} 条，"
               f"下架 {kind_counts[DifferenceKind.WITHDRAWN.value]} 条，"
               f"谱名变化 {kind_counts[DifferenceKind.TITLE.value]} 条，"
               f"份数变化 {kind_counts[DifferenceKind.COPIES.value]} 条；"
               f"{row['skipped_segments']} 个号段内容一致已跳过，未读取其谱名原文。")
    return {
        'summary': summary,
        'metrics': {
            '号段总数': total,
            '已核实号段': row['verified_segments'],
            '跳过号段': row['skipped_segments'],
            '待核号段': total - row['verified_segments'] - row['skipped_segments'],
            '差异总数': row['total_differences'],
            '新登': kind_counts[DifferenceKind.NEW.value],
            '下架': kind_counts[DifferenceKind.WITHDRAWN.value],
            '谱名变化': kind_counts[DifferenceKind.TITLE.value],
            '份数变化': kind_counts[DifferenceKind.COPIES.value],
        },
        'sections': [
            {'title': '两批来源', 'rows': [
                {'角色': '旧批（对账基准）', '档案': f"#{base_case['id']} {base_case['title']}",
                 '经办': base_case['author'], '建立时间': base_case['created_at']},
                {'角色': '新批（月底盘点）', '档案': f"#{target_case['id']} {target_case['title']}",
                 '经办': target_case['author'], '建立时间': target_case['created_at']},
            ]},
            {'title': '补做核对材料', 'rows': row['backfill_runs'] or [
                {'case_id': '无', 'run_id': '无', 'reason': '两批巡检材料齐全，未触发补做'}]},
            {'title': '号段核对结果（已核实优先，待核置后）', 'rows': segment_rows},
            {'title': '差异明细', 'rows': difference_rows or [
                {'号段': '全部号段', '差异类型': '无差异', '曲谱编号': '',
                 '旧批谱名': '', '新批谱名': '', '旧批份数': '', '新批份数': ''}]},
            {'title': '跳过号段（不读谱名原文）', 'rows': skipped_rows or [
                {'号段': '无', '内容指纹': '', '旧批叶页': '', '新批叶页': '', '跳过原因': ''}]},
        ],
    }


def _segment_label(segment: dict) -> str:
    return f"{segment['range_start']}–{segment['range_end']}"
