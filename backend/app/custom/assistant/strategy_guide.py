"""Select the matching strategy contract while keeping shared restrictions."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TypedDict


class StrategyGuideError(ValueError):
    """The requested topic or its installed reference could not be loaded."""


class StrategyGuide(TypedDict):
    guide: str
    next: str


_PROMPTS = Path(__file__).resolve().parents[2] / "strategy" / "prompts"
_TOPICS = {
    "daily": ("文件结构", "何时使用 filter_history", "日线常用字段"),
    "minute": ("minute_filter 分钟策略",),
    "matrix": ("matrix_native 文件结构", "日线常用字段"),
}
_SHARED = ("必须遵守", "信号使用", "不可直接引用的数据")


def read_strategy_guide(topic: str | None) -> StrategyGuide:
    if topic is not None and (not isinstance(topic, str) or topic not in _TOPICS):
        raise StrategyGuideError("guide_topic 可选 daily、minute 或 matrix。")
    try:
        text = (_PROMPTS / "strategy-guide-compact.md").read_text(encoding="utf-8")
    except OSError as exc:
        if topic is not None:
            raise StrategyGuideError("策略编写专题不可用，请检查安装。") from exc
        try:
            text = (_PROMPTS / "strategy-example.md").read_text(encoding="utf-8")
        except OSError as fallback_exc:
            raise StrategyGuideError("策略编写规范文件缺失，无法生成策略。") from fallback_exc
    if topic is not None:
        selected = {*_SHARED, *_TOPICS[topic]}
        sections = dict(re.findall(r"^## ([^\n]+)\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL))
        if selected.difference(sections):
            raise StrategyGuideError("策略编写专题不完整，请检查安装。")
        text = "\n\n".join(f"## {title}\n{body.strip()}" for title, body in sections.items() if title in selected)
    return {
        "guide": text,
        "next": "按此规范编写完整策略文件，再调用 create_strategy（不带 show_guide）保存草稿。",
    }
