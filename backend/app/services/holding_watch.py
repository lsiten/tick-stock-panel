"""Holding monitor attached to the existing quote worker. No scheduler or order hooks."""

from __future__ import annotations

import json
import logging
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, time
from hashlib import sha256
from pathlib import Path
from time import monotonic

from pydantic import ValidationError
from tivelo_contracts.errors import TiveloError
from tivelo_data.legacy.daily_validation import CLOSE_CUTOFF

from app import secrets_store
from app.market_time import cn_now
from app.services import alert_store, daily_health, preferences, trading_day, webhook_adapter
from app.services.fs_utils import atomic_write_text
from app.services.holding_market import annual_evidence, closing_market, live_quotes, load_window
from app.strategy import lots
from app.strategy.holding_watch import Leg, Plan, assess

logger = logging.getLogger(__name__)
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="holding-watch")


def shutdown() -> None:
    _POOL.shutdown(wait=False, cancel_futures=True)


def _channel() -> tuple[str, str]:
    # A dedicated key avoids sending unrelated workspace notifications to a portfolio group.
    private = secrets_store.get_env_backed_secret(
        "holding_wecom_webhook", "TSP_HOLDING_WECOM_WEBHOOK"
    )
    url = (private or preferences.get_wecom_webhook_url()).strip()
    if not url or not webhook_adapter.is_valid_wecom_url(url):
        return "", ""
    return webhook_adapter.normalize_wecom_url(url), "持仓专用" if private else "通知设置"


def _recipient() -> str:
    url, _ = _channel()
    return sha256(url.encode()).hexdigest() if url else ""


def bases(root: Path) -> dict[str, Leg]:
    """One symbol, one initial inventory, even when it consists of multiple lots."""
    grouped = {}
    for lot in lots.load_all(root):
        if lot.get("qty", 0) > 0:
            grouped.setdefault(lot["symbol"], []).append(lot)
    result = {}
    for symbol, rows in grouped.items():
        try:
            qty = sum(x["qty"] for x in rows)
            if not float(qty).is_integer():
                continue
            cost = sum(x["qty"] * x["cost_price"] for x in rows) / qty
            bought = max((x.get("buy_date") or "" for x in rows), default="")
            result[symbol] = Leg(
                symbol=symbol, qty=int(qty), cost_price=round(cost, 8), buy_date=bought or None
            )
        except (ValidationError, TypeError, ValueError, KeyError):
            continue
    return result


def _announced_holidays() -> frozenset[date]:
    """本机交易所公告的工作日休市日；日历包缺失或损坏时不推断任何休市日。"""
    try:
        return trading_day.announced_weekday_closures()
    except (ImportError, TiveloError):
        return frozenset()


def _check_basis(plan: Plan, available: dict[str, Leg], day: date) -> None:
    if plan.baseline_date > day:
        raise ValueError("基准日期不能晚于评估日")
    # 休市集合来自本机公告且按年缓存；未覆盖的年份不在集合内，不能据此误判休市。
    holidays = _announced_holidays()
    for p in plan.positions:
        base = available.get(p.symbol)
        if not base or (base.qty, base.cost_price, base.buy_date) != (
            p.qty,
            p.cost_price,
            p.buy_date,
        ):
            raise ValueError("原持仓批次已变化，分析暂停，请重新核对批次和成交记录")
        if p.buy_date and p.buy_date > plan.baseline_date:
            raise ValueError("基准日不能早于原持仓的买入日期")
        for fill in p.fills:
            if fill.day > day or fill.day.weekday() >= 5:
                raise ValueError("成交日期不能在未来或周末")
            if fill.day in holidays:
                raise ValueError(
                    f"成交日期 {fill.day:%Y-%m-%d} 是交易所已公告的休市日，"
                    "休市日不能登记成交，请核对实际成交日期"
                )


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, allow_nan=False), mode=0o600)


class WatchConflictError(ValueError):
    pass


class HoldingWatch:
    """A single app instance owns settings, transitions and a one-snapshot pending slot."""

    def __init__(self, repo, publish, capabilities):
        self.repo = repo
        self.publish = publish
        self.capabilities = capabilities
        self.root = Path(repo.store.data_dir)
        self.path = self.root / "user_data" / "holding_watch.json"
        self.state_path = self.path.with_name("holding_watch_state.json")
        self._lock = threading.RLock()
        self._pending = None
        self._busy = False
        self._cache = None
        self._plan = None
        self._revision = ""
        self._recipient = ""
        self._state = {}
        self._report = None
        self._issue = ""
        try:
            if self.path.exists():
                doc = json.loads(self.path.read_bytes())
                self._revision = doc["revision"]
                self._recipient = doc.get("recipient", "")
                if self.state_path.exists():
                    saved = json.loads(self.state_path.read_bytes())
                    if saved["revision"] == self._revision:
                        self._state = saved["state"]
                        self._report = saved.get("report")
                self._plan = Plan.model_validate(doc["plan"])
        except (OSError, KeyError, TypeError, ValueError):
            self._issue = "无法读取持仓计划或通知记录，监控暂停，请重新核对"
            logger.warning("持仓监控配置或状态不可用，未启动投递")

    def symbols(self) -> set[str]:
        p = self._plan
        return {x.symbol for x in p.positions} | set(p.sector_etfs) if p and p.enabled else set()

    def _validate(self, plan: Plan, day: date) -> None:
        _check_basis(plan, bases(self.root), day)
        if any(self.repo.resolve_asset_type(x.symbol) != "stock" for x in plan.positions):
            raise ValueError("仅支持已登记的沪深 A 股股票")
        if plan.sector_etfs and not set(plan.sector_etfs) <= self.repo.get_etf_symbol_set():
            raise ValueError("板块 ETF 未在本机 ETF 列表中，请核对代码或先同步 ETF 资料")

    def status(self) -> dict:
        eligible = bases(self.root)
        _, channel = _channel()
        with self._lock:
            plan = self._plan
            status = dict(
                revision=self._revision,
                plan=plan,
                eligible=list(eligible.values()),
                channel=channel,
                report=self._report,
                issue=self._issue,
                delivery=self._state.get("delivery"),
            )
        if plan and plan.enabled:
            try:
                _check_basis(plan, eligible, cn_now().date())
            except ValueError as exc:
                status["issue"] = str(exc)
                status["report"] = None
            if plan.wecom and self._recipient != _recipient():
                status["issue"] = "企业微信目标已变化，请核对渠道并重新保存"
        return status

    def save(self, plan: Plan, revision: str) -> None:
        if plan.enabled:
            self._validate(plan, cn_now().date())
        recipient = _recipient() if plan.wecom else ""
        if plan.enabled and plan.wecom and not recipient:
            raise ValueError("请先配置企业微信群机器人，或仅开启应用内提醒")
        with self._lock:
            if revision != self._revision:
                raise WatchConflictError("持仓计划已被更新，请刷新后再核对成交")
            if self._plan == plan and self._recipient == recipient:
                return
            new = secrets.token_hex(12)
            _write(
                self.path,
                dict(revision=new, plan=plan.model_dump(mode="json"), recipient=recipient),
            )
            self._plan, self._revision, self._recipient = plan, new, recipient
            self._state, self._report, self._issue, self._cache = {}, None, "", None
            self._pending = None

    def preview(self, plan: Plan, now: datetime) -> dict:
        """An explicit preview cannot send, create a rule, or consume any live signal."""
        self._validate(plan, now.date())
        window = load_window(self.repo, self.capabilities(), plan, now, completed=True)
        _check_basis(plan, bases(self.root), window.day)
        market_ok, market = closing_market(self.repo, plan, window.previous, window.day)
        result = assess(
            plan,
            window.closes,
            window.history,
            day=window.day,
            final=True,
            market_ok=market_ok,
            state={},
        )
        result.pop("events")
        try:
            result["annual"] = annual_evidence(
                self.repo,
                [p.symbol for p in plan.positions],
                window.day,
                now,
            )
        except Exception as exc:  # noqa: BLE001 — optional research cannot invalidate verified closing quotes
            logger.info("持仓年度样本不可用 (%s)", type(exc).__name__)
            result["annual"] = {}
        return {
            **result,
            "source": window.source,
            "market": f"历史收盘预览，不推送。{market}",
        }

    def offer(self, daily=None, extra=None, etf=None, *, final=False, settled=False) -> None:
        plan = self._plan
        if not plan or not plan.enabled:
            return
        now = cn_now()
        if now.weekday() >= 5:
            return
        t = now.time()
        if settled:
            if t < CLOSE_CUTOFF:
                return
        elif final:
            if not time(15) <= t <= CLOSE_CUTOFF:
                return
        elif not (time(9, 30) <= t <= time(11, 30) or time(13) <= t < time(14, 57)):
            return
        with self._lock:
            if plan is not self._plan:
                return
            self._pending = (
                plan,
                self._revision,
                daily,
                extra,
                etf,
                final or settled,
                settled,
                now,
            )
            if not self._busy:
                self._busy = True
                try:
                    _POOL.submit(self._drain)
                except RuntimeError:
                    self._busy = False
                    self._pending = None

    def _drain(self) -> None:
        while True:
            with self._lock:
                args, self._pending = self._pending, None
                if args is None:
                    self._busy = False
                    return
            try:
                self._process(*args)
            except Exception as exc:  # noqa: BLE001 — isolate the watch from quotes and other monitors
                with self._lock:
                    if self._revision == args[1]:
                        self._issue = "数据或交易日历无法核实，暂缓判断，请检查日线与原批次"
                logger.warning("持仓分析暂不可用 (%s)", type(exc).__name__)

    def _process(self, plan, revision, daily, extra, etf, final, settled, now):
        if self._revision != revision or self._state.get("final_day", "") >= now.date().isoformat():
            return
        self._validate(plan, now.date())
        key = (
            revision,
            now.date(),
            preferences.data_source_stamp(),
            daily_health.revision(self.root),
        )
        cache = self._cache
        if not settled and cache and cache[0] == key and monotonic() - cache[1] < 900:
            window = cache[2]
        else:
            window = load_window(self.repo, self.capabilities(), plan, now, completed=settled)
            if not settled:
                self._cache = (key, monotonic(), window)
        checked = cn_now()
        if window.day != now.date() or checked.date() != now.date():
            return
        if settled:
            quotes = window.closes
            market_ok, market = closing_market(self.repo, plan, window.previous, window.day)
            market = f"盘后日线复核，{market}"
        else:
            if not final and (checked - now).total_seconds() > 120:
                return
            quotes, market_ok, market = live_quotes(plan, daily, extra, etf, checked, final)
        history = dict(window.history)
        for symbol, q in quotes.items():
            bars = history.get(symbol)
            if bars and q.prev_close and abs(q.prev_close - bars[-1].close) > 0.011:
                history.pop(symbol)
        with self._lock:
            if revision != self._revision:
                return
            old = self._state
            state = deepcopy(old)
        result = assess(
            plan, quotes, history, day=now.date(), final=final, market_ok=market_ok, state=state
        )
        events = result.pop("events")
        source = window.source if settled else preferences.get_realtime_data_provider()
        result.update(source=source, market=market)
        missing = [x["symbol"] for x in result["rows"] if x["action"] == "unavailable"]
        conflicts = [symbol for symbol, q in quotes.items() if q.reference_conflict]
        if missing:
            tag = "missing_close" if final else "missing"
            if tag not in state["sent"] and now.time() >= time(9, 35):
                state["sent"].append(tag)
                prefix = "收盘待核验" if final else "行情待核验"
                events.append(
                    dict(
                        symbol="",
                        key=tag,
                        severity="warn",
                        message=f"{prefix}，{'、'.join(missing)} 暂无可靠判断",
                    )
                )
        elif final and conflicts:
            if "await_reference" not in state["sent"]:
                state["sent"].append("await_reference")
                events.append(
                    dict(
                        symbol="", key="await_reference", severity="warn",
                        message=f"{'、'.join(conflicts)} 昨收参考价冲突，暂缓接回，等待日线复核",
                    )
                )
        elif final and market_ok is None and any(x["sold"] for x in result["rows"]):
            # Do not seal the day before a closing signal can be checked against the
            # full-market daily publication. Keep warnings and reductions immediate.
            if "await_market" not in state["sent"]:
                state["sent"].append("await_market")
                events.append(
                    dict(
                        symbol="",
                        key="await_market",
                        severity="info",
                        message="个股收盘已核验，市场样本不足，暂缓接回，等待完整日线复核",
                    )
                )
        elif final:
            state["final_day"] = now.date().isoformat()
            if not events:
                events.append(
                    dict(
                        symbol="",
                        key="close",
                        severity="info",
                        message="收盘复核完成，无新增减补仓信号",
                    )
                )
        if market_ok is False and "weak_market" not in state["sent"]:
            state["sent"].append("weak_market")
            events.append(
                dict(symbol="", key="market", severity="warn", message="市场或板块偏弱，暂停补仓")
            )
        names = self.repo.get_name_map([p.symbol for p in plan.positions]) if events else {}
        stamp = int(now.timestamp() * 1000)
        alerts = []
        for i, event in enumerate(events):
            symbol = event["symbol"]
            q = quotes.get(symbol)
            price = q.price if q else None
            text = event["message"]
            if q:
                label = "收盘" if final else "盘中"
                text = f"{q.at:%H:%M:%S} {label} {price:.2f} 元 · {text}"
            alerts.append(
                dict(
                    ts=stamp + i,
                    source="holding",
                    type=event["key"],
                    symbol=symbol,
                    name=names.get(symbol, ""),
                    message=text,
                    price=price,
                    signals=[],
                    change_pct=price / q.prev_close - 1 if q and q.prev_close else None,
                    severity=event["severity"],
                    rule_name="持仓分析",
                )
            )
        with self._lock:
            if revision != self._revision:
                return
            if alerts and plan.wecom:
                state["delivery"] = {"at": now.isoformat(), "status": "unconfirmed"}
            if state != old:
                # Reserve the transition before any external side effect. Never blindly replay
                # an ambiguous POST if the process exits before the acknowledgement.
                self._persist(state, result)
            self._state, self._report, self._issue = state, result, ""
        if not alerts:
            return
        try:
            alert_store.append_many(self.root, alerts)
        except Exception as exc:  # noqa: BLE001 — the signal is already reserved independently
            logger.warning("持仓提醒历史记录写入失败 (%s)", type(exc).__name__)
        try:
            self.publish(alerts)
        except Exception as exc:  # noqa: BLE001 — local notification failure cannot disable WeCom
            logger.warning("持仓提醒本地发布失败 (%s)", type(exc).__name__)
        if plan.wecom and self._revision == revision:
            url, _ = _channel()
            delivery = "blocked"
            if url and sha256(url.encode()).hexdigest() == self._recipient:
                phase = "收盘复核" if final else "盘中提醒"
                lines = [f"{a['name'] or a['symbol']} {a['message']}".strip() for a in alerts]
                if final and not missing:
                    for row in result["rows"]:
                        label = names.get(row["symbol"]) or row["symbol"]
                        lines.append(
                            f"{label} 收 {row['price']:.2f}，量为前 20 日均量的 {row['volume_ratio']:.0%}，"
                            f"下个交易日关注 {row['next_support']:.2f} 元"
                        )
                lines.extend((market, f"行情来自 {source}，仅提醒，未下单。"))
                ok = webhook_adapter.send_wecom(
                    url, f"【持仓{phase}】{now:%m月%d日 %H:%M}", "\n".join(lines)
                )
                delivery = "accepted" if ok else "unconfirmed"
            with self._lock:
                if self._revision == revision:
                    state["delivery"]["status"] = delivery
                    self._persist(state, result)

    def _persist(self, state, report) -> None:
        _write(self.state_path, dict(revision=self._revision, state=state, report=report))
