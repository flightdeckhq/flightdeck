"""How the tools a LangGraph ``ToolNode`` runs end, on their ``tool_call``.

The model's response asks for a tool in one step of a graph and a
``ToolNode`` runs it in a later one (``create_agent``'s ``tools`` node, or
one the application adds). :func:`follow` gives a graph run that has one a
:class:`~flightdeck_sensor.core.tool_runs.ToolRuns`, which keeps the calls
of its tools until they have run; the LangGraph wrap makes it current
around the run's steps and closes it with the run.

Seams, patched on the first run of a graph with a ``ToolNode`` (the modules
are loaded then, and an application without one never loads them):

* ``ToolNode._run_one`` and ``_arun_one`` run one call, middleware and its
  retries included, and return what the model gets, a ``ToolMessage``
  whose ``status`` is ``error`` for a failed tool, or raise. They time the
  call and decide whether it failed: a tool a middleware ran again with
  success did not.
* ``BaseTool.run`` and ``arun``, and the two functions LangChain hands an
  exception to that a tool handles itself (``handle_tool_error``,
  ``handle_validation_error``), say which exception it was, which the
  message does not.

A tool of an MCP server (``langchain-mcp-adapters``, or LangChain's own
adapter, ``langchain.mcp``) is left alone: its ``mcp_tool_call`` says how
it ended. So is a call no ``ToolNode`` of the graph runs: the event is
sent with the response, as without this module.
"""

from __future__ import annotations

import functools
import importlib
import logging
import sys
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from flightdeck_sensor.core import tool_runs
from flightdeck_sensor.core.faults import log_fault
from flightdeck_sensor.interceptor._replaced import is_replaced, replace, restore

if TYPE_CHECKING:
    from collections.abc import Callable

    from flightdeck_sensor.core.session import Session

_log = logging.getLogger("flightdeck_sensor.interceptor.langgraph")

_TOOL_NODE_MODULE = "langgraph.prebuilt.tool_node"
_TOOL_NODE_CLASS = "ToolNode"
_TOOLS_MODULE = "langchain_core.tools.base"
_BASE_TOOL_CLASS = "BaseTool"
# The packages whose tools call an MCP server, each with its closing dot:
# langchain-mcp-adapters, and LangChain's own adapter (langchain[mcp]).
_MCP_ADAPTER_PACKAGES = ("langchain_mcp_adapters.", "langchain.mcp.")

# LangGraph's interrupt and its like, raised through a tool: the tool has
# not ended, and runs again when the graph is resumed.
_CONTROL_FLOW_BASE = "GraphBubbleUp"
# A ``ToolMessage``'s ``status`` when its tool failed.
_ERROR_STATUS = "error"


class LangGraphToolError(Exception):
    """Names a failed call no exception was seen for: a tool or a
    middleware answered with an error message of its own."""


# The exceptions the tool call running in this context has raised so far,
# the last one last; None outside a followed call.
_RAISED: ContextVar[list[BaseException] | None] = ContextVar(
    "flightdeck_langgraph_tool_errors", default=None
)


def follow(session: Session, graph: Any, unwrap: Callable[[Any], Any]) -> tool_runs.ToolRuns | None:
    """The tool runs of a run of ``graph``, or None when none of its nodes is
    a ``ToolNode``: what its model calls ask for is then offered to the run
    it is nested in. ``unwrap`` gives a node's action as the application
    registered it. Never raises."""
    try:
        module = sys.modules.get(_TOOL_NODE_MODULE)
        if module is None:
            return None
        names = _tool_names(graph, getattr(module, _TOOL_NODE_CLASS), unwrap)
        if not names or not _patch(module):
            return None
    except Exception as exc:  # noqa: BLE001 - fail open: the calls are sent with the response
        log_fault(_log, "follow the tools of a LangGraph run; their calls say no outcome", exc)
        return None
    return tool_runs.ToolRuns(session, names.__contains__)


def _tool_names(graph: Any, tool_node: Any, unwrap: Callable[[Any], Any]) -> frozenset[str]:
    names: set[str] = set()
    for node in graph.nodes.values():
        action = unwrap(getattr(node, "bound", None))
        if isinstance(action, tool_node):
            names.update(
                name for name, tool in action.tools_by_name.items() if not _calls_mcp(tool)
            )
    return frozenset(names)


def _calls_mcp(tool: Any) -> bool:
    for function in (getattr(tool, "coroutine", None), getattr(tool, "func", None)):
        module = getattr(function, "__module__", None)
        if isinstance(module, str) and f"{module}.".startswith(_MCP_ADAPTER_PACKAGES):
            return True
    return False


def _is_control_flow(exc: BaseException) -> bool:
    return any(cls.__name__ == _CONTROL_FLOW_BASE for cls in type(exc).__mro__)


class _Call:
    """One call a ``ToolNode`` runs: the run that keeps its event, if any,
    and the exceptions seen while it ran."""

    def __init__(self, call: Any) -> None:
        self.runs = tool_runs.current()
        self.tool_id = call.get("id") if isinstance(call, dict) else None
        self._raised: list[BaseException] = []
        self._token = _RAISED.set(self._raised)
        if self.runs is not None:
            self.runs.started(self.tool_id)

    def raised(self, exc: BaseException) -> None:
        """The exception left the node: LangGraph runs the node again (a
        retry policy) or ends the run with it."""
        if self.runs is not None and isinstance(exc, Exception) and not _is_control_flow(exc):
            self.runs.failed(self.tool_id, exc)

    def returned(self, result: Any) -> None:
        if self.runs is None:
            return
        try:
            message = _message_of(result, self.tool_id)
            output = getattr(message, "content", None)
            failed = getattr(message, "status", None) == _ERROR_STATUS
        except Exception as exc:  # noqa: BLE001 - fail open: the time alone is reported
            log_fault(_log, "read what a LangGraph tool gave the model", exc)
            output, failed = None, False
        if failed:
            last = self._raised[-1] if self._raised else LangGraphToolError(output)
            self.runs.failed(self.tool_id, last)
        self.runs.finished(self.tool_id, output)

    def leave(self) -> None:
        _RAISED.reset(self._token)


def _message_of(result: Any, tool_id: Any) -> Any:
    """The ``ToolMessage`` that answers the call in what the node returns
    for it: the message, a ``Command`` whose update holds it, or a list of
    either."""
    pending = [result]
    while pending:
        item = pending.pop()
        if isinstance(item, (list, tuple)):
            pending.extend(item)
        elif getattr(item, "tool_call_id", None) == tool_id:
            return item
        elif isinstance(update := getattr(item, "update", None), dict):
            pending.append(update.get("messages") or [])
    return None


def _wrap_run_one(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def _run_one(self: Any, call: Any, *args: Any, **kwargs: Any) -> Any:
        followed = _Call(call)
        try:
            result = original(self, call, *args, **kwargs)
        except BaseException as exc:
            followed.raised(exc)
            raise
        finally:
            followed.leave()
        followed.returned(result)
        return result

    return _run_one


def _wrap_arun_one(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def _arun_one(self: Any, call: Any, *args: Any, **kwargs: Any) -> Any:
        followed = _Call(call)
        try:
            result = await original(self, call, *args, **kwargs)
        except BaseException as exc:
            followed.raised(exc)
            raise
        finally:
            followed.leave()
        followed.returned(result)
        return result

    return _arun_one


def _note(exc: BaseException) -> None:
    raised = _RAISED.get()
    if raised is not None and not _is_control_flow(exc):
        raised.append(exc)


def _wrap_run(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return original(*args, **kwargs)
        except BaseException as exc:
            _note(exc)
            raise

    return run


def _wrap_arun(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def arun(*args: Any, **kwargs: Any) -> Any:
        try:
            return await original(*args, **kwargs)
        except BaseException as exc:
            _note(exc)
            raise

    return arun


def _wrap_handler(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def handle(error: BaseException, *args: Any, **kwargs: Any) -> Any:
        _note(error)
        return original(error, *args, **kwargs)

    return handle


# What is replaced, by module and class (None: the module itself), and the
# wrapper of each. Without the first two nothing says a call has ended.
_CALL_SEAMS = (
    (_TOOL_NODE_MODULE, _TOOL_NODE_CLASS, "_run_one", _wrap_run_one),
    (_TOOL_NODE_MODULE, _TOOL_NODE_CLASS, "_arun_one", _wrap_arun_one),
)
_ERROR_SEAMS = (
    (_TOOLS_MODULE, _BASE_TOOL_CLASS, "run", _wrap_run),
    (_TOOLS_MODULE, _BASE_TOOL_CLASS, "arun", _wrap_arun),
    (_TOOLS_MODULE, None, "_handle_tool_error", _wrap_handler),
    (_TOOLS_MODULE, None, "_handle_validation_error", _wrap_handler),
)


def _owner(module_name: str, class_name: str | None) -> Any:
    module = importlib.import_module(module_name)
    return module if class_name is None else getattr(module, class_name)


def _patch(tool_node_module: Any) -> bool:
    """Patch the seams, once. False when this LangGraph runs a call another
    way, so no call may be kept."""
    tool_node = getattr(tool_node_module, _TOOL_NODE_CLASS)
    calls = [name for _, _, name, _ in _CALL_SEAMS]
    if not all(is_replaced(tool_node, name) for name in calls):
        if not all(name in tool_node.__dict__ for name in calls):
            return False
        for module_name, class_name, name, wrapper in (*_ERROR_SEAMS, *_CALL_SEAMS):
            replace(_owner(module_name, class_name), name, wrapper)
    return True


def unpatch() -> None:
    """Restore what :func:`follow` replaced. Idempotent."""
    for module_name, class_name, name, _wrapper in (*_CALL_SEAMS, *_ERROR_SEAMS):
        if module_name in sys.modules:
            restore(_owner(module_name, class_name), name)
