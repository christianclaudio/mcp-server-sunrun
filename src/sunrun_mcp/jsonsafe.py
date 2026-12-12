"""Map non-finite floats to None so tool results stay JSON-safe.

FastMCP 4.2 rejects NaN, Infinity, and -Infinity in tool results
(https://github.com/PrefectHQ/fastmcp/pull/5665). ``httpx`` decodes JSON with
the stdlib decoder, which accepts those tokens, so an upstream body can carry
them into a tool result.
"""

from __future__ import annotations

import math
from typing import Any


def finite_or_none(value: Any) -> Any:
    """Return ``value`` with non-finite floats replaced by None.

    Walks dict, list, and tuple recursively and returns new containers. Bool,
    int, str, and finite floats are unchanged.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: finite_or_none(item) for key, item in value.items()}
    if isinstance(value, list):
        return [finite_or_none(item) for item in value]
    if isinstance(value, tuple):
        return tuple(finite_or_none(item) for item in value)
    return value
