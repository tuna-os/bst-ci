"""Seeded fuzz tests for scripts/lint_bst.py.

lint_bst.py parses element files from a caller's tree, including files in a
pull request. Whatever such a file holds, main() must not raise: it returns 0
or 1 and reports a bad file as an ERROR line, so the other files still get
checked.
"""

import random
import signal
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
    """A chain of aliases whose expanded form doubles at each level."""
    n = rng.randint(1, 30)
    lines = ["kind: manual", "a0: &a0 [x, x]"]
    lines += [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, n)]
    lines.append(rng.choice(["ref: *missing", "ref: &s *a0", f"ref: *a{n - 1}"]))
    return "\n".join(lines).encode(), "missing" in lines[-1]


def _bomb_lines(levels):
    return ["a0: &a0 [x, x]"] + [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, levels)]


def _anchor_bomb(rng):
    """The alias chain sits under a key lint_bst reads, so a repr of it would grow as 2^n."""
    top = f"*a{rng.randint(30, 60) - 1}"
    n = int(top[2:]) + 1
    key = rng.choice(sorted(lint_bst.DEPENDS_KEYS))
    tail = rng.choice([
        f"kind: {top}",
        f"kind: manual\n{key}: {top}",
        f"kind: manual\n{key}: [{top}]",
        f"kind: manual\n{key}: {{(>): [{top}]}}",
        f"kind: manual\n{key}: [{{filename: {top}}}]",
    ])
    return "\n".join(_bomb_lines(n) + [tail]).encode(), True


def _recursive_alias(rng):
    """An anchor that contains itself."""
    body = rng.choice([
        "kind: &k [*k]",
        "kind: manual\ndepends: &d [*d]",
        "kind: manual\ndepends: &d [{filename: *d}]",
    ])
    return body.encode(), True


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


GENERATORS = [_deep, _deep_closed, _random_bytes, _invalid_utf8, _anchors, _anchor_bomb, _recursive_alias,
              _huge_scalar, _non_dict_top, _odd_kind, _odd_depends, _valid_variant]


@pytest.fixture(autouse=True)
def _time_limit():
    """Fail a test that hangs (an unbounded message format) instead of stalling the run."""
    def expired(signum, frame):
        raise TimeoutError("lint_bst did not finish in 10 s")

    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, 10)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, old)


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


@pytest.mark.parametrize("where", ["depends", "kind"])
def test_error_message_stays_short_for_an_alias_bomb(where, tmp_path):
    path = tmp_path / "a.bst"
    tail = "kind: manual\ndepends: [*a39]" if where == "depends" else "kind: *a39"
    path.write_text("\n".join(_bomb_lines(40) + [tail]))
    errors, warnings = [], []
    lint_bst.lint_file(path, lint_bst.load_yaml(path), errors, warnings)
    assert len(errors) == 1
    assert len(errors[0]) < 1_000


def test_long_names_are_cut_in_messages(tmp_path):
    path = tmp_path / "a.bst"
    path.write_text(f"kind: {'k' * 500_000}\ndepends: [{{filename: [{'d' * 500_000}, 1]}}]\n")
    errors, warnings = [], []
    lint_bst.lint_file(path, lint_bst.load_yaml(path), errors, warnings)
    assert len(errors) == 1
    assert len(errors[0]) < 1_000
    assert len(warnings) == 1
    assert len(warnings[0]) < 1_000


def test_long_junction_name_is_cut_in_unconfirmed_warning(tmp_path, monkeypatch, capsys):
    new = tmp_path / "a.bst"
    new.write_text(f"kind: manual\ndepends: [j.bst:{'x' * 500_000}]\n")
    monkeypatch.setattr(sys, "argv", ["lint_bst.py", str(tmp_path), "--check-new", str(new)])
    assert lint_bst.main() == 0
    warning = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("WARNING:"))
    assert len(warning) < 1_000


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
