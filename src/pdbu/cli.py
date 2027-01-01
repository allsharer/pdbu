"""PDBU command-line interface.

Every subcommand here is a thin wrapper around :mod:`pdbu.service`
(:class:`~pdbu.service.PdbuService`) — the exact same layer the GTK GUI
uses — so CLI and GUI behaviour never diverge.
"""

from __future__ import annotations

import contextlib
import getpass
import json
import re
import shlex
import subprocess
import sys
import time

import click

from pdbu import (
    config as config_mod,
    doctor as doctor_mod,
    history as history_mod,
    machines as machines_mod,
    notifications,
    paths,
    restore as restore_mod,
    rsync_engine,
    safety,
    scheduler,
    secrets_store,
    service as service_mod,
    system_data,
)
from pdbu import __version__

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFIRMATION_REQUIRED = 3
EXIT_SAFETY = 4
EXIT_NOT_FOUND = 5


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _format_bytes(n: int | None) -> str:
    if n is None:
        return "unknown"
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TiB"


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _format_timestamp(ts: float | None) -> str:
    if ts is None:
        return "never"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _format_ago(ts: float | None) -> str:
    if ts is None:
        return "never"
    delta = time.time() - ts
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)} minute(s) ago"
    if delta < 86400:
        return f"{delta / 3600:.1f} hour(s) ago"
    return f"{delta / 86400:.1f} day(s) ago"


def echo_err(message: str) -> None:
    click.secho(message, fg="red", err=True)


def echo_warn(message: str) -> None:
    click.secho(message, fg="yellow", err=True)


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------

class CliContext:
    def __init__(self):
        self.verbose = False
        self.quiet = False
        self.assume_yes = False
        self._cfg = None

    @property
    def cfg(self) -> config_mod.Config:
        if self._cfg is None:
            try:
                self._cfg = config_mod.load()
            except config_mod.ConfigError as exc:
                raise click.ClickException(str(exc)) from exc
        return self._cfg

    def service(self) -> service_mod.PdbuService:
        try:
            return service_mod.PdbuService(self.cfg)
        except service_mod.ServiceError as exc:
            raise click.ClickException(str(exc)) from exc


pass_ctx = click.make_pass_decorator(CliContext)


@click.group()
@click.version_option(__version__, prog_name="pdbu")
@click.option("-v", "--verbose", is_flag=True, help="Show detailed output.")
@click.option("-q", "--quiet", is_flag=True, help="Only show errors.")
@click.option("-y", "--yes", "assume_yes", is_flag=True, help="Assume yes to confirmation prompts.")
@click.pass_context
def cli(ctx: click.Context, verbose: bool, quiet: bool, assume_yes: bool):
    """PDBU — Personal Directory Backup Utility.

    Backs up and restores a /home directory using rsync, to LUKS-encrypted
    external drives or an SSH remote.
    """
    from pdbu import logging_setup

    paths.ensure_dirs()
    logging_setup.setup_app_logging(verbose=verbose, quiet=quiet)
    obj = CliContext()
    obj.verbose = verbose
    obj.quiet = quiet
    obj.assume_yes = assume_yes
    ctx.obj = obj


# ---------------------------------------------------------------------------
# Drive readiness helper (shared by backup/restore/verify)
# ---------------------------------------------------------------------------

def _interactive(clictx: CliContext) -> bool:
    return sys.stdin.isatty() and not clictx.quiet and not clictx.assume_yes


@contextlib.contextmanager
def _put_drives_back(svc: service_mod.PdbuService, *, always_lock: bool = False):
    """Afterwards, unmount and lock drives that were closed before.

    A real backup (``always_lock``) closes every drive it used, as
    lock_after_backup promises.
    """
    before = {key: s.mounted for key, s in svc.drive_statuses().items()}
    used: set[str] = set()
    try:
        yield used
    finally:
        for key in used:
            if getattr(svc.cfg, key).lock_after_backup and (always_lock or not before[key]):
                try:
                    svc.unmount_drive(key)
                except service_mod.ServiceError as exc:
                    echo_warn(str(exc))


def _ensure_drive_ready(
    clictx: CliContext, svc: service_mod.PdbuService, drive_key: str, machine: str = "", *, for_reading: bool = False
):
    drive_cfg = getattr(svc.cfg, drive_key)
    status = svc.drive_statuses()[drive_key]
    if not status.connected:
        raise click.ClickException(
            f"{drive_cfg.name} is not connected. Plug it in and try again, or run "
            f"'pdbu drives' to check status."
        )
    if status.locked:
        secret_key = f"luks:{drive_key}"
        passphrase = secrets_store.lookup(secret_key)
        if not passphrase:
            if clictx.quiet or (not sys.stdin.isatty() and not clictx.assume_yes):
                raise click.ClickException(
                    f"{drive_cfg.name} is locked and no saved passphrase is available. "
                    "Run interactively to unlock it."
                )
            passphrase = getpass.getpass(f"Passphrase to unlock {drive_cfg.name}: ")
        try:
            svc.unlock_drive(drive_key, passphrase)
        except service_mod.ServiceError as exc:
            raise click.ClickException(str(exc)) from exc
        if not secrets_store.lookup(secret_key) and secrets_store.available() and sys.stdin.isatty():
            if click.confirm(
                "Save this passphrase in the desktop keyring for next time?", default=False
            ):
                try:
                    secrets_store.store(secret_key, passphrase, label=f"PDBU {drive_cfg.name} passphrase")
                except secrets_store.SecretStoreUnavailable as exc:
                    echo_warn(str(exc))
    status = svc.drive_statuses()[drive_key]
    if not status.mounted:
        try:
            svc.mount_drive(drive_key)
        except service_mod.ServiceError as exc:
            raise click.ClickException(str(exc)) from exc
    try:
        return svc.prepare_local_destination(drive_key, machine, for_reading=for_reading)
    except service_mod.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc


def _chosen_destination(drive_a: bool, drive_b: bool, use_ssh: bool) -> str | None:
    chosen = [key for key, given in (("drive_a", drive_a), ("drive_b", drive_b), ("ssh", use_ssh)) if given]
    if len(chosen) > 1:
        raise click.UsageError("Only one of --drive-a, --drive-b, --ssh may be given.")
    return chosen[0] if chosen else None


def _open_destination(
    clictx: CliContext, svc, chosen: str | None, machine: str, used: set[str], *, for_reading: bool = False
):
    """Prepare the destination for one machine; None picks a connected drive."""
    try:
        if chosen == "ssh":
            if not svc.machine(machine).is_local:
                raise service_mod.ServiceError(f"{machine} can only be backed up to a drive, not to the SSH destination")
            return svc.prepare_ssh_destination()
        key = chosen or svc.choose_drive(machine)
    except service_mod.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    if chosen is None and not clictx.quiet:
        click.echo(f"Using {getattr(svc.cfg, key).name}")
    used.add(key)
    return _ensure_drive_ready(clictx, svc, key, machine, for_reading=for_reading)


def _choose_drive(clictx: CliContext, svc) -> str | None:
    """One drive for the whole run: the suggested one, unless the user prefers the other.

    None means that no drive is connected.
    """
    suggested = svc.suggested_drive()
    names = {key: getattr(svc.cfg, key).name for key in ("drive_a", "drive_b")}
    connected = [key for key, s in svc.drive_statuses().items() if s.connected]
    if not connected:
        return None
    if connected == [suggested] or not _interactive(clictx):
        key = suggested if suggested in connected else connected[0]
        if not clictx.quiet:
            note = "" if key == suggested else f" ({names[suggested]} is suggested, but it is not connected)"
            click.echo(f"Using {names[key]}{note}")
        return key

    letters = {"drive_a": "A", "drive_b": "B"}
    click.echo("Which drive should be used?")
    for key, letter in letters.items():
        state = "connected" if key in connected else "not connected"
        click.echo(f"  {letter}. {names[key]} ({state}){'  [suggested]' if key == suggested else ''}")
    while True:
        answer = click.prompt("A or B", default=letters[suggested]).strip().upper()
        key = next((k for k, letter in letters.items() if letter == answer), None)
        if key is None:
            echo_warn("Please answer A or B.")
        elif not svc.drive_statuses()[key].connected:
            echo_warn(f"{names[key]} is not connected. Plug it in and answer again, or choose the other drive.")
        else:
            return key


def _choose_machines(clictx: CliContext, svc, named: tuple[str, ...], every: bool) -> list[str]:
    """Machines for this run: as named, or asked for, or the usual ones."""
    if named and every:
        raise click.UsageError("Give either --machine or --all-machines, not both.")
    try:
        known = list(machines_mod.all_machines(svc.cfg))
        if every:
            return known
        if named:
            return [svc.machine(name).name for name in dict.fromkeys(named)]
        usual = svc.default_machines()
    except service_mod.ServiceError as exc:
        raise click.UsageError(str(exc)) from exc
    if len(known) == 1 or not svc.cfg.backup.ask_machines or not _interactive(clictx):
        return usual

    click.echo("Which machines should be backed up?")
    for number, name in enumerate(known, 1):
        here = " (this machine)" if svc.machine(name).is_local else ""
        click.echo(f"  {number}. {name}{here}{'  [usual]' if name in usual else ''}")
    while True:
        answer = click.prompt("Numbers or names, or 'all'", default=" ".join(usual))
        picked, bad = [], []
        for word in answer.replace(",", " ").split():
            if word.lower() == "all":
                picked += known
            elif word in known:
                picked.append(word)
            elif word.isdigit() and 1 <= int(word) <= len(known):
                picked.append(known[int(word) - 1])
            else:
                bad.append(word)
        if picked and not bad:
            return list(dict.fromkeys(picked))
        echo_warn(f"Not a machine in the list: {' '.join(bad) or 'nothing chosen'}")


def _print_progress(event: rsync_engine.ProgressEvent) -> None:
    if event.current_file:
        click.echo(f"  {event.current_file}")
    elif event.percent is not None:
        click.echo(
            f"  {event.percent:3d}%  {_format_bytes(event.bytes_transferred)}  "
            f"{event.speed or ''}  ETA {event.eta or '?'}",
            nl=False,
        )
        click.echo("\r", nl=False)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
@pass_ctx
def status(clictx: CliContext, as_json: bool):
    """Show a dashboard-style summary of backup status."""
    svc = clictx.service()
    dash = svc.dashboard_status()
    machine_schedules = svc.machine_schedules()

    if as_json:
        data = {
            "last_backup": dash.last_backup.to_json_dict() if dash.last_backup else None,
            "next_due_at": dash.schedule.next_due_at,
            "overdue": dash.schedule.overdue,
            "due_now": dash.schedule.due_now,
            "recommended_drive": dash.recommended_drive,
            "ssh_configured": dash.ssh_configured,
            "drives": {
                key: {
                    "label": s.label,
                    "connected": s.connected,
                    "locked": s.locked,
                    "mounted": s.mounted,
                    "identity_verified": s.identity_verified,
                }
                for key, s in dash.drive_statuses.items()
            },
            "destination_schedules": {
                key: {
                    "last_successful_backup": s.last_successful_backup,
                    "next_due_at": s.next_due_at,
                    "overdue": s.overdue,
                }
                for key, s in dash.destination_schedules.items()
            },
            "machines": {
                name: {
                    key: {"last_successful_backup": s.last_successful_backup, "overdue": s.overdue}
                    for (n, key), s in machine_schedules.items() if n == name
                }
                for name in svc.default_machines()
            },
        }
        click.echo(json.dumps(data, indent=2))
        svc.close()
        return

    click.echo("PDBU Status")
    click.echo("-----------")
    if dash.last_backup:
        click.echo(f"Last successful backup: {_format_timestamp(dash.last_backup.end_time)} ({_format_ago(dash.last_backup.end_time)})")
        click.echo(f"  Drive used: {dash.last_backup.mode}")
    else:
        click.echo("Last successful backup: never")
    click.echo(f"Next backup due: {_format_timestamp(dash.schedule.next_due_at)}")
    click.echo(f"Backup due now: {'yes' if dash.schedule.due_now else 'no'}")
    click.echo(f"Recommended next drive: {dash.recommended_drive}")
    click.echo()
    for key, s in dash.drive_statuses.items():
        state = "not connected"
        if s.connected:
            state = "locked" if s.locked else ("mounted" if s.mounted else "unlocked, not mounted")
        click.echo(f"{s.label} ({key}): {state}")
    click.echo(f"SSH backup configured: {'yes' if dash.ssh_configured else 'no'}")
    if dash.destination_schedules:
        click.echo()
        click.echo("Per-destination backup status:")
        for key, s in dash.destination_schedules.items():
            drive_cfg = getattr(svc.cfg, key, None)
            label = drive_cfg.name if drive_cfg is not None else "SSH backup"
            state = "OVERDUE" if s.overdue else "on schedule"
            click.echo(f"  {label}: last success {_format_ago(s.last_successful_backup)} ({state})")
    if svc.cfg.machines and machine_schedules:
        click.echo()
        click.echo("Per-machine backup status:")
        for (name, key), s in machine_schedules.items():
            state = "OVERDUE" if s.overdue else "on schedule"
            click.echo(
                f"  {name} on {doctor_mod.destination_label(svc.cfg, key)}: "
                f"last success {_format_ago(s.last_successful_backup)} ({state})"
            )
    if dash.recent_operations:
        click.echo()
        click.echo("Recent operations:")
        for op in dash.recent_operations[:5]:
            click.echo(f"  {_format_timestamp(op.start_time)}  {op.operation_type:8s} {op.mode:8s} "
                f"{op.machine or svc.local_name:8s} {op.result}")
    svc.close()


# ---------------------------------------------------------------------------
# backup
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--machine", "-m", "machine_names", multiple=True, help="Back up this machine (repeatable). See 'pdbu machines'.")
@click.option("--all-machines", is_flag=True, help="Back up every machine that is set up.")
@click.option("--drive-a", is_flag=True, help="Back up to Backup Drive A.")
@click.option("--drive-b", is_flag=True, help="Back up to Backup Drive B.")
@click.option("--ssh", "use_ssh", is_flag=True, help="Back up to the configured SSH destination.")
@click.option("--dry-run", is_flag=True, help="Show what would happen to the home folders without changing anything.")
@click.option("--allow-large-delete", is_flag=True, help="Permit deleting more than backup.max_delete_percent of a backup.")
@pass_ctx
def backup(
    clictx: CliContext, machine_names: tuple[str, ...], all_machines: bool, drive_a: bool, drive_b: bool,
    use_ssh: bool, dry_run: bool, allow_large_delete: bool,
):
    """Back up the chosen machines: home folders, databases and system settings.

    Without --machine you are asked which ones; when nobody can be asked, the
    usual ones are taken ('pdbu machines select' sets them). They all go to one
    drive. Without --drive-a or --drive-b, the one not used for the last
    successful backup is suggested, but you may use either. Trouble with one
    machine doesn't stop the others.
    """
    chosen = _chosen_destination(drive_a, drive_b, use_ssh)
    svc = clictx.service()
    force = clictx.assume_yes
    stale = svc.check_stale_lock()
    if stale is not None and not force:
        echo_warn(
            f"A previous operation ({stale.kind}, started {_format_timestamp(stale.started_at)}) "
            "did not finish cleanly."
        )
        if not click.confirm("Continue anyway?", default=False):
            sys.exit(EXIT_CONFIRMATION_REQUIRED)
        force = True

    names = _choose_machines(clictx, svc, machine_names, all_machines)
    # Settled once: the suggestion changes as soon as the first machine succeeds.
    chosen = chosen or _choose_drive(clictx, svc)
    outcomes: dict[str, str] = {}
    codes: list[int] = []
    with _put_drives_back(svc, always_lock=not dry_run) as used:
        for name in names:
            if not clictx.quiet and len(names) > 1:
                click.secho(f"\n== {name} ==", bold=True)
            outcomes[name], code = _backup_one(clictx, svc, name, chosen, used, dry_run, force, allow_large_delete)
            codes.append(code)
            if outcomes[name] == "cancelled":
                break

    skipped = [name for name in names if name not in outcomes]
    if len(names) > 1 and not clictx.quiet:
        click.echo("\nSummary:")
        for name in names:
            click.echo(f"  {name}: {outcomes.get(name, 'not started')}")
    failed = {n: o for n, o in outcomes.items() if o != "success"}
    if failed and not dry_run and svc.cfg.notifications.fallback_enabled and svc.cfg.notifications.fallback_on_backup_failure:
        body = "; ".join(f"{name}: {outcome}" for name, outcome in failed.items())
        notifications.send_fallback("PDBU: Backup failed", f"{body}. See 'pdbu history'.", svc.cfg.notifications)
    svc.close()
    sys.exit(max(codes) if len(names) == 1 else (EXIT_ERROR if failed or skipped else EXIT_OK))


def _backup_one(clictx, svc, name, chosen, used, dry_run, force, allow_large_delete) -> tuple[str, int]:
    """Back up one machine, reporting any problem. Returns (outcome, exit code)."""

    def confirm_delete(n: int) -> bool:
        if clictx.assume_yes:
            return True
        if clictx.quiet or not sys.stdin.isatty():
            return False
        return click.confirm(
            f"This backup will delete {n} file(s) from {name}'s backup to mirror the source. Continue?",
            default=False,
        )

    try:
        dest = _open_destination(clictx, svc, chosen, name, used)
        if dry_run:
            result, report = svc.dry_run_backup(dest)
            _print_dry_run_report(report)
            return ("success", EXIT_OK) if result.returncode in (0, 24) else ("partial", EXIT_ERROR)
        record = svc.run_backup(
            dest,
            confirm_delete=confirm_delete,
            on_progress=None if clictx.quiet else _print_progress,
            on_message=None if clictx.quiet else (lambda text: click.echo(f"  {text}")),
            force=force,
            allow_large_delete=allow_large_delete,
        )
    except service_mod.ConfirmationRequired as exc:
        echo_err(str(exc))
        return "failed", EXIT_CONFIRMATION_REQUIRED
    except safety.SafetyError as exc:
        for issue in exc.issues:
            echo_err(f"  - {issue}")
        return "failed", EXIT_SAFETY
    except service_mod.ServiceError as exc:
        echo_err(str(exc))
        return "failed", EXIT_ERROR
    except click.ClickException as exc:
        echo_err(exc.format_message())
        return "failed", exc.exit_code
    except KeyboardInterrupt:
        echo_err("Cancelled.")
        return "cancelled", EXIT_ERROR

    if not clictx.quiet:
        click.echo()
        click.echo(f"Result: {record.result}")
        if set(record.components) != {"home"}:
            parts = {"home": "home folder", "system": "databases and system settings"}
            for part, outcome in record.components.items():
                click.echo(f"  {parts[part]}: {outcome}")
        if "home" in record.components:
            click.echo(f"Files transferred: {record.files_transferred}")
            click.echo(f"Data transferred: {_format_bytes(record.bytes_transferred)}")
            click.echo(f"Files deleted: {record.files_deleted}")
        click.echo(f"Duration: {_format_duration(record.duration_seconds)}")
        for warning in record.warnings[:5]:
            echo_warn(f"  note: {warning}")
        if len(record.warnings) > 5:
            echo_warn(f"  and {len(record.warnings) - 5} more note(s)")
    for error in record.errors[:5]:
        echo_err(f"  {error}")
    if record.errors:
        echo_err(f"{len(record.errors)} problem(s); see 'pdbu logs {record.operation_id}'")
    return record.result, EXIT_OK if record.result == "success" else EXIT_ERROR


def _print_dry_run_report(report: rsync_engine.DryRunReport) -> None:
    click.echo(f"Would add:    {len(report.added)} file(s)/dir(s)")
    click.echo(f"Would update: {len(report.updated)} file(s)")
    click.echo(f"Would delete: {len(report.deleted)} file(s)")
    if report.stats and report.stats.total_transferred_file_size is not None:
        click.echo(f"Estimated data to transfer: {_format_bytes(report.stats.total_transferred_file_size)}")
    if report.warnings:
        click.echo(f"Warnings: {len(report.warnings)}")
        for w in report.warnings[:10]:
            echo_warn(f"  {w}")


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------

@cli.command()
@click.option(
    "--source",
    "source_choice",
    type=click.Choice(["drive-a", "drive-b", "ssh"]),
    required=True,
    help="Where to restore from.",
)
@click.option("--machine", help="Whose backup to restore from (default: this machine).")
@click.option("--path", "selected_paths", multiple=True, help="Restore only this relative path (repeatable).")
@click.option("--destination", "destination", help="Restore destination (default: original home directory).")
@click.option(
    "--conflict",
    type=click.Choice(["overwrite", "skip", "newer", "ask", "rename"]),
    default="ask",
    help="How to handle files that already exist at the destination.",
)
@click.option("--mirror-delete", is_flag=True, help="Also delete files at the destination absent from the backup.")
@click.option("--dry-run", is_flag=True, help="Preview the restore without changing anything.")
@pass_ctx
def restore(
    clictx: CliContext,
    source_choice: str,
    machine: str | None,
    selected_paths: tuple[str, ...],
    destination: str | None,
    conflict: str,
    mirror_delete: bool,
    dry_run: bool,
):
    """Restore files from a backup of a home folder.

    Databases and system settings are restored by hand: each snapshot folder
    has a RESTORE.txt, and 'pdbu verify' shows where the newest one is.
    """
    svc = clictx.service()
    with _put_drives_back(svc) as used:
        _restore(clictx, svc, used, source_choice, machine, selected_paths, destination, conflict, mirror_delete, dry_run)


def _restore(clictx, svc, used, source_choice, machine, selected_paths, destination, conflict, mirror_delete, dry_run):
    cfg = svc.cfg
    try:
        target = svc.machine(machine or "")
    except service_mod.ServiceError as exc:
        raise click.UsageError(str(exc)) from exc
    if not target.is_local:
        if source_choice == "ssh":
            raise click.UsageError("The SSH destination only holds this machine's backup.")
        if not destination:
            raise click.UsageError(
                f"{target.name} is another machine. Give --destination, a folder on this one to restore into; "
                "then copy what you need across."
            )

    final_destination = destination or machines_mod.home_directory(cfg, target)
    if safety.is_dangerous_path(safety.resolve_path(final_destination)):
        echo_err(f"  - Refusing to restore onto a protected system path: {final_destination}")
        sys.exit(EXIT_SAFETY)

    drive_key = {"drive-a": "drive_a", "drive-b": "drive_b"}.get(source_choice)
    ssh_opts = None
    if drive_key:
        used.add(drive_key)
        dest_spec = _ensure_drive_ready(clictx, svc, drive_key, target.name, for_reading=True)
        backup_root = dest_spec.local_path
    else:
        if not cfg.ssh.enabled:
            raise click.ClickException("SSH is not configured.")
        ssh_opts = service_mod.ssh_options_from_config(cfg)
        backup_root = cfg.ssh.destination

    conflict_mode = {
        "overwrite": restore_mod.ConflictMode.OVERWRITE,
        "skip": restore_mod.ConflictMode.SKIP_EXISTING,
        "newer": restore_mod.ConflictMode.NEWER_ONLY,
        "ask": restore_mod.ConflictMode.ASK,
        "rename": restore_mod.ConflictMode.RENAME_EXISTING,
    }[conflict]

    request = restore_mod.RestoreRequest(
        backup_root=backup_root,
        destination=final_destination,
        selected_paths=list(selected_paths),
        conflict_mode=(
            restore_mod.ConflictMode.OVERWRITE if conflict_mode == restore_mod.ConflictMode.ASK else conflict_mode
        ),
        mirror_delete=mirror_delete,
        ssh=ssh_opts,
    )

    try:
        report_check = restore_mod.validate_restore_request(request)
        report_check.raise_if_errors()
    except safety.SafetyError as exc:
        for issue in exc.issues:
            echo_err(f"  - {issue}")
        sys.exit(EXIT_SAFETY)

    try:
        preview_result, preview_report = svc.dry_run_restore(request)
    except restore_mod.RestoreError as exc:
        raise click.ClickException(str(exc)) from exc
    if preview_result.returncode not in (0, 23, 24):
        raise click.ClickException(f"The backup could not be read: {preview_result.stderr.strip()}")

    if dry_run:
        _print_dry_run_report(preview_report)
        sys.exit(EXIT_OK)

    if conflict_mode == restore_mod.ConflictMode.ASK and preview_report.updated:
        conflicts = preview_report.updated
        click.echo(f"{len(conflicts)} file(s) already exist at the destination and differ.")
        if len(conflicts) <= 20 and sys.stdin.isatty() and not clictx.assume_yes:
            keep = []
            for path in conflicts:
                if click.confirm(f"Overwrite {path}?", default=False):
                    keep.append(path)
            skipped = [p for p in conflicts if p not in keep]
            if skipped:
                # Anchored and escaped, so only this very file is left alone.
                request.exclusions = list(request.exclusions) + [
                    "/" + re.sub(r"([\\*?\[])", r"\\\1", p) for p in skipped
                ]
        elif clictx.assume_yes:
            pass  # overwrite everything
        else:
            if not click.confirm("Overwrite all conflicting files?", default=False):
                request.conflict_mode = restore_mod.ConflictMode.SKIP_EXISTING

    click.echo(f"About to restore {len(preview_report.added) + len(preview_report.updated)} file(s) "
               f"to {final_destination}.")
    if not clictx.assume_yes:
        if not click.confirm("Proceed with restore?", default=False):
            sys.exit(EXIT_CONFIRMATION_REQUIRED)

    on_progress = None if clictx.quiet else _print_progress
    try:
        record = svc.run_restore(request, on_progress=on_progress)
    except (restore_mod.RestoreError, safety.SafetyError) as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Result: {record.result}")
    for error in record.errors[:5]:
        echo_err(f"  {error}")
    if record.errors:
        echo_err(f"{len(record.errors)} problem(s); see 'pdbu logs {record.operation_id}'")
    svc.close()
    sys.exit(EXIT_OK if record.result == "success" else EXIT_ERROR)


# ---------------------------------------------------------------------------
# drives
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--json", "as_json", is_flag=True)
@pass_ctx
def drives(clictx: CliContext, as_json: bool):
    """Show connected/configured backup drive status."""
    svc = clictx.service()
    cfg = svc.cfg
    statuses = svc.drive_statuses()
    last = svc.history.last_successful_backup()
    recommended = svc.suggested_drive()

    if as_json:
        data = {}
        for key, s in statuses.items():
            drive_cfg = cfg.drive_a if key == "drive_a" else cfg.drive_b
            backup_path = (
                service_mod.local_backup_dir(s.mountpoint, drive_cfg)
                if s.mounted and s.mountpoint and drive_cfg.backup_subdir
                else None
            )
            data[key] = {
                "label": s.label,
                "configured": s.configured,
                "connected": s.connected,
                "locked": s.locked,
                "mounted": s.mounted,
                "mountpoint": s.mountpoint,
                "backup_path": backup_path,
                "identity_verified": s.identity_verified,
            }
        data["recommended_next"] = recommended
        data["last_used"] = last.mode if last else None
        click.echo(json.dumps(data, indent=2))
        svc.close()
        return

    for key, s in statuses.items():
        marker = " (recommended next)" if key == recommended else ""
        marker += " (used last time)" if last and last.mode == key else ""
        click.echo(f"{s.label} [{key}]{marker}")
        if not s.configured:
            click.echo("  Not configured (no UUID set). Run 'pdbu config --edit'.")
            continue
        click.echo(f"  Connected: {s.connected}")
        if s.connected:
            click.echo(f"  Encrypted (LUKS): {s.is_luks}")
            click.echo(f"  Locked: {s.locked}")
            click.echo(f"  Mounted: {s.mounted}" + (f" at {s.mountpoint}" if s.mounted else ""))
            drive_cfg = cfg.drive_a if key == "drive_a" else cfg.drive_b
            if s.mounted and s.mountpoint and drive_cfg.backup_subdir:
                backup_path = service_mod.local_backup_dir(s.mountpoint, drive_cfg)
                click.echo(f"  Backup path: {backup_path}")
            click.echo(f"  Identity verified: {s.identity_verified}")
    svc.close()


# ---------------------------------------------------------------------------
# history
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--json", "as_json", is_flag=True)
@click.option("--limit", default=20, show_default=True)
@click.option("--type", "op_type", type=click.Choice(["backup", "restore", "verify"]), default=None)
@pass_ctx
def history(clictx: CliContext, as_json: bool, limit: int, op_type: str | None):
    """Show backup/restore history."""
    svc = clictx.service()
    records = svc.history.list(operation_type=op_type, limit=limit)

    if as_json:
        click.echo(json.dumps([r.to_json_dict() for r in records], indent=2))
        svc.close()
        return

    if not records:
        click.echo("No history yet.")
        svc.close()
        return

    for r in records:
        click.echo(
            f"{_format_timestamp(r.start_time)}  {r.operation_type:8s} {r.mode:8s} {r.machine or svc.local_name:8s} "
            f"{r.result:10s} {_format_duration(r.duration_seconds):>10s}  "
            f"{r.files_transferred or 0} files, {_format_bytes(r.bytes_transferred)}"
        )
    svc.close()


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------

@cli.command()
@click.argument("operation_id", required=False)
@click.option("--tail", default=100, show_default=True, help="Number of lines to show.")
@pass_ctx
def logs(clictx: CliContext, operation_id: str | None, tail: int):
    """Show the log file for an operation, or list recent operations' logs."""
    from pdbu import logging_setup

    svc = clictx.service()
    if operation_id is None:
        records = svc.history.list(limit=20)
        for r in records:
            click.echo(f"{r.operation_id}  {r.operation_type}  {r.result}  {logging_setup.operation_log_path(r.operation_id)}")
        svc.close()
        return

    log_path = logging_setup.operation_log_path(operation_id)
    if not log_path.exists():
        raise click.ClickException(f"No log file found for operation {operation_id}")
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-tail:]:
        click.echo(line)
    svc.close()


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--machine", "-m", default="", help="Which machine's backup to check (default: this one).")
@click.option("--drive-a", is_flag=True)
@click.option("--drive-b", is_flag=True)
@click.option("--ssh", "use_ssh", is_flag=True)
@click.option("--json", "as_json", is_flag=True)
@pass_ctx
def verify(clictx: CliContext, machine: str, drive_a: bool, drive_b: bool, use_ssh: bool, as_json: bool):
    """Compare a machine with its backup, without modifying either.

    Also re-reads the newest databases and system settings and checks them
    against their checksums. Exits with 1 if any of those is damaged.
    """
    chosen = _chosen_destination(drive_a, drive_b, use_ssh)
    svc = clictx.service()
    if as_json:
        clictx.quiet = True  # nothing but JSON on stdout
    try:
        target = svc.machine(machine)
    except service_mod.ServiceError as exc:
        raise click.UsageError(str(exc)) from exc
    report, snapshot, problems, compare_error = None, None, [], ""
    with _put_drives_back(svc) as used:
        dest = _open_destination(clictx, svc, chosen, target.name, used, for_reading=True)
        if target.cfg.include_system:
            snapshot, problems = svc.verify_system(dest)
        if target.cfg.include_home:
            try:
                result, report = svc.verify(dest)
                if result.returncode == 23:
                    compare_error = "some files could not be read: " + (report.warnings or ["see rsync"])[0]
            except (service_mod.ServiceError, safety.SafetyError) as exc:
                compare_error = str(exc)
    svc.close()
    ok = not problems and not compare_error

    if as_json:
        data = {"system_snapshot": str(snapshot) if snapshot else None, "system_problems": problems}
        if compare_error:
            data["error"] = compare_error
        if report is not None:
            data.update({
                "added": report.added,
                "updated": report.updated,
                "deleted": report.deleted,
                "total_changes": report.total_changes,
                "identical": report.total_changes == 0 and not compare_error,
            })
        click.echo(json.dumps(data, indent=2))
        sys.exit(EXIT_OK if ok else EXIT_ERROR)

    if report is not None and report.total_changes == 0 and not compare_error:
        click.echo("Source and destination are identical.")
    elif report is not None:
        _print_dry_run_report(report)
    if compare_error:
        echo_err(compare_error)
    if target.cfg.include_system:
        if snapshot and not problems:
            click.echo(f"Databases and system settings: all files intact in {snapshot}")
        for problem in problems:
            echo_err(f"Databases and system settings: {problem}")
    sys.exit(EXIT_OK if ok else EXIT_ERROR)


# ---------------------------------------------------------------------------
# machines
# ---------------------------------------------------------------------------

@cli.group("machines", invoke_without_command=True)
@click.pass_context
def machines_group(ctx: click.Context):
    """Set up the machines to back up, and which ones usually are."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(machines_list)


@machines_group.command("list")
@pass_ctx
def machines_list(clictx: CliContext):
    """List the machines. A * marks the ones backed up by default."""
    svc = clictx.service()
    cfg = svc.cfg
    try:
        usual = svc.default_machines()
    except service_mod.ServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    for name, target in machines_mod.all_machines(cfg).items():
        where = "this machine" if target.is_local else f"{target.cfg.username}@{', '.join(target.cfg.hosts)}"
        parts = []
        if target.cfg.include_home:
            parts.append(machines_mod.home_directory(cfg, target))
        if target.cfg.include_system:
            parts.append("databases and system settings")
        click.echo(f"{'*' if name in usual else ' '} {name}  ({where})")
        click.echo(f"      saves: {' + '.join(parts)}")
    svc.close()


def _save_config(cfg: config_mod.Config) -> None:
    try:
        config_mod.validate(cfg)
        machines_mod.default_selection(cfg)
    except (config_mod.ConfigError, machines_mod.MachineError) as exc:
        raise click.ClickException(f"Nothing was changed: {exc}") from exc
    config_mod.save(cfg)


@machines_group.command("add")
@click.argument("name")
@click.option("--host", "hosts", multiple=True, help="Address (repeatable, tried in order). Leave out for this machine.")
@click.option("--user", help="User to log in as (default: your own name).")
@click.option("--port", default=22, show_default=True)
@click.option("--home", help="Home folder there (default: asked of that machine).")
@click.option("--exclude", multiple=True, help="Extra rsync exclusion for this machine (repeatable).")
@click.option("--no-home", is_flag=True, help="Don't save the home folder.")
@click.option("--no-system", is_flag=True, help="Don't save databases and system settings.")
@pass_ctx
def machines_add(clictx: CliContext, name, hosts, user, port, home, exclude, no_home, no_system):
    """Add machine NAME, or replace its settings, and back it up by default."""
    cfg = clictx.cfg
    usual = cfg.backup.machines or [machines_mod.local_machine(cfg).name]
    entry = config_mod.MachineConfig(
        hosts=list(hosts), username=(user or getpass.getuser()) if hosts else "", port=port,
        home_directory=home or "", include_home=not no_home, include_system=not no_system,
        exclude=list(exclude),
    )
    if not hosts and name != machines_mod.local_hostname():
        raise click.UsageError(
            f"{name} needs --host. (This machine is called {machines_mod.local_hostname()}; use that name for it.)"
        )
    if hosts and not home and not no_home:
        entry.home_directory = "/nonexistent"  # placeholder so that the rest can be checked first
        cfg.machines[name] = entry
        try:
            config_mod.validate(cfg)
        except config_mod.ConfigError as exc:
            raise click.ClickException(str(exc)) from exc
        probe = machines_mod.Machine(name, config_mod.MachineConfig(**{**entry.__dict__, "include_home": False}), False)
        try:
            ssh = machines_mod.connect(cfg, probe)
        except machines_mod.MachineError as exc:
            raise click.ClickException(f"{exc}. Nothing was changed; give --home to add it anyway.") from exc
        command = [*rsync_engine.build_ssh_command_tokens(ssh), machines_mod.ssh_target(ssh), 'printf %s "$HOME"']
        entry.home_directory = subprocess.run(command, capture_output=True, text=True, timeout=30).stdout.strip()
    cfg.machines[name] = entry
    cfg.backup.machines = list(dict.fromkeys([*usual, name]))
    _save_config(cfg)
    click.echo(f"{name} is set up and will be backed up by default.")
    if entry.include_system:
        click.echo(f"Next, once: pdbu machines install-collector {name}   (needed for databases and system settings)")


@machines_group.command("remove")
@click.argument("name")
@pass_ctx
def machines_remove(clictx: CliContext, name: str):
    """Forget machine NAME. Its existing backups stay on the drives."""
    cfg = clictx.cfg
    if name not in cfg.machines:
        raise click.UsageError(f"No settings for a machine called {name}.")
    del cfg.machines[name]
    cfg.backup.machines = [n for n in cfg.backup.machines if n != name]
    _save_config(cfg)
    click.echo(f"{name} removed. Its backups were not touched.")


@machines_group.command("select")
@click.argument("names", nargs=-1, required=True)
@click.option("--ask/--no-ask", default=None, help="Whether to ask at every backup started by hand.")
@pass_ctx
def machines_select(clictx: CliContext, names: tuple[str, ...], ask: bool | None):
    """Set which machines are backed up by default."""
    cfg = clictx.cfg
    cfg.backup.machines = list(dict.fromkeys(names))
    if ask is not None:
        cfg.backup.ask_machines = ask
    _save_config(cfg)
    click.echo(f"Backed up by default: {', '.join(cfg.backup.machines)}")


@machines_group.command("test")
@click.argument("names", nargs=-1)
@pass_ctx
def machines_test(clictx: CliContext, names: tuple[str, ...]):
    """Check that machines can be reached, and list what would be saved."""
    svc = clictx.service()
    ok = True
    for name in names or tuple(machines_mod.all_machines(svc.cfg)):
        click.secho(name, bold=True)
        try:
            target = svc.machine(name)
            ssh = machines_mod.connect(svc.cfg, target)
            click.echo(f"  reached {'directly' if ssh is None else 'at ' + ssh.host}")
            if target.cfg.include_system:
                listing = system_data.list_items(ssh, name)
                for item in listing["items"]:
                    size = f"  ({_format_bytes(item['estimate'])})" if item["estimate"] else ""
                    click.echo(f"  {item['id']}{size}")
                for text in listing["notes"]:
                    echo_warn(f"  note: {text}")
        except (service_mod.ServiceError, machines_mod.MachineError, system_data.SystemDataError) as exc:
            echo_err(f"  {exc}")
            ok = False
    svc.close()
    sys.exit(EXIT_OK if ok else EXIT_ERROR)


@machines_group.command("install-collector")
@click.argument("name")
@pass_ctx
def machines_install_collector(clictx: CliContext, name: str):
    """Install the read-only helper that lets PDBU save system data on NAME.

    Asks for the sudo password of that machine once. It installs
    /usr/local/sbin/pdbu-collect and one sudo rule for that program only.
    """
    from pdbu.data import pdbu_collect

    svc = clictx.service()
    try:
        target = svc.machine(name)
        ssh = machines_mod.connect(svc.cfg, target)
    except (service_mod.ServiceError, machines_mod.MachineError) as exc:
        raise click.ClickException(str(exc)) from exc
    svc.close()
    user = getpass.getuser() if ssh is None else target.cfg.username
    click.echo(
        f"This lets the user {user} on {name} read all system files there through one program,\n"
        f"{pdbu_collect.INSTALL_PATH}, without a password. It can't change anything."
    )
    if not clictx.assume_yes and not click.confirm("Install it?", default=True):
        sys.exit(EXIT_CONFIRMATION_REQUIRED)
    if ssh is None:
        code = subprocess.run(
            ["sudo", "/usr/bin/python3", "-I", pdbu_collect.__file__, "install", "--user", user]
        ).returncode
    else:
        tokens = rsync_engine.build_ssh_command_tokens(ssh)
        where = machines_mod.ssh_target(ssh)
        with open(pdbu_collect.__file__, "rb") as handle:
            sent = subprocess.run(
                [*tokens, where, 'd=$(mktemp -d) && cat > "$d/pdbu_collect.py" && printf %s "$d"'],
                stdin=handle, stdout=subprocess.PIPE, text=True,
            )
        folder = sent.stdout.strip()
        if sent.returncode != 0 or not folder.startswith("/"):
            raise click.ClickException(f"Could not copy the helper to {name}.")
        quoted = shlex.quote(folder)
        code = subprocess.run([
            *tokens, "-t", where,
            f"sudo /usr/bin/python3 -I {quoted}/pdbu_collect.py install --user {shlex.quote(user)}; "
            f"code=$?; rm -r {quoted}; exit $code",
        ]).returncode
    if code != 0:
        raise click.ClickException("The helper was not installed.")
    click.echo(f"Done. Check it with: pdbu machines test {name}")


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

@cli.command("config")
@click.option("--edit", "do_edit", is_flag=True, help="Open the config file in $EDITOR.")
@click.option("--show", "do_show", is_flag=True, help="Print the current configuration.")
@click.option("--json", "as_json", is_flag=True)
@pass_ctx
def config_cmd(clictx: CliContext, do_edit: bool, do_show: bool, as_json: bool):
    """Show or edit PDBU configuration."""
    config_path = config_mod.ensure_default_config()

    if do_edit:
        click.edit(filename=str(config_path))
        try:
            config_mod.load(config_path)
        except config_mod.ConfigError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo("Configuration is valid.")
        return

    cfg = config_mod.load(config_path)
    if as_json:
        click.echo(json.dumps(config_mod.config_to_dict(cfg), indent=2))
        return
    click.echo(config_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# schedule
# ---------------------------------------------------------------------------

def _parse_interval(value: str) -> float:
    value = value.strip().lower()
    if value.endswith("d"):
        return float(value[:-1])
    if value.endswith("h"):
        return float(value[:-1]) / 24
    return float(value)


@cli.command()
@click.option("--interval", "interval_str", help="New reminder interval, e.g. 7d, 24h, or a number of days.")
@pass_ctx
def schedule(clictx: CliContext, interval_str: str | None):
    """Show or update the backup reminder schedule."""
    cfg = clictx.cfg
    if interval_str:
        try:
            days = _parse_interval(interval_str)
        except ValueError as exc:
            raise click.UsageError(f"Could not parse interval: {interval_str!r}") from exc
        cfg.reminders.interval_days = days
        config_mod.save(cfg)
        click.echo(f"Reminder interval set to {days} day(s).")
        return

    svc = clictx.service()
    last = svc.history.last_successful_backup()
    sched = svc.overall_schedule()
    click.echo(f"Interval: {cfg.reminders.interval_days} day(s)")
    click.echo(f"Last successful backup: {_format_timestamp(last.end_time if last else None)}")
    click.echo(f"Next due: {_format_timestamp(sched.next_due_at)}")
    click.echo(f"Due now: {sched.due_now}")
    svc.close()


# ---------------------------------------------------------------------------
# reminder-check (invoked periodically by the systemd user timer)
# ---------------------------------------------------------------------------

def _reminder_body(svc: service_mod.PdbuService, sched: scheduler.ScheduleStatus) -> str:
    if svc.history.last_successful_backup() is None:
        return "No backup has been completed yet."

    per_dest = svc.per_destination_schedules()
    overdue = [key for key, s in per_dest.items() if s.overdue]
    if overdue and len(overdue) < len(per_dest):
        # Only some destinations are behind -- name them, since a global
        # "last backup" timestamp would otherwise hide that drive_a is
        # fine while drive_b hasn't been touched in weeks.
        names = ", ".join(doctor_mod.destination_label(svc.cfg, key) for key in overdue)
        ages = ", ".join(
            f"{doctor_mod.destination_label(svc.cfg, key)}: {_format_ago(per_dest[key].last_successful_backup)}"
            for key in overdue
        )
        return f"{names} overdue for backup ({ages})."
    if sched.last_successful_backup is None:
        return "At least one machine has never been backed up. See 'pdbu status'."
    which = "one of your machines" if len(svc.default_machines()) > 1 else "this machine"
    return f"A backup is due. The last successful backup of {which} was {_format_ago(sched.last_successful_backup)}."


@cli.command("reminder-check")
@pass_ctx
def reminder_check(clictx: CliContext):
    """Check whether a backup is due and show a reminder if so.

    This is what packaging/systemd/pdbu-reminder.timer invokes. It is
    safe to run at any time: it only shows a notification, throttled to
    avoid repeats, and never runs a backup by itself.

    Two channels can carry the reminder: a desktop notify-send popup
    (only reaches someone logged into the desktop session right now),
    and an optional fallback webhook/ntfy channel (see 'pdbu
    notifications') for when nobody is at the machine. Either, both, or
    neither may be available/configured; whichever succeeds throttles
    the next repeat.
    """
    cfg = clictx.cfg
    if not cfg.reminders.notifications_enabled:
        return
    svc = clictx.service()
    state = scheduler.load_state()
    sched = svc.overall_schedule(state=state)

    if not scheduler.should_renotify(sched, state):
        svc.close()
        return

    body = _reminder_body(svc, sched)

    action = None
    notified = False
    if notifications.available():
        action = notifications.send_reminder_notification(body)
        notified = True
    elif not clictx.quiet:
        echo_warn("notify-send is not available; cannot show a desktop reminder notification.")

    if cfg.notifications.fallback_enabled and cfg.notifications.fallback_on_overdue:
        if notifications.send_fallback("PDBU: Backup reminder", body, cfg.notifications):
            notified = True

    if notified:
        scheduler.mark_notified()

    if action in ("backup", "open"):
        try:
            subprocess.Popen(["pdbu-gui"], start_new_session=True)
        except OSError as exc:
            echo_err(f"Could not launch pdbu-gui: {exc}")
    elif action == "later":
        scheduler.snooze(cfg.reminders)

    svc.close()


# ---------------------------------------------------------------------------
# notifications (fallback channel configuration)
# ---------------------------------------------------------------------------

@cli.group("notifications")
def notifications_group():
    """Configure the non-desktop fallback notification channel."""


@notifications_group.command("status")
@pass_ctx
def notifications_status(clictx: CliContext):
    """Show desktop and fallback notification channel status."""
    cfg = clictx.cfg
    click.echo(f"Desktop (notify-send): {'available' if notifications.available() else 'not available'}")
    if cfg.notifications.fallback_enabled:
        configured = notifications.fallback_configured()
        click.echo(f"Fallback channel: enabled, kind={cfg.notifications.fallback_kind}, "
                   f"url {'configured' if configured else 'MISSING'}")
    else:
        click.echo("Fallback channel: disabled")


@notifications_group.command("set-webhook")
@click.argument("url")
@click.option(
    "--kind", type=click.Choice(["webhook", "ntfy"]), default="webhook", show_default=True,
    help="'webhook' POSTs a JSON body; 'ntfy' POSTs plain text to an ntfy.sh-style topic URL.",
)
@pass_ctx
def notifications_set_webhook(clictx: CliContext, url: str, kind: str):
    """Store URL as the fallback notification destination and enable it."""
    try:
        secrets_store.store(
            notifications.FALLBACK_URL_SECRET_KEY, url, label="PDBU fallback notification URL"
        )
    except secrets_store.SecretStoreUnavailable as exc:
        raise click.ClickException(str(exc)) from exc

    cfg = clictx.cfg
    cfg.notifications.fallback_enabled = True
    cfg.notifications.fallback_kind = kind
    config_mod.save(cfg)
    click.echo(f"Fallback notifications enabled ({kind}). Run 'pdbu notifications test' to verify.")


@notifications_group.command("clear")
@pass_ctx
def notifications_clear(clictx: CliContext):
    """Disable the fallback channel and forget its stored URL."""
    secrets_store.clear(notifications.FALLBACK_URL_SECRET_KEY)
    cfg = clictx.cfg
    cfg.notifications.fallback_enabled = False
    config_mod.save(cfg)
    click.echo("Fallback notifications disabled and URL forgotten.")


@notifications_group.command("test")
@pass_ctx
def notifications_test(clictx: CliContext):
    """Send a test notification through every configured channel."""
    cfg = clictx.cfg
    sent_any = False
    if notifications.available():
        notifications.notify("PDBU test", "This is a test notification from 'pdbu notifications test'.")
        click.echo("Sent desktop notification.")
        sent_any = True
    else:
        echo_warn("Desktop notifications unavailable (notify-send not found).")

    if cfg.notifications.fallback_enabled:
        ok = notifications.send_fallback(
            "PDBU test", "This is a test notification from 'pdbu notifications test'.", cfg.notifications
        )
        if ok:
            click.echo("Sent fallback notification.")
            sent_any = True
        else:
            echo_err("Fallback notification failed; see logs.")
    else:
        click.echo("Fallback channel is disabled; nothing to test there.")

    if not sent_any:
        sys.exit(EXIT_ERROR)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
@pass_ctx
def doctor(clictx: CliContext, as_json: bool):
    """Run self-checks for exactly the kind of failure that fails silently.

    Checks PATH shadowing, notify-send/fallback notification availability,
    the systemd reminder timer's actual state, stale operation locks,
    configuration warnings, and per-destination backup staleness. Safe to
    run at any time; never modifies anything.
    """
    checks = doctor_mod.run_config_independent_checks()

    cfg = None
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as exc:
        checks.append(doctor_mod.DoctorCheck("Configuration", doctor_mod.STATUS_FAIL, str(exc)))

    if cfg is not None:
        try:
            svc = service_mod.PdbuService(cfg)
        except Exception as exc:  # noqa: BLE001 - report, don't crash the whole report
            checks.append(doctor_mod.DoctorCheck("History database", doctor_mod.STATUS_FAIL, str(exc)))
        else:
            checks.extend(doctor_mod.run_config_dependent_checks(cfg, svc))
            svc.close()

    if as_json:
        click.echo(json.dumps([c.__dict__ for c in checks], indent=2))
    else:
        click.echo("PDBU Doctor")
        click.echo("-----------")
        colors = {doctor_mod.STATUS_OK: "green", doctor_mod.STATUS_WARN: "yellow", doctor_mod.STATUS_FAIL: "red"}
        for c in checks:
            tag = click.style(f"[{c.status.upper():4s}]", fg=colors[c.status])
            click.echo(f"{tag} {c.name}: {c.message}")
        counts = {s: sum(1 for c in checks if c.status == s) for s in (doctor_mod.STATUS_OK, doctor_mod.STATUS_WARN, doctor_mod.STATUS_FAIL)}
        click.echo()
        click.echo(
            f"{len(checks)} check(s): {counts[doctor_mod.STATUS_OK]} ok, "
            f"{counts[doctor_mod.STATUS_WARN]} warning(s), {counts[doctor_mod.STATUS_FAIL]} failure(s)"
        )

    sys.exit(EXIT_ERROR if doctor_mod.worst_status(checks) == doctor_mod.STATUS_FAIL else EXIT_OK)


def main() -> None:
    try:
        cli(standalone_mode=True)
    except click.ClickException as exc:
        exc.show()
        sys.exit(exc.exit_code)


if __name__ == "__main__":
    main()
