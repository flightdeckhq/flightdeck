"""Playground helpers — sensor bootstrap, dev-stack health, event-feed
poll, and the in-tree MCP reference-server StdioServerParameters
factory.

Anything beyond these helpers stops being a playground and starts
becoming a framework. Keep the surface tight.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------
# Endpoints + auth — single source of truth for every playground script.
# ---------------------------------------------------------------------

_DEFAULT_PORTS = {"http": 80, "https": 443}
_LEADING_USERINFO_RE = re.compile(r"^[^/?#\\]*@")
_SCHEME_AUTHORITY_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_HTTP_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)


def _without_userinfo(value: str) -> str:
    """*value* without userinfo, which is part of the URL's authority only
    (``flightdeck_sensor._without_userinfo``): an ``@`` in the path, the
    query or the fragment leaves the host before it alone, a backslash
    ends an http(s) authority as the URL standard reads it, and the host
    follows the authority's last ``@``."""
    if _HTTP_SCHEME_RE.match(value):
        value = value.replace("\\", "/")
    if not _SCHEME_AUTHORITY_RE.match(value):
        return _LEADING_USERINFO_RE.sub("", value, count=1)
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return value
    if "@" not in parts.netloc:
        return value
    host = parts.netloc.rpartition("@")[2]
    return urllib.parse.urlunsplit(parts._replace(netloc=host))


def server_urls(value: str) -> tuple[str, str]:
    """Return ``(ingestion URL, API URL)`` for a ``FLIGHTDECK_SERVER`` value.

    The sensor's rule (``flightdeck_sensor._resolve_server_urls``) and the
    Claude Code plugin's, copied here because the OpenTelemetry GenAI
    scripts import this module from venvs without the sensor;
    ``contracts/server_urls.json`` holds the cases all three resolve
    alike, and ``sensor/tests/unit/test_init_defaults.py`` runs them
    through this function too. A path whose last segment is ``ingest`` is the ingestion URL,
    and the API URL is that path with the segment replaced by ``api``;
    any other path is the server's base URL and gets ``/ingest`` and
    ``/api`` appended. Only the path is looked at, never the host.

    >>> server_urls("http://localhost:4000/ingest")
    ('http://localhost:4000/ingest', 'http://localhost:4000/api')
    >>> server_urls("http://localhost:4000/")
    ('http://localhost:4000/ingest', 'http://localhost:4000/api')
    >>> server_urls("https://ingest.example.com")
    ('https://ingest.example.com/ingest', 'https://ingest.example.com/api')
    >>> server_urls("https://example.com/ingest-gw/ingest")
    ('https://example.com/ingest-gw/ingest', 'https://example.com/ingest-gw/api')
    >>> server_urls("https://example.com/ingestion")
    ('https://example.com/ingestion/ingest', 'https://example.com/ingestion/api')
    >>> server_urls("https://good.example#@evil.example")
    ('https://good.example/ingest', 'https://good.example/api')
    >>> server_urls("not a url")
    ('not a url', 'not a url')
    """
    stripped = _without_userinfo(value.strip())
    try:
        parts = urllib.parse.urlsplit(stripped)
        port = parts.port
    except ValueError:
        return stripped, stripped
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in _DEFAULT_PORTS or not host:
        return stripped, stripped
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc = f"{netloc}:{port}"
    base_path = parts.path.rstrip("/")
    if base_path.endswith("/ingest"):
        base_path = base_path[: -len("/ingest")].rstrip("/")
    base = f"{scheme}://{netloc}{base_path}"
    return base + "/ingest", base + "/api"


# The value as configured, which init_sensor hands the sensor so that the
# sensor's own resolution (the same rule) is the one in force.
_SERVER = os.environ.get("FLIGHTDECK_SERVER", "http://localhost:4000/ingest")
INGESTION_URL, _DERIVED_API_URL = server_urls(_SERVER)
API_URL = os.environ.get("FLIGHTDECK_API_URL") or _DERIVED_API_URL
API_TOKEN = os.environ.get("FLIGHTDECK_TOKEN", "tok_dev")


# ---------------------------------------------------------------------
# Project root — playground scripts spawn ``python -m
# playground._mcp_reference_server`` and need cwd + PYTHONPATH pinned to
# the repo root so the module path resolves.
# ---------------------------------------------------------------------

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)


# ---------------------------------------------------------------------
# Required-env gate (skip-style exit when an opt-in script can't run).
# ---------------------------------------------------------------------


def require_env(*names: str) -> None:
    """Exit 2 (SKIP) when any of the listed env vars is unset.

    Playground scripts that need API keys / gateway URLs / opt-in flags
    call this at the top so ``run_all.py`` cleanly tags the row SKIP
    rather than failing the whole matrix on a missing key. The skip
    message lists every missing name so an operator sees the full gap
    in one run.
    """
    import sys

    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        print(
            f"SKIP: this script requires {', '.join(missing)}",
            file=sys.stderr,
        )
        sys.exit(2)


# ---------------------------------------------------------------------
# Dev-stack health probe.
# ---------------------------------------------------------------------


def wait_for_dev_stack(timeout_s: float = 30.0) -> None:
    """Block until ingestion + api ``/health`` both return 200.

    Playground scripts depend on ``make dev``; if the stack isn't up
    every script hangs uninformatively while the sensor retries POSTs.
    Explicit probe with a bounded timeout keeps the failure mode loud
    and points operators at the right knob.
    """
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            for url in (f"{INGESTION_URL}/health", f"{API_URL}/health"):
                req = urllib.request.Request(url)
                with urllib.request.urlopen(req, timeout=2) as r:
                    if r.status != 200:
                        raise RuntimeError(f"{url} -> {r.status}")
            return
        except Exception as exc:
            last_err = exc
        time.sleep(0.5)
    raise RuntimeError(
        f"dev stack not ready within {timeout_s}s; is ``make dev`` running? "
        f"Last error: {last_err!r}",
    )


# ---------------------------------------------------------------------
# Sensor bootstrap.
# ---------------------------------------------------------------------


def init_sensor(
    session_id: str,
    *,
    flavor: str,
    agent_type: str = "coding",
    capture_prompts: bool = True,
    **overrides: Any,
) -> None:
    """flightdeck_sensor.init() with playground defaults.

    Required keyword-only ``flavor`` -- every playground script must
    declare a meaningful agent identity (CLAUDE.md rule 40a / sub-rule
    A). No default here because "one size fits all" would re-introduce
    the ``flavor="unknown"`` failure mode this signature exists to
    prevent. Convention: ``playground-<script-name>``.

    ``agent_type`` defaults to ``"coding"`` -- playground scripts are
    developer-facing smoke, matching the locked agent_type vocabulary for
    developer-driven sessions. Override only if the script is
    exercising a non-coding persona on purpose.

    ``capture_prompts`` defaults to ``True`` (sub-rule B). Playground
    is the highest-fidelity smoke surface; it exists to demonstrate
    what the sensor can see, not to validate a minimal happy path.
    ``09_capture.py`` overrides this to exercise the on/off matrix
    explicitly -- otherwise every script captures maximally.

    ``flavor`` propagates via the ``AGENT_FLAVOR`` env var so the
    wire-level ``flavor`` column on sessions carries the playground
    script's intent. ``agent_type`` is passed as a kwarg directly to
    ``flightdeck_sensor.init``.

    Env overrides: FLIGHTDECK_SERVER (default http://localhost:4000/ingest),
    FLIGHTDECK_TOKEN (default tok_dev), FLIGHTDECK_API_URL (derived).
    These are the sensor's own ``init()`` defaults. The sensor gets the
    server value as configured and resolves it itself; the helper
    resolves the same value by the same rule (``server_urls``) into
    ``INGESTION_URL`` / ``API_URL`` for ``assert_event_landed`` and the
    other HTTP helpers in this module, so the two never drift.
    """
    # Wire-level ``flavor`` column propagation. Sensor reads
    # AGENT_FLAVOR from env; setting it explicitly guarantees the
    # helper's flavor wins even if a caller has stale values in
    # their shell.
    os.environ["AGENT_FLAVOR"] = flavor

    # Imported here so the OpenTelemetry GenAI scripts, which run from
    # venvs without the sensor (see _genai.py), can use this module.
    import flightdeck_sensor

    flightdeck_sensor.init(
        server=_SERVER,
        token=API_TOKEN,
        session_id=session_id,
        capture_prompts=capture_prompts,
        agent_type=agent_type,
        quiet=True,
        **overrides,
    )


# ---------------------------------------------------------------------
# Event-feed assertions.
# ---------------------------------------------------------------------


def assert_event_landed(
    session_id: str,
    event_type: str,
    timeout: float = 5.0,
    model_contains: str | None = None,
) -> None:
    """Poll GET /api/v1/sessions/{id} until *event_type* appears.

    When *model_contains* is given, also require that at least one
    matching event's `model` field contains that substring -- use this
    to tie the assertion to a specific provider call rather than any
    event of the requested type.
    """
    req = urllib.request.Request(
        f"{API_URL}/v1/sessions/{session_id}",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    deadline = time.monotonic() + timeout
    seen_types: set[str] = set()
    seen_models: set[str] = set()
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(req, timeout=2) as r:
                events = json.loads(r.read()).get("events", [])
            seen_types = {e["event_type"] for e in events}
            matches = [e for e in events if e.get("event_type") == event_type]
            seen_models = {e.get("model") or "" for e in matches}
            if event_type in seen_types and (
                model_contains is None
                or any(model_contains in (e.get("model") or "") for e in matches)
            ):
                return
        except Exception:
            pass
        time.sleep(0.3)
    detail = (
        f"with model containing {model_contains!r} (saw models {sorted(seen_models)})"
        if model_contains
        else f"(saw {sorted(seen_types) or 'nothing'})"
    )
    raise AssertionError(
        f"event_type {event_type!r} never arrived for session {session_id} "
        f"within {timeout}s {detail}. Is the stack running at {API_URL}?"
    )


def fetch_events_for_session(
    session_id: str,
    *,
    timeout_s: float = 15.0,
    poll_s: float = 0.3,
    expect_event_types: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Poll ``/v1/events?session_id=<uuid>`` until the expected events
    are visible.

    Returns the full events list once every type in
    ``expect_event_types`` is present (default: ``["session_start"]``
    — sensor's first emission), or whatever was observed by
    ``timeout_s``. Playground scripts pass higher-bar lists like
    ``["session_start", "post_call"]`` to wait for the streaming
    drain reconciliation event before asserting on its payload.

    ``from`` is required by the API — without it the endpoint 400s
    and the helper would silently treat it as "no events yet".
    """
    expect = set(expect_event_types or ["session_start"])
    deadline = time.monotonic() + timeout_s
    last: list[dict[str, Any]] = []
    params = f"session_id={session_id}&from=2020-01-01T00:00:00Z&limit=100"
    req = urllib.request.Request(
        f"{API_URL}/v1/events?{params}",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                last = json.loads(r.read()).get("events", [])
            seen = {e.get("event_type") for e in last}
            if expect.issubset(seen):
                return last
        except Exception:
            pass
        time.sleep(poll_s)
    return last


# The worker writes an event's row before its event_content row, so a
# capture-on event can be listed with has_content=true a moment before its
# content is fetchable. Content trails the row by well under a second;
# 10 s bounds the wait at an order of magnitude above that.
CONTENT_LANDED_DEADLINE_S = 10.0
CONTENT_POLL_S = 0.3


def fetch_event_content(event_id: str) -> dict[str, Any]:
    """GET /v1/events/{id}/content, the parsed body. Polls through 404 until
    ``CONTENT_LANDED_DEADLINE_S``: with capture on a 404 means the content
    row has not landed yet. The last 404 is raised."""
    req = urllib.request.Request(
        f"{API_URL}/v1/events/{event_id}/content",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    deadline = time.monotonic() + CONTENT_LANDED_DEADLINE_S
    while True:
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                body: dict[str, Any] = json.loads(r.read())
                return body
        except urllib.error.HTTPError as exc:
            if exc.code != 404 or time.monotonic() > deadline:
                raise
        time.sleep(CONTENT_POLL_S)


def stored_content_of(session_id: str, marker: str, field: str, *, least: int) -> list[Any]:
    """The stored ``field`` (``messages`` or ``input``) of the session's
    post_call whose content holds ``marker`` and at least ``least`` items:
    the call made after a tool-use loop's first call. Waits for it to land.
    """
    deadline = time.monotonic() + CONTENT_LANDED_DEADLINE_S
    while time.monotonic() < deadline:
        events = fetch_events_for_session(session_id, expect_event_types=["post_call"])
        for event in reversed(events):
            if event.get("event_type") != "post_call" or not event.get("has_content"):
                continue
            stored = fetch_event_content(event["id"]).get(field)
            if isinstance(stored, list) and len(stored) >= least and marker in json.dumps(stored):
                return stored
        time.sleep(CONTENT_POLL_S)
    raise AssertionError(f"no post_call content with {marker!r} and {least}+ {field}")


# Instance attributes of the SDKs' raw-response wrappers; a stored
# response holding any of them is the wrapper's state, not the reply.
RAW_WRAPPER_ATTRIBUTES = frozenset({"_stream", "_stream_cls", "_is_sse_stream", "retries_taken"})


def assert_reply_stored(session_id: str, label: str, reply_id: str, served_model: str) -> None:
    """The session's post_call for the reply with id ``reply_id`` stores
    that reply as its response and names ``served_model``, the model the
    reply came from, as its ``model``: what a plain call with the same
    reply reports, also for a call made through a raw view. Waits for the
    call's content to land."""
    deadline = time.monotonic() + CONTENT_LANDED_DEADLINE_S
    # A landed event's content does not change, so each is fetched once.
    stored: dict[str, Any] = {}
    while True:
        events = fetch_events_for_session(session_id, expect_event_types=["post_call"])
        for event in events:
            if event.get("event_type") != "post_call" or not event.get("has_content"):
                continue
            if event["id"] not in stored:
                stored[event["id"]] = fetch_event_content(event["id"]).get("response")
            response = stored[event["id"]]
            if not isinstance(response, dict) or response.get("id") != reply_id:
                continue
            ok = (
                event.get("model") == served_model
                and response.get("model") == served_model
                and not set(response) & RAW_WRAPPER_ATTRIBUTES
            )
            print_result(
                f"{label} stores the reply and the served model",
                ok,
                0,
                f"model={event.get('model')!r} stored id={response.get('id')!r}",
            )
            if not ok:
                raise AssertionError(f"{label}: post_call {event!r} stored {response!r}")
            return
        if time.monotonic() > deadline:
            keys = [sorted(r)[:6] if isinstance(r, dict) else r for r in stored.values()]
            raise AssertionError(
                f"{label}: no post_call stores the reply {reply_id!r}; the stored "
                f"responses had the keys {keys!r}"
            )
        time.sleep(CONTENT_POLL_S)


def instant(stamp: str) -> datetime:
    """The moment an API timestamp names, so two are compared as times,
    never as text: the API trims the fraction's trailing zeros, and
    ``…:59.1Z`` (100 ms) sorts after ``…:59.105Z`` as a string.
    """
    return datetime.fromisoformat(stamp)


def assert_token_cost_fields(
    session_id: str,
    *,
    provider: str,
    platform: str,
    billing_mode: str = "metered",
    require_cost: bool = False,
) -> list[dict[str, Any]]:
    """Assert every post_call of the session carries the token, model and
    cost fields the sensor stamps and the worker fills (ARCHITECTURE.md,
    Cost estimation): the requested and canonical model ids, the
    provider, the billing mode and the serving platform, plus a reported
    cost when ``require_cost``. Returns the post_calls checked."""
    events = fetch_events_for_session(session_id, expect_event_types=["post_call"])
    post_calls = [e for e in events if e.get("event_type") == "post_call"]
    problems: list[str] = []
    for e in post_calls:
        want = {"provider": provider, "billing_mode": billing_mode, "platform": platform}
        for key, value in want.items():
            if e.get(key) != value:
                problems.append(f"{e['id']}: {key}={e.get(key)!r}, want {value!r}")
        if not e.get("model_requested") or not e.get("model"):
            problems.append(f"{e['id']}: model ids missing ({e.get('model_requested')!r})")
        if require_cost and not (
            isinstance(e.get("cost_reported"), (int, float)) and e.get("cost_source") == "agent"
        ):
            problems.append(f"{e['id']}: no reported cost ({e.get('cost_reported')!r})")
    passed = bool(post_calls) and not problems
    print_result(
        "post_call token and cost fields",
        passed,
        0,
        f"{len(post_calls)} post_calls; provider={provider} platform={platform}"
        f" billing={billing_mode}",
    )
    if not passed:
        raise AssertionError(f"token and cost fields wrong: {problems or 'no post_call'}")
    return post_calls


# ---------------------------------------------------------------------
# MCP server StdioServerParameters factory.
# ---------------------------------------------------------------------


def mcp_server_params(module: str) -> Any:
    """Return ``StdioServerParameters`` for an in-tree MCP server module
    (currently ``playground._mcp_reference_server`` and
    ``playground._secondary_mcp_server``), with ``cwd`` + PYTHONPATH
    pinned to the project root so ``python -m <module>`` resolves
    regardless of where the playground was launched from.

    Imports the mcp SDK lazily so playground scripts that don't import
    mcp at all still load on a clean venv.
    """
    import sys

    from mcp import StdioServerParameters

    server_env = dict(os.environ)
    server_env["PYTHONPATH"] = _PROJECT_ROOT + os.pathsep + server_env.get("PYTHONPATH", "")
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", module],
        cwd=_PROJECT_ROOT,
        env=server_env,
    )


# ---------------------------------------------------------------------
# Result line.
# ---------------------------------------------------------------------


# The Claude Sonnet model the scripts call: the MCP policy agents (23, 24),
# the gateway route (15) and the two degrade demos, which start on it and
# are moved to Haiku. Named once, because a retired id is answered 404:
# Anthropic lists retirement dates at
# https://platform.claude.com/docs/en/about-claude/model-deprecations
# (this one: not before 2027-09-28). The pricing catalogue has it, so the
# calls are priced.
ANTHROPIC_SONNET_MODEL = "claude-sonnet-5-5"

# The newest llama-index-llms-anthropic release known to fail on current
# anthropic SDKs whatever the model: releases through 0.12.3 send
# ``temperature``, which anthropic 1.x's Messages.create rejects, and
# 0.13.0 fails inside its own response parsing on anthropic 2.x.
LLAMA_INDEX_ANTHROPIC_LAST_INCOMPATIBLE = (0, 13, 0)
# The model the LlamaIndex scripts call. From 0.13.1 the adapter leaves
# ``temperature`` out for the models that take none (this one), and still
# sends it for older ones (claude-haiku-4-5), whose calls the SDK rejects.
LLAMA_INDEX_ANTHROPIC_MODEL = "claude-haiku-5-5"


def llama_index_anthropic_incompatibility() -> str | None:
    """Why LlamaIndex's Anthropic LLM cannot call
    :data:`LLAMA_INDEX_ANTHROPIC_MODEL` through the installed ``anthropic``
    SDK, or None. llama-index-llms-anthropic through 0.13.0 fails on an
    SDK whose ``Messages.create`` takes no ``temperature`` (anthropic 1.x
    and later), with or without the sensor."""
    import inspect
    from importlib import metadata

    try:
        from anthropic.resources.messages.messages import Messages
    except ImportError:
        return None
    if "temperature" in inspect.signature(Messages.create).parameters:
        return None
    # Scoped to the releases known to fail, so a fixed release runs.
    try:
        adapter = metadata.version("llama-index-llms-anthropic")
    except metadata.PackageNotFoundError:
        return None
    parts = tuple(int(p) for p in adapter.split(".")[:3] if p.isdigit())
    if parts > LLAMA_INDEX_ANTHROPIC_LAST_INCOMPATIBLE:
        return None
    import anthropic

    return (
        f"llama-index-llms-anthropic {adapter} does not work with anthropic "
        f"{anthropic.__version__}; install 0.13.1 or later"
    )


# Milliseconds in a second: a result line's duration is
# ``int((time.monotonic() - t0) * MS_PER_S)``.
MS_PER_S = 1000


def print_result(label: str, passed: bool, duration_ms: int, details: str = "") -> None:
    """Standard result line: '  PASS  <label>  (1240ms)  <details>'."""
    tag = "PASS" if passed else "FAIL"
    print(f"  {tag}  {label}  ({duration_ms}ms){'  ' + details if details else ''}")


# How long a playground run waits for every streamed post_call to land:
# the sensor drains asynchronously and the workers write in batches, so
# the last stream's event can trail its call by several seconds; 20 s is
# an order of magnitude above the worst drain seen on the dev stack.
STREAMED_POST_CALL_DEADLINE_S = 20.0
# One fetch never blocks for more than this, so the deadline above stays
# the only bound on the wait.
STREAMED_POST_CALL_FETCH_TIMEOUT_S = 8.0
# Poll gap: quick enough to notice the last event promptly, slow enough
# not to hammer the API.
STREAMED_POST_CALL_POLL_S = 0.5


def wait_for_streamed_post_calls(
    session_id: str, expected: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Poll until ``expected`` post_call events carrying a ``streaming``
    block have landed for the session, or the deadline passes. Returns
    ``(events, streamed)``: every event of the session as last fetched and
    the streamed post_calls among them, so the caller can report a
    shortfall and keep inspecting the other events."""
    deadline = time.monotonic() + STREAMED_POST_CALL_DEADLINE_S
    while True:
        events = fetch_events_for_session(
            session_id,
            expect_event_types=["post_call"],
            timeout_s=STREAMED_POST_CALL_FETCH_TIMEOUT_S,
        )
        streamed = [
            e
            for e in events
            if e.get("event_type") == "post_call" and (e.get("payload") or {}).get("streaming")
        ]
        if len(streamed) >= expected or time.monotonic() > deadline:
            return events, streamed
        time.sleep(STREAMED_POST_CALL_POLL_S)


# ---------------------------------------------------------------------
# Gemini calls a framework makes through google-genai.
# ---------------------------------------------------------------------

# How long a section waits for its session's events to land: the worker
# writes within a second or two on an idle stack, and 30 s covers one
# loaded by other runs.
EVENTS_LANDED_DEADLINE_S = 30.0
# Poll gap while waiting for them: prompt, without hammering the API.
EVENTS_POLL_S = 0.5
# The client timeout of one Gemini call. Calls answer in a second or two,
# a busy model has taken 37 s, and now and then the API accepts a request
# and never answers it: litellm and google-genai then wait for minutes or
# for ever, and run_all.py's kill reports a bare timeout instead of the
# call that stalled.
GEMINI_TIMEOUT_S = 40
# The platform the sensor reports for a google-genai client on the
# Gemini API (Vertex AI's is "vertex").
GEMINI_API_PLATFORM = "gemini-api"
# How much of what a failed check saw its FAIL line quotes: enough to
# read the events or the stored bodies, short enough to scan.
FAILURE_DETAIL_CHARS = 1500


def gemini_usage_tokens(response: dict[str, Any]) -> tuple[int, int] | None:
    """The input and output tokens a stored Gemini response body reports,
    as the sensor counts a call's: the prompt with the tool-use prompt,
    the candidates with the thoughts. None when it reports no usage."""
    usage = response.get("usageMetadata")
    if not isinstance(usage, dict):
        return None
    return (
        usage.get("promptTokenCount", 0) + usage.get("toolUsePromptTokenCount", 0),
        usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0),
    )


def gemini_reply_text(response: dict[str, Any]) -> str:
    """The answer a stored Gemini response body holds: its first
    candidate's text parts, its thoughts left out."""
    candidates = response.get("candidates") or [{}]
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))


def events_landed(session_id: str, event_type: str, least: int) -> list[dict[str, Any]]:
    """The session's events of ``event_type`` once ``least`` of them have
    landed, or those there at ``EVENTS_LANDED_DEADLINE_S``."""
    deadline = time.monotonic() + EVENTS_LANDED_DEADLINE_S
    while True:
        events = fetch_events_for_session(session_id, expect_event_types=[event_type])
        found = [e for e in events if e.get("event_type") == event_type]
        if len(found) >= least or time.monotonic() > deadline:
            return found
        time.sleep(EVENTS_POLL_S)


# A page of child sessions: more than any playground run opens.
CHILD_SESSIONS_PAGE = 50
# One sessions request never blocks longer than this, so the deadline
# stays the only bound on the wait; a healthy API answers in ms.
CHILD_SESSIONS_FETCH_TIMEOUT_S = 5.0


def child_sessions(parent_id: str, least: int) -> list[dict[str, Any]]:
    """The sessions whose parent is ``parent_id`` once ``least`` of them
    have ended, or those there at ``EVENTS_LANDED_DEADLINE_S``. Only an
    answer from the API counts: an API that never answers raises its
    last error, so a caller expecting no children (``least=0``) cannot
    pass on an unreachable API."""
    req = urllib.request.Request(
        f"{API_URL}/v1/sessions?parent_session_id={parent_id}&limit={CHILD_SESSIONS_PAGE}",
        headers={"Authorization": f"Bearer {API_TOKEN}"},
    )
    deadline = time.monotonic() + EVENTS_LANDED_DEADLINE_S
    while True:
        rows: list[dict[str, Any]] | None = None
        try:
            with urllib.request.urlopen(req, timeout=CHILD_SESSIONS_FETCH_TIMEOUT_S) as r:
                rows = json.loads(r.read()).get("sessions", [])
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # Not answering yet: poll again until the deadline, then raise.
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"the child sessions of {parent_id} could not be listed: {exc}"
                ) from exc
        if rows is not None:
            ended = [c for c in rows if c.get("ended_at")]
            if len(ended) >= least or time.monotonic() > deadline:
                return rows
        time.sleep(EVENTS_POLL_S)


def _gemini_check(label: str, ok: bool, detail: Any) -> None:
    print_result(label, ok, 0, "" if ok else str(detail)[:FAILURE_DETAIL_CHARS])
    if not ok:
        raise AssertionError(f"{label}: {detail}")


def assert_gemini_calls(
    session_id: str,
    label: str,
    *,
    requests: int,
    replies: dict[str, str],
    asked: list[str],
    thinking_calls: int,
    served_models: set[str] | None = None,
) -> list[dict[str, Any]]:
    """What a framework's Gemini calls must leave on its session, which has
    ended (the checks wait for its ``session_end``), in Gemini's terms:

    * one ``post_call`` per request the provider billed (``requests``,
      counted by the caller from what it did), each opened by one
      ``pre_call``;
    * ``provider=google`` on the Gemini API platform, with the requested
      and the canonical model ids (``assert_token_cost_fields``);
    * each ``post_call`` names the model that answered, its stored
      response's ``modelVersion`` (one of ``served_models`` when the
      framework reports it), and carries the tokens that response
      reports, its thoughts as reasoning tokens, and at least
      ``thinking_calls`` of them (the calls asked to think) report thoughts;
    * for each prompt of ``replies`` (the text of a call's one user turn,
      mapped to the text the framework returned), the stored request is
      the body sent, that turn in the API's spelling, and the stored
      response is the reply;
    * one ``tool_call`` per function the model asked for (``asked``).

    Returns the ``post_call`` events."""
    posts = events_landed(session_id, "post_call", requests)
    _gemini_check(
        f"{label}: one post_call per billed request ({requests})",
        len(posts) == requests,
        [(p.get("model"), p.get("tokens_total")) for p in posts],
    )
    kinds = [
        e.get("event_type")
        for e in fetch_events_for_session(
            session_id,
            expect_event_types=["post_call", "session_end"],
            timeout_s=EVENTS_LANDED_DEADLINE_S,
        )
    ]
    _gemini_check(
        f"{label}: one pre_call per call, each closed by a post_call",
        kinds.count("pre_call") == kinds.count("post_call") == requests
        and "llm_error" not in kinds,
        {k: kinds.count(k) for k in sorted({str(k) for k in kinds})},
    )
    assert_token_cost_fields(session_id, provider="google", platform=GEMINI_API_PLATFORM)
    contents = {p["id"]: fetch_event_content(p["id"]) for p in posts}
    problems = []
    thinking = 0
    for p in posts:
        stored = contents[p["id"]]
        response = stored.get("response") or {}
        served = response.get("modelVersion")
        usage = response.get("usageMetadata") or {}
        thoughts = usage.get("thoughtsTokenCount", 0)
        thinking += bool(thoughts)
        reported = gemini_usage_tokens(response)
        if stored.get("provider") != "google" or p.get("model") != served:
            problems.append(("model", p.get("model"), stored.get("provider"), served))
        if served_models is not None and served not in served_models:
            problems.append(("framework's model", served, sorted(served_models)))
        if reported is None or reported != (p.get("tokens_input"), p.get("tokens_output")):
            problems.append(("tokens", p.get("tokens_input"), p.get("tokens_output"), reported))
        # Both ways: reasoning for a call that had no thoughts is as wrong
        # as none for one that had them.
        if (p.get("tokens_reasoning") or 0) != thoughts:
            problems.append(("reasoning", p.get("tokens_reasoning"), thoughts))
    _gemini_check(
        f"{label}: each post_call names the served model and the tokens its response "
        "reported, thoughts as reasoning",
        not problems,
        problems,
    )
    # Without a call that thought, the reasoning half of the check above
    # held over nothing.
    _gemini_check(
        f"{label}: the calls asked to think report their thoughts ({thinking_calls})",
        thinking >= thinking_calls,
        [(p.get("model"), p.get("tokens_reasoning")) for p in posts],
    )
    for prompt, reply in replies.items():
        sent = [{"parts": [{"text": prompt}], "role": "user"}]
        match = [c for c in contents.values() if c.get("input") == sent]
        stored_reply = gemini_reply_text(match[0].get("response") or {}) if match else None
        _gemini_check(
            f"{label}: {prompt!r} is stored as sent, and its reply as received",
            len(match) == 1 and (stored_reply or "").strip() == reply.strip(),
            (len(match), stored_reply, reply),
        )
    tools = events_landed(session_id, "tool_call", len(asked))
    _gemini_check(
        f"{label}: one tool_call per function the model asked for ({len(asked)})",
        sorted(t.get("tool_name") or "" for t in tools) == sorted(asked),
        ([t.get("tool_name") for t in tools], asked),
    )
    return posts
