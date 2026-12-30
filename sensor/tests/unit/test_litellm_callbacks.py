"""The check that a test leaves litellm's callbacks as it found them
(``_litellm_callbacks_as_found`` in ``tests/conftest.py``, over
``tests/litellm_callbacks.py``).

litellm refuses a callback once a list holds 100, so callbacks that tests
leave behind cost a later test its own, in whichever process enough of them
come together. Checked in an inner pytest session in a subprocess, with the
fixtures imported from the suite's conftest, so the outcomes are pytest's
own, and with a module of litellm's lists in litellm's place, so it holds for
any release and where none is installed.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

pytest_plugins = ["pytester"]

# The sensor checkout's root, where ``tests`` is importable from.
_SENSOR_ROOT = str(Path(__file__).resolve().parents[2])

_CONFTEST = """
import sys
import types

litellm = types.ModuleType("litellm")
litellm.callbacks = []
litellm.success_callback = ["there-before"]
litellm._known_custom_logger_compatible_callbacks = ["langfuse"]
sys.modules["litellm"] = litellm

from tests.conftest import (  # noqa: E402, F401  (the check is autouse)
    _litellm_callbacks_as_found,
    litellm_callbacks_restored,
)
"""

_TESTS = """
import litellm
import pytest


def a_callback():
    pass


def test_one_that_leaves_a_callback():
    litellm.success_callback += [a_callback, lambda: None, a_callback]


def test_the_next_one_finds_the_lists_as_they_were():
    assert litellm.success_callback == ["there-before"]


def test_one_that_leaves_a_callback_in_a_list_of_its_own():
    litellm.callbacks = [a_callback]


def test_the_next_one_finds_that_list_empty():
    assert litellm.callbacks == []


@pytest.mark.usefixtures("litellm_callbacks_restored")
def test_one_whose_callbacks_are_taken_out_again():
    litellm.callbacks.append(a_callback)


def test_one_that_takes_a_callback_out():
    litellm.success_callback.clear()


def test_litellms_own_cache_is_no_callback_of_the_tests():
    litellm.success_callback.append("cache")
"""


def test_a_test_that_leaves_a_callback_with_litellm_fails(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", _SENSOR_ROOT)
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(test_callbacks=_TESTS)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:respx")
    result.assert_outcomes(passed=7, errors=2)
    result.stdout.fnmatch_lines(
        [
            "*ERROR at teardown of test_one_that_leaves_a_callback *",
            "the test left callbacks registered with litellm: "
            "litellm.success_callback: 2 x a_callback, *<lambda>",
            "*ERROR at teardown of test_one_that_leaves_a_callback_in_a_list_of_its_own *",
            "the test left callbacks registered with litellm: litellm.callbacks: a_callback",
        ]
    )
