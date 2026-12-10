#!/usr/bin/env python3
"""Split what core left unbuilt across the core_overflow jobs.

When build_core runs out of its budget, the chunks used to build core's
leftovers themselves. Every element core owns is one that two or more chunks
need, so each chunk built the same leftovers again (tromso run 48480773363:
251 builds of 131 elements across the chunks, three of which ran out of time,
then build_final built the 164 elements still missing on one runner).

The core_overflow jobs run between core and the chunks instead. Each restores
the partial core CAS, reads `bst show` for core's targets, and builds its own
share of what is still uncached. The shares come from graph_plan.plan_graph,
so an element belongs to one job unless two jobs' elements both need it.

Usage:
    core_overflow.py <bst-show-output> <num_jobs> <job_index> [--times FILE]

Prints the job's targets on one line; an empty line means nothing to build.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import graph_plan  # noqa: E402


def load_costs(path: str | None) -> dict[str, float]:
    """Build minutes per element; same reading as ci-build-matrix.py."""
    spec = importlib.util.spec_from_file_location(
        "ci_build_matrix", os.path.join(os.path.dirname(os.path.abspath(__file__)), "ci-build-matrix.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.load_costs(path)


def shares(raw: str, num_jobs: int, costs: dict[str, float] | None = None) -> list[list[str]]:
    """Targets for each overflow job, at most num_jobs lists, some maybe empty.

    plan_graph gives each uncached element one owner and leaves the elements
    two jobs need in Plan.core. Each job names only the elements it owns;
    building them builds the shared ones it needs too. When every remaining
    element is shared, the first job builds them all.
    """
    graph = graph_plan.parse_show(raw)
    num_jobs = max(1, num_jobs)
    plan = graph_plan.plan_graph(graph, num_jobs, cost=costs, peel=False)
    out = [list(j) for j in plan.jobs[:num_jobs]]
    out += [[] for _ in range(num_jobs - len(out))]
    if not any(out) and plan.core:
        out[0] = list(plan.core)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("show_output")
    parser.add_argument("num_jobs", type=int)
    parser.add_argument("job_index", type=int)
    parser.add_argument("--times", default=None)
    args = parser.parse_args(argv)
    if not 0 <= args.job_index < max(1, args.num_jobs):
        parser.error(f"job_index {args.job_index} is outside 0..{args.num_jobs - 1}")

    with open(args.show_output) as f:
        raw = f.read()
    costs = load_costs(args.times)
    split = shares(raw, args.num_jobs, costs)
    mine = split[args.job_index]
    print(
        "core_overflow: "
        + json.dumps({"elements_per_job": [len(s) for s in split], "this_job": args.job_index}),
        file=sys.stderr,
    )
    print(" ".join(mine))
    return 0


if __name__ == "__main__":
    sys.exit(main())
