"""Third-party disagreements between two previously generated designs."""

import hashlib
import json

import pytest
import yaml

from codd import generator
from codd.config import load_project_config
from codd.design_consistency import DesignConsistencyError, enforce_design_consistency
from tests.test_design_consistency import _write


CHOICES = "docs/design/choices.md"
ROWS = "docs/design/rows.md"
REPORTER = "docs/test/review.md"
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
            return json.dumps({"edits": edits, "provisional_decision": decision})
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


@pytest.mark.parametrize("entry", ["generate", "saved", "force"])
@pytest.mark.parametrize("reverse", [False, True])
def test_only_missing_choice_is_rewritten(tmp_path, monkeypatch, entry, reverse):
    _project(tmp_path, reverse=reverse, indirect=entry != "saved")
    report = _body(DISPUTE, documents=(ROWS, CHOICES)) if reverse else REPORT
    original = (tmp_path / ROWS).read_bytes()
    if entry == "force":
        # The rejected forced regeneration differs from the original on disk.
        # Restoring that reporter in memory must not write it again.
        _fake_ai(monkeypatch, {}, {})
        generator.generate_wave(tmp_path, 4)
    calls = _fake_ai(monkeypatch, {CHOICES: LINE}, {CHOICES: _body(FIXED, "choices")},
                     reports=[RESOLVED] if entry == "saved" else [report, RESOLVED])
    published = []
    publish = generator._publish_reconciled_design

    def record(root, paths, snapshots, drafts, entries):
        published.extend(drafts)
        return publish(root, paths, snapshots, drafts, entries)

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
