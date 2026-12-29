#!/bin/bash
# Build a downloadable release: a tarball with everything apply.sh needs, a
# checksum, and an installer a user can curl and run.
#
# The release used to be notes only, which meant "install it" required cloning the
# repository. A release that cannot be downloaded is not a release; it is a
# changelog entry with a version number attached.
#
# Reproducible on purpose: the tarball is built from `git archive` of a committed
# revision, not from the working tree, so the artifact can be rebuilt from the tag
# and compared. The only thing that is not bit-identical between runs is the gzip
# mtime, which is pinned below.
set -euo pipefail

ROOT=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
cd "$ROOT"

VERSION=${VERSION:-$(python3 -c 'import config; print(config.VERSION)')}
REF=${REF:-HEAD}
NAME="omarchy-fit-$VERSION"
OUT=${OUT:-$ROOT/dist}

# Build from a committed revision. A tarball assembled from a dirty working tree
# cannot be reproduced from the tag, and a release artifact nobody can rebuild is
# one nobody can audit.
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "warning: working tree is dirty; the tarball is built from $REF, not from these changes" >&2
fi

rm -rf "$OUT"
mkdir -p "$OUT"
STAGE="$OUT/$NAME"
mkdir -p "$STAGE"

echo "packaging $NAME from $REF"

# Everything apply.sh reads, plus the docs and spec that explain it. Excluded on
# purpose: build outputs, the virtualenv if one exists, and the dist dir itself.
git archive "$REF" | tar -x -C "$STAGE"

# The omafit binary is a Rust build product and is not in git. Ship the source and
# let apply.sh build it, but include a prebuilt binary when one exists so an
# install on a machine without cargo still works.
if [ -x "$ROOT/omafit-tui/target/release/omafit" ]; then
  install -d "$STAGE/prebuilt"
  install -m 0755 "$ROOT/omafit-tui/target/release/omafit" "$STAGE/prebuilt/omafit"
  echo "  included prebuilt omafit ($(stat -c%s "$STAGE/prebuilt/omafit") bytes)"
fi

# The Lean proofs are in the companion repository; record the exact revision this
# release's proof claims refer to, so a reader can check them against a commit
# rather than a moving branch.
LEAN_REPO=${LEAN_REPO:-$ROOT/../darkfini-math}
if [ -d "$LEAN_REPO/.git" ]; then
  LEAN_REF=$(git -C "$LEAN_REPO" rev-parse HEAD 2>/dev/null || echo unknown)
  LEAN_DIRTY=$(git -C "$LEAN_REPO" status --porcelain 2>/dev/null | head -1 || true)
  {
    echo "darkfini-math revision: $LEAN_REF"
    if [ -n "$LEAN_DIRTY" ]; then
      echo "note: the companion tree had uncommitted changes when this was packaged"
    fi
    echo
    echo "The F-046, F-049, F-050, F-052 and F-053 proofs named in proofs.py live at"
    echo "metamathematics/lean/Optimization.lean in that revision."
  } > "$STAGE/PROOFS.txt"
  echo "  recorded darkfini-math revision ${LEAN_REF:0:12}"
fi

# An installer that works from a downloaded tarball with no repository around it.
cat > "$STAGE/install.sh" <<'INSTALL'
#!/bin/bash
# Install omarchy-fit from this unpacked release.
#
#   tar xzf omarchy-fit-*.tar.gz && cd omarchy-fit-* && sudo ./install.sh
#
# Runs the tree's own apply.sh, which is the same installer the repository uses,
# so a release install and a source install cannot diverge.
set -euo pipefail
here=$(CDPATH= cd -- "$(dirname "$0")" && pwd)

if [ "$(id -u)" -ne 0 ]; then
  echo "install.sh needs root: it installs modules under /usr/local/lib and a systemd unit" >&2
  echo "re-run as: sudo $0" >&2
  exit 1
fi

if [ ! -x "$here/apply.sh" ]; then
  echo "apply.sh is missing from this release; the tarball is incomplete" >&2
  exit 1
fi

# A prebuilt omafit avoids needing a Rust toolchain. Put it where apply.sh installs,
# and drop the source so apply.sh does not try to rebuild it.
if [ -x "$here/prebuilt/omafit" ] && ! command -v cargo >/dev/null 2>&1; then
  user=${SUDO_USER:-$(id -un)}
  home=$(getent passwd "$user" | cut -d: -f6)
  install -d "$home/.local/bin"
  install -m 0755 "$here/prebuilt/omafit" "$home/.local/bin/omafit"
  chown "$user:" "$home/.local/bin/omafit" 2>/dev/null || true
  rm -rf "$here/omafit-tui"
  echo "installed the prebuilt omafit to $home/.local/bin/omafit"
fi

exec "$here/apply.sh"
INSTALL
chmod +x "$STAGE/install.sh"

# A short readme at the archive root, because the first thing a downloader sees
# should not be a directory of sixty Python modules with no entry point.
cat > "$STAGE/README-RELEASE.md" <<RELEASE
# omarchy-fit $VERSION

## Install

\`\`\`sh
tar xzf $NAME.tar.gz
cd $NAME
sudo ./install.sh
\`\`\`

\`install.sh\` runs the tree's own \`apply.sh\`. It installs:

- the daemon modules into \`/usr/local/lib/omarchy-fit\`
- \`omarchy-fit.service\` and its induction unit
- the omafit bar plugin into \`~/.config/omarchy/plugins/\`
- the omafit TUI into \`~/.local/bin/omafit\` (from \`prebuilt/\` when present,
  otherwise built with cargo)

Nothing in \`/usr/share/omarchy/\` is modified.

## Verify

\`\`\`sh
sha256sum -c $NAME.tar.gz.sha256
\`\`\`

## What the proofs cover

F-046, F-049, F-050, F-052 and F-053 are proved in \`darkfini-math\` and their rows
are evidence level 4. F-094, F-095, F-097 and F-100 remain \`proof missing\`; see
\`PROOFS.txt\` for the exact companion revision.

## Uninstall

\`\`\`sh
sudo systemctl disable --now omarchy-fit.service
sudo rm -rf /usr/local/lib/omarchy-fit /etc/systemd/system/omarchy-fit.service
rm -rf ~/.local/bin/omafit ~/.config/omarchy/plugins/local.omafit.omafit
\`\`\`
RELEASE

# Deterministic tarball: sorted names, fixed owner, pinned mtime.
TARBALL="$OUT/$NAME.tar.gz"
tar --sort=name \
    --owner=0 --group=0 --numeric-owner \
    --mtime="@${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct "$REF")}" \
    -C "$OUT" -cf - "$NAME" | gzip -9n > "$TARBALL"

(
  cd "$OUT"
  sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256"
)

echo
echo "built:"
echo "  $TARBALL ($(stat -c%s "$TARBALL") bytes)"
echo "  $TARBALL.sha256"
echo
echo "verify with:  cd $(dirname "$TARBALL") && sha256sum -c $NAME.tar.gz.sha256"
