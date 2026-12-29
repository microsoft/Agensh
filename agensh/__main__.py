"""`agensh ...` (bin/agensh), `python -m agensh ...`."""

import sys
from pathlib import Path

if __package__ in (None, ''):
    # Run as a file: the tree is what imports are found in, not this directory.
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from agensh.cli import main

if __name__ == '__main__':
    sys.exit(main())
