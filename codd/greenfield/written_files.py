"""Implementation write records shared by feedback and test re-derivation."""

from __future__ import annotations

import hashlib
import json
import stat
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, TypedDict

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


class FileWrite(TypedDict):
    sha256: str
    via_symlink: bool


def file_write(data: bytes, *, via_symlink: bool = False) -> FileWrite:
    return {"sha256": hashlib.sha256(data).hexdigest(), "via_symlink": via_symlink}


def _read_file(root: Path, path: str) -> bytes | None:
    try:
        return (root / path).read_bytes()
    except OSError:
        return None


def _resolved_relative(root: Path, path: str | Path) -> str | None:
    try:
        return project_relative_path(root, path)
    except RuntimeError:  # Older Python raises on a symlink loop.
        return None


def collect_task_writes(root: Path, paths: Iterable[Path]) -> dict[str, FileWrite]:
    """Capture content at the end of a task, before the next task can overwrite it."""
    writes: dict[str, FileWrite] = {}
    for path in paths:
        direct = regular_project_file(root, path)
        resolved = direct or _resolved_relative(root, path)
        if resolved is None or (direct is None and regular_project_file(root, resolved) is None):
            continue
        if (data := _read_file(root, resolved)) is not None:
            # Alias writes can disqualify another writer, but confer no ownership.
            writes[resolved] = file_write(data, via_symlink=direct is None)
    return writes


def record_task_writes(
    record: dict[str, Any], task: Any, paths: Mapping[str, FileWrite], config: dict[str, Any],
) -> None:
    if not paths:
        return
    fingerprint = task_fingerprint(task, config)
    written = record.get("written_files")
    if not isinstance(written, dict):
        written = record["written_files"] = {}
    files = written.get(task.task_id)
    if not isinstance(files, dict):
        files = written[task.task_id] = {}
    # Reusing an ID does not erase evidence about the files its previous task wrote.
    files.update({path: {**write, "task_fingerprint": fingerprint} for path, write in paths.items()})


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
    snapshot: Mapping[str, bytes] | None = None,
) -> dict[str, str]:
    """Return candidate test owners backed by a current writer's record.

    Callers check declarations separately. Multiple writers remain ambiguous.
    A sole writer must match both the current task and the file's current bytes.
    """
    from codd.greenfield.pipeline import _task_declares_no_authored_artifact
    from codd.languages.contract import resolve_language_profile
    from codd.languages.registry import UnknownLanguageError
    from codd.project_types import _normalize_dirs

    written = record.get("written_files")
    if not isinstance(written, Mapping):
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
    source_spellings = _relative_roots(root, source_roots) if isinstance(source_roots, (list, tuple)) else ()
    # Placement collapses parent steps before the filesystem follows links.
    sources = set(source_spellings)
    for spelling in (*source_spellings, *_normalize_dirs(source_roots)):
        if (resolved := _resolved_relative(root, spelling)) is not None:
            sources.add(Path(resolved))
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

    current = {task.task_id: task for task in tasks if isinstance(written.get(task.task_id), Mapping)}
    fingerprints = {task_id: task_fingerprint(task, config) for task_id, task in current.items()}
    gates = {
        task_id for task_id, task in current.items() if _task_declares_no_authored_artifact(task, config)
    }
    writers: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    for task_id, files in written.items():
        if not isinstance(files, Mapping):
            continue
        for path, write in files.items():
            if not isinstance(path, str) or not isinstance(write, Mapping):
                continue
            fingerprint = write.get("task_fingerprint")
            if task_id in gates and fingerprint == fingerprints[task_id]:
                continue  # A reused ID may still carry an earlier, authored write.
            if isinstance(fingerprint, str) and isinstance(write.get("sha256"), str) and in_test_tree(path):
                writers[path].append((task_id, write))

    owners = {}
    for path, entries in writers.items():
        if len(entries) != 1:
            continue
        task_id, write = entries[0]
        if (write["task_fingerprint"] != fingerprints.get(task_id)
                or write.get("via_symlink") is not False
                or regular_project_file(root, path) != path):
            continue
        data = snapshot.get(path) if snapshot is not None else _read_file(root, path)
        if data is not None and write["sha256"] == hashlib.sha256(data).hexdigest():
            owners[path] = task_id
    return owners
