"""How the tools a CrewAI agent runs end, on their ``tool_call``.

CrewAI gives the model the agent's tools as functions and its executor runs
the ones the response asks for. :func:`followed` is entered around an
agent's task by the CrewAI wrap: a
:class:`~flightdeck_sensor.core.tool_runs.ToolRuns` keeps the calls of the
agent's tools until they have run.

Seams, patched with the wrap:

* the executor's ``_execute_single_native_tool_call``, and the function of
  that name the step executor of a planning agent calls, run one call and
  return what the model gets. They know the call's id, and turn what the
  tool raises into text before they return;
* ``BaseTool.run`` and ``Tool.run`` run the tool itself. They time it,
  without the hooks an application puts before and after a tool call, and
  see what it raises.

A call whose tool does not run (a hook blocked it, CrewAI's cache answered,
the arguments did not parse, its usage limit was reached) is sent as the
model asked for it. So is the call of an MCP server's tool, whose
``mcp_tool_call`` says how it ended. An agent that asks for its tools in
text, for a model without tool calling, gives rise to no ``tool_call``.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import sys
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from flightdeck_sensor.core import tool_runs
from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.interceptor._replaced import is_replaced, replace, restore

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from flightdeck_sensor.core.session import Session

_log = logging.getLogger("flightdeck_sensor.interceptor.crewai")

_EXECUTE_METHOD = "_execute_single_native_tool_call"
# Where the classes whose executor runs a call are, by release: the agent
# executor's home since 1.15.5x, and the two it had before.
_EXECUTORS = (
    ("crewai.agents.agent_executor", "AgentExecutor"),
    ("crewai.experimental.agent_executor", "AgentExecutor"),
    ("crewai.agents.crew_agent_executor", "CrewAgentExecutor"),
)
# Where the function is defined, and the module that runs it, which imports
# it by name on the first plan an agent makes, before or after the patch.
_EXECUTE_FUNCTION_MODULES = ("crewai.utilities.agent_utils", "crewai.agents.step_executor")
_EXECUTE_FUNCTION = "execute_single_native_tool_call"
_TOOLS_MODULE = "crewai.tools.base_tool"
_TOOL_CLASSES = ("BaseTool", "Tool")
_AGENT_UTILS_MODULE = "crewai.utilities.agent_utils"
_TOOL_FAILURE_MODULE = "crewai.tools.tool_failure"
# The tools that call an MCP server: CrewAI's own, and mcpadapt's, which
# crewai-tools' MCPServerAdapter hands out.
_MCP_TOOL_MODULES = ("crewai.tools.mcp_", "mcpadapt.")


class CrewAIToolError(Exception):
    """Names a failed call no exception was seen for: the tool returned a
    ``ToolFailure``, CrewAI's way to say that it did not do its work."""


class _Call:
    """The call an executor is running in this context."""

    def __init__(self, runs: tool_runs.ToolRuns, tool_id: str) -> None:
        self.runs = runs
        self.tool_id = tool_id
        # Its tool has started: a tool that one runs is no call of its own.
        self.ran = False


_RUNNING: ContextVar[_Call | None] = ContextVar("flightdeck_crewai_tool_call", default=None)


@contextlib.contextmanager
def followed(session: Session, agent: Any) -> Iterator[None]:
    """Follow the tools ``agent`` runs for the task run inside."""

    def runs_tool(name: str) -> bool:
        executor = getattr(agent, "agent_executor", None)
        if not is_replaced(type(executor), _EXECUTE_METHOD):
            return False
        tool = (getattr(executor, "_tool_name_mapping", None) or {}).get(name)
        return tool is not None and not type(tool).__module__.startswith(_MCP_TOOL_MODULES)

    runs = tool_runs.ToolRuns(session, runs_tool)
    token = runs.enter()
    try:
        yield
    finally:
        runs.leave(token)
        runs.close()


def _tool_id(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str | None:
    """The id of the call an execute function is given: as ``call_id``
    (before 1.15.5x), else of the provider's tool call object, read as
    CrewAI reads it. None when it cannot be read."""
    if "call_id" in kwargs:
        found = kwargs["call_id"]
    else:
        try:
            tool_call = kwargs.get("tool_call", args[-1] if args else None)
            info = sys.modules[_AGENT_UTILS_MODULE].extract_tool_call_info(tool_call)
            found = info[0] if info else None
        except Exception as exc:  # noqa: BLE001 - fail open: the call has no outcome
            log_fault(_log, "read the id of a CrewAI tool call", exc)
            found = None
    return found if isinstance(found, str) else None


def _wrap_execute(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def execute(*args: Any, **kwargs: Any) -> Any:
        runs = tool_runs.current()
        tool_id = _tool_id(args, kwargs) if runs is not None else None
        if runs is None or tool_id is None:
            return original(*args, **kwargs)
        call = _Call(runs, tool_id)
        token = _RUNNING.set(call)
        try:
            result = original(*args, **kwargs)
        finally:
            _RUNNING.reset(token)
        if call.ran:
            output = result.get("result") if isinstance(result, dict) else None
            runs.finished(tool_id, output or getattr(result, "result", None))
        else:
            runs.release(tool_id)
        return result

    return execute


def _wrap_run(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def run(*args: Any, **kwargs: Any) -> Any:
        call = _RUNNING.get()
        if call is None or call.ran:
            return original(*args, **kwargs)
        call.ran = True
        call.runs.started(call.tool_id)
        try:
            result = original(*args, **kwargs)
        except Exception as exc:
            call.runs.failed(call.tool_id, exc)
            raise
        failure = getattr(sys.modules.get(_TOOL_FAILURE_MODULE), "ToolFailure", None)
        if failure is not None and isinstance(result, failure):
            call.runs.failed(call.tool_id, CrewAIToolError(result.message))
        else:
            call.runs.returned(call.tool_id)
        return result

    return run


def _seams() -> Iterator[tuple[Any, str, Callable[[Callable[..., Any]], Any]]]:
    """What is replaced: the owner, the name and the wrapper of each, for the
    modules ``crewai`` has loaded."""
    for module_name, class_name in _EXECUTORS:
        owner = getattr(sys.modules.get(module_name), class_name, None)
        if owner is not None:
            yield owner, _EXECUTE_METHOD, _wrap_execute
    for module_name in _EXECUTE_FUNCTION_MODULES:
        module = sys.modules.get(module_name)
        if module is not None:
            yield module, _EXECUTE_FUNCTION, _wrap_execute
    for class_name in _TOOL_CLASSES:
        owner = getattr(sys.modules.get(_TOOLS_MODULE), class_name, None)
        if owner is not None:
            yield owner, "run", _wrap_run


def patch() -> None:
    """Replace the seams. Idempotent."""
    for owner, name, wrap in _seams():
        replace(owner, name, wrap)


def unpatch() -> None:
    """Restore them. Idempotent."""
    for owner, name, _wrap in _seams():
        restore(owner, name)
