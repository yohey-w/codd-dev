"""An AI command failure names the CLI's own error line first, and an exhausted
usage limit is not retried as a transient transport error.

Live symptom: an agent CLI printed a benign configuration warning on its first
stderr line and "ERROR: You've hit your usage limit ... try again at <time>"
near the end. The stage error showed only the warning, and the call was retried
as "transient" because the long transcript happened to contain transport words.
"""
from __future__ import annotations

import subprocess

import pytest

import codd.ai_invoke as ai_invoke
from codd.ai_invoke import invoke_ai

_WARNING = "warning: Untrusted project-local configuration is disabled."
_TRANSCRIPT = "exec\n$ pytest -q\nrequest timed out while waiting\n" * 3
_LIMIT = "ERROR: You've hit your usage limit. Try again at Dec 4th, 9:50 AM."


def _completed(command, returncode=0, stdout="ai output", stderr=""):
    return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr=stderr)


def test_failure_message_starts_with_the_cli_error_line(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    stderr = f"{_WARNING}\n{_TRANSCRIPT}{_LIMIT}\n{_LIMIT}\n"
    monkeypatch.setattr(ai_invoke.subprocess, "run",
                        lambda command, **kwargs: _completed(command, returncode=1, stderr=stderr))

    with pytest.raises(ValueError) as excinfo:
        invoke_ai("mock-ai", "prompt")
    message = str(excinfo.value)
    assert message.splitlines()[0] == f"AI command failed: {_LIMIT}"
    assert _WARNING in message  # the full detail still follows


def test_exhausted_usage_limit_is_not_retried_even_with_transport_words(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts = []

    def fake_run(command, **kwargs):
        attempts.append(command)
        return _completed(command, returncode=1, stderr=f"{_WARNING}\n{_TRANSCRIPT}{_LIMIT}\n")

    monkeypatch.setattr(ai_invoke.subprocess, "run", fake_run)
    with pytest.raises(ValueError):
        invoke_ai("mock-ai", "prompt")
    assert len(attempts) == 1  # main retried this as "transient"


def test_transient_error_line_is_still_retried(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts = []

    def fake_run(command, **kwargs):
        attempts.append(command)
        if len(attempts) == 1:
            return _completed(command, returncode=1,
                              stderr=f"{_WARNING}\nERROR: stream error: connection reset by peer\n")
        return _completed(command, stdout="recovered")

    monkeypatch.setattr(ai_invoke.subprocess, "run", fake_run)
    assert invoke_ai("mock-ai", "prompt") == "recovered"
    assert len(attempts) == 2


def test_usage_words_outside_error_lines_do_not_block_a_transient_retry(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts = []

    def fake_run(command, **kwargs):
        attempts.append(command)
        if len(attempts) == 1:
            return _completed(command, returncode=1,
                              stderr="reading docs: the usage limit section\nconnection reset by peer\n")
        return _completed(command, stdout="recovered")

    monkeypatch.setattr(ai_invoke.subprocess, "run", fake_run)
    assert invoke_ai("mock-ai", "prompt") == "recovered"
    assert len(attempts) == 2


def test_headline_is_not_repeated_when_already_first():
    detail = f"{_LIMIT}\nmore"
    assert ai_invoke._with_error_headline(detail) == detail
    assert ai_invoke._with_error_headline("plain failure") == "plain failure"
