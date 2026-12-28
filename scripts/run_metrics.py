#!/usr/bin/env python3
"""Measure one multirunner-build.yml run (bst-ci#142, section 9).

Usage:
    python3 scripts/run_metrics.py <owner/repo> <run_id> [--logs DIR] [--json]
    python3 scripts/run_metrics.py --compare run-1.json run-2.json [--title T]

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


# Matrix jobs of multirunner-build.yml ("Build <job>"). The prefix before " / "
# is the caller's own job id, so do not match on it.
_OVERFLOW_JOB = re.compile(r"\bbuild core-overflow\d")
_EARLY_JOB = re.compile(r"\bbuild early\d")


def job_kind(name: str) -> str:
    n = name.lower()
    if _OVERFLOW_JOB.search(n):
        return "core"
    if _EARLY_JOB.search(n):
        return "chunk"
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
    return "\n".join(lines) + "\n"


def final_job_steps(jobs: list[dict]) -> list[dict]:
    """Every step of each build_final job with its minutes and conclusion."""
    out = []
    for j in jobs:
        if j.get("conclusion") == "skipped" or job_kind(j["name"]) != "final":
            continue
        out.append({
            "name": j["name"],
            "steps": [
                {
                    "name": s["name"],
                    "minutes": _minutes(s.get("started_at"), s.get("completed_at")),
                    "conclusion": s.get("conclusion"),
                }
                for s in j.get("steps") or []
                if s.get("conclusion") != "skipped"
            ],
        })
    return out


def compare_markdown(results: list[dict], title: str | None = None) -> str:
    """One table per scope with a column per run and a row per phase, then
    the steps of each run's build_final job side by side."""
    ids = [str(r["run_id"]) for r in results]
    head = "| Phase | " + " | ".join(ids) + " |"
    rule = "|---" * (len(ids) + 1) + "|"
    lines = [f"### {title or 'Run comparison'}", "", head.replace("Phase", "Run"), rule]
    for label, key in (("branch", "branch"), ("commit", "head_sha"), ("conclusion", "conclusion")):
        lines.append(f"| {label} | " + " | ".join(f"{r.get(key)}" for r in results) + " |")
    for label, key in (("wall (min)", "wall_minutes"), ("runner (min)", "runner_minutes")):
        lines.append(f"| {label} | " + " | ".join(f"{r.get(key)}" for r in results) + " |")
    for heading, key in (
        ("On the chain of jobs that set the wall time (min)", "critical_path_minutes"),
        ("All runners (min)", "runner_minutes"),
    ):
        lines += ["", f"#### {heading}", "", head, rule]
        for phase in PHASES:
            if key == "runner_minutes" and phase == "queue":
                continue
            cells = [r["phases"][key].get(phase, 0.0) for r in results]
            lines.append(f"| {phase} | " + " | ".join(str(c) for c in cells) + " |")

    names = []
    for r in results:
        for j in r.get("final_jobs", []):
            if j["name"] not in names:
                names.append(j["name"])
    if not names:
        lines += ["", "No run has a build_final job."]
    for name in names:
        lines += ["", f"#### Steps of `{name}`", "", head.replace("Phase", "Step"), rule]
        per_run = []
        for r in results:
            job = next((j for j in r.get("final_jobs", []) if j["name"] == name), None)
            per_run.append(None if job is None else {s["name"]: s for s in job["steps"]})
        steps = []
        for steps_of in per_run:
            for step in steps_of or {}:
                if step not in steps:
                    steps.append(step)
        for step in steps:
            cells = []
            for steps_of in per_run:
                s = (steps_of or {}).get(step)
                cells.append("–" if s is None else f"{s['minutes']} min, {s['conclusion']}")
            lines.append(f"| {step} | " + " | ".join(cells) + " |")
        for r, steps_of in zip(results, per_run, strict=True):
            if steps_of is None:
                lines.append(f"\nRun {r['run_id']} has no `{name}` job.")
    lines.append("")
    return "\n".join(lines)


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
        noop = [i["minutes"] for i in items if kind == "chunk" and "Build Chunk" not in i["steps"]]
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


def gh_json(path: str) -> dict:
    out = subprocess.run(["gh", "api", path], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("repo", nargs="?")
    ap.add_argument("run_id", nargs="?")
    ap.add_argument("--compare", nargs="+", type=Path, metavar="RUN_JSON",
                    help="print a side-by-side Markdown table of the --json outputs of several runs")
    ap.add_argument("--title", help="heading of the --compare output")
    ap.add_argument("--logs", type=Path, help="directory with the run's downloaded build-logs-* artifacts")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--markdown", type=Path, help="also write the phase report as Markdown here")
    args = ap.parse_args(argv)

    if args.compare:
        print(compare_markdown([json.loads(p.read_text()) for p in args.compare], args.title), end="")
        return 0
    if not (args.repo and args.run_id):
        ap.error("repo and run_id are required unless --compare is given")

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
        "final_jobs": final_job_steps(jobs),
    }
    result["runner_minutes"] = round(sum(k["runner_minutes"] for k in result["jobs"].values()), 1)
    if args.logs:
        logs = sorted(p for p in args.logs.rglob("logs/build-*.log"))
        result["builds"] = summarize_builds(parse_build_logs(logs))
        reports = list(args.logs.rglob("plan-report.json"))
        if reports:
            try:
                rep = json.loads(reports[0].read_text())
                result["plan_report"] = {k: rep[k] for k in ("uncached", "round_robin", "single_owner")}
                result["plan_report"]["waves"] = len(rep["waves"])
                # The text report reads these two, so a bad file must fail here, not at the print.
                for section, key in (("round_robin", "duplicate_factor"), ("single_owner", "core")):
                    if not isinstance(rep[section], dict):
                        raise ValueError(f"{section} is not an object")
                    if key not in rep[section]:
                        raise KeyError(f"{section}.{key}")
            except (ValueError, KeyError, TypeError) as e:
                what = f"lacks the key {e}" if isinstance(e, KeyError) else f"is not a plan report ({e})"
                ap.error(f"{reports[0]} {what}")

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
