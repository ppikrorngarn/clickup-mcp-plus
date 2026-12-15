"""The @toolset decorator and CLICKUP_TOOLSETS registration."""

from __future__ import annotations

import sys
from typing import Callable

from mcp.server.fastmcp import FastMCP

# Toolsets: each tool belongs to one group; CLICKUP_TOOLSETS picks the groups to register.
DEFAULT_TOOLSETS = ("all",)  # used when CLICKUP_TOOLSETS is unset or empty
_TOOLSETS: dict[str, list[Callable]] = {}


def toolset(group: str) -> Callable[[Callable], Callable]:
    """Mark a function as a tool in `group`. Registration happens in _register_toolsets()."""
    def wrap(fn: Callable) -> Callable:
        fns = _TOOLSETS.setdefault(group, [])
        # A reload of a tool module re-runs the decorators against this shared registry:
        # replace, do not duplicate.
        for i, existing in enumerate(fns):
            if existing.__name__ == fn.__name__:
                fns[i] = fn
                return fn
        fns.append(fn)
        return fn
    return wrap


def _enabled_groups(raw: str | None) -> list[str]:
    """Parse CLICKUP_TOOLSETS. Unknown names are ignored with a warning on stderr."""
    names = [n.strip().lower() for n in (raw or "").split(",") if n.strip()] or list(DEFAULT_TOOLSETS)
    unknown = [n for n in names if n != "all" and n not in _TOOLSETS]
    if unknown:
        print(f"clickup-mcp-plus: ignoring unknown toolset(s): {', '.join(unknown)} "
              f"(known: {', '.join(sorted(_TOOLSETS))}, all)", file=sys.stderr)
    if "all" in names:
        return list(_TOOLSETS)
    return [n for n in dict.fromkeys(names) if n in _TOOLSETS]


def _register_toolsets(server: FastMCP, raw: str | None) -> list[str]:
    """Add the tools of the enabled groups to `server`; returns the registered tool names."""
    registered = []
    for group in _enabled_groups(raw):
        for fn in _TOOLSETS[group]:
            server.add_tool(fn)
            registered.append(fn.__name__)
    return registered
