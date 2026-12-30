from __future__ import annotations

import math
import os
from collections.abc import Mapping


def read_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    token = raw.strip().lower()
    if token in {"1", "true", "yes", "y", "on"}:
        return True
    if token in {"0", "false", "no", "n", "off"}:
        return False
    return default


def read_int_env(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def read_float_env(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def read_seconds_env(*names: str, default: float | None, env: Mapping[str, str] | None = None) -> float | None:
    """The first of ``names`` that holds a time something can wait for.

    Zero, a negative number, nan and inf count as not set, like text that is no
    number: a request with such a timeout fails before it is sent.
    """
    source = os.environ if env is None else env
    for name in names:
        try:
            seconds = float(source.get(name) or 0)
        except ValueError:
            continue
        if seconds > 0 and math.isfinite(seconds):
            return seconds
    return default


def read_csv_env(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    values = tuple(item.strip() for item in os.getenv(name, "").split(",") if item.strip())
    return values or default
