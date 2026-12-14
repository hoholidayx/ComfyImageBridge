"""Publish and read the validated uni workflow used by jobs and render probes."""
import re
from pathlib import Path

from .compiler import CHATR_WORKFLOW, UNIFIED_WORKFLOW, WORKFLOWS, digest, topology
from .contract import DEFAULT_PRESET, default_preset
from ...metadata import backend_metadata
from ...storage import cleanup_lock, now, read_json, write_json


def _profile(preset):
    if preset == 'chatr':
        return Path('workflows/chatr'), CHATR_WORKFLOW
    return Path('workflows'), UNIFIED_WORKFLOW


def list_workflows(root, preset=DEFAULT_PRESET):
    folder, source = _profile(preset)
    manifest = root / folder / 'manifest.json'
    return {"registered": dict.fromkeys(WORKFLOWS, source),
            "snapshots": read_json(manifest) if manifest.exists() else {}, 'metadata': backend_metadata()}


def sync_workflows(backend):
    """Fetch explicitly; only accept the topology verified with these adapters."""
    folder, source = _profile(default_preset(backend.settings))
    supported = read_json(backend.root / folder / "supported.json")
    snapshot = backend.client.workflow(source)
    signature = topology(snapshot)
    if any(signature != supported[alias] for alias in WORKFLOWS):
        raise ValueError("Unsupported uni topology; existing snapshot retained")
    if source == CHATR_WORKFLOW:
        # Topology ignores literal weights and widget values. Reject a changed profile before publication.
        from .compiler import compile_graph
        compile_graph('qwen-image-2.1-t2i', snapshot, {
            'prompt': 'cube', 'preset': 'chatr', 'output_size': {'mode': 'explicit', 'width': 1024, 'height': 1024}})
    sha = digest(snapshot)
    relative = folder / "snapshots" / sha / source
    manifest_path = backend.root / folder / "manifest.json"
    with cleanup_lock(backend.data):
        manifest = read_json(manifest_path) if manifest_path.exists() else {}
        current = backend.root / relative
        write_json(current, snapshot)
        if set(manifest) != set(WORKFLOWS) or any(
            (item.get("source"), item.get("path"), item.get("sha256"), item.get("topology")) !=
            (source, relative.as_posix(), sha, signature) for item in manifest.values()
        ):
            entry = {"source": source, "path": relative.as_posix(), "sha256": sha,
                     "topology": signature, "synced_at": now()}
            manifest = dict.fromkeys(WORKFLOWS, entry)
            write_json(manifest_path, manifest)
        _retire_snapshots(current)
    return manifest


def _retire_snapshots(current):
    for directory in current.parent.parent.iterdir():
        if directory.is_symlink() or not directory.is_dir() or directory == current.parent:
            continue
        if directory.name in WORKFLOWS:
            for legacy in directory.glob('*.json'):
                if re.fullmatch('[0-9a-f]{64}', legacy.stem):
                    legacy.unlink()
        elif re.fullmatch('[0-9a-f]{64}', directory.name):
            (directory / current.name).unlink(missing_ok=True)
        else:
            continue
        if not any(directory.iterdir()):
            directory.rmdir()


def read_snapshot(root, data, alias, preset=DEFAULT_PRESET):
    folder, source = _profile(preset)
    if alias not in WORKFLOWS:
        raise ValueError(f"Unknown workflow: {alias}")

    def read_current():
        manifest = read_json(root / folder / "manifest.json")[alias]
        sha = manifest['sha256']
        expected = folder / "snapshots" / sha / source
        if (not re.fullmatch('[0-9a-f]{64}', sha) or manifest['source'] != source
                or manifest['path'] != expected.as_posix()):
            raise ValueError("Snapshot manifest does not match the selected UNI profile")
        return read_json(root / manifest["path"]), manifest

    try:
        snapshot, manifest = read_current()
    except FileNotFoundError:
        # A concurrent sync can retire the version selected by the first manifest read.
        with cleanup_lock(data):
            snapshot, manifest = read_current()
    supported = read_json(root / folder / "supported.json")
    if (digest(snapshot) != manifest["sha256"] or manifest["topology"] != supported[alias]
            or topology(snapshot) != supported[alias]):
        raise ValueError("Snapshot integrity or topology check failed; sync or update adapter explicitly")
    return snapshot, manifest
