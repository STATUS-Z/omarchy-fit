# btop++ UX/UI feature inventory

Enumerated from `github.com/aristocratos/btop` source. This is the checklist the
scorecard scores against, so the scorecard cannot quietly omit a category where
omafit is weak.

## Measured surface (source facts)

| dimension | count | where |
|---|---|---|
| config keys | 111 | `btop_config.cpp` |
| menu entries | 153 | `btop_menu.cpp` |
| keybindings | 44 | `btop_input.cpp` + menu hints |
| panels/boxes | 5 | cpu, mem, net, proc, gpu |
| graph draw calls | 40 | `Draw::Graph` in `btop_draw.cpp` |
| themes | 50 | `themes/*.theme` |
| colour slots per theme | 145 | `theme[key]` keys |
| graph symbols | 4 | braille, block, tty, none |
| presets | 5 | config `presets` |
| mouse | yes | `?1002h` / `?1003h` / `?1006h` |

## Feature list, by category

### 1. Layout and composition
- shown_boxes — choose which panels appear
- presets (5) — saved arrangements
- cpu_single_graph / cpu_bottom — CPU panel arrangement
- cpu_graph_upper / cpu_graph_lower — split CPU graph
- cpu_invert_lower — invert lower graph
- mem_graphs — memory as graph or bars
- mem_below_net — reorder memory and network
- io_graph_combined — combined IO graph
- swap_upload_download — swap up/down display
- rounded_corners — box corner style
- proc_left — process list on the left
- show_disks / disks_filter / disks_order
- shown_gpus (6 slots) / custom_gpu_name0..5
- gpu_mirror_graph
- cpu_core_map — per-core mini map

### 2. Graphs and history
- graph_symbol (global) + per-panel overrides for cpu, gpu, mem, net, proc
- graph symbols: braille, block, tty, none
- proc_gradient / proc_cpu_graphs / proc_colors
- io_graph_speeds — thresholds for IO graph scaling
- net_sync / net_auto — network graph autoscaling
- net_download / net_upload — manual graph scales

### 3. Process panel
- proc_sorting (multiple sort keys)
- proc_reversed
- proc_tree / proc_tree_auto_collapse
- proc_per_core
- proc_mem_bytes
- proc_aggregate
- proc_filter / proc_filtering / proc_filter_kernel
- proc_followed / proc_follow_detailed / update_following
- proc_start / proc_command / proc_banner_shown
- proc_last_selected / proc_selected
- pause_proc_list
- detailed_pid / restore_detailed_pid / should_selection_return_to_followed
- only_physical
- keep_dead_proc_usage

### 4. Colour and theme
- color_theme (50 shipped)
- theme_background
- truecolor
- rounded_corners
- lowcolor
- 145 colour slots per theme
- per-panel box colours (cpu_box, mem_box, net_box, proc_box)

### 5. Typography and units
- base_10_sizes / base_10_bitrate
- temp_scale (C/F/K)
- freq_mode
- clock_format
- show_uptime
- proc_mem_bytes
- vim_keys

### 6. Interaction
- 44 keybindings
- mouse: click, scroll, drag
- disable_mouse
- terminal_sync (synchronized output)
- force_tty
- tty_mode
- F1/? and F2/o menu keys
- Home/End, PgUp/PgDn, arrows
- Esc/m menu, q quit, ctrl+c

### 7. Data sources and hardware
- check_temp / cpu_sensor / show_coretemp
- show_cpu_freq / show_cpu_watts
- show_battery / selected_battery / show_battery_watts
- show_gpu_info / nvml_measure_pcie_speeds / rsmi_measure_pcie_speeds
- show_io_stat
- show_swap
- zfs_arc_cached / zfs_hide_datasets / use_fstab
- disk_free_priv
- net_iface
- background_update
- update_ms

### 8. Persistence and config
- save_config_on_exit
- log_level
- disable_presets
- selected_depth / selected_name

### 9. Help and discoverability
- F1 help screen
- menu with 153 labelled entries
- keybinding hints inline on panels
- option descriptions in the menu

## omafit equivalent surface

| dimension | count |
|---|---|
| config keys | 3 (bundle_path, update_ms, theme) |
| menu entries | 22 |
| keybindings | 10 |
| panels | 7 |
| graphs | 4 |
| themes | 1 (follows Omarchy) |
| colour slots | 6 used of ~40 in btop.theme |
| presets | 4 |
| mouse | yes |

## What this means

btop++ is a general machine monitor with 111 configuration points because a
machine monitor must adapt to hardware it did not anticipate: different GPUs,
batteries, disks, sensors, filesystems. omafit watches one daemon's bundle, whose
schema is fixed, so most of those 111 keys have no meaning for it.

The honest comparison scores what both can have, and marks the rest as
not-applicable rather than as a win or a loss. Where omafit could match btop++ and
does not — graphs, themes, keybindings, menu depth — that is a real gap and the
scorecard reports it as one.
