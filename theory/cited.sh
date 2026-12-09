#!/bin/sh
# Print every capitalised name the README cites in backticks, one per line, as
# "<document> <NAME>", where <document> is the .sym file named in the heading
# of the slice the citation sits in ("-" before the first slice).
#
# This is the one reader of the README's citations. check.sh uses the names to
# prove that each one still exists in the theory; untested.sh uses the pairs to
# find the theorems no test names. Two readers of the same list would drift
# apart without anyone noticing, so both go through this file (task afe570cd).
#
# The document matters only for a name more than one document declares:
# CREATE_OK, INV_AT and RUN_KEEPS each exist in Workflow.sym and Close.sym, and
# a test of one says nothing about the other.
set -eu
cd "$(dirname "$0")"
awk '
  /^## / {
    doc = "-"
    if (match($0, /`[A-Za-z]+\.sym`/)) doc = substr($0, RSTART + 1, RLENGTH - 2)
  }
  {
    line = $0
    while (match(line, /`[A-Z][A-Z0-9_]+`/)) {
      print doc, substr(line, RSTART + 1, RLENGTH - 2)
      line = substr(line, RSTART + RLENGTH)
    }
  }
' README.md | sort -u
