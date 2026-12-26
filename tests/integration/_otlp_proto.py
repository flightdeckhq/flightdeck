"""Fails a test module that cannot check anything without opentelemetry-proto.

``pytest.importorskip`` would skip it whole and leave a green run that
checked nothing. CI's integration job has the package, through the sensor's
``dev`` extra on Python 3.12; the extra does not bring it on 3.14.
"""

from __future__ import annotations

import importlib

import pytest

MISSING = (
    "opentelemetry-proto is not installed, and without it nothing in this module "
    "is checked. The sensor's dev extra brings it on Python 3.11 to 3.13. In any "
    "other environment install it: uv pip install opentelemetry-proto"
)


def require() -> None:
    """Call it before the imports that need the package."""
    try:
        importlib.import_module("opentelemetry.proto")
        return
    except ImportError:
        pass
    pytest.fail(MISSING, pytrace=False)
