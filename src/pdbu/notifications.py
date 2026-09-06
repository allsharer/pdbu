"""Desktop notifications for backup reminders and operation results.

Notifications are sent via ``notify-send`` (from ``libnotify-bin``, present
on stock Ubuntu desktops) rather than a custom D-Bus/GApplication
integration, so PDBU does not need to keep any process running for
reminders to work — a systemd user timer simply invokes a short-lived
``pdbu reminder-check`` process periodically (see
``packaging/systemd/pdbu-reminder.timer``).
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from pdbu import procutil

APP_NAME = "PDBU"

logger = logging.getLogger("pdbu.notifications")

# Key under which the fallback channel's URL is stored via
# pdbu.secrets_store — never in config.toml, since it often carries an
# implicit bearer token (an ntfy topic, a webhook secret path, ...).
FALLBACK_URL_SECRET_KEY = "notifications:fallback_url"


class NotificationsUnavailable(Exception):
    pass


@dataclass
class ReminderAction:
    id: str
    label: str


REMINDER_ACTIONS = [
    ReminderAction("backup", "Back Up Now"),
    ReminderAction("later", "Remind Me Later"),
    ReminderAction("open", "Open PDBU"),
    ReminderAction("dismiss", "Dismiss"),
]


def available() -> bool:
    return procutil.available("notify-send")


def notify(title: str, body: str, *, urgency: str = "normal", icon: str = "drive-harddisk") -> None:
    """Fire-and-forget notification (e.g. backup completed/failed)."""
    if not available():
        return
    procutil.run(
        ["notify-send", "--app-name", APP_NAME, f"--urgency={urgency}", "--icon", icon, title, body],
        timeout=10,
    )


def send_reminder_notification(
    body: str, *, timeout_seconds: int = 60
) -> str | None:
    """Show an interactive reminder with action buttons.

    Blocks (up to ``timeout_seconds``) until the user picks an action or
    the notification server dismisses it, returning the action id
    ("backup", "later", "open", "dismiss") or ``None`` if unavailable,
    dismissed, or timed out with no explicit choice.
    """
    if not available():
        return None

    args = ["notify-send", "--app-name", APP_NAME, "--urgency=normal", "--icon", "drive-harddisk"]
    for action in REMINDER_ACTIONS:
        args += ["--action", f"{action.id}={action.label}"]
    args += ["--wait", "PDBU: Backup reminder", body]

    try:
        result = procutil.run(args, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        # notify-send --wait blocks until the notification is dismissed;
        # for an unattended reminder check nobody responds within
        # timeout_seconds, so this is the expected common case, not an
        # error. Treat it the same as an explicit dismissal.
        return None
    output = result.stdout.strip()
    return output or None


def fallback_configured() -> bool:
    """Whether a fallback URL has actually been stored (not just enabled)."""
    from pdbu import secrets_store

    return bool(secrets_store.lookup(FALLBACK_URL_SECRET_KEY))


def send_fallback(title: str, body: str, cfg: "NotificationsConfig") -> bool:
    """Best-effort delivery through a non-desktop channel (webhook or ntfy).

    This exists as a companion to :func:`notify`/:func:`send_reminder_notification`
    for checks that run unattended (the systemd reminder timer): notify-send
    only reaches someone actually logged into the desktop session, so a
    reminder can go unnoticed for as long as nobody happens to be looking.
    Like the rest of this module, this is fire-and-forget — a network
    failure here must never interrupt whatever called it, so every error
    is caught and logged rather than raised.
    """
    if not cfg.fallback_enabled:
        return False

    from pdbu import secrets_store

    url = secrets_store.lookup(FALLBACK_URL_SECRET_KEY)
    if not url:
        logger.warning("Fallback notifications are enabled but no URL is configured.")
        return False

    try:
        if cfg.fallback_kind == "ntfy":
            request = urllib.request.Request(
                url,
                data=body.encode("utf-8"),
                method="POST",
                headers={"Title": title.encode("ascii", "replace").decode("ascii")},
            )
        else:
            payload = json.dumps(
                {"title": title, "body": body, "app": APP_NAME, "timestamp": time.time()}
            ).encode("utf-8")
            request = urllib.request.Request(
                url, data=payload, method="POST", headers={"Content-Type": "application/json"}
            )
        with urllib.request.urlopen(request, timeout=cfg.fallback_timeout_seconds) as response:
            ok = 200 <= response.status < 300
            if not ok:
                logger.warning("Fallback notification POST returned HTTP %s", response.status)
            return ok
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.warning("Fallback notification failed: %s", exc)
        return False
