"""Tests for scripts/core_overflow.py (core leftovers spread over jobs)."""

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import core_overflow as co  # noqa: E402
import graph_plan as g  # noqa: E402


def record(name, state="buildable", build=()):
    deps = "\n".join(f"- {d}" for d in build) if build else "[]"
    return f"{g.RECORD_START}{name}||{state}||{name}||{deps}||[]{g.RECORD_END}\n"


def show(*records):
    return "".join(records)


# base is cached (core built it); lib is a leftover two apps need; four apps.
RAW = show(
    record("base.bst", state="cached"),
    record("lib.bst", build=["base.bst"]),
    record("app1.bst", build=["lib.bst"]),
    record("app2.bst", build=["lib.bst"]),
    record("app3.bst", build=["base.bst"]),
    record("app4.bst", build=["base.bst"]),
)


def test_every_leftover_is_reached_once_and_cached_ones_never():
    split = co.shares(RAW, 2)
    named = [n for s in split for n in s]
    assert "base.bst" not in named
    assert len(named) == len(set(named))
    assert {"app1.bst", "app2.bst", "app3.bst", "app4.bst"} <= set(named)


def test_jobs_get_disjoint_work_when_they_can():
    split = co.shares(RAW, 4)
    assert len(split) == 4
    assert sum(1 for s in split if s) >= 2


def test_nothing_left_gives_empty_targets():
    raw = show(record("a.bst", state="cached"), record("b.bst", state="cached", build=["a.bst"]))
    assert co.shares(raw, 3) == [[], [], []]


def test_more_jobs_than_work_pads_with_empty():
    raw = show(record("a.bst"))
    assert co.shares(raw, 3) == [["a.bst"], [], []]


def test_main_prints_this_jobs_targets(tmp_path, capsys):
    path = tmp_path / "show.txt"
    path.write_text(RAW)
    split = co.shares(RAW, 2)
    for i in range(2):
        assert co.main([str(path), "2", str(i)]) == 0
        assert capsys.readouterr().out.strip() == " ".join(split[i])


def test_main_rejects_index_out_of_range(tmp_path):
    path = tmp_path / "show.txt"
    path.write_text(RAW)
    try:
        co.main([str(path), "2", "2"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("expected a usage error")
