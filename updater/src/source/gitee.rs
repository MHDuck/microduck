//! Gitee release attachments. The signed manifest remains the trust boundary.
use std::{collections::BTreeMap, path::Path};

use serde::Deserialize;

use crate::Error;
use crate::manifest::Manifest;
use crate::source::{FetchedArtifact, ProgressSink, SignedBytes, Source, http};

const PER_PAGE: usize = 100;
// shortcut: scan at most 500 releases; raise this cap when retained history exceeds it.
const MAX_PAGES: usize = 5;

pub struct GiteeReleases {
    repo: String,
    tag_prefix: String,
    manifest_asset: String,
    ref_tag_prefix: String,
    staging_tag_prefix: String,
    client: reqwest::Client,
    api: String,
    // A source is created per check/apply; share attachment pages within that operation.
    attachments: tokio::sync::Mutex<BTreeMap<u64, Vec<Attachment>>>,
}

#[derive(Debug, Deserialize)]
struct Release {
    id: u64,
    tag_name: String,
    #[serde(default)]
    prerelease: bool,
}

#[derive(Debug, Deserialize)]
struct Attachment {
    name: String,
    browser_download_url: String,
}

pub(crate) fn valid_repo(repo: &str) -> bool {
    let parts: Vec<_> = repo.split('/').collect();
    parts.len() == 2
        && parts.iter().all(|part| {
            !part.is_empty()
                && !matches!(*part, "." | "..")
                && part
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
        })
}

impl GiteeReleases {
    pub fn new(
        repo: String,
        tag_prefix: String,
        manifest_asset: String,
        ref_tag_prefix: String,
        staging_tag_prefix: String,
    ) -> Self {
        Self {
            repo,
            tag_prefix,
            manifest_asset,
            ref_tag_prefix,
            staging_tag_prefix,
            client: http::client().expect("HTTP client"),
            api: "https://gitee.com/api/v5".into(),
            attachments: Default::default(),
        }
    }

    fn api_url(&self, suffix: &str) -> String {
        format!("{}/repos/{}/{}", self.api, self.repo, suffix)
    }

    async fn release_for_tag(&self, tag: &str) -> Result<Release, Error> {
        let mut url = reqwest::Url::parse(&self.api_url("releases/tags/"))
            .map_err(|e| Error::Config(e.to_string()))?;
        url.path_segments_mut().unwrap().pop_if_empty().push(tag);
        let bytes = http::get_bytes(&self.client, url.as_str(), Some("application/json")).await?;
        let release: Release = serde_json::from_slice(&bytes)
            .map_err(|e| Error::Network(format!("parsing Gitee release {tag}: {e}")))?;
        if release.tag_name != tag {
            return Err(Error::Verification(
                "Gitee returned a different release tag".into(),
            ));
        }
        Ok(release)
    }

    async fn newest_under(&self, prefix: &str, staging: bool) -> Result<semver::Version, Error> {
        let mut best = None;
        for page in 1..=MAX_PAGES {
            let url = self.api_url(&format!("releases?per_page={PER_PAGE}&page={page}"));
            let bytes = http::get_bytes(&self.client, &url, Some("application/json")).await?;
            let releases: Vec<Release> = serde_json::from_slice(&bytes)
                .map_err(|e| Error::Network(format!("parsing Gitee releases: {e}")))?;
            let count = releases.len();
            for release in releases {
                if release.prerelease && !staging {
                    continue;
                }
                if let Some(version) = release
                    .tag_name
                    .strip_prefix(prefix)
                    .and_then(|s| semver::Version::parse(s).ok())
                    && version.pre.is_empty()
                    && best.as_ref().is_none_or(|b| version > *b)
                {
                    best = Some(version);
                }
            }
            if count < PER_PAGE {
                break;
            }
        }
        best.ok_or_else(|| {
            Error::Network(format!(
                "Gitee repository {} has no published release with prefix {prefix:?}",
                self.repo
            ))
        })
    }

    async fn attachment_url(&self, release: &Release, name: &str) -> Result<String, Error> {
        let mut cached = self.attachments.lock().await;
        if let Some(files) = cached.get(&release.id) {
            return self.find_attachment(release, files, name);
        }
        let mut all_files = Vec::new();
        for page in 1..=MAX_PAGES {
            // Gitee's release.assets is NOT GitHub's asset array. Use its attachment API.
            let url = self.api_url(&format!(
                "releases/{}/attach_files?per_page={PER_PAGE}&page={page}",
                release.id
            ));
            let bytes = http::get_bytes(&self.client, &url, Some("application/json")).await?;
            let files: Vec<Attachment> = serde_json::from_slice(&bytes)
                .map_err(|e| Error::Network(format!("parsing Gitee attachments: {e}")))?;
            if files.is_empty() && page == 1 {
                return Err(Error::ReleaseNotReady {
                    repo: self.repo.clone(),
                    tag: release.tag_name.clone(),
                });
            }
            let count = files.len();
            all_files.extend(files);
            if count < PER_PAGE {
                break;
            }
        }
        let result = self.find_attachment(release, &all_files, name);
        cached.insert(release.id, all_files);
        result
    }

    fn find_attachment(
        &self,
        release: &Release,
        files: &[Attachment],
        name: &str,
    ) -> Result<String, Error> {
        if let Some(file) = files.iter().find(|file| file.name == name) {
            validate_download_url(&file.browser_download_url)?;
            return Ok(file.browser_download_url.clone());
        }
        Err(Error::Network(format!(
            "Gitee release {} is incomplete: missing attachment {name}",
            release.tag_name
        )))
    }

    async fn signed_manifest(&self, tag: &str) -> Result<SignedBytes<Manifest>, Error> {
        let release = self.release_for_tag(tag).await?;
        let url = self.attachment_url(&release, &self.manifest_asset).await?;
        let sig = self
            .attachment_url(&release, &format!("{}.minisig", self.manifest_asset))
            .await?;
        let bytes = http::get_bytes(&self.client, &url, None).await?;
        let signature = http::get_bytes(&self.client, &sig, None).await?;
        let parsed = serde_json::from_slice(&bytes)
            .map_err(|e| Error::Corrupt(format!("manifest at {url}: {e}")))?;
        Ok(SignedBytes {
            bytes,
            signature,
            parsed,
        })
    }

    async fn versioned_manifest(
        &self,
        prefix: &str,
        version: semver::Version,
    ) -> Result<SignedBytes<Manifest>, Error> {
        let manifest = self.signed_manifest(&format!("{prefix}{version}")).await?;
        if manifest.parsed.version != version {
            return Err(Error::Verification(
                "release tag and manifest version disagree".into(),
            ));
        }
        Ok(manifest)
    }

    async fn download_url(&self, manifest: &Manifest, value: &str) -> Result<String, Error> {
        let name = safe_file_name(value)?;
        let tag = if value == name {
            format!("{}{}", self.tag_prefix, manifest.version)
        } else {
            let prefix = format!("https://gitee.com/{}/releases/download/", self.repo);
            let tail = value.strip_prefix(&prefix).ok_or_else(|| {
                Error::Verification(
                    "artifact must belong to the configured Gitee repository".into(),
                )
            })?;
            let (tag, file) = tail
                .rsplit_once('/')
                .ok_or_else(|| Error::Verification("invalid Gitee release URL".into()))?;
            if file != name || tag.is_empty() {
                return Err(Error::Verification("invalid Gitee release filename".into()));
            }
            tag.to_owned()
        };
        let release = self.release_for_tag(&tag).await?;
        self.attachment_url(&release, &name).await
    }
}

fn validate_download_url(value: &str) -> Result<(), Error> {
    let url = reqwest::Url::parse(value).map_err(|e| Error::Verification(e.to_string()))?;
    if url.scheme() != "https"
        || url.host_str() != Some("gitee.com")
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
    {
        return Err(Error::Verification(
            "attachment must use HTTPS on gitee.com".into(),
        ));
    }
    Ok(())
}

pub(crate) fn safe_file_name(value: &str) -> Result<String, Error> {
    let tail = value.rsplit('/').next().unwrap_or_default();
    if tail.is_empty()
        || matches!(tail, "." | "..")
        || !tail
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
    {
        return Err(Error::Verification(
            "invalid release attachment filename".into(),
        ));
    }
    Ok(tail.into())
}

#[async_trait::async_trait]
impl Source for GiteeReleases {
    async fn latest_manifest(&self) -> Result<SignedBytes<Manifest>, Error> {
        let version = self.newest_under(&self.tag_prefix, false).await?;
        self.versioned_manifest(&self.tag_prefix, version).await
    }
    async fn manifest_for(
        &self,
        version: &semver::Version,
    ) -> Result<SignedBytes<Manifest>, Error> {
        self.versioned_manifest(&self.tag_prefix, version.clone())
            .await
    }
    async fn manifest_at_ref(&self, git_ref: &str) -> Result<SignedBytes<Manifest>, Error> {
        self.signed_manifest(&format!("{}{git_ref}", self.ref_tag_prefix))
            .await
    }
    async fn staging_manifest(&self) -> Result<SignedBytes<Manifest>, Error> {
        let version = self.newest_under(&self.staging_tag_prefix, true).await?;
        self.staging_manifest_for(&version).await
    }
    async fn staging_manifest_for(
        &self,
        version: &semver::Version,
    ) -> Result<SignedBytes<Manifest>, Error> {
        self.versioned_manifest(&self.staging_tag_prefix, version.clone())
            .await
    }
    async fn fetch_artifact(
        &self,
        manifest: &Manifest,
        dest: &Path,
        progress: ProgressSink,
    ) -> Result<FetchedArtifact, Error> {
        tokio::fs::create_dir_all(dest)
            .await
            .map_err(|source| Error::Io {
                path: dest.into(),
                source,
            })?;
        let name = safe_file_name(&manifest.url)?;
        let artifact = dest.join(&name);
        let signature = dest.join(format!("{name}.minisig"));
        let url = self.download_url(manifest, &manifest.url).await?;
        let sig = self.download_url(manifest, &manifest.sig_url).await?;
        let bytes = http::download_to(&self.client, &url, &artifact, None, &progress).await?;
        let sig_bytes = http::get_bytes(&self.client, &sig, None).await?;
        tokio::fs::write(&signature, sig_bytes)
            .await
            .map_err(|source| Error::Io {
                path: signature.clone(),
                source,
            })?;
        Ok(FetchedArtifact {
            artifact,
            signature,
            bytes,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{Json, Router, extract::State, routing::get};
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };

    #[test]
    fn rejects_foreign_hosts_and_paths() {
        for repo in [
            "../repo",
            "owner/repo/extra",
            "owner/repo?x",
            "",
            "owner/..",
        ] {
            assert!(!valid_repo(repo));
        }
        assert!(valid_repo("offerexe/microduck_rust"));
        for url in [
            "http://gitee.com/a",
            "https://gitee.com.evil.test/a",
            "https://evil.test/gitee.com/a",
            "https://user@gitee.com/a",
        ] {
            assert!(validate_download_url(url).is_err());
        }
        for name in ["..", "%2e%2e", "a\\b", "x?token=y"] {
            assert!(safe_file_name(name).is_err());
        }
        assert_eq!(
            safe_file_name(
                "https://gitee.com/o/r/releases/download/daemon-v1.0.0/daemon-1.0.0.tar.zst"
            )
            .unwrap(),
            "daemon-1.0.0.tar.zst"
        );
    }

    #[tokio::test]
    async fn uses_gitee_attachment_api_and_semver_selection() {
        let requests = Arc::new(AtomicUsize::new(0));
        let app = Router::new()
            .route("/repos/o/r/releases", get(|| async { Json(serde_json::json!([
                {"id":1,"tag_name":"daemon-v1.9.0"},
                {"id":2,"tag_name":"daemon-v1.10.0"},
                {"id":3,"tag_name":"daemon-v2.0.0","prerelease":true},
                {"id":4,"tag_name":"daemon-v9.0.0-dev.1"},
                {"id":5,"tag_name":"android-v8.0.0"}
            ])) }))
            .route("/repos/o/r/releases/tags/daemon-v1.10.0", get(|| async { Json(serde_json::json!({"id":2,"tag_name":"daemon-v1.10.0","assets":["not-github-assets"]})) }))
            .route("/repos/o/r/releases/2/attach_files", get(|State(requests): State<Arc<AtomicUsize>>| async move {
                requests.fetch_add(1, Ordering::SeqCst);
                Json(serde_json::json!([
                {"name":"manifest.json","browser_download_url":"https://gitee.com/attachments/download/123"},
                {"name":"manifest.json.minisig","browser_download_url":"https://gitee.com/attachments/download/124"},
                {"name":"unsafe","browser_download_url":"https://evil.test/payload"}
            ])) }))
            .with_state(Arc::clone(&requests));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let mut source = GiteeReleases::new(
            "o/r".into(),
            "daemon-v".into(),
            "manifest.json".into(),
            "daemon-dev-".into(),
            "daemon-staging-v".into(),
        );
        source.api = format!("http://{address}");
        assert_eq!(
            source
                .newest_under("daemon-v", false)
                .await
                .unwrap()
                .to_string(),
            "1.10.0"
        );
        let release = source.release_for_tag("daemon-v1.10.0").await.unwrap();
        assert_eq!(
            source
                .attachment_url(&release, "manifest.json")
                .await
                .unwrap(),
            "https://gitee.com/attachments/download/123"
        );
        assert_eq!(
            source
                .attachment_url(&release, "manifest.json.minisig")
                .await
                .unwrap(),
            "https://gitee.com/attachments/download/124"
        );
        assert!(source.attachment_url(&release, "missing").await.is_err());
        assert!(matches!(
            source.attachment_url(&release, "unsafe").await,
            Err(Error::Verification(_))
        ));
        assert_eq!(
            requests.load(Ordering::SeqCst),
            1,
            "reuse the attachment list for the signature and subsequent lookups"
        );
        task.abort();
    }
}
