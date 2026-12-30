"""Homelab settings: a bad private file, the token's repr, scene wildcards."""

import pytest

from homelab.actions import ActionRule, authorize, parse_rules
from homelab.config import HomelabConfig


def _from_bytes(tmp_path, raw: bytes) -> HomelabConfig:
    path = tmp_path / "ha-local.yaml"
    path.write_bytes(raw)
    return HomelabConfig.from_block(
        {
            "home_assistant": {
                "url": "http://192.0.2.5",
                "token": "t",
                "local_file": str(path),
                "ignore_entities": ["sensor.noisy"],
            }
        }
    )


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"ignore_entities: [sensor.caf\xe9]\n", "local_file is not UTF-8 text"),
        (b"ignore_entities: [2026-13-45]\n", "local_file is not valid YAML"),
    ],
    ids=["encoding", "impossible date"],
)
def test_an_unparseable_local_file_is_discarded_not_raised(tmp_path, raw, reason):
    """Raised, it would stop the whole service from starting."""
    cfg = _from_bytes(tmp_path, raw)
    assert cfg.local_error == reason
    assert cfg.watch.ignore_entities == ("sensor.noisy",)
    assert cfg.configured == {"ha"}


def test_repr_hides_the_token():
    cfg = HomelabConfig(ha_url="http://192.0.2.5", ha_token="made-up-secret")
    assert "made-up-secret" not in repr(cfg)
    assert cfg != HomelabConfig(ha_url="http://192.0.2.5", ha_token="another")


def test_scenes_need_exact_ids():
    """A scene can hold locks and covers, which are never allowed directly."""
    with pytest.raises(ValueError, match="exact entity ids"):
        parse_rules([{"service": "scene.turn_on", "entities": ["scene.*"]}])
    forced = (ActionRule("scene.turn_on", ("scene.*",)),)
    assert authorize(forced, "scene.turn_on", "scene.made_up")
    exact = parse_rules([{"service": "scene.turn_on", "entities": ["scene.made_up"]}])
    assert authorize(exact, "scene.turn_on", "scene.made_up") is None
