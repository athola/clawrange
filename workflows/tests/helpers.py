"""Small helpers shared by several test modules."""

import asyncio
import json
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx

import digest
import heartbeat
import llm
import reddit_search
from ledger import store as ledger_store
from tenant_profile import Profile


def ticking(read: Callable[[], datetime]) -> Callable[[], datetime]:
    """``read``, but each reading is later than the one before.

    Real clocks repeat a microsecond and step backwards (WSL does), which
    made tests that compare two writes fail at random."""
    last: datetime | None = None

    def now() -> datetime:
        nonlocal last
        value = read()
        if last is not None and value <= last:
            value = last + timedelta(microseconds=1)
        last = value
        return value

    return now


def patch_balance(value):
    """Patch the OpenRouter balance lookup to return ``value``."""
    return patch.object(llm, "_check_openrouter_balance", AsyncMock(return_value=value))


def ok_reply(text: str = "Here is a proper answer to the question.") -> httpx.Response:
    """A provider's 200 chat completion carrying ``text``."""
    return httpx.Response(
        200, json={"choices": [{"message": {"role": "assistant", "content": text}}]}
    )


SUCCESSFUL_RESPONSE = {
    "id": "chatcmpl-test",
    "object": "chat.completion",
    "choices": [{"message": {"role": "assistant", "content": "hi"}}],
}


FAKE_ENV = {
    "OPENROUTER_API_KEY": "test-key",
    "CLAUDE_BRIDGE_TOKEN": "test-key",
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_CHAT_ID": "",
    "PROXY_AUTH_TOKEN": "test-token",
}


AUTH_HEADER = {"Authorization": "Bearer test-token"}


def mock_response(
    status_code: int = 200,
    body: dict | None = None,
    headers: dict | None = None,
) -> httpx.Response:
    content = json.dumps(body or SUCCESSFUL_RESPONSE).encode()
    return httpx.Response(
        status_code=status_code, content=content, headers=headers or {}
    )


def reset_state():
    """Reset all mutable proxy state between tests."""
    llm._circuit_state.clear()
    llm._notification_last_sent.clear()
    digest._digest_state["lines"] = []
    digest._digest_state["last_flush"] = time.time()


# The claude bridge's reply when the subscription hits its usage limit
# (scripts/claude_bridge.py maps the transcript's rate_limit record to 429).
SUB_USAGE_LIMIT = {
    "error": {
        "message": "claude rate_limit: Claude usage limit reached",
        "code": "rate_limit",
    }
}


# The heartbeat as the proxy recognises it, bare and as OpenClaw 2026.11.6
# automations send it.
HEARTBEAT_BODY = {
    "messages": [
        {
            "role": "user",
            "content": (
                "clawrange heartbeat: run the scheduled checks in the "
                "monitor scratch. do not infer or repeat old tasks "
                "from prior chats. if nothing needs attention, reply "
                "heartbeat_ok."
            ),
        }
    ],
}
CRON_TAGGED_HEARTBEAT = (
    "[cron:ee854ad9-1791-4919-9dfb-897c7e3cb935 heartbeat-max-ops] "
    "ClawRange heartbeat: run the scheduled checks in the monitor scratch. "
    "If nothing needs attention, reply NO_REPLY."
)


def beat(*, brain_db) -> None:
    """Run one heartbeat cycle."""
    asyncio.run(heartbeat._handle_heartbeat(brain_db=brain_db))


def pending_descs(*, brain_db) -> list[str]:
    return [t["description"] for t in brain_db.list_tasks(status="pending")]


LEADS_CSV = (
    "Full Name,Email Address,Lead Source,Created\n"
    "Ada Lovelace,ada@x.com,portal,2026-01-01\n"
    "Grace Hopper,grace@x.com,referral,2026-01-03\n"
)


def lead_spec() -> dict:
    """A fresh connector spec for ``LEADS_CSV``: CSV export to CRM leads."""
    return {
        "id": "portal-leads",
        "source": {
            "kind": "http_csv",
            "url": "https://p/e",
            "auth": {"kind": "none"},
        },
        "transform": {
            "kind": "leads_clean",
            "mapping": {
                "Full Name": "name",
                "Email Address": "email",
                "Lead Source": "source",
                "Created": "created_at",
            },
            "required": ["email"],
            "dedup_key": "email",
        },
        "sink": {"kind": "crm", "object": "leads", "upsert_key": "email"},
    }


def crm_profile() -> Profile:
    raw = {
        "profile": "t",
        "connectors": [lead_spec()],
        "crm": {
            "adapter": "sqlite",
            "query_templates": [
                {
                    "name": "new_leads_count",
                    "description": "recent count",
                    "params": {"window": {"type": "duration", "default": "7d"}},
                    "sql": "SELECT COUNT(*) AS n FROM leads WHERE created_at >= :since",
                },
                {
                    "name": "leads_by_status",
                    "description": "by status",
                    "params": {},
                    "sql": "SELECT status, COUNT(*) AS n FROM leads "
                    "GROUP BY status ORDER BY n DESC",
                },
            ],
        },
    }
    return Profile(name="t", raw=raw)


DEAL_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry>
  <id>t3_abc123</id>
  <title>[FS][US-TX] RTX 3090 Founders Edition</title>
  <link href="https://www.reddit.com/r/homelabsales/comments/abc123/fs/"/>
  <content type="html">&lt;p&gt;Price: $680 shipped&lt;/p&gt;</content>
</entry>
</feed>"""


def mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def patch_reddit_transport(monkeypatch, handler) -> None:
    """Answer the keyless Reddit scanner's requests with ``handler``."""
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(reddit_search.httpx, "AsyncClient", factory)
    for var in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)


def ebay_env(monkeypatch):
    monkeypatch.setenv("EBAY_CLIENT_ID", "id")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "secret")


LEDGER_BLOCK = {"books": ["business"], "currency": "USD", "max_amount": 100000}


def log_ledger_entry(brain_db, **over):
    fields = {
        "effective_date": "2026-11-20",
        "book": "business",
        "kind": "income",
        "amount_minor": 45000,
        "counterparty": "secretclient",
        "note": "private note",
    }
    fields.update(over)
    ledger_store.insert(brain_db, **fields)


CRYPTO_SLEEVE = {
    "name": "crypto-trend",
    "rule": "sma_trend",
    "source": "kraken",
    "bar": "weekly",
    "signal_asset": "BTC",
    "sma_bars": 20,
    "risk_on": {"BTC": "2/3", "ETH": "1/3"},
    "risk_off": {"USDC": "1"},
    "benchmark": {"BTC": "2/3", "ETH": "1/3"},
}


ETF_SLEEVE = {
    "name": "etf-dual-momentum",
    "rule": "dual_momentum",
    "source": "tiingo",
    "bar": "weekly",
    "trigger": "first_weekly_bar_of_month",
    "lookback_months": 12,
    "risky": "SPY",
    "safe": "AGG",
    "cash": "BIL",
    "benchmark": {"SPY": "1"},
}


PAPER_BLOCK = {
    "start_cash": 50,
    "fee_bps": 10,
    "slippage_bps": 5,
    "stable_assets": ["USDC"],
    "sleeves": [CRYPTO_SLEEVE, ETF_SLEEVE],
}
