use cx_native::bank_store::BankStore;
use serde_json::{json, Value};
use std::{fs, sync::Arc, thread};
use tempfile::tempdir;

#[test]
fn direct_directory_legacy_and_combined_imports_share_policy() {
    for (index, input) in [
        json!({"questions":{"Alpha.":"B","Beta":"C"}}),
        json!({"video_answers":{"questions":{"Alpha.":"B","Beta":{"answer":"C"}}}}),
        json!({"Alpha.":"B","Beta":"C"}),
    ]
    .into_iter()
    .enumerate()
    {
        let dest = tempdir().unwrap();
        let source = tempdir().unwrap();
        let store = BankStore::new(dest.path().to_owned(), None);
        store.upsert_video_answer("Alpha", "A").unwrap();
        let src = source.path().join("answers.json");
        fs::write(&src, input.to_string()).unwrap();
        let src = if index == 0 { source.path() } else { &src };
        let report = store.merge_with_report(src, false).unwrap();
        assert_eq!((report.inserted, report.updated, report.skipped), (1, 0, 1));
        let saved: Value = serde_json::from_slice(&fs::read(store.video_path()).unwrap()).unwrap();
        assert_eq!(saved["questions"], json!({"Alpha":"A", "Beta":"C"}));
        let report = store.merge_with_report(src, true).unwrap();
        assert_eq!((report.inserted, report.updated, report.skipped), (0, 1, 1));
        let before = fs::read(store.video_path()).unwrap();
        let report = store.merge_with_report(src, true).unwrap();
        assert_eq!((report.inserted, report.updated, report.skipped), (0, 0, 2));
        assert_eq!(fs::read(store.video_path()).unwrap(), before);
    }
}

#[test]
fn invalid_later_source_and_target_leave_all_collections_unchanged() {
    let dest = tempdir().unwrap();
    let source = tempdir().unwrap();
    let store = BankStore::new(dest.path().to_owned(), None);
    let src = source.path().join("answers.json");
    fs::write(
        source.path().join("quiz_answers.json"),
        r#"{"by_id":{"7":"A"}}"#,
    )
    .unwrap();
    fs::write(&src, r#"{"video_answers":{"questions":[]}}"#).unwrap();
    assert!(store.merge_external_bank(source.path(), false).is_err());
    assert!(!store.quiz_path().exists());
    fs::write(&src, r#"{"questions":{"Beta":"C"}}"#).unwrap();
    for bad in [
        "{",
        "[]",
        "null",
        r#"{"questions":[]}"#,
        r#"{"questions":{"Beta":false}}"#,
    ] {
        fs::write(store.video_path(), bad).unwrap();
        assert!(store.checked_stats().is_err());
        let error = store.merge_external_bank(source.path(), true).unwrap_err();
        assert!(error.to_string().contains("answers.json"));
        assert!(!store.quiz_path().exists());
        assert_eq!(fs::read_to_string(store.video_path()).unwrap(), bad);
    }
}

#[test]
fn concurrent_imports_preserve_all_writes_and_derived_index() {
    let dest = tempdir().unwrap();
    let source = tempdir().unwrap();
    let store = Arc::new(BankStore::new(dest.path().to_owned(), None));
    let jobs: Vec<_> = (0..4)
        .map(|i| {
            let path = source.path().join(format!("{i}.json"));
            fs::write(
                &path,
                json!({"questions":{format!("Row{i}"):"A"}}).to_string(),
            )
            .unwrap();
            let store = Arc::clone(&store);
            thread::spawn(move || store.merge_external_bank(&path, false).unwrap()["video"])
        })
        .collect();
    assert_eq!(
        jobs.into_iter().map(|j| j.join().unwrap()).sum::<usize>(),
        4
    );
    let raw: Value = serde_json::from_slice(&fs::read(store.video_path()).unwrap()).unwrap();
    let index: Value = serde_json::from_slice(&fs::read(store.merged_path()).unwrap()).unwrap();
    assert_eq!(raw["questions"].as_object().unwrap().len(), 4);
    assert_eq!(raw["questions"], index["video_answers"]["questions"]);
}

#[test]
fn lock_failure_is_reported_and_retry_succeeds() {
    use cx_native::device_profile::FileInterprocessLock;
    use std::time::Duration;
    let dest = tempdir().unwrap();
    let store = BankStore::new(dest.path().to_owned(), None);
    let path = store.video_path();
    let guard = FileInterprocessLock::acquire(&path, Duration::from_secs(1))
        .require()
        .unwrap();
    let busy = FileInterprocessLock::acquire(&path, Duration::from_secs(1)).require();
    assert!(busy.is_err());
    assert!(dest.path().join("answers.json.lock").exists());
    assert!(!path.exists());
    drop(guard);
    assert!(store.upsert_video_answer("Retry", "A").unwrap());
    assert!(!dest.path().join("answers.json.lock").exists());
}
