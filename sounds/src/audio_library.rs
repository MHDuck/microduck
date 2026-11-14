//! The phone-uploaded voice library shared by mediad and robotd.
//!
//! A replacement publishes a new immutable WAV, then atomically swaps the index. Playback opens
//! its file under the same lock before releasing it, so an in-flight sound survives replacement.
//! Validation and decoding belong on an HTTP/RPC worker, never the servo control thread.

use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::{Cursor, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

pub const DEFAULT_DIRECTORY: &str = "/var/lib/duck-audio";
pub const MAX_AUDIO_BYTES: usize = 8 * 1024 * 1024;
const MAX_INDEX_BYTES: u64 = 256 * 1024;
const MAX_ITEMS: usize = 128;
const MAX_LIBRARY_BYTES: u64 = 128 * 1024 * 1024;
pub const TAGS: [&str; 8] = [
    "alarm", "greet", "inquire", "peck", "chirp", "coo", "laugh", "wheee",
];

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Item {
    pub id: String,
    pub name: String,
    pub bytes: u64,
    pub duration_s: f64,
    pub rate: u32,
    pub channels: u16,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    #[serde(flatten)]
    item: Item,
    revision: String,
}

#[derive(Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Index {
    items: Vec<Entry>,
    overrides: BTreeMap<String, Entry>,
}

#[derive(Serialize)]
pub struct Listing {
    pub items: Vec<Item>,
    pub tags: [&'static str; 8],
    pub overrides: BTreeMap<String, Item>,
    pub uploads: bool,
}

#[derive(Clone)]
pub struct Library {
    root: PathBuf,
}

impl Default for Library {
    fn default() -> Self {
        Self::new(DEFAULT_DIRECTORY)
    }
}

impl Library {
    pub fn new(root: impl Into<PathBuf>) -> Self {
        Self { root: root.into() }
    }

    /// An absent directory/index is an empty library, so firmware works before its first upload.
    pub fn list(&self) -> Result<Listing> {
        let index = self.read_index()?;
        Ok(Listing {
            items: index.items.into_iter().map(|entry| entry.item).collect(),
            tags: TAGS,
            overrides: index
                .overrides
                .into_iter()
                .map(|(tag, entry)| (tag, entry.item))
                .collect(),
            uploads: true,
        })
    }

    pub fn resolve_file(&self, id: &str) -> Result<PathBuf> {
        validate_id(id)?;
        let index = self.read_index()?;
        let entry = index
            .items
            .iter()
            .find(|entry| entry.item.id == id)
            .context("找不到该自定义音频，请刷新音频库")?;
        self.entry_path(entry)
    }

    pub fn resolve_override(&self, tag: &str) -> Result<Option<PathBuf>> {
        validate_tag(tag)?;
        self.read_index()?
            .overrides
            .get(tag)
            .map(|entry| self.entry_path(entry))
            .transpose()
    }

    pub fn open_file(&self, id: &str) -> Result<File> {
        let _lock = self.read_lock()?;
        File::open(self.resolve_file(id)?).context("无法打开自定义音频")
    }

    pub fn open_override(&self, tag: &str) -> Result<Option<File>> {
        let _lock = self.read_lock()?;
        self.resolve_override(tag)?
            .map(File::open)
            .transpose()
            .context("无法打开替换音频")
    }

    /// `replace_id` retains a custom sound's id; `tag` replaces a fixed button's sound.
    pub fn upload(
        &self,
        name: &str,
        data: &[u8],
        replace_id: Option<&str>,
        tag: Option<&str>,
    ) -> Result<Item> {
        validate_name(name)?;
        ensure!(
            replace_id.is_none() || tag.is_none(),
            "不能同时指定自定义音频和固定声音"
        );
        if let Some(id) = replace_id {
            validate_id(id)?;
        }
        if let Some(tag) = tag {
            validate_tag(tag)?;
        }
        let (duration_s, rate, channels) = validate_wav(data)?;
        let _lock = self.write_lock()?;
        let mut index = self.read_index()?;
        let previous = if let Some(id) = replace_id {
            Some(
                index
                    .items
                    .iter()
                    .find(|entry| entry.item.id == id)
                    .context("找不到要替换的音频，请刷新音频库")?
                    .clone(),
            )
        } else if let Some(tag) = tag {
            index.overrides.get(tag).cloned()
        } else {
            ensure!(
                index.items.len() < MAX_ITEMS,
                "音频库最多保存 128 个文件，请先删除不需要的音频"
            );
            None
        };
        let total: u64 = index.entries().map(|entry| entry.item.bytes).sum();
        ensure!(
            total - previous.as_ref().map_or(0, |entry| entry.item.bytes) + data.len() as u64
                <= MAX_LIBRARY_BYTES,
            "音频库已满，请先删除不需要的音频"
        );
        let id = previous
            .as_ref()
            .map_or_else(new_id, |entry| entry.item.id.clone());
        let revision = format!("{}-{}.wav", id, new_id());
        let item = Item {
            id,
            name: name.to_owned(),
            bytes: data.len() as u64,
            duration_s,
            rate,
            channels,
        };
        let entry = Entry {
            item: item.clone(),
            revision: revision.clone(),
        };
        if let Some(tag) = tag {
            index.overrides.insert(tag.to_owned(), entry);
        } else if let Some(id) = replace_id {
            *index
                .items
                .iter_mut()
                .find(|entry| entry.item.id == id)
                .unwrap() = entry;
        } else {
            index.items.push(entry);
        }

        // Publishing the file cannot overwrite a live revision. A failed index commit removes
        // only this new file, leaving both the old index and its WAV untouched.
        let target = self.root.join(&revision);
        let mut temp = tempfile::NamedTempFile::new_in(&self.root)?;
        set_file_permissions(temp.as_file())?;
        temp.write_all(data)?;
        temp.as_file().sync_all()?;
        temp.persist_noclobber(&target)
            .context("无法保存上传音频")?;
        if let Err(error) = self.save_index(&index) {
            let _ = fs::remove_file(&target);
            return Err(error);
        }
        self.remove_unused_revisions(&index);
        Ok(item)
    }

    pub fn delete(&self, id: &str) -> Result<()> {
        validate_id(id)?;
        let _lock = self.write_lock()?;
        let mut index = self.read_index()?;
        let at = index
            .items
            .iter()
            .position(|entry| entry.item.id == id)
            .context("找不到该自定义音频，请刷新音频库")?;
        index.items.remove(at);
        self.save_index(&index)?;
        self.remove_unused_revisions(&index);
        Ok(())
    }

    pub fn restore(&self, tag: &str) -> Result<()> {
        validate_tag(tag)?;
        let _lock = self.write_lock()?;
        let mut index = self.read_index()?;
        index.overrides.remove(tag);
        self.save_index(&index)?;
        self.remove_unused_revisions(&index);
        Ok(())
    }

    fn read_index(&self) -> Result<Index> {
        if !self.root.exists() {
            return Ok(Index::default());
        }
        self.check_root()?;
        let path = self.root.join("index.json");
        if !path.try_exists()? {
            return Ok(Index::default());
        }
        ensure_regular(&path)?;
        let mut bytes = Vec::new();
        File::open(path)?
            .take(MAX_INDEX_BYTES + 1)
            .read_to_end(&mut bytes)?;
        ensure!(bytes.len() as u64 <= MAX_INDEX_BYTES, "音频库索引过大");
        let index: Index =
            serde_json::from_slice(&bytes).context("音频库索引损坏，请保留文件并检查板端日志")?;
        ensure!(
            index.items.len() <= MAX_ITEMS && index.overrides.len() <= TAGS.len(),
            "音频库索引超出限制"
        );
        let mut ids = std::collections::HashSet::new();
        for entry in index.entries() {
            validate_id(&entry.item.id)?;
            validate_name(&entry.item.name)?;
            ensure!(ids.insert(&entry.item.id), "音频库存在重复 ID");
            validate_revision(&entry.revision)?;
            ensure!(
                entry.revision.starts_with(&format!("{}-", entry.item.id)),
                "音频文件 ID 不匹配"
            );
            ensure!(entry.item.bytes <= MAX_AUDIO_BYTES as u64, "音频元数据无效");
        }
        for tag in index.overrides.keys() {
            validate_tag(tag)?;
        }
        Ok(index)
    }

    fn entry_path(&self, entry: &Entry) -> Result<PathBuf> {
        validate_revision(&entry.revision)?;
        let path = self.root.join(&entry.revision);
        ensure_regular(&path)?;
        Ok(path)
    }

    fn check_root(&self) -> Result<()> {
        let metadata = fs::symlink_metadata(&self.root)?;
        ensure!(
            metadata.is_dir() && !metadata.file_type().is_symlink(),
            "音频库目录无效"
        );
        Ok(())
    }

    fn read_lock(&self) -> Result<Option<File>> {
        if !self.root.exists() {
            return Ok(None);
        }
        self.check_root()?;
        let path = self.root.join(".lock");
        if !path.try_exists()? {
            ensure!(!self.root.join("index.json").exists(), "音频库锁文件缺失");
            return Ok(None);
        }
        ensure_regular(&path)?;
        let file = File::open(path)?;
        file.lock_shared()?;
        Ok(Some(file))
    }

    fn write_lock(&self) -> Result<File> {
        let mut builder = fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o750);
        }
        builder
            .create(&self.root)
            .map_err(|error| anyhow::anyhow!(
                "无法创建音频库目录 {}：{error}；请检查 mediad 的 StateDirectory=duck-audio 配置及目录写权限",
                self.root.display()
            ))?;
        self.check_root()?;
        let path = self.root.join(".lock");
        match fs::symlink_metadata(&path) {
            Ok(_) => ensure_regular(&path)?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(path)?;
        set_file_permissions(&file)?;
        file.lock()?;
        Ok(file)
    }

    fn save_index(&self, index: &Index) -> Result<()> {
        let mut temp = tempfile::NamedTempFile::new_in(&self.root)?;
        set_file_permissions(temp.as_file())?;
        serde_json::to_writer(&mut temp, index)?;
        temp.as_file().sync_all()?;
        temp.persist(self.root.join("index.json"))
            .context("音频库索引保存失败，原音频已保留")?;
        // The index is committed. A directory-fsync failure must not make the caller remove the
        // now-live new WAV as if publication had failed.
        #[cfg(unix)]
        if let Ok(directory) = File::open(&self.root) {
            let _ = directory.sync_all();
        }
        Ok(())
    }

    fn remove_unused_revisions(&self, index: &Index) {
        let Ok(entries) = fs::read_dir(&self.root) else {
            return;
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if validate_revision(&name).is_ok()
                && !index.entries().any(|entry| entry.revision == name)
            {
                // An open playback descriptor remains valid on Linux. On Windows an open file
                // may be busy: leave it for the next mutation instead of failing the operation.
                let _ = fs::remove_file(entry.path());
            }
        }
    }
}

impl Index {
    fn entries(&self) -> impl Iterator<Item = &Entry> {
        self.items.iter().chain(self.overrides.values())
    }
}

fn set_file_permissions(file: &File) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        file.set_permissions(fs::Permissions::from_mode(0o640))?;
    }
    #[cfg(not(unix))]
    let _ = file;
    Ok(())
}

fn ensure_regular(path: &Path) -> Result<()> {
    let metadata = fs::symlink_metadata(path)?;
    ensure!(
        metadata.is_file() && !metadata.file_type().is_symlink(),
        "音频库文件无效"
    );
    Ok(())
}

pub fn validate_tag(tag: &str) -> Result<()> {
    ensure!(TAGS.contains(&tag), "未知固定声音");
    Ok(())
}

fn validate_id(id: &str) -> Result<()> {
    ensure!(
        id.len() == 24
            && id
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)),
        "音频 ID 无效"
    );
    Ok(())
}

fn validate_revision(name: &str) -> Result<()> {
    ensure!(
        name.is_ascii()
            && name.len() == 53
            && name.as_bytes()[24] == b'-'
            && name.ends_with(".wav"),
        "音频文件路径无效"
    );
    validate_id(&name[..24])?;
    validate_id(&name[25..49])
}

fn validate_name(name: &str) -> Result<()> {
    ensure!(
        !name.trim().is_empty()
            && name.chars().count() <= 128
            && name.to_ascii_lowercase().ends_with(".wav")
            && !name
                .chars()
                .any(|c| c.is_control() || matches!(c, '/' | '\\' | ':')),
        "音频文件名无效"
    );
    Ok(())
}

fn new_id() -> String {
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    let mut hash = Sha256::new();
    hash.update(
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos()
            .to_le_bytes(),
    );
    hash.update(std::process::id().to_le_bytes());
    hash.update(SEQUENCE.fetch_add(1, Ordering::Relaxed).to_le_bytes());
    hash.finalize()[..12]
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

pub fn validate_wav(data: &[u8]) -> Result<(f64, u32, u16)> {
    ensure!(
        !data.is_empty() && data.len() <= MAX_AUDIO_BYTES,
        "音频文件为空或超过 8 MiB"
    );
    ensure!(
        data.len() >= 44 && &data[..4] == b"RIFF" && &data[8..12] == b"WAVE",
        "必须上传 PCM WAV 音频"
    );
    let declared = u32::from_le_bytes(data[4..8].try_into().unwrap()) as usize + 8;
    ensure!(declared == data.len(), "WAV 数据截断或长度不匹配");
    let mut offset = 12usize;
    let mut data_chunks = 0;
    while offset < data.len() {
        ensure!(offset + 8 <= data.len(), "WAV 数据截断");
        let size = u32::from_le_bytes(data[offset + 4..offset + 8].try_into().unwrap()) as usize;
        if &data[offset..offset + 4] == b"data" {
            data_chunks += 1;
        }
        offset = offset
            .checked_add(8)
            .and_then(|value| value.checked_add(size))
            .and_then(|value| value.checked_add(size % 2))
            .context("WAV 数据长度无效")?;
        ensure!(offset <= data.len(), "WAV 数据截断");
    }
    ensure!(data_chunks == 1, "WAV 必须包含一个音频数据块");
    let mut reader = hound::WavReader::new(Cursor::new(data)).context("无效 WAV 文件")?;
    let spec = reader.spec();
    ensure!(
        spec.channels == 1
            && spec.bits_per_sample == 16
            && spec.sample_format == hound::SampleFormat::Int,
        "请使用 APP 转换后的单声道 16 位 PCM WAV"
    );
    ensure!(
        (8000..=24000).contains(&spec.sample_rate),
        "WAV 采样率须为 8–24 kHz"
    );
    let duration = f64::from(reader.duration()) / f64::from(spec.sample_rate);
    ensure!(duration > 0. && duration <= 120., "音频时长须为 0–120 秒");
    let expected = reader.len();
    let mut actual = 0;
    for sample in reader.samples::<i16>() {
        sample.context("WAV 数据损坏")?;
        actual += 1;
    }
    if actual != expected {
        bail!("WAV 数据截断");
    }
    Ok((duration, spec.sample_rate, spec.channels))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wav(sample: i16) -> Vec<u8> {
        let mut data = Cursor::new(Vec::new());
        let spec = hound::WavSpec {
            channels: 1,
            sample_rate: 8000,
            bits_per_sample: 16,
            sample_format: hound::SampleFormat::Int,
        };
        let mut writer = hound::WavWriter::new(&mut data, spec).unwrap();
        for _ in 0..800 {
            writer.write_sample(sample).unwrap();
        }
        writer.finalize().unwrap();
        data.into_inner()
    }

    #[test]
    fn directory_creation_failure_reports_path_and_service_configuration() {
        let directory = tempfile::tempdir().unwrap();
        let blocked = directory.path().join("not-a-directory");
        fs::write(&blocked, "keep").unwrap();
        let root = blocked.join("audio");
        let error = Library::new(&root)
            .upload("test.wav", &wav(100), None, None)
            .unwrap_err()
            .to_string();
        assert!(error.contains(&root.display().to_string()));
        assert!(error.contains("StateDirectory=duck-audio"));
        assert!(!error.contains("安装新版"));
        assert_eq!(fs::read_to_string(blocked).unwrap(), "keep");
    }

    #[test]
    fn replacement_is_stable_and_failed_validation_preserves_old_file() {
        let dir = tempfile::tempdir().unwrap();
        let library = Library::new(dir.path());
        let old_data = wav(123);
        let item = library.upload("旧声音.wav", &old_data, None, None).unwrap();
        let old_path = library.resolve_file(&item.id).unwrap();
        assert!(
            library
                .upload("bad.wav", b"not audio", Some(&item.id), None)
                .is_err()
        );
        assert_eq!(fs::read(&old_path).unwrap(), old_data);
        let mut playing = library.open_file(&item.id).unwrap();
        let replacement = library
            .upload("新声音.wav", &wav(456), Some(&item.id), None)
            .unwrap();
        assert_eq!(replacement.id, item.id);
        assert_eq!(library.list().unwrap().items.len(), 1);
        let mut still_playing = Vec::new();
        playing.read_to_end(&mut still_playing).unwrap();
        assert_eq!(still_playing, old_data);
        library.delete(&item.id).unwrap();
        assert!(library.open_file(&item.id).is_err());
    }

    #[test]
    fn fixed_override_is_independent_and_restorable() {
        let dir = tempfile::tempdir().unwrap();
        let library = Library::new(dir.path());
        let first = library
            .upload("hello.wav", &wav(1), None, Some("greet"))
            .unwrap();
        let second = library
            .upload("hello2.wav", &wav(2), None, Some("greet"))
            .unwrap();
        assert_eq!(first.id, second.id);
        let listing = library.list().unwrap();
        assert!(listing.items.is_empty());
        assert_eq!(listing.overrides["greet"].name, "hello2.wav");
        assert!(library.open_override("greet").unwrap().is_some());
        library.restore("greet").unwrap();
        assert!(library.open_override("greet").unwrap().is_none());
    }

    #[test]
    fn invalid_targets_names_and_truncated_wav_do_not_create_files() {
        let dir = tempfile::tempdir().unwrap();
        let library = Library::new(dir.path());
        let data = wav(1);
        assert!(library.upload("../escape.wav", &data, None, None).is_err());
        assert!(
            library
                .upload("a.wav", &data, Some("../../etc/passwd"), None)
                .is_err()
        );
        assert!(
            library
                .upload("a.wav", &data, Some("000000000000000000000000"), None)
                .is_err()
        );
        assert!(
            library
                .upload("a.wav", &data, None, Some("unknown"))
                .is_err()
        );
        assert!(
            library
                .upload(
                    "a.wav",
                    &data,
                    Some("000000000000000000000000"),
                    Some("greet")
                )
                .is_err()
        );
        assert!(
            library
                .upload("a.wav", &data[..data.len() - 2], None, None)
                .is_err()
        );
        assert!(library.list().unwrap().items.is_empty());
        assert!(!dir.path().join("index.json").exists());
    }

    #[test]
    fn unsupported_pcm_and_oversized_duration_are_rejected() {
        let valid = wav(1);
        let mut stereo = valid.clone();
        stereo[22..24].copy_from_slice(&2u16.to_le_bytes());
        assert!(validate_wav(&stereo).is_err());
        let mut fast = valid.clone();
        fast[24..28].copy_from_slice(&48000u32.to_le_bytes());
        fast[28..32].copy_from_slice(&96000u32.to_le_bytes());
        assert!(validate_wav(&fast).is_err());
        let mut long = valid[..44].to_vec();
        long.resize(44 + 8000 * 121 * 2, 0);
        let length = long.len() as u32;
        long[4..8].copy_from_slice(&(length - 8).to_le_bytes());
        long[40..44].copy_from_slice(&(length - 44).to_le_bytes());
        assert!(validate_wav(&long).is_err());
        assert!(validate_revision(&format!("{}-{}.wav", "鸭".repeat(8), "a".repeat(24))).is_err());
    }

    #[test]
    fn concurrent_replacements_do_not_lose_other_library_updates() {
        let dir = tempfile::tempdir().unwrap();
        let library = Library::new(dir.path());
        let workers: Vec<_> = (0..8)
            .map(|index| {
                let library = library.clone();
                std::thread::spawn(move || {
                    library
                        .upload(&format!("{index}.wav"), &wav(index), None, None)
                        .unwrap()
                })
            })
            .collect();
        for worker in workers {
            worker.join().unwrap();
        }
        assert_eq!(library.list().unwrap().items.len(), 8);
    }

    #[cfg(unix)]
    #[test]
    fn symlinked_library_and_revision_are_rejected() {
        use std::os::unix::fs::symlink;
        let dir = tempfile::tempdir().unwrap();
        let link = dir.path().join("link");
        symlink(dir.path(), &link).unwrap();
        assert!(
            Library::new(link)
                .upload("a.wav", &wav(1), None, None)
                .is_err()
        );
        let library = Library::new(dir.path());
        let item = library.upload("a.wav", &wav(1), None, None).unwrap();
        let path = library.resolve_file(&item.id).unwrap();
        fs::remove_file(&path).unwrap();
        symlink("/etc/passwd", &path).unwrap();
        assert!(library.open_file(&item.id).is_err());
        fs::remove_file(dir.path().join(".lock")).unwrap();
        let outside = dir.path().join("not-created");
        symlink(&outside, dir.path().join(".lock")).unwrap();
        assert!(library.upload("bad.wav", &wav(1), None, None).is_err());
        assert!(!outside.exists());
    }
}
