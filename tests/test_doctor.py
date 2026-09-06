from __future__ import annotations

import os
import stat
import time

import pytest

from pdbu import config as config_mod
from pdbu import doctor, notifications, procutil, safety


# ---------------------------------------------------------------------------
# check_path_shadowing
# ---------------------------------------------------------------------------

def _make_executable(path):
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_path_shadowing_single_match_is_ok(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_executable(bin_dir / "pdbu")
    monkeypatch.setenv("PATH", str(bin_dir))

    result = doctor.check_path_shadowing()
    assert result.status == doctor.STATUS_OK
    assert str(bin_dir / "pdbu") in result.message


def test_path_shadowing_multiple_matches_warns(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    _make_executable(first / "pdbu")
    _make_executable(second / "pdbu")
    monkeypatch.setenv("PATH", f"{first}{os.pathsep}{second}")

    result = doctor.check_path_shadowing()
    assert result.status == doctor.STATUS_WARN
    assert str(first / "pdbu") in result.message
    assert str(second / "pdbu") in result.message


def test_path_shadowing_none_found_warns(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    result = doctor.check_path_shadowing()
    assert result.status == doctor.STATUS_WARN


# ---------------------------------------------------------------------------
# check_notify_send / check_fallback_notifications
# ---------------------------------------------------------------------------

def test_check_notify_send_ok_when_available(monkeypatch):
    monkeypatch.setattr(notifications, "available", lambda: True)
    assert doctor.check_notify_send().status == doctor.STATUS_OK


def test_check_notify_send_warns_when_missing(monkeypatch):
    monkeypatch.setattr(notifications, "available", lambda: False)
    assert doctor.check_notify_send().status == doctor.STATUS_WARN


def test_check_fallback_disabled_warns():
    cfg = config_mod.default_config()
    result = doctor.check_fallback_notifications(cfg)
    assert result.status == doctor.STATUS_WARN


def test_check_fallback_enabled_but_no_secret_fails(monkeypatch):
    cfg = config_mod.default_config()
    cfg.notifications.fallback_enabled = True
    monkeypatch.setattr(notifications, "fallback_configured", lambda: False)
    result = doctor.check_fallback_notifications(cfg)
    assert result.status == doctor.STATUS_FAIL


def test_check_fallback_enabled_and_configured_is_ok(monkeypatch):
    cfg = config_mod.default_config()
    cfg.notifications.fallback_enabled = True
    monkeypatch.setattr(notifications, "fallback_configured", lambda: True)
    result = doctor.check_fallback_notifications(cfg)
    assert result.status == doctor.STATUS_OK


# ---------------------------------------------------------------------------
# check_systemd_timer
# ---------------------------------------------------------------------------

def _fake_run(responses):
    def run(args, **kwargs):
        joined = " ".join(args)
        for pattern, result in responses.items():
            if all(p in joined for p in pattern):
                return procutil.CommandResult(args=args, returncode=result[0], stdout=result[1], stderr="")
        raise AssertionError(f"Unexpected command: {args}")
    return run


def test_systemd_timer_missing_systemctl_warns(monkeypatch):
    monkeypatch.setattr(procutil, "available", lambda cmd: False)
    result = doctor.check_systemd_timer()
    assert result.status == doctor.STATUS_WARN


def test_systemd_timer_not_enabled_fails(monkeypatch):
    monkeypatch.setattr(procutil, "available", lambda cmd: True)
    monkeypatch.setattr(procutil, "run", _fake_run({("is-enabled",): (1, "disabled\n")}))
    result = doctor.check_systemd_timer()
    assert result.status == doctor.STATUS_FAIL
    assert "disabled" in result.message


def test_systemd_timer_enabled_but_inactive_fails(monkeypatch):
    monkeypatch.setattr(procutil, "available", lambda cmd: True)
    monkeypatch.setattr(procutil, "run", _fake_run({
        ("is-enabled",): (0, "enabled\n"),
        ("is-active",): (3, "inactive\n"),
    }))
    result = doctor.check_systemd_timer()
    assert result.status == doctor.STATUS_FAIL
    assert "inactive" in result.message


def test_systemd_timer_never_triggered_warns(monkeypatch):
    monkeypatch.setattr(procutil, "available", lambda cmd: True)
    monkeypatch.setattr(procutil, "run", _fake_run({
        ("is-enabled",): (0, "enabled\n"),
        ("is-active",): (0, "active\n"),
        ("LastTriggerUSec",): (0, "n/a\n"),
    }))
    result = doctor.check_systemd_timer()
    assert result.status == doctor.STATUS_WARN


def test_systemd_timer_healthy_is_ok(monkeypatch):
    monkeypatch.setattr(procutil, "available", lambda cmd: True)
    monkeypatch.setattr(procutil, "run", _fake_run({
        ("is-enabled",): (0, "enabled\n"),
        ("is-active",): (0, "active\n"),
        ("LastTriggerUSec",): (0, "Sat 2026-09-06 00:29:46 EST\n"),
    }))
    result = doctor.check_systemd_timer()
    assert result.status == doctor.STATUS_OK


# ---------------------------------------------------------------------------
# check_stale_lock
# ---------------------------------------------------------------------------

def test_check_stale_lock_none_is_ok(monkeypatch):
    monkeypatch.setattr(safety, "read_stale_lock", lambda: None)
    assert doctor.check_stale_lock().status == doctor.STATUS_OK


def test_check_stale_lock_present_warns(monkeypatch):
    lock = safety.OperationLock(
        operation_id="op1", kind="backup", pid=-1, started_at=time.time(), source="/a", destination="/b"
    )
    monkeypatch.setattr(safety, "read_stale_lock", lambda: lock)
    result = doctor.check_stale_lock()
    assert result.status == doctor.STATUS_WARN
    assert "op1" in result.message


# ---------------------------------------------------------------------------
# check_state_dir_space
# ---------------------------------------------------------------------------

def test_check_state_dir_space_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.paths, "state_dir", lambda: tmp_path)
    result = doctor.check_state_dir_space(min_free_bytes=1)
    assert result.status == doctor.STATUS_OK


def test_check_state_dir_space_low_warns(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.paths, "state_dir", lambda: tmp_path)
    result = doctor.check_state_dir_space(min_free_bytes=10**18)
    assert result.status == doctor.STATUS_WARN


# ---------------------------------------------------------------------------
# worst_status
# ---------------------------------------------------------------------------

def test_worst_status_empty_is_ok():
    assert doctor.worst_status([]) == doctor.STATUS_OK


def test_worst_status_picks_most_severe():
    checks = [
        doctor.DoctorCheck("a", doctor.STATUS_OK, ""),
        doctor.DoctorCheck("b", doctor.STATUS_WARN, ""),
    ]
    assert doctor.worst_status(checks) == doctor.STATUS_WARN
    checks.append(doctor.DoctorCheck("c", doctor.STATUS_FAIL, ""))
    assert doctor.worst_status(checks) == doctor.STATUS_FAIL
