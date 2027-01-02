"""Seeded fuzz test for source_fields() in scripts/follow_junctions.py.

The text is another project's junction element, so it is untrusted. The parser
returns a (match, fields) pair with `ref` present or raises FollowError.
"""

import contextlib
import importlib.util
import random
import re
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[2] / "scripts/follow_junctions.py"
spec = importlib.util.spec_from_file_location("follow_junctions", SCRIPT)
fj = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fj
spec.loader.exec_module(fj)

SEED = 20270102
CASES = 2000

FRAGMENTS = [
    "kind: junction", "sources:", "- kind: git_repo", "- kind: git", "- kind: patch_queue",
    "  url: gitlab:freedesktop-sdk/freedesktop-sdk.git", "  track: main*", "  ref: abc123-0-gdeadbeef",
    "  ref:", "  ref", "ref: top-level", "\tref: tabbed", "    ref: deep", "  url: a:b:c", "  track:",
    "  path: patches/x", "config:", "  options:", "    target_arch: '%{arch}'", "# comment", "",
    " ", "\t", "  : ", "::", "  ref: a: b", "- kind: git_repo   ", "  - kind: git_repo", "\x00",
    "\u00a0ref: nbsp", "\ufeff- kind: git", "ünï: コード", "\u2028", "- kind: git_repo\r", "  ref: crlf\r",
]
SEPARATORS = ["\n", "\r\n", "\r", "\n\n", "", "\n\t", "\n  "]


def _text(rng):
    parts = []
    for _ in range(rng.randint(0, 25)):
        parts.append(rng.choice(FRAGMENTS))
        parts.append(rng.choice(SEPARATORS))
    text = "".join(parts)
    if rng.random() < 0.2:
        text = text[: rng.randint(0, len(text))]
    return text


def test_source_fields_returns_a_ref_or_raises_follow_error():
    rng = random.Random(SEED)
    for _ in range(CASES):
        text = _text(rng)
        try:
            match, fields = fj.source_fields(text, "elements/x.bst")
        except fj.FollowError:
            continue
        assert isinstance(match, re.Match), repr(text)
        assert "ref" in fields, repr(text)
        assert set(fields) <= {"ref", "track", "url"}, repr(text)


def test_source_fields_survives_long_and_pathological_input():
    texts = [
        "- kind: git\n" + "  \n" * 50_000,
        "\t" * 20_000 + "- kind: git_repo\n",
        "- kind: git\n" + " x\n" * 20_000,
    ]
    for text in texts:
        with contextlib.suppress(fj.FollowError):
            fj.source_fields(text, "elements/x.bst")
