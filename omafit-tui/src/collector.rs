use crate::bundle::{read_bundle, Bundle};
use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

/// How many samples the history keeps. At the default 500 ms poll this is four
/// minutes, which is long enough for a trend to be visible and short enough that
/// the whole ring is a few kilobytes.
pub const HISTORY: usize = 480;

#[derive(Debug, Clone)]
pub struct FeedStatus {
    pub live: bool,
    pub reason: String,
}

/// One point of history: the numbers worth trending, captured together so a
/// sparkline and a panel can never disagree about the same instant.
#[derive(Debug, Clone, Copy, Default)]
pub struct Sample {
    /// Reader CPU as a fraction of its window budget. 1.0 is exactly on budget.
    pub reader_fraction: f32,
    /// Reader read-to-decision latency, in milliseconds.
    pub latency_ms: f32,
    /// Self overhead as a fraction of the machine, against `SELF_OVERHEAD_MAX`.
    pub overhead: f32,
    /// Fabric usable capacity.
    pub fabric: f32,
    /// Siphon units moved this window.
    pub siphon_units: f32,
}

#[derive(Debug, Clone)]
pub struct Feed {
    pub bundle: Option<Bundle>,
    pub status: FeedStatus,
    /// Oldest first. Bounded by `HISTORY`; a full ring drops the oldest point.
    pub history: VecDeque<Sample>,
}

impl Default for Feed {
    fn default() -> Self {
        Self {
            bundle: None,
            status: FeedStatus {
                live: false,
                reason: String::new(),
            },
            history: VecDeque::with_capacity(HISTORY),
        }
    }
}

impl Feed {
    /// Append one point, evicting the oldest when full.
    fn push(&mut self, sample: Sample) {
        if self.history.len() == HISTORY {
            self.history.pop_front();
        }
        self.history.push_back(sample);
    }

    /// The series for one field, oldest first, for a sparkline.
    pub fn series(&self, pick: impl Fn(&Sample) -> f32) -> Vec<f32> {
        self.history.iter().map(pick).collect()
    }
}

pub type SharedFeed = Arc<Mutex<Feed>>;

fn sample_of(bundle: &Bundle) -> Sample {
    let reader_fraction = bundle
        .reader
        .as_ref()
        .map(|r| {
            if r.budget_ns > 0 {
                (r.cpu_ns as f32 / r.budget_ns as f32).clamp(0.0, 4.0)
            } else {
                0.0
            }
        })
        .unwrap_or(0.0);

    // The bundle carries the reader's own p95 latency; the cutoff is the scale it
    // should be read against, so history is in units of the cutoff rather than raw
    // milliseconds. That keeps a sparkline meaningful if the cutoff ever changes.
    let latency_ms = bundle
        .reader
        .as_ref()
        .map(|r| r.latency_ns as f32 / 1e6)
        .unwrap_or(0.0);

    let overhead = bundle
        .self_overhead
        .as_ref()
        .map(|o| o.ratio as f32)
        .unwrap_or(0.0);

    let fabric = bundle
        .fabric
        .as_ref()
        .map(|f| f.usable as f32)
        .unwrap_or(0.0);

    let siphon_units = bundle
        .siphon
        .as_ref()
        .map(|s| s.sent_units as f32)
        .unwrap_or(0.0);

    Sample {
        reader_fraction,
        latency_ms,
        overhead,
        fabric,
        siphon_units,
    }
}

pub fn spawn_collector(
    bundle_path: PathBuf,
    update_ms: u64,
    shared: SharedFeed,
) -> thread::JoinHandle<()> {
    thread::spawn(move || loop {
        match read_bundle(&bundle_path) {
            Ok(bundle) => {
                let sample = sample_of(&bundle);
                let mut guard = shared.lock().expect("feed mutex");
                guard.bundle = Some(bundle);
                guard.status = FeedStatus {
                    live: true,
                    reason: String::new(),
                };
                guard.push(sample);
            }
            Err(e) => {
                let mut guard = shared.lock().expect("feed mutex");
                guard.status = FeedStatus {
                    live: false,
                    reason: format!("{e:#}"),
                };
            }
        }
        thread::sleep(Duration::from_millis(update_ms));
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn history_is_bounded_and_keeps_the_newest() {
        let mut feed = Feed::default();
        for i in 0..(HISTORY + 50) {
            feed.push(Sample {
                reader_fraction: i as f32,
                ..Default::default()
            });
        }
        assert_eq!(feed.history.len(), HISTORY);
        // The oldest point must be the first one that survived the ring, not zero.
        assert_eq!(feed.history.front().unwrap().reader_fraction, 50.0);
        assert_eq!(feed.history.back().unwrap().reader_fraction, (HISTORY + 49) as f32);
    }

    #[test]
    fn series_follows_history_order() {
        let mut feed = Feed::default();
        feed.push(Sample { fabric: 1.0, ..Default::default() });
        feed.push(Sample { fabric: 2.0, ..Default::default() });
        assert_eq!(feed.series(|s| s.fabric), vec![1.0, 2.0]);
    }

    #[test]
    fn an_empty_feed_has_no_series() {
        let feed = Feed::default();
        assert!(feed.series(|s| s.fabric).is_empty());
    }
}