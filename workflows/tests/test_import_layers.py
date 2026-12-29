"""The LLM modules import downwards only: provider, then heartbeat and chat
commands, then the proxy routes. Imports inside functions count too."""

import ast
import pathlib

import pytest

WORKFLOWS = pathlib.Path(__file__).resolve().parents[1]


def _imports(module: str) -> set[str]:
    """Top-level workflows modules that `module` imports, at any depth in it."""
    path = WORKFLOWS / f"{module}.py"
    files = [path] if path.exists() else (WORKFLOWS / module).rglob("*.py")
    names: set[str] = set()
    for file in files:
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names.add(node.module.split(".")[0])
    return {
        n for n in names if (WORKFLOWS / f"{n}.py").exists() or (WORKFLOWS / n).is_dir()
    }


def _reachable(module: str) -> set[str]:
    seen: set[str] = set()
    todo = [module]
    while todo:
        new = _imports(todo.pop()) - seen
        seen |= new
        todo += new
    return seen


@pytest.mark.parametrize(
    ("module", "above"),
    [
        ("provider_errors", {"llm", "heartbeat", "chat_commands", "llm_proxy"}),
        ("reply_filters", {"llm", "heartbeat", "chat_commands", "llm_proxy"}),
        ("llm", {"heartbeat", "chat_commands", "llm_proxy"}),
        ("auth", {"llm", "heartbeat", "chat_commands", "llm_proxy"}),
        ("heartbeat", {"chat_commands", "llm_proxy"}),
        ("chat_commands", {"llm_proxy"}),
    ],
)
def test_module_never_reaches_the_layers_above_it(module, above):
    assert (WORKFLOWS / f"{module}.py").exists()
    assert _reachable(module) & above == set()


def test_the_proxy_is_seen_on_top_of_all_of_them():
    """Guards the check itself: an empty import graph would pass the rest."""
    assert {"llm", "heartbeat", "chat_commands"} <= _reachable("llm_proxy")
