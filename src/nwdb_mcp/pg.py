"""A PostgreSQL wire client for nwdb's read-only SQL endpoint.

nwdb's PG wire serves the SQL core over TCP (port 4322). This module uses
`pg8000` (a pure-Python PostgreSQL driver, declared in pyproject.toml) — no
hand-rolled wire protocol, no fallback. Read-only by construction: we never emit
DDL/DML, and nwdb's PG wire is read-only anyway.
"""
from __future__ import annotations

import re
from typing import Any, Optional

import pg8000.dbapi as pg


# A connection that hangs must not hang the server: every socket operation
# carries this timeout, so a dead or unresponsive PG wire endpoint surfaces as an
# error instead of blocking the worker thread (and the agent) forever.
DEFAULT_TIMEOUT = 30.0

# The SQL row cap, in parity with the HTTP API's MAX_LIMIT: a `SELECT *` over a
# wide table must not pull the whole store through the MCP server. The limit is
# applied SERVER-SIDE (the statement is wrapped in a subquery with LIMIT) — see
# `_row_limited` — so neither the engine's work nor the wire transfer is bounded
# only by what we discard afterwards. pg8000 buffers whatever the server sends,
# so a client-side-only cap would NOT have bounded memory; the wrap does.
SQL_MAX_ROWS = 1000


def run(dsn: str, query: str, timeout: float = DEFAULT_TIMEOUT,
        max_rows: int = SQL_MAX_ROWS) -> dict[str, Any]:
    """Run a read-only query and return {"columns": [...], "rows": [[...]]}.

    The DSN is a `postgresql://user:pass@host:port/db` URL (nwdb's PG wire has
    no auth, so the user/password are formalities). `timeout` bounds every
    socket operation, so a hung endpoint raises instead of blocking forever.

    At most `max_rows` rows are returned; when the result held more, the reply
    carries `truncated: true` and an honest note instead of pretending the page
    was complete. Rows are capped at the SOURCE (server-side LIMIT for
    SELECT/WITH, fetchmany for everything else) — never by loading everything
    and dropping it afterwards. Exactly ONE statement per call: multiple
    statements cannot be row-limited (a subquery holds one statement), so they
    are rejected with a clear error rather than passed through uncapped.
    """
    user, host, port, db = _parse(dsn)
    con = pg.connect(user=user, host=host, port=int(port), database=db,
                     timeout=timeout)
    try:
        cur = con.cursor()
        cur.execute(_row_limited(query, max_rows))
        if cur.description is None:
            return {"columns": [], "rows": []}
        cols = [d[0] for d in cur.description]
        # +1 to KNOW there was more: the returned page is never a silent cut.
        fetched = cur.fetchmany(max_rows + 1)
        truncated = len(fetched) > max_rows
        out: dict[str, Any] = {"columns": cols,
                               "rows": [list(r) for r in fetched[:max_rows]]}
        if truncated:
            out["truncated"] = True
            out["note"] = ("more rows than the SQL row limit of " + str(max_rows)
                           + "; add a LIMIT, an aggregate, or narrower filters "
                             "for the rest.")
        return out
    finally:
        con.close()


def _row_limited(query: str, max_rows: int) -> str:
    """Wrap a row-scanning statement so the SERVER enforces the row cap.

    Parse first, then wrap: `_scan_statement` splits the input at real
    terminators and rejects multi-statement text. Only SELECT/WITH (and
    parenthesized selects) are wrapped; anything else (e.g. EXPLAIN, which
    returns a small plan) runs as written and is still capped by fetchmany in
    `run`. The wrap preserves the inner statement's own ORDER BY / LIMIT
    semantics (the outer LIMIT only caps what is returned). Comments riding
    along inside the statement are kept verbatim (verified: comment-led and
    comment-internal wraps execute); trivia trailing the LAST terminator does
    not — a `;` inside the subquery would be a syntax error (verified).
    """
    body, head = _scan_statement(query)
    if body is None or not _WRAPPABLE.match(head):
        return query
    # max_rows + 1: the extra row is how `run` detects truncation without a
    # second round-trip.
    return ("SELECT * FROM (\n" + body + "\n) AS nwdb_sql_row_limit LIMIT "
            + str(max_rows + 1))


# SELECT/WITH at a word boundary (SELECTED is not SELECT; SELECT*FROM is), or
# a parenthesized select — all three are row scans nwdb accepts.
_WRAPPABLE = re.compile(r"\A(?:SELECT\b|WITH\b|\()", re.IGNORECASE)

# A dollar-quote opener: $$…$$ or $tag$…$tag$ (nwdb supports both — verified).
_DOLLAR_TAG = re.compile(r"\$\w*\$")


def _scan_statement(query: str) -> tuple[Optional[str], str]:
    """Parse `query` into one wrappable statement — or say why there is none.

    Returns `(body, head)`, or `(None, "")` when the text holds no statement
    content at all (comments/semicolons only — nothing to limit; the server
    rejects such input and wrapping would only add confusion).

    `body` is the statement with empty-statement semicolons removed (nwdb
    accepts a LEADING `;` and trailing `;;` — verified, and the head check must
    not be fooled by either) and with the trailing `;` + trivia dropped. Leading
    comments ride inside `body` verbatim. `head` is the first real token of the
    statement (all trivia skipped), for the SELECT/WITH check.

    Raises `ValueError` on MULTIPLE statements: nwdb accepts them (verified),
    but a subquery cannot hold two statements, and passing such input through
    unwrapped would bypass the row cap entirely — the caller must split them.

    The scan is one forward pass tracking what the wire actually implements
    (every form probed live against nwdb): `--` line comments, NESTED `/* */`
    block comments, `'…'` strings with `''` doubling (plus backslash escapes in
    `E'…'`, which nwdb supports while plain strings keep `\\` literal), `"…"`
    identifiers, and `$tag$…$tag$` dollar quotes. A `;` inside any of these is
    NOT a terminator — which is what made both the old ends-with(";") strip and
    the first-word head check bypassable.
    """
    segs: list[tuple[int, int, int]] = []  # (start, end, first_content_pos|-1)
    start = 0
    first = -1
    i, n = 0, len(query)
    depth = 0                       # block-comment nesting (PostgreSQL's rule)
    tag: Optional[str] = None       # active dollar-quote tag
    while i < n:
        ch = query[i]
        if tag is not None:                       # inside $tag$…$tag$
            if query.startswith(tag, i):
                i += len(tag)
                tag = None
            else:
                i += 1
            continue
        if depth > 0:                             # inside /* … */ (maybe nested)
            if query.startswith("/*", i):
                depth += 1
                i += 2
            elif query.startswith("*/", i):
                depth -= 1
                i += 2
            else:
                i += 1
            continue
        if ch == "-" and query.startswith("--", i):       # line comment
            nl = query.find("\n", i)
            i = n if nl < 0 else nl + 1
            continue
        if query.startswith("/*", i):                    # block comment opens
            depth = 1
            i += 2
            continue
        if ch == "'":                                   # string (maybe E'…')
            esc = _is_e_string(query, i)
            if first < 0:
                first = i
            i += 1
            while i < n:
                if esc and query[i] == "\\":
                    i += 2
                elif query[i] == "'":
                    if query.startswith("''", i):
                        i += 2                         # doubled quote: still inside
                    else:
                        i += 1
                        break
                else:
                    i += 1
            continue                                   # unterminated: server rejects
        if ch == '"':                                   # quoted identifier
            if first < 0:
                first = i
            i += 1
            while i < n:
                if query.startswith('""', i):
                    i += 2
                elif query[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch == "$":
            m = _DOLLAR_TAG.match(query, i)
            if m:
                if first < 0:
                    first = i
                tag = m.group(0)
                i = m.end()
                continue                              # else: bare $ falls through
        if ch == ";":
            segs.append((start, i, first))
            start, first = i + 1, -1
            i += 1
            continue
        if not ch.isspace():
            if first < 0:
                first = i
        i += 1
    segs.append((start, n, first))

    content = [s for s in segs if s[2] >= 0]
    if len(content) > 1:
        raise ValueError(
            "nwdb_sql received " + str(len(content))
            + " statements in one query; the row limit wraps a single statement — "
              "send them as separate calls")
    if not content:
        return None, ""
    s0, e0, f0 = content[0]
    return query[s0:e0].strip(), query[f0:]


def _is_e_string(query: str, quote_at: int) -> bool:
    """True if the `'` at `quote_at` opens an E'' string (backslash escapes
    active — verified: nwdb runs `E'a\\'b'` as `a'b` while a plain string keeps
    the backslash literal). The E must not be glued to a longer identifier."""
    j = quote_at - 1
    if j < 0 or query[j] not in "Ee":
        return False
    k = j - 1
    return k < 0 or not (query[k].isalnum() or query[k] == "_")


def _parse(dsn: str) -> tuple[str, str, str, str]:
    """`postgresql://user:pass@host:port/db` -> (user, host, port, db)."""
    without_scheme = dsn.split("://", 1)[-1]
    if "@" in without_scheme:
        cred, hostpart = without_scheme.rsplit("@", 1)
    else:
        cred, hostpart = "", without_scheme
    user = cred.split(":", 1)[0] if cred else "postgres"
    if "/" in hostpart:
        hostpart, db = hostpart.split("/", 1)
    else:
        db = "postgres"
    host, _, port = hostpart.partition(":")
    return (user, host or "127.0.0.1", port or "4322", db or "postgres")