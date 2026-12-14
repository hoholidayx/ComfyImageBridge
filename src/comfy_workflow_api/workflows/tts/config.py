"""Operator-only settings for the independent CPU voice lane; never parsed by the GPU worker's config loader."""
from dataclasses import dataclass
import os
from pathlib import Path


CPU_PROFILE = 'breeze2-cpu'
MAX_TEXT_CHARS = 4000
MAX_INSTRUCT_CHARS = 1000
MAX_SEED = 2**31 - 1


@dataclass(frozen=True)
class Config:
    cli_path: Path
    model_path: Path
    library_dirs: tuple[Path, ...] = ()
    threads: int = 4
    max_pending: int = 8
    max_text_chars: int = 2000
    max_instruct_chars: int = 600
    max_duration_seconds: int = 120
    timeout_seconds: int = 600
    retention_seconds: int = 86400
    max_results: int = 32
    scratch_on_tmpfs: bool = False

    @classmethod
    def parse(cls, raw, root):
        """A disabled section does no I/O. Invalid enabled settings disable only this lane at its caller."""
        if raw is None:
            return None
        if not isinstance(raw, dict) or type(raw.get('enabled', False)) is not bool:
            raise ValueError('tts.enabled must be a boolean')
        if not raw.get('enabled', False):
            return None
        limits = {'threads': 16, 'max_pending': 64, 'max_text_chars': MAX_TEXT_CHARS,
                  'max_instruct_chars': MAX_INSTRUCT_CHARS, 'max_duration_seconds': 180,
                  'timeout_seconds': 3600, 'retention_seconds': 31 * 86400, 'max_results': 256}
        if raw.keys() - ({'enabled', 'cli_path', 'model_path', 'library_dirs', 'scratch_on_tmpfs'} | limits.keys()):
            raise ValueError('Unrecognized setting in enabled tts section')
        on_tmpfs = raw.get('scratch_on_tmpfs', False)
        if type(on_tmpfs) is not bool:
            raise ValueError('tts.scratch_on_tmpfs must be a boolean')
        values = {'scratch_on_tmpfs': on_tmpfs}
        for name, maximum in limits.items():
            value = raw.get(name, getattr(cls, name))
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f'tts.{name} must be an integer from 1 to {maximum}')
            values[name] = value

        def resolve(value, field):
            if not isinstance(value, str) or not value.strip() or '\0' in value:
                raise ValueError(f'tts.{field} needs an operator-configured local path')
            try:
                return (Path(root) / Path(value).expanduser()).resolve(strict=True)
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError(f'tts.{field} path is unavailable') from exc

        cli = resolve(raw.get('cli_path'), 'cli_path')
        model = resolve(raw.get('model_path'), 'model_path')
        if not cli.is_file() or not os.access(cli, os.X_OK):
            raise ValueError('tts.cli_path must be an executable regular file')
        if not model.is_file() or not os.access(model, os.R_OK):
            raise ValueError('tts.model_path must be a readable regular file')
        dirs = raw.get('library_dirs', [])
        if not isinstance(dirs, list) or len(dirs) > 8:
            raise ValueError('tts.library_dirs must be a list of at most eight local directories')
        dirs = tuple(resolve(value, 'library_dirs') for value in dirs)
        if any(not path.is_dir() or os.pathsep in str(path) for path in dirs):
            raise ValueError('tts.library_dirs contains an invalid library directory')
        return cls(cli, model, dirs, **values)
