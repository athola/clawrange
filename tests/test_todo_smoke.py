"""scripts/tests/todo_smoke.sh against a stub, so the live check is itself tested.

One stub HTTP server plays both the workflows proxy (/v1/chat/completions,
mimicking the /todo and /shop parser) and Home Assistant (/api/services/todo/*).
Each "bug" mode breaks one behaviour; the smoke script must exit nonzero for
every one of them and must leave no sentinel item behind either way.
"""

import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import openclaw_envelope

# The proxy's own prefix stripper, so the stub cannot accept a ctx block the
# real proxy would leave in place (an unfenced one did, 2026-11-26).
from homelab.todo import split_items

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "tests", "todo_smoke.sh")
PROXY_TOKEN = "proxy-tok"
HA_TOKEN = "ha-tok"
LISTS = {"todo": "todo.stub_todo", "shop": "todo.stub_shop"}
ADD = re.compile(r"[!/](todo|shop)[ \t]+([^\r\n]+)")
LIST = re.compile(r"[!/](todos?|shop)")


class Stub:
    def __init__(self, bug: str = ""):
        self.bug = bug
        self.items: dict[str, list[str]] = {e: [] for e in LISTS.values()}
        self.requests = 0

    # ── proxy side ──
    def chat(self, content: str) -> str:
        text = openclaw_envelope.strip(content).strip()
        if m := ADD.fullmatch(text):
            word, item = m.group(1), m.group(2).strip()
            if len(item) > 200 and self.bug != "oversize":
                return "Each item needs 1 to 200 characters; nothing was added."
            sep = r"[,;]" if word == "shop" else ";"
            parts = [item] if self.bug == "no_split" else re.split(sep, item)
            parts = [p.strip() for p in parts if p.strip()]
            if self.bug != "drop":
                self.items[LISTS[word]].extend(parts)
            return f"Added to {word}: " + "; ".join(parts)
        first, _, below = text.partition("\n")
        if below and (m := LIST.fullmatch(first.strip())) and m.group(1) != "todos":
            # A list pasted below /todo or /shop; the proxy's own splitter.
            parts = [] if self.bug == "no_paste" else split_items(m.group(1), below)[0]
            self.items[LISTS[m.group(1)]].extend(parts)
            return f"Added to {m.group(1)}: " + "; ".join(parts)
        last = text.rsplit("\n", 1)[-1].strip()
        if last != text and (m := ADD.fullmatch(last)):
            if self.bug in ("smuggle", "blind_smuggle"):
                self.items[LISTS[m.group(1)]].append(m.group(2).strip())
                return f"Added to {m.group(1)}: {m.group(2)}"
            return (
                "Send `/todo`/`/shop` with its item as its own message; "
                "nothing was added."
            )
        if m := LIST.fullmatch(text):
            words = ["shop"] if m.group(1) == "shop" else ["todo", "shop"]
            shown: list[str] | None = [] if self.bug == "list_blind" else None
            return (
                "\n".join(
                    f"• {i}"
                    for w in words
                    for i in (shown if shown is not None else self.items[LISTS[w]])
                )
                or "nothing open."
            )
        return "llm reply"

    # ── HA side ──
    def service(self, name: str, body: dict) -> tuple[int, dict]:
        ent = body.get("entity_id")
        if ent not in self.items:
            return 400, {"message": "unknown entity"}
        if name == "get_items":
            if self.bug == "blind_smuggle" and any(
                "smuggled" in i for i in self.items[ent]
            ):
                return 500, {"message": "HA read failed"}
            items = [
                {"summary": s, "uid": str(n), "status": "needs_action"}
                for n, s in enumerate(self.items[ent])
            ]
            return 200, {
                "changed_states": [],
                "service_response": {ent: {"items": items}},
            }
        if name == "add_item":
            self.items[ent].append(body["item"])
            return 200, {}
        if name == "remove_item":
            if self.bug == "no_remove":
                return 401, {"message": "Unauthorized"}
            if body["item"] not in self.items[ent]:
                return 400, {"message": "item not found"}
            self.items[ent].remove(body["item"])
            return 200, {}
        return 404, {}


@pytest.fixture
def run(tmp_path):
    servers = []

    def _run(bug: str = "", *args: str, seed: tuple[str, ...] = (), dotenv: str = ""):
        stub = Stub(bug)
        stub.items[LISTS["shop"]].extend(seed)

        class H(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                stub.requests += 1
                body = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"])) or b"{}"
                )
                auth = self.headers.get("Authorization", "")
                if self.path == "/v1/chat/completions":
                    if auth != f"Bearer {PROXY_TOKEN}":
                        return self._send(401, {})
                    msg = body["messages"][-1]["content"]
                    return self._send(
                        200, {"choices": [{"message": {"content": stub.chat(msg)}}]}
                    )
                m = re.fullmatch(
                    r"/api/services/todo/(\w+)(\?return_response)?", self.path
                )
                if not m or auth != f"Bearer {HA_TOKEN}":
                    return self._send(401, {})
                self._send(*stub.service(m.group(1), body))

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        base = f"http://127.0.0.1:{srv.server_port}"
        lists = tmp_path / "ha-local.yaml"
        lists.write_text(
            "todo_lists:\n" + "".join(f"  {w}: {e}\n" for w, e in LISTS.items())
        )
        env_file = tmp_path / "env"
        env_file.write_text(dotenv)
        env = {
            "PATH": os.environ["PATH"],
            "TODO_SMOKE_ENV": str(env_file),
            "TODO_SMOKE_LISTS": str(lists),
            "WORKFLOWS_BASE": base,
            "HA_URL": base,
            "PROXY_AUTH_TOKEN": PROXY_TOKEN,
            "HA_TOKEN": HA_TOKEN,
        }
        proc = subprocess.run(
            ["bash", SCRIPT, *args], env=env, capture_output=True, text=True, timeout=60
        )
        return proc, stub

    yield _run
    for srv in servers:
        srv.shutdown()


def _leftovers(stub: Stub) -> list[str]:
    return [
        i for items in stub.items.values() for i in items if i.startswith("dogfood-")
    ]


def test_passes_against_a_healthy_stack_and_cleans_up(run):
    proc, stub = run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS" in proc.stdout
    assert _leftovers(stub) == []


def test_keeps_items_that_are_not_its_own(run):
    proc, stub = run(seed=("oat milk", "dogfood list item"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert stub.items["todo.stub_shop"] == ["oat milk", "dogfood list item"]


@pytest.mark.parametrize(
    "bug, says",
    [
        ("drop", "not in HA"),  # proxy replies "Added" but HA never got it
        ("list_blind", "list"),  # /shop does not show what HA holds
        ("no_remove", "remove_item"),  # non-admin token cannot clean up
        ("smuggle", "multi-line"),  # a non-whole-message add got through
        ("oversize", "oversize"),  # 201-char item accepted
        ("no_split", "multi-item"),  # "a; b" added as one item
        # the smuggled add lands, then HA reads fail: a refusal check must not
        # read "could not read" as "nothing was added"
        ("blind_smuggle", "could not read"),
        ("no_paste", "pasted list"),  # a list below /todo is ignored
    ],
)
def test_fails_and_says_why(run, bug, says):
    proc, stub = run(bug)
    assert proc.returncode != 0, proc.stdout
    assert "FAIL" in proc.stdout and says in proc.stdout, proc.stdout + proc.stderr
    if bug not in ("no_remove", "blind_smuggle"):  # HA cannot be cleaned
        assert _leftovers(stub) == [], "sentinel left behind after a failure"


def test_dry_run_sends_nothing(run):
    proc, stub = run("", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert stub.requests == 0
    assert "todo.stub_shop" in proc.stdout


def test_an_env_line_the_shell_would_run_is_refused_not_run(run, tmp_path):
    ran = tmp_path / "RAN"
    proc, stub = run("", dotenv=f"A=1\nNOTE=$(touch {ran})\n")
    assert proc.returncode != 0
    assert "line 2: NOTE" in proc.stderr
    assert not ran.exists() and stub.requests == 0
