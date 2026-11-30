"""Compatibility entry point for the system sleep coordinator."""
from .operations.power.cycle import abort, fail, finalize, main, pre, resume_owner, retry
from .operations.power.gate import (
    ANY_EPOCH, SleepPending, admission_epoch, admission_lock, assert_allowed, control, home, internal, status,
)

__all__ = [
    'ANY_EPOCH', 'SleepPending', 'abort', 'admission_epoch', 'admission_lock', 'assert_allowed', 'control',
    'fail', 'finalize', 'home', 'internal', 'main', 'pre', 'resume_owner', 'retry', 'status',
]


if __name__ == '__main__':
    raise SystemExit(main())
