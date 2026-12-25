use std::collections::HashMap;
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::mpsc::{RecvTimeoutError, sync_channel};
use std::thread;
use std::time::Duration;

use notify::{Event, EventKind, RecursiveMode, Watcher, event::{AccessKind, AccessMode}};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
type Directories = HashMap<PathBuf, (u64, u64)>;

const RECONCILE_INTERVAL: Duration = Duration::from_secs(30);
const SETTLE_TIME: Duration = Duration::from_millis(75);

fn collector(python: &Path, script: &Path) -> Command {
    let mut command = Command::new(python);
    command.arg("-B").arg(script);
    command
}

fn source_paths(python: &Path, script: &Path) -> Result<Vec<PathBuf>> {
    let output = collector(python, script).arg("--watch-paths").output()?;
    if !output.status.success() {
        return Err(format!("Collector path discovery failed with {}", output.status).into());
    }
    let paths: Vec<PathBuf> = serde_json::from_slice(&output.stdout)?;
    if paths.is_empty() || paths.iter().any(|path| !path.is_absolute()) {
        return Err("The collector must provide absolute source paths".into());
    }
    Ok(paths)
}

fn directory_identity(path: &Path) -> Option<(u64, u64)> {
    let data = fs::metadata(path).ok()?;
    data.is_dir().then(|| (data.dev(), data.ino()))
}

fn refresh_watches(watcher: &mut impl Watcher, paths: &[PathBuf], watched: &mut Directories) {
    let mut desired = Directories::new();
    for path in paths {
        if let Some((parent, identity)) = path.ancestors().skip(1)
            .find_map(|ancestor| directory_identity(ancestor).map(|identity| (ancestor, identity)))
        {
            desired.insert(parent.to_owned(), identity);
            // Watching one level above the directory also catches replacement of the directory itself.
            if let Some(ancestor) = parent.parent() {
                if let Some(identity) = directory_identity(ancestor) {
                    desired.insert(ancestor.to_owned(), identity);
                }
            }
        }
    }
    watched.retain(|path, identity| {
        if desired.get(path) == Some(identity) {
            return true;
        }
        let _ = watcher.unwatch(path);
        false
    });
    for (path, identity) in desired {
        if !watched.contains_key(&path) && watcher.watch(&path, RecursiveMode::NonRecursive).is_ok() {
            watched.insert(path, identity);
        }
    }
}

fn relevant(event: &Event, paths: &[PathBuf]) -> bool {
    event.need_rescan() || matches!(event.kind,
        EventKind::Any | EventKind::Create(_) | EventKind::Modify(_) | EventKind::Remove(_)
        | EventKind::Access(AccessKind::Close(AccessMode::Write))
    ) && event.paths.iter().any(|changed| paths.iter().any(|source| source.starts_with(changed)))
}

fn main() -> Result<()> {
    let args: Vec<PathBuf> = std::env::args_os().skip(1).map(PathBuf::from).collect();
    let [python, script] = args.as_slice() else {
        return Err("Usage: agent-exchange-watch PYTHON COLLECTOR".into());
    };
    let paths = source_paths(python, script)?;
    let (notify, events) = sync_channel(1);
    let watched_paths = paths.clone();
    let mut watcher = match notify::recommended_watcher(move |event: notify::Result<Event>| {
        if event.as_ref().map_or(true, |event| relevant(event, &watched_paths)) {
            let _ = notify.try_send(());
        }
    }) {
        Ok(watcher) => Some(watcher),
        Err(error) => {
            eprintln!("File watching unavailable; using periodic collection: {error}");
            None
        }
    };
    let mut dirs = Directories::new();
    if let Some(watcher) = &mut watcher {
        refresh_watches(watcher, &paths, &mut dirs);
        eprintln!("Agent Exchange watching {} directories", dirs.len());
    }
    loop {
        match collector(python, script).status() {
            Ok(status) if status.success() => (),
            Ok(status) => eprintln!("Agent Exchange collector exited with {status}"),
            Err(error) => eprintln!("Could not start Agent Exchange collector: {error}"),
        }
        let Some(watcher) = &mut watcher else {
            thread::sleep(RECONCILE_INTERVAL);
            continue;
        };
        match events.recv_timeout(RECONCILE_INTERVAL) {
            Ok(()) => {
                thread::sleep(SETTLE_TIME);
                let _ = events.try_recv();
            }
            Err(RecvTimeoutError::Timeout) => (),
            Err(RecvTimeoutError::Disconnected) => return Err("File watcher stopped".into()),
        }
        refresh_watches(watcher, &paths, &mut dirs);
    }
}
