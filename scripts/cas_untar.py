#!/usr/bin/env python3
"""Extract a BuildStream CAS tar stream and refuse damaged objects.

Usage: zstd -d -c cas.tar.zst | cas_untar.py <cache_dir>

A CAS object is a file `cas/objects/<2 hex>/<62 hex>` and its name is the
SHA-256 of its content. buildbox-casd and BuildStream trust that name and do
not read the content again. Restores that the registry cut left a truncated
object on disk, the next archive carried it on, and a later build mapped a
short libLLVM and died with SIGBUS (tuna-os/brussels run 45560680452). So
this script:

- writes an object only after its content matches its name;
- drops an object that does not match, with a warning. BuildStream then
  finds the artifact incomplete and pulls or builds it again;
- keeps an object that is already on disk when its size is the same, and
  replaces it when the size differs;
- writes each file under a temporary name first, so a stream that stops
  leaves no short file.

The extraction itself is cas_transport.untar, which cas_bootstrap.py uses
too; this file is its command line for the workflow restore.

Exit code: 0 when the whole stream was read, also when objects were dropped.
"""

import argparse
import os
import sys

from cas_transport import untar as extract  # noqa: F401  (one owner: cas_transport)
from cas_transport import write_object  # noqa: F401


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("cache_dir")
    args = parser.parse_args(argv)
    os.makedirs(args.cache_dir, exist_ok=True)
    written, dropped = extract(sys.stdin.buffer, args.cache_dir)
    print(f"cas_untar: {written} objects written, {dropped} dropped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
