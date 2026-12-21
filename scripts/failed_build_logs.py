#!/usr/bin/env python3
"""Print the failed BuildStream elements and the tails of their build logs."""

import argparse
import re
import sys
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;]*m")
FAILED_BUILD = re.compile(
    r"^\[[^]]+\]\[[^]]+\]\[[^]]*\]\[\s*build:(?P<element>.+?)\s*\]"
    r"\s+FAILURE\s+(?P<log>\S+)\s*$"
)


def failed_elements(text):
    """Return unique (element, detailed-log path) pairs from a BuildStream log."""
    failures = []
    seen = set()
    for line in ANSI.sub("", text).splitlines():
        match = FAILED_BUILD.match(line)
        if match:
            failure = (match.group("element"), match.group("log"))
            if failure not in seen:
                seen.add(failure)
                failures.append(failure)
    return failures


def find_log(log_path, directories):
    """Find a detailed log under one of the supplied BuildStream log roots."""
    relative_path = Path(log_path)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        return None
    for directory in directories:
        candidate = directory / relative_path
        if candidate.is_file():
            return candidate
    return None


def report(build_log, directories, tail_lines=200):
    """Format failed elements and the tail of each available detailed log."""
    build_text = build_log.read_text(errors="replace")
    failures = failed_elements(build_text)
    if not failures:
        return f"No failed BuildStream elements found in {build_log}.\n"

    lines = [f"Failed BuildStream elements from {build_log}:"]
    for element, log_path in failures:
        lines.append(f"- {element}")
        detailed_log = find_log(log_path, directories)
        if detailed_log is None:
            lines.append(f"  Detailed BuildStream log not found: {log_path}")
            continue
        log_lines = detailed_log.read_text(errors="replace").splitlines()
        lines.append(f"  Last {tail_lines} lines of {detailed_log}:")
        lines.extend(f"    {line}" for line in log_lines[-tail_lines:])
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_log", type=Path)
    parser.add_argument("--log-dir", action="append", type=Path, default=[])
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)

    output = report(args.build_log, args.log_dir)
    print(output, end="")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as summary_file:
            summary_file.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
