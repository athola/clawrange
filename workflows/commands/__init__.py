"""Chat commands served by the registry; see commands/registry.py.

Adding a command: write a module here that defines ``Command`` values and
list them below. The order is the precedence and the help/menu order.
There is no scanning and no entry points, so this list is the whole set.
"""

from . import todo
from .registry import Registry, leading_command

# Commands llm_proxy and chat_commands still answer themselves. A pasted list
# that holds one is refused, so a command is never stored as a list item.
LEGACY_WORDS = frozenset(
    {
        *("help", "commands", "tier", "status", "task", "tasks"),
        *("sched", "scan", "projects", "marketing", "persona", "learn"),
        *("home", "net", "ledger"),
    }
)

REGISTRY = Registry((todo.TODO, todo.SHOP), legacy=LEGACY_WORDS)

__all__ = ["LEGACY_WORDS", "REGISTRY", "leading_command", "todo"]
