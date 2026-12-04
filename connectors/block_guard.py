"""Per-source cooldown circuit breaker stored on disk (e.g. beside EFS sessions)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

BASE_COOLDOWN_HOURS = 24
MAX_COOLDOWN_HOURS = 7 * 24  # 168h (7 days)


class SourceBlockedError(RuntimeError):
    """Raised when a portal is blocked or currently inside its cooldown window."""

    def __init__(
        self,
        message: str,
        *,
        block_info: Optional[dict[str, Any]] = None,
        status: str = "blocked",
    ) -> None:
        super().__init__(message)
        self.block_info = block_info or {}
        self.status = status


def _utcnow(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _load_state(state_path: Path) -> dict[str, dict[str, Any]]:
    """Load persisted cooldown state; fail open (empty dict) on corrupt data."""
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}
    except Exception as e:
        logger.warning("Ignoring corrupt block guard state at %s: %s", state_path, e)
        return {}


def _write_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f"{state_path.name}.tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp_path.replace(state_path)


def format_block_reason(entry: dict[str, Any]) -> str:
    """Format a dashboard-friendly block message from a cooldown entry."""
    since = entry.get("blocked_since") or "unknown"
    until = entry.get("blocked_until") or "unknown"
    reason = entry.get("reason") or "portal blocked"
    return f"Blocked since {since}, retry after {until} ({reason})"


def is_blocked(
    source: str,
    state_path: Path,
    *,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Return active block metadata if ``source`` is in cooldown, else None."""
    state = _load_state(state_path)
    entry = state.get(source)
    if not isinstance(entry, dict):
        return None
    until_raw = entry.get("blocked_until")
    if not isinstance(until_raw, str):
        return None
    try:
        until_dt = _utcnow(datetime.fromisoformat(until_raw))
    except ValueError:
        return None
    if _utcnow(now) < until_dt:
        return entry
    return None


def record_block(
    source: str,
    reason: str,
    state_path: Path,
    *,
    now: Optional[datetime] = None,
    cooldown_hours: Optional[int] = None,
) -> dict[str, Any]:
    """Record a block event with exponential cooldown (24h -> 48h -> 96h -> 7d)."""
    current = _utcnow(now)
    state = _load_state(state_path)
    prev = state.get(source, {})
    prev_strikes = prev.get("strikes", 0)
    strikes = (prev_strikes if isinstance(prev_strikes, int) and prev_strikes >= 0 else 0) + 1
    hours = (
        cooldown_hours
        if cooldown_hours is not None
        else min(BASE_COOLDOWN_HOURS * (2 ** (strikes - 1)), MAX_COOLDOWN_HOURS)
    )
    entry = {
        "strikes": strikes,
        "hours": hours,
        "reason": reason,
        "blocked_since": current.isoformat(),
        "blocked_until": (current + timedelta(hours=hours)).isoformat(),
    }
    state[source] = entry
    _write_state(state_path, state)
    return entry


def clear(source: str, state_path: Path) -> None:
    """Reset strike count and cooldown state for ``source`` after a clean run."""
    state = _load_state(state_path)
    if source in state:
        del state[source]
        _write_state(state_path, state)
