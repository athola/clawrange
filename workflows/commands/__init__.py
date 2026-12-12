"""Chat commands served by the registry; see commands/registry.py.

Adding a command: write a module here that defines ``Command`` values and
list them below. The order is the precedence and the help/menu order.
There is no scanning and no entry points, so this list is the whole set.
"""

from . import todo
from .registry import Registry

REGISTRY = Registry((todo.TODO, todo.SHOP))

__all__ = ["REGISTRY", "todo"]
