import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("estimate_build", SCRIPTS / "estimate_build.py")
eb = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = eb
spec.loader.exec_module(eb)
import graph_plan  # noqa: E402

DATA = Path(__file__).parents[2] / "data/build-times.json"


def record(name, deps=(), state="buildable", key=None):
    dep_list = "".join(f"\n- {d}" for d in deps) or "[]"
    return f"@@BSTCI@@{name}||{state}||{key or name.replace('/', '')}||{dep_list}||[]@@END@@"


# base <- lib <- app1, app2 <- image ; tool is independent of everything
GRAPH = "\n".join(
    [
        record("base.bst"),
        record("lib.bst", ["base.bst"]),
        record("tool.bst"),
        record("app1.bst", ["lib.bst"]),
        record("app2.bst", ["lib.bst", "tool.bst"]),
        record("image.bst", ["app1.bst", "app2.bst"]),
    ]
)

# Minutes: base 10, lib 20, tool 5, app1 30, app2 40, image 1
TIMES = {
    "base.bst": [600],
    "lib.bst": [1200],
    "tool.bst": [300],
    "app1.bst": [1800],
    "app2.bst": [2400],
    "image.bst": [60],
}


@pytest.fixture
def elements():
    return graph_plan.parse_show(GRAPH)


def test_nothing_available_builds_each_element_once(elements):
    est = eb.estimate(elements, set(), TIMES, num_chunks=2, core_split=2, final_target="image.bst")
    assert est.to_build == 6
    assert est.serial == pytest.approx(106)
    # base -> lib -> app2 -> image
    assert est.critical_path == pytest.approx(71)
    assert est.critical_chain == ["base.bst", "lib.bst", "app2.bst", "image.bst"]


def test_round_robin_counts_duplicate_builds(elements):
    # Stage order without the target: base, lib, tool, app1, app2.
    # core_split=1: core builds base. Chunks: [lib, app1] and [tool, app2].
    # Chunk 2 needs lib again for app2, so lib is built twice.
    est = eb.estimate(elements, set(), TIMES, num_chunks=2, core_split=1, final_target="image.bst")
    assert est.core == pytest.approx(10)
    assert sorted(est.chunks) == pytest.approx([50, 65])
    assert est.final == pytest.approx(1)
    assert est.duplicate_builds == pytest.approx(126)
    assert est.round_robin_wall == pytest.approx(10 + 65 + 1)


def test_remote_cache_removes_work_but_not_the_plan(elements):
    # The planner still deals out every element; only uncached ones cost time.
    available = {"base.bst", "lib.bst", "tool.bst", "app1.bst"}
    est = eb.estimate(elements, available, TIMES, num_chunks=2, core_split=1, final_target="image.bst")
    assert est.to_build == 2
    assert est.serial == pytest.approx(41)
    assert est.core == 0
    assert est.chunks == pytest.approx([40])  # the empty chunk is skipped
    assert est.final == pytest.approx(1)


def test_plan_from_remotes_puts_the_real_work_in_core(elements):
    # Planning from the remotes leaves out what they have, so the one element
    # left (app2) goes to core and no chunk runs.
    available = {"base.bst", "lib.bst", "tool.bst", "app1.bst"}
    est = eb.estimate(
        elements, available, TIMES, num_chunks=2, core_split=1,
        final_target="image.bst", plan_from_remotes=True,
    )
    assert est.to_build == 2
    assert est.core == pytest.approx(40)
    assert est.chunks == []
    assert est.final == pytest.approx(1)


def test_waves_schedule_respects_dependencies_and_runners(elements):
    one = eb.estimate(elements, set(), TIMES, num_chunks=1, core_split=0, final_target="image.bst")
    many = eb.estimate(elements, set(), TIMES, num_chunks=4, core_split=0, final_target="image.bst")
    assert one.waves_wall == pytest.approx(106)  # one runner: everything in series
    assert many.waves_wall == pytest.approx(many.critical_path)


def test_unknown_elements_use_the_median(elements):
    times = {"base.bst": [60], "lib.bst": [180], "tool.bst": [120]}
    est = eb.estimate(elements, set(), times, num_chunks=2, core_split=1)
    assert est.unknown == ["app1.bst", "app2.bst", "image.bst"]
    assert est.serial == pytest.approx(1 + 3 + 2 + 3 * 2)


def test_read_availability():
    text = (
        "   available freedesktop-sdk.bst:components/llvm.bst\n"
        "  not cached oci/xfce-linux.bst\n"
        "[--:--:--][][main:core activity] START Loading elements\n"
    )
    assert eb.read_availability(text) == {
        "freedesktop-sdk.bst:components/llvm.bst": True,
        "oci/xfce-linux.bst": False,
    }


def test_harvest_keeps_the_newest_observations(tmp_path):
    log = tmp_path / "build-chunk0.log"
    line = "[10:00:00][{t}][0123abcd][ build:xfce-linux/thunar.bst ] {s}   thunar-build.20261205-100000.log\n"
    log.write_text(
        "".join(line.format(t=f"00:{m:02d}:00", s="SUCCESS") for m in range(1, 13))
        + line.format(t="00:59:00", s="FAILURE")
    )
    times = {}
    assert eb.harvest(times, [log]) == 12
    assert times["xfce-linux/thunar.bst"] == [m * 60 for m in range(4, 13)]
    path = tmp_path / "times.json"
    eb.save_times(path, times)
    assert eb.load_times(path) == times


def test_report_names_the_plans(elements):
    est = eb.estimate(elements, set(), TIMES, 2, 1, final_target="image.bst", overhead=120)
    text = eb.markdown(est, "test", len(elements))
    assert "**6 of 6 elements to build**" in text
    assert "Current: core, 2 chunks with work, final" in text
    assert "Per-element cache, 2 runners" in text
    assert "1 h 46 min" in text  # 106 min once


def test_report_when_everything_is_cached(elements):
    est = eb.estimate(elements, {e.name for e in elements}, TIMES, 2, 1, overhead=95)
    text = eb.markdown(est, "test", len(elements))
    assert "Nothing to build" in text
    assert "1 h 35 min" in text


def test_cli_end_to_end(tmp_path, capsys):
    show = tmp_path / "show.txt"
    show.write_text(GRAPH)
    artifacts = tmp_path / "artifacts.txt"
    artifacts.write_text("   available base.bst\n   available tool.bst\n")
    times = tmp_path / "times.json"
    eb.save_times(times, TIMES)
    out = tmp_path / "estimate.json"
    rc = eb.main(
        [
            "estimate",
            "--show", str(show),
            "--artifacts", str(artifacts),
            "--times", str(times),
            "--num-chunks", "2",
            "--core-split", "1",
            "--target", "image.bst",
            "--json", str(out),
        ]
    )  # fmt: skip
    assert rc == 0
    data = json.loads(out.read_text())
    assert data["to_build"] == 4
    assert data["build_minutes_once"] == pytest.approx(91)
    assert "4 of 6 elements to build" in capsys.readouterr().out


def test_shipped_build_times_load():
    times = eb.load_times(DATA)
    assert len(times) > 100
    assert all(v and all(s > 0 for s in v) for v in times.values())


def test_single_owner_builds_shared_elements_once(elements):
    # base and lib are needed by both app1 and app2, so they go to core.
    # Chunks: [tool, app2] (45 min) and [app1] (30 min); nothing built twice.
    est = eb.estimate(elements, set(), TIMES, num_chunks=2, core_split=1, final_target="image.bst")
    assert est.so_core == pytest.approx(30)
    assert sorted(est.so_chunks) == pytest.approx([30, 45])
    assert est.so_final == pytest.approx(1)
    assert est.single_owner_wall == pytest.approx(76)
    assert est.as_dict()["single_owner"]["wall_minutes"] == pytest.approx(76)


def test_single_owner_with_remotes_gives_the_work_a_chunk(elements):
    # Only app2 is left to build: it gets a chunk, and core builds nothing.
    available = {"base.bst", "lib.bst", "tool.bst", "app1.bst"}
    est = eb.estimate(elements, available, TIMES, num_chunks=2, core_split=200, final_target="image.bst")
    assert est.so_core == 0
    assert est.so_chunks == pytest.approx([40])
    assert est.single_owner_wall == pytest.approx(41)
    assert "plan_strategy single_owner" in eb.markdown(est, "t", 6)


def test_early_chunks_start_tool_beside_core(elements):
    # tool needs nothing core builds (base, lib), so it runs beside core; the
    # late parts (app2 40, app1 30) wait for core (30) and for tool (5).
    est = eb.estimate(elements, set(), TIMES, num_chunks=2, core_split=1, final_target="image.bst")
    assert est.so_early == pytest.approx([5])
    assert sorted(est.so_late) == pytest.approx([30, 40])
    assert est.early_chunks_wall == pytest.approx(30 + 40 + 1)
    assert est.as_dict()["single_owner"]["early_chunks_wall_minutes"] == pytest.approx(71)
    assert "with early_chunks: 1 chunks start beside core" in eb.markdown(est, "t", 6)
