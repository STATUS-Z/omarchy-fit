use crate::bundle::{read_bundle, Bundle};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

#[derive(Debug, Clone)]
pub struct FeedStatus {
    pub live: bool,
    pub reason: String,
}

#[derive(Debug, Clone)]
pub struct Feed {
    pub bundle: Option<Bundle>,
    pub status: FeedStatus,
}

pub type SharedFeed = Arc<Mutex<Feed>>;

pub fn spawn_collector(bundle_path: PathBuf, update_ms: u64, shared: SharedFeed) -> thread::JoinHandle<()> {
    thread::spawn(move || loop {
        match read_bundle(&bundle_path) {
            Ok(bundle) => {
                let mut guard = shared.lock().expect("feed mutex");
                guard.bundle = Some(bundle);
                guard.status = FeedStatus {
                    live: true,
                    reason: String::new(),
                };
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