"""Tests for scripts/graph_plan.py (dependency-aware planning, bst-ci#142)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))
import graph_plan as g  # noqa: E402


def record(name, state="buildable", key=None, build=(), runtime=()):
    def deps(items):
        return "\n".join(f"- {d}" for d in items) if items else "[]"
    return (
        f"{g.RECORD_START}{name}||{state}||{key or name.replace('/', '_')}"
        f"||{deps(build)}||{deps(runtime)}{g.RECORD_END}\n"
    )


def graph(*records):
    return g.parse_show("".join(records))


class TestParseShow:
    def test_multiline_dep_lists_and_noise(self):
        raw = (
            "plugin noise line\n"
            + record("a.bst")
            + "name=PK;  \\\n"
            + record("b.bst", build=["a.bst", "junction.bst:c.bst"], runtime=["a.bst"])
        )
        els = g.parse_show(raw)
        assert [e.name for e in els] == ["a.bst", "b.bst"]
        assert els[1].deps == ["a.bst", "junction.bst:c.bst"]
        assert els[0].deps == []

    def test_cached_state(self):
        (e,) = graph(record("a.bst", state="cached"))
        assert e.cached

    def test_malformed_record_skipped(self):
        raw = f"{g.RECORD_START}only||two{g.RECORD_END}" + record("a.bst")
        assert [e.name for e in g.parse_show(raw)] == ["a.bst"]


# base <- lib1 <- app1
# base <- lib2 <- app2
#      cached <- app3 (cached dep has an uncached runtime dep: base)
DIAMOND = (
    record("base.bst"),
    record("cached.bst", state="cached", runtime=["base.bst"]),
    record("lib1.bst", build=["base.bst"]),
    record("lib2.bst", build=["base.bst"]),
    record("app1.bst", build=["lib1.bst"]),
    record("app2.bst", build=["lib2.bst"]),
    record("app3.bst", build=["cached.bst"]),
    record("oci/final.bst", build=["app1.bst", "app2.bst", "app3.bst"]),
)


class TestClosures:
    def test_walks_through_cached_elements(self):
        c = g.uncached_closures(graph(*DIAMOND))
        assert c["app3.bst"] == {"app3.bst", "base.bst"}
        assert c["app1.bst"] == {"app1.bst", "lib1.bst", "base.bst"}
        assert "cached.bst" not in c

    def test_waves_follow_longest_path(self):
        waves = g.compute_waves(graph(*DIAMOND), exclude={"oci/final.bst"})
        assert waves == [["base.bst"], ["lib1.bst", "lib2.bst", "app3.bst"], ["app1.bst", "app2.bst"]]


class TestPlanGraph:
    def test_single_ownership(self):
        els = graph(*DIAMOND)
        plan = g.plan_graph(els, 3, exclude={"oci/final.bst"})
        owned = plan.core + [n for j in plan.jobs for n in j]
        assert sorted(owned) == sorted(
            ["base.bst", "lib1.bst", "lib2.bst", "app1.bst", "app2.bst", "app3.bst"]
        )
        assert len(owned) == len(set(owned))
        assert plan.core == ["base.bst"]
        assert "oci/final.bst" not in owned

    def test_shared_dependency_goes_to_core(self):
        plan = g.plan_graph(graph(*DIAMOND), 3, exclude={"oci/final.bst"})
        assert g.duplicate_factor(graph(*DIAMOND), plan.core, plan.jobs) == 1.0

    def test_independent_subtrees_stay_out_of_core(self):
        els = graph(
            record("x1.bst"), record("x2.bst", build=["x1.bst"]),
            record("y1.bst"), record("y2.bst", build=["y1.bst"]),
        )
        plan = g.plan_graph(els, 2)
        assert plan.core == []
        assert sorted(plan.jobs) == [["x1.bst", "x2.bst"], ["y1.bst", "y2.bst"]]

    def test_nothing_uncached(self):
        plan = g.plan_graph(graph(record("a.bst", state="cached")), 4)
        assert (plan.core, plan.jobs, plan.waves) == ([], [], [])

    def test_stable_output(self):
        a = g.plan_graph(graph(*DIAMOND), 3, exclude={"oci/final.bst"})
        b = g.plan_graph(graph(*DIAMOND), 3, exclude={"oci/final.bst"})
        assert a == b


class TestDuplicateFactor:
    def test_round_robin_rebuilds_shared_closure(self):
        els = graph(*DIAMOND)
        order = [e.name for e in els if not e.cached and e.name != "oci/final.bst"]
        core, chunks = g.round_robin(order, 0, 3)
        # Every chunk needs base.bst, so it is built three times.
        assert g.duplicate_factor(els, core, chunks) > 1.0

    def test_cost_weighting(self):
        els = graph(record("big.bst"), record("a.bst", build=["big.bst"]), record("b.bst", build=["big.bst"]))
        f = g.duplicate_factor(els, [], [["a.bst"], ["b.bst"]], cost={"big.bst": 100})
        assert f == (200 + 2) / 102


def _peel_graph():
    # base <- a1..a4 (each 10 min) <- agg (1 min, needs all four) ; tool alone
    recs = [
        "@@BSTCI@@base.bst||buildable||kb||[]||[]@@END@@",
    ]
    for i in range(1, 5):
        recs.append(f"@@BSTCI@@a{i}.bst||buildable||k{i}||\n- base.bst||[]@@END@@")
    recs.append(
        "@@BSTCI@@agg.bst||buildable||kg||" + "".join(f"\n- a{i}.bst" for i in range(1, 5)) + "||[]@@END@@"
    )
    recs.append("@@BSTCI@@tool.bst||buildable||kt||[]||[]@@END@@")
    return g.parse_show("\n".join(recs))


PEEL_COST = {
    "base.bst": 1, "a1.bst": 10, "a2.bst": 10, "a3.bst": 10, "a4.bst": 10, "agg.bst": 1, "tool.bst": 1,
}


def test_without_peel_an_aggregate_sink_takes_one_job():
    plan = g.plan_graph(_peel_graph(), 4, cost=PEEL_COST)
    assert plan.peeled == []
    assert sorted(len(j) for j in plan.jobs) == [1, 6]


def test_peel_leaves_the_aggregate_out_and_spreads_its_deps():
    plan = g.plan_graph(_peel_graph(), 4, cost=PEEL_COST, peel=True)
    assert plan.peeled == ["agg.bst"]
    assert plan.core == ["base.bst"]
    jobs = [set(j) for j in plan.jobs]
    for name in ("a1.bst", "a2.bst", "a3.bst", "a4.bst", "tool.bst"):
        assert sum(name in j for j in jobs) == 1
    assert max(sum(PEEL_COST[n] for n in j) for j in jobs) <= 20


def test_peel_keeps_an_expensive_sink():
    cost = dict(PEEL_COST, **{"agg.bst": 30})
    plan = g.plan_graph(_peel_graph(), 4, cost=cost, peel=True)
    assert plan.peeled == []
