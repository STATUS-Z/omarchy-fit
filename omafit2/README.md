# omafit 2.0

omafit 2.0 is btop++ with the execution plane added.

## Why this exists

The first omafit was a ratatui TUI written from scratch. It scored 399/1000 on a
nine-category comparison against btop++, and the honest reading of that number is
that re-deriving a polished terminal UI is the wrong use of the effort. btop++ is
Apache-2.0, builds in two minutes on this machine, and already has 111 config keys,
153 menu entries, 44 keybindings, 50 themes and 40 graphs.

So omafit 2.0 is a **clone, not a fork**: `src/`, `themes/` and `include/` are
btop++ at commit `90b0b43` (v1.4.8), unmodified except where noted. What is added
is the part btop++ cannot have, because it does not know this project exists.

## What is added

- `src/omafit_bundle.{hpp,cpp}` -- a minimal reader for
  `/var/lib/omarchy-fit/bundle.json`. Hand-written because btop++ ships no JSON
  parser and adding a dependency to a 2 MB static binary for one file is the wrong
  trade. Every accessor returns `std::optional`, so a missing measurement reads as
  missing rather than as zero.
- `src/omafit_fabric.{hpp,cpp}` -- the execution-plane box: reader budget, siphon,
  boost, fabric capacity, deadline, overhead, and the v-power gate.

## What it proves

The two views sit side by side on purpose. btop++'s CPU and memory columns are
measured from the kernel; the fabric box is what the daemon *claims*. If v-power
creates capacity, the real columns move when the model says they should. If they do
not, the gap is visible in one screen instead of buried in a JSON file.

That is a falsification test, which is the only kind worth running on your own
claims.

## Attribution

btop++ is copyright Aristocratos and contributors, Apache-2.0. `LICENSE` is
unchanged. The added files carry a header saying so. `omafit-tui/` remains the
fallback: it is smaller, it has no build step beyond cargo, and it is the thing to
use if this ever fails to build.
