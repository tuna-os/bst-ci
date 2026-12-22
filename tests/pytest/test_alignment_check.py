"""Tests for scripts/alignment_check.py (offline: graph and artifact text in, report out)."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.append(str(ROOT))

import scripts.alignment_check as ac  # noqa: E402
import scripts.graph_plan as graph_plan  # noqa: E402


def record(name, deps=()):
    dep_list = "".join(f"\n- {d}" for d in deps) or "[]"
    return f"@@BSTCI@@{name}||buildable||k-{name}||{dep_list}||[]@@END@@"


GBM = "gnome-build-meta.bst:"
# Ohio's shape: an override (tuna/goa) under two GNOME elements, a patched
# junction element (oo7-pam) under a stack, and a project-only element.
GRAPH = "\n".join(
    [
        record(f"{GBM}sdk/gtk.bst"),
        record("tuna/goa.bst", [f"{GBM}sdk/gtk.bst"]),
        record(f"{GBM}core-deps/eds.bst", ["tuna/goa.bst"]),
        record(f"{GBM}core/control-center.bst", ["tuna/goa.bst", f"{GBM}core-deps/eds.bst"]),
        record(f"{GBM}core-deps/oo7-pam.bst", [f"{GBM}sdk/gtk.bst"]),
        record(f"{GBM}core.bst", [f"{GBM}core-deps/oo7-pam.bst", f"{GBM}core/control-center.bst"]),
        record("tuna/desktop.bst", [f"{GBM}core.bst"]),
    ]
)
ARTIFACTS = f"   available {GBM}sdk/gtk.bst\n"
TIMES = {
    f"{GBM}core-deps/eds.bst": [300],
    f"{GBM}core/control-center.bst": [240],
    f"{GBM}core-deps/oo7-pam.bst": [60],
    f"{GBM}core.bst": [60],
}


def _check():
    elements = graph_plan.parse_show(GRAPH)
    return ac.check(elements, graph_plan.read_availability(ARTIFACTS), TIMES)


def test_misses_are_traced_to_their_causes():
    r = _check()
    assert r["junction_elements"] == 5
    assert r["misses"] == 4
    by = {s["source"]: s for s in r["sources"]}
    # The override is behind eds, control-center and (through them) core.bst.
    assert sorted(by["tuna/goa.bst"]["elements"]) == sorted(
        [f"{GBM}core-deps/eds.bst", f"{GBM}core/control-center.bst", f"{GBM}core.bst"]
    )
    assert by["tuna/goa.bst"]["elements"] == [
        f"{GBM}core-deps/eds.bst",
        f"{GBM}core/control-center.bst",
        f"{GBM}core.bst",
    ]
    assert by["tuna/goa.bst"]["kind"] == "project element"
    assert by["tuna/goa.bst"]["minutes"] == 10  # eds 5 + control-center 4 + core 1
    # A patched element with no uncached dependency is its own cause.
    assert by[f"{GBM}core-deps/oo7-pam.bst"]["kind"] == "junction element"
    pam = by[f"{GBM}core-deps/oo7-pam.bst"]["elements"]
    assert sorted(pam) == [f"{GBM}core-deps/oo7-pam.bst", f"{GBM}core.bst"]
    # Project elements that no junction element needs are not causes.
    assert "tuna/desktop.bst" not in by
    assert r["sources"][0]["source"] == "tuna/goa.bst"


def test_aligned_graph_reports_nothing_to_rebuild():
    elements = graph_plan.parse_show(GRAPH)
    everything = "".join(f"   available {e.name}\n" for e in elements if ac.is_junction(e.name))
    r = ac.check(elements, graph_plan.read_availability(everything), TIMES)
    assert r["misses"] == 0
    assert "Nothing from freedesktop-sdk or gnome-build-meta is rebuilt" in ac.markdown(r)


def test_alignment_minutes_round_to_one_decimal_with_or_without_timings():
    name = f"{GBM}core-deps/oo7-pam.bst"
    (element,) = graph_plan.parse_show(record(name))

    estimated = ac.check([element], {}, {name: [100]})
    unknown = ac.check([element], {}, {})

    assert estimated["minutes"] == 1.7
    assert estimated["sources"][0]["minutes"] == 1.7
    assert unknown["minutes"] == 1.0
    assert unknown["sources"][0]["minutes"] == 1.0


def test_missing_element_timing_uses_the_median_known_timing():
    known = f"{GBM}core-deps/known.bst"
    unknown = f"{GBM}core-deps/unknown.bst"
    elements = graph_plan.parse_show("\n".join([record(known), record(unknown)]))

    result = ac.check(elements, {}, {known: [100]})
    by_source = {row["source"]: row for row in result["sources"]}

    assert by_source[known]["minutes"] == 1.7
    assert by_source[unknown]["minutes"] == 1.7


def test_available_dependency_does_not_hide_a_later_missing_dependency():
    available = f"{GBM}sdk/gtk.bst"
    missing = f"{GBM}core-deps/eds.bst"
    parent = f"{GBM}core.bst"
    elements = graph_plan.parse_show(
        "\n".join([record(available), record(missing), record(parent, [available, missing])])
    )

    result = ac.check(elements, {available: True}, {})

    by_source = {row["source"]: row for row in result["sources"]}
    assert sorted(by_source[missing]["elements"]) == sorted([missing, parent])


def test_project_element_remains_the_cause_of_a_junction_miss():
    missing = f"{GBM}core-deps/eds.bst"
    project = "tuna/override.bst"
    parent = f"{GBM}core.bst"
    elements = graph_plan.parse_show(
        "\n".join([record(missing), record(project, [missing]), record(parent, [project])])
    )

    result = ac.check(elements, {}, {})

    by_source = {row["source"]: row for row in result["sources"]}
    assert by_source[project]["elements"] == [parent]


def test_allow_list_marks_causes_and_fatal_fails_only_on_new_ones(tmp_path, capsys):
    show = tmp_path / "show.txt"
    show.write_text(GRAPH)
    artifacts = tmp_path / "artifacts.txt"
    artifacts.write_text(ARTIFACTS)
    allow = tmp_path / "allow.txt"
    allow.write_text("# Matrix provider: needed by Tuna\ntuna/*\n")
    out = tmp_path / "result.json"
    args = ["--show", str(show), "--artifacts", str(artifacts), "--allow", str(allow), "--json", str(out)]
    assert ac.main([*args, "--fatal"]) == 2
    data = json.loads(out.read_text())
    assert data["new_causes"] == [f"{GBM}core-deps/oo7-pam.bst"]
    text = capsys.readouterr().out
    assert "| `tuna/goa.bst` | accepted |" in text
    assert "**new**" in text
    allow.write_text("tuna/*\ngnome-build-meta.bst:core-deps/oo7-pam.bst  # Ohio's PAM fix\n")
    assert ac.main([*args, "--fatal"]) == 0
    # Without --fatal the report never fails.
    allow.write_text("")
    assert ac.main(args) == 0


def test_read_allow_handles_missing_file_and_splits_inline_comments(tmp_path):
    allow = tmp_path / "allow.txt"
    allow.write_text("  # comment\nfirst#middle#last\nsecond/*  # another comment\n")

    assert ac.read_allow(None) == []
    assert ac.read_allow(allow) == ["first", "second/*"]


def test_an_evicted_element_is_not_a_cause_and_does_not_hide_one(tmp_path, capsys):
    """A cache lists gtk's key but lost its content. gtk is aligned; the patched
    oo7-pam above it, whose key no cache lists, is still a new cause."""
    gtk = f"{GBM}sdk/gtk.bst"
    pam = f"{GBM}core-deps/oo7-pam.bst"
    show, artifacts, evicted, out = (tmp_path / n for n in ("show", "artifacts", "evicted", "out.json"))
    show.write_text(GRAPH)
    artifacts.write_text("")
    evicted.write_text(f"{gtk}\n")
    args = ["--show", str(show), "--artifacts", str(artifacts), "--json", str(out), "--fatal"]

    # Without the list, gtk takes the blame for everything above it.
    assert ac.main(args) == 2
    assert pam not in json.loads(out.read_text())["new_causes"]

    assert ac.main([*args, "--undeliverable", str(evicted)]) == 2
    r = json.loads(out.read_text())
    assert sorted(r["new_causes"]) == [pam, "tuna/goa.bst"]
    assert r["evicted"] == [gtk]
    assert "1 more elements are listed by a cache" in capsys.readouterr().out


def test_evictions_alone_do_not_fail_the_check(tmp_path, capsys):
    show, artifacts, evicted = (tmp_path / n for n in ("show", "artifacts", "evicted"))
    show.write_text(GRAPH)
    artifacts.write_text("")
    junction = [e.name for e in graph_plan.parse_show(GRAPH) if ac.is_junction(e.name)]
    evicted.write_text("\n".join(junction))
    args = ["--show", str(show), "--artifacts", str(artifacts), "--fatal", "--undeliverable", str(evicted)]
    assert ac.main(args) == 0
    text = capsys.readouterr().out
    assert "is rebuilt" not in text
    assert f"{len(junction)} more elements" in text


def test_a_missing_undeliverable_file_changes_nothing(tmp_path):
    assert ac.read_undeliverable(None) == frozenset()
    assert ac.read_undeliverable(tmp_path / "absent") == frozenset()
