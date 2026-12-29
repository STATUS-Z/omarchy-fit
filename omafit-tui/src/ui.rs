use crate::bundle::age_seconds;
use crate::collector::Feed;
use crate::sparkline::Sparkline;
use crate::theme::Theme;
use ratatui::layout::{Constraint, Direction, Layout, Rect};
use ratatui::style::{Modifier, Style};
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
}

pub fn draw(frame: &mut Frame, feed: &Feed, theme: &Theme, app: &AppState) {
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
    match app.preset {
        2 => draw_compact(frame, body, feed, theme),
        3 => draw_reader_focus(frame, body, feed, theme),
        4 => draw_execution_plane(frame, body, feed, theme, app),
        _ => draw_default_grid(frame, body, feed, theme, app),
    }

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
    Line::from(parts)
}

fn panel_block<'a>(title: &'a str, theme: &Theme, box_key: &str) -> Block<'a> {
    Block::default()
        .title(title)
        .borders(Borders::ALL)
        .border_style(Style::default().fg(theme.box_color(box_key)))
        .style(Style::default().fg(theme.color("main_fg")).bg(theme.color("main_bg")))
}

fn draw_default_grid(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let rows = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Percentage(40), Constraint::Percentage(35), Constraint::Percentage(25)])
        .split(area);
    let top = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(rows[0]);
    draw_reader(frame, top[0], feed, theme);
    draw_siphon(frame, top[1], feed, theme);

    let mid = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([
            Constraint::Percentage(33),
            Constraint::Percentage(34),
            Constraint::Percentage(33),
        ])
        .split(rows[1]);
    draw_boost(frame, mid[0], feed, theme);
    draw_deadline(frame, mid[1], feed, theme);
    draw_fabric(frame, mid[2], feed, theme);

    let bot = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(65), Constraint::Percentage(35)])
        .split(rows[2]);
    draw_npc(frame, bot[0], feed, theme);
    draw_vpower_box(frame, bot[1], feed, theme, app);
}

fn draw_compact(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    let cols = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(area);
    draw_reader(frame, cols[0], feed, theme);
    let right = Layout::default()
        .direction(Direction::Vertical)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(cols[1]);
    draw_fabric(frame, right[0], feed, theme);
    draw_boost(frame, right[1], feed, theme);
}

fn draw_reader_focus(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    draw_reader(frame, area, feed, theme);
}

/// Preset 4: the execution plane as a stack — reader at the top, then the two
/// paths that move work (siphon and boost), then the machine it lands on. The
/// point is that the reader is wide instead of half-width, because its `selected`
/// line and reason are the longest strings in the bundle.
/// Preset 4: the execution plane as a stack — the reader beside the v-power
/// probe, then the two paths that move work (siphon and boost), then the machine
/// it lands on. The reader gets more than half the width because its `selected`
/// line and reason are the longest strings in the bundle.
fn draw_execution_plane(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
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
    draw_reader(frame, top[0], feed, theme);
    draw_vpower_box(frame, top[1], feed, theme, app);

    let paths = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
        .split(rows[1]);
    draw_siphon(frame, paths[0], feed, theme);
    draw_boost(frame, paths[1], feed, theme);

    let machine = Layout::default()
        .direction(Direction::Horizontal)
        .constraints([Constraint::Percentage(34), Constraint::Percentage(33), Constraint::Percentage(33)])
        .split(rows[2]);
    draw_fabric(frame, machine[0], feed, theme);
    draw_deadline(frame, machine[1], feed, theme);
    draw_npc(frame, machine[2], feed, theme);
}

fn draw_reader(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    let block = panel_block(" Reader ", theme, "cpu_box");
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
        .gauge_style(Style::default().fg(theme.color("title")))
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
            Sparkline::new(&cpu_series)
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
                Sparkline::new(&latency_series)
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

fn draw_siphon(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    let block = panel_block(" Siphon ", theme, "net_box");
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
    frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
}

fn draw_boost(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    let block = panel_block(" Boost ", theme, "proc_box");
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = match &feed.bundle {
        Some(b) => match &b.boost {
            Some(boost) => format!(
                "status: {}\nautocatalytic: {}\nrate total: {:.2} fabric: {:.2} local: {:.2}\n{}\n{}",
                boost.status,
                boost.autocatalytic,
                boost.rate.total,
                boost.rate.fabric,
                boost.rate.local,
                boost.rate.reason,
                boost.reason
            ),
            None => "no boost key".into(),
        },
        None => "—".into(),
    };
    frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
}

fn draw_deadline(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    let block = panel_block(" Deadline ", theme, "proc_box");
    let inner = block.inner(area);
    frame.render_widget(block, area);
    let text = match &feed.bundle {
        Some(b) => match &b.deadline {
            Some(d) => format!(
                "tasks: {}\nmisses: {}\nworst_latency_ns: {}",
                d.tasks, d.misses, d.worst_latency_ns
            ),
            None => "no deadline key".into(),
        },
        None => "—".into(),
    };
    frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
}

fn draw_fabric(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    let block = panel_block(" Fabric ", theme, "net_box");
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
    frame.render_widget(Paragraph::new(text).wrap(Wrap { trim: true }), inner);
}

fn draw_npc(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme) {
    let block = panel_block(" NPC / classes ", theme, "mem_box");
    let inner = block.inner(area);
    frame.render_widget(block, area);

    let items: Vec<ListItem> = match &feed.bundle {
        Some(b) => {
            let mut rows: Vec<_> = b.classes.iter().collect();
            rows.sort_by_key(|(name, _)| (*name).clone());
            rows.into_iter()
                .map(|(name, c)| {
                    let mark = if c.admitted { "✓" } else { "·" };
                    ListItem::new(format!(
                        "{mark} {name}  count={}  last={}  {}",
                        c.count, c.last_seen, c.cgroup
                    ))
                })
                .collect()
        }
        None => vec![ListItem::new("no bundle")],
    };
    let list = List::new(items).style(Style::default().fg(theme.color("main_fg")));
    frame.render_widget(list, inner);
}

fn draw_vpower_box(frame: &mut Frame, area: Rect, feed: &Feed, theme: &Theme, app: &AppState) {
    let block = panel_block(" V-Power ", theme, "mem_box");
    let inner = block.inner(area);
    frame.render_widget(block, area);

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
    let area = centered_rect(60, 50, frame.area());
    let block = Block::default()
        .title(match app.overlay {
            Overlay::Menu => " Menu ",
            Overlay::Help => " Help ",
            Overlay::None => "",
        })
        .borders(Borders::ALL)
        .border_style(Style::default().fg(theme.color("title")))
        .style(Style::default().bg(theme.color("main_bg")));
    let inner = block.inner(area);
    frame.render_widget(block, area);

    let text = match app.overlay {
        Overlay::Menu => {
            "Options\n  bundle_path — omafit.conf\n  update_ms — omafit.conf\n\nQuit\n  q / Esc\n\nDismiss menu: m"
        }
        Overlay::Help => {
            "omafit reads /var/lib/omarchy-fit/bundle.json only.\nThe daemon measures; this TUI displays.\n\nKeys: q quit, m menu, h help, v v-power probe, 1-4 layouts.\n\nDismiss: h or Esc"
        }
        Overlay::None => "",
    };
    frame.render_widget(
        Paragraph::new(text)
            .wrap(Wrap { trim: true })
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