// Terminal ownership: entering raw mode and the alternate screen is a mutation of
// the user's shell, so it must be undone on every exit path — normal quit, an error
// return, or a panic inside a draw. A guard that restores on Drop plus a panic hook
// covers all three; without the hook a panic leaves the shell with no echo and no
// cursor, which reads as "my terminal is broken" long after omafit is gone.

use anyhow::Result;
use crossterm::cursor::Show;
use crossterm::event::{DisableMouseCapture, EnableMouseCapture};
use crossterm::terminal::{disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen};
use crossterm::execute;
use ratatui::Terminal;
use std::io;

use crate::backend::TrueColorBackend;

pub type Tui = Terminal<TrueColorBackend>;

pub struct TerminalGuard {
    terminal: Tui,
}

impl TerminalGuard {
    pub fn enter() -> Result<Self> {
        let mut stdout = io::stdout();
        enable_raw_mode()?;
        // Mouse capture is part of entering, not a separate opt-in: a TUI that
        // answers the mouse only sometimes is worse than one that never does,
        // because the user cannot predict which. `restore` disables it, so the
        // shell gets its own selection behaviour back on exit.
        if let Err(e) = execute!(stdout, EnterAlternateScreen, EnableMouseCapture) {
            // Raw mode is already on at this point; leaving it on would be worse
            // than the original failure.
            let _ = disable_raw_mode();
            return Err(e.into());
        }
        match Terminal::new(TrueColorBackend::new(stdout)) {            Ok(terminal) => Ok(Self { terminal }),
            Err(e) => {
                restore();
                Err(e.into())
            }
        }
    }

    pub fn terminal_mut(&mut self) -> &mut Tui {
        &mut self.terminal
    }
}

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        restore();
    }
}

/// Undo every terminal mutation. Idempotent and error-swallowing on purpose: it
/// runs from Drop and from the panic hook, where there is nowhere to report a
/// failure and a second call must not panic.
pub fn restore() {
    let _ = disable_raw_mode();
    let _ = execute!(io::stdout(), DisableMouseCapture, LeaveAlternateScreen, Show);
}

pub fn install_panic_hook() {
    let previous = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        restore();
        previous(info);
    }));
}