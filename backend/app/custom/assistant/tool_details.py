"""Model-facing tool summaries with bounded access to the original contracts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints, ValidationError


class ToolDetailsRequest(BaseModel):
    names: list[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]] = Field(
        min_length=1, max_length=3,
    )


def _compact_parameters(schema: dict[str, Any]) -> dict[str, Any]:
    compact = {key: value for key, value in schema.items() if key != "description"}
    for key in ("properties", "patternProperties"):
        if key in compact:
            compact[key] = {name: _compact_parameters(value) for name, value in compact[key].items()}
    for key in ("items", "additionalProperties"):
        if isinstance(compact.get(key), dict):
            compact[key] = _compact_parameters(compact[key])
    for key in ("anyOf", "allOf", "oneOf"):
        if key in compact:
            compact[key] = [_compact_parameters(value) for value in compact[key]]
    return compact


def model_tool_schemas(schemas: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep all tools callable and retain validation keywords in their compact schemas."""
    result = []
    for schema in schemas:
        function = schema["function"]
        result.append({**schema, "function": {
            **function, "parameters": _compact_parameters(function["parameters"]),
        }})
    result.append({
        "type": "function",
        "function": {
            "name": "describe_tools",
            "description": "只读查询最多三个工具的完整参数说明、默认值和单位，适合在参数不明确时使用。",
            "parameters": ToolDetailsRequest.model_json_schema(),
        },
    })
    return result


def describe_tools(args: Mapping[str, Any], schemas: Sequence[dict[str, Any]]) -> dict[str, Any]:
    try:
        request = ToolDetailsRequest.model_validate(args)
    except ValidationError:
        return {"ok": False, "error": "请通过 names 提供 1 到 3 个已列出的工具名。"}
    by_name = {entry["function"]["name"]: entry["function"] for entry in schemas}
    names = list(dict.fromkeys(request.names))
    tools = [by_name[name] for name in names if name in by_name]
    missing = [name for name in names if name not in by_name]
    return {"ok": True, "result": {"tools": tools, "unknown": missing}}
