"""Local maintenance for Pi media (Mini), Bridge (Windows) and speech logs (Studio).

Only terminal ledger entries authorize removal. No remote calls, starts or resubmits.
"""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from uuid import UUID

DAY = 86400
KEEP = 7 * DAY
LOG_SIZE = 8 * 1024**2
COPIES = 3
# Only namespaces actually written by the production adapters.
VIDEO = {
    'h3-omni-hybrid-v1': 'comfy-bridge-omni',
    'h3-omni-multiref-hybrid-v1': 'comfy-bridge-omni',
    'h3-dwd-fl2va-v1': 'comfy-bridge-dwd',
}


def valid_id(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def safe(path):
    # A junction inside an apparently local tree can lead to unrelated media.
    return not any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))


def entries(roots):
    """Only consider outstanding directories and files, not years of tombstones."""
    return {item.name.split('.')[0] for root in roots if safe(root) and root.is_dir()
            for item in root.iterdir() if valid_id(item.name.split('.')[0])}


@contextmanager
def database(path, apply):
    if not safe(path):
        raise ValueError('linked task database')
    with closing(sqlite3.connect(path.as_uri() + ('?mode=rw' if apply else '?mode=ro'),
                                 uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        yield db


class Sweep:
    def __init__(self, apply=False, before=None, protect=()):
        self.apply = apply
        self.now = time.time()
        if before is not None and not 0 < before <= self.now:
            raise ValueError('invalid historical cutoff')
        self.before = before
        self.expiry = before if before is not None else self.now - KEEP
        self.protect = set(protect)
        self.count = Counter()
        self.errors = []

    def attempt(self, name, fn, *args):
        try:
            fn(*args)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            # Do not include prompt text, URLs, paths or request bodies.
            self.errors.append([name, type(exc).__name__, getattr(exc, 'errno', None)])

    def remove(self, path, kind):
        if not safe(path):
            self.count['linked_skipped'] += 1
            return
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            self.count['foreign_skipped'] += 1
            return
        if self.apply:
            path.unlink()
        self.count[kind] += 1
        if kind.startswith('motion_'):
            self.count[kind + '_bytes'] += info.st_size
        self.count['bytes'] += info.st_size

    def files(self, folder, pattern, kind):
        if not safe(folder) or not folder.is_dir():
            return
        for p in folder.iterdir():
            if re.fullmatch(pattern, p.name, re.ASCII):
                self.remove(p, kind)
        if self.apply and not any(folder.iterdir()):
            folder.rmdir()

    def rotate(self, path):
        if not safe(path) or not path.is_file():
            return
        info = path.stat()
        if info.st_size < LOG_SIZE or info.st_nlink != 1:
            return
        if not self.apply:
            self.count['logs'] += 1
            return
        archives = [path.with_name(f'{path.name}.{i}') for i in range(1, COPIES+1)]
        if not all(safe(p) and (not p.exists() or (p.is_file() and p.stat().st_nlink == 1))
                   for p in archives):
            raise ValueError('unsafe archive')
        # The processes inherit append handles. Keep the active inode.
        temp = path.with_name(path.name + '.rotating')
        if not safe(temp) or (temp.exists() and temp.stat().st_nlink != 1):
            raise ValueError('unsafe log staging file')
        with path.open('a+b', buffering=0) as fp:
            fp.seek(-LOG_SIZE, os.SEEK_END)
            tail = fp.read(LOG_SIZE)
            if len(tail) != LOG_SIZE:
                raise OSError('concurrent rotation')
            with temp.open('wb') as archive:
                archive.write(tail)
                archive.flush()
                os.fsync(archive.fileno())
            for i in range(COPIES - 1, 0, -1):
                if archives[i-1].exists():
                    archives[i-1].replace(archives[i])
            temp.replace(archives[0])
            # Keep writes that arrived during fsync without letting a busy writer
            # postpone rotation indefinitely. Append mode preserves other writers.
            fp.seek(max(fp.tell(), os.fstat(fp.fileno()).st_size - LOG_SIZE))
            appended = fp.read(LOG_SIZE)
            fp.truncate(0)
            if appended:
                fp.write(appended)
            self.count['logs'] += 1

    def studio(self, home):
        self.rotate(home / 'workspace/tts-runtime/logs/speech.log')

    def pi(self, home):
        agent = home / '.pi/agent'
        for kind in ('image', 'video', 'tts'):
            folder = agent / f'pi-{kind}-generation'
            self.attempt(kind, self.plugin, home, folder, kind)
            self.attempt(kind + '-log', self.rotate, folder / 'background.log')
        self.attempt('dots-log', self.rotate, home / '.local/state/pi-dots/8787/service.log')

    def plugin(self, home, folder, kind):
        cfg = folder / 'config.json'
        if not cfg.is_file() or not safe(cfg):
            return
        bots = json.loads(cfg.read_bytes())['bots']
        roots = [home / '.orca/bots' / b for b in bots if re.fullmatch(r'[\w-]+', b)]
        dest = [p / 'scratch' / kind for p in roots]
        if kind == 'video':
            dest.extend(p / 'outputs/pi-video-generation' for p in roots)
        if kind == 'image':
            dest.append(home / 'Pictures/pi-image-generation')
        outstanding = json.dumps(sorted(entries([folder / 'inputs', *dest])))
        with database(folder / 'tasks.sqlite', self.apply) as db:
            if kind == 'image':
                rows = db.execute("""SELECT id,stage,outputFile,metadata,updatedAt,deliveredAt,
                        json_extract(request,'$.sync') AS sync FROM jobs
                        WHERE id IN (SELECT value FROM json_each(?))
                        AND owner IS NULL AND stage IN ('ready','failed')
                        AND (deliveredAt IS NOT NULL OR (stage='ready' AND json_extract(request,'$.sync')=1))""",
                                  (outstanding,))
            else:
                rows = db.execute("""SELECT id, data FROM tasks WHERE id IN (SELECT value FROM json_each(?))
                    AND owner IS NULL
                    AND json_extract(data,'$.stage')='done' AND json_extract(data,'$.delivered') IS NOT NULL
                    AND json_extract(data,'$.state') IN ('completed','failed','cancelled')""", (outstanding,))
            for row in rows.fetchall():
                self.attempt(kind, self.pi_job, row, folder, kind, dest)
            if kind == 'tts':
                # This cache is also the only copy of in-progress and review segments.
                # Only clear it between batches. Recheck while holding the writer lock.
                with db:
                    if self.apply:
                        db.execute('BEGIN IMMEDIATE')
                    if db.execute("""SELECT 1 FROM tasks WHERE plan IS NOT NULL OR owner IS NOT NULL
                        OR json_extract(data,'$.stage') IS NOT 'done'
                        OR json_extract(data,'$.finished') IS NULL
                        OR json_extract(data,'$.finished') > ? LIMIT 1""",
                                  (int((self.before or self.now)*1000),)).fetchone():
                        self.count['cache_busy'] += 1
                        return
                    count, size = db.execute('SELECT count(*),sum(length(wav)) FROM cache').fetchone()
                    if self.apply and count:
                        db.execute('DELETE FROM cache')
                    self.count['segments'] += count
                    self.count['cache_bytes'] += size or 0

    def pi_job(self, row, folder, kind, dest):
        key = row['id']
        if not valid_id(key) or key in self.protect:
            return
        if kind == 'image':
            stamp = row['deliveredAt'] or row['updatedAt']
            output = Path(row['outputFile'])
            owned = output.parent.parent in dest and output.parent.name == key and re.fullmatch(
                r'01\.(png|webp|jpe?g)', output.name)
            complete = row['stage'] == 'ready'
        else:
            t = json.loads(row['data'])
            stamp = t['delivered']
            output = Path(t['file'])
            owned = t['id'] == key and output.parent in dest and output.name == key + (
                '.mp4' if kind == 'video' else '.wav')
            complete = t['state'] == 'completed'
        if not owned or not stamp or not 0 < stamp/1000 <= (self.before or self.now):
            return
        if kind != 'tts':
            self.files(folder / 'inputs' / key, r'\d+\.(png|jpg|jpeg|webp)', kind + '_inputs')
        if kind == 'tts' and safe(output.parent):
            for part in output.parent.glob(key + '.part-*-*.wav'):
                if re.fullmatch(r'\.part-\d+-\d+\.wav', part.name[len(key):]):
                    self.remove(part, 'tts_reviews')
        if kind == 'video':
            self.remove(output.with_suffix('.mp4.part'), 'video_partial')
        if not complete or stamp/1000 > self.expiry:
            return
        self.remove(output, kind + '_originals')
        if kind == 'image':
            meta = json.loads(row['metadata'] or '{}')
            for i, record in enumerate(meta.get('additional', []), 2):
                if record.get('format') in ('png', 'jpg', 'jpeg', 'webp'):
                    self.remove(output.parent / f"{i:02}.{record['format']}", 'image_originals')
            if self.apply and safe(output.parent) and output.parent.is_dir() and not any(output.parent.iterdir()):
                output.parent.rmdir()

    def windows(self, bridge, comfy):
        self.data = bridge / 'data'
        self.inputs = comfy / 'runtime/ComfyUI_windows_portable/ComfyUI/input'
        self.outputs = comfy / 'output'
        if not all(safe(p) and p.is_dir() for p in (self.data, self.inputs, self.outputs)):
            raise ValueError('unexpected Bridge or ComfyUI roots')
        self.attempt('bridge-log', self.rotate, bridge / 'logs/bridge.log')
        self.attempt('comfy-log', self.rotate, self.data / 'windows-comfyui/startup.log')
        for video in (False, True):
            self.attempt('gateway' if video else 'image-jobs', self.bridge_jobs, video)

    def bridge_jobs(self, video):
        dbfile = self.data / ('gateway' if video else 'image-jobs') / 'jobs.sqlite3'
        with database(dbfile, self.apply) as db:
            # Expiry is committed before unlink. A crash leaves an expired tombstone
            # for the next pass, never a successful result pointing at a removed file.
            if video:
                roots = [self.data / 'omni-runs']
                for namespace in set(VIDEO.values()):
                    roots.extend([self.inputs / namespace, self.outputs / 'video' / namespace])
                query = """SELECT j.task_id,j.workflow,j.state,o.ended FROM jobs j
                    LEFT JOIN task_observations o USING(task_id)
                    WHERE j.state='completed' OR (j.state IN ('expired','failed','cancelled')
                        AND j.task_id IN (SELECT value FROM json_each(?)))"""
            else:
                roots = [self.data / 'runs', self.data / 'inputs', self.inputs / 'comfy-workflow-api',
                         self.outputs / 'comfy-workflow-api']
                query = """SELECT task_id,backend_id,state,ended FROM jobs
                           WHERE state='completed' OR (state IN ('expired','failed')
                               AND backend_id IN (SELECT value FROM json_each(?)))"""
            outstanding = json.dumps(sorted(entries(roots)))
            for row in db.execute(query, (outstanding,)).fetchall():
                self.attempt('video' if video else 'image', self.bridge_job, db, row, video)
            if self.apply and db.execute('PRAGMA auto_vacuum').fetchone()[0] == 2:
                db.execute('PRAGMA incremental_vacuum(512)').fetchall()

            if video and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='motion_chains'").fetchone():
                # Older sweepers skip the distinct Motion workflow ID. Old stock cutoffs never close an open chain.
                remaining = entries([self.data / 'motion-chains'])
                staged = entries([self.inputs / 'comfy-bridge-motion', self.outputs / 'video/comfy-bridge-motion'])
                query = """SELECT chain_id FROM motion_chains WHERE state='open'
                    OR chain_id IN (SELECT value FROM json_each(?))
                    OR chain_id IN (SELECT chain_id FROM motion_members WHERE task_id IN
                        (SELECT value FROM json_each(?) UNION SELECT value FROM json_each(?)))"""
                for row in db.execute(query, (json.dumps(sorted(remaining)), json.dumps(sorted(staged)), outstanding)).fetchall():
                    self.attempt('motion', self.motion_chain, db, row['chain_id'])

    def motion_chain(self, db, chain):
        if not valid_id(chain):
            raise ValueError('invalid motion chain')
        root = self.data / 'motion-chains' / chain
        if not safe(root):
            raise ValueError('linked motion chain')
        # The writer transaction races neither admission/bind nor creation of a download pin.
        with db:
            db.execute('BEGIN IMMEDIATE' if self.apply else 'BEGIN')
            record = db.execute('SELECT * FROM motion_chains WHERE chain_id=?', (chain,)).fetchone()
            rows = db.execute("""SELECT m.task_id,m.action,j.workflow,j.state,o.ended FROM motion_members m
                LEFT JOIN jobs j USING(task_id) LEFT JOIN task_observations o USING(task_id)
                WHERE chain_id=?""", (chain,)).fetchall()
            if (not rows or chain in self.protect or any(r['task_id'] in self.protect for r in rows)
                    or record['state'] not in ('open','closed','expired')):
                return
            busy = any(row['state'] not in ('completed','failed','cancelled','expired') for row in rows)
            release = not busy and (record['state'] != 'open' or
                                    record['activity'] + record['idle_seconds'] <= self.now)
            plans = []
            for row in rows:
                task = row['task_id']
                if not valid_id(task) or row['workflow'] != 'h3-omni-motion-v1':
                    raise ValueError('motion task mismatch')
                final = row['action'] == 'finalize'
                base = root / ('finals' if final else 'segments') / task
                scope = self.data / 'omni-runs' / task
                if not safe(base) or not safe(scope):
                    raise ValueError('linked motion directory')
                if ((scope / '.result-pinned').exists() or (base / '.result-pinned').exists()
                        or any(base.glob('.download-*'))):
                    self.count['motion_pinned'] += 1
                    return
                state = row['state']
                if state not in ('completed','failed','cancelled','expired'):
                    continue
                receipt = scope / 'receipt.json'
                if receipt.exists() and (not safe(receipt) or json.loads(receipt.read_bytes())['task_id'] != task):
                    raise ValueError('mismatched motion receipt')
                manifest = base / 'manifest.json'
                if manifest.exists():
                    if not safe(manifest):
                        raise ValueError('linked motion manifest')
                    doc = json.loads(manifest.read_bytes())
                    if doc['chain_id'] != chain or doc['task_id'] != task or doc['workflow'] != row['workflow']:
                        raise ValueError('mismatched motion manifest')
                elif state == 'completed':
                    raise ValueError('missing motion manifest')
                if state == 'completed':
                    clip = base / ('result.mp4' if final else 'clip.mp4')
                    if not safe(clip) or clip.stat().st_size != doc['result']['bytes']:
                        raise ValueError('missing motion video')
                    if not final and not release and not (base / 'av.safetensors').is_file():
                        raise ValueError('missing active motion latent')
                expired = state in ('failed','cancelled','expired')
                if release and state == 'completed' and row['ended'] and row['ended'] <= self.expiry:
                    expired = True
                plans.append((task, final, base, scope, expired, state))
            if release and record['state'] == 'open':
                self.count['motion_expired_chains'] += 1
                if self.apply:
                    db.execute("UPDATE motion_chains SET state='expired' WHERE chain_id=?", (chain,))
            if not release:
                self.count['motion_protected_chains'] += 1
            for task, _, _, _, expired, state in plans:
                if expired and state == 'completed':
                    self.count['motion_expired_results'] += 1
                    if self.apply:
                        db.execute("""UPDATE jobs SET state='expired',error_code='result_expired',result=NULL
                                      WHERE task_id=? AND state='completed'""", (task,))

        # Committed states + fixed filenames form the retry list after interruption.
        for task, final, base, scope, expired, state in plans:
            if not final:
                out = self.outputs / 'video/comfy-bridge-motion' / task
                self.files(self.inputs / 'comfy-bridge-motion' / task, r'[0-9a-f]{64}\.png', 'motion_staging')
                for folder in ('parent','latent'):
                    self.files(out / folder, r'clip_00001\.safetensors(?:\.tmp|\.part)?', 'motion_staging')
                self.files(out, r'clip_[\w-]+\.mp4', 'motion_staging')
                self.files(scope, r'[0-9a-f]{64}\.png|graph\.json|result\.mp4|receipt\.json|worker\.lock|resources\.json',
                           'motion_staging')
                if release or state in ('failed','cancelled'):
                    self.files(base, r'av\.safetensors(?:\.part)?|ref-\d+\.png(?:\.part)?', 'motion_latent')
            if expired:
                self.files(base, r'(?:result|clip|joining)\.mp4(?:\.part)?|concat\.txt|manifest\.json',
                           'motion_final' if final else 'motion_segment')
        if self.apply and release:
            for folder in (root / 'segments', root / 'finals', root):
                if safe(folder) and folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()

    def bridge_job(self, db, row, video):
        task, state = row['task_id'], row['state']
        key = task if video else row['backend_id']
        if task in self.protect or key in self.protect or not valid_id(task) or not valid_id(key):
            return
        if video and row['workflow'] not in VIDEO:
            return
        expired = state == 'expired'
        if not expired and (not row['ended'] or not 0 < row['ended'] <= (self.before or self.now)):
            return
        scope = self.data / ('omni-runs' if video else 'runs') / key
        if not safe(scope) or (scope / '.result-pinned').exists():
            return
        record = scope / ('receipt.json' if video else 'task.json')
        if record.exists() and (not safe(record) or json.loads(record.read_bytes())['task_id'] != key):
            raise ValueError('mismatched local receipt')
        if state == 'completed' and row['ended'] <= self.expiry:
            if self.apply:
                with db:
                    extra = '' if video else ',png=NULL'
                    changed = db.execute("UPDATE jobs SET state='expired',error_code='result_expired',"
                                         "result=NULL" + extra + " WHERE task_id=? AND state='completed'", (task,))
                    if not changed.rowcount:
                        return
            expired = True
            self.count['expired_video' if video else 'expired_image'] += 1
        if video:
            namespace = VIDEO[row['workflow']]
            if not expired and state == 'completed' and not (scope / 'result.mp4').is_file():
                self.count['missing_result'] += 1
                return
            media = r'[0-9a-f]{64}\.(png|mp4|wav)'
            self.files(self.inputs / namespace / key, media, 'comfy_inputs')
            self.files(self.outputs / 'video' / namespace / key, r'clip_[\w-]+\.mp4', 'comfy_outputs')
            self.files(scope, media + r'|graph\.json', 'video_staging')
            if expired or state != 'completed':
                self.remove(scope / 'result.mp4', 'video_originals')
                self.files(scope, r'(receipt|resources)\.json|worker\.lock', 'video_metadata')
        else:
            # Once committed, the PNG in the job DB is the download source.
            self.files(self.inputs / 'comfy-workflow-api' / key, r'\d+\.png', 'comfy_inputs')
            self.files(self.outputs / 'comfy-workflow-api' / key, r'image_\d+_?\.png', 'comfy_outputs')
            self.files(self.data / 'inputs' / key, r'\d+\.png', 'image_inputs')
            self.files(scope / 'outputs', r'\d+\.png', 'image_outputs')
            self.files(scope, r'(effective-request|history|original-request|prompt|request|result|sampling|'
                       r'source-workflow|submission|task|inputs|uploads)\.json|task\.log|\.result-discarded',
                       'image_metadata')


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('site', choices=['pi', 'windows', 'studio'])
    parser.add_argument('--apply', action='store_true', help='default is a read-only preview')
    parser.add_argument('--before', type=int, help='one-off historical purge, Unix seconds, never schedule this')
    parser.add_argument('--protect', action='append', default=[], type=UUID)
    args = parser.parse_args()
    sweep = Sweep(args.apply, args.before, map(str, args.protect))
    if args.site == 'pi':
        root = Path.home() / '.pi/agent'
        target = root / 'media-retention.json'
        sweep.attempt('pi', sweep.pi, Path.home())
    elif args.site == 'studio':
        logs = Path.home() / 'workspace/tts-runtime/logs'
        if not logs.is_dir() or not safe(logs):
            parser.error('unexpected Studio logs directory')
        target = logs / 'media-retention.json'
        sweep.attempt('speech-log', sweep.studio, Path.home())
    else:
        root = Path('E:/ComfyBridge')
        target = root / 'logs/media-retention.json'
        sweep.attempt('windows', sweep.windows, root, Path('E:/ComfyUI'))
    report = dict(at=int(sweep.now), site=args.site, apply=args.apply, before=args.before,
                  counts=sweep.count, errors=sweep.errors)
    text = json.dumps(report, ensure_ascii=False)
    if args.apply:
        temp = target.with_suffix('.tmp')
        if not safe(temp) or (temp.exists() and temp.stat().st_nlink != 1):
            raise ValueError('invalid status path')
        temp.write_text(text + '\n', encoding='utf-8')
        temp.replace(target)
    print(text)
    return 1 if sweep.errors else 0


if __name__ == '__main__':
    sys.exit(run())
