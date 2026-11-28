from enum import StrEnum


class Role(StrEnum):
    OPERATOR = 'operator'
    REVIEWER = 'reviewer'
    VIEWER = 'viewer'


class Status(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETE = 'complete'
    FAILED = 'failed'
    PAUSED = 'paused'


class SegmentStatus(StrEnum):
    PENDING = 'pending'
    VERIFIED = 'verified'
    SKIPPED = 'skipped'


class SegmentResult(StrEnum):
    SAME = 'same'
    SKIPPED = 'skipped'
    DIFFERENT = 'different'


class DifferenceKind(StrEnum):
    NEW = '新登'
    WITHDRAWN = '下架'
    TITLE = '谱名变化'
    COPIES = '份数变化'
