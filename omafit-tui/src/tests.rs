#[cfg(test)]
mod tests {
    use crate::bundle::{age_seconds, Bundle};
    use crate::config::Config;

    #[test]
    fn parses_the_live_bundle_fixture() {
        let sample = include_str!("../tests/fixtures/minimal_bundle.json");
        let b: Bundle = serde_json::from_str(sample).expect("parse");
        let reader = b.reader.expect("reader");
        assert_eq!(reader.cell, "LG");
        assert_eq!(reader.budget_ns, 100_000_000);
        assert!(b.fabric.expect("fabric").reachable);
    }

    #[test]
    fn an_older_bundle_without_reader_still_parses() {
        // A daemon older than the reader work writes no `reader` key. Showing
        // 0% for a reader that was never measured would be a silent default.
        let b: Bundle = serde_json::from_str(r#"{"ticks": 3, "updated": "2026-01-01T00:00:00"}"#)
            .expect("parse");
        assert!(b.reader.is_none());
        assert_eq!(b.ticks, 3);
    }

    #[test]
    fn age_is_unavailable_for_an_empty_stamp() {
        assert!(age_seconds("").is_none());
        assert!(age_seconds("not a timestamp").is_none());
    }

    #[test]
    fn age_reads_the_document_stamp() {
        let now = chrono::Local::now().naive_local();
        let stamp = (now - chrono::Duration::seconds(30))
            .format("%Y-%m-%dT%H:%M:%S")
            .to_string();
        let age = age_seconds(&stamp).expect("age");
        assert!((25.0..35.0).contains(&age), "age was {age}");
    }

    #[test]
    fn defaults_match_the_daemon_channel() {
        let cfg = Config::default();
        assert_eq!(
            cfg.bundle_path.to_string_lossy(),
            "/var/lib/omarchy-fit/bundle.json"
        );
        assert!(cfg.update_ms >= 100);
    }
}