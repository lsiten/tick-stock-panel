"""Research pilot for the first entry of a left-side pullback."""

import polars as pl

META = {
    "id": "custom_cge_left_pullback",
    "name": "左侧回撤首笔试仓",
    "description": "研究用。首次跌破近60个交易日收盘高点的回撤线时入场，配合偏强或强势市场过滤。",
    "tags": ["策略 Wiki", "回撤", "研究"],
    "asset_types": ["stock", "etf"],
    "timeframes": ["1d"],
    "research_only": True,
    "basic_filter": {"exclude_st": True, "exclude_new_days": 60},
    "params": [
        {
            "id": "drawdown_ratio", "label": "入场回撤比例", "type": "float",
            "min": 0.05, "max": 0.6, "step": 0.01, "default": 0.2,
        },
    ],
    "scoring": {},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "python_history_legacy"
LOOKBACK_DAYS = 61
REQUIRED_FEATURES = {"close"}
ENTRY_SIGNALS = []
EXIT_SIGNALS = []
STOP_LOSS = -0.10
TAKE_PROFIT = 0.15
MAX_HOLD_DAYS = 30

RULES = """
1. 日线收盘首次跌到此前 60 个完整交易日的最高收盘价下方约 20% 时产生试仓信号。
2. 运行回测时使用偏强/强势市场过滤；排除存在重大基本面恶化的标的需要研究者另行核对。
3. 敞口上限默认在 Wiki 研究页设为 10%，使用次日开盘入场，后续分档加仓留作后续独立验证。
4. 10% 成本止损、15% 止盈和 30 个交易日持有上限是本版研究假设。
"""


def filter_history(df: pl.DataFrame, params: dict[str, float]) -> pl.DataFrame:
    """Return first crossings after a full, strictly prior price window."""
    drawdown = float(params.get("drawdown_ratio", 0.2))
    if df.is_empty() or not 0.05 <= drawdown <= 0.6:
        return df.head(0)
    close = pl.col("close")
    valid_close = pl.when(close.is_finite() & (close > 0)).then(close)
    peak = valid_close.rolling_max(60).shift(1).over("symbol")
    history = df.sort(["symbol", "date"]).with_columns(
        (valid_close <= peak * (1 - drawdown)).alias("_cge_crossed"),
    )
    crossed = pl.col("_cge_crossed")
    return history.filter(crossed & (~crossed.shift(1).over("symbol"))).drop("_cge_crossed")
