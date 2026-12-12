"""The selected implement command determines how files are delivered."""

import hashlib
import json
import shlex
import subprocess
import sys
from textwrap import dedent

import pytest
from click.testing import CliRunner

from codd import implementer
from codd.ai_invoke import _CapturedFileOutput
from codd.cli import CoddCLIError, main
from codd.greenfield.implement_test_feedback import _ADVICE, DeclaredOutputs
from codd.greenfield.pipeline import GreenfieldPipeline, ImplementTaskRef
from codd.requirement_appendix import DOCUMENT_MARKER, PROVISIONAL_DECISIONS_PATH
from tests.test_implement_one_shot import DESIGN, OUTPUT, SUCCESS, Project


FILE_FORMAT = "Required output format (repeat this block for each file and output nothing else)"
DISK_FORMAT = (
    "Write the output files to disk. If you can write to disk, list only the paths "
    "of the files you wrote in your final answer, one per line, without repeating their contents."
)
FILE_FALLBACK = "Only if you cannot write to disk, return each complete file in the FILE block format below"
FILE_RETRY = "Regenerate complete files using === FILE: relative/path === headers"
STANDARD_RETRY = "Regenerate the files following the file-output contract above."
DISK_BODY = b"value = 17\n"
TRACEABILITY = (
    b"# @generated-by: codd implement\n"
    b"# @generated-from: docs/design.md (design:fixture)\n"
    b"# @design-node: docs/design.md\n"
    b"# @output-paths: src/unit.py\n\n"
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)
    root = tmp_path / "project"
    root.mkdir()
    return Project(root)


def _run(project, command=None, *, feedback=None, outputs=(OUTPUT,)):
    return implementer.Implementer(
        project.root, ai_command=command, use_derived_steps=False, sleep=lambda _: None,
    ).run_implement(implementer.ImplementSpec(DESIGN, list(outputs)), feedback=feedback)


def test_y1_standard_prompt_for_existing_output(project):
    project.put(OUTPUT, "value = 1\n")
    project.configure(override=[SUCCESS])

    _run(project, f"{project.command} override")

    [(role, prompt)] = project.calls
    assert role == "override"
    assert project.routing == [("standard", "explicit_override", False)]
    assert prompt.count(DISK_FORMAT) == 1
    assert "When you can write to disk, edit each file below in place, even for small changes." in prompt
    assert "Keep every existing line that this task does not change" in prompt
    assert FILE_FALLBACK in prompt
    assert f"=== FILE: {OUTPUT} ===\n```python\n# code\n```" in prompt
    assert "value = 1\n" in prompt
    assert FILE_FORMAT not in prompt
    assert "Your response for each path shown below MUST still be the COMPLETE" not in prompt
    assert "a small in-place edit still requires the full file content in your response" not in prompt
    assert "outside the required FILE blocks" not in prompt
    assert "=== FILE: .github/workflows/ci.yml ===" not in prompt
    assert "never nested inside the output paths." in prompt


def test_standard_prompt_preserves_quoted_output_format(project):
    example = f"{FILE_FORMAT}:\n=== FILE: {OUTPUT} ===\n```python\n# code\n```\n"
    design = project.root / DESIGN
    project.put(DESIGN, design.read_text() + f"Here is an example of a protocol:\n{example}")
    project.configure(override=[SUCCESS])

    _run(project, f"{project.command} override")

    [(_, prompt)] = project.calls
    assert DISK_FORMAT in prompt
    assert prompt.count(FILE_FORMAT) == 1
    assert example in prompt


@pytest.mark.parametrize("one_shot", [False, True], ids=["no-selector", "one-shot"])
def test_y2_prompt_bytes_match_main(project, one_shot):
    project.put(OUTPUT, "value = 1\n")
    project.configure(one_shot=one_shot, normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    _run(project, feedback="Keep this feedback verbatim.")

    [(role, prompt)] = project.calls
    assert role == ("one-shot" if one_shot else "normal")
    # SHA-256 of the same prompt captured at 744a2ac.
    assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == (
        "65628b21fd93c5d640975301340b85ce35b81c7e77c9e08015d3bbf8a042c021"
    )


def _disk_agent(project, mode, *, receiver="git"):
    project.configure()
    if receiver != "no-git":
        subprocess.run(["git", "init", "--quiet", "--template="], cwd=project.root, check=True)
    if receiver == "ignored":
        project.put(".gitignore", f"/{OUTPUT}\n")
    # The executable name selects the real disk-capture path. The fake and its
    # prompt log are outside the project so they never count as task outputs.
    agent = project.root.parent / (
        "workspace-writer" if receiver == "wrapper" else "codex-implement-stub"
    )
    prompt_log = project.root.parent / "prompts.jsonl"
    agent.write_text(
        f"#!{sys.executable}\n" + dedent(f"""\
            import json
            import sys
            from pathlib import Path

            prompt = sys.stdin.read()
            mode = sys.argv[1]
            target = Path({OUTPUT!r})
            log = Path({str(prompt_log)!r})
            reply = target.as_posix() + '\\n'
            if mode in ('write', 'write-invalid', 'write-confusable'):
                target.parent.mkdir(parents=True, exist_ok=True)
                body = {{
                    'write-invalid': 'value = (\\n',
                    'write-confusable': 'vаlue = 17\\n',
                }}.get(mode, {DISK_BODY.decode()!r})
                target.write_text(body, encoding='utf-8')
                if {FILE_FORMAT!r} in prompt:
                    reply = f'=== FILE: {{target}} ===\\n' + body
            elif mode.startswith('read-only') and ({FILE_FALLBACK!r} in prompt or {FILE_FORMAT!r} in prompt):
                reply = {SUCCESS!r}
                if mode == 'read-only-syntax' and not log.exists():
                    reply = f'=== FILE: {{target}} ===\\nvalue = (\\n'
            elif mode == 'appendix-header-after-write':
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes({DISK_BODY!r})
                if not log.exists():
                    reply = '=== FILE: {PROVISIONAL_DECISIONS_PATH.as_posix()} ===\\nReplaced requirements.\\n'
            with log.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps([prompt, reply]) + '\\n')
            print(reply, end='')
            """),
        encoding="utf-8",
    )
    agent.chmod(0o755)
    return shlex.join([str(agent), mode])


def _disk_agent_calls(project):
    return [json.loads(line) for line in (project.root.parent / "prompts.jsonl").read_text().splitlines()]


def test_y3_paths_only_delivers_disk_contents(project):
    result = _run(project, _disk_agent(project, "write"))

    assert result.generated_files == [project.root / OUTPUT]
    assert result.generated_files[0].read_bytes() == TRACEABILITY + DISK_BODY
    [(_, reply)] = _disk_agent_calls(project)
    assert reply == f"{OUTPUT}\n"


@pytest.mark.parametrize("receiver", ["no-git", "ignored", "wrapper"])
def test_standard_delivers_files_git_capture_misses(project, receiver):
    command = _disk_agent(project, "write", receiver=receiver)

    result = CliRunner().invoke(main, [
        "implement", "run", "--task", DESIGN, "--path", str(project.root),
        "--use-derived-steps", "false", "--no-coverage-gate", "--ai-cmd", command,
    ])

    assert result.exit_code == 0, result.output
    assert (project.root / OUTPUT).read_bytes() == TRACEABILITY + DISK_BODY
    [(prompt, reply)] = _disk_agent_calls(project)
    assert reply == (
        f"{OUTPUT}\n" if DISK_FORMAT in prompt else f"=== FILE: {OUTPUT} ===\n{DISK_BODY.decode()}"
    )


@pytest.mark.parametrize("mode, reason", [
    ("write-invalid", "syntax gate rejected"),
    ("write-confusable", "confusable"),
])
def test_path_delivery_runs_content_gates(project, mode, reason):
    project.config["implement"].update(syntax_gate=True, confusable_check=True, syntax_gate_max_attempts=1)
    command = _disk_agent(project, mode, receiver="ignored")

    with pytest.raises(CoddCLIError, match=reason):
        _run(project, command)


def test_path_delivery_uses_only_existing_paths_inside_output_scope(project, monkeypatch):
    project.configure()
    foreign = project.put("src-other/foreign.py", "legacy = 4\n")
    alias = project.root / "src/alias.py"

    def write_and_report(command, prompt, **kwargs):
        project.put(OUTPUT, DISK_BODY.decode())
        alias.symlink_to(foreign)
        return f"{OUTPUT}\n{foreign.relative_to(project.root)}\n{foreign}\nsrc/missing.py\nsrc/alias.py\n"

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", write_and_report)

    result = _run(project, f"{project.command} override", outputs=("src",))

    assert result.generated_files == [project.root / OUTPUT]
    assert foreign.read_text() == "legacy = 4\n"


def test_y4_paths_only_without_writes_is_rejected(project):
    project.config["implement"]["no_usable_file_retries"] = 1
    with pytest.raises(CoddCLIError, match="produced 0 generated files.*did not produce any file changes"):
        _run(project, _disk_agent(project, "path-only"))

    assert not (project.root / OUTPUT).exists()
    (first, first_reply), (retry, retry_reply) = _disk_agent_calls(project)
    assert first_reply == retry_reply == f"{OUTPUT}\n"
    assert all(DISK_FORMAT in prompt and FILE_FALLBACK in prompt for prompt in (first, retry))
    assert STANDARD_RETRY not in first and STANDARD_RETRY in retry
    assert FILE_RETRY not in retry


def test_read_only_command_delivers_file_block_on_first_attempt(project):
    project.put(OUTPUT, "value = 1\n")
    result = _run(project, _disk_agent(project, "read-only"))

    [(prompt, reply)] = _disk_agent_calls(project)
    assert DISK_FORMAT in prompt and FILE_FALLBACK in prompt
    assert reply == SUCCESS
    assert result.generated_files[0].read_bytes() == TRACEABILITY + b"value = 2\n"


@pytest.mark.parametrize("after_one_shot", [False, True], ids=["explicit", "after-one-shot"])
def test_read_only_command_can_repair_syntax_through_file_blocks(project, after_one_shot):
    project.config["implement"]["syntax_gate"] = True
    command = _disk_agent(project, "read-only-syntax")
    if after_one_shot:
        project.config["ai_commands"]["implement"] = command
        project.configure(**{"one-shot": ["no files"]})
        result = _run(project)
        assert project.routing == [("one_shot", "complete_context", False), ("standard", "no_usable_output", True)]
    else:
        result = _run(project, command)

    (first, _), (retry, reply) = _disk_agent_calls(project)
    assert all(DISK_FORMAT in prompt and FILE_FALLBACK in prompt for prompt in (first, retry))
    assert "Regenerate ALL files for this task" in retry
    assert reply == SUCCESS
    assert result.generated_files[0].read_bytes() == TRACEABILITY + b"value = 2\n"


def test_read_only_command_delivers_on_the_only_owner_repair_attempt(project, monkeypatch):
    command = _disk_agent(project, "read-only")
    monkeypatch.setattr(implementer, "_implementation_steps_context", lambda *args, **kwargs: None)
    pipeline = GreenfieldPipeline(ai_command=command, echo=lambda _: None)
    scope = DeclaredOutputs(project.root, [OUTPUT])
    task = ImplementTaskRef("owner", DESIGN, (OUTPUT,), expected_outputs=(OUTPUT,))

    assert "owner" in pipeline._reimplement_tasks(
        project.root, [task], _ADVICE, project.config, feedback_output_paths=scope,
    )
    [(prompt, reply)] = _disk_agent_calls(project)
    assert DISK_FORMAT in prompt and FILE_FALLBACK in prompt
    assert _ADVICE in prompt
    assert reply == SUCCESS
    assert (project.root / OUTPUT).read_bytes() == TRACEABILITY + b"value = 2\n"


def test_partial_existing_output_keeps_its_safety_rule(project):
    partial = "src/partial.py"
    original = "# " + "x" * 80 + "\n"
    existing = project.put(partial, original)

    result = _run(project, _disk_agent(project, "read-only"), outputs=(OUTPUT, partial))

    [(prompt, _)] = _disk_agent_calls(project)
    assert "Safety rule for PARTIAL/OMITTED files without a FULL copy" in prompt
    assert "whole-file response requirements above" not in prompt
    assert "read the full file before editing it" in prompt
    assert "text blocks are ignored once files have been changed on disk" in prompt
    assert "If you cannot read and edit files on disk, omit those files" in prompt
    assert result.generated_files == [project.root / OUTPUT]
    assert existing.read_text() == original


@pytest.mark.parametrize("first_write", [True, False], ids=["disk-rejection", "no-disk-write"])
def test_disk_rejections_use_disk_contract(project, monkeypatch, first_write):
    project.config["implement"]["no_usable_file_retries"] = 1
    project.config["implement"]["syntax_gate"] = True
    project.configure()
    prompts = []
    responses = iter([
        ("../outside.py", "value = 1\n"),
        (OUTPUT, "value = (\n"),
        (OUTPUT, DISK_BODY.decode("utf-8")),
    ])

    def fake_invoke(command, prompt, **kwargs):
        prompts.append(prompt)
        path, body = next(responses)
        if len(prompts) == 1 and not first_write:
            raise ValueError("AI command did not produce any file changes")
        return _CapturedFileOutput(f"=== FILE: {path} ===\n{body}", {project.root / path})

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", fake_invoke)

    result = _run(project, f"{project.command} override")

    first, scope_retry, syntax_retry = prompts
    assert all(DISK_FORMAT in prompt and FILE_FALLBACK in prompt for prompt in prompts)
    assert all(FILE_FORMAT not in prompt and FILE_RETRY not in prompt for prompt in prompts)
    assert STANDARD_RETRY in scope_retry and STANDARD_RETRY in syntax_retry
    assert "A previous implementation attempt produced no usable files." not in first
    assert "A previous implementation attempt produced no usable files." in scope_retry
    assert "Regenerate ALL files for this task" in syntax_retry
    assert result.generated_files[0].read_bytes() == TRACEABILITY + DISK_BODY


@pytest.mark.parametrize("direct_write", [True, False], ids=["disk", "stdout-header"])
def test_appendix_rejection_preserves_the_appendix(project, monkeypatch, direct_write):
    original = f"{DOCUMENT_MARKER}\nExisting requirements.\n"
    appendix = project.put(PROVISIONAL_DECISIONS_PATH, original)
    project.config["implement"]["no_usable_file_retries"] = 1
    project.configure()
    prompts = []

    def fake_invoke(command, prompt, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            if direct_write:
                appendix.write_text("Replaced requirements.\n", encoding="utf-8")
                return SUCCESS
            return f"=== FILE: {PROVISIONAL_DECISIONS_PATH} ===\nReplaced requirements.\n"
        return SUCCESS

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", fake_invoke)

    result = _run(project, f"{project.command} override")

    first, retry = prompts
    assert all(DISK_FORMAT in prompt and FILE_FALLBACK in prompt for prompt in (first, retry))
    assert STANDARD_RETRY in retry and FILE_RETRY not in retry
    assert appendix.read_bytes() == original.encode("utf-8")
    assert result.generated_files == [project.root / OUTPUT]


def test_appendix_stdout_header_is_rejected_even_with_disk_changes(project):
    original = f"{DOCUMENT_MARKER}\nExisting requirements.\n"
    appendix = project.put(PROVISIONAL_DECISIONS_PATH, original)
    project.config["implement"]["no_usable_file_retries"] = 1

    result = _run(project, _disk_agent(project, "appendix-header-after-write"))

    (first, _), (retry, reply) = _disk_agent_calls(project)
    assert all(DISK_FORMAT in prompt and FILE_FALLBACK in prompt for prompt in (first, retry))
    assert "Cannot overwrite the managed requirements appendix" in retry
    assert STANDARD_RETRY in retry and FILE_RETRY not in retry
    assert reply == f"{OUTPUT}\n"
    assert appendix.read_bytes() == original.encode("utf-8")
    assert result.generated_files[0].read_bytes() == TRACEABILITY + DISK_BODY
