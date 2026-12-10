"""
SEPLE Tender Scheduler — Daily Scan
Main orchestration script that runs the full pipeline: Scrape -> Extract -> Classify -> Save -> Alert
Can be run via cron or triggered manually.
"""
import os
import asyncio
import logging
from datetime import datetime
from pathlib import Path

from config.tools import playwright_config
from database import repository
from database.models import Tender, TenderStatus, FitLabel, Notification, NotificationType
from connectors import (
    EmailParserConnector,
    GeMConnector,
    Tender247Connector,
    TenderTigerConnector,
    WebDiscoveryConnector,
)
from connectors.block_guard import SourceBlockedError, format_block_reason, is_blocked
from connectors.scrape_chain import scrape_page
from processor import FieldExtractor, TenderClassifier, Deduplicator, EligibilityChecker
from config.keywords import SEARCH_KEYWORDS
from notifier.slack_alert import SlackAlerter
from notifier.teams_alert import TeamsAlerter
from notifier.email_digest import EmailDigestSender
from notifier.alert_rules import AlertRulesEngine

logger = logging.getLogger(__name__)

KNOWN_SOURCES = ("TenderTiger", "Tender247", "GeM", "WebSearch")
_TENDER247_MODES = frozenset({"auto", "email_only", "web_only"})


def _tender247_mode() -> str:
    mode = (os.getenv("TENDER247_MODE") or "auto").strip().lower()
    if mode not in _TENDER247_MODES:
        logger.warning("Invalid TENDER247_MODE=%r; defaulting to 'auto'", mode)
        return "auto"
    return mode


def _tender247_block_state_path() -> Path:
    return Path(playwright_config.session_dir) / "block_guard.json"

class ScannerOrchestrator:
    
    def __init__(self):
        self.extractor = FieldExtractor()
        self.classifier = TenderClassifier()
        self.slack = SlackAlerter()
        self.teams = TeamsAlerter()
        self.email = EmailDigestSender()
        self.keywords = SEARCH_KEYWORDS
        # Reset per run; defined here so _process_raw works when called directly.
        self._web_gate_drops = 0
        # SCAN_SOURCES=GeM,Tender247 limits the run to those sources. Empty (the
        # default) scans everything. TenderTiger alone returns ~2700 raw rows,
        # each costing an LLM classification call, so a targeted re-scan of one
        # source is otherwise unaffordable.
        selected = os.getenv("SCAN_SOURCES", "").strip()
        self.sources = {s.strip().lower() for s in selected.split(",") if s.strip()}
        if self.sources:
            known = {name.lower() for name in KNOWN_SOURCES}
            missing = [name for name in KNOWN_SOURCES if name.lower() not in self.sources]
            unknown = sorted(self.sources - known)
            if missing:
                logger.warning(
                    "SCAN_SOURCES=%r excludes %s; those sources will not be scanned",
                    selected,
                    ", ".join(missing),
                )
            if unknown:
                logger.warning(
                    "SCAN_SOURCES=%r contains unknown sources: %s",
                    selected,
                    ", ".join(unknown),
                )

    def _enabled(self, source: str) -> bool:
        if not self.sources:
            return True
        if source.lower() in self.sources:
            return True
        logger.info("Skipping %s (not in SCAN_SOURCES)", source)
        return False

    async def _scan_tender247(self, run_id) -> list:
        """Run Tender247 email-first, falling back to cooldown-guarded web scrape."""
        mode = _tender247_mode()
        if mode in ("auto", "email_only"):
            if EmailParserConnector._imap_config() is not None:
                try:
                    email_found = await EmailParserConnector(source_name="Tender247").scrape_tenders()
                except Exception as email_err:
                    logger.warning("Tender247 IMAP email read failed: %s", email_err)
                    email_found = []
                if email_found:
                    logger.info("Tender247: recovered %d tenders via IMAP email alerts", len(email_found))
                    await repository.complete_scrape_run(
                        run_id, tenders_found=len(email_found), status="completed",
                    )
                    return email_found
            if mode == "email_only":
                logger.info("Tender247: TENDER247_MODE=email_only and no alerts found; skipping web scrape")
                await repository.complete_scrape_run(
                    run_id, tenders_found=0, status="success_no_results",
                )
                return []

        blocked = is_blocked("Tender247", _tender247_block_state_path())
        if blocked:
            reason = format_block_reason(blocked)
            logger.warning("Skipping Tender247 web scrape (%s)", reason)
            await repository.complete_scrape_run(
                run_id, tenders_found=0, status="skipped_cooldown", error=reason,
            )
            return []

        connector = Tender247Connector()
        try:
            found = await connector.scrape_tenders(self.keywords)
            if len(found) == 0:
                logger.info("Tender247 scrape completed: successful but found 0 tenders")
                await repository.complete_scrape_run(
                    run_id, tenders_found=0, status="success_no_results",
                )
            else:
                logger.info("Tender247 scrape completed: found %d tenders", len(found))
                await repository.complete_scrape_run(
                    run_id, tenders_found=len(found), status="completed",
                )
            return found
        except SourceBlockedError as block_err:
            logger.warning("Tender247 %s: %s", block_err.status, block_err)
            await repository.complete_scrape_run(
                run_id, tenders_found=0, status=block_err.status, error=str(block_err),
            )
            return []
        except Exception as e:
            logger.error("Tender247 scan failed: %s", e)
            await repository.complete_scrape_run(run_id, error=str(e))
            return []
        finally:
            await connector.close()

    async def run_daily_scan(self):
        """Run the full daily scan pipeline. Returns relevant (digest-worthy) tenders."""
        logger.info("Starting Daily Tender Scan Pipeline")

        # 1. Scrape Tenders. Each source is isolated: one failing scraper is
        # recorded on its own scrape run and never aborts the others.
        raw_tenders = []

        connectors = (
            ("TenderTiger", TenderTigerConnector),
            ("Tender247", Tender247Connector),
            # GeM: direct Playwright scrape of bidplus.gem.gov.in, no login
            ("GeM", GeMConnector),
            # Open-web discovery — dept/PSU/bank/newspaper sites the
            # aggregators miss (PRD §5). Recall-first; dedup drops overlaps.
            ("WebSearch", WebDiscoveryConnector),
        )

        for name, factory in connectors:
            if not self._enabled(name):
                continue
            run_id = await repository.start_scrape_run(name, self.keywords)
            if name == "Tender247":
                raw_tenders.extend(await self._scan_tender247(run_id))
                continue
            connector = factory()
            try:
                found = await connector.scrape_tenders(self.keywords)
                raw_tenders.extend(found)
                if len(found) == 0:
                    logger.info("%s scrape completed: successful but found 0 tenders", name)
                    await repository.complete_scrape_run(
                        run_id, tenders_found=0, status="success_no_results",
                    )
                else:
                    logger.info("%s scrape completed: found %d tenders", name, len(found))
                    await repository.complete_scrape_run(
                        run_id, tenders_found=len(found), status="completed",
                    )
            except Exception as e:
                logger.error("%s scan failed: %s", name, e)
                await repository.complete_scrape_run(run_id, error=str(e))
            finally:
                await connector.close()

        logger.info(f"Total raw tenders scraped: {len(raw_tenders)}")
        
        new_tenders_today = []
        self._web_gate_drops = 0

        # 2. Process and Classify — one bad row must never discard the batch.
        for raw in raw_tenders:
            try:
                tender = await self._process_raw(raw)
            except Exception:
                logger.exception("Failed to process tender: %s", getattr(raw, "title", "?"))
                continue
            if tender is not None:
                new_tenders_today.append(tender)

        # The web gate can legitimately reject every candidate, and a source that
        # quietly stores nothing has already cost this project days of
        # misdiagnosis. Say so out loud.
        web_found = sum(1 for r in raw_tenders if r.source in ("WebDiscovery", "WebSearch"))
        if web_found and self._web_gate_drops >= web_found:
            logger.warning(
                "WebSearch: all %d candidates were dropped for having no deadline "
                "and no tender reference. If this repeats, suspect the scrape chain "
                "failing to read the pages rather than the pages being listings.",
                web_found,
            )
        elif self._web_gate_drops:
            logger.info(
                "WebSearch: %d of %d candidates dropped by the deadline gate",
                self._web_gate_drops, web_found,
            )

        # 4. Return digest-worthy tenders for callers that need the current
        # batch. Delivery uses the durable notifications queue above so a
        # service restart or one-shot cron invocation cannot lose weekend finds.
        relevant = [t for t in new_tenders_today if t.fit_classification in (FitLabel.STRONG_FIT, FitLabel.POTENTIAL_FIT)]

        logger.info("Daily Tender Scan Pipeline Complete (%d relevant)", len(relevant))
        return relevant

    async def _process_raw(self, raw) -> Tender | None:
        """Dedup, classify, persist, and instant-alert a single raw tender.

        Returns the stored Tender, or None if it was a duplicate. Raises on
        unexpected failure so the caller can skip just this one row.
        """
        fingerprint = Deduplicator.generate_fingerprint(raw)

        deadline = FieldExtractor.parse_datetime(raw.deadline)
        if raw.deadline and deadline is None:
            # A silently dropped deadline is what let alerts fire on closed
            # tenders — surface the raw text so the format can be added.
            logger.warning("Unparsed %s deadline: %r", raw.source, raw.deadline)

        existing = await repository.find_by_fingerprint(fingerprint)

        # Web-discovered rows carry only a search snippet — pull the full page
        # text via the scrape chain (Firecrawl→context.dev→Zyte) so the
        # classifier and extractor see the real scope, not just the title.
        #
        # This runs BEFORE the duplicate check on purpose. A row stored before
        # its portal's closing-date label matched DEADLINE_PATTERN keeps a NULL
        # deadline forever otherwise: the duplicate path below never scraped, so
        # patch_missing_fields() was always handed parse(raw.deadline) — NULL for
        # every web row. That is how the BHEL notice closing 29-02-2024 sat on a
        # 2026 board as an undated row whose freshly-discovered created_at kept it
        # inside the staleness window. A row that already has a deadline skips the
        # fetch, so a stable corpus costs one request per still-undated row per
        # scan rather than one per row.
        doc_text = None
        if (raw.source in ("WebDiscovery", "WebSearch") and raw.url
                and deadline is None
                and (existing is None or not existing.get("deadline"))):
            doc_text = await asyncio.to_thread(lambda: scrape_page(raw.url)["markdown"]) or None

        extracted = self.extractor.extract_all(doc_text or raw.description or raw.title)

        # Web-discovered rows have no deadline field of their own, so fall back to
        # whatever the fetched page states. Without this the extractor's deadline
        # was computed and thrown away, and every WebSearch row stored a NULL.
        if deadline is None:
            deadline = FieldExtractor.parse_datetime(extracted.get("deadline"))

        if existing:
            # Backfilled only: patch_missing_fields COALESCEs, so a deadline the
            # pipeline already recorded is never overwritten here.
            await repository.patch_missing_fields(
                fingerprint,
                deadline=deadline,
                category=raw.category,
                location=raw.location,
            )
            logger.debug(f"Skipping duplicate tender: {raw.title}")
            return None

        # Closed tenders are never stored (sync_expired_tenders deletes them),
        # so a stated past deadline is dropped here before it costs an LLM call.
        if deadline is not None and AlertRulesEngine._is_expired(deadline):
            logger.info("Dropping expired tender (deadline %s): %s", deadline, raw.title)
            return None

        # Proxy publication date from archive-style URLs (.../230220241747/…).
        # Without it, an old upload that states no dates looks fresh forever.
        publication_date = FieldExtractor.parse_date(raw.publication_date)
        if publication_date is None and raw.source in ("WebDiscovery", "WebSearch"):
            url_date = FieldExtractor.parse_url_date(raw.url)
            if url_date is not None:
                publication_date = url_date.date()
                logger.info("URL-embedded publication date %s for %s", publication_date, raw.url)

        # A tender notice says when bids close. An index page, a product listing,
        # a staff page or a news article about a tender does not — and after the
        # URL filter those are still most of what a web search returns. Gate on
        # the evidence rather than on the shape of the URL: guessing from the URL
        # is an arms race, and this is the check that actually holds.
        # Placed before classify() so a rejected page costs no LLM call.
        if raw.source in ("WebDiscovery", "WebSearch") and deadline is None and not (
            raw.tender_reference or extracted.get("gem_ref") or extracted.get("cppp_ref")
        ):
            self._web_gate_drops += 1
            logger.info(
                "Dropping web result with no deadline and no tender reference: %s",
                raw.url,
            )
            return None

        # Classify via LLM (falls back to regex if no provider/credit).
        analysis = await self.classifier.classify(raw, document_text=doc_text)

        # LLM-stated date recovery. The classifier schema
        # (skills/tender-intelligence/SKILL.md) asks the model to restate the
        # submission deadline and publication date it sees, but the response
        # parser used to throw those two fields away — a row the portal field
        # and the regex both missed kept a NULL deadline, and the 30-day
        # staleness grace then presented an ancient notice as live (the
        # Bolangir cash-van tender, closed March 2024, surfaced Sept 2026).
        # Only an otherwise-undated field is touched, and the stated text goes
        # through the same parse guards — "Not stated" or a hallucinated
        # dateless string parses to None and changes nothing. The existing
        # is_stale check below still decides whether the row is closed; the
        # model supplies a date, never a verdict.
        stated = analysis.raw_analysis or {}
        if deadline is None:
            recovered = FieldExtractor.parse_datetime(
                str(stated.get("submission_deadline") or "")
            )
            if recovered is not None:
                deadline = recovered
                logger.info(
                    "Recovered deadline %s for %s from the LLM restatement %r",
                    recovered, raw.title, stated.get("submission_deadline"),
                )
        if publication_date is None:
            stated_pub = FieldExtractor.parse_date(
                str(stated.get("publication_date") or "")
            )
            if stated_pub is not None:
                publication_date = stated_pub
                logger.info(
                    "Recovered publication date %s for %s from the LLM restatement %r",
                    stated_pub, raw.title, stated.get("publication_date"),
                )

        # If neither regex extraction on the fetched page nor the LLM reading
        # the page could identify a submission deadline for a web search hit,
        # reject it before persisting so index pages, homepages, and news items
        # referencing a tender ID never sit on the active board undated.
        if raw.source in ("WebDiscovery", "WebSearch") and deadline is None:
            self._web_gate_drops += 1
            logger.info(
                "Dropping web result with no deadline after LLM recovery: %s",
                raw.url,
            )
            return None

        if analysis.eligibility_assessment:
            analysis.eligibility_assessment = EligibilityChecker.evaluate(analysis.eligibility_assessment)

        tender = Tender(
            fingerprint=fingerprint,
            tender_reference=raw.tender_reference or extracted.get("gem_ref") or extracted.get("cppp_ref"),
            title=raw.title,
            description=raw.description,
            scope_summary=analysis.scope_summary,
            category=raw.category or (analysis.matched_categories[0] if analysis.matched_categories else None),
            product_categories=analysis.matched_categories,
            tender_type="SITC",  # Default or extract
            value_raw=raw.value or extracted.get("value"),
            value_inr=FieldExtractor.parse_indian_currency(raw.value or extracted.get("value")),
            emd_amount=extracted.get("emd"),
            tender_fee=extracted.get("fee"),
            deadline=deadline,
            publication_date=publication_date,
            issuing_authority=raw.issuing_authority,
            location=raw.location,
            source_id=await repository.get_source_id(raw.source),
            source_name=raw.source,
            source_url=raw.url,
            fit_classification=analysis.fit_classification,
            confidence=analysis.confidence,
            matched_keywords=analysis.matched_keywords,
            matched_categories=analysis.matched_categories,
            matching_rationale=analysis.matching_rationale,
            eligibility_status=analysis.eligibility_assessment.eligibility_status if analysis.eligibility_assessment else None,
            eligibility_gaps=analysis.eligibility_assessment.eligibility_gaps if analysis.eligibility_assessment else [],
            scraped_at=datetime.utcnow(),
        )

        # The classifier judges scope; the clock decides whether the
        # procurement is still open. Store a provably expired/stale tender as
        # closed immediately — an ancient notice must never appear on the
        # active board even once, let alone wait for sync_expired_tenders.
        if AlertRulesEngine.is_stale(tender):
            tender.status = TenderStatus.CLOSED
            logger.info("Storing expired/stale tender as closed: %s", tender.title)

        tender_id = await repository.upsert_tender(tender)
        tender.id = tender_id
        analysis.tender_id = tender_id
        await repository.save_analysis(analysis)

        if tender.fit_classification in (FitLabel.STRONG_FIT, FitLabel.POTENTIAL_FIT):
            # An expired deadline or a stale no-deadline row must not reach the
            # digest even though it classified well — the classifier judges
            # scope, not whether the procurement is still open.
            if AlertRulesEngine.is_stale(tender):
                logger.info("Skipping digest for expired/stale tender: %s", tender.title)
            else:
                await repository.queue_digest_tender(tender_id)

        # 3. Instant Alerts
        should_alert, reason = AlertRulesEngine.evaluate(tender)
        if should_alert:
            slack_success = await self.slack.send_instant_alert(tender, reason)
            teams_success = await self.teams.send_instant_alert(tender, reason)
            if slack_success or teams_success:
                tender.instant_alert_sent = True

        return tender


if __name__ == "__main__":
    # For manual testing
    import sys
    from dotenv import load_dotenv
    load_dotenv()
    
    async def _once():
        await repository.init_schema()
        orchestrator = ScannerOrchestrator()
        relevant = await orchestrator.run_daily_scan()
        if relevant:
            await orchestrator.email.send_digest(relevant)

    asyncio.run(_once())
