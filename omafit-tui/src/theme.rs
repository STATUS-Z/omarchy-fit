use ratatui::style::Color;
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

/// Where Omarchy writes the theme it generated for the current wallpaper. It is
/// already in the btop `.theme` format, which is the format omafit reads, so the
/// TUI follows a theme change without omafit owning any colour of its own.
const OMARCHY_THEME: &str = ".local/state/omarchy/current/theme/btop.theme";

#[derive(Debug, Clone)]
pub struct Theme {
    map: HashMap<String, Color>,
    source: Option<PathBuf>,
}

impl Default for Theme {
    fn default() -> Self {
        // Fallbacks only: every one of these keys is overridden the moment a
        // theme file is found, and they exist so a machine with no theme still
        // draws something legible instead of white-on-white.
        let mut map = HashMap::new();
        map.insert("main_fg".to_string(), Color::Rgb(248, 248, 242));
        map.insert("main_bg".to_string(), Color::Rgb(24, 24, 27));
        map.insert("title".to_string(), Color::Rgb(189, 147, 249));
        map.insert("hi_fg".to_string(), Color::Rgb(80, 250, 123));
        map.insert("inactive_fg".to_string(), Color::Rgb(98, 114, 164));
        map.insert("cpu_box".to_string(), Color::Rgb(80, 250, 123));
        map.insert("mem_box".to_string(), Color::Rgb(255, 184, 108));
        map.insert("proc_box".to_string(), Color::Rgb(255, 85, 85));
        map.insert("div_line".to_string(), Color::Rgb(68, 71, 90));
        map.insert("temp_end".to_string(), Color::Rgb(255, 85, 85));
        map.insert("temp_mid".to_string(), Color::Rgb(255, 184, 108));
        map.insert("temp_start".to_string(), Color::Rgb(80, 250, 123));
        Self { map, source: None }
    }
}

impl Theme {
    /// Resolve the theme: an explicit path from `omafit.conf` wins, then
    /// `~/.config/omafit/themes/omarchy.theme`, then Omarchy's own generated
    /// `btop.theme` for the active wallpaper.
    pub fn resolve(explicit: Option<&Path>, config_dir: &Path) -> Self {
        if let Some(path) = explicit {
            if path.is_file() {
                return Self::load_file(path);
            }
        }
        let user = config_dir.join("themes/omarchy.theme");
        if user.is_file() {
            return Self::load_file(&user);
        }
        if let Some(home) = std::env::var_os("HOME") {
            let omarchy = PathBuf::from(home).join(OMARCHY_THEME);
            if omarchy.is_file() {
                return Self::load_file(&omarchy);
            }
        }
        Self::default()
    }

    fn load_file(path: &Path) -> Self {
        let mut theme = Self::default();
        let Ok(text) = fs::read_to_string(path) else {
            return theme;
        };
        for line in text.lines() {
            let line = line.trim();
            let Some(rest) = line.strip_prefix("theme[") else {
                continue;
            };
            let Some((key, val)) = rest.split_once(']') else {
                continue;
            };
            // Omarchy writes `theme[key]="#rrggbb"`, but a hand-written theme may
            // put spaces around the `=`. Accept both: a parser that only takes
            // one form drops half a theme and looks like the theme was ignored.
            let Some(val) = val.trim_start().strip_prefix('=') else {
                continue;
            };
            let key = key.trim();
            let val = val.trim().trim_matches('"');
            if let Some(c) = parse_hex(val) {
                theme.map.insert(key.to_string(), c);
            }
        }
        theme.source = Some(path.to_path_buf());
        theme
    }

    /// The colour for a key, falling back to `main_fg` rather than a hardcoded
    /// white: a missing key should still be readable on the theme's background.
    pub fn color(&self, key: &str) -> Color {
        self.map
            .get(key)
            .or_else(|| self.map.get("main_fg"))
            .copied()
            .unwrap_or(Color::Reset)
    }

    pub fn source(&self) -> Option<&Path> {
        self.source.as_deref()
    }

    /// Border colour for a panel, keyed the way btop names its boxes so an
    /// Omarchy theme lands on the right panel without a mapping table.
    pub fn box_color(&self, key: &str) -> Color {
        self.color(key)
    }
}

fn parse_hex(s: &str) -> Option<Color> {
    let s = s.trim_start_matches('#');
    if s.len() != 6 {
        return None;
    }
    let r = u8::from_str_radix(&s[0..2], 16).ok()?;
    let g = u8::from_str_radix(&s[2..4], 16).ok()?;
    let b = u8::from_str_radix(&s[4..6], 16).ok()?;
    Some(Color::Rgb(r, g, b))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn parses_btop_theme_syntax() {
        let dir = std::env::temp_dir().join(format!("omafit-theme-{}", std::process::id()));
        fs::create_dir_all(&dir).expect("mkdir");
        let path = dir.join("t.theme");
        let mut f = fs::File::create(&path).expect("create");
        writeln!(f, "# comment").expect("write");
        writeln!(f, "theme[main_bg]=\"#0c0000\"").expect("write");
        writeln!(f, "theme[main_fg] = \"#ff006a\"").expect("write");
        writeln!(f, "theme[not_a_colour]=\"nope\"").expect("write");
        drop(f);

        let theme = Theme::load_file(&path);
        assert_eq!(theme.color("main_bg"), Color::Rgb(12, 0, 0));
        assert_eq!(theme.color("main_fg"), Color::Rgb(255, 0, 106));
        // An unparseable value must not become black-on-black.
        assert_eq!(theme.color("not_a_colour"), Color::Rgb(255, 0, 106));
        assert_eq!(theme.source(), Some(path.as_path()));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn missing_key_falls_back_to_foreground_not_white() {
        let theme = Theme::default();
        let fg = theme.color("main_fg");
        assert_eq!(theme.color("never_defined"), fg);
    }

    #[test]
    fn resolve_prefers_the_explicit_path_then_the_user_theme() {
        let dir = std::env::temp_dir().join(format!("omafit-resolve-{}", std::process::id()));
        fs::create_dir_all(dir.join("themes")).expect("mkdir");
        let explicit = dir.join("explicit.theme");
        fs::write(&explicit, "theme[main_bg]=\"#010203\"\n").expect("write explicit");
        let user = dir.join("themes/omarchy.theme");
        fs::write(&user, "theme[main_bg]=\"#040506\"\n").expect("write user");

        let picked = Theme::resolve(Some(&explicit), &dir);
        assert_eq!(picked.source(), Some(explicit.as_path()));
        assert_eq!(picked.color("main_bg"), Color::Rgb(1, 2, 3));

        // Without an explicit path the user's theme dir wins over anything Omarchy wrote.
        let fallback = Theme::resolve(None, &dir);
        assert_eq!(fallback.source(), Some(user.as_path()));
        assert_eq!(fallback.color("main_bg"), Color::Rgb(4, 5, 6));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_theme_that_does_not_exist_yields_the_fallback_palette() {
        let theme = Theme::load_file(Path::new("/nonexistent/x.theme"));
        assert!(theme.source().is_none());
        assert_ne!(theme.color("main_bg"), theme.color("main_fg"));
    }
}