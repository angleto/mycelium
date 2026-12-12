"""cut.py FILE FIRST STOP: remove the lines of FILE from the one line containing
FIRST up to, not including, the first line after it that contains STOP."""

import sys

path, first, stop = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path) as fh:
    lines = fh.read().split("\n")
starts = [i for i, line in enumerate(lines) if first in line]
if len(starts) != 1:
    sys.exit(f"cut.py: {len(starts)} lines contain FIRST in {path}")
ends = [i for i in range(starts[0] + 1, len(lines)) if stop in lines[i]]
if not ends:
    sys.exit(f"cut.py: no STOP after FIRST in {path}")
del lines[starts[0] : ends[0]]
with open(path, "w") as fh:
    fh.write("\n".join(lines))
print(f"cut {ends[0] - starts[0]} lines of {path}")
