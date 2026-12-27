"""Separate host sleep protection (all lanes) from GPU startup demand (GPU queues only)."""
from contextlib import closing, contextmanager, ExitStack
import sqlite3

from .backend import BackendUnavailable
from .storage import is_job_id, read_json
from .workflows.video import RUN_DIRECTORY


@contextmanager
def _databases(data, *, native=True, reserve=False):
    # Always acquire image then native. Existing writers touch just one database.
    with ExitStack() as stack:
        stores = {}
        names = ('image-jobs', 'gateway') if native else ('image-jobs',)
        mode = 'rw' if reserve else 'ro'
        for name in names:
            path = data / name / 'jobs.sqlite3'
            try:
                path.stat()
            except FileNotFoundError:
                continue
            db = stack.enter_context(closing(sqlite3.connect(
                path.resolve().as_uri() + '?mode=' + mode, uri=True, timeout=1)))
            if reserve:
                # Serialize the final launch decision with cancellations and expiry even in WAL mode.
                db.execute('BEGIN IMMEDIATE')
            stores[name] = db
        yield stores


def _gpu_busy(stores):
    images = stores.get('image-jobs')
    if images is not None and images.execute(
        """SELECT 1 FROM jobs WHERE next_check IS NOT NULL AND state IN
           ('pending','submitting','queued','running','submission_uncertain') LIMIT 1"""
    ).fetchone():
        return True
    native = stores.get('gateway')
    if native is not None and native.execute(
        """SELECT 1 FROM jobs WHERE state IN
           ('queued','dispatching','submitted','running','collecting') LIMIT 1"""
    ).fetchone():
        return True
    return False


@contextmanager
def gpu_queues_busy(data, *, native, reserve=False):
    """Require all configured databases and optionally exclude new writers until stop."""
    with _databases(data, native=native, reserve=reserve) as stores:
        if 'image-jobs' not in stores or (native and 'gateway' not in stores):
            raise OSError('Missing Bridge queue database')
        yield _gpu_busy(stores) or bool(native and stores['gateway'].execute(
            "SELECT 1 FROM jobs WHERE state='unknown' LIMIT 1").fetchone())


def protects_work(data):
    """Work before, during or immediately after backend handoff protects idle sleep."""
    try:
        with _databases(data) as stores:
            if _gpu_busy(stores):
                return True
        # Written before CPU acceptance commits; removed after the last terminal
        # commit. Do not query an optional speech database from the GPU monitor.
        try:
            (data / 'tts-jobs/work.pending').stat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        except PermissionError:
            return True  # Cannot disprove active work; don't fail the GPU monitor.
        return True
    except (OSError, sqlite3.Error) as exc:
        raise BackendUnavailable('Bridge task queues could not be inspected') from exc


@contextmanager
def startup_demand(data, *, native=True, reserve=False):
    """Newest request that still needs a backend, including a worker claim before POST."""
    with _databases(data, native=native, reserve=reserve) as stores:
        times = []
        if 'image-jobs' in stores:
            times.append(stores['image-jobs'].execute(
                """SELECT max(created) FROM jobs WHERE state IN ('pending','submitting')
                   AND prompt_id IS NULL AND next_check IS NOT NULL"""
            ).fetchone()[0])
        if 'gateway' in stores:
            db = stores['gateway']
            times.append(db.execute("SELECT max(created) FROM jobs WHERE state='queued'").fetchone()[0])
            for task, created in db.execute("SELECT task_id, created FROM jobs WHERE state='dispatching'"):
                if not is_job_id(task):
                    continue
                try:
                    receipt = read_json(data / RUN_DIRECTORY / task / 'receipt.json')
                except FileNotFoundError:
                    receipt = {}  # The worker claimed this row before staging its runner.
                except (OSError, ValueError):
                    continue  # No evidence that this particular claim still needs a backend.
                if (isinstance(receipt, dict) and not receipt.get('prompt_id')
                        and receipt.get('state') in (None, 'staged', 'deferred')):
                    times.append(created)
        yield max((created for created in times if created is not None), default=None)
