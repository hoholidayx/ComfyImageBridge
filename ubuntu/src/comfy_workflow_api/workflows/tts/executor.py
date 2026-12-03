"""One CPU-only audio.cpp request, isolated from ComfyUI, caller sessions and service logs."""
import json
import os
from pathlib import Path
import resource
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from uuid import UUID


class RenderError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


# A small POSIX supervisor is launched as a separate process, NOT a preexec_fn in
# the threaded worker. It alone owns/reaps the CLI group and watches the worker's
# private anonymous pipe. Even SIGKILL of the Bridge worker closes the pipe.
_CLI_ERROR, _TIMEOUT, _STOPPED, _INVALID = 31, 32, 33, 34
_POLL = .08
# v0.9.3 materializes the GGUF's tokenizer.json (about 32 MiB) in TMPDIR.
# The WAV itself has a separate, much smaller validation limit.
_CLI_TEMP_FILE_LIMIT = 64 * 1024 * 1024


def _supervise(timeout, file_limit, command):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    cap = min(v for v in (file_limit, soft, hard) if v != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return _TIMEOUT
                if select.select([sys.stdin], [], [], min(_POLL, left))[0]:
                    return _STOPPED
                if hasattr(os, 'waitid'):
                    # On Linux keep an exited leader as a zombie until its whole
                    # group is cleaned; even an unexpectedly forked child cannot
                    # outlive a successful or failed CLI. Its PGID cannot be reused.
                    exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    if exited is None or not exited.si_pid:
                        continue
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    code = process.wait()
                else:
                    code = process.poll()  # macOS offline test path; CLI is not a daemon.
                if code is not None:
                    return 0 if code == 0 else _INVALID if code == -signal.SIGXFSZ else _CLI_ERROR
        finally:
            if process.returncode is None:
                # Unreaped leader still reserves this PID, hence no unrelated
                # group can reuse it. Children of a stalled CLI are killed too.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()


def _read_output(path, limit, duration):
    from .audio import audio_metadata

    try:
        # Reject symlinks, devices, FIFOs and oversized/truncated output before
        # accepting any bytes; opening a FIFO must never stall the CPU lane.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
                raise ValueError
            data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError
        audio_metadata(data, max_seconds=duration)
        return data
    except (OSError, ValueError) as exc:
        raise RenderError('output_invalid') from exc


class BreezeCPU:
    def __init__(self, config):
        self.config = config

    def render(self, request, scratch, stop, *, observe=None):
        from .config import MAX_SEED

        cfg = self.config
        task = request['task_id']
        seed = request['seed']
        if str(UUID(task)) != task or type(seed) is not int or not 0 <= seed <= MAX_SEED:
            raise ValueError('Invalid internal TTS task identity or seed')
        if stop.is_set():
            raise RenderError('tts_interrupted')
        item = {'id': task, 'text': request['text'], 'seed': seed}
        if request.get('instruct'):
            item['options'] = {'instruct': request['instruct']}
        # Private temp files (rather than --text/--request-option in ps, stdout
        # or stderr). v0.9.3 app/cli/batch.cpp + request.cpp read this format.
        with tempfile.TemporaryDirectory(dir=scratch, prefix='breeze-') as raw_dir:
            work = Path(raw_dir).resolve()
            manifest = work / 'request.json'
            with os.fdopen(os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           'w', encoding='utf-8') as stream:
                json.dump({'requests': [item]}, stream, ensure_ascii=False)
            out = work / 'out'
            out.mkdir(mode=0o700)
            args = [str(cfg.cli_path), '--task', 'tts', '--family', 'breeze_tts', '--model', str(cfg.model_path),
                    '--backend', 'cpu', '--threads', str(cfg.threads), '--request-sequence', str(manifest),
                    '--out-dir', str(out), '--out-format', 'pcm16']
            # PCM16 mono at 24 kHz + limited RIFF headers. Check this narrower
            # bound before reading the WAV; the CLI may also unpack model assets.
            limit = cfg.max_duration_seconds * 48000 + 65536
            env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'TMPDIR': str(work), 'HOME': str(work),
                   'OMP_NUM_THREADS': str(cfg.threads), 'OPENBLAS_NUM_THREADS': str(cfg.threads),
                   'ROCR_VISIBLE_DEVICES': '', 'HIP_VISIBLE_DEVICES': '', 'CUDA_VISIBLE_DEVICES': ''}
            if cfg.library_dirs:
                env['LD_LIBRARY_PATH'] = os.pathsep.join(map(str, cfg.library_dirs))
            # -I -S: stdlib only; no user/site hooks. Nothing from a client's
            # environment (credentials, backend overrides, LD_PRELOAD) crosses.
            supervisor = [sys.executable, '-I', '-S', str(Path(__file__).resolve()),
                          str(cfg.timeout_seconds), str(_CLI_TEMP_FILE_LIMIT), *args]
            try:
                with subprocess.Popen(supervisor, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, cwd=work, env=env,
                                      start_new_session=True, umask=0o077) as process:
                    try:
                        next_heartbeat = 0
                        while process.poll() is None and not stop.wait(_POLL):
                            now = time.monotonic()
                            if observe is not None and now >= next_heartbeat:
                                observe('synthesizing')
                                next_heartbeat = now + 5
                    finally:
                        process.stdin.close()  # EOF: cancel and reap the group even on worker teardown.
                    code = process.wait()
            except OSError as exc:
                raise RenderError('tts_cli_failed') from exc
            if code != 0 or stop.is_set():
                raise RenderError('tts_interrupted' if stop.is_set() or code == _STOPPED else
                                  'tts_timeout' if code == _TIMEOUT else
                                  'output_invalid' if code == _INVALID else 'tts_cli_failed')
            if observe is not None:
                observe('verifying')
            return _read_output(out / (task + '.wav'), limit, cfg.max_duration_seconds)


if __name__ == '__main__':
    # Internal supervisor only. Operator supplies paths, never the MCP client.
    raise SystemExit(_supervise(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]))
