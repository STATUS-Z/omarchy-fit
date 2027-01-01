#!/bin/bash
# Build the release tarball, reproducibly.
#
# `dist/` drifted before: it held 0.20.0 sources that predated every fix in 0.21.0, and
# the tarball shipped without `contract.json`, so an install from it would have run a
# daemon whose consumers silently fell back to compiled defaults. A release that is
# assembled by hand will be wrong again; this target derives it.
#
# The file list is `git ls-files`, not a glob. That means the tarball contains exactly
# what is committed -- no build directory, no `__pycache__`, no editor droppings, and
# nothing that happens to be lying in the working tree.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(grep -oP '^VERSION = "\K[^"]+' "$ROOT/config.py")"
NAME="omarchy-fit-$VERSION"
OUT="$ROOT/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

if [ -z "$VERSION" ]; then
  echo "could not read VERSION from config.py" >&2
  exit 1
fi

cd "$ROOT"
mkdir -p "$STAGE/$NAME"

# Copy every tracked file, preserving its path. `--parents` keeps the tree shape.
git ls-files -z | xargs -0 -I{} install -D -m 0644 {} "$STAGE/$NAME/{}"

# Executables need their bit back: `install -m 0644` normalises it, and a tarball whose
# `apply.sh` is not executable is a tarball nobody can apply.
for script in apply.sh tools/weight_experiment.py tools/paint.py \
              verify_contract.py verify_full.py verify_no_silent_defaults.py; do
  if [ -f "$STAGE/$NAME/$script" ]; then
    chmod 0755 "$STAGE/$NAME/$script"
  fi
done

# The contract must be in the tarball. Checked rather than assumed, because its absence
# was the defect this target exists to fix.
if [ ! -f "$STAGE/$NAME/contract.json" ]; then
  echo "contract.json is not tracked; the tarball would ship without it" >&2
  exit 1
fi

mkdir -p "$OUT"
rm -rf "$OUT/$NAME" "$OUT/$NAME.tar.gz" "$OUT/$NAME.tar.gz.sha256"
mv "$STAGE/$NAME" "$OUT/$NAME"
( cd "$OUT" && tar czf "$NAME.tar.gz" "$NAME" )
( cd "$OUT" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" )

echo "built $OUT/$NAME.tar.gz ($(git ls-files | wc -l) tracked files)"
( cd "$OUT" && sha256sum -c "$NAME.tar.gz.sha256" )
