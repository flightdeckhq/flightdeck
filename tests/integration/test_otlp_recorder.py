"""The shared OTLP recorder cleans what it writes and refuses what it
cannot clean.

tests/otlp/recorder.py writes every recorded fixture (record_claude_code.py,
record_codex.py, record_gemini_cli.py, record_genai.py). These tests run
its cleaning and its refusals on requests built here: no exporter, model
or network is involved. The recorder needs opentelemetry-proto, which the
sensor's dev dependencies bring; where it is missing this module is
skipped.
"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("opentelemetry.proto")

from google.protobuf import field_mask_pb2  # noqa: E402
from google.protobuf.descriptor import FieldDescriptor  # noqa: E402
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (  # noqa: E402
    ExportTraceServiceRequest,
)

from ..otlp import recorder  # noqa: E402
from ..otlp.recorded_words import CODEX, reducer_of  # noqa: E402


def _request(*values: str) -> dict[str, Any]:
    """A recorded protobuf trace export with one span per value, holding
    it as a string attribute and inside an array attribute."""
    msg = ExportTraceServiceRequest()
    scope = msg.resource_spans.add().scope_spans.add()
    for i, value in enumerate(values):
        span = scope.spans.add()
        span.trace_id = bytes([1]) * 16
        span.span_id = bytes([i + 2]) * 8
        span.name = "probe"
        span.start_time_unix_nano = 1
        span.end_time_unix_nano = 2
        note = span.attributes.add()
        note.key = "note"
        note.value.string_value = value
        notes = span.attributes.add()
        notes.key = "notes"
        notes.value.array_value.values.add().string_value = value
    return {
        "path": "/v1/traces",
        "content_type": "application/x-protobuf",
        "content_encoding": None,
        "body": msg.SerializeToString(),
    }


def _strings(out_dir: Path) -> list[str]:
    """Every string attribute value of a written scenario's spans."""
    msg = ExportTraceServiceRequest.FromString((out_dir / "001-traces.pb").read_bytes())
    found = []
    for resource in msg.resource_spans:
        for scope in resource.scope_spans:
            for span in scope.spans:
                for attr in span.attributes:
                    found.append(attr.value.string_value)
                    found += [v.string_value for v in attr.value.array_value.values]
    return [s for s in found if s]


def test_repeated_fields_are_read_on_every_protobuf_release() -> None:
    """protobuf 7 dropped FieldDescriptor.label for is_repeated, and 5.x
    has no is_repeated: the recorder reads whichever the release has."""
    assert recorder._is_repeated(SimpleNamespace(is_repeated=True))
    assert not recorder._is_repeated(SimpleNamespace(is_repeated=False))
    assert recorder._is_repeated(SimpleNamespace(label=FieldDescriptor.LABEL_REPEATED))
    assert not recorder._is_repeated(
        SimpleNamespace(label=FieldDescriptor.LABEL_OPTIONAL)
    )


def test_cleaning_reaches_repeated_strings_and_messages(tmp_path: Path) -> None:
    """With the installed protobuf's own descriptors, a path is scrubbed in
    repeated messages (spans, attributes, array values) and in repeated
    strings."""
    work = tmp_path / "work"
    scrub = recorder.scrubber(work)
    out = tmp_path / "out"
    recorder.write_scenario(
        [_request(f"{work}/a", f"{work}/b")], out, {"scenario": "probe"}, scrub
    )
    assert _strings(out) == ["/home/user/project/a"] * 2 + ["/home/user/project/b"] * 2
    mask = field_mask_pb2.FieldMask(paths=[f"{work}/c", f"{work}/d"])
    recorder._clean_pb_tree(mask, scrub)
    assert list(mask.paths) == ["/home/user/project/c", "/home/user/project/d"]


def test_a_dashed_checkout_path_is_scrubbed(tmp_path: Path) -> None:
    """This repository's path in the dashed form a Claude Code project
    directory takes is replaced, like the plain path."""
    dashed = recorder.dashed(recorder.REPO)
    out = tmp_path / "out"
    recorder.write_scenario(
        [_request(f"/home/user/.claude/projects/{dashed}/session.jsonl")],
        out,
        {"scenario": "probe"},
        recorder.scrubber(tmp_path / "work"),
    )
    assert (
        _strings(out)
        == ["/home/user/.claude/projects/-home-user-flightdeck/session.jsonl"] * 2
    )


def test_a_scenario_naming_this_machine_is_not_written(tmp_path: Path) -> None:
    """The host name, the user name or a checkout's dashed path in a form
    the scrubbing does not replace (here upper case) makes the recorder
    refuse the scenario and remove what it wrote."""
    names = recorder.machine_values()
    assert any(label.startswith("the checkout path") for label in names), names
    for i, (label, value) in enumerate(names.items()):
        out = tmp_path / f"out-{i}"
        with pytest.raises(SystemExit) as refused:
            recorder.write_scenario(
                [_request(f"ran on {value.upper()} today")],
                out,
                {"scenario": "probe"},
                recorder.scrubber(tmp_path / "work"),
            )
        assert label in str(refused.value)
        assert not out.exists()


def test_a_scenario_holding_a_credential_of_the_environment_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value of a credential-named environment variable, even one no
    credential pattern knows, is refused, and the refusal never repeats it."""
    secret = "probe-" + "q7" * 15
    monkeypatch.setenv("FD_RECORDER_PROBE_API_KEY", secret)
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as refused:
        recorder.write_scenario(
            [_request(f"x {secret} y")],
            out,
            {"scenario": "probe"},
            recorder.scrubber(tmp_path / "work"),
        )
    assert "credential" in str(refused.value)
    assert secret not in str(refused.value)
    assert not out.exists()


def test_a_manifest_naming_this_machine_is_not_written(tmp_path: Path) -> None:
    """What a driver puts in the manifest (provider_calls among it) is
    checked like the request files: a host name, a home directory or an
    account id there makes the recorder refuse the scenario."""
    planted = {
        "home directory": [{"path": "/home/alice/repo"}],
        "account id": [{"error": {"code": "org-" + "Ab1" * 8}}],
    }
    for label, value in recorder.machine_values().items():
        if label.startswith("the host name"):
            planted[label] = [{"path": f"/v1/{value}"}]
    for i, (what, calls) in enumerate(planted.items()):
        out = tmp_path / f"out-{i}"
        with pytest.raises(SystemExit) as refused:
            recorder.write_scenario(
                [_request("fine")],
                out,
                {"scenario": "probe", "provider_calls": calls},
                recorder.scrubber(tmp_path / "work"),
            )
        assert "manifest.json" in str(refused.value), what
        assert not out.exists(), what


_REQUEST_IDS = ["req_" + "0f" * 16, "req_" + "1e" * 16]
_RAY = "9ab" + "1" * 13 + "-TLV"


def _codex_request(work: Path) -> bytes:
    """An export of the shape Codex sends: errors that name the request to
    the provider, and a machine path in a tool's arguments."""

    def record(**attributes: str) -> dict[str, Any]:
        return {
            "observedTimeUnixNano": "1",
            "attributes": [
                {"key": k.replace("__", "."), "value": {"stringValue": v}}
                for k, v in attributes.items()
            ],
        }

    records = [
        record(auth__request_id=_REQUEST_IDS[0], auth__cf_ray=_RAY),
        record(auth__request_id=_REQUEST_IDS[1]),
        record(error__message=json.dumps({"id": _REQUEST_IDS[0], "ray": _RAY})),
        record(arguments=json.dumps({"cmd": f"cat {work}/three.txt"})),
    ]
    resource = {"attributes": [{"key": "host.name", "value": {"stringValue": "box-7"}}]}
    return json.dumps(
        {
            "resourceLogs": [
                {"resource": resource, "scopeLogs": [{"logRecords": records}]}
            ]
        }
    ).encode()


def test_a_codex_scenario_is_scrubbed_with_its_hooks(tmp_path: Path) -> None:
    """Sent to the recorder as Codex sends it: request ids become numbers
    that keep equal ids equal, the declared attributes are kept, the token
    is not, and the hooks' payloads are cleaned and listed."""
    work = tmp_path / "work"
    server = recorder.Recorder()
    server.start()
    try:
        request = urllib.request.Request(
            f"{server.endpoint}/v1/logs",
            data=_codex_request(work),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer a-token-of-the-recording",
                "X-Flightdeck-Attributes": "flightdeck.capture_prompts=true",
            },
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.status == 200
    finally:
        server.shutdown()
    out = tmp_path / "codex-0.180.0" / "probe"
    manifest = {
        "scenario": "probe",
        "agent": "codex",
        "version": "0.180.0",
        "system": "Linux x86_64",
        "source": "recorded",
        "provider": "stub model",
        "content": True,
        "commands": [["codex", "exec", "cat /home/user/project/three.txt"]],
    }
    recorder.write_scenario(
        server.requests,
        out,
        manifest,
        recorder.without_provider_ids(recorder.scrubber(work)),
        hooks=[
            {
                "event": "Stop",
                "started_unix_nano": "2",
                "body": json.dumps({"cwd": str(work), "id": _REQUEST_IDS[1]}).encode(),
            }
        ],
        reducer=reducer_of(CODEX, manifest),
    )
    text = (out / "001-logs.json").read_text()
    first, second = (f"req_{n:032d}" for n in (1, 2))
    assert text.count(first) == 2 and text.count(second) == 1
    assert "0000000000000000-XXX" in text and "TLV" not in text
    assert "cat /home/user/project/three.txt" in text
    manifest_text = (out / "manifest.json").read_text()
    manifest = json.loads(manifest_text)
    assert "a-token-of-the-recording" not in text + manifest_text
    assert (
        manifest["requests"][0]["attributes_header"]
        == "flightdeck.capture_prompts=true"
    )
    assert manifest["hooks"] == [
        {"file": "hooks/01-Stop.json", "event": "Stop", "started_unix_nano": "2"}
    ]
    hook = json.loads((out / "hooks" / "01-Stop.json").read_text())
    assert hook == {"cwd": "/home/user/project", "id": second}


def test_a_request_without_a_length_is_kept_whole() -> None:
    """Node's exporter sends its requests in chunks."""
    parts = [b'{"resourceLogs"', b": []", b"}"]
    server = recorder.Recorder()
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
        connection.request(
            "POST",
            "/v1/logs",
            iter(parts),
            {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            encode_chunked=True,
        )
        assert connection.getresponse().status == 200
        connection.close()
    finally:
        server.shutdown()
    assert [r["body"] for r in server.requests] == [b"".join(parts)]


def test_a_codex_request_that_was_not_scrubbed_is_refused(tmp_path: Path) -> None:
    """Without the id scrubbing the checks refuse the scenario, so a driver
    that forgets it writes nothing; so does an incomplete manifest."""
    request = {
        "path": "/v1/logs",
        "content_type": "application/json",
        "content_encoding": None,
        "body": _codex_request(tmp_path / "work"),
    }
    scrub = recorder.scrubber(tmp_path / "work")
    out = tmp_path / "codex-0.180.0" / "probe"
    for clean, manifest, said in (
        (scrub, {"scenario": "probe"}, "request id"),
        (recorder.without_provider_ids(scrub), {"agent": "codex"}, "no version"),
    ):
        with pytest.raises(SystemExit) as refused:
            recorder.write_scenario(
                [request], out, manifest, clean, reducer=reducer_of(CODEX, manifest)
            )
        assert said in str(refused.value)
        assert not out.exists()


# In a process of its own, as the driver runs: it imports tests/agents as
# `agents`, which is the OpenAI Agents SDK's name in this one.
RECORD_WITHOUT_CODEX = """
import sys
from pathlib import Path
import record_codex
scenario = next(s for s in record_codex.SCENARIOS if s.stub)
gone = Path(sys.argv[1])
record_codex.record(scenario, gone / "codex", "0.0.0", gone / "out")
"""


@pytest.mark.skipif(sys.platform == "win32", reason="the sandbox does not run there")
def test_a_codex_scenario_whose_sandbox_is_refused_ends(tmp_path: Path) -> None:
    """The stub model and the receiver are stopped, and the refusal is
    what the caller sees. A hang ends in TimeoutExpired."""
    ran = subprocess.run(
        [sys.executable, "-c", RECORD_WITHOUT_CODEX, str(tmp_path / "gone")],
        cwd=Path(recorder.__file__).parent,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    assert ran.returncode == 1
    assert "SandboxRefused: no such program" in ran.stderr
