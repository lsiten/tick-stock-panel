"""Replay the watchlist policy and paper matcher using an isolated, frozen market snapshot."""

from collections import Counter
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import UUID, uuid4

import polars as pl

from app.forecasting.models import Prediction, allows_probability_entry, probability_gate
from app.market_time import CN_TZ
from app.services.fs_utils import atomic_write_text
from app.strategy import paper
from app.tickflow.repository import KlineRepository

from .attribution import ExecutionLabels, execution_labels, trade_attribution
from .decisions import Account, Market, prioritize
from .entry_return import EntryReturnEstimate, entry_return_gate, execution_return_gate
from .forecast_replay import ForecastTrace, forecast_series, gate_diagnostics, probability_metrics
from .market import ReplaySession, StudyUnavailableError, replay_views
from .models import CURRENT_POLICY
from .replay_inputs import (
    CURRENT_FORECAST_VERSION,
    FORECAST_CHECKS,
    ReplayInputs,
    ReplayRequest,
    capture,
)

REPLAY_LOCK = Lock()
REPORT_VERSION = 3
REPLAY_PATH = Path("user_data/extensions/watchlist_actions/replays")


def _account(root: Path, mode: str, target: date, market: Market) -> Account:
    positions = {
        symbol: row["qty"]
        for symbol, row in paper.load_positions(root, mode).items()
        if row["qty"] > 0
    }
    sellable = {}
    for symbol in positions:
        capacity = paper.sell_capacity(root, symbol, mode, on=target)
        if capacity:
            sellable[symbol] = capacity[0] - capacity[1]
    cash = paper.get_account(root, mode)["cash"]
    equity = (
        cash
        + sum(quantity * market.quotes[symbol].raw_close for symbol, quantity in positions.items())
        if positions.keys() <= market.quotes.keys()
        else None
    )
    return Account(cash, equity, positions, sellable, set())


def _simulation(
    inputs: ReplayInputs, views: dict[date, ReplaySession], root: Path, extra_bps: float,
    forecasts: dict[date, Prediction],
    *, trial: bool = False,
    training: bool = False,
    entry_gates: dict[str, dict[date, bool]] | None = None,
) -> dict:
    cfg = inputs.manifest.request.config
    config = cfg.model_copy(update={"slippage_bps": cfg.slippage_bps + extra_bps})
    modes = {
        "benchmark": "benchmark",
        "matched": "benchmark",
        "rules": "rules",
        "forecast": "forecast",
    }
    if inputs.manifest.forecast_version:
        modes["probability"] = "forecast"
    if trial:
        modes = {"rules": "rules", "probability": "forecast"}
    if training:
        modes = {"rules": "rules"}
    gates = entry_gates or {}
    modes.update(dict.fromkeys(gates, "rules"))
    forecast_version = inputs.manifest.forecast_version
    prediction_times = {
        record.date: provenance.created_at
        for record in inputs.forecasts for provenance in record.provenance.values()
    }
    for mode in modes:
        paper.create_account(
            root,
            config.capital,
            account_id=mode,
            commission_pct=config.commission_pct,
            stamp_tax_pct=config.stamp_tax_pct,
            slippage_bps=config.slippage_bps,
        )
    tags: dict[str, dict[str, str]] = {mode: {} for mode in modes}
    rejected: dict[str, Counter[str]] = {mode: Counter() for mode in modes}
    rules_entry_gates: Counter[str] = Counter()
    skipped = []
    for signal, target in pairwise(inputs.manifest.sessions):
        market = views[signal].market
        facts = views[target].facts
        at = datetime.combine(signal, time(16), tzinfo=CN_TZ)
        picks = {}
        for mode, arm in modes.items():
            execution_market = market
            if mode == "probability":
                prediction = forecasts.get(target)
                admitted = (
                    prediction if prediction is not None
                    and allows_probability_entry(prediction, inputs.manifest.request.probability_margin) else None
                )
                execution_market = replace(market, quotes={
                    symbol: replace(quote, prediction=admitted) for symbol, quote in market.quotes.items()
                })
            picks[mode] = prioritize(
                arm,
                execution_market,
                _account(root, mode, target, market),
                config,
                benchmark_exposure=config.exposure_pct if mode == "matched" else 1.0,
                legacy_sizing=inputs.manifest.policy == "ma20-v1",
            )
            if mode in gates and not gates[mode].get(target, False):
                picks[mode] = tuple(row for row in picks[mode] if row.action != "buy")
        forecast_watch = {
            row.symbol for row in picks.get("forecast", ()) if row.reason == "预测未给出上涨方向"
        }
        if forecast_version in {"probability-v2", "probability-v3", CURRENT_FORECAST_VERSION} and not (trial or training):
            reason = probability_gate(forecasts.get(target), inputs.manifest.request.probability_margin)
            rules_entry_gates[reason] += sum(row.action == "buy" for row in picks["rules"])
        for mode, rows in picks.items():
            for index, decision in enumerate(rows):
                if decision.action not in ("buy", "exit", "reduce"):
                    continue
                order_at = at
                if (forecast_version in {"probability-v3", CURRENT_FORECAST_VERSION}
                        and mode in {"probability", "entry_return"}):
                    order_at = prediction_times.get(target, datetime.combine(target, time(8, 45), tzinfo=CN_TZ))
                window = paper.OpenOrderWindow(target, decision.max_buy_price, order_at + timedelta(microseconds=index))
                order, error = paper.create_order(
                    root,
                    decision.symbol,
                    "buy" if decision.action == "buy" else "sell",
                    account_id=mode,
                    qty=decision.qty,
                    order_type="next_open",
                    asset_type="stock",
                    ref_price=decision.max_buy_price or decision.raw_close,
                    open_window=window,
                )
                if order:
                    tags[mode][order["id"]] = decision.reason
                    if (
                        mode == "rules"
                        and decision.action == "buy"
                        and decision.symbol in forecast_watch
                    ):
                        skipped.append((decision.symbol, target, order["id"]))
                else:
                    rejected[mode][error or "委托未通过"] += 1
            paper.settle_day(root, target.isoformat(), mode, facts=facts)
    if training:
        return {"labels": execution_labels(root, {day: views[day] for day in inputs.manifest.sessions})}
    results = {}
    for mode in modes:
        nav = paper.load_nav(root, mode)
        orders = paper.load_orders(root, mode)
        result = trade_attribution(
            root, mode, tags[mode], include_entry_count=forecast_version in {"probability-v3", CURRENT_FORECAST_VERSION},
        )
        result["unfilled"] = dict(rejected[mode] + Counter(result["unfilled"]))
        result.update(
            {
                "net_pct": (nav[-1]["nav"] / config.capital - 1) * 100,
                "drawdown_pct": 100
                * (paper.max_drawdown([config.capital, *(row["nav"] for row in nav)]) or 0),
                "fills": sum(row["status"] == "filled" for row in orders),
                "estimated_sessions": sum(bool(row.get("missing_price_count") or row.get("unresolved_corporate_actions"))
                                          for row in nav),
                "nav": nav,
            }
        )
        if inputs.manifest.forecast_version:
            submitted = len(orders) + sum(rejected[mode].values())
            result["fill_rate"] = result["fills"] / submitted if submitted else None
        if inputs.manifest.matcher != "paper-open-v1":
            gross = sum(float(fill["qty"]) * float(fill["price"])
                        for fill in paper.load_fills(root, mode) if fill.get("kind", "fill") == "fill")
            average_equity = sum(row["nav"] for row in nav) / len(nav)
            result["turnover_pct"] = round(100 * gross / average_equity, 2) if average_equity > 0 else None
        results[mode] = result
    rules = {row["id"]: row for row in paper.load_orders(root, "rules")}
    # Exact order joins distinguish partial exits and possible open lots.
    closed: Counter[str] = Counter()
    for row in paper.round_trips(root, "rules"):
        if row["entry_order_id"]:
            closed[row["entry_order_id"]] += row["pnl"]
    filtered = [
        {
            "symbol": symbol,
            "execution_date": target.isoformat(),
            "status": rules[oid]["status"],
            "reason": rules[oid]["reason"],
            "realized_pnl": round(closed[oid], 2) if oid in closed else None,
        }
        for symbol, target, oid in skipped
    ]
    report = {"arms": results, "filtered": filtered}
    if forecast_version in {"probability-v2", "probability-v3", CURRENT_FORECAST_VERSION} and not trial:
        report["rules_entry_gates"] = {reason: count for reason, count in rules_entry_gates.items() if count}
    return report


def _walk_forward(inputs: ReplayInputs, views: dict, root: Path, forecasts: dict[date, Prediction]) -> list[dict]:
    """Choose margins using expanding training periods and test on the next, disjoint periods."""
    manifest = inputs.manifest
    sessions = manifest.sessions
    count = len(sessions) - 1
    if count < 40:
        return []
    request = manifest.request
    margin = request.probability_margin
    margins = sorted({round(max(0.0, min(1.0, margin + offset)), 6) for offset in (-0.05, 0, 0.05)})
    folds = []
    boundaries = (count // 2, 3 * count // 4, count)
    for index, (train_end, test_end) in enumerate(pairwise(boundaries)):
        def evaluate(candidate: float, period: tuple[date, ...], folder: Path) -> dict:
            config = request.model_copy(update={"probability_margin": candidate})
            study = replace(inputs, manifest=manifest.model_copy(update={"sessions": period, "request": config}))
            return _simulation(study, views, folder, 0, forecasts, trial=True)["arms"]

        trials = []
        for trial, candidate in enumerate(margins):
            arms = evaluate(candidate, sessions[:train_end + 1], root / f"{index}-train-{trial}")
            row = arms["probability"]
            trials.append({"margin": candidate, "net_pct": row["net_pct"],
                           "drawdown_pct": row["drawdown_pct"], "closed_orders": row["closed_orders"],
                           **({"closed_entries": row["closed_entries"]} if "closed_entries" in row else {})})
        eligible = [row for row in trials if row.get("closed_entries", row["closed_orders"]) >= request.min_closed_orders]
        selected = max(eligible, key=lambda row: (row["net_pct"], -row["drawdown_pct"], row["margin"]), default=None)
        fold = {"train_end": sessions[train_end].isoformat(), "test_start": sessions[train_end + 1].isoformat(),
                "test_end": sessions[test_end].isoformat(), "trials": trials, "selected": selected, "test": None}
        if selected:
            arms = evaluate(selected["margin"], sessions[train_end:test_end + 1], root / f"{index}-test")
            fold["test"] = {name: {key: row[key] for key in ("net_pct", "drawdown_pct", "closed_orders", "fills")}
                            for name, row in arms.items()}
        folds.append(fold)
    return folds


def _replays(repo: KlineRepository) -> Path:
    return repo.store.data_dir / REPLAY_PATH


def replay_result_path(repo: KlineRepository, key: UUID) -> Path:
    root = _replays(repo)
    path = (root / key.hex / "result.json").resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise StudyUnavailableError("找不到已保存的回放")
    return path


def saved_replay(repo: KlineRepository, key: UUID) -> dict:
    return loads(replay_result_path(repo, key).read_bytes())


def _scenario_blockers(
    request: ReplayRequest, scenario: dict, *, stress: bool = False, candidate: str = "forecast",
) -> list[str]:
    rule, forecast = scenario["arms"]["rules"], scenario["arms"][candidate]
    label = "滑点压力情景" if stress else "预设费用下"
    blockers = []
    metric = "closed_entries" if "closed_entries" in rule else "closed_orders"
    group = "实际平仓收益组" if candidate == "entry_execution" else "预测组"
    if min(rule[metric], forecast[metric]) < request.min_closed_orders:
        description = "完整平仓的入场数" if metric == "closed_entries" else "已平仓委托数"
        if candidate == "entry_execution":
            blockers.append(f"{label}至少一组完整平仓的入场数低于预设门槛")
        else:
            blockers.append(f"{label}至少一组的{description}低于预设门槛")
    if forecast["net_pct"] <= rule["net_pct"]:
        blockers.append(f"{label}实际平仓收益组未改善净收益" if candidate == "entry_execution"
                        else f"{label}未观察到正的预测增量")
    if forecast["drawdown_pct"] - rule["drawdown_pct"] > request.max_extra_drawdown_pct:
        blockers.append(f"{label}{group}回撤增加超过预设容忍值")
    return blockers


def _entry_research(
    request: ReplayRequest, estimates: dict[date, EntryReturnEstimate], candidate: str,
    normal: dict, stress: dict | None,
) -> dict:
    blockers = _scenario_blockers(request, normal, candidate=candidate)
    if stress is not None:
        blockers.extend(_scenario_blockers(request, stress, stress=True, candidate=candidate))
    else:
        blockers.append("未运行滑点压力情景")
    return {
        "allowed_days": sum(estimate.allowed for estimate in estimates.values()), "sessions": len(estimates),
        "sample_ready_days": sum(estimate.samples >= 20 for estimate in estimates.values()),
        "last_sample_count": estimates[max(estimates)].samples, "blockers": blockers,
    }


def run_replay(
    repo: KlineRepository,
    request: ReplayRequest | None,
    at: datetime,
    *,
    source: UUID | None = None,
    holdout: UUID | None = None,
    expected_model: str | None = None,
    expected_sessions: tuple[date, ...] | None = None,
) -> dict:
    if not REPLAY_LOCK.acquire(blocking=False):
        raise StudyUnavailableError("已有自选策略回放正在运行")
    try:
        base = _replays(repo)
        original = None
        if source is not None:
            original = saved_replay(repo, source)
            path = (base / source.hex).resolve()
            if not path.is_relative_to(base.resolve()) or not (path / "manifest.json").is_file():
                raise StudyUnavailableError("找不到已冻结的回放快照")
            inputs = ReplayInputs.load(path)
            if (
                inputs.manifest.policy not in ("ma20-v1", CURRENT_POLICY)
                or inputs.manifest.matcher not in {"paper-open-v1", "paper-open-v2"}
            ):
                raise StudyUnavailableError("历史策略或撮合版本已变更，可查看原回放结果")
            request = inputs.manifest.request
        else:
            if request is None:
                raise StudyUnavailableError("缺少回放参数")
            inputs = (
                capture(repo, request, at, archived_forecasts=True, expected_model=expected_model)
                if holdout else capture(repo, request, at)
            )
        if expected_sessions is not None and inputs.manifest.sessions != expected_sessions:
            raise StudyUnavailableError("交易日历与冻结计划不一致，请重新核对")
        views = replay_views(inputs)
        version = inputs.manifest.forecast_version
        current = version == CURRENT_FORECAST_VERSION
        if holdout:
            symbol, = inputs.manifest.members
            previous, *targets = inputs.manifest.sessions
            if not inputs.manifest.factors_available:
                raise StudyUnavailableError("留出标的行情或公司行为未齐，本次保留待结算")
            if symbol not in views[previous].signal_closes | views[previous].confirmed_no_trade:
                raise StudyUnavailableError(f"留出期前一交易日 {previous} 缺少信号收盘价，本次保留待结算")
            for day in targets:
                view = views[day]
                if symbol not in view.complete_prices | view.confirmed_no_trade:
                    raise StudyUnavailableError(f"留出期 {day} 缺少有效开收盘行情或已确认的无成交记录，本次保留待结算")
        trace = forecast_series(inputs) if inputs.manifest.forecast_version else ForecastTrace({}, {})
        forecasts, outcomes = trace.forecasts, trace.outcomes
        entry_estimates = {}
        if version in {"probability-v3", CURRENT_FORECAST_VERSION} and not inputs.manifest.archived_forecasts:
            entry_estimates["entry_return"] = entry_return_gate(inputs)
        labels = ExecutionLabels((), 0)
        with TemporaryDirectory(prefix="tsp-watchlist-replay-") as tmp:
            if current and not inputs.manifest.archived_forecasts:
                training_sessions = tuple(dict.fromkeys((*inputs.manifest.forecast_warmup_sessions, *inputs.manifest.sessions)))
                training = replace(inputs, manifest=inputs.manifest.model_copy(update={"sessions": training_sessions}))
                labels = (_simulation(training, views, Path(tmp) / "training", 0, {}, training=True)["labels"]
                          if inputs.manifest.factors_available else labels)
                entry_estimates["entry_execution"] = execution_return_gate(inputs, labels)
            entry_gates = {name: {day: estimate.allowed for day, estimate in estimates.items()}
                           for name, estimates in entry_estimates.items()}
            first = _simulation(inputs, views, Path(tmp) / "normal", 0, forecasts, entry_gates=entry_gates)
            stress = (
                _simulation(inputs, views, Path(tmp) / "stress", request.extra_slippage_bps, forecasts,
                            entry_gates=entry_gates)
                if request.extra_slippage_bps
                else None
            )
            folds = (_walk_forward(inputs, views, Path(tmp) / "folds", forecasts)
                     if inputs.manifest.forecast_version and not inputs.manifest.archived_forecasts else [])
        key = source or holdout or uuid4()
        root = base / key.hex
        if source is None:
            # Fingerprint the exact files that will be published with the result.
            base.mkdir(parents=True, exist_ok=True)
            staging = TemporaryDirectory(prefix=".replay-", dir=base)
            try:
                manifest = inputs.save(Path(staging.name))
                atomic_write_text(Path(staging.name) / "manifest.json", manifest.model_dump_json(), durable=True)
            except (OSError, ValueError, pl.exceptions.PolarsError):
                staging.cleanup()
                raise
        else:
            manifest = inputs.manifest
        sessions = inputs.manifest.sessions[1:]
        complete = [len(views[day].complete_prices | views[day].confirmed_no_trade) for day in sessions]
        missing = complete.count(0)
        missing_symbols = sum(len(manifest.members) - count for count in complete)
        signal_missing = current and any(
            set(manifest.members) - views[day].signal_closes - views[day].confirmed_no_trade
            for day in manifest.sessions[:-1]
        )
        blockers = []
        if (
            missing_symbols or signal_missing
            or not manifest.factors_available
            or any(arm["estimated_sessions"] for arm in first["arms"].values())
            or (
                stress is not None
                and any(arm["estimated_sessions"] for arm in stress["arms"].values())
            )
        ):
            blockers.append("行情、除权因子或估值覆盖不足")
        blockers.extend(_scenario_blockers(request, first))
        if stress is None:
            blockers.append("未运行滑点压力情景")
        else:
            blockers.extend(_scenario_blockers(request, stress, stress=True))
        result = {
            "id": key.hex,
            "report_version": 2 if manifest.matcher == "paper-open-v1" else REPORT_VERSION,
            "mode": "current_members_diagnostic",
            "members": list(manifest.members),
            "request": request.model_dump(mode="json", exclude=(
                set() if manifest.forecast_version else {"single_symbol", "probability_margin"}
            )),
            "sessions": len(sessions),
            "missing_market_sessions": missing,
            "missing_symbol_sessions": missing_symbols,
            "diagnostic_blockers": blockers,
            "factor_file_available": manifest.factors_available,
            "fingerprints": manifest.inputs,
            "normal": first,
            "stress": stress,
        }
        if manifest.forecast_version:
            eligible = set(sessions)
            if current:
                symbol, = manifest.members
                eligible = {target for signal, target in pairwise(manifest.sessions)
                            if symbol not in views[signal].confirmed_no_trade | views[target].confirmed_no_trade}
            scored_forecasts = {day: prediction for day, prediction in forecasts.items() if day in eligible}
            metrics = probability_metrics(scored_forecasts, outcomes, len(eligible))
            if current:
                metrics["eligible_sessions"] = len(eligible)
                metrics["sessions"] = len(sessions)
            metrics["entry_gate_days"] = sum(
                allows_probability_entry(prediction, request.probability_margin) for prediction in scored_forecasts.values()
            )
            candidate_blockers = _scenario_blockers(request, first, candidate="probability")
            if stress is not None:
                candidate_blockers.extend(_scenario_blockers(request, stress, stress=True, candidate="probability"))
            if metrics["settled"] != len(eligible):
                candidate_blockers.append("候选预测或实际收益未覆盖可评分交易日" if current
                                          else "候选预测或实际收益未覆盖全部交易日")
            if trace.provenance_rejected:
                candidate_blockers.append(f"{trace.provenance_rejected} 条盘前预测版本无法核验")
            if metrics["brier_skill"] is None or metrics["brier_skill"] <= 0:
                candidate_blockers.append("样本期间的概率误差未优于历史频率基线")
            if blockers and (missing_symbols or signal_missing or not manifest.factors_available or stress is None
                             or any(row["estimated_sessions"] for scenario in (first, stress) if scenario
                                    for row in scenario["arms"].values())):
                candidate_blockers.append("行情、估值或滑点压力验证不足")
            result.update({
                "report_version": {"probability-v2": 5, "probability-v3": 6, CURRENT_FORECAST_VERSION: 7}.get(version, 4),
                "probability_evaluation": metrics,
                "walk_forward": folds,
                "candidate_blockers": candidate_blockers,
                "mode": "sealed_holdout" if manifest.archived_forecasts else "single_symbol_development",
            })
            if version in {"probability-v2", "probability-v3", CURRENT_FORECAST_VERSION}:
                result["forecast_diagnostics"] = gate_diagnostics(trace, sessions, request.probability_margin)
            if current:
                symbol, = manifest.members
                result["market_coverage"] = {
                    "price_gaps": [day.isoformat() for day in sessions
                                   if symbol not in views[day].complete_prices | views[day].confirmed_no_trade],
                    "signal_gaps": [day.isoformat() for day in manifest.sessions[:-1]
                                    if symbol not in views[day].signal_closes | views[day].confirmed_no_trade],
                    "confirmed_no_trade": [day.isoformat() for day in manifest.sessions
                                           if symbol in views[day].confirmed_no_trade],
                }
                if manifest.archived_forecasts:
                    result["forecast_input_checks"] = FORECAST_CHECKS.dump_python(inputs.forecast_checks, mode="json")
            if "entry_return" in entry_estimates:
                result["entry_return_research"] = _entry_research(request, entry_estimates["entry_return"],
                                                                  "entry_return", first, stress)
            if "entry_execution" in entry_estimates:
                estimates = entry_estimates["entry_execution"]
                evidence = _entry_research(request, estimates, "entry_execution", first, stress)
                if missing_symbols or signal_missing or not manifest.factors_available:
                    evidence["blockers"].append("行情或公司行为覆盖不足")
                if not evidence["sample_ready_days"]:
                    evidence["blockers"].append("没有决策日达到 20 笔已完整平仓的训练样本")
                result["entry_execution_research"] = {
                    **evidence, "excluded_labels": labels.excluded,
                    "last_mean_pct": (mean * 100 if (mean := estimates[sessions[-1]].mean) is not None else None),
                }
        if original is not None:
            old, new = original, result
            if original.get("entry_return_research") and "blockers" not in original["entry_return_research"]:
                new = {**new, "entry_return_research": {key: value for key, value in new["entry_return_research"].items()
                                                       if key in old["entry_return_research"]}}
            if original.get("report_version") == 4:
                if "walk_forward" not in old:
                    new = {key: value for key, value in new.items() if key != "walk_forward"}
                if "entry_gate_days" not in old["probability_evaluation"]:
                    new = {**new, "probability_evaluation": {key: value for key, value in new["probability_evaluation"].items()
                                                             if key != "entry_gate_days"}}
            if original.get("report_version", 1) == 1:
                # Older reports retain their original diagnostic thresholds and wording.
                keys = {"report_version", "diagnostic_blockers"}
                old = {key: value for key, value in old.items() if key not in keys}
                new = {key: value for key, value in new.items() if key not in keys}
            if new != old:
                raise StudyUnavailableError(
                    "冻结快照重跑结果与原报告不一致，原报告已保留；请另建回放比较"
                )
            return original
        with staging:
            temporary = Path(staging.name)
            atomic_write_text(
                temporary / "result.json", dumps(result, ensure_ascii=False, allow_nan=False), durable=True
            )
            if root.exists():
                return saved_replay(repo, key)
            temporary.rename(root)
        return result
    finally:
        REPLAY_LOCK.release()
