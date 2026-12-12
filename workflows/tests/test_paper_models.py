"""paper.models: profile block parsing, validation and the rule hash."""

import copy
from decimal import Decimal
from fractions import Fraction

import pytest

from paper import models
from paper.models import PaperError

CRYPTO = {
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
ETF = {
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
BLOCK = {
    "start_cash": 50,
    "fee_bps": 10,
    "slippage_bps": 5,
    "stable_assets": ["USDC"],
    "sleeves": [CRYPTO, ETF],
}


def _block(**over):
    b = copy.deepcopy(BLOCK)
    b.update(over)
    return b


def test_parse_valid_block():
    cfg = models.parse_config(_block())
    assert cfg.start_cash_cents == 5000
    assert cfg.cost_bps == 15
    crypto, etf = cfg.sleeves
    assert crypto.weights("risk_on") == {"BTC": Fraction(2, 3), "ETH": Fraction(1, 3)}
    assert crypto.universe == ("BTC", "ETH", "USDC")
    assert etf.universe == ("AGG", "BIL", "SPY")
    assert crypto.track.startswith("crypto-trend@")
    assert crypto.benchmark_track.startswith("crypto-trend-bh@")
    assert len(crypto.rule_hash) == 64


def test_none_block_is_none():
    assert models.parse_config(None) is None


@pytest.mark.parametrize(
    "mutate,needle",
    [
        (lambda b: b.update(start_cash=0), "start_cash"),
        (lambda b: b.update(fee_bps=501), "fee_bps"),
        (lambda b: b.update(slippage_bps="5"), "slippage_bps"),
        (lambda b: b.update(sleeves=[]), "sleeves"),
        (lambda b: b["sleeves"][0].update(rule="magic"), "rule"),
        (lambda b: b["sleeves"][0].update(source="yahoo"), "source"),
        (lambda b: b["sleeves"][0].update(name="Bad Name"), "name"),
        (lambda b: b["sleeves"][0].update(risk_on={"BTC": "1/2"}), "sum to 1"),
        (
            lambda b: b["sleeves"][0].update(risk_on={"BTC": 0.5, "ETH": 0.5}),
            "fraction",
        ),
        (lambda b: b["sleeves"][0].update(risk_on={"DOGE": "1"}), "kraken"),
        (lambda b: b["sleeves"][0].update(sma_bars=1), "sma_bars"),
        (lambda b: b["sleeves"][1].update(lookback_months=0), "lookback_months"),
        (lambda b: b["sleeves"][1].update(trigger="weekly"), "trigger"),
        (lambda b: b["sleeves"][1].update(risky="spy"), "ticker"),
        (lambda b: b["sleeves"][1].update(extra=1), "unknown"),
        (lambda b: b["sleeves"].append(copy.deepcopy(CRYPTO)), "unique"),
    ],
)
def test_invalid_blocks_fail(mutate, needle):
    b = _block()
    mutate(b)
    with pytest.raises(PaperError, match=needle):
        models.parse_config(b)


def test_rule_hash_changes_with_anything_that_moves_results():
    base = models.parse_config(_block()).sleeves[0].rule_hash
    for over in ({"fee_bps": 11}, {"slippage_bps": 6}, {"start_cash": 51}):
        assert models.parse_config(_block(**over)).sleeves[0].rule_hash != base
    b = _block()
    b["sleeves"][0]["sma_bars"] = 21
    assert models.parse_config(b).sleeves[0].rule_hash != base


def test_rule_hash_ignores_equivalent_spellings():
    base = models.parse_config(_block()).sleeves[0].rule_hash
    b = _block()
    b["sleeves"][0]["risk_off"] = {"USDC": 1}
    b["sleeves"][0]["risk_on"] = {"ETH": "2/6", "BTC": "4/6"}
    assert models.parse_config(b).sleeves[0].rule_hash == base


def test_canonical_json_rejects_floats():
    assert models.canonical_json({"b": Decimal("1.50"), "a": 1}) == '{"a":1,"b":"1.50"}'
    with pytest.raises(PaperError, match="float"):
        models.canonical_json({"x": [1.5]})


def test_stable_asset_must_be_declared_by_the_profile():
    with pytest.raises(models.PaperError, match="not a kraken asset"):
        models.parse_config(_block(stable_assets=[]))
    cfg = models.parse_config(_block())
    assert cfg is not None and cfg.stable_assets == frozenset({"USDC"})


def test_stable_assets_are_covered_by_the_rule_hash():
    a = models.parse_config(_block())
    b = models.parse_config(_block(stable_assets=["USDC", "DAI"]))
    assert a is not None and b is not None
    assert a.sleeves[0].rule_hash != b.sleeves[0].rule_hash


def test_stable_assets_must_be_tickers():
    with pytest.raises(models.PaperError, match="stable_assets"):
        models.parse_config(_block(stable_assets=["usd coin"]))


# ─── validation never leaks a raw exception ─────────────────────────


@pytest.mark.parametrize("junk", [["x"], {"a": 1}, None, -5, 1.5, True, "", "1/0"])
@pytest.mark.parametrize("sleeve", [0, 1])
def test_any_bad_sleeve_value_is_a_paper_error(sleeve, junk):
    for key in (CRYPTO, ETF)[sleeve]:
        block = _block()
        block["sleeves"][sleeve][key] = junk
        with pytest.raises(PaperError):
            models.parse_config(block)
        for weight_key in ("risk_on", "risk_off", "benchmark"):
            if key != weight_key:
                continue
            block = _block()
            asset = next(iter(block["sleeves"][sleeve][key]))
            block["sleeves"][sleeve][key] = {asset: junk}
            with pytest.raises(PaperError):
                models.parse_config(block)


def test_non_string_keys_are_a_paper_error():
    block = _block()
    block["sleeves"][0][5] = "x"
    with pytest.raises(PaperError, match="unknown keys"):
        models.parse_config(block)
    with pytest.raises(PaperError, match="unknown keys"):
        models.parse_config({**_block(), 5: 1, "x": 2})


def test_name_may_not_look_like_a_benchmark_track():
    """Reviews hide "-bh@" tracks, so such a sleeve would never be reported."""
    block = _block()
    block["sleeves"][0]["name"] = "crypto-bh"
    with pytest.raises(PaperError, match="-bh"):
        models.parse_config(block)


def test_a_stable_asset_needs_the_kraken_source():
    """Only the Kraken fetcher prices it at 1.00, as the register event says."""
    block = _block(stable_assets=["USDC", "BIL"])
    with pytest.raises(PaperError, match="BIL"):
        models.parse_config(block)


@pytest.mark.parametrize("version", ["FILL_MODEL_VERSION", "RULE_ENGINE_VERSION"])
def test_code_versions_are_part_of_the_rule_hash(monkeypatch, version):
    before = [s.rule_hash for s in models.parse_config(_block()).sleeves]
    monkeypatch.setattr(models, version, 99)
    after = [s.rule_hash for s in models.parse_config(_block()).sleeves]
    assert not set(before) & set(after)
