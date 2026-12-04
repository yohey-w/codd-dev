"""Implementation write records shared by feedback and test re-derivation."""

from __future__ import annotations

import hashlib
import json
import stat
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from codd.path_safety import project_relative_path


def _relative_spelling(root: Path, raw: str | Path) -> Path:
    path = Path(raw)
    return path.relative_to(root) if path.is_absolute() else path


def regular_project_file(root: Path, raw: str | Path) -> str | None:
    """Normalize an existing regular file path without crossing any symlink."""
    try:
        root = root.resolve()
        path = _relative_spelling(root, raw)
        current = root
        for part in path.parts[:-1]:
            if part == "..":
                if current == root:
                    return None
                current = current.parent
            else:
                current /= part
                if not stat.S_ISDIR(current.lstat().st_mode):
                    return None
        if path.name not in ("", ".."):
            current /= path.name
            if stat.S_ISREG(current.lstat().st_mode):
                return current.relative_to(root).as_posix()
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def task_fingerprint(task: Any, config: dict[str, Any]) -> str:
    from codd.greenfield.pipeline import _output_paths_for_task

    outputs = getattr(task, "output_paths", ()) or _output_paths_for_task(config, task)
    fields = (task.design_node, tuple(getattr(task, "expected_outputs", ()) or ()), tuple(outputs))
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


def collect_task_writes(root: Path, paths: Iterable[Path]) -> dict[str, bool]:
    """Map written destinations to whether the task wrote them through a direct path."""
    writes: dict[str, bool] = {}
    for path in paths:
        direct = regular_project_file(root, path)
        if direct is not None:
            writes[direct] = True
            continue
        try:
            resolved = project_relative_path(root, path)
        except RuntimeError:  # Older Python raises on a symlink loop.
            continue
        if resolved is not None and regular_project_file(root, resolved) is not None:
            # This write can disqualify another writer, but cannot confer ownership.
            writes.setdefault(resolved, False)
    return writes


def record_task_writes(
    record: dict[str, Any], task: Any, paths: Mapping[str, bool], config: dict[str, Any],
) -> None:
    if not paths:
        return
    files = set(paths)
    direct = {path for path, eligible in paths.items() if eligible}
    fingerprint = task_fingerprint(task, config)
    written = record.get("written_files")
    if not isinstance(written, dict):
        written = record["written_files"] = {}
    fingerprints = record.get("written_file_fingerprints")
    if not isinstance(fingerprints, dict):
        fingerprints = record["written_file_fingerprints"] = {}
    symlink_targets = record.get("written_file_symlink_targets")
    if not isinstance(symlink_targets, dict):
        symlink_targets = {}
    previous = written.get(task.task_id)
    if fingerprints.get(task.task_id) == fingerprint and isinstance(previous, list):
        previous_files = {path for path in previous if isinstance(path, str)}
        files.update(previous_files)
        previous_aliases = symlink_targets.get(task.task_id, ())
        if isinstance(previous_aliases, (list, tuple)):
            direct.update(previous_files.difference(path for path in previous_aliases if isinstance(path, str)))
    via_symlink = files - direct
    if via_symlink:
        symlink_targets[task.task_id] = sorted(via_symlink)
        record["written_file_symlink_targets"] = symlink_targets
    else:
        symlink_targets.pop(task.task_id, None)
    written[task.task_id] = sorted(files)
    fingerprints[task.task_id] = fingerprint


def _relative_roots(root: Path, paths: Iterable[str | Path]) -> tuple[Path, ...]:
    relative = []
    for path in paths:
        if not isinstance(path, (str, Path)) or not str(path).strip():
            continue
        try:
            spelling = _relative_spelling(root, path)
        except ValueError:
            continue
        if ".." not in spelling.parts:
            relative.append(spelling)
    return tuple(relative)


def recorded_test_writers(
    root: Path,
    tasks: list[Any],
    record: Mapping[str, Any],
    config: dict[str, Any],
    *,
    test_roots: Iterable[str | Path] | None = None,
    fallback_test_roots: Iterable[str | Path] = (),
) -> dict[str, str]:
    """Return candidate test owners backed by a current writer's record.

    Callers check declarations separately. Stale or removed writers cannot own
    a file, and an additional writer's record leaves ownership ambiguous.
    """
    from codd.greenfield.pipeline import _task_declares_no_authored_artifact
    from codd.languages.contract import resolve_language_profile
    from codd.languages.registry import UnknownLanguageError

    written = record.get("written_files")
    fingerprints = record.get("written_file_fingerprints")
    if not isinstance(written, Mapping) or not isinstance(fingerprints, Mapping):
        return {}
    symlink_targets = record.get("written_file_symlink_targets", {})
    if not isinstance(symlink_targets, Mapping):
        return {}

    try:
        profile = resolve_language_profile(config)
    except UnknownLanguageError:
        return {}
    scan = config.get("scan")
    scan = scan if isinstance(scan, Mapping) else {}
    test_sets = profile.layout.test_sets if profile else ()
    if test_roots is None:
        test_roots = scan.get("test_dirs") or [test_set.root for test_set in test_sets] or fallback_test_roots
    source_roots = scan.get("source_dirs")
    if not source_roots and profile:
        source_roots = [source_set.root.partition("/{")[0] for source_set in profile.layout.source_sets]
    root = root.resolve()
    tests = _relative_roots(root, test_roots) if isinstance(test_roots, (list, tuple)) else ()
    sources = _relative_roots(root, source_roots) if isinstance(source_roots, (list, tuple)) else ()
    colocated = {
        Path(test_set.root): test_set.file_globs for test_set in test_sets if test_set.colocated
    }

    def in_test_tree(rel: str) -> bool:
        path = Path(rel)
        for test_root in tests:
            if test_root not in path.parents:
                continue
            if test_root in colocated:
                if any(path.match(glob) or (glob.startswith("**/") and path.match(glob[3:]))
                       for glob in colocated[test_root]):
                    return True
            elif test_root.parts and not any(path.is_relative_to(source) for source in sources):
                return True
        return False

    current = {task.task_id: task for task in tasks}
    gate_ids = {
        task_id for task_id, task in current.items()
        if task_id in written and _task_declares_no_authored_artifact(task, config)
    }
    writers: dict[str, set[str]] = defaultdict(set)
    for task_id, files in written.items():
        if task_id in gate_ids or not isinstance(files, list):
            continue
        for raw in files:
            if not isinstance(raw, str):
                continue
            path = regular_project_file(root, raw)
            if path == raw and in_test_tree(raw):
                writers[raw].add(task_id)

    matching = {
        task_id for task_id in (written.keys() & current.keys()) - gate_ids
        if isinstance(fingerprints.get(task_id), str)
        and fingerprints[task_id] == task_fingerprint(current[task_id], config)
    }
    owners = {}
    for path, ids in writers.items():
        if len(ids) != 1:
            continue
        task_id = next(iter(ids))
        aliases = symlink_targets.get(task_id, ())
        if task_id in matching and isinstance(aliases, (list, tuple)) and path not in aliases:
            owners[path] = task_id
    return owners
