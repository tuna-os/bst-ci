"""Seeded fuzz tests for scripts/lint_bst.py.

lint_bst.py parses element files from a caller's tree, including files in a
pull request. Whatever such a file holds, main() must not raise: it returns 0
or 1 and reports a bad file as an ERROR line, so the other files still get
checked.
"""

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import lint_bst  # noqa: E402

SEED = 20261227
CASES = 300
VALID = b"kind: manual\ndepends:\n- a.bst\n- filename: b.bst\n"


def _deep(rng):
    opener = rng.choice(["[", "{a: ", "- ", "[{a: "])
    return (opener * rng.choice([50_000, 100_000])).encode(), True


def _deep_closed(rng):
    n = rng.choice([50_000, 100_000])
    return ("kind: manual\nx: " + "[" * n + "]" * n + "\n").encode(), True


def _random_bytes(rng):
    return rng.randbytes(rng.randint(0, 2_000)), False


def _invalid_utf8(rng):
    junk = rng.choice([b"\xff\xfe", b"\xc3\x28", b"\xed\xa0\x80", b"\x80"])
    return b"kind: manual\nname: " + junk + b"\n", True


def _anchors(rng):
    n = rng.randint(1, 30)
    lines = ["kind: manual", "a0: &a0 [x, x]"]
    lines += [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, n)]
    lines.append(rng.choice([f"ref: *a{n - 1}", "ref: *missing", "ref: &s *a0"]))
    return "\n".join(lines).encode(), False


def _huge_scalar(rng):
    scalar = rng.choice(["x", "é", "1", "'"]) * rng.randint(100_000, 1_000_000)
    return f"kind: manual\nname: {scalar}\n".encode(), False


def _non_dict_top(rng):
    body = rng.choice(["", "- a.bst\n", "just a string\n", "42\n", "null\n", "[1, 2]\n", "---\n---\n"])
    return body.encode(), True


def _odd_kind(rng):
    kind = rng.choice(["[manual]", "{a: b}", "42", "true", "null", "''", "~", "1.5", "unknown-kind"])
    return f"kind: {kind}\n".encode(), kind not in ("unknown-kind", "''")


def _odd_depends(rng):
    key = rng.choice(sorted(lint_bst.DEPENDS_KEYS))
    value = rng.choice(["a.bst", "42", "{a: b}", "[1, 2]", "[[a.bst]]", "[{filename: 3}]",
                        "[{filename: [a.bst, 1]}]", "{(>): a.bst}", "{(>): [a.bst], (<): 3}",
                        "[null]", "[a.bst, {x: y}]"])
    return f"kind: manual\n{key}: {value}\n".encode(), True


def _valid_variant(rng):
    kind = rng.choice(sorted(lint_bst.KNOWN_KINDS))
    key = rng.choice(sorted(lint_bst.DEPENDS_KEYS))
    dep = rng.choice(["a.bst", "freedesktop-sdk.bst:components/c.bst"])
    return f"kind: {kind}\n{key}:\n- {dep}\n- filename: {dep}\n".encode(), False


GENERATORS = [_deep, _deep_closed, _random_bytes, _invalid_utf8, _anchors, _huge_scalar, _non_dict_top,
              _odd_kind, _odd_depends, _valid_variant]


def _lint(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(tmp_path)])
    code = lint_bst.main()
    return code, capsys.readouterr().out


def _error_lines(out, name):
    return [line for line in out.splitlines() if line.startswith("ERROR:") and name in line]


@pytest.mark.parametrize("case", range(CASES))
def test_main_survives_any_element_file(case, tmp_path, monkeypatch, capsys):
    rng = random.Random(f"{SEED}-{case}")
    generator = GENERATORS[case % len(GENERATORS)]
    body, must_error = generator(rng)
    (tmp_path / "fuzz.bst").write_bytes(body)
    # A valid file after the fuzzed one must still be checked.
    (tmp_path / "zz-valid.bst").write_bytes(VALID)

    code, out = _lint(tmp_path, monkeypatch, capsys)

    assert code in (0, 1)
    assert "2 files checked" in out
    assert not _error_lines(out, "zz-valid.bst")
    if must_error:
        assert code == 1
        assert _error_lines(out, "fuzz.bst"), out
    # An ERROR line and the exit status always agree.
    assert (code == 1) == bool(_error_lines(out, "fuzz.bst"))


def test_deep_nesting_is_invalid_yaml_not_a_crash(tmp_path):
    path = tmp_path / "a.bst"
    path.write_text("[" * 100_000)
    errors, warnings = [], []
    lint_bst.lint_file(path, lint_bst.load_yaml(path), errors, warnings)
    assert len(errors) == 1
    assert "invalid YAML" in errors[0]


def test_memory_error_is_invalid_yaml(tmp_path, monkeypatch):
    def boom(_stream):
        raise MemoryError

    monkeypatch.setattr(lint_bst.yaml, "safe_load", boom)
    path = tmp_path / "a.bst"
    path.write_text("kind: manual\n")
    errors, warnings = [], []
    lint_bst.lint_file(path, lint_bst.load_yaml(path), errors, warnings)
    assert len(errors) == 1
    assert "invalid YAML" in errors[0]
