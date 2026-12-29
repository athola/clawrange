"""Guards that keep the unit suite hermetic. A real HTTPS call to
openrouter.ai inside a deadline-timed test was the cause of the
intermittent pre-push failure (slow DNS can't be cancelled by wait_for)."""

import os
import pathlib
import socket

import pytest
from fastapi.testclient import TestClient

import heartbeat
import llm_proxy


def test_external_dns_is_blocked():
    with pytest.raises(OSError, match="network disabled"):
        socket.getaddrinfo("openrouter.ai", 443)


def test_local_names_still_resolve():
    assert socket.getaddrinfo("127.0.0.1", 80)


def test_proxy_globals_start_clean():
    assert llm_proxy._circuit_state == {}
    assert heartbeat._proactive_state == {}
    assert heartbeat._thinking_focus_index == 0
    assert llm_proxy._notification_last_sent == {}
    assert llm_proxy._balance_cache["checked_at"] is None
    assert llm_proxy._last_tier_used is None


def test_app_startup_never_writes_a_persona_into_the_checkout(app):
    """start.sh keeps an existing openclaw/soul.md, so one left here by the
    suite would give a fresh clone the starter persona."""
    soul = pathlib.Path(os.environ["SOUL_PATH"])
    checkout = pathlib.Path(llm_proxy.__file__).resolve().parents[1]
    assert not soul.is_relative_to(checkout) and not soul.exists()
    with TestClient(app):
        pass
    assert soul.exists()
