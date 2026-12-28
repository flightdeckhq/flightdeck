"""Whether a framework's OpenTelemetry exporter reports to this sensor's
server too, shared by the framework wraps that warn about it (OpenAI
Agents SDK, Google ADK): a run reported both ways lands once from the
sensor and once as an OTLP session.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

# The issue that tracks a run reported both ways.
DOUBLE_COUNT_ISSUE = "https://github.com/flightdeckhq/flightdeck/issues/279"
# The OpenTelemetry exporter's endpoint settings, the per-signal one first.
OTLP_ENDPOINT_ENV = ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT")
# The port a URL without one names, by scheme.
_DEFAULT_PORTS = {"http": 80, "https": 443}
_LOCALHOST = "localhost"


def endpoint_from_env() -> str | None:
    """The endpoint the environment gives an OTLP trace exporter."""
    return next((os.environ[k] for k in OTLP_ENDPOINT_ENV if os.environ.get(k)), None)


def shown_endpoint(url: str | None) -> str:
    """``url`` as a log line may hold it: without the user name, the
    password, the query and the fragment, any of which can hold a
    credential."""
    url = url or ""
    try:
        parts = urlsplit(url if "://" in url else f"//{url}")
        named = bool(parts.hostname) and (parts.port is None or parts.port >= 0)
    except ValueError:  # the port is no number, or the host's brackets are open
        named = False
    if not named:
        return "an endpoint the sensor cannot read"
    scheme = f"{parts.scheme}://" if parts.scheme else ""
    return f"{scheme}{parts.netloc.rpartition('@')[2]}{parts.path}"


def _endpoint_host(url: str) -> tuple[str, int | None] | None:
    """The host and port ``url`` names, a loopback address as
    ``localhost``; ``None`` when it names none."""
    try:
        parts = urlsplit(url if "://" in url else f"http://{url}")
        host = (parts.hostname or "").lower()
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        return None
    try:
        if ipaddress.ip_address(host).is_loopback:
            host = _LOCALHOST
    except ValueError:
        pass  # a name, not an address
    return (host, port) if host else None


def is_another_server(endpoint: str | None, server: str) -> bool:
    """Whether ``endpoint`` is clearly not the sensor's server. ``False``
    when it is, and when either cannot be read."""
    exporter = _endpoint_host(endpoint) if endpoint is not None else None
    sensor = _endpoint_host(server)
    return exporter is not None and sensor is not None and exporter != sensor
