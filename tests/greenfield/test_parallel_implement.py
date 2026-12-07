"""Parallel greenfield tests driven by an executable with deterministic responses."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

import pytest
import yaml

from codd.cli import CoddCLIError
from codd.greenfield import parallel_implement, pipeline
from codd.greenfield.parallel_implement import ParallelImplement

@pytest.fixture(scope="module")
def requires_bwrap(tmp_path_factory):
    _, reason = parallel_implement._probe_sandbox(tmp_path_factory.mktemp("bwrap-probe"))
    if reason:
        pytest.skip(reason)


ENGINE = r"""
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

prompt = sys.stdin.read()
root = Path.cwd()
cfg = json.loads(Path("fixture.json").read_text())
mounts = Path("/proc/self/mountinfo")
scratch = next((
    path for line in (mounts.read_text().splitlines() if mounts.is_file() else ())
    if (path := Path(line.split()[4])).name == "scratch"
    and path.parent.parent.name.startswith("codd-implement-")
), None)
worker = scratch is not None

if prompt.startswith("You are an implementation depth deriver"):
    assert not worker
    print(json.dumps({"steps": [{
        "id": "cover_contract",
        "kind": "verification",
        "rationale": "Cover the contract.",
        "expected_outputs": [],
    }]}))
    sys.exit(0)

if prompt.startswith("You are a best-practice augmenter"):
    assert not worker
    print(json.dumps({"steps": [{
        "id": "check_boundary",
        "kind": "verification",
        "rationale": "Check the boundary condition.",
        "expected_outputs": [],
        "inferred": True,
        "confidence": 0.9,
        "best_practice_category": "boundary",
    }]}))
    sys.exit(0)

task = re.search(r"^- Task: (\w+)$", prompt, re.M)[1]
output = Path("checks") / (task + ".py")
case = cfg["case"]
if case == "source_overlap" and task == "first":
    output = Path("src/parallel_fixture/test_runtime.py")
start = time.monotonic()
if case == "overlap":
    time.sleep(0.45)
if case == "external_io":
    (Path.home() / task).write_text(task)
    with tempfile.NamedTemporaryFile(prefix=task, mode="w", delete=False) as stream:
        assert Path(stream.name).parent == Path(os.environ["TMPDIR"])
        stream.write(task)
if case == "project_files":
    tracked = subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0")
    for name, content in cfg["files"].items():
        assert name in tracked
        assert Path(name).read_text() == content
if case == "failure" and task == "second":
    time.sleep(0.7)
    sys.exit("scripted command failure")
if case == "failed_write" and task == "second":
    output.write_text("PARTIAL = True\n")
    sys.exit("scripted command failure after writing")
if case == "needs_first" and task == "second" and not Path("checks/first.py").is_file():
    output = Path("checks/incomplete_second.py")
if case == "git_metadata":
    assert subprocess.check_output(["git", "config", "--local", "--get", "fixture.marker"]).strip() == b"local"
    assert b"S tracked.txt\n" in subprocess.check_output(["git", "ls-files", "-v"])
    if worker:
        Path(".git/hooks/pre-commit").write_text("changed in copy")
        subprocess.run(["git", "hash-object", "-w", "--stdin"], input=b"only in copy", check=True)
if case == "processes":
    subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", cfg["marker"] + "-grandchild"],
        start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(60)
if case == "isolation":
    assert worker
    assert Path("local-environment/state").read_text() == "original"
    Path("local-environment/state").write_text(task)
    Path("ordinary.txt").write_text(task)
    link = Path("linked-main/state")
    assert link.read_text() == task
    link.write_text("via-link")
    assert Path("local-environment/state").read_text() == "via-link"
    assert not list(scratch.parent.parent.glob("*/project"))
    for index in range(3):
        sibling = scratch.parent.parent / ("task-" + str(index))
        if sibling == scratch.parent:
            continue
        try:
            (sibling / "project" / "local-environment/state").write_text(task)
        except OSError:
            pass
        else:
            raise AssertionError("escaped to sibling")

if case == "cache" and task == "second" and worker:
    cache = next(Path(".codd/derived_impl_steps").glob("*.yaml"))
    cache.write_text(cache.read_text() + "\n# divergent worker cache\n")

if case == "retry" and task == "first" and "Author the missing declared deliverable" not in prompt:
    print("=== FILE: settings.toml ===\nvalue = 1")
    sys.exit(0)

content = f"RESULT = {task!r}"
if case == "prompt":
    prompt = prompt.replace(str(root), "<root>")
    content = f"PROMPT = {base64.b64encode(prompt.encode()).decode()!r}"
if case == "overlap":
    content = f"WINDOW = {(start, time.monotonic(), worker)!r}"
if case in {"extra", "collision", "cache", "interrupt"} and task == "third":
    content += f"\nSECOND_EXISTS = {Path('checks/second.py').is_file()!r}"

if cfg["disk"]:
    output.write_text(content + "\n")
    assert subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True).stdout == b"true\n"
else:
    print(f"=== FILE: {output} ===\n{content}")
if task == "second" and case == "extra":
    print("=== FILE: checks/outside.py ===\nEXTRA = True")
if task == "second" and case == "failed_declaration":
    print("=== FILE: settings.toml ===\nextra = true")
if task == "second" and case == "collision":
    print("=== FILE: checks/first.py ===\nOVERWRITTEN = True")
"""


def _fixture(tmp, concurrency, case="prompt", *, disk=False, depends_on=False, augment=False,
             names=("first", "second", "third")):
    root = tmp / "project"
    root.mkdir(parents=True)
    engine = tmp / ("fake-codex" if disk else "fake-engine")
    engine.write_text(f"#!{sys.executable}\n{ENGINE}", encoding="utf-8")
    engine.chmod(0o755)
    cfg = {
        "project": {"language": "python", "name": "parallel-fixture"},
        "ai_command": shlex.quote(str(engine)),
        "ai": {"usage_log": ".codd/usage.jsonl"},
        "greenfield": {"implement_concurrency": concurrency, "coverage_gate": False},
        "scan": {"test_dirs": ["checks"]},
        "implement": {
            "implement_oracle": False, "no_usable_file_retries": 0,
            "root_artifact_patterns": ["settings.toml"],
        },
    }
    if augment:
        cfg["ai_commands"] = {"best_practice_augment": cfg["ai_command"]}
    (root / "codd").mkdir()
    (root / "codd/codd.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (root / "fixture.json").write_text(json.dumps({
        "case": case, "disk": disk, "marker": tmp.name if case in {"isolation", "processes"} else "fixture",
    }), encoding="utf-8")
    (root / "docs/design").mkdir(parents=True)
    (root / "checks").mkdir()
    refs, tasks = [], []
    for name in names:
        ref = f"docs/design/{name}.md"
        refs.append(ref)
        fields = {"node_id": f"design:{name}", "type": "design"}
        if depends_on and name == "second":
            fields["depends_on"] = [{"id": "design:first"}]
        (root / ref).write_text(f"---\n{yaml.safe_dump({'codd': fields})}---\n\n# {name}\n", encoding="utf-8")
        tasks.append({
            "id": name, "title": name, "description": "Cover the declared behavior.",
            "source_design_doc": ref, "v_model_layer": "detailed",
            "dependencies": [], "expected_outputs": [f"checks/{name}.py"], "approved": True,
        })
    bundle = root / ".codd/derived_tasks/fixture.yaml"
    bundle.parent.mkdir(parents=True)
    bundle.write_text(yaml.safe_dump({
        "provider_id": "fixture", "cache_key": "test", "design_doc_sha": "test",
        "prompt_template_sha": "test", "generated_at": "test", "design_docs": refs, "tasks": tasks,
    }), encoding="utf-8")
    if disk:
        subprocess.run(["git", "init", "--quiet", "--template="], cwd=root, check=True)
        (root / ".gitignore").write_text(".codd/\n", encoding="utf-8")
        (root / "checks/first.py").write_text("INITIAL = True\n", encoding="utf-8")
        subprocess.run(["git", "add", "--", "checks/first.py"], cwd=root, check=True)
    return root, bundle


def _stage(root, *, resume=False, owner=None, echo=None):
    owner = owner or pipeline.GreenfieldPipeline(echo=echo or (lambda _message: None))
    options = owner._resolve_options(root)
    session = pipeline.load_session(root) if resume else pipeline.new_session(options)
    assert session is not None
    for name in pipeline.STAGES:
        if name != "implement":
            session["stages"][name]["status"] = pipeline.STATUS_DONE
    owner._session_ref = session
    record = session["stages"]["implement"]
    if not resume:
        pipeline.save_session(root, session)
    owner._stage_implement(root, record, options)
    return record


def _outputs(root):
    return {file.relative_to(root).as_posix(): file.read_bytes() for file in (root / "checks").glob("*.py")}


def _project_artifacts(root):
    internal = {".codd", ".git", "codd"}
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.relative_to(root).parts[0] not in internal and path.is_file()
    }


def _completed(log):
    return [
        match[1] for line in log
        if (match := re.match(r"\[greenfield\] implement (\w+): \d+ file\(s\)", line))
    ]


def _copies(monkeypatch):
    original = parallel_implement._copy_project
    seen = []

    def capture(root, destination):
        seen.append(destination)
        original(root, destination)

    monkeypatch.setattr(parallel_implement, "_copy_project", capture)
    return seen


def _update_yaml(path, edit):
    data = yaml.safe_load(path.read_bytes())
    edit(data)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _codd_records(root):
    directory = root / ".codd"
    steps = {}
    for path in sorted((directory / "derived_impl_steps").glob("*.yaml")):
        record = yaml.safe_load(path.read_bytes())
        record.pop("generated_at", None)
        for step in record["steps"]:
            step.pop("generated_at", None)
        steps[path.name] = record
    assert steps
    usage = [json.loads(line) for line in (directory / "usage.jsonl").read_text().splitlines()]
    for event in usage:
        event.pop("timestamp", None)
        event.pop("seconds", None)
    implement = pipeline.load_session(root)["stages"]["implement"]
    return {
        "steps": steps,
        "written_files": implement["written_files"],
        "units": list(implement["units"].items()),
        "audit": (directory / "audit/reference_resolution.jsonl").read_bytes(),
        "usage": usage,
    }


@pytest.mark.usefixtures("requires_bwrap")
@pytest.mark.parametrize("disk", [False, True], ids=["stdout", "file-writing"])
def test_y1_serial_and_parallel_tasks_have_identical_outputs_evidence_order_and_prompts(tmp_path, monkeypatch, disk):
    # Use the same absolute workspace for the raw prompt hashes in the usage log.
    fixture = tmp_path / "fixture"
    serial, _ = _fixture(fixture, 1, disk=disk)
    copies = _copies(monkeypatch)
    serial_log, parallel_log = [], []
    one = _stage(serial, echo=serial_log.append)
    serial_records = _codd_records(serial)
    fixture.rename(tmp_path / "serial")
    serial = tmp_path / "serial/project"
    parallel, _ = _fixture(fixture, 3, disk=disk)
    assert copies == []
    three = _stage(parallel, echo=parallel_log.append)
    assert len(copies) == 3 and all(not path.exists() for path in copies)
    assert _project_artifacts(serial) == _project_artifacts(parallel)  # Includes the normalized prompts.
    assert one["written_files"] == three["written_files"]
    assert _completed(serial_log) == _completed(parallel_log) == ["first", "second", "third"]
    serial_dag, parallel_dag = [json.loads((root / ".codd/dag.json").read_bytes()) for root in (serial, parallel)]
    for dag in (serial_dag, parallel_dag):
        del dag["built_at"]
    assert serial_dag == parallel_dag
    assert serial_records == _codd_records(parallel)
    assert [event["route"] for event in serial_records["usage"]] == [
        "adapter_subprocess", "file_writing" if disk else "subprocess",
    ] * 3
    assert any("parallel timing:" in line for line in parallel_log)


@pytest.mark.usefixtures("requires_bwrap")
def test_y2_fake_engine_invocations_overlap_only_in_the_parallel_run(tmp_path):
    import ast

    for concurrency in (1, 3):
        root, _ = _fixture(tmp_path / str(concurrency), concurrency, "overlap")
        _stage(root)
        windows = [ast.literal_eval(re.search(rb"WINDOW = (.+)", body)[1].decode())
                   for body in _outputs(root).values()]
        assert len(windows) == 3
        peak = max(sum(start <= onset < end for start, end, _ in windows) for onset, _, _ in windows)
        assert peak == 1 if concurrency == 1 else peak >= 2
        assert all(worker is (concurrency == 3) for _, _, worker in windows)


@pytest.mark.usefixtures("requires_bwrap")
def test_parallel_engine_can_write_to_home_and_temp_before_project(tmp_path, monkeypatch):
    outputs = []
    for concurrency in (1, 3):
        fixture = tmp_path / str(concurrency)
        root, _ = _fixture(fixture, concurrency, "external_io")
        home, temp = fixture / "home", fixture / "temp"
        home.mkdir()
        temp.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("TMPDIR", str(temp))
        log = []
        _stage(root, echo=log.append)
        assert sorted(path.read_text() for path in home.iterdir()) == ["first", "second", "third"]
        assert sorted(path.read_text() for path in temp.iterdir()) == ["first", "second", "third"]
        assert _completed(log) == ["first", "second", "third"]
        assert any("parallel timing:" in line for line in log) == (concurrency == 3)
        assert all("re-running serially" not in line for line in log)
        outputs.append(_outputs(root))
    assert outputs[0] == outputs[1]


@pytest.mark.usefixtures("requires_bwrap")
def test_copy_preserves_project_files_and_tracked_entries(tmp_path):
    files = {
        f"fixtures/{name}": "synthetic test data" for name in (
            ".env", ".env.example", "secrets/example", "example.key", "example.pem", ".aws/example",
            ".ssh/example", ".codex", "__pycache__/manifest",
        )
    }
    runs = []
    for concurrency in (1, 3):
        root, _ = _fixture(tmp_path / str(concurrency), concurrency, "project_files", disk=True)
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        subprocess.run(["git", "add", "--force", "--", *files], cwd=root, check=True)
        cfg = root / "fixture.json"
        cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "files": files}))
        log = []
        record = _stage(root, echo=log.append)
        assert _completed(log) == ["first", "second", "third"]
        assert any("parallel timing:" in line for line in log) == (concurrency == 3)
        assert all("re-running serially" not in line for line in log)
        runs.append((_project_artifacts(root), record["written_files"]))
    assert runs[0] == runs[1]


@pytest.mark.parametrize("reason", ["missing", "denied"])
def test_unusable_sandbox_falls_back_before_any_preparation(tmp_path, monkeypatch, reason):
    names = ("first", "second", "third", "fourth")
    serial, _ = _fixture(tmp_path / "serial", 1, names=names)
    parallel, _ = _fixture(tmp_path / "parallel", 2, names=names)
    expected = _stage(serial)
    probe_log = tmp_path / "probe.log"
    denied = tmp_path / "bwrap-denied"
    denied.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\nimport sys\n"
        f"with Path({str(probe_log)!r}).open('a') as stream: stream.write('probe\\n')\n"
        "sys.exit('namespace creation denied')\n"
    )
    denied.chmod(0o755)
    which = parallel_implement.shutil.which

    def find(name):
        if name == "bwrap":
            return str(denied) if reason == "denied" else None
        return which(name)

    def unexpected(*_args):
        pytest.fail("sandbox failure must be detected before any group preparation")

    monkeypatch.setattr(parallel_implement.shutil, "which", find)
    monkeypatch.setattr(parallel_implement, "_private_group", unexpected)
    monkeypatch.setattr(ParallelImplement, "_prepare", unexpected)
    log = []
    actual = _stage(parallel, echo=log.append)
    detail = ": namespace creation denied" if reason == "denied" else ""
    assert [line for line in log if "implement parallel" in line] == [
        f"[greenfield] implement parallel: re-running serially from first (bubblewrap unavailable{detail})"
    ]
    if reason == "denied":
        assert probe_log.read_text() == "probe\n"
    assert _completed(log) == list(names)
    assert _project_artifacts(serial) == _project_artifacts(parallel)
    assert actual["units"] == expected["units"]
    assert actual["written_files"] == expected["written_files"]


@pytest.mark.usefixtures("requires_bwrap")
def test_parallel_timing_includes_preparation_and_promotion(tmp_path, monkeypatch):
    root, _ = _fixture(tmp_path / "timing", 3)
    prepare, promote = ParallelImplement._prepare, ParallelImplement._promote

    def slow_prepare(self, *args):
        time.sleep(0.15)
        prepare(self, *args)

    def slow_promote(self, *args):
        time.sleep(0.15)
        promote(self, *args)

    monkeypatch.setattr(ParallelImplement, "_prepare", slow_prepare)
    monkeypatch.setattr(ParallelImplement, "_promote", slow_promote)
    log = []
    _stage(root, echo=log.append)
    line = next(line for line in log if "implement parallel timing:" in line)
    match = re.search(r"wall=([\d.]+)s elapsed=([\d.]+)s prepare=([\d.]+)s$", line)
    assert match is not None
    wall, elapsed, prepare_seconds = map(float, match.groups())
    assert prepare_seconds >= 0.14
    assert wall > 0
    assert elapsed >= prepare_seconds + wall + 0.14


@pytest.mark.usefixtures("requires_bwrap")
def test_y1_step_augmentation_on_parent_produces_the_same_prompt(tmp_path):
    serial, _ = _fixture(tmp_path / "serial", 1, augment=True)
    parallel, _ = _fixture(tmp_path / "parallel", 3, augment=True)
    expected = _stage(serial)
    log = []
    actual = _stage(parallel, echo=log.append)
    assert _project_artifacts(serial) == _project_artifacts(parallel)
    assert actual["written_files"] == expected["written_files"]
    assert any("parallel timing: tasks=[first=" in line for line in log)
    assert all("re-running serially" not in line for line in log)


@pytest.mark.parametrize("value", [0, -1, True, "3", 2.5, None])
def test_y1_invalid_concurrency_is_rejected(tmp_path, value):
    root, _ = _fixture(tmp_path / "fixture", value)
    with pytest.raises(pipeline.StageError, match=r"implement_concurrency must be an integer >= 1"):
        _stage(root)


@pytest.mark.parametrize("disqualifier", [
    "source", "mixed", "glob", "directory", "none", "dependency", "incomplete",
    "overlap", "legacy", "custom_runner", "chunked", "prompt_edge", "observed_import", "completed", "remote_runner",
])
def test_y3_group_stops_at_the_first_ineligible_task(tmp_path, disqualifier):
    root, bundle = _fixture(tmp_path / "fixture", 3, depends_on=disqualifier == "prompt_edge")
    cached = yaml.safe_load(bundle.read_bytes())
    if disqualifier == "legacy":
        del cached["tasks"][1]["dependencies"]
    if disqualifier == "observed_import":
        cached["tasks"][0]["expected_outputs"] = ["checks/first.ts"]
        cached["tasks"][1]["expected_outputs"] = ["checks/second.ts"]
        (root / "checks/second.ts").write_text("import { x } from './first';\n")
    if disqualifier in ("legacy", "observed_import"):
        bundle.write_text(yaml.safe_dump(cached), encoding="utf-8")
    if disqualifier == "remote_runner":
        config = root / "codd/codd.yaml"
        mapping = yaml.safe_load(config.read_bytes())
        mapping["codex_app_server"] = {"enabled": True, "transport": "unix"}
        config.write_text(yaml.safe_dump(mapping), encoding="utf-8")
    tasks = pipeline._default_task_lister(root)
    if disqualifier == "prompt_edge":
        # The existing ordering groups independent designs first. The following
        # consumer would still see first's artifact if run immediately afterward.
        assert [task.task_id for task in tasks] == ["first", "third", "second"]
        units = dict.fromkeys((task.task_id for task in tasks), pipeline.STATUS_PENDING)
        runs = ParallelImplement(pipeline.GreenfieldPipeline(), root, {"units": units}, {"implement_concurrency": 3})
        assert [task.task_id for task, _ in runs.group(tasks, 0)] == ["first", "third"]
        return
    assert [task.task_id for task in tasks] == ["first", "second", "third"]
    first, second, third = tasks
    options = {"implement_concurrency": 3}
    owner = pipeline.GreenfieldPipeline()
    units = dict.fromkeys((task.task_id for task in tasks), pipeline.STATUS_PENDING)
    outputs = {
        "source": ("src/feature.py",), "mixed": ("src/feature.py", "checks/second.py"),
        "glob": ("checks/*.py",), "directory": ("checks/nested",), "none": (),
        "overlap": first.expected_outputs,
    }
    if disqualifier in outputs:
        second = replace(second, expected_outputs=outputs[disqualifier])
    if disqualifier in ("dependency", "incomplete"):
        second = replace(second, dependencies=("first" if disqualifier == "dependency" else "missing",))
    if disqualifier == "completed":
        units["second"] = pipeline.STATUS_DONE
    if disqualifier == "custom_runner":
        owner.implement_task_runner = lambda *_a, **_kw: None
    if disqualifier == "chunked":
        options["chunk_size"] = 2
    selected = ParallelImplement(owner, root, {"units": units}, options).group([first, second, third], 0)
    expected = [] if disqualifier in ("custom_runner", "chunked", "remote_runner") else ["first"]
    assert [task.task_id for task, _ in selected] == expected


def test_y3_a_shared_test_producer_runs_serially_before_its_consumers(tmp_path):
    root, _ = _fixture(tmp_path / "fixture", 3)
    first, second, third = pipeline._default_task_lister(root)
    ordered = [first, replace(second, dependencies=("first",)), replace(third, dependencies=("first",))]
    units = dict.fromkeys((task.task_id for task in ordered), pipeline.STATUS_PENDING)
    runs = ParallelImplement(pipeline.GreenfieldPipeline(), root, {"units": units}, {"implement_concurrency": 3})
    assert runs.group(ordered, 0) == []
    units["first"] = pipeline.STATUS_DONE
    assert [task.task_id for task, _ in runs.group(ordered, 1)] == ["second", "third"]


def test_x9_excludes_test_output_also_counted_as_source(tmp_path, monkeypatch):
    root, bundle = _fixture(tmp_path / "source", 3, "source_overlap")
    path = "src/parallel_fixture/test_runtime.py"
    _update_yaml(bundle, lambda data: data["tasks"][0].update(expected_outputs=[path]))
    _update_yaml(root / "codd/codd.yaml", lambda data: data["scan"].update(source_dirs=["src"]))
    owner = pipeline.GreenfieldPipeline()
    config = owner._layout_inputs(root)[0]
    assert pipeline._produced_kinds([root / path], root, config) == {"source", "test"}
    selection = []

    def capture(_self, group):
        selection.append([task.task_id for task, _ in group])

    monkeypatch.setattr(ParallelImplement, "run", capture)
    assert _stage(root, owner=owner)["units"] == dict.fromkeys(("first", "second", "third"), "done")
    assert selection == [["second", "third"]]


def test_x9_task_selection_accepts_empty_saved_lists(tmp_path):
    root, bundle = _fixture(tmp_path / "cache", 3, "success")
    stale = yaml.safe_load(bundle.read_bytes())
    for index, tasks in enumerate((None, {}, [None])):
        stale["tasks"] = tasks
        (bundle.parent / f"stale-{index}.yaml").write_text(yaml.safe_dump(stale))
    assert _stage(root)["units"] == dict.fromkeys(("first", "second", "third"), "done")


def test_x9_does_not_group_if_selection_cannot_read_task_data(tmp_path, monkeypatch):
    root, _ = _fixture(tmp_path / "cache", 3, "success")

    def unreadable(_root):
        raise PermissionError("cannot reopen derived task cache")

    monkeypatch.setattr(parallel_implement, "_tasks_with_dependencies", unreadable)
    assert _stage(root)["units"] == dict.fromkeys(("first", "second", "third"), "done")


@pytest.mark.parametrize("external_storage", ["git-directory", "hooks"])
def test_x9_does_not_group_external_git_storage(tmp_path, monkeypatch, external_storage):
    root, _ = _fixture(tmp_path / "git", 3, "success")
    init = ["git", "init", "--quiet", "--template="]
    if external_storage == "git-directory":
        subprocess.run([*init, "--separate-git-dir", str(tmp_path / "metadata")], cwd=root, check=True)
        assert (root / ".git").is_file()
    else:
        subprocess.run(init, cwd=root, check=True)
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        subprocess.run(["git", "config", "--local", "core.hooksPath", str(hooks)], cwd=root, check=True)
    monkeypatch.setattr(ParallelImplement, "run", lambda *_args: pytest.fail("grouped external Git storage"))
    assert _stage(root)["units"] == dict.fromkeys(("first", "second", "third"), "done")


@pytest.mark.usefixtures("requires_bwrap")
def test_x9_workers_keep_git_config_index_and_private_storage(tmp_path):
    root, _ = _fixture(tmp_path / "git", 3, "git_metadata", disk=True)
    git = root / ".git"
    (root / "tracked.txt").write_text("tracked")
    subprocess.run(["git", "add", "--", "tracked.txt"], cwd=root, check=True)
    subprocess.run(["git", "update-index", "--skip-worktree", "tracked.txt"], cwd=root, check=True)
    subprocess.run(["git", "config", "--local", "fixture.marker", "local"], cwd=root, check=True)
    (git / "hooks").mkdir(exist_ok=True)
    (git / "hooks/pre-commit").write_text("original")
    original = {path.relative_to(git): path.read_bytes() for path in git.rglob("*") if path.is_file()}
    log = []
    assert _stage(root, echo=log.append)["units"] == dict.fromkeys(("first", "second", "third"), "done")
    assert any("parallel timing:" in line for line in log)
    assert all("re-running serially" not in line for line in log)
    assert {path.relative_to(git): path.read_bytes() for path in git.rglob("*") if path.is_file()} == original


@pytest.mark.usefixtures("requires_bwrap")
def test_x9_git_info_exclude_matches_serial_file_capture(tmp_path):
    for concurrency in (1, 3):
        root, _ = _fixture(tmp_path / str(concurrency), concurrency, "success", disk=True)
        (root / ".git/info").mkdir(exist_ok=True)
        (root / ".git/info/exclude").write_text("checks/second.py\n")
        log = []
        with pytest.raises(CoddCLIError) as error:
            _stage(root, echo=log.append)
        assert "AI command did not produce any file changes" in str(error.value)
        assert (root / "checks/second.py").read_text() == "RESULT = 'second'\n"
        assert _completed(log) == ["first"]
        assert any("re-running serially from second" in line for line in log) == (concurrency == 3)


@pytest.mark.usefixtures("requires_bwrap")
@pytest.mark.parametrize(("case", "reason"), [
    ("extra", "accepted output outside its declaration"),
    ("collision", "write overlaps another task"),
    ("cache", "implementation step cache diverged"),
])
def test_y4_conflict_replays_the_affected_task_and_suffix(tmp_path, case, reason):
    serial, _ = _fixture(tmp_path / "serial", 1, case)
    parallel, _ = _fixture(tmp_path / "parallel", 3, case)
    log = []
    expected = _stage(serial)
    actual = _stage(parallel, echo=log.append)
    assert f"[greenfield] implement parallel: re-running serially from second ({reason})" in log
    assert _outputs(serial) == _outputs(parallel)
    assert actual["written_files"] == expected["written_files"]
    assert _completed(log) == ["first", "second", "third"]


@pytest.mark.usefixtures("requires_bwrap")
def test_y4_worker_runs_the_regular_output_kind_retry_before_falling_back(tmp_path, monkeypatch):
    root, _ = _fixture(tmp_path / "retry", 3, "retry")
    observed = []
    timings = ParallelImplement._timings

    def track(self, jobs, *args):
        observed.append((jobs[0].base / "worker.log").read_text())
        timings(self, jobs, *args)

    monkeypatch.setattr(ParallelImplement, "_timings", track)
    log = []
    record = _stage(root, echo=log.append)
    assert "re-driving implement with feedback (attempt 2/3)" in observed[0]
    assert "re-driving implement with feedback (attempt 2/3)" in "\n".join(log)
    assert "settings.toml" in record["written_files"]["first"]
    assert _completed(log) == ["first", "second", "third"]


@pytest.mark.usefixtures("requires_bwrap")
def test_y5_earliest_failure_wins_and_resume_starts_there(tmp_path, monkeypatch):
    serial, _ = _fixture(tmp_path / "serial", 1, "failure")
    parallel, _ = _fixture(tmp_path / "parallel", 3, "failure")
    observed = []
    timings = ParallelImplement._timings

    def track(self, jobs, *args):
        observed.extend(job.result for job in jobs)
        timings(self, jobs, *args)

    monkeypatch.setattr(ParallelImplement, "_timings", track)
    log = []
    with pytest.raises(pipeline.StageError) as serial_error:
        _stage(serial)
    with pytest.raises(type(serial_error.value)) as parallel_error:
        _stage(parallel, echo=log.append)
    assert str(serial_error.value) == str(parallel_error.value)
    assert type(serial_error.value.__cause__) is type(parallel_error.value.__cause__)
    assert observed[2]["finished"] < observed[1]["finished"]
    assert any("re-running serially from second" in line for line in log)
    assert set(_outputs(parallel)) == {"checks/first.py"}
    record = pipeline.load_session(parallel)["stages"]["implement"]
    assert {task for task, status in record["units"].items() if status == "done"} == {"first"}
    config = parallel / "fixture.json"
    config.write_text(config.read_text().replace('"failure"', '"success"'), encoding="utf-8")
    resume_log = []
    result = pipeline.GreenfieldPipeline(echo=resume_log.append).run(parallel, resume=True)
    assert result.status == "success", result.error
    assert _completed(resume_log) == ["second", "third"]


@pytest.mark.usefixtures("requires_bwrap")
@pytest.mark.parametrize(("case", "disk", "residue"), [
    ("failed_declaration", False, "settings.toml"),
    ("failed_write", True, "checks/second.py"),
])
def test_x6_failed_worker_replays_serial_failure_and_its_files(tmp_path, case, disk, residue):
    errors, projects = [], []
    for concurrency in (1, 3):
        root, bundle = _fixture(tmp_path / str(concurrency), concurrency, case, disk=disk)
        if not disk:
            _update_yaml(bundle, lambda data: data["tasks"][1]["expected_outputs"].append("checks/missing.py"))
            _update_yaml(root / "codd/codd.yaml", lambda data: data["implement"].update(
                declared_output_completeness="enforce",
            ))
        log = []
        with pytest.raises(pipeline.StageError) as error:
            _stage(root, echo=log.append)
        assert (root / residue).is_file()
        assert not (root / "checks/third.py").exists()
        assert _completed(log) == ["first"]
        assert any("re-running serially from second" in line for line in log) == (concurrency == 3)
        errors.append(str(error.value))
        projects.append(_project_artifacts(root))
    assert errors[0] == errors[1]
    assert projects[0] == projects[1]


@pytest.mark.usefixtures("requires_bwrap")
def test_x6_replays_a_task_that_needs_undeclared_predecessor_output(tmp_path):
    results = []
    for concurrency in (1, 3):
        root, _ = _fixture(tmp_path / str(concurrency), concurrency, "needs_first")
        _update_yaml(root / "codd/codd.yaml", lambda data: data["implement"].update(
            declared_output_completeness="enforce",
        ))
        log = []
        record = _stage(root, echo=log.append)
        assert _completed(log) == ["first", "second", "third"]
        assert any("re-running serially from second" in line for line in log) == (concurrency == 3)
        results.append((record["units"], record["written_files"], _outputs(root)))
    assert results[0] == results[1]


@pytest.mark.usefixtures("requires_bwrap")
def test_y6_interruption_during_promotion_rewrites_uncheckpointed_file(tmp_path, monkeypatch):
    root, _ = _fixture(tmp_path / "interrupt", 3, "interrupt")
    copies = _copies(monkeypatch)
    owner = pipeline.GreenfieldPipeline()
    checkpoint = owner._checkpoint

    def interrupt(project):
        if (project / "checks/second.py").is_file():
            raise KeyboardInterrupt
        checkpoint(project)

    owner._checkpoint = interrupt
    with pytest.raises(KeyboardInterrupt):
        _stage(root, owner=owner)
    assert copies and all(not path.exists() for path in copies)
    record = pipeline.load_session(root)["stages"]["implement"]
    assert record["units"] == {"first": "done", "second": "pending", "third": "pending"}
    unfinished = root / "checks/second.py"
    assert unfinished.is_file()
    unfinished.write_text("UNRECORDED = True\n", encoding="utf-8")
    log = []
    result = pipeline.GreenfieldPipeline(echo=log.append).run(root, resume=True)
    assert result.status == "success", result.error
    assert _completed(log) == ["second", "third"]
    assert "UNRECORDED" not in unfinished.read_text()
    record = pipeline.load_session(root)["stages"]["implement"]
    assert "checks/second.py" in record["written_files"]["second"]


@pytest.mark.usefixtures("requires_bwrap")
def test_x10_audit_survives_interruption_after_done_checkpoint(tmp_path, monkeypatch):
    serial, _ = _fixture(tmp_path / "serial", 1, "success")
    root, _ = _fixture(tmp_path / "parallel", 3, "success")
    _stage(serial)
    audit = Path(".codd/audit/reference_resolution.jsonl")

    def interrupt(_self, job):
        assert job.task.task_id == "first"
        assert pipeline.load_session(root)["stages"]["implement"]["units"]["first"] == "done"
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(ParallelImplement, "_emit", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _stage(root)
    assert (root / audit).read_bytes().splitlines() == (serial / audit).read_bytes().splitlines()[:1]
    log = []
    result = pipeline.GreenfieldPipeline(echo=log.append).run(root, resume=True)
    assert result.status == "success", result.error
    assert _completed(log) == ["second", "third"]
    assert (root / audit).read_bytes() == (serial / audit).read_bytes()


def _descendants(parent):
    pending = [parent]
    processes = set()
    while pending:
        pid = pending.pop()
        try:
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        except OSError:
            continue
        pending.extend(map(int, children))
        processes.update(map(int, children))
    return processes


def _processes_named(pids, marker):
    matches = set()
    for pid in pids:
        try:
            args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if marker.encode() in args:
            matches.add(pid)
    return matches


@pytest.mark.usefixtures("requires_bwrap")
@pytest.mark.parametrize(("stop_signal", "repeat"), [
    (signal.SIGTERM, False), (signal.SIGTERM, True), (signal.SIGKILL, False),
], ids=["sigterm", "repeated-sigterm", "sigkill"])
def test_y6_signal_reaps_workers_and_their_detached_descendants(tmp_path, stop_signal, repeat):
    root, _ = _fixture(tmp_path / "cancel-workers", 3, "processes")
    marker = "cancel-workers-grandchild"
    before = set(Path("/tmp").glob("codd-implement-*"))
    stopping = tmp_path / "stopping"
    launch = """
from pathlib import Path
import sys
import time
from codd.greenfield.parallel_implement import _Job
from tests.greenfield.test_parallel_implement import _stage

marker = Path(sys.argv[2]) if sys.argv[2] else None
if marker is not None:
    stop = _Job.stop
    def delayed_stop(self):
        if not marker.exists():
            marker.touch()
            time.sleep(0.5)
        stop(self)
    _Job.stop = delayed_stop

_stage(Path(sys.argv[1]), echo=print)
"""
    command = [sys.executable, "-B", "-u", "-c", launch, str(root), str(stopping) if repeat else ""]
    with subprocess.Popen(command,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as parent:
        try:
            deadline = time.monotonic() + 12
            descendants = _descendants(parent.pid)
            while len(_processes_named(descendants, marker)) < 3 and parent.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
                descendants = _descendants(parent.pid)
            assert len(_processes_named(descendants, marker)) == 3
            parent.send_signal(stop_signal)
            if repeat:
                deadline = time.monotonic() + 3
                while not stopping.exists() and parent.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert stopping.is_file()
                parent.send_signal(stop_signal)
            exit_code = 128 + stop_signal if stop_signal == signal.SIGTERM else -stop_signal
            assert parent.wait(timeout=8) == exit_code
            output = parent.stdout.read().decode()
        finally:
            if parent.poll() is None:
                parent.terminate()
                parent.wait(timeout=8)
    deadline = time.monotonic() + 3
    while (set(Path("/tmp").glob("codd-implement-*")) - before
           or _processes_named(descendants, marker)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _processes_named(descendants, marker)
    after = set(Path("/tmp").glob("codd-implement-*")) - before
    assert not after
    assert not _outputs(root)
    timing = [line for line in output.splitlines() if "implement parallel timing:" in line]
    if stop_signal == signal.SIGTERM:
        assert len(timing) == 1 and timing[0].endswith(" interrupted"), output
        assert timing[0].count("=interrupted") == 3
    else:
        assert not timing


@pytest.mark.usefixtures("requires_bwrap")
def test_y7_copy_isolates_undeclared_environment_and_internal_link_writes(tmp_path, monkeypatch):
    root, _ = _fixture(tmp_path / "isolation", 3, "isolation")
    copies = _copies(monkeypatch)
    (root / "ordinary.txt").write_text("original")
    (root / "local-environment").mkdir()
    env = root / "local-environment/state"
    env.write_text("original")
    (root / "linked-main").symlink_to(root / "local-environment", target_is_directory=True)
    _stage(root)
    assert len(_outputs(root)) == 3
    assert all(path.read_text() == "original" for path in (env, root / "ordinary.txt"))
    assert len(copies) == 3
    assert len({copy.parent for copy in copies}) == 3
    assert all(copy.parent.parent != root.parent and not copy.parent.exists() for copy in copies)


@pytest.mark.usefixtures("requires_bwrap")
def test_x11_promotion_permission_error_replays_writable_existing_files(tmp_path, monkeypatch):
    serial, _ = _fixture(tmp_path / "serial", 1, "success")
    root, _ = _fixture(tmp_path / "parallel", 3, "success")
    names = ("first", "second", "third")
    for project in (serial, root):
        for name in names:
            output = project / "checks" / f"{name}.py"
            output.write_text("PREVIOUS = True\n")
            output.chmod(0o644)
        (project / "checks").chmod(0o555)

    if os.geteuid() == 0:
        replace_file = parallel_implement._replace_file

        def deny_temporary_file(destination, *args):
            if destination.parent == root / "checks":
                raise PermissionError("cannot create promotion temporary file")
            replace_file(destination, *args)

        monkeypatch.setattr(parallel_implement, "_replace_file", deny_temporary_file)

    log = []
    try:
        expected = _stage(serial)
        actual = _stage(root, echo=log.append)
    finally:
        for project in (serial, root):
            (project / "checks").chmod(0o755)

    assert actual["units"] == expected["units"] == dict.fromkeys(names, "done")
    assert actual["written_files"] == expected["written_files"]
    assert _outputs(root) == _outputs(serial)
    assert _completed(log) == list(names)
    assert sum("re-running serially from first (could not promote outputs:" in line for line in log) == 1


@pytest.mark.usefixtures("requires_bwrap")
def test_x11_partial_promotion_replays_from_the_failed_task(tmp_path, monkeypatch):
    import errno

    serial, serial_bundle = _fixture(tmp_path / "serial", 1, "success")
    root, bundle = _fixture(tmp_path / "parallel", 3, "success")
    extra = "checks/second_extra.py"
    for task_bundle, project in ((serial_bundle, serial), (bundle, root)):
        _update_yaml(task_bundle, lambda data: data["tasks"][1]["expected_outputs"].append(extra))
        engine = project.parent / "fake-engine"
        engine.write_text(engine.read_text() + f'''
if task == "second":
    print("=== FILE: {extra} ===\\nEXTRA = True")
''')

    replace_file = parallel_implement._replace_file
    second_outputs = {root / "checks/second.py", root / extra}
    copies = _copies(monkeypatch)
    failed = []

    def fail_after_one_output(destination, *args):
        if destination in second_outputs and any(path.exists() for path in second_outputs):
            record = pipeline.load_session(root)["stages"]["implement"]
            assert record["units"] == {"first": "done", "second": "pending", "third": "pending"}
            assert set(record["written_files"]) == {"first"}
            assert not (root / "checks/third.py").exists()
            failed.append(destination)
            raise OSError(errno.ENOSPC, "synthetic full disk")
        replace_file(destination, *args)

    monkeypatch.setattr(parallel_implement, "_replace_file", fail_after_one_output)
    log = []
    expected = _stage(serial)
    actual = _stage(root, echo=log.append)
    assert len(failed) == 1
    assert len(copies) == 3 and all(not path.exists() for path in copies)
    assert actual["units"] == expected["units"] == dict.fromkeys(("first", "second", "third"), "done")
    assert actual["written_files"] == expected["written_files"]
    assert _outputs(root) == _outputs(serial)
    assert _completed(log) == ["first", "second", "third"]
    assert sum("re-running serially from second (could not promote outputs:" in line for line in log) == 1


@pytest.mark.parametrize("case", ["extra", "success"], ids=["x5-conflict", "x6-failure"])
def test_x12_external_directory_lock_runs_serially(tmp_path, case):
    results = []
    for concurrency in (1, 3):
        root, _ = _fixture(tmp_path / str(concurrency), concurrency, case)
        cache = root.parent / "external-cache"
        cache.mkdir()
        (root / "cache").symlink_to(cache, target_is_directory=True)
        engine = root.parent / "fake-engine"
        engine.write_text(engine.read_text().replace("start = time.monotonic()", '''
start = time.monotonic()
lock = Path("cache/build.lock")
if task == "second" and worker:
    while not lock.exists() and time.monotonic() - start < 5:
        time.sleep(0.02)
    assert lock.exists()
    if case == "success":
        sys.exit("scripted worker failure")
if task == "third":
    with lock.open("x") as stream:
        stream.write("tool owns cache")
    if worker:
        time.sleep(2)
    lock.unlink()
'''))
        log = []
        record = _stage(root, echo=log.append)
        assert _completed(log) == ["first", "second", "third"]
        assert all("implement parallel" not in line for line in log)
        assert not (cache / "build.lock").exists()
        results.append((record["units"], record["written_files"], _outputs(root)))
    assert results[0] == results[1]


@pytest.mark.parametrize("target", ["external-file", "internal-file", "internal-directory"])
def test_x12_file_links_and_internal_directory_links_allow_grouping(tmp_path, target):
    root, _ = _fixture(tmp_path / "fixture", 3, "success")
    directory = root / "assets"
    directory.mkdir()
    (directory / "internal-file").touch()
    external = tmp_path / "external-file"
    external.touch()
    destinations = {
        "external-file": external,
        "internal-file": Path("assets/internal-file"),
        "internal-directory": Path("assets"),
    }
    (root / "link").symlink_to(destinations[target])
    tasks = list(pipeline._default_task_lister(root))
    units = dict.fromkeys((task.task_id for task in tasks), "pending")
    owner = pipeline.GreenfieldPipeline()
    parallel = ParallelImplement(owner, root, {"units": units}, {"implement_concurrency": 3})
    assert [task.task_id for task, _ in parallel.group(tasks, 0)] == ["first", "second", "third"]
