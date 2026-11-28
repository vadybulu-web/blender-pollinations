import os

import profiles

CFG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config")


def test_mini_yaml_matches_pyyaml():
    import yaml
    for name in ("render_profiles.yaml", "product_config.yaml"):
        text = open(os.path.join(CFG, name), encoding="utf-8").read()
        assert profiles.mini_yaml(text) == yaml.safe_load(text)


def test_load_profile_and_product():
    p = profiles.load_profile("fast", CFG)
    assert p["width"] == 512 and p["engine"] == "CYCLES" and "/" in p["model"]
    prod = profiles.load_product("anime", CFG)
    assert prod["prompt_prefix"].startswith("Anime")
    assert profiles.load_product("", CFG)["negative_prompt"]


def test_unknown_names():
    import pytest
    with pytest.raises(KeyError):
        profiles.load_profile("nope", CFG)
    with pytest.raises(KeyError):
        profiles.load_product("nope", CFG)
