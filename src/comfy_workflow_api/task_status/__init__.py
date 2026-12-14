"""Task observations shared by the workflow adapters and local status readers."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
from typing import Literal


TERMINAL = frozenset(('completed', 'failed', 'cancelled', 'expired'))
FRESH_SECONDS = 15


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat() if seconds is not None else None


@dataclass(frozen=True)
class Estimate:
    min_seconds: int
    max_seconds: int
    source: str
    sample_count: int | None = None

    @classmethod
    def bounds(cls, low, high, source, count=None):
        if not all(type(n) in (int, float) and math.isfinite(n) for n in (low, high)) or not 0 <= low <= high:
            return None
        return cls(math.floor(low), math.ceil(high), source, count)


@dataclass(frozen=True)
class Progress:
    unit: str
    current: int | float
    total: int | float | None
    scope: str = 'phase'

    @classmethod
    def measured(cls, unit, current, total=None, scope='phase'):
        def valid(value):
            return type(value) in (int, float) and 0 <= value <= 2**53-1
        if not valid(current) or total is not None and (not valid(total) or total <= 0 or current > total):
            return None
        return cls(unit, current, total, scope)


@dataclass(frozen=True)
class QueuePosition:
    scope: Literal['bridge_gpu', 'comfyui', 'cpu', 'provider']
    ahead: int | None


@dataclass(frozen=True)
class Observation:
    """A timestamped backend fact; the job service owns its durable lifecycle."""
    phase: str
    observed: float
    progress: Progress | None = None
    phase_eta: Estimate | None = None
    task_eta: Estimate | None = None
    queue: QueuePosition | None = None
    reason_code: str | None = None

    def record(self):
        return asdict(self)
