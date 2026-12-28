"""The recorder of the agent frameworks keeps no provider's ids or blobs, and
the recordings it made of the pinned versions show what their scenarios say.

tests/otlp/record_genai.py, run here on requests built by hand and on the
committed recordings. No framework, no model and no network.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("opentelemetry.proto")

from ..otlp import record_genai as genai  # noqa: E402
from ..otlp.fixture_checks import fixture_files  # noqa: E402

OTLP = Path(__file__).resolve().parents[1] / "otlp"
RECORDED = OTLP.parent / "fixtures" / "otlp"


def _pins(file: str) -> dict[str, str]:
    """The versions a requirements file pins."""
    pin = re.compile(r"^([\w-]+)(?:\[[\w,]+\])?==(\S+)$", re.MULTILINE)
    return dict(pin.findall((OTLP / file).read_text()))


# Google ADK has an environment of its own.
_SHARED, _ADK = _pins("requirements-genai.txt"), _pins("requirements-genai-adk.txt")
PINNED = {f: _ADK if f == "google-adk" else _SHARED for f in genai.FRAMEWORKS}
SCENARIOS = {f"{s['framework']}/{s['name']}": s for s in genai.SCENARIOS}
# A provider's own id of a request or an answer: Anthropic's and OpenAI's by
# their prefixes. What the recorder writes instead is padded with zeros.
PROVIDER_ID = re.compile(rb"\b(?:req|msg|resp)_(?!0{16})[A-Za-z0-9]{20,}")
BLOB = re.compile(rb"[A-Za-z0-9+/_=-]{120,}")


def _attribute(key: str, value: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": value}}


def _traces(*spans: list[dict[str, Any]]) -> dict[str, Any]:
    """A request the recorder received, with one span per attribute list."""
    body = {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {"spans": [{"name": "chat m", "attributes": a} for a in spans]}
                ]
            }
        ]
    }
    return {
        "path": "/v1/traces",
        "content_type": "application/json",
        "body": json.dumps(body).encode(),
    }


def _folder(framework: str) -> Path:
    package = genai.FRAMEWORKS[framework]["package"]
    return RECORDED / f"{framework}-{PINNED[framework][package]}"


def _manifest(name: str) -> tuple[Path, dict[str, Any]]:
    framework, scenario = name.split("/")
    folder = _folder(framework) / scenario
    return folder, json.loads((folder / "manifest.json").read_text())


def _requests(name: str) -> list[dict[str, Any]]:
    folder, manifest = _manifest(name)
    return [
        {**r, "body": (folder / r["file"]).read_bytes()} for r in manifest["requests"]
    ]


def test_a_providers_ids_become_numbers_and_equal_ones_stay_equal() -> None:
    google, anthropic = "aB3-xYz_9QpLmN0", "msg_01" + "Ab3" * 7
    request, openai = "req_01" + "Cd4" * 7, "resp_" + "0a1b" * 12
    spans = [[_attribute("gen_ai.response.id", i)] for i in (google, anthropic, openai)]
    clean = genai.cleaner(lambda text: text, [_traces(*spans)])

    assert clean(google) == f"response_{1:032d}"
    assert clean(f'{{"responseId": "{google}"}}') == (
        f'{{"responseId": "response_{1:032d}"}}'
    )
    assert clean(f"{anthropic} {request} {anthropic}") == (
        f"msg_{1:032d} req_{1:032d} msg_{1:032d}"
    )
    assert clean(openai) == f"resp_{1:032d}"
    # A tool call's id joins the call to its result and names no account.
    assert clean("toolu_01AbCdEfGhIjKlMnOpQrStUv") == "toolu_01AbCdEfGhIjKlMnOpQrStUv"


def test_an_encrypted_thought_is_not_kept() -> None:
    clean = genai.cleaner(lambda text: text, [])
    signature = "Eq4Cw" * 40
    assert clean(f'{{"signature": "{signature}"}}') == '{"signature": "[opaque]"}'


def test_the_scrubbing_of_paths_still_runs() -> None:
    clean = genai.cleaner(lambda text: text.replace("/tmp/x", "/home/user/p"), [])
    assert clean("in /tmp/x") == "in /home/user/p"


def test_an_attribute_only_another_span_has_is_missing() -> None:
    chunk = _attribute(genai.FIRST_CHUNK, "0.5")
    tool = [_attribute("gen_ai.operation.name", "execute_tool"), chunk]
    call = [_attribute("gen_ai.operation.name", "chat"), chunk]
    # The Anthropic SDK's span of the same call.
    sdk = [*call, _attribute("anthropic.request.id", "req_1")]
    expect = {"model_attributes": [genai.FIRST_CHUNK]}
    missing = [f"attribute {genai.FIRST_CHUNK}"]
    assert genai._missing([_traces(tool)], expect) == missing
    assert genai._missing([_traces(tool, sdk)], expect) == missing
    assert genai._missing([_traces(tool, sdk, call)], expect) == []


def test_a_metric_that_was_not_sent_is_missing() -> None:
    def sent(name: str) -> dict[str, Any]:
        scope = {"metrics": [{"name": name}]}
        body = {"resourceMetrics": [{"scopeMetrics": [scope]}]}
        return {
            "path": "/v1/metrics",
            "content_type": "application/json",
            "body": json.dumps(body).encode(),
        }

    expect = {"metrics": ["a.b"]}
    assert genai._missing([sent("a.c")], expect) == ["metric a.b"]
    assert genai._missing([sent("a.c"), sent("a.b")], expect) == []


@pytest.mark.parametrize("framework", ["pydantic-ai", "google-adk"])
def test_a_run_that_was_not_streamed_does_not_pass_for_a_streamed_one(
    framework: str,
) -> None:
    expect = SCENARIOS[f"{framework}/stream-protobuf"]["expect"]
    assert genai._missing(_requests(f"{framework}/stream-protobuf"), expect) == []
    assert genai._missing(_requests(f"{framework}/tool-protobuf"), expect) != []


def test_a_gemini_run_must_have_two_answers_and_a_thought() -> None:
    def call(thoughts: int, status: int = 200) -> dict[str, Any]:
        path = "/v1beta/models/m:generateContent"
        return {
            "path": path,
            "status": status,
            "usage": {"thoughtsTokenCount": thoughts},
        }

    assert genai._google_thought([call(0), call(5)]) == ""
    assert "not 2" in genai._google_thought([call(5), call(5, 503)])
    assert "thinking" in genai._google_thought([call(0), call(0)])


def test_the_tap_keeps_the_last_count_of_a_gemini_stream() -> None:
    spec = importlib.util.spec_from_file_location(
        "provider_tap", OTLP / "genai" / "provider_tap.py"
    )
    assert spec and spec.loader
    tap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tap)
    parts = [
        {"responseId": "an-id", "usageMetadata": {"promptTokenCount": 7}},
        {"usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3}},
    ]
    body = "".join(f"data: {json.dumps(p)}\r\n\r\n" for p in parts).encode()
    assert tap._summary(200, "/v1beta/models/m:streamGenerateContent", body) == {
        "path": "/v1beta/models/m:streamGenerateContent",
        "status": 200,
        "usage": {"promptTokenCount": 7, "candidatesTokenCount": 3},
    }


@pytest.mark.parametrize("framework", sorted(genai.FRAMEWORKS))
def test_the_pinned_version_of_a_framework_is_recorded_whole(framework: str) -> None:
    want = {s["name"] for s in genai.SCENARIOS if s["framework"] == framework}
    assert {p.parent.name for p in _folder(framework).glob("*/manifest.json")} == want


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_a_recording_shows_what_its_scenario_says(name: str) -> None:
    folder, manifest = _manifest(name)
    scenario = SCENARIOS[name]
    assert manifest["about"] == scenario["about"]
    assert manifest["runner_args"] == scenario["args"]
    pinned = PINNED[scenario["framework"]]
    versions = manifest["versions"]
    assert {p: versions[p] for p in pinned if p in versions} == {
        p: v for p, v in pinned.items() if p in versions
    }
    assert genai._missing(_requests(name), scenario["expect"]) == []
    if "check" in scenario:
        assert scenario["check"](manifest["provider_calls"]) == ""
    for path in fixture_files(folder):
        raw = path.read_bytes()
        assert not PROVIDER_ID.search(raw), path.name
        assert not BLOB.search(raw), path.name


def _billed(usage: dict[str, Any]) -> tuple[int, int]:
    """A provider's own count of one call: the whole input, cached tokens
    included, and the whole output, thinking included."""
    if "promptTokenCount" in usage:  # Google
        thoughts = usage.get("thoughtsTokenCount", 0)
        return usage["promptTokenCount"], usage["candidatesTokenCount"] + thoughts
    if "prompt_tokens" in usage:  # OpenAI, chat completions
        return usage["prompt_tokens"], usage["completion_tokens"]
    # OpenAI's Responses API, and Anthropic, whose input leaves the cache out.
    cache = ("cache_creation_input_tokens", "cache_read_input_tokens")
    return (
        usage["input_tokens"] + sum(usage.get(k) or 0 for k in cache),
        usage["output_tokens"],
    )


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_the_model_calls_count_what_the_provider_counted(name: str) -> None:
    _, manifest = _manifest(name)
    provider = [
        _billed(c["usage"]) for c in manifest["provider_calls"] if c["status"] < 400
    ]
    reported = []
    for span in genai.trace_spans(_requests(name)):
        attrs = {a["key"]: genai.json_value(a["value"]) for a in span["attributes"]}
        if genai.framework_call(attrs) and "gen_ai.usage.input_tokens" in attrs:
            reported.append(
                (
                    int(attrs["gen_ai.usage.input_tokens"]),
                    int(attrs["gen_ai.usage.output_tokens"]),
                )
            )
    assert sorted(reported) == sorted(provider)
