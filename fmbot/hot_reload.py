"""Publish compatible handler generations without reloading the transport or shared state."""
from __future__ import annotations

import ast
import inspect
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from types import ModuleType


_COMPONENTS = {"tools": "ToolRegistry", "react": "ReactEngine", "onebot": "OneBotClient"}
_STABLE_METHODS = {
    "tools": {"__init__"},
    "react": {"__init__"},
    "onebot": {"__init__", "run_forever", "_run_split_proxy"},
}
_ENTRY_POINTS = {
    "tools": {"execute", "openai_schemas", "builtin_skills", "acknowledge_library_message"},
    "react": {"run", "try_quick_command"},
    "onebot": {
        "_should_handle", "_dispatch", "_handle_poke", "is_claimed_event",
        "send_action", "send_action_sync", "notify_owner",
    },
}


def _stable_methods(tree: ast.Module, component: str) -> dict[str, str]:
    class_name = _COMPONENTS[component]
    cls = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name), None)
    if cls is None:
        raise ValueError(f"{component}: missing {class_name}")
    return {
        node.name: ast.dump(node)
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in _STABLE_METHODS[component]
    }


class _LiveComponent:
    def __init__(self, reloader: HandlerReloader, component: str):
        self._reloader = reloader
        self._component = component

    def __getattr__(self, name: str):
        reloader = self._reloader
        component = self._component
        instance = reloader.current(component)
        value = getattr(instance, name)
        if not inspect.ismethod(value) or value.__self__ is not instance:
            return value
        if inspect.iscoroutinefunction(value):
            async def call(*args, **kwargs):
                with reloader.pin():
                    return await getattr(reloader.current(component), name)(*args, **kwargs)
            return call

        def call(*args, **kwargs):
            with reloader.pin():
                return getattr(reloader.current(component), name)(*args, **kwargs)
        return call


class HandlerReloader:
    def __init__(self, source_dir: Path, *, tools, react, onebot):
        self._paths = {name: source_dir / f"{name}.py" for name in _COMPONENTS}
        self._active = {"tools": tools, "react": react, "onebot": onebot}
        self._pinned = ContextVar("fmbot_handler_generation", default=None)
        self._observed = self._signature()
        self._attempted = self._observed
        self._stable = {
            component: _stable_methods(ast.parse(path.read_bytes()), component)
            for component, path in self._paths.items()
        }
        self._last_error: str | None = None
        react.tools = self.proxy("tools")
        onebot.react = self.proxy("react")
        onebot._event_handlers = self.proxy("onebot")
        onebot._event_scope = self.pin

    def proxy(self, component: str) -> _LiveComponent:
        return _LiveComponent(self, component)

    def current(self, component: str):
        pinned = self._pinned.get()
        return (self._active if pinned is None else pinned)[component]

    @contextmanager
    def pin(self):
        if self._pinned.get() is not None:
            yield
            return
        token = self._pinned.set(self._active)
        try:
            yield
        finally:
            self._pinned.reset(token)

    def _signature(self) -> tuple:
        stats = [path.stat() for path in self._paths.values()]
        return tuple((stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) for stat in stats)

    def _prepare(self) -> dict:
        sources = {}
        for component, path in self._paths.items():
            tree = ast.parse(path.read_bytes(), filename=str(path))
            if _stable_methods(tree, component) != self._stable[component]:
                raise ValueError(f"{component}: constructor or transport changed, restart required")
            sources[component] = compile(tree, str(path), "exec", dont_inherit=True)

        candidates = {}
        for component, code in sources.items():
            name = f"fmbot.{component}"
            # The old generation keeps its own globals, including helpers referenced by closures.
            module = ModuleType(name)
            module.__package__ = "fmbot"
            module.__file__ = str(self._paths[component])
            exec(code, vars(module))
            cls = getattr(module, _COMPONENTS[component])
            old = self._active[component]
            if cls.__bases__ != type(old).__bases__:
                raise ValueError(f"{component}: class bases changed, restart required")
            for method in _ENTRY_POINTS[component]:
                before, after = getattr(type(old), method), getattr(cls, method)
                if (
                    inspect.signature(before) != inspect.signature(after)
                    or inspect.iscoroutinefunction(before) != inspect.iscoroutinefunction(after)
                ):
                    raise ValueError(f"{component}.{method}: signature changed, restart required")
            candidate = object.__new__(cls)
            candidate.__dict__ = old.__dict__
            if component == "tools":
                # Registry closures bind to their generation. Stateful dependencies are shared.
                candidate.__dict__ = dict(old.__dict__, _specs={}, _handlers={})
                candidate._register_builtins()
                if candidate._specs.keys() != candidate._handlers.keys() or not candidate._specs:
                    raise ValueError("tools: incomplete registry")
            candidates[component] = candidate
        return candidates

    def poll(self) -> bool:
        """Called by a single watcher. Require two observations of a stable save."""
        try:
            signature = self._signature()
            if signature != self._observed:
                self._observed = signature
                return False
            if signature == self._attempted:
                return False
            self._attempted = signature
            candidates = self._prepare()
            if self._signature() != signature:
                return False
        except (Exception, SystemExit) as exc:
            error = f"{type(exc).__name__}: {exc}"
            if error != self._last_error:
                print(f"[fmbot-reload] rejected; kept active handlers ({error})", flush=True)
                self._last_error = error
            return False

        self._active = candidates
        self._last_error = None
        print("[fmbot-reload] activated tools, react, onebot handlers", flush=True)
        return True

    def watch(self, stop: threading.Event) -> None:
        while not stop.wait(1.0):
            self.poll()
