"""The selected implement command determines how files are delivered."""

import hashlib
import json
import shlex
import subprocess
import sys

import pytest

from codd import implementer
from codd.ai_invoke import _CapturedFileOutput
from codd.cli import CoddCLIError
from codd.requirement_appendix import DOCUMENT_MARKER, PROVISIONAL_DECISIONS_PATH
from tests.test_implement_one_shot import DESIGN, OUTPUT, SUCCESS, Project


FILE_FORMAT = "Required output format (repeat this block for each file and output nothing else)"
DISK_FORMAT = (
    "Write the output files to disk. In your final answer, list only the paths "
    "of the files you wrote, one per line. Do not include file contents."
)
FILE_RETRY = "Regenerate complete files using === FILE: relative/path === headers"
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


def _run(project, command=None, *, feedback=None):
    return implementer.Implementer(
        project.root, ai_command=command, use_derived_steps=False, sleep=lambda _: None,
    ).run_implement(implementer.ImplementSpec(DESIGN, [OUTPUT]), feedback=feedback)


def test_y1_standard_prompt_for_existing_output(project):
    project.put(OUTPUT, "value = 1\n")
    project.configure(override=[SUCCESS])

    _run(project, f"{project.command} override")

    [(role, prompt)] = project.calls
    assert role == "override"
    assert project.routing == [("standard", "explicit_override", False)]
    assert prompt.count(DISK_FORMAT) == 1
    assert "Edit each file below directly on disk. Keep every existing line" in prompt
    assert "Edit the file on disk even when the requested change is small." in prompt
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
        "f0623987243857556993ceb926c655278fe840dcecc54260dfc337934ce79ec1"
    )


def _disk_agent(project, mode):
    project.configure()
    subprocess.run(["git", "init", "--quiet", "--template="], cwd=project.root, check=True)
    # The executable name selects the real disk-capture path. The fake and its
    # prompt log are outside the project so they never count as task outputs.
    agent = project.root.parent / "codex-implement-stub"
    prompt_log = project.root.parent / "prompts.jsonl"
    agent.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "prompt = sys.stdin.read()\n"
        f"with Path({str(prompt_log)!r}).open('a', encoding='utf-8') as log:\n"
        "    log.write(json.dumps(prompt) + '\\n')\n"
        f"target = Path({OUTPUT!r})\n"
        f"if sys.argv[1] == 'write' and {DISK_FORMAT!r} in prompt:\n"
        "    target.parent.mkdir(parents=True, exist_ok=True)\n"
        f"    target.write_bytes({DISK_BODY!r})\n"
        f"if sys.argv[1] == 'fallback' and {FILE_RETRY!r} in prompt:\n"
        f"    print({SUCCESS!r}, end='')\n"
        "else:\n"
        "    print(target.as_posix())\n",
        encoding="utf-8",
    )
    agent.chmod(0o755)
    return shlex.join([str(agent), mode])


def test_y3_paths_only_delivers_disk_contents(project):
    result = _run(project, _disk_agent(project, "write"))

    assert result.generated_files == [project.root / OUTPUT]
    assert result.generated_files[0].read_bytes() == TRACEABILITY + DISK_BODY


def test_y4_paths_only_without_writes_is_rejected(project):
    project.config["implement"]["no_usable_file_retries"] = 1
    with pytest.raises(CoddCLIError, match="produced 0 generated files.*did not produce any file changes"):
        _run(project, _disk_agent(project, "path-only"))

    assert not (project.root / OUTPUT).exists()


def test_no_write_retry_restores_stdout_contract(project):
    project.put(OUTPUT, "value = 1\n")
    project.config["implement"]["no_usable_file_retries"] = 1

    result = _run(project, _disk_agent(project, "fallback"))

    first, retry = [
        json.loads(line) for line in (project.root.parent / "prompts.jsonl").read_text().splitlines()
    ]
    assert DISK_FORMAT in first and FILE_RETRY not in first
    assert DISK_FORMAT not in retry and FILE_FORMAT in retry
    assert "Your response for each path shown below MUST still be the COMPLETE" in retry
    assert "outside the required FILE blocks" in retry
    assert "=== FILE: .github/workflows/ci.yml ===" in retry
    assert "A previous implementation attempt produced no usable files." in retry
    assert FILE_RETRY in retry
    assert result.generated_files[0].read_bytes() == TRACEABILITY + b"value = 2\n"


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
    assert all(DISK_FORMAT in prompt and FILE_FORMAT not in prompt for prompt in (first, syntax_retry))
    assert all(FILE_RETRY not in prompt for prompt in (first, syntax_retry))
    assert (DISK_FORMAT in scope_retry) == first_write
    assert (FILE_FORMAT in scope_retry) != first_write
    assert (FILE_RETRY in scope_retry) != first_write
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
    assert DISK_FORMAT in first
    assert (DISK_FORMAT in retry) == direct_write
    assert (FILE_RETRY in retry) != direct_write
    assert appendix.read_bytes() == original.encode("utf-8")
    assert result.generated_files == [project.root / OUTPUT]
