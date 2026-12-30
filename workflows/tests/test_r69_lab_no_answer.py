"""Which fetch failures count as "no answer" (TR-033), decided in errors.py."""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

import errors
from homelab import findings
from homelab.config import HomelabConfig
from homelab.models import Observation
from homelab.sources import fetch_ha_states

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectTimeout("x"),
        httpx.ReadTimeout("x"),
        httpx.ConnectError("x"),
        httpx.ReadError("x"),
        httpx.RemoteProtocolError("x"),
    ],
)
def test_no_answer_reasons_start_with_a_shared_prefix(exc):
    assert errors.http_reason(exc).startswith(errors.NO_ANSWER)


def _reason(handler) -> str:
    cfg = HomelabConfig(ha_url="http://192.0.2.5", ha_token="t")
    with pytest.raises(errors.UpstreamError) as caught:
        asyncio.run(fetch_ha_states(cfg, transport=httpx.MockTransport(handler)))
    return str(caught.value)


def _undecodable(request):
    return httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"junk")


def test_a_reply_that_cannot_be_decoded_is_an_answer():
    reason = _reason(_undecodable)
    assert reason == "unusable response (DecodingError)"
    obs = Observation(now=NOW, configured=frozenset({"ha"}), errors={"ha": reason})
    assert findings.unanswered(obs) is False


def test_too_many_redirects_is_an_answer():
    reason = errors.http_reason(httpx.TooManyRedirects("http://192.0.2.5/loop"))
    assert reason == "unusable response (TooManyRedirects)"
    assert not reason.startswith(errors.NO_ANSWER)
