"""Research-only entry gates, retaining the earlier opening-return proxy."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from math import isfinite
from statistics import fmean

from app.strategy import paper

from .attribution import ExecutionLabels
from .replay_inputs import ReplayInputs


@dataclass(frozen=True)
class EntryReturnEstimate:
    samples: int
    mean: float | None

    @property
    def allowed(self) -> bool:
        return self.samples >= 20 and self.mean is not None and self.mean > 0


def entry_return_gate(inputs: ReplayInputs) -> dict[date, EntryReturnEstimate]:
    """Estimate net opening-to-next-opening return using only exits before each decision day."""
    manifest = inputs.manifest
    request = manifest.request
    config = request.config
    dates = (*manifest.forecast_warmup_sessions[:-1], *manifest.sessions)
    raw = {row["date"]: (row["raw_open"], row["raw_close"]) for row in inputs.raw.iter_rows(named=True)
           if row.get("trade_state", "price") == "price"}
    adjusted = dict(inputs.adjusted.select("date", "close").iter_rows())
    action_days = set(inputs.factors["trade_date"])
    sorted_days = sorted(adjusted)
    resolved: list[tuple[date, float]] = []
    for signal, entry, exit_day in zip(dates[:-2], dates[1:-1], dates[2:], strict=True):
        index = bisect_left(sorted_days, signal)
        window = sorted_days[max(0, index - 19):index + 1]
        if len(window) != 20 or window[-1] != signal or entry in action_days or exit_day in action_days:
            continue
        closes = [adjusted[day] for day in window]
        if any(value is None or not isfinite(value) or value <= 0 for value in closes) or closes[-1] <= fmean(closes):
            continue
        previous_close = raw.get(signal, (None, None))[1]
        entry_open = raw.get(entry, (None, None))[0]
        exit_open = raw.get(exit_day, (None, None))[0]
        if any(value is None or not isfinite(value) or value <= 0 for value in (previous_close, entry_open, exit_open)):
            continue
        buy = paper.apply_slippage(entry_open, "buy", config.slippage_bps)
        if buy > previous_close * (1 + config.max_gap_pct):
            continue
        sell = paper.apply_slippage(exit_open, "sell", config.slippage_bps)
        qty = paper.qty_from_amount(config.capital * config.exposure_pct / config.max_positions, buy)
        if qty <= 0:
            continue
        cost = qty * buy + paper.buy_fee(qty, buy, config.commission_pct)
        proceeds = qty * sell - paper.sell_fee(qty, sell, config.commission_pct, config.stamp_tax_pct)
        resolved.append((exit_day, proceeds / cost - 1))

    gates = {}
    for signal, target in pairwise(manifest.sessions):
        samples = [value for end, value in resolved if signal - timedelta(days=365) <= end <= signal]
        gates[target] = EntryReturnEstimate(len(samples), fmean(samples) if samples else None)
    return gates


def execution_return_gate(inputs: ReplayInputs, labels: ExecutionLabels) -> dict[date, EntryReturnEstimate]:
    """Use fully closed rule entries whose final exit was already known at the signal close."""
    estimates = {}
    for signal, target in pairwise(inputs.manifest.sessions):
        cutoff = signal - timedelta(days=365)
        samples = [label.net_return for label in labels.resolved if cutoff <= label.maturity <= signal]
        estimates[target] = EntryReturnEstimate(len(samples), fmean(samples) if samples else None)
    return estimates
