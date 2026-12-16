"""macOS and Windows treat file names that differ only in capitalisation as the same file, Linux doesn't:
`desktop/src/ListenMode.tsx` beside `listenMode.ts` built here and broke the 20261216.4 macOS release."""

import subprocess
from collections import defaultdict
from pathlib import Path


def test_no_two_tracked_files_differ_only_in_case():
    root = Path(__file__).resolve().parent.parent
    files = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True).stdout.split("\n")
    seen = defaultdict(list)
    for name in filter(None, files):
        seen[name.lower()].append(name)
    clashes = [names for names in seen.values() if len(names) > 1]
    assert clashes == [], f"these names clash on macOS/Windows: {clashes}"
