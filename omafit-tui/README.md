# omafit (terminal)

A btop-shaped **terminal** monitor for `/var/lib/omarchy-fit/bundle.json`. The
omarchy-fit daemon measures; omafit only displays. The bar plugin reads the same
bundle, so both views share one source of truth.

No window, no scene graph: alternate screen, raw mode, direct ANSI, and a
background thread that polls the bundle while the UI thread only draws.

## Build and test

```bash
bin/build
bin/test
```

`bin/test` runs the unit tests and then, under a real pty, asserts that raw mode
engages during a draw and that the terminal is restored after a panic.

## Config

`~/.config/omafit/omafit.conf` is created on first run:

```ini
bundle_path = /var/lib/omarchy-fit/bundle.json
update_ms = 500
# theme = ~/.config/omafit/themes/omarchy.theme
```

## Theme

omafit reads btop `.theme` files — `theme[key]="#RRGGBB"` — in this order:

1. `theme` from `omafit.conf`
2. `~/.config/omafit/themes/omarchy.theme`
3. `~/.local/state/omarchy/current/theme/btop.theme` (what Omarchy generates
   for the active wallpaper, so omafit follows a theme change for free)

Panels use btop's own box keys (`cpu_box`, `net_box`, `proc_box`, `mem_box`), so
an existing btop theme needs no translation.

Check what was picked up, and why:

```bash
omafit --theme-info
```

Colour is written by omafit's own backend rather than crossterm, because
crossterm treats `NO_COLOR` as a reason to emit an empty SGR and render the whole
TUI monochrome.

## Keys

| Key | Action |
|-----|--------|
| `q` / `Esc` | quit (closes an overlay first) |
| `m` | menu |
| `h` | help |
| `v` | v-power probe (`vpower.py` in the daemon tree) |
| `1`–`4` | layouts: full grid, compact, reader focus, grid |

## Launch

```bash
omafit
omarchy-launch-or-focus-tui omafit
```

The desktop entry installs with `Terminal=true`, so the app launcher opens a
terminal for it instead of a window that owns no pty.