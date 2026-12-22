"""Configuration: where to find a running NightsWatchDB instance.

Personal-run defaults are loopback. nwdb has no auth or TLS, so the server
inherits that: bind loopback, and put it behind a gateway with API keys if it
ever leaves the laptop.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class Config:
    """Where the nwdb listeners live.

    Each field reads an env var (a flag wins); the defaults match nwdb's own
    loopback defaults so a stock `nightswatchdb` run just works.
    """

    api_addr: str = field(default_factory=lambda: os.environ.get("NWDB_API_ADDR", "127.0.0.1:4320"))
    pg_addr: str = field(default_factory=lambda: os.environ.get("NWDB_PG_ADDR", "127.0.0.1:4322"))

    # Server-enforced token budgets (the context-economy contract).
    max_response_tokens: int = field(default_factory=lambda: int(os.environ.get("NWDB_MCP_MAX_TOKENS", "12000")))
    digest_default: bool = field(default_factory=lambda: os.environ.get("NWDB_MCP_DIGEST", "1").lower() != "0")

    @property
    def api_url(self) -> str:
        host, port = self.split(self.api_addr, 4320)
        return f"http://{_bracketed(host)}:{port}"

    @property
    def pg_dsn(self) -> str:
        # The configured host is used, not a hardcoded localhost: a DSN that
        # ignores NWDB_PG_ADDR's host would silently connect to the wrong server.
        host, port = self.split(self.pg_addr, 4322)
        # Read-only SQL over the PG wire; the user/any database name is a formality.
        return f"postgresql://{_bracketed(host)}:{port}/nwdb"

    @staticmethod
    def split(addr: str, default_port: int) -> tuple[str, str]:
        # Bracket-aware: an IPv6 literal keeps its colons inside "[...]", so a
        # bare rsplit on ":" tears "[::1]:4322" apart. A leading "[" is the
        # bracket; the port is whatever follows "]:" (or nothing).
        if addr.startswith("["):
            host, sep, rest = addr[1:].partition("]")
            if sep:
                return (host, rest[1:] if rest.startswith(":") and rest[1:]
                        else str(default_port))
            return (addr, str(default_port))        # malformed bracket: pass through
        if addr.count(":") > 1:
            # A bare IPv6 literal ("::1", "2001:db8::1"): more than one colon
            # cannot be host:port, so the whole string is the host and the
            # default port applies. (Bracket it for an explicit port.)
            return (addr, str(default_port))
        if ":" in addr:
            host, port = addr.rsplit(":", 1)
            return (host or "127.0.0.1", port or str(default_port))
        return (addr, str(default_port))


def _bracketed(host: str) -> str:
    """An IPv6 literal must ride in brackets inside a URL; a bare one would
    parse as host + garbage port. Hosts without a colon pass through."""
    if ":" in host and not host.startswith("["):
        return "[" + host + "]"
    return host


def load() -> Config:
    return Config()
