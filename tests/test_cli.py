"""CLI integration tests: exit codes and end-to-end backup/restore flows.

Drive detection is monkeypatched to a fake connected/mounted drive so
these tests never touch real block devices, and the XDG env is
redirected into tmp_path so nothing touches the real ~/.config/pdbu.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from pdbu import cli as cli_mod
from pdbu import config, devices, history, service


@pytest.fixture
def cli_env(tmp_path, xdg_env, monkeypatch):
    source = tmp_path / "home" / "user"
    source.mkdir(parents=True)
    (source / "doc.txt").write_text("hello")
    drive_mount = tmp_path / "media" / "PDBU-A"
    drive_mount.mkdir(parents=True)

    cfg = config.default_config()
    cfg.source.home_directory = str(source)
    cfg.drive_a.filesystem_uuid = "FAKE-FS-UUID-A"
    cfg.drive_a.mount_point = str(drive_mount)
    config.save(cfg)

    fake_status_a = devices.DriveStatus(
        label="Backup Drive A", configured=True, connected=True, is_luks=False,
        locked=False, luks_device_path=None, mapped_device_path="/dev/fake1",
        filesystem_uuid="FAKE-FS-UUID-A", mountpoint=str(drive_mount), mounted=True,
        identity_verified=True,
    )
    not_connected = devices.DriveStatus(
        label="Backup Drive B", configured=False, connected=False, is_luks=False,
        locked=None, luks_device_path=None, mapped_device_path=None,
        filesystem_uuid=None, mountpoint=None, mounted=False, identity_verified=False,
    )

    def fake_detect(drive_cfg, devs=None):
        if drive_cfg.name == "Backup Drive A":
            return fake_status_a
        return not_connected

    monkeypatch.setattr(devices, "detect_drive_status", fake_detect)

    backup_root = Path(service.local_backup_dir(str(drive_mount), cfg.drive_a))
    return {"source": source, "drive_mount": drive_mount, "backup_root": backup_root}


@pytest.fixture
def runner():
    return CliRunner()


def test_status_exit_code_ok(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["status"])
    assert result.exit_code == cli_mod.EXIT_OK


def test_backup_and_verify_and_history(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])
    assert result.exit_code == cli_mod.EXIT_OK, result.output
    assert (cli_env["backup_root"] / "doc.txt").read_text() == "hello"

    verify_result = runner.invoke(cli_mod.cli, ["verify", "--drive-a", "--json"])
    assert verify_result.exit_code == cli_mod.EXIT_OK
    payload = json.loads(verify_result.output)
    assert payload["identical"] is True

    history_result = runner.invoke(cli_mod.cli, ["history", "--json"])
    records = json.loads(history_result.output)
    assert records[0]["result"] == "success"
    assert records[0]["mode"] == "drive_a"


def test_backup_failure_triggers_fallback_notification(cli_env, runner, monkeypatch):
    sent = {}
    monkeypatch.setattr(
        cli_mod.notifications, "send_fallback",
        lambda title, body, ncfg: sent.setdefault("title", title) or sent.setdefault("body", body) or True,
    )

    cfg = config.load()
    cfg.notifications.fallback_enabled = True
    cfg.backup.extra_rsync_options = ["--this-option-does-not-exist"]
    config.save(cfg)

    result = runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])
    assert result.exit_code == cli_mod.EXIT_ERROR
    assert sent.get("title") == "PDBU: Backup failed"


def test_backup_success_does_not_trigger_fallback_notification(cli_env, runner, monkeypatch):
    sent = {}
    monkeypatch.setattr(
        cli_mod.notifications, "send_fallback", lambda title, body, ncfg: sent.setdefault("called", True) or True
    )
    cfg = config.load()
    cfg.notifications.fallback_enabled = True
    config.save(cfg)

    result = runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])
    assert result.exit_code == cli_mod.EXIT_OK
    assert "called" not in sent


def test_backup_writes_operation_log(cli_env, runner):
    runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])
    logs_result = runner.invoke(cli_mod.cli, ["logs"])
    op_id = logs_result.output.split()[0]
    log_detail = runner.invoke(cli_mod.cli, ["logs", op_id])
    assert "Backup started" in log_detail.output
    assert "Result: success" in log_detail.output


def test_restore_full_and_selected(cli_env, runner):
    runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])

    alt_dest = cli_env["source"].parent / "restore_dest"
    alt_dest.mkdir()
    result = runner.invoke(
        cli_mod.cli, ["-y", "restore", "--source", "drive-a", "--destination", str(alt_dest)]
    )
    assert result.exit_code == cli_mod.EXIT_OK, result.output
    assert (alt_dest / "doc.txt").read_text() == "hello"


def test_restore_to_dangerous_destination_exits_with_safety_code(cli_env, runner):
    result = runner.invoke(
        cli_mod.cli, ["-y", "restore", "--source", "drive-a", "--destination", "/etc"]
    )
    assert result.exit_code == cli_mod.EXIT_SAFETY


def test_backup_to_unconfigured_drive_fails_cleanly(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["backup", "--drive-b"])
    assert result.exit_code != cli_mod.EXIT_OK


def test_drives_json_shape(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["drives", "--json"])
    assert result.exit_code == cli_mod.EXIT_OK
    payload = json.loads(result.output)
    assert payload["drive_a"]["connected"] is True
    assert payload["recommended_next"] in ("drive_a", "drive_b")


def test_schedule_set_and_show(cli_env, runner):
    set_result = runner.invoke(cli_mod.cli, ["schedule", "--interval", "14d"])
    assert set_result.exit_code == cli_mod.EXIT_OK
    show_result = runner.invoke(cli_mod.cli, ["schedule"])
    assert "14" in show_result.output


def test_config_show_and_json(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["config", "--json"])
    assert result.exit_code == cli_mod.EXIT_OK
    payload = json.loads(result.output)
    assert "source" in payload and "ssh" in payload


def test_dry_run_backup_does_not_write(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["backup", "--drive-a", "--dry-run"])
    assert result.exit_code == cli_mod.EXIT_OK
    assert not (cli_env["backup_root"] / "doc.txt").exists()


def test_delete_confirmation_required_without_yes(cli_env, runner, monkeypatch):
    runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])
    (cli_env["source"] / "doc.txt").unlink()

    cfg = config.load()
    cfg.backup.delete_confirm_threshold = 0
    config.save(cfg)

    # non-interactive (no --yes, no tty) => confirm_delete returns False => confirmation required
    result = runner.invoke(cli_mod.cli, ["backup", "--drive-a"], input="")
    assert result.exit_code == cli_mod.EXIT_CONFIRMATION_REQUIRED


def test_delete_confirmed_with_yes_flag(cli_env, runner):
    runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])
    (cli_env["source"] / "doc.txt").unlink()

    cfg = config.load()
    cfg.backup.delete_confirm_threshold = 0
    config.save(cfg)

    result = runner.invoke(cli_mod.cli, ["-y", "backup", "--drive-a"])
    assert result.exit_code == cli_mod.EXIT_OK
    assert not (cli_env["backup_root"] / "doc.txt").exists()


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

def test_doctor_runs_and_reports_json(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["doctor", "--json"])
    assert result.exit_code in (cli_mod.EXIT_OK, cli_mod.EXIT_ERROR)
    payload = json.loads(result.output)
    assert isinstance(payload, list)
    assert any(c["name"] == "PATH" for c in payload)
    assert all(c["status"] in ("ok", "warn", "fail") for c in payload)


def test_doctor_flags_stale_configured_drive(cli_env, runner):
    # drive_a (from cli_env) gets a fresh backup below; drive_b is given a
    # UUID and a 30-day-old success, so it alone should come back stale.
    cfg = config.load()
    cfg.drive_b.filesystem_uuid = "FAKE-FS-UUID-B"
    cfg.reminders.interval_days = 1
    config.save(cfg)

    runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])

    svc = service.PdbuService(config.load())
    svc.history.save(history.OperationRecord(
        operation_id=history.new_operation_id(), operation_type="backup", mode="drive_b",
        source="/home/user", destination="/dest", result="success",
        end_time=time.time() - 30 * 86400,
    ))
    svc.close()

    result = runner.invoke(cli_mod.cli, ["doctor", "--json"])
    payload = json.loads(result.output)
    by_name = {c["name"]: c for c in payload}
    assert by_name["Destination: Backup Drive B"]["status"] == "warn"
    assert by_name["Destination: Backup Drive A"]["status"] == "ok"


# ---------------------------------------------------------------------------
# notifications (fallback channel)
# ---------------------------------------------------------------------------

def test_notifications_status_shows_disabled_by_default(cli_env, runner):
    result = runner.invoke(cli_mod.cli, ["notifications", "status"])
    assert result.exit_code == cli_mod.EXIT_OK
    assert "disabled" in result.output


def test_notifications_set_webhook_enables_and_stores(cli_env, runner, monkeypatch):
    stored = {}
    monkeypatch.setattr(cli_mod.secrets_store, "store", lambda key, secret, label: stored.__setitem__(key, secret))
    monkeypatch.setattr(cli_mod.secrets_store, "lookup", lambda key: stored.get(key))
    monkeypatch.setattr(cli_mod.secrets_store, "clear", lambda key: stored.pop(key, None))

    result = runner.invoke(
        cli_mod.cli, ["notifications", "set-webhook", "https://example.invalid/hook", "--kind", "ntfy"]
    )
    assert result.exit_code == cli_mod.EXIT_OK

    cfg = config.load()
    assert cfg.notifications.fallback_enabled is True
    assert cfg.notifications.fallback_kind == "ntfy"
    assert stored[cli_mod.notifications.FALLBACK_URL_SECRET_KEY] == "https://example.invalid/hook"

    status_result = runner.invoke(cli_mod.cli, ["notifications", "status"])
    assert "configured" in status_result.output

    clear_result = runner.invoke(cli_mod.cli, ["notifications", "clear"])
    assert clear_result.exit_code == cli_mod.EXIT_OK
    assert config.load().notifications.fallback_enabled is False
    assert cli_mod.notifications.FALLBACK_URL_SECRET_KEY not in stored


def test_notifications_test_reports_each_channel(cli_env, runner, monkeypatch):
    monkeypatch.setattr(cli_mod.notifications, "available", lambda: False)
    monkeypatch.setattr(cli_mod.notifications, "send_fallback", lambda title, body, ncfg: True)
    cfg = config.load()
    cfg.notifications.fallback_enabled = True
    config.save(cfg)

    result = runner.invoke(cli_mod.cli, ["notifications", "test"])
    assert result.exit_code == cli_mod.EXIT_OK
    assert "fallback" in result.output.lower()


def test_notifications_test_fails_when_nothing_available(cli_env, runner, monkeypatch):
    monkeypatch.setattr(cli_mod.notifications, "available", lambda: False)
    result = runner.invoke(cli_mod.cli, ["notifications", "test"])
    assert result.exit_code == cli_mod.EXIT_ERROR


# ---------------------------------------------------------------------------
# reminder-check (per-destination staleness + fallback channel)
# ---------------------------------------------------------------------------

def test_no_reminder_after_a_backup_on_one_of_two_drives(cli_env, runner, monkeypatch):
    sent = []
    monkeypatch.setattr(cli_mod.notifications, "available", lambda: True)
    monkeypatch.setattr(cli_mod.notifications, "send_reminder_notification", lambda body: sent.append(body))
    cfg = config.load()
    cfg.drive_b.filesystem_uuid = "FAKE-FS-UUID-B"
    config.save(cfg)
    runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])
    assert runner.invoke(cli_mod.cli, ["reminder-check"]).exit_code == cli_mod.EXIT_OK
    assert sent == []
    assert "Due now: False" in runner.invoke(cli_mod.cli, ["schedule"]).output
    checks = {c["name"]: c["status"] for c in json.loads(runner.invoke(cli_mod.cli, ["doctor", "--json"]).output)}
    assert checks["Destination: Backup Drive B"] == "ok"

    svc = service.PdbuService(config.load())
    record = svc.history.last_successful_backup()
    record.end_time -= 8 * 86400
    svc.history.save(record)
    svc.close()
    runner.invoke(cli_mod.cli, ["reminder-check"])
    assert len(sent) == 1 and "was 8.0 day" in sent[0]


def test_reminder_check_names_the_stale_destination_in_fallback_body(cli_env, runner, monkeypatch):
    monkeypatch.setattr(cli_mod.notifications, "available", lambda: False)
    sent = {}
    monkeypatch.setattr(
        cli_mod.notifications, "send_fallback",
        lambda title, body, ncfg: sent.setdefault("body", body) or True,
    )

    cfg = config.load()
    cfg.drive_b.filesystem_uuid = "FAKE-FS-UUID-B"
    cfg.reminders.interval_days = 1
    cfg.notifications.fallback_enabled = True
    config.save(cfg)

    runner.invoke(cli_mod.cli, ["-q", "backup", "--drive-a"])  # drive_a: fresh

    svc = service.PdbuService(config.load())
    svc.history.save(history.OperationRecord(  # drive_b: 30 days stale
        operation_id=history.new_operation_id(), operation_type="backup", mode="drive_b",
        source="/home/user", destination="/dest", result="success",
        end_time=time.time() - 30 * 86400,
    ))
    svc.close()

    result = runner.invoke(cli_mod.cli, ["reminder-check"])
    assert result.exit_code == cli_mod.EXIT_OK
    assert "Backup Drive B" in sent.get("body", "")
    assert "Backup Drive A" not in sent.get("body", "")
