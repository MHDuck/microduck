//! Package the actual local release recipe, then inspect the archive.
//! Stub binaries keep these checks independent of cross compilation and hardware.
//! Units, hooks, policy files, signed-source configuration and release notes must ship together.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

/// Where in the release CI stages the binaries it is about to package.
const STAGED: &str = " staged/";

/// The single packaging recipe used by local installs and Gitee releases.
const PACKAGING_SITES: [&str; 1] = ["scripts/dev-push.sh"];

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("xtask/ has a parent")
        .to_path_buf()
}

#[test]
fn rejects_empty_and_oversized_release_notes() {
    let scratch = tempfile::tempdir().unwrap();
    let bins = scratch.path().join("bin");
    std::fs::create_dir(&bins).unwrap();
    std::fs::write(bins.join("updaterd"), "stub").unwrap();
    let notes = scratch.path().join("notes.txt");
    for content in ["  \n".to_string(), "鸭".repeat(1366)] {
        std::fs::write(&notes, content).unwrap();
        let output = std::process::Command::new(env!("CARGO_BIN_EXE_xtask"))
            .current_dir(root())
            .args([
                "package",
                "--version",
                "1.2.3",
                "--allow-version-drift",
                "--zstd-level",
                "1",
            ])
            .arg("--bin-dir")
            .arg(&bins)
            .arg("--out")
            .arg(scratch.path().join("dist"))
            .arg("--changelog-file")
            .arg(&notes)
            .output()
            .unwrap();
        assert!(!output.status.success());
        assert!(String::from_utf8_lossy(&output.stderr).contains("1-4096 UTF-8 bytes"));
    }
}

/// The binaries a workflow copies into the staging directory, by name.
fn staged_binaries(workflow: &str) -> Vec<String> {
    workflow
        .lines()
        .map(str::trim)
        .filter(|l| l.starts_with("cp ") && l.ends_with(STAGED))
        .filter_map(|l| l.trim_end_matches(STAGED).rsplit('/').next())
        .map(str::to_owned)
        .collect()
}

/// The `--include src=dest` pairs a workflow passes, in order.
fn includes(workflow: &str) -> Vec<(String, String)> {
    let mut files: Vec<_> = workflow
        .lines()
        .filter(|l| l.trim_start().starts_with("--include "))
        .filter_map(|l| l.split('"').nth(1))
        .filter_map(|pair| pair.split_once('='))
        .map(|(src, dest)| (src.to_owned(), dest.to_owned()))
        .collect();
    for script in ["tools/servo-web/package.py", "speech/package.py"] {
        assert!(workflow.contains(&format!("python3 {script} --ota-includes")));
        let output = std::process::Command::new(if cfg!(windows) { "python" } else { "python3" })
            .current_dir(root())
            .args([script, "--ota-includes"])
            .output()
            .expect("packaging file list");
        assert!(
            output.status.success(),
            "{}: {}",
            script,
            String::from_utf8_lossy(&output.stderr)
        );
        files.extend(
            String::from_utf8(output.stdout)
                .unwrap()
                .lines()
                .map(|line| {
                    let (src, dest) = line.split_once('=').unwrap();
                    (src.to_owned(), dest.to_owned())
                }),
        );
    }
    assert!(
        workflow.contains("for policy in policies/*.onnx;"),
        "release recipe must include policies"
    );
    for item in std::fs::read_dir(root().join("policies")).unwrap() {
        let path = item.unwrap().path();
        if path.extension().and_then(|ext| ext.to_str()) == Some("onnx") {
            let name = format!("policies/{}", path.file_name().unwrap().to_str().unwrap());
            files.push((name.clone(), name));
        }
    }
    files
}

/// The text of one packaging site.
fn recipe(site: &str) -> String {
    std::fs::read_to_string(root().join(site)).unwrap_or_else(|e| panic!("{site}: {e}"))
}

/// Build the artifact a named workflow would build, and return its entries as
/// `path -> (mode, bytes)`.
///
/// Stub binaries rather than real ones: this is about what the packager places where, and
/// cross-compiling four aarch64 daemons to assert the presence of `bin/robotd` would make the test
/// too slow to keep. Their *names* are the load-bearing part, and those come from the workflow.
fn packaged_release(site: &str) -> BTreeMap<String, (u32, Vec<u8>)> {
    let root = root();
    let workflow = recipe(site);

    let binaries = staged_binaries(&workflow);
    assert!(
        binaries.len() >= 4,
        "{site} should stage several binaries, found {binaries:?} — the parsing above \
         has probably stopped matching the workflow's `cp` lines, which would make every \
         assertion in this file vacuous"
    );

    // Read the channel rather than rely on `package`'s default. A workflow that changed it would
    // otherwise leave this test packaging something production does not.
    let channel = workflow
        .lines()
        .map(str::trim)
        .find_map(|l| l.strip_prefix("--channel "))
        .map(|rest| rest.trim_end_matches(" \\").trim())
        .unwrap_or("daemon");

    let scratch = tempfile::tempdir().expect("tempdir");
    let bin_dir = scratch.path().join("staged");
    std::fs::create_dir_all(&bin_dir).expect("staging dir");
    for name in &binaries {
        std::fs::write(bin_dir.join(name), b"#!/bin/false\n").expect("stub binary");
    }

    // The real workspace version, so `package`'s version-drift guard is exercised rather than
    // waved past with `--allow-version-drift`.
    let manifest: toml::Value =
        toml::from_str(&std::fs::read_to_string(root.join("Cargo.toml")).expect("Cargo.toml"))
            .expect("parse Cargo.toml");
    let version = manifest["workspace"]["package"]["version"]
        .as_str()
        .expect("workspace version");

    let notes = scratch.path().join("notes.txt");
    std::fs::write(&notes, "修复连接问题\n新增 APP 更新入口").unwrap();
    let out = scratch.path().join("dist");
    let mut cmd = std::process::Command::new(env!("CARGO_BIN_EXE_xtask"));
    // `package` resolves `--include` sources and `hooks/preinstall.in` relative to the working
    // directory, exactly as the workflow does from the repository root.
    cmd.current_dir(&root)
        .arg("package")
        .arg("--version")
        .arg(version)
        .arg("--channel")
        .arg(channel)
        .arg("--bin-dir")
        .arg(&bin_dir)
        .arg("--out")
        .arg(&out)
        // Level 1: the artifact is read once and thrown away. At the shipping default of 19 this
        // test would dominate the suite, which is how a test stops being run.
        .arg("--changelog-file")
        .arg(&notes)
        .arg("--base-url")
        .arg(format!(
            "https://gitee.com/offerexe/microduck_rust/releases/download/daemon-v{version}"
        ))
        .arg("--zstd-level")
        .arg("1");
    for (src, dest) in includes(&workflow) {
        cmd.arg("--include").arg(format!("{src}={dest}"));
    }

    let output = cmd.output().expect("run xtask package");
    assert!(
        output.status.success(),
        "xtask package failed for {site}: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let manifest: serde_json::Value =
        serde_json::from_slice(&std::fs::read(out.join("manifest.json")).unwrap()).unwrap();
    let local: serde_json::Value = serde_json::from_slice(
        &std::fs::read(out.join(format!("{version}.manifest.json"))).unwrap(),
    )
    .unwrap();
    assert_eq!(manifest["changelog"], "修复连接问题\n新增 APP 更新入口");
    assert_eq!(manifest["changelog"], local["changelog"]);
    assert!(
        manifest["url"]
            .as_str()
            .unwrap()
            .starts_with("https://gitee.com/offerexe/microduck_rust/")
    );
    assert_eq!(local["url"], format!("{channel}-{version}.tar.zst"));

    let artifact = out.join(format!("{channel}-{version}.tar.zst"));
    let file = std::fs::File::open(&artifact)
        .unwrap_or_else(|e| panic!("package reported success but wrote no {artifact:?}: {e}"));
    let decoder = zstd::Decoder::new(file).expect("zstd frame");

    let mut entries = BTreeMap::new();
    for entry in tar::Archive::new(decoder).entries().expect("tar entries") {
        let mut entry = entry.expect("tar entry");
        let path = entry.path().expect("entry path").display().to_string();
        let mode = entry.header().mode().expect("entry mode");
        let mut bytes = Vec::new();
        std::io::Read::read_to_end(&mut entry, &mut bytes).expect("entry body");
        entries.insert(path, (mode, bytes));
    }
    entries
}

/// The artifact must contain what `scripts/install.sh` reaches for on a bare board.
///
/// Each assertion names a line of that script rather than a general principle, because the
/// script is the consumer and its failure modes are what this is defending.
#[test]
fn the_artifact_carries_what_install_sh_reads() {
    for workflow in PACKAGING_SITES {
        let entries = packaged_release(workflow);

        let robot: toml::Value =
            toml::from_str(&std::fs::read_to_string(root().join("deploy/robotd.toml")).unwrap())
                .unwrap();
        for path in robot["policy"]
            .as_table()
            .unwrap()
            .values()
            .filter_map(|v| v.as_str())
        {
            if let Some(relative) = path.strip_prefix("/opt/robot/daemon/current/") {
                assert!(
                    entries.contains_key(relative),
                    "release is missing configured policy {relative}"
                );
            }
        }
        assert!(
            entries.contains_key("deploy/updater-source.toml"),
            "the signed release must carry its online source"
        );
        for path in [
            "tools/servo-web/server.py",
            "tools/servo-web/index.html",
            "tools/servo-web/board_media.py",
            "tools/servo-web/imu_calibration.py",
            "tools/servo-web/model/model.json",
            "tools/servo-web/model/meshes.bin",
            "tools/servo-web/vendor/three.module.js",
            "tools/servo-web/assets/hello_loud.wav",
            "scripts/setup-servo-web-ota.py",
            "scripts/servo-web-launcher.py",
            "deploy/robotd.toml",
            "scripts/robot-sync-config",
            "speech/recognize.py",
            "speech/prepare.py",
            "speech/catalog.json",
            "scripts/check-feature-runtime.sh",
            "scripts/robot-vision",
            "vision_follow/serve.py",
            "vision_follow/aruco_detector.py",
            "vision_follow/index.html",
            "systemd/vision-follow.service",
        ] {
            assert!(entries.contains_key(path), "release is missing {path}");
        }
        assert_eq!(
            entries["deploy/robotd.toml"].1,
            std::fs::read(root().join("deploy/robotd.toml")).unwrap()
        );
        assert_eq!(entries["scripts/robot-sync-config"].0 & 0o111, 0o111);
        let catalog: serde_json::Value =
            serde_json::from_slice(&entries["speech/catalog.json"].1).unwrap();
        let model = catalog["default"].as_str().unwrap();
        for key in ["encoder", "decoder", "joiner", "tokens", "lexicon"] {
            let file = catalog["models"][model][key].as_str().unwrap();
            assert!(entries.contains_key(&format!("speech/models/{model}/{file}")));
        }
        for file in ["manifest.json", "keywords.txt", "keywords_raw.txt"] {
            assert!(entries.contains_key(&format!("speech/models/{model}/{file}")));
        }
        assert_eq!(
            entries["speech/keywords_raw.txt"].1,
            entries[&format!("speech/models/{model}/keywords_raw.txt")].1,
            "preinstall must see the exact keywords used to prepare the model"
        );
        assert!(!entries.keys().any(|path| path.contains("/.venv/")));
        assert!(
            !entries.contains_key("systemd/servo-web.service"),
            "OTA must not auto-start servo-web"
        );
        for path in entries
            .keys()
            .filter(|path| path.starts_with("tools/servo-web/"))
        {
            let relative = path.trim_start_matches("tools/servo-web/");
            assert!(relative != "directions.json" && !relative.ends_with("offset.json"));
            assert!(
                !["poses/", "calib/", "data/", "logs/"]
                    .iter()
                    .any(|p| relative.starts_with(p))
            );
        }
        // install.sh dies outright without these two: "a robot without it has nothing to run".
        for unit in ["systemd/updaterd.service", "systemd/robotd.service"] {
            assert!(
                entries.contains_key(unit),
                "{workflow}'s artifact has no {unit}, which install.sh refuses to proceed \
                 without. Contents: {:?}",
                entries.keys().collect::<Vec<_>>()
            );
        }

        // `ln -sfn .../current/bin/robotctl /usr/local/bin/robotctl` — a dangling symlink
        // otherwise, and the operator's only tool.
        assert!(
            entries.contains_key("bin/robotctl"),
            "{workflow}'s artifact has no bin/robotctl, so install.sh would symlink \
             /usr/local/bin/robotctl at nothing"
        );

        // `install -m 755 .../current/scripts/robot-rescue /usr/local/sbin/robot-rescue`, which
        // `hooks/postinstall` repeats on every update. Executable in the artifact as well as at the
        // destination: a board where nothing else works is a board where someone runs it in place.
        let (mode, _) = entries.get("scripts/robot-rescue").unwrap_or_else(|| {
            panic!(
                "{workflow}'s artifact has no scripts/robot-rescue, so a board whose release \
                 cannot start has no recovery path that does not go through updaterd"
            )
        });
        assert_eq!(
            mode & 0o111,
            0o111,
            "{workflow} packages scripts/robot-rescue with mode {mode:o}; an operator runs it \
             out of the release directory"
        );

        // install.sh globs `current/systemd/*.service` rather than asserting a list, so a unit
        // landing anywhere else is silently not installed.
        let units: Vec<&String> = entries
            .keys()
            .filter(|p| p.starts_with("systemd/") && p.ends_with(".service"))
            .collect();
        assert!(
            units.len() >= 4,
            "{workflow} should ship several units directly under systemd/, found {units:?}"
        );
    }
}

/// Every unit in the artifact must be able to exec what it names, out of wherever it names it.
///
/// This is bug 3, asserted against the tarball instead of against the workflow that builds it.
/// The unit files were packaged and the binaries were not, so `btd.service` failed with
/// `203/EXEC` — systemd could not execute `current/bin/btd`, because the release did not contain
/// it. Derived from the units rather than from a list kept by hand: adding a service and
/// forgetting to stage its binary fails here.
///
/// The voice installer maintains /opt/robot/voice. The boot recovery net execs out of `/usr/local/sbin` on purpose — it
/// runs when the release cannot, so reading its program through `current` would route the recovery
/// through the thing being recovered. That path is checked too, against the `scripts/` entry the
/// installers copy there, so an `ExecStart` pointing at neither still fails.
#[test]
fn every_unit_in_the_artifact_can_exec_what_it_names() {
    for workflow in PACKAGING_SITES {
        let entries = packaged_release(workflow);

        for (path, (_, bytes)) in entries
            .iter()
            .filter(|(p, _)| p.starts_with("systemd/") && p.ends_with(".service"))
        {
            let unit = String::from_utf8_lossy(bytes);
            let exec = unit
                .lines()
                .find(|l| l.starts_with("ExecStart="))
                .and_then(|l| l.split_whitespace().next())
                .and_then(|l| l.strip_prefix("ExecStart="))
                .unwrap_or_else(|| panic!("{path} has no ExecStart naming a program"));
            let name = exec.rsplit('/').next().expect("a path has a last segment");

            let expected = match exec.strip_prefix("/opt/robot/daemon/current/bin/") {
                Some(_) => format!("bin/{name}"),
                None if exec == "/opt/robot/voice/bin/voiced" => {
                    assert_eq!(path, "systemd/auxiliary/voiced.service");
                    assert!(entries.contains_key("scripts/setup-voiced.py"));
                    let hook = String::from_utf8_lossy(&entries["hooks/postinstall"].1);
                    assert!(hook.contains("voice_unit=systemd/auxiliary/voiced.service"));
                    assert!(hook.contains(
                        "scripts/setup-voiced.py --voice-only bin/voiced \"$voice_unit\""
                    ));
                    "bin/voiced".to_owned()
                }
                None => {
                    assert_eq!(
                        exec,
                        format!("/usr/local/sbin/{name}"),
                        "{workflow} packages {path}, whose ExecStart is {exec:?} — neither in the \
                         release ({}) nor in the base (/usr/local/sbin/). Nothing installs a \
                         program there, so the unit is 203/EXEC on the board",
                        "/opt/robot/daemon/current/bin/"
                    );
                    format!("scripts/{name}")
                }
            };

            assert!(
                entries.contains_key(&expected),
                "{workflow} packages {path}, which execs {exec:?}, but the artifact has no \
                 {expected}. On a board that is 203/EXEC, and it reads as a broken daemon rather \
                 than an incomplete release"
            );
        }
    }
}

/// The recovery net has to arrive whole, and the two halves land differently.
///
/// A timer with no oneshot never runs anything; a oneshot with no timer is never triggered; and
/// either script missing from the artifact leaves a unit pointing at `/usr/local/sbin` with nothing
/// installed there. Each of those is silent until a board needs the recovery it does not have.
#[test]
fn the_boot_recovery_net_is_packaged_whole() {
    for workflow in PACKAGING_SITES {
        let entries = packaged_release(workflow);

        for path in [
            "systemd/robot-boot-check.timer",
            "systemd/robot-boot-check.service",
            "scripts/robot-boot-check",
            "scripts/robot-rescue",
        ] {
            assert!(
                entries.contains_key(path),
                "{workflow}'s artifact has no {path}. Contents: {:?}",
                entries.keys().collect::<Vec<_>>()
            );
        }

        // The oneshot must carry no `[Install]`. Both installers `enable --now` every unit that has
        // one, and doing that here runs a rollback check in the middle of the update that installed
        // it — with daemons legitimately mid-restart, which is what it reads as a broken release.
        let (_, oneshot) = &entries["systemd/robot-boot-check.service"];
        let oneshot = String::from_utf8_lossy(oneshot);
        // A section header at the start of a line, which is what systemd parses and what
        // `hooks/postinstall` greps for. Matching the word anywhere would fire on the comment in
        // the unit that explains why the section is absent.
        assert!(
            !oneshot.lines().any(|l| l.starts_with("[Install]")),
            "robot-boot-check.service has an [Install] section, so the installers will enable and \
             start it during an update rather than leaving it to its timer"
        );

        let (mode, _) = &entries["scripts/robot-boot-check"];
        assert_eq!(mode & 0o111, 0o111, "the check ships without its exec bit");
    }
}

/// Hooks must arrive executable, and `preinstall` must arrive at all.
///
/// The engine spawns these directly; a hook without its executable bit fails the update, inside
/// the gate, on every board, with nobody watching. `hooks/preinstall` is generated by `package`
/// from its template rather than passed as an `--include`, so its presence is a property of the
/// packager and is worth pinning where the packager actually runs.
#[test]
fn hooks_are_packaged_executable() {
    for workflow in PACKAGING_SITES {
        let entries = packaged_release(workflow);

        let hooks: Vec<&String> = entries.keys().filter(|p| p.starts_with("hooks/")).collect();
        assert!(
            hooks.iter().any(|p| p.as_str() == "hooks/preinstall"),
            "{workflow}: package generates hooks/preinstall from hooks/preinstall.in; it is \
             missing. Found {hooks:?}"
        );
        assert!(
            hooks.iter().any(|p| p.as_str() == "hooks/postinstall"),
            "{workflow}: hooks/postinstall installs the release's units — without it a release \
             that adds a daemon silently returns to needing a manual step on every board. \
             Found {hooks:?}"
        );

        for hook in &hooks {
            let (mode, _) = &entries[hook.as_str()];
            assert_eq!(
                mode & 0o111,
                0o111,
                "{workflow} packages {hook} with mode {mode:o}; the engine execs it directly"
            );
        }
    }
}

/// Everything the workflow says it includes must be in the artifact at the path it names.
///
/// The blunt form of bug 2. Weaker than its siblings above and kept because it covers the files
/// they say nothing about — the policies, the journald drop-in, the shipped docs — where a silently
/// dropped `--include` has no unit and no `ExecStart` to give it away.
#[test]
fn every_include_lands_where_the_workflow_says() {
    for name in PACKAGING_SITES {
        let workflow = recipe(name);
        let entries = packaged_release(name);

        for (src, dest) in includes(&workflow) {
            assert!(
                entries.contains_key(&dest),
                "{name} includes {src:?} as {dest:?}, which is not in the artifact"
            );
        }
    }
}
