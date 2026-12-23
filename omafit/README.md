# omafit

A btop-style monitor for **omarchy-fit**, not for the host’s CPU and RAM.

btop++ watches the machine. omafit watches the execution plane: reader, siphon,
boost, deadline, fabric, and v-power. The numbers come from
`/var/lib/omarchy-fit/bundle.json` (and `model.json` beside it). The formulas
F-053, F-052, F-049, F-050, and F-046 already ran in the daemon. This window
does not re-run them.

## Keyboard (btop’s menu)

| Key | Action |
|-----|--------|
| `Esc` / `m` | Menu: **Options**, **Help**, **Quit** |
| `↑` `↓` `Enter` | Move in the menu and pick |
| `1` `2` `3` `4` | Presets (all / reader+siphon+v-power / reader+boost+deadline / reader only) |
| `Tab` | Select the next box |
| `R` | Re-read the bundle now |
| `V` | Probe v-power (never automatic; a missing binary is a refusal with a reason) |
| `?` | Help overlay |
| `Q` | Quit |

Options (update rate, which boxes are shown) save to `~/.config/omafit/omafit.json`.

## Bar plugin

The bar widget lives in `~/.config/omarchy/plugins/local.omafit.omafit`. It is
the runcat sprite, tinted as a traffic light from the same bundle:

- **Full green** — running perfect (lawful cell, under 80% of budget, daemon writing).
- **Yellow** — tight budget, stale channel, or no bundle yet.
- **Full red** — **when running like shit** (over budget or unlawful cell).

Hover shows the numbers. Left click runs `omarchy-launch-or-focus-tui omafit`.

Cat artwork is from win0err/gnome-runcat (GPL-3.0), the same source runcat uses.

## Build

```
./bin/test
cmake --install build --prefix ~/.local
```
