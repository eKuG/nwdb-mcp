"""The digest renderer: the context-economy contract.

A raw trace is megabytes of mostly-repeated text. This module turns a trace into
a compact digest an agent can reason over without blowing its context:

  - one header per span (service, operation, duration, status, error, tokens)
  - the **full conversation** per span: input, output, instructions and tool
    results, each normalized. It is never just the first attribute that happens to
    match, so an assistant response is never lost behind an input message
  - **distinct content only**: a span whose entire conversation is identical to
    an earlier one is rendered as a reference ("= span 3"), not a repetition.
    The dedup key covers the whole conversation, so two spans with the same
    prompt but different answers are NOT conflated.

The conversation content lives in span **attributes** (`gen_ai.input.messages`,
`gen_ai.output.messages`, `gen_ai.system_instructions`,
`gen_ai.tool.call.result`), not a top-level `body` field. Those attributes may
hold a plain string or a JSON array of `{role, content}` messages; both are
normalized to readable text here.

Budget enforcement is real: the **final serialized output** is measured, and if
it exceeds the budget the renderer drops conversations (headers + references
only) and then paginates (fewer spans, a `next_offset` cursor), telling the
agent how to get the rest. `mode=full` returns raw spans, also paginated.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from .serialize import dumps as _dumps

# The attribute keys that hold LLM conversation content, in render order.
#
# These are the content-bearing keys the wire actually carries (verified against
# crates/otlp CONTENT_KEYS and crates/semconv). `tool_arguments` and
# `tool_definitions` are here deliberately: an earlier revision omitted them, so
# the digest lost the arguments a tool call was made with and the definitions of
# the tools that were available, both of which are the first things you need
# when debugging an agent that called the wrong tool with the wrong arguments.
# `input.value`/`output.value` are in the wire's CONTENT_KEYS too: spans using
# that convention carried their WHOLE conversation under them, and dropping the
# keys rendered those spans content-free in the digest.
CONTENT_ATTRS = (
    ("input", ("gen_ai.input.messages", "gen_ai.input.message", "gen_ai.prompt",
               "input.value")),
    ("output", ("gen_ai.output.messages", "gen_ai.completion", "output.value")),
    ("instructions", ("gen_ai.system_instructions",)),
    ("tool_name", ("gen_ai.tool.name",)),
    ("tool_arguments", ("gen_ai.tool.call.arguments",)),
    ("tool_result", ("gen_ai.tool.call.result",)),
    ("tool_definitions", ("gen_ai.tool.definitions",)),
    ("choice", ("gen_ai.choice",)),
)


def render_trace(trace: dict[str, Any], mode: str = "digest",
                 max_tokens: int = 12000, offset: int = 0,
                 span_index: Optional[int] = None,
                 conversation_offset: int = 0) -> dict[str, Any]:
    """Render a trace dict (from GET /api/v1/traces/{id}) in the requested mode.

    Two independent paging mechanisms:

    - `offset` pages through **spans**: the renderer includes whole span entries
      until the budget is exhausted and returns `next_offset` when spans remain.
      The cursor always advances: an empty page never carries a stuck cursor
      (that would loop forever on a single oversized span).
    - `span_index` (+ `conversation_offset`) drills into **one span**: when a
      single span's conversation alone exceeds the budget, the agent fetches it
      in chunks, advancing `conversation_offset` to `conversation_next_offset`
      until the conversation is exhausted. This is the mechanism for retrieving
      portions of an individual span.

    Negative offsets are REJECTED, never accepted: `range(-2, n)` indexes spans
    from the END in Python, so a negative `offset` used to return duplicated
    spans (and an inflated `remaining`) as if that were the data. A bad offset is
    a failed call (is_error=True), not a silently-reinterpreted page.
    """
    if offset < 0:
        raise ValueError("`offset` must be >= 0; it pages forward from the start "
                         "of the trace (use the returned next_offset).")
    if conversation_offset < 0:
        raise ValueError("`conversation_offset` must be >= 0; it is a character "
                         "offset into the span's conversation text (use the "
                         "returned conversation_next_offset).")
    spans = trace.get("spans", [])
    if span_index is not None:
        return _render_single_span(trace, spans, span_index, max_tokens,
                                    conversation_offset)
    if mode == "full":
        return _render_full(trace, spans, max_tokens, offset)
    return _render_digest(trace, spans, max_tokens, offset)


# ---- the digest ----------------------------------------------------------------

def _render_digest(trace: dict[str, Any], spans: list[dict[str, Any]],
                   max_tokens: int, offset: int) -> dict[str, Any]:
    """Headers + full conversations, paginated to the budget."""
    seen: dict[str, int] = {}
    entries: list[dict[str, Any]] = []
    # Growing-history dedup: an agent trace repeats the SAME conversation prefix
    # at every LLM call, each input a superset of the last. Tracking the last
    # full input lets a span show only its NEW messages instead of re-emitting
    # the whole prefix. Whole-conversation dedup (content_distinct/ref) is
    # untouched: it keys on the full, untruncated conversation.
    history: Optional[tuple[int, str]] = None  # (span idx, full input text)
    for i in range(offset, len(spans)):
        span = spans[i]
        conversation = _span_conversation(span)
        key = _content_key(conversation)
        entry: dict[str, Any] = {
            "idx": i,
            "span_id": _span_id(span),
            "parent_span_id": _parent_span_id(span),
            "service": _service(span),
            "operation": _operation(span),
            "duration_ns": _duration_ns(span),
            "status": _status(span),
            "status_message": _status_message(span),
            "error_type": _error_type(span),
            "tokens": _tokens(span),
        }
        events = _event_names(span)
        if events:
            entry["events"] = events
        if key in seen:
            entry["content_distinct"] = False
            entry["ref"] = seen[key]
        else:
            seen[key] = i
            full_input = conversation.get("input") or ""
            if (history and full_input and len(full_input) > len(history[1])
                    and full_input.startswith(history[1])):
                entry["history_ref"] = history[0]
                entry["history_prefix_chars"] = len(history[1])
                conversation = dict(conversation)
                conversation["input"] = full_input[len(history[1]):]
            entry["content_distinct"] = True
            entry["conversation"] = conversation
            if full_input:
                history = (i, full_input)
        entries.append(entry)

    return _assemble(trace, spans, entries, offset, max_tokens)


def _render_full(trace: dict[str, Any], spans: list[dict[str, Any]],
                  max_tokens: int, offset: int) -> dict[str, Any]:
    """Raw span objects, paginated to the budget (no digest, no dedup)."""
    entries: list[dict[str, Any]] = [{"idx": i, "span": spans[i]}
                                     for i in range(offset, len(spans))]
    return _assemble_full(trace, spans, entries, offset, max_tokens)


# ---- assembly with real budget enforcement -----------------------------------------

def _assemble(trace: dict[str, Any], spans: list[dict[str, Any]],
              entries: list[dict[str, Any]], offset: int,
              max_tokens: int) -> dict[str, Any]:
    """Fit as much conversation as the budget allows; never return a stuck page.

    Enforcement is on the **final serialized output**, metadata included. Two
    guarantees, because a single oversized span used to produce an empty page
    with `next_offset == offset`, an infinite loop the agent could never escape:

      1. **The cursor always advances.** If fitting drops every entry, the first
         remaining span is force-included **header-only** (conversation removed),
         so `next_offset` moves past it. The agent then either pages on or drills
         into that span with `span_index` + `conversation_offset`.
      2. **No stuck cursor when nothing fits at all.** If even one span header
         cannot fit the budget, `_digest_output` returns an honest "budget too
         small" note with **no** `next_offset`: there is no page to re-request,
         so there is nothing to loop on.

    Trace-level annotations follow the full mode's rule (see `_assemble_full`):
    fixed overhead decided AFTER the entries are fitted, included only when they
    still fit alongside what is shown, so content is never ejected by metadata.
    """
    annotations = trace.get("annotations") or None
    note_extra = None

    chosen = _fit_entries(entries, trace, spans, offset, max_tokens)

    # Guarantee progress: nothing fit, but spans remain. Show the first remaining
    # span's header (no conversation) so the cursor advances past it.
    if not chosen and offset < len(spans) and entries:
        forced = _header_only(entries[0])
        if _estimate_tokens(
                _digest_output(trace, spans, [forced], offset, max_tokens)) <= max_tokens:
            chosen = [forced]

    # Annotations ride along only when they cannot crowd the content out.
    if annotations:
        if _estimate_tokens(
                _digest_output(trace, spans, chosen, offset, max_tokens,
                               annotations=annotations)) <= max_tokens:
            return _digest_output(trace, spans, chosen, offset, max_tokens,
                                  annotations=annotations)
        annotations = None
        note_extra = ("trace annotations omitted: including them would exceed the "
                      + str(max_tokens) + "-token budget"
                      + ("" if chosen else " even with zero spans shown") + ".")
        # The note is part of the page, so re-shrink measuring candidates WITH
        # it baked in (the full mode's lesson: appending it after the shrink
        # loop let the final page slip past the ceiling). Content still beats
        # metadata; on this annotation-free page the ceiling is truth.
        while chosen and _estimate_tokens(
                _digest_output(trace, spans, chosen, offset, max_tokens,
                               note_extra=note_extra)) > max_tokens:
            chosen = chosen[:-1]

    return _digest_output(trace, spans, chosen, offset, max_tokens,
                          note_extra=note_extra)


def _header_only(entry: dict[str, Any]) -> dict[str, Any]:
    """An entry stripped of its conversation: the header + a pointer to drill in.

    Used to force pagination forward when a span's conversation alone exceeds the
    budget. The agent is told how to retrieve the conversation in portions.
    """
    out = {k: v for k, v in entry.items() if k != "conversation"}
    if entry.get("content_distinct", True):
        out["conversation_omitted"] = True
        out["note"] = (
            "conversation omitted to fit the token budget; re-call with "
            "span_index=" + str(entry.get("idx")) + " and conversation_offset=0 "
            "to page through this span's conversation in portions."
        )
    return out


def _fit_entries(entries: list[dict[str, Any]], trace: dict[str, Any],
                 spans: list[dict[str, Any]], offset: int,
                 max_tokens: int) -> list[dict[str, Any]]:
    """Truncate conversations (last entry first) until the output fits the budget.

    Whole entries are kept; only their conversation text is cut, and only as
    much as is needed. The result shape is identical to the original halving
    loop's: the LONGEST prefix of whole entries that fits, plus optionally the
    next entry with its conversation cut to fit the leftover room (a cut entry
    is marked `conversation_truncated`). Output size is monotone both ways
    (more entries is bigger, more conversation characters is bigger), so the
    boundary is found by binary search: O(log n) whole-output measurements
    instead of thousands. The old "halve the tail, re-measure everything" loop
    was quadratic in page size (400 spans cost ~20 s and tripped the speed
    fuse, which degraded an otherwise fit-able page to a single header).

    An entry with no conversation text (a dedup reference) cannot be cut: it
    is simply left out when the whole-entry prefix does not fit, and the caller's
    header-only / no-cursor paths take over if nothing fits at all.
    """
    chosen = [dict(e) for e in entries]
    if not chosen:
        return chosen

    def _fits(prefix: list[dict[str, Any]]) -> bool:
        return _estimate_tokens(
            _digest_output(trace, spans, prefix, offset, max_tokens)) <= max_tokens

    # Fast path: the whole page fits, nothing to do.
    if _fits(chosen):
        return chosen

    # Not even an empty page fits: nothing can be shown, the caller degrades
    # honestly (forced header-only page or a "budget too small" note).
    if not _fits([]):
        return []

    # Longest whole-entry prefix that fits. Size grows with the prefix, so the
    # binary search finds the boundary with ~log2(n) measurements. Invariant:
    # _fits(prefix[:lo]) is True throughout (lo starts at the verified-empty 0),
    # so every converging value of lo has been measured.
    lo, hi = 0, len(chosen) - 1              # _fits(all) is False (checked above)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _fits(chosen[:mid]):
            lo = mid
        else:
            hi = mid - 1
    prefix = chosen[:lo]

    # The boundary entry may still fit with its conversation cut to the room
    # left (the halving loop stopped at the first fitting cut level, so it kept
    # such an entry too). Cut straight to the available room instead of halving
    # down: same honesty (marked, then verified with a REAL measurement), and
    # strictly more content per page. Each halving step re-measures the whole
    # output, so this loop converges in a handful of rounds at most.
    entry = chosen[lo]
    conv = entry.get("conversation")
    if isinstance(conv, dict) and any(isinstance(v, str) and v for v in conv.values()):
        room_tokens = (max_tokens - _estimate_tokens(
            _digest_output(trace, spans, prefix, offset, max_tokens)))
        chars = max(0, room_tokens) * 4      # ~4 chars per token
        while chars > 0:
            cand = dict(entry)
            full_len = cand.get("conversation_length") or sum(
                len(v) for v in conv.values() if isinstance(v, str))
            cand["conversation"] = _cut_to_chars(conv, chars)
            cand["conversation_truncated"] = True
            cand["conversation_length"] = full_len
            cand["conversation_note"] = (
                "conversation truncated to the " + str(max_tokens) + "-token budget; "
                "raise max_tokens or query this span directly for the full text ("
                + str(full_len) + " chars)")
            trial = prefix + [cand]
            if _fits(trial):
                return trial
            chars //= 2
    return prefix


def _cut_to_chars(conv: dict[str, Any], budget: int) -> dict[str, Any]:
    """Cut a conversation's string fields to a total character budget.

    Fields consume the budget in order; once it is spent, later fields become
    empty. A cut field is marked so the reader knows where content was removed.

    The result NEVER exceeds `budget` characters: the truncation marker is
    appended only when it fits; below that the field gets a raw cut. (An earlier
    version always appended the 13-char marker even for room < 13, so a
    conversation halved past that point re-emitted the SAME size every round,
    zero progress, the shrink loop burned its fuse and returned one header.)
    """
    out: dict[str, Any] = {}
    used = 0
    marker = "… [truncated]"
    for field, value in conv.items():
        if not isinstance(value, str):
            out[field] = value
            continue
        room = budget - used
        if room <= 0:
            out[field] = ""
        elif len(value) <= room:
            out[field] = value
            used += len(value)
        else:
            content = room - len(marker)
            if content >= 0:
                out[field] = value[:content] + marker
            else:
                # No room for a marker plus any content: raw cut, still within
                # the budget. Output size is monotone in `budget`: halving
                # always shrinks, so the shrink loop cannot stall.
                out[field] = value[:room]
            used = budget
    return out


def _digest_output(trace: dict[str, Any], spans: list[dict[str, Any]],
                   chosen: list[dict[str, Any]], offset: int,
                   max_tokens: int, annotations: Optional[list] = None,
                   note_extra: Optional[str] = None) -> dict[str, Any]:
    """Build the digest output for the chosen entries, metadata included.

    `next_offset` is emitted **only when something was shown**, so the cursor
    always moves forward. When nothing fit (the budget is below even one span
    header), the response carries an honest note and **no** cursor: there is no
    page to re-request, so an oversized span cannot trap the agent in a loop.
    `annotations` and `note_extra` mirror `_full_output`: they are passed in so
    the caller measures and builds with the SAME content.
    """
    out: dict[str, Any] = _envelope(trace, spans, chosen, offset)
    if annotations:
        out["annotations"] = annotations
    remaining = len(spans) - offset
    note: Optional[str] = None
    if chosen:
        truncated = len(chosen) < remaining
        if truncated:
            next_offset = offset + len(chosen)
            out["next_offset"] = next_offset
            note = (
                "showing " + str(len(chosen)) + " of " + str(remaining)
                + " matching spans (digest exceeds the token budget); re-call with "
                "offset=" + str(next_offset) + " for the next page, or raise max_tokens."
            )
    else:
        truncated = remaining > 0
        note = (
            "the budget (" + str(max_tokens) + " tokens) is too small to show even "
            "one span; raise max_tokens, or call with span_index=<idx> and "
            "conversation_offset=0 to page through a single span's conversation."
        )
    if note_extra:
        note = (note + " " + note_extra) if note else note_extra
    if note:
        out["note"] = note
    return _attach_budget(out, max_tokens, truncated)


def _attach_budget(out: dict[str, Any], max_tokens: int, truncated: bool) -> dict[str, Any]:
    """Attach the budget metadata, with an estimate that includes its own digits.

    The estimate is over the final output, but the digits of the estimate are
    themselves part of the output, so it iterates to a fixed point (the digit
    count stabilizes after a couple of steps).
    """
    estimate = 0
    for _ in range(8):
        out["_budget"] = {"max_tokens": max_tokens, "approx_tokens": estimate,
                          "truncated": truncated}
        measured = _estimate_tokens(out)
        if measured == estimate:
            break
        estimate = measured
    return out


def _assemble_full(trace: dict[str, Any], spans: list[dict[str, Any]],
                   entries: list[dict[str, Any]], offset: int,
                   max_tokens: int) -> dict[str, Any]:
    """Same shrink-to-fit pagination, but the entries are raw spans.

    Trace-level annotations ride along in full mode and are FIXED overhead: no
    amount of span dropping shrinks them. FULL MODE'S JOB IS SPANS: so the
    shrink loop runs annotation-free (it finds the most spans that fit), and
    annotations are re-added afterwards ONLY when they still fit alongside those
    spans. Three outcomes, none of which lets metadata eject content:

      - annotations fit with the shown spans → included (the classic happy path);
      - they don't → omitted with an honest note; the spans stay (fewer spans +
        annotations would fit, but raw data beats metadata; the agent pages on);
      - not even one span fits → annotations are included when THEY fit (they
        block nothing) else omitted with a note; the too-small
        degradation (note, no cursor, no content) then stands.
    """
    annotations = trace.get("annotations") or None
    note_extra = None

    # 1. The most spans that fit, measured annotation-free.
    chosen = list(entries)
    while chosen and _estimate_tokens(
            _full_output(trace, spans, chosen, offset, max_tokens)) > max_tokens:
        chosen = chosen[:-1]

    # 2. Re-offer annotations only when they cannot crowd the content out.
    if annotations:
        if _estimate_tokens(
                _full_output(trace, spans, chosen, offset, max_tokens,
                             annotations=annotations)) <= max_tokens:
            return _full_output(trace, spans, chosen, offset, max_tokens,
                                annotations=annotations)
        annotations = None
        note_extra = ("trace annotations omitted: including them would exceed the "
                      + str(max_tokens) + "-token budget"
                      + ("" if chosen else " even with zero spans shown") + ".")
        # 3. The note IS part of the page, so re-shrink measuring candidates
        #    WITH it baked in: appending it after the shrink loop let the
        #    final page slip past the ceiling (reproduced: 337 vs a 315-token
        #    budget). Spans still beat annotations; on the annotation-free page
        #    the ceiling is truth, so the note earns its tokens the same way
        #    any content does. (A no-op when loop 1 showed nothing to shrink.)
        while chosen and _estimate_tokens(
                _full_output(trace, spans, chosen, offset, max_tokens,
                             note_extra=note_extra)) > max_tokens:
            chosen = chosen[:-1]

    # 3. Spans (or, if none fit, the honest note) with or without the note above.
    return _full_output(trace, spans, chosen, offset, max_tokens,
                        note_extra=note_extra)


def _full_output(trace: dict[str, Any], spans: list[dict[str, Any]],
                 chosen: list[dict[str, Any]], offset: int,
                 max_tokens: int, annotations: Optional[list] = None,
                 note_extra: Optional[str] = None) -> dict[str, Any]:
    """Build the raw output for the chosen entries, metadata included.

    Mirrors `_digest_output`'s cursor rule: `next_offset` only when something was
    shown, so an empty page can never trap the agent in a loop. `annotations` is
    passed explicitly (not re-read from the trace) so `_assemble_full` can drop
    them while keeping the SAME candidate it measures; `note_extra` is appended
    to the page's note so the shrink loop measures the omission text too.
    """
    out: dict[str, Any] = {"trace_id": trace.get("trace_id"),
                           "span_count": len(spans),
                           "returned_spans": len(chosen), "offset": offset,
                           "spans": [e["span"] for e in chosen]}
    # The API returns trace-level annotations alongside the spans; full mode is
    # "the raw trace", so they belong in the output when they fit. Digest mode
    # applies the same rule (see `_assemble`): fixed overhead that never ejects
    # content.
    if annotations:
        out["annotations"] = annotations
    remaining = len(spans) - offset
    if chosen:
        truncated = len(chosen) < remaining
        if truncated:
            next_offset = offset + len(chosen)
            out["next_offset"] = next_offset
            out["note"] = (
                "showing " + str(len(chosen)) + " of " + str(remaining)
                + " spans (raw mode exceeds the token budget); re-call with offset="
                + str(next_offset) + " for the next page, or raise max_tokens."
            )
    else:
        truncated = remaining > 0
        out["note"] = (
            "the budget (" + str(max_tokens) + " tokens) is too small to show any "
            "span in raw mode; raise max_tokens, or call with span_index=<idx> and "
            "conversation_offset=0 to page through a single span's conversation."
        )
    if note_extra:
        # No note yet when nothing was dropped (truncated=False): the omission
        # note then stands alone.
        out["note"] = ((out["note"] + " " + note_extra) if out.get("note")
                       else note_extra)
    return _attach_budget(out, max_tokens, truncated)


# ---- single-span chunked retrieval ------------------------------------------------------

def _render_single_span(trace: dict[str, Any], spans: list[dict[str, Any]],
                        span_index: int, max_tokens: int,
                        conversation_offset: int = 0) -> dict[str, Any]:
    """Render ONE span's conversation in budget-sized chunks.

    This is the mechanism for retrieving portions of an individual span: when a
    single conversation (e.g. a long LLM transcript) exceeds the whole-response
    budget, span-level paging cannot show it at all. Here the conversation is
    serialized to labeled text, sliced from `conversation_offset`, and cut to fit.

    The response carries:
      - `span.conversation`: the text chunk from `conversation_offset`
      - `span.conversation_next_offset`: pass as `conversation_offset` for the
        next chunk (absent when the conversation is exhausted)
      - `span.conversation_complete`: true on the final chunk
    """
    if span_index < 0 or span_index >= len(spans):
        # A failed call is never a success: raise, so the dispatcher reports
        # is_error=True. Returning an {"error": ...} dict here presented a bad
        # request as a successful tool call (isError=False).
        raise ValueError(
            "span_index out of range: " + str(span_index) + " (this trace has "
            + str(len(spans)) + " span(s); call nwdb_get_trace without span_index "
            "to list spans; each entry carries its idx for drilling in)")

    span = spans[span_index]
    conversation = _span_conversation(span)
    if not conversation:
        return {
            "trace_id": trace.get("trace_id"),
            "span_index": span_index,
            "service": _service(span),
            "operation": _operation(span),
            "has_conversation": False,
            "note": "this span carries no gen_ai conversation content.",
        }

    text = _conversation_to_text(conversation)
    total = len(text)
    start = max(0, min(conversation_offset, total))
    chunk = text[start:]

    def build(chunk_text: str) -> dict[str, Any]:
        """The COMPLETE response for a chunk, note and budget metadata included,
        so the budget is measured against what the agent actually receives."""
        shown_end = start + len(chunk_text)
        out: dict[str, Any] = {
            "trace_id": trace.get("trace_id"),
            "mode": "span",
            "span_count": len(spans),
            "returned_spans": 1,
            "span": {
                "idx": span_index,
                "span_id": _span_id(span),
                "service": _service(span),
                "operation": _operation(span),
                "status": _status(span),
                "conversation": chunk_text,
                "conversation_offset": start,
            },
        }
        if shown_end < total:
            out["span"]["conversation_next_offset"] = shown_end
            out["note"] = (
                "showing " + str(len(chunk_text)) + " of " + str(total)
                + " characters of this span's conversation; re-call with the same "
                "span_index and conversation_offset=" + str(shown_end)
                + " for the next chunk."
            )
        else:
            out["span"]["conversation_complete"] = True
        return _attach_budget(out, max_tokens, shown_end < total)

    # Largest prefix of the remainder whose COMPLETE response (note and budget
    # metadata included) fits the budget. Output size is monotone in chunk
    # length, so binary search converges in log2 rounds; every candidate is
    # measured with the same serializer the dispatcher sends. No iteration cap
    # can strand an oversized chunk (an earlier fixed 512-round shave loop could).
    def fits(n: int) -> bool:
        return _estimate_tokens(build(chunk[:n])) <= max_tokens

    def too_small(from_offset: int) -> dict[str, Any]:
        """Honest note, NO cursor: there is no fragment to re-request, so no
        loop is possible. An empty chunk carrying the UNCHANGED cursor would be
        an infinite loop: the agent re-requests the same offset forever."""
        out = build("")
        sp = out["span"]
        for key in ("conversation", "conversation_next_offset"):
            sp.pop(key, None)
        out["note"] = (
            "the budget (" + str(max_tokens) + " tokens) is too small to show any "
            "part of this span's conversation from offset " + str(from_offset)
            + "; raise max_tokens.")
        return _attach_budget(out, max_tokens, True)

    if not fits(0):
        # Even the header cannot fit.
        return too_small(start)

    lo, hi = 0, len(chunk)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1

    if lo == 0 and start < total:
        # No non-empty fragment fits the budget.
        return too_small(start)

    # `build(chunk[:lo])` was verified to fit (lo only advances on a fit);
    # note/cursor included, and the cursor strictly advances while content
    # remains (lo >= 1 means shown_end = start + lo > start).
    return build(chunk[:lo])


def _conversation_to_text(conversation: dict[str, str]) -> str:
    """Flatten a span's conversation to labeled plain text for chunked paging.

    One `=== field ===` section per content attribute (input, output,
    instructions, tool arguments/result/definitions…), in CONTENT_ATTRS order, so
    chunks sliced across calls stay readable.
    """
    parts: list[str] = []
    for field, value in conversation.items():
        if isinstance(value, str) and value:
            parts.append("=== " + field + " ===\n" + value)
    return "\n\n".join(parts)


def _envelope(trace: dict[str, Any], spans: list[dict[str, Any]],
              entries: list[dict[str, Any]], offset: int) -> dict[str, Any]:
    return {
        "trace_id": trace.get("trace_id"),
        "span_count": len(spans),
        "returned_spans": len(entries),
        "offset": offset,
        "spans": entries,
    }


# ---- conversation extraction (the real attribute keys, fully) ------------------------

def _span_conversation(span: dict[str, Any]) -> dict[str, str]:
    """The span's full conversation: input, output, instructions, tool results.

    Every content-bearing attribute is read and normalized. It is never just the
    first one that happens to be present, so an assistant response is never
    lost behind an input message.
    """
    attrs = _attributes(span)
    conversation: dict[str, str] = {}
    for field, keys in CONTENT_ATTRS:
        value = ""
        for key in keys:
            if key in attrs and attrs[key]:
                value = _normalize_message_value(attrs[key])
                break
        if value:
            conversation[field] = value
    # The exact-match keys above miss the flattened OTel GenAI convention
    # (gen_ai.prompt.0.role, gen_ai.prompt.0.content, ...), which renders those
    # spans content-free without this fallback. Exact keys win; the flattened
    # form only fills fields the exact lookup left empty.
    if not all(field in conversation for field, _ in CONTENT_ATTRS):
        for field, value in _flattened_conversation(attrs).items():
            if value and not conversation.get(field):
                conversation[field] = value
    return conversation


# Flattened GenAI conversation keys, two conventions:
#   gen_ai.prompt.0.role / gen_ai.completion.1.content / gen_ai.choice.N.*
#   llm.input_messages.0.message.role / llm.output_messages.N.message.content
# (OTel GenAI semconv, old and new). The message. prefix on the llm.* family is
# stripped before matching parts, and anything left over is kept as `part: value`.
_FLAT_CONV_KEY = re.compile(
    r"^(?:gen_ai\.(?P<gk>prompt|completion|choice)"
    r"|llm\.(?P<lk>input_messages|output_messages))"
    r"\.(?P<index>\d+)\.(?P<part>[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)$")


def _flattened_conversation(attrs: dict[str, Any]) -> dict[str, str]:
    """Rebuild input/output text from indexed gen_ai.* conversation attributes.

    Each index is one message: `role` and `content` parts are joined as
    `role: content` lines, indexes in numeric order. Parts other than role and
    content (tool_calls, names) are kept as `part: value` lines so nothing the
    exporter attached is silently lost.
    """
    groups: dict[tuple[str, int], dict[str, Any]] = {}
    for key, value in attrs.items():
        match = _FLAT_CONV_KEY.match(str(key))
        if not match or value in (None, ""):
            continue
        genai, llm = match.group("gk"), match.group("lk")
        if genai:
            field = "input" if genai == "prompt" else "output"
        else:
            field = "input" if llm == "input_messages" else "output"
        part = match.group("part")
        if part.startswith("message."):
            part = part[len("message."):]
        groups.setdefault((field, int(match.group("index"))), {})[part] = value

    conversation: dict[str, str] = {}
    for (field, _index) in sorted(groups):
        parts = groups[(field, _index)]
        lines: list[str] = []
        role = parts.pop("role", None)
        content = parts.pop("content", None)
        if role:
            prefix = str(role) + ": "
        else:
            prefix = ""
        if content is not None:
            lines.append(prefix + _normalize_message_value(content))
        for part in sorted(parts):
            lines.append(part + ": " + _normalize_message_value(parts[part]))
        text = "\n".join(lines)
        if text:
            conversation[field] = (conversation[field] + "\n" + text
                                   if field in conversation else text)
    return conversation


_MAX_EVENT_NAMES = 20


def _event_names(span: dict[str, Any]) -> list[str]:
    """The names of a span's OTel events, in order (capped).

    Events are how instrumentation signals exceptions and tool failures inside
    a span (an `exception` event on a failed call, for instance); the wire
    carries them as {time_ns, name, attributes, ...}. A digest that drops them
    makes an errored span look silent. Names only (plus a count of the excess):
    event bodies belong to mode=full.
    """
    raw = span.get("events")
    if not isinstance(raw, list):
        return []
    names = [str(ev["name"]) for ev in raw
             if isinstance(ev, dict) and ev.get("name")]
    if len(names) > _MAX_EVENT_NAMES:
        excess = len(names) - _MAX_EVENT_NAMES
        names = names[:_MAX_EVENT_NAMES] + ["… +" + str(excess) + " more"]
    return names


def _attributes(span: dict[str, Any]) -> dict[str, Any]:
    """Span attributes, from whichever field the wire form uses (attr or attrs)."""
    for key in ("attributes", "attrs", "keys", "fields"):
        value = span.get(key)
        if isinstance(value, dict) and value:
            return value
    return {k: v for k, v in span.items()
            if isinstance(k, str) and isinstance(v, (str, list, dict))
            and ("gen_ai" in k or "content" in k or "input" in k
                 or "output" in k)}


def _normalize_message_value(value: Any) -> str:
    """Read a conversation value from its wire form.

    The attributes may hold a plain string, a JSON string of a message array,
    or a list of message objects; structured forms are rendered as readable
    text, so a message array is never shown to the agent as raw JSON.
    """
    if isinstance(value, str):
        stripped = value.lstrip()
        if stripped[:1] in ("[", "{"):
            try:
                parsed = json.loads(value)
            except (json.JSONDecodeError, ValueError):
                return value
            if isinstance(parsed, (list, tuple)):
                return _render_list(parsed)
            if isinstance(parsed, dict):
                return _render_dict(parsed)
        return value
    if isinstance(value, (list, tuple)):
        return _render_list(value)
    if isinstance(value, dict):
        return _render_dict(value)
    return str(value)


def _render_list(value: list) -> str:
    """Render a list of message objects / content blocks as readable text.

    A message object with a `role` is rendered as `role: content` so the agent
    sees who said what; a bare string or other block is rendered as-is.

    EMBEDDED tool-call metadata is never dropped: an assistant message routinely
    carries text AND `tool_calls` (name + arguments), and a tool-result message
    carries the tool's `name`, the first things worth seeing when debugging an
    agent run. When content exists these ride along as `[...]` annotations; when
    no content field exists the whole item falls back to JSON (nothing lost).
    """
    parts: list[str] = []
    for item in value:
        if isinstance(item, dict):
            role = item.get("role")
            content = ""
            for key in ("content", "text", "message", "value", "parts"):
                if key in item:
                    inner = item[key]
                    content = inner if isinstance(inner, str) else _stringify(inner)
                    break
            extras = _message_extras(item)
            if not content:
                # No content field: the JSON fallback already includes any
                # tool_calls/name, so don't duplicate them as annotations.
                dumped = json.dumps(item, ensure_ascii=False)
                parts.append(f"{role}: {dumped}" if role else dumped)
                continue
            line = f"{role}: {content}" if role else content
            if extras:
                line += " [" + "; ".join(extras) + "]"
            parts.append(line)
        else:
            parts.append(str(item))
    return "\n".join(p for p in parts if p)


def _message_extras(item: dict) -> list[str]:
    """Embedded tool-call metadata of one message, rendered readably.

    Handles the chat-completions shape (`tool_calls: [{id, function: {name,
    arguments}}]`) and flat variants (`{name, arguments}` or a bare `name` on
    tool messages).

    Call ids are part of the payload: one assistant message routinely makes
    PARALLEL tool calls, and only an id can reliably map a result back to its
    call. Calls therefore render as `name(args)#<id>`, and a tool result carries
    its `tool_call_id`, the SAME string on both sides, so results match calls.
    """
    extras: list[str] = []
    if item.get("name"):
        extras.append("tool=" + str(item["name"]))
    # Correlate a tool result with the call it answers (chat-completions spells it
    # `tool_call_id`; other instrumentations use `call_id`/`tool_use_id`).
    for key in ("tool_call_id", "call_id", "tool_use_id"):
        if item.get(key):
            extras.append(key + "=" + str(item[key]))
            break
    calls = item.get("tool_calls")
    if isinstance(calls, (list, tuple)) and calls:
        rendered = []
        for c in calls:
            if isinstance(c, dict):
                fn = c.get("function") if isinstance(c.get("function"), dict) else c
                name = fn.get("name") or c.get("name")
                args = fn.get("arguments", c.get("arguments"))
                if name:
                    text = str(name)
                    if args is not None:
                        text += "(" + (args if isinstance(args, str)
                                       else _stringify(args)) + ")"
                    # The call id ties parallel calls to their results. It is never
                    # dropped (chat-completions nests it on c; flat variants may alias).
                    cid = c.get("id") or fn.get("id") or c.get("call_id")
                    if cid:
                        text += "#" + str(cid)
                    rendered.append(text)
                    continue
            rendered.append(_stringify(c))
        extras.append("tool_calls=" + ", ".join(rendered))
    elif calls:  # present but not a non-empty list: don't silently vanish
        extras.append("tool_calls=" + _stringify(calls))
    return extras


def _render_dict(value: dict) -> str:
    """Render a dict (e.g. a tool result) as readable key: value text."""
    return "\n".join(f"{k}={_stringify(v)}" for k, v in value.items())


def _stringify(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return _render_list(value)
    return str(value)


def _content_key(conversation: dict[str, str]) -> str:
    """A stable key over the whole conversation: identical content -> same key.

    Two spans with the same prompt but different answers are NOT conflated,
    because the key covers every field, not just the first.
    """
    return json.dumps(conversation, sort_keys=True, ensure_ascii=False)


# ---- span field readers ------------------------------------------------------------

def _span_id(span: dict[str, Any]) -> Optional[str]:
    for key in ("span_id", "spanId", "id"):
        value = span.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _parent_span_id(span: dict[str, Any]) -> Optional[str]:
    for key in ("parent_span_id", "parentSpanId", "parent"):
        value = span.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _service(span: dict[str, Any]) -> Optional[str]:
    for key in ("service_name", "service"):
        value = span.get(key)
        if isinstance(value, str) and value:
            return value
    resources = span.get("resource") or {}
    if isinstance(resources, dict):
        for key in ("service_name", "service"):
            value = resources.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _operation(span: dict[str, Any]) -> Optional[str]:
    for key in ("operation", "name", "operation_name"):
        value = span.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _status(span: dict[str, Any]) -> Any:
    """The application-level status name. `status_code` maps OTel -> name."""
    code = span.get("status_code")
    if code in (0, None, ""):
        return "unset"
    if isinstance(code, int):
        return {1: "ok", 2: "error"}.get(code, str(code))
    return code


def _status_message(span: dict[str, Any]) -> Optional[str]:
    """The error message attached to the span, if any."""
    for key in ("status_message", "statusMessage", "message", "error_message"):
        value = span.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _error_type(span: dict[str, Any]) -> Optional[str]:
    """The error type attached to the span, if any."""
    for key in ("error_type", "errorType", "error"):
        value = span.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _tokens(span: dict[str, Any]) -> dict[str, Any]:
    """Token counts, if the span carries them (LLM calls do)."""
    out: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "prompt_tokens",
                "completion_tokens", "total_tokens"):
        value = span.get(key)
        if isinstance(value, (int, float)) and value:
            out[key] = value
    return out


def _duration_ns(span: dict[str, Any]) -> Optional[int]:
    # `or` would treat a 0 timestamp as missing; 0 is a valid (epoch) ns value.
    start = _as_int(_first_present(span, "start_ns", "start_time"))
    end = _as_int(_first_present(span, "end_ns", "end_time"))
    if start is not None and end is not None and end >= start:
        return end - start
    return None


def _first_present(span: dict[str, Any], *keys: str) -> Any:
    """The value of the first key that is present (not missing), even if it is 0."""
    for key in keys:
        if key in span:
            return span[key]
    return None


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


# ---- the budget estimator -------------------------------------------------------------

def _estimate_tokens(value: Any) -> int:
    """The token estimate the budget is measured with, and its unit.

    Non-strings go through the SAME serializer the MCP dispatcher uses
    (`serialize.dumps`), so the estimate reflects the exact bytes sent to the
    agent, not a dict's key count or a different escaping. The cost counted is
    the WIRE cost (`serialize.estimate_wire_tokens`): the dispatcher ships every
    result twice (text block + structured content), so budgeting one copy would
    let pages slip to roughly double the ceiling (round-12 #12)."""
    if not isinstance(value, str):
        value = _dumps(value)
    return 2 * max(1, len(value) // 4)
