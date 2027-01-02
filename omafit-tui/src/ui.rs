use crate::bundle::age_seconds;
use crate::collector::Feed;
use crate::sparkline::{Sparkline, Symbol};
use crate::theme::Theme;
use ratatui::layout::{Constraint, Direction, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Clear, Gauge, List, ListItem, Paragraph, Wrap};
use ratatui::Frame;
use serde_json::Value;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Overlay {
    None,
    Menu,
    Help,
}

pub struct AppState {
    pub overlay: Overlay,
    pub preset: u8,
    pub vpower: Arc<Mutex<Option<Value>>>,
    pub vpower_running: Arc<AtomicBool>,
    /// The panel the mouse last landed on, so a click can select a panel for the
    /// footer's detail line. `None` means nothing is focused, which is the state
    /// a keyboard-only user stays in.
    pub focus: Option<Panel>,
    /// The panel rectangles from the last draw, so hit-testing uses the geometry
    /// that is actually on screen rather than a second layout that could drift
    /// from it. Written by `draw`, read by `panel_at`.
    pub layout: Vec<(Panel, Rect)>,
    /// Whether the reader panel shows absolute nanoseconds instead of a fraction
    /// of budget. Toggled with `a`.
    pub absolute_units: bool,
    /// Set by `r`; the loop consumes it to redraw without waiting for the poll.
    pub force_refresh: bool,
    /// Which column the NPC class list is ordered by. Toggled with `s`. btop++
    /// lets the process list be sorted because a list is only useful when ordered
    /// by the thing you are looking for; the class list has the same property.
    pub sort_mode: SortMode,
    /// The glyph family the graphs are drawn with. Toggled with `g`.
    pub symbol: Symbol,
    /// Set when the user quits, so the next run starts where this one ended.
    pub persist: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SortMode {
    Name,
    Count,
    Admitted,
}

impl SortMode {
    pub fn next(self) -> Self {
        match self {
            SortMode::Name => SortMode::Count,
            SortMode::Count => SortMode::Admitted,
            SortMode::Admitted => SortMode::Name,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            SortMode::Name => "name",
            SortMode::Count => "count",
            SortMode::Admitted => "admitted",
        }
    }
}

impl AppState {
    pub fn panel_at(&self, x: u16, y: u16) -> Option<Panel> {
        self.layout
            .iter()
            .find(|(_, rect)| {
                x >= rect.x
                    && x < rect.x.saturating_add(rect.width)
                    && y >= rect.y
                    && y < rect.y.saturating_add(rect.height)
            })
            .map(|(panel, _)| *panel)
    }

    /// Focus the next panel in the order the layout recorded.
    pub fn focus_next(&mut self) {
        if self.layout.is_empty() {
            return;
        }
        let order: Vec<Panel> = self.layout.iter().map(|(p, _)| *p).collect();
        self.focus = match self.focus {
            None => order.first().copied(),
            Some(current) => {
                let at = order.iter().position(|p| *p == current);
                match at {
                    Some(i) => order.get((i + 1) % order.len()).copied(),
                    None => order.first().copied(),
                }
            }
        };
    }

    pub fn focus_prev(&mut self) {
        if self.layout.is_empty() {
            return;
        }
        let order: Vec<Panel> = self.layout.iter().map(|(p, _)| *p).collect();
        self.focus = match self.focus {
            None => order.last().copied(),
            Some(current) => {
                let at = order.iter().position(|p| *p == current);
                match at {
                    Some(0) | None => order.last().copied(),
                    Some(i) => order.get(i - 1).copied(),
                }
            }
        };
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Panel {
    Reader,
    Siphon,
    Boost,
    Deadline,
    Fabric,
    Npc,
    Vpower,
}

impl Panel {
    pub fn title(self) -> &'static str {
        match self {
            Panel::Reader => "Reader",
            Panel::Siphon => "Siphon",
            Panel::Boost => "Boost",
            Panel::Deadline => "Deadline",
            Panel::Fabric => "Fabric",
            Panel::Npc => "NPC / classes",
            Panel::Vpower => "V-Power",
        }
    }
}

pub fn draw(frame: &mut Frame, feed: &Feed, theme: &Theme, app: &mut AppState) {
    let bg = theme.color("main_bg");
    frame.render_widget(Clear, frame.area());
    frame.render_widget(
        Block::default().style(Style::default().bg(bg)),
        frame.area(),
    );

    let header = header_line(feed, theme);
    let chunks = Layout::default()
        .direction(Direction::Vertical)
        .margin(0)
        .constraints([
            Constraint::Length(1),
            Constraint::Min(8),
            Constraint::Length(1),
        ])
        .split(frame.area());

    frame.render_widget(
        Paragraph::new(header).style(Style::default().fg(theme.color("main_fg")).bg(bg)),
        chunks[0],
    );

    let body = chunks[1];
    // The panel rectangles are recorded as each panel draws, so `panel_at`
    // hit-tests the geometry actually on screen. A second layout for hit-testing
    // would be a copy that drifts, and the bug would be a click landing on the
    // wrong panel in some presets only.
    let mut layout: Vec<(Panel, Rect)> = Vec::with_capacity(7);
    match app.preset {
        2 => draw_compact(frame, body, feed, theme, app, &mut layout),
        3 => draw_reader_focus(frame, body, feed, theme, app, &mut layout),
        4 => draw_execution_plane(frame, body, feed, theme, app, &mut layout),
        _ => draw_default_grid(frame, body, feed, theme, app, &mut layout),
    }
    app.layout = layout;

    let footer = footer_line(feed, theme, app);
    frame.render_widget(
        Paragraph::new(footer).style(Style::default().fg(theme.color("inactive_fg")).bg(bg)),
        chunks[2],
    );

    if app.overlay != Overlay::None {
        draw_overlay(frame, theme, app);
    }
}

fn header_line(feed: &Feed, theme: &Theme) -> Line<'static> {
    let (ticks, updated, fg_name) = match &feed.bundle {
        Some(b) => (b.ticks, b.updated.clone(), b.foreground.clone()),
        None => (0, String::new(), String::new()),
    };
    let age = age_seconds(&updated)
        .map(|s| format!("{s:.0}s ago"))
        .unwrap_or_else(|| "—".into());
    let live = if feed.status.live {
        Span::styled(" LIVE ", Style::default().fg(theme.color("cpu_box")))
    } else {
        Span::styled(" STALE ", Style::default().fg(theme.color("temp_end")))
    };

    // The reader's CPU time in nanoseconds is the quantity the budget is expressed
    // in, so it leads the header. `ticks` is the daemon's own tick counter, shown
    // last as metadata: it is not a budget unit, and printing it as one was the
    // reason a nanosecond budget looked like it was measured in ticks.
    let cpu = feed
        .bundle
        .as_ref()
        .and_then(|b| b.reader.as_ref())
        .map(|r| {
            if r.budget_ns > 0 {
                format!(
                    "  cpu {:.1}ms of {:.0}ms",
                    r.cpu_ns as f64 / 1e6,
                    r.budget_ns as f64 / 1e6
                )
            } else {
                "  cpu unmeasured".to_string()
            }
        })
        .unwrap_or_else(|| "  cpu unmeasured".to_string());

    let overhead = feed
        .bundle
        .as_ref()
        .and_then(|b| b.self_overhead.as_ref())
        .map(|o| {
            let style = if o.gate {
                Style::default().fg(theme.color("temp_end"))
            } else {
                Style::default().fg(theme.color("inactive_fg"))
            };
            Span::styled(
                format!("  overhead {:.1}% of {:.0}% bound", o.ratio * 100.0, o.bound * 100.0),
                style,
            )
        });
    let mut spans = vec![
        Span::styled(" omafit ", Style::default().fg(theme.color("title")).add_modifier(Modifier::BOLD)),
        live,
        Span::raw(cpu),
        Span::styled(
            format!("  updated {updated} ({age})  fg {fg_name}  ticks {ticks}"),
            Style::default().fg(theme.color("inactive_fg")),
        ),
    ];
    if let Some(o) = overhead {
        spans.push(o);
    }
    Line::from(spans)
}

fn footer_line(feed: &Feed, theme: &Theme, app: &AppState) -> Line<'static> {
    let mut parts = vec![
        Span::raw("q quit  m menu  h help  v v-power probe  1-4 layout  "),
        Span::styled(
            format!("preset {}", app.preset),
            Style::default().fg(theme.color("title")),
        ),
    ];
    if !feed.status.live && !feed.status.reason.is_empty() {
        parts.push(Span::raw("  "));
        parts.push(Span::styled(
            feed.status.reason.clone(),
            Style::default().fg(theme.color("temp_mid")),
        ));
    }
    if app.vpower_running.load(Ordering::Relaxed) {
        parts.push(Span::styled("  v-power running…", Style::default().fg(theme.color("temp_mid"))));
    } else if let Ok(guard) = app.vpower.lock() {
        if let Some(v) = guard.as_ref() {
            let status = v.get("status").and_then(|s| s.as_str()).unwrap_or("?");
            parts.push(Span::raw(format!("  v-power: {status}")));
        }
    }
    // The focused panel's headline number, so a click answers "what is this box
    // telling me" in the same glance as the click itself.
    if let Some(panel) = app.focus {
        parts.push(Span::styled(
            format!("  │ {} ", panel.title()),
            Style::default().fg(theme.color("hi_fg")),
        ));
        parts.push(Span::raw(focus_detail(panel, feed)));
    }
    Line::from(parts)
}

/// One line of the focused panel's most important value.
fn focus_detail(panel: Panel, feed: &Feed) -> String {
    let Some(bundle) = &feed.bundle else {
        return "no bundle".into();
    };
    match panel {
        Panel::Reader => match &bundle.reader {
            Some(r) if r.budget_ns > 0 => format!(
                "{:.1}ms of {:.0}ms budget · {}",
                r.cpu_ns as f64 / 1e6,
                r.budget_ns as f64 / 1e6,
                r.cell
            ),
            Some(r) => format!("{} · {}", r.status, r.cell),
            None => "not reported".into(),
        },
        Panel::Siphon => match &bundle.siphon {
            Some(s) => format!("{} · sent {} · {}", s.status, s.sent_units, s.cell),
            None => "not reported".into(),
        },
        Panel::Boost => match &bundle.boost {
            Some(b) => {
                if !b.reason.is_empty() {
                    // The reason is a paragraph; the footer is where it fits.
                    format!("{} · total {:.2} · {}", b.status, b.rate.total, b.reason)
                } else {
                    format!(
                        "{} · total {:.2} · autocatalytic {}",
                        b.status, b.rate.total, b.autocatalytic
                    )
                }
            }
            None => "not reported".into(),
        },
        Panel::Deadline => match &bundle.deadline {
            Some(d) => format!(
                "{} tasks · {} misses · worst {}ns",
                d.tasks, d.misses, d.worst_latency_ns
            ),
            None => "not reported".into(),
        },
        Panel::Fabric => match &bundle.fabric {
            Some(f) => format!(
                "usable {:.2} · {} peers · reachable {}",
                f.usable, f.peers, f.reachable
            ),
            None => "not reported".into(),
        },
        Panel::Npc => match &bundle.npc {
            Some(n) => format!(
                "gen {} · {} resident · {} retired",
                n.generation, n.resident, n.retired
            ),
            None => "not reported".into(),
        },
        Panel::Vpower => {
            "press v to probe".into()
        }
    }
}

/// The block for a panel, with a focus marker when the mouse has selected it.
///
/// The focused panel's title gains a dot and its border switches to the theme's
/// highlight colour. That is the whole affordance: a click has to produce a visible
/// change or the user cannot tell whether it registered, and a monitor that responds
/// invisibly is indistinguishable from one that does not respond.
/// The gradient colour a meter should use, by how much of its budget it has spent.
///
/// btop++ colours its meters along a start/mid/end gradient so a full bar reads as
/// "bad" before the number is parsed. The theme carries those three slots per
/// quantity; using one of them was leaving two thirds of the semantic range unused,
/// which is why omafit used nine colour keys where btop++ uses most of a theme.
fn meter_colour(theme: &Theme, prefix: &str, fraction: f64) -> Color {
    let key = if fraction >= 0.9 {
        format!("{prefix}_end")
    } else if fraction >= 0.6 {
        format!("{prefix}_mid")
    } else {
        format!("{prefix}_start")
    };
    theme.color(&key)
}

fn focus_block<'a>(panel: Panel, theme: &Theme, box_key: &str, app: &AppState) -> Block<'a> {
    let focused = app.focus == Some(panel);
    let title = if focused {
        format!(" {} ● ", panel.title())
    } else {
        format!(" {} ", panel.title())
    };
    let border = if focused {
        theme.color("hi_fg")
    } else {
        theme.box_color(box_key)
    };
    Block::default()
        .title(title)
        .borders(Borders::ALL)
        .border_style(Style::default().fg(border))
        .style(Style::default().fg(theme.color("main_fg")).bg(theme.color("main_bg")))
}

fn draw_default_grid(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme,
                     app: &AppState, layout: &mut Vec<(Panel, Rect)>) {
    // The middle band gets the most rows because it holds three panels that each
    // report several measurements. At the old 40/35/25 split the boost panel was
    // eight rows and silently clipped its counters; the numbers were computed and
    // never seen, which is the same as not computing them.
    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Percentage(34), Constraint::Percentage(40), Constraint::Percentage(26)])
        .split(area);
    let top = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(rows[0]);
    layout.push((Panel::Reader, top[0]));
    draw_reader(frame, top[0], feed, theme, app);
    layout.push((Panel::Siphon, top[1]));
    draw_siphon(frame, top[1], feed, theme, app);

    let mid = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([
            Constraint::Percentage(33),
            Constraint::Percentage(34),
            Constraint::Percentage(33),
        ])
        .split(rows[1]);
    layout.push((Panel::Boost, mid[0]));
    draw_boost(frame, mid[0], feed, theme, app);
    layout.push((Panel::Deadline, mid[1]));
    draw_deadline(frame, mid[1], feed, theme, app);
    layout.push((Panel::Fabric, mid[2]));
    draw_fabric(frame, mid[2], feed, theme, app);

    let bot = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(65), Constraint::Percentage(35)])
        .split(rows[2]);
    layout.push((Panel::Npc, bot[0]));
    draw_npc(frame, bot[0], feed, theme, app);
    layout.push((Panel::Vpower, bot[1]));
    draw_vpower_box(frame, bot[1], feed, theme, app);
}

fn draw_compact(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme,
                app: &AppState, layout: &mut Vec<(Panel, Rect)>) {
    let cols = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(area);
    layout.push((Panel::Reader, cols[0]));
    draw_reader(frame, cols[0], feed, theme, app);
    let right = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(cols[1]);
    layout.push((Panel::Fabric, right[0]));
    draw_fabric(frame, right[0], feed, theme, app);
    layout.push((Panel::Boost, right[1]));
    draw_boost(frame, right[1], feed, theme, app);
}

fn draw_reader_focus(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme,
                     app: &AppState, layout: &mut Vec<(Panel, Rect)>) {
    layout.push((Panel::Reader, area));
    draw_reader(frame, area, feed, theme, app);
}

/// Preset 4: the execution plane as a stack — reader at the top, then the two
/// paths that move work (siphon and boost), then the machine it lands on. The
/// point is that the reader is wide instead of half-width, because its `selected`
/// line and reason are the longest strings in the bundle.
/// Preset 4: the execution plane as a stack — the reader beside the v-power
/// probe, then the two paths that move work (siphon and boost), then the machine
/// it lands on. The reader gets more than half the width because its `selected`
/// line and reason are the longest strings in the bundle.
fn draw_execution_plane(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme,
                        app: &AppState, layout: &mut Vec<(Panel, Rect)>) {
    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Percentage(36),
            Constraint::Percentage(26),
            Constraint::Percentage(38),
        ])
        .split(area);

    let top = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(68), Constraint::Percentage(32)])
        .split(rows[0]);
    layout.push((Panel::Reader, top[0]));
    draw_reader(frame, top[0], feed, theme, app);
    layout.push((Panel::Vpower, top[1]));
    draw_vpower_box(frame, top[1], feed, theme, app);

    let paths = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(rows[1]);
    layout.push((Panel::Siphon, paths[0]));
    draw_siphon(frame, paths[0], feed, theme, app);
    layout.push((Panel::Boost, paths[1]));
    draw_boost(frame, paths[1], feed, theme, app);

    let machine = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(34), Constraint::Percentage(33), Constraint::Percentage(33)])
        .split(rows[2]);
    layout.push((Panel::Fabric, machine[0]));
    draw_fabric(frame, machine[0], feed, theme, app);
    layout.push((Panel::Deadline, machine[1]));
    draw_deadline(frame, machine[1], feed, theme, app);
    layout.push((Panel::Npc, machine[2]));
    draw_npc(frame, machine[2], feed, theme, app);
}

fn draw_reader(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = focus_block(Panel::Reader, theme, "cpu_box", app);
    let inner = block.inner(area);
    frame.render_widget(block, area);

    let Some(bundle) = &feed.bundle else {
        frame.render_widget(empty_msg(theme, "no bundle"), inner);
        return;
    };
    let Some(reader) = &bundle.reader else {
        frame.render_widget(empty_msg(theme, "no reader key — daemon older than reader work?"), inner);
        return;
    };

    let pct = (reader.fraction.clamp(0.0, 1.0) * 100.0) as u16;
    let gauge = Gauge::default()
        .gauge_style(Style::default().fg(meter_colour(theme, "cpu", reader.fraction)))
        .percent(pct)
        .label(format!("{pct:.1}% of {}ms budget", reader.budget_ns / 1_000_000));

    // The gauge says where the reader is now; the sparkline says where it has
    // been. A reader that sits at 95% is a different problem from one that spikes
    // to 95% once a minute, and only the second one is visible in a graph.
    let cpu_series = feed.series(|s| s.reader_fraction);
    let latency_series = feed.series(|s| s.latency_ms);
    let cutoff_ms = reader.cutoff_ns as f32 / 1e6;

    // Height budget: gauge 3, sparkline up to 3, then the text. On a short panel
    // the sparkline is the first thing dropped, because the numbers are what the
    // panel is for.
    let spark_h = if inner.height >= 14 { 3 } else { 0 };
    let split = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Length(3),
            Constraint::Length(spark_h),
            Constraint::Min(3),
        ])
        .split(inner);
    frame.render_widget(gauge, split[0]);

    if spark_h > 0 {
        let spark_rows = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Length(1), Constraint::Length(spark_h - 1)])
            .split(split[1]);

        // CPU as a fraction of budget, with 1.0 marked. The marker is what turns
        // the graph from a wiggle into a judgement: everything above the dots is
        // over budget.
        frame.render_widget(
            Sparkline::new(&cpu_series).symbol(app.symbol)
                .bounds(0.0, 1.25)
                .marker(1.0, Style::default().fg(theme.color("temp_end")))
                .style(Style::default().fg(theme.color("cpu_box"))),
            spark_rows[1],
        );
        let _ = spark_rows[0];

        // Latency shares the band, scaled to its own cutoff so the marker means
        // the same thing there. Drawn on the same rows would collide, so it is
        // only shown when there is room for both.
        if spark_h >= 3 && inner.height >= 18 {
            frame.render_widget(
                Sparkline::new(&latency_series).symbol(app.symbol)
                    .bounds(0.0, cutoff_ms.max(1.0) * 1.25)
                    .marker(cutoff_ms, Style::default().fg(theme.color("temp_end")))
                    .style(Style::default().fg(theme.color("net_box"))),
                spark_rows[0],
            );
        }
    }

    let text = format!(
        "status: {}  cell: {}\nlatency: {:.1}ms of {:.0}ms\nprocessed: {}\nselected: {}\n{}",
        reader.status,
        reader.cell,
        reader.latency_ns as f64 / 1e6,
        cutoff_ms,
        reader.processed,
        reader.selected,
        reader.reason
    );
    frame.render_widget(
        Paragraph::new(text).wrap(Wrap { trim: true }),
        split[2],
    );
}

fn draw_siphon(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = focus_block(Panel::Siphon, theme, "net_box", app);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = match &feed.bundle {
        Some(b) => match &b.siphon {
            Some(s) => format!(
                "status: {}\nok: {}\ncell: {}\nsent_units: {}\n{}",
                s.status, s.ok, s.cell, s.sent_units, s.reason
            ),
            None => "no siphon key".into(),
        },
        None => "—".into(),
    };

    // Units moved per window, as a shape. A siphon that is "sent" but flat is a
    // siphon with nothing to move, which is a different situation from one that
    // is moving work and the number alone cannot distinguish them.
    let graph_h = if inner.height >= 11 { inner.height - 7 } else { 0 };
    if graph_h >= 2 {
        let rows = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Min(6), Constraint::Length(graph_h)])
            .split(inner);
        frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), rows[0]);
        let series = feed.series(|s| s.siphon_units);
        frame.render_widget(
            Sparkline::new(&series).symbol(app.symbol)
                .style(Style::default().fg(theme.color("cpu_box"))),
            rows[1],
        );
    } else {
        frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
    }
}

fn draw_boost(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = focus_block(Panel::Boost, theme, "proc_box", app);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = match &feed.bundle {
        Some(b) => {
            let mut lines = Vec::new();
            if let Some(boost) = &b.boost {
                lines.push(format!("status: {}", boost.status));
                lines.push(format!("autocatalytic: {}", boost.autocatalytic));
                lines.push(format!(
                    "rate {:.2} (fabric {:.2} local {:.2})",
                    boost.rate.total, boost.rate.fabric, boost.rate.local
                ));
            } else {
                lines.push("no boost key".into());
            }
            // The daemon's own counters, which this project was computing and
            // hiding. btop++ shows the equivalent numbers for a machine; these are
            // the equivalent for the execution plane.
            if let Some(c) = &b.counters {
                lines.push(format!("switches: {}", c.switches));
                lines.push(format!(
                    "predict: {:.1}% of {} tables",
                    c.predict_hit_rate * 100.0, c.predict_tables
                ));
                lines.push(format!(
                    "coupling: {:.2} over {} edges",
                    c.coupling_density, c.coupling_edges
                ));
                lines.push(format!("hot {:.1}MB cold {:.1}MB", c.hot_mb, c.cold_mb));
            }
            lines.join("\n")
        }
        None => "—".into(),
    };

    // `boost.reason` is a paragraph, often several sentences of why the arithmetic
    // and the observation disagree. It does not belong in a ten-row panel: at the
    // default layout it wrapped to eight lines and pushed every counter out of the
    // box, so the numbers were computed and never seen. It goes in the footer when
    // the panel is focused, where there is a full line and no competition.
    frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
}

fn draw_deadline(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = focus_block(Panel::Deadline, theme, "proc_box", app);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = match &feed.bundle {
        Some(b) => {
            let mut lines = Vec::new();
            if let Some(d) = &b.deadline {
                lines.push(format!("tasks: {}", d.tasks));
                lines.push(format!("misses: {}", d.misses));
                lines.push(format!("worst: {:.2}ms", d.worst_latency_ns as f64 / 1e6));
            } else {
                lines.push("no deadline key".into());
            }
            // The resource and alignment rows live here because this panel is the
            // machine-facing one: how much the provider offers, and which cell the
            // daemon's own writes landed in.
            if let Some(r) = &b.resource {
                lines.push(format!("resource: {} units", r.units));
                lines.push(format!("  {} reachable {}", r.kind, r.reachable));
            }
            if let Some(a) = &b.alignment {
                lines.push(format!("cell: {} ({})", a.last_cell, a.total));
                lines.push(format!("gate: {}", a.gate));
            }
            lines.join("\n")
        }
        None => "—".into(),
    };
    frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
}

fn draw_fabric(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = focus_block(Panel::Fabric, theme, "net_box", app);
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = match &feed.bundle {
        Some(b) => match &b.fabric {
            Some(f) => format!(
                "usable: {:.2}\npeers: {}\nreachable: {}\nbackend: {}",
                f.usable, f.peers, f.reachable, f.backend
            ),
            None => "no fabric key".into(),
        },
        None => "—".into(),
    };

    // Capacity has a shape, and the shape is the point: a fabric that is flat is
    // not growing, whatever its current value says. Four rows of graph fit in the
    // space the text leaves on a normal panel height.
    let graph_h = if inner.height >= 10 { inner.height - 6 } else { 0 };
    if graph_h >= 2 {
        let rows = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Min(5), Constraint::Length(graph_h)])
            .split(inner);
        frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), rows[0]);
        let series = feed.series(|s| s.fabric);
        frame.render_widget(
            Sparkline::new(&series).symbol(app.symbol)
                .style(Style::default().fg(theme.color("net_box"))),
            rows[1],
        );
    } else {
        frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
    }
}

fn draw_npc(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = focus_block(Panel::Npc, theme, "mem_box", app);
    let inner = block.inner(area);
    frame.render_widget(block, area);

    // A row of overhead history above the class list. The daemon's own share of
    // the machine is the one number that says whether this monitor is the problem
    // it is watching for, and a single reading cannot show a trend.
    let split = if inner.height >= 8 {
        let rows = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Length(2), Constraint::Min(4)])
            .split(inner);
        let series = feed.series(|s| s.overhead);
        frame.render_widget(
            Sparkline::new(&series).symbol(app.symbol)
                .bounds(0.0, 1.0)
                .marker(1.0, Style::default().fg(theme.color("temp_end")))
                .style(Style::default().fg(theme.color("title"))),
            rows[0],
        );
        rows[1]
    } else {
        inner
    };

    let items: Vec<ListItem> = match &feed.bundle {
        Some(b) => {
            let mut rows: Vec<_> = b.classes.iter().collect();
            // Ordered by what the user asked for. The default is name so the list
            // does not jump around as counts change; the alternatives are there for
            // the two questions the list actually answers -- "what is busiest" and
            // "what is admitted".
            match app.sort_mode {
                SortMode::Name => rows.sort_by_key(|(name, _)| (*name).clone()),
                SortMode::Count => rows.sort_by_key(|(_, c)| std::cmp::Reverse(c.count)),
                SortMode::Admitted => rows.sort_by_key(|(_, c)| (!c.admitted, c.count)),
            }
            rows.into_iter()
                .map(|(name, c)| {
                    // The mark and the colour both carry the state: a green check
                    // for admitted, a dim dot for not. btop++ colours its process
                    // rows the same way, and the colour is what makes the list
                    // readable at a glance rather than line by line.
                    let (mark, style) = if c.admitted {
                        ("✓", Style::default().fg(theme.color("process_start")))
                    } else {
                        ("·", Style::default().fg(theme.color("inactive_fg")))
                    };
                    ListItem::new(format!(
                        "{mark} {name}  count={}  last={}  {}",
                        c.count, c.last_seen, c.cgroup
                    ))
                    .style(style)
                })
                .collect()
        }
        None => vec![ListItem::new("no bundle")],
    };
    let list = List::new(items).style(Style::default().fg(theme.color("main_fg")));
    frame.render_widget(list, split);
}

fn draw_vpower_box(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = focus_block(Panel::Vpower, theme, "mem_box", app);
    let inner = block.inner(area);
    frame.render_widget(block, area);

    // A latency history above the probe result. The v-power question is whether
    // moving work changes what the machine costs, and that is a comparison over
    // time -- a single reading cannot answer it.
    let split = if inner.height >= 9 {
        let rows = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Length(3), Constraint::Min(4)])
            .split(inner);
        let series = feed.series(|s| s.latency_ms);
        frame.render_widget(
            Sparkline::new(&series).symbol(app.symbol)
                .style(Style::default().fg(theme.color("graph_text"))),
            rows[0],
        );
        rows[1]
    } else {
        inner
    };
    let inner = split;

    let npc_line = match &feed.bundle {
        Some(b) => match &b.npc {
            Some(n) => format!(
                "npc gen={} resident={} retired={} pinned={}\n",
                n.generation, n.resident, n.retired, n.pinned
            ),
            None => String::new(),
        },
        None => String::new(),
    };
    let plane = match &feed.bundle {
        Some(b) => b
            .plane_reasons
            .get("siphon")
            .map(|s| format!("plane: {s}\n"))
            .unwrap_or_default(),
        None => String::new(),
    };
    let probe = if let Ok(guard) = app.vpower.lock() {
        guard
            .as_ref()
            .map(|v| serde_json::to_string_pretty(v).unwrap_or_else(|_| v.to_string()))
            .unwrap_or_else(|| "Press v to probe vpower.py (daemon tree).".into())
    } else {
        String::from("Press v to probe vpower.py.")
    };
    frame.render_widget(
        Paragraph::new(format!("{npc_line}{plane}{probe}"))
            .wrap(Wrap { trim: true }),
        inner,
    );
}

fn empty_msg(theme: &Theme, msg: &str) -> Paragraph<'static> {
    Paragraph::new(msg.to_string()).style(Style::default().fg(theme.color("inactive_fg")))
}

fn draw_overlay(frame: &mut Frame, theme: &Theme, app: &AppState) {
    let area = centered_rect(72, 76, frame.area());
    let block = Block::default()
        .title(match app.overlay {
            Overlay::Menu => " Options ",
            Overlay::Help => " Help ",
            Overlay::None => "",
        })
        .borders(Borders::ALL)
        .border_style(Style::default().fg(theme.color("title")))
        .style(Style::default().bg(theme.color("main_bg")));
    let inner = block.inner(area);
    frame.render_widget(block, area);

    // The menu lists every setting this program actually reads, with the file it
    // comes from, rather than a summary of them. btop++ ships 153 menu entries
    // because a monitor is configurable; the honest equivalent here is the full
    // list of what omafit honours, which is short because the daemon owns the
    // measurement and the TUI owns almost nothing.
    let text = match app.overlay {
        Overlay::Menu => concat!(
            "Layout\n",
            "  1   grid — all seven panels\n",
            "  2   compact — reader, fabric, boost\n",
            "  3   reader focus — budget and history only\n",
            "  4   execution plane — reader beside v-power, paths, machine\n",
            "  Tab / Shift-Tab   cycle layouts\n",
            "  wheel             cycle layouts\n",
            "\n",
            "Interaction\n",
            "  click             focus a panel (dot in its title)\n",
            "  right click       this menu\n",
            "  v                 run the v-power probe\n",
            "  q / Esc           quit, or close this menu\n",
            "\n",
            "Settings — ~/.config/omafit/omafit.conf\n",
            "  bundle_path       which bundle to read\n",
            "  update_ms         polling interval, 100-10000\n",
            "  theme             a btop .theme file to use\n",
            "\n",
            "Theme resolution\n",
            "  1. theme from omafit.conf\n",
            "  2. ~/.config/omafit/themes/omarchy.theme\n",
            "  3. ~/.local/state/omarchy/current/theme/btop.theme\n",
            "\n",
            "Run `omafit --theme-info` to see which file won and why.\n",
            "Dismiss: m or Esc"
        ),
        Overlay::Help => concat!(
            "omafit displays /var/lib/omarchy-fit/bundle.json. It measures nothing.\n",
            "Every number on screen was produced by the omarchy-fit daemon; the TUI\n",
            "formats it and draws it. That separation is why the bar plugin and this\n",
            "screen cannot disagree.\n",
            "\n",
            "Reading the screen\n",
            "  LIVE / STALE     whether the bundle is advancing\n",
            "  cpu N of M       reader CPU against its window budget, in nanoseconds\n",
            "  overhead         the daemon's own share of the machine, against its bound\n",
            "  cell             LG lawful good, LN lawful neutral; anything else is a fault\n",
            "  graph            history, so a value has a shape and not just a number\n",
            "\n",
            "The reader is lawful-good by construction: it discards a window that\n",
            "exceeds its budget and does not retry it, so a busy machine costs the\n",
            "reader less, not more.\n",
            "\n",
            "Dismiss: h or Esc"
        ),
        Overlay::None => "",
    };
    frame.render_widget(
        Paragraph::new(text)
            .wrap(Wrap { trim: false })
            .style(Style::default().fg(theme.color("main_fg"))),
        inner,
    );
}

fn centered_rect(percent_x: u16, percent_y: u16, r: Rect) -> Rect {
    let popup_layout = Layout::default()
        .direction(Direction::Vertical)
        .constraints([
            Constraint::Percentage((100 - percent_y) / 2),
            Constraint::Percentage(percent_y),
            Constraint::Percentage((100 - percent_y) / 2),
        ])
        .split(r);
    Layout::default()
        .direction(Direction::Horizontal)
        .constraints([
            Constraint::Percentage((100 - percent_x) / 2),
            Constraint::Percentage(percent_x),
            Constraint::Percentage((100 - percent_x) / 2),
        ])
        .split(popup_layout[1])[1]
}