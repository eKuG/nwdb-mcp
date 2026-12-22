"""Tests for address parsing (round-12 #16: IPv6).

`[::1]:4322` was torn apart by naive `:` splitting: config.split's rsplit took
the port from inside the brackets on a bare literal, and pg.py's _parse split at
the FIRST colon (host "[", port ":1]:4322"). URLs built from a bare IPv6 host
need the brackets back so httpx and pg8000 can parse them.
"""
from nwdb_mcp.config import Config


def test_split_variants():
    assert Config.split("127.0.0.1:4322", 4320) == ("127.0.0.1", "4322")
    assert Config.split("example.host", 4320) == ("example.host", "4320")
    # Bracketed IPv6: brackets gone, port after "]:" kept.
    assert Config.split("[::1]:4322", 4322) == ("::1", "4322")
    assert Config.split("[2001:db8::1]:5433", 4322) == ("2001:db8::1", "5433")
    # Bare IPv6 literal (no brackets, no way to tell it from host:port): the
    # whole thing is the host, the default port applies.
    assert Config.split("::1", 4322) == ("::1", "4322")
    # Bracketed with no port.
    assert Config.split("[::1]", 4322) == ("::1", "4322")


def test_urls_wrap_ipv6_in_brackets():
    c = Config(api_addr="[::1]:4320", pg_addr="[::1]")
    assert c.api_url == "http://[::1]:4320"
    assert c.pg_dsn == "postgresql://[::1]:4322/nwdb"
    # A host that lost its brackets (bare literal, default port) gets them back.
    c = Config(api_addr="::1", pg_addr="2001:db8::1")
    assert c.api_url == "http://[::1]:4320"
    assert c.pg_dsn == "postgresql://[2001:db8::1]:4322/nwdb"


def test_ipv4_and_hostname_urls_unchanged():
    c = Config(api_addr="127.0.0.1:4320", pg_addr="db.internal:5432")
    assert c.api_url == "http://127.0.0.1:4320"
    assert c.pg_dsn == "postgresql://db.internal:5432/nwdb"