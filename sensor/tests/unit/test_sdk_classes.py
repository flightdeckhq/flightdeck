"""The check that a test leaves what the sensor patches on the SDKs as it found
it (``_sdk_classes_as_found`` in ``tests/conftest.py``, over
``tests/sdk_classes.py``).

The check runs in an inner pytest session in a subprocess, with the fixtures
imported from the suite's conftest, so the outcomes are pytest's own, and with
stand-ins for two SDKs, so it holds where none is installed. The list of what
it looks at is held to what ``patch()`` changes on the SDKs installed here.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

pytest_plugins = ["pytester"]

# The sensor checkout's root, where ``tests`` is importable from.
_SENSOR_ROOT = str(Path(__file__).resolve().parents[2])
# Importing every SDK takes a few seconds on an idle machine.
_CHILD_TIMEOUT_SECS = 120

_CONFTEST = """
import sys
import types


class ClaudeSDKClient:
    warned = False

    def connect(self):
        return "the SDK's"


def completion():
    return "the SDK's"


client = types.ModuleType("claude_agent_sdk.client")
client.ClaudeSDKClient = ClaudeSDKClient
sys.modules["claude_agent_sdk.client"] = client
litellm = types.ModuleType("litellm")
litellm.completion = completion
sys.modules["litellm"] = litellm

from tests.conftest import (  # noqa: E402, F401  (the check is autouse)
    _sdk_classes_as_found,
    monkeypatch,
)
"""

_TESTS = """
import sys
import types

import litellm

ClaudeSDKClient = sys.modules["claude_agent_sdk.client"].ClaudeSDKClient


def fake(*_args):
    return "a fake's"


def test_one_that_leaves_a_fake_on_a_class():
    ClaudeSDKClient.connect = fake
    ClaudeSDKClient.also = fake


def test_the_next_one_finds_the_sdks_method():
    assert ClaudeSDKClient().connect() == "the SDK's"
    assert not hasattr(ClaudeSDKClient, "also")


def test_one_that_leaves_a_fake_in_a_module():
    litellm.completion = fake


def test_the_next_one_finds_the_sdks_function():
    assert litellm.completion() == "the SDK's"


def test_one_that_takes_a_method_off():
    del ClaudeSDKClient.connect


def test_one_whose_fakes_come_off_again(monkeypatch):
    monkeypatch.setattr(ClaudeSDKClient, "connect", fake)
    monkeypatch.setattr(litellm, "completion", fake)


def test_what_the_sdk_keeps_on_its_class_is_its_own():
    ClaudeSDKClient.warned = True


def test_one_that_leaves_an_sdk_it_loaded_patched():
    run = types.ModuleType("agents.run")
    run.AgentRunner = type("AgentRunner", (), {"__module__": "agents.run"})
    run.AgentRunner._flightdeck_patched = True
    sys.modules["agents.run"] = run
"""


def test_a_test_that_leaves_an_sdk_changed_fails(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", _SENSOR_ROOT)
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(test_sdks=_TESTS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:respx")
    result.assert_outcomes(passed=8, errors=4)
    left = "the test left what the sensor patches changed: "
    result.stdout.fnmatch_lines(
        [
            "*ERROR at teardown of test_one_that_leaves_a_fake_on_a_class *",
            f"{left}*.ClaudeSDKClient: also, connect",
            "*ERROR at teardown of test_one_that_leaves_a_fake_in_a_module *",
            f"{left}litellm: completion",
            "*ERROR at teardown of test_one_that_takes_a_method_off *",
            f"{left}*.ClaudeSDKClient: connect",
            "*ERROR at teardown of test_one_that_leaves_an_sdk_it_loaded_patched *",
            f"{left}agents.run.AgentRunner: _flightdeck_patched",
        ]
    )


_EVERYTHING_PATCHED = """
import contextlib
import gc
import importlib
import types
from unittest.mock import MagicMock

import tests.conftest  # noqa: F401  (as the suite loads the SDKs)
from tests import sdk_classes

import flightdeck_sensor

for name in ("google.genai", *sdk_classes.CLASSES, *sdk_classes.FUNCTIONS):
    with contextlib.suppress(ImportError):
        importlib.import_module(name)


def marked():
    # Every class and module that holds something of the sensor's.
    for each in gc.get_objects():
        if isinstance(each, (type, types.ModuleType)):
            name = each.__module__ if isinstance(each, type) else each.__name__
            if str(name).split(".")[0] in ("flightdeck_sensor", "tests"):
                continue
            if any(
                str(key).startswith("_flightdeck")
                or isinstance(value, types.FunctionType)
                and "_flightdeck_replaced" in vars(value)
                for key, value in dict(vars(each)).items()
            ):
                yield each


flightdeck_sensor._session = MagicMock()
before = sdk_classes.found()
flightdeck_sensor.patch(quiet=True)
patched = list(marked())
seen = {id(owner) for owner, _name in sdk_classes.changed_since(before)}
print("patched", len(patched))
for each in patched:
    if id(each) not in seen:
        print("not looked at:", each)
flightdeck_sensor.unpatch()
print("left by unpatch():", sdk_classes.names_of(sdk_classes.changed_since(before)))
"""


def test_what_patch_changes_is_what_is_looked_at_and_unpatch_leaves_none_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTHONPATH", _SENSOR_ROOT)
    done = subprocess.run(
        [sys.executable, "-c", _EVERYTHING_PATCHED],
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECS,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    patched, *rest = done.stdout.splitlines()
    assert int(patched.split()[1]) > 0
    assert rest == ["left by unpatch(): []"]
