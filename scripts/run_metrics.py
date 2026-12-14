#!/usr/bin/env python3
"""Measure one multirunner-build.yml run (bst-ci#142, section 9).

Usage:
    python3 scripts/run_metrics.py <owner/repo> <run_id> [--logs DIR] [--json]

Reads job and step timings from the GitHub API (`gh api`). With --logs, also
reads the build logs of that run (from
`gh run download <id> -p 'build-logs-*' -p 'plan-report-*'`)
and counts element builds: how often each element was built, and the build
time. It also reads a plan-report.json in DIR if the run uploaded one.

The numbers this prints are the ones #142 measures each step against:
runner minutes per job kind, no-op chunk duration, queue wait, and the
duplicate factor (element builds / distinct elements, weighted by time).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

# [HH:MM:SS][elapsed][key][ build:<element> ] SUCCESS <path>-build.<ts>.log
BUILD_DONE = re.compile(
    r"^\[[0-9:]+\]\[(?P<elapsed>[0-9:]+)\]\[(?P<key>[0-9a-f]+)\]\[\s*build:(?P<element>\S+)\s*\]\s+"
    r"(?P<status>SUCCESS|FAILURE)\s+\S+-build\.[0-9-]+\.log\s*$"
)


def _seconds(hms: str) -> int:
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _minutes(start: str | None, end: str | None) -> float | None:
    a, b = _ts(start), _ts(end)
    return round((b - a).total_seconds() / 60, 1) if a and b else None


def job_kind(name: str) -> str:
    n = name.lower()
    if "planning" in n:
        return "planning"
    if "build_core" in n:
        return "core"
    if "chunk" in n or n.startswith("multirunner / build "):
        return "chunk"
    if "final" in n and "sign" not in n:
        return "final"
    return "other"


# Where a run's time goes (bst-ci#152). First match wins; order matters,
# because "Restore BuildStream sources" is setup but "Restore Core Cache" is
# CAS transport.
PHASES = ("queue", "setup", "restore", "build", "push", "export", "other")
_PHASE_RULES = (
    ("setup", re.compile(
        r"free disk|checkout|check out bst-ci|set up|setup|login|podman pull"
        r"|restore buildstream sources|save buildstream sources|validate|install",
        re.I,
    )),
    ("restore", re.compile(r"restore|download and merge|merge cas|check ghcr", re.I)),
    ("push", re.compile(r"push|archive|upload|salvage", re.I)),
    ("export", re.compile(r"export|chunkify|lint|sign|publish|cosign|tag ", re.I)),
    ("build", re.compile(r"build|generate build matrix|plan", re.I)),
)


def step_phase(name: str) -> str:
    for phase, rule in _PHASE_RULES:
        if rule.search(name):
            return phase
    return "other"


def _job_phases(job: dict) -> dict[str, float]:
    out = dict.fromkeys(PHASES, 0.0)
    out["queue"] = _minutes(job.get("created_at"), job.get("started_at")) or 0.0
    for s in job.get("steps") or []:
        if s.get("conclusion") in (None, "skipped"):
            continue
        out[step_phase(s["name"])] += _minutes(s.get("started_at"), s.get("completed_at")) or 0.0
    return out


def critical_path(jobs: list[dict]) -> list[dict]:
    """The chain of jobs that set the wall time, latest first then reversed.

    Starting from the job that finished last, step back each time to the job
    that finished last before this one started. Jobs in a run wait for their
    needs, so this follows planning -> core -> slowest chunk -> final.
    """
    done = [
        j for j in jobs
        if j.get("started_at") and j.get("completed_at") and j.get("conclusion") != "skipped"
    ]
    if not done:
        return []
    path = [max(done, key=lambda j: _ts(j["completed_at"]))]
    while True:
        created = _ts(path[-1]["created_at"])
        before = [j for j in done if _ts(j["completed_at"]) <= created and j not in path]
        if not before:
            break
        path.append(max(before, key=lambda j: _ts(j["completed_at"])))
    return path[::-1]


def summarize_phases(jobs: list[dict]) -> dict:
    """Minutes per phase on the critical path, and runner minutes per phase."""
    path = critical_path(jobs)
    on_path = dict.fromkeys(PHASES, 0.0)
    for j in path:
        for k, v in _job_phases(j).items():
            on_path[k] += v
    runner = dict.fromkeys(PHASES, 0.0)
    for j in jobs:
        if j.get("conclusion") == "skipped":
            continue
        for k, v in _job_phases(j).items():
            if k != "queue":
                runner[k] += v
    rnd = lambda d: {k: round(v, 1) for k, v in d.items()}  # noqa: E731
    return {
        "critical_path": [j["name"] for j in path],
        "critical_path_minutes": rnd(on_path),
        "runner_minutes": rnd(runner),
        "path_jobs": [
            {"name": j["name"], **rnd(_job_phases(j))} for j in path
        ],
    }


def phases_markdown(result: dict) -> str:
    ph = result["phases"]
    cp, rn = ph["critical_path_minutes"], ph["runner_minutes"]
    lines = [
        f"### Run {result['run_id']}: where the time went",
        "",
        f"Wall time {result['wall_minutes']} min, runner time {result['runner_minutes']} min. "
        "The wall time follows the chain of jobs that each waited for the one before: "
        + " → ".join(f"`{n}`" for n in ph["critical_path"]) + ".",
        "",
        "| Phase | On that chain (min) | All runners (min) |",
        "|---|---|---|",
    ]
    for k in PHASES:
        if cp[k] or rn.get(k):
            lines.append(f"| {k} | {cp[k]} | {rn[k] if k != 'queue' else '–'} |")
    lines += ["", "| Job on the chain | " + " | ".join(PHASES) + " |", "|---" * (len(PHASES) + 1) + "|"]
    for j in ph["path_jobs"]:
        lines.append(f"| {j['name']} | " + " | ".join(str(j[k]) for k in PHASES) + " |")
    if "builds" in result:
        b = result["builds"]
        lines += [
            "",
            f"{b['element_builds']} element builds of {b['distinct_elements']} elements, "
            f"{round(b['build_hours'] * 60)} min in total "
            f"({round(b['build_hours_if_once'] * 60)} min if each were built once).",
        ]
    if "element_cache" in result:
        ec = result["element_cache"]
        lines += [
            "",
            f"Element cache: pulled {ec['pulled']}, pushed {ec['pushed']}, "
            f"skipped pushes {len(ec['skipped_pushes'])}, "
            f"bst startup {ec['bst_startup_avg_seconds']}s avg / "
            f"{ec['bst_startup_total_seconds']}s total across {ec['batches']} batch(es).",
        ]
        if ec["trusted_skipped_pushes"]:
            lines.append("")
            lines.append("**Skipped pushes on trusted ref:**")
            for item in ec["trusted_skipped_pushes"]:
                lines.append(
                    f"- `{item['element']}` (`{item['key'][:12]}`): {item['reason']}"
                )
    return "\n".join(lines) + "\n"


def parse_build_logs(paths: list[Path]) -> list[dict]:
    """Element builds in the given logs: element, key, seconds, status, log."""
    builds = []
    for path in paths:
        seen = set()
        for line in path.read_text(errors="replace").splitlines():
            m = BUILD_DONE.match(line)
            if not m:
                continue
            # The summary at the end of a log repeats failure lines.
            ident = (m["element"], m["key"], m["status"], m["elapsed"])
            if ident in seen:
                continue
            seen.add(ident)
            builds.append({
                "element": m["element"],
                "key": m["key"],
                "seconds": _seconds(m["elapsed"]),
                "status": m["status"],
                "log": path.name,
            })
    return builds


def summarize_builds(builds: list[dict]) -> dict:
    ok = [b for b in builds if b["status"] == "SUCCESS"]
    by_element: dict[str, list[dict]] = defaultdict(list)
    for b in ok:
        by_element[b["element"]].append(b)
    total = sum(b["seconds"] for b in ok)
    # One build per element, at its slowest build in this run. #142 section
    # 4.3 counts it this way; it gives the lowest duplicate factor.
    once = sum(max(x["seconds"] for x in v) for v in by_element.values())
    repeats = sorted(
        ((e, len(v), sum(x["seconds"] for x in v)) for e, v in by_element.items() if len(v) > 1),
        key=lambda t: -t[2],
    )
    return {
        "element_builds": len(ok),
        "distinct_elements": len(by_element),
        "failed_builds": sum(1 for b in builds if b["status"] == "FAILURE"),
        "build_hours": round(total / 3600, 2),
        "build_hours_if_once": round(once / 3600, 2),
        "duplicate_factor_count": round(len(ok) / len(by_element), 2) if by_element else 1.0,
        "duplicate_factor_time": round(total / once, 2) if once else 1.0,
        "top_repeats": [{"element": e, "builds": n, "minutes": round(s / 60, 1)} for e, n, s in repeats[:10]],
    }


def summarize_jobs(jobs: list[dict]) -> dict:
    kinds: dict[str, list[dict]] = defaultdict(list)
    for j in jobs:
        if j.get("conclusion") == "skipped":
            continue
        dur = _minutes(j.get("started_at"), j.get("completed_at"))
        wait = _minutes(j.get("created_at"), j.get("started_at"))
        steps = {
            s["name"]: _minutes(s.get("started_at"), s.get("completed_at"))
            for s in j.get("steps") or []
            if s.get("conclusion") not in (None, "skipped")
        }
        kinds[job_kind(j["name"])].append({
            "name": j["name"], "conclusion": j.get("conclusion"),
            "minutes": dur, "wait": wait, "steps": steps,
        })
    out = {}
    for kind, items in kinds.items():
        mins = [i["minutes"] for i in items if i["minutes"] is not None]
        waits = [i["wait"] for i in items if i["wait"] is not None]
        step_totals: dict[str, float] = defaultdict(float)
        for i in items:
            for name, m in i["steps"].items():
                step_totals[name] += m or 0
        # A chunk that did not run "Build Chunk" had an exact-key hit.
        noop = [
            i["minutes"]
            for i in items
            if kind == "chunk" and not any(s.startswith("Build Chunk") for s in i["steps"])
        ]
        out[kind] = {
            "jobs": len(items),
            "runner_minutes": round(sum(mins), 1),
            "avg_minutes": round(sum(mins) / len(mins), 1) if mins else None,
            "max_minutes": max(mins) if mins else None,
            "total_wait_minutes": round(sum(waits), 1),
            "noop_chunks": len(noop),
            "noop_avg_minutes": round(sum(noop) / len(noop), 1) if noop else None,
            "top_steps": dict(sorted(step_totals.items(), key=lambda kv: -kv[1])[:6]),
            "conclusions": sorted({str(i["conclusion"]) for i in items}),
        }
    return out


def summarize_element_cache(paths: list[Path]) -> dict:
    """Aggregate per-job element-cache-*.json reports into a run-level summary."""
    pulled = 0
    pushed = 0
    batches = 0
    startup_values: list[float] = []
    skipped_pushes: list[dict] = []
    trusted_skipped: list[dict] = []
    for path in paths:
        data = json.loads(path.read_text())
        pulled += len(data.get("pulled", []))
        pushed += len(data.get("pushed", []))
        job_batches = data.get("batches", [])
        batches += len(job_batches)
        for batch in job_batches:
            if batch.get("bst_startup_seconds") is not None:
                startup_values.append(float(batch["bst_startup_seconds"]))
        skips = data.get("skipped_pushes", [])
        skipped_pushes.extend(skips)
        if data.get("trusted_ref"):
            trusted_skipped.extend(skips)
    total_startup = round(sum(startup_values), 2)
    avg_startup = round(total_startup / len(startup_values), 2) if startup_values else 0.0
    return {
        "pulled": pulled,
        "pushed": pushed,
        "batches": batches,
        "bst_startup_total_seconds": total_startup,
        "bst_startup_avg_seconds": avg_startup,
        "skipped_pushes": skipped_pushes,
        "trusted_skipped_pushes": trusted_skipped,
    }


def gh_json(path: str) -> dict:
    out = subprocess.run(["gh", "api", path], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("repo")
    ap.add_argument("run_id")
    ap.add_argument("--logs", type=Path, help="directory with the run's downloaded build-logs-* artifacts")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--markdown", type=Path, help="also write the phase report as Markdown here")
    args = ap.parse_args(argv)

    run = gh_json(f"repos/{args.repo}/actions/runs/{args.run_id}")
    jobs = []
    page = 1
    while True:
        data = gh_json(
            f"repos/{args.repo}/actions/runs/{args.run_id}/jobs?per_page=100&filter=latest&page={page}"
        )
        jobs += data["jobs"]
        if len(data["jobs"]) < 100:
            break
        page += 1

    result = {
        "repo": args.repo,
        "run_id": args.run_id,
        "head_sha": run["head_sha"][:7],
        "branch": run["head_branch"],
        "event": run["event"],
        "conclusion": run["conclusion"],
        "wall_minutes": _minutes(run.get("run_started_at"), run.get("updated_at")),
        "jobs": summarize_jobs(jobs),
        "phases": summarize_phases(jobs),
    }
    result["runner_minutes"] = round(sum(k["runner_minutes"] for k in result["jobs"].values()), 1)
    if args.logs:
        logs = sorted(p for p in args.logs.rglob("logs/build-*.log"))
        result["builds"] = summarize_builds(parse_build_logs(logs))
        ec_reports = sorted(args.logs.rglob("element-cache-*.json"))
        if ec_reports:
            result["element_cache"] = summarize_element_cache(ec_reports)
        reports = list(args.logs.rglob("plan-report.json"))
        if reports:
            rep = json.loads(reports[0].read_text())
            result["plan_report"] = {k: rep[k] for k in ("uncached", "round_robin", "single_owner")}
            result["plan_report"]["waves"] = len(rep["waves"])

    if args.markdown:
        args.markdown.write_text(phases_markdown(result))
    if args.json:
        json.dump(result, sys.stdout, indent=1)
        print()
    else:
        print(f"{args.repo} run {args.run_id} ({result['event']}, {result['branch']}@{result['head_sha']}): "
              f"{result['conclusion']}, wall {result['wall_minutes']} min, "
              f"runner {result['runner_minutes']} min")
        for kind, k in sorted(result["jobs"].items()):
            print(f"  {kind:8} jobs={k['jobs']:3} runner={k['runner_minutes']:7} avg={k['avg_minutes']} "
                  f"max={k['max_minutes']} wait={k['total_wait_minutes']} noop={k['noop_chunks']}"
                  + (f" (avg {k['noop_avg_minutes']} min)" if k["noop_chunks"] else ""))
        if "builds" in result:
            b = result["builds"]
            print(f"  builds: {b['element_builds']} of {b['distinct_elements']} elements, "
                  f"{b['build_hours']} h (once: {b['build_hours_if_once']} h), "
                  f"dup x{b['duplicate_factor_count']} by count, x{b['duplicate_factor_time']} by time")
        cp = result["phases"]["critical_path_minutes"]
        print("  wall by phase: " + ", ".join(f"{k} {v}" for k, v in cp.items() if v))
        if "plan_report" in result:
            p = result["plan_report"]
            print(f"  plan report: predicted round-robin x{p['round_robin']['duplicate_factor']}, "
                  f"single-owner core={p['single_owner']['core']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
