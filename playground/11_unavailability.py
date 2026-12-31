"""Unavailability policy -- whether init() starts an agent without the
control plane.

With `FLIGHTDECK_UNAVAILABLE_POLICY=continue` (default) the agent starts,
its LLM calls go to the provider and their events are lost with a warning.
With `halt`, `init()` raises `DirectiveError` when the server cannot be
reached, so the operator knows that nothing is reported. `halt` does not
refuse the LLM calls of an agent that has started: when the server goes
away later they go on unreported, as with `continue`.

This file tests both at `init()` by pointing the sensor at a dead port.
"""

from __future__ import annotations

import os
import sys
import uuid

try:
    import anthropic
except ImportError:
    print("SKIP: pip install anthropic")
    sys.exit(2)

import flightdeck_sensor
from flightdeck_sensor import DirectiveError, Provider

from _helpers import API_TOKEN, print_result

DEAD = "http://127.0.0.1:9999"
MODEL, HI = "claude-haiku-4-5-20251001", [{"role": "user", "content": "hi"}]


def main():
    print("[playground:11_unavailability]")

    # Declare identity via env so the sensor picks it up on each init
    # call below. CLAUDE.md rule 40a sub-rule A: meaningful flavor +
    # agent_type even though the control plane is dead for this test
    # and no events ever land. Consistency beats exceptions -- if a
    # future run against a LIVE server accidentally uses this script's
    # env, the session still shows up as ``playground-unavailability``
    # rather than ``unknown``.
    os.environ["AGENT_FLAVOR"] = "playground-unavailability"
    os.environ["AGENT_TYPE"] = "coding"

    # 1) continue: init + LLM call succeed against a dead control plane.
    # Either variable would win over the dead address passed to init().
    os.environ.pop("FLIGHTDECK_SERVER", None)
    os.environ.pop("FLIGHTDECK_API_URL", None)
    os.environ["FLIGHTDECK_UNAVAILABLE_POLICY"] = "continue"
    flightdeck_sensor.init(
        server=DEAD,
        token=API_TOKEN,
        session_id=str(uuid.uuid4()),
        capture_prompts=True,
        quiet=True,
    )
    flightdeck_sensor.patch(providers=[Provider.ANTHROPIC], quiet=True)
    anthropic.Anthropic().messages.create(model=MODEL, max_tokens=5, messages=HI)
    print_result("continue + dead URL: LLM call succeeds", True, 0)
    flightdeck_sensor.teardown()

    # 2) halt: init() raises because the control plane is unreachable.
    os.environ["FLIGHTDECK_UNAVAILABLE_POLICY"] = "halt"
    try:
        flightdeck_sensor.init(
            server=DEAD,
            token=API_TOKEN,
            session_id=str(uuid.uuid4()),
            capture_prompts=True,
            quiet=True,
        )
        print_result("halt + dead URL: init() raises", False, 0, "no exception")
        flightdeck_sensor.teardown()
        sys.exit(1)
    except DirectiveError as e:
        print_result("halt + dead URL: init() raises", True, 0, f"DirectiveError: {e}")


if __name__ == "__main__":
    main()
