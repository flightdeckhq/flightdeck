"""Unit tests for the token ledger of a Claude Agent SDK run.

The ledger reads a result by attribute, so nothing here needs the SDK.
Each case states what the stream showed and what the result said, and
checks what the run's events carry.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from flightdeck_sensor.interceptor.claude_agent_sdk_usage import (
    Call,
    Counts,
    Output,
    UsageLedger,
    estimate_output,
    exact_output,
    model_key,
    usage_counts,
)

A, B = "claude-opus-5-5", "claude-haiku-5-5"


def _call(
    model: str | None,
    placeholder: int,
    estimate: int = 0,
    *,
    exact: int | None = None,
    **counts: int,
) -> Call:
    return Call(
        model=model,
        counts=Counts(output=placeholder, **counts),
        estimate=estimate,
        exact=None if exact is None else Output(exact),
    )


def _entry(output: int = 0, uncached: int = 0, **fields: Any) -> dict[str, Any]:
    return {"inputTokens": uncached, "outputTokens": output, "costUSD": 0.1, **fields}


def _result(
    output: int | None, models: dict[str, Any] | None, *, thinking: int | None = None, **fields: Any
) -> Any:
    usage: dict[str, Any] | None = None
    if output is not None:
        usage = {"output_tokens": output}
        if thinking is not None:
            usage["output_tokens_details"] = {"thinking_tokens": thinking}
    return SimpleNamespace(usage=usage, model_usage=models, subtype="success", **fields)


class _Run:
    """A ledger with the sum of what its events carried, by model."""

    def __init__(self, *, resumed: bool = False) -> None:
        self.ledger = UsageLedger(resumed=resumed)
        self.sent: dict[str, Counts] = {}

    def _send(self, model: str, counts: Counts) -> None:
        self.sent[model] = self.sent.get(model, Counts()).plus(counts)

    def _sent_call(self, call: Call, output: Output) -> tuple[int, str | None]:
        counts = call.counts.plus(Counts(output=output.tokens - call.counts.output))
        self._send(call.model or "", counts)
        return output.tokens, output.source

    def call(self, call: Call, *, main_loop: bool = True) -> tuple[int, str | None]:
        return self._sent_call(call, self.ledger.record(call, main_loop=main_loop))

    def result(
        self, result: Any, last: Call | None
    ) -> tuple[tuple[int, str | None] | None, dict[str, Counts]]:
        output, unlisted = self.ledger.close_turn(result, last)
        assert (output is None) == (last is None)
        settled = self._sent_call(last, output) if last and output else None
        for rest in unlisted:
            self._send(rest.model, rest.counts)
        return settled, {u.model: u.counts for u in unlisted}

    def outputs(self) -> dict[str, int]:
        return {model: counts.output for model, counts in self.sent.items()}


def test_a_turns_events_add_up_to_what_its_result_states() -> None:
    run = _Run()
    assert run.call(_call(A, 8, 140, uncached=1000)) == (140, "estimated")
    assert run.call(_call(B, 1, 60, uncached=500), main_loop=False) == (60, "estimated")
    last, unlisted = run.result(
        _result(900, {A: _entry(900, 2400), B: _entry(510, 1400)}), _call(A, 3, uncached=1400)
    )
    assert last == (760, "split")
    assert unlisted == {B: Counts(uncached=900, output=450)}
    assert run.sent == {
        A: Counts(uncached=2400, output=900),
        B: Counts(uncached=1400, output=510),
    }


def test_one_call_is_exact_and_unmarked_with_its_thinking() -> None:
    ledger = UsageLedger()
    output, unlisted = ledger.close_turn(
        _result(300, {A: _entry(300, 10)}, thinking=120), _call(A, 3, 80, uncached=10)
    )
    assert output == Output(300, source=None, reasoning=120)
    assert unlisted == []


def test_a_split_or_estimated_call_states_no_thinking() -> None:
    ledger = UsageLedger()
    first = ledger.record(_call(A, 3, 80), main_loop=True)
    last, _ = ledger.close_turn(_result(300, {A: _entry(300)}, thinking=120), _call(A, 3))
    assert last is not None
    assert (first.reasoning, last.reasoning, last.source) == (None, None, "split")


def test_an_output_that_holds_a_call_that_was_missed_is_an_estimate() -> None:
    run = _Run()
    run.ledger.missed()
    last, unlisted = run.result(
        _result(300, {A: _entry(300, 10)}, thinking=120), _call(A, 3, 80, uncached=10)
    )
    assert (last, unlisted) == ((300, "estimated"), {})
    # The next turn missed none.
    last, _ = run.result(_result(50, {A: _entry(350, 20)}), _call(A, 3, 10, uncached=10))
    assert last == (50, None)


def test_a_turn_that_changed_model_does_not_count_the_first_models_output_twice() -> None:
    run = _Run()
    run.call(_call(A, 5, 200))
    last, unlisted = run.result(_result(4100, {A: _entry(4000), B: _entry(100)}), _call(B, 5, 90))
    assert last == (100, "split")
    assert unlisted == {A: Counts(output=3800)}
    assert run.outputs() == {A: 4000, B: 100}


def test_a_sub_agent_estimated_too_high_on_the_main_model_is_taken_back() -> None:
    run = _Run()
    run.call(_call(A, 1, 300), main_loop=False)
    last, unlisted = run.result(_result(500, {A: _entry(700)}), _call(A, 4))
    assert last == (400, "split")
    assert unlisted == {}
    assert run.outputs() == {A: 700}


def test_an_excess_on_another_model_is_absorbed_by_a_later_result() -> None:
    run = _Run()
    run.call(_call(B, 1, 300), main_loop=False)
    last, unlisted = run.result(_result(500, {A: _entry(500), B: _entry(200)}), _call(A, 4))
    assert last == (500, None)
    assert unlisted == {}
    assert run.outputs() == {A: 500, B: 300}, "high by the estimate's excess"
    last, unlisted = run.result(_result(60, {A: _entry(560), B: _entry(450)}), _call(A, 4))
    assert last == (60, None)
    assert unlisted == {B: Counts(output=150)}
    assert run.outputs() == {A: 560, B: 450}


def test_a_background_sub_agent_is_counted_once_across_two_results() -> None:
    """Its message is reported at the first result, before Claude Code
    counts the call."""
    run = _Run()
    run.call(_call(B, 1, 40, uncached=500), main_loop=False)
    _, unlisted = run.result(_result(20, {A: _entry(20), B: _entry(0)}), _call(A, 2))
    assert unlisted == {}
    _, unlisted = run.result(_result(30, {A: _entry(50), B: _entry(90, 700)}), _call(A, 2))
    assert unlisted == {B: Counts(uncached=200, output=50)}
    assert run.sent[B] == Counts(uncached=700, output=90)


@pytest.mark.parametrize(
    "fields",
    [
        {"subtype": "error_max_budget_usd"},
        {"terminal_reason": "aborted_streaming"},
        {"terminal_reason": "aborted_tools"},
    ],
)
def test_a_usage_without_the_last_response_is_not_used(fields: dict[str, str]) -> None:
    run = _Run()
    run.call(_call(A, 3, 50))
    result = _result(60, {A: _entry(1000)})
    vars(result).update(fields)
    last, unlisted = run.result(result, _call(A, 3, 700))
    assert last == (700, "estimated")
    assert unlisted == {A: Counts(output=250)}
    assert run.outputs() == {A: 1000}


def test_an_estimate_at_a_result_is_capped_by_its_models_total() -> None:
    run = _Run()
    last, _ = run.result(
        _result(None, {A: _entry(90)}, terminal_reason="aborted_streaming"), _call(A, 3, 700)
    )
    assert last == (90, "estimated")


@pytest.mark.parametrize("models", [None, {}, {A: _entry()}, {A: "?"}, "?"])
def test_a_result_without_totals_estimates_and_adds_nothing(models: Any) -> None:
    run = _Run()
    run.call(_call(B, 1, 30), main_loop=False)
    last, unlisted = run.result(_result(0, models), _call(A, 3, 70, uncached=20))
    assert last == (70, "estimated")
    assert unlisted == {}
    # What was counted stands, so the next totals are not counted twice.
    last, unlisted = run.result(
        _result(10, {A: _entry(80, 40), B: _entry(35)}), _call(A, 3, uncached=20)
    )
    assert last == (10, None)
    assert unlisted == {B: Counts(output=5)}


def test_the_placeholder_is_the_least_a_call_is_given() -> None:
    run = _Run()
    assert run.call(_call(A, 25, 4)) == (25, "estimated")
    last, _ = run.result(_result(30, {A: _entry(30)}), _call(A, 9))
    assert last == (9, "split")


def test_a_calls_own_count_is_used_as_it_is() -> None:
    run = _Run()
    assert run.call(_call(A, 3, 500, exact=74)) == (74, None)
    last, unlisted = run.result(_result(125, {A: _entry(143, 1187)}), _call(A, 2, 9, exact=51))
    assert last == (51, None)
    assert unlisted == {A: Counts(uncached=1187, output=18)}


def test_a_turn_without_a_main_loop_call_still_adds_what_was_hidden() -> None:
    run = _Run()
    assert run.result(_result(0, {B: _entry(18, 1187)}), None) == (
        None,
        {B: Counts(uncached=1187, output=18)},
    )
    assert run.result(_result(0, {B: _entry(18, 1187)}), None) == (None, {}), "sent once"


def test_each_turn_settles_its_own_output() -> None:
    run = _Run()
    run.call(_call(A, 1, 100))
    run.result(_result(300, {A: _entry(300)}), _call(A, 1))
    assert run.result(_result(40, {A: _entry(340)}), _call(A, 1)) == ((40, None), {})


# -- one-hour cache writes -------------------------------------------------


def test_hidden_one_hour_writes_are_stated_apart() -> None:
    ledger = UsageLedger()
    ledger.record(_call(B, 1, 60, cache_write=2000, cache_write_1h=2000), main_loop=False)
    entry = _entry(60, cacheCreationInputTokens=2800, cacheCreationEphemeral1hInputTokens=2800)
    _, (rest,) = ledger.close_turn(_result(0, {B: entry}), None)
    assert (rest.model, rest.one_hour_stated) == (B, True)
    assert rest.counts == Counts(cache_write=800, cache_write_1h=800)


def test_one_hour_writes_are_never_more_than_the_writes() -> None:
    ledger = UsageLedger()
    # A message that did not state its split.
    ledger.record(_call(B, 1, 60, cache_write=2000), main_loop=False)
    entry = _entry(60, cacheCreationInputTokens=2800, cacheCreationEphemeral1hInputTokens=2800)
    _, (rest,) = ledger.close_turn(_result(0, {B: entry}), None)
    assert rest.counts == Counts(cache_write=800, cache_write_1h=800)


def test_an_older_claude_code_states_no_one_hour_writes() -> None:
    ledger = UsageLedger()
    _, (rest,) = ledger.close_turn(_result(0, {B: _entry(1, cacheCreationInputTokens=2800)}), None)
    assert rest.one_hour_stated is False
    assert rest.counts == Counts(cache_write=2800, output=1)


# -- resumed runs ----------------------------------------------------------


def test_a_resumed_runs_first_totals_are_its_starting_point() -> None:
    run = _Run(resumed=True)
    run.call(_call(A, 3, 50, uncached=10))
    # A crash first: the starting point is still to come.
    assert run.result(_result(0, None), None) == (None, {})
    run.call(_call(A, 3, 50, uncached=10))
    last, unlisted = run.result(
        _result(100, {A: _entry(9150, 1040), B: _entry(5, 5)}), _call(A, 3, uncached=20)
    )
    assert last == (50, "split")
    assert unlisted == {}, "the session's past is not the run's"
    last, unlisted = run.result(
        _result(90, {A: _entry(9250, 1100), B: _entry(7, 5)}), _call(A, 3, uncached=20)
    )
    assert last == (90, None)
    assert unlisted == {A: Counts(uncached=40, output=10), B: Counts(output=2)}


def test_a_reset_starts_the_comparison_afresh() -> None:
    run = _Run(resumed=True)
    run.call(_call(A, 1, 100))
    run.ledger.reset()
    assert run.result(_result(30, {A: _entry(30), B: _entry(18)}), _call(A, 1)) == (
        (30, None),
        {B: Counts(output=18)},
    )


# -- model names -----------------------------------------------------------


@pytest.mark.parametrize(
    "spelling",
    [
        "claude-sonnet-4-5",
        "Claude-Sonnet-4-5",
        "claude-sonnet-4-5-20250929",
        "claude-sonnet-4-5[1m]",
        "claude-sonnet-4-5-20250929[1m]",
        "claude-sonnet-4-5@20250929",
        "claude-sonnet-4-5[1m]@20250929",
        "anthropic.claude-sonnet-4-5-20250929-v1:0",
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0[1m]",
        "global.anthropic.claude-sonnet-4-5-v1",
        "bedrock/eu.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "openrouter/anthropic/claude-sonnet-4.5",
    ],
)
def test_the_spellings_of_a_model_share_a_key(spelling: str) -> None:
    assert model_key(spelling) == "claude-sonnet-4-5"


def test_other_models_keep_their_own_keys() -> None:
    keys = {model_key(m) for m in ("claude-opus-5", "claude-opus-5-5", "claude-opus-5-1", "gpt-5")}
    assert len(keys) == 4
    assert model_key(None) == model_key(7) == ""


def test_a_requested_spelling_meets_the_served_one_and_the_event_names_the_latter() -> None:
    run = _Run()
    served = "claude-haiku-5-5-20260901"
    run.call(_call(served, 1, 10, uncached=5), main_loop=False)
    _, unlisted = run.result(_result(0, {"claude-haiku-5-5[1m]": _entry(30, 25)}), None)
    assert unlisted == {served: Counts(uncached=20, output=20)}


def test_an_entrys_canonical_model_is_a_match_too() -> None:
    """A deployment's own name in the totals, before and after its first
    message is seen."""
    entry = {"canonicalModel": "claude-opus-5-5"}
    run = _Run()
    _, unlisted = run.result(_result(0, {"my-deployment": _entry(10, **entry)}), None)
    assert unlisted == {"my-deployment": Counts(output=10)}
    run.call(_call(A, 1, 5), main_loop=False)
    run.call(_call("my-deployment", 1, 5), main_loop=False)
    _, unlisted = run.result(_result(0, {"my-deployment": _entry(24, **entry)}), None)
    assert sum(c.output for c in unlisted.values()) == 4


def test_counts_kept_under_a_requested_spelling_move_to_its_model() -> None:
    run = _Run()
    run.call(_call("my-deployment", 1, 5), main_loop=False)
    totals = {"my-deployment": _entry(24, canonicalModel="claude-opus-5-5")}
    _, unlisted = run.result(_result(0, totals), None)
    assert unlisted == {"my-deployment": Counts(output=19)}


@pytest.mark.parametrize("model", ["another-model", None])
def test_a_model_the_result_does_not_name_adds_nothing(
    model: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    run = _Run()
    run.call(_call(model, 1, 50, uncached=1000), main_loop=False)
    with caplog.at_level(logging.DEBUG, logger="flightdeck_sensor.interceptor.claude_agent_sdk"):
        last, unlisted = run.result(_result(20, {A: _entry(20), B: _entry(60, 1000)}), _call(A, 1))
    assert last == (20, None)
    assert unlisted == {}, "it may be the same model under a name we do not know"
    assert "names no usage" in caplog.text


# -- reading usage ---------------------------------------------------------


def test_a_usage_is_read_with_its_one_hour_writes() -> None:
    usage = {
        "input_tokens": 1,
        "cache_read_input_tokens": 2,
        "cache_creation_input_tokens": 30,
        "cache_creation": {"ephemeral_1h_input_tokens": 20},
        "output_tokens": 4,
    }
    assert usage_counts(usage) == (Counts(1, 2, 30, 20, 4), True)
    more_than_all = {**usage, "cache_creation": {"ephemeral_1h_input_tokens": 31}}
    assert usage_counts(more_than_all) == (Counts(1, 2, 30, 0, 4), False)
    assert usage_counts({"input_tokens": -1, "output_tokens": "4"}) == (Counts(), False)
    assert usage_counts(None) == (Counts(), False)


@pytest.mark.parametrize("thinking", [None, "7", -1, 11])
def test_a_thinking_share_that_does_not_fit_is_left_out(thinking: Any) -> None:
    usage = {"output_tokens": 10, "output_tokens_details": {"thinking_tokens": thinking}}
    assert exact_output(usage) == Output(10)


def test_an_estimate_counts_text_thinking_and_tool_input() -> None:
    blocks = [
        {"type": "text", "text": "a" * 40},
        {"type": "thinking", "thinking": "b" * 40, "signature": "c" * 400},
        {"type": "tool_use", "id": "x" * 400, "name": "Bash", "input": {"command": "ls"}},
        {"type": "text", "text": None},
    ]
    assert estimate_output(blocks) == (40 + 40 + len('{"command": "ls"}')) // 4
    assert estimate_output([]) == 0


# -- a turn's share of the running cost and API time -----------------------


def _shares(ledger: UsageLedger, *totals: tuple[float | None, int]) -> list[Any]:
    return [
        ledger.turn_shares(SimpleNamespace(total_cost_usd=cost, duration_api_ms=ms))
        for cost, ms in totals
    ]


def test_a_turns_shares_are_what_it_adds_to_the_running_totals() -> None:
    shares = _shares(UsageLedger(), (0.1, 700), (0.3, 750), (0.3, 750))
    assert shares == [(0.1, 700), (0.2, 50), (0.0, 0)], "without the noise of a subtraction"


def test_a_cost_a_result_leaves_out_is_in_the_next_share_and_a_time_in_none() -> None:
    shares = _shares(UsageLedger(), (0.1, 700), (None, 0), (0, 0), (0.4, 900), (0.5, 950))
    assert shares == [(0.1, 700), (None, None), (None, None), (0.3, None), (0.1, 50)]


@pytest.mark.parametrize("cleared", [False, True])
def test_a_first_turn_without_a_time_leaves_it_out_of_the_seconds_share(cleared: bool) -> None:
    ledger = UsageLedger()
    if cleared:
        _shares(ledger, (0.5, 700))
        ledger.reset()
    shares = _shares(ledger, (0.1, 0), (0.3, 5000), (0.4, 5100))
    assert shares == [(0.1, None), (0.2, None), (0.1, 100)]


@pytest.mark.parametrize(
    ("command", "share"),
    [
        ({}, 300),
        ({"num_turns": 1}, None),
        ({"is_error": True}, None),
        ({"total_cost_usd": 0.2}, None),
        ({"total_cost_usd": None}, None),
    ],
)
def test_only_a_command_that_ran_no_model_leaves_the_next_time_known(
    command: dict[str, Any], share: int | None
) -> None:
    ledger = UsageLedger()
    _shares(ledger, (0.1, 700))
    idle = {"num_turns": 0, "is_error": False, "total_cost_usd": 0.1, "duration_api_ms": 0}
    assert ledger.turn_shares(SimpleNamespace(**{**idle, **command}))[1] is None
    assert _shares(ledger, (0.3, 1000))[0][1] == share


def test_a_time_after_a_clear_is_the_turns_own() -> None:
    """Its result comes after the reset, and states no cost and no time."""
    ledger = UsageLedger()
    ledger.turn_shares(
        SimpleNamespace(num_turns=0, is_error=False, total_cost_usd=0, duration_api_ms=0)
    )
    assert _shares(ledger, (0.1, 60)) == [(0.1, 60)]


def test_totals_of_an_unknown_past_only_set_the_start() -> None:
    assert _shares(UsageLedger(resumed=True), (5.0, 9000), (5.5, 9100)) == [
        (None, None),
        (0.5, 100),
    ]


def test_totals_that_start_again_are_the_next_turns_own() -> None:
    ledger = UsageLedger()
    _shares(ledger, (0.5, 700))
    ledger.reset()
    assert _shares(ledger, (0.1, 60)) == [(0.1, 60)]
    # Without word of a reset the drop is no share.
    assert _shares(ledger, (0.05, 20), (0.06, 30)) == [(None, None), (0.01, 10)]
