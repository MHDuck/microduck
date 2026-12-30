//! Hardware choice survives release swaps. The signed release TOML stays intact.
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

use duck_control::{DEFAULT_POSITION, NUM_JOINTS, model};
use robotd_params::{DEFAULT_PATH, Mode, PolicyParams};

pub fn saved_path(policy: &PolicyParams, config: &Path, fake: bool) -> Option<PathBuf> {
    if !policy.remember_mode {
        return None;
    }
    if config == Path::new(DEFAULT_PATH) {
        (!fake).then(|| PathBuf::from("/var/lib/robot/robotd-config/drive-mode"))
    } else {
        Some(config.with_extension("drive-mode"))
    }
}

pub fn restore(policy: &mut PolicyParams, path: &Path) -> io::Result<()> {
    match std::fs::read_to_string(path) {
        Ok(saved) => {
            policy.mode = match saved.trim() {
                "walk" => Mode::Walk,
                "roller" => Mode::Roller,
                _ => {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        path.display().to_string(),
                    ));
                }
            };
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(e) => return Err(e),
    }
    Ok(())
}

pub fn save(path: &Path, mode: Mode) -> io::Result<()> {
    let dir = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    std::fs::create_dir_all(dir)?;
    let mut file = tempfile::NamedTempFile::new_in(dir)?;
    writeln!(file, "{}", mode.as_str())?;
    file.as_file().sync_all()?;
    file.persist(path)?;
    std::fs::File::open(dir)?.sync_all()
}

pub fn home(policy: &PolicyParams, mode: Mode) -> [f64; NUM_JOINTS] {
    match mode {
        Mode::Walk => DEFAULT_POSITION,
        Mode::Roller => policy.roller_home.unwrap_or_else(|| {
            let mut pose = DEFAULT_POSITION;
            pose[model::MOUTH_INDEX] = model::MOUTH_CLOSED;
            pose
        }),
    }
}

/// Wait for the operator to support the body upright. Once rolling, the trained
/// model owns zero-speed coasting as well, until the next stop of the controller.
#[derive(Default)]
pub struct RollerStart {
    upright: Duration,
    pub rolling: bool,
}

impl RollerStart {
    pub fn remaining(&self) -> Duration {
        Duration::from_millis(500).saturating_sub(self.upright)
    }

    pub fn ready(&self) -> bool {
        self.remaining().is_zero()
    }

    pub fn observe(&mut self, stable: bool, dt: Duration, vx: f64) {
        if self.rolling {
            return;
        }
        if !stable {
            self.upright = Duration::ZERO;
        } else if !self.ready() {
            self.upright += dt;
        } else if vx.abs() > 0.001 {
            self.rolling = true;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn persists_only_valid_selections_without_editing_the_config() {
        let dir = tempfile::tempdir().unwrap();
        let config = dir.path().join("robotd.toml");
        std::fs::write(&config, "[policy]").unwrap();
        let mut policy = PolicyParams::default();
        let path = saved_path(&policy, &config, true).unwrap();
        restore(&mut policy, &path).unwrap();
        assert_eq!(policy.mode, Mode::Walk);
        for mode in [Mode::Roller, Mode::Walk] {
            save(&path, mode).unwrap();
            restore(&mut policy, &path).unwrap();
            assert_eq!(policy.mode, mode);
        }
        assert_eq!(std::fs::read_to_string(&config).unwrap(), "[policy]");
        std::fs::write(&path, "unknown").unwrap();
        assert!(restore(&mut policy, &path).is_err());
        policy.remember_mode = false;
        assert!(saved_path(&policy, &config, true).is_none());
    }

    #[test]
    fn roller_needs_continuous_stability_then_an_explicit_move() {
        let mut start = RollerStart::default();
        let dt = Duration::from_millis(250);
        start.observe(true, dt, 0.2);
        start.observe(false, dt, 0.2);
        start.observe(true, dt, 0.2);
        assert!(!start.ready());
        start.observe(true, dt, 0.2);
        assert!(start.ready() && !start.rolling);
        start.observe(true, dt, 0.0);
        assert!(!start.rolling);
        start.observe(true, dt, -0.1);
        assert!(start.rolling);
        start.observe(true, dt, 0.0);
        assert!(start.rolling);
    }
}
