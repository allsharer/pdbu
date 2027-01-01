"""Self-diagnostic checks ("pdbu doctor").

Each check is independent and best-effort: a broken config, a missing
`secret-tool`, or a `systemctl` that isn't there must never take down the
*other* checks or crash the whole command — the entire point of `doctor`
is to surface exactly the kind of silent failure (a shadowed PATH entry,
a disabled timer, a stale keyring) that would otherwise go unnoticed
until a backup is actually needed.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass

from pdbu import config as config_mod
from pdbu import notifications, paths, procutil, safety
from pdbu.config import Config

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"

_SEVERITY = {STATUS_OK: 0, STATUS_WARN: 1, STATUS_FAIL: 2}


@dataclass
class DoctorCheck:
    name: str
    status: str  # ok | warn | fail
    message: str


def worst_status(checks: list[DoctorCheck]) -> str:
    if not checks:
        return STATUS_OK
    return max((c.status for c in checks), key=_SEVERITY.__getitem__)


def _check(name: str, status: str, message: str) -> DoctorCheck:
    return DoctorCheck(name=name, status=status, message=message)


# ---------------------------------------------------------------------------
# Checks that need no config (always safe to run, even with a broken config)
# ---------------------------------------------------------------------------

def check_path_shadowing() -> DoctorCheck:
    """Is there more than one `pdbu` on PATH, and which one actually runs?

    This is exactly the gotcha that once bit this project: a pre-existing
    personal script earlier on PATH silently shadowed the real `pdbu`.
    """
    found: list[str] = []
    seen_targets: set[str] = set()
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidate = os.path.join(directory, "pdbu")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            resolved = os.path.realpath(candidate)
            if resolved not in seen_targets:
                seen_targets.add(resolved)
                found.append(candidate)
    if not found:
        return _check(
            "PATH", STATUS_WARN,
            "No 'pdbu' executable found on PATH (this command was invoked some other way).",
        )
    if len(found) == 1:
        return _check("PATH", STATUS_OK, f"'pdbu' resolves uniquely to {found[0]}.")
    return _check(
        "PATH", STATUS_WARN,
        "Multiple 'pdbu' executables found on PATH; the first one wins and shadows the "
        "rest: " + " then ".join(found) + f". The command that actually runs is {found[0]}.",
    )


def check_notify_send() -> DoctorCheck:
    if notifications.available():
        return _check("Desktop notifications", STATUS_OK, "notify-send is available.")
    return _check(
        "Desktop notifications", STATUS_WARN,
        "notify-send is not installed (package: libnotify-bin). Backup reminders won't "
        "be able to show a desktop popup.",
    )


def check_fallback_notifications(cfg: Config) -> DoctorCheck:
    if not cfg.notifications.fallback_enabled:
        return _check(
            "Fallback notifications", STATUS_WARN,
            "No fallback notification channel configured. If nobody is at the desktop "
            "when notify-send fires, an overdue backup can go unnoticed. Run "
            "'pdbu notifications set-webhook <url>' to add one.",
        )
    if not notifications.fallback_configured():
        return _check(
            "Fallback notifications", STATUS_FAIL,
            "Fallback notifications are enabled but no URL is stored (was the keyring "
            "cleared?). Run 'pdbu notifications set-webhook <url>' again.",
        )
    return _check(
        "Fallback notifications", STATUS_OK,
        f"Fallback channel configured ({cfg.notifications.fallback_kind}).",
    )


def check_systemd_timer() -> DoctorCheck:
    name = "Reminder timer"
    if not procutil.available("systemctl"):
        return _check(
            name, STATUS_WARN,
            "systemctl not found; skipping the reminder-timer check (not a systemd system?).",
        )

    enabled = procutil.run(["systemctl", "--user", "is-enabled", "pdbu-reminder.timer"], timeout=5)
    enabled_state = enabled.stdout.strip() or enabled.stderr.strip() or "unknown"
    if enabled_state != "enabled":
        return _check(
            name, STATUS_FAIL,
            f"pdbu-reminder.timer is not enabled (state: {enabled_state}). Reminders will "
            "never fire. Run 'systemctl --user enable --now pdbu-reminder.timer' "
            "(or re-run install.sh).",
        )

    active = procutil.run(["systemctl", "--user", "is-active", "pdbu-reminder.timer"], timeout=5)
    active_state = active.stdout.strip() or active.stderr.strip() or "unknown"
    if active_state != "active":
        return _check(
            name, STATUS_FAIL,
            f"pdbu-reminder.timer is enabled but not active (state: {active_state}).",
        )

    last_trigger = procutil.run(
        ["systemctl", "--user", "show", "pdbu-reminder.timer", "--property=LastTriggerUSec", "--value"],
        timeout=5,
    )
    last_value = last_trigger.stdout.strip()
    if not last_value or last_value in ("0", "n/a"):
        return _check(
            name, STATUS_WARN,
            "pdbu-reminder.timer is enabled and active but hasn't triggered yet "
            "(expected shortly after login/boot).",
        )
    return _check(name, STATUS_OK, f"pdbu-reminder.timer is enabled and active; last ran {last_value}.")


def check_stale_lock() -> DoctorCheck:
    lock = safety.read_stale_lock()
    if lock is None:
        return _check("Operation lock", STATUS_OK, "No stale operation lock.")
    started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(lock.started_at)) if lock.started_at else "unknown time"
    return _check(
        "Operation lock", STATUS_WARN,
        f"A previous {lock.kind or 'operation'} started {started} did not finish cleanly "
        f"(operation_id={lock.operation_id}). The next backup/restore will ask before "
        "continuing.",
    )


def check_state_dir_space(min_free_bytes: int = 50 * 1024 * 1024) -> DoctorCheck:
    state_dir = paths.state_dir()
    try:
        usage = shutil.disk_usage(state_dir if state_dir.exists() else state_dir.parent)
        free = usage.free
    except OSError as exc:
        return _check("Disk space", STATUS_WARN, f"Could not check free space for {state_dir}: {exc}")
    if free < min_free_bytes:
        return _check(
            "Disk space", STATUS_WARN,
            f"Only {free / (1024 * 1024):.1f} MiB free where PDBU keeps its own state "
            f"({state_dir}). History and logs may fail to write.",
        )
    return _check("Disk space", STATUS_OK, f"{free / (1024 * 1024):.0f} MiB free for PDBU's own state.")


def run_config_independent_checks() -> list[DoctorCheck]:
    return [
        check_path_shadowing(),
        check_notify_send(),
        check_systemd_timer(),
        check_stale_lock(),
        check_state_dir_space(),
    ]


# ---------------------------------------------------------------------------
# Checks that need a successfully loaded config (and a service/history DB)
# ---------------------------------------------------------------------------

def check_config_warnings(cfg: Config) -> list[DoctorCheck]:
    warnings = config_mod.validate(cfg)
    if not warnings:
        return [_check("Configuration", STATUS_OK, "No configuration warnings.")]
    return [_check("Configuration", STATUS_WARN, w) for w in warnings]


def check_destination_staleness(svc) -> list[DoctorCheck]:
    schedules = svc.per_destination_schedules()
    if not schedules:
        return [_check(
            "Backup destinations", STATUS_WARN,
            "No destination is configured yet (no drive UUID set, SSH disabled).",
        )]
    checks = []
    for key, sched in schedules.items():
        label = destination_label(svc.cfg, key)
        if sched.last_successful_backup is None and not sched.overdue:
            checks.append(_check(f"Destination: {label}", STATUS_OK, f"{label} doesn't hold every machine yet, but isn't overdue."))
        elif sched.last_successful_backup is None:
            checks.append(_check(
                f"Destination: {label}", STATUS_WARN, f"{label} has never had a successful backup.",
            ))
        elif sched.overdue:
            age_days = (time.time() - sched.last_successful_backup) / 86400
            checks.append(_check(
                f"Destination: {label}", STATUS_WARN,
                f"{label} is overdue: last successful backup was {age_days:.1f} day(s) ago "
                f"(interval is {sched.interval_seconds / 86400:.1f} day(s)).",
            ))
        else:
            checks.append(_check(f"Destination: {label}", STATUS_OK, f"{label} is up to date."))
    return checks


def check_machines(cfg: Config, svc) -> list[DoctorCheck]:
    """One line per machine that is behind on a drive, or saved without its system data."""
    checks = []
    for (name, key), sched in svc.machine_schedules().items():
        label = f"Machine: {name} on {destination_label(cfg, key)}"
        if sched.last_successful_backup is None and not sched.overdue:
            checks.append(_check(label, STATUS_OK, "not backed up here yet; not due yet."))
        elif sched.last_successful_backup is None:
            checks.append(_check(label, STATUS_WARN, "never completely backed up here."))
        elif sched.overdue:
            age = (time.time() - sched.last_successful_backup) / 86400
            checks.append(_check(label, STATUS_WARN, f"overdue, last complete backup {age:.1f} day(s) ago."))
        else:
            checks.append(_check(label, STATUS_OK, "up to date."))
    for name in svc.default_machines():
        if not svc.machine(name).cfg.include_system:
            checks.append(_check(
                f"System data: {name}", STATUS_WARN,
                "databases and system settings are not backed up for this machine (see 'pdbu machines').",
            ))
    return checks


def destination_label(cfg: Config, key: str) -> str:
    if key == "drive_a":
        return cfg.drive_a.name
    if key == "drive_b":
        return cfg.drive_b.name
    if key == "ssh":
        return "SSH backup"
    return key


def run_config_dependent_checks(cfg: Config, svc) -> list[DoctorCheck]:
    checks = [check_fallback_notifications(cfg)]
    checks.extend(check_config_warnings(cfg))
    checks.extend(check_destination_staleness(svc))
    checks.extend(check_machines(cfg, svc))
    return checks
