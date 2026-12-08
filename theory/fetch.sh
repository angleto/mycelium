#!/bin/sh
# Verify the Symbolum release named in theory/symbolum.pin, unpack it into a
# fresh directory, and print the SYMBOLUM_HOME to export.
#
# DIR holds the release's tarball, never an unpacked tree. The tarball is
# downloaded only when DIR does not hold it, which is how CI caches it, but
# its digest is checked on every run and the tree is unpacked anew each time.
# Before task 74342213 was corrected, an unpacked tree found in DIR was
# trusted as it stood: a cache restored with a replaced bin/symbolum-check
# passed a false theorem, and the digest had been checked only on the run
# that downloaded it. The checker is the instrument every theorem is judged
# by, so it is the one thing never taken on trust.
#
#   SYMBOLUM_HOME=$(theory/fetch.sh DIR) theory/check.sh
set -eu
dir=${1:?name a directory to hold the Symbolum release tarball}
pin="$(dirname "$0")/symbolum.pin"
version=$(sed -n 's/^version=//p' "$pin")
digest=$(sed -n 's/^sha256=//p' "$pin")
mkdir -p "$dir"
tgz="$dir/symbolum-$version.tgz"
if [ ! -f "$tgz" ]; then
  curl -sSfL -o "$tgz.part" "https://github.com/angleto/symbolum/releases/download/$version/symbolum-$version.tgz"
  mv "$tgz.part" "$tgz"
fi
if ! echo "$digest  $tgz" | sha256sum -c - >&2; then
  # A tarball that does not match is not kept: the next run downloads again.
  rm -f "$tgz"
  echo "fetch.sh: $tgz does not match the digest in symbolum.pin" >&2
  exit 1
fi
out=$(mktemp -d "${TMPDIR:-/tmp}/symbolum.XXXXXX")
tar xzf "$tgz" -C "$out"
home="$out/symbolum-$version"
[ -x "$home/bin/symbolum-check" ] || { echo "fetch.sh: $home/bin/symbolum-check missing after unpacking" >&2; exit 1; }
echo "$home"
