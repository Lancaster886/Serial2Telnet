use reqwest::{Client, Method, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs, io,
    io::Write,
    path::{Path, PathBuf},
    time::Duration,
};
use uuid::Uuid;

#[derive(Clone, Default, Deserialize, Eq, PartialEq, Serialize)]
pub struct Endpoint {
    pub url: String,
    #[serde(default)]
    pub username: String,
    #[serde(default)]
    pub password: String,
}

impl Endpoint {
    pub fn validate(&self) -> Result<(), &'static str> {
        let url = url::Url::parse(&self.url).map_err(|_| "WebDAV URL 无效")?;
        if !matches!(url.scheme(), "http" | "https")
            || url.host().is_none()
            || !url.username().is_empty()
            || url.password().is_some()
            || url.query().is_some()
            || url.fragment().is_some()
            || self.url.chars().any(char::is_control)
        {
            return Err("WebDAV 需要不含凭据、查询和片段的 HTTP(S) URL");
        }
        Ok(())
    }
}

pub(super) struct Store {
    pub endpoints: Vec<Endpoint>,
    dir: Option<PathBuf>,
    client: Client,
}
pub(super) struct Object<'a> {
    store: &'a Store,
    pub endpoint: &'a Endpoint,
    pub url: String,
    record: PathBuf,
    _lock: fs::File,
}

impl Store {
    pub fn new(endpoints: Vec<Endpoint>, dir: Option<PathBuf>) -> io::Result<Self> {
        let client = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(90))
            .build()
            .map_err(io::Error::other)?;
        Ok(Self {
            endpoints,
            dir,
            client,
        })
    }
    fn directory(&self) -> io::Result<PathBuf> {
        let dir = self
            .dir
            .as_ref()
            .ok_or_else(|| io::Error::other("no transfer state directory configured"))?
            .join("dav-pending");
        fs::create_dir_all(&dir)?;
        Ok(dir)
    }
    pub fn reserve<'a>(&'a self, endpoint: &'a Endpoint) -> io::Result<Object<'a>> {
        let dir = self.directory()?;
        let name = format!("stb-{}", Uuid::new_v4().simple());
        let path = dir.join(&name);
        // Initialize and lock before publishing the journal entry. Crashes leave only
        // a deferred record, which is retried by explicit cleanup after board recovery.
        let mut tmp = tempfile::NamedTempFile::new_in(&dir)?;
        fs2::FileExt::lock_exclusive(tmp.as_file())?;
        tmp.write_all(endpoint.url.as_bytes())?;
        tmp.as_file().sync_all()?;
        let file = tmp.persist_noclobber(&path)?;
        Ok(Object {
            store: self,
            endpoint,
            url: format!("{}/{name}", endpoint.url.trim_end_matches('/')),
            record: path,
            _lock: file,
        })
    }
    pub async fn cleanup(&self, include_deferred: bool) -> io::Result<Value> {
        let mut objects = Vec::new();
        let Some(root) = &self.dir else {
            return Ok(json!({"objects":[],"pending_count":0}));
        };
        let entries = match fs::read_dir(root.join("dav-pending")) {
            Ok(entries) => entries,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Ok(json!({"objects":[],"pending_count":0}));
            }
            Err(e) => return Err(e),
        };
        let mut pending = 0;
        for entry in entries {
            let path = entry?.path();
            let Some(name) = path.file_stem().and_then(|v| v.to_str()) else {
                continue;
            };
            if !name
                .strip_prefix("stb-")
                .is_some_and(|v| v.len() == 32 && v.bytes().all(|b| b.is_ascii_hexdigit()))
            {
                continue;
            }
            if !include_deferred && path.extension() != Some(std::ffi::OsStr::new("retry")) {
                pending += 1;
                continue;
            }
            let Ok(mut file) = fs::OpenOptions::new().read(true).write(true).open(&path) else {
                continue;
            };
            if fs2::FileExt::try_lock_exclusive(&file).is_err() {
                pending += 1;
                continue;
            }
            let mut endpoint = String::new();
            std::io::Read::read_to_string(&mut file, &mut endpoint)?;
            let mut deleted = false;
            if let Some(ep) = self.endpoints.iter().find(|e| e.url == endpoint) {
                deleted = self
                    .delete(
                        ep,
                        &format!("{}/{name}", ep.url.trim_end_matches('/')),
                        &path,
                    )
                    .await
                    .is_ok();
            }
            if !deleted {
                pending += 1;
            }
            objects.push(json!({"name":name,"deleted":deleted}));
        }
        Ok(json!({"objects":objects,"pending_count":pending}))
    }
    async fn delete(&self, ep: &Endpoint, url: &str, path: &Path) -> io::Result<()> {
        let r = self
            .client
            .delete(url)
            .basic_auth(&ep.username, Some(&ep.password))
            .send()
            .await
            .map_err(io::Error::other)?;
        if !r.status().is_success() && r.status() != StatusCode::NOT_FOUND {
            return Err(io::Error::other(format!("WebDAV DELETE {}", r.status())));
        }
        fs::remove_file(path)
    }
}

impl Object<'_> {
    pub async fn put(&self, data: impl Into<reqwest::Body>, size: u64) -> io::Result<()> {
        let r = self
            .store
            .client
            .request(Method::PUT, &self.url)
            .basic_auth(&self.endpoint.username, Some(&self.endpoint.password))
            .header(reqwest::header::CONTENT_LENGTH, size)
            .body(data)
            .send()
            .await
            .map_err(io::Error::other)?;
        if !r.status().is_success() {
            return Err(io::Error::other(format!("WebDAV PUT {}", r.status())));
        }
        Ok(())
    }
    pub async fn get(&self, file: &mut fs::File, limit: usize) -> io::Result<()> {
        let mut r = self
            .store
            .client
            .get(&self.url)
            .basic_auth(&self.endpoint.username, Some(&self.endpoint.password))
            .send()
            .await
            .map_err(io::Error::other)?;
        if !r.status().is_success() {
            return Err(io::Error::other(format!("WebDAV GET {}", r.status())));
        }
        let mut total = 0;
        while let Some(chunk) = r.chunk().await.map_err(io::Error::other)? {
            total += chunk.len();
            if total > limit {
                return Err(io::Error::other("WebDAV size exceeds limit"));
            }
            file.write_all(&chunk)?;
        }
        Ok(())
    }
    pub async fn finish(self) -> bool {
        if self
            .store
            .delete(self.endpoint, &self.url, &self.record)
            .await
            .is_ok()
        {
            true
        } else {
            let _ = fs::rename(&self.record, self.record.with_extension("retry"));
            false
        }
    }
}
