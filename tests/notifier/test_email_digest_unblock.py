"""Tests for Office365 SMTP handshake and confirming auto-unblock emails are disabled."""

from unittest.mock import AsyncMock

import pytest

from notifier.email_digest import EmailDigestSender


def test_smtp_connect_performs_ehlo_around_starttls(monkeypatch):
    calls = []

    class _FakeSMTP:
        def __init__(self, host, port, timeout=None):
            calls.append(("init", host, port, timeout))

        def ehlo(self):
            calls.append(("ehlo",))

        def starttls(self):
            calls.append(("starttls",))

        def login(self, user, pwd):
            calls.append(("login", user, pwd))

    monkeypatch.setenv("SMTP_SERVER", "smtp.office365.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "info@seple.in")
    monkeypatch.setenv("SMTP_PASS", "app-secret")
    monkeypatch.setattr("notifier.email_digest.smtplib.SMTP", _FakeSMTP)

    sender = EmailDigestSender()
    sender._smtp_connect()

    assert calls == [
        ("init", "smtp.office365.com", 587, 20),
        ("ehlo",),
        ("starttls",),
        ("ehlo",),
        ("login", "info@seple.in", "app-secret"),
    ]


@pytest.mark.asyncio
async def test_tender247_failure_does_not_send_support_unblock_email(monkeypatch):
    pytest.importorskip("playwright")
    from scheduler import daily_scan

    assert not hasattr(EmailDigestSender, "send_tender247_unblock_request")
    assert not hasattr(daily_scan.ScannerOrchestrator, "_maybe_notify_tender247_block")

    monkeypatch.setenv("SCAN_SOURCES", "Tender247")
    monkeypatch.setenv("TENDER247_SUPPORT_EMAIL", "support@tender247.example")

    class _BlockedT247:
        async def scrape_tenders(self, keywords):
            raise RuntimeError("Tender247 login failed: Cloudflare anti-bot challenge (403)")

        async def close(self):
            return None

    orch = daily_scan.ScannerOrchestrator.__new__(daily_scan.ScannerOrchestrator)
    orch.keywords = ["cctv"]
    orch.sources = {"tender247"}
    orch.email = AsyncMock()
    orch.slack = AsyncMock()
    orch.teams = AsyncMock()
    orch._web_gate_drops = 0

    monkeypatch.setattr(daily_scan, "Tender247Connector", _BlockedT247)
    monkeypatch.setattr(daily_scan.EmailParserConnector, "_imap_config", staticmethod(lambda: None))
    monkeypatch.setattr(daily_scan.repository, "start_scrape_run", AsyncMock(return_value="run-1"))
    complete_mock = AsyncMock()
    monkeypatch.setattr(daily_scan.repository, "complete_scrape_run", complete_mock)

    relevant = await orch.run_daily_scan()

    assert relevant == []
    complete_mock.assert_awaited_once()
    orch.email.send_plain_email.assert_not_awaited()
    orch.email.send_daily_digest.assert_not_awaited()
