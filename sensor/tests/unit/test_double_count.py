"""Whether an OpenTelemetry exporter's endpoint is this sensor's server
(``interceptor/_double_count.py``), read by the framework wraps that warn
about a run reported twice."""

from __future__ import annotations

import pytest

from flightdeck_sensor.interceptor import _double_count

SERVER = "http://localhost:4000/ingest"


@pytest.mark.parametrize(
    ("endpoint", "another"),
    [
        ("http://localhost:4000/ingest/v1/traces", False),
        ("http://LOCALHOST:4000", False),
        ("http://127.0.0.1:4000", False),
        ("http://[::1]:4000", False),
        ("localhost:4000", False),
        ("http://localhost:4318", True),
        ("https://otel.example.com", True),
        ("http://192.0.2.7:4000", True),
        # Nothing to compare: not clearly another server.
        (None, False),
        ("", False),
        ("http://localhost:port", False),
    ],
)
def test_is_another_server(endpoint: str | None, another: bool) -> None:
    assert _double_count.is_another_server(endpoint, SERVER) is another


def test_a_server_that_cannot_be_read_is_not_another() -> None:
    assert not _double_count.is_another_server("https://otel.example.com", "")


def test_a_default_port_is_the_schemes() -> None:
    assert not _double_count.is_another_server(
        "https://fd.example.com:443", "https://fd.example.com"
    )
    assert _double_count.is_another_server("http://fd.example.com", "https://fd.example.com")


_UNREADABLE = "an endpoint the sensor cannot read"


@pytest.mark.parametrize(
    ("endpoint", "shown"),
    [
        ("http://localhost:4000/ingest/v1/traces", "http://localhost:4000/ingest/v1/traces"),
        ("https://otel:p%40ss@Otel.example/v1?key=k#f", "https://Otel.example/v1"),
        ("https://otel:p@ss@otel.example:4318/v1", "https://otel.example:4318/v1"),
        ("http://otel:pass@[::1]:4318", "http://[::1]:4318"),
        ("otel:pass@localhost:4317", "localhost:4317"),
        (None, _UNREADABLE),
        ("", _UNREADABLE),
        ("http://otel:pass", _UNREADABLE),
        ("http://otel:pa/ss@otel.example", _UNREADABLE),
        ("http://otel:pass@[::1", _UNREADABLE),
    ],
)
def test_a_log_line_shows_an_endpoint_without_its_credentials(
    endpoint: str | None, shown: str
) -> None:
    assert _double_count.shown_endpoint(endpoint) == shown


def test_the_traces_endpoint_wins_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _double_count.OTLP_ENDPOINT_ENV:
        monkeypatch.delenv(name, raising=False)
    assert _double_count.endpoint_from_env() is None
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://all")
    assert _double_count.endpoint_from_env() == "http://all"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://traces")
    assert _double_count.endpoint_from_env() == "http://traces"
