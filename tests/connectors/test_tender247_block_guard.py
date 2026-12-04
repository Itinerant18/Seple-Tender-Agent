"""Behavior tests for block_guard circuit breaker, 1-call feed cap, and email-first scan."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("playwright")

import connectors.tender247 as t247_mod  # noqa: E402
from connectors.block_guard import (  # noqa: E402
    SourceBlockedError,
    clear,
    is_blocked,
    record_block,
)
from connectors.tender247 import Tender247Connector  # noqa: E402
from database.models import RawTender  # noqa: E402


class _FakeFeedPage:
    def __init__(self, handler):
        self.url = "https://www.tender247.com/auth/tender"
        self._handler = handler
        self.calls = []

    async def evaluate(self, script, arg=None):
        if arg is None and "user_query_id" in script:
            return "335599"
        self.calls.append(arg["searchText"])
        return self._handler(arg)


def _make_connector(page, tmp_path) -> Tender247Connector:
    conn = Tender247Connector.__new__(Tender247Connector)
    Tender247Connector.__init__(conn)
    conn.email = "user@example.com"
    conn.password = "secret"
    conn.page = page
    conn.session_file = tmp_path / "tender247_state.json"

    async def _no_init():
        return None

    conn._init_browser = _no_init
    return conn


# ── Block Guard ────────────────────────────────────────────────────────────


def test_guard_escalates_24h_48h_96h_to_7d_cap_and_resets_on_clear(tmp_path):
    state = tmp_path / "block_guard.json"
    t0 = datetime(2026, 12, 4, 0, 30, tzinfo=timezone.utc)

    e1 = record_block("Tender247", "403", state, now=t0)
    e2 = record_block("Tender247", "403", state, now=t0 + timedelta(hours=25))
    e3 = record_block("Tender247", "403", state, now=t0 + timedelta(hours=74))
    e4 = record_block("Tender247", "403", state, now=t0 + timedelta(hours=171))
    e5 = record_block("Tender247", "403", state, now=t0 + timedelta(hours=340))

    assert [e1["hours"], e2["hours"], e3["hours"], e4["hours"], e5["hours"]] == [
        24,
        48,
        96,
        168,
        168,
    ]
    assert e5["strikes"] == 5

    # Clean run clears strike count, returning next trip back to 24h
    clear("Tender247", state)
    assert is_blocked("Tender247", state, now=t0 + timedelta(hours=350)) is None
    e_after = record_block("Tender247", "429", state, now=t0 + timedelta(hours=350))
    assert e_after["strikes"] == 1
    assert e_after["hours"] == 24


def test_guard_expiry_unblocks_and_corrupt_state_fails_open(tmp_path):
    state = tmp_path / "block_guard.json"
    t0 = datetime(2026, 12, 4, 0, 30, tzinfo=timezone.utc)
    record_block("Tender247", "Cloudflare", state, now=t0)

    assert is_blocked("Tender247", state, now=t0 + timedelta(hours=23)) is not None
    assert is_blocked("Tender247", state, now=t0 + timedelta(hours=24)) is None
    # Unrelated source stays unaffected
    assert is_blocked("TenderTiger", state, now=t0 + timedelta(hours=1)) is None

    state.write_text("{corrupt json", encoding="utf-8")
    assert is_blocked("Tender247", state, now=t0) is None
    state.write_text("[1, 2, 3]", encoding="utf-8")
    assert is_blocked("Tender247", state, now=t0) is None

    recovered = record_block("Tender247", "503", state, now=t0)
    assert recovered["strikes"] == 1


# ── Connector ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 429, 503])
async def test_connector_trips_guard_on_first_block_status_with_single_call(tmp_path, status_code):
    page = _FakeFeedPage(lambda _arg: {"status": status_code, "success": False, "data": []})
    conn = _make_connector(page, tmp_path)
    conn.is_logged_in = True

    with pytest.raises(SourceBlockedError) as exc_info:
        await conn.scrape_tenders(keywords=["cctv", "camera", "fire"])

    assert exc_info.value.status == "blocked"
    assert page.calls == [""]
    assert is_blocked("Tender247", conn.block_state_file) is not None


@pytest.mark.asyncio
async def test_connector_full_100_rows_caps_at_5_keywords_and_short_feed_makes_1_call(monkeypatch, tmp_path):
    async def _fast_sleep(_d):
        return None

    monkeypatch.setattr(t247_mod.asyncio, "sleep", _fast_sleep)

    # Seed prior strike to prove clean scrape resets it
    record_block("Tender247", "old block", tmp_path / "block_guard.json", cooldown_hours=-1)

    # 1) Short result (< 100 rows) -> exactly 1 call total
    short_rows = [
        {"tender_id": i, "security_code": f"s{i}", "requirement_workbrief": f"CCTV {i}"}
        for i in range(42)
    ]
    short_page = _FakeFeedPage(
        lambda arg: {"status": 200, "success": True, "total": 42, "data": short_rows if arg["searchText"] == "" else []}
    )
    conn_short = _make_connector(short_page, tmp_path)
    conn_short.is_logged_in = True

    res_short = await conn_short.scrape_tenders(keywords=[f"kw{i}" for i in range(10)])
    assert len(res_short) == 42
    assert short_page.calls == [""]
    # Strike count cleared by clean run
    assert (tmp_path / "block_guard.json").read_text(encoding="utf-8").strip() == "{}"

    # 2) Full 100-row result -> 1 unfiltered + at most 5 keyword calls
    full_rows = [
        {"tender_id": i, "security_code": f"f{i}", "requirement_workbrief": f"Fire {i}"}
        for i in range(100)
    ]
    full_page = _FakeFeedPage(
        lambda arg: {"status": 200, "success": True, "total": 150, "data": full_rows if arg["searchText"] == "" else []}
    )
    conn_full = _make_connector(full_page, tmp_path)
    conn_full.is_logged_in = True

    res_full = await conn_full.scrape_tenders(keywords=[f"kw{i}" for i in range(12)])
    assert len(res_full) == 100
    assert full_page.calls == ["", "kw0", "kw1", "kw2", "kw3", "kw4"]


@pytest.mark.asyncio
async def test_connector_skips_browser_when_cooldown_active(tmp_path):
    conn = Tender247Connector.__new__(Tender247Connector)
    Tender247Connector.__init__(conn)
    conn.session_file = tmp_path / "tender247_state.json"
    init_calls = 0

    async def _fail_if_called():
        nonlocal init_calls
        init_calls += 1

    conn._init_browser = _fail_if_called
    record_block("Tender247", "Cloudflare", conn.block_state_file)

    with pytest.raises(SourceBlockedError) as exc_info:
        await conn.scrape_tenders(keywords=["cctv"])

    assert exc_info.value.status == "skipped_cooldown"
    assert init_calls == 0


# ── Daily Scan Orchestration ───────────────────────────────────────────────


def _setup_orchestrator(monkeypatch, tmp_path, mode="auto"):
    from scheduler import daily_scan

    monkeypatch.setenv("SCAN_SOURCES", "Tender247")
    monkeypatch.setenv("TENDER247_MODE", mode)
    monkeypatch.setattr(daily_scan.playwright_config, "session_dir", str(tmp_path))

    orch = daily_scan.ScannerOrchestrator.__new__(daily_scan.ScannerOrchestrator)
    orch.keywords = ["cctv"]
    orch.sources = {"tender247"}
    orch.email = AsyncMock()
    orch.slack = AsyncMock()
    orch.teams = AsyncMock()
    orch._web_gate_drops = 0

    monkeypatch.setattr(daily_scan.repository, "start_scrape_run", AsyncMock(return_value="run-t247"))
    complete_mock = AsyncMock()
    monkeypatch.setattr(daily_scan.repository, "complete_scrape_run", complete_mock)
    monkeypatch.setattr(orch, "_process_raw", AsyncMock(return_value=None))
    return daily_scan, orch, complete_mock


@pytest.mark.asyncio
async def test_orchestrator_email_returns_rows_skips_web(monkeypatch, tmp_path):
    daily_scan, orch, complete_mock = _setup_orchestrator(monkeypatch, tmp_path, mode="auto")
    sample = RawTender(title="CCTV Camera Tender", url="https://www.tender247.com/auth/tender/1/x", source="Tender247")

    class _EmailWithRow:
        def __init__(self, **_kw):
            pass

        @staticmethod
        def _imap_config():
            return {"host": "imap.gmail.com", "port": 993, "user": "u", "password": "p", "folder": "INBOX"}

        async def scrape_tenders(self):
            return [sample]

    web_factory = AsyncMock()
    monkeypatch.setattr(daily_scan, "EmailParserConnector", _EmailWithRow)
    monkeypatch.setattr(daily_scan, "Tender247Connector", web_factory)

    await orch.run_daily_scan()

    web_factory.assert_not_called()
    complete_mock.assert_awaited_once_with("run-t247", tenders_found=1, status="completed")


@pytest.mark.asyncio
async def test_orchestrator_email_empty_with_active_cooldown_skips_web(monkeypatch, tmp_path):
    daily_scan, orch, complete_mock = _setup_orchestrator(monkeypatch, tmp_path, mode="auto")
    record_block("Tender247", "Cloudflare 403", tmp_path / "block_guard.json")

    class _EmptyEmail:
        def __init__(self, **_kw):
            pass

        @staticmethod
        def _imap_config():
            return {"host": "imap.gmail.com", "port": 993, "user": "u", "password": "p", "folder": "INBOX"}

        async def scrape_tenders(self):
            return []

    web_factory = AsyncMock()
    monkeypatch.setattr(daily_scan, "EmailParserConnector", _EmptyEmail)
    monkeypatch.setattr(daily_scan, "Tender247Connector", web_factory)

    await orch.run_daily_scan()

    web_factory.assert_not_called()
    assert complete_mock.await_args.kwargs["status"] == "skipped_cooldown"
    assert "Blocked since" in complete_mock.await_args.kwargs["error"]


@pytest.mark.asyncio
async def test_orchestrator_email_empty_and_no_cooldown_runs_web_once(monkeypatch, tmp_path):
    daily_scan, orch, complete_mock = _setup_orchestrator(monkeypatch, tmp_path, mode="auto")
    web_calls = 0

    class _EmptyEmail:
        def __init__(self, **_kw):
            pass

        @staticmethod
        def _imap_config():
            return {"host": "imap.gmail.com", "port": 993, "user": "u", "password": "p", "folder": "INBOX"}

        async def scrape_tenders(self):
            return []

    class _WebStub:
        async def scrape_tenders(self, _keywords):
            nonlocal web_calls
            web_calls += 1
            return []

        async def close(self):
            return None

    monkeypatch.setattr(daily_scan, "EmailParserConnector", _EmptyEmail)
    monkeypatch.setattr(daily_scan, "Tender247Connector", _WebStub)

    await orch.run_daily_scan()

    assert web_calls == 1
    complete_mock.assert_awaited_once_with("run-t247", tenders_found=0, status="success_no_results")


@pytest.mark.asyncio
async def test_orchestrator_email_only_mode_never_calls_web(monkeypatch, tmp_path):
    daily_scan, orch, complete_mock = _setup_orchestrator(monkeypatch, tmp_path, mode="email_only")

    class _EmptyEmail:
        def __init__(self, **_kw):
            pass

        @staticmethod
        def _imap_config():
            return {"host": "imap.gmail.com", "port": 993, "user": "u", "password": "p", "folder": "INBOX"}

        async def scrape_tenders(self):
            return []

    web_factory = AsyncMock()
    monkeypatch.setattr(daily_scan, "EmailParserConnector", _EmptyEmail)
    monkeypatch.setattr(daily_scan, "Tender247Connector", web_factory)

    await orch.run_daily_scan()

    web_factory.assert_not_called()
    complete_mock.assert_awaited_once_with("run-t247", tenders_found=0, status="success_no_results")
