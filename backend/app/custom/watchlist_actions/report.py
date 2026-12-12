"""Read the same settled NAV dates across all three comparison accounts."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from statistics import mean

from app.forecasting.calendar import CalendarUnavailableError, session_days
from app.strategy import paper

from .execution import receipt_key
from .market import VENUES
from .models import ARMS, Arm, Study
from .store import Store


def _average_exposure(rows: list[dict]) -> float | None:
    if any(row.get("mv") is None or row["nav"] <= 0 for row in rows):
        return None
    return 100 * mean(row["mv"] / row["nav"] for row in rows)


def performance(store: Store, study: Study, first_day: date, *, at: datetime) -> dict:
    dates: dict[Arm, dict[str, dict]] = {
        arm: {
            row["date"]: row
            for row in paper.load_nav(store.data_dir, study.account(arm))
            if row["date"] >= first_day.isoformat()
            and (
                study.archived_through is None or row["date"] <= study.archived_through.isoformat()
            )
        }
        for arm in ARMS
    }
    all_days = set().union(*dates.values())
    common_days = set.intersection(*(set(arm_dates) for arm_dates in dates.values()))
    common = sorted(common_days)
    plan_days = store.days()
    if all_days:
        newest = max(all_days)
        all_days.update(day.isoformat() for day in plan_days if day.isoformat() <= newest)
    until = study.archived_through or (
        at.date() if at.time() >= time(15, 35) else at.date() - timedelta(days=1)
    )
    members = store.plan(first_day).members
    venues = {
        VENUES[symbol.rpartition(".")[2]]
        for symbol in members
        if symbol.rpartition(".")[2] in VENUES
    }
    try:
        calendar = session_days(first_day, until, at, venues)
        expected = {
            "count": len(calendar),
            "missing": sum(day.isoformat() not in common_days for day in calendar),
        }
    except CalendarUnavailableError:
        expected = None
    coverage = {
        "incomplete_sessions": len(all_days - common_days),
        "estimated_sessions": sum(
            any(dates[arm][day].get("missing_price_count", 0) > 0
                or dates[arm][day].get("unresolved_corporate_actions") for arm in ARMS)
            for day in common
        ),
        "unverified_sessions": sum(
            any("missing_price_count" not in dates[arm][day] for arm in ARMS) for day in common
        ),
    }
    if not common:
        return {"summary": None, "weeks": [], "coverage": coverage, "expected_sessions": expected}
    buckets: dict[str, list[str]] = defaultdict(list)
    for day in common:
        parsed = date.fromisoformat(day)
        buckets[(parsed - timedelta(days=parsed.weekday())).isoformat()].append(day)
    visible = dict(list(buckets.items())[-12:])
    first_visible = next(iter(visible.values()))[0]
    previous = next((day for day in reversed(common) if day < first_visible), None)
    orders = {
        arm: {order["id"]: order for order in paper.load_orders(store.data_dir, study.account(arm))}
        for arm in ARMS
    }
    attempts: dict[Arm, dict[str, list[dict]]] = {arm: defaultdict(list) for arm in ARMS}
    for day in plan_days:
        day_key = day.isoformat()
        if (previous is not None and day_key <= previous) or day_key > common[-1]:
            continue
        plan = store.plan(day)
        receipts = store.receipts(day)
        for arm in ARMS:
            for decision in plan.decisions[arm]:
                if decision.action not in ("buy", "exit", "reduce"):
                    continue
                receipt = receipts.get(receipt_key(arm, decision.symbol))
                order = orders[arm].get(receipt.order_id) if receipt and receipt.order_id else None
                attempts[arm][day_key].append(order or {"status": "rejected", "fees": 0})
    weeks = []
    for monday, days in visible.items():
        end = days[-1]
        metrics = {}
        for arm in ARMS:
            arm_nav = dates[arm]
            start_nav = arm_nav[previous]["nav"] if previous else study.config.capital
            nav = arm_nav[end]["nav"]
            rows = [arm_nav[day] for day in days]
            drawdown = paper.max_drawdown([start_nav, *(row["nav"] for row in rows)])
            window = [
                order
                for day, day_orders in attempts[arm].items()
                if (previous is None or previous < day) and day <= end
                for order in day_orders
            ]
            metrics[arm] = {
                "net_pct": (nav / start_nav - 1) * 100 if start_nav > 0 else None,
                "net_pnl": nav - start_nav,
                "nav": nav,
                "max_drawdown_pct": 100 * drawdown if drawdown is not None else None,
                "avg_exposure_pct": _average_exposure(rows),
                "fills": sum(order["status"] == "filled" for order in window),
                "unfilled": sum(
                    order["status"] in ("expired", "cancelled", "rejected") for order in window
                ),
                "fees": sum(order["fees"] or 0 for order in window if order["status"] == "filled"),
                "requested": len(window),
            }
        weeks.append({"week": monday, "through": end, "sessions": len(days), "arms": metrics})
        previous = end
    capital = study.config.capital
    summary = {
        "from_date": common[0],
        "through": common[-1],
        "sessions": len(common),
        "arms": {
            arm: {
                "net_pct": (dates[arm][common[-1]]["nav"] / capital - 1) * 100,
                "net_pnl": dates[arm][common[-1]]["nav"] - capital,
                "max_drawdown_pct": 100
                * (paper.max_drawdown([capital, *(dates[arm][day]["nav"] for day in common)]) or 0),
                "avg_exposure_pct": _average_exposure([dates[arm][day] for day in common]),
                "fills": sum(
                    order["status"] == "filled"
                    and first_day.isoformat() <= (order.get("open_session") or "") <= common[-1]
                    for order in orders[arm].values()
                ),
            }
            for arm in ARMS
        },
    }
    return {
        "summary": summary,
        "weeks": weeks[::-1],
        "coverage": coverage,
        "expected_sessions": expected,
    }
