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

Pure functions only, apart from parse_show's warnings on stderr;
ci-build-matrix.py does the I/O.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from graphlib import TopologicalSorter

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
    """Parse `bst show --format SHOW_FORMAT` output, in its (stage) order.

    A record with the wrong number of fields or a blank name is unusable: it is
    skipped and reported on stderr. A blank state or key is only reported. The
    element stays in the plan as uncached unless its state is "cached", so
    that it is built and its dependents wait for it.
    """
    elements = []
    for match in _RECORD.finditer(raw):
        parts = [p.strip() for p in match.group(1).split("||")]
        if len(parts) != 5 or not parts[0]:
            print(f"Skipping malformed record: {match.group(1)[:200]!r}", file=sys.stderr)
            continue
        name, state, key, build, runtime = parts
        if not state or not key:
            print(f"Record with a blank state or key: {match.group(1)[:200]!r}", file=sys.stderr)
        deps = list(dict.fromkeys(_parse_dep_list(build) + _parse_dep_list(runtime)))
        elements.append(Element(name=name, state=state, key=key, deps=deps))
    return elements


def _dependencies_first(elements: list[Element]) -> list[Element]:
    """The elements with each one after its dependencies, whatever the input order.

    Unknown dependency names are ignored. A cycle raises graphlib.CycleError;
    BuildStream refuses to load such a project.
    """
    by_name = {e.name: e for e in elements}
    known_deps = {e.name: [d for d in e.deps if d in by_name] for e in elements}
    return [by_name[n] for n in TopologicalSorter(known_deps).static_order()]


def uncached_closures(elements: list[Element]) -> dict[str, set[str]]:
    """For each uncached element, the uncached elements it needs (itself included).

    The walk goes through cached elements too: an uncached runtime dependency
    of a cached build dependency still has to be staged.
    """
    memo: dict[str, frozenset[str]] = {}

    # Dependencies come first, so one pass resolves every element from
    # already-resolved deps. Unknown names are ignored.
    for e in _dependencies_first(elements):
        acc: set[str] = set()
        for d in e.deps:
            if d in memo:
                acc |= memo[d]
        if not e.cached:
            acc.add(e.name)
        memo[e.name] = frozenset(acc)
    return {e.name: set(memo[e.name]) for e in elements if not e.cached}


def compute_waves(elements: list[Element], exclude: set[str] = frozenset()) -> list[list[str]]:
    """Order uncached elements into waves by longest path over uncached deps.

    The waves depend only on the graph. Within a wave, elements keep their
    input order.
    """
    closures = uncached_closures(elements)
    level: dict[str, int] = {}
    for e in _dependencies_first(elements):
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
    peeled: list[str] = field(default_factory=list)


def plan_graph(
    elements: list[Element],
    num_jobs: int,
    exclude: set[str] = frozenset(),
    cost: dict[str, float] | None = None,
    peel: bool = False,
) -> Plan:
    """Partition uncached elements into a shared core and N disjoint jobs.

    `exclude` names elements built elsewhere (the final target). `cost` maps
    element names to estimated build minutes; unknown elements cost 1.

    With `peel`, a sink that needs more than one job's share of the work and
    is the only one to need two or more of its direct dependencies (an
    aggregate such as an OCI base layer, which needs most of the graph) is
    left out of the plan, so its dependencies become sinks and spread over
    the jobs. The caller's final job builds what the plan leaves out, as it
    builds the target, so the peeled sinks together cost at most one job's
    share. Plan.peeled lists them.
    """
    cost = cost or {}
    order = [e.name for e in elements if not e.cached and e.name not in exclude]
    if not order:
        return Plan(core=[], jobs=[], waves=[])
    all_closures = uncached_closures(elements)

    def weight(names) -> float:
        return sum(cost.get(n, 1.0) for n in names)

    wanted = set(order)
    peeled: list[str] = []
    deps_of = {e.name: set(e.deps) for e in elements}
    while True:
        # An aggregate frees its direct uncached dependencies as new sinks.
        direct = {n: deps_of.get(n, set()) & wanted for n in wanted}
        closures = {n: all_closures[n] & wanted for n in wanted}
        needed_by_other = set()
        for n, c in closures.items():
            needed_by_other |= c - {n}
        sinks = [n for n in order if n in wanted and n not in needed_by_other]
        if not peel or num_jobs <= 1:
            break
        share = weight(wanted | set(peeled)) / num_jobs
        # needers[d]: how many other wanted elements need d. A direct
        # dependency of sink s that only s needs becomes a sink without s.
        needers: dict[str, int] = {}
        for n, c in closures.items():
            for d in c - {n}:
                needers[d] = needers.get(d, 0) + 1
        heavy = [
            s for s in sinks
            if weight(closures[s]) > 1.25 * share
            and sum(1 for d in direct[s] if needers.get(d) == 1) >= 2
        ]
        # The final job builds the peeled sinks one after another, so keep
        # them to at most one job's share of the work, cheapest first.
        heavy.sort(key=lambda s: cost.get(s, 1.0))
        room = share - weight(peeled)
        take = []
        for s in heavy:
            if cost.get(s, 1.0) <= room:
                take.append(s)
                room -= cost.get(s, 1.0)
        if not take:
            break
        wanted -= set(take)
        peeled += take
    order = [n for n in order if n in wanted]
    if not order:
        return Plan(core=[], jobs=[], waves=[], peeled=[n for n in peeled])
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
    return Plan(
        core=core,
        jobs=out_jobs,
        waves=compute_waves(elements, exclude=set(exclude)),
        peeled=[n for n in peeled],
    )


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

