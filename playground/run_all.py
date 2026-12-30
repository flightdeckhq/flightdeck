"""Run every playground example as an isolated subprocess.

Each `NN_*.py` (and the `policy_demo_*.py` set) executes in its own
Python process so one file's import failure cannot poison the others.
stdout / stderr stream through in real time; a summary table prints
at the end.

Usage::

    make playground-all
    # equivalent: ./sensor/.venv/bin/python playground/run_all.py

Exit: 0 iff every file returned 0 (PASS) or 2 (SKIP).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

# Python-version gate: 3.11–3.13. The sensor supports 3.11–3.15
# (sensor/pyproject.toml requires-python), but crewai 1.x metadata bars
# 3.14 and later, so a run on the wrong interpreter would silently SKIP every
# crewai-touching demo and mask real coverage gaps -- the failure mode
# the single-venv discipline exists to eliminate. Refuse to run instead of producing a
# misleading green matrix.
if sys.version_info < (3, 11) or sys.version_info >= (3, 14):
    print(
        f"FAIL: playground requires Python 3.11–3.13 (found "
        f"{sys.version_info.major}.{sys.version_info.minor}). "
        "Use ./sensor/.venv/bin/python or run via 'make playground-all'.",
        file=sys.stderr,
    )
    sys.exit(1)


# How long one script may run: a script that makes a few provider calls
# ends well inside a minute, and one that makes many, or calls a model
# that can be slow, gets three (main() says which and why).
DEFAULT_TIMEOUT_S = 60
LONG_TIMEOUT_S = 180
SKIP_RC = 2  # each example exits 2 when its framework / API key is missing

# The OpenTelemetry GenAI scripts (``*_genai_*.py``) run the framework
# with no sensor, from venvs of their own pinned to the versions the
# receiver's recordings were made with (playground/README.md). Google
# ADK needs an older OpenTelemetry SDK than the other three, so it has a
# venv of its own. A script whose venv is missing is not run: it is
# tagged SKIP, with a line naming the venv it needs.
_HOME = Path.home()
GENAI_PYTHON = os.environ.get(
    "FD_GENAI_PYTHON", str(_HOME / ".cache/fd-genai-capture-venv/bin/python")
)
GENAI_ADK_PYTHON = os.environ.get(
    "FD_GENAI_ADK_PYTHON",
    str(_HOME / ".cache/fd-genai-capture-adk-venv/bin/python"),
)
# ``36_openai_floor.py`` runs the sensor against the oldest openai it
# supports, from a venv of its own (playground/README.md, OpenAI floor
# venv); it is tagged SKIP when that venv is missing.
OPENAI_FLOOR_PYTHON = os.environ.get(
    "FD_OPENAI_FLOOR_PYTHON", str(_HOME / ".cache/fd-openai-floor-venv/bin/python")
)
# ``38_google_adk.py`` runs the sensor with Google ADK, from a venv of its
# own (playground/README.md, Sensor ADK venv); it is tagged SKIP when that
# venv is missing.
SENSOR_ADK_PYTHON = os.environ.get(
    "FD_SENSOR_ADK_PYTHON", str(_HOME / ".cache/fd-sensor-adk-venv/bin/python")
)


def _venv_python(name: str) -> str | None:
    """The venv Python a playground file needs instead of this one, or
    None when it runs under this interpreter."""
    if "_genai_" in name:
        return GENAI_ADK_PYTHON if "google_adk" in name else GENAI_PYTHON
    if "_openai_floor" in name:
        return OPENAI_FLOOR_PYTHON
    if name.endswith("_google_adk.py"):
        return SENSOR_ADK_PYTHON
    return None


def _interpreter(name: str) -> str | None:
    """The Python a playground file runs under, or None when the venv
    it needs is missing."""
    python = _venv_python(name)
    if python is None:
        return sys.executable
    return python if Path(python).is_file() else None


def _tag(rc: int) -> str:
    return {0: "PASS", SKIP_RC: "SKIP"}.get(rc, "FAIL")


def main() -> int:
    here = Path(__file__).resolve().parent
    # Numbered framework demos run first (01..15), then the policy
    # demo set. Both globs are sorted independently so the summary
    # table reads in stable order across runs.
    numbered = sorted(here.glob("[0-9]*.py"))
    policies = sorted(here.glob("policy_demo_*.py"))
    files = numbered + policies
    if not files:
        print("no playground files found", file=sys.stderr)
        return 1

    rows: list[tuple[str, int, float, str]] = []
    for path in files:
        name = path.name
        # Per-script subprocess timeout. DEFAULT_TIMEOUT_S covers single-call
        # demos comfortably; the multi-agent demos
        # (16_subagents_crewai, 17_subagents_langgraph) make
        # multiple sequential real-API calls and routinely run
        # 30–90s end-to-end (network jitter, model warm-up,
        # post-call drain). LONG_TIMEOUT_S caps them while still flagging a
        # genuinely stuck run loud and early. The GenAI scripts make
        # four model calls, then wait up to 90s for the receiver to
        # assemble the trace. 40_openai_agents runs four multi-agent
        # runs, about ten model calls; 41_langgraph_runnable_nodes three
        # graph runs, five or more; 42_deepagents two Deep Agent runs,
        # four or more model calls each; 38_google_adk two runs per
        # section (two of its sections on Gemini), about eight model calls
        # each; 43_google_genai a dozen Gemini calls, one of them on a
        # thinking model (up to 20s).
        # 03_langchain, 04_langgraph, 06_crewai, 44_litellm_router,
        # 45_litellm_callback_sdk_calls and 52_google_interactions make
        # several Gemini calls in a row, and a busy Gemini model has taken
        # 15 to 37s over one; 53_mcp_server_credentials makes one, beside a
        # call for which OpenAI first asks an MCP server for its tools.
        # 28_claude_agent_sdk drives Claude Code through sixteen sections:
        # 97s measured, run on its own.
        if (
            "subagents" in name
            or "_genai_" in name
            or "mcp_policy_langchain" in name
            or "mcp_policy_llamaindex" in name
            or name
            in (
                "03_langchain.py",
                "04_langgraph.py",
                "06_crewai.py",
                "28_claude_agent_sdk.py",
                "38_google_adk.py",
                "40_openai_agents.py",
                "41_langgraph_runnable_nodes.py",
                "42_deepagents.py",
                "43_google_genai.py",
                "44_litellm_router.py",
                "45_litellm_callback_sdk_calls.py",
                "52_google_interactions.py",
                "53_mcp_server_credentials.py",
            )
        ):
            timeout_s = LONG_TIMEOUT_S
        else:
            timeout_s = DEFAULT_TIMEOUT_S
        print(f"\n=== {name} ===", flush=True)
        python = _interpreter(name)
        if python is None:
            if name.endswith("_google_adk.py") and "_genai_" not in name:
                print(
                    f"Google ADK script skipped: no venv at {SENSOR_ADK_PYTHON}"
                    " (playground/README.md, Sensor ADK venv)",
                    flush=True,
                )
                rows.append((name, SKIP_RC, 0.0, "no sensor ADK venv"))
                continue
            if "_openai_floor" in name:
                print(
                    f"OpenAI floor script skipped: no venv at {OPENAI_FLOOR_PYTHON}"
                    " (playground/README.md, OpenAI floor venv)",
                    flush=True,
                )
                rows.append((name, SKIP_RC, 0.0, "no OpenAI floor venv"))
                continue
            print(
                "GenAI scripts skipped: no venv at "
                f"{GENAI_ADK_PYTHON if 'google_adk' in name else GENAI_PYTHON}"
                " (playground/README.md, OpenTelemetry GenAI frameworks)",
                flush=True,
            )
            rows.append((name, SKIP_RC, 0.0, "no GenAI venv"))
            continue
        t0 = time.monotonic()
        try:
            # Unbuffered, or a script killed at its limit takes what it had
            # printed with it wherever the output is not a terminal.
            env = {**os.environ, "PYTHONUNBUFFERED": "1"}
            rc = subprocess.call([python, path], cwd=here, env=env, timeout=timeout_s)
            reason = ""
        except subprocess.TimeoutExpired:
            rc, reason = 124, f"timeout after {timeout_s}s"
        rows.append((name, rc, time.monotonic() - t0, reason))

    print("\nplayground summary\n------------------")
    passes = skips = fails = 0
    for name, rc, dt, reason in rows:
        tag = _tag(rc)
        if tag == "FAIL":
            reason = reason or f"exit {rc}"
        note = f" ({reason})" if reason else ""
        print(f"  {name:<28} {tag}   {dt:>4.1f}s{note}")
        passes += tag == "PASS"
        skips += tag == "SKIP"
        fails += tag == "FAIL"
    print(f"\n{len(rows)} files: {passes} PASS {skips} SKIP {fails} FAIL")
    print(f"total runtime: {sum(dt for _, _, dt, _ in rows):.1f}s")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
