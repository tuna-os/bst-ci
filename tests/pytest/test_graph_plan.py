"""Tests for scripts/graph_plan.py (dependency-aware planning, bst-ci#142)."""

import random
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[2]))

import scripts.graph_plan as g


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
        assert els[0].key == "a.bst"

    def test_cached_state(self):
        (e,) = graph(record("a.bst", state="cached"))
        assert e.cached

    def test_blank_names_are_skipped(self):
        blank = f"{g.RECORD_START}||buildable||key||[]||[]{g.RECORD_END}"

        assert [e.name for e in g.parse_show(blank + record("a.bst"))] == ["a.bst"]

    def test_malformed_record_skipped(self):
        raw = f"{g.RECORD_START}only||two{g.RECORD_END}" + record("a.bst")
        assert [e.name for e in g.parse_show(raw)] == ["a.bst"]

    @pytest.mark.parametrize(
        "fields", [" ||buildable||key", "bad.bst||buildable", "bad.bst||buildable||key||extra"]
    )
    def test_unusable_record_is_skipped_and_reported(self, capsys, fields):
        raw = f"{g.RECORD_START}{fields}||[]||[]{g.RECORD_END}" + record("a.bst")

        assert [e.name for e in g.parse_show(raw)] == ["a.bst"]
        out, err = capsys.readouterr()
        assert out == ""
        assert err == f"Skipping malformed record: {fields + '||[]||[]'!r}\n"

    @pytest.mark.parametrize(("state", "key"), [(" ", "key"), ("buildable", ""), ("", "")])
    def test_blank_state_or_key_stays_in_the_plan_and_is_reported(self, capsys, state, key):
        fields = f"blank.bst||{state}||{key}||- a.bst||[]"
        blank = f"{g.RECORD_START}{fields}{g.RECORD_END}"
        raw = record("a.bst") + blank + record("top.bst", build=["blank.bst"])

        els = g.parse_show(raw)
        out, err = capsys.readouterr()

        assert els[1] == g.Element("blank.bst", state.strip(), key, ["a.bst"])
        assert g.uncached_closures(els)["top.bst"] == {"a.bst", "blank.bst", "top.bst"}
        assert g.compute_waves(els) == [["a.bst"], ["blank.bst"], ["top.bst"]]
        assert out == ""
        assert err == f"Record with a blank state or key: {fields!r}\n"

    def test_complete_record_is_not_reported(self, capsys):
        graph(record("a.bst"), record("b.bst", build=["a.bst"]))
        assert capsys.readouterr() == ("", "")


def test_quoted_dependencies_are_unwrapped():
    assert g._parse_dep_list("- 'a.bst'\n- \"b.bst\"\n- Xylophone.bst") == ["a.bst", "b.bst", "Xylophone.bst"]


def test_read_availability_distinguishes_cached_and_missing_artifacts():
    raw = "available a.bst\ncached b.bst\nnot cached c.bst\nfailed d.bst\nnoise\n"

    assert g.read_availability(raw) == {
        "a.bst": True,
        "b.bst": True,
        "c.bst": False,
        "d.bst": False,
    }


def test_round_robin_returns_no_chunks_for_empty_work():
    assert g.round_robin([], 3, 4) == ([], [])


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

    def test_closures_and_waves_do_not_depend_on_input_order(self):
        stage_order = graph(*DIAMOND)
        closures = g.uncached_closures(stage_order)
        waves = [set(w) for w in g.compute_waves(stage_order, exclude={"oci/final.bst"})]
        orders = [stage_order[::-1]]
        orders += [random.Random(seed).sample(stage_order, len(stage_order)) for seed in range(20)]
        for els in orders:
            names = [e.name for e in els]
            assert g.uncached_closures(els) == closures, names
            got = g.compute_waves(els, exclude={"oci/final.bst"})
            assert [set(w) for w in got] == waves, names
            # Within a wave, elements keep their input order.
            assert got == [sorted(w, key=names.index) for w in got], names

    def test_waves_of_a_deep_chain_listed_dependents_first(self):
        n = 3000
        els = [g.Element(f"e{i}.bst", "buildable", str(i), [f"e{i - 1}.bst"] if i else []) for i in range(n)]
        # Deeper than Python's recursion limit.
        assert g.compute_waves(els[::-1]) == [[e.name] for e in els]

    def test_cached_elements_produce_no_waves(self):
        assert g.compute_waves(graph(record("cached.bst", state="cached"))) == []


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
        assert plan.waves == [["base.bst"], ["lib1.bst", "lib2.bst", "app3.bst"], ["app1.bst", "app2.bst"]]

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

    def test_jobs_are_ordered_heaviest_first(self):
        els = graph(
            record("a-light.bst"),
            record("z-base.bst"),
            record("z-mid.bst", build=["z-base.bst"]),
            record("z-heavy.bst", build=["z-mid.bst"]),
        )

        plan = g.plan_graph(els, 2)

        assert plan.jobs == [["z-base.bst", "z-mid.bst", "z-heavy.bst"], ["a-light.bst"]]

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


def test_peel_is_enabled_for_two_jobs():
    plan = g.plan_graph(_peel_graph(), 2, cost=PEEL_COST, peel=True)

    assert plan.peeled == ["agg.bst"]


def test_plan_balances_jobs_by_sink_closure_weight():
    records = [
        record("m-small.bst"),
        record("a-base.bst"),
        record("a-mid.bst", build=["a-base.bst"]),
        record("a-medium.bst", build=["a-mid.bst"]),
        record("z-base.bst"),
        record("z-one.bst", build=["z-base.bst"]),
        record("z-two.bst", build=["z-one.bst"]),
        record("z-large.bst", build=["z-two.bst"]),
    ]

    plan = g.plan_graph(graph(*records), 2)

    assert plan.core == []
    assert sorted(map(len, plan.jobs)) == [4, 4]


def test_shared_closure_joins_the_best_fitting_job():
    records = [
        record("shared-a.bst"),
        record("a-only.bst"),
        record("sink-a.bst", build=["shared-a.bst", "a-only.bst"]),
        record("shared-b.bst"),
        record("b-only.bst"),
        record("sink-b.bst", build=["shared-b.bst", "b-only.bst"]),
        record("c-only.bst"),
        record("sink-c.bst", build=["shared-a.bst", "shared-b.bst", "c-only.bst"]),
        record("large-sink.bst"),
    ]
    cost = {
        "shared-a.bst": 2,
        "a-only.bst": 3,
        "sink-a.bst": 1,
        "shared-b.bst": 2,
        "b-only.bst": 5,
        "sink-b.bst": 1,
        "sink-c.bst": 1,
        "large-sink.bst": 23,
    }

    plan = g.plan_graph(graph(*records), 4, cost=cost)

    # Both jobs fit the overlapping closure; equal overlap goes to the lighter job.
    assert plan.core == ["shared-b.bst"]
    assert plan.jobs == [
        ["large-sink.bst"],
        ["shared-a.bst", "a-only.bst", "sink-a.bst", "c-only.bst", "sink-c.bst"],
        ["b-only.bst", "sink-b.bst"],
    ]


def test_shared_closure_prefers_the_job_with_the_greatest_overlap():
    elements = graph(
        record("base.bst"),
        record("independent.bst"),
        record("sink-a.bst", build=["base.bst"]),
        record("sink-b.bst", build=["base.bst"]),
        record("sink-c.bst", build=["base.bst"]),
    )
    cost = {
        "base.bst": 4,
        "independent.bst": 2,
        "sink-a.bst": 10,
        "sink-b.bst": 10,
        "sink-c.bst": 2,
    }

    plan = g.plan_graph(elements, 2, cost=cost)

    assert plan.core == ["base.bst"]
    assert plan.jobs == [["independent.bst", "sink-b.bst"], ["sink-a.bst", "sink-c.bst"]]


def test_one_requested_job_stays_one_job():
    elements = graph(record("a.bst"), record("b.bst"), record("c.bst"))

    plan = g.plan_graph(elements, 1)

    assert plan.core == []
    assert plan.jobs == [["a.bst", "b.bst", "c.bst"]]


def test_zero_requested_jobs_is_clamped_to_one():
    plan = g.plan_graph(graph(record("a.bst"), record("b.bst")), 0, peel=True)

    assert plan.jobs == [["a.bst", "b.bst"]]


def test_duplicate_factor_unions_all_core_and_job_targets():
    elements = graph(
        record("base.bst"),
        record("core-a.bst", build=["base.bst"]),
        record("core-b.bst", build=["base.bst"]),
        record("job-a.bst", build=["core-a.bst"]),
        record("job-b.bst", build=["core-a.bst"]),
    )

    assert g.duplicate_factor(
        elements,
        ["core-a.bst", "core-b.bst"],
        [["job-a.bst"], ["job-b.bst"]],
    ) == 1.0


def test_duplicate_factor_counts_overlapping_targets_within_a_job():
    elements = graph(
        record("a.bst"),
        record("b.bst"),
        record("c.bst", build=["a.bst"]),
    )

    assert g.duplicate_factor(elements, [], [["a.bst", "b.bst"], ["c.bst"]]) == 4 / 3


def test_duplicate_factor_for_an_empty_plan_is_one():
    assert g.duplicate_factor([], [], []) == 1.0


def test_duplicate_factor_treats_unplanned_names_as_singletons():
    elements = graph(record("cached.bst", state="cached"))

    assert g.duplicate_factor(elements, ["cached.bst"], [["unplanned.bst"]]) == 1.0


def test_peel_spends_default_cost_budget_on_multiple_sinks():
    records = [
        record("a-dep1.bst"),
        record("a-dep2.bst"),
        record("a-aggregate.bst", build=["a-dep1.bst", "a-dep2.bst"]),
        record("z-dep1.bst"),
        record("z-dep2.bst"),
        record("z-aggregate.bst", build=["z-dep1.bst", "z-dep2.bst"]),
        *(record(f"other{i}.bst") for i in range(3)),
    ]

    plan = g.plan_graph(graph(*records), 4, peel=True)

    assert plan.peeled == ["a-aggregate.bst", "z-aggregate.bst"]


def test_peel_keeps_an_expensive_sink():
    cost = dict(PEEL_COST, **{"agg.bst": 30})
    plan = g.plan_graph(_peel_graph(), 4, cost=cost, peel=True)
    assert plan.peeled == []


def test_peel_uses_the_default_cost_for_unestimated_sinks():
    plan = g.plan_graph(_peel_graph(), 4, peel=True)

    assert plan.peeled == ["agg.bst"]


def test_peel_uses_the_default_cost_when_sorting_multiple_sinks():
    records = []
    for aggregate in ("a", "b", "c"):
        records.extend(record(f"{aggregate}{i}.bst") for i in range(6))
        records.append(
            record(f"aggregate-{aggregate}.bst", build=[f"{aggregate}{i}.bst" for i in range(6)])
        )
    records.append(record("other.bst"))

    plan = g.plan_graph(graph(*records), 4, peel=True)

    assert plan.peeled == ["aggregate-a.bst", "aggregate-b.bst", "aggregate-c.bst"]


def test_peel_uses_default_costs_when_sorting_with_estimated_sinks():
    cost = {
        "a-dep1.bst": 2.5,
        "a-dep2.bst": 2.5,
        "a-aggregate.bst": 1.5,
        "z-dep1.bst": 2.75,
        "z-dep2.bst": 2.75,
        "other-light.bst": 0.2,
    }

    elements, cost = _two_heavy_sinks(cost)
    plan = g.plan_graph(elements, 4, cost=cost, peel=True)

    assert plan.peeled == ["z-aggregate.bst", "a-aggregate.bst"]


def test_peel_does_not_peel_a_sink_at_the_weight_threshold():
    records = [
        record("a.bst"),
        record("b.bst"),
        record("aggregate.bst", build=["a.bst", "b.bst"]),
        *(record(f"other{i}.bst") for i in range(11)),
    ]
    cost = {"a.bst": 2, "b.bst": 2}

    plan = g.plan_graph(graph(*records), 4, cost=cost, peel=True)

    # The aggregate closure weighs exactly 1.25 * the share (5 == 1.25 * 4).
    assert plan.peeled == []


def test_peel_picks_a_sink_just_over_the_weight_threshold():
    records = [
        record("a.bst"),
        record("b.bst"),
        record("aggregate.bst", build=["a.bst", "b.bst"]),
        *(record(f"other{i}.bst") for i in range(10)),
    ]
    cost = {"a.bst": 2, "b.bst": 2, "aggregate.bst": 2}

    plan = g.plan_graph(graph(*records), 4, cost=cost, peel=True)

    # The closure weighs 6, just over 1.25 * the share (5 == 1.25 * 4).
    assert plan.peeled == ["aggregate.bst"]


def test_peel_requires_two_private_direct_dependencies():
    records = [
        record("shared.bst"),
        record("exclusive.bst"),
        record("other-sink.bst", build=["shared.bst"]),
        record("aggregate.bst", build=["shared.bst", "exclusive.bst"]),
        *(record(f"other{i}.bst") for i in range(9)),
    ]
    cost = {"shared.bst": 1, "exclusive.bst": 1, "aggregate.bst": 4}

    plan = g.plan_graph(graph(*records), 4, cost=cost, peel=True)

    assert plan.peeled == []


def test_peel_only_counts_direct_dependencies():
    records = [
        record("shared.bst"),
        record("exclusive.bst"),
        record("branch-root.bst"),
        record("branch-mid.bst", build=["branch-root.bst"]),
        record("branch-sink.bst", build=["branch-mid.bst", "shared.bst"]),
        record("aggregate.bst", build=["shared.bst", "exclusive.bst"]),
        *(record(f"other{i}.bst") for i in range(7)),
    ]
    cost = {"shared.bst": 1, "exclusive.bst": 1, "aggregate.bst": 4}

    plan = g.plan_graph(graph(*records), 4, cost=cost, peel=True)

    assert plan.peeled == []


def _two_heavy_sinks(cost):
    records = [
        record("a-dep1.bst"),
        record("a-dep2.bst"),
        record("a-aggregate.bst", build=["a-dep1.bst", "a-dep2.bst"]),
        record("z-dep1.bst"),
        record("z-dep2.bst"),
        record("z-aggregate.bst", build=["z-dep1.bst", "z-dep2.bst"]),
        *(record(f"other{i}.bst") for i in range(7)),
        record("other-light.bst"),
    ]
    return graph(*records), cost


def test_peel_takes_sinks_in_cheapest_first_order():
    cost = {
        "a-dep1.bst": 1.2,
        "a-dep2.bst": 1.2,
        "a-aggregate.bst": 4,
        "z-dep1.bst": 2.2,
        "z-dep2.bst": 2.2,
        "z-aggregate.bst": 2,
        "other-light.bst": 0.2,
    }

    elements, cost = _two_heavy_sinks(cost)
    plan = g.plan_graph(elements, 4, cost=cost, peel=True)

    assert plan.peeled == ["z-aggregate.bst"]


def test_peel_accepts_a_sink_that_uses_the_remaining_budget_exactly():
    cost = {
        "a-dep1.bst": 1.2,
        "a-dep2.bst": 1.2,
        "a-aggregate.bst": 4,
        "z-dep1.bst": 2.7,
        "z-dep2.bst": 2.7,
        "z-aggregate.bst": 1,
        "other-light.bst": 0.2,
    }

    elements, cost = _two_heavy_sinks(cost)
    plan = g.plan_graph(elements, 4, cost=cost, peel=True)

    assert plan.peeled == ["z-aggregate.bst", "a-aggregate.bst"]


def test_peel_does_not_overrun_the_budget_with_several_sinks():
    cost = {
        "a-dep1.bst": 1.7,
        "a-dep2.bst": 1.7,
        "a-aggregate.bst": 3,
        "z-dep1.bst": 1.7,
        "z-dep2.bst": 1.7,
        "z-aggregate.bst": 3,
        "other-light.bst": 0.2,
    }

    elements, cost = _two_heavy_sinks(cost)
    plan = g.plan_graph(elements, 4, cost=cost, peel=True)

    assert plan.peeled == ["a-aggregate.bst"]


def test_peel_accumulates_sinks_across_dependency_passes():
    records = [
        record("inner-dep1.bst"),
        record("inner-dep2.bst"),
        record("inner.bst", build=["inner-dep1.bst", "inner-dep2.bst"]),
        record("outer-dep1.bst"),
        record("outer-dep2.bst"),
        record("outer.bst", build=["inner.bst", "outer-dep1.bst", "outer-dep2.bst"]),
        *(record(f"other{i}.bst") for i in range(10)),
    ]
    cost = {"inner-dep1.bst": 2, "inner-dep2.bst": 2, "inner.bst": 3, "outer.bst": 1}

    plan = g.plan_graph(graph(*records), 4, cost=cost, peel=True)

    assert plan.peeled == ["outer.bst", "inner.bst"]


def test_sink_closures_fit_when_their_combined_weight_equals_the_limit():
    records = [record("c0.bst")]
    records.extend(record(f"c{i}.bst", build=[f"c{i - 1}.bst"]) for i in range(1, 7))
    records.extend(
        [
            record("shared.bst"),
            record("a.bst", build=["shared.bst"]),
            record("b.bst", build=["shared.bst"]),
            record("sink-a.bst", build=["a.bst"]),
            record("sink-b.bst", build=["b.bst"]),
        ]
    )

    plan = g.plan_graph(graph(*records), 3)

    # The overlapping closures weigh 5, exactly 1.25 * the target (4).
    assert plan.core == []
    assert any({"shared.bst", "a.bst", "b.bst", "sink-a.bst", "sink-b.bst"} <= set(job) for job in plan.jobs)


def test_sink_closures_over_the_balance_limit_are_not_combined():
    records = [record("c0.bst")]
    records.extend(record(f"c{i}.bst", build=[f"c{i - 1}.bst"]) for i in range(1, 6))
    records.extend(
        [
            record("shared.bst"),
            record("a.bst", build=["shared.bst"]),
            record("b.bst", build=["shared.bst"]),
            record("sink-a.bst", build=["a.bst"]),
            record("sink-b.bst", build=["b.bst"]),
        ]
    )
    cost = {"shared.bst": 2}

    plan = g.plan_graph(graph(*records), 3, cost=cost)

    # The combined closures weigh 6, just over 1.25 * the target (5 == 1.25 * 4).
    assert plan.core == ["shared.bst"]
