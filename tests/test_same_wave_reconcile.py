"""Third-party disagreements between two previously generated designs."""

import hashlib
import io
import json
import os
from pathlib import Path

import pytest
import yaml

from codd import generator
from codd.config import load_project_config
from codd.design_consistency import DesignConsistencyError, enforce_design_consistency
from tests.test_design_consistency import _write


CHOICES = "docs/design/choices.md"
ROWS = "docs/design/rows.md"
REPORTER = "docs/test/review.md"
UPSTREAM = "docs/design/filters.md"
SECOND = "docs/test/second.md"
REQUIREMENT = "People can filter by all, mine, or completed."
COMMON = "The filter is remembered independently for each user."
CHOICE_SCOPE = "Define the accepted filter values."
ROW_SCOPE = "Define which rows match a filter."
MISSING = "Supported values are all and mine."
FIXED = "Supported values are all, mine and completed."
CORRECT = "The completed filter matches only closed rows."
DISPUTE = "The completed filter has a predicate but no selectable value."
HEADER = "---\ncodd:\n  node_id: design:choices\n  type: design\n---\n\n"
LINE = {"replace_lines": [5], "insert_after": []}


def _body(text, spec=None, *, case=None, documents=()):
    # The disputed rule is body line 5. Line 7 is unrelated and must survive.
    anchors = [f"b-{spec}"] if spec else []
    if case:
        anchors.append(case["id"])
    if documents:
        anchors.append("b-report")
    tags = "".join(f'<a id="{anchor}"></a>' for anchor in anchors)
    block = {
        "owns": [spec] if spec else [],
        "cases": [case] if case else [],
        "unresolved": [{"documents": list(documents), "id": "b-report"}] if documents else [],
    }
    return (
        f"# Filters\n\n## Overview\n\n{tags}{text}\n\nPreserve the sort order.\n\n"
        f"```codd-behavior\n{json.dumps(block)}\n```\n"
    )


def _owner_case(spec):
    return {"id": "b-example", "spec": spec, "surface": spec, "input": [], "conditions": {}, "outcome": "accept"}


def _reports(*issues):
    body = _body(" ".join(issue["quote"] for issue in issues))
    return body.replace('"unresolved": []', f'"unresolved": {json.dumps(issues)}')


RESOLVED = _body("The filter can be selected and applied.")
REPORT = _body(DISPUTE, documents=(CHOICES, ROWS))


def _project(root, *, reverse=False, indirect=True, left=MISSING, right=CORRECT):
    pair = [
        {"node_id": "design:choices", "output": CHOICES, "title": "Choices",
         "required_artifact_id": "choices", "required_artifact_scope": {"holds": CHOICE_SCOPE},
         "behavior_owners": ["choices"], "depends_on": ["design:format" if indirect else "design:filters"]},
        {"node_id": "design:rows", "output": ROWS, "title": "Rows",
         "required_artifact_id": "rows", "required_artifact_scope": {"holds": ROW_SCOPE},
         "behavior_owners": ["rows"], "depends_on": ["design:filters"]},
    ]
    config = {
        "project": {"name": "filters"},
        "ai_command": "fake-ai",
        "scan": {"doc_dirs": ["docs"]},
        "generate": {"design_consistency": True, "body_retry": {"max_retries": 2}},
        "wave_config": {
            "1": [{"node_id": "design:filters", "output": "docs/design/filters.md", "title": "Filters",
                   "behavior_owners": ["filters"]}],
            "2": [{"node_id": "design:format", "output": "docs/design/format.md", "title": "Format",
                   "depends_on": ["design:filters"]}],
            "3": pair[::-1] if reverse else pair,
            "4": [{"node_id": "test:review", "output": REPORTER, "title": "Review", "behavior_owners": [],
                   "depends_on": ["design:rows"]}],
        },
    }
    _write(root, "codd/codd.yaml", yaml.safe_dump(config))
    _write(root, "docs/requirements/filters.md",
           f"---\ncodd:\n  node_id: req:filters\n  type: requirement\n---\n\n{REQUIREMENT}\n")
    _write(root, "docs/design/filters.md", _body(COMMON, "filters", case=_owner_case("filters")))
    _write(root, "docs/design/format.md", _body("One-sided format details."))
    _write(root, CHOICES, HEADER + _body(left, "choices"))
    _write(root, ROWS, _body(right, "rows", case=_owner_case("rows")).replace("\n", "\r\n"))


def _fake_ai(monkeypatch, edits, proposals, *, decision="", reports=(RESOLVED,)):
    calls = []
    replies = iter(reports)

    def fake(command, prompt):
        assert command == "fake-ai"
        if prompt.startswith("Select reconciliation edit locations"):
            calls.append(("select", prompt))
            selected = edits(prompt) if callable(edits) else edits
            return json.dumps({"edits": selected, "provisional_decision": decision})
        for path in (CHOICES, ROWS):
            if prompt.startswith(f"Reconcile the Markdown document at {path}."):
                calls.append((path, prompt))
                reply = proposals[path]
                return reply if isinstance(reply, str) else next(reply)
        assert "Node ID: test:review" in prompt
        calls.append((REPORTER, prompt))
        return next(replies)

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    return calls


def _forbid_publication(monkeypatch, root):
    def publish(*args, **kwargs):
        pytest.fail("attempted to publish unresolved drafts")

    original_open = io.open
    original_replace = os.replace

    def watch(file, mode="r", *args, **kwargs):
        if set(mode) & set("wax+") and isinstance(file, (str, Path)) and Path(file).is_relative_to(root / "docs"):
            pytest.fail(f"opened {file} for writing during validation")
        return original_open(file, mode, *args, **kwargs)

    def watch_replace(src, dst, *args, **kwargs):
        if Path(dst).absolute().is_relative_to(root / "docs"):
            pytest.fail(f"replaced {dst} during validation")
        return original_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(generator, "_publish_reconciled_design", publish)
    monkeypatch.setattr("builtins.open", watch)
    monkeypatch.setattr(io, "open", watch)
    monkeypatch.setattr(os, "replace", watch_replace)


@pytest.mark.parametrize("entry", ["generate", "saved", "force"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("reverse_report", [False, True])
def test_only_missing_choice_is_rewritten(tmp_path, monkeypatch, entry, reverse, reverse_report):
    _project(tmp_path, reverse=reverse, indirect=entry != "saved")
    report = _body(DISPUTE, documents=(ROWS, CHOICES)) if reverse_report else REPORT
    original = (tmp_path / ROWS).read_bytes()
    if entry == "force":
        # The rejected forced regeneration differs from the original on disk.
        # Restoring that reporter in memory must not write it again.
        _fake_ai(monkeypatch, {}, {})
        generator.generate_wave(tmp_path, 4)

    def select(prompt):
        assert "Use the requirements and common upstream designs as authority." in prompt
        assert "The order of the drafts and the order of the report give neither draft authority" in prompt
        # Pin the entire request, including any instructions after the authority clause.
        assert hashlib.sha256(prompt.encode()).hexdigest() == (
            "e22022e3b2e52594fa8c2b9b61685a5644fda1a1543e3acf708cc84f1cd89b43" if reverse_report else
            "a1a4ac3e07ef2715e5226687567cd12c3a69cad0799c590019911cfc60c70370"
        )
        requirements = prompt.split("Requirement documents:\n")[1].split("Common upstream designs:")[0]
        value = requirements.split(" or ")[1].split(".")[0]
        return {
            path: LINE for path in (CHOICES, ROWS)
            if value not in prompt.split(f"{path}:\nOwned specifications:")[1].split("5: ")[1].splitlines()[0]
        }

    calls = _fake_ai(monkeypatch, select, {CHOICES: _body(FIXED, "choices")},
                     reports=[RESOLVED] if entry == "saved" else [report, RESOLVED])
    published = []
    publish = generator._publish_reconciled_design

    def record(root, paths, snapshots, drafts, entries, **kwargs):
        assert all(draft.encode("utf-8") != snapshots[output] for output, draft in drafts.items())
        published.extend(drafts)
        return publish(root, paths, snapshots, drafts, entries, **kwargs)

    monkeypatch.setattr(generator, "_publish_reconciled_design", record)
    if entry == "saved":
        _write(tmp_path, REPORTER, report)
        generator.reconcile_generated_design(tmp_path)
    else:
        generator.generate_wave(tmp_path, 4, force=entry == "force")

    initial = [] if entry == "saved" else [REPORTER]
    assert [name for name, _ in calls] == initial + ["select", CHOICES, REPORTER]
    selection, rewrite, review = [prompt for _, prompt in calls[-3:]]
    assert all(value in selection for value in (CHOICE_SCOPE, ROW_SCOPE, CHOICES, ROWS))
    assert "One-sided format details." not in selection
    for prompt in (selection, rewrite):
        assert all(value in prompt for value in (MISSING, CORRECT, DISPUTE, REQUIREMENT, COMMON))
        assert "Earlier designs are authoritative" not in prompt
    assert all(value in review for value in (FIXED, CORRECT, DISPUTE, REQUIREMENT, COMMON))
    assert MISSING not in review
    assert (tmp_path / CHOICES).read_bytes() == (HEADER + _body(FIXED, "choices")).encode()
    assert (tmp_path / ROWS).read_bytes() == original
    assert sorted(published) == ([CHOICES] if entry == "force" else sorted([CHOICES, REPORTER]))
    audit = json.loads((tmp_path / generator.DESIGN_RECONCILIATION_LOG).read_text())
    assert audit["rewritten"] == CHOICES and audit["quote"] == DISPUTE
    enforce_design_consistency(tmp_path, load_project_config(tmp_path), complete=True)


def test_undecided_destination_is_shared(tmp_path, monkeypatch):
    left, right = "After sending, open the detail.", "After sending, open the home page."
    _project(tmp_path, left=left, right=right)
    quote = "The destinations after sending disagree."
    _write(tmp_path, REPORTER, _body(quote, documents=(CHOICES, ROWS)))
    decision = "送信後は /lists?filter=mine に戻る。"
    proposals = {
        CHOICES: _body("Redirect to /lists?filter=mine.", "choices"),
        ROWS: _body("Show /lists?filter=mine after sending.", "rows", case=_owner_case("rows")),
    }
    calls = _fake_ai(monkeypatch, {p: LINE for p in proposals}, proposals, decision=decision,
                     reports=[_body("Sending opens the selected list.")])
    generator.reconcile_generated_design(tmp_path)
    assert [name for name, _ in calls].count("select") == 1
    assert decision not in calls[0][1]
    assert {name for name, _ in calls[1:-1]} == set(proposals)
    for path, prompt in calls[1:-1]:
        assert decision in prompt
        assert "/lists?filter=mine" in (tmp_path / path).read_text()
    assert calls[-1][0] == REPORTER and quote in calls[-1][1]
    assert not (tmp_path / "docs/requirements/provisional-decisions.md").exists()


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_publication_restores_other_drafts_after_persistent_failure(tmp_path, monkeypatch, saved, partial):
    _project(tmp_path)
    if saved:
        _write(tmp_path, REPORTER, REPORT)
    before = (tmp_path / CHOICES).read_bytes()
    rows = tmp_path / ROWS
    original = rows.read_bytes()
    log = _write(tmp_path, generator.DESIGN_RECONCILIATION_LOG, "{}\n")
    proposals = {
        CHOICES: _body(FIXED, "choices"),
        ROWS: _body(CORRECT + " Other rows are hidden.", "rows", case=_owner_case("rows")),
    }
    _fake_ai(monkeypatch, {p: LINE for p in proposals}, proposals, reports=[RESOLVED] if saved else [REPORT, RESOLVED])
    write = Path.write_bytes
    attempts = []

    def fail(path, data):
        if path == rows:
            attempts.append(data)
            if partial and len(attempts) == 1:
                write(path, data[:10])
            raise PermissionError("cannot write rows")
        return write(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(OSError, match="cannot write rows") as error:
        if saved:
            generator.reconcile_generated_design(tmp_path)
        else:
            generator.generate_wave(tmp_path, 4)
    assert (tmp_path / CHOICES).read_bytes() == before
    assert ("Could not restore" in str(error.value)) == partial
    assert attempts[1:] == ([original] if partial else [])
    assert rows.read_bytes() == (attempts[0][:10] if partial else original)
    assert log.read_bytes() == b"{}\n"
    assert (tmp_path / REPORTER).exists() == saved


@pytest.mark.parametrize("saved", [False, True])
def test_unplanned_owner_still_requires_dependency(tmp_path, monkeypatch, saved):
    _project(tmp_path)
    config = load_project_config(tmp_path)
    del config["generate"]["design_consistency"]
    del config["wave_config"]["3"][1]["behavior_owners"]
    _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
    if saved:
        _write(tmp_path, REPORTER, REPORT)
    before = (tmp_path / CHOICES).read_bytes()
    edits = {CHOICES: {"replace_lines": [5, 10], "insert_after": []}}
    case = {"id": "b-ref", "case_ref": "rows#b-example", "outcome": "accept"}
    calls = _fake_ai(monkeypatch, edits, {CHOICES: _body(FIXED, "choices", case=case)},
                     reports=[RESOLVED] if saved else [REPORT, RESOLVED])
    _forbid_publication(monkeypatch, tmp_path)
    with pytest.raises(DesignConsistencyError, match="failed after 2 attempts"):
        if saved:
            generator.reconcile_generated_design(tmp_path)
        else:
            generator.generate_wave(tmp_path, 4)
    assert [name for name, _ in calls] == ([] if saved else [REPORTER]) + ["select", CHOICES, CHOICES]
    assert "Available owner case_ref values: ['filters#b-example']." in calls[-1][1]
    assert "no planned dependency" in calls[-1][1] and ROWS in calls[-1][1]
    assert (tmp_path / CHOICES).read_bytes() == before


def test_retry_keeps_scope_and_uses_reachable_owner(tmp_path, monkeypatch):
    _project(tmp_path)
    _write(tmp_path, REPORTER, REPORT)
    edits = {CHOICES: {"replace_lines": [5, 10], "insert_after": []}}
    case = {"id": "b-ref", "case_ref": "rows#b-example", "outcome": "accept"}
    decision = "The third value is completed."
    # The owner in the other draft is visible but unreachable. The common
    # owner is reachable through design:format and can be cited by case_ref.
    attempts = iter([
        _body(FIXED, "choices", case=case),
        _body(FIXED + " See rows.md for the predicate.", "choices", case=case | {"case_ref": "filters#b-example"}),
    ])
    calls = _fake_ai(monkeypatch, edits, {CHOICES: attempts}, decision=decision)
    generator.reconcile_generated_design(tmp_path)
    assert [name for name, _ in calls] == ["select", CHOICES, CHOICES, REPORTER]
    assert all(decision in prompt and MISSING in prompt for _, prompt in calls[1:3])
    assert "no planned dependency" in calls[2][1] and "filters#b-example" in calls[2][1]
    assert "See rows.md for the predicate." in calls[-1][1]
    summary = enforce_design_consistency(tmp_path, load_project_config(tmp_path), complete=True)
    assert summary.cross_document_cases == 1


def test_both_rewrites_use_originals_then_check_both_proposals(tmp_path, monkeypatch):
    old = "The mine filter matches rows assigned to the current user."
    _project(tmp_path, right=old)
    _write(tmp_path, REPORTER, _body("Both designs omit a required choice.", documents=(ROWS, CHOICES)))
    proposals = {
        CHOICES: _body(FIXED, "choices"),
        ROWS: _body(old, "rows", case=_owner_case("rows")).replace(old, old + "\n" + CORRECT),
    }
    edits = {CHOICES: LINE, ROWS: {"replace_lines": [], "insert_after": [5]}}
    calls = _fake_ai(monkeypatch, edits, proposals)
    checked = []

    def check(*args, **kwargs):
        drafts = kwargs.get("drafts")
        candidate = kwargs.get("candidate")
        if drafts and (not candidate or candidate[0] in proposals):
            staged = drafts | ({candidate[0]: candidate[1]} if candidate else {})
            assert FIXED in staged[CHOICES] and CORRECT in staged[ROWS]
            checked.append(candidate[0] if candidate else "complete")
        return enforce_design_consistency(*args, **kwargs)

    monkeypatch.setattr(generator, "enforce_design_consistency", check)
    generator.reconcile_generated_design(tmp_path)
    assert sorted(checked[:2]) == sorted(proposals)
    assert checked[2:] == ["complete", "complete"]
    assert len(calls) == 4 and calls[0][0] == "select" and calls[-1][0] == REPORTER
    assert {name for name, _ in calls[1:-1]} == set(proposals)
    for path, prompt in calls[1:-1]:
        assert MISSING in prompt and old in prompt
        assert FIXED not in prompt and CORRECT not in prompt
        prefix = HEADER if path == CHOICES else ""
        assert (tmp_path / path).read_text() == prefix + proposals[path]
    assert FIXED in calls[-1][1] and CORRECT in calls[-1][1]
    entries = (tmp_path / generator.DESIGN_RECONCILIATION_LOG).read_text().splitlines()
    assert {json.loads(line)["rewritten"] for line in entries} == set(proposals)


@pytest.mark.parametrize("fault", [
    "no_selection", "empty_scope", "unchanged", "outside_scope", "unreachable_case_ref", "reported_again",
])
def test_unresolved_pair_exhausts_budget_without_writing(tmp_path, monkeypatch, fault):
    _project(tmp_path)
    _write(tmp_path, REPORTER, REPORT)
    originals = {path: path.read_bytes() for path in (tmp_path / "docs").rglob("*.md")}
    edits = {CHOICES: LINE}
    proposal = _body(FIXED, "choices")
    if fault == "no_selection":
        edits = {}
    elif fault == "empty_scope":
        edits[CHOICES] = {"replace_lines": [], "insert_after": []}
    elif fault == "unchanged":
        proposal = _body(MISSING, "choices")
    elif fault == "outside_scope":
        proposal = proposal.replace("Preserve the sort order.", "Reverse the sort order.")
    elif fault == "unreachable_case_ref":
        edits[CHOICES] = {"replace_lines": [5, 10], "insert_after": []}
        proposal = _body(FIXED, "choices", case={"id": "b-ref", "case_ref": "rows#b-example", "outcome": "accept"})
    repeated = _body("The disagreement remains.", documents=(ROWS, CHOICES))
    calls = _fake_ai(monkeypatch, edits, {CHOICES: proposal}, reports=[repeated, repeated])
    _forbid_publication(monkeypatch, tmp_path)

    with pytest.raises(DesignConsistencyError, match="failed after 2 attempts"):
        generator.reconcile_generated_design(tmp_path)

    audit = json.loads((tmp_path / generator.DESIGN_RECONCILIATION_FAILURE_LOG).read_text())
    assert audit["outcome"] == "failed"
    assert [attempt["attempt"] for attempt in audit["attempts"]] == [1, 2]
    phases = [name for name, _ in calls]
    if fault in ("no_selection", "empty_scope"):
        assert phases == ["select", "select"]
    elif fault == "reported_again":
        assert phases == ["select", CHOICES, REPORTER, CHOICES, REPORTER]
        assert all("The disagreement remains." in attempt["reason"] for attempt in audit["attempts"])
        assert all(value in calls[-1][1] for value in (DISPUTE, REQUIREMENT, COMMON, FIXED, CORRECT))
    else:
        assert phases == ["select", CHOICES, CHOICES]
        reason = {
            "unchanged": "did not change the document body",
            "outside_scope": "outside the approved edit scope",
            "unreachable_case_ref": "no planned dependency",
        }[fault]
        assert all(reason in attempt["reason"] for attempt in audit["attempts"])
        assert reason in calls[-1][1]
    if fault == "unreachable_case_ref":
        for _, prompt in calls[1:]:
            assert "Available owner case_ref values: ['filters#b-example']." in prompt
        assert "The wave_config is fixed for this rewrite." in calls[-1][1]
    assert all(path.read_bytes() == before for path, before in originals.items())
    assert not (tmp_path / generator.DESIGN_RECONCILIATION_LOG).exists()


def test_no_report_keeps_main_prompt_and_call_count(tmp_path, monkeypatch):
    _project(tmp_path, left=FIXED)
    calls = _fake_ai(monkeypatch, {}, {})
    generator.generate_wave(tmp_path, 4)
    # Captured from the same fixture with generator.py at 94c2644.
    assert [hashlib.sha256(prompt.encode()).hexdigest() for _, prompt in calls] == [
        "30e64edb8199e91d4c370816a09ee3cabb05c6264a50ad3415ed84d3e8e3190e",
    ]
    calls.clear()
    generator.reconcile_generated_design(tmp_path)
    assert calls == []


def test_same_target_keeps_other_wave_scope_separate(tmp_path, monkeypatch):
    _project(tmp_path)
    upstream = "docs/design/filters.md"
    other = "The choice resets despite the per-user setting."
    original = _body(MISSING, "choices").replace("Preserve the sort order.", "Reset on every visit.")
    _write(tmp_path, CHOICES, HEADER + original)
    issues = [
        {"documents": [CHOICES, ROWS], "quote": DISPUTE},
        {"documents": [upstream, CHOICES], "quote": other},
    ]
    report = _body(f"{DISPUTE} {other}").replace('"unresolved": []', f'"unresolved": {json.dumps(issues)}')
    _write(tmp_path, REPORTER, report)
    calls = []

    def fake(command, prompt):
        assert command == "fake-ai"
        if prompt.startswith(f"Select reconciliation edit locations in {CHOICES}."):
            calls.append("other wave")
            assert other in prompt and COMMON in prompt
            assert DISPUTE not in prompt and CORRECT not in prompt
            return json.dumps({"replace_lines": [7], "insert_after": []})
        if prompt.startswith("Select reconciliation edit locations"):
            calls.append("pair")
            assert DISPUTE in prompt and CORRECT in prompt
            assert other not in prompt
            return json.dumps({"edits": {CHOICES: LINE}, "provisional_decision": ""})
        if prompt.startswith(f"Reconcile the Markdown document at {CHOICES}."):
            calls.append("rewrite")
            assert all(value in prompt for value in (DISPUTE, other, CORRECT, COMMON))
            return original.replace(MISSING, FIXED).replace("Reset on every visit.", "Restore the user's choice.")
        calls.append("review")
        assert FIXED in prompt and "Restore the user's choice." in prompt
        return RESOLVED

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    generator.reconcile_generated_design(tmp_path)
    assert sorted(calls[:2]) == ["other wave", "pair"]
    assert calls[2:] == ["rewrite", "review"]


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("overwrite", ["outside", "revert", "clear_only"])
def test_self_reporter_rechecks_pair_within_scope(tmp_path, monkeypatch, saved, overwrite):
    _project(tmp_path)
    other = "My review disagrees with the formatting rule."
    initial = _reports({"documents": [CHOICES, ROWS], "quote": DISPUTE},
                       {"documents": [REPORTER, "docs/design/format.md"], "quote": other})
    if saved:
        _write(tmp_path, REPORTER, initial)
    scoped = []
    unscoped = []

    def fake(command, prompt):
        if prompt.startswith(f"Select reconciliation edit locations in {REPORTER}."):
            return json.dumps({"replace_lines": [5, 10], "insert_after": []})
        if prompt.startswith("Select reconciliation edit locations"):
            return json.dumps({"edits": {CHOICES: LINE}, "provisional_decision": ""})
        if prompt.startswith(f"Reconcile the Markdown document at {CHOICES}."):
            return _body(FIXED, "choices")
        assert "Node ID: test:review" in prompt
        if prompt.startswith(f"Reconcile the Markdown document at {REPORTER}."):
            scoped.append(prompt)
            if overwrite == "clear_only":
                return _body(f"{DISPUTE} {other}")
            return RESOLVED
        unscoped.append(prompt)
        if not saved and len(unscoped) == 1:
            return initial
        if overwrite == "outside":
            return RESOLVED.replace("Preserve the sort order.", "Discard the sort order.")
        return _body(f"{DISPUTE} {other}")

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)

    def run():
        if saved:
            generator.reconcile_generated_design(tmp_path)
        else:
            generator.generate_wave(tmp_path, 4)

    if overwrite == "clear_only":
        _forbid_publication(monkeypatch, tmp_path)
        with pytest.raises(DesignConsistencyError, match="did not change the document body"):
            run()
        assert len(scoped) == 2
        return
    run()
    assert generator.parse_frontmatter((tmp_path / REPORTER).read_text()).body.strip() == RESOLVED.strip()
    assert len(unscoped) == (0 if saved else 1)
    [review] = scoped
    assert all(value in review for value in (DISPUTE, other, FIXED, CORRECT, REQUIREMENT, COMMON))
    assert "Lines allowed to be replaced or removed: [5, 10]" in review
    assert "Report any remaining disagreements" in review


@pytest.mark.parametrize("indirect", [True, False])
def test_retry_refreshes_common_design_for_rewrite_and_reporter(tmp_path, monkeypatch, indirect):
    _project(tmp_path, indirect=indirect)
    source = "docs/design/source.md"
    config = load_project_config(tmp_path)
    waves = config["wave_config"]
    waves["0"] = [{"node_id": "design:source", "output": source, "title": "Source"}]
    waves["1"][0]["depends_on"] = ["design:source"]
    waves["4"].append({"node_id": "test:second", "output": SECOND, "title": "Second"})
    _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
    _write(tmp_path, source, _body("Remember each setting."))
    _write(tmp_path, REPORTER, REPORT)
    _write(tmp_path, SECOND, _body("The setting is not remembered.", documents=(source, UPSTREAM)))
    first, second = "Discarded upstream proposal.", "Current upstream proposal."
    upstream = iter([first, second])
    choices = _body(FIXED, "choices")
    proposals = iter([choices.replace("Preserve", "Reverse"), choices])
    selections, rewrites, reviews = [], [], []
    decision = "Keep the filter for this visit."

    def fake(command, prompt):
        if prompt.startswith(f"Select reconciliation edit locations in {UPSTREAM}."):
            return json.dumps(LINE)
        if prompt.startswith(f"Reconcile the Markdown document at {UPSTREAM}."):
            return _body(next(upstream), "filters", case=_owner_case("filters"))
        if prompt.startswith("Select reconciliation edit locations"):
            selections.append(prompt)
            return json.dumps({"edits": {CHOICES: LINE}, "provisional_decision": decision})
        if prompt.startswith(f"Reconcile the Markdown document at {CHOICES}."):
            rewrites.append(prompt)
            return next(proposals)
        if "Node ID: test:review" in prompt:
            reviews.append(prompt)
        else:
            assert "Node ID: test:second" in prompt
        return RESOLVED

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    generator.reconcile_generated_design(tmp_path)
    assert len(selections) == len(reviews) == 1 and len(rewrites) == 2
    assert first in selections[0] and first in rewrites[0]
    assert all(decision in prompt for prompt in rewrites)
    assert second in (tmp_path / UPSTREAM).read_text()
    for prompt in (rewrites[1], reviews[0]):
        assert second in prompt and first not in prompt


@pytest.mark.parametrize("peer,missing", [
    ("docs/design/sort.md", 5), ("docs/design/sort.md", 7), ("docs/design/sort.md", None),
    (UPSTREAM, 5), (UPSTREAM, 7), (UPSTREAM, None), (UPSTREAM, 1), (ROWS, 7),
])
def test_each_report_needs_its_own_body_edit_and_audit(tmp_path, monkeypatch, peer, missing):
    _project(tmp_path)
    other = "The sort order disagrees."
    config = load_project_config(tmp_path)
    if peer not in (UPSTREAM, ROWS):
        config["wave_config"]["3"].append({"node_id": "design:sort", "output": peer, "title": "Sort"})
        _write(tmp_path, peer, _body("Use a stable sort."))
    config["wave_config"]["4"].append({"node_id": "test:second", "output": SECOND, "title": "Second"})
    _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
    _write(tmp_path, REPORTER, REPORT)
    original = (tmp_path / CHOICES).read_bytes()
    scopes = {DISPUTE: LINE, other: {"replace_lines": [7], "insert_after": []}}
    issues = [{"documents": [CHOICES, peer], "quote": other}]
    if missing == 1:
        title = "The title disagrees."
        issues.append({"documents": [CHOICES, "docs/design/format.md"], "quote": title})
        scopes[title] = {"replace_lines": [1], "insert_after": []}
    _write(tmp_path, SECOND, _reports(*issues))
    responses = {}

    def fake(command, prompt):
        if prompt.startswith("Select reconciliation edit locations"):
            matches = [quote for quote in scopes if quote in prompt]
            assert len(matches) == 1
            issue = matches[0]
            reply = scopes[issue]
            if not prompt.startswith(f"Select reconciliation edit locations in {CHOICES}."):
                reply = {"edits": {CHOICES: reply}, "provisional_decision": ""}
            assert issue not in responses
            responses[issue] = json.dumps(reply)
            return responses[issue]
        if prompt.startswith(f"Reconcile the Markdown document at {CHOICES}."):
            allowed = [1, 5, 7] if missing == 1 else [5, 7]
            assert f"Lines allowed to be replaced or removed: {allowed}" in prompt
            result = _body(MISSING if missing == 5 else FIXED, "choices")
            return result if missing == 7 else result.replace("Preserve", "Reverse")
        return RESOLVED

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    if missing:
        _forbid_publication(monkeypatch, tmp_path)
        with pytest.raises(DesignConsistencyError, match="failed after 2 attempts"):
            generator.reconcile_generated_design(tmp_path)
        assert (tmp_path / CHOICES).read_bytes() == original
        assert not (tmp_path / generator.DESIGN_RECONCILIATION_LOG).exists()
        failure = json.loads((tmp_path / generator.DESIGN_RECONCILIATION_FAILURE_LOG).read_text())
        missing_quote = next(quote for quote, scope in scopes.items() if missing in scope["replace_lines"])
        for attempt in failure["attempts"]:
            assert "did not change the document body" in attempt["reason"]
            assert missing_quote in attempt["reason"]
            reports = attempt["rewrites"][CHOICES]["reports"]
            assert {item["quote"]: item["scope_response"]["text"] for item in reports} == responses
    else:
        generator.reconcile_generated_design(tmp_path)
        log = (tmp_path / generator.DESIGN_RECONCILIATION_LOG).read_text()
        reports = [json.loads(line) for line in log.splitlines()]
    assert {item["quote"]: item["scope"] for item in reports} == scopes
    assert {item["quote"]: item["scope_response"]["text"] for item in reports} == responses
    for item in reports:
        assert item["reporter"] == (REPORTER if item["quote"] == DISPUTE else SECOND)


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("fault", ["same_wave", "other_wave", "restore", "cleanup"])
def test_rollback_after_audit_failure(tmp_path, monkeypatch, saved, fault):
    _project(tmp_path)
    report = REPORT if fault != "other_wave" else _reports(
        {"documents": [UPSTREAM, CHOICES], "quote": DISPUTE},
        {"documents": [UPSTREAM, ROWS], "quote": "The predicates disagree."},
    )
    if saved:
        _write(tmp_path, REPORTER, report)
    rows = tmp_path / ROWS
    choices = tmp_path / CHOICES
    original = {path: path.read_bytes() for path in (choices, rows)}
    log = _write(tmp_path, generator.DESIGN_RECONCILIATION_LOG, "{}\n")
    proposals = {
        CHOICES: _body(FIXED, "choices"),
        ROWS: _body(CORRECT + " Other rows are hidden.", "rows", case=_owner_case("rows")),
    }
    replies = iter([RESOLVED] if saved else [report, RESOLVED])

    def fake(command, prompt):
        if prompt.startswith("Select reconciliation edit locations in "):
            return json.dumps(LINE)
        if prompt.startswith("Select reconciliation edit locations"):
            return json.dumps({"edits": dict.fromkeys(proposals, LINE), "provisional_decision": ""})
        for path, proposal in proposals.items():
            if prompt.startswith(f"Reconcile the Markdown document at {path}."):
                return proposal
        assert "Node ID: test:review" in prompt
        return next(replies)

    read, write, unlink = Path.read_bytes, Path.write_bytes, Path.unlink
    temp, restored = [], []

    def fail_replace(path, target):
        assert target == log and all(read(p) != original[p] for p in original)
        temp.append(path)
        raise PermissionError("audit replace failed")

    def read_during_rollback(path):
        if temp and path == rows and fault != "cleanup":
            raise PermissionError("rows not readable")
        return read(path)

    def restore(path, data):
        if temp and path in original:
            assert data == original[path]
            restored.append(path)
            if path == rows and fault in ("restore", "cleanup"):
                raise PermissionError("rows not writable")
        return write(path, data)

    def cleanup(path, *args, **kwargs):
        if path in temp and fault == "cleanup":
            raise PermissionError("audit cleanup failed")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    monkeypatch.setattr(Path, "replace", fail_replace)
    monkeypatch.setattr(Path, "read_bytes", read_during_rollback)
    monkeypatch.setattr(Path, "write_bytes", restore)
    monkeypatch.setattr(Path, "unlink", cleanup)
    with pytest.raises(OSError, match="audit replace failed") as error:
        if saved:
            generator.reconcile_generated_design(tmp_path)
        else:
            generator.generate_wave(tmp_path, 4)
    assert restored == [rows, choices]
    assert read(choices) == original[choices] and read(log) == b"{}\n"
    assert (tmp_path / REPORTER).exists() == saved
    if saved:
        assert (tmp_path / REPORTER).read_text() == report
    if fault in ("restore", "cleanup"):
        assert f"Could not restore: {ROWS}: rows not writable" in str(error.value)
        assert read(rows) != original[rows]
    else:
        assert read(rows) == original[rows] and str(error.value) == "audit replace failed"
    assert temp[0].exists() == ("audit cleanup failed" in str(error.value)) == (fault == "cleanup")


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("role", ["case", "self", "reporter", "legacy", "crlf"])
def test_declarations_alone_do_not_change_body(tmp_path, monkeypatch, saved, role):
    _project(tmp_path)
    report = REPORT
    if role == "self":
        extra = {"documents": [REPORTER, UPSTREAM], "quote": "Preserve the sort order."}
        report = report.replace('"unresolved": [', f'"unresolved": [{json.dumps(extra)}, ')
    elif role == "legacy":
        report = _reports({"documents": [CHOICES, ROWS], "quote": DISPUTE})
    elif role == "crlf":
        report = report.replace("\n", "\r\n")
    if saved:
        _write(tmp_path, REPORTER, report)
    declaration = {"replace_lines": [10], "insert_after": []}
    edits = {ROWS: declaration} if role == "case" else {CHOICES: LINE}
    cleared = _body(DISPUTE) if role == "legacy" else _body('<a id="b-report"></a>' + DISPUTE)
    replies = iter(([report] if not saved else []) + [RESOLVED if role == "case" else cleared] * 2)

    def fake(command, prompt):
        if prompt.startswith(f"Select reconciliation edit locations in {REPORTER}."):
            return json.dumps(declaration)
        if prompt.startswith("Select reconciliation edit locations"):
            return json.dumps({"edits": edits, "provisional_decision": ""})
        if prompt.startswith(f"Reconcile the Markdown document at {ROWS}."):
            return _body('<a id="b-example"></a>' + CORRECT, "rows")
        if prompt.startswith(f"Reconcile the Markdown document at {CHOICES}."):
            return _body(FIXED, "choices")
        assert "Node ID: test:review" in prompt
        return next(replies)

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    _forbid_publication(monkeypatch, tmp_path)
    with pytest.raises(DesignConsistencyError, match="failed after 2 attempts"):
        if saved:
            generator.reconcile_generated_design(tmp_path)
        else:
            generator.generate_wave(tmp_path, 4)
    attempts = json.loads((tmp_path / generator.DESIGN_RECONCILIATION_FAILURE_LOG).read_text())["attempts"]
    target = ROWS if role == "case" else REPORTER
    assert all(f"{target}: reconciliation did not change the document body" in a["reason"] for a in attempts)


@pytest.mark.parametrize("second", [REPORTER, SECOND])
@pytest.mark.parametrize("reverse", [True, False])
def test_identical_reports_share_selection_and_decision(tmp_path, monkeypatch, second, reverse):
    _project(tmp_path)
    first = {"documents": [CHOICES, ROWS], "quote": DISPUTE}
    other = first | {"documents": [ROWS, CHOICES]} if reverse else first
    if second == SECOND:
        config = load_project_config(tmp_path)
        config["wave_config"]["4"].append({"node_id": "test:second", "output": SECOND, "title": "Second"})
        _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
        _write(tmp_path, SECOND, _reports(other))
        _write(tmp_path, REPORTER, _reports(first))
    else:
        _write(tmp_path, REPORTER, _reports(first, other))
    decisions = iter(["Show the list.", "Show the detail."])
    selected, rewrites = [], []

    def fake(command, prompt):
        if prompt.startswith("Select reconciliation edit locations"):
            selected.append(prompt)
            return json.dumps({"edits": {CHOICES: LINE, ROWS: LINE}, "provisional_decision": next(decisions)})
        if prompt.startswith("Reconcile the Markdown document"):
            rewrites.append(prompt)
            if prompt.startswith(f"Reconcile the Markdown document at {CHOICES}."):
                return _body(FIXED, "choices")
            return _body(CORRECT + " Other rows are hidden.", "rows", case=_owner_case("rows"))
        return RESOLVED

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    generator.reconcile_generated_design(tmp_path)
    assert len(selected) == 1 and len(rewrites) == 2
    assert all(p.count("Show the list.") == 1 and "Show the detail." not in p for p in rewrites)
    log = (tmp_path / generator.DESIGN_RECONCILIATION_LOG).read_text()
    entries = [json.loads(line) for line in log.splitlines()]
    for path in (CHOICES, ROWS):
        reports = [entry for entry in entries if entry["rewritten"] == path]
        assert [entry["reporter"] for entry in reports] == [REPORTER, second]
        assert [entry["documents"] for entry in reports] == [first["documents"], other["documents"]]
        assert reports[0]["scope_response"] == reports[1]["scope_response"]


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("edit", ["delete", "adjacent", "nested", "insert", "both"])
def test_shifted_lines_do_not_resolve_another_report(tmp_path, monkeypatch, saved, edit):
    _project(tmp_path)
    other = "The sort order disagrees."
    report = _reports(*({"documents": [CHOICES, ROWS], "quote": quote} for quote in (DISPUTE, other)))
    if saved:
        _write(tmp_path, REPORTER, report)
    original = _body(MISSING, "choices").replace('<a id=', 'Remove this.\nKeep this.\n<a id=')
    _write(tmp_path, CHOICES, HEADER + original)
    proposal = original.replace("Remove this.\n", "")
    first, second = [5, 6], [6, 7]
    if edit == "adjacent":
        first = [5]
    elif edit == "nested":
        first, second = [5, 6, 7], [6]
    elif edit == "insert":
        proposal = original.replace("Remove this.", "Extra line.\nRemove this.")
    elif edit == "both":
        proposal = proposal.replace(MISSING, FIXED)

    def select(prompt):
        lines, position = (first, 4) if DISPUTE in prompt else (second, 7)
        return {CHOICES: {"replace_lines": lines, "insert_after": [position] if edit == "insert" else []}}

    calls = _fake_ai(monkeypatch, select, {CHOICES: proposal}, reports=[RESOLVED] if saved else [report, RESOLVED])

    def run():
        if saved:
            generator.reconcile_generated_design(tmp_path)
        else:
            generator.generate_wave(tmp_path, 4)

    if edit == "both":
        run()
        assert (tmp_path / CHOICES).read_text() == HEADER + proposal
        return
    _forbid_publication(monkeypatch, tmp_path)
    with pytest.raises(DesignConsistencyError, match="failed after 2 attempts"):
        run()
    assert [name for name, _ in calls][-4:] == ["select", "select", CHOICES, CHOICES]
    assert f"did not change the document body for {REPORTER}: {other}" in calls[-1][1]
    assert (tmp_path / CHOICES).read_text() == HEADER + original


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("path", ["./" + CHOICES, CHOICES.replace("/", "//")])
@pytest.mark.parametrize("self_report", [True, False])
def test_reporter_receives_current_draft_for_equivalent_path(tmp_path, monkeypatch, saved, path, self_report):
    _project(tmp_path)
    config = load_project_config(tmp_path)
    config["wave_config"]["3"][0]["output"] = path
    _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
    issues = [{"documents": [path, ROWS], "quote": DISPUTE}]
    if self_report:
        issues.append({"documents": [REPORTER, UPSTREAM], "quote": "The setting is not remembered."})
    report = _reports(*issues)
    if saved:
        _write(tmp_path, REPORTER, report)
    reviews = []

    def fake(command, prompt):
        if prompt.startswith(f"Select reconciliation edit locations in {REPORTER}."):
            return json.dumps({"replace_lines": [5, 10], "insert_after": []})
        if prompt.startswith("Select reconciliation edit locations"):
            return json.dumps({"edits": {path: LINE}, "provisional_decision": ""})
        if prompt.startswith(f"Reconcile the Markdown document at {path}."):
            return _body(FIXED, "choices")
        assert "Node ID: test:review" in prompt
        if "Check them again." not in prompt:
            assert not saved
            return report
        reviews.append(prompt)
        return RESOLVED if FIXED in prompt and MISSING not in prompt else report

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    if saved:
        generator.reconcile_generated_design(tmp_path)
    else:
        generator.generate_wave(tmp_path, 4)
    [review] = reviews
    assert FIXED in review and MISSING not in review and CORRECT in review
    assert (tmp_path / CHOICES).read_text() == HEADER + _body(FIXED, "choices")
