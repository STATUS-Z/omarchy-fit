use serde::Deserialize;
use std::collections::HashMap;

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Bundle {
    #[serde(default)]
    pub ticks: u64,
    #[serde(default)]
    pub updated: String,
    #[serde(default)]
    pub foreground: String,
    #[serde(default)]
    pub reader: Option<Reader>,
    #[serde(default)]
    pub siphon: Option<Siphon>,
    #[serde(default)]
    pub boost: Option<Boost>,
    #[serde(default)]
    pub deadline: Option<Deadline>,
    #[serde(default)]
    pub fabric: Option<Fabric>,
    #[serde(default)]
    pub npc: Option<Npc>,
    #[serde(default)]
    pub classes: HashMap<String, NpcClass>,
    #[serde(default)]
    pub plane_reasons: HashMap<String, String>,
    #[serde(default)]
    pub self_overhead: Option<SelfOverhead>,
    #[serde(default)]
    pub counters: Option<Counters>,
    #[serde(default)]
    pub resource: Option<Resource>,
    #[serde(default)]
    pub alignment: Option<Alignment>,
}

/// The daemon's own counters. Shown because they are measured and a monitor that
/// hides half its measurements is reporting on a system it has edited.
#[derive(Debug, Clone, Deserialize, Default)]
pub struct Counters {
    #[serde(default)]
    pub switches: u64,
    #[serde(default)]
    pub predict_hit_rate: f64,
    #[serde(default)]
    pub predict_tables: u64,
    #[serde(default)]
    pub coupling_density: f64,
    #[serde(default)]
    pub coupling_edges: u64,
    #[serde(default)]
    pub hot_mb: f64,
    #[serde(default)]
    pub cold_mb: f64,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Resource {
    #[serde(default)]
    pub units: f64,
    #[serde(default)]
    pub reachable: bool,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub latency_ns: u64,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Alignment {
    #[serde(default)]
    pub last_cell: String,
    #[serde(default)]
    pub total: u64,
    #[serde(default)]
    pub gate: bool,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Reader {
    #[serde(default)]
    pub budget_ns: u64,
    #[serde(default)]
    pub cpu_ns: u64,
    #[serde(default)]
    pub latency_ns: u64,
    #[serde(default)]
    pub cutoff_ns: u64,
    #[serde(default)]
    pub fraction: f64,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub cell: String,
    #[serde(default)]
    pub processed: u64,
    #[serde(default)]
    pub selected: String,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Siphon {
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub ok: bool,
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub sent_units: f64,
    #[serde(default)]
    pub cell: String,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Boost {
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub reason: String,
    #[serde(default)]
    pub autocatalytic: bool,
    #[serde(default)]
    pub rate: BoostRate,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct BoostRate {
    #[serde(default)]
    pub total: f64,
    #[serde(default)]
    pub fabric: f64,
    #[serde(default)]
    pub local: f64,
    #[serde(default)]
    pub reason: String,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Deadline {
    #[serde(default)]
    pub tasks: u64,
    #[serde(default)]
    pub misses: u64,
    #[serde(default)]
    pub worst_latency_ns: u64,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Fabric {
    #[serde(default)]
    pub usable: f64,
    #[serde(default)]
    pub peers: u64,
    #[serde(default)]
    pub reachable: bool,
    #[serde(default)]
    pub backend: String,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Npc {
    #[serde(default)]
    pub generation: u64,
    #[serde(default)]
    pub resident: u64,
    #[serde(default)]
    pub retired: u64,
    #[serde(default)]
    pub pinned: bool,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct NpcClass {
    #[serde(default)]
    pub admitted: bool,
    #[serde(default)]
    pub count: u64,
    #[serde(default)]
    pub last_seen: String,
    #[serde(default)]
    pub cgroup: String,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct SelfOverhead {
    #[serde(default)]
    pub ratio: f64,
    #[serde(default)]
    pub bound: f64,
    #[serde(default)]
    pub gate: bool,
}

pub fn read_bundle(path: &std::path::Path) -> anyhow::Result<Bundle> {
    let raw = std::fs::read_to_string(path)?;
    let bundle: Bundle = serde_json::from_str(&raw)?;
    Ok(bundle)
}

pub fn age_seconds(updated: &str) -> Option<f64> {
    if updated.is_empty() {
        return None;
    }
    let parsed = chrono::NaiveDateTime::parse_from_str(updated, "%Y-%m-%dT%H:%M:%S").ok()?;
    let now = chrono::Local::now().naive_local();
    Some((now - parsed).num_milliseconds() as f64 / 1000.0)
}