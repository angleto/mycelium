"""mut.py FILE OLD NEW : replace exactly one occurrence of OLD (python-escaped) by NEW in FILE."""

import sys

path, old, new = sys.argv[1], sys.argv[2], sys.argv[3]
old = old.encode().decode("unicode_escape")
new = new.encode().decode("unicode_escape")
s = open(path).read()
n = s.count(old)
if n != 1:
    sys.exit(f"mut.py: {n} occurrences in {path}")
open(path, "w").write(s.replace(old, new))
print(f"mutated {path}")
