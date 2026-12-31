"""Architecture ratchet: freeze manual Assistant tool tables in favor of @assistant_tool.

New Assistant HTTP tools must be declared via ``@assistant_tool`` on their
owning FastAPI router (see ``foundation/web/assistant_tools.py``) so paths,
methods, and Pydantic/Query/Form schemas stay single-source-of-truth.
"""

from __future__ import annotations

from features.assistant.butler_tools import butler_definitions
from features.assistant.extra_tools import extra_tool_specs
from features.assistant.tools import _discover_declarative_router_tools


# Shrink-only ceilings as manual specs migrate to @assistant_tool decorators.
MAX_BUTLER_MANUAL_TOOLS = 92
MAX_EXTRA_MANUAL_TOOLS = 40
MIN_DECLARATIVE_ROUTER_TOOLS = 13


def test_manual_butler_tools_do_not_grow() -> None:
    count = len(butler_definitions())
    assert count <= MAX_BUTLER_MANUAL_TOOLS, (
        f"butler_tools.py has {count} manual tool definitions (ratchet ceiling {MAX_BUTLER_MANUAL_TOOLS}). "
        "Declare new HTTP assistant tools via @assistant_tool on the owning FastAPI router."
    )


def test_manual_extra_tools_do_not_grow() -> None:
    count = len(extra_tool_specs({}))
    assert count <= MAX_EXTRA_MANUAL_TOOLS, (
        f"extra_tools.py has {count} manual tool definitions (ratchet ceiling {MAX_EXTRA_MANUAL_TOOLS}). "
        "Declare new HTTP assistant tools via @assistant_tool on the owning FastAPI router."
    )


def test_declarative_router_tools_floor_maintained() -> None:
    discovered = _discover_declarative_router_tools()
    assert len(discovered) >= MIN_DECLARATIVE_ROUTER_TOOLS, (
        f"Expected at least {MIN_DECLARATIVE_ROUTER_TOOLS} @assistant_tool routes, "
        f"found {len(discovered)}: {[item['name'] for item in discovered]}"
    )
