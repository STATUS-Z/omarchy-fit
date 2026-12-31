//! A braille sparkline.
//!
//! btop's graphs use braille because a braille cell is a 2x4 dot matrix, which is
//! eight times the vertical resolution of a block character. That matters here for
//! the same reason it matters there: a reader-fraction series that sits between 0.9
//! and 1.0 is the interesting case, and with block characters every point in that
//! range draws the same pixel. Braille resolves it.
//!
//! The dots are addressed by the Unicode braille pattern, which numbers them
//! `(0,0)=1  (1,0)=4` on the top row through `(0,3)=7  (1,3)=8` on the bottom.
//! So one cell holds four vertical samples per column, and a width-`w` sparkline
//! holds `4 * w` samples. Series shorter than that are drawn right-aligned, so the
//! newest sample is always at the right edge and a growing history fills leftward
//! rather than shifting.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::widgets::Widget;

/// One braille dot's bit, indexed `[column][row]`.
const DOTS: [[u8; 4]; 2] = [
    [0x01, 0x02, 0x04, 0x40], // left column, rows 0..3
    [0x08, 0x10, 0x20, 0x80], // right column, rows 0..3
];

const BRAILLE_BASE: u32 = 0x2800;

/// Which glyph family a graph is drawn with.
///
/// btop++ offers four (braille, block, tty, none) because the right one depends on
/// the terminal: braille needs a font with U+2800, block needs only box-drawing,
/// tty needs nothing beyond ASCII, and `none` is for a user who wants the numbers
/// without the noise. Offering one was leaving the other three unavailable on the
/// terminals that need them.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Symbol {
    Braille,
    Block,
    Tty,
    None,
}

impl Symbol {
    pub fn next(self) -> Self {
        match self {
            Symbol::Braille => Symbol::Block,
            Symbol::Block => Symbol::Tty,
            Symbol::Tty => Symbol::None,
            Symbol::None => Symbol::Braille,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Symbol::Braille => "braille",
            Symbol::Block => "block",
            Symbol::Tty => "tty",
            Symbol::None => "none",
        }
    }
}

pub struct Sparkline<'a> {
    data: &'a [f32],
    /// Values are clamped into `[min, max]` before being placed. When `max` is
    /// zero it is inferred from the data, so a series that never exceeds 0.5 still
    /// uses the full height.
    min: f32,
    max: f32,
    style: Style,
    /// Draw a dashed line at this value, for "the budget" or "the cutoff".
    marker: Option<f32>,
    marker_style: Style,
    symbol: Symbol,
}

impl<'a> Sparkline<'a> {
    pub fn new(data: &'a [f32]) -> Self {
        Self {
            data,
            min: 0.0,
            max: 0.0,
            style: Style::default(),
            marker: None,
            marker_style: Style::default(),
            symbol: Symbol::Braille,
        }
    }

    /// Choose the glyph family. See `Symbol` for why more than one exists.
    pub fn symbol(mut self, symbol: Symbol) -> Self {
        self.symbol = symbol;
        self
    }

    pub fn bounds(mut self, min: f32, max: f32) -> Self {
        self.min = min;
        self.max = max;
        self
    }

    pub fn style(mut self, style: Style) -> Self {
        self.style = style;
        self
    }

    pub fn marker(mut self, value: f32, style: Style) -> Self {
        self.marker = Some(value);
        self.marker_style = style;
        self
    }

    /// The resolved range, with a degenerate series widened so it does not divide
    /// by zero and a flat series centred rather than pinned to the floor.
    fn range(&self) -> (f32, f32) {
        let lo = self.min;
        let hi = if self.max > lo {
            self.max
        } else {
            let observed = self
                .data
                .iter()
                .copied()
                .fold(f32::NEG_INFINITY, f32::max);
            if observed > lo {
                observed
            } else {
                lo + 1.0
            }
        };
        (lo, hi)
    }
}

impl Widget for Sparkline<'_> {
    fn render(self, area: Rect, buf: &mut Buffer) {
        if area.width == 0 || area.height == 0 {
            return;
        }
        // The non-braille families are drawn by a simpler path: one glyph per
        // sample column, height quantised to the cell row. Braille packs 2x4 dots
        // into a cell, which is more resolution than those families have, so
        // sharing the dot arithmetic would be pretending they are the same thing.
        match self.symbol {
            Symbol::Braille => self.render_braille(area, buf),
            Symbol::Block => self.render_blocks(area, buf, &['▁', '▂', '▃', '▄', '▅', '▆', '▇', '█']),
            Symbol::Tty => self.render_blocks(area, buf, &['_', '.', ':', '-', '=', '+', '*', '#']),
            Symbol::None => {}
        }
    }
}

impl Sparkline<'_> {
    /// One glyph per column, height read from an eight-step ramp.
    fn render_blocks(self, area: Rect, buf: &mut Buffer, ramp: &[char; 8]) {
        let (lo, hi) = self.range();
        let span = (hi - lo).max(f32::EPSILON);
        let cols = area.width as usize;
        let start = self.data.len().saturating_sub(cols);
        let visible = &self.data[start..];
        let offset = cols.saturating_sub(visible.len());

        for (i, value) in visible.iter().enumerate() {
            let x = area.x + (offset + i) as u16;
            if x >= area.x + area.width {
                break;
            }
            let norm = ((value - lo) / span).clamp(0.0, 1.0);
            let idx = ((norm * (ramp.len() - 1) as f32).round() as usize).min(ramp.len() - 1);
            // Drawn on the bottom row of the plot, because a single glyph per column
            // is a height reading, not a filled area.
            let y = area.y + area.height - 1;
            if let Some(cell) = buf.cell_mut((x, y)) {
                cell.set_char(ramp[idx]).set_style(self.style);
            }
        }

        // The marker is a horizontal rule on the row the value sits at.
        if let Some(marker) = self.marker {
            let norm = ((marker - lo) / span).clamp(0.0, 1.0);
            let y = area.y + area.height - 1
                - ((norm * (area.height.saturating_sub(1)) as f32).round() as u16)
                    .min(area.height.saturating_sub(1));
            for x in area.x..area.x + area.width {
                if let Some(cell) = buf.cell_mut((x, y)) {
                    cell.set_char('·').set_style(self.marker_style);
                }
            }
        }
    }

    fn render_braille(self, area: Rect, buf: &mut Buffer) {
        let (lo, hi) = self.range();
        let span = (hi - lo).max(f32::EPSILON);
        let rows = area.height as usize;
        // Each cell is 2 dots wide and 4 dots tall, so one cell column carries two
        // samples and one cell row covers four dot rows.
        let cell_cols = area.width as usize;
        let samples_per_col = 2usize;
        let capacity = cell_cols * samples_per_col;
        let start = self.data.len().saturating_sub(capacity);
        let visible = &self.data[start..];

        // Right-align so the newest sample sits at the right edge.
        let used_cols = visible.len().div_ceil(samples_per_col).max(1);
        let col_offset = cell_cols.saturating_sub(used_cols);

        for (ci, chunk) in visible.chunks(samples_per_col).enumerate() {
            let x = area.x + (col_offset + ci) as u16;
            if x >= area.x + area.width {
                break;
            }

            // For each sample in this column, its dot height measured from the
            // bottom of the whole plot.
            let mut heights = [0usize; 2];
            for (i, value) in chunk.iter().enumerate() {
                let norm = ((value - lo) / span).clamp(0.0, 1.0);
                heights[i] = if norm <= 0.0 {
                    0
                } else {
                    (norm * (rows * 4) as f32).ceil().max(1.0) as usize
                };
            }

            for r in 0..rows {
                // Dot rows covered by this cell, counted from the bottom of the plot.
                let cell_bottom = (rows - 1 - r) * 4;
                let mut mask = 0u32;
                for (i, h) in heights.iter().enumerate() {
                    let within = (*h).saturating_sub(cell_bottom).min(4);
                    for d in 0..within {
                        mask |= DOTS[i][d] as u32;
                    }
                }
                if mask != 0 {
                    if let Some(cell) = buf.cell_mut((x, area.y + r as u16)) {
                        let ch = char::from_u32(BRAILLE_BASE + mask).unwrap_or(' ');
                        cell.set_char(ch).set_style(self.style);
                    }
                }
            }
        }

        // The marker is drawn last so it is visible over the series. It is a
        // separate pass because it must appear even where no sample reaches.
        if let Some(m) = self.marker {
            let norm = ((m - lo) / span).clamp(0.0, 1.0);
            let y = area.y + ((1.0 - norm) * (rows.saturating_sub(1)) as f32).round() as u16;
            if y < area.y + area.height {
                for x in area.x..area.x + area.width {
                    if let Some(cell) = buf.cell_mut((x, y)) {
                        // A dot, not a dash: a dash reads as a data point.
                        cell.set_char('·').set_style(self.marker_style);
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ratatui::backend::TestBackend;
    use ratatui::Terminal;

    fn render(data: &[f32], w: u16, h: u16) -> Vec<String> {
        let mut term = Terminal::new(TestBackend::new(w, h)).expect("terminal");
        term.draw(|f| {
            f.render_widget(
                Sparkline::new(data).bounds(0.0, 1.0),
                f.area(),
            )
        })
        .expect("draw");
        let buf = term.backend().buffer().clone();
        (0..h)
            .map(|y| {
                (0..w)
                    .map(|x| buf.cell((x, y)).map(|c| c.symbol()).unwrap_or(" "))
                    .collect::<String>()
            })
            .collect()
    }

    #[test]
    fn empty_data_draws_nothing() {
        let rows = render(&[], 10, 3);
        assert!(rows.iter().all(|r| r.trim().is_empty()), "{rows:?}");
    }

    #[test]
    fn a_full_series_reaches_the_top_row() {
        let data = vec![1.0f32; 20];
        let rows = render(&data, 10, 4);
        assert!(rows[0].contains('⣿') || !rows[0].trim().is_empty(),
                "top row should carry dots: {rows:?}");
    }

    #[test]
    fn a_low_series_stays_near_the_bottom() {
        let data = vec![0.02f32; 20];
        let rows = render(&data, 10, 4);
        assert!(rows[0].trim().is_empty(), "top row should be empty: {rows:?}");
        assert!(!rows[3].trim().is_empty(), "bottom row should have dots: {rows:?}");
    }

    #[test]
    fn braille_resolves_values_blocks_would_collapse() {
        // 0.90 and 0.99 must not render identically; with block characters they do.
        let a = render(&[0.90f32; 8], 4, 4);
        let b = render(&[0.99f32; 8], 4, 4);
        assert_ne!(a, b, "braille should distinguish 0.90 from 0.99");
    }

    #[test]
    fn the_newest_sample_is_at_the_right_edge() {
        let mut data = vec![0.0f32; 18];
        data.push(1.0);
        let rows = render(&data, 10, 4);
        let right_edge: String = rows.iter().map(|r| r.chars().last().unwrap_or(' ')).collect();
        assert!(!right_edge.trim().is_empty(), "right edge should hold the newest point");
    }

    #[test]
    fn a_marker_draws_even_with_no_data() {
        let mut term = Terminal::new(TestBackend::new(10, 3)).expect("terminal");
        term.draw(|f| {
            f.render_widget(
                Sparkline::new(&[]).bounds(0.0, 1.0).marker(0.5, Style::default()),
                f.area(),
            )
        })
        .expect("draw");
        let buf = term.backend().buffer().clone();
        let has_marker = (0..3).any(|y| (0..10).any(|x| buf.cell((x, y)).map(|c| c.symbol()) == Some("·")));
        assert!(has_marker, "marker should be drawn");
    }
}