"""
SEPLE Tender Database — Repository (CRUD + Audit)
All database operations with automatic audit logging.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from .db import get_connection, init_schema  # re-export: scheduler calls repository.init_schema
from .models import (
    AuditEntry, FitLabel, Milestone, MilestoneType, Notification,
    NotificationType, ScrapeRun, Tender, TenderAnalysis,
    TenderDocument, TenderStatus, UserFeedback,
)

logger = logging.getLogger(__name__)

# A tender whose deadline is unstated is treated as live only for this long.
# Indian government tenders almost never stay open beyond ~45 days, and web
# discovery used to bank ancient notices forever because a NULL deadline
# exempted them from every expiry check (1,670 WebSearch rows, all stale).
STALE_DAYS = 30

# Web discovery gets a shorter grace. A portal row with no deadline is at
# least a real notice whose date the parser missed; an undated web-search row
# is usually an index page, an EOI, or a social post — 105 of them sat on the
# board at once, every one from WebSearch, none biddable — and a week is long
# enough for the duplicate-path backfill to find a date if one exists.
WEB_STALE_DAYS = 7
WEB_SOURCES = ("WebSearch", "WebDiscovery")

# A scrape run stuck in 'running' longer than this is treated as failed
# (process killed, container restart). A full scan cycle is ~45 min; 2 h is a
# safe margin so a slow-but-alive run is never reaped.
RUN_STUCK_AFTER = timedelta(hours=2)

# The staleness cutoff for a row: NOW() minus that row's source-specific
# grace. Resolved per row through a scalar subquery so every query that
# embeds it — the board, the detail view, the auto-close, the digest — agrees
# without each having to join sources. Requires the tenders table to be
# aliased ``t``.
_STALE_CUTOFF_SQL = (
    "NOW() - make_interval(days => COALESCE("
    "(SELECT CASE WHEN src.name IN ({web_sources}) THEN {web_days} ELSE {days} END "
    "FROM sources src WHERE src.id = t.source_id), {days}))"
).format(
    web_sources=", ".join(f"'{s}'" for s in WEB_SOURCES),
    web_days=WEB_STALE_DAYS,
    days=STALE_DAYS,
)

# The dashboard's "closing soon" window. Mirrors AlertRulesEngine's
# SHORT_DEADLINE_DAYS so the board's urgent view and the short-deadline
# instant alert agree on what "close to closing" means; bump both together.
CLOSING_SOON_DAYS = 5

# The active-board expiry filter. A tender is live when it closes in the
# future, or when it states no deadline and was published/created recently.
# Applied UNCONDITIONALLY by list_tenders() — expired/stale rows never reach
# the board, in the default view or any toggle — and reused by
# sync_expired_tenders() so the view and the auto-close can never disagree
# about what "stale" means.
_ACTIVE_FRESHNESS_SQL = f"""(
    (t.deadline IS NOT NULL AND t.deadline >= NOW())
    OR (t.deadline IS NULL
        AND COALESCE(t.publication_date::timestamp, t.created_at) >= {_STALE_CUTOFF_SQL})
)"""

_IS_EXPIRED_SQL = f"""(
    (t.deadline IS NOT NULL AND t.deadline < NOW())
    OR (t.deadline IS NULL
        AND COALESCE(t.publication_date::timestamp, t.created_at) < {_STALE_CUTOFF_SQL})
)"""

# The "closing soon" toggle: live tenders inside the closing window. The
# lower bound keeps a tender that just closed out of this view — the clock
# moves it to expired the same instant it leaves the window.
_CLOSING_SOON_SQL = f"""(
    t.deadline IS NOT NULL
    AND t.deadline >= NOW()
    AND t.deadline < NOW() + INTERVAL '{CLOSING_SOON_DAYS} days'
)"""


def _rows_affected(command_tag: Optional[str]) -> int:
    """Row count from an asyncpg command tag such as ``"UPDATE 7"``.

    conn.fetchval() is the wrong tool for a bare UPDATE: with no RETURNING
    clause the statement produces no result rows, so it returns None and the
    count silently reads 0 — sync_expired_tenders() logged "closed 0" in the
    same breath as it closed rows, and the cleanup script printed
    "Applied: {'closed_past_deadline': 0}" right after a real close.
    """
    if not command_tag:
        return 0
    try:
        return int(command_tag.rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        return 0


# ─── Audit Helper ──────────────────────────────────────────

async def _audit(
    conn,
    action: str,
    entity_type: str = None,
    entity_id: UUID = None,
    details: dict = None,
    performed_by: str = "system",
):
    """Insert an audit log entry."""
    await conn.execute(
        """
        INSERT INTO audit_log (action, entity_type, entity_id, details, performed_by)
        VALUES ($1, $2, $3, $4::jsonb, $5)
        """,
        action,
        entity_type,
        entity_id,
        json.dumps(details) if details else None,
        performed_by,
    )


# ─── Tender CRUD ───────────────────────────────────────────

async def upsert_tender(tender: Tender) -> UUID:
    """Insert a new tender or update if fingerprint exists. Returns tender ID."""
    async with get_connection() as conn:
        # Check if fingerprint exists
        existing = await conn.fetchrow(
            "SELECT id FROM tenders WHERE fingerprint = $1",
            tender.fingerprint,
        )

        if existing:
            tender_id = existing["id"]
            await conn.execute(
                """
                UPDATE tenders SET
                    title = $2, description = $3, tender_reference = $4,
                    value_raw = $5, value_inr = $6, deadline = $7,
                    issuing_authority = $8, location = $9, source_url = $10,
                    category = COALESCE($11, category),
                    updated_at = NOW()
                WHERE id = $1
                """,
                tender_id, tender.title, tender.description,
                tender.tender_reference, tender.value_raw, tender.value_inr,
                tender.deadline, tender.issuing_authority, tender.location,
                tender.source_url, tender.category,
            )
            await _audit(conn, "update_tender", "tender", tender_id,
                         {"fingerprint": tender.fingerprint, "title": tender.title})
            return tender_id
        else:
            tender_id = await conn.fetchval(
                """
                INSERT INTO tenders (
                    fingerprint, tender_reference, title, description, scope_summary,
                    category, product_categories, tender_type,
                    value_raw, value_inr, emd_amount, tender_fee,
                    deadline, publication_date, issuing_authority, location,
                    source_id, source_url, status,
                    fit_classification, confidence,
                    matched_keywords, matched_categories, matching_rationale,
                    eligibility_status, eligibility_gaps,
                    pre_bid_meeting, site_visit, clarification_deadline,
                    kavach_routing, scraped_at
                ) VALUES (
                    $1, $2, $3, $4, $5,
                    $6, $7, $8,
                    $9, $10, $11, $12,
                    $13, $14, $15, $16,
                    $17, $18, $19,
                    $20, $21,
                    $22, $23, $24,
                    $25, $26,
                    $27, $28, $29,
                    $30, $31
                ) RETURNING id
                """,
                tender.fingerprint, tender.tender_reference, tender.title,
                tender.description, tender.scope_summary,
                tender.category, tender.product_categories, tender.tender_type,
                tender.value_raw, tender.value_inr, tender.emd_amount, tender.tender_fee,
                tender.deadline, tender.publication_date, tender.issuing_authority,
                tender.location, tender.source_id, tender.source_url,
                tender.status.value if tender.status else "new",
                tender.fit_classification.value if tender.fit_classification else None,
                tender.confidence.value if tender.confidence else None,
                tender.matched_keywords, tender.matched_categories,
                tender.matching_rationale,
                tender.eligibility_status, tender.eligibility_gaps,
                json.dumps(tender.pre_bid_meeting.model_dump()) if tender.pre_bid_meeting else None,
                json.dumps(tender.site_visit.model_dump()) if tender.site_visit else None,
                tender.clarification_deadline,
                tender.kavach_routing, tender.scraped_at,
            )
            await _audit(conn, "create_tender", "tender", tender_id,
                         {"fingerprint": tender.fingerprint, "title": tender.title})
            return tender_id


async def get_tender(tender_id: UUID) -> Optional[dict]:
    """Get a single tender by ID."""
    async with get_connection() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT t.*, s.name AS source_name,
                   {_IS_EXPIRED_SQL} AS is_expired,
                   latest.analysis_model,
                   latest.uncertainty_notes,
                   latest.confidence AS analysis_confidence,
                   latest.analyzed_at
            FROM tenders t
            LEFT JOIN sources s ON t.source_id = s.id
            LEFT JOIN LATERAL (
                SELECT analysis_model, uncertainty_notes, confidence, analyzed_at
                FROM tender_analysis
                WHERE tender_id = t.id
                ORDER BY analyzed_at DESC
                LIMIT 1
            ) latest ON TRUE
            WHERE t.id = $1
            """,
            tender_id,
        )
        return dict(row) if row else None


async def find_by_fingerprint(fingerprint: str) -> Optional[dict]:
    """Find a tender by its dedup fingerprint."""
    async with get_connection() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM tenders WHERE fingerprint = $1", fingerprint
        )
        return dict(row) if row else None


async def patch_missing_fields(
    fingerprint: str,
    deadline: Optional[datetime] = None,
    category: Optional[str] = None,
    location: Optional[str] = None,
) -> bool:
    """Fill nullable scrape fields for an existing tender without overwriting.

    Parameters carry explicit casts: `$2 IS NOT NULL` alone gives Postgres
    nothing to infer from, and asyncpg fails to prepare the statement.
    """
    async with get_connection() as conn:
        result = await conn.execute(
            """
            UPDATE tenders
            SET deadline = COALESCE(deadline, $2::timestamptz),
                category = COALESCE(category, $3::text),
                location = COALESCE(location, $4::text),
                updated_at = CASE
                    WHEN (deadline IS NULL AND $2::timestamptz IS NOT NULL)
                      OR (category IS NULL AND $3::text IS NOT NULL)
                      OR (location IS NULL AND $4::text IS NOT NULL)
                    THEN NOW()
                    ELSE updated_at
                END
            WHERE fingerprint = $1
              AND ((deadline IS NULL AND $2::timestamptz IS NOT NULL)
                OR (category IS NULL AND $3::text IS NOT NULL)
                OR (location IS NULL AND $4::text IS NOT NULL))
            """,
            fingerprint,
            deadline,
            category,
            location,
        )
        return result.endswith(" 1")


async def list_tenders(
    status: Optional[TenderStatus] = None,
    fit: Optional[FitLabel] = None,
    source_name: Optional[str] = None,
    category: Optional[str] = None,
    min_value: Optional[float] = None,
    q: Optional[str] = None,
    closing_soon: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """List tenders with optional filters, newest first.

    This is always the ACTIVE board: a tender whose deadline has passed is
    expired, and a tender with no deadline is stale once it is older than
    STALE_DAYS — both are hidden in EVERY view. There is no flag that lifts
    this any more: the old include_expired switch turned the endpoint into a
    full-history dump and flooded the dashboard with years-old notices. The
    is_expired flag is still computed per row for badging and detail views.

    closing_soon=True narrows the board to live tenders inside the
    CLOSING_SOON_DAYS window — the urgent "closing date is near" view. It
    replaces the terminal-status filter rather than stacking on it: a triaged
    row closing tomorrow is still biddable and belongs in this view.
    """
    conditions = []
    params = []
    idx = 1

    # Expiry filtering is unconditional — no caller can opt out of it.
    conditions.append(_ACTIVE_FRESHNESS_SQL)

    if closing_soon:
        conditions.append(_CLOSING_SOON_SQL)
    else:
        conditions.append(
            "t.status NOT IN ('closed', 'lost', 'ignored', 'disqualified')"
        )

    if status:
        conditions.append(f"t.status = ${idx}")
        params.append(status.value)
        idx += 1
    if fit:
        conditions.append(f"t.fit_classification = ${idx}")
        params.append(fit.value)
        idx += 1
    if source_name:
        conditions.append(f"s.name = ${idx}")
        params.append(source_name)
        idx += 1
    if category:
        conditions.append(f"${idx} = ANY(t.product_categories)")
        params.append(category)
        idx += 1
    if min_value is not None:
        conditions.append(f"t.value_inr >= ${idx}")
        params.append(min_value)
        idx += 1
    if q:
        conditions.append(
            f"""
            (
                to_tsvector('english', coalesce(t.title, '') || ' ' || coalesce(t.description, '')) @@ websearch_to_tsquery('english', ${idx})
                OR t.issuing_authority ILIKE ${idx + 1}
                OR t.category ILIKE ${idx + 1}
            )
            """
        )
        params.append(q)
        params.append(f"%{q}%")
        idx += 2

    where_clause = " AND ".join(conditions) if conditions else "TRUE"
    params.extend([limit, offset])

    query = f"""
        SELECT t.*, s.name as source_name,
               {_IS_EXPIRED_SQL} AS is_expired
        FROM tenders t
        LEFT JOIN sources s ON t.source_id = s.id
        WHERE {where_clause}
        ORDER BY t.created_at DESC
        LIMIT ${idx} OFFSET ${idx + 1}
    """

    async with get_connection() as conn:
        rows = await conn.fetch(query, *params)
        return [dict(r) for r in rows]


async def update_status(tender_id: UUID, status: TenderStatus, performed_by: str = "system"):
    """Update tender status with audit trail."""
    async with get_connection() as conn:
        old_row = await conn.fetchrow(
            "SELECT status FROM tenders WHERE id = $1", tender_id
        )
        old_status = old_row["status"] if old_row else None

        await conn.execute(
            "UPDATE tenders SET status = $1, updated_at = NOW() WHERE id = $2",
            status.value, tender_id,
        )
        await _audit(conn, "update_status", "tender", tender_id,
                     {"old_status": old_status, "new_status": status.value},
                     performed_by)


async def sync_expired_tenders() -> dict:
    """Auto-close, then delete, tenders the pipeline has already left behind.

    Two classes land here: rows whose stated deadline has passed, and rows
    that state no deadline and are older than STALE_DAYS (web discovery used
    to bank ancient notices forever on a NULL deadline — 1,670 rows, none
    biddable). Only rows still in 'new' are touched: a human triage decision
    (under_review/qualified/submitted/won/lost) is never overwritten by the
    clock. Idempotent — a second run finds nothing to do.

    Called on API startup and at both the start and the end of every
    scheduled scan cycle.
    """
    async with get_connection() as conn:
        past_deadline = _rows_affected(await conn.execute(
            """
            UPDATE tenders SET status = 'closed', updated_at = NOW()
            WHERE status = 'new' AND deadline IS NOT NULL AND deadline < NOW()
            """
        ))
        stale = _rows_affected(await conn.execute(
            f"""
            UPDATE tenders t SET status = 'closed', updated_at = NOW()
            WHERE t.status = 'new' AND t.deadline IS NULL
              AND COALESCE(t.publication_date::timestamp, t.created_at)
                    < {_STALE_CUTOFF_SQL}
            """
        ))
        # Closed tenders are not kept: the board, stats and alerts only ever
        # want live procurements (owner decision, 2026-12-10). Analyses,
        # milestones and documents cascade; notifications have no cascade.
        await conn.execute(
            "DELETE FROM notifications WHERE tender_id IN "
            "(SELECT id FROM tenders WHERE status = 'closed')"
        )
        deleted = _rows_affected(await conn.execute(
            "DELETE FROM tenders WHERE status = 'closed'"
        ))
    counts = {
        "closed_past_deadline": int(past_deadline),
        "closed_stale": int(stale),
        "deleted_closed": int(deleted),
    }
    if any(counts.values()):
        logger.info("sync_expired_tenders: %s", counts)
    return counts


async def set_tender_deadline(
    tender_id: UUID,
    deadline: datetime,
    performed_by: str = "system",
) -> bool:
    """Backfill a deadline for an existing tender (historical cleanup).

    Fills only when the stored deadline is NULL — never rewrites a date the
    pipeline already recorded.
    """
    async with get_connection() as conn:
        result = await conn.execute(
            """
            UPDATE tenders SET deadline = $2, updated_at = NOW()
            WHERE id = $1 AND deadline IS NULL
            """,
            tender_id, deadline,
        )
        updated = result.endswith(" 1")
        if updated:
            await _audit(conn, "backfill_deadline", "tender", tender_id,
                         {"deadline": deadline.isoformat()}, performed_by)
        return updated


async def set_tender_publication_date(
    tender_id: UUID,
    publication_date: date,
    performed_by: str = "system",
) -> bool:
    """Backfill a publication date for an existing tender.

    Mirror of set_tender_deadline for the staleness anchor: fills only when
    the stored publication date is NULL, so a recovered date can move a
    no-deadline row inside (or outside) the STALE_DAYS window without ever
    rewriting a date the pipeline already recorded.
    """
    async with get_connection() as conn:
        result = await conn.execute(
            """
            UPDATE tenders SET publication_date = $2, updated_at = NOW()
            WHERE id = $1 AND publication_date IS NULL
            """,
            tender_id, publication_date,
        )
        updated = result.endswith(" 1")
        if updated:
            await _audit(conn, "backfill_publication_date", "tender", tender_id,
                         {"publication_date": publication_date.isoformat()}, performed_by)
        return updated


async def find_undated_live_tenders() -> list[dict]:
    """Undated 'new' rows whose latest analysis restated dates.

    These are the rows the board shows on the staleness grace alone: no
    deadline to expire them, and a fresh created_at keeping them inside
    STALE_DAYS. The classifier schema already asks the model to restate the
    submission deadline and publication date it sees — for rows classified
    before that restatement was wired into ingest, the evidence sits in
    tender_analysis.raw_analysis waiting to be applied. Only rows with at
    least one stated value are returned; the caller parses them through the
    normal guards and hands the result to set_tender_deadline /
    set_tender_publication_date (both NULL-guarded) + sync_expired_tenders.
    """
    async with get_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT t.id, t.title, s.name AS source_name,
                   latest.raw_analysis->>'submission_deadline' AS stated_deadline,
                   latest.raw_analysis->>'publication_date' AS stated_publication_date
            FROM tenders t
            LEFT JOIN sources s ON t.source_id = s.id
            LEFT JOIN LATERAL (
                SELECT raw_analysis
                FROM tender_analysis
                WHERE tender_id = t.id
                ORDER BY analyzed_at DESC
                LIMIT 1
            ) latest ON TRUE
            WHERE t.status = 'new'
              AND t.deadline IS NULL
              AND (
                latest.raw_analysis->>'submission_deadline' IS NOT NULL
                OR latest.raw_analysis->>'publication_date' IS NOT NULL
              )
            ORDER BY t.created_at ASC
            """,
        )
        return [dict(r) for r in rows]


async def record_feedback(
    tender_id: UUID,
    feedback: UserFeedback,
    notes: Optional[str] = None,
    performed_by: str = "presales",
):
    """Record user feedback on a tender (F14)."""
    async with get_connection() as conn:
        await conn.execute(
            """
            UPDATE tenders SET
                user_feedback = $1, feedback_notes = $2,
                feedback_at = NOW(), updated_at = NOW()
            WHERE id = $3
            """,
            feedback.value, notes, tender_id,
        )
        await _audit(conn, "feedback", "tender", tender_id,
                     {"feedback": feedback.value, "notes": notes},
                     performed_by)


# ─── Analysis ──────────────────────────────────────────────

async def save_analysis(analysis: TenderAnalysis) -> UUID:
    """Save an AI analysis result for a tender."""
    async with get_connection() as conn:
        analysis_id = await conn.fetchval(
            """
            INSERT INTO tender_analysis (
                tender_id, fit_classification, confidence,
                matched_keywords, matched_categories, matching_rationale,
                scope_summary, key_requirements,
                eligibility_assessment, mandatory_activities,
                uncertainty_notes, documents_reviewed,
                synopsis_md, raw_analysis, analysis_model
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8,
                $9::jsonb, $10::jsonb, $11, $12::jsonb,
                $13, $14::jsonb, $15
            ) RETURNING id
            """,
            analysis.tender_id,
            analysis.fit_classification.value if analysis.fit_classification else None,
            analysis.confidence.value if analysis.confidence else None,
            analysis.matched_keywords, analysis.matched_categories,
            analysis.matching_rationale,
            analysis.scope_summary, analysis.key_requirements,
            json.dumps(analysis.eligibility_assessment.model_dump()) if analysis.eligibility_assessment else None,
            json.dumps(analysis.mandatory_activities) if analysis.mandatory_activities else None,
            analysis.uncertainty_notes,
            json.dumps([d.model_dump() for d in analysis.documents_reviewed]) if analysis.documents_reviewed else None,
            analysis.synopsis_md,
            json.dumps(analysis.raw_analysis) if analysis.raw_analysis else None,
            analysis.analysis_model,
        )
        await _audit(conn, "analyze", "tender", analysis.tender_id,
                     {"analysis_id": str(analysis_id),
                      "fit": analysis.fit_classification.value if analysis.fit_classification else None})
        return analysis_id


async def get_pending_analysis(limit: int = 20) -> list[dict]:
    """Get tenders that haven't been analyzed yet."""
    async with get_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT t.* FROM tenders t
            LEFT JOIN tender_analysis ta ON t.id = ta.tender_id
            WHERE ta.id IS NULL AND t.status = 'new'
            ORDER BY t.created_at ASC
            LIMIT $1
            """,
            limit,
        )
        return [dict(r) for r in rows]


# ─── Documents ─────────────────────────────────────────────

async def save_document(doc: TenderDocument) -> UUID:
    """Save a tender document record."""
    async with get_connection() as conn:
        doc_id = await conn.fetchval(
            """
            INSERT INTO tender_documents (
                tender_id, filename, file_url, file_path,
                mime_type, extracted_text, file_size, is_corrigendum
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING id
            """,
            doc.tender_id, doc.filename, doc.file_url, doc.file_path,
            doc.mime_type, doc.extracted_text, doc.file_size, doc.is_corrigendum,
        )
        await _audit(conn, "save_document", "tender_document", doc_id,
                     {"tender_id": str(doc.tender_id), "filename": doc.filename})
        return doc_id


# ─── Milestones ────────────────────────────────────────────

async def upsert_milestone(milestone: Milestone) -> UUID:
    """Insert or update a milestone for a tender."""
    async with get_connection() as conn:
        existing = await conn.fetchrow(
            """
            SELECT id FROM milestones
            WHERE tender_id = $1 AND milestone_type = $2
            """,
            milestone.tender_id, milestone.milestone_type.value,
        )
        if existing:
            await conn.execute(
                """
                UPDATE milestones SET
                    milestone_date = $1, location = $2, is_mandatory = $3
                WHERE id = $4
                """,
                milestone.milestone_date, milestone.location,
                milestone.is_mandatory, existing["id"],
            )
            return existing["id"]
        else:
            return await conn.fetchval(
                """
                INSERT INTO milestones (
                    tender_id, milestone_type, milestone_date,
                    location, is_mandatory
                ) VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                milestone.tender_id, milestone.milestone_type.value,
                milestone.milestone_date, milestone.location, milestone.is_mandatory,
            )


async def get_upcoming_milestones(
    within_days: int = 7,
    reminder_level: str = "7d",
) -> list[dict]:
    """Get milestones coming up within N days that haven't had their reminder sent."""
    reminder_col = {
        "7d": "reminder_7d_sent",
        "3d": "reminder_3d_sent",
        "1d": "reminder_1d_sent",
    }.get(reminder_level, "reminder_7d_sent")

    async with get_connection() as conn:
        rows = await conn.fetch(
            f"""
            SELECT m.*, t.title as tender_title, t.tender_reference,
                   t.issuing_authority, t.source_url
            FROM milestones m
            JOIN tenders t ON m.tender_id = t.id
            WHERE m.milestone_date <= NOW() + INTERVAL '{within_days} days'
              AND m.milestone_date > NOW()
              AND m.{reminder_col} = false
              AND t.status NOT IN ('closed', 'won', 'lost', 'ignored', 'disqualified')
            ORDER BY m.milestone_date ASC
            """,
        )
        return [dict(r) for r in rows]


async def mark_reminder_sent(milestone_id: UUID, level: str):
    """Mark a milestone reminder as sent."""
    col = {"7d": "reminder_7d_sent", "3d": "reminder_3d_sent", "1d": "reminder_1d_sent"}.get(level)
    if col:
        async with get_connection() as conn:
            await conn.execute(
                f"UPDATE milestones SET {col} = true WHERE id = $1",
                milestone_id,
            )


# ─── Scrape Runs ───────────────────────────────────────────

_source_id_cache: dict[str, Optional[UUID]] = {}


async def get_source_id(name: str) -> Optional[UUID]:
    """Resolve a source name (TenderTiger/Tender247/CPPP/GeM) to its sources.id.
    Cached — the sources table is seeded once and effectively static."""
    if name in _source_id_cache:
        return _source_id_cache[name]
    async with get_connection() as conn:
        row = await conn.fetchrow("SELECT id FROM sources WHERE name = $1", name)
    sid = row["id"] if row else None
    _source_id_cache[name] = sid
    return sid


async def start_scrape_run(source_name: str, keywords: list[str] = None) -> UUID:
    """Record the start of a scrape run."""
    async with get_connection() as conn:
        source = await conn.fetchrow(
            "SELECT id FROM sources WHERE name = $1", source_name
        )
        run_id = await conn.fetchval(
            """
            INSERT INTO scrape_runs (source_id, source_name, search_keywords)
            VALUES ($1, $2, $3)
            RETURNING id
            """,
            source["id"] if source else None, source_name, keywords or [],
        )
        await _audit(conn, "start_scrape", "scrape_run", run_id,
                     {"source": source_name})
        return run_id


async def complete_scrape_run(
    run_id: UUID,
    tenders_found: int = 0,
    tenders_new: int = 0,
    tenders_updated: int = 0,
    duplicates_skipped: int = 0,
    error: Optional[str] = None,
    status: Optional[str] = None,
):
    """Record the completion of a scrape run.

    If ``status`` is provided it is used directly; otherwise it is derived
    from ``error`` and ``tenders_found``:
        - ``error`` is set  → ``"failed"``
        - no ``error`` and ``tenders_found`` > 0  → ``"completed"``
        - no ``error`` and ``tenders_found`` == 0  → ``"success_no_results"``
    This lets the dashboard display distinct states such as
    "0 live" (successful scan, no results) vs "failed" (scraper error).
    """
    if status is None:
        if error:
            status = "failed"
        elif tenders_found == 0:
            status = "success_no_results"
        else:
            status = "completed"
    async with get_connection() as conn:
        await conn.execute(
            """
            UPDATE scrape_runs SET
                completed_at = NOW(), tenders_found = $2,
                tenders_new = $3, tenders_updated = $4,
                duplicates_skipped = $5, status = $6, error_message = $7
            WHERE id = $1
            """,
            run_id, tenders_found, tenders_new, tenders_updated,
            duplicates_skipped, status, error,
        )
        await _audit(conn, "complete_scrape", "scrape_run", run_id,
                     {"status": status, "found": tenders_found, "new": tenders_new})


# ─── Notifications ─────────────────────────────────────────

async def log_notification(notification: Notification) -> UUID:
    """Log a notification attempt."""
    async with get_connection() as conn:
        notif_id = await conn.fetchval(
            """
            INSERT INTO notifications (
                tender_id, channel, notification_type,
                recipient, subject, message, status, sent_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING id
            """,
            notification.tender_id, notification.channel,
            notification.notification_type.value,
            notification.recipient, notification.subject, notification.message,
            notification.status,
            notification.sent_at if notification.status == "sent" else None,
        )
        return notif_id


async def queue_digest_tender(tender_id: UUID) -> Optional[UUID]:
    """Queue a tender for the next working-day digest exactly once."""
    async with get_connection() as conn:
        return await conn.fetchval(
            """
            INSERT INTO notifications (
                tender_id, channel, notification_type, status
            )
            SELECT $1::uuid, 'email', $2::text, 'pending'
            WHERE NOT EXISTS (
                SELECT 1
                FROM notifications
                WHERE tender_id = $1::uuid
                  AND notification_type = $2::text
            )
            RETURNING id
            """,
            tender_id,
            NotificationType.DAILY_DIGEST.value,
        )


async def list_pending_digest_tenders() -> list[dict]:
    """Return queued digest notifications joined to their tender payloads.

    A tender queued while live can die before send day — the deadline passes,
    the row goes stale, or a human triages it away. Such notifications are
    expired here (with a reason) instead of going out: the digest must never
    present a closed or expired tender as an opportunity. The live filter is
    the board's own freshness predicate plus the terminal-status filter, so
    the digest and the board can never disagree about what is sendable.
    """
    async with get_connection() as conn:
        await conn.execute(
            """
            UPDATE notifications n
            SET status = 'expired', error_message = 'Tender deadline has passed'
            FROM tenders t
            WHERE t.id = n.tender_id
              AND n.notification_type = $1
              AND n.status = 'pending'
              AND t.deadline IS NOT NULL
              AND t.deadline < NOW()
            """,
            NotificationType.DAILY_DIGEST.value,
        )
        await conn.execute(
            f"""
            UPDATE notifications n
            SET status = 'expired',
                error_message = 'Tender is closed, stale, or no longer triageable'
            FROM tenders t
            WHERE t.id = n.tender_id
              AND n.notification_type = $1
              AND n.status = 'pending'
              AND (
                t.status IN ('closed', 'lost', 'ignored', 'disqualified')
                OR NOT ({_ACTIVE_FRESHNESS_SQL})
              )
            """,
            NotificationType.DAILY_DIGEST.value,
        )
        rows = await conn.fetch(
            f"""
            SELECT n.id AS digest_notification_id, t.*
            FROM notifications n
            JOIN tenders t ON t.id = n.tender_id
            WHERE n.notification_type = $1
              AND n.status = 'pending'
              AND {_ACTIVE_FRESHNESS_SQL}
              AND t.status NOT IN ('closed', 'lost', 'ignored', 'disqualified')
            ORDER BY n.created_at ASC, n.id ASC
            """,
            NotificationType.DAILY_DIGEST.value,
        )
        return [dict(row) for row in rows]


async def mark_digest_notifications_sent(notification_ids: list[UUID]) -> None:
    """Mark a successfully delivered digest batch as sent."""
    if not notification_ids:
        return

    async with get_connection() as conn:
        await conn.execute(
            """
            UPDATE notifications
            SET status = 'sent', sent_at = NOW(), error_message = NULL
            WHERE id = ANY($1::uuid[])
            """,
            notification_ids,
        )


# ─── Statistics ────────────────────────────────────────────

async def get_stats() -> dict:
    """Get platform statistics for the dashboard."""
    async with get_connection() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM tenders")
        today = await conn.fetchval(
            "SELECT COUNT(*) FROM tenders WHERE created_at >= CURRENT_DATE"
        )
        strong = await conn.fetchval(
            "SELECT COUNT(*) FROM tenders WHERE fit_classification = 'strong_fit'"
        )
        potential = await conn.fetchval(
            "SELECT COUNT(*) FROM tenders WHERE fit_classification = 'potential_fit'"
        )
        sources_active = await conn.fetchval(
            "SELECT COUNT(*) FROM sources WHERE is_active = true"
        )
        last_run = await conn.fetchrow(
            "SELECT completed_at, source_name FROM scrape_runs ORDER BY completed_at DESC NULLS LAST LIMIT 1"
        )
        upcoming = await conn.fetchval(
            """
            SELECT COUNT(*) FROM milestones
            WHERE milestone_date > NOW()
              AND milestone_date <= NOW() + INTERVAL '7 days'
            """
        )
        # Latest run per source with board-truth counts.
        # A running row (in flight) must not read as "0 found" — it becomes
        # in_progress. A stuck running row (>RUN_STUCK_AFTER) is reported as
        # failed. Board counts use the same freshness filter as the list so the
        # badge matches what the user actually sees.
        source_runs = await conn.fetch(
            f"""
            WITH attempt AS (
                SELECT DISTINCT ON (r.source_name)
                       r.source_name, r.status, r.tenders_found, r.error_message,
                       r.started_at, r.completed_at
                FROM scrape_runs r
                ORDER BY r.source_name, r.started_at DESC
            ),
            last_done AS (
                SELECT DISTINCT ON (r.source_name)
                       r.source_name, r.status, r.tenders_found, r.error_message, r.completed_at
                FROM scrape_runs r
                WHERE r.completed_at IS NOT NULL
                ORDER BY r.source_name, r.completed_at DESC
            ),
            last_ok AS (
                SELECT source_name, max(completed_at) AS last_success_at
                FROM scrape_runs
                WHERE status = 'completed'
                GROUP BY source_name
            ),
            board AS (
                SELECT s.name AS source,
                       count(*) FILTER (WHERE {_ACTIVE_FRESHNESS_SQL}
                           AND t.status NOT IN ('closed', 'lost', 'ignored', 'disqualified')) AS board_live,
                       count(*) AS board_total,
                       max(t.created_at) AS board_newest
                FROM tenders t JOIN sources s ON s.id = t.source_id
                GROUP BY s.name
            )
            SELECT s.name AS source,
                   a.status AS attempt_status,
                   a.started_at AS attempt_started_at,
                   d.status AS last_status,
                   d.tenders_found, d.error_message, d.completed_at,
                   o.last_success_at,
                   COALESCE(b.board_live, 0) AS board_live,
                   COALESCE(b.board_total, 0) AS board_total,
                   b.board_newest
            FROM sources s
            LEFT JOIN attempt a ON a.source_name = s.name
            LEFT JOIN last_done d ON d.source_name = s.name
            LEFT JOIN last_ok  o ON o.source_name = s.name
            LEFT JOIN board   b ON b.source = s.name
            WHERE s.is_active
            ORDER BY s.name
            """
        )

        return {
            "total_tenders": total or 0,
            "tenders_today": today or 0,
            "strong_fit_count": strong or 0,
            "potential_fit_count": potential or 0,
            "sources_active": sources_active or 0,
            "last_scan": {
                "completed_at": last_run["completed_at"].isoformat() if last_run and last_run["completed_at"] else None,
                "source": last_run["source_name"] if last_run else None,
            } if last_run else None,
            "upcoming_milestones_7d": upcoming or 0,
            "source_status": [
                {
                    "source": r["source"],
                    "status": r["last_status"] if r["last_status"] else r["attempt_status"],
                    "in_progress": r["attempt_status"] == "running"
                                   and r["attempt_started_at"] is not None
                                   and r["attempt_started_at"] > datetime.now(timezone.utc) - RUN_STUCK_AFTER,
                    "attempt_started_at": r["attempt_started_at"].isoformat() if r["attempt_started_at"] else None,
                    "tenders_found": r["tenders_found"] or 0,
                    "error": r["error_message"],
                    "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
                    "last_success_at": r["last_success_at"].isoformat() if r["last_success_at"] else None,
                    "board_live": r["board_live"],
                    "board_total": r["board_total"],
                    "board_newest": r["board_newest"].isoformat() if r["board_newest"] else None,
                }
                for r in source_runs
            ],
        }


async def was_audit_action_logged_recently(action: str, *, within_days: int = 7) -> bool:
    """Return True if an audit_log entry for `action` exists within `within_days`."""
    async with get_connection() as conn:
        found = await conn.fetchval(
            """
            SELECT EXISTS(
                SELECT 1
                FROM audit_log
                WHERE action = $1
                  AND created_at >= NOW() - make_interval(days => $2)
            )
            """,
            action,
            max(1, within_days),
        )
        return bool(found)


async def record_audit_event(
    action: str,
    *,
    entity_type: Optional[str] = None,
    details: Optional[dict] = None,
    performed_by: str = "system",
) -> None:
    """Persist an audit_log event cleanly outside a specific entity handler."""
    async with get_connection() as conn:
        await _audit(
            conn,
            action,
            entity_type=entity_type,
            details=details,
            performed_by=performed_by,
        )
