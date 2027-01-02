"""The credentials in the command line of an MCP server.

``contracts/mcp_command_vectors.json`` holds the rule's cases. The Claude Code
plugin (``plugin/tests/mcp_command.test.mjs``) and the Go package
(``api/mcpidentity``) pass the same ones.
"""

from __future__ import annotations

import base64
import json
import random
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from flightdeck_sensor.interceptor import mcp_command
from flightdeck_sensor.interceptor.mcp_command import read_command
from flightdeck_sensor.interceptor.mcp_identity import match_form, replaced_form, shown_form

_DOC = json.loads(
    (Path(__file__).resolve().parents[3] / "contracts" / "mcp_command_vectors.json").read_text(
        encoding="utf-8"
    )
)


def _whole(vec: dict[str, Any], text: Any) -> Any:
    for character, (repeated, times) in vec.get("times", {}).items():
        text = text and text.replace(character, repeated * times)
    return text


# What a case repeats is written out.
for _vec in _DOC["vectors"] + _DOC["unread"]:
    for _key in {"text", "shown", "replaced"} & _vec.keys():
        _vec[_key] = _whole(_vec, _vec[_key])
    if "args" in _vec:
        _vec["args"] = [_whole(_vec, argument) for argument in _vec["args"]]


def _given(vec: dict[str, Any]) -> str | tuple[str, ...]:
    return vec["text"] if "text" in vec else tuple(vec["args"])


def _id(vec: dict[str, Any]) -> str:
    return str(vec["id"])


@pytest.mark.parametrize("vec", _DOC["vectors"], ids=_id)
@pytest.mark.parametrize("references", [True, False], ids=["references kept", "replaced"])
def test_the_credentials_of_a_command_are_replaced(vec: dict[str, Any], references: bool) -> None:
    wanted = vec["shown"] if references else vec.get("replaced", vec["shown"])
    line, read = read_command(_given(vec), references=references)
    assert line == wanted
    assert read
    if line is not None:
        assert _DOC["secret"] not in line
        assert read_command(line, references=references) == (None, True), "read once more"


@pytest.mark.parametrize("vec", _DOC["not_found"], ids=_id)
def test_a_credential_the_rule_does_not_find_stays(vec: dict[str, Any]) -> None:
    assert read_command(_given(vec), references=True) == (None, True)


@pytest.mark.parametrize("vec", _DOC["unread"] + _DOC["unread_arguments"], ids=_id)
def test_a_command_that_cannot_be_read_is_shown_without_its_arguments(vec: dict[str, Any]) -> None:
    given = _given(vec)
    assert read_command(given, references=True) == (vec["shown"], False)
    assert read_command(given, references=False) == (vec["shown"], False)
    shown = shown_form(given, "command", "srv")
    assert shown == "stdio://" + vec["shown"]
    assert shown_form(shown, "entry", "srv") == shown
    assert replaced_form(given, None) is None, "no entry is compared with it"
    line = given if isinstance(given, str) else " ".join(given)
    assert match_form(given, "command", None) == "stdio://" + " ".join(line.split())


def test_a_command_is_shown_without_its_arguments_when_the_rule_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fails(*_: object) -> None:
        raise RecursionError

    monkeypatch.setattr(mcp_command, "_words", fails)
    command = ("npx", "srv", "--token", "sk-SECRET", "of a failure")
    assert read_command(command, references=True) == ("npx <redacted>", False)
    assert shown_form(command, "command", "srv") == "stdio://npx <redacted>"
    assert replaced_form(command, {}) is None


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
    one, other = (replaced_form(text, None) for text in vec["commands"])
    assert one is None or one != other


_HOSTS = ("h.example", "evil.example", "[::1]")
_VALUES = ("sk-SECRET", "a@b", "a/b", "c:d", "a b", "p;q&r", "$(run)", "Bearer", "Token", "")
_OPTIONS = ("-url=https://o.example/mcp", "-skip-verify", "--port", "--debug=1", "-p", "-H")


def _generated_url(pick: random.Random) -> str:
    user_info = pick.choice(["", "", "{}@", "{}:{}@", "{}@{}@"])
    after = pick.choice(["", "/mcp", "\\", "\\{}", "/{}"])
    other = pick.choice(["", "", "@" + pick.choice(_HOSTS)])
    return "".join(
        (
            pick.choice(["https", "http", "postgres", "x"]),
            pick.choice(["://", "://", "://", ":", ":/", ":\\\\", "://\\", ":///"]),
            user_info.replace("{}", pick.choice(_VALUES)),
            pick.choice(_HOSTS) + pick.choice(["", "", ":80", ":8_0", ":x"]),
            after.replace("{}", pick.choice(_VALUES)) + other,
            pick.choice(["", "?k=", "?k=1&", "#"]) + pick.choice(_VALUES),
        )
    )


def _generated_arguments(pick: random.Random) -> list[str]:
    name = pick.choice(["--token", "--auth", "-password", "--name", "API_KEY", "--header"])
    header = pick.choice(["X-Key:", "Authorization: ", "https:"]) + pick.choice(_VALUES)
    return pick.choice(
        [
            [name],
            [f"{name}={pick.choice([*_VALUES, _generated_url(pick)])}"],
            [pick.choice(["--header", "-H"]), header],
            [pick.choice(["Bearer", "Basic", "-c", "/c"])],
            [pick.choice(_VALUES)],
            [_generated_url(pick)],
            [_generated_url(pick)],
            [pick.choice(_OPTIONS)],
            [f"srv {name} {pick.choice(_VALUES)} {_generated_url(pick)}"],
        ]
    )


def _host(argument: str) -> str:
    try:
        host = urlsplit(argument).hostname or ""
    except ValueError:
        return ""
    # Two slashes can start a credential in Base64, and no URL is without a scheme.
    return (
        ""
        if argument.startswith("//") or not host.replace(":", "").replace(".", "").isalnum()
        else host
    )


def test_nothing_that_says_where_a_command_connects_is_replaced() -> None:
    """An entry is for every server with the same address, so an argument that is
    left out of one must not name another host or be another option."""
    pick = random.Random(7)
    read = 0
    for _ in range(4000):
        command = ["srv"]
        for _ in range(pick.randint(1, 5)):
            command += _generated_arguments(pick)
        line, was_read = read_command(tuple(command), references=False)
        if not was_read:
            assert line == "srv <redacted>"
            continue
        read += 1
        form = " ".join(command) if line is None else line
        for argument in command:
            assert _host(argument) in form.lower(), (command, form)
            if argument in _OPTIONS:
                assert argument in form.split(" "), (command, form)
        assert read_command(form, references=False) == (None, True), command
    assert read > 3000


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


def test_a_command_that_is_too_long_as_given_has_no_replaced_form() -> None:
    """Also when its references stand for less: it is not expanded to see that."""
    command = ("srv", "--token", "sk-SECRET", "${DIR:-" + "a" * mcp_command._MAX_BYTES + "}")
    assert replaced_form(command, {"DIR": "/srv"}) is None
    assert replaced_form((*command[:3], "${DIR}"), {"DIR": "/srv"}) is not None
    assert replaced_form((*command[:3], "${DIR}"), {"DIR": command[3]}) is None


def _longest(text: str) -> str:
    return "--token x " + text * ((mcp_command._MAX_BYTES - 30) // len(text.encode()))


# One argument of each kind over and over, and quotes that are read as often as
# they may be.
_REPEATED = ["a", "a ", "a:", "a=", "${A}", "${A:-", '"a ', "--token ", "--token a ", "bearer a "]
_REPEATED += ["-aB ", "-c ", "x://", "x://a:b ", "x://a?b ", "x://a\\@", "$(a ", "'a ", "a=b "]


def _seconds(text: str) -> float:
    """How long a command takes, at best: the machine does other things too."""
    times = []
    for _ in range(3):
        read_command.cache_clear()
        started = time.perf_counter()
        read_command(text, references=True)
        times.append(time.perf_counter() - started)
    return min(times)


@pytest.mark.parametrize("text", _REPEATED)
def test_the_longest_command_is_read_quickly(text: str) -> None:
    """A request waits for it. It takes less than 20 ms; without the limits some
    of these took seconds."""
    assert _seconds(_longest(text) + "'\"'a'\"'") < 0.5


@pytest.mark.parametrize("text", ["\" ' ", "a=", "${A:-", "'\""])
def test_a_command_past_the_limits_is_given_up_quickly(text: str) -> None:
    assert _seconds("srv " + text * (100_000 // len(text))) < 0.5


def test_every_kind_of_base64_credential_is_found() -> None:
    """One can start with two slashes, as a host does for some parsers of URLs."""
    for start in ("//", "/a", "ab"):
        token = start + base64.b64encode(b"credential").decode()
        assert (
            read_command(f"srv --token {token}", references=True).line == "srv --token <redacted>"
        )
