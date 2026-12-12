"""Versioned records for the forward paper experiment."""

from datetime import date, datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

Arm = Literal["benchmark", "rules", "forecast"]
ARMS: tuple[Arm, ...] = ("benchmark", "rules", "forecast")
Action = Literal["buy", "reduce", "exit", "hold", "watch", "wait"]
CURRENT_POLICY: Final = "ma20-v2"


class Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    group_id: str = Field(min_length=1, max_length=128)
    capital: float = Field(default=100_000, ge=10_000, le=100_000_000)
    max_positions: int = Field(default=5, ge=1, le=20)
    exposure_pct: float = Field(default=0.6, ge=0.05, le=1)
    max_gap_pct: float = Field(default=0.02, ge=0, le=0.1)
    commission_pct: float = Field(default=0.00025, ge=0, le=0.01)
    stamp_tax_pct: float = Field(default=0.0005, ge=0, le=0.01)
    slippage_bps: float = Field(default=5, ge=0, le=100)


class Study(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: Literal[1] = 1
    id: str = Field(pattern=r"^[a-f0-9]{12}$")
    started_at: datetime
    config: Config
    paused: bool = False
    storage: Literal[1, 2] = 1
    archived_at: datetime | None = None
    archived_through: date | None = None

    def account(self, arm: Arm) -> str:
        return f"wl-{self.id}-{arm}"


class Decision(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    symbol: str
    action: Action
    reason: str
    held: int = 0
    qty: int = 0
    raw_close: float | None = None
    max_buy_price: float | None = None
    expected_weight: float | None = None
    momentum: float | None = None
    forecast_up: float | None = None


class Plan(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: Literal[1] = 1
    policy: Literal["ma20-v1", "ma20-v2"] = "ma20-v1"
    signal_date: date
    execution_date: date
    created_at: datetime
    group_name: str
    members: tuple[str, ...]
    benchmark_members: tuple[str, ...]
    data_generation: str
    decisions: dict[Arm, tuple[Decision, ...]]


class Receipt(BaseModel):
    order_id: str | None = None
    reason: str | None = None


class Preview(BaseModel):
    group_name: str
    symbols: tuple[str, ...]
    excluded: tuple[str, ...]
    missing: tuple[str, ...] = ()
    message: str | None = None
    plan: Plan | None = None
    names: dict[str, str] = Field(default_factory=dict)


class Attempt(BaseModel):
    at: datetime
    state: Literal["ready", "waiting", "failed"]
    message: str
    next_execution: date | None = None
