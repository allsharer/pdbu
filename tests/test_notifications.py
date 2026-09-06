"""Tests for the fallback (non-desktop) notification channel.

``notify-send``/``send_reminder_notification`` themselves are not
exercised here (they'd pop a real desktop notification) -- this covers
:func:`pdbu.notifications.send_fallback`, which is pure network I/O and
safe to mock.
"""

from __future__ import annotations

import json

import pytest

from pdbu import notifications, secrets_store
from pdbu.config import NotificationsConfig


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_url(monkeypatch):
    monkeypatch.setattr(
        secrets_store,
        "lookup",
        lambda key: "https://example.invalid/notify" if key == notifications.FALLBACK_URL_SECRET_KEY else None,
    )


def test_send_fallback_disabled_does_nothing(monkeypatch, fake_url):
    calls = []
    monkeypatch.setattr(notifications.urllib.request, "urlopen", lambda *a, **k: calls.append(1))
    cfg = NotificationsConfig(fallback_enabled=False)
    assert notifications.send_fallback("t", "b", cfg) is False
    assert calls == []


def test_send_fallback_no_url_configured(monkeypatch):
    monkeypatch.setattr(secrets_store, "lookup", lambda key: None)
    cfg = NotificationsConfig(fallback_enabled=True)
    assert notifications.send_fallback("t", "b", cfg) is False


def test_send_fallback_webhook_posts_json(monkeypatch, fake_url):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["data"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse(200)

    monkeypatch.setattr(notifications.urllib.request, "urlopen", fake_urlopen)
    cfg = NotificationsConfig(fallback_enabled=True, fallback_kind="webhook", fallback_timeout_seconds=7)

    assert notifications.send_fallback("Title", "Body text", cfg) is True
    assert captured["url"] == "https://example.invalid/notify"
    assert captured["data"]["title"] == "Title"
    assert captured["data"]["body"] == "Body text"
    assert captured["data"]["app"] == notifications.APP_NAME
    assert captured["timeout"] == 7


def test_send_fallback_ntfy_posts_plain_text_with_title_header(monkeypatch, fake_url):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["data"] = request.data
        captured["title_header"] = request.get_header("Title")
        return FakeResponse(200)

    monkeypatch.setattr(notifications.urllib.request, "urlopen", fake_urlopen)
    cfg = NotificationsConfig(fallback_enabled=True, fallback_kind="ntfy")

    assert notifications.send_fallback("Reminder", "It has been a while.", cfg) is True
    assert captured["data"] == b"It has been a while."
    assert captured["title_header"] == "Reminder"


def test_send_fallback_non_2xx_status_is_failure(monkeypatch, fake_url):
    monkeypatch.setattr(notifications.urllib.request, "urlopen", lambda *a, **k: FakeResponse(500))
    cfg = NotificationsConfig(fallback_enabled=True)
    assert notifications.send_fallback("t", "b", cfg) is False


def test_send_fallback_network_error_never_raises(monkeypatch, fake_url):
    def raise_error(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(notifications.urllib.request, "urlopen", raise_error)
    cfg = NotificationsConfig(fallback_enabled=True)
    assert notifications.send_fallback("t", "b", cfg) is False


def test_fallback_configured_reflects_stored_secret(monkeypatch):
    monkeypatch.setattr(secrets_store, "lookup", lambda key: None)
    assert notifications.fallback_configured() is False

    monkeypatch.setattr(secrets_store, "lookup", lambda key: "https://example.invalid")
    assert notifications.fallback_configured() is True
