"""Read-only projection of the latest decision. Never change persisted alert state."""

from datetime import datetime, time, timedelta

from app.market_time import CN_TZ
from app.services import trading_day


def _session_bounds(now: datetime) -> tuple[datetime, datetime] | None:
    if trading_day.cached_verdict(now) is False:
        return None
    for start, end in ((time(9, 30), time(11, 30)), (time(13), time(14, 57))):
        if start <= now.time() < end:
            return datetime.combine(now.date(), start, CN_TZ), datetime.combine(now.date(), end, CN_TZ)
    return None


def _valid_for(row: dict, now: datetime, start: datetime, end: datetime) -> int:
    try:
        at = datetime.fromisoformat(row["at"])
    except (KeyError, TypeError, ValueError):
        return 0
    if at.tzinfo is None or at < start or at >= end or at > now + timedelta(seconds=5):
        return 0
    expires = min(at + timedelta(seconds=120), end)
    return max(0, int((expires - now).total_seconds() * 1000))


def holding_status(status: dict, feed: dict, now: datetime) -> dict:
    """Keep the switch for older clients and expose whether a live result is usable."""
    report = status.get("report")
    closing = report if report and report.get("final") else None

    def view(state: str, data: dict | None = closing, ttl: int | None = None) -> dict:
        return {
            **status, "realtime": feed["enabled"], "report": data,
            "feed": {"state": state, "valid_for_ms": ttl},
        }

    if not feed["enabled"]:
        return view("disabled")
    if feed.get("paused"):
        return view("paused")
    if not feed.get("running", True) or not feed.get("realtime_allowed", True):
        return view("offline")
    bounds = _session_bounds(now)
    if bounds is None:
        return view("closed")
    if not report or closing:
        return view("waiting")
    if status.get("issue") or report.get("day") != now.date().isoformat():
        return view("stale", None)

    rows = report.get("rows", [])
    remaining = [_valid_for(row, now, *bounds) for row in rows]
    if not any(remaining):
        return view("stale", None)
    # Expiry of one leg invalidates portfolio metrics and all re-entry suggestions,
    # but does not invalidate another leg's independently verified downside risk.
    complete = all(remaining)
    visible = []
    for row, ttl in zip(rows, remaining, strict=True):
        if not ttl:
            row = {
                **{key: row.get(key) for key in ("symbol", "shares", "sold", "avg_sale")},
                "at": None, "price": None, "vwap": None, "action": "unavailable",
                "suggested": 0, "reason": "暂无有效报价，等待更新",
            }
        elif not complete and row.get("action") == "restore":
            row = {**row, "action": "hold", "suggested": 0, "reason": "组合报价不齐，暂缓接回"}
        visible.append({**row, "valid_for_ms": ttl})
    if complete:
        return view("live", {**report, "rows": visible}, min(remaining))
    partial = {
        **report, "rows": visible, "value": None, "gap": None, "drawdown": None,
        "risk_stage": None, "market_ok": None,
    }
    return view("partial", partial, min(ms for ms in remaining if ms))
