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

# Strip the typedefs that collide with clang's builtin types or that pahole emits
# without a definition. Done in python because the patterns contain characters that
# make shell quoting fragile.
#
# `single` is the third of this family and was found the hard way: CI reported
#   vmlinux.h:37333:2: error: unknown type name 'single'
# on a kernel whose BTF carries a `single` typedef that pahole does not resolve into a
# usable declaration. Nothing in the BPF program references it, so the declaration is
# dropped rather than patched -- inventing a definition for a type we do not use would
# be guessing at the kernel's intent.
python3 - "$VMLINUX.raw" "$VMLINUX" <<'PY'
import re
import sys

src, dst = sys.argv[1], sys.argv[2]
lines = open(src, encoding="utf-8", errors="replace").read().splitlines(keepends=True)
kept = []
for line in lines:
    stripped = line.strip()
    if stripped.startswith("typedef struct __va_list_tag"):
        continue
    if stripped == "typedef __builtin_va_list va_list;":
        continue
    # pahole emits a member whose type it never defined, and the exact shape matters:
    #
    #   single double              ratio;                /*    32     8 */
    #
    # That is an x87 80-bit float whose BTF names it `single double`, which is not valid
    # C. The first two attempts at this were wrong in instructive ways: stripping
    # `typedef ... single;` removed the definition and left the reference, and requiring
    # the line to end with `;` missed this one because it ends with a comment.
    #
    # Any line naming `single` as a type is dropped, whatever follows it. Nothing in this
    # program references it, and inventing a definition would be fabricating kernel
    # semantics to satisfy a compiler.
    if re.search(r"\bsingle\b", stripped):
        continue
    kept.append(line)
open(dst, "w", encoding="utf-8").write("".join(kept))
print(f"wrote {dst} ({len(kept)} lines)")
PY

rm -f "$VMLINUX.raw"

echo "compiling $OUT"
clang -O2 -g -target bpf \
  -D__TARGET_ARCH_x86 \
  -Dva_list=__builtin_va_list \
  -I "$INCLUDE" \
  -c "$HERE/npc.bpf.c" \
  -o "$OUT"

echo "compiling ${OUT%.o}-sched_ext.o"
clang -O2 -g -target bpf \
  -D__TARGET_ARCH_x86 \
  -Dva_list=__builtin_va_list \
  -I "$INCLUDE" \
  -c "$HERE/sched_ext.bpf.c" \
  -o "${OUT%.o}-sched_ext.o"

echo "built $OUT and ${OUT%.o}-sched_ext.o"
exit 0
