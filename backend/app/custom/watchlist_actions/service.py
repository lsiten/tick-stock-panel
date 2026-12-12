"""Plan and execute a watchlist study against dedicated simulated accounts."""

from datetime import date, datetime, time
from threading import RLock
from uuid import uuid4

from app.forecasting.calendar import CalendarUnavailableError, previous_session
from app.market_time import cn_now
from app.services import watchlist
from app.strategy import paper
from app.tickflow.repository import KlineRepository

from . import execution
from .attribution import study_attribution
from .decisions import Account, prioritize
from .market import VENUES, StudyUnavailableError, planning_dates, prepare_market, supported_symbols
from .models import ARMS, CURRENT_POLICY, Arm, Attempt, Config, Plan, Preview, Study
from .report import performance
from .store import Store

LOCK = RLock()


class WatchlistActions:
    def __init__(self, repo: KlineRepository) -> None:
        self.repo = repo
        self.store = Store(repo.store.data_dir)

    def _group(self, group_id: str) -> tuple[str, tuple[str, ...]]:
        group = watchlist.group_snapshot(group_id)
        if group is None:
            raise StudyUnavailableError("所选自选分组不存在")
        name, candidates = group
        return name, supported_symbols(self.repo, candidates)

    def preview(self, config: Config, at: datetime) -> Preview:
        group = watchlist.group_snapshot(config.group_id)
        if group is None:
            raise StudyUnavailableError("所选自选分组不存在")
        name, candidates = group
        symbols = supported_symbols(self.repo, candidates)
        result = Preview(
            group_name=name,
            symbols=symbols,
            excluded=tuple(s for s in candidates if s not in symbols),
            names=self.repo.get_name_map(list(symbols)),
        )
        if not 1 <= len(symbols) <= paper.MAX_POSITION_SYMBOLS:
            return result.model_copy(update={"message": "请选择包含 1–50 只可识别 A 股的自选分组"})
        note = None
        try:
            if time(9, 15) <= at.time() < time(15, 35):
                venues = {VENUES[symbol.rpartition(".")[2]] for symbol in symbols}
                signal = previous_session(at.date(), at, venues)
                if signal is not None:
                    target = at.date()
                    note = "当日开盘窗口已过，以下为只读示例。启用后等待下一次盘后生成。"
                else:
                    signal, target = planning_dates(at, symbols)
            else:
                signal, target = planning_dates(at, symbols)
            market = prepare_market(
                self.repo, signal, (symbols, symbols), set(), require_latest=not note
            )
        except (CalendarUnavailableError, StudyUnavailableError) as err:
            return result.model_copy(update={"message": str(err)})
        missing = tuple(symbol for symbol in symbols if symbol not in market.quotes)
        if missing:
            return result.model_copy(
                update={"missing": missing, "message": "部分标的缺少有效盘后行情"}
            )
        account = Account(config.capital, config.capital, {}, {}, set())
        plan = Plan(
            policy=CURRENT_POLICY,
            signal_date=signal,
            execution_date=target,
            created_at=at,
            group_name=name,
            members=symbols,
            benchmark_members=symbols,
            data_generation=market.generation,
            decisions={arm: prioritize(arm, market, account, config) for arm in ARMS},
        )
        return result.model_copy(update={"plan": plan, "message": note})

    def start(self, config: Config) -> Study:
        with LOCK, paper.PAPER_LOCK:
            study = self.store.study()
            if study:
                if study.config != config:
                    raise StudyUnavailableError("已有对照实验，分组与规则在实验期间固定")
            else:
                _, members = self._group(config.group_id)
                if not members or len(members) > paper.MAX_POSITION_SYMBOLS:
                    raise StudyUnavailableError("请选择包含 1–50 只可识别 A 股的自选分组")
                study = Study(id=uuid4().hex[:12], started_at=cn_now(), config=config, storage=2)
                self.store.save_study(study)
            if not self.store.scope(study).days():
                execution.ensure_accounts(self.store.data_dir, study)
            return study

    def archive(self) -> Study:
        with LOCK, paper.PAPER_LOCK:
            study = self.store.study()
            if study is None or not study.paused:
                raise StudyUnavailableError("请先暂停模拟对照")
            for arm in ARMS:
                _, orders = execution.check_account(self.store.data_dir, study, arm)
                if any(order["status"] == "pending" for order in orders):
                    raise StudyUnavailableError("请等待模拟委托结算后再归档")
            at = cn_now()
            store = self.store.scope(study)
            days = store.days()
            report = performance(store, study, days[0], at=at) if days else {}
            summary = report.get("summary")
            record = study.model_copy(
                update={
                    "archived_at": at,
                    "archived_through": date.fromisoformat(summary["through"]) if summary else None,
                }
            )
            attribution = {arm: study_attribution(store, record, arm) for arm in ARMS}
            self.store.archive(record, report, attribution)
            return record

    def pause(self, paused: bool) -> Study:
        with LOCK, paper.PAPER_LOCK:
            study = self.store.study()
            if not study:
                raise StudyUnavailableError("尚未启用自选对照实验")
            study = study.model_copy(update={"paused": paused})
            self.store.save_study(study)
            return study

    def generate(self, at: datetime) -> Plan:
        with LOCK:
            study = self.store.study()
            if not study or study.paused:
                raise StudyUnavailableError("自选对照实验尚未启用或已暂停")
            store = self.store.scope(study)
            days = store.days()
            previous = store.plan(days[-1]) if days else None
            first = store.plan(days[0]) if days else None
            group, members = self._group(study.config.group_id)
            if len(members) > paper.MAX_POSITION_SYMBOLS:
                raise StudyUnavailableError("当前分组超过 50 只股票，请缩小范围后生成清单")
            benchmark = first.benchmark_members if first else members
            with paper.PAPER_LOCK:
                if not previous:
                    execution.ensure_accounts(self.store.data_dir, study)
                held = execution.held_symbols(self.store.data_dir, study)
            symbols = tuple(sorted(set(members) | set(benchmark) | held))
            if not symbols:
                raise StudyUnavailableError("分组中没有可识别的 A 股")
            signal, target = planning_dates(at, symbols)
            if target in days:
                plan = store.plan(target)
                with paper.PAPER_LOCK:
                    execution.submit(store, study, plan)
                return plan
            if previous and target < previous.execution_date:
                raise StudyUnavailableError("已有更晚的执行清单，无法补生成历史委托")
            market = prepare_market(self.repo, signal, (members, benchmark), held)
            if first is None and any(symbol not in market.quotes for symbol in benchmark):
                raise StudyUnavailableError(
                    "首次实验需要分组内全部股票的当日日线，请同步自选后重试"
                )
            with paper.PAPER_LOCK:
                signal_key = signal.isoformat()
                for arm in ARMS:
                    _, orders = execution.check_account(self.store.data_dir, study, arm)
                    if any(item["status"] == "pending" for item in orders):
                        raise StudyUnavailableError("等待上一批模拟委托盘后结算")
                    if previous and previous.execution_date <= signal:
                        nav = paper.load_nav(self.store.data_dir, study.account(arm))
                        latest = max((row["date"] for row in nav), default="")
                        label = execution.LABELS[arm]
                        if latest > signal_key:
                            raise StudyUnavailableError(
                                f"{label}已结算至 {latest}，晚于信号日 {signal}，等待行情与账务对齐"
                            )
                        if latest < signal_key:
                            raise StudyUnavailableError(f"等待{label}定版 {signal} 净值")
                now = cn_now()
                if (now.date(), now.time()) >= (target, time(9, 15)):
                    raise StudyUnavailableError("已错过指定开盘委托窗口")
                plan = Plan(
                    policy=CURRENT_POLICY,
                    signal_date=signal,
                    execution_date=target,
                    created_at=now,
                    group_name=group,
                    members=members,
                    benchmark_members=benchmark,
                    data_generation=market.generation,
                    decisions={
                        arm: prioritize(
                            arm,
                            market,
                            execution.snapshot(store, study, arm, target, market),
                            study.config,
                        )
                        for arm in ARMS
                    },
                )
                store.save_plan(plan)
                execution.submit(store, study, plan)
            return plan

    def run(self, at: datetime) -> Plan:
        with LOCK:
            study = self.store.study()
            if study is None:
                raise StudyUnavailableError("尚未启用自选对照实验")
            store = self.store.scope(study)
            try:
                plan = self.generate(at)
            except (StudyUnavailableError, CalendarUnavailableError) as err:
                store.save_attempt(Attempt(at=at, state="waiting", message=str(err)))
                raise
            except Exception:
                store.save_attempt(
                    Attempt(at=at, state="failed", message="生成失败，请查看服务日志")
                )
                raise
            store.save_attempt(
                Attempt(
                    at=at,
                    state="ready",
                    message="操作清单已留档",
                    next_execution=plan.execution_date,
                )
            )
            return plan

    def _selected_study(self, key: str | None, archives: list[Study]) -> Study | None:
        current = self.store.study()
        if key is None or (current and current.id == key):
            return current
        study = next((entry for entry in archives if entry.id == key), None)
        if study is None:
            raise StudyUnavailableError("找不到指定实验")
        return study

    def attribution(self, arm: Arm, key: str | None) -> dict:
        with LOCK, paper.PAPER_LOCK:
            study = self._selected_study(key, self.store.archived())
            if not study:
                raise StudyUnavailableError("尚无可复盘实验")
            archived = self.store.archived_attribution(study, arm) if study.archived_at else None
            if archived is not None:
                return archived
            return study_attribution(self.store.scope(study), study, arm)

    def dashboard(self, selected: date | None, key: str | None = None) -> dict:
        with LOCK, paper.PAPER_LOCK:
            archives = self.store.archived()
            study = self._selected_study(key, archives)
            store = self.store.scope(study) if study else self.store
            days = store.days() if study else []
            if selected and selected not in days:
                raise StudyUnavailableError("找不到该交易日的操作清单")
            plan = store.plan(selected or days[-1]) if days else None
            result = {
                "study": study,
                "dates": days[-60:][::-1],
                "plan": plan,
                "names": {},
                "outcomes": {},
                "weeks": [],
                "summary": None,
                "coverage": None,
                "expected_sessions": None,
                "last_attempt": store.last_attempt() if study else None,
                "archives": archives,
                "issues": [],
                "accounts": {},
            }
            if not study:
                return result
            result["accounts"] = {arm: study.account(arm) for arm in ARMS}
            orders = {}
            for arm in ARMS:
                try:
                    _, arm_orders = execution.check_account(self.store.data_dir, study, arm)
                except StudyUnavailableError as err:
                    result["issues"].append(str(err))
                    arm_orders = paper.load_orders(self.store.data_dir, study.account(arm))
                orders.update({order["id"]: order for order in arm_orders})
            archived_report = self.store.archived_performance(study) if study.archived_at else None
            if archived_report is not None:
                result.update(archived_report)
            elif (
                days and not result["issues"] and (not study.archived_at or study.archived_through)
            ):
                result.update(performance(store, study, days[0], at=cn_now()))
            if plan:
                result["names"] = self.repo.get_name_map(
                    list({row.symbol for decisions in plan.decisions.values() for row in decisions})
                )
                for key, receipt in store.receipts(plan.execution_date).items():
                    order = orders.get(receipt.order_id)
                    result["outcomes"][key] = (
                        {key: order.get(key) for key in ("status", "reason", "fill_price", "fees")}
                        if order
                        else {
                            "status": "rejected" if not receipt.order_id else "missing",
                            "reason": receipt.reason,
                            "fill_price": None,
                            "fees": None,
                        }
                    )
            return result
