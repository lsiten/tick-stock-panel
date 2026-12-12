"""Versioned inputs and records for the research wiki."""

from datetime import date
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    JsonValue,
    StringConstraints,
    model_validator,
)

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Symbol = Annotated[str, StringConstraints(pattern=r"^[0-9]{6}\.(SH|SZ|BJ)$")]
StrategyId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
RunId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
HoldoutDesign = Literal["historical", "prospective"]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceInput(Record):
    title: Title
    url: AnyHttpUrl | None = None
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=35000)]


class Source(Record):
    id: str
    created_at: str
    title: Title
    url: AnyHttpUrl | None = None


class SourceDetail(Source):
    content: str


class Citation(Record):
    source_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    locator: Title


class PageInput(Record):
    slug: Slug
    title: Title
    kind: Literal["concept", "setup", "review"]
    body: Text
    scope: Title
    citations: tuple[Citation, ...] = Field(min_length=1, max_length=20)
    related: tuple[Slug, ...] = Field(default=(), max_length=16)


class PageEdit(PageInput):
    expected_revision: int = Field(default=0, ge=0)


class Page(PageInput):
    revision: int = Field(ge=1)
    updated_at: str


class DraftRequest(Record):
    source_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    focus: Annotated[str, StringConstraints(strip_whitespace=True, max_length=400)] = ""
    pair_id: UUID | None = None


class PackageInput(Record):
    source: SourceInput
    pages: tuple[PageEdit, ...] = Field(min_length=1, max_length=100)


class Pair(Record):
    symbol: Symbol
    strategy_id: StrategyId
    asset_type: Literal["stock", "etf"] = "stock"
    page_slug: Slug | None = None
    hypothesis: Text


class RunInput(Record):
    run_id: RunId
    sample: Literal["development", "holdout"]
    baseline_run_id: RunId | None = None
    holdout_plan_id: UUID | None = None


class HoldoutSpec(Record):
    start: date
    end: date
    params: dict[str, str | bool | FiniteFloat]
    exposure: FiniteFloat = Field(gt=0, le=1)
    strong: bool
    reference_run_id: RunId | None = None
    data_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def valid_window(self) -> Self:
        if self.end < self.start:
            raise ValueError("留出样本开始日期不得晚于结束日期")
        return self


class HoldoutPlan(HoldoutSpec):
    id: UUID
    created_at: str
    effective_params: dict[str, JsonValue] | None = None
    execution_config: dict[str, JsonValue] | None = None
    strategy_sha256: str | None = None
    runtime: dict[str, JsonValue] | None = None
    design: HoldoutDesign | None = None


class FeedbackInput(Record):
    conclusion: Literal["observe", "supported", "rejected", "insufficient"]
    note: Text


class Feedback(FeedbackInput):
    id: UUID
    recorded_at: str
