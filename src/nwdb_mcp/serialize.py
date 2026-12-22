"""The one JSON serializer the server speaks with.

Two places measure and emit responses — the MCP dispatcher (TextContent) and
the digest's token estimator. If they serialize differently, the estimate lies:
`json.dumps` escapes non-ASCII to \\uXXXX by default, so a response full of
non-English text serializes far longer on the wire than an estimator that used
`ensure_ascii=False` measured. Both therefore go through `dumps()` here, and the
estimator measures exactly what the dispatcher will send.
"""
from __future__ import annotations

import json
from typing import Any


def dumps(value: Any) -> str:
    """The canonical serialization: compact-safe, non-ASCII preserved."""
    return json.dumps(value, default=str, ensure_ascii=False)


def estimate_tokens(value: Any) -> int:
    """Token estimate of the FINAL serialized form (~4 chars per token)."""
    if not isinstance(value, str):
        value = dumps(value)
    return max(1, len(value) // 4)