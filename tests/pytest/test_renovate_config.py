"""The Renovate rules this repository adds to the shared preset."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_bst2_image_is_held_with_a_reason():
    """The bst2 references have no tag, so Renovate follows `latest`, which
    can move to another BuildStream minor version (tuna-os/bst-ci#294)."""
    workflow = (ROOT / ".github/workflows/multirunner-build.yml").read_text()
    image = re.search(r"default: '([^'@]+/bst2)@sha256:", workflow)[1]
    rules = json.loads((ROOT / "renovate.json").read_text()).get("packageRules", [])
    held = [r for r in rules if r.get("matchPackageNames") == [image]]
    assert len(held) == 1
    assert held[0]["enabled"] is False
    assert "BuildStream 2.8" in held[0]["description"]
