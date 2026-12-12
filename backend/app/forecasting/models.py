"""Contracts and probability scoring for daily A-share forecasts."""

from collections import Counter
from datetime import date, datetime
from statistics import fmean
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .research_evidence import ForecastResearchEvidence

Direction = Literal["up", "flat", "down"]
ModelName = Literal["ma20", "ma5", "base_rate"]
DIRECTIONS: tuple[Direction, ...] = ("flat", "up", "down")
WINDOWS: dict[ModelName, int] = {"ma20": 20, "ma5": 5, "base_rate": 1}
MIN_EVALUATED = 20
FLAT_THRESHOLD = 0.005


class ForecastSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    symbols: list[str] = Field(default_factory=list, max_length=50)
    notify_feishu: bool = False

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("预测标的不能重复")
        if self.enabled and not self.symbols:
            raise ValueError("开启自动预测前请先添加标的")
        return self


class Prediction(BaseModel):
    direction: Direction
    model: ModelName
    sample_size: int
    evaluated_sessions: int
    brier_scores: dict[ModelName, float]
    forecasts: dict[ModelName, dict[Direction, float]]


class Actual(BaseModel):
    direction: Direction
    return_pct: float
    open: float
    high: float
    low: float
    close: float


AdviceSignal = Literal["up", "flat", "down", "small_sample", "close_probabilities"]


class OperationAdvice(BaseModel):
    rule_version: Literal[1] = 1
    signal: AdviceSignal
    holding: str
    without_position: str
    reassess: str = ""

    def message(self) -> str:
        return " ".join(filter(None, (self.holding, self.without_position, self.reassess)))


class ForecastProvenance(BaseModel):
    created_at: datetime
    model_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    inputs_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    inputs_version: int | None = None


class DailyForecast(BaseModel):
    version: Literal[1] = 1
    date: date
    created_at: datetime
    data_through: date
    stocks: dict[str, Prediction]
    skipped: dict[str, str] = Field(default_factory=dict)
    advice: dict[str, OperationAdvice] = Field(default_factory=dict)
    research: dict[str, ForecastResearchEvidence] = Field(default_factory=dict)
    provenance: dict[str, ForecastProvenance] = Field(default_factory=dict)


def operation_advice(prediction: Prediction) -> OperationAdvice:
    """Build the display and delivery plan from the same archived prediction."""
    ranked = sorted(prediction.forecasts[prediction.model].values(), reverse=True)
    if prediction.sample_size < 20:
        return OperationAdvice(signal="small_sample",
            holding=f"样本偏少（{prediction.sample_size} 个），持有按原风控。",
            without_position="未持有先观察。")
    if ranked[0] - ranked[1] + 1e-12 < 0.05:
        return OperationAdvice(signal="close_probabilities", holding="前两种情景概率接近，持有暂缓加仓。",
            without_position="未持有先观望。", reassess="等价格脱离昨收附近并企稳后再评估。")
    holding, without_position, reassess = {
        "up": ("回踩昨收后企稳，持有可续持。", "未持有可按计划试仓。", "跌破昨收且未收回，暂停加仓。"),
        "flat": ("围绕昨收震荡，持有按原计划管理。", "未持有避免追涨。", "等方向确认后再评估。"),
        "down": ("反抽未收复昨收，持有按原风控考虑减仓。", "未持有先观望。", "站回昨收后重评。"),
    }[prediction.direction]
    return OperationAdvice(signal=prediction.direction, holding=holding,
                           without_position=without_position, reassess=reassess)


ProbabilityGate = Literal["missing_forecast", "small_sample", "not_up", "below_margin", "allowed"]


def probability_gate(prediction: Prediction | None, margin: float) -> ProbabilityGate:
    """Explain the first gate that blocks a candidate entry."""
    if prediction is None:
        return "missing_forecast"
    if prediction.sample_size < 20:
        return "small_sample"
    if prediction.direction != "up":
        return "not_up"
    probability = prediction.forecasts[prediction.model]
    advantage = probability["up"] - max(probability["flat"], probability["down"])
    return "allowed" if advantage + 1e-12 >= margin else "below_margin"


def allows_probability_entry(prediction: Prediction, margin: float) -> bool:
    return probability_gate(prediction, margin) == "allowed"


def shadow_advice(prediction: Prediction, evidence: ForecastResearchEvidence) -> str | None:
    if evidence.blockers:
        return None
    if allows_probability_entry(prediction, evidence.probability_margin):
        return "影子建议：空仓可按原规则等站上 MA20 且满足买价上限后试仓，持仓沿用原退出规则。"
    return "影子建议：空仓暂缓新开仓，等上涨概率优势恢复，持仓沿用原退出规则。"


def classify(change: float) -> Direction:
    if abs(change) <= FLAT_THRESHOLD + 1e-12:
        return "flat"
    return "up" if change > 0 else "down"


def _state(prices: list[float], index: int, window: int) -> Direction:
    return classify(prices[index] / fmean(prices[index - window + 1:index + 1]) - 1)


def _estimate(
    prices: list[float], window: int, eligible_outcomes: frozenset[int] | None,
) -> tuple[dict[Direction, float], int]:
    current = _state(prices, len(prices) - 1, window)
    counts = Counter(
        classify(prices[i + 1] / prices[i] - 1)
        for i in range(window - 1, len(prices) - 1)
        if (eligible_outcomes is None or i in eligible_outcomes) and _state(prices, i, window) == current
    )
    samples = counts.total()
    return {d: (counts[d] + 2) / (samples + 6) for d in DIRECTIONS}, samples


def brier_score(probabilities: dict[Direction, float], direction: Direction) -> float:
    return sum((probability - (label == direction)) ** 2 for label, probability in probabilities.items())


def _scores(
    history: list[tuple[Prediction, Direction]], *, canonical: bool = False,
) -> dict[ModelName, float]:
    if not history:
        return {}
    return {
        model: fmean(
            brier_score(
                {label: prediction.forecasts[model][label] for label in DIRECTIONS}
                if canonical else prediction.forecasts[model],
                direction,
            )
            for prediction, direction in history
        )
        for model in WINDOWS
    }


def scores(history: list[tuple[Prediction, Actual]]) -> dict[ModelName, float]:
    return _scores([(prediction, actual.direction) for prediction, actual in history])


def predict(prices: list[float], history: list[tuple[Prediction, Actual]]) -> Prediction:
    return predict_from_directions(prices, [(prediction, actual.direction) for prediction, actual in history])


def predict_from_directions(
    prices: list[float], history: list[tuple[Prediction, Direction]], *,
    eligible_outcomes: frozenset[int] | None = None,
) -> Prediction:
    """Use only already settled predictions when choosing the active model."""
    estimates = {model: _estimate(prices, size, eligible_outcomes) for model, size in WINDOWS.items()}
    brier = _scores(history, canonical=eligible_outcomes is not None)
    active: ModelName = history[-1][0].model if history else "ma20"
    if len(history) >= MIN_EVALUATED:
        candidate = min(brier, key=brier.__getitem__)
        if brier[candidate] + 0.02 <= brier[active]:
            active = candidate
    probabilities, samples = estimates[active]
    return Prediction(
        direction=max(DIRECTIONS, key=probabilities.__getitem__),
        model=active,
        sample_size=samples,
        evaluated_sessions=len(history),
        brier_scores=brier,
        forecasts={key: value[0] for key, value in estimates.items()},
    )
