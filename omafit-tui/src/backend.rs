// A backend that writes colours itself instead of letting crossterm decide.
//
// crossterm 0.28 memoizes `NO_COLOR` on first use and, when it is set, returns an
// empty string for every colour. Ratatui still writes the escape wrapper, so the
// terminal receives `ESC [ ; m` — an SGR with no parameters. A terminal ignores
// it, and the whole UI renders monochrome. `NO_COLOR` is a convention for
// filtering plain-text output; a full-screen TUI is not plain text, and a
// terminal UI with no colour is not "respecting a preference", it is broken.
//
// So this backend formats cell colours from ratatui's own `Color` values and
// delegates everything else (cursor, clear, size) to crossterm, which has no say
// over colour here.

use crossterm::cursor::{Hide, MoveTo, Show};
use crossterm::terminal::{self, Clear, ClearType as CtClearType};
use crossterm::{execute, queue};
use ratatui::backend::{Backend, ClearType, WindowSize};
use ratatui::buffer::Cell;
use ratatui::layout::{Position, Size};
use ratatui::style::{Color, Modifier};
use std::io::{self, Stdout, Write};

pub struct TrueColorBackend {
    out: Stdout,
}

impl TrueColorBackend {
    pub fn new(out: Stdout) -> Self {
        Self { out }
    }
}

impl Write for TrueColorBackend {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        self.out.write(buf)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.out.flush()
    }
}

fn fg_code(color: Color, out: &mut String) {
    match color {
        Color::Reset => out.push_str("39"),
        Color::Black => out.push_str("30"),
        Color::Red => out.push_str("31"),
        Color::Green => out.push_str("32"),
        Color::Yellow => out.push_str("33"),
        Color::Blue => out.push_str("34"),
        Color::Magenta => out.push_str("35"),
        Color::Cyan => out.push_str("36"),
        Color::Gray => out.push_str("37"),
        Color::DarkGray => out.push_str("90"),
        Color::LightRed => out.push_str("91"),
        Color::LightGreen => out.push_str("92"),
        Color::LightYellow => out.push_str("93"),
        Color::LightBlue => out.push_str("94"),
        Color::LightMagenta => out.push_str("95"),
        Color::LightCyan => out.push_str("96"),
        Color::White => out.push_str("97"),
        Color::Indexed(i) => out.push_str(&format!("38;5;{i}")),
        Color::Rgb(r, g, b) => out.push_str(&format!("38;2;{r};{g};{b}")),
    }
}

fn bg_code(color: Color, out: &mut String) {
    match color {
        Color::Reset => out.push_str("49"),
        Color::Black => out.push_str("40"),
        Color::Red => out.push_str("41"),
        Color::Green => out.push_str("42"),
        Color::Yellow => out.push_str("43"),
        Color::Blue => out.push_str("44"),
        Color::Magenta => out.push_str("45"),
        Color::Cyan => out.push_str("46"),
        Color::Gray => out.push_str("47"),
        Color::DarkGray => out.push_str("100"),
        Color::LightRed => out.push_str("101"),
        Color::LightGreen => out.push_str("102"),
        Color::LightYellow => out.push_str("103"),
        Color::LightBlue => out.push_str("104"),
        Color::LightMagenta => out.push_str("105"),
        Color::LightCyan => out.push_str("106"),
        Color::White => out.push_str("107"),
        Color::Indexed(i) => out.push_str(&format!("48;5;{i}")),
        Color::Rgb(r, g, b) => out.push_str(&format!("48;2;{r};{g};{b}")),
    }
}

fn push_param(params: &mut String, code: &str) {
    if !params.is_empty() {
        params.push(';');
    }
    params.push_str(code);
}

fn modifier_codes(m: Modifier, out: &mut String) {
    const PAIRS: &[(Modifier, &str)] = &[
        (Modifier::BOLD, "1"),
        (Modifier::DIM, "2"),
        (Modifier::ITALIC, "3"),
        (Modifier::UNDERLINED, "4"),
        (Modifier::SLOW_BLINK, "5"),
        (Modifier::RAPID_BLINK, "6"),
        (Modifier::REVERSED, "7"),
        (Modifier::HIDDEN, "8"),
        (Modifier::CROSSED_OUT, "9"),
    ];
    for (flag, code) in PAIRS {
        if m.contains(*flag) {
            push_param(out, code);
        }
    }
}

/// Build the SGR parameters for one cell. Empty means "no styling at all", which
/// is the common case and writes nothing.
fn sgr(cell: &Cell) -> String {
    let mut params = String::new();
    modifier_codes(cell.modifier, &mut params);
    if cell.fg != Color::Reset {
        let mut code = String::new();
        fg_code(cell.fg, &mut code);
        push_param(&mut params, &code);
    }
    if cell.bg != Color::Reset {
        let mut code = String::new();
        bg_code(cell.bg, &mut code);
        push_param(&mut params, &code);
    }
    params
}

impl Backend for TrueColorBackend {
    fn draw<'a, I>(&mut self, content: I) -> io::Result<()>
    where
        I: Iterator<Item = (u16, u16, &'a Cell)>,
    {
        let mut last: Option<(Color, Color, Modifier)> = None;
        let mut buffer = String::new();

        for (x, y, cell) in content {
            if cell.skip {
                continue;
            }
            buffer.push_str(&format!("\x1b[{};{}H", y + 1, x + 1));
            let current = (cell.fg, cell.bg, cell.modifier);
            if last != Some(current) {
                let params = sgr(cell);
                if params.is_empty() {
                    buffer.push_str("\x1b[0m");
                } else {
                    buffer.push_str("\x1b[");
                    buffer.push_str(&params);
                    buffer.push('m');
                }
                last = Some(current);
            }
            buffer.push_str(cell.symbol());
        }
        self.out.write_all(buffer.as_bytes())
    }

    fn hide_cursor(&mut self) -> io::Result<()> {
        execute!(self.out, Hide)
    }

    fn show_cursor(&mut self) -> io::Result<()> {
        execute!(self.out, Show)
    }

    fn get_cursor_position(&mut self) -> io::Result<Position> {
        let (x, y) = crossterm::cursor::position()?;
        Ok(Position::new(x, y))
    }

    fn set_cursor_position<P: Into<Position>>(&mut self, position: P) -> io::Result<()> {
        let p = position.into();
        queue!(self.out, MoveTo(p.x, p.y))
    }

    fn clear(&mut self) -> io::Result<()> {
        queue!(self.out, Clear(CtClearType::All))
    }

    fn clear_region(&mut self, clear_type: ClearType) -> io::Result<()> {
        let mapped = match clear_type {
            ClearType::All => CtClearType::All,
            ClearType::AfterCursor => CtClearType::FromCursorDown,
            ClearType::BeforeCursor => CtClearType::FromCursorUp,
            ClearType::CurrentLine => CtClearType::CurrentLine,
            ClearType::UntilNewLine => CtClearType::UntilNewLine,
        };
        queue!(self.out, Clear(mapped))
    }

    fn append_lines(&mut self, n: u16) -> io::Result<()> {
        for _ in 0..n {
            queue!(self.out, crossterm::terminal::ScrollUp(1))?;
        }
        Ok(())
    }

    fn size(&self) -> io::Result<Size> {
        let (width, height) = terminal::size()?;
        Ok(Size::new(width, height))
    }

    fn window_size(&mut self) -> io::Result<WindowSize> {
        let Size { width, height } = self.size()?;
        Ok(WindowSize {
            columns_rows: Size::new(width, height),
            pixels: Size::new(0, 0),
        })
    }

    fn flush(&mut self) -> io::Result<()> {
        self.out.flush()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rgb_foreground_and_background_are_truecolor() {
        let mut cell = Cell::default();
        cell.fg = Color::Rgb(255, 0, 106);
        cell.bg = Color::Rgb(12, 0, 0);
        assert_eq!(sgr(&cell), "38;2;255;0;106;48;2;12;0;0");
    }

    #[test]
    fn bold_is_emitted_before_colour() {
        let mut cell = Cell::default();
        cell.fg = Color::Rgb(1, 2, 3);
        cell.modifier = Modifier::BOLD;
        assert_eq!(sgr(&cell), "1;38;2;1;2;3");
    }

    #[test]
    fn a_plain_cell_needs_no_parameters() {
        let cell = Cell::default();
        assert_eq!(sgr(&cell), "");
    }

    #[test]
    fn no_color_in_the_environment_cannot_suppress_the_escape() {
        // The regression this backend exists for: with NO_COLOR set, crossterm
        // wrote an empty colour and the terminal received `ESC [ ; m`.
        std::env::set_var("NO_COLOR", "1");
        let mut cell = Cell::default();
        cell.fg = Color::Rgb(255, 0, 106);
        let params = sgr(&cell);
        assert!(!params.is_empty(), "NO_COLOR must not empty a TUI's colour");
        assert!(params.contains("38;2;255;0;106"));
        std::env::remove_var("NO_COLOR");
    }
}