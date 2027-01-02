# local.omafit.omafit

Bar widget for the omarchy-fit monitor channel.

A running cat (same sprites as `io.github.kaiizu.runcat`) tinted like a traffic
light:

| Colour | Meaning |
|--------|---------|
| Full green | Running perfect — lawful reader, inside budget, daemon writing |
| Yellow | Tight budget, quiet daemon, or no bundle yet |
| Full red | **when running like shit** — over budget or unlawful cell |

Hover: ticks, reader budget, cell, siphon peers.  
Left click: `omarchy-launch-or-focus-tui omafit2`.

The channel is `/var/lib/omarchy-fit/bundle.json`, watched (with a slow fallback
reload because the daemon replaces the inode). Nothing here re-implements
F-053 / F-052 / F-049 / F-050 / F-046.

Sprite license: GPL-3.0, see `LICENSE` and `NOTICE.md`.
