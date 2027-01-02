use anyhow::Result;
use crossterm::event::{
    self, Event, KeyCode, KeyModifiers, MouseButton, MouseEventKind,
};
use omafit::collector::{spawn_collector, Feed, SharedFeed};
use omafit::config::{load, write_default_conf_if_missing};
use omafit::term::{self, TerminalGuard};
use omafit::theme::Theme;
use omafit::ui::{draw, AppState, Overlay};
use serde_json::Value;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--version") {
        println!("omafit {}", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }

    let cfg = load();
    if args.iter().any(|a| a == "--theme-info") {
        // "My theme is ignored" is the one bug a TUI cannot show you, because
        // drawing it is the thing that is wrong. Answer it from the shell.
        let theme = Theme::resolve(cfg.theme_path.as_deref(), &cfg.config_dir);
        println!("bundle_path = {}", cfg.bundle_path.display());
        println!("update_ms   = {}", cfg.update_ms);
        println!("config_dir  = {}", cfg.config_dir.display());
        println!(
            "theme       = {}",
            theme
                .source()
                .map(|p| p.display().to_string())
                .unwrap_or_else(|| "(built-in fallback; no theme file found)".into())
        );
        for key in ["main_bg", "main_fg", "title", "cpu_box", "net_box", "proc_box", "mem_box"] {
            println!("  {key:<10} = {:?}", theme.color(key));
        }
        return Ok(());
    }

    write_default_conf_if_missing(&cfg)?;

    let theme = Theme::resolve(cfg.theme_path.as_deref(), &cfg.config_dir);
    let shared: SharedFeed = Arc::new(Mutex::new(Feed {
        bundle: None,
        status: omafit::collector::FeedStatus {
            live: false,
            reason: String::from("starting"),
        },
        history: Default::default(),
    }));

    let _collector = spawn_collector(cfg.bundle_path.clone(), cfg.update_ms, Arc::clone(&shared));

    term::install_panic_hook();
    let mut guard = TerminalGuard::enter()?;

    let vpower: Arc<Mutex<Option<Value>>> = Arc::new(Mutex::new(None));
    let vpower_running = Arc::new(AtomicBool::new(false));
    let (saved_preset, saved_sort, saved_symbol) = omafit::config::load_state(&cfg);
    let mut app = AppState {
        overlay: Overlay::None,
        preset: saved_preset.clamp(1, 4),
        vpower_running: Arc::clone(&vpower_running),
        vpower: Arc::clone(&vpower),
        focus: None,
        layout: Vec::new(),
        absolute_units: false,
        force_refresh: false,
        sort_mode: match saved_sort.as_str() {
            "count" => omafit::ui::SortMode::Count,
            "admitted" => omafit::ui::SortMode::Admitted,
            _ => omafit::ui::SortMode::Name,
        },
        symbol: match saved_symbol.as_str() {
            "block" => omafit::sparkline::Symbol::Block,
            "tty" => omafit::sparkline::Symbol::Tty,
            "none" => omafit::sparkline::Symbol::None,
            _ => omafit::sparkline::Symbol::Braille,
        },
        persist: false,
    };

    let tick = Duration::from_millis(cfg.update_ms / 2).max(Duration::from_millis(50));
    let result = run_loop(guard.terminal_mut(), &theme, &shared, &mut app, tick);

    // Remember the layout and ordering the user chose. Written after the loop so a
    // crash mid-session does not persist a half-made choice, and ignored on failure
    // because a monitor that refuses to exit over an unwritable config is worse
    // than one that forgets a setting.
    let _ = omafit::config::save_state(&cfg, app.preset, app.sort_mode.label(), app.symbol.label());

    result
}

fn run_loop(
    terminal: &mut omafit::term::Tui,
    theme: &Theme,
    shared: &SharedFeed,
    app: &mut AppState,
    tick: Duration,
) -> Result<()> {
    loop {
        let feed = shared.lock().expect("feed").clone();
        terminal.draw(|f| draw(f, &feed, theme, app))?;

        if event::poll(tick)? {
            match event::read()? {
                Event::Key(key) => {
                    if key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('c') {
                        break;
                    }
                    match key.code {
                        KeyCode::Char('q') | KeyCode::Esc => {
                            if app.overlay != Overlay::None {
                                app.overlay = Overlay::None;
                            } else {
                                break;
                            }
                        }
                        // btop++ opens its menu with Esc/m and help with F1/?/h.
                        // Both aliases are here so a btop++ user's hands work
                        // without relearning, which is the point of matching an
                        // interaction model rather than inventing one.
                        KeyCode::Char('m') | KeyCode::F(2) => {
                            app.overlay = if app.overlay == Overlay::Menu {
                                Overlay::None
                            } else {
                                Overlay::Menu
                            };
                        }
                        KeyCode::Char('h') | KeyCode::Char('?') | KeyCode::F(1) => {
                            app.overlay = if app.overlay == Overlay::Help {
                                Overlay::None
                            } else {
                                Overlay::Help
                            };
                        }
                        KeyCode::Char('v') => spawn_vpower_probe(app),
                        KeyCode::Char('1') => app.preset = 1,
                        KeyCode::Char('2') => app.preset = 2,
                        KeyCode::Char('3') => app.preset = 3,
                        KeyCode::Char('4') => app.preset = 4,
                        KeyCode::Tab => app.preset = app.preset % 4 + 1,
                        KeyCode::BackTab => {
                            app.preset = if app.preset <= 1 { 4 } else { app.preset - 1 }
                        }
                        // Arrow keys and PgUp/PgDn move between layouts the way
                        // they move between boxes in btop++, so the two programs
                        // share a hand memory.
                        KeyCode::Right | KeyCode::Char('l') | KeyCode::PageDown => {
                            app.preset = app.preset % 4 + 1
                        }
                        KeyCode::Left | KeyCode::Char('j') | KeyCode::PageUp => {
                            app.preset = if app.preset <= 1 { 4 } else { app.preset - 1 }
                        }
                        // Focus the next panel, which is what Tab does in a form.
                        KeyCode::Char('n') => app.focus_next(),
                        KeyCode::Char('p') => app.focus_prev(),
                        // Clear the focus marker, so a screenshot is not
                        // permanently annotated by an earlier click.
                        KeyCode::Char('c') => app.focus = None,
                        // Toggle the reader's history between fraction-of-budget
                        // and absolute nanoseconds. A ratio hides the scale; the
                        // absolute number hides the trend. Both are wanted at
                        // different moments and neither is the default for both.
                        KeyCode::Char('a') => app.absolute_units = !app.absolute_units,
                        // Order the class list by the column that matters.
                        KeyCode::Char('s') => app.sort_mode = app.sort_mode.next(),
                        // Cycle the graph glyph family: braille, block, tty, none.
                        KeyCode::Char('g') => app.symbol = app.symbol.next(),
                        // Refresh immediately rather than waiting for the next
                        // poll. btop++ has the same affordance because a monitor
                        // that cannot be poked is a monitor you stop trusting.
                        KeyCode::Char('r') => {
                            app.force_refresh = true;
                        }
                        _ => {}
                    }
                }
                // The mouse. btop answers clicks and wheel; a monitor that ignores
                // a wheel event when the user is trying to change view feels broken
                // even though nothing is wrong. Wheel cycles layouts, left click
                // focuses the panel under the cursor so its detail renders in the
                // footer, and right click opens the menu.
                Event::Mouse(mouse) => match mouse.kind {
                    MouseEventKind::ScrollDown => app.preset = app.preset % 4 + 1,
                    MouseEventKind::ScrollUp => {
                        app.preset = if app.preset <= 1 { 4 } else { app.preset - 1 }
                    }
                    MouseEventKind::Down(MouseButton::Left) => {
                        app.focus = app.panel_at(mouse.column, mouse.row);
                    }
                    MouseEventKind::Down(MouseButton::Right) => {
                        app.overlay = if app.overlay == Overlay::Menu {
                            Overlay::None
                        } else {
                            Overlay::Menu
                        };
                    }
                    _ => {}
                },
                Event::Resize(_, _) => {
                    // A redraw happens on the next loop pass; nothing to do but
                    // fall through, which is the point of handling the event at
                    // all rather than letting it be ignored.
                }
                _ => {}
            }
        }
    }
    Ok(())
}

fn vpower_script() -> Option<PathBuf> {
    const CANDIDATES: &[&str] = &[
        "/usr/local/lib/omarchy-fit/vpower.py",
    ];
    for c in CANDIDATES {
        let p = PathBuf::from(c);
        if p.is_file() {
            return Some(p);
        }
    }
    if let Ok(home) = std::env::var("HOME") {
        let dev = PathBuf::from(home).join("Work/omarchy-fit-delta/vpower.py");
        if dev.is_file() {
            return Some(dev);
        }
    }
    None
}

fn spawn_vpower_probe(app: &mut AppState) {
    if app.vpower_running.load(Ordering::Relaxed) {
        return;
    }
    let Some(script) = vpower_script() else {
        if let Ok(mut g) = app.vpower.lock() {
            *g = Some(serde_json::json!({
                "ok": false,
                "status": "refused",
                "reason": "vpower.py not under /usr/local/lib/omarchy-fit"
            }));
        }
        return;
    };
    app.vpower_running.store(true, Ordering::Relaxed);
    let store = Arc::clone(&app.vpower);
    let running = Arc::clone(&app.vpower_running);
    std::thread::spawn(move || {
        let out = Command::new("python3")
            .arg(&script)
            .arg("--probe")
            .arg("--json")
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .output();
        let val = match out {
            Ok(o) if o.status.success() => serde_json::from_slice::<Value>(&o.stdout).ok(),
            _ => None,
        };
        if let Ok(mut g) = store.lock() {
            *g = Some(val.unwrap_or(serde_json::json!({
                "ok": false,
                "status": "error",
                "reason": "vpower probe failed"
            })));
        }
        running.store(false, Ordering::Relaxed);
    });
}