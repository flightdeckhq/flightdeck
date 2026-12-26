"""Which session signals a package's code can send, read from its source.

A signal's name is often a literal at the call that sends it, so no list
of constants has them all. This finds every call that posts a
``session_signal`` and reads the name it is given.
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_PACKAGE = "flightdeck_sensor."
# How code writes the event type: the enum's member, or its value.
_EVENT_TYPE = {"SESSION_SIGNAL", "session_signal"}
_NAMED_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> list[str]:
    args = function.args
    listed = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    return [arg.arg for arg in listed if arg is not None]


def _assigned(function: ast.AST) -> set[str]:
    return {
        node.id
        for node in ast.walk(function)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }


def _argument(call: ast.Call, function: ast.AST, parameter: str) -> ast.expr | None:
    """What ``call`` passes for a parameter of ``function``; None when the
    call does not show it (a default, ``*args``, ``**kwargs``)."""
    for keyword in call.keywords:
        if keyword.arg == parameter:
            return keyword.value
    assert isinstance(function, _NAMED_FUNCTIONS)
    names = [arg.arg for arg in [*function.args.posonlyargs, *function.args.args]]
    if isinstance(call.func, ast.Attribute) and names[:1] in (["self"], ["cls"]):
        names = names[1:]
    if parameter not in names:
        return None
    before = call.args[: names.index(parameter) + 1]
    if len(before) <= names.index(parameter) or any(isinstance(a, ast.Starred) for a in before):
        return None
    return before[-1]


class SentSignals:
    """The signals the given modules send (source text by path within the
    package).

    ``sent`` has the names each module gives. A function that posts a name
    it was passed (``Session._post_framework_signal``) is followed to its
    callers, whose names those are. ``unread`` has every place whose name is
    neither a string, nor a module's constant, nor such a parameter, and
    every use of such a function other than a plain call.
    """

    def __init__(self, modules: dict[str, str]) -> None:
        self.sent: dict[str, set[str]] = {}
        self.unread: list[str] = []
        self._modules = {path: ast.parse(text) for path, text in modules.items()}
        self._parents = {
            child: node
            for tree in self._modules.values()
            for node in ast.walk(tree)
            for child in ast.iter_child_nodes(node)
        }
        self._followed: set[tuple[ast.AST, str]] = set()
        for path, node in self._uses(_EVENT_TYPE):
            parent = self._parents[node]
            if isinstance(parent, ast.Assign) and "SESSION_SIGNAL" in _assigned(parent):
                continue  # the enum's own definition
            call = self._parents[parent] if isinstance(parent, ast.keyword) else parent
            given = call.keywords if isinstance(call, ast.Call) and call.func is not node else []
            names = [keyword.value for keyword in given if keyword.arg == "signal"]
            self._read(path, node, names[0] if names else None)

    def _uses(self, names: set[str]) -> Iterator[tuple[str, ast.AST]]:
        """Where any of ``names`` is used, by itself, as an attribute, in a
        string (``getattr``) or imported under another name."""
        for path, tree in self._modules.items():
            for node in ast.walk(tree):
                if (
                    (isinstance(node, ast.Attribute) and node.attr in names)
                    or (
                        isinstance(node, ast.Name)
                        and node.id in names
                        and isinstance(node.ctx, ast.Load)
                    )
                    or (isinstance(node, ast.Constant) and node.value in names)
                    or (isinstance(node, ast.alias) and node.name in names and node.asname)
                ):
                    yield path, node

    def _read(self, path: str, at: ast.AST, name: ast.expr | None) -> None:
        """Take the signal that ``name``, given at ``at``, stands for."""
        if isinstance(name, ast.Name):
            function = self._binder(name)
            if function is None:
                name = self._constant(path, name.id)
            elif (
                isinstance(function, _NAMED_FUNCTIONS)
                and name.id in _parameters(function)
                and name.id not in _assigned(function)
            ):
                self._follow(function, name.id)
                return
        if isinstance(name, ast.Constant) and isinstance(name.value, str):
            self.sent.setdefault(path, set()).add(name.value)
        else:
            self.unread.append(f"{path}:{getattr(at, 'lineno', '?')}")

    def _binder(self, name: ast.Name) -> ast.AST | None:
        """The function in which ``name`` is a parameter or a variable;
        None for a module's name."""
        node: ast.AST = name
        while node in self._parents:
            node = self._parents[node]
            if isinstance(node, (*_NAMED_FUNCTIONS, ast.Lambda)) and (
                name.id in _parameters(node) or name.id in _assigned(node)
            ):
                return node
        return None

    def _follow(self, function: ast.AST, parameter: str) -> None:
        assert isinstance(function, _NAMED_FUNCTIONS)
        if (function, parameter) in self._followed:
            return
        self._followed.add((function, parameter))
        for path, node in self._uses({function.name}):
            call = self._parents[node]
            if isinstance(call, ast.Call) and call.func is node:
                self._read(path, node, _argument(call, function, parameter))
            else:
                self._read(path, node, None)

    def _constant(self, path: str, name: str) -> ast.expr | None:
        """The value a module gives ``name`` once, itself or by importing
        it from another module of the package."""
        tree = self._modules.get(path)
        if tree is None:
            return None
        values = [
            statement.value
            for statement in tree.body
            if isinstance(statement, (ast.Assign, ast.AnnAssign)) and name in _assigned(statement)
        ]
        for node in ast.walk(tree):
            module = node.module or "" if isinstance(node, ast.ImportFrom) else ""
            if isinstance(node, ast.ImportFrom) and module.startswith(_PACKAGE):
                source = f"{module.removeprefix(_PACKAGE).replace('.', '/')}.py"
                values += [
                    self._constant(source, alias.name)
                    for alias in node.names
                    if name == (alias.asname or alias.name)
                ]
        return values[0] if len(values) == 1 else None
