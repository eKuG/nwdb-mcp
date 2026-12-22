"""The one JSON serializer the server speaks with.

Two places measure and emit responses: the MCP dispatcher (TextContent) and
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


def estimate_wire_tokens(value: Any) -> int:
    """Token estimate of what a tool result actually COSTS on the wire.

    The MCP dispatcher sends every result TWICE: once as a TextContent block
    (`serialize.dumps(result)`) and once as `structured_content`, which the SDK
    serializes again. Measuring only one copy undercounted the wire by about 2x
    (round-12 #12), so a response trimmed "to the budget" could still ship
    double it. Every budget gate measures with this estimator."""
    return 2 * estimate_tokens(value)