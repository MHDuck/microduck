//! One bounded subscriber for the whole daemon, independent of any control client.
use std::fs::File;
use std::io::{self, Write};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::time::Duration;

use nix::errno::Errno;
use nix::fcntl::{OFlag, open, openat};
use nix::sys::stat::{Mode, mkdirat};
use nix::sys::statvfs::fstatvfs;
use nix::unistd::{Gid, Uid, User, fchown};
use serde::Serialize;
use serde_json::json;
use time::OffsetDateTime;
use tokio::sync::broadcast::{Receiver, error::RecvError};
use tokio::sync::oneshot;

use super::{Record, header};
use crate::{RobotState, mode_of};

const SEGMENT_BYTES: u64 = 64 * 1024 * 1024;
const RESERVE_BYTES: u64 = 512 * 1024 * 1024;

pub struct Recorder {
    stop: oneshot::Sender<()>,
    writer: tokio::task::JoinHandle<()>,
}

impl Recorder {
    pub fn start(state: &Arc<RobotState>, socket: PathBuf, fake: bool) -> Self {
        // Subscribe before the control thread starts, including bus startup failures.
        let rx = state.testlog_tx.subscribe();
        let state = Arc::clone(state);
        let (stop, done) = oneshot::channel();
        let writer = tokio::task::spawn_blocking(move || {
            let result = tokio::runtime::Handle::current().block_on(async {
                let directory = Directory::for_daemon(fake)?;
                record(&directory, &socket, &state, rx, done, SEGMENT_BYTES).await
            });
            if let Err(error) = result {
                tracing::error!(%error, "automatic testlog stopped");
            }
        });
        Self { stop, writer }
    }

    pub async fn finish(self) {
        let _ = self.stop.send(());
        if let Err(error) = self.writer.await {
            tracing::error!(%error, "testlog writer failed");
        }
    }
}

struct Directory {
    dir: File,
    owner: Option<(Uid, Gid)>,
}

impl Directory {
    fn for_daemon(fake: bool) -> io::Result<Self> {
        if !fake && Uid::effective().is_root() {
            let name = option_env!("DUCK_TESTLOG_USER").unwrap_or("radxa");
            let user = User::from_name(name)?
                .ok_or_else(|| io::Error::other(format!("unknown testlog user {name}")))?;
            Self::new(&user.dir, Some((user.uid, user.gid)))
        } else {
            let home = std::env::home_dir().ok_or_else(|| io::Error::other("no home directory"))?;
            Self::new(&home, None)
        }
    }

    fn new(home: &Path, owner: Option<(Uid, Gid)>) -> io::Result<Self> {
        // The systemd service runs as root. Pin the directory, reject symlinks and
        // only change ownership through descriptors for newly created objects.
        let flags = OFlag::O_DIRECTORY | OFlag::O_NOFOLLOW | OFlag::O_CLOEXEC;
        let home = open(home, flags, Mode::empty())?;
        let created = match mkdirat(&home, "log", Mode::S_IRWXU) {
            Ok(()) => true,
            Err(Errno::EEXIST) => false,
            Err(error) => return Err(error.into()),
        };
        let dir = File::from(openat(&home, "log", flags, Mode::empty())?);
        if let Some((uid, gid)) = owner {
            if created {
                fchown(&dir, Some(uid), Some(gid))?;
            } else if dir.metadata()?.uid() != uid.as_raw() {
                return Err(io::Error::other("unexpected owner of ~/log"));
            }
        }
        Ok(Self { dir, owner })
    }

    fn check_space(&self) -> io::Result<()> {
        let fs = fstatvfs(&self.dir)?;
        if fs.blocks_available().saturating_mul(fs.fragment_size()) < RESERVE_BYTES {
            return Err(io::Error::other(
                "less than 512 MiB free on testlog filesystem",
            ));
        }
        Ok(())
    }

    fn create(&self, socket: &Path, state: &RobotState) -> io::Result<File> {
        self.check_space()?;
        let now = OffsetDateTime::now_local().unwrap_or_else(|_| OffsetDateTime::now_utc());
        let (y, m, d) = now.to_calendar_date();
        let (h, min, s, us) = now.to_hms_micro();
        let name = format!(
            "walk-testlog-{y:04}{:02}{d:02}-{h:02}{min:02}{s:02}-{us:06}.jsonl",
            m as u8
        );
        let mut file = File::from(openat(
            &self.dir,
            name.as_str(),
            OFlag::O_WRONLY | OFlag::O_CREAT | OFlag::O_EXCL | OFlag::O_CLOEXEC,
            Mode::S_IRUSR | Mode::S_IWUSR,
        )?);
        if let Some((uid, gid)) = self.owner {
            fchown(&file, Some(uid), Some(gid))?;
        }
        line(
            &mut file,
            &json!({
                "type": "session", "started_at": timestamp(), "socket": socket, "recorder": "robotd"
            }),
        )?;
        line(
            &mut file,
            &header(mode_of(state.mode.load(Ordering::Relaxed))),
        )?;
        tracing::info!(%name, "automatic testlog started");
        Ok(file)
    }
}

fn timestamp() -> String {
    let now = OffsetDateTime::now_utc();
    let (h, m, s, us) = now.to_hms_micro();
    format!("{}T{h:02}:{m:02}:{s:02}.{us:06}Z", now.date())
}

fn line(file: &mut File, row: &impl Serialize) -> io::Result<usize> {
    let mut bytes = serde_json::to_vec(row)?;
    bytes.push(b'\n');
    file.write_all(&bytes)?;
    Ok(bytes.len())
}

fn finish(file: &mut File) -> io::Result<()> {
    line(file, &json!({"type": "stream_end"}))?;
    line(
        file,
        &json!({"type": "session_end", "ended_at": timestamp()}),
    )?;
    file.sync_data()
}

async fn record(
    directory: &Directory,
    socket: &Path,
    state: &RobotState,
    mut rx: Receiver<Record>,
    mut done: oneshot::Receiver<()>,
    segment_bytes: u64,
) -> io::Result<()> {
    let mut file = directory.create(socket, state)?;
    let mut size = 0u64;
    let mut dirty = false;
    let mut sync = tokio::time::interval(Duration::from_millis(500));
    sync.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    loop {
        // Shutdown is signalled after the control thread joins. Drain its last
        // queued frames before closing the file, even when the signal is ready.
        let result = tokio::select! {
            biased;
            _ = sync.tick(), if dirty => {
                file.sync_data()?;
                directory.check_space()?;
                dirty = false;
                continue;
            }
            result = rx.recv() => result,
            _ = &mut done, if rx.is_empty() => break,
        };
        if size >= segment_bytes {
            finish(&mut file)?;
            file = directory.create(socket, state)?;
            size = 0;
        }
        size += match result {
            Ok(row) => line(&mut file, &row)?,
            Err(RecvError::Lagged(count)) => {
                line(&mut file, &json!({"type":"dropped", "count":count}))?
            }
            Err(RecvError::Closed) => break,
        } as u64;
        dirty = true;
    }
    finish(&mut file)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::params::Params;
    use crate::testlog::{BUFFER, ImuDiagnostic};

    #[test]
    fn rejects_a_redirected_log_directory() {
        let home = tempfile::tempdir().unwrap();
        std::os::unix::fs::symlink(home.path(), home.path().join("log")).unwrap();
        assert!(Directory::new(home.path(), None).is_err());
    }

    #[tokio::test]
    async fn drains_queued_records_and_marks_lag_across_standalone_segments() {
        let home = tempfile::tempdir().unwrap();
        let dir = Directory::new(home.path(), Some((Uid::effective(), Gid::effective()))).unwrap();
        let state = RobotState::new(&Params::default(), false, false);
        let rx = state.testlog_tx.subscribe();
        // Fill the ring before starting the consumer. Signal shutdown with a
        // full queue so a premature exit would lose the tail of this run.
        for tick in 0..BUFFER + 3 {
            let row = ImuDiagnostic {
                tick: tick as u64,
                ..Default::default()
            };
            assert!(state.testlog_tx.send(Record::ImuDiagnostic(row)).is_ok());
        }
        let (stop, done) = oneshot::channel();
        stop.send(()).unwrap();
        record(&dir, Path::new("fake.sock"), &state, rx, done, 8192)
            .await
            .unwrap();

        let mut paths: Vec<_> = std::fs::read_dir(home.path().join("log"))
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .collect();
        assert!(paths.len() > 1);
        paths.sort();
        let mut rows = Vec::new();
        for path in paths {
            assert!(
                path.file_name()
                    .unwrap()
                    .to_str()
                    .unwrap()
                    .starts_with("walk-testlog-")
            );
            assert_eq!(path.metadata().unwrap().mode() & 0o777, 0o600);
            let data = std::fs::read_to_string(path).unwrap();
            let lines: Vec<serde_json::Value> = data
                .lines()
                .map(|l| serde_json::from_str(l).unwrap())
                .collect();
            assert_eq!(lines[0]["recorder"], "robotd");
            assert_eq!(lines[1]["type"], "robotd");
            assert_eq!(lines[1]["observation_len"], 61);
            assert_eq!(lines[1]["action_len"], 14);
            assert!(
                !lines[1]["action_joint_ids"]
                    .as_array()
                    .unwrap()
                    .contains(&json!(34))
            );
            assert_eq!(lines[lines.len() - 2]["type"], "stream_end");
            assert_eq!(lines.last().unwrap()["type"], "session_end");
            rows.extend_from_slice(&lines[2..lines.len() - 2]);
        }
        assert_eq!(rows[0], json!({"type":"dropped","count":3}));
        assert_eq!(rows.len(), BUFFER + 1);
        for (i, row) in rows[1..].iter().enumerate() {
            assert_eq!(row["tick"], i + 3);
        }
    }
}
