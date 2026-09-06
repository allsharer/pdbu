"""Tests for the per-destination reminder scheduling added to PdbuService.

These use only config + a real (tmp_path-backed) HistoryStore -- no drive
detection or rsync involved -- since worst_case_last_backup() and
per_destination_schedules() are pure lookups over history + config.
"""

from __future__ import annotations

import time

import pytest

from pdbu import config, history, service


@pytest.fixture
def svc(tmp_path, xdg_env):
    cfg = config.default_config()
    cfg.reminders.interval_days = 3
    store = history.HistoryStore(tmp_path / "hist.sqlite3")
    return service.PdbuService(cfg, history_store=store)


def _save_success(svc, mode, end_time):
    svc.history.save(
        history.OperationRecord(
            operation_id=history.new_operation_id(),
            operation_type="backup",
            mode=mode,
            source="/home/user",
            destination="/dest",
            result="success",
            end_time=end_time,
        )
    )


def test_no_destinations_configured_falls_back_to_global(svc):
    now = time.time()
    _save_success(svc, "ssh", now - 100)  # ssh disabled -> not "configured"
    assert svc.worst_case_last_backup() == now - 100
    assert svc.per_destination_schedules() == {}


def test_worst_case_uses_earliest_configured_destination(svc):
    now = time.time()
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.drive_b.filesystem_uuid = "FS-B"
    _save_success(svc, "drive_a", now - 1 * 86400)   # recent
    _save_success(svc, "drive_b", now - 20 * 86400)  # stale

    assert svc.worst_case_last_backup() == pytest.approx(now - 20 * 86400, abs=2)


def test_worst_case_none_if_any_configured_destination_never_succeeded(svc):
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.drive_b.filesystem_uuid = "FS-B"
    _save_success(svc, "drive_a", time.time())
    # drive_b configured but never backed up
    assert svc.worst_case_last_backup() is None


def test_per_destination_schedules_flags_only_the_stale_drive(svc):
    now = time.time()
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.drive_b.filesystem_uuid = "FS-B"
    _save_success(svc, "drive_a", now - 1 * 86400)
    _save_success(svc, "drive_b", now - 20 * 86400)

    schedules = svc.per_destination_schedules()
    assert set(schedules) == {"drive_a", "drive_b"}
    assert schedules["drive_a"].overdue is False
    assert schedules["drive_b"].overdue is True


def test_per_destination_schedules_skips_unconfigured_drives(svc):
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    _save_success(svc, "drive_a", time.time())
    assert set(svc.per_destination_schedules()) == {"drive_a"}


def test_ssh_included_when_enabled(svc):
    svc.cfg.ssh.enabled = True
    _save_success(svc, "ssh", time.time())
    assert "ssh" in svc.per_destination_schedules()


def test_dashboard_status_includes_destination_schedules(svc):
    now = time.time()
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.drive_b.filesystem_uuid = "FS-B"
    _save_success(svc, "drive_a", now - 1 * 86400)
    _save_success(svc, "drive_b", now - 20 * 86400)

    dash = svc.dashboard_status()
    assert dash.destination_schedules["drive_b"].overdue is True
    # The aggregate schedule reflects the stale destination, not the
    # freshest one -- this is the bug per-destination tracking fixes.
    assert dash.schedule.overdue is True
