"""The SDK classes and functions the sensor patches, put back after a test
that changed them.

``patch()`` replaces methods on the SDKs' own classes and functions in their
modules, and tests put fakes there, for the life of the process. What a test
leaves behind runs in the tests after it, so whether those pass depends on
which tests share a process, and in what order.

``test_sdk_classes.py`` holds the list below to what ``patch()`` changes on
the installed SDKs.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import flightdeck_sensor

if TYPE_CHECKING:
    from collections.abc import Iterator

# Module -> the classes in it the sensor patches. Several names are there on
# some releases only.
CLASSES: dict[str, tuple[str, ...]] = {
    "agents.exceptions": ("ToolTimeoutError",),
    "agents.guardrail": ("InputGuardrail", "OutputGuardrail"),
    "agents.run": ("AgentRunner",),
    "agents.tool_guardrails": ("ToolInputGuardrail", "ToolOutputGuardrail"),
    "anthropic.lib.bedrock._beta_messages": ("Messages", "AsyncMessages"),
    "anthropic.lib.vertex._beta_messages": ("Messages", "AsyncMessages"),
    "anthropic.resources.beta.messages.messages": ("Messages", "AsyncMessages"),
    "anthropic.resources.messages.messages": ("Messages", "AsyncMessages"),
    "claude_agent_sdk._internal.client": ("InternalClient",),
    "claude_agent_sdk.client": ("ClaudeSDKClient",),
    "crewai.agent.core": ("Agent",),
    "crewai.agents.agent_executor": ("AgentExecutor",),
    "crewai.tools.base_tool": ("BaseTool", "Tool"),
    "google.adk.runners": ("Runner",),
    "google.genai._gaos.interactions": ("Interactions", "AsyncInteractions"),
    "google.genai.models": ("Models", "AsyncModels"),
    "langchain_core.tools.base": ("BaseTool",),
    "langgraph.graph.state": ("StateGraph",),
    "langgraph.prebuilt.tool_node": ("ToolNode",),
    "langgraph.pregel.main": ("Pregel",),
    "mcp.client.client": ("Client",),
    "mcp.client.session": ("ClientSession",),
    "mcp.client.streamable_http": ("StreamableHTTPTransport",),
    "openai": ("OpenAI", "AsyncOpenAI"),
    "openai._base_client": ("SyncAPIClient", "AsyncAPIClient"),
    "openai.resources.beta.beta": ("Beta", "AsyncBeta"),
    "openai.resources.chat.completions.completions": ("Completions", "AsyncCompletions"),
    "openai.resources.completions": ("Completions", "AsyncCompletions"),
}

# Module -> the functions in it the sensor patches.
FUNCTIONS: dict[str, tuple[str, ...]] = {
    "agents.util._error_tracing": ("attach_error_to_current_span",),
    "crewai.agents.step_executor": ("execute_single_native_tool_call",),
    "crewai.utilities.agent_utils": ("execute_single_native_tool_call",),
    "langchain_core.tools.base": ("_handle_tool_error", "_handle_validation_error"),
    "litellm": (
        "completion",
        "acompletion",
        "text_completion",
        "atext_completion",
        "responses",
        "aresponses",
        "embedding",
        "aembedding",
    ),
    "mcp.client.sse": ("sse_client",),
    "mcp.client.stdio": ("stdio_client",),
    "mcp.client.streamable_http": ("streamable_http_client", "streamablehttp_client"),
    "mcp.client.subscriptions": ("listen",),
    "mcp.client.websocket": ("websocket_client",),
    "mcp.shared.memory": ("create_client_server_memory_streams",),
}

# What the sensor keeps on what it patches: the mark that it did, and the
# original.
_SENSORS_OWN = "_flightdeck"

_MISSING = object()

# The class or module -> the attributes looked at.
Found = dict[Any, dict[str, Any]]


def _owners() -> Iterator[tuple[Any, tuple[str, ...] | None]]:
    """Each class and module to look at that is loaded now, with the
    functions to look at in a module. None is imported here."""
    for name, classes in CLASSES.items():
        module = sys.modules.get(name)
        for class_name in classes:
            owner = getattr(module, class_name, None)
            if isinstance(owner, type):
                yield owner, None
    for name, functions in FUNCTIONS.items():
        module = sys.modules.get(name)
        if module is not None:
            yield module, functions


def found() -> Found:
    """What is there now."""
    out: Found = {}
    for owner, functions in _owners():
        # A module's __dict__, not getattr: litellm loads what it is asked for.
        out[owner] = {
            name: value
            for name, value in vars(owner).items()
            if functions is None or name in functions or name.startswith(_SENSORS_OWN)
        }
    return out


def _put_there(name: str, *values: Any) -> bool:
    """Whether an attribute with these values is one that is patched or faked:
    a method, a property, or the sensor's own. The rest is what the SDK and
    Python keep on a class as it is used (a flag, a cache of ``copy``'s)."""
    return name.startswith(_SENSORS_OWN) or any(hasattr(type(v), "__get__") for v in values)


def changed_since(before: Found) -> list[tuple[Any, str]]:
    """The attributes that are not what they were in ``before``. Of a class or
    module loaded since, only what the sensor put there is told."""
    changed = []
    for owner, now in found().items():
        then = before.get(owner)
        if then is None:
            changed += [(owner, name) for name in now if name.startswith(_SENSORS_OWN)]
            continue
        for name in {**then, **now}:
            was, is_ = then.get(name, _MISSING), now.get(name, _MISSING)
            if was is not is_ and _put_there(name, was, is_):
                changed.append((owner, name))
    return changed


def restore(before: Found) -> None:
    """Put everything back as it was in ``before``. A class or module loaded
    since has no before: the sensor takes its own patches off it."""
    flightdeck_sensor.unpatch()
    for owner, name in changed_since(before):
        then = before.get(owner, {})
        if name in then:
            setattr(owner, name, then[name])
        elif name in vars(owner):
            delattr(owner, name)


def names_of(changed: list[tuple[Any, str]]) -> list[str]:
    """``changed`` for a message: each class or module with its attributes."""
    by_owner: dict[str, list[str]] = {}
    for owner, name in changed:
        where = f"{owner.__module__}.{owner.__qualname__}" if isinstance(owner, type) else ""
        by_owner.setdefault(where or owner.__name__, []).append(name)
    return [f"{where}: {', '.join(sorted(names))}" for where, names in by_owner.items()]
