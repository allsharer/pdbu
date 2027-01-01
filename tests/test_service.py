"""Tests for the per-destination reminder scheduling added to PdbuService.

These use only config + a real (tmp_path-backed) HistoryStore -- no drive
detection or rsync involved -- since overall_schedule() and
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
    assert svc.overall_schedule().last_successful_backup == now - 100
    assert svc.per_destination_schedules() == {}


DAY = 86400


@pytest.mark.parametrize("age_a, age_b, due, stale", [  # interval: 3 days; None = never
    (1, 4, False, set()),            # taking turns on time
    (2.9, 5.8, False, set()),
    (3.1, 5.9, True, set()),         # neither drive used for an interval
    (1, 6.1, True, {"drive_b"}),     # drive B forgotten for two intervals
    (1, None, False, set()),         # drive B is new: it gets its turn first
    (6.1, None, True, {"drive_a", "drive_b"}),
    (None, None, True, {"drive_a", "drive_b"}),
])
def test_drives_take_turns(svc, age_a, age_b, due, stale):
    now = time.time()
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.drive_b.filesystem_uuid = "FS-B"
    for key, age in (("drive_a", age_a), ("drive_b", age_b)):
        if age is not None:
            _save_success(svc, key, now - age * DAY)
    assert svc.overall_schedule().due_now is due
    assert {key for key, s in svc.per_destination_schedules().items() if s.overdue} == stale


def test_new_drive_is_flagged_even_if_the_other_stays_in_use(svc):
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.drive_b.filesystem_uuid = "FS-B"
    for age in (7, 4, 1):
        _save_success(svc, "drive_a", time.time() - age * DAY)
    assert svc.per_destination_schedules()["drive_b"].overdue and svc.overall_schedule().due_now


def test_single_drive_is_due_after_one_interval(svc):
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    _save_success(svc, "drive_a", time.time() - 3.1 * DAY)
    assert svc.per_destination_schedules()["drive_a"].overdue and svc.overall_schedule().due_now


def test_each_machine_counts_separately(svc):
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.drive_b.filesystem_uuid = "FS-B"
    svc.cfg.machines["server"] = config.MachineConfig(hosts=["h"], home_directory="/home/a")
    svc.cfg.backup.machines = [svc.local_name, "server"]
    _save_success(svc, "drive_a", time.time())
    assert svc.overall_schedule().due_now  # the server was never backed up
    assert svc.machine_schedules()["server", "drive_a"].overdue


def test_drive_use_does_not_hide_a_late_ssh_backup(svc):
    svc.cfg.drive_a.filesystem_uuid = "FS-A"
    svc.cfg.ssh.enabled = True
    _save_success(svc, "drive_a", time.time())
    _save_success(svc, "ssh", time.time() - 3.1 * DAY)
    assert svc.per_destination_schedules()["ssh"].overdue and svc.overall_schedule().due_now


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
