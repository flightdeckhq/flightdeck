"""The credentials in the command line of an MCP server.

``contracts/mcp_command_vectors.json`` holds the rule's cases. The Claude Code
plugin (``plugin/tests/mcp_command.test.mjs``) and the Go package
(``api/mcpidentity``) pass the same ones.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from flightdeck_sensor.interceptor.mcp_command import without_credentials
from flightdeck_sensor.interceptor.mcp_identity import match_form, replaced_form, shown_form

_DOC = json.loads(
    (Path(__file__).resolve().parents[3] / "contracts" / "mcp_command_vectors.json").read_text(
        encoding="utf-8"
    )
)


def _given(vec: dict[str, Any]) -> str | tuple[str, ...]:
    return vec["text"] if "text" in vec else tuple(vec["args"])


def _id(vec: dict[str, Any]) -> str:
    return str(vec["id"])


@pytest.mark.parametrize("vec", _DOC["vectors"], ids=_id)
@pytest.mark.parametrize("references", [True, False], ids=["references kept", "replaced"])
def test_the_credentials_of_a_command_are_replaced(vec: dict[str, Any], references: bool) -> None:
    wanted = vec["shown"] if references else vec.get("replaced", vec["shown"])
    line = without_credentials(_given(vec), references=references)
    assert line == wanted
    if line is not None:
        assert _DOC["secret"] not in line
        assert without_credentials(line, references=references) is None, "read once more"


@pytest.mark.parametrize("vec", _DOC["not_found"], ids=_id)
def test_a_credential_the_rule_does_not_find_stays(vec: dict[str, Any]) -> None:
    assert without_credentials(_given(vec), references=True) is None


@pytest.mark.parametrize(
    "vec", [vec for vec in _DOC["vectors"] if ":-" not in str(_given(vec))], ids=_id
)
def test_the_forms_of_a_servers_address_follow_the_rule(vec: dict[str, Any]) -> None:
    """The shown form is the address of an event, and an entry that is typed as
    an event shows the address is for the same server."""
    given = _given(vec)
    line = given if isinstance(given, str) else " ".join(given)
    shown = shown_form(given, "command", "srv")
    assert shown == match_form(vec["shown"] or line, "command", None)
    assert shown_form(shown, "entry", "srv") == shown
    replaced = replaced_form(given, None)
    wanted = vec.get("replaced", vec["shown"])
    assert replaced == (None if wanted is None else match_form(wanted, "command", None))
    if "<redacted>" in (vec["shown"] or ""):
        assert match_form(shown, "entry", None) == replaced


@pytest.mark.parametrize("vec", _DOC["same"], ids=_id)
def test_commands_that_differ_in_a_credential_have_one_address(vec: dict[str, Any]) -> None:
    one, other = (shown_form(text, "command", "srv") for text in vec["commands"])
    assert one == other


@pytest.mark.parametrize("vec", _DOC["apart"], ids=_id)
def test_commands_that_differ_elsewhere_have_an_address_each(vec: dict[str, Any]) -> None:
    one, other = (shown_form(text, "command", "srv") for text in vec["commands"])
    assert one != other


def test_a_shown_form_has_no_default_of_a_reference_before_the_rule_is_applied() -> None:
    command = "srv --token ${TOKEN:-sk-SECRET} --key ${KEY:-}"
    assert shown_form(command, "command", "srv") == "stdio://srv --token ${TOKEN} --key ${KEY}"
    assert replaced_form(command, {}) == "stdio://srv --token <redacted> --key"


def test_a_value_of_a_variable_is_replaced_in_the_replaced_form_only() -> None:
    command = ("srv", "--header", "Authorization:${AUTH}", "--dir", "${DIR:-/srv}")
    env = {"AUTH": "Bearer sk-SECRET", "DIR": "/data"}
    assert shown_form(command, "command", "srv", env) == (
        "stdio://srv --header Authorization:${AUTH} --dir ${DIR}"
    )
    assert replaced_form(command, env) == (
        "stdio://srv --header Authorization:<redacted> --dir /data"
    )


@pytest.mark.parametrize(
    "text",
    ["a", "a:", "${A}", '"a ', 'a="', "--token ", "bearer ", "x://", "x://a:b", "- ", "'a "],
)
def test_a_long_command_is_read_in_one_go(text: str) -> None:
    """The time grows with the length, not with its square: twelve times this
    much text, read in the caller's call, would take minutes."""
    line = text * (100_000 // len(text))
    started = time.perf_counter()
    without_credentials(line, references=True)
    assert time.perf_counter() - started < 20
