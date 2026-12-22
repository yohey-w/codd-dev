"""Capture the generated input at the command boundary, using only local artifacts."""

from dataclasses import replace

import pytest

from codd import implementer
from codd.greenfield.implement_test_feedback import DeclaredOutputs
from codd.llm.plan_deriver import DerivedTask, DerivedTaskCacheRecord, write_derived_task_cache


DESIGN = "docs/frames.md"
API = "lib/frames/__init__.py"
CODEC = "lib/frames/codec.py"
READER = "checks/capture.py"
PADDING = "#" + "z" * 21_000 + "\n"
FACADE = "from frames.codec import (decode as unpack,)\n__all__ = ('unpack',)\n"
DEFINITION = (
    "async def decode(\n    packet: bytes, /, *, block_length: int,\n) -> str:\n"
    "    return internal_decoder(packet, block_length)\n"
)


def task(name, *paths, uses=()):
    return DerivedTask(
        name, f"Prepare {name}", f"Assigned work for {name}", DESIGN, "detailed",
        expected_outputs=list(paths), dependencies=list(uses), approved=True,
    )


COMMAND = task("command", "lib/run.py", uses=("api",))
EXPORTS = task("api", API, uses=("codec",))
IMPLEMENTATION = task("codec", CODEC)
CAPTURE = task("capture", READER, uses=("codec",))
CHECK = task("roundtrip", "checks/test_frames.py", uses=("capture",))


@pytest.fixture
def generate(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / DESIGN).write_text("Transform frames and verify the decoded values.\n")
    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)

    def run(owner, *peers, files, language="python", limit=20_000, settings=None, context=(),
            manual=False, overwrite=None, **options):
        config = {
            "project": {"name": "frames", "language": language, "type": "library"},
            "scan": {"source_dirs": ["lib"], "test_dirs": ["checks"]},
            "ai_commands": {"implement": "local", "implement_one_shot": "once"},
            "implement": {"dependency_artifact_files_prompt_limit": limit},
        }
        if settings:
            config.update(settings)
        monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: config)
        for name, content in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        write_derived_task_cache(
            tmp_path / ".codd/derived_tasks/approved.yaml",
            DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [DESIGN], [owner, *peers]),
        )
        calls = []

        def respond(command, prompt, **kwargs):
            calls.append((command, prompt))
            reply = "".join(f"=== FILE: {p} ===\nvalue = 1\n" for p in owner.expected_outputs)
            if overwrite and command == "once":
                reply += f"=== FILE: {overwrite} ===\nvalue = 2\n"
            return reply

        monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", respond)
        [result] = implementer.implement_tasks(
            tmp_path, design=DESIGN, expected_outputs=owner.expected_outputs, output_paths=["lib", "checks", *context],
            task_title="" if manual else owner.title, task_description="" if manual else owner.description,
            use_derived_steps=False, **options,
        )
        assert set(result.generated_files) == {tmp_path / name for name in owner.expected_outputs}
        for name, content in files.items():
            assert (tmp_path / name).read_text() == content
        return calls

    return run


def test_hidden_helper_member_keeps_receiver_and_modifier_alongside_visible_method(generate):
    helper = (
        "class Sample:\n"
        "    @property\n"
        "    def width(self) -> int: return self.private_count\n"
        "    def unrelated(self, marker): return marker\n"
    )
    method = "class Decoder:\n    def width(self, packet: bytes) -> int: return len(packet)\n"
    [(command, prompt)] = generate(
        CHECK, CAPTURE, IMPLEMENTATION, files={READER: helper + PADDING, CODEC: method},
    )
    assert command == "local" and "Write the output files to disk" in prompt
    assert f"Direct test dependency (read-only reference)\n--- DEPENDENCY ARTIFACT {READER} " in prompt
    assert prompt.count(method) == 1
    assert f"{READER} Sample :: @property def width(self) -> int" in prompt
    assert f"same name in {CODEC} Decoder" in prompt
    assert "private_count" not in prompt and "def unrelated" not in prompt


@pytest.mark.parametrize("case", ["same", "other-owner", "ambiguous", "private", "comment", "not-visible"])
def test_name_alone_does_not_rescue_an_omitted_helper(generate, case):
    helper = "class Result:\n    @property\n    def width(self) -> int: return 1\n"
    method = "class Decoder:\n    def width(self, packet): return len(packet)\n"
    owner, reader = CHECK, CAPTURE
    peers = []
    files = {}
    if case == "same":
        method = helper.replace("Result", "Decoder")
    elif case == "other-owner":
        reader = replace(reader, dependencies=[])
        peers = [task("other", "lib/other.py", uses=("codec",))]
        owner = replace(owner, dependencies=["capture", "other"])
        files["lib/other.py"] = "constant = 42\n"
    elif case == "ambiguous":
        helper += helper.replace("Result", "Another")
    elif case == "private":
        helper = helper.replace("Result", "_Result")
    elif case == "comment":
        method = "# def width(self, packet): ...\n"
    else:
        method += PADDING
    [(command, prompt)] = generate(
        owner, reader, IMPLEMENTATION, *peers, files={**files, READER: helper + PADDING, CODEC: method},
    )
    assert command == "local"
    assert "Result :: " not in prompt and "Dependency declarations for calls" not in prompt
    assert (method in prompt) == (case != "not-visible")


@pytest.mark.parametrize("source", ["frames.codec", ".codec"])
def test_explicit_public_alias_survives_large_earlier_exports_on_the_one_shot_route(generate, source, capsys):
    # A dense first origin would consume the rest of the budget if iterated exhaustively.
    names = [f"edit_{i}" for i in range(32)]
    other = "lib/frames/edits.py"
    visible = "lib/frames/meta.py"
    hub = (
        f"from .edits import {', '.join(names)}\n"
        f"from {source} import (\n    decode as unpack,\n    local_only,\n)\n"
        f"__all__ = {tuple([*names, 'unpack'])!r}\n"
    )
    text = "version = 'visible first'\n"
    files = {
        API: hub, visible: text,
        other: "".join(f"def {name}(item, *, replacement: str): return item\n" for name in names) + PADDING,
        CODEC: DEFINITION + "def local_only(hidden_kw): return 3\n" + PADDING,
    }
    limit = len(hub) + len(text) + 950
    [(command, prompt)] = generate(
        COMMAND, replace(EXPORTS, dependencies=["meta", "edits", "codec"]), IMPLEMENTATION,
        task("edits", other), task("meta", visible), files=files, limit=limit,
    )
    assert command == "once" and "incomplete_distant_artifacts=2" in capsys.readouterr().err
    assert prompt.count(hub) == prompt.count(text) == 1
    assert f"--- DEPENDENCY ARTIFACT {CODEC} (path only" in prompt
    assert f"{API} :: unpack from {CODEC} :: async def decode(packet: bytes, /, *, block_length: int) -> str" in prompt
    assert "def edit_0(" in prompt and "def edit_31(" not in prompt
    assert "hidden_kw" not in prompt and "internal_decoder" not in prompt
    assert "Write the output files to disk" not in prompt


@pytest.mark.parametrize("change", [
    "private", "dynamic", "mutated", "ambiguous", "star", "conditional", "rebound", "nested",
    "different-module", "wrong-root", "unapproved", "unselected", "competing", "unreadable", "syntax",
])
def test_no_inferred_origin_or_nonpublic_definition(generate, change):
    hub, content = FACADE, DEFINITION
    api, origin = EXPORTS, IMPLEMENTATION
    peers = []
    extra = {}
    if change == "private":
        hub = hub.split("__all__")[0]
    elif change == "dynamic":
        hub = hub.replace("('unpack',)", "discover()")
    elif change == "mutated":
        hub += "__all__ += more\n"
    elif change == "ambiguous":
        hub = "from .fallback import decode as unpack\n" + hub
    elif change == "star":
        hub = "from .codec import *\n__all__ = ['decode']\n"
    elif change == "conditional":
        hub = "if enabled:\n    " + hub
    elif change == "rebound":
        content += "decode = select()\n"
    elif change == "nested":
        content = "class Alternative:\n    def decode(self, block_length): return 5\n"
    elif change == "different-module":
        hub = hub.replace("frames.codec", "another.codec")
    elif change == "wrong-root":
        hub = hub.replace("frames.codec", "codec")
    elif change == "unapproved":
        origin = replace(origin, approved=False)
    elif change == "unselected":
        api = replace(api, dependencies=[])
    elif change == "competing":
        peers.append(task("alternative", "lib/frames/codec/__init__.py"))
        extra["lib/frames/codec/__init__.py"] = "def decode(ambiguous_kw): pass\n"
    elif change == "syntax":
        content += "if (\n"
    files = {API: hub, **extra}
    if change != "unreadable":
        files[CODEC] = content + PADDING
    [(command, prompt)] = generate(COMMAND, api, origin, *peers, files=files)
    assert command == "once" and hub in prompt
    assert "block_length" not in prompt and "ambiguous_kw" not in prompt
    assert "Dependency declarations for calls" not in prompt


def test_one_shot_cannot_overwrite_an_unseen_file_based_on_added_header(tmp_path, generate, capsys):
    sibling = "lib/notes.txt"
    calls = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, overwrite=sibling,
        files={API: FACADE, CODEC: DEFINITION + PADDING, sibling: "block_length"},
    )
    assert [command for command, _ in calls] == ["once", "local"]
    assert all("block_length: int" in prompt for _, prompt in calls)
    assert "unseen_existing_output" in capsys.readouterr().err
    assert (tmp_path / sibling).read_text() == "block_length"


@pytest.mark.parametrize("mode", [
    "manual", "configured", "feedback", "repair", "mixed", "mixed-producer", "duplicate", "alias", "excluded",
    "duplicate-id", "unknown-output",
])
def test_supplement_requires_a_single_approved_draft_scope(tmp_path, generate, mode):
    owner, api = COMMAND, EXPORTS
    peers = []
    options = {}
    if mode == "manual":
        options["manual"] = True
    elif mode == "configured":
        options["settings"] = {"implement": {"implement_targets": {DESIGN: COMMAND.expected_outputs}}}
    elif mode == "feedback":
        options["feedback"] = "Review the transformation."
    elif mode == "repair":
        scope = DeclaredOutputs(tmp_path, owner.expected_outputs)
        scope.recipient = "body"
        options.update(_feedback_outputs=scope, _single_attempt=True)
    elif mode == "mixed":
        owner = replace(owner, expected_outputs=[*owner.expected_outputs, "checks/test_run.py"])
    elif mode == "mixed-producer":
        api = replace(api, expected_outputs=[API, "checks/test_api.py"])
    elif mode in ("duplicate", "alias"):
        out = owner.expected_outputs[0]
        peers.append(task("second", out if mode == "duplicate" else f"./{out}"))
    elif mode == "duplicate-id":
        peers.append(task("codec", "lib/disputed.py"))
    elif mode == "unknown-output":
        owner = replace(owner, expected_outputs=[*owner.expected_outputs, "lib/notes.md"])
    else:
        options["settings"] = {
            "scan": {"source_dirs": ["lib"], "test_dirs": ["checks"], "exclude": [CODEC]},
        }
    [(_, prompt)] = generate(
        owner, api, IMPLEMENTATION, *peers, files={API: FACADE, CODEC: DEFINITION + PADDING}, **options,
    )
    assert FACADE in prompt and "block_length" not in prompt
    assert "Dependency declarations for calls" not in prompt


def test_an_already_visible_definition_is_not_repeated(generate):
    [(command, prompt)] = generate(COMMAND, EXPORTS, IMPLEMENTATION, files={API: FACADE, CODEC: DEFINITION})
    assert command == "once" and prompt.count(DEFINITION) == 1
    assert "Dependency declarations for calls" not in prompt


@pytest.mark.parametrize("overflow", [False, True])
def test_output_visibility_is_independent_of_an_omitted_dependency(generate, overflow):
    # Place the declaration beyond the prefix of an oversized existing output.
    content = (PADDING if overflow else "# more detail\n" * 80) + DEFINITION
    [(command, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, files={API: FACADE, CODEC: content},
        context=[CODEC], limit=len(FACADE) + 550,
    )
    assert FACADE in prompt and f"--- DEPENDENCY ARTIFACT {CODEC} (path only" in prompt
    assert "Dependency declarations for calls" not in prompt
    assert (command == "local") == ("PARTIAL EXISTING FILE" in prompt) == overflow
    assert prompt.count(DEFINITION.rstrip()) == int(not overflow)
    assert ("block_length" in prompt) == (not overflow)


def test_a_producer_with_a_design_note_still_has_a_unique_source_role(generate):
    note = "docs/encoding.md"
    [(_, prompt)] = generate(
        COMMAND, EXPORTS, replace(IMPLEMENTATION, expected_outputs=[CODEC, note]),
        files={API: FACADE, CODEC: DEFINITION + PADDING, note: "Additional explanation."},
    )
    assert f"{API} :: unpack from {CODEC} :: async def decode(" in prompt
    assert "block_length: int" in prompt and "internal_decoder" not in prompt
    assert "Additional explanation." not in prompt


@pytest.mark.parametrize("available", [0, 1, 900])
def test_only_whole_declarations_fit_after_the_last_full_file(generate, available):
    first = "lib/frames/dictionary.py"
    text = "# 字\n" * 45
    files = {API: FACADE, CODEC: DEFINITION + PADDING, first: text}
    [(command, prompt)] = generate(
        COMMAND, replace(EXPORTS, dependencies=["dictionary", "codec"]), task("dictionary", first),
        IMPLEMENTATION, files=files, limit=len(text) + len(FACADE) + available,
    )
    assert command == "once" and text in prompt and FACADE in prompt
    assert ("async def decode" in prompt) == ("block_length: int) -> str" in prompt) == (available == 900)
    assert "internal_decoder" not in prompt


def test_one_origin_cannot_exceed_the_existing_signature_cap(generate):
    from codd.implement_oracle_scope import _SIGNATURE_SURFACE_MAX_BYTES

    names = [f"encode_{i}" for i in range(80)]
    hub = f"from .codec import {', '.join(names)}\n__all__ = {names!r}\n"
    content = "".join(f"def {name}(value, *, scale_factor: float) -> bytes: return b''\n" for name in names)
    [(_, prompt)] = generate(COMMAND, EXPORTS, IMPLEMENTATION, files={API: hub, CODEC: content + PADDING})
    extra = prompt.split("Dependency declarations for calls", 1)[1].split("\n\n", 1)[0]
    lines = extra.splitlines()[1:]
    assert 0 < len(lines) < len(names)
    assert sum(len(line) + 1 for line in lines) <= _SIGNATURE_SURFACE_MAX_BYTES
    assert all(line.endswith("*, scale_factor: float) -> bytes") for line in lines)


def test_named_module_reexport_keeps_the_existing_name_surface(generate):
    outlet, source = "lib/public.ts", "lib/format.ts"
    hub = 'export { format as present } from "./format.js";\n'
    files = {
        outlet: hub,
        source: "export async function format(raw: number, digits: number): Promise<string> "
                "{ return raw.toFixed(digits); }\n//" + PADDING,
    }
    [(command, prompt)] = generate(
        task("report", "lib/report.ts", uses=("api",)), task("api", outlet, uses=("codec",)),
        task("codec", source), files=files, language="typescript",
    )
    assert command == "once" and hub in prompt
    assert "Exported symbols: format" in prompt and "toFixed" not in prompt
    assert f"{outlet} :: present from {source} :: async function format(raw: number, digits: number)" in prompt
    assert "Promise<string>" in prompt


@pytest.mark.parametrize("case", ["two-origins", "comment", "inline-body", "types-only"])
def test_forwarding_does_not_guess_between_sources_or_expose_internal_text(generate, case):
    hub = 'export { format as present } from "./format.js";\n'
    parameter = "raw: number"
    extra = {}
    if case == "two-origins":
        extra["lib/format.js"] = "export function format(other) { return other; }\n//" + PADDING
    elif case == "comment":
        parameter += " /* internal note */"
    elif case == "inline-body":
        parameter = "raw = () => internal()"
    else:
        hub = hub.replace("export {", "export type {")
    source = f"export function format({parameter}) {{ return raw; }}\n//" + PADDING
    [(_, prompt)] = generate(
        task("report", "lib/report.ts", uses=("api",)), task("api", "lib/public.ts", uses=("codec",)),
        task("codec", "lib/format.ts", *extra),
        files={"lib/public.ts": hub, "lib/format.ts": source, **extra}, language="typescript",
    )
    assert hub in prompt and "Dependency declarations for calls" not in prompt
    assert "internal note" not in prompt and "internal()" not in prompt


def test_direct_signature_floor_is_not_repeated_when_a_visible_export_has_the_same_name(generate):
    reader, source = "checks/read.ts", "lib/stream.ts"
    files = {
        reader: "export function lengthOf(result: string): number { return result.length; }\n//" + PADDING,
        source: "export function lengthOf(): number { return 3; }\n",
    }
    [(command, prompt)] = generate(
        task("check", "checks/check.ts", uses=("reader",)), task("reader", reader, uses=("stream",)),
        task("stream", source), files=files, language="typescript",
    )
    assert command == "local" and "signature surface" in prompt
    assert prompt.count("lengthOf(result: string)") == 1 and files[source] in prompt
    assert "Dependency declarations for calls" not in prompt


@pytest.mark.parametrize("chain", ["explicit", "loop", "missing-link", "test-only", "above-package"])
def test_every_intermediate_export_must_be_proven_in_the_selected_scope(generate, chain):
    via = "lib/frames/binary.py"
    hub = "from .binary import read as unpack\n__all__ = ['unpack']\n"
    middle = "from .codec import decode as read\n__all__ = ['read']\n"
    origin = IMPLEMENTATION
    if chain == "loop":
        middle = "from .binary import read\n__all__ = ['read']\n"
    elif chain == "missing-link":
        middle = "from .codec import decode as read\n"
    elif chain == "test-only":
        middle = "from invented import decode as read\n__all__ = ['read']\n"
        origin = task("codec", "checks/invented.py")
    elif chain == "above-package":
        middle = "from ..codec import decode as read\n__all__ = ['read']\n"
        origin = task("codec", "lib/codec.py")
    files = {API: hub, via: middle + PADDING, origin.expected_outputs[0]: DEFINITION + PADDING}
    [(command, prompt)] = generate(
        COMMAND, replace(EXPORTS, dependencies=["binary"]), task("binary", via, uses=("codec",)),
        origin, files=files,
    )
    assert command == "once" and hub in prompt and middle not in prompt
    assert ("block_length: int" in prompt) == (chain == "explicit")
    assert "internal_decoder" not in prompt


def test_in_project_and_external_links_never_supply_extra_declarations(tmp_path, tmp_path_factory, generate):
    other = tmp_path_factory.mktemp("other")
    outside = other / "codec.py"
    outside.write_text(DEFINITION + PADDING)
    inside = tmp_path / "lib/frames/other.py"
    inside.parent.mkdir(parents=True)
    inside.write_text("def more(linked_kw): return 5\n" + PADDING)
    (tmp_path / CODEC).symlink_to(outside)
    (tmp_path / "lib/frames/alias.py").hardlink_to(inside)
    hub = "from .codec import decode\nfrom .alias import more\n__all__ = ['decode', 'more']\n"
    [(command, prompt)] = generate(
        COMMAND, EXPORTS, replace(IMPLEMENTATION, expected_outputs=[CODEC, "lib/frames/alias.py"]), files={API: hub},
    )
    assert command == "once" and hub in prompt
    assert "block_length" not in prompt and "linked_kw" not in prompt
    assert "internal_decoder" not in prompt


def test_shared_reader_gets_only_direct_callers_and_their_need_for_extraction(generate):
    other = task("archive", "checks/archive.py", uses=(CHECK.id,))
    [(_, prompt)] = generate(CAPTURE, IMPLEMENTATION, CHECK, other, files={CODEC: DEFINITION})
    assignment = prompt.split("Mandatory instructions:", 1)[0]
    assert CHECK.title in assignment and other.title not in prompt
    assert "from capture through extraction" in assignment
    assert CHECK.description not in prompt and CHECK.expected_outputs[0] not in prompt
    assert "expectations derived independently from the design" in prompt
    assert "each case in a clean state" in prompt


@pytest.mark.parametrize("mode", ["source", "test", "repair", "rederive"])
def test_preservation_of_effects_and_evidence_follows_the_recipient(tmp_path, generate, mode):
    owner = COMMAND if mode == "source" else replace(CHECK, dependencies=["api"])
    options = {}
    if mode == "repair":
        scope = DeclaredOutputs(tmp_path, owner.expected_outputs)
        scope.recipient = "test"
        options.update(_feedback_outputs=scope, _single_attempt=True, feedback="The effect was late.")
    elif mode == "rederive":
        options.update(_from_verification=True, _rederived_tests=owner.expected_outputs)
    [(command, prompt)] = generate(
        owner, EXPORTS, IMPLEMENTATION, files={API: FACADE, CODEC: DEFINITION + PADDING}, **options,
    )
    assert command == "once"
    assert ("block_length" in prompt) == (mode in {"source", "test"})
    assert ("permitted repair scope" in prompt) == (mode == "repair")
    assert ("content withheld" in prompt) == (mode == "rederive")
    assert (FACADE in prompt) == (mode != "rederive")
    for phrase in ("what survives filtering", "roll back the whole failed unit", "distinguishable failure",
                   "early rejection of invalid or oversized input", "specified responses"):
        assert (phrase in prompt) == (mode == "source")
    for phrase in ("as received after transport", "logical lines", "exact bytes when specified",
                   "action-specific overrides of parent defaults", "setup's own contributions",
                   "whole fields", "check what persisted", "verify required retention", "worker errors",
                   "Correlate the event", "original time limits", "every original assertion"):
        assert (phrase in prompt) == (mode != "source")
    # Both routing roots are present. The existing general writing rule follows
    # that broad scope even when the assigned deliverable is source-only.
    assert "wait with a timeout for the expected state before asserting it" in prompt
    if mode in {"repair", "rederive"}:
        assert "missing or ambiguous observations" in prompt and "entire result" in prompt
    if mode == "rederive":
        assert "confirm observation is active before triggering" in prompt
        assert "internal_decoder" not in prompt


@pytest.mark.parametrize("unsafe", [
    "def decode(value, *, transform=lambda x: private_calibration(x)): return value",
    "def decode(value, filters=(lambda x: private_calibration(x),)): return value",
    "@register(key=lambda x: private_calibration(x))\ndef decode(value): return value",
    "def decode(value: Annotated[int, lambda x: private_calibration(x)]): return value",
    "def decode(value) -> (lambda x: private_calibration(x)): return value",
    "def decode(value, *, lookup=[private_calibration(x) for x in data]): return value",
])
def test_draft_omits_executable_headers_without_losing_safe_siblings(generate, unsafe):
    hub = "from .codec import decode as unpack, normalize\n__all__ = ['unpack', 'normalize']\n"
    safe = (
        "@ops.register(priority=2)\n"
        "async def normalize(raw: bytes, /, *, size: int=4) -> str:\n"
        "    return private_normalize(raw, size)\n"
    )
    [(command, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, files={API: hub, CODEC: unsafe + "\n" + safe + PADDING},
    )
    assert command == "once" and prompt.count(hub) == 1
    assert "private_calibration" not in prompt and "private_normalize" not in prompt
    assert " :: unpack from " not in prompt and "def decode(" not in prompt
    assert (
        f"{API} :: normalize from {CODEC} :: "
        "@ops.register(priority=2) async def normalize(raw: bytes, /, *, size: int=4) -> str"
    ) in prompt


@pytest.mark.parametrize("where,statement", [
    ("facade", "backup = (unpack := lambda other: 123)"),
    ("facade", "backup = [unpack := obj for obj in choices]"),
    ("facade", "def register(cb=(unpack := other)): pass"),
    ("facade", "@wrap(unpack := other)\ndef register(): pass"),
    ("facade", "backup = lambda arg=(unpack := other): arg"),
    ("facade", "class Adapter((unpack := Base)): pass"),
    ("facade", "backup = (__all__ := [])"),
    ("origin", "backup: object = (decode := other)"),
    ("origin", "def register(cb=(decode := other)): pass"),
])
def test_assignment_expression_invalidates_the_binding_at_definition_time(generate, where, statement):
    hub = FACADE + (statement + "\n" if where == "facade" else "")
    source = DEFINITION + (statement + "\n" if where == "origin" else "")
    [(command, prompt)] = generate(COMMAND, EXPORTS, IMPLEMENTATION, files={API: hub, CODEC: source + PADDING})
    assert command == "once" and prompt.count(hub) == 1
    assert "block_length" not in prompt and "Dependency declarations for calls" not in prompt


def test_local_assignment_expressions_do_not_hide_the_public_binding(generate):
    hub = FACADE + "def backup(): return (unpack := other)\n"
    source = (
        "def decode(raw: bytes, /, *, size: int=4): return (decode := run(raw, size))\n"
        "backup = lambda: (decode := other)\n"
        "saved = (unrelated := other)\n"
    )
    [(command, prompt)] = generate(COMMAND, EXPORTS, IMPLEMENTATION, files={API: hub, CODEC: source + PADDING})
    assert command == "once" and f"{API} :: unpack from {CODEC} :: def decode(raw: bytes, /, *, size: int=4)" in prompt
    assert "decode :=" not in prompt


@pytest.mark.parametrize("another_receiver", [False, True])
@pytest.mark.parametrize("member", [
    "    @wrap(predicate=lambda x: internal_probe(x))\n    def width(self): return 1\n",
    "    def width(self): return 1\n    previous = (width := another)\n",
])
def test_hidden_unsafe_helper_member_keeps_the_original_direct_reference(generate, member, another_receiver):
    method = "class Decoder:\n    def width(self, packet): return len(packet)\n"
    if another_receiver:
        member += "class Other:\n    def width(self, extra): return extra\n"
    [(command, prompt)] = generate(
        CHECK, CAPTURE, IMPLEMENTATION, files={READER: "class Sample:\n" + member + PADDING, CODEC: method},
    )
    assert command == "local" and prompt.count(method) == 1
    assert f"Direct test dependency (read-only reference)\n--- DEPENDENCY ARTIFACT {READER} " in prompt
    assert "Sample :: " not in prompt and "Other :: " not in prompt and "internal_probe" not in prompt


def _watch_unselected(tmp_path, monkeypatch, name, content):
    from pathlib import Path

    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    opened = []
    original = Path.open

    def observe(target, *args, **kwargs):
        if target == path:
            opened.append(target)
        return original(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    return opened


@pytest.mark.parametrize("module,other,unique", [
    ("frames.codec", "lib/frames/codec/__init__.py", False),
    (".codec", "lib/frames/codec/__init__.py", False),
    ("frames.codec", "checks/frames/codec.py", False),
    ("frames.codec", "frames/codec.py", False),
    (".codec", "checks/frames/codec.py", True),
    ("frames.codec", "lib/unrelated/codec.py", True),
])
def test_module_and_package_alternatives_are_checked_without_reading_them(
    tmp_path, monkeypatch, generate, module, other, unique,
):
    opened = _watch_unselected(tmp_path, monkeypatch, other, "def decode(other_private): pass\n")
    hub = FACADE.replace("frames.codec", module)
    [(command, prompt)] = generate(COMMAND, EXPORTS, IMPLEMENTATION, files={API: hub, CODEC: DEFINITION + PADDING})
    assert command == "once" and prompt.count(hub) == 1
    assert opened == [] and f"ARTIFACT {other} " not in prompt and "other_private" not in prompt
    assert ("block_length: int" in prompt) == (" :: unpack from " in prompt) == unique


def _module_prompt(generate, *, extension="ts", specifier="format.js", source="format.ts",
                   parameter="raw, digits", tail="", language="typescript", expected_command="once", **options):
    outlet = f"lib/public.{extension}"
    hub = f'export {{ format as present }} from "./{specifier}";\n'
    content = f"export function format({parameter}) {{ return private_round(raw); }}\n{tail}\n//" + PADDING
    [(command, prompt)] = generate(
        task("report", f"lib/report.{extension}", uses=("api",)), task("api", outlet, uses=("formatter",)),
        task("formatter", f"lib/{source}"), files={outlet: hub, f"lib/{source}": content},
        language=language, **options,
    )
    assert command == expected_command and prompt.count(hub) == 1
    assert "Exported symbols: format" in prompt and "private_round" not in prompt
    return prompt


@pytest.mark.parametrize("specifier,other,unique", [
    ("format.js", "lib/format.js", False),
    ("format.js", "lib/format.tsx", False),
    ("format.js", "lib/format/index.ts", False),
    ("format", "lib/format/index.js", False),
    ("format", "lib/format", False),
    ("format.js", "lib/unrelated/format.js", True),
    ("format.ts", "lib/format.js", True),
])
def test_a_single_selected_export_is_not_proof_of_unique_resolution(
    tmp_path, monkeypatch, generate, specifier, other, unique,
):
    opened = _watch_unselected(tmp_path, monkeypatch, other, "export function format(hidden_input) {}\n")
    prompt = _module_prompt(generate, specifier=specifier)
    assert opened == [] and "hidden_input" not in prompt
    assert (" :: present from " in prompt) == ("function format(raw, digits)" in prompt) == unique


@pytest.mark.parametrize("extension,language,emitted", [
    ("mts", "typescript", "mts"), ("cts", "typescript", "cts"),
    ("mjs", "javascript", "mjs"), ("cjs", "javascript", "cjs"),
    ("mts", "typescript", "mjs"), ("cts", "typescript", "cjs"),
])
def test_named_reexports_use_the_existing_module_extension_family(generate, extension, language, emitted):
    prompt = _module_prompt(
        generate, extension=extension, specifier=f"format.{emitted}", source=f"format.{extension}",
        language=language,
    )
    expected = f"lib/public.{extension} :: present from lib/format.{extension} :: function format(raw, digits)"
    assert prompt.count(expected) == 1


@pytest.mark.parametrize("parameter", [
    "raw = function* () { yield private_data() }",
    "raw = { get value() { return private_data() } }",
    "raw = class { static { private_data() } }",
    "raw = () => private_data()",
])
def test_an_inline_body_is_never_a_module_call_signature(generate, parameter):
    prompt = _module_prompt(generate, parameter=parameter)
    assert "private_data" not in prompt and " :: present from " not in prompt


@pytest.mark.parametrize("tail,valid", [
    ("const old = (format = alternate);", False),
    ("({format} = other);", False),
    ("format ||= fallback;", False),
    ("function local(format) { format = alternate; }", True),
    ("const saved = (unrelated = alternate);", True),
])
def test_module_rebinding_does_not_describe_the_original_function(generate, tail, valid):
    prompt = _module_prompt(generate, tail=tail)
    assert (" :: present from " in prompt) == ("function format(raw, digits)" in prompt) == valid
    assert "alternate" not in prompt


@pytest.mark.parametrize("redirect", ["selected", "outside", "excluded", "other-extension"])
def test_unselected_explicit_path_cannot_redirect_a_reexport(
    tmp_path, tmp_path_factory, monkeypatch, generate, redirect,
):
    folder = tmp_path / "lib"
    folder.mkdir()
    options = {}
    opened = []
    if redirect == "selected":
        (folder / "format.js").symlink_to("format.ts")
    elif redirect == "outside":
        target = tmp_path_factory.mktemp("other") / "format.js"
        target.write_text("export function format(hidden_input) {}\n")
        (folder / "format.js").symlink_to(target)
    elif redirect == "excluded":
        opened = _watch_unselected(tmp_path, monkeypatch, "lib/format.js", "export function format(hidden_input) {}\n")
        options["settings"] = {"scan": {"source_dirs": ["lib"], "test_dirs": ["checks"], "exclude": ["lib/format.js"]}}
    else:
        opened = _watch_unselected(tmp_path, monkeypatch, "lib/format.mjs", "export function format(hidden_input) {}\n")
        options.update(extension="mts", specifier="format.mjs", source="format.mts")
    prompt = _module_prompt(generate, **options)
    assert opened == [] and "hidden_input" not in prompt and " :: present from " not in prompt


@pytest.mark.parametrize("extension,command", [("xmod", "once"), ("unregistered", "local")])
def test_unknown_module_suffix_does_not_inherit_the_projects_parser(generate, capsys, extension, command):
    prompt = _module_prompt(generate, extension=extension, expected_command=command)
    assert ("reason=non_concrete_output" in capsys.readouterr().err) == (command == "local")
    assert " :: present from " not in prompt and "function format(raw, digits)" not in prompt


@pytest.mark.parametrize("extra,shown", [
    ("", True), ("docs/frames.md", False), ("frames.md", False), ("doc:docs/design/frames.md", False),
    ("design:frames", False), ("docs/design/frames.md", False), ("docs/other/frames.md", True),
    ("docs/design/frames_v2.md", True), ("ambiguous-basename", False),
])
def test_draft_ownership_uses_the_same_resolved_document_without_extra_audits(tmp_path, monkeypatch, extra, shown):
    design = "docs/design/frames.md"
    for name, node in [(design, "frames"), ("docs/design/frames_v2.md", "frames_v2")]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ncodd:\n  type: design\n  node_id: design:{node}\n---\n\n# Convert samples.\n")
    if extra in {"docs/other/frames.md", "ambiguous-basename"}:
        other = tmp_path / "docs/other/frames.md"
        other.parent.mkdir()
        other.write_text("---\ncodd:\n  type: design\n  node_id: design:other\n---\n")
        if extra == "ambiguous-basename":
            extra = "docs/frames.md"
    config = {
        "project": {"name": "frames", "type": "library", "language": "python"},
        "scan": {"doc_dirs": ["docs"], "source_dirs": ["lib"], "test_dirs": ["checks"]},
        "ai_commands": {"implement": "local", "implement_one_shot": "once"},
    }
    for name, content in {API: FACADE, CODEC: DEFINITION + PADDING}.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    owners = [replace(t, source_design_doc=design) for t in (COMMAND, EXPORTS, IMPLEMENTATION)]
    if extra:
        owners.append(replace(COMMAND, id="other", dependencies=[], source_design_doc=extra))
    write_derived_task_cache(
        tmp_path / ".codd/derived_tasks/approved.yaml",
        DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [design], owners),
    )
    calls = []

    def respond(command, prompt, **kwargs):
        calls.append((command, prompt))
        return "=== FILE: lib/run.py ===\nvalue = 1\n"

    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)
    monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: config)
    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", respond)
    [result] = implementer.implement_tasks(
        tmp_path, design=design, expected_outputs=COMMAND.expected_outputs, output_paths=["lib", "checks"],
        task_title=COMMAND.title, task_description=COMMAND.description, use_derived_steps=False,
    )
    assert result.generated_files == [tmp_path / "lib/run.py"]
    [(command, prompt)] = calls
    assert command == "once" and prompt.count(FACADE) == 1
    assert (" :: unpack from " in prompt) == ("block_length: int" in prompt) == shown
    audit = tmp_path / ".codd/audit/reference_resolution.jsonl"
    assert len(audit.read_text().splitlines()) == 1


def test_alternate_design_references_reuse_one_index_and_ignore_distinct_outputs(
    tmp_path, monkeypatch, generate,
):
    from codd import reference_resolution, scanner

    indexes, resolutions = [], []
    build = scanner.build_document_reference_index
    resolve = reference_resolution.resolve_document_ref

    def count_index(*args, **kwargs):
        indexes.append(build(*args, **kwargs))
        return indexes[-1]

    def observe(ref, **kwargs):
        resolutions.append(ref)
        return resolve(ref, **kwargs)

    monkeypatch.setattr(scanner, "build_document_reference_index", count_index)
    monkeypatch.setattr(reference_resolution, "resolve_document_ref", observe)
    scan = {"doc_dirs": ["docs"], "source_dirs": ["lib"], "test_dirs": ["checks"]}
    files = {
        DESIGN: "---\ncodd:\n  type: design\n  node_id: design:frames\n---\n\n# Frames\n",
        "docs/notes/scale.md": "---\ncodd:\n  type: design\n  node_id: design:scale\n---\n\n# Scale\n",
        API: FACADE, CODEC: DEFINITION + PADDING,
    }
    [(_, single)] = generate(COMMAND, EXPORTS, IMPLEMENTATION, files=files, settings={"scan": scan})
    single_count = len(indexes)
    [output] = COMMAND.expected_outputs
    others = [replace(task(f"also_{i}", output), source_design_doc="docs/scale.md") for i in range(3)]
    unrelated = replace(task("another", "lib/other.py"), source_design_doc="docs/absent.md")
    [(_, many)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, *others, unrelated, files=files, settings={"scan": scan},
    )
    assert " :: unpack from " in single and " :: unpack from " in many
    assert len(indexes) == 2 * single_count and single_count > 0
    assert resolutions.count("docs/scale.md") == 1 and "docs/absent.md" not in resolutions
    assert len((tmp_path / ".codd/audit/reference_resolution.jsonl").read_text().splitlines()) == 2


@pytest.mark.parametrize("over", [0, 1, 568, 569])
def test_utf8_cap_charges_the_entire_line_but_the_global_budget_still_counts_characters(generate, over):
    from codd.implement_oracle_scope import _SIGNATURE_SURFACE_MAX_BYTES

    template = f"- {API} :: unpack from {CODEC} :: def decode(value: str, *, label='{{}}')"
    available = _SIGNATURE_SURFACE_MAX_BYTES + over - len(template.format("").encode()) - 1
    value = "字" * (available // 3) + "x" * (available % 3)
    line = template.format(value)
    assert len(line.encode()) + 1 == _SIGNATURE_SURFACE_MAX_BYTES + over
    definition = f"def decode(value: str, *, label='{value}'): return value\n"
    [(command, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, files={API: FACADE, CODEC: definition + PADDING}, limit=2_000,
    )
    assert command == "once" and FACADE in prompt
    assert (line in prompt) == ("label=" in prompt) == (" :: unpack from " in prompt) == (over == 0)


def test_byte_cost_accumulates_per_origin_and_does_not_truncate_later_signatures(generate):
    second = "lib/frames/units.py"
    hub = (
        "from .codec import start, continuation, finish\nfrom .units import adjust\n"
        "__all__ = ['start', 'continuation', 'finish', 'adjust']\n"
    )
    value = "幅" * 800
    files = {
        API: hub,
        CODEC: (
            f"def start(label='{value}'): pass\ndef continuation(label='{value}'): pass\ndef finish(): pass\n"
            + PADDING
        ),
        second: f"def adjust(label='{value}'): pass\n" + PADDING,
    }
    [(command, prompt)] = generate(
        COMMAND, replace(EXPORTS, dependencies=["codec", "units"]), IMPLEMENTATION, task("units", second),
        files=files,
    )
    assert command == "once" and hub in prompt
    assert f" :: start from {CODEC} :: def start(label='{value}')" in prompt
    assert f" :: adjust from {second} :: def adjust(label='{value}')" in prompt
    assert f" :: finish from {CODEC} :: def finish()" in prompt
    assert " :: continuation from " not in prompt and prompt.count(value) == 2


def test_relative_export_cannot_switch_to_an_unrelated_parser(generate):
    hub = 'export {decode as unpack} from "./frames/codec.py";\n'
    [(command, prompt)] = generate(
        task("run", "lib/run.mjs", uses=("api",)), task("api", "lib/index.mjs", uses=("codec",)),
        IMPLEMENTATION, language="javascript", files={"lib/index.mjs": hub, CODEC: DEFINITION + PADDING},
    )
    assert command == "once" and prompt.count(hub) == 1
    assert " :: unpack from " not in prompt and "block_length" not in prompt


@pytest.mark.parametrize("tail,shown", [
    ("class Setup:\n    global decode\n    saved = (decode := replacement)", False),
    ("class Setup:\n    global decode\n    decode = replacement", False),
    ("def swap():\n    global decode\n    decode = replacement\nsaved = swap()", False),
    ("class Setup:\n    global decode\n    saved = decode", True),
    ("class Setup:\n    saved = (decode := replacement)", True),
])
def test_nested_scope_must_write_the_module_binding_to_invalidate_it(generate, tail, shown):
    source = DEFINITION + "def replacement(data): return data\n" + tail + "\n" + PADDING
    [(command, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, files={API: FACADE, CODEC: source},
    )
    assert command == "once" and FACADE in prompt
    assert (" :: unpack from " in prompt) == ("block_length: int" in prompt) == shown
    assert "replacement" not in prompt


@pytest.mark.parametrize("tail,shown", [
    ("for (format of [other]) {}", False),
    ("for ({value: format} of [{value: other}]) {}", False),
    ("(() => { format = other; })();", False),
    ("const swap = () => { format = other; }; swap();", False),
    ("{ let format; format = other; }", True),
    ("for (let format of [other]) { format = other; }", True),
    ("function change({format}) { return () => { format = other; }; }", True),
    ("let sink; [sink = format] = [];", True),
    ("let sink; ({source: sink = format} = {});", True),
    ("let sink; ({source: format = sink} = {});", False),
])
def test_live_export_distinguishes_writes_from_locals_and_default_reads(generate, tail, shown):
    prompt = _module_prompt(
        generate, parameter="raw: number, digits: number = -1", tail="const other = (x: number) => x;\n" + tail,
    )
    assert (" :: present from " in prompt) == ("function format(raw: number, digits: number = -1)" in prompt) == shown


@pytest.mark.parametrize("header", [
    "def decode(data, *, rate=(_cost() * 7 + 99) // 100)",
    "def decode(data: registry.item(_cost()))",
    "@configure(rate=_cost() + 1)\ndef decode(data)",
])
def test_computations_are_omitted_without_removing_simple_siblings(generate, header):
    hub = "from .codec import decode, encode\n__all__ = ['decode', 'encode']\n"
    safe = "@ops.register(priority=2)\ndef encode(data: bytes | None, *, rate=-1): pass\n"
    [(command, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, files={API: hub, CODEC: header + ": pass\n" + safe + PADDING},
    )
    assert command == "once" and hub in prompt
    assert "_cost" not in prompt and " :: decode from " not in prompt
    assert " :: @ops.register(priority=2) def encode(data: bytes | None, *, rate=-1)" in prompt


@pytest.mark.parametrize("expression", ["Math.floor((_cost() * 7 + 99) / 100)", "subtotal * rate"])
def test_module_defaults_do_not_publish_computations(generate, expression):
    prompt = _module_prompt(generate, parameter=f"raw, fee = {expression}")
    assert expression not in prompt and " :: present from " not in prompt


def test_generic_signature_never_loses_its_bound(generate):
    import ast

    header = "def decode[T: bytes](data: T, /) -> T"
    [(_, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, files={API: FACADE, CODEC: header + ": return data\n" + PADDING},
    )
    assert " :: def decode(" not in prompt
    assert (f" :: unpack from {CODEC} :: {header}" in prompt) == hasattr(ast, "TypeVar")


@pytest.mark.parametrize("side,member", [("hidden", "width"), ("visible", "width"), ("hidden", "height")])
def test_undecidable_class_can_still_prevent_a_unique_match(generate, side, member):
    other = f"class Other:\n    x, y = 1, 2\n    def {member}(self, arg): return arg\n"
    reader = "class Sample:\n    @property\n    def width(self): return 4\n"
    method = "class Decoder:\n    def width(self, packet): return len(packet)\n"
    files = {READER: reader + (other if side == "hidden" else "") + PADDING,
             CODEC: method + (other if side == "visible" else "")}
    [(command, prompt)] = generate(CHECK, CAPTURE, IMPLEMENTATION, files=files)
    assert command == "local" and method in prompt and "Direct test dependency (read-only reference)" in prompt
    assert ("Sample :: @property def width" in prompt) == (member == "height")


@pytest.mark.parametrize("alias", ["context", "owner", "parent"])
def test_extra_context_and_owner_aliases_cannot_reintroduce_a_header(tmp_path, generate, alias):
    path = "lib/alt.py"
    if alias == "parent":
        path = "lib/frames/../frames/codec.py"
    else:
        (tmp_path / "lib").mkdir()
        (tmp_path / path).symlink_to("frames/codec.py")
    peers = [] if alias == "context" else [task("other", path)]
    [(command, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, *peers, files={API: FACADE, CODEC: PADDING + DEFINITION},
        context=[path] if alias == "context" else [],
    )
    assert (command == "local") == (f"- PARTIAL: {path}" in prompt) == (alias == "context")
    assert FACADE in prompt and "block_length" not in prompt and " :: unpack from " not in prompt


@pytest.mark.parametrize("claim", ["lib/run.py", CODEC])
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_task_id_retains_both_output_claims(generate, claim, reverse):
    owners = [task("second", claim), task("second", "lib/other.py")]
    if reverse:
        owners.reverse()
    [(_, prompt)] = generate(
        COMMAND, EXPORTS, IMPLEMENTATION, *owners, files={API: FACADE, CODEC: DEFINITION + PADDING},
    )
    assert FACADE in prompt and " :: unpack from " not in prompt and "block_length" not in prompt


@pytest.mark.parametrize("other,direct,supplement", [
    (CHECK, True, False),
    (replace(CHECK, dependencies=[]), False, False),
    (replace(CHECK, id="alternative", source_design_doc="design:frames"), False, False),
    (replace(CHECK, id="alternative", source_design_doc="design:frames", approved=False), True, True),
])
def test_direct_relationships_use_loaded_id_and_distinguish_duplicate_approvals(
    tmp_path, generate, other, direct, supplement,
):
    write_derived_task_cache(
        tmp_path / ".codd/derived_tasks/second.yaml",
        DerivedTaskCacheRecord("stub", "other", "doc", "template", "now", [DESIGN], [other]),
    )
    caller = task("consumer", "checks/consumer.py", uses=(CHECK.id,))
    files = {
        DESIGN: "---\ncodd:\n  type: design\n  node_id: design:frames\n---\n# Frames\n",
        READER: "class Sample:\n    @property\n    def width(self): return 4\n" + PADDING,
        CODEC: "class Decoder:\n    def width(self, packet): return len(packet)\n",
    }
    scan = {"source_dirs": ["lib"], "test_dirs": ["checks"], "doc_dirs": ["plan"]}
    [(command, prompt)] = generate(CHECK, CAPTURE, IMPLEMENTATION, caller, files=files, settings={"scan": scan})
    assert command == "local" and files[CODEC] in prompt
    assert prompt.count("Direct test dependency (read-only reference)") == prompt.count(caller.title) == int(direct)
    assert ("Sample :: @property def width" in prompt) == supplement
    assert len((tmp_path / ".codd/audit/reference_resolution.jsonl").read_text().splitlines()) == 1
