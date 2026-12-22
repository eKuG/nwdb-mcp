"""Unit tests for the PG-wire client (no live DB needed).

The row-limit WRAPPING is the security-relevant part: `SELECT *` over a wide
table must be capped at the SOURCE (server-side LIMIT), because pg8000 buffers
whatever the server sends. A client-side-only cap would not bound memory. The
statement PARSER behind the wrap decides what may be wrapped at all (comments,
quotes, dollar-quotes, terminators: every wire form probed live). Live-wire
behaviour (the wrap actually executing, truncation flags) is covered by
tests/test_integration.py.
"""
import pytest

from nwdb_mcp import pg


def test_row_limited_wraps_select_and_with():
    wrapped = pg._row_limited("SELECT x FROM spans", 100)
    assert wrapped.startswith("SELECT * FROM (")
    assert "SELECT x FROM spans" in wrapped
    # +1: the extra row is how truncation is DETECTED, never returned.
    assert wrapped.endswith("LIMIT 101")

    wrapped = pg._row_limited("WITH g AS (SELECT 1) SELECT * FROM g", 50)
    assert "WITH g AS (SELECT 1) SELECT * FROM g" in wrapped
    assert wrapped.endswith("LIMIT 51")


def test_row_limited_strips_trailing_semicolons():
    # Inside a subquery a semicolon is a syntax error: strip before wrapping.
    wrapped = pg._row_limited("SELECT 1 AS x;  ", 10)
    assert ";" not in wrapped
    assert "SELECT 1 AS x" in wrapped
    assert wrapped.endswith("LIMIT 11")


def test_row_limited_strips_semicolon_followed_by_comments():
    """`SELECT 1; -- report` is VALID on the wire (verified)
    but ends with comment trivia, so the old ends-with(";") strip missed the
    semicolon and the wrap died on a syntax error inside the subquery, a false
    failure the wrapping itself introduced."""
    for q in ("SELECT 1; -- report",
              "SELECT 1; /* report */",
              "SELECT 1; -- one\n-- two\n",
              "SELECT 1 ;\n/* trailing */ ;"):
        wrapped = pg._row_limited(q, 10)
        assert ";" not in wrapped, q + ": terminator survived the strip"
        assert "SELECT 1" in wrapped, q
        assert wrapped.endswith("LIMIT 11"), q


def test_row_limited_treats_quoted_semicolons_as_content():
    # A `;` inside a string/comment/identifier/dollar-quote is NOT a terminator:
    # all these forms are valid single statements (verified live), so the wrap
    # must keep them intact instead of splitting or mangling them.
    for q in ("SELECT 'a;b' AS s",
              "SELECT $$a;b$$ AS s",
              "SELECT $tag$a;b$tag$ AS s",
              'SELECT 1 AS "a;b"',
              r"SELECT E'a\'b' AS s",
              "SELECT 1 -- ; note\n"):
        wrapped = pg._row_limited(q, 10)
        assert wrapped.startswith("SELECT * FROM ("), q + ": not wrapped"
        body = wrapped[len("SELECT * FROM (\n"):-len("\n) AS nwdb_sql_row_limit LIMIT 11")]
        assert body.strip() == q.strip(), q + ": statement text was altered"


def test_row_limited_rejects_multiple_statements():
    """nwdb accepts `SELECT 1; SELECT 2` (verified), but a subquery cannot hold
    two statements, and passing them through unwrapped would bypass the row cap
    entirely. The parser must refuse, not silently pass or half-wrap."""
    with pytest.raises(ValueError, match="statements"):
        pg._row_limited("SELECT 1 AS x; SELECT 2 AS y", 10)
    # A trailing empty statement is NOT multiple statements (nwdb accepts `;;`).
    assert pg._row_limited("SELECT 1 AS x;;", 10).endswith("LIMIT 11")


def test_row_limited_rejects_statements_hidden_by_carriage_return():
    """A `--` comment ends at the first \r as well, not just at \n: nwdb's
    tokenizer (sqlparser) ends a line comment at CR, while this scanner only
    watched for \n. A `;` after the \r then hid inside "comment" and multiple
    statements slipped past the check, with the row cap landing on one of them
    (the balanced variant was executed uncapped live before the fix)."""
    with pytest.raises(ValueError, match="statements"):
        pg._row_limited("SELECT 1 AS x -- hide me\r; SELECT 2 AS y", 10)
    with pytest.raises(ValueError, match="statements"):
        pg._row_limited("SELECT 1) AS t -- x\r; SELECT (2", 10)


def test_row_limited_strips_semicolon_before_carriage_return_comment():
    """`SELECT 1 -- done\r` is one valid statement (trailing comment trivia),
    like its \n form: the earlier semicolon must still be stripped for the wrap.
    For CRLF the leftover \n is plain whitespace."""
    for q in ("SELECT 1 AS x; -- done\r",
              "SELECT 1 AS x; -- done\r\n"):
        wrapped = pg._row_limited(q, 10)
        assert ";" not in wrapped, q + ": terminator survived the strip"
        assert "SELECT 1 AS x" in wrapped, q
        assert wrapped.endswith("LIMIT 11"), q


def test_row_limited_handles_leading_empty_statements():
    """A leading `;` is valid on the wire (verified) and used to bypass the head
    check outright (`;SELECT …` heads with `;`). Empty-statement semicolons are
    removed so the statement can be wrapped; leading comments still ride along."""
    wrapped = pg._row_limited(";SELECT 1 AS x", 10)
    assert wrapped.startswith("SELECT * FROM (")
    assert ";SELECT" not in wrapped
    wrapped = pg._row_limited("; -- c\nSELECT 1 AS x", 10)
    assert wrapped.startswith("SELECT * FROM (")
    wrapped = pg._row_limited("-- c\n; SELECT 1 AS x", 10)
    assert wrapped.startswith("SELECT * FROM (")


def test_row_limited_sees_through_leading_comments():
    # A leading comment must not hide the real statement head: valid scans led
    # by comments bypassed the naive first-word check entirely.
    wrapped = pg._row_limited("-- find spans\nSELECT x FROM spans", 100)
    assert wrapped.startswith("SELECT * FROM (")
    assert "-- find spans" in wrapped          # comment preserved verbatim
    assert wrapped.endswith("LIMIT 101")

    wrapped = pg._row_limited("/* hi */ SELECT x FROM spans", 100)
    assert wrapped.startswith("SELECT * FROM (")
    assert wrapped.endswith("LIMIT 101")

    # Alternating trivia kinds: both must be skipped before the head check.
    wrapped = pg._row_limited("/* hi */\n-- lead\nSELECT 1 AS x", 10)
    assert wrapped.startswith("SELECT * FROM (")


def test_row_limited_counts_nested_block_comments():
    # nwdb nests block comments (verified live): `/* a /* b */ c */ SELECT 1`
    # is ONE comment. A first-`*/`-wins scan heads at `c */ …` and lets the
    # scan bypass the wrap, so depth must be counted.
    wrapped = pg._row_limited("/* a /* b */ c */ SELECT x FROM generate_series(1,9) g(x)", 10)
    assert wrapped.startswith("SELECT * FROM (")
    assert wrapped.endswith("LIMIT 11")


def test_row_limited_wraps_paren_selects_and_glued_tokens():
    # (SELECT …) is a valid row scan nwdb accepts (verified live).
    wrapped = pg._row_limited("(SELECT x FROM spans)", 100)
    assert wrapped.startswith("SELECT * FROM (")

    # SELECT*FROM tokenizes as one word; \b must still match it.
    wrapped = pg._row_limited("SELECT*FROM generate_series(1,3) AS t(x)", 10)
    assert wrapped.startswith("SELECT * FROM (")


def test_row_limited_word_boundaries_and_invalid_trivia():
    # SELECTED is not a scan: it must not be wrapped.
    assert pg._row_limited("SELECTED AS x", 10) == "SELECTED AS x"
    # Unterminated trivia is an invalid statement (server rejects with 42601);
    # leave it alone rather than produce a confusing wrapped error.
    assert pg._row_limited("-- nothing after this", 10) == "-- nothing after this"
    assert pg._row_limited("/* oops SELECT 1", 10) == "/* oops SELECT 1"
    # Case-insensitive head.
    assert pg._row_limited("select 1 as x", 10).startswith("SELECT * FROM (")


def test_row_limited_passes_other_statements_through():
    # EXPLAIN returns a small plan and must NOT be wrapped (it is not a scan).
    assert pg._row_limited("EXPLAIN SELECT 1", 100) == "EXPLAIN SELECT 1"
    # Degenerate input never produces a broken wrap.
    assert pg._row_limited("   ", 10) == "   "
    assert pg._row_limited(";", 10) == ";"


def test_row_limited_guards_unbounded_order_by():
    """The engine drops an ORDER BY inside a subquery unless bounded (verified
    live: the wrapped sort came back [1, 2, 3…]). A sorted, unbounded statement
    gets a non-truncating LIMIT injected so the order survives the wrap."""
    wrapped = pg._row_limited("SELECT x FROM g ORDER BY x DESC", 10)
    assert "ORDER BY x DESC\nLIMIT " + str(pg._SORT_GUARD_LIMIT) in wrapped
    assert wrapped.endswith("LIMIT 11")            # outer cap unchanged
    assert wrapped.startswith("SELECT * FROM (")


def test_row_limited_no_guard_when_already_bounded():
    # A LIMIT inside the subquery already preserves the order (verified live).
    for q in ("SELECT x FROM g ORDER BY x DESC LIMIT 5",
              "SELECT x FROM g ORDER BY x DESC LIMIT 5 OFFSET 2",
              "SELECT x FROM g ORDER BY x FETCH FIRST 5 ROWS ONLY"):
        wrapped = pg._row_limited(q, 10)
        assert str(pg._SORT_GUARD_LIMIT) not in wrapped, q
        assert wrapped.endswith("LIMIT 11"), q


def test_row_limited_guard_goes_before_top_level_offset():
    # `OFFSET 2 LIMIT n` is invalid, so the guard must precede a top-level
    # OFFSET when there is no LIMIT.
    wrapped = pg._row_limited("SELECT x FROM g ORDER BY x DESC OFFSET 2", 10)
    assert "ORDER BY x DESC LIMIT " + str(pg._SORT_GUARD_LIMIT) + " OFFSET 2" in wrapped


def test_row_limited_guard_ignores_non_top_level_and_fake_keywords():
    guard = str(pg._SORT_GUARD_LIMIT)
    # A subquery's own LIMIT is at paren depth 1: it must not mask the OUTER
    # statement's unbounded ORDER BY.
    wrapped = pg._row_limited(
        "SELECT * FROM (SELECT x FROM g ORDER BY y LIMIT 3) s ORDER BY x", 10)
    assert guard in wrapped
    # GROUP BY contains a BY but no ORDER: nothing to guard.
    assert guard not in pg._row_limited("SELECT x, count(*) FROM g GROUP BY x", 10)
    # Keywords inside strings, identifiers and comments are not keywords.
    assert guard not in pg._row_limited("SELECT 'order by x limit' AS s", 10)
    assert guard not in pg._row_limited('SELECT "ORDER BY" FROM g', 10)
    assert guard not in pg._row_limited("-- order by x\nSELECT 1 AS y", 10)
    # Trivia between ORDER and BY is allowed; a trailing line comment must not
    # swallow the guard (it goes on its own line).
    assert guard in pg._row_limited("SELECT x FROM g ORDER /* s */ BY x", 10)
    wrapped = pg._row_limited("SELECT x FROM g ORDER BY x -- top rows", 10)
    assert "top rows\nLIMIT " + guard in wrapped


def test_parse_dsn_variants():
    user, host, port, db = pg._parse("postgresql://u:p@example:5433/mydb")
    assert (user, host, port, db) == ("u", "example", "5433", "mydb")
    user, host, port, db = pg._parse("postgresql://host/db")
    assert (user, host, port) == ("postgres", "host", "4322")


def test_parse_dsn_ipv6():
    """A bracketed IPv6 host keeps its colons inside "[...]"; splitting at the
    first ":" tore it apart (host "[", port ":1]:4322"). The host comes back
    UNBRACKETED for the wire connection (pg8000 takes a bare host)."""
    user, host, port, db = pg._parse("postgresql://[::1]:4322/nwdb")
    assert (user, host, port, db) == ("postgres", "::1", "4322", "nwdb")
    user, host, port, db = pg._parse("postgresql://[2001:db8::1]/db")
    assert (user, host, port, db) == ("postgres", "2001:db8::1", "4322", "db")
    user, host, port, db = pg._parse("postgresql://user@[::1]:5433/")
    assert (user, host, port) == ("user", "::1", "5433")


def test_pg_down_raises_interface_error():
    """Round-12 #20: nothing listening on the PG port must raise (pg8000
    InterfaceError), never return an empty result that reads as "no rows"."""
    import pg8000.exceptions
    with pytest.raises(pg8000.exceptions.InterfaceError, match="create a connection"):
        pg.run("postgresql://postgres@127.0.0.1:1/nwdb", "SELECT 1", timeout=2)