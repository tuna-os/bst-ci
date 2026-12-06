#!/usr/bin/env python3
"""Read the Pipeline Summary at the end of a `bst build` log.

    bst_summary.py unchanged LOG

exits 0 when the last summary in LOG shows that no queue processed an
element: nothing was built, pulled or fetched, so the local CAS holds what
it held before the build. It exits 1 when any queue processed an element,
and 2 when LOG has no summary (a build that was killed, or not a bst log).

The core job uses this to skip archiving and pushing a core CAS that is
the same as the one it restored. On Ohio that push took 12 minutes when
the core built nothing (run 47712101207).
"""

import re
import sys
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;]*m")
QUEUE = re.compile(r"^\s*(\w+) Queue:\s*processed (\d+), skipped (\d+), failed (\d+)")


def last_summary(text):
    """{queue name: processed count} from the last Pipeline Summary, or None."""
    lines = ANSI.sub("", text).splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == "Pipeline Summary"]
    if not starts:
        return None
    queues = {}
    for line in lines[starts[-1] + 1 :]:
        m = QUEUE.match(line)
        if m:
            queues[m.group(1)] = int(m.group(2))
        elif queues and line.strip():
            break
    return queues or None


def unchanged(text):
    """True when nothing was processed, False when something was, None when
    there is no summary."""
    queues = last_summary(text)
    if queues is None:
        return None
    return all(count == 0 for count in queues.values())


def main(argv):
    if len(argv) != 3 or argv[1] != "unchanged":
        print(__doc__, file=sys.stderr)
        return 2
    result = unchanged(Path(argv[2]).read_text(errors="replace"))
    if result is None:
        print(f"bst_summary: no Pipeline Summary in {argv[2]}", file=sys.stderr)
        return 2
    return 0 if result else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
