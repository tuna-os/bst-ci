"""Dependency-aware build planning for multirunner-build.yml (bst-ci#142).

The round-robin planner in ci-build-matrix.py gives every chunk a slice of
the stage order. Each chunk then needs most of the shared uncached closure
and builds it again: 2 to 9 times per element in the runs measured in #142.

This planner reads the dependency graph from `bst show` and gives each
uncached element exactly one owner:

- Sinks (uncached elements that no other uncached element needs) are grouped
  into at most N jobs. A sink goes to the job whose closure it overlaps most,
  unless that job is already over the balance target.
- An element that the closures of two or more jobs need is "shared" and goes
  to core, which is built once before the chunks. Every chunk restores core.
- Every other element belongs to the one job that needs it.

It also computes waves (longest dependency path over the uncached graph) for
the wave scheduler in step 5 of #142. Waves are informational for now.

Pure functions only; ci-build-matrix.py does the I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Each record is framed by sentinels because %{build-deps} and %{runtime-deps}
# print as multi-line YAML lists, and plugins can print other lines to stdout.
RECORD_START = "@@BSTCI@@"
RECORD_END = "@@END@@"
SHOW_FORMAT = (
    RECORD_START
    + "%{name}||%{state}||%{full-key}||%{build-deps}||%{runtime-deps}"
    + RECORD_END
)
_RECORD = re.compile(re.escape(RECORD_START) + r"(.*?)" + re.escape(RECORD_END), re.S)


# `bst artifact show --deps all` prints "<status> <element>" per element.
# "available" means a remote has it; "cached" means the local cache has it.
_ARTIFACT_LINE = re.compile(r"^\s*(available|not cached|cached|failed)\s+(\S+\.bst)\s*$")


def read_availability(text: str) -> dict[str, bool]:
    """`bst artifact show` lines → {element: available anywhere}."""
    out = {}
    for line in text.splitlines():
        m = _ARTIFACT_LINE.match(line)
        if m:
            out[m.group(2)] = m.group(1) in ("available", "cached")
    return out


@dataclass
class Element:
    name: str
    state: str
    key: str
    deps: list[str] = field(default_factory=list)

    @property
    def cached(self) -> bool:
        return self.state == "cached"


def _parse_dep_list(text: str) -> list[str]:
    text = text.strip()
    if not text or text == "[]":
        return []
    deps = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("- "):
            dep = line[2:].strip().strip("'\"")
            if dep:
                deps.append(dep)
    return deps


def parse_show(raw: str) -> list[Element]:
    """Parse `bst show --format SHOW_FORMAT` output, in its (stage) order."""
    elements = []
    for match in _RECORD.finditer(raw):
        parts = match.group(1).split("||")
        if len(parts) != 5 or not parts[0].strip():
            continue
        name, state, key, build, runtime = (p.strip() for p in parts)
        deps = list(dict.fromkeys(_parse_dep_list(build) + _parse_dep_list(runtime)))
        elements.append(Element(name=name, state=state, key=key, deps=deps))
    return elements


def uncached_closures(elements: list[Element]) -> dict[str, set[str]]:
    """For each uncached element, the uncached elements it needs (itself included).

    The walk goes through cached elements too: an uncached runtime dependency
    of a cached build dependency still has to be staged.
    """
    by_name = {e.name: e for e in elements}
    memo: dict[str, frozenset[str]] = {}

    # Stage order lists dependencies first, so one pass in that order resolves
    # every element from already-resolved deps. Unknown names are ignored.
    for e in elements:
        acc: set[str] = set()
        for d in e.deps:
            if d in memo:
                acc |= memo[d]
        if not e.cached:
            acc.add(e.name)
        memo[e.name] = frozenset(acc)
    return {e.name: set(memo[e.name]) for e in elements if not e.cached and e.name in by_name}


def compute_waves(elements: list[Element], exclude: set[str] = frozenset()) -> list[list[str]]:
    """Order uncached elements into waves by longest path over uncached deps."""
    closures = uncached_closures(elements)
    level: dict[str, int] = {}
    for e in elements:
        if e.cached or e.name in exclude:
            continue
        deps = closures[e.name] - {e.name}
        level[e.name] = 1 + max((level[d] for d in deps if d in level), default=-1)
    waves: list[list[str]] = [[] for _ in range(max(level.values(), default=-1) + 1)]
    for e in elements:
        if e.name in level:
            waves[level[e.name]].append(e.name)
    return waves


@dataclass
class Plan:
    core: list[str]
    jobs: list[list[str]]
    waves: list[list[str]]


def plan_graph(
    elements: list[Element],
    num_jobs: int,
    exclude: set[str] = frozenset(),
    cost: dict[str, float] | None = None,
) -> Plan:
    """Partition uncached elements into a shared core and N disjoint jobs.

    `exclude` names elements built elsewhere (the final target). `cost` maps
    element names to estimated build minutes; unknown elements cost 1.
    """
    cost = cost or {}
    order = [e.name for e in elements if not e.cached and e.name not in exclude]
    if not order:
        return Plan(core=[], jobs=[], waves=[])
    wanted = set(order)
    closures = {n: c & wanted for n, c in uncached_closures(elements).items() if n in wanted}

    def weight(names) -> float:
        return sum(cost.get(n, 1.0) for n in names)

    needed_by_other = set()
    for n, c in closures.items():
        needed_by_other |= c - {n}
    sinks = [n for n in order if n not in needed_by_other]
    # Largest closures first, ties in stage order, so the result is stable.
    position = {n: i for i, n in enumerate(order)}
    sinks.sort(key=lambda n: (-weight(closures[n]), position[n]))

    num_jobs = max(1, min(num_jobs, len(sinks)))
    target = weight(wanted) / num_jobs
    jobs: list[set[str]] = [set() for _ in range(num_jobs)]
    for s in sinks:
        c = closures[s]
        # Join the job that already needs most of this closure, if it stays
        # near the balance target; otherwise start on the lightest job.
        fits = [
            i for i in range(num_jobs)
            if weight(c & jobs[i]) > 0 and weight(jobs[i] | c) <= 1.25 * target
        ]
        if fits:
            best = max(fits, key=lambda i: (weight(c & jobs[i]), -weight(jobs[i])))
        else:
            best = min(range(num_jobs), key=lambda i: weight(jobs[i]))
        jobs[best] |= c

    count: dict[str, int] = {}
    for j in jobs:
        for n in j:
            count[n] = count.get(n, 0) + 1
    shared = {n for n, k in count.items() if k > 1}

    core = [n for n in order if n in shared]
    out_jobs = []
    for j in jobs:
        owned = [n for n in order if n in j and n not in shared]
        if owned:
            out_jobs.append(owned)
    # Heaviest job first, so its name and index are the most stable.
    out_jobs.sort(key=lambda j: (-weight(j), position[j[0]]))
    return Plan(core=core, jobs=out_jobs, waves=compute_waves(elements, exclude=set(exclude)))


def duplicate_factor(
    elements: list[Element],
    core: list[str],
    jobs: list[list[str]],
    cost: dict[str, float] | None = None,
) -> float:
    """Predicted builds per element for a core + chunks plan.

    Core builds its list once. Each chunk builds the uncached closure of its
    targets that core does not provide. The result is total builds divided by
    the number of distinct elements built; 1.0 means nothing is built twice.
    """
    cost = cost or {}
    closures = uncached_closures(elements)
    core_set = set()
    for n in core:
        core_set |= closures.get(n, {n})
    built = [set(core_set)]
    for j in jobs:
        need = set()
        for n in j:
            need |= closures.get(n, {n})
        built.append(need - core_set)
    total = sum(sum(cost.get(n, 1.0) for n in b) for b in built)
    distinct = set().union(*built)
    if not distinct:
        return 1.0
    return total / sum(cost.get(n, 1.0) for n in distinct)


def round_robin(order: list[str], core_split: int, num_chunks: int) -> tuple[list[str], list[list[str]]]:
    """The current planner's split, for comparison in the planning log."""
    core = order[:core_split]
    rest = order[core_split:]
    n = min(num_chunks, len(rest)) if rest else 0
    return core, [rest[i::n] for i in range(n)] if n else []

