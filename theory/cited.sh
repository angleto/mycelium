#!/bin/sh
# Print every capitalised name the README cites in backticks, one per line, as
# "<document> <NAME>", where <document> is the .sym file named in the heading
# of the slice the citation sits in ("-" before the first slice).
#
# With --rows, print instead one line per name cited in a table row and per
# test the row names, as "<line> <document> <NAME> <file.py::test>", with "-"
# for the test when the row names none. A row names a test in backticks as
# `test_file.py::test_name`, which the capitalised criterion never reads as a
# citation.
#
# This is the one reader of the README's citations. check.sh uses the names to
# prove that each one still exists in the theory; untested.sh uses the pairs to
# find the theorems no test names, and the rows to find a step lemma whose row
# does not say which test covers its step. Two readers of the same list would
# drift apart without anyone noticing, so all go through this file (task
# afe570cd).
#
# The document matters only for a name more than one document declares:
# CREATE_OK, INV_AT and RUN_KEEPS each exist in Workflow.sym and Close.sym, and
# a test of one says nothing about the other.
set -eu
cd "$(dirname "$0")"
rows=0
[ "${1-}" = --rows ] && rows=1
awk -v rows="$rows" '
  /^## / {
    doc = "-"
    if (match($0, /`[A-Za-z]+\.sym`/)) doc = substr($0, RSTART + 1, RLENGTH - 2)
  }
  !rows {
    line = $0
    while (match(line, /`[A-Z][A-Z0-9_]+`/)) {
      print doc, substr(line, RSTART + 1, RLENGTH - 2)
      line = substr(line, RSTART + RLENGTH)
    }
  }
  rows && /^\|/ {
    n = 0
    line = $0
    while (match(line, /`test_[a-z0-9_]+\.py::test_[a-z0-9_]+`/)) {
      tests[++n] = substr(line, RSTART + 1, RLENGTH - 2)
      line = substr(line, RSTART + RLENGTH)
    }
    if (n == 0) tests[++n] = "-"
    line = $0
    while (match(line, /`[A-Z][A-Z0-9_]+`/)) {
      name = substr(line, RSTART + 1, RLENGTH - 2)
      for (i = 1; i <= n; i++) print NR, doc, name, tests[i]
      line = substr(line, RSTART + RLENGTH)
    }
  }
' README.md | sort -u
