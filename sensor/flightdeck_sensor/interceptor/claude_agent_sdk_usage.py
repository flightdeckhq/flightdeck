"""Token counts of a Claude Agent SDK run (ARCHITECTURE.md, Sensor >
Claude Agent SDK, Token counts).

The SDK's assistant messages state input and cache tokens exactly and
output only as a placeholder, and some calls never appear in its stream.
Its result messages state the totals. :class:`UsageLedger` works out what
each call is reported with, so that a run's events add up to those totals,
and each turn's share of the running cost and API time.

Nothing here imports the SDK: a result is read by attribute.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from flightdeck_sensor.core.containers import dict_copy
from flightdeck_sensor.providers.anthropic import _CHARS_PER_TOKEN_ESTIMATE

if TYPE_CHECKING:
    from collections.abc import Iterable

_log = logging.getLogger("flightdeck_sensor.interceptor.claude_agent_sdk")

# provider_metadata.output_tokens_source of a call whose output is not
# Claude Code's own count: worked out from its text, or what the turn's
# stated output leaves after calls that were.
ESTIMATED = "estimated"
SPLIT = "split"

# A result whose ``usage`` leaves out the turn's last response: the one
# that crossed the budget, or one an interrupt cut off.
_BUDGET_SUBTYPE = "error_max_budget_usd"
ABORTED_REASONS = frozenset({"aborted_tools", "aborted_streaming"})

# Decimals kept of a turn's cost in USD: a ten-thousandth of the cheapest
# token, which costs a few hundredths of a millionth.
_COST_DIGITS = 12

# The parts of a model id that name a route or a snapshot of the model
# and not the model, as the worker's canonicalisation strips them. Unlike
# it, the key drops the date: a result can name an alias and the message
# the snapshot that served it.
_CONTEXT_TAG = re.compile(r"(?:\s*\[\d+[km]\])+$")
_BEDROCK_PREFIX = re.compile(r"^(?:[a-z-]+\.)?anthropic\.")
_VERSION_SUFFIX = re.compile(r"-v\d+(?::\d+)?$")
_DATE_SUFFIX = re.compile(r"-\d{8}$")
_DOTTED_VERSION = re.compile(r"(\d)\.(\d)")


def model_key(model: Any) -> str:
    """The key two spellings of one model share; "" for no model."""
    if not isinstance(model, str):
        return ""
    key = model.strip().lower().rsplit("/", 1)[-1]
    key = _CONTEXT_TAG.sub("", key)
    key = _BEDROCK_PREFIX.sub("", key).partition("@")[0]
    # The tag can stand in front of a suffix.
    key = _CONTEXT_TAG.sub("", _VERSION_SUFFIX.sub("", key))
    key = _DATE_SUFFIX.sub("", key)
    return _DOTTED_VERSION.sub(r"\1-\2", key)


def _count(mapping: Any, key: str) -> int:
    value = mapping.get(key) if isinstance(mapping, dict) else None
    return value if isinstance(value, int) and value >= 0 else 0


@dataclasses.dataclass(frozen=True)
class Counts:
    """Tokens of a call, or of several. ``cache_write_1h`` is part of
    ``cache_write``."""

    uncached: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_1h: int = 0
    output: int = 0

    def plus(self, other: Counts, sign: int = 1) -> Counts:
        a, b = dataclasses.astuple(self), dataclasses.astuple(other)
        return Counts(*(x + sign * y for x, y in zip(a, b, strict=True)))

    def positive(self) -> Counts:
        """The counts with none below zero, and no more one-hour writes
        than writes."""
        uncached, read, write, one_hour, output = (max(0, n) for n in dataclasses.astuple(self))
        return Counts(uncached, read, write, min(one_hour, write), output)

    def __bool__(self) -> bool:
        return any(dataclasses.astuple(self))


@dataclasses.dataclass(frozen=True)
class Output:
    """The output a call is reported with; ``source`` is None when it is
    Claude Code's own count."""

    tokens: int
    source: str | None = None
    reasoning: int | None = None


@dataclasses.dataclass(frozen=True)
class Call:
    """A model call the stream showed. ``counts.output`` is the
    placeholder; ``exact`` the call's own count, when the stream gave it."""

    model: str | None
    counts: Counts
    one_hour_stated: bool = False
    estimate: int = 0
    exact: Output | None = None


@dataclasses.dataclass(frozen=True)
class Unlisted:
    """What a model used beyond the calls the stream showed."""

    model: str
    counts: Counts
    one_hour_stated: bool


def usage_counts(usage: Any) -> tuple[Counts, bool]:
    """The counts of an Anthropic ``usage`` mapping, and whether it
    states its one-hour cache writes."""
    write = _count(usage, "cache_creation_input_tokens")
    split = usage.get("cache_creation") if isinstance(usage, dict) else None
    one_hour = split.get("ephemeral_1h_input_tokens") if isinstance(split, dict) else None
    stated = isinstance(one_hour, int) and 0 <= one_hour <= write
    counts = Counts(
        uncached=_count(usage, "input_tokens"),
        cache_read=_count(usage, "cache_read_input_tokens"),
        cache_write=write,
        cache_write_1h=_count(split, "ephemeral_1h_input_tokens") if stated else 0,
        output=_count(usage, "output_tokens"),
    )
    return counts, stated


def exact_output(usage: Any) -> Output | None:
    """The output a ``usage`` states with its thinking share; None when
    it states none."""
    tokens = _count(usage, "output_tokens")
    if not tokens:
        return None
    details = usage.get("output_tokens_details")
    thinking = details.get("thinking_tokens") if isinstance(details, dict) else None
    if not isinstance(thinking, int) or not 0 <= thinking <= tokens:
        thinking = None
    return Output(tokens, reasoning=thinking)


def estimate_output(blocks: Iterable[dict[str, Any]]) -> int:
    """Output tokens of a message's content blocks, from the characters
    of its text, its thinking and its tools' input."""
    chars = 0
    for block in blocks:
        for key in ("text", "thinking"):
            value = block.get(key)
            chars += len(value) if isinstance(value, str) else 0
        if block.get("input"):
            chars += len(json.dumps(block["input"], ensure_ascii=False, default=str))
    return chars // _CHARS_PER_TOKEN_ESTIMATE


def _more_than(stated: Any, base: float | None) -> float | None:
    """What a running total adds to ``base``; None when either is not
    known. Claude Code states 0 when it did not work the total out."""
    if not isinstance(stated, (int, float)) or stated <= 0 or base is None or stated < base:
        return None
    return stated - base


class UsageLedger:
    """What a run's events have carried, per model, beside what its
    results state.

    ``resumed``: the run continues an earlier session, whose totals its
    first result includes without saying how much they were.
    """

    def __init__(self, *, resumed: bool = False) -> None:
        self.reset(resumed=resumed)

    def reset(self, *, resumed: bool = False) -> None:
        """Start afresh: Claude Code's running totals did."""
        self._resumed = resumed
        # By model key: what the events carried, and what the running
        # totals held before this run.
        self._counted: dict[str, Counts] = {}
        self._base: dict[str, Counts] = {}
        # The served spelling of each model seen.
        self._names: dict[str, str] = {}
        # Keys of requested spellings (a deployment's own name) to the
        # key of the model a result says they stand for.
        self._aliases: dict[str, str] = {}
        # The output reported for this turn's main-loop calls.
        self._turn: list[int] = []
        # Whether a main-loop call of this turn is missing from ``_turn``.
        self._missed = False
        # The running cost (USD) and API time (ms) at the last result that
        # stated them; None while the next one's share cannot be told.
        self._cost: float | None = None if resumed else 0
        self._api_ms: float | None = None if resumed else 0

    def turn_shares(self, result: Any) -> tuple[float | None, int | None]:
        """What a turn adds to the running cost and API time, each None
        when its result does not say."""
        total = getattr(result, "total_cost_usd", None)
        cost = _more_than(total, self._cost)
        # A /clear or another local command: no model ran.
        idle = (
            getattr(result, "num_turns", None) == 0
            and not getattr(result, "is_error", False)
            and total == self._cost
        )
        if total:
            # A result without a cost leaves its turn's to the next share,
            # so that the shares add up to the total.
            self._cost = total
        total_ms = getattr(result, "duration_api_ms", None)
        api_ms = _more_than(total_ms, self._api_ms)
        if total_ms:
            self._api_ms = total_ms
        elif not idle:
            # A time is the turn's own or nothing: the next share would
            # hold this turn's too.
            self._api_ms = None
        # The subtraction leaves noise far below a token's price.
        return None if cost is None else round(cost, _COST_DIGITS), (
            None if api_ms is None else round(api_ms)
        )

    def record(self, call: Call, *, main_loop: bool) -> Output:
        """The output to report for a call other than a turn's last."""
        output = call.exact or Output(max(call.counts.output, call.estimate), ESTIMATED)
        self._add(call, output)
        if main_loop:
            self._turn.append(output.tokens)
        return output

    def missed(self) -> None:
        """A main-loop call of this turn could not be read, so nothing is known
        of its output, which the turn's result counts all the same."""
        self._missed = True

    def close_turn(self, result: Any, last: Call | None) -> tuple[Output | None, list[Unlisted]]:
        """At a turn's result: the output to report for its last
        main-loop call, if there is one, and what each model used beyond
        the calls the stream showed."""
        stated, one_hour_stated = self._stated(result)
        output = None
        if last is not None:
            output = last.exact or self._settle(last, result, stated)
            self._add(last, output)
        self._turn, self._missed = [], False
        return output, self._unlisted(stated, one_hour_stated)

    def _key(self, model: Any) -> str:
        key = model_key(model)
        return self._aliases.get(key, key)

    def _add(self, call: Call, output: Output) -> None:
        key = self._key(call.model)
        if call.model:
            self._names[key] = call.model
        counts = dataclasses.replace(call.counts, output=output.tokens)
        self._counted[key] = self._counted.get(key, Counts()).plus(counts)

    def _stated(self, result: Any) -> tuple[dict[str, tuple[str, Counts]], bool]:
        """A result's running totals by model key, each with the spelling
        it used, and whether they state one-hour cache writes. Empty when
        the result has none, or only zeros (a crash)."""
        totals = getattr(result, "model_usage", None)
        stated: dict[str, tuple[str, Counts]] = {}
        one_hour_stated = False
        for name, entry in dict_copy(totals).items() if isinstance(totals, dict) else ():
            if not isinstance(entry, dict):
                continue
            one_hour_stated |= "cacheCreationEphemeral1hInputTokens" in entry
            counts = Counts(
                uncached=_count(entry, "inputTokens"),
                cache_read=_count(entry, "cacheReadInputTokens"),
                cache_write=_count(entry, "cacheCreationInputTokens"),
                cache_write_1h=_count(entry, "cacheCreationEphemeral1hInputTokens"),
                output=_count(entry, "outputTokens"),
            )
            key = self._alias(model_key(name), model_key(entry.get("canonicalModel")))
            first_name, sum_so_far = stated.get(key, (str(name), Counts()))
            stated[key] = (first_name, sum_so_far.plus(counts))
        if not any(counts for _, counts in stated.values()):
            return {}, False
        return stated, one_hour_stated

    def _alias(self, key: str, canonical: str) -> str:
        """The key a result's entry counts under; what was counted under
        the entry's own spelling before moves there."""
        if not canonical or canonical == key:
            return key
        self._aliases[key] = canonical
        for counts in (self._counted, self._base):
            if key in counts:
                counts[canonical] = counts.get(canonical, Counts()).plus(counts.pop(key))
        if key in self._names:
            self._names.setdefault(canonical, self._names.pop(key))
        return canonical

    def _settle(self, last: Call, result: Any, stated: dict[str, tuple[str, Counts]]) -> Output:
        placeholder = last.counts.output
        turn = exact_output(getattr(result, "usage", None))
        if (
            turn is None
            or getattr(result, "subtype", None) == _BUDGET_SUBTYPE
            or getattr(result, "terminal_reason", None) in ABORTED_REASONS
        ):
            target, exact, source = max(placeholder, last.estimate), None, ESTIMATED
        else:
            # With a call missed, its output is in here too.
            target = turn.tokens - sum(self._turn)
            source = ESTIMATED if self._missed else SPLIT
            exact = None if self._turn or self._missed else turn
        tokens = target
        key = self._key(last.model)
        if key in stated:
            # What the last call's own model has left: the turn's other
            # calls can have been another model's. On a resumed run's
            # first result that includes the session's past, which only
            # makes the bound looser.
            left = stated[key][1].plus(self._base.get(key, Counts()), -1)
            tokens = min(tokens, left.plus(self._counted.get(key, Counts()), -1).output)
        tokens = max(tokens, placeholder)
        if exact is not None and tokens == target:
            return exact
        return Output(tokens, source)

    def _unlisted(
        self, stated: dict[str, tuple[str, Counts]], one_hour_stated: bool
    ) -> list[Unlisted]:
        if not stated:
            return []
        if self._resumed:
            self._resumed = False
            self._base = {
                key: counts.plus(self._counted.get(key, Counts()), -1)
                for key, (_, counts) in stated.items()
            }
            return []
        unmatched = [key for key, counts in self._counted.items() if counts and key not in stated]
        if unmatched:
            # A wrong match would count the run twice; leaving the rest
            # out only undercounts.
            _log.debug("claude_agent_sdk: result names no usage for %s", unmatched)
            return []
        out = []
        for key, (name, counts) in stated.items():
            counted = self._counted.get(key, Counts())
            rest = counts.plus(self._base.get(key, Counts()), -1).plus(counted, -1).positive()
            if rest:
                self._counted[key] = counted.plus(rest)
                out.append(Unlisted(self._names.get(key, name), rest, one_hour_stated))
        return out
