//! Hybrid content-addressed binary BlobStore for `GraphStore`.
//!
//! Stores compact manifests and Merkle proof metadata in SQLite (`blob_manifests`,
//! `blob_chunk_proofs`) outside `nodes` / `nodes_fts`, while persisting chunk bytes in
//! a single flat sparse CAS file per `merkle_root` under `<blob_dir>/<aa>/<bb>/<hex>.blob`
//! (or `.encblob` when encrypted).

use crate::crypto::{
    decrypt_blob_chunk, encode_b64, encrypt_blob_chunk, generate_stream_key, StreamKey,
};
use crate::error::{Result, StoreError};
use crate::merkle::{self, Hash};
use crate::store::GraphStore;
use rusqlite::{params, OptionalExtension};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

pub const DEFAULT_BLOB_CHUNK_SIZE: u64 = 262_144;
pub const RANDOM_ACCESS_BLOB_CHUNK_SIZE: u64 = 65_536;
pub const MAX_BLOB_CHUNK_SIZE: u64 = 64 * 1024 * 1024;
const AEAD_TAG_LEN: u64 = 16;

static NEXT_TMP_ID: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BlobPutOpts {
    pub chunk_size: u64,
    pub encrypted: bool,
    pub key: Option<StreamKey>,
    pub mime_type: String,
    pub filename: String,
}

impl Default for BlobPutOpts {
    fn default() -> Self {
        Self {
            chunk_size: DEFAULT_BLOB_CHUNK_SIZE,
            encrypted: false,
            key: None,
            mime_type: "application/octet-stream".to_string(),
            filename: String::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BlobRef {
    pub merkle_root: Hash,
    pub byte_size: u64,
    pub chunk_size: u64,
    pub chunk_count: u64,
    pub encrypted: bool,
    pub key: Option<StreamKey>,
    pub sha256: Option<Hash>,
    pub mime_type: String,
    pub filename: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BlobStatus {
    pub merkle_root: Hash,
    pub byte_size: u64,
    pub chunk_size: u64,
    pub chunk_count: u64,
    pub present_chunks: u64,
    pub complete: bool,
    pub encrypted: bool,
    pub has_key: bool,
    pub mime_type: String,
    pub filename: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct VerifiedBlobChunk {
    pub merkle_root: Hash,
    pub chunk_index: u64,
    pub chunk_count: u64,
    pub byte_size: u64,
    pub chunk_size: u64,
    pub encrypted: bool,
    pub wire_bytes: Vec<u8>,
    pub inclusion_proof: Vec<Hash>,
}

struct BlobManifestRow {
    byte_size: u64,
    chunk_size: u64,
    chunk_count: u64,
    encrypted: bool,
    blob_key: Option<StreamKey>,
    plaintext_sha256: Option<Hash>,
    mime_type: String,
    filename: String,
    present_bitmap: Vec<u8>,
    leaf_hashes: Option<Vec<u8>>,
}

pub fn expected_chunk_count(byte_size: u64, chunk_size: u64) -> u64 {
    if byte_size == 0 || chunk_size == 0 {
        0
    } else {
        byte_size.div_ceil(chunk_size)
    }
}

pub fn blob_chunk_range_for_slice(byte_size: u64, chunk_size: u64, offset: u64, len: u64) -> (u64, u64) {
    if byte_size == 0 || chunk_size == 0 || len == 0 || offset >= byte_size {
        return (0, 0);
    }
    let end = offset.saturating_add(len).min(byte_size);
    let start_chunk = offset / chunk_size;
    let end_chunk = end.div_ceil(chunk_size);
    (start_chunk, end_chunk)
}

fn validate_chunk_size(chunk_size: u64) -> Result<()> {
    if chunk_size == 0 || chunk_size > MAX_BLOB_CHUNK_SIZE {
        return Err(StoreError::InvalidData(format!(
            "invalid blob chunk_size {chunk_size} (must be 1..={MAX_BLOB_CHUNK_SIZE})"
        )));
    }
    Ok(())
}

fn expected_plain_chunk_len(byte_size: u64, chunk_size: u64, chunk_index: u64) -> Result<u64> {
    let count = expected_chunk_count(byte_size, chunk_size);
    if chunk_index >= count {
        return Err(StoreError::InvalidData(format!(
            "chunk_index {chunk_index} out of bounds for chunk_count {count}"
        )));
    }
    if chunk_index + 1 < count {
        Ok(chunk_size)
    } else {
        let rem = byte_size % chunk_size;
        Ok(if rem == 0 { chunk_size } else { rem })
    }
}

fn wire_stride(chunk_size: u64, encrypted: bool) -> u64 {
    if encrypted {
        chunk_size.saturating_add(AEAD_TAG_LEN)
    } else {
        chunk_size
    }
}

fn bitmap_len(chunk_count: u64) -> usize {
    chunk_count.div_ceil(8) as usize
}

fn bitmap_get(bitmap: &[u8], idx: u64) -> bool {
    let byte_idx = (idx / 8) as usize;
    let bit = (idx % 8) as u8;
    bitmap.get(byte_idx).is_some_and(|b| (b & (1u8 << bit)) != 0)
}

fn bitmap_set(bitmap: &mut [u8], idx: u64) {
    let byte_idx = (idx / 8) as usize;
    let bit = (idx % 8) as u8;
    if let Some(slot) = bitmap.get_mut(byte_idx) {
        *slot |= 1u8 << bit;
    }
}

fn bitmap_count(bitmap: &[u8], chunk_count: u64) -> u64 {
    (0..chunk_count).filter(|&i| bitmap_get(bitmap, i)).count() as u64
}

fn full_bitmap(chunk_count: u64) -> Vec<u8> {
    let mut out = vec![0u8; bitmap_len(chunk_count)];
    for i in 0..chunk_count {
        bitmap_set(&mut out, i);
    }
    out
}

fn encode_hashes(hashes: &[Hash]) -> Vec<u8> {
    let mut out = Vec::with_capacity(hashes.len() * 32);
    for h in hashes {
        out.extend_from_slice(h);
    }
    out
}

fn decode_hashes(bytes: &[u8]) -> Result<Vec<Hash>> {
    if bytes.len() % 32 != 0 {
        return Err(StoreError::InvalidData("corrupt hash list blob".into()));
    }
    let mut out = Vec::with_capacity(bytes.len() / 32);
    for chunk in bytes.chunks_exact(32) {
        let mut h = [0u8; 32];
        h.copy_from_slice(chunk);
        out.push(h);
    }
    Ok(out)
}

fn decode_opt_32(opt: Option<Vec<u8>>, label: &str) -> Result<Option<[u8; 32]>> {
    match opt {
        None => Ok(None),
        Some(v) => {
            let arr: [u8; 32] = v
                .try_into()
                .map_err(|_| StoreError::InvalidData(format!("corrupt 32-byte {label}")))?;
            Ok(Some(arr))
        }
    }
}

fn blob_cas_path(blob_dir: &Path, merkle_root: &Hash, encrypted: bool) -> PathBuf {
    let hex_root = hex::encode(merkle_root);
    let ext = if encrypted { "encblob" } else { "blob" };
    blob_dir
        .join(&hex_root[0..2])
        .join(&hex_root[2..4])
        .join(format!("{hex_root}.{ext}"))
}

fn ensure_parent_dir(path: &Path) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    Ok(())
}

fn total_wire_size(byte_size: u64, chunk_size: u64, chunk_count: u64, encrypted: bool) -> Result<u64> {
    if byte_size == 0 || chunk_count == 0 {
        return Ok(0);
    }
    let last_idx = chunk_count - 1;
    let last_plain = expected_plain_chunk_len(byte_size, chunk_size, last_idx)?;
    let last_wire = last_plain + if encrypted { AEAD_TAG_LEN } else { 0 };
    Ok(last_idx
        .saturating_mul(wire_stride(chunk_size, encrypted))
        .saturating_add(last_wire))
}

fn ensure_sparse_file(path: &Path, expected_len: u64) -> Result<()> {
    ensure_parent_dir(path)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(path)?;
    if file.metadata()?.len() < expected_len {
        file.set_len(expected_len)?;
    }
    Ok(())
}

fn set_read_only(path: &Path) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let perms = fs::Permissions::from_mode(0o444);
        fs::set_permissions(path, perms)?;
    }
    #[cfg(not(unix))]
    {
        let mut perms = fs::metadata(path)?.permissions();
        perms.set_readonly(true);
        fs::set_permissions(path, perms)?;
    }
    Ok(())
}

fn sanitize_ext(ext_or_filename: Option<&str>, mime_type: &str) -> String {
    if let Some(raw) = ext_or_filename.map(str::trim).filter(|s| !s.is_empty()) {
        let candidate = Path::new(raw)
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or_else(|| raw.trim_start_matches('.'));
        let cleaned: String = candidate
            .chars()
            .filter(|c| c.is_ascii_alphanumeric())
            .take(12)
            .collect();
        if !cleaned.is_empty() {
            return cleaned.to_ascii_lowercase();
        }
    }
    match mime_type.split(';').next().unwrap_or("").trim().to_ascii_lowercase().as_str() {
        "application/epub+zip" => "epub",
        "audio/flac" => "flac",
        "audio/ogg" | "audio/opus" => "opus",
        "audio/mpeg" => "mp3",
        "video/mp4" => "mp4",
        "video/webm" => "webm",
        "image/png" => "png",
        "image/jpeg" => "jpg",
        "image/webp" => "webp",
        "text/markdown" => "md",
        "text/plain" => "txt",
        "application/pdf" => "pdf",
        "application/octet-stream" | "" => "bin",
        _ => "bin",
    }
    .to_string()
}

fn read_exact_at(file: &mut File, offset: u64, len: usize) -> Result<Vec<u8>> {
    let mut buf = vec![0u8; len];
    file.seek(SeekFrom::Start(offset))?;
    file.read_exact(&mut buf)?;
    Ok(buf)
}

fn write_all_at(file: &mut File, offset: u64, bytes: &[u8]) -> Result<()> {
    file.seek(SeekFrom::Start(offset))?;
    file.write_all(bytes)?;
    Ok(())
}

impl GraphStore {
    fn load_blob_manifest(&self, merkle_root: &Hash) -> Result<Option<BlobManifestRow>> {
        self.connection()
            .query_row(
                "SELECT byte_size, chunk_size, chunk_count, encrypted, blob_key, plaintext_sha256,
                        mime_type, filename, present_bitmap, leaf_hashes
                 FROM blob_manifests WHERE merkle_root = ?1",
                params![merkle_root.as_slice()],
                |row| {
                    Ok((
                        row.get::<_, i64>(0)?,
                        row.get::<_, i64>(1)?,
                        row.get::<_, i64>(2)?,
                        row.get::<_, i64>(3)?,
                        row.get::<_, Option<Vec<u8>>>(4)?,
                        row.get::<_, Option<Vec<u8>>>(5)?,
                        row.get::<_, String>(6)?,
                        row.get::<_, String>(7)?,
                        row.get::<_, Vec<u8>>(8)?,
                        row.get::<_, Option<Vec<u8>>>(9)?,
                    ))
                },
            )
            .optional()?
            .map(
                |(
                    byte_size,
                    chunk_size,
                    chunk_count,
                    encrypted,
                    blob_key,
                    plaintext_sha256,
                    mime_type,
                    filename,
                    present_bitmap,
                    leaf_hashes,
                )| {
                    Ok(BlobManifestRow {
                        byte_size: byte_size as u64,
                        chunk_size: chunk_size as u64,
                        chunk_count: chunk_count as u64,
                        encrypted: encrypted != 0,
                        blob_key: decode_opt_32(blob_key, "blob_key")?,
                        plaintext_sha256: decode_opt_32(plaintext_sha256, "plaintext_sha256")?,
                        mime_type,
                        filename,
                        present_bitmap,
                        leaf_hashes,
                    })
                },
            )
            .transpose()
    }

    fn status_from_row(merkle_root: &Hash, row: &BlobManifestRow) -> BlobStatus {
        let present = bitmap_count(&row.present_bitmap, row.chunk_count);
        BlobStatus {
            merkle_root: *merkle_root,
            byte_size: row.byte_size,
            chunk_size: row.chunk_size,
            chunk_count: row.chunk_count,
            present_chunks: present,
            complete: present == row.chunk_count,
            encrypted: row.encrypted,
            has_key: row.blob_key.is_some(),
            mime_type: row.mime_type.clone(),
            filename: row.filename.clone(),
        }
    }

    /// Streams raw bytes from `reader`, splits into fixed chunks, optionally AEAD-encrypts each
    /// chunk, builds an RFC 6962 Merkle root, writes a single flat CAS `.blob` / `.encblob` file,
    /// and persists manifest metadata in SQLite.
    pub fn put_blob_reader<R: Read>(&self, mut reader: R, opts: BlobPutOpts) -> Result<BlobRef> {
        validate_chunk_size(opts.chunk_size)?;
        let blob_key = if opts.encrypted {
            Some(opts.key.unwrap_or_else(generate_stream_key))
        } else {
            None
        };

        let tmp_dir = self.blob_dir().join("tmp");
        fs::create_dir_all(&tmp_dir)?;
        let tmp_path = tmp_dir.join(format!(
            "stage_{}_{}.part",
            std::process::id(),
            NEXT_TMP_ID.fetch_add(1, Ordering::Relaxed)
        ));

        let result = (|| -> Result<BlobRef> {
            let mut tmp_file = OpenOptions::new()
                .read(true)
                .write(true)
                .create_new(true)
                .open(&tmp_path)?;

            let mut sha_hasher = Sha256::new();
            let mut leaves: Vec<Hash> = Vec::new();
            let mut byte_size: u64 = 0;
            let mut chunk_index: u64 = 0;
            let cap = opts.chunk_size as usize;
            let mut buf = vec![0u8; cap];

            loop {
                let mut filled = 0usize;
                while filled < cap {
                    let n = reader.read(&mut buf[filled..])?;
                    if n == 0 {
                        break;
                    }
                    filled += n;
                }
                if filled == 0 {
                    break;
                }
                let plain_slice = &buf[..filled];
                sha_hasher.update(plain_slice);
                byte_size = byte_size.saturating_add(filled as u64);

                let wire = match blob_key {
                    Some(ref key) => encrypt_blob_chunk(key, chunk_index, plain_slice)?,
                    None => plain_slice.to_vec(),
                };
                tmp_file.write_all(&wire)?;
                leaves.push(merkle::hash_leaf(&wire));
                chunk_index += 1;
            }
            tmp_file.sync_all()?;
            drop(tmp_file);

            let chunk_count = leaves.len() as u64;
            let merkle_root = merkle::root_from_leaves(&leaves);
            let sha256: Hash = sha_hasher.finalize().into();
            let cas_path = blob_cas_path(self.blob_dir(), &merkle_root, opts.encrypted);

            let existing = self.load_blob_manifest(&merkle_root)?;
            let already_complete = existing
                .as_ref()
                .is_some_and(|r| bitmap_count(&r.present_bitmap, r.chunk_count) == r.chunk_count);

            if already_complete && cas_path.exists() {
                let _ = fs::remove_file(&tmp_path);
                if let Some(ref key) = blob_key {
                    self.connection().execute(
                        "UPDATE blob_manifests SET blob_key = COALESCE(blob_key, ?1), updated_at = unixepoch()
                         WHERE merkle_root = ?2",
                        params![key.as_slice(), merkle_root.as_slice()],
                    )?;
                }
            } else {
                ensure_parent_dir(&cas_path)?;
                fs::rename(&tmp_path, &cas_path)?;
                let present = full_bitmap(chunk_count);
                let leaf_blob = encode_hashes(&leaves);
                self.connection().execute(
                    "INSERT INTO blob_manifests (
                        merkle_root, byte_size, chunk_size, chunk_count, encrypted, blob_key,
                        plaintext_sha256, mime_type, filename, present_bitmap, leaf_hashes,
                        created_at, updated_at
                    ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, unixepoch(), unixepoch())
                    ON CONFLICT(merkle_root) DO UPDATE SET
                        blob_key = COALESCE(blob_manifests.blob_key, excluded.blob_key),
                        plaintext_sha256 = COALESCE(blob_manifests.plaintext_sha256, excluded.plaintext_sha256),
                        mime_type = CASE WHEN blob_manifests.mime_type = 'application/octet-stream' THEN excluded.mime_type ELSE blob_manifests.mime_type END,
                        filename = CASE WHEN blob_manifests.filename = '' THEN excluded.filename ELSE blob_manifests.filename END,
                        present_bitmap = excluded.present_bitmap,
                        leaf_hashes = excluded.leaf_hashes,
                        updated_at = unixepoch()",
                    params![
                        merkle_root.as_slice(),
                        byte_size as i64,
                        opts.chunk_size as i64,
                        chunk_count as i64,
                        i64::from(opts.encrypted),
                        blob_key.as_ref().map(|k| k.as_slice()),
                        sha256.as_slice(),
                        opts.mime_type,
                        opts.filename,
                        present,
                        leaf_blob,
                    ],
                )?;
            }

            Ok(BlobRef {
                merkle_root,
                byte_size,
                chunk_size: opts.chunk_size,
                chunk_count,
                encrypted: opts.encrypted,
                key: blob_key,
                sha256: Some(sha256),
                mime_type: opts.mime_type,
                filename: opts.filename,
            })
        })();

        if result.is_err() {
            let _ = fs::remove_file(&tmp_path);
        }
        result
    }

    pub fn put_blob_bytes(&self, data: &[u8], opts: BlobPutOpts) -> Result<BlobRef> {
        self.put_blob_reader(std::io::Cursor::new(data), opts)
    }

    pub fn put_blob_path<P: AsRef<Path>>(&self, path: P, mut opts: BlobPutOpts) -> Result<BlobRef> {
        let p = path.as_ref();
        if opts.filename.is_empty() {
            if let Some(name) = p.file_name().and_then(|s| s.to_str()) {
                opts.filename = name.to_string();
            }
        }
        let file = File::open(p)?;
        self.put_blob_reader(std::io::BufReader::new(file), opts)
    }

    /// Registers a remote `BlobRef` manifest idempotently before chunk swarming starts.
    pub fn register_blob_manifest(&self, blob_ref: &BlobRef) -> Result<BlobStatus> {
        validate_chunk_size(blob_ref.chunk_size)?;
        let expected_count = expected_chunk_count(blob_ref.byte_size, blob_ref.chunk_size);
        if blob_ref.chunk_count != 0 && blob_ref.chunk_count != expected_count {
            return Err(StoreError::InvalidData(format!(
                "blob chunk_count {} mismatches byte_size {} / chunk_size {}",
                blob_ref.chunk_count, blob_ref.byte_size, blob_ref.chunk_size
            )));
        }

        if let Some(existing) = self.load_blob_manifest(&blob_ref.merkle_root)? {
            if existing.byte_size != blob_ref.byte_size
                || existing.chunk_size != blob_ref.chunk_size
                || existing.chunk_count != expected_count
                || existing.encrypted != blob_ref.encrypted
            {
                return Err(StoreError::InvalidData(format!(
                    "blob manifest mismatch for {}",
                    encode_b64(&blob_ref.merkle_root)
                )));
            }
            if let Some(ref key) = blob_ref.key {
                if existing.blob_key.is_none() {
                    self.connection().execute(
                        "UPDATE blob_manifests SET blob_key = ?1, updated_at = unixepoch() WHERE merkle_root = ?2",
                        params![key.as_slice(), blob_ref.merkle_root.as_slice()],
                    )?;
                }
            }
            let updated = self
                .load_blob_manifest(&blob_ref.merkle_root)?
                .expect("manifest exists");
            return Ok(Self::status_from_row(&blob_ref.merkle_root, &updated));
        }

        let bitmap = vec![0u8; bitmap_len(expected_count)];
        let cas_path = blob_cas_path(self.blob_dir(), &blob_ref.merkle_root, blob_ref.encrypted);
        let wire_len = total_wire_size(
            blob_ref.byte_size,
            blob_ref.chunk_size,
            expected_count,
            blob_ref.encrypted,
        )?;
        ensure_sparse_file(&cas_path, wire_len)?;

        self.connection().execute(
            "INSERT INTO blob_manifests (
                merkle_root, byte_size, chunk_size, chunk_count, encrypted, blob_key,
                plaintext_sha256, mime_type, filename, present_bitmap, leaf_hashes,
                created_at, updated_at
            ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, NULL, unixepoch(), unixepoch())",
            params![
                blob_ref.merkle_root.as_slice(),
                blob_ref.byte_size as i64,
                blob_ref.chunk_size as i64,
                expected_count as i64,
                i64::from(blob_ref.encrypted),
                blob_ref.key.as_ref().map(|k| k.as_slice()),
                blob_ref.sha256.as_ref().map(|h| h.as_slice()),
                blob_ref.mime_type,
                blob_ref.filename,
                bitmap,
            ],
        )?;

        let row = self
            .load_blob_manifest(&blob_ref.merkle_root)?
            .expect("inserted manifest");
        Ok(Self::status_from_row(&blob_ref.merkle_root, &row))
    }

    pub fn unlock_blob(&self, merkle_root: &Hash, key: &StreamKey) -> Result<()> {
        let updated = self.connection().execute(
            "UPDATE blob_manifests SET blob_key = ?1, updated_at = unixepoch() WHERE merkle_root = ?2",
            params![key.as_slice(), merkle_root.as_slice()],
        )?;
        if updated == 0 {
            return Err(StoreError::StreamNotFound(format!(
                "blob {}",
                encode_b64(merkle_root)
            )));
        }
        Ok(())
    }

    pub fn blob_status(&self, merkle_root: &Hash) -> Result<Option<BlobStatus>> {
        Ok(self
            .load_blob_manifest(merkle_root)?
            .map(|r| Self::status_from_row(merkle_root, &r)))
    }

    pub fn blob_ref(&self, merkle_root: &Hash) -> Result<Option<BlobRef>> {
        Ok(self.load_blob_manifest(merkle_root)?.map(|r| BlobRef {
            merkle_root: *merkle_root,
            byte_size: r.byte_size,
            chunk_size: r.chunk_size,
            chunk_count: r.chunk_count,
            encrypted: r.encrypted,
            key: r.blob_key,
            sha256: r.plaintext_sha256,
            mime_type: r.mime_type,
            filename: r.filename,
        }))
    }

    pub fn missing_blob_chunks(&self, merkle_root: &Hash) -> Result<Vec<u64>> {
        let row = self
            .load_blob_manifest(merkle_root)?
            .ok_or_else(|| StoreError::StreamNotFound(format!("blob {}", encode_b64(merkle_root))))?;
        Ok((0..row.chunk_count)
            .filter(|&i| !bitmap_get(&row.present_bitmap, i))
            .collect())
    }

    pub fn missing_blob_chunks_in_range(
        &self,
        merkle_root: &Hash,
        start_chunk: u64,
        end_chunk: u64,
    ) -> Result<Vec<u64>> {
        let row = self
            .load_blob_manifest(merkle_root)?
            .ok_or_else(|| StoreError::StreamNotFound(format!("blob {}", encode_b64(merkle_root))))?;
        let end = end_chunk.min(row.chunk_count);
        if start_chunk >= end {
            return Ok(Vec::new());
        }
        Ok((start_chunk..end)
            .filter(|&i| !bitmap_get(&row.present_bitmap, i))
            .collect())
    }

    pub fn reconstruct_blob_chunk(
        &self,
        merkle_root: &Hash,
        chunk_index: u64,
    ) -> Result<VerifiedBlobChunk> {
        let row = self
            .load_blob_manifest(merkle_root)?
            .ok_or_else(|| StoreError::StreamNotFound(format!("blob {}", encode_b64(merkle_root))))?;
        if chunk_index >= row.chunk_count || !bitmap_get(&row.present_bitmap, chunk_index) {
            return Err(StoreError::ChunkNotFound {
                stream_id: encode_b64(merkle_root),
                chunk_index,
            });
        }

        let plain_len = expected_plain_chunk_len(row.byte_size, row.chunk_size, chunk_index)?;
        let expected_wire_len = (plain_len + if row.encrypted { AEAD_TAG_LEN } else { 0 }) as usize;
        let offset = chunk_index.saturating_mul(wire_stride(row.chunk_size, row.encrypted));
        let cas_path = blob_cas_path(self.blob_dir(), merkle_root, row.encrypted);
        let mut file = File::open(&cas_path)?;
        let wire_bytes = read_exact_at(&mut file, offset, expected_wire_len)?;

        let inclusion_proof = if let Some(ref leaf_blob) = row.leaf_hashes {
            let leaves = decode_hashes(leaf_blob)?;
            merkle::inclusion_proof(&leaves, chunk_index as usize, row.chunk_count as usize)
                .ok_or_else(|| StoreError::InvalidData("failed building blob inclusion proof".into()))?
        } else {
            let proof_blob: Vec<u8> = self
                .connection()
                .query_row(
                    "SELECT inclusion_proof FROM blob_chunk_proofs
                     WHERE merkle_root = ?1 AND chunk_index = ?2",
                    params![merkle_root.as_slice(), chunk_index as i64],
                    |r| r.get(0),
                )
                .optional()?
                .ok_or_else(|| StoreError::ChunkNotFound {
                    stream_id: encode_b64(merkle_root),
                    chunk_index,
                })?;
            decode_hashes(&proof_blob)?
        };

        Ok(VerifiedBlobChunk {
            merkle_root: *merkle_root,
            chunk_index,
            chunk_count: row.chunk_count,
            byte_size: row.byte_size,
            chunk_size: row.chunk_size,
            encrypted: row.encrypted,
            wire_bytes,
            inclusion_proof,
        })
    }

    /// Verifies RFC 6962 inclusion proof + exact expected byte length and writes the chunk into
    /// the flat sparse CAS file at `chunk_index * wire_stride`. Returns `true` if newly stored.
    pub fn ingest_blob_chunk(&self, chunk: &VerifiedBlobChunk) -> Result<bool> {
        validate_chunk_size(chunk.chunk_size)?;
        let expected_count = expected_chunk_count(chunk.byte_size, chunk.chunk_size);
        if expected_count == 0 || chunk.chunk_count != expected_count {
            return Err(StoreError::InvalidData(format!(
                "invalid blob chunk_count {} for byte_size {} / chunk_size {}",
                chunk.chunk_count, chunk.byte_size, chunk.chunk_size
            )));
        }
        let plain_len =
            expected_plain_chunk_len(chunk.byte_size, chunk.chunk_size, chunk.chunk_index)?;
        let expected_wire_len = plain_len + if chunk.encrypted { AEAD_TAG_LEN } else { 0 };
        if chunk.wire_bytes.len() as u64 != expected_wire_len {
            return Err(StoreError::InvalidData(format!(
                "blob chunk {} length {} mismatches expected {}",
                chunk.chunk_index,
                chunk.wire_bytes.len(),
                expected_wire_len
            )));
        }

        let leaf_hash = merkle::hash_leaf(&chunk.wire_bytes);
        if !merkle::verify_inclusion_proof(
            &leaf_hash,
            chunk.chunk_index,
            chunk.chunk_count,
            &chunk.merkle_root,
            &chunk.inclusion_proof,
        ) {
            return Err(StoreError::InvalidInclusionProof {
                stream_id: encode_b64(&chunk.merkle_root),
                chunk_index: chunk.chunk_index,
            });
        }

        if let Some(existing) = self.load_blob_manifest(&chunk.merkle_root)? {
            if existing.byte_size != chunk.byte_size
                || existing.chunk_size != chunk.chunk_size
                || existing.chunk_count != chunk.chunk_count
                || existing.encrypted != chunk.encrypted
            {
                return Err(StoreError::InvalidData(format!(
                    "blob chunk metadata mismatches manifest {}",
                    encode_b64(&chunk.merkle_root)
                )));
            }
            if bitmap_get(&existing.present_bitmap, chunk.chunk_index) {
                return Ok(false);
            }
        } else {
            let empty_ref = BlobRef {
                merkle_root: chunk.merkle_root,
                byte_size: chunk.byte_size,
                chunk_size: chunk.chunk_size,
                chunk_count: chunk.chunk_count,
                encrypted: chunk.encrypted,
                key: None,
                sha256: None,
                mime_type: "application/octet-stream".to_string(),
                filename: String::new(),
            };
            self.register_blob_manifest(&empty_ref)?;
        }

        let cas_path = blob_cas_path(self.blob_dir(), &chunk.merkle_root, chunk.encrypted);
        let total_len = total_wire_size(
            chunk.byte_size,
            chunk.chunk_size,
            chunk.chunk_count,
            chunk.encrypted,
        )?;
        ensure_sparse_file(&cas_path, total_len)?;
        let offset = chunk
            .chunk_index
            .saturating_mul(wire_stride(chunk.chunk_size, chunk.encrypted));
        let mut file = OpenOptions::new().read(true).write(true).open(&cas_path)?;
        write_all_at(&mut file, offset, &chunk.wire_bytes)?;

        let mut row = self
            .load_blob_manifest(&chunk.merkle_root)?
            .expect("manifest exists");
        bitmap_set(&mut row.present_bitmap, chunk.chunk_index);
        self.connection().execute(
            "UPDATE blob_manifests SET present_bitmap = ?1, updated_at = unixepoch() WHERE merkle_root = ?2",
            params![row.present_bitmap, chunk.merkle_root.as_slice()],
        )?;
        self.connection().execute(
            "INSERT OR REPLACE INTO blob_chunk_proofs (merkle_root, chunk_index, wire_len, inclusion_proof)
             VALUES (?1, ?2, ?3, ?4)",
            params![
                chunk.merkle_root.as_slice(),
                chunk.chunk_index as i64,
                expected_wire_len as i64,
                encode_hashes(&chunk.inclusion_proof),
            ],
        )?;
        Ok(true)
    }

    pub fn read_blob_slice(
        &self,
        merkle_root: &Hash,
        offset: u64,
        len: u64,
        key_override: Option<&StreamKey>,
    ) -> Result<Vec<u8>> {
        let row = self
            .load_blob_manifest(merkle_root)?
            .ok_or_else(|| StoreError::StreamNotFound(format!("blob {}", encode_b64(merkle_root))))?;
        if row.byte_size == 0 || len == 0 || offset >= row.byte_size {
            return Ok(Vec::new());
        }

        let eff_key = if row.encrypted {
            Some(
                key_override
                    .copied()
                    .or(row.blob_key)
                    .ok_or_else(|| {
                        StoreError::InvalidKey(format!(
                            "missing decryption key for blob {}",
                            encode_b64(merkle_root)
                        ))
                    })?,
            )
        } else {
            None
        };

        let end = offset.saturating_add(len).min(row.byte_size);
        let (start_chunk, end_chunk) =
            blob_chunk_range_for_slice(row.byte_size, row.chunk_size, offset, len);
        for idx in start_chunk..end_chunk {
            if !bitmap_get(&row.present_bitmap, idx) {
                return Err(StoreError::ChunkNotFound {
                    stream_id: encode_b64(merkle_root),
                    chunk_index: idx,
                });
            }
        }

        let cas_path = blob_cas_path(self.blob_dir(), merkle_root, row.encrypted);
        let mut file = File::open(&cas_path)?;
        let stride = wire_stride(row.chunk_size, row.encrypted);
        let mut out = Vec::with_capacity((end - offset) as usize);

        for idx in start_chunk..end_chunk {
            let plain_len = expected_plain_chunk_len(row.byte_size, row.chunk_size, idx)?;
            let expected_wire_len =
                (plain_len + if row.encrypted { AEAD_TAG_LEN } else { 0 }) as usize;
            let file_off = idx.saturating_mul(stride);
            let wire = read_exact_at(&mut file, file_off, expected_wire_len)?;
            let plain = match eff_key {
                Some(ref key) => decrypt_blob_chunk(key, idx, &wire)?,
                None => wire,
            };

            let chunk_start = idx.saturating_mul(row.chunk_size);
            let slice_start = offset.max(chunk_start).saturating_sub(chunk_start) as usize;
            let slice_end = end
                .min(chunk_start.saturating_add(plain_len))
                .saturating_sub(chunk_start) as usize;
            out.extend_from_slice(&plain[slice_start..slice_end]);
        }

        Ok(out)
    }

    pub fn read_blob_all(
        &self,
        merkle_root: &Hash,
        key_override: Option<&StreamKey>,
    ) -> Result<Vec<u8>> {
        let row = self
            .load_blob_manifest(merkle_root)?
            .ok_or_else(|| StoreError::StreamNotFound(format!("blob {}", encode_b64(merkle_root))))?;
        self.read_blob_slice(merkle_root, 0, row.byte_size, key_override)
    }

    /// Exports a complete blob to a read-only file path for external OS viewers.
    /// For unencrypted blobs this uses a zero-copy hard link to the flat `.blob` CAS file.
    pub fn export_blob_file(
        &self,
        merkle_root: &Hash,
        ext_or_filename: Option<&str>,
        key_override: Option<&StreamKey>,
    ) -> Result<PathBuf> {
        let row = self
            .load_blob_manifest(merkle_root)?
            .ok_or_else(|| StoreError::StreamNotFound(format!("blob {}", encode_b64(merkle_root))))?;
        let present = bitmap_count(&row.present_bitmap, row.chunk_count);
        if present < row.chunk_count {
            let first_missing = (0..row.chunk_count)
                .find(|&i| !bitmap_get(&row.present_bitmap, i))
                .unwrap_or(0);
            return Err(StoreError::ChunkNotFound {
                stream_id: encode_b64(merkle_root),
                chunk_index: first_missing,
            });
        }

        let name_hint = ext_or_filename.filter(|s| !s.trim().is_empty()).or_else(|| {
            if row.filename.is_empty() {
                None
            } else {
                Some(row.filename.as_str())
            }
        });
        let ext = sanitize_ext(name_hint, &row.mime_type);
        let hex_root = hex::encode(merkle_root);
        let exports_dir = self.blob_dir().join("exports");
        fs::create_dir_all(&exports_dir)?;
        let export_path = exports_dir.join(format!("{hex_root}.{ext}"));

        if let Ok(meta) = fs::metadata(&export_path) {
            if meta.is_file() && meta.len() == row.byte_size {
                return Ok(export_path);
            }
        }

        if !row.encrypted {
            let cas_path = blob_cas_path(self.blob_dir(), merkle_root, false);
            set_read_only(&cas_path)?;
            if fs::hard_link(&cas_path, &export_path).is_err() {
                fs::copy(&cas_path, &export_path)?;
                set_read_only(&export_path)?;
            }
            return Ok(export_path);
        }

        let eff_key = key_override
            .copied()
            .or(row.blob_key)
            .ok_or_else(|| {
                StoreError::InvalidKey(format!(
                    "missing decryption key for blob {}",
                    encode_b64(merkle_root)
                ))
            })?;

        let tmp_export = exports_dir.join(format!(
            ".dec_{}_{}_{}.tmp",
            &hex_root[..16],
            std::process::id(),
            NEXT_TMP_ID.fetch_add(1, Ordering::Relaxed)
        ));
        let res = (|| -> Result<PathBuf> {
            let cas_path = blob_cas_path(self.blob_dir(), merkle_root, true);
            let mut cas_file = File::open(&cas_path)?;
            let mut out_file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&tmp_export)?;
            let stride = wire_stride(row.chunk_size, true);
            for idx in 0..row.chunk_count {
                let plain_len = expected_plain_chunk_len(row.byte_size, row.chunk_size, idx)?;
                let wire = read_exact_at(
                    &mut cas_file,
                    idx.saturating_mul(stride),
                    (plain_len + AEAD_TAG_LEN) as usize,
                )?;
                let plain = decrypt_blob_chunk(&eff_key, idx, &wire)?;
                out_file.write_all(&plain)?;
            }
            out_file.sync_all()?;
            drop(out_file);
            set_read_only(&tmp_export)?;
            fs::rename(&tmp_export, &export_path)?;
            Ok(export_path)
        })();
        if res.is_err() {
            let _ = fs::remove_file(&tmp_export);
        }
        res
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    #[test]
    fn blob_roundtrip_zero_one_and_multi_chunk_with_zero_copy_export() {
        let store = GraphStore::open_in_memory().unwrap();

        // 0-byte blob
        let empty_ref = store.put_blob_bytes(b"", BlobPutOpts::default()).unwrap();
        assert_eq!(empty_ref.byte_size, 0);
        assert_eq!(empty_ref.chunk_count, 0);
        assert_eq!(empty_ref.merkle_root, merkle::empty_root());
        assert_eq!(store.read_blob_all(&empty_ref.merkle_root, None).unwrap(), b"");
        let empty_export = store
            .export_blob_file(&empty_ref.merkle_root, Some("empty.txt"), None)
            .unwrap();
        assert_eq!(fs::metadata(&empty_export).unwrap().len(), 0);

        // 1-chunk blob
        let one_ref = store
            .put_blob_bytes(
                b"hello single chunk",
                BlobPutOpts {
                    chunk_size: 1024,
                    encrypted: false,
                    key: None,
                    mime_type: "text/plain".into(),
                    filename: "hello.txt".into(),
                },
            )
            .unwrap();
        assert_eq!(one_ref.chunk_count, 1);
        assert_eq!(
            store.read_blob_slice(&one_ref.merkle_root, 6, 6, None).unwrap(),
            b"single"
        );

        // Multi-chunk blob (10 chunks of 100 bytes + 23 tail bytes = 1023 bytes)
        let data: Vec<u8> = (0..1023).map(|i| (i % 251) as u8).collect();
        let multi_ref = store
            .put_blob_bytes(
                &data,
                BlobPutOpts {
                    chunk_size: 100,
                    encrypted: false,
                    key: None,
                    mime_type: "application/epub+zip".into(),
                    filename: "book.epub".into(),
                },
            )
            .unwrap();
        assert_eq!(multi_ref.chunk_count, 11);
        assert_eq!(store.read_blob_all(&multi_ref.merkle_root, None).unwrap(), data);
        assert_eq!(
            store.read_blob_slice(&multi_ref.merkle_root, 250, 200, None).unwrap(),
            &data[250..450]
        );

        // Export unencrypted blob shares the exact inode (zero-copy hardlink) and is read-only
        let exported = store
            .export_blob_file(&multi_ref.merkle_root, None, None)
            .unwrap();
        assert_eq!(exported.extension().and_then(|s| s.to_str()), Some("epub"));
        assert_eq!(fs::read(&exported).unwrap(), data);
        assert!(fs::metadata(&exported).unwrap().permissions().readonly());
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let cas = blob_cas_path(store.blob_dir(), &multi_ref.merkle_root, false);
            assert_eq!(
                fs::metadata(&cas).unwrap().ino(),
                fs::metadata(&exported).unwrap().ino()
            );
        }
    }

    #[test]
    fn blob_partial_out_of_order_and_tamper_rejection() {
        let store_a = GraphStore::open_in_memory().unwrap();
        let store_b = GraphStore::open_in_memory().unwrap();

        let data: Vec<u8> = (0..1000).map(|i| ((i * 7) % 256) as u8).collect();
        let blob_ref = store_a
            .put_blob_bytes(
                &data,
                BlobPutOpts {
                    chunk_size: 100,
                    encrypted: false,
                    key: None,
                    mime_type: "application/octet-stream".into(),
                    filename: "part.bin".into(),
                },
            )
            .unwrap();
        assert_eq!(blob_ref.chunk_count, 10);

        store_b.register_blob_manifest(&blob_ref).unwrap();

        // Ingest only middle chunks 4 and 3 (out of order!)
        let c4 = store_a.reconstruct_blob_chunk(&blob_ref.merkle_root, 4).unwrap();
        let c3 = store_a.reconstruct_blob_chunk(&blob_ref.merkle_root, 3).unwrap();
        assert!(store_b.ingest_blob_chunk(&c4).unwrap());
        assert!(store_b.ingest_blob_chunk(&c3).unwrap());
        // Duplicate ingest returns false cleanly
        assert!(!store_b.ingest_blob_chunk(&c3).unwrap());

        let st = store_b.blob_status(&blob_ref.merkle_root).unwrap().unwrap();
        assert_eq!(st.present_chunks, 2);
        assert_eq!(st.chunk_count, 10);
        assert!(!st.complete);

        // Partial slice inside ingested chunks [3, 5) succeeds without downloading rest!
        let slice = store_b
            .read_blob_slice(&blob_ref.merkle_root, 350, 120, None)
            .unwrap();
        assert_eq!(slice, &data[350..470]);

        // Unfetched chunk slice fails cleanly
        assert!(matches!(
            store_b.read_blob_slice(&blob_ref.merkle_root, 0, 50, None),
            Err(StoreError::ChunkNotFound { chunk_index: 0, .. })
        ));

        // Tampered byte must fail Merkle verification
        let mut tampered = store_a.reconstruct_blob_chunk(&blob_ref.merkle_root, 2).unwrap();
        tampered.wire_bytes[0] ^= 0xff;
        assert!(matches!(
            store_b.ingest_blob_chunk(&tampered),
            Err(StoreError::InvalidInclusionProof { .. })
        ));

        // Wrong-length chunk must fail validation before writing
        let mut wrong_len = store_a.reconstruct_blob_chunk(&blob_ref.merkle_root, 5).unwrap();
        wrong_len.wire_bytes.push(0);
        assert!(matches!(
            store_b.ingest_blob_chunk(&wrong_len),
            Err(StoreError::InvalidData(_))
        ));

        // Peer B can immediately re-serve chunk 3 using cached inclusion proof
        let re_served = store_b.reconstruct_blob_chunk(&blob_ref.merkle_root, 3).unwrap();
        assert_eq!(re_served.wire_bytes, c3.wire_bytes);
        assert_eq!(re_served.inclusion_proof, c3.inclusion_proof);
    }

    #[test]
    fn blob_encrypted_blind_ingest_then_unlock_and_export() {
        let store_a = GraphStore::open_in_memory().unwrap();
        let relay = GraphStore::open_in_memory().unwrap();

        let data: Vec<u8> = (0..555).map(|i| (i % 199) as u8).collect();
        let key = generate_stream_key();
        let blob_ref = store_a
            .put_blob_bytes(
                &data,
                BlobPutOpts {
                    chunk_size: 128,
                    encrypted: true,
                    key: Some(key),
                    mime_type: "audio/flac".into(),
                    filename: "master.flac".into(),
                },
            )
            .unwrap();
        assert!(blob_ref.encrypted);
        assert_eq!(blob_ref.chunk_count, 5);

        // Blind relay registers without key and ingests all chunks verifying Merkle proofs
        let mut blind_ref = blob_ref.clone();
        blind_ref.key = None;
        relay.register_blob_manifest(&blind_ref).unwrap();
        for i in (0..5).rev() {
            let chunk = store_a.reconstruct_blob_chunk(&blob_ref.merkle_root, i).unwrap();
            relay.ingest_blob_chunk(&chunk).unwrap();
        }
        assert!(relay.read_blob_all(&blob_ref.merkle_root, None).is_err());

        // Unlock and verify read + encrypted export
        relay.unlock_blob(&blob_ref.merkle_root, &key).unwrap();
        assert_eq!(relay.read_blob_all(&blob_ref.merkle_root, None).unwrap(), data);
        let exported = relay.export_blob_file(&blob_ref.merkle_root, None, None).unwrap();
        assert_eq!(fs::read(&exported).unwrap(), data);
        assert_eq!(exported.extension().and_then(|s| s.to_str()), Some("flac"));
    }

    #[test]
    fn filesystem_and_media_schema_loads_blob_and_has_blob() {
        let mut store = GraphStore::open_in_memory().unwrap();
        let schema_path = Path::new("/home/jweiss/workspace/graph_node/schemas/filesystem_and_media.json");
        let core_path = Path::new("/home/jweiss/workspace/graph_node/schemas/core.json");
        let report = store.load_schemas(&[core_path, schema_path]).unwrap();
        assert!(report.streams_loaded >= 2);

        let blob_count: i64 = store
            .connection()
            .query_row(
                "SELECT COUNT(*) FROM current_nodes WHERE id = 'node_blob' AND name = 'Blob'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        let rel_count: i64 = store
            .connection()
            .query_row(
                "SELECT COUNT(*) FROM current_nodes WHERE id = 'rel_has_blob' AND name = 'has_blob'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(blob_count, 1);
        assert_eq!(rel_count, 1);
    }
}
