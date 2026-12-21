"""Unit tests for container_failure_reason; they need no cluster."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from helpers import container_failure_reason

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
BEFORE = NOW - timedelta(minutes=5)
AFTER = NOW + timedelta(minutes=5)


def terminated(reason=None, exit_code=1, finished_at=AFTER):
    return SimpleNamespace(reason=reason, exit_code=exit_code, finished_at=finished_at)


def status(state=None, last=None, restart_count=0):
    return SimpleNamespace(
        state=state,
        last_state=SimpleNamespace(terminated=last) if last is not None else None,
        restart_count=restart_count,
    )


def running():
    return SimpleNamespace(waiting=None, terminated=None)


def waiting(reason):
    return SimpleNamespace(waiting=SimpleNamespace(reason=reason), terminated=None)


def now_terminated(term):
    return SimpleNamespace(waiting=None, terminated=term)


@pytest.mark.parametrize(
    "container_status, expected",
    [
        (status(now_terminated(terminated("OOMKilled", 137))), "OOMKilled"),
        (status(now_terminated(terminated("Error", 137))), "Error"),
        (status(waiting("CrashLoopBackOff")), "CrashLoopBackOff"),
        (status(running(), terminated("OOMKilled", 137), restart_count=2), "OOMKilled"),
        (status(now_terminated(terminated("Error", 1))), None),
        (status(now_terminated(terminated("Error", 143))), None),
        (status(running(), terminated("OOMKilled", 137), restart_count=1), None),
        (status(running()), None),
    ],
)
def test_without_baseline(container_status, expected):
    assert container_failure_reason(container_status) == expected


@pytest.mark.parametrize(
    "container_status, expected",
    [
        (status(now_terminated(terminated("OOMKilled", 137, AFTER))), "OOMKilled"),
        (status(now_terminated(terminated("OOMKilled", 137, BEFORE))), None),
        (status(running(), terminated("OOMKilled", 137, AFTER), restart_count=2), "OOMKilled"),
        (status(running(), terminated("OOMKilled", 137, BEFORE), restart_count=3), None),
        # Backoff counts only when the kill that caused it came after the resource change.
        (status(waiting("CrashLoopBackOff"), terminated("OOMKilled", 137, AFTER)), "CrashLoopBackOff"),
        (status(waiting("CrashLoopBackOff"), terminated("OOMKilled", 137, BEFORE)), None),
        (status(waiting("CrashLoopBackOff"), terminated("Error", 1, AFTER)), None),
        (status(waiting("CrashLoopBackOff")), None),
        (status(now_terminated(terminated("OOMKilled", 137, None))), None),
    ],
)
def test_with_baseline(container_status, expected):
    assert container_failure_reason(container_status, since=NOW) == expected
