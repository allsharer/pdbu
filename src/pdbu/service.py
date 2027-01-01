"""Shared backup/restore orchestration used by both the CLI and the GUI.

This is the one place that wires together configuration, safety checks,
drive detection/unlocking, the rsync engine, and history/logging into a
complete "do a backup" or "do a restore" operation. Neither the CLI nor
the GUI implement any of that logic themselves — they only call into
:class:`BackupService` / :class:`RestoreService`, so behaviour is
guaranteed to match between the two front ends.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from pdbu import (
    devices, history, logging_setup, luks, machines, procutil, restore, rsync_engine, safety, scheduler,
    ssh_backend, system_data,
)
from pdbu.config import Config, DriveConfig
from pdbu.rsync_engine import ProgressEvent, RsyncOptions, SSHOptions

logger = logging.getLogger("pdbu.service")


class ServiceError(Exception):
    pass


class ConfirmationRequired(ServiceError):
    """Raised when an operation needs explicit user confirmation to proceed."""

    def __init__(self, message: str, *, detail: object = None):
        super().__init__(message)
        self.detail = detail


@dataclass
class DestinationSpec:
    kind: str  # "drive_a" | "drive_b" | "ssh"
    local_path: str | None = None
    ssh: SSHOptions | None = None
    drive_status: devices.DriveStatus | None = None
    destination_identity: str = ""
    machine: str = ""  # "" = this machine
    system_path: str | None = None  # where system snapshots go; None = not possible here


def ssh_options_from_config(cfg: Config) -> SSHOptions:
    return SSHOptions(
        host=cfg.ssh.host,
        port=cfg.ssh.port,
        username=cfg.ssh.username,
        identity_file=cfg.ssh.identity_file,
        host_alias=cfg.ssh.host_alias,
        strict_host_key_checking=cfg.ssh.strict_host_key_checking,
        connect_timeout_seconds=cfg.ssh.connect_timeout_seconds,
    )


def _drive_config(cfg: Config, drive_key: str) -> DriveConfig:
    if drive_key == "drive_a":
        return cfg.drive_a
    if drive_key == "drive_b":
        return cfg.drive_b
    raise ServiceError(f"Unknown drive key: {drive_key!r}")


def backup_hostname() -> str:
    """Short hostname of this machine, used to namespace backups on a drive.

    Lets one drive hold backups from several machines side by side
    (``<mount>/<backup_subdir>/<hostname>/``) instead of only ever
    supporting a single source machine per drive.
    """
    return machines.local_hostname()


def local_backup_dir(mountpoint: str, drive_cfg: DriveConfig, machine: str | None = None) -> str:
    """Where backups for this drive actually live under its mount point.

    Empty ``backup_subdir`` opts back out into mirroring the mount point
    itself (the pre-hostnamed, whole-drive behaviour).
    """
    if not drive_cfg.backup_subdir:
        return mountpoint
    return os.path.join(mountpoint, drive_cfg.backup_subdir, machine or backup_hostname())


class DashboardStatus:
    def __init__(
        self,
        last_backup: history.OperationRecord | None,
        schedule: "scheduler.ScheduleStatus",
        recommended_drive: str,
        drive_statuses: dict[str, devices.DriveStatus],
        ssh_configured: bool,
        recent_operations: list[history.OperationRecord],
        destination_schedules: dict[str, "scheduler.ScheduleStatus"] | None = None,
    ):
        self.last_backup = last_backup
        self.schedule = schedule
        self.recommended_drive = recommended_drive
        self.drive_statuses = drive_statuses
        self.ssh_configured = ssh_configured
        self.recent_operations = recent_operations
        # Per-destination (drive_a/drive_b/ssh) schedule, so a destination
        # that's gone stale is visible even while another keeps succeeding
        # on schedule and keeps `schedule` above looking healthy.
        self.destination_schedules = destination_schedules or {}


class PdbuService:
    """Facade combining status, backup, restore and verify operations."""

    def __init__(self, cfg: Config, history_store: history.HistoryStore | None = None):
        self.cfg = cfg
        self.history = history_store or history.HistoryStore()
        self.history.assign_machines(self._machine_from_destination)
        try:
            self.local_name = machines.local_machine(cfg).name
        except machines.MachineError as exc:
            raise ServiceError(str(exc)) from exc

    def close(self) -> None:
        self.history.close()

    # -- machines -----------------------------------------------------

    def _machine_from_destination(self, destination: str) -> str | None:
        parent, name = os.path.split((destination or "").rstrip("/"))
        subdirs = {d.backup_subdir for d in (self.cfg.drive_a, self.cfg.drive_b) if d.backup_subdir}
        return name if name and os.path.basename(parent) in subdirs else None

    def machine(self, name: str = "") -> machines.Machine:
        try:
            return machines.all_machines(self.cfg)[name or self.local_name]
        except KeyError:
            raise ServiceError(f"Unknown machine: {name}. 'pdbu machines' lists them.") from None

    def default_machines(self) -> list[str]:
        try:
            return machines.default_selection(self.cfg)
        except machines.MachineError as exc:
            raise ServiceError(str(exc)) from exc

    def last_success(self, machine: str, mode: str) -> float | None:
        last = self.history.last_successful_backup(mode, machine=machine, local_machine=self.local_name)
        return last.end_time if last else None

    def destinations_for(self, machine: str) -> list[str]:
        """Configured destinations that can hold this machine: either drive, and SSH for this one."""
        target = self.machine(machine)
        return [key for key in self._configured_destinations() if key != "ssh" or target.is_local]

    def machine_schedules(self, *, state=None) -> dict[tuple[str, str], "scheduler.ScheduleStatus"]:
        """Schedule of each (machine, destination) pair a normal backup covers.

        The drives take turns, so with two of them each has two intervals. A
        drive that never held the machine gets that long from the machine's
        first backup on the other drive.
        """
        state = state if state is not None else scheduler.load_state()
        drives = self._configured_drives()
        schedules = {}
        for name in self.default_machines():
            firsts = [
                record.end_time for key in drives
                if (record := self.history.last_successful_backup(
                    key, machine=name, local_machine=self.local_name, oldest=True)) and record.end_time
            ]
            for key in self.destinations_for(name):
                turns = {"intervals": len(drives), "since": min(firsts, default=None)} if key in drives else {}
                schedules[name, key] = scheduler.compute_schedule(
                    self.cfg.reminders, self.last_success(name, key), state=state, **turns
                )
        return schedules

    def choose_drive(self, machine: str) -> str:
        """The connected drive that has gone longest without this machine."""
        target = self.machine(machine)
        connected = [key for key, status in self.drive_statuses().items() if status.connected]
        if not connected:
            raise ServiceError(
                f"Neither {self.cfg.drive_a.name} nor {self.cfg.drive_b.name} is connected. Plug one in and try again."
            )
        return min(connected, key=lambda key: self.last_success(target.name, key) or 0)

    def suggested_drive(self) -> str:
        """The drive to use next: the one that did not get the last successful backup.

        Only a suggestion, for all machines together; either drive may be used.
        """
        configured = self._configured_drives()
        if len(configured) == 1:
            return configured[0]
        done = [r for r in map(self.history.last_successful_backup, ("drive_a", "drive_b")) if r]
        last = max(done, key=lambda r: r.end_time or 0, default=None)
        return devices.recommend_next_drive(last.mode if last else None)

    # -- status -------------------------------------------------------

    def drive_statuses(self) -> dict[str, devices.DriveStatus]:
        flat = devices.all_devices_flat()
        return {
            "drive_a": devices.detect_drive_status(self.cfg.drive_a, flat),
            "drive_b": devices.detect_drive_status(self.cfg.drive_b, flat),
        }

    def dashboard_status(self) -> DashboardStatus:
        last = self.history.last_successful_backup()
        state = scheduler.load_state()
        return DashboardStatus(
            last_backup=last,
            schedule=self.overall_schedule(state=state),
            recommended_drive=self.suggested_drive(),
            drive_statuses=self.drive_statuses(),
            ssh_configured=self.cfg.ssh.enabled,
            recent_operations=self.history.list(limit=10),
            destination_schedules=self.per_destination_schedules(state=state),
        )

    def _configured_drives(self) -> list[str]:
        return [key for key in self._configured_destinations() if key != "ssh"]

    def _configured_destinations(self) -> list[str]:
        """Destination keys ("drive_a"/"drive_b"/"ssh") worth tracking a schedule for.

        A drive with no UUID configured yet has nothing to be overdue
        about, so it's left out rather than reported as "never backed up".
        """
        keys = []
        for key in ("drive_a", "drive_b"):
            drive_cfg = _drive_config(self.cfg, key)
            if drive_cfg.luks_uuid or drive_cfg.filesystem_uuid:
                keys.append(key)
        if self.cfg.ssh.enabled:
            keys.append("ssh")
        return keys

    def per_destination_schedules(
        self, *, state: "scheduler.ReminderState | None" = None
    ) -> dict[str, "scheduler.ScheduleStatus"]:
        """Schedule of each configured destination: that of the machine furthest behind on it."""
        by_key: dict[str, list[scheduler.ScheduleStatus]] = {}
        for (_, key), sched in self.machine_schedules(state=state).items():
            by_key.setdefault(key, []).append(sched)
        return {
            key: scheduler.most_urgent(by_key[key]) for key in self._configured_destinations() if key in by_key
        }

    def overall_schedule(
        self, *, state: "scheduler.ReminderState | None" = None
    ) -> "scheduler.ScheduleStatus":
        """When the next backup is due, whichever of these comes first.

        - One interval after a usual machine's last success on *either* drive.
        - When a single destination goes stale (see :meth:`machine_schedules`),
          so that one drive in regular use can't hide a forgotten one.
        """
        state = state if state is not None else scheduler.load_state()
        schedules = list(self.machine_schedules(state=state).values())
        drives = self._configured_drives()
        for name in self.default_machines() if drives else []:
            last = max((t for key in drives if (t := self.last_success(name, key)) is not None), default=None)
            schedules.append(scheduler.compute_schedule(self.cfg.reminders, last, state=state))
        if not schedules:  # nothing is configured yet
            last_record = self.history.last_successful_backup()
            return scheduler.compute_schedule(
                self.cfg.reminders, last_record.end_time if last_record else None, state=state
            )
        return scheduler.most_urgent(schedules)

    # -- drive preparation ---------------------------------------------

    def unlock_drive(self, drive_key: str, passphrase: str) -> devices.DriveStatus:
        drive_cfg = _drive_config(self.cfg, drive_key)
        status = self.drive_statuses()[drive_key]
        if not status.connected:
            raise ServiceError(f"{drive_cfg.name} is not connected")
        if not status.locked:
            return status
        try:
            luks.unlock_and_mount(status.luks_device_path, passphrase)
        except luks.LuksError as exc:
            raise ServiceError(f"Could not unlock {drive_cfg.name}: {exc}") from exc
        return self.drive_statuses()[drive_key]

    def mount_drive(self, drive_key: str) -> devices.DriveStatus:
        drive_cfg = _drive_config(self.cfg, drive_key)
        status = self.drive_statuses()[drive_key]
        if not status.connected:
            raise ServiceError(f"{drive_cfg.name} is not connected")
        if status.locked:
            raise ServiceError(f"{drive_cfg.name} is locked; unlock it first")
        if status.mounted:
            return status
        if not status.mapped_device_path:
            raise ServiceError(f"{drive_cfg.name} has no accessible block device to mount")
        try:
            luks.mount(status.mapped_device_path)
        except luks.LuksError as exc:
            raise ServiceError(f"Could not mount {drive_cfg.name}: {exc}") from exc
        return self.drive_statuses()[drive_key]

    def unmount_drive(self, drive_key: str, *, lock_after: bool | None = None) -> None:
        drive_cfg = _drive_config(self.cfg, drive_key)
        status = self.drive_statuses()[drive_key]
        if not status.mounted or not status.mapped_device_path:
            return
        should_lock = drive_cfg.lock_after_backup if lock_after is None else lock_after
        try:
            luks.unmount_and_lock(
                status.mapped_device_path,
                status.luks_device_path or "",
                also_lock=should_lock and status.is_luks,
            )
        except luks.LuksError as exc:
            raise ServiceError(f"Could not unmount {drive_cfg.name}: {exc}") from exc

    def prepare_local_destination(
        self, drive_key: str, machine: str = "", *, for_reading: bool = False
    ) -> DestinationSpec:
        """Check the drive and return this machine's place on it.

        ``for_reading`` (restore, verify) requires an existing backup: an
        empty folder created on the spot must never pass for one.
        """
        drive_cfg = _drive_config(self.cfg, drive_key)
        target = self.machine(machine)
        if not target.is_local and not drive_cfg.backup_subdir:
            raise ServiceError(f"{drive_cfg.name} needs a backup_subdir before it can hold several machines")
        status = self.drive_statuses()[drive_key]

        if not status.connected:
            raise ServiceError(f"{drive_cfg.name} is not connected")
        if status.locked:
            raise ServiceError(f"{drive_cfg.name} is locked; unlock it before backing up")
        if not status.mounted or not status.mountpoint:
            raise ServiceError(
                f"{drive_cfg.name} is not mounted. Refusing to back up to an "
                "ordinary directory that might not actually be the external drive."
            )

        identity_problems = devices.verify_mount_identity(status, drive_cfg)
        blocking = [p for p in identity_problems if "does not match" in p]
        if blocking:
            raise ServiceError("; ".join(blocking))

        local_path = local_backup_dir(status.mountpoint, drive_cfg, target.name)
        if for_reading:
            if target.cfg.include_home and not (os.path.isdir(local_path) and os.listdir(local_path)):
                raise ServiceError(f"{drive_cfg.name} holds no backup of {target.name} (looked in {local_path})")
        elif local_path != status.mountpoint:
            try:
                os.makedirs(local_path, exist_ok=True)
            except OSError as exc:
                raise ServiceError(
                    f"Could not create backup directory {local_path}: {exc}"
                ) from exc

        return DestinationSpec(
            kind=drive_key,
            local_path=local_path,
            drive_status=status,
            destination_identity=status.filesystem_uuid or drive_cfg.filesystem_uuid,
            machine=target.name,
            system_path=(
                os.path.join(status.mountpoint, drive_cfg.backup_subdir, system_data.FOLDER, target.name)
                if drive_cfg.backup_subdir else None
            ),
        )

    def prepare_ssh_destination(self) -> DestinationSpec:
        if not self.cfg.ssh.enabled:
            raise ServiceError("SSH backup is not enabled in configuration")
        ssh_opts = ssh_options_from_config(self.cfg)
        identity = ssh_opts.connect_target
        mount = self.cfg.ssh.required_mount
        if mount:
            check = procutil.run(machines.command_for(ssh_opts, ["mountpoint", "-q", mount]), timeout=60)
            if not check.ok:
                raise ServiceError(
                    f"No drive is mounted at {mount} on {identity}, so nothing was backed up. {check.stderr.strip()}".strip()
                )
        return DestinationSpec(
            kind="ssh",
            local_path=self.cfg.ssh.destination,
            ssh=ssh_opts,
            destination_identity=identity,
        )

    def test_ssh_connection(self, *, password: str | None = None) -> ssh_backend.ConnectionTestResult:
        ssh_opts = ssh_options_from_config(self.cfg)
        return ssh_backend.test_connection(
            ssh_opts, use_password_auth=self.cfg.ssh.use_password_auth, password=password
        )

    def ssh_free_bytes(self) -> int:
        ssh_opts = ssh_options_from_config(self.cfg)
        return ssh_backend.remote_free_bytes(ssh_opts, self.cfg.ssh.destination)

    # -- backup ----------------------------------------------------------

    def _rsync_options(self, target: machines.Machine | None = None) -> RsyncOptions:
        return RsyncOptions(
            delete=self.cfg.backup.delete_removed_files,
            preserve_acls=self.cfg.backup.preserve_acls,
            preserve_xattrs=self.cfg.backup.preserve_xattrs,
            preserve_hard_links=self.cfg.backup.preserve_hard_links,
            numeric_ids=self.cfg.backup.numeric_ids,
            bandwidth_limit_kbps=self.cfg.backup.bandwidth_limit_kbps,
            exclusions=self.cfg.exclusions.active_patterns() + (list(target.cfg.exclude) if target else []),
            extra_options=list(self.cfg.backup.extra_rsync_options),
        )

    def check_stale_lock(self) -> safety.OperationLock | None:
        return safety.read_stale_lock()

    def _connect(self, target: machines.Machine) -> SSHOptions | None:
        try:
            return machines.connect(self.cfg, target)
        except machines.MachineError as exc:
            raise ServiceError(str(exc)) from exc

    def _check_paths(self, target: machines.Machine, dest: DestinationSpec) -> str:
        """Safety checks for the home mirror; returns the source folder."""
        source = machines.home_directory(self.cfg, target)
        if dest.ssh is not None:
            if not target.is_local:
                raise ServiceError(f"{target.name} can only be backed up to a drive, not to the SSH destination")
            # The far side can't be examined from here; rsync reports on it.
            safety.check_source(source).raise_if_errors()
            safety.check_destination(
                dest.local_path or ".", source=source, require_exists=False, allow_create=True
            ).raise_if_errors()
        elif target.is_local:
            safety.check_source(source).raise_if_errors()
            safety.validate_backup_paths(source, dest.local_path, require_dest_exists=True).raise_if_errors()
        else:
            safety.check_destination(dest.local_path, source=source, require_exists=True).raise_if_errors()
        return source

    def _compare(self, target, dest: DestinationSpec, source: str, conn: SSHOptions | None):
        """rsync dry run. Raises if it failed, since its counts would mean nothing."""
        result, report = rsync_engine.run_dry_run(
            source, dest.local_path, self._rsync_options(target), ssh=conn or dest.ssh, pull=conn is not None
        )
        if result.returncode not in (0, 23, 24):
            lines = [line for line in result.stderr.splitlines() if line.strip()]
            raise ServiceError(
                f"Could not compare {target.name} with its backup (rsync code {result.returncode}): "
                + (lines[0] if lines else "no message")
            )
        return result, report

    def dry_run_backup(self, dest: DestinationSpec):
        target = self.machine(dest.machine)
        source = self._check_paths(target, dest)
        return self._compare(target, dest, source, self._connect(target))

    def run_backup(
        self,
        dest: DestinationSpec,
        *,
        dry_run: bool = False,
        confirm_delete: Callable[[int], bool] | None = None,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        on_message: Callable[[str], None] | None = None,
        cancel_event=None,
        force: bool = False,
        allow_large_delete: bool = False,
    ) -> history.OperationRecord:
        """Back up one machine: its home folder, then its system data.

        The two parts are independent, so trouble with one doesn't stop the
        other, but the result is "success" only if every part succeeded.
        """
        target = self.machine(dest.machine)
        source = machines.home_directory(self.cfg, target)
        stale = safety.read_stale_lock()
        if stale is not None and not force:
            raise ConfirmationRequired(
                "A previous PDBU operation did not finish cleanly and may have left "
                "an incomplete backup. Review it before starting a new one.",
                detail=stale,
            )

        operation_id = history.new_operation_id()
        record = history.OperationRecord(
            operation_id=operation_id,
            operation_type="backup",
            mode=dest.kind,
            dry_run=dry_run,
            source=source if target.is_local else f"{target.name}:{source}",
            destination=dest.local_path or "",
            destination_identity=dest.destination_identity,
            machine=target.name,
        )
        safety.acquire_operation_lock(operation_id, "backup", record.source, record.destination)
        op_logger, op_handler = logging_setup.get_operation_logger(operation_id)
        record.log_path = str(logging_setup.operation_log_path(operation_id))
        op_logger.info(
            "Backup started: %s -> %s (mode=%s, dry_run=%s)", record.source, dest.local_path, dest.kind, dry_run
        )
        problem: Exception | None = None
        try:
            conn = self._connect(target)
            if target.cfg.include_home:
                try:
                    self._backup_home(
                        target, dest, conn, record, op_logger, dry_run=dry_run, confirm_delete=confirm_delete,
                        on_progress=on_progress, cancel_event=cancel_event, allow_large_delete=allow_large_delete,
                    )
                except (ServiceError, safety.SafetyError, procutil.CommandNotFoundError, OSError) as exc:
                    problem = exc
                    record.components["home"] = "failed"
                    record.errors.append(f"home folder: {exc}")
            if target.cfg.include_system and not dry_run and record.components.get("home") != "cancelled":
                self._backup_system(target, dest, conn, record, op_logger, on_message, cancel_event)

            outcomes = set(record.components.values())
            if "cancelled" in outcomes:
                record.result = "cancelled"
            elif outcomes == {"success"}:
                record.result = "success"
            elif outcomes <= {"failed"}:
                record.result = "failed"
            else:
                record.result = "partial"
            if problem is not None:
                raise problem
            return record
        except KeyboardInterrupt:
            record.result = "cancelled"
            raise
        except Exception as exc:
            if problem is None:
                record.result = "failed"
                record.errors.append(str(exc))
            raise
        finally:
            record.end_time = time.time()
            for warning in record.warnings:
                op_logger.warning(warning)
            for error in record.errors:
                op_logger.error(error)
            op_logger.info("Result: %s", record.result)
            op_logger.removeHandler(op_handler)
            op_handler.close()
            safety.release_operation_lock()
            self.history.save(record)
            if self.cfg.logging.retention_days:
                self.history.purge_older_than(self.cfg.logging.retention_days)
                logging_setup.purge_old_logs(self.cfg.logging.retention_days)

    def _backup_home(
        self, target, dest, conn, record, op_logger, *, dry_run, confirm_delete, on_progress, cancel_event,
        allow_large_delete,
    ) -> None:
        source = self._check_paths(target, dest)
        options = self._rsync_options(target)

        # One comparison answers both questions: is there room, and how much
        # would be deleted?
        _, report = self._compare(target, dest, source, conn)
        stats = report.stats
        if dest.ssh is None and self.cfg.backup.verify_destination:
            safety.check_free_space(
                dest.local_path, (stats.total_transferred_file_size if stats else None) or 0
            ).raise_if_errors()
        if options.delete:
            self._check_deletions(target, report, confirm_delete, allow_large_delete)

        ssh, pull = conn or dest.ssh, conn is not None
        record.command_options = rsync_engine.build_rsync_command(
            source, dest.local_path or "", options, ssh=ssh, dry_run=dry_run, pull=pull
        )
        op_logger.info("Command: %s", " ".join(record.command_options))
        result = rsync_engine.run_live(
            source, dest.local_path, options, ssh=ssh, pull=pull, dry_run=dry_run,
            on_progress=on_progress, cancel_event=cancel_event,
        )
        stats = rsync_engine.parse_stats_output(result.stdout)
        record.exit_code = result.returncode
        record.files_transferred = stats.number_of_regular_files_transferred
        record.bytes_transferred = stats.total_transferred_file_size
        record.files_deleted = stats.number_of_deleted_files
        messages = [line for line in result.stderr.splitlines() if line.strip()]
        if result.returncode == 24 and not result.cancelled:
            record.warnings += messages  # files removed while the copy ran: normal on a machine in use
        else:
            record.errors += messages
        if result.cancelled:
            outcome = "cancelled"
        else:
            outcome = {0: "success", 24: "success", 23: "partial"}.get(result.returncode, "failed")
        record.components["home"] = outcome
        op_logger.info("rsync exit code: %s", result.returncode)
        op_logger.info(
            "Files transferred: %s, bytes: %s, deleted: %s",
            record.files_transferred, record.bytes_transferred, record.files_deleted,
        )

    def _check_deletions(self, target, report, confirm_delete, allow_large_delete) -> None:
        count, stats = report.delete_count, report.stats
        if not safety.check_delete_confirmation_required(count, self.cfg.backup.delete_confirm_threshold):
            return
        limit = self.cfg.backup.max_delete_percent
        if stats and stats.number_of_files is not None:
            saved = stats.number_of_files - (stats.number_of_created_files or 0) + count
            percent = 100 * count / max(saved, 1)
            if percent > limit and not allow_large_delete:
                raise ServiceError(
                    f"Refused: this would delete {count} files, {percent:.0f}% of {target.name}'s backup "
                    f"(the limit is {limit}%). Check that its home folder is complete. If this is really "
                    "intended, run the backup again with --allow-large-delete."
                )
        if confirm_delete is None or not confirm_delete(count):
            raise ConfirmationRequired(
                f"This backup would delete {count} files from the "
                "destination to mirror the source. Confirm to proceed.",
                detail=report,
            )

    def _backup_system(self, target, dest, conn, record, op_logger, on_message, cancel_event) -> None:
        def note(text: str) -> None:
            op_logger.info("System data %s", text)
            if on_message is not None:
                on_message(text)

        try:
            if dest.system_path is None:
                raise ServiceError("they are only saved to drives that have a backup_subdir")
            encrypted = dest.drive_status is not None and dest.drive_status.is_luks
            if not encrypted and not self.cfg.backup.allow_unencrypted_system_data:
                raise ServiceError(
                    "this drive is not encrypted, and they contain passwords and private keys "
                    "(backup.allow_unencrypted_system_data overrides this)"
                )
            snapshot = system_data.create_snapshot(
                Path(dest.system_path), target.name, conn, keep=self.cfg.backup.system_snapshots_to_keep,
                cancel_event=cancel_event, on_message=note,
            )
        except system_data.Cancelled:
            record.components["system"] = "cancelled"
        except (ServiceError, system_data.SystemDataError, OSError) as exc:
            record.components["system"] = "failed"
            record.errors.append(f"databases and system settings NOT saved: {exc}")
        else:
            record.components["system"] = "partial" if snapshot.failures else "success"
            record.errors += [f"NOT saved: {failure}" for failure in snapshot.failures]
            record.warnings += snapshot.warnings
            op_logger.info("System snapshot: %s (%d items, %d bytes)", snapshot.path, snapshot.items, snapshot.bytes)

    # -- verify ------------------------------------------------------

    def verify(self, dest: DestinationSpec):
        """Compare source and destination without modifying either."""
        target = self.machine(dest.machine)
        source = self._check_paths(target, dest)
        return self._compare(target, dest, source, self._connect(target))

    def verify_system(self, dest: DestinationSpec) -> tuple[Path | None, list[str]]:
        """Re-read the newest system snapshot and check every checksum."""
        if dest.system_path is None:
            return None, ["this destination holds no databases or system settings"]
        return system_data.verify_latest(Path(dest.system_path))

    # -- restore -------------------------------------------------------

    def dry_run_restore(self, request: "restore.RestoreRequest"):
        restore.validate_restore_request(request).raise_if_errors()
        return restore.preview_restore(request)

    def run_restore(
        self,
        request: "restore.RestoreRequest",
        *,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel_event=None,
    ) -> history.OperationRecord:
        restore.validate_restore_request(request).raise_if_errors()

        operation_id = history.new_operation_id()
        mode = "ssh" if request.ssh else "local"
        record = history.OperationRecord(
            operation_id=operation_id,
            operation_type="restore",
            mode=mode,
            source=request.backup_root,
            destination=request.destination,
        )
        safety.acquire_operation_lock(operation_id, "restore", request.backup_root, request.destination)
        op_logger, op_handler = logging_setup.get_operation_logger(operation_id)
        record.log_path = str(logging_setup.operation_log_path(operation_id))
        op_logger.info(
            "Restore started: %s -> %s (conflict_mode=%s, selected=%d path(s))",
            request.backup_root, request.destination, request.conflict_mode, len(request.selected_paths),
        )
        try:
            result = restore.run_restore(request, on_progress=on_progress, cancel_event=cancel_event)
            stats = rsync_engine.parse_stats_output(result.stdout)
            record.end_time = time.time()
            record.exit_code = result.returncode
            record.files_transferred = stats.number_of_regular_files_transferred
            record.bytes_transferred = stats.total_transferred_file_size
            record.errors = [line for line in result.stderr.splitlines() if line.strip()]
            if result.cancelled:
                record.result = "cancelled"
            elif result.returncode == 0:
                record.result = "success"
            else:
                record.result = "failed"
            op_logger.info("rsync exit code: %s", result.returncode)
            for err in record.errors:
                op_logger.error(err)
            op_logger.info("Result: %s", record.result)
            return record
        finally:
            op_logger.removeHandler(op_handler)
            op_handler.close()
            safety.release_operation_lock()
            self.history.save(record)
