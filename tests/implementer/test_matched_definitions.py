"""Names fixed by another step reach the step that must match them, and drafts read the intended item."""

import json

import pytest

from codd import implementer
from codd.dag import Node
from codd.greenfield.implement_test_feedback import DeclaredOutputs
from codd.llm.plan_deriver import (
    DerivedTask, DerivedTaskCacheRecord, SubprocessAiCommandPlanDeriver, write_derived_task_cache,
)


DESIGN = "docs/ledger.md"
STORE = "lib/store.py"
WRITER = "lib/history.py"
CHECK = "checks/test_history.py"
SCHEMA = 'SCHEMA = "CREATE TABLE history (recorded_at TEXT, operator_ref INTEGER)"\n'
SEVERAL = "One name can label the control a person operates"
RECEIVED = "Follow a specified message to the text the caller finally receives"


def _task(name, path, *uses):
    return DerivedTask(
        name, f"Prepare {name}", f"Assigned work for {name}.", DESIGN, "detailed",
        expected_outputs=[path], dependencies=list(uses), approved=True,
    )


@pytest.fixture
def requests(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / DESIGN).write_text("Keep who changed an entry and when. The history step receives an open connection.\n")
    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)
    monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: {
        "project": {"name": "ledger", "language": "python", "type": "library"},
        "scan": {"source_dirs": ["lib"], "test_dirs": ["checks"]},
        "ai_commands": {"implement": "local", "implement_one_shot": "once"},
    })

    def run(owner, *peers, files=None, **options):
        for name, content in (files or {}).items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        write_derived_task_cache(
            tmp_path / ".codd/derived_tasks/approved.yaml",
            DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [DESIGN], [*peers, owner]),
        )
        calls = []

        def respond(command, prompt, **kwargs):
            calls.append((command, " ".join(prompt.split())))
            return "".join(f"=== FILE: {path} ===\nvalue = 1\n" for path in owner.expected_outputs)

        monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", respond)
        implementer.implement_tasks(
            tmp_path, design=DESIGN, expected_outputs=owner.expected_outputs, output_paths=["lib", "checks"],
            task_title=owner.title, task_description=owner.description, use_derived_steps=False, **options,
        )
        [call] = calls
        return call

    return run


def test_plan_request_links_a_step_to_the_definitions_it_must_match(tmp_path):
    (tmp_path / "codd").mkdir()
    (tmp_path / "codd/codd.yaml").write_text("project:\n  name: ledger\n  language: python\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / DESIGN).write_text("Keep history.\n")
    seen = []

    class Planner:
        def invoke(self, prompt, model=None):
            seen.append(" ".join(prompt.split()))
            return json.dumps({"tasks": [_task("store", STORE).to_dict(), _task("history", WRITER, "store").to_dict()]})

        def provider_id(self, model=None):
            return "fake"

    node = Node(id=DESIGN, kind="design_doc", path=DESIGN, attributes={"content": "Keep history.", "frontmatter": {}})
    tasks = SubprocessAiCommandPlanDeriver(Planner()).derive_tasks([node], "detailed", {"project_root": tmp_path})
    [prompt] = seen
    definition = prompt.split("Define `dependencies` precisely:", 1)[1].split("Apply the V-model:", 1)[0]
    for phrase in ("will import, include, or invoke at build/run time", "not merely tasks it conceptually verifies",
                   "defines any stored table, file or message format this task reads or writes directly without importing it",
                   "unless the documents already fix every name and format", "never the reverse",
                   "must not form a cycle: where both directions apply, keep only the import"):
        assert phrase in definition
    assert [task.dependencies for task in tasks] == [[], ["store"]]


@pytest.mark.parametrize("large", [False, True])
def test_a_declared_definition_reaches_the_step_that_never_imports_it(requests, large):
    files = {STORE: SCHEMA + ("#" + "x" * 21_000 + "\n" if large else "")}
    store = _task("store", STORE)
    command, prompt = requests(_task("history", WRITER, "store"), store, files=files)
    if large:
        # The file no longer fits, so the step works where it can open the named path.
        assert command == "local" and STORE in prompt and "operator_ref" not in prompt
    else:
        assert command == "once" and "recorded_at TEXT, operator_ref INTEGER" in prompt

    command, prompt = requests(_task("history", WRITER), store, files=files)
    assert "operator_ref" not in prompt


@pytest.mark.parametrize("mode", ["source", "test", "repair", "rederive"])
def test_reading_rules_reach_only_the_step_that_needs_them(tmp_path, requests, mode):
    history = _task("history", WRITER)
    check = _task("check", CHECK, "history")
    owner, peers = (history, [check]) if mode == "source" else (check, [history])
    options = {}
    if mode == "repair":
        scope = DeclaredOutputs(tmp_path, owner.expected_outputs)
        scope.recipient = "test"
        options.update(_feedback_outputs=scope, _single_attempt=True, feedback="Two items share the name.")
    elif mode == "rederive":
        options.update(_from_verification=True, _rederived_tests=owner.expected_outputs)
    _, prompt = requests(owner, *peers, files={WRITER: "def record(connection): ...\n"}, **options)
    assert (RECEIVED in prompt) == (mode == "source")
    assert prompt.count(SEVERAL) == (mode != "source")
    if mode != "source":
        for phrase in ("Select by kind, purpose and owner as well", "relate items within one read or compare their values",
                       "from the place and scope in which its user receives it", "Match by role and owning record"):
            assert phrase in prompt
    if mode == "test":
        # Selecting one item must not hide an unexpected duplicate or a missing one.
        assert "Fail on missing or ambiguous required matches and forbidden duplicates" in prompt
    if mode == "source":
        assert "Do not invent a fixed response value when the design leaves it open" in prompt
