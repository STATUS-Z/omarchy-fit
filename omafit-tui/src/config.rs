use anyhow::{Context, Result};
use std::fs;
use std::path::PathBuf;

const DEFAULT_BUNDLE: &str = "/var/lib/omarchy-fit/bundle.json";
const DEFAULT_UPDATE_MS: u64 = 500;

#[derive(Debug, Clone)]
pub struct Config {
    pub bundle_path: PathBuf,
    pub update_ms: u64,
    pub theme_path: Option<PathBuf>,
    pub config_dir: PathBuf,
}

impl Default for Config {
    fn default() -> Self {
        let config_dir = dirs_config();
        Self {
            bundle_path: PathBuf::from(DEFAULT_BUNDLE),
            update_ms: DEFAULT_UPDATE_MS,
            theme_path: None,
            config_dir,
        }
    }
}

fn dirs_config() -> PathBuf {
    std::env::var_os("HOME")
        .map(|h| PathBuf::from(h).join(".config/omafit"))
        .unwrap_or_else(|| PathBuf::from(".config/omafit"))
}

pub fn load() -> Config {
    let mut cfg = Config::default();
    let conf_path = cfg.config_dir.join("omafit.conf");
    if let Ok(text) = fs::read_to_string(&conf_path) {
        parse_conf(&mut cfg, &text);
    }
    if cfg.theme_path.is_none() {
        let theme = cfg.config_dir.join("themes/omarchy.theme");
        if theme.is_file() {
            cfg.theme_path = Some(theme);
        }
    }
    cfg
}

fn parse_conf(cfg: &mut Config, text: &str) {
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        let Some((key, val)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim();
        let val = val.trim().trim_matches('"');
        match key {
            "bundle_path" => cfg.bundle_path = PathBuf::from(val),
            "update_ms" => {
                if let Ok(ms) = val.parse::<u64>() {
                    cfg.update_ms = ms.clamp(100, 10_000);
                }
            }
            "theme" => cfg.theme_path = Some(expand_path(val)),
            _ => {}
        }
    }
}

fn expand_path(s: &str) -> PathBuf {
    if let Some(rest) = s.strip_prefix("~/") {
        if let Ok(home) = std::env::var("HOME") {
            return PathBuf::from(home).join(rest);
        }
    }
    PathBuf::from(s)
}

pub fn ensure_config_dir(cfg: &Config) -> Result<()> {
    fs::create_dir_all(&cfg.config_dir).context("create config dir")?;
    fs::create_dir_all(cfg.config_dir.join("themes")).ok();
    Ok(())
}

pub fn write_default_conf_if_missing(cfg: &Config) -> Result<()> {
    ensure_config_dir(cfg)?;
    let path = cfg.config_dir.join("omafit.conf");
    if path.exists() {
        return Ok(());
    }
    let sample = format!(
        "# omafit — bundle display only; the daemon owns measurement.\n\
         bundle_path = {DEFAULT_BUNDLE}\n\
         update_ms = {DEFAULT_UPDATE_MS}\n\
         # theme = ~/.config/omafit/themes/omarchy.theme\n"
    );
    fs::write(path, sample).context("write default omafit.conf")?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_keys() {
        let mut c = Config::default();
        parse_conf(
            &mut c,
            "bundle_path = /tmp/b.json\nupdate_ms = 750\n# comment\n",
        );
        assert_eq!(c.bundle_path, PathBuf::from("/tmp/b.json"));
        assert_eq!(c.update_ms, 750);
    }
}