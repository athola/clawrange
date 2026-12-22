"""Shared error contract and test isolation guards."""

import os

import httpx
import pytest

import errors
from errors import describe, http_reason


def test_upstream_error_is_runtime_error():
    exc = errors.UpstreamError("reddit 503")
    assert isinstance(exc, RuntimeError)
    assert str(exc) == "reddit 503"


def test_heartbeat_seen_path_is_isolated_from_live_data():
    path = os.environ["HEARTBEAT_SEEN_PATH"]
    assert not path.startswith("/data/")


# ─── naming a failure ───────────────────────────────────────────────

URL = "https://api.example.test/v1?token=s3cret"


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", URL)
    return httpx.HTTPStatusError(
        f"{code} for url {URL}",
        request=request,
        response=httpx.Response(code, request=request),
    )


@pytest.mark.parametrize(
    ("exc", "text"),
    [
        (httpx.ConnectError(""), "ConnectError"),
        (httpx.ReadTimeout("  "), "ReadTimeout"),
        (httpx.ConnectError("refused"), "ConnectError: refused"),
        (KeyError("data"), "KeyError: 'data'"),
    ],
)
def test_describe_always_names_the_type(exc, text):
    assert describe(exc) == text


@pytest.mark.parametrize(
    ("exc", "text"),
    [
        (httpx.ReadTimeout(""), "timed out"),
        (_status_error(503), "HTTP 503"),
        (httpx.ConnectError("certificate verify failed"), "TLS verification failed"),
        (httpx.ConnectError(""), "connection failed"),
        (ValueError("bad"), "response was not valid JSON"),
        (httpx.ReadError(URL), "request failed (ReadError)"),
    ],
)
def test_http_reason_is_short_and_url_free(exc, text):
    assert http_reason(exc) == text
