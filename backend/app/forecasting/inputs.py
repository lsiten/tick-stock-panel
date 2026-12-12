"""Canonical inputs for reconstructing a sealed stock forecast."""

from datetime import date
from itertools import pairwise
from json import dumps
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import Direction, Prediction, predict_from_directions

InputDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ClosingPrice = Annotated[float, Field(gt=0, allow_inf_nan=False)]
ForecastCheckStatus = Literal["verified", "missing_legacy", "mismatch"]


class ForecastCheck(BaseModel):
    """Persist the outcome of resolving and recomputing an archive entry."""

    model_config = ConfigDict(frozen=True)
    status: ForecastCheckStatus
    inputs_sha256: InputDigest | None = None


class ForecastInputs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1] = 1
    symbol: str = Field(pattern=r"^\d{6}\.(SH|SZ|BJ)$")
    target: date
    data_through: date
    model_version: InputDigest
    daily: tuple[tuple[date, ClosingPrice], ...] = Field(min_length=65, max_length=250)
    sessions: tuple[date, ...] = Field(min_length=2, max_length=371)
    history: tuple[tuple[date, Prediction, Direction], ...] = Field(max_length=60)

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        bars = tuple(day for day, _ in self.daily)
        observed = tuple(day for day, _, _ in self.history)
        if (
            bars[-1] != self.data_through
            or self.target <= self.data_through
            or self.sessions[-1] != self.data_through
            or tuple(sorted(set(self.sessions))) != self.sessions
            or tuple(sorted(set(bars))) != bars
            or tuple(sorted(set(observed))) != observed
            or any(day > self.data_through for day in observed)
        ):
            raise ValueError("预测输入日期与数据截止日不一致")
        return self

    def canonical(self) -> bytes:
        return dumps(
            self.model_dump(mode="json"), sort_keys=True, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")

    def prediction(self) -> Prediction:
        return predict_from_directions(
            [price for _, price in self.daily],
            [(prediction, direction) for _, prediction, direction in self.history],
            eligible_outcomes=adjacent_outcomes([day for day, _ in self.daily], self.sessions),
        )


def adjacent_outcomes(bars: list[date], sessions: tuple[date, ...]) -> frozenset[int]:
    next_session = dict(pairwise(sessions))
    return frozenset(i for i, (left, right) in enumerate(pairwise(bars)) if next_session.get(left) == right)
