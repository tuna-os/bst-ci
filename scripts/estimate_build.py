#!/usr/bin/env python3
"""Estimate how long a multirunner build will take, before running it.

Two inputs say what the build has to do:

- `bst show --deps all --format graph_plan.SHOW_FORMAT <target>` gives the
  dependency graph and the cache keys.
- `bst artifact show --deps all <target>`, run with the CI config so the
  remote caches count, says which elements a remote already has
  (`available`). Without it, the local `bst show` state is used, which
  ignores remotes and overstates the work.

A third input says how long each element takes to build: a JSON file of
observed build times, in seconds, keyed by element name. Junction elements
have the same name in every repo, so one file serves all of them. `harvest`
fills it from multirunner build logs. Elements with no observation get the
median of those that have one, and the report counts them.

`estimate` prints, for the elements still to build:

- the build minutes if each element were built once;
- the longest dependency chain (no plan can finish faster);
- the current core + round-robin chunks plan: core, the slowest chunk and the
  final job, with the duplicate builds that plan makes;
- a dependency-ordered schedule on the same runners, which is what a
  per-element cache with waves (#142 steps 4 and 5) would allow.

Build time only: queueing for runners and moving CAS state between jobs come
on top. Pass `--overhead-minutes` with a repo's measured no-build run time
to include them.
"""

from __future__ import annotations

import argparse
import heapq
import json
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import graph_plan  # noqa: E402
import run_metrics  # noqa: E402

KEEP_OBSERVATIONS = 9
# ── inputs ─────────────────────────────────────────────────────────────

# Shared with ci-build-matrix.py, which plans from the same output.
read_availability = graph_plan.read_availability


def load_times(path: Path | None) -> dict[str, list[int]]:
    if not path or not path.is_file():
        return {}
    data = json.loads(path.read_text())
    return {k: [int(s) for s in v] for k, v in data.get("seconds", {}).items()}


def harvest(times: dict[str, list[int]], log_paths: list[Path]) -> int:
    """Add successful builds from logs, keeping the newest observations."""
    added = 0
    for b in run_metrics.parse_build_logs(log_paths):
        if b["status"] != "SUCCESS" or b["seconds"] <= 0:
            continue
        obs = times.setdefault(b["element"], [])
        obs.append(b["seconds"])
        del obs[:-KEEP_OBSERVATIONS]
        added += 1
    return added


def save_times(path: Path, times: dict[str, list[int]]) -> None:
    # One element per line, so a refresh shows as a readable diff.
    rows = [f"  {json.dumps(k)}: {json.dumps(v)}" for k, v in sorted(times.items())]
    path.write_text(
        "{\n"
        ' "comment": "Observed element build times in seconds, newest last. '
        'Written by scripts/estimate_build.py harvest.",\n'
        ' "seconds": {\n' + ",\n".join(rows) + "\n }\n}\n"
    )


def minutes_per_element(times: dict[str, list[int]]) -> tuple[dict[str, float], float]:
    known = {k: statistics.median(v) / 60 for k, v in times.items() if v}
    default = statistics.median(known.values()) if known else 1.0
    return known, default


# ── model ──────────────────────────────────────────────────────────────


@dataclass
class Estimate:
    to_build: int
    unknown: list[str]
    serial: float
    critical_path: float
    critical_chain: list[str]
    core: float
    chunks: list[float]
    final: float
    duplicate_builds: float
    waves_wall: float
    runners: int
    overhead: float
    heaviest: list[tuple[str, float]]
    so_core: float = 0.0
    so_chunks: list[float] = field(default_factory=list)
    so_final: float = 0.0
    so_early: list[float] = field(default_factory=list)
    so_late: list[float] = field(default_factory=list)

    @property
    def round_robin_wall(self) -> float:
        return self.core + (max(self.chunks) if self.chunks else 0.0) + self.final

    @property
    def single_owner_wall(self) -> float:
        return self.so_core + (max(self.so_chunks) if self.so_chunks else 0.0) + self.so_final

    @property
    def early_chunks_wall(self) -> float:
        """single_owner with early_chunks: each chunk's part that needs nothing
        from core runs beside core; the late parts wait for core and for every
        early part (one `needs:` for the whole build_early matrix)."""
        start = max([self.so_core, *self.so_early])
        return start + (max(self.so_late) if self.so_late else 0.0) + self.so_final

    def as_dict(self) -> dict:
        return {
            "to_build": self.to_build,
            "unknown_time": len(self.unknown),
            "build_minutes_once": round(self.serial, 1),
            "critical_path_minutes": round(self.critical_path, 1),
            "critical_chain": self.critical_chain,
            "round_robin": {
                "core_minutes": round(self.core, 1),
                "chunk_minutes": [round(c, 1) for c in self.chunks],
                "final_minutes": round(self.final, 1),
                "wall_minutes": round(self.round_robin_wall, 1),
                "build_minutes_total": round(self.duplicate_builds, 1),
            },
            "single_owner": {
                "core_minutes": round(self.so_core, 1),
                "chunk_minutes": [round(c, 1) for c in self.so_chunks],
                "final_minutes": round(self.so_final, 1),
                "wall_minutes": round(self.single_owner_wall, 1),
                "early_chunk_minutes": [round(c, 1) for c in self.so_early],
                "late_chunk_minutes": [round(c, 1) for c in self.so_late],
                "early_chunks_wall_minutes": round(self.early_chunks_wall, 1),
            },
            "waves": {"runners": self.runners, "wall_minutes": round(self.waves_wall, 1)},
            "overhead_minutes": self.overhead,
            "heaviest": [[n, round(m, 1)] for n, m in self.heaviest],
        }


def _deps_within(elements: list[graph_plan.Element], todo: set[str]) -> dict[str, list[str]]:
    return {e.name: [d for d in e.deps if d in todo] for e in elements if e.name in todo}


def critical_path(deps: dict[str, list[str]], cost: dict[str, float]) -> tuple[float, list[str]]:
    finish: dict[str, float] = {}
    prev: dict[str, str | None] = {}

    def visit(n: str) -> float:
        if n in finish:
            return finish[n]
        finish[n] = 0.0  # cycle guard; BuildStream graphs are acyclic
        best, arg = 0.0, None
        for d in deps[n]:
            f = visit(d)
            if f > best:
                best, arg = f, d
        finish[n] = best + cost[n]
        prev[n] = arg
        return finish[n]

    sys.setrecursionlimit(max(10000, 4 * len(deps)))
    for n in deps:
        visit(n)
    if not finish:
        return 0.0, []
    end = max(finish, key=finish.get)
    chain = []
    cur: str | None = end
    while cur:
        chain.append(cur)
        cur = prev.get(cur)
    return finish[end], chain[::-1]


def list_schedule(deps: dict[str, list[str]], cost: dict[str, float], runners: int) -> float:
    """Makespan of building each element once on `runners` machines, longest
    remaining chain first. Models a per-element cache with dependency waves."""
    if not deps:
        return 0.0
    users: dict[str, list[str]] = {n: [] for n in deps}
    for n, ds in deps.items():
        for d in ds:
            users[d].append(n)
    # Priority: the longest chain from the element to the end of the graph.
    tail: dict[str, float] = {}
    for n in reversed(_topo(deps)):
        tail[n] = cost[n] + max((tail[u] for u in users[n]), default=0.0)
    waiting = {n: len(ds) for n, ds in deps.items()}
    ready = [(-tail[n], n) for n, k in waiting.items() if k == 0]
    heapq.heapify(ready)
    running: list[tuple[float, str]] = []
    now = 0.0
    while ready or running:
        while ready and len(running) < runners:
            _, n = heapq.heappop(ready)
            heapq.heappush(running, (now + cost[n], n))
        now, n = heapq.heappop(running)
        for u in users[n]:
            waiting[u] -= 1
            if waiting[u] == 0:
                heapq.heappush(ready, (-tail[u], u))
    return now


def _topo(deps: dict[str, list[str]]) -> list[str]:
    seen, order = set(), []

    def visit(n: str) -> None:
        if n in seen:
            return
        seen.add(n)
        for d in deps[n]:
            visit(d)
        order.append(n)

    for n in deps:
        visit(n)
    return order


def estimate(
    elements: list[graph_plan.Element],
    available: set[str],
    times: dict[str, list[int]],
    num_chunks: int,
    core_split: int,
    extra_core: list[str] | None = None,
    final_target: str | None = None,
    overhead: float = 0.0,
    plan_from_remotes: bool = False,
) -> Estimate:
    known, default = minutes_per_element(times)
    # What has to be built: neither in the local cache nor on a remote.
    todo = {e.name for e in elements if not e.cached and e.name not in available}
    deps = _deps_within(elements, todo)
    cost = {n: known.get(n, default) for n in deps}
    unknown = sorted(n for n in deps if n not in known)
    serial = sum(cost.values())
    cp, chain = critical_path(deps, cost)

    # The current plan, as ci-build-matrix.py makes it. Its `bst show` sees
    # only the local cache, which is empty in CI, so it deals out every
    # element, cached remotely or not: the first core_split (plus extra core
    # targets) to core, the rest round-robin to the chunks, the target to the
    # final job. Each job then builds whatever its targets need that no
    # remote has; a chunk with nothing to build is skipped.
    # With plan_from_remotes the planner leaves out what a remote has too.
    order = [
        e.name
        for e in elements
        if not e.cached
        and e.name != final_target
        and not (plan_from_remotes and e.name in available)
    ]
    core_targets, chunk_targets = graph_plan.round_robin(order, core_split, num_chunks)
    closures = graph_plan.uncached_closures(elements)

    def closure(names: list[str]) -> set[str]:
        out: set[str] = set()
        for n in names:
            out |= closures.get(n, {n}) & todo
        return out

    core_set = closure(core_targets + list(extra_core or []))
    chunk_sets = [w for w in (closure(c) - core_set for c in chunk_targets) if w]
    covered = core_set.union(*chunk_sets) if chunk_sets else set(core_set)
    final_set = set(deps) - covered

    def weight(names: set[str]) -> float:
        return sum(cost[n] for n in names)

    # The single_owner plan (plan_strategy), as ci-build-matrix.py makes it
    # from the same graph: what a remote has counts as cached, shared
    # elements go to core, the rest to the one chunk that needs them.
    remote = [
        graph_plan.Element(e.name, "cached" if e.name in available else e.state, e.key, e.deps)
        for e in elements
    ]
    so = graph_plan.plan_graph(
        remote, max(1, num_chunks), exclude={final_target} if final_target else set(),
        cost=cost, peel=True,
    )
    so_core = closure(so.core + list(extra_core or []))
    so_chunks = [w for w in (closure(j) - so_core for j in so.jobs) if w]
    so_covered = so_core.union(*so_chunks) if so_chunks else set(so_core)
    # early_chunks: the part of a chunk whose closure holds nothing core builds.
    so_early = [{n for n in c if not (closures.get(n, {n}) & todo) & so_core} for c in so_chunks]
    so_late = [c - e for c, e in zip(so_chunks, so_early, strict=True)]

    return Estimate(
        to_build=len(deps),
        unknown=unknown,
        serial=serial,
        critical_path=cp,
        critical_chain=chain,
        core=weight(core_set),
        chunks=[weight(s) for s in chunk_sets],
        final=weight(final_set),
        duplicate_builds=weight(core_set) + sum(weight(s) for s in chunk_sets) + weight(final_set),
        waves_wall=list_schedule(deps, cost, max(1, num_chunks)),
        runners=max(1, num_chunks),
        overhead=overhead,
        heaviest=sorted(((n, cost[n]) for n in deps), key=lambda x: -x[1])[:10],
        so_core=weight(so_core),
        so_chunks=[weight(c) for c in so_chunks],
        so_final=weight(set(deps) - so_covered),
        so_early=[weight(c) for c in so_early if c],
        so_late=[weight(c) for c in so_late if c],
    )


# ── report ─────────────────────────────────────────────────────────────


def _hm(minutes: float) -> str:
    m = int(round(minutes))
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def markdown(est: Estimate, title: str, total: int) -> str:
    oh = est.overhead
    lines = [f"### Build estimate: {title}", ""]
    if est.to_build == 0:
        lines.append(f"All {total} elements are cached. Nothing to build.")
        if oh:
            lines.append(f"Expected run time is the fixed overhead, about {_hm(oh)}.")
        return "\n".join(lines) + "\n"
    lines += [
        f"**{est.to_build} of {total} elements to build**, about {_hm(est.serial)} of build time "
        f"if each is built once.",
        "",
        "| Plan | Build wall time | With overhead |",
        "|---|---|---|",
        f"| Current: core, {len(est.chunks)} chunks with work, final | {_hm(est.round_robin_wall)} "
        f"| {_hm(est.round_robin_wall + oh)} |",
        f"| plan_strategy single_owner: core, {len(est.so_chunks)} chunks, final "
        f"| {_hm(est.single_owner_wall)} | {_hm(est.single_owner_wall + oh)} |",
        f"| single_owner with early_chunks: {len(est.so_early)} chunks start beside core "
        f"| {_hm(est.early_chunks_wall)} | {_hm(est.early_chunks_wall + oh)} |",
        f"| Per-element cache, {est.runners} runners in dependency order | {_hm(est.waves_wall)} "
        f"| {_hm(est.waves_wall + oh)} |",
        f"| Lower bound: longest dependency chain | {_hm(est.critical_path)} "
        f"| {_hm(est.critical_path + oh)} |",
        "",
        f"The current plan builds {_hm(est.duplicate_builds)} in total "
        f"({est.duplicate_builds / est.serial:.1f}× the once-only time): core {_hm(est.core)}, "
        f"slowest chunk {_hm(max(est.chunks) if est.chunks else 0)}, final {_hm(est.final)}.",
    ]
    if oh:
        lines.append(f"Overhead ({_hm(oh)}) is this repo's measured run time with nothing to build.")
    lines += ["", "Heaviest elements to build:", ""]
    lines += [f"- `{n}`: {_hm(m)}" for n, m in est.heaviest]
    if est.unknown:
        lines += [
            "",
            f"{len(est.unknown)} elements have no recorded build time and count as the median. "
            "The estimate is less certain the more there are.",
        ]
    return "\n".join(lines) + "\n"


# ── CLI ────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("harvest", help="add build times from multirunner logs")
    h.add_argument("--times", type=Path, required=True)
    h.add_argument("logs", nargs="+", type=Path, help="log files or directories")

    e = sub.add_parser("estimate", help="estimate a build")
    e.add_argument("--show", type=Path, required=True, help="bst show output in graph_plan.SHOW_FORMAT")
    e.add_argument("--artifacts", type=Path, help="bst artifact show --deps all output")
    e.add_argument("--times", type=Path, action="append", default=[], help="build time file(s)")
    e.add_argument("--num-chunks", type=int, default=10)
    e.add_argument("--core-split", type=int, default=200)
    e.add_argument("--extra-core", default="", help="whitespace-separated extra core targets")
    e.add_argument("--target", default=None, help="final target, built by the final job")
    e.add_argument("--overhead-minutes", type=float, default=0.0)
    e.add_argument(
        "--plan-from-remotes",
        action="store_true",
        help="model a planner that leaves out elements a remote has (plan_from_remotes)",
    )
    e.add_argument("--title", default="")
    e.add_argument("--json", type=Path, help="also write the estimate as JSON")
    e.add_argument("--markdown", type=Path, help="also write the report here")

    args = parser.parse_args(argv)
    if args.cmd == "harvest":
        times = load_times(args.times)
        paths = []
        for p in args.logs:
            paths += sorted(p.rglob("*.log")) if p.is_dir() else [p]
        n = harvest(times, paths)
        save_times(args.times, times)
        print(f"added {n} builds from {len(paths)} logs; {len(times)} elements known")
        return 0

    elements = graph_plan.parse_show(args.show.read_text(errors="replace"))
    if not elements:
        print("error: no elements in --show input", file=sys.stderr)
        return 1
    available: set[str] = set()
    if args.artifacts:
        status = read_availability(args.artifacts.read_text(errors="replace"))
        available = {n for n, ok in status.items() if ok}
    times: dict[str, list[int]] = {}
    for path in args.times:
        for k, v in load_times(path).items():
            times[k] = (times.get(k, []) + v)[-KEEP_OBSERVATIONS:]
    est = estimate(
        elements,
        available,
        times,
        args.num_chunks,
        args.core_split,
        args.extra_core.split(),
        args.target,
        args.overhead_minutes,
        args.plan_from_remotes,
    )
    report = markdown(est, args.title or (args.target or ""), len(elements))
    if args.markdown:
        args.markdown.write_text(report)
    if args.json:
        args.json.write_text(json.dumps(est.as_dict(), indent=1) + "\n")
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
