"""
SEPLE Tender Connectors — Tender247
Next.js SPA + JSON API gateway (verified live 22-07-2026).

Monthly IP-block cycle: tender247.com (via Cloudflare WAF) blocks egress IPs
after sustained automated traffic. The user currently emails Tender247 support
roughly monthly to unblock; routing through SCRAPER_PROXY with an Indian
sticky-session residential proxy is the durable fix for AWS egress.

Flow:
- Login is a modal on the homepage ("Sign Up/Log In" button →
  input[name='emailId'] + input[type='password'] → SUBMIT). Success lands on
  /auth/tender. Session (cookies + localStorage incl. JWT) is persisted via
  storage_state and reused across runs.
- Search does NOT need DOM scraping: POST
  /apigateway/T247Tender/mail/api/tender/auth/search-tender with
  Authorization: Bearer <localStorage.userData.token>. The subscription feed is
  scoped by user_email_service_query_id (localStorage 'user_query_id' — the
  copy inside userData is 0, do not use it) and mail_date (userData.mail_date).
- Detail URL: /auth/tender/{tender_id}/{security_code}?tesd={submission_enddate}
"""
import os
import logging
import asyncio
import json
import random
from pathlib import Path
from typing import Any, List, Optional
from datetime import datetime
from playwright.async_api import async_playwright, Page, BrowserContext
from database.models import RawTender, TenderDocument
from config.tools import playwright_config, playwright_proxy_config, scraper_proxy_url
from .base import BaseConnector
from .block_guard import SourceBlockedError, clear, format_block_reason, is_blocked, record_block

logger = logging.getLogger(__name__)

# Block HTTP statuses that trip the circuit breaker immediately.
_BLOCK_HTTP_STATUSES = frozenset({403, 429, 503})
# Cap follow-up keyword calls when the 100-row unfiltered subscription feed is full.
_FULL_FEED_PAGE_SIZE = 100
_MAX_FALLBACK_KEYWORDS = 5

# Login actions get a login-scoped timeout instead of the page default (30s):
# the SPA hydrates late and a re-render around the click must not fail the run.
_LOGIN_ACTION_TIMEOUT = 180_000  # ms
# Probe in 15s slices so delayed Cloudflare Turnstile swaps fail fast instead of
# burning multiple 180s waits on a challenge page.
_LOGIN_PROBE_SLICE_MS = 15_000  # ms

# Page load timeout — container egress can be slow, Cloudflare challenges add delay
_PAGE_LOAD_TIMEOUT = 300_000  # ms

# full payload the API expects — missing keys cause a 400
# Kept as source text so the model-tool schema can validate at import time.
_SEARCH_JS = """async (arg) => {
    const ud = JSON.parse(localStorage.getItem('userData') || '{}');
    const qid = Number(localStorage.getItem('user_query_id')) || 0;
    const payload = {tab_id:1, tender_id:0, tender_number:'', search_text:arg.searchText,
        refine_search_text:'', tender_value_operator:0, tender_value_from:0, tender_value_to:0,
        publication_date_from:'', publication_date_to:'', closing_date_from:'', closing_date_to:'',
        search_by_location:false, statezone_ids:'', city_ids:'', state_ids:'', organization_ids:'',
        organization_name:'', sort_by:1, sort_type:2, page_no:1, record_per_page:arg.perPage,
        keyword_id:'', mfa:'', nameof_website:'', tender_typeid:0, is_tender_doc_uploaded:false,
        user_id: ud.user_id, user_email_service_query_id: qid, mail_date: ud.mail_date,
        exact_search:false, exact_search_text:false, search_by_split_word:false,
        product_id:'', organization_type_id:'', sub_industry_id:'', search_by:0,
        guest_user_id:0, quantity:'', quantity_operator:0, msme_exemption:0,
        startup_exemption:0, gem:0, tab_status:0, is_ai_summary:false, boq:0,
        is_grace:false, surety_bond:false, limited_tender:false, corrigendum_type:0};
    const r = await fetch('/apigateway/T247Tender/mail/api/tender/auth/search-tender', {
        method:'POST',
        headers:{'Content-Type':'application/json','Authorization':'Bearer '+ud.token},
        body: JSON.stringify(payload)});
    if (r.status !== 200) {
      return {status: r.status, success: false, total: 0, data: [], error: 'HTTP ' + r.status};
    }
    const d = await r.json();
    return {status: r.status, success: d.Success || false, total: d.TotalRecord || 0, data: d.Data || []};
}"""


class Tender247Connector(BaseConnector):
    def __init__(self, *, headless: Optional[bool] = None, wait_for_manual_login: bool = False):
        super().__init__(source_name="Tender247", base_url="https://www.tender247.com")
        self.email = os.getenv("TENDER247_EMAIL")
        self.password = os.getenv("TENDER247_PASSWORD")
        self.headless = headless
        self.wait_for_manual_login = wait_for_manual_login
        self.playwright = None
        self.browser = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.session_file = Path(playwright_config.session_dir) / "tender247_state.json"
        self._block_state_file: Optional[Path] = None
        # Why the last login() failed, surfaced by scrape_tenders so the real
        # cause lands on the scrape run instead of a generic "check credentials".
        self.login_failure: Optional[str] = None
        self.blocked_info: Optional[dict[str, Any]] = None
        self._was_skipped_cooldown: bool = False

    @property
    def block_state_file(self) -> Path:
        if self._block_state_file is not None:
            return self._block_state_file
        return self.session_file.parent / "block_guard.json"

    @block_state_file.setter
    def block_state_file(self, path: Path) -> None:
        self._block_state_file = Path(path)

    def _trip_block(self, reason: str) -> dict[str, Any]:
        """Record a block cooldown immediately and populate login_failure."""
        info = record_block(self.source_name, reason, self.block_state_file)
        self.blocked_info = info
        self._was_skipped_cooldown = False
        self.login_failure = format_block_reason(info)
        logger.error("Tender247 circuit breaker tripped: %s", self.login_failure)
        return info

    @staticmethod
    def _proxy_server() -> Optional[str]:
        """Proxy for the browser, or None to connect directly.

        tender247.com drops packets from cloud egress IPs: from AWS every
        goto() times out, while the same URL returns 200 from an office
        connection.

        Off by default, including on AWS. Zyte proxy mode was tried
        (13-08-2026): pages load, but the login modal never opens — Zyte
        rotates the exit IP between requests, so the SPA's follow-up calls
        arrive from a different address and the DOM is torn down. Making that
        work needs sticky sessions, and it costs credits per run either way.
        Set SCRAPER_PROXY only with a proxy that holds one IP for a session.
        """
        return scraper_proxy_url()

    @classmethod
    def _proxy_launch_args(cls) -> Optional[dict]:
        """Playwright proxy config, credentials split out of the URL."""
        return playwright_proxy_config(cls._proxy_server())

    async def _clear_browser_state(self):
        """Drop cookies + localStorage before a fresh login.

        The session volume can hold a month-old storage_state whose JWT is long
        expired. A hydrated SPA that finds an expired token can throw an
        expired-session toast / re-render the header, and the login click then
        never lands (seen 21-09-2026: the button was visible, the click timed
        out after 30s, and the whole source failed for the day). Wiping the
        stale state gives the fresh login a clean page.
        """
        try:
            await self.context.clear_cookies()
        except Exception as e:
            logger.debug("Tender247 clear_cookies failed: %s", e)
        try:
            await self.page.evaluate("localStorage.clear()")
        except Exception as e:
            logger.debug("Tender247 localStorage.clear failed: %s", e)

    async def _init_browser(self):
        if self.playwright:
            return
        self.playwright = await async_playwright().start()
        proxy = self._proxy_launch_args()
        if proxy:
            logger.info("Tender247 browser using proxy egress (%s)", proxy["server"])
        headless = playwright_config.headless if self.headless is None else self.headless
        self.browser = await self.playwright.chromium.launch(
            headless=headless,
            slow_mo=playwright_config.slow_mo,
            proxy=proxy,
        )
        major = self.browser.version.split(".")[0]
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36"
        )
        storage = str(self.session_file) if self.session_file.exists() else None
        # Zyte terminates TLS with its own CA, so certificate checks fail
        # through the proxy; and a proxied page load is far slower than a
        # direct one, which blew the default 30s navigation timeout.
        self.context = await self.browser.new_context(
            user_agent=ua,
            storage_state=storage,
            ignore_https_errors=bool(proxy),
        )
        self.page = await self.context.new_page()
        timeout = 120_000   # login-page nav from AWS egress is slow; 30s timed out
        self.page.set_default_timeout(timeout)
        self.page.set_default_navigation_timeout(timeout)

    async def _detect_cloudflare_block(
        self, context: str = "page load", response: Any = None
    ) -> bool:
        """Fail fast when Cloudflare serves a challenge or 403 block page."""
        status = getattr(response, "status", None) if response is not None else None
        title = ""
        title_fn = getattr(self.page, "title", None)
        if callable(title_fn):
            try:
                title = (await title_fn()) or ""
            except Exception:
                title = ""
        lower_title = title.strip().lower()
        cf_marker = ""
        if not ("just a moment" in lower_title or "attention required" in lower_title or status == 403):
            eval_fn = getattr(self.page, "evaluate", None)
            if callable(eval_fn):
                try:
                    cf_marker = (
                        await eval_fn(
                            """() => {
                                if (document.querySelector('[name="cf-turnstile-response"], #challenge-stage, .cf-turnstile')) {
                                    return 'turnstile';
                                }
                                const text = (document.body && document.body.innerText || '').toLowerCase();
                                if (text.includes('performing security verification') || text.includes('verifies you are not a bot')) {
                                    return 'security verification';
                                }
                                return '';
                            }"""
                        )
                    ) or ""
                except Exception:
                    cf_marker = ""
        if (
            "just a moment" in lower_title
            or "attention required" in lower_title
            or status in _BLOCK_HTTP_STATUSES
            or cf_marker
        ):
            detail = f"marker={cf_marker!r}, " if cf_marker else ""
            self.login_failure = (
                f"Cloudflare anti-bot challenge detected during {context} — "
                f"IP may be blocked by tender247.com ({detail}status={status!r}, page title: {title!r})"
            )
            logger.error("Tender247: %s", self.login_failure)
            return True
        return False

    async def _complete_login_session(self) -> bool:
        """Wait for /auth feed readiness and persist storage_state."""
        await self._wait_for_feed_ready()
        self.is_logged_in = True
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        await self.context.storage_state(path=str(self.session_file))
        logger.info("Successfully logged into Tender247 (session persisted)")
        return True

    async def _wait_for_manual_session(self, timeout_s: int = 180) -> bool:
        """Allow an operator using a visible browser to complete Cloudflare/login once."""
        if not self.wait_for_manual_login:
            return False
        logger.warning(
            "Tender247 automated login blocked (%s) — waiting up to %ds for manual sign-in "
            "or Cloudflare verification in the browser window...",
            self.login_failure or "challenge",
            timeout_s,
        )
        deadline = asyncio.get_running_loop().time() + timeout_s
        while asyncio.get_running_loop().time() < deadline:
            url = getattr(self.page, "url", "") or ""
            if "/auth/" in url:
                qid = await self.page.evaluate("() => localStorage.getItem('user_query_id')")
                if qid and str(qid) not in ("0", "null", ""):
                    self.login_failure = None
                    return await self._complete_login_session()
            await asyncio.sleep(2)
        return False

    async def _click_login_trigger(self) -> str:
        """Click the homepage login button in bounded slices, stopping immediately on blocks."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (_LOGIN_ACTION_TIMEOUT / 1000)
        last_err: Exception | None = None
        while True:
            remaining_ms = max(1, int((deadline - loop.time()) * 1000))
            slice_ms = min(_LOGIN_PROBE_SLICE_MS, remaining_ms)
            started = loop.time()
            for label in ("Log in", "Sign in"):
                try:
                    btn = self.page.get_by_role("button", name=label, exact=True).first
                    await btn.wait_for(state="visible", timeout=slice_ms)
                    await btn.click(timeout=slice_ms)
                    return "clicked"
                except Exception as e:
                    last_err = e
                    if await self._detect_cloudflare_block("homepage login"):
                        return "cloudflare"
            waited_ms = (loop.time() - started) * 1000
            if loop.time() >= deadline or waited_ms < (slice_ms * 0.5):
                logger.warning("Tender247 login click failed (no retry): %s", last_err)
                self._trip_block(f"login timeout: {type(last_err).__name__}: {last_err}")
                return "blocked"

    async def login(self) -> bool:
        """Authenticate with Tender247, reusing the persisted session when possible."""
        self.blocked_info = None
        self._was_skipped_cooldown = False
        if not self.wait_for_manual_login:
            existing_block = is_blocked(self.source_name, self.block_state_file)
            if existing_block:
                self.blocked_info = existing_block
                self._was_skipped_cooldown = True
                self.login_failure = format_block_reason(existing_block)
                logger.warning("Tender247 login skipped (cooldown active): %s", self.login_failure)
                return False
        if not self.wait_for_manual_login and (not self.email or not self.password):
            logger.error("Tender247 credentials not found in environment")
            return False
        try:
            await self._init_browser()

            # 1. Try persisted session
            if self.session_file.exists():
                try:
                    resp = await self.page.goto(
                        f"{self.base_url}/auth/tender",
                        wait_until="domcontentloaded",
                        timeout=_PAGE_LOAD_TIMEOUT,
                    )
                except Exception as e:
                    self._trip_block(f"session restore timeout: {type(e).__name__}: {e}")
                    return await self._wait_for_manual_session()
                if await self._detect_cloudflare_block("session restore", response=resp):
                    self._trip_block(self.login_failure or "Cloudflare challenge during session restore")
                    return await self._wait_for_manual_session()
                await asyncio.sleep(6)  # SPA hydration
                # Re-check after hydration sleep: Cloudflare Turnstile often swaps
                # the DOM in-place seconds after an initial HTTP 200 response.
                if await self._detect_cloudflare_block("session restore"):
                    self._trip_block(self.login_failure or "Cloudflare challenge during session restore")
                    return await self._wait_for_manual_session()
                if "/auth/" in self.page.url:
                    # Verify the restored session has the feed query id.
                    # The persisted state is saved right after login redirect,
                    # before the SPA writes user_query_id. If it's missing, the
                    # restored session is unusable and we must do a fresh login.
                    qid = await self.page.evaluate("() => localStorage.getItem('user_query_id')")
                    if qid and str(qid) not in ("0", "null", ""):
                        self.is_logged_in = True
                        logger.info("Tender247 session restored from storage_state")
                        return True
                    logger.info("Restored Tender247 session missing user_query_id — clearing and doing fresh login")
                    await self._clear_browser_state()

            # 2. Fresh login via homepage modal — stop immediately on block/timeout (no retries)
            try:
                resp = await self.page.goto(
                    self.base_url,
                    wait_until="domcontentloaded",
                    timeout=_PAGE_LOAD_TIMEOUT,
                )
            except Exception as e:
                self._trip_block(f"homepage load timeout: {type(e).__name__}: {e}")
                return await self._wait_for_manual_session()
            if await self._detect_cloudflare_block("homepage load", response=resp):
                self._trip_block(self.login_failure or "Cloudflare challenge on homepage load")
                return await self._wait_for_manual_session()

            # 3. Click "Log in" / "Sign in" button — probe in short slices, abort immediately on block
            login_outcome = await self._click_login_trigger()
            if login_outcome == "cloudflare":
                self._trip_block(self.login_failure or "Cloudflare challenge during homepage login")
                return await self._wait_for_manual_session()
            if login_outcome != "clicked":
                return await self._wait_for_manual_session()

            # 4. Fill email and password, submit
            email_box = self.page.locator("input[name='emailId']")
            await email_box.wait_for(state="visible", timeout=_LOGIN_ACTION_TIMEOUT)
            await email_box.fill(self.email)
            await self.page.fill("input[type='password']", self.password)
            await self.page.get_by_role("button", name="SUBMIT").first.click(timeout=_LOGIN_ACTION_TIMEOUT)
            redirected = True
            try:
                await self.page.wait_for_url("**/auth/**", timeout=_LOGIN_ACTION_TIMEOUT)
            except Exception:
                redirected = False

            if "/auth/" in self.page.url:
                return await self._complete_login_session()

            if not redirected:
                self._trip_block("login timeout waiting for /auth redirect after SUBMIT")
            else:
                self.login_failure = f"landed on {self.page.url} instead of /auth"
                logger.error(
                    "Failed to login to Tender247 (%s). Credentials are only one "
                    "possible cause — check the login duration in this log before "
                    "assuming they are wrong.", self.login_failure
                )
            return await self._wait_for_manual_session()
        except Exception as e:
            self._trip_block(f"login error: {type(e).__name__}: {e}")
            return False

    async def _wait_for_feed_ready(self, timeout_s: int = 30) -> None:
        """Wait until the SPA has materialized the subscription feed context.

        The search API scopes results by localStorage 'user_query_id' (the
        subscription query). Right after a FRESH login that key is not yet
        set — the SPA writes it when the dashboard finishes loading — and a
        search sent with user_email_service_query_id=0 returns Success=true
        with an EMPTY feed (21-09-2026: fresh login succeeded, the scrape got
        0 rows and looked like a quiet day; the same session restored later
        returned 100). Poll for the key instead of sleeping a fixed guess, and
        fail loudly if it never appears — an empty feed must not be
        indistinguishable from a broken one.
        """
        for _ in range(timeout_s * 2):
            try:
                qid = await self.page.evaluate("() => localStorage.getItem('user_query_id')")
            except Exception:
                qid = None
            if qid and str(qid) not in ("0", "null", ""):
                return
            await asyncio.sleep(0.5)
        raise RuntimeError(
            "Tender247 feed not ready: localStorage 'user_query_id' missing "
            f"{timeout_s}s after login — the SPA never materialized the "
            "subscription query, so a search now would silently return an "
            "empty feed"
        )

    async def scrape_tenders(self, keywords: List[str] = None, days_back: int = 1) -> List[RawTender]:
        """Query the subscription feed once, falling back to capped keyword calls only if full (100 rows)."""
        if not self.wait_for_manual_login:
            existing_block = is_blocked(self.source_name, self.block_state_file)
            if existing_block:
                reason = format_block_reason(existing_block)
                logger.warning("Skipping %s web scrape (%s)", self.source_name, reason)
                raise SourceBlockedError(reason, block_info=existing_block, status="skipped_cooldown")

        if not self.is_logged_in and not await self.login():
            if self.blocked_info is not None:
                status = "skipped_cooldown" if self._was_skipped_cooldown else "blocked"
                raise SourceBlockedError(
                    self.login_failure or format_block_reason(self.blocked_info),
                    block_info=self.blocked_info,
                    status=status,
                )
            detail = f": {self.login_failure}" if self.login_failure else " — the connector log has the precise error"
            raise RuntimeError(f"Tender247 login failed{detail}")

        # make sure we're on an /auth page so localStorage + relative fetch work
        if "/auth/" not in self.page.url:
            await self.page.goto(f"{self.base_url}/auth/tender", wait_until="domcontentloaded")
            await asyncio.sleep(6)

        await self._wait_for_feed_ready()

        tenders: List[RawTender] = []
        seen = set()
        errors: List[str] = []
        keyword_list = list(keywords or [])
        active_keywords = [""]
        idx = 0
        while idx < len(active_keywords):
            keyword = active_keywords[idx]
            idx += 1
            try:
                res = await self.page.evaluate(
                    _SEARCH_JS, {"searchText": keyword, "perPage": _FULL_FEED_PAGE_SIZE}
                )
                status_code = res.get("status")
                if status_code in _BLOCK_HTTP_STATUSES:
                    info = self._trip_block(f"Tender247 API HTTP {status_code} for '{keyword}'")
                    raise SourceBlockedError(format_block_reason(info), block_info=info, status="blocked")
                if status_code != 200:
                    err = f"Tender247 API error for '{keyword}': HTTP {status_code or 'unknown'}"
                    errors.append(err)
                    logger.error(err)
                    continue
                if not res.get("success"):
                    err = f"Tender247 API returned unsuccessful for '{keyword}'"
                    errors.append(err)
                    logger.error(err)
                    continue
                rows = res.get("data", [])
                for it in rows:
                    tid = str(it.get("tender_id"))
                    if tid in seen:
                        continue
                    seen.add(tid)
                    tesd = it.get("submission_enddate") or ""
                    url = f"{self.base_url}/auth/tender/{tid}/{it.get('security_code')}"
                    if tesd:
                        url += f"?tesd={tesd}"
                    brief = (it.get("requirement_workbrief") or "").strip()
                    tenders.append(RawTender(
                        title=brief[:300] or "Unknown",
                        description=brief,
                        tender_reference=it.get("tender_number") or tid,
                        value=str(it.get("estimatedcost") or "") or None,
                        deadline=tesd or None,
                        issuing_authority=it.get("organization_name"),
                        location=it.get("site_location"),
                        url=url,
                        source=self.source_name,
                        search_term=keyword or "(daily feed)",
                        scraped_at=datetime.utcnow().isoformat(),
                    ))
                if keyword == "" and len(rows) >= _FULL_FEED_PAGE_SIZE and keyword_list:
                    logger.info(
                        "Tender247: unfiltered feed returned %d rows (full page), querying %d fallback keywords",
                        len(rows),
                        min(len(keyword_list), _MAX_FALLBACK_KEYWORDS),
                    )
                    active_keywords.extend(keyword_list[:_MAX_FALLBACK_KEYWORDS])
                if idx < len(active_keywords):
                    await asyncio.sleep(random.uniform(2.0, 4.0))  # paced jittered delay to reduce WAF fingerprinting
            except SourceBlockedError:
                raise
            except Exception as e:
                err = f"Tender247 search '{keyword}' failed: {e}"
                errors.append(err)
                logger.error(err)
        if errors:
            logger.info("Tender247 scan completed with %d errors: %s", len(errors), "; ".join(errors[:3]))
        else:
            clear(self.source_name, self.block_state_file)
        logger.info(f"Scraped {len(tenders)} unique tenders from Tender247")
        return tenders

    async def download_documents(self, tender_id: str, tender_url: str) -> List[TenderDocument]:
        # TODO(probe): document endpoints not yet mapped; detail page has doc links
        # behind doc_uploaded flag. Classifier works off workbrief meanwhile.
        return []

    async def close(self):
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()
        self.playwright = None
        self.browser = None
        logger.info("Tender247 connector closed")
