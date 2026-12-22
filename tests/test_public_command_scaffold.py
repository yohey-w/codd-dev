"""A declared public command and a module launch share the scaffold's entry function."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

from codd import generator
from codd.config import load_project_config
from codd.dag import Node
from codd.greenfield.pipeline import GreenfieldPipeline
from codd.llm.plan_deriver import SubprocessAiCommandPlanDeriver
from codd.project_types import _parse_pyproject_toml, provision_project_env
from codd.repair.verify_runner import VerifyRunner


OWNER = "docs/design/dispatch.md"
ENTRY = "lib/index_core/__main__.py"
PUBLIC = "sample-index-list"
CALL = {"id": "list", "entry_point": PUBLIC, "invocation": f"{PUBLIC} <file> [--count N]"}


def _write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _configure(root, **overrides):
    config = {
        "project": {"type": "cli", "language": "python", "name": "index-tools", "package_name": "index_core"},
        "scan": {"source_dirs": ["lib"]},
        "wave_config": {"1": [{
            "node_id": "design:dispatch", "title": "Dispatch", "output": OWNER,
            "behavior_owners": ["dispatch"], "owns_operation_flow": True,
        }]},
        **overrides,
    }
    _write(root, "codd/codd.yaml", yaml.safe_dump(config))
    return config


def _body(operations, surface=PUBLIC):
    cases = [] if surface is None else [{
        "id": "b-success", "spec": "dispatch", "surface": surface,
        "input": ["sample"], "conditions": {}, "outcome": "accept",
    }]
    return (
        '# Dispatch\n\n## Overview\n\n<a id="b-dispatch"></a>List the selected file.\n'
        '<a id="b-success"></a>Listing sample succeeds.\n\n'
        '```yaml\n' + yaml.safe_dump({"operation_flow": {"operations": operations}}) + '```\n\n'
        '```codd-behavior\n' + yaml.safe_dump({"owns": ["dispatch"], "cases": cases}) + '```\n'
    )


def _owner(root, operations, surface=PUBLIC):
    return _write(root, OWNER, "---\ncodd:\n  type: design\n  node_id: design:dispatch\n---\n\n"
                  + _body(operations, surface))


def _scaffold(root):
    GreenfieldPipeline()._ensure_test_runner(root)
    manifest = _parse_pyproject_toml((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["tool"]["pytest"]["ini_options"]["pythonpath"] == ["lib"]
    return manifest["project"]


def test_generate_derive_scaffold_and_invoke_both_launches(tmp_path, monkeypatch):
    root = tmp_path / "project"
    _configure(root)
    settings = (root / "codd/codd.yaml").read_bytes()
    prompts = []

    def generate(command, prompt):
        assert command == "fake"
        prompts.append(prompt)
        return _body([CALL, {"id": "module", "invocation": "python -m index_core <file>"}])

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    [result] = generator.generate_wave(root, 1, ai_command="fake")
    assert result.status == "generated"
    [prompt] = prompts
    assert "exact bare public name" in prompt and "start `invocation` with that name" in prompt
    assert "importable zero-argument `main()` returning the exit status" in prompt
    assert "Importing it must not start the program" in prompt
    assert ENTRY in prompt and "HARNESS-OWNED SCAFFOLD" in prompt
    design = result.path.read_bytes()

    def derive(request):
        rules = " ".join(request.split())
        assert "must not edit upstream designs, harness-owned configuration or verification commands" in rules
        assert "one implementation task declare and fill each used launch placeholder" in rules
        assert "Preserve its callable name and signature" in rules
        assert "automatic trigger as specified, without substitutes or changes to live schedules" in rules
        assert PUBLIC in request
        return json.dumps([{
            "id": "launch", "title": "List files", "description": "Dispatch calls and report status.",
            "source_design_doc": OWNER, "v_model_layer": "basic", "expected_outputs": [ENTRY, "pyproject.toml"],
            "test_kinds": [], "dependencies": [],
        }])

    node = Node(id="design:dispatch", kind="design_doc", path=OWNER, attributes={"content": design.decode()})
    [task] = SubprocessAiCommandPlanDeriver(derive).derive_tasks([node], "basic", {"project_root": root})
    assert task.expected_outputs == [ENTRY]
    project = _scaffold(root)
    assert project["name"] == "index_core"
    assert project["scripts"] == {PUBLIC: "index_core.__main__:main"}
    manifest = (root / "pyproject.toml").read_bytes()
    assert "def main()" in (root / ENTRY).read_text()
    # Only the implementation fills the placeholder. Importing it must not start the program.
    _write(root, "lib/index_core/listing.py", (
        "import sys\n\ndef main():\n"
        "    if len(sys.argv) != 2:\n        print('missing file', file=sys.stderr)\n        return 2\n"
        "    print('listed', sys.argv[1])\n    return 0\n"
    ))
    _write(root, ENTRY, (
        "from index_core.listing import main\n\nif __name__ == '__main__':\n    raise SystemExit(main())\n"
    ))
    assert _scaffold(root) == project
    config = load_project_config(root)
    for action in ("provisioned", "up_to_date"):
        installed = provision_project_env(root, language="python", project_name="index-tools",
                                          source_dirs=["lib"], config=config)
        assert installed.ok and installed.action == action, installed.detail
    env = VerifyRunner(root, config).test_command_environment(config)
    scripts = Path(env["PATH"].split(os.pathsep)[0])
    assert scripts.parent == root / ".venv"
    assert Path(shutil.which(PUBLIC, path=env["PATH"])).parent == scripts
    assert shutil.which("index_core", path=str(scripts)) is None
    for launch in ([PUBLIC], ["python", "-m", "index_core"]):
        for args, expected in [(["a b"], (0, "listed a b\n", "")), ([], (2, "", "missing file\n"))]:
            run = subprocess.run([*launch, *args], cwd=tmp_path, env=env, text=True, capture_output=True)
            assert (run.returncode, run.stdout, run.stderr) == expected
    assert result.path.read_bytes() == design
    assert (root / "pyproject.toml").read_bytes() == manifest
    assert (root / "codd/codd.yaml").read_bytes() == settings


def test_script_changes_invalidate_a_dependency_free_install(tmp_path):
    # Start with a usable old environment that predates the public registration.
    root = tmp_path / "project"
    config = _configure(root)
    _owner(root, [CALL])
    _scaffold(root)
    manifest = root / "pyproject.toml"
    registered = manifest.read_text()
    before, entry = registered.split("[project.scripts]\n")
    original = before + entry.split("\n\n", 1)[1]

    def install(text):
        manifest.write_text(text)
        result = provision_project_env(root, language="python", project_name="index-tools",
                                       source_dirs=["lib"], config=config)
        assert result.ok and result.action == "provisioned", result.detail
        return VerifyRunner(root, config).test_command_environment(config)

    env = install(original)
    scripts = env["PATH"].split(os.pathsep)[0]
    assert shutil.which(PUBLIC, path=scripts) is None
    env = install(registered)
    # Having an installed script alone is insufficient for a working product.
    missing = subprocess.run([PUBLIC], cwd=tmp_path, env=env, text=True, capture_output=True)
    assert missing.returncode != 0 and "NotImplementedError" in missing.stderr
    renamed = "sample-index-scan"
    env = install(registered.replace(PUBLIC, renamed))
    assert shutil.which(renamed, path=scripts) and not shutil.which(PUBLIC, path=scripts)
    install(original)
    assert not shutil.which(renamed, path=scripts)


def test_same_name_and_repeated_calls_reuse_a_referenced_public_case(tmp_path):
    config = _configure(tmp_path)
    flows = config["wave_config"]
    [owner] = flows.pop("1")
    flows["1"] = [{"node_id": "design:syntax", "output": "docs/design/syntax.md", "title": "Syntax",
                   "behavior_owners": ["syntax"], "owns_operation_flow": False}]
    flows["2"] = [dict(owner, depends_on=["design:syntax"])]
    _configure(tmp_path, wave_config=flows)
    _write(tmp_path, "docs/design/syntax.md", (
        '<a id="b-syntax"></a>List one file.\n<a id="b-file"></a>Listing sample succeeds.\n'
        '```codd-behavior\nowns: [syntax]\ncases:\n'
        '  - {id: b-file, spec: syntax, surface: index_core, input: [sample], conditions: {}, outcome: accept}\n```\n'
    ))
    call = {"id": "list", "entry_point": "index_core", "invocation": "index_core sample"}
    path = _owner(tmp_path, [call, dict(call, id="help", invocation="index_core --help")], surface=None)
    path.write_text(path.read_text().replace("cases: []", (
        'cases:\n  - {id: b-success, case_ref: "syntax#b-file", outcome: accept}'
    )))
    assert _scaffold(tmp_path)["scripts"] == {"index_core": "index_core.__main__:main"}


@pytest.mark.parametrize(("operations", "surface"), [
    ([], PUBLIC),
    ([{"id": "launch", "invocation": f"{PUBLIC} sample"}], PUBLIC),
    ([{"id": "launch", "entry_point": PUBLIC}], PUBLIC),
    ([{"id": "launch", "invocation": "python -m index_core sample"}], PUBLIC),
    ([{"id": "load", "entry_point": "database connection", "invocation": "INSERT INTO products"},
      {"id": "run", "invocation": "python -m index_core YYYY-MM-DD"}], "database connection"),
    ([CALL], None),
    ([CALL], "some-other-name"),
    ([dict(CALL, invocation=f"{PUBLIC}-other --help")], PUBLIC),
    ([dict(CALL, invocation=f"{PUBLIC} file && other")], PUBLIC),
    ([dict(CALL, invocation=f"{PUBLIC} file\nother")], PUBLIC),
    ([dict(CALL, invocation=[PUBLIC, "--help"])], PUBLIC),
    ([CALL, CALL], PUBLIC),
    ([CALL, {"id": "second", "entry_point": "other", "invocation": "other -n"}], PUBLIC),
    ([CALL, dict(CALL, id="second", entry_point=None)], PUBLIC),
])
def test_no_public_command_without_an_unambiguous_pair(tmp_path, operations, surface):
    _configure(tmp_path)
    _owner(tmp_path, operations, surface)
    assert "scripts" not in _scaffold(tmp_path)
    assert (tmp_path / ENTRY).is_file()


@pytest.mark.parametrize("name", [
    "../other", "/bin/demo", "-x", "two names", "demo:run", "a=b", "ex;it", "cmd$VAR",
    'name"\\x', "x\nnew", "{project}", "python", "Python3.13", "pythonw.exe", "pip3", "PYTEST", "py.test",
    "activate", "sh",
])
def test_no_unsafe_or_reserved_names_even_when_the_case_agrees(tmp_path, name):
    _configure(tmp_path)
    _owner(tmp_path, [dict(CALL, entry_point=name, invocation=f"{name} file")], name)
    assert "scripts" not in _scaffold(tmp_path)


@pytest.mark.parametrize("reason", [
    "excluded", "web", "disabled", "no-plan", "no-owner", "two-owners", "wrong-doc", "wrong-spec",
    "nested", "duplicate-key", "unresolved", "reject-only", "custom-runner", "multiple-commands",
    "malformed-runner", "existing-script", "authored-launch", "setup.cfg",
])
def test_keep_other_owners_and_launch_modes_intact(tmp_path, reason):
    config = _configure(tmp_path)
    [owner] = config["wave_config"]["1"]
    path = _owner(tmp_path, [CALL])
    authored = None
    if reason == "excluded":
        config["deliverable"] = {"excluded_surfaces": ["runnable-entrypoint"]}
    elif reason == "web":
        config["project"]["type"] = "web"
    elif reason == "disabled":
        config["generate"] = {"design_consistency": False}
    elif reason == "no-plan":
        config.pop("wave_config")
    elif reason == "no-owner":
        owner["owns_operation_flow"] = False
    elif reason == "two-owners":
        config["wave_config"]["1"].append(dict(owner, node_id="design:other", output="docs/design/other.md"))
    elif reason == "wrong-doc":
        path.write_text(path.read_text().replace("design:dispatch", "design:other"))
    elif reason == "wrong-spec":
        owner["behavior_owners"] = ["other"]
    elif reason == "nested":
        path.write_text(path.read_text().replace("```yaml", "~~~~\n```yaml").replace("\n```\n", "\n```\n~~~~\n", 1))
    elif reason == "duplicate-key":
        path.write_text(path.read_text().replace("entry_point:", "entry_point: other\n  entry_point:"))
    elif reason == "unresolved":
        path.write_text(path.read_text().replace("owns:", (
            f'unresolved:\n  - documents: [{OWNER}, docs/design/other.md]\n    quote: "List the selected file."\nowns:'
        )))
    elif reason == "reject-only":
        path.write_text(path.read_text().replace("outcome: accept", "outcome: reject"))
    elif reason == "custom-runner":
        config["verify"] = {"test_command": f"LANG=C {PUBLIC} --all"}
    elif reason == "multiple-commands":
        config["fix"] = {"test_command": f"first&&{PUBLIC} --all"}
    elif reason == "malformed-runner":
        config["verify"] = {"test_command": [PUBLIC, "--all"]}
    elif reason == "existing-script":
        authored = _write(tmp_path, ".venv/" + ("Scripts/" if os.name == "nt" else "bin/") + PUBLIC, "# keep\n")
    elif reason == "authored-launch":
        authored = _write(tmp_path, ENTRY, "# keep\n")
    elif reason == "setup.cfg":
        authored = _write(tmp_path, "setup.cfg", "# keep\n")
    _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
    if reason == "no-plan":
        assert "wave_config" not in load_project_config(tmp_path)
    assert "scripts" not in _scaffold(tmp_path)
    assert (tmp_path / ENTRY).exists() == (reason != "excluded")
    if authored:
        assert authored.read_text() == "# keep\n"


def test_project_name_and_prose_without_a_declared_command_do_not_publish(tmp_path):
    _configure(tmp_path, project={"name": PUBLIC, "language": "python", "type": "cli", "package_name": "index_core"})
    path = _owner(tmp_path, [{"id": "run", "invocation": "python -m index_core sample"}])
    path.write_text(path.read_text() + f"\nAn earlier proposal contained `entry_point: {PUBLIC}`.\n")
    assert "scripts" not in _scaffold(tmp_path)
    assert "def main()" in (tmp_path / ENTRY).read_text()


@pytest.mark.parametrize("declaration", [
    "", 'dynamic = ["scripts"]\n', f'[project.scripts]\n"{PUBLIC}" = "other:run"\n',
    '[project.scripts]\n"other" = "other:run"\n',
])
def test_existing_distribution_metadata_is_not_a_registration_request(tmp_path, declaration):
    _configure(tmp_path)
    _owner(tmp_path, [CALL])
    manifest = _write(tmp_path, "pyproject.toml", (
        '[build-system]\nrequires = ["setuptools>=61"]\nbuild-backend = "setuptools.build_meta"\n\n'
        '[project]\nname = "author-package"\nversion = "5"\n' + declaration
        + '\n[tool.setuptools]\npackage-dir = {"" = "lib"}\n\n[tool.setuptools.packages.find]\nwhere = ["lib"]\n'
        '\n[tool.pytest.ini_options]\npythonpath = ["lib"]\n'
    ))
    before = manifest.read_bytes()
    _scaffold(tmp_path)
    assert manifest.read_bytes() == before


def test_layout_without_a_launch_file_does_not_invent_a_command(tmp_path, monkeypatch):
    _configure(tmp_path, project={"name": "index-tools", "language": "typescript", "type": "cli"})
    prompts = []

    def generate(command, prompt):
        prompts.append(prompt)
        return _body([CALL])

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    generator.generate_wave(tmp_path, 1, ai_command="fake")
    [prompt] = prompts
    assert "exact bare public name" in prompt and "importable zero-argument" not in prompt
    GreenfieldPipeline()._ensure_test_runner(tmp_path)
    package = json.loads((tmp_path / "package.json").read_text())
    assert "bin" not in package and PUBLIC not in package["scripts"]
    assert not (tmp_path / "pyproject.toml").exists()


@pytest.mark.parametrize("override", [None, 'python -c "raise SystemExit(7)"'])
def test_installed_product_cannot_pass_for_the_configured_typechecker(tmp_path, override):
    root = tmp_path / "project"
    command = f"{PUBLIC} --all"
    _configure(root, typecheck={"enabled": True, "command": command}, verify={"typecheck_command": override})
    _owner(root, [CALL])
    config = load_project_config(root)
    verifier = VerifyRunner(root, config)
    assert verifier._resolve_typecheck_command(config) == (override or command)
    assert shutil.which(PUBLIC) is None
    project = _scaffold(root)
    _write(root, ENTRY, "def main():\n    return 0\n")
    installed = provision_project_env(root, language="python", project_name="index-tools",
                                      source_dirs=["lib"], config=config)
    assert installed.ok, installed.detail
    env = verifier._evidence_spawn_env()
    assert Path(env["PATH"].split(os.pathsep)[0]).parent == root / ".venv"
    resolved = shutil.which(PUBLIC, path=env["PATH"])
    executed, failure = verifier._run_typecheck_command(config)
    assert executed and failure is not None, (resolved, project)
    assert failure.details["command"] == (override or command)
    if override:
        assert failure.details["exit_code"] == 7
        assert project["scripts"] == {PUBLIC: "index_core.__main__:main"}
        assert Path(resolved).parent.parent == root / ".venv"
        assert subprocess.run([PUBLIC, "--all"], cwd=tmp_path, env=env).returncode == 0
    else:
        assert failure.details["exit_code"] != 0
        assert resolved is None and "scripts" not in project


@pytest.mark.parametrize(("settings", "register"), [
    ({"verify": {"typecheck_command": f"{PUBLIC} --all"}}, False),
    ({"typecheck": {"enabled": True, "command": f"LANG=C '{PUBLIC}' --all"}}, False),
    ({"typecheck": {"enabled": True, "command": f"first&&{PUBLIC} --all"}}, False),
    ({"typecheck": {"enabled": True, "command": f"first | {PUBLIC}"}}, False),
    ({"typecheck": {"enabled": True, "command": f"env LANG=C {PUBLIC}"}}, False),
    ({"typecheck": {"enabled": True, "command": f"""sh -c '"{PUBLIC}" --all'"""}}, False),
    ({"verify": {"test_command": f"env .venv/{'Scripts' if os.name == 'nt' else 'bin'}/{PUBLIC} --all"}}, False),
    ({"verify": {"typecheck_command": f"first\n{PUBLIC} --all"}}, False),
    ({"fix": {"test_command": f"LANG=C {PUBLIC} --all"}}, False),
    ({"typecheck": {"enabled": False, "command": f"{PUBLIC} --all"}}, True),
    ({"typecheck": {"enabled": True, "command": f"{PUBLIC} --all"},
      "verify": {"typecheck_command": "other-check --all"}}, True),
    ({"verify": {"test_command": PUBLIC}, "fix": {"test_command": "other-test"}}, True),
    ({"verify": {"test_command": f"pytest tests/{PUBLIC}"}}, True),
    ({"typecheck": {"enabled": True, "command": f"other-check src/{PUBLIC}"}}, True),
])
def test_only_selected_verifier_launches_reserve_the_public_name(tmp_path, settings, register):
    _configure(tmp_path, **settings)
    _owner(tmp_path, [CALL])
    before = (tmp_path / "codd/codd.yaml").read_bytes()
    project = _scaffold(tmp_path)
    assert project.get("scripts") == ({PUBLIC: "index_core.__main__:main"} if register else None)
    assert (tmp_path / "codd/codd.yaml").read_bytes() == before


def _split_owners(*, later, reference=None):
    flow = {"node_id": "design:dispatch", "output": OWNER, "title": "Dispatch",
            "behavior_owners": [], "owns_operation_flow": True}
    syntax = {"node_id": "design:syntax", "output": "docs/design/syntax.md", "title": "Syntax",
              "behavior_owners": ["syntax"], "owns_operation_flow": False}
    first, second = (flow, syntax) if later else (syntax, flow)
    second["depends_on"] = [first["node_id"]]
    waves = {"1": [first], "2": [second]}
    if reference is None:
        reference = not later
    references = [{"id": "b-reference", "case_ref": "syntax#b-file", "outcome": "accept"}] if reference else []
    anchor = '<a id="b-reference"></a>' if reference else ""
    flow_body = (
        f'# Dispatch\n\n## Overview\n\n{anchor}List the selected file.\n'
        '```yaml\n' + yaml.safe_dump({"operation_flow": {"operations": [CALL]}}) + '```\n\n'
        '```codd-behavior\n' + yaml.safe_dump({"owns": [], "cases": references}) + '```\n'
    )
    syntax_body = (
        '# Syntax\n\n## Overview\n\n<a id="b-syntax"></a>File selection.\n'
        '<a id="b-file"></a>Listing sample succeeds.\n'
        '```codd-behavior\nowns: [syntax]\ncases:\n'
        f'  - {{id: b-file, spec: syntax, surface: {PUBLIC}, input: [sample], conditions: {{}}, outcome: accept}}\n```\n'
    )
    return waves, flow_body, syntax_body


@pytest.mark.parametrize("later", [True, False])
def test_separate_spec_owner_generated_in_dependency_order(tmp_path, monkeypatch, later):
    from codd.design_consistency import enforce_design_consistency
    from codd.planner import _validate_behavior_wave_config

    waves, flow, syntax = _split_owners(later=later)
    _validate_behavior_wave_config(waves, [])
    _configure(tmp_path, wave_config=waves)
    prompts = {}

    def generate(command, prompt):
        assert command == "fake"
        if "Node ID: design:dispatch" in prompt:
            prompts["flow"] = prompt
            return flow
        assert "Node ID: design:syntax" in prompt
        prompts["syntax"] = prompt
        return syntax

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    for wave in (1, 2):
        [result] = generator.generate_wave(tmp_path, wave, ai_command="fake")
        assert result.status == "generated"
    config = load_project_config(tmp_path)
    summary = enforce_design_consistency(tmp_path, config, complete=True)
    assert summary.owned_specifications == 1 and summary.case_declarations == (1 if later else 2)
    paths = [tmp_path / entry["output"] for entries in waves.values() for entry in entries]
    before = [path.read_bytes() for path in paths]
    assert _scaffold(tmp_path)["scripts"] == {PUBLIC: "index_core.__main__:main"}
    assert [path.read_bytes() for path in paths] == before
    if later:
        assert "case_ref" not in (tmp_path / OWNER).read_text()
        assert "later" in prompts["flow"] and "forward" in prompts["flow"]
        assert PUBLIC in prompts["syntax"] and "exact `entry_point`" in prompts["syntax"]


@pytest.mark.parametrize("later", [True, False])
@pytest.mark.parametrize("issue", [
    "wrong-id", "wrong-flat-id", "different-assignment", "duplicate-owner", "unrelated",
    "unresolved", "wrong-surface", "rejected", "extra-flow", "reversed-order", "cycle", "mixed-id",
])
def test_other_documents_cannot_authorize_publication(tmp_path, later, issue):
    waves, flow, syntax = _split_owners(later=later)
    [peer] = waves["2" if later else "1"]
    header = "---\ncodd:\n  type: design\n  node_id: design:syntax\n---\n"
    if issue == "wrong-id":
        header = header.replace("design:syntax", "design:other")
    elif issue == "wrong-flat-id":
        header = "---\nnode_id: design:other\n---\n"
    elif issue == "mixed-id":
        header = header.replace("codd:", "node_id: design:other\ncodd:")
    elif issue == "different-assignment":
        peer["behavior_owners"] = ["different"]
    elif issue == "duplicate-owner":
        waves["1"].append(dict(peer, output="docs/design/duplicate.md", node_id="design:duplicate"))
    elif issue == "unrelated":
        waves["2"][0].pop("depends_on")
    elif issue == "unresolved":
        syntax = syntax.replace("owns:", (
            f'unresolved:\n  - documents: [{OWNER}, {peer["output"]}]\n    quote: "File selection."\nowns:'
        ))
    elif issue == "wrong-surface":
        syntax = syntax.replace(PUBLIC, PUBLIC + "-other")
    elif issue == "rejected":
        syntax = syntax.replace("outcome: accept", "outcome: reject")
    elif issue == "extra-flow":
        syntax += "\n```yaml\noperation_flow:\n  operations: [{id: conflict}]\n```\n"
    elif issue == "reversed-order":
        waves["1"], waves["2"] = waves["2"], waves["1"]
    elif issue == "cycle":
        waves["1"][0]["depends_on"] = [waves["2"][0]["node_id"]]
    _configure(tmp_path, wave_config=waves)
    _write(tmp_path, OWNER, "---\ncodd:\n  type: design\n  node_id: design:dispatch\n---\n" + flow)
    _write(tmp_path, peer["output"], header + syntax)
    assert "scripts" not in _scaffold(tmp_path)


@pytest.mark.parametrize(("later", "variant", "register"), [
    (True, "transitive", True), (False, "transitive", True),
    (True, "same-wave", True), (False, "same-wave", True),
    (True, "no-assignment", False), (False, "no-assignment", True),
    (True, "forward-reference", False), (False, "missing-reference", False),
    (False, "different-case", False), (False, "opposite-outcome", False),
    (False, "ambiguous-legacy-owners", False),
])
def test_public_case_needs_the_link_for_its_generation_order(tmp_path, later, variant, register):
    reference = {"forward-reference": True, "missing-reference": False}.get(variant)
    waves, flow, syntax = _split_owners(later=later, reference=reference)
    [first], [second] = waves["1"], waves["2"]
    peer = second if later else first
    if variant == "transitive":
        middle = {"node_id": "design:link", "title": "Link", "output": "docs/design/link.md",
                  "behavior_owners": [], "owns_operation_flow": False, "depends_on": [first["node_id"]]}
        second["depends_on"] = [middle["node_id"]]
        waves = {"1": [first], "2": [middle], "3": [second]}
        _write(tmp_path, middle["output"], "# Link\n\n```codd-behavior\nowns: []\ncases: []\n```\n")
    elif variant == "same-wave":
        waves = {"1": [first, second]}
    elif variant == "no-assignment":
        peer.pop("behavior_owners")
    elif variant == "ambiguous-legacy-owners":
        peer.pop("behavior_owners")
        other = dict(peer, node_id="design:other", output="docs/design/other.md")
        waves["1"].append(other)
        second["depends_on"].append(other["node_id"])
        _write(tmp_path, other["output"], syntax)
    elif variant == "different-case":
        flow = flow.replace("syntax#b-file", "syntax#b-other")
    elif variant == "opposite-outcome":
        flow = flow.replace("outcome: accept", "outcome: reject")
    _configure(tmp_path, wave_config=waves)
    _write(tmp_path, OWNER, "---\ncodd:\n  type: design\n  node_id: design:dispatch\n---\n" + flow)
    _write(tmp_path, peer["output"], syntax)
    if register:
        from codd.design_consistency import enforce_design_consistency

        assert enforce_design_consistency(tmp_path, load_project_config(tmp_path), complete=True).owned_specifications == 1
    assert _scaffold(tmp_path).get("scripts") == ({PUBLIC: "index_core.__main__:main"} if register else None)


@pytest.mark.parametrize(("project", "override", "existing", "package", "register"), [
    ({"name": "alpha"}, "beta", None, "beta", False),
    ({"name": "alpha"}, "alpha", None, "alpha", True),
    ({"name": "alpha-core"}, "Alpha_Core", None, "alpha_core", True),
    ({"name": "alpha", "package_name": "index_core"}, "beta", None, "index_core", True),
    ({"name": "alpha"}, "beta", "detected", "detected", True),
])
def test_registration_uses_the_layout_before_scaffolding(tmp_path, project, override, existing, package, register):
    _configure(tmp_path, project={"type": "cli", "language": "python", **project})
    if existing:
        _write(tmp_path, f"lib/{existing}/__init__.py", "# author\n")
    _owner(tmp_path, [CALL])
    design = generator._resolve_layout_placement_contract(load_project_config(tmp_path), tmp_path)
    assert f"lib/{package if register else 'alpha'}/__main__.py" in design
    GreenfieldPipeline(project_name=override)._ensure_test_runner(tmp_path)
    manifest = _parse_pyproject_toml((tmp_path / "pyproject.toml").read_text())["project"]
    assert manifest["name"] == package and (tmp_path / f"lib/{package}/__main__.py").is_file()
    assert manifest.get("scripts") == ({PUBLIC: f"{package}.__main__:main"} if register else None)


_BIN = ".venv/Scripts" if os.name == "nt" else ".venv/bin"


@pytest.mark.parametrize(("command", "register"), [
    (f"env -C {_BIN} ./{PUBLIC} --all", False),
    (f"cd .venv && env LANG=C {Path(_BIN).name}/{PUBLIC}", False),
    (f"env --chdir={_BIN} ./{PUBLIC}>report", False),
    (f"env -S '{PUBLIC} --all'", False),
    (f"python {_BIN}/{PUBLIC} --check", False),
    (f"python -B other-check.py {_BIN}/{PUBLIC}", True),
    (f"env --chdir={_BIN} ./other-check {PUBLIC}", True),
    (f"env LABEL={PUBLIC} python -m pytest -k {PUBLIC}", True),
    (f"""PYTHONPATH="$PWD/lib" python -m pytest tests/{PUBLIC}""", True),
    ("""PYTEST_ADDOPTS='-W ignore:deprecated$' python -m pytest""", True),
    (f"""python -m pytest --log-file "$LOG" -k 'a$ | {PUBLIC}'""", True),
    (f"other-check '&&' {PUBLIC}", True),
    (f"other-check --message='cost $({PUBLIC})'", True),
    (f'other-check --message="cost $({PUBLIC})"', False),
    (f"python -m pytest --log-file {_BIN}/{PUBLIC}", True),
    ('env LANG=C "$CHECKER" --all', False),
    ('python -m pytest && "${CHECK_DIR}/runner"', False),
    ("sh -c 'env LANG=C $CHECKER --all'", False),
])
def test_registration_distinguishes_launches_from_values(tmp_path, command, register):
    _configure(tmp_path, verify={"test_command": command})
    _owner(tmp_path, [CALL])
    assert _scaffold(tmp_path).get("scripts") == ({PUBLIC: "index_core.__main__:main"} if register else None)


@pytest.mark.parametrize(("verify", "post", "register"), [
    ({"typecheck_command": "other-check"}, f"{_BIN}/{PUBLIC} --all", False),
    ({"typecheck_command": "other-check"}, f"env -C {_BIN} ./{PUBLIC}", False),
    ({"typecheck_command": "other-check"}, f"other-check {_BIN}/{PUBLIC}", True),
    ({"e2e_ci_command": f"{_BIN}/{PUBLIC}"}, None, False),
    ({"e2e_command": f"{_BIN}/{PUBLIC}"}, None, False),
    ({"e2e_deploy_command": f"{_BIN}/{PUBLIC}"}, None, False),
    ({"e2e_setup_command": f"{_BIN}/{PUBLIC}", "e2e_command": "other-check"}, None, False),
    ({"e2e_setup_command": f"{_BIN}/{PUBLIC}"}, None, True),
    ({"e2e_ci_command": "other-check", "e2e_command": f"{_BIN}/{PUBLIC}"}, None, True),
    ({"e2e_command": f"PATH={_BIN}:$PATH {PUBLIC}"}, None, False),
    ({"e2e_command": f"export PATH={_BIN}:$PATH && {PUBLIC}"}, None, False),
])
def test_protect_the_commands_selected_by_each_runner(tmp_path, verify, post, register):
    _configure(tmp_path, verify=verify, typecheck={"enabled": bool(post), "command": post})
    _owner(tmp_path, [CALL])
    settings = (tmp_path / "codd/codd.yaml").read_bytes()
    assert _scaffold(tmp_path).get("scripts") == ({PUBLIC: "index_core.__main__:main"} if register else None)
    assert (tmp_path / "codd/codd.yaml").read_bytes() == settings


@pytest.mark.parametrize(("invocation", "register"), [
    ("python -m index_core <file>", True),
    ("python -I -m index_core.__main__ <file>", True),
    ("python3 -m previous_core <file>", False),
    ("python -W default -m previous_core <file>", False),
    ("python -m index_core.old <file>", False),
    ("python -m $PACKAGE", False),
    ("inspect --example 'python -m another'", True),
])
def test_module_target_is_taken_from_the_declared_invocation(tmp_path, invocation, register):
    _configure(tmp_path)
    path = _owner(tmp_path, [CALL, {"id": "module", "invocation": invocation}])
    original = path.read_bytes()
    assert _scaffold(tmp_path).get("scripts") == ({PUBLIC: "index_core.__main__:main"} if register else None)
    assert path.read_bytes() == original


@pytest.mark.parametrize("source", ["pending", "module", "public"])
def test_spec_owner_only_reuses_a_public_name_in_its_dependencies(tmp_path, monkeypatch, source):
    waves, flow, syntax = _split_owners(later=source != "pending")
    _configure(tmp_path, wave_config=waves)
    if source == "module":
        flow = flow.replace(yaml.safe_dump({"operation_flow": {"operations": [CALL]}}),
                            "operation_flow:\n  operations: [{id: list, invocation: python -m index_core}]\n")
    prompts = []

    def generate(command, prompt):
        assert command == "fake"
        if "Node ID: design:dispatch" in prompt:
            return flow
        prompts.append(prompt)
        return syntax

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    for wave in ((1,) if source == "pending" else (1, 2)):
        [result] = generator.generate_wave(tmp_path, wave, ai_command="fake")
        assert result.status == "generated"
    [prompt] = prompts
    assert "Do not emit operation_flow here" in prompt
    assert (PUBLIC in prompt) == (source == "public")
    assert ("exact `entry_point`" in prompt) == (source == "public")
