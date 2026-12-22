"""Configuration: where to find a running nightswatchDB instance.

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
        return f"http://{host}:{port}"

    @property
    def pg_dsn(self) -> str:
        # The configured host is used, not a hardcoded localhost: a DSN that
        # ignores NWDB_PG_ADDR's host would silently connect to the wrong server.
        host, port = self.split(self.pg_addr, 4322)
        # Read-only SQL over the PG wire; the user/any database name is a formality.
        return f"postgresql://{host}:{port}/nwdb"

    @staticmethod
    def split(addr: str, default_port: int) -> tuple[str, str]:
        if ":" in addr:
            host, port = addr.rsplit(":", 1)
            return (host or "127.0.0.1", port or str(default_port))
        return (addr, str(default_port))


def load() -> Config:
    return Config()
