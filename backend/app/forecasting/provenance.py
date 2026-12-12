"""Fingerprint loaded Python modules on source and packaged installations."""

from functools import lru_cache
from hashlib import sha256
from importlib import import_module
from marshal import dumps
from types import CodeType


def _portable(code: CodeType) -> CodeType:
    return code.replace(
        co_filename="",
        co_consts=tuple(_portable(value) if isinstance(value, CodeType) else value for value in code.co_consts),
    )


@lru_cache(maxsize=16)
def implementation_digest(modules: tuple[str, ...]) -> str:
    digest = sha256()
    for name in modules:
        spec = import_module(name).__spec__
        get_code = getattr(spec.loader, "get_code", None) if spec else None
        code = get_code(name) if get_code else None
        if not isinstance(code, CodeType):
            raise RuntimeError(f"无法核验已安装模块版本：{name}")
        digest.update(name.encode())
        digest.update(sha256(dumps(_portable(code), 2)).digest())
    return digest.hexdigest()


def forecast_model_version() -> str:
    return implementation_digest((
        "app.forecasting.calendar", "app.forecasting.inputs", "app.forecasting.models",
        "app.forecasting.service", "app.forecasting.store",
    ))
