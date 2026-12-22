#!/usr/bin/env python3
"""Say which junction elements a build must rebuild, and which change in the project causes it.

A project that follows Dakota's junctions (follow-junctions.yml) gets its
freedesktop-sdk and gnome-build-meta artifacts from Dakota's public cache,
as long as its graph is the same as Dakota's there. A junction override, a
patch, or a project element that a junction element depends on gives those
elements other cache keys, and the project builds them itself: on Ohio run
48148720021 a GNOME Online Accounts override and an added sushi cost about
42 minutes of core (bst-ci#152).

Input is the same as estimate_build.py's: `bst show` in graph_plan.SHOW_FORMAT
and `bst artifact show --deps all` run with the CI configuration, so that
"available" means a remote cache has the artifact.

A junction element that no cache has is a miss. Its sources are the
project's own uncached elements that it needs through other misses. A miss
with no uncached dependency is its own source: a patch or a junction option
changed it, or the remote cache does not have it yet.

With --undeliverable, the file that bst_parallel_query.py writes, an element
that a cache lists but cannot deliver is reported on its own line and is
neither a miss nor a cause. The cache knows its key, so its graph is the same
as Dakota's; the cache has evicted the content, which no change in the
project can fix. A miss above it still traces to its real cause.

With --allow, a file of accepted causes (one element name or fnmatch
pattern per line, `#` starts a comment), each cause is marked accepted or
new. With --fatal the script exits 2 when a cause is new, so a pull request
that moves the project away from Dakota fails until the cause is fixed or
listed with a reason.

Usage:
    alignment_check.py --show SHOW --artifacts ARTIFACTS [--times FILE ...]
                       [--undeliverable FILE] [--allow FILE] [--fatal]
                       [--markdown OUT] [--json OUT] [--title TITLE]
"""

import argparse
import fnmatch
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import graph_plan  # noqa: E402


def is_junction(name: str) -> bool:
    """`gnome-build-meta.bst:core/gvfs.bst` is a junction element; `tuna/x.bst` is not."""
    return ".bst:" in name


def minutes(times: dict[str, list[int]]) -> tuple[dict[str, float], float]:
    known = {k: statistics.median(v) / 60 for k, v in times.items() if v}
    return known, (statistics.median(known.values()) if known else 1.0)


def check(
    elements: list[graph_plan.Element],
    available: dict[str, bool],
    times: dict[str, list[int]],
    undeliverable: frozenset[str] = frozenset(),
) -> dict:
    """Junction misses grouped by source, with build minutes. An undeliverable
    element has a key that a cache lists, so it is aligned: it is counted on
    its own, and it is never the source of a miss above it."""
    known, default = minutes(times)
    todo = {e.name for e in elements if not e.cached and not available.get(e.name, False)}
    evicted = sorted(n for n in todo & undeliverable if is_junction(n))
    todo -= undeliverable
    sources: dict[str, frozenset[str]] = {}
    # Stage order: dependencies come first.
    for e in elements:
        if e.name not in todo:
            continue
        found: set[str] = set()
        for d in e.deps:
            if d not in todo:
                continue
            found |= sources.get(d, frozenset()) if is_junction(d) else {d}
        sources[e.name] = frozenset(found or {e.name})
    misses = sorted(n for n in todo if is_junction(n))
    cost = {n: known.get(n, default) for n in misses}
    by_source: dict[str, list[str]] = {}
    for m in misses:
        for s in sources[m]:
            by_source.setdefault(s, []).append(m)
    rows = []
    for s, forced in by_source.items():
        forced.sort(key=lambda n: -cost[n])
        rows.append(
            {
                "source": s,
                "kind": "junction element" if is_junction(s) else "project element",
                "misses": len(forced),
                "minutes": round(sum(cost[n] for n in forced), 1),
                "elements": forced,
            }
        )
    rows.sort(key=lambda r: (-r["minutes"], r["source"]))
    junction_total = sum(1 for e in elements if is_junction(e.name))
    return {
        "junction_elements": junction_total,
        "misses": len(misses),
        "minutes": round(sum(cost.values()), 1),
        "sources": rows,
        "evicted": evicted,
        "evicted_minutes": round(sum(known.get(n, default) for n in evicted), 1),
    }


def read_allow(path: Path | None) -> list[str]:
    if not path or not path.is_file():
        return []
    patterns = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            patterns.append(line)
    return patterns


def read_undeliverable(path: Path | None) -> frozenset[str]:
    if not path or not path.is_file():
        return frozenset()
    return frozenset(line.strip() for line in path.read_text().splitlines() if line.strip())


def mark_allowed(result: dict, patterns: list[str]) -> list[str]:
    """Set `accepted` on each cause; return the causes that are new."""
    new = []
    for r in result["sources"]:
        r["accepted"] = any(fnmatch.fnmatchcase(r["source"], p) for p in patterns)
        if not r["accepted"]:
            new.append(r["source"])
    result["new_causes"] = new
    return new


# pragma: no mutate start
def markdown(result: dict, title: str = "") -> str:
    head = "### Alignment with the public caches" + (f": {title}" if title else "")
    evicted = ""
    if result["evicted"]:
        evicted = (
            f"\n**{len(result['evicted'])} more elements are listed by a cache that no longer has their "
            f"content**, about {result['evicted_minutes']:.0f} min of build time. Their keys match, so this "
            "is not a change in the project.\n"
        )
    if not result["misses"]:
        if evicted:
            total = result["junction_elements"]
            return f"{head}\n\nAll {total} junction elements have a key that a cache lists.\n{evicted}"
        return (
            f"{head}\n\nAll {result['junction_elements']} junction elements are on a remote cache. "
            "Nothing from freedesktop-sdk or gnome-build-meta is rebuilt.\n"
        )
    lines = [
        head,
        "",
        f"**{result['misses']} of {result['junction_elements']} junction elements are on no remote cache**, "
        f"about {result['minutes']:.0f} min of build time. Each row is a change that causes misses; "
        "an element with two causes is in both rows.",
        "",
        "| Cause | Status | Kind | Misses | Minutes | Largest |",
        "|---|---|---|---|---|---|",
    ]
    # New causes first, so a long table still shows what fails the check.
    rows = sorted(result["sources"], key=lambda r: r.get("accepted", False))
    for r in rows[:20]:
        largest = ", ".join(f"`{n.split(':')[-1]}`" for n in r["elements"][:4])
        status = "accepted" if r.get("accepted") else "**new**"
        lines.append(
            f"| `{r['source']}` | {status} | {r['kind']} | {r['misses']} | {r['minutes']:.0f} | {largest} |"
        )
    if len(rows) > 20:
        lines.append(f"| … {len(rows) - 20} more | | | | | |")
    lines += [
        "",
        "A project element causes misses when it overrides a junction element or a junction element "
        "depends on it. A junction element that is its own cause was changed by a patch or an option, "
        "is not in Dakota's graph (Dakota never builds it), or the remote has not built it yet.",
    ]
    new = result.get("new_causes")
    if new:
        lines += [
            "",
            f"**{len(new)} new cause(s).** Make the graph match Dakota's again, or add the cause to "
            "`.github/dakota-alignment-allow.txt` with a comment that says why the project needs it.",
        ]
    return "\n".join(lines) + "\n" + evicted


# pragma: no mutate end
# pragma: no mutate start
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--show", type=Path, required=True)
    p.add_argument("--artifacts", type=Path, required=True)
    p.add_argument("--times", type=Path, action="append", default=[])
    p.add_argument("--title", default="")
    p.add_argument("--undeliverable", type=Path, help="elements a cache lists but cannot deliver")
    p.add_argument("--allow", type=Path, help="file of accepted causes (names or fnmatch patterns)")
    p.add_argument("--fatal", action="store_true", help="exit 2 when a cause is not accepted")
    p.add_argument("--markdown", type=Path)
    p.add_argument("--json", type=Path)
    a = p.parse_args(argv)
    elements = graph_plan.parse_show(a.show.read_text())
    if not elements:
        print("alignment_check: no dependency data in the bst show output", file=sys.stderr)
        return 1
    available = graph_plan.read_availability(a.artifacts.read_text())
    times: dict[str, list[int]] = {}
    for t in a.times:
        if t.is_file():
            for k, v in json.loads(t.read_text()).get("seconds", {}).items():
                times[k] = times.get(k, []) + [int(s) for s in v]
    result = check(elements, available, times, read_undeliverable(a.undeliverable))
    new = mark_allowed(result, read_allow(a.allow))
    text = markdown(result, a.title)
    print(text)
    if a.markdown:
        a.markdown.write_text(text)
    if a.json:
        a.json.write_text(json.dumps(result, indent=1) + "\n")
    if a.fatal and new:
        causes = " ".join(new)
        print(f"::error::{len(new)} new cause(s) of cache misses against Dakota: {causes}", file=sys.stderr)
        return 2
    return 0


# pragma: no mutate end
if __name__ == "__main__":
    sys.exit(main())
