#!/bin/sh
# Build the eBPF NPC observation program.
#
# vmlinux.h is generated from the running kernel's BTF rather than committed:
# it is 8MB, and it must match this kernel, not whichever kernel the commit
# author had. Regenerating it is the point.
#
# Two details that cost real debugging time:
#
#   * pahole emits `typedef struct __va_list_tag __builtin_va_list[1]` and
#     `typedef __builtin_va_list va_list`, both of which conflict with clang's
#     builtin. They are stripped from the generated header.
#   * clang needs `-Dva_list=__builtin_va_list` so the remaining uses resolve.
#
# Usage:
#   ./bpf/build.sh            build bpf/npc.o
#   ./bpf/build.sh --check    report whether the toolchain is usable, build nothing
set -eu

HERE=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
INCLUDE="$HERE/include"
VMLINUX="$INCLUDE/vmlinux.h"
OUT="${1:-$HERE/npc.o}"

need() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "missing dependency: $1" >&2
    return 1
  }
}

if ! need clang || ! need pahole; then
  echo "install clang and pahole to build the BPF program" >&2
  exit 1
fi

if [ ! -r /sys/kernel/btf/vmlinux ]; then
  echo "this kernel exposes no BTF at /sys/kernel/btf/vmlinux" >&2
  echo "the NPC program cannot be compiled with CO-RE on this kernel" >&2
  exit 1
fi

if [ "${1:-}" = "--check" ]; then
  echo "clang:  $(clang --version | head -n1)"
  echo "pahole: $(pahole --version)"
  echo "btf:    /sys/kernel/btf/vmlinux present"
  echo "toolchain looks usable"
  exit 0
fi

echo "generating $VMLINUX from BTF"
mkdir -p "$INCLUDE"
pahole -F btf --compile 2>/dev/null > "$VMLINUX.raw"

# Normalise the generated header.
#
# vmlinux.h is rendered by pahole from whatever kernel the build runs on, so its
# exact text differs per machine. Two artefacts make clang reject it, and both
# appear only on some kernel/pahole combinations -- a build that works here can
# fail on a CI runner with no repository change between them:
#
#   * two typedefs that collide with clang's builtin va_list
#   * a doubled `const const`, which is not valid C. pahole emits it when the
#     kernel's BTF records a const-qualified pointer to a const type.
#
# Both are safe to rewrite because neither changes a type: collapsing a doubled
# const removes a duplicate qualifier, and the va_list typedefs are replaced by
# clang's own builtin.
#
# Deliberately narrow: only bodiless declarations that are *nested* are removed.
#
# `struct foo ;` at file scope is a forward declaration and must stay -- dropping
# one removes the only declaration of that type and a later `struct foo *` then
# fails with "incomplete type". A version of this script removed all of them and
# broke the build on exactly that error for `struct xprt_create`.
#
# Nested inside another struct, though, it is neither a forward declaration nor a
# member: clang rejects it as "declaration does not declare anything", and pahole
# emits it for a type whose members BTF does not describe. Those are removed, and
# they are identified by indentation, which is the only thing distinguishing the
# two cases in the generated text.
#
# Two forms appear, and both must be handled: a bodiless declaration
# (`struct foo ;`) and an empty body (`struct foo {};`). The bodiless form is the
# one that reaches CI, at
#
#     struct freelist_counters ;       /*    32    16 */
#
# inside another struct. Matching only the empty-body form left it in place, so
# the build failed again on exactly that line.
#
# Done in python because the patterns contain characters that make shell quoting
# fragile.
python3 - "$VMLINUX.raw" "$VMLINUX" <<'PY'
import re
import sys

src, dst = sys.argv[1], sys.argv[2]
lines = open(src, encoding="utf-8", errors="replace").read().splitlines(keepends=True)

EMPTY_NESTED = re.compile(
    r"^[ \t]+(?:struct|union)\s+[A-Za-z_]\w*\s*"
    r"(?:__attribute__\s*\(\(.*?\)\)\s*)*"
    r"(?:\{\s*\})?\s*;\s*(?:/\*.*?\*/)?\s*$"
)

# Types the kernel uses internally that pahole emits no definition for.
#
# There are none to define. An earlier version of this script tried to define
# `single`, reading
#
#     single double              ratio;                /*    32     8 */
#
# as a member of type `single`. It is not: `single` is the *member name* and
# `double` its type, and pahole dropped the leading type entirely for a struct on
# some kernels. Defining `typedef float single;` turned the line into
# `float double ratio`, which clang rejects as
#
#     error: cannot combine with previous 'type-name' declaration specifier
#
# so the guess made the error worse. The line is a pahole defect, and the only
# correct handling is to drop it: a member whose type the generator could not
# recover cannot be given a correct one by guessing, and nothing in this repository
# reads that struct.
MISSING_TYPEDEFS: dict[str, str] = {}

# A member declaration pahole emitted with its type missing, as
#
#     single double              ratio;                /*    32     8 */
#
# Here `single` is the member name and `double` its type; the leading type was
# dropped. There is no way to recover it, so the line is dropped rather than
# repaired.
#
# Anchored on the literal leading identifier `single`, which is not a C type and
# does not appear as one anywhere in the kernel tree, so this cannot match a
# legitimate member. A looser pattern -- "two identifiers before a semicolon" --
# would match every `int x;` in the header and delete the file.
TYPELESS_MEMBER = re.compile(
    r"^[ \t]+single\s+[A-Za-z_]\w*\s+[A-Za-z_]\w*\s*[;\[]"
)

kept = []
dropped_va, dropped_nested, dropped_typeless, collapsed = 0, 0, 0, 0

for line in lines:
    stripped = line.strip()

    if stripped.startswith("typedef struct __va_list_tag"):
        dropped_va += 1
        continue
    if stripped == "typedef __builtin_va_list va_list;":
        dropped_va += 1
        continue

    # Only the indented form. A bodiless declaration at column 0 is a forward
    # declaration and must stay: dropping one removes the only declaration of that
    # type, and a later `struct foo *` then fails with "incomplete type".
    if EMPTY_NESTED.match(line):
        dropped_nested += 1
        continue

    # A member whose type pahole failed to emit. Dropped, not repaired.
    if TYPELESS_MEMBER.match(line):
        dropped_typeless += 1
        continue

    if "const const" in line:
        before = line
        line = re.sub(r"\bconst\s+const\b", "const", line)
        if line != before:
            collapsed += 1

    kept.append(line)

text = "".join(kept)

# Prepend a definition for any type the header uses but never defines. Currently
# empty -- see MISSING_TYPEDEFS -- but kept as a hook so a future kernel that
# genuinely drops a typedef has somewhere to go.
added = []
for name, definition in MISSING_TYPEDEFS.items():
    uses = re.search(rf"\b{name}\b", text)
    defines = re.search(rf"typedef\b[^;]*\b{name}\s*;", text)
    if uses and not defines:
        added.append(definition)

if added:
    text = "".join(added) + text

open(dst, "w", encoding="utf-8").write(text)
print(f"wrote {dst} ({len(kept)} lines; "
      f"{dropped_va} va_list typedefs, {dropped_nested} empty nested structs, "
      f"{dropped_typeless} typeless members, "
      f"{collapsed} const const collapsed, {len(added)} missing typedefs added)")
PY

rm -f "$VMLINUX.raw"

echo "compiling $OUT"
clang -O2 -g -target bpf \
  -D__TARGET_ARCH_x86 \
  -Dva_list=__builtin_va_list \
  -I "$INCLUDE" \
  -Wno-gnu-variable-sized-type-not-at-end \
  -c "$HERE/npc.bpf.c" \
  -o "$OUT"

echo "compiling ${OUT%.o}-sched_ext.o"
clang -O2 -g -target bpf \
  -D__TARGET_ARCH_x86 \
  -Dva_list=__builtin_va_list \
  -I "$INCLUDE" \
  -Wno-gnu-variable-sized-type-not-at-end \
  -c "$HERE/sched_ext.bpf.c" \
  -o "${OUT%.o}-sched_ext.o"

echo "built $OUT and ${OUT%.o}-sched_ext.o"
exit 0
