"""Seeded fuzz tests for the bst output parsers in scripts/graph_plan.py.

The parsers read any text without an error, so there is no controlled
exception: whatever one raises fails the test.
"""

import random
import re
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[2]))

import scripts.graph_plan as g

SEED = 20261223
CASES = 400

STATES = ["cached", "buildable", "waiting", "fetch needed", "no reference", "junction", "failed"]
STATUSES = {"available": True, "cached": True, "not cached": False, "failed": False}
STRAY = ["", "plugin noise", "name=PK;  \\", "a||b", "||", "||||||||", "- stray.bst", "[]", "\ufeff", "\x00",
         "available", "cached a.bst extra", "not cached", "available noext", "\u2028", "\ud800"]
FRAGMENTS = [*STRAY, "|", "\r\n", "\r", "\n", "\n- ", "- ''", "'", '"', "\u00a0",
             g.RECORD_START, g.RECORD_END]


def _name(rng):
    stem = rng.choice(["core/glibc", "freedesktop-sdk.bst:components/c", "ünï/コード", "🐟", "a-b_c.d",
                       "x" * rng.randint(1, 20_000)])
    return f"{stem}{rng.randrange(1000)}.bst"


def _dep_list(rng, deps):
    if not deps:
        return rng.choice(["[]", ""])
    quote = rng.choice(["", "'", '"'])
    return "\n" * rng.randint(0, 1) + "\n".join(f"- {quote}{d}{quote}" for d in deps)


def _fields(rng):
    """A usable record's five fields, and the Element they describe.

    A blank state or key is usable: the element has to stay in the plan.
    """
    build, runtime = ([_name(rng) for _ in range(rng.randint(0, 4))] for _ in range(2))
    name, state, key = _name(rng), rng.choice([*STATES, ""]), rng.choice([rng.randbytes(32).hex(), ""])
    element = g.Element(name=name, state=state, key=key, deps=list(dict.fromkeys(build + runtime)))
    return [name, state, key, _dep_list(rng, build), _dep_list(rng, runtime)], element


def _record(fields):
    return g.RECORD_START + "||".join(fields) + g.RECORD_END


def _mutated_fields(rng, fields):
    fields = list(fields)
    position = rng.randrange(len(fields))
    operation = rng.choice(("blank", "drop", "duplicate", "replace"))
    if operation == "blank":
        fields[position] = rng.choice(["", " ", "\r\n", "\u00a0"])
    elif operation == "drop":
        del fields[position]
    elif operation == "duplicate":
        fields.insert(position, fields[position])
    else:
        fields[position] = rng.choice(FRAGMENTS)
    return fields


def _mutated_text(rng, text):
    for _ in range(rng.randint(0, 4)):
        start = rng.randint(0, len(text))
        end = start + rng.choice([0, 0, 1, rng.randint(0, 50)])
        text = text[:start] + rng.choice([*FRAGMENTS, chr(rng.randrange(0x3000))]) + text[end:]
    return text


def _joined(rng, items):
    """Items on their own lines, between stray lines, with LF or CRLF."""
    lines = []
    for item in items:
        lines += rng.choices(STRAY, k=rng.randint(0, 2))
        lines.append(item)
    text = "\n".join(lines)
    return text.replace("\n", "\r\n") if rng.random() < 0.3 else text


def _check_deps(deps):
    assert all(isinstance(d, str) and d for d in deps)


@pytest.mark.parametrize("case", range(CASES))
def test_parse_show_reports_every_incomplete_record(case, capsys):
    rng = random.Random(f"show:{SEED}:{case}")
    records = [_fields(rng)[0] for _ in range(rng.randint(1, 5))]
    records = [_mutated_fields(rng, r) if rng.random() < 0.5 else r for r in records]
    raw = _mutated_text(rng, _joined(rng, map(_record, records)))

    elements = g.parse_show(raw)
    out, err = capsys.readouterr()

    for e in elements:
        assert isinstance(e.name, str) and e.name.strip(), e
        assert isinstance(e.state, str) and isinstance(e.key, str), e
        # An element without dependencies has an empty list here.
        assert isinstance(e.deps, list)
        _check_deps(e.deps)
    # Each framed record is a complete element or has one line on stderr.
    framed = re.findall(f"{g.RECORD_START}.*?{g.RECORD_END}", raw, re.S)
    complete = [e for e in elements if e.state and e.key]
    assert out == ""
    assert len(complete) + err.count("\n") == len(framed)


@pytest.mark.parametrize("case", range(CASES))
def test_parse_show_keeps_every_usable_record(case):
    rng = random.Random(f"show-valid:{SEED}:{case}")
    generated = [_fields(rng) for _ in range(rng.randint(0, 5))]
    raw = _joined(rng, [_record(fields) for fields, _ in generated])
    assert g.parse_show(raw) == [element for _, element in generated]


@pytest.mark.parametrize("case", range(CASES))
def test_parse_dep_list_returns_only_strings(case):
    rng = random.Random(f"deps:{SEED}:{case}")
    text = _joined(rng, [_dep_list(rng, [_name(rng) for _ in range(rng.randint(0, 4))])])
    _check_deps(g._parse_dep_list(_mutated_text(rng, text)))


@pytest.mark.parametrize("case", range(CASES))
def test_read_availability_returns_only_bst_names(case):
    rng = random.Random(f"artifact:{SEED}:{case}")
    expected = {_name(rng): rng.choice(list(STATUSES)) for _ in range(rng.randint(0, 6))}
    text = _joined(rng, [f"{status:>{rng.randint(0, 12)}} {name}" for name, status in expected.items()])
    assert g.read_availability(text) == {name: STATUSES[status] for name, status in expected.items()}

    for name, available in g.read_availability(_mutated_text(rng, text)).items():
        assert name.endswith(".bst")
        assert isinstance(available, bool)
