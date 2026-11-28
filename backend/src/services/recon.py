"""Month-end reconciliation between two inspected score catalog batches.

The two batches are rebuilt into B+ trees with the same engine as the single-batch
workflow. Their number ranges are cut into fixed-width number segments. Each
segment is first compared by a content digest: when the digest matches, the
segment is skipped without reading the score titles, even if the leaf page
boundaries differ. Only mismatching segments are opened record by record to
locate new registrations, withdrawals and title/copy changes.
"""

import hashlib

from .domain import _read_payload
from .score_tree import BPlusTree, Score
from ..constants.workflow import DifferenceKind, SegmentResult
from ..utils.encoding import canonical

SEGMENT_WIDTH_LIMITS = (1, 10_000)
BUDGET_LIMITS = (1, 10_000)
MAX_SEGMENTS = 100_000


class Material:
    """One inspected catalog batch: its rebuilt tree plus a flat record map."""

    def __init__(self, payload: dict):
        capacity, _first, _last, scores = _read_payload(payload)
        self.capacity = capacity
        self.tree = BPlusTree(capacity)
        for score in scores:
            self.tree.insert(score)
        self.pages, self.checks, self.height = self.tree.inspect(len(scores))
        self.records: dict[int, Score] = {score.number: score for score in scores}
        self.leaf_pages = [page['页号'] for page in self.pages if page['页类型'] == '叶页']

    def segment_scan(self, first: int, last: int) -> tuple[list[int], list[Score]]:
        """Return the leaf pages touched and the records covered by one segment."""
        result = self.tree.lookup(first, last)
        page_ids = [visit.page_id for visit in result.visits]
        return page_ids, [score for _page_id, score in result.matches]


def segment_digest(records: list[Score]) -> str:
    """Content fingerprint: identical number/title/copy sets produce identical digests."""
    body = [[score.number, score.title, score.available_copies] for score in
            sorted(records, key=lambda item: item.number)]
    return hashlib.sha256(canonical(body)).hexdigest()


def plan_segments(base: Material, target: Material, width: int) -> list[tuple[int, int, int]]:
    """Cut the union of both batches into fixed-width windows that hold a record.

    Returns ``(segment_index, range_start, range_end)`` triples. Empty windows are
    omitted so retries reproduce the exact same segment ordering.
    """
    occupied: set[int] = set(base.records) | set(target.records)
    if not occupied:
        return []
    lower, upper = min(occupied), max(occupied)
    plan = []
    index = 0
    cursor = lower - (lower % width)
    while cursor <= upper:
        window_end = cursor + width - 1
        if any(cursor <= number <= window_end for number in occupied):
            plan.append((index, max(cursor, lower), min(window_end, upper)))
        cursor += width
        index += 1
    if len(plan) > MAX_SEGMENTS:
        raise ValueError(f'号段数量 {len(plan)} 超过上限 {MAX_SEGMENTS}，请调大号段宽度')
    return plan


def compare_segment(base: Material, target: Material, first: int, last: int) -> dict:
    """Verify one number segment. Matching digests skip the score text entirely."""
    base_pages, base_rows = base.segment_scan(first, last)
    target_pages, target_rows = target.segment_scan(first, last)
    base_digest = segment_digest(base_rows)
    target_digest = segment_digest(target_rows)

    outcome = {
        'base_digest': base_digest,
        'target_digest': target_digest,
        'base_pages': base_pages,
        'target_pages': target_pages,
        'base_count': len(base_rows),
        'target_count': len(target_rows),
    }
    if base_digest == target_digest:
        outcome['result_kind'] = SegmentResult.SKIPPED.value
        outcome['differences'] = []
        return outcome

    differences = _diff_records(base_rows, target_rows)
    outcome['result_kind'] = SegmentResult.DIFFERENT.value
    outcome['differences'] = differences
    return outcome


def _diff_records(base_rows: list[Score], target_rows: list[Score]) -> list[dict]:
    base_map = {score.number: score for score in base_rows}
    target_map = {score.number: score for score in target_rows}
    differences: list[dict] = []
    for number in sorted(set(base_map) | set(target_map)):
        old = base_map.get(number)
        new = target_map.get(number)
        if old is None:
            differences.append({
                '差异类型': DifferenceKind.NEW.value, '曲谱编号': number,
                '旧批谱名': '', '新批谱名': new.title,
                '旧批份数': '', '新批份数': new.available_copies,
            })
            continue
        if new is None:
            differences.append({
                '差异类型': DifferenceKind.WITHDRAWN.value, '曲谱编号': number,
                '旧批谱名': old.title, '新批谱名': '',
                '旧批份数': old.available_copies, '新批份数': '',
            })
            continue
        if old.title != new.title:
            differences.append({
                '差异类型': DifferenceKind.TITLE.value, '曲谱编号': number,
                '旧批谱名': old.title, '新批谱名': new.title,
                '旧批份数': old.available_copies, '新批份数': new.available_copies,
            })
        if old.available_copies != new.available_copies:
            differences.append({
                '差异类型': DifferenceKind.COPIES.value, '曲谱编号': number,
                '旧批谱名': old.title, '新批谱名': new.title,
                '旧批份数': old.available_copies, '新批份数': new.available_copies,
            })
    return differences


def validate_form(form: dict) -> tuple[int, int | None]:
    if not isinstance(form, dict):
        raise ValueError('请提交对账参数对象')
    width = form.get('segment_width')
    if type(width) is not int or not SEGMENT_WIDTH_LIMITS[0] <= width <= SEGMENT_WIDTH_LIMITS[1]:
        raise ValueError(
            f'号段宽度必须为 {SEGMENT_WIDTH_LIMITS[0]} 至 {SEGMENT_WIDTH_LIMITS[1]} 之间的整数')
    budget = form.get('segment_budget')
    if budget is not None and (type(budget) is not int or
                               not BUDGET_LIMITS[0] <= budget <= BUDGET_LIMITS[1]):
        raise ValueError(f'每轮核对号段数必须为 {BUDGET_LIMITS[0]} 至 {BUDGET_LIMITS[1]} 之间的整数或留空')
    return width, budget
