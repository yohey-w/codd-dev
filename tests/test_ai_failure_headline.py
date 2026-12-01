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


def _always_fail(monkeypatch, stderr, attempts):
    def fake_run(command, **kwargs):
        attempts.append(command)
        return _completed(command, returncode=1, stderr=stderr)
    monkeypatch.setattr(ai_invoke.subprocess, "run", fake_run)


def _fail_once(monkeypatch, stderr, attempts):
    def fake_run(command, **kwargs):
        attempts.append(command)
        if len(attempts) == 1:
            return _completed(command, returncode=1, stderr=stderr)
        return _completed(command, stdout="recovered")
    monkeypatch.setattr(ai_invoke.subprocess, "run", fake_run)


def test_exhausted_usage_line_comes_first_and_is_not_retried(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts: list = []
    _always_fail(monkeypatch, f"{_WARNING}\n{_TRANSCRIPT}{_LIMIT}\n{_LIMIT}\n", attempts)

    with pytest.raises(ValueError) as excinfo:
        invoke_ai("mock-ai", "prompt")
    message = str(excinfo.value)
    assert message.splitlines()[0] == f"AI command failed: {_LIMIT}"
    assert _WARNING in message  # the full detail still follows
    assert len(attempts) == 1  # main retried this as "transient"


def test_exhausted_usage_is_not_retried_by_the_caller_retries_either(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts: list = []
    _always_fail(monkeypatch, f"{_LIMIT}\n", attempts)
    with pytest.raises(ValueError):
        invoke_ai("mock-ai", "prompt", retries=2)
    assert len(attempts) == 1


def test_exhausted_usage_on_the_first_line_is_not_retried(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts: list = []
    _always_fail(monkeypatch, f"{_LIMIT}\nrequest timed out\n", attempts)
    with pytest.raises(ValueError) as excinfo:
        invoke_ai("mock-ai", "prompt")
    assert str(excinfo.value).splitlines()[0] == f"AI command failed: {_LIMIT}"
    assert len(attempts) == 1


def test_per_minute_quota_is_still_transient(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts: list = []
    _fail_once(monkeypatch, "ERROR: 429 Quota exceeded for quota metric 'requests per minute'\n", attempts)
    assert invoke_ai("mock-ai", "prompt") == "recovered"
    assert len(attempts) == 2


def test_earlier_log_error_lines_do_not_block_a_transient_retry(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts: list = []
    _fail_once(monkeypatch,
               "ERROR:app.billing:usage limit reached for tenant acme\n"
               "ERROR: stream disconnected before completion: connection reset by peer\n",
               attempts)
    assert invoke_ai("mock-ai", "prompt") == "recovered"
    assert len(attempts) == 2


def test_other_failures_keep_their_message_unchanged(monkeypatch):
    monkeypatch.setattr(ai_invoke.time, "sleep", lambda _s: None)
    attempts: list = []
    stderr = f"{_WARNING}\nError: input exceeds the context window\n"
    _always_fail(monkeypatch, stderr, attempts)
    with pytest.raises(ValueError) as excinfo:
        invoke_ai("mock-ai", "prompt")
    assert str(excinfo.value) == "AI command failed: " + stderr.strip()
