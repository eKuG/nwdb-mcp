"""Tests for the digest renderer: the context-economy contract.

These test the digest against the REAL gen_ai.* attributes (structured message
arrays and plain strings, input AND output), and verify the budget is enforced on
the OUTPUT by asserting the final response size, not just a flag.
"""
import json
import pytest
from nwdb_mcp import digest


def _size(out):
    """The actual size of the response, in the estimator's unit. The unit is
    WIRE cost: the dispatcher ships every result twice (text block + structured
    content), so one JSON copy is half the real cost (round-12 #12)."""
    return 2 * (len(json.dumps(out, default=str, ensure_ascii=False)) // 4)


def test_digest_reads_input_and_output():
    """The digest reads BOTH the input and the output, not just the first match."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "chat",
         "start_ns": 0, "end_ns": 100,
         "attributes": {
             "gen_ai.input.messages": "What is the capital of France?",
             "gen_ai.output.messages": "The capital of France is Paris.",
         },
         "input_tokens": 10, "output_tokens": 5},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert out["span_count"] == 1
    conv = out["spans"][0]["conversation"]
    # BOTH the input and the output are present: the assistant response is
    # not lost behind the input message.
    assert conv["input"] == "What is the capital of France?"
    assert conv["output"] == "The capital of France is Paris."


def test_digest_normalizes_structured_message_arrays():
    """A JSON array of {role, content} messages is rendered as readable text,
    not shown to the agent as raw JSON."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {
             "gen_ai.input.messages": json.dumps([
                 {"role": "user", "content": "hi"},
                 {"role": "assistant", "content": "hello"},
             ]),
         }},
    ]}
    out = digest.render_trace(trace, mode="digest")
    conv = out["spans"][0]["conversation"]
    # Rendered as readable text, not raw JSON.
    assert "user: hi" in conv["input"]
    assert "assistant: hello" in conv["output"] if "output" in conv else True
    assert conv["input"].startswith("user: hi")


def test_digest_reads_input_output_value_keys():
    """The wire's CONTENT_KEYS (crates/otlp splitter.rs) include `input.value`
    and `output.value`: spans using that convention carry their WHOLE
    conversation there. Dropping the keys rendered such spans content-free."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {"input.value": "What is the capital of France?",
                        "output.value": "The capital of France is Paris."}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    conv = out["spans"][0]["conversation"]
    assert conv["input"] == "What is the capital of France?"
    assert conv["output"] == "The capital of France is Paris."


def test_digest_keeps_embedded_tool_call_metadata():
    """An assistant message routinely carries text AND `tool_calls`; a tool
    result carries the tool's `name`. Extracting only the content field dropped
    both, the first things worth seeing when debugging an agent run."""
    messages = [
        {"role": "user", "content": "what's the weather in SF?"},
        {"role": "assistant", "content": "let me check",
         "tool_calls": [{"id": "c1",
                         "function": {"name": "get_weather",
                                      "arguments": "{\"city\": \"SF\"}"}}]},
        {"role": "tool", "name": "get_weather", "content": "sunny, 18C"},
    ]
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.output.messages": json.dumps(messages)}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    text = out["spans"][0]["conversation"]["output"]
    # The call itself: name AND arguments survive next to the assistant text.
    assert "get_weather" in text
    assert '{"city": "SF"}' in text or "city" in text
    # The tool result keeps which tool produced it.
    assert "tool=get_weather" in text
    # Plain messages render exactly as before.
    assert "user: what's the weather in SF?" in text


def test_digest_parallel_tool_calls_are_matchable_by_id():
    """Parallel tool calls rendered name+args with the id
    DROPPED, and tool results carried no `tool_call_id`: with N calls in
    flight the agent could not tell which result answered which call. The id
    rides on both sides and matches: `name(args)#<id>` on the call,
    `tool_call_id=<id>` on the result, the same string."""
    messages = [
        {"role": "user", "content": "SF and Paris weather?"},
        {"role": "assistant", "content": "checking both",
         "tool_calls": [
             {"id": "call_sf",
              "function": {"name": "get_weather",
                           "arguments": "{\"city\": \"SF\"}"}},
             {"id": "call_paris",
              "function": {"name": "get_weather",
                           "arguments": "{\"city\": \"Paris\"}"}}]},
        {"role": "tool", "name": "get_weather", "tool_call_id": "call_sf",
         "content": "sunny, 18C"},
        {"role": "tool", "name": "get_weather", "tool_call_id": "call_paris",
         "content": "rainy, 12C"},
    ]
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.output.messages": json.dumps(messages)}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    text = out["spans"][0]["conversation"]["output"]
    # Both calls keep name AND args AND the id.
    assert 'get_weather({"city": "SF"})#call_sf' in text
    assert 'get_weather({"city": "Paris"})#call_paris' in text
    # Both results carry the id of the call they answer.
    assert "tool_call_id=call_sf" in text
    assert "tool_call_id=call_paris" in text


def test_digest_tool_call_id_aliases_and_flat_calls():
    """Id aliases from other instrumentations (`call_id` on results, ids on
    FLAT call variants) are correlated too, and a result with no id at all
    simply renders without one (nothing invented)."""
    messages = [
        {"role": "assistant", "content": "checking the clock",
         "tool_calls": [{"id": None, "call_id": "f1", "name": "get_time",
                         "arguments": "{\"tz\": \"UTC\"}"}]},
        {"role": "tool", "name": "get_time", "call_id": "f1",
         "content": "12:00"},
    ]
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.output.messages": json.dumps(messages)}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    text = out["spans"][0]["conversation"]["output"]
    assert "get_time" in text and "#f1" in text
    assert "call_id=f1" in text


def test_digest_dedups_identical_conversations():
    """Two spans with the SAME conversation: the second is a reference, not a
    repetition."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.input.messages": "hello world"}},
        {"span_id": "s1", "service_name": "svc", "name": "op",
         "start_ns": 100, "end_ns": 200,
         "attributes": {"gen_ai.input.messages": "hello world"}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert out["span_count"] == 2
    assert out["spans"][1]["content_distinct"] is False
    assert out["spans"][1]["ref"] == 0
    assert out["spans"][0]["content_distinct"] is True


def test_digest_does_not_conflate_same_prompt_different_answer():
    """Two spans with the same prompt but DIFFERENT answers are NOT conflated:
    the dedup key covers the whole conversation, not just the input."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {
             "gen_ai.input.messages": "what is 2+2",
             "gen_ai.output.messages": "4",
         }},
        {"span_id": "s1", "service_name": "svc", "name": "op",
         "start_ns": 100, "end_ns": 200,
         "attributes": {
             "gen_ai.input.messages": "what is 2+2",
             "gen_ai.output.messages": "four",
         }},
    ]}
    out = digest.render_trace(trace, mode="digest")
    # The two conversations differ (different outputs), so both are distinct.
    assert out["spans"][0]["content_distinct"] is True
    assert out["spans"][1]["content_distinct"] is True
    assert out["spans"][1].get("ref") is None


def test_digest_includes_error_info():
    """The header carries the error message and error type, not just the status."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100, "status_code": 2,
         "status_message": "connection refused", "error_type": "ConnectionError",
         "attributes": {"gen_ai.input.messages": "x"}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    s = out["spans"][0]
    assert s["status"] == "error"
    assert s["status_message"] == "connection refused"
    assert s["error_type"] == "ConnectionError"


def test_digest_includes_token_counts():
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "svc", "name": "op",
         "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.input.messages": "x"},
         "input_tokens": 100, "output_tokens": 50},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert out["spans"][0]["tokens"] == {"input_tokens": 100, "output_tokens": 50}


def test_budget_is_enforced_on_the_final_output():
    """A requested budget of 100 tokens cannot come back as 2,000: the FINAL
    response is measured and shrunk to fit, and the reported estimate matches
    the real size."""
    spans = []
    for i in range(50):
        spans.append({"span_id": f"s{i}", "service_name": "svc", "name": "op",
                      "start_ns": i, "end_ns": i + 1,
                      "attributes": {"gen_ai.input.messages": "x" * 500}})
    trace = {"trace_id": "abc", "spans": spans}
    out = digest.render_trace(trace, mode="digest", max_tokens=200)
    # The reported estimate matches the actual size (fixed point).
    assert out["_budget"]["approx_tokens"] == _size(out)
    # The final response is at or under the budget.
    assert _size(out) <= 200
    assert out["_budget"]["truncated"] is True
    # No conversation bodies came back (they were dropped to fit).
    for s in out["spans"]:
        assert "conversation" not in s or s.get("content_distinct") is False


def test_no_iteration_cap_can_return_oversized_output():
    """Regression: a fixed 64-iteration truncation cap once returned ~17,771
    tokens for a 100-token request when MANY spans each had a moderate
    conversation: every round measured one entry against the WHOLE budget, so
    the loop exhausted its cap and returned the oversized result. The fit loop
    must converge for ANY number of spans at ANY budget: either the output fits,
    or it carries an honest note and no content."""
    for n_spans in (10, 64, 200):
        spans = [{"span_id": f"s{i}", "service_name": "svc", "name": "op",
                  "start_ns": i, "end_ns": i + 1,
                  "attributes": {"gen_ai.input.messages": "m" * 800,
                                 "gen_ai.output.messages": "r" * 400}}
                 for i in range(n_spans)]
        trace = {"trace_id": "abc", "spans": spans}
        out = digest.render_trace(trace, mode="digest", max_tokens=200)
        assert _size(out) <= 200, (
            f"{n_spans} spans x 100-token budget came back at {_size(out)} tokens")
        assert out["_budget"]["approx_tokens"] == _size(out)

    # Same at a mid-size budget: content may show, but the bound still holds.
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": "op",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": "m" * 5000}}
             for i in range(30)]
    out = digest.render_trace({"trace_id": "abc", "spans": spans},
                              mode="digest", max_tokens=800)
    assert _size(out) <= 800


def test_cut_to_chars_never_exceeds_its_budget():
    """Regression: the truncation marker ("… [truncated]", 13 chars) used to be
    appended even when the remaining room was smaller than the marker, so a cut
    could RETURN MORE than its budget, and halving a conversation past that
    point re-emitted the same size every round. Zero progress = the shrink loop
    burned its fuse and returned a single header (the 19-second digest)."""
    conv = {"input": "m" * 50, "output": "r" * 50, "tool_args": "a" * 50}
    for budget in range(0, 120):
        cut = digest._cut_to_chars(conv, budget)
        total = sum(len(v) for v in cut.values() if isinstance(v, str))
        assert total <= budget, f"budget={budget} produced {total} chars"


def test_digest_with_many_spans_and_small_budget_is_fast():
    """Regression: marker overshoot stalled the shrink loop on a 50-span trace:
    4096 wasted full renders (19s wall clock) before the fuse dropped everything
    to one header. With strict progress per round the same call must complete
    promptly AND respect the budget."""
    import time as _time
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": f"op{i}",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": "p" * 800,
                             "gen_ai.output.messages": "c" * 800}}
             for i in range(50)]
    trace = {"trace_id": "abc", "spans": spans}
    t0 = _time.time()
    out = digest.render_trace(trace, mode="digest", max_tokens=200)
    elapsed = _time.time() - t0
    assert elapsed < 5.0, f"digest took {elapsed:.1f}s: the shrink loop stalled"
    assert _size(out) <= 200
    # The cursor made progress: something (even header-only) was shown.
    assert out.get("_budget", {}).get("approx_tokens") is not None


def test_four_hundred_span_digest_is_fast_and_does_not_collapse():
    """Round-12 #13: the halving shrink loop (cut the tail, re-measure the WHOLE
    output) was quadratic in page size: a 400-span trace took ~20 s and then the
    speed fuse dropped the page to a single header even though the budget fit
    many entries. The binary-search fit must be prompt AND show what fits."""
    import time as _time
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": f"op{i}",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": f"prompt {i} " + "q" * 200,
                             "gen_ai.output.messages": "r" * 100}}
             for i in range(400)]
    trace = {"trace_id": "abc", "spans": spans}
    t0 = _time.time()
    out = digest.render_trace(trace, mode="digest", max_tokens=4000)
    elapsed = _time.time() - t0
    assert elapsed < 2.0, f"400-span digest took {elapsed:.1f}s (quadratic regression)"
    assert _size(out) <= 4000
    assert out.get("returned_spans", 0) >= 5, (
        "the page collapsed to a header though the budget fit several entries")
    assert out.get("next_offset") == out["returned_spans"]  # cursor still walkable


def test_budget_pagination_lets_the_agent_fetch_more():
    """When the budget can't fit every span, the response paginates."""
    spans = []
    for i in range(50):
        spans.append({"span_id": f"s{i}", "service_name": "svc", "name": "op",
                      "start_ns": i, "end_ns": i + 1,
                      "attributes": {"gen_ai.input.messages": "y" * 200}})
    trace = {"trace_id": "abc", "spans": spans}
    out = digest.render_trace(trace, mode="digest", max_tokens=1000)
    assert _size(out) <= 1000
    if out["_budget"]["truncated"]:
        assert "next_offset" in out
        assert out["next_offset"] > 0


def test_full_mode_paginates_too():
    """Full mode also paginates to the budget (a 13k-token trace cannot come
    back for a 100-token request)."""
    spans = []
    for i in range(50):
        spans.append({"span_id": f"s{i}", "service_name": "svc", "name": "op",
                      "start_ns": i, "end_ns": i + 1,
                      "attributes": {"gen_ai.input.messages": "z" * 500}})
    trace = {"trace_id": "abc", "spans": spans}
    out = digest.render_trace(trace, mode="full", max_tokens=200)
    assert _size(out) <= 200
    assert out["_budget"]["truncated"] is True


def test_full_mode_annotations_cannot_blow_the_budget():
    """Regression: trace-level annotations ride along in full mode and no amount
    of span dropping shrinks them: a trace with big annotations once came back
    at 2,604 estimated tokens for a 100-token request. Annotations must be
    dropped with an honest note; only the note itself may run slightly over."""
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": "op",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": "z" * 500}}
             for i in range(50)]
    trace = {"trace_id": "abc", "spans": spans,
             "annotations": [{"comment": "x" * 2000} for _ in range(5)]}
    out = digest.render_trace(trace, mode="full", max_tokens=200)
    assert "annotations" not in out
    assert out.get("returned_spans") == 0          # no content fits at all
    assert "next_offset" not in out                # nothing shown → no cursor
    assert "annotations omitted" in out.get("note", "")
    # Tiny budgets: the honest note is the floor, so only a slight overrun is
    # tolerated there (same 1.5x ratio as the original single-copy calibration;
    # rescaled for the wire unit, round-12 #12).
    assert _size(out) <= 300, f"note-only response came back at {_size(out)}"


def test_full_mode_annotations_do_not_eject_every_span():
    """Annotations are fixed overhead decided AFTER the span
    shrink loop used to measure every candidate WITH them in: if they alone
    overflowed, each iteration overflowed and EVERY span was dropped before the
    annotations were removed (zero content shown). Inclusion must be decided
    BEFORE the loop: annotations go first, spans survive."""
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": "op",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": "z" * 500}}
             for i in range(50)]
    trace = {"trace_id": "abc", "spans": spans,
             "annotations": [{"comment": "x" * 2000} for _ in range(5)]}
    # A budget comfortably below annotations + spans, above a handful of spans.
    out = digest.render_trace(trace, mode="full", max_tokens=800)
    assert out.get("returned_spans", 0) > 0, "spans were ejected by annotations"
    assert "annotations" not in out
    assert "annotations omitted" in out.get("note", "")
    assert out.get("next_offset") == out["returned_spans"]  # page stays walkable
    assert _size(out) <= 800, f"response came back at {_size(out)} tokens"


def test_negative_offsets_are_rejected_not_duplicated():
    """A negative `offset` reached range(offset, n) and
    indexed spans from the END, duplicate spans at the head of the page with an
    inflated `remaining`, presented as data. A bad offset is a failed call
    (ValueError -> is_error=True), in both paging modes and for the
    conversation chunker, never a silently-reinterpreted page."""
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": "op",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": f"msg {i}"}}
             for i in range(5)]
    trace = {"trace_id": "abc", "spans": spans}

    for mode in ("digest", "full"):
        with pytest.raises(ValueError, match="offset"):
            digest.render_trace(trace, mode=mode, max_tokens=100000, offset=-2)

    # The drill-in path rejects a negative conversation offset too (it used to
    # clamp silently to 0: content the agent never asked for).
    with pytest.raises(ValueError, match="conversation_offset"):
        digest.render_trace(trace, mode="digest", max_tokens=100000,
                            span_index=0, conversation_offset=-10)

    # offset=0 still works: the guard rejects only negatives.
    out = digest.render_trace(trace, mode="digest", max_tokens=100000, offset=0)
    assert out["returned_spans"] == 5


def test_full_mode_moderate_annotations_never_block_spans():
    """Annotations that FIT ALONE but not alongside any span
    used to keep the metadata and eject every span (the earlier rule only dropped
    them when they overflowed with zero spans). Spans win: the loop runs
    annotation-free, annotations are re-offered only when they still fit."""
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": "op",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": "z" * 300}}
             for i in range(10)]
    trace = {"trace_id": "abc", "spans": spans,
             "annotations": [{"comment": "y" * 600}]}
    # Calibrated on the wire scale: annotations-only ≈ 500 tokens, one span
    # ≈ 370, both ≈ 686.
    out = digest.render_trace(trace, mode="full", max_tokens=500)
    assert out.get("returned_spans", 0) >= 1, "moderate annotations blocked all spans"
    assert "annotations" not in out
    assert "annotations omitted" in out.get("note", "")
    assert _size(out) <= 500, f"response came back at {_size(out)} tokens"
    # The cursor stays walkable so the agent can page for the rest.
    assert out.get("next_offset") == out["returned_spans"]


def test_full_mode_omission_note_is_measured_not_appended_afterwards():
    """The 'annotations omitted' note was appended to the
    FINAL page after the shrink loop had measured candidates WITHOUT it: on this
    trace, budget 400 used to come back at an estimated 417 tokens (and 300 at
    310): disclosure metadata riding past the ceiling. The note is part of the
    output, so every shrink candidate must be measured WITH it, fewer spans
    rather than an overrun, and the omission is still disclosed."""
    spans = [{"span_id": f"s{i}", "service_name": "svc", "name": "op",
              "start_ns": i, "end_ns": i + 1,
              "attributes": {"gen_ai.input.messages": "z" * 300}}
             for i in range(10)]
    trace = {"trace_id": "abc", "spans": spans,
             "annotations": [{"comment": "y" * 600}]}
    # Budgets the old append-after-measure path OVERFLOWED (verified against it,
    # rescaled to the wire unit: 600/800 sit where 300/400 sat before).
    for budget in (600, 800):
        out = digest.render_trace(trace, mode="full", max_tokens=budget)
        assert out.get("returned_spans", 0) >= 1, "the note evicted every span"
        assert _size(out) <= budget, f"budget={budget}: came back at {_size(out)}"
        assert "annotations" not in out
        assert "annotations omitted" in out.get("note", "")
        assert out.get("next_offset") == out["returned_spans"]

    # Sweep the whole transition zone: once any span is shown, the page with its
    # note must fit (the round-3/empty-page degradation is a separate case).
    for budget in range(480, 920, 5):
        out = digest.render_trace(trace, mode="full", max_tokens=budget)
        assert _size(out) <= budget, f"budget={budget}: came back at {_size(out)}"


def test_pagination_offset():
    """offset pages through the spans."""
    spans = []
    for i in range(5):
        spans.append({"span_id": f"s{i}", "service_name": "svc", "name": "op",
                      "start_ns": i, "end_ns": i + 1,
                      "attributes": {"gen_ai.input.messages": f"msg {i}"}})
    trace = {"trace_id": "abc", "spans": spans}
    out = digest.render_trace(trace, mode="digest", max_tokens=100000, offset=3)
    assert out["offset"] == 3
    assert out["returned_spans"] == 2  # spans 3 and 4
    assert out["spans"][0]["idx"] == 3


def test_status_mapping():
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.input.messages": "x"}, "status_code": 2},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert out["spans"][0]["status"] == "error"


def test_duration_ns():
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "start_ns": 100, "end_ns": 350,
         "attributes": {"gen_ai.input.messages": "x"}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert out["spans"][0]["duration_ns"] == 250


def test_duration_ns_with_zero_start():
    """A 0 start timestamp is valid (epoch), not 'missing'."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.input.messages": "x"}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert out["spans"][0]["duration_ns"] == 100


# ---- pagination must never trap the agent ---------------------------------

def _huge_span_trace():
    return {"trace_id": "abc", "spans": [
        {"span_id": f"s{i}", "service_name": "agent", "name": "llm",
         "start_ns": i, "end_ns": i + 1,
         "attributes": {"gen_ai.input.messages": "Q " * 3000,
                        "gen_ai.output.messages": "A " * 2000}}
        for i in range(3)
    ]}


def test_following_the_cursor_always_advances():
    """An agent that re-calls with the returned next_offset must strictly advance
    and terminate: no page may carry a cursor that reproduces the same page."""
    trace = _huge_span_trace()
    offset = 0
    seen_pages = 0
    while seen_pages < 50:  # a hard stop makes a loop a test failure, not a hang
        out = digest.render_trace(trace, mode="digest", max_tokens=600, offset=offset)
        assert _size(out) <= 600
        seen_pages += 1
        nxt = out.get("next_offset")
        if nxt is None:
            break
        assert nxt > offset, "cursor must strictly advance"
        offset = nxt


def test_huge_span_page_advances_instead_of_looping():
    """When a single conversation alone exceeds the budget, the page still moves:
    the span comes back as a marked truncated portion (or, if not even that fits,
    header-only with a drill-in pointer), never an empty page with a stuck cursor."""
    trace = _huge_span_trace()
    # 600 on the wire scale: far below one whole conversation, still above a
    # truncated portion (or a header-only entry).
    out = digest.render_trace(trace, mode="digest", max_tokens=600)
    assert _size(out) <= 600
    assert out["returned_spans"] == 1
    assert out.get("next_offset", 0) > 0, "the cursor must advance past the huge span"
    entry = out["spans"][0]
    # Either a truncated portion that records its full length, or a header-only
    # entry pointing at span_index for chunked retrieval.
    assert "conversation" in entry or entry.get("conversation_omitted") is True
    if entry.get("conversation_truncated"):
        assert entry["conversation_length"] > 0


def test_single_span_conversation_chunks_to_completion():
    """span_index + conversation_offset retrieve ONE oversized span in portions:
    every chunk fits the budget, chunks reassemble to the exact conversation, and
    the last chunk is marked complete."""
    trace = _huge_span_trace()
    budget = 400
    offset = 0
    parts: list[str] = []
    chunks = 0
    while True:
        out = digest.render_trace(trace, span_index=0, max_tokens=budget,
                                  conversation_offset=offset)
        assert _size(out) <= budget, "every chunk must fit the budget"
        sp = out["span"]
        assert sp["conversation_offset"] == offset
        parts.append(sp["conversation"])
        chunks += 1
        assert chunks < 100, "chunking must terminate"
        nxt = sp.get("conversation_next_offset")
        if nxt is None:
            assert sp.get("conversation_complete") is True
            break
        offset = nxt
    assert chunks > 1, "a ~2500-token conversation must need several chunks"

    # The chunks reassemble to exactly the full serialized conversation.
    full = digest._conversation_to_text(digest._span_conversation(trace["spans"][0]))
    assert "".join(parts) == full


def test_tiny_span_budget_returns_honest_note_without_cursor():
    """Below even one span header: an honest note and NO cursor: nothing to
    re-request, so no loop is possible."""
    trace = _huge_span_trace()
    out = digest.render_trace(trace, mode="digest", max_tokens=20)
    assert "next_offset" not in out
    assert "too small" in out["note"]

    out = digest.render_trace(trace, span_index=0, max_tokens=20)
    assert "conversation_next_offset" not in out["span"]
    assert "too small" in out["note"]

    out = digest.render_trace(trace, mode="full", max_tokens=20)
    assert "next_offset" not in out


def test_chunking_never_returns_an_empty_chunk_with_an_unchanged_cursor():
    """Regression: the old shrink loop could trim a chunk to EMPTY and return
    `conversation_next_offset` equal to the offset just requested, an infinite
    loop. Sweeping budgets and offsets, every response must either advance the
    cursor (next_offset > requested), mark the conversation complete, or carry
    an honest too-small note with NO cursor."""
    trace = _huge_span_trace()
    full_len = len(digest._conversation_to_text(digest._span_conversation(trace["spans"][0])))
    for budget in (25, 40, 60, 100, 200, 400):
        for start in range(0, full_len + 200, max(1, full_len // 17)):
            out = digest.render_trace(trace, span_index=0, max_tokens=budget,
                                      conversation_offset=start)
            assert _size(out) <= budget or "too small" in out.get("note", ""), (
                f"budget={budget} start={start}: {_size(out)} tokens, note={out.get('note')!r}")
            sp = out["span"]
            if "conversation_next_offset" in sp:
                assert sp["conversation_next_offset"] > start, (
                    f"stuck cursor: budget={budget} start={start}")
                assert sp["conversation"] != "" or sp["conversation_next_offset"] > start
            elif sp.get("conversation_complete"):
                pass  # terminal state: fine
            else:
                assert "too small" in out.get("note", ""), (
                    f"no cursor, no complete, no honest note: {out}")


def test_span_index_out_of_range_and_contentless():
    trace = _huge_span_trace()
    with pytest.raises(ValueError, match="span_index out of range"):
        digest.render_trace(trace, span_index=99)

    no_conv = {"trace_id": "t", "spans": [{"span_id": "x", "service_name": "s",
                                           "name": "o"}]}
    out = digest.render_trace(no_conv, span_index=0)
    assert out["has_conversation"] is False


# ---- tool content attrs, growing-history dedup, full-mode annotations ------

def test_digest_reads_tool_call_content_attributes():
    """The CURRENT OTel GenAI tool keys (gen_ai.tool.call.arguments,
    gen_ai.tool.call.result, gen_ai.tool.definitions) are all read: an agent
    debugging a wrong tool call needs the arguments and the definitions, not
    just the prompt."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "execute_tool",
         "start_ns": 0, "end_ns": 100,
         "attributes": {
             "gen_ai.tool.name": "get_weather",
             "gen_ai.tool.call.arguments": '{"city": "Paris"}',
             "gen_ai.tool.call.result": "sunny, 21C",
             "gen_ai.tool.definitions": '[{"name": "get_weather"}]',
         }},
    ]}
    out = digest.render_trace(trace, mode="digest")
    conv = out["spans"][0]["conversation"]
    # The arguments are read and rendered as readable text (the normalizer turns
    # a flat JSON object into `key=value` lines, never raw JSON); the point is
    # that they are PRESENT, not lost behind the prompt.
    assert "city=Paris" in conv["tool_arguments"]
    assert conv["tool_result"] == "sunny, 21C"
    assert "get_weather" in conv["tool_definitions"]


def test_growing_history_input_is_deduped_to_the_delta():
    """Agent traces repeat the same growing conversation prefix at every LLM
    call. A span whose input EXTENDS a previous span's input shows only the new
    messages, with a pointer to where the shared prefix lives, while distinct
    outputs keep whole-conversation dedup (content_distinct) intact."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "llm",
         "start_ns": 0, "end_ns": 100,
         "attributes": {"gen_ai.input.messages": "user: hi",
                        "gen_ai.output.messages": "assistant: hello"}},
        {"span_id": "s1", "service_name": "agent", "name": "llm",
         "start_ns": 100, "end_ns": 200,
         "attributes": {"gen_ai.input.messages": "user: hi\nuser: what time is it",
                        "gen_ai.output.messages": "assistant: noon"}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    first, second = out["spans"]
    # First span: full input, no history pointer.
    assert first["conversation"]["input"] == "user: hi"
    assert "history_ref" not in first
    # Second span: the shared prefix is referenced, only the delta is shown.
    assert second["history_ref"] == 0
    assert second["history_prefix_chars"] == len("user: hi")
    assert second["conversation"]["input"] == "\nuser: what time is it"
    # Whole-conversation dedup still holds: the outputs differ, so both spans are
    # distinct (not conflated by a content_distinct=False reference).
    assert second["content_distinct"] is True
    assert second["conversation"]["output"] == "assistant: noon"


def test_history_dedup_does_not_apply_to_unrelated_inputs():
    """A different conversation (not a prefix-extension) is shown in full."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "llm",
         "start_ns": 0, "end_ns": 1,
         "attributes": {"gen_ai.input.messages": "conversation A"}},
        {"span_id": "s1", "service_name": "agent", "name": "llm",
         "start_ns": 1, "end_ns": 2,
         "attributes": {"gen_ai.input.messages": "conversation B entirely"}},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert "history_ref" not in out["spans"][1]
    assert out["spans"][1]["conversation"]["input"] == "conversation B entirely"


def test_full_mode_includes_trace_level_annotations():
    """The API returns trace-level annotations with the trace; full mode is the
    raw trace, so they must not be silently dropped."""
    trace = {"trace_id": "abc",
             "spans": [{"span_id": "s0", "service_name": "svc", "name": "op"}],
             "annotations": [{"name": "common", "value": 5, "comment": "good"}]}
    out = digest.render_trace(trace, mode="full")
    assert out["annotations"] == trace["annotations"]


# ---- round-12 #4: what the digest used to hide -----------------------------------

def test_digest_shows_event_names():
    """Events are how instrumentation signals exceptions and tool failures
    inside a span; the digest used to drop them, making errored spans look
    silent. Names ride in the entry header (bodies stay in full mode)."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "tool",
         "start_ns": 0, "end_ns": 1,
         "attributes": {"gen_ai.tool.name": "fetch"},
         "events": [{"time_ns": 0, "name": "exception",
                     "attributes": {"exception.type": "TimeoutError"}},
                    {"time_ns": 1, "name": "retry"}]},
    ]}
    out = digest.render_trace(trace, mode="digest")
    assert out["spans"][0]["events"] == ["exception", "retry"]


def test_digest_event_names_are_capped():
    """A pathological event list cannot blow the header; the excess is counted."""
    spans = [{"span_id": "s0", "service_name": "svc", "name": "op",
              "events": [{"name": "e" + str(i)} for i in range(50)]}]
    out = digest.render_trace({"trace_id": "abc", "spans": spans}, mode="digest")
    names = out["spans"][0]["events"]
    assert len(names) == digest._MAX_EVENT_NAMES + 1  # cap + the "+N more" line
    assert "more" in names[-1]


def test_digest_reads_flattened_gen_ai_conversation_keys():
    """The flattened OTel GenAI convention (gen_ai.prompt.0.role/.content,
    gen_ai.completion.N.content) rendered spans content-free under the
    exact-match key lookup; the digest must rebuild those conversations."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "llm",
         "start_ns": 0, "end_ns": 1,
         "attributes": {
             "gen_ai.prompt.0.role": "user",
             "gen_ai.prompt.0.content": "what is 2 + 2",
             "gen_ai.completion.0.role": "assistant",
             "gen_ai.completion.0.content": "4",
         }},
    ]}
    out = digest.render_trace(trace, mode="digest")
    conv = out["spans"][0]["conversation"]
    assert conv["input"] == "user: what is 2 + 2"
    assert conv["output"] == "assistant: 4"


def test_digest_reads_flattened_llm_message_keys():
    """The newer llm.input_messages.N.message.* convention (with the message.
    prefix) is rebuilt the same way as the gen_ai.* flattened keys."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "llm",
         "start_ns": 0, "end_ns": 1,
         "attributes": {
             "llm.input_messages.0.message.role": "user",
             "llm.input_messages.0.message.content": "hello there",
             "llm.output_messages.0.message.role": "assistant",
             "llm.output_messages.0.message.content": "hi!",
         }},
    ]}
    out = digest.render_trace(trace, mode="digest")
    conv = out["spans"][0]["conversation"]
    assert conv["input"] == "user: hello there"
    assert conv["output"] == "assistant: hi!"


def test_digest_exact_keys_beat_flattened_fallback():
    """When both conventions are present, the exact CONTENT_ATTRS key wins and
    the flattened form only fills what the exact lookup left empty."""
    trace = {"trace_id": "abc", "spans": [
        {"span_id": "s0", "service_name": "agent", "name": "llm",
         "start_ns": 0, "end_ns": 1,
         "attributes": {
             "gen_ai.input.messages": "exact input",
             "gen_ai.completion.0.content": "flat output",
         }},
    ]}
    out = digest.render_trace(trace, mode="digest")
    conv = out["spans"][0]["conversation"]
    assert conv["input"] == "exact input"
    assert conv["output"] == "flat output"


def test_digest_includes_trace_annotations_when_they_fit():
    """Digest mode used to drop trace-level annotations entirely; with a sane
    budget they ride along like in full mode."""
    trace = {"trace_id": "abc",
             "spans": [{"span_id": "s0", "service_name": "svc", "name": "op",
                        "attributes": {"gen_ai.input.messages": "hi"}}],
             "annotations": [{"name": "common", "value": 5, "comment": "good"}]}
    out = digest.render_trace(trace, mode="digest")
    assert out["annotations"] == trace["annotations"]


def test_digest_annotations_never_eject_conversation():
    """Same rule as full mode: annotations are fixed overhead decided AFTER the
    entries fit; when they would exceed the budget they are omitted with a note
    and the conversation stays."""
    trace = {"trace_id": "abc",
             "spans": [{"span_id": "s0", "service_name": "svc", "name": "op",
                        "attributes": {"gen_ai.input.messages": "hi"}}],
             "annotations": [{"comment": "x" * 4000} for _ in range(5)]}
    out = digest.render_trace(trace, mode="digest", max_tokens=300)
    assert "annotations" not in out
    assert "annotations omitted" in out.get("note", "")
    # The conversation survived: content beats metadata.
    assert out["spans"][0]["conversation"]["input"] == "hi"
