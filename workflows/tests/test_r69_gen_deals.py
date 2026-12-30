"""Deal scanner: whole-word matching, red flags, and outages that show."""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml

import deal_sources
import deals

PROFILE = Path(__file__).resolve().parents[2] / "config/profiles/marketing/profile.yaml"
TARGETS = deals.load_targets(yaml.safe_load(PROFILE.read_text())["homelab_deals"])


def _listing(title: str, price: float = 1500.0) -> deals.Listing:
    return deals.Listing("eBay", title, title, "https://e.test/1", price, 0, "Used", 50)


def _match(title: str) -> str | None:
    target = deals.match_target(_listing(title), TARGETS)
    return target.name if target else None


@pytest.mark.parametrize(
    ("title", "name"),
    [
        # "ada" inside another word is not the Ada generation.
        ("NVIDIA RTX A6000 48GB GDDR6 with power adapter", "RTX A6000 48GB"),
        ("NVIDIA RTX A6000 48GB GDDR6 ships from Canada", "RTX A6000 48GB"),
        ("NVIDIA RTX 6000 Ada 48GB", "RTX 6000 Ada 48GB"),
        ("PNY RTX6000ADA 48GB", "RTX 6000 Ada 48GB"),
        # "l4" in "Dell 4000", and the excluded "m1" in "RAM 1TB".
        ("Nvidia Quadro Dell 4000 workstation card", None),
        ("Apple Mac Studio M2 Ultra 192GB RAM 1TB SSD", "Mac Studio Ultra"),
        ("Apple Mac Studio M1 Ultra 128GB", None),
        ("NVIDIA L40S 48GB", "L40S 48GB"),
    ],
)
def test_words_match_whole(title, name):
    assert _match(title) == name


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Minisforum MS01 i9", "Minisforum MS-01"),
        ("GeForce RTX3090 24GB FE", "RTX 3090 24GB"),
        ("GeForce RTX 3090Ti 24GB", "RTX 3090 Ti 24GB"),
        ("PNY RTXA6000 48GB", "RTX A6000 48GB"),
        ("Dell R740xd 2x Gold 6148", "Dell PowerEdge R740"),
        ("Supermicro SYS-4028GR-TR", "Supermicro 4028GR GPU server"),
        ("Sapphire 7900XTX 24GB", "RX 7900 XTX 24GB"),
        ("Tesla V100-SXM2-16GB", "Tesla V100 SXM2 16GB"),
    ],
)
def test_joined_spellings_still_match(title, name):
    assert _match(title) == name


@pytest.mark.parametrize(
    "title",
    ["RTX 3090 GPU brackets", "RTX 3090 docking station", "RTX 3090 Water-Block"],
)
def test_longer_exclusions_still_match_inside_words(title):
    assert _match(title) is None


def test_unlocked_is_not_locked():
    r740 = next(t for t in TARGETS if "R740" in t.name)
    assert deals.red_flags(_listing("Dell R740 iDRAC unlocked", 400), r740) == []
    assert deals.red_flags(_listing("Dell R740 BIOS-locked", 400), r740) == ["locked"]


def test_has_issues_is_still_flagged():
    """It used to be caught by accident, as "as is" inside "has issues"."""
    r740 = next(t for t in TARGETS if "R740" in t.name)
    assert deals.red_flags(_listing("Dell R740, has issues", 400), r740)


def _report(found, synthesis):
    return deals.render_report(found, [], [], synthesis, datetime.now(UTC))


def test_missing_buy_read_is_said():
    listing = _listing("Dell R740", 400)
    deal = deals.classify(listing, deals.match_target(listing, TARGETS), None)
    assert "Buy read* unavailable" in _report([deal], None)
    assert "unavailable" not in _report([deal], "BUY D1: cheap")
    assert "unavailable" not in _report([], None)


@pytest.mark.asyncio
async def test_partial_slickdeals_failure_reaches_the_report(monkeypatch):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(200, text="<rss><channel></channel></rss>")
        return httpx.Response(503)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        deal_sources.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    _, [status] = await deal_sources.gather(TARGETS[:3], {"slickdeals": {}}, pace=0)
    assert status.ok is True
    assert "(2/3 targets failed)" in status.detail
