"""Shared test fixtures for flightdeck-sensor unit tests."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

# The developer's Flightdeck settings win over the server and token a test
# passes to init(), so a run would report to the Flightdeck they name.
# Removed before the sensor or a test module is imported, and so from every
# child a test starts; a test that needs one sets it itself.
for _name in [name for name in os.environ if name.startswith("FLIGHTDECK_")]:
    del os.environ[_name]

# litellm fetches its model-cost map from GitHub when it is imported
# unless told to use the bundled copy; the unit suite must not touch
# the network (nor stall on DNS). Set before any test module imports it.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
# The same for the list of Anthropic beta headers it fetches at the first
# call to an Anthropic model (litellm 1.113).
os.environ.setdefault("LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS", "True")
# CrewAI reports every crew to its own collector unless told not to, from
# threads of its own and after the crew has returned: a switch set for one
# test is gone by then, and the lookup fails whichever test runs next. Off
# for the whole run, whatever the shell says, before CrewAI is imported.
os.environ["CREWAI_DISABLE_TELEMETRY"] = "true"

from tests import tiktoken_cache  # noqa: E402

# Where tiktoken reads its encodings, fixed before any test runs, so every
# test sees the same encodings whatever ran before it in its process (see
# tests/tiktoken_cache.py). Child processes inherit the setting.
tiktoken_cache.RUN = tiktoken_cache.fix_for_the_run(os.environ)


def _sdk_uses_httpx2() -> bool:
    """Whether an installed provider SDK is built on ``httpx2`` (anthropic
    2.x, openai 3.x) rather than ``httpx``."""
    from importlib import metadata

    for dist in ("anthropic", "openai"):
        try:
            requires = metadata.requires(dist) or []
        except metadata.PackageNotFoundError:
            continue
        if any(req.split(";")[0].strip().startswith("httpx2") for req in requires):
            return True
    return False


# The tests mock provider traffic with respx and ``httpx.MockTransport``.
# SDKs built on ``httpx2`` reject an ``httpx`` client and are invisible
# to respx, so make ``import httpx`` resolve to ``httpx2`` before anything
# imports it; on SDKs still built on ``httpx`` nothing changes.
if _sdk_uses_httpx2():
    import httpx2

    httpx2.alias_httpx()

import flightdeck_sensor  # noqa: E402
from flightdeck_sensor.core import faults  # noqa: E402
from flightdeck_sensor.core.session import Session  # noqa: E402
from flightdeck_sensor.core.types import SensorConfig  # noqa: E402
from flightdeck_sensor.interceptor import tool_credentials  # noqa: E402
from flightdeck_sensor.providers.anthropic import AnthropicProvider  # noqa: E402
from flightdeck_sensor.transport.client import ControlPlaneClient  # noqa: E402
from tests import litellm_callbacks, network_guard, sdk_classes  # noqa: E402
from tests.litellm_logging_worker import retire_litellm_logging_worker  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

# The session's own start, kept before any test module stubs it.
_REAL_SESSION_START = Session.start


@pytest.fixture(autouse=True)
def _litellm_logging_worker_retired() -> Iterator[None]:
    """After each test, retire litellm's global logging worker if the test
    left it bound to a closed event loop (a sync litellm call with
    ``fallbacks`` does, and so does an async one run with ``asyncio.run``),
    so the coroutines it held are dropped inside that
    test rather than in the next test to use litellm, which may be in a
    module that turns ``RuntimeWarning`` into an error (see
    ``tests/litellm_logging_worker.py``). Before litellm's worker module is
    imported this is one dictionary lookup."""
    yield
    retire_litellm_logging_worker()


@pytest.fixture(autouse=True)
def _no_line_of_a_fault_remembered() -> None:
    """The sensor logs a line about a fault as a WARNING the first time and at
    DEBUG level when it comes again (``core/faults.py``), until a session
    starts: each test starts with none said, whatever ran before it."""
    faults.forget_lines()


@pytest.fixture(autouse=True)
def _no_credential_remembered() -> None:
    """The sensor takes the credentials that earlier calls of the process gave
    hosted tools out of every event it sends: each test starts with none given."""
    tool_credentials._latest = tool_credentials._Generation({})


@pytest.fixture(autouse=True)
def _litellm_callbacks_as_found() -> Iterator[None]:
    """A test that leaves more callbacks registered with litellm than it found
    fails, by the name of what it left, which is then taken out: a later test
    in the process would run it, or be refused its own (see
    ``tests/litellm_callbacks.py``). A test that builds a litellm ``Router``
    uses ``litellm_callbacks_restored``, one that registers a callback the
    ``litellm_callback`` block of ``tests/unit/_stream_parity_fakes.py``."""
    before = litellm_callbacks.registered()
    yield
    left = litellm_callbacks.left_since(before)
    if left:
        litellm_callbacks.restore(before)
        pytest.fail(
            f"the test left callbacks registered with litellm: {'; '.join(left)}",
            pytrace=False,
        )


@pytest.fixture
def litellm_callbacks_restored() -> Iterator[None]:
    """The callbacks registered with litellm after the test are those before
    it."""
    with litellm_callbacks.restored():
        yield


@pytest.fixture(autouse=True)
def _sdk_classes_as_found() -> Iterator[None]:
    """A test that leaves an SDK class or function the sensor patches other
    than it found it, with a fake on it or still patched, fails, by the name
    of what it left, which is then put back: the tests after it in the process
    would run against it (see ``tests/sdk_classes.py``)."""
    before = sdk_classes.found()
    yield
    left = sdk_classes.changed_since(before)
    if left:
        sdk_classes.restore(before)
        named = "; ".join(sdk_classes.names_of(left))
        pytest.fail(f"the test left what the sensor patches changed: {named}", pytrace=False)


@pytest.fixture
def monkeypatch(_sdk_classes_as_found: None) -> Iterator[pytest.MonkeyPatch]:
    """pytest's own, set up after the check above and so undone before it
    looks, whichever fixture asks for it first."""
    with pytest.MonkeyPatch.context() as patcher:
        yield patcher


# The running test's refused lookups while a test runs: the audit hook
# below, installed once for the whole process, reports into it.
_RUNNING_TEST_LOOKUPS: list[str] | None = None


def _record_for_the_running_test(kind: str, host: object) -> None:
    if kind == network_guard.LOOKUP and _RUNNING_TEST_LOOKUPS is not None:
        _RUNNING_TEST_LOOKUPS.append(repr(host))


sys.addaudithook(
    network_guard.audit_hook(
        _record_for_the_running_test, enabled=lambda: _RUNNING_TEST_LOOKUPS is not None
    )
)

# For the whole life of the process, not only while a test runs: a session a
# test leaves open is ended when the process exits.
sys.addaudithook(network_guard.flightdeck_port_hook())


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The network guard (``tests/network_guard.py``) for each test:
    connections and datagrams only to loopback addresses, and name lookups
    only where they cannot leave the machine. A provider mock that stops
    matching (an SDK moving to a new HTTP library, a changed route) must
    fail the test, not send a request to the real API, and a lookup (a
    library fetching a tokenizer or a price list) must not leave the
    machine either. A refused lookup fails the test at its teardown, naming
    the host, even when the code that made it caught the error and carried
    on; a connection to an address off the machine is refused, as an
    unreachable server refuses it."""
    global _RUNNING_TEST_LOOKUPS
    refused: list[str] = []

    def _record(kind: str, host: object) -> None:
        if kind == network_guard.LOOKUP:
            refused.append(repr(host))

    for owner, name, replacement in network_guard.replacements(_record):
        monkeypatch.setattr(owner, name, replacement)
    _RUNNING_TEST_LOOKUPS = refused
    try:
        yield
    finally:
        _RUNNING_TEST_LOOKUPS = None
    if refused:
        pytest.fail(
            f"the test resolved names that leave the machine: {', '.join(sorted(set(refused)))}",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _tiktoken_downloads_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """tiktoken downloads an encoding's data on first use
    (``tiktoken.load.read_file``, with ``requests``) and caches it; a
    machine without the cache, a CI runner, would resolve the download
    host on every run. The download is refused here as a refused
    connection fails it, with ``requests``'s ``ConnectionError``, before a
    name is resolved: tiktoken fails and the sensor falls back to its
    character estimate, as it does on a machine without the data. Data
    already cached is read as before."""
    if importlib.util.find_spec("tiktoken") is None:
        return
    import tiktoken.load

    real_read_file = tiktoken.load.read_file

    def _read_file(blobpath: str) -> bytes:
        if blobpath.startswith(("http://", "https://")):
            import requests  # as tiktoken does: without it, the same ImportError

            raise requests.exceptions.ConnectionError(f"unit tests do not download {blobpath}")
        return real_read_file(blobpath)

    monkeypatch.setattr(tiktoken.load, "read_file", _read_file)


@pytest.fixture
def tiktoken_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """tiktoken without its encodings for the test, as on a machine with
    none of them cached: loading one fails as a refused download does, so
    the sensor takes its character estimate. Encodings another test loaded
    into this process are not used either."""
    if importlib.util.find_spec("tiktoken") is None:
        return
    import requests
    import tiktoken

    def _refused(name: str, *_args: object, **_kwargs: object) -> Any:
        raise requests.exceptions.ConnectionError(f"no tiktoken encoding for {name} in this test")

    monkeypatch.setattr(tiktoken, "get_encoding", _refused)
    monkeypatch.setattr(tiktoken, "encoding_for_model", _refused)


@pytest.fixture(autouse=True)
def _no_ambient_provider_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests never reach a provider. Strip the API keys a developer's
    shell may carry and pin the Anthropic estimator's client to a stub
    whose ``count_tokens`` raises, so whatever the environment carries the
    estimate falls back to the heuristic and no request leaves the
    process."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("VOYAGE_API_KEY", raising=False)
    # google-genai reads its key and its Vertex AI switch from these.
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"):
        monkeypatch.delenv(name, raising=False)

    def _refuse(**_kwargs: Any) -> None:
        # A fresh exception on every call: a single shared instance would
        # keep the traceback, and with it the whole call stack, of the
        # latest call alive, pinning objects a test expects to be
        # collected (a response proxy abandoned inside an SDK context
        # manager, for one).
        raise RuntimeError("unit tests never count tokens remotely")

    refusing = MagicMock()
    refusing.messages.count_tokens.side_effect = _refuse
    monkeypatch.setattr(AnthropicProvider, "_client", refusing)


@dataclass(frozen=True)
class SentRequest:
    """One request urllib would have sent."""

    method: str
    url: urllib.parse.SplitResult
    headers: dict[str, str]


class ControlPlaneRequests:
    """The requests the sensor would have sent to its control plane, in
    the order it made them."""

    def __init__(self) -> None:
        self.sent: list[SentRequest] = []

    def to(self, method: str, path_end: str) -> list[SentRequest]:
        """The requests made with ``method`` whose path ends with ``path_end``."""
        return [r for r in self.sent if r.method == method and r.url.path.endswith(path_end)]

    def preflight_policy(self) -> SentRequest:
        """The policy fetch ``init()`` makes before the session starts:
        made at least once, and every attempt (a retry included) to the
        same URL with the same headers."""
        attempts = self.to("GET", "/v1/policy")
        assert attempts, f"no policy fetch among {[r.url.geturl() for r in self.sent]}"
        assert all(a == attempts[0] for a in attempts), attempts
        return attempts[0]


@pytest.fixture
def control_plane_requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[ControlPlaneRequests]:
    """The sensor's control-plane traffic, stubbed at urllib's HTTP and
    HTTPS handlers, the layer below the request urllib builds: every
    request is recorded (method, URL, headers) and refused as an
    unreachable control plane refuses it, so the sensor fails open as it
    does then, and nothing is resolved or sent. The session's real start
    runs, its preflight requests included (a test module that stubs
    ``Session.start`` gets it back here), and the session is ended while
    the stub is in place, so its ``session_end`` is recorded too."""
    recorder = ControlPlaneRequests()

    def _refused(_handler: object, request: urllib.request.Request) -> Any:
        recorder.sent.append(
            SentRequest(
                request.get_method(),
                urllib.parse.urlsplit(request.full_url),
                dict(request.header_items()),
            )
        )
        raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "stubbed"))

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", _refused)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", _refused)
    monkeypatch.setattr(Session, "start", _REAL_SESSION_START)
    yield recorder
    flightdeck_sensor.teardown()


class _MockHandler(BaseHTTPRequestHandler):
    """Records POSTs and returns configurable responses."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        srv: Any = self.server
        srv.recorded_requests.append(
            {"path": self.path, "body": json.loads(body) if body else None}
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(srv.response_body).encode())

    def do_GET(self) -> None:
        srv: Any = self.server
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(srv.response_body).encode())

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture()
def mock_control_plane() -> Generator[dict[str, Any], None, None]:
    """Start a local HTTP server that records POSTs."""
    server: Any = HTTPServer(("127.0.0.1", 0), _MockHandler)
    server.recorded_requests = []
    server.response_body = {"status": "ok", "directive": None}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    addr = server.server_address
    yield {
        "server": server,
        "url": f"http://{addr[0]}:{addr[1]}",
        "requests": server.recorded_requests,
        "set_response": lambda r: setattr(server, "response_body", r),
    }
    server.shutdown()


@pytest.fixture()
def sensor_config() -> SensorConfig:
    """Return a SensorConfig with test defaults."""
    return SensorConfig(
        server="http://localhost:9999",
        token="test-token",
        agent_flavor="test-agent",
        agent_type="production",
        quiet=True,
    )


@pytest.fixture()
def mock_client(mock_control_plane: dict[str, Any]) -> ControlPlaneClient:
    """Return a ControlPlaneClient pointed at the mock server."""
    return ControlPlaneClient(
        server=mock_control_plane["url"],
        token="test-token",
        unavailable_policy="continue",
    )


class MockUsage:
    """Simple usage object with concrete int values."""

    def __init__(self, **kwargs: int) -> None:
        for k, v in kwargs.items():
            setattr(self, k, v)


class MockResponse:
    """Simple response object with usage and model. Iterable for streaming mocks."""

    def __init__(self, usage: MockUsage, model: str, chunks: list[str] | None = None) -> None:
        self.usage = usage
        self.model = model
        self._chunks = chunks or []

    def __iter__(self) -> Any:
        return iter(self._chunks)


@pytest.fixture()
def mock_anthropic_response() -> MockResponse:
    """Mock Anthropic Message response with usage."""
    return MockResponse(
        usage=MockUsage(
            input_tokens=100,
            output_tokens=50,
            cache_read_input_tokens=10,
            cache_creation_input_tokens=5,
        ),
        model="claude-sonnet-4-20250514",
    )


@pytest.fixture()
def mock_openai_response() -> MockResponse:
    """Mock OpenAI ChatCompletion response with usage."""
    return MockResponse(
        usage=MockUsage(prompt_tokens=120, completion_tokens=60),
        model="gpt-4o",
    )
