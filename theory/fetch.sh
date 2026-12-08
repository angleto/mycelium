#!/bin/sh
# Download the Symbolum release named in theory/symbolum.pin into DIR,
# verify its digest, unpack it, and print the SYMBOLUM_HOME to export.
# A DIR that already holds that release unpacked is reused, which is how CI
# caches it. A digest that does not match stops here: the checker is the
# instrument every theorem is judged by, and an unverified one judges nothing.
#
#   SYMBOLUM_HOME=$(theory/fetch.sh DIR) theory/check.sh
set -eu
dir=${1:?name a directory to hold the Symbolum release}
pin="$(dirname "$0")/symbolum.pin"
version=$(sed -n 's/^version=//p' "$pin")
digest=$(sed -n 's/^sha256=//p' "$pin")
home="$dir/symbolum-$version"
if [ -x "$home/bin/symbolum-check" ]; then
  echo "$home"
  exit 0
fi
mkdir -p "$dir"
tgz="$dir/symbolum-$version.tgz"
curl -sSfL -o "$tgz" "https://github.com/angleto/symbolum/releases/download/$version/symbolum-$version.tgz"
echo "$digest  $tgz" | sha256sum -c - >&2
tar xzf "$tgz" -C "$dir"
rm -f "$tgz"
[ -x "$home/bin/symbolum-check" ] || { echo "fetch.sh: $home/bin/symbolum-check missing after unpacking" >&2; exit 1; }
echo "$home"
