use crate::canonical::{
    canonical_json_string, decode_chunk_events, default_edge_id, encode_chunk_events, EventOp,
    StreamEvent,
};
use crate::crypto::{
    decode_digest_32, decrypt_chunk, default_head_verifier, encode_b64, encrypt_chunk,
    HeadVerifier, StreamHead, StreamKey,
};
use crate::error::{Result, StoreError};
use crate::merkle::{
    self, consistency_proof, hash_leaf, inclusion_proof, root_from_leaves,
    verify_consistency_proof, verify_inclusion_proof, Hash,
};
use ed25519_dalek::{Signer, SigningKey};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

static NEXT_MEM_BLOB_ID: AtomicU64 = AtomicU64::new(1);

const SCHEMA_SQL: &str = include_str!("schema.sql");

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CommitNotice {
    pub prev_frontier: u64,
    pub new_frontier: u64,
    pub touched_streams: Vec<String>,
    pub touched_node_types: Vec<String>,
    pub touched_relations: Vec<String>,
    pub has_tombstone: bool,
}

pub type CommitHook = Arc<dyn Fn(CommitNotice) + Send + Sync>;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct NodeRecord {
    pub seq: u64,
    pub id: String,
    pub node_type: String,
    pub name: String,
    pub properties: String,
    pub timestamp: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EdgeRecord {
    pub seq: u64,
    pub edge_id: String,
    pub source_id: String,
    pub relation: String,
    pub target_id: String,
    pub properties: String,
    pub timestamp: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DesiredNode {
    pub id: String,
    pub node_type: String,
    pub name: String,
    pub properties: Value,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DesiredEdge {
    pub edge_id: String,
    pub source_id: String,
    pub relation: String,
    pub target_id: String,
    pub properties: Value,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct EntityTreeSnapshot {
    pub nodes: Vec<NodeRecord>,
    pub edges: Vec<EdgeRecord>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ViewDiffStats {
    pub nodes_upserted: usize,
    pub nodes_tombstoned: usize,
    pub edges_upserted: usize,
    pub edges_tombstoned: usize,
}

impl ViewDiffStats {
    pub fn total_writes(&self) -> usize {
        self.nodes_upserted + self.nodes_tombstoned + self.edges_upserted + self.edges_tombstoned
    }
}

/// Self-contained verifiable chunk packet suitable for P2P / BitTorrent-style exchange.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct VerifiedChunk {
    pub stream_id: String,
    pub chunk_index: u64,
    pub seq_start: u64,
    pub seq_end: u64,
    pub tree_size: u64,
    pub wire_bytes: Vec<u8>,
    pub inclusion_proof: Vec<Hash>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StreamInfo {
    pub stream_id: String,
    pub pubkey: [u8; 32],
    pub auth_mode: String,
    pub root_id: Option<[u8; 32]>,
    pub kind: String,
    pub encrypted: bool,
    pub next_seq: u64,
    pub sealed_seq: u64,
    pub tree_size: u64,
    pub root_hash: Option<Hash>,
    pub frozen_tree_size: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct KeyringEntry {
    pub signing_secret: Option<[u8; 32]>,
    pub stream_key: Option<StreamKey>,
    pub stream_secret: Option<[u8; 32]>,
    pub auth_script: Option<String>,
    pub signer_prog: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct IdentityStatus {
    pub root_id: [u8; 32],
    pub is_dead: bool,
    pub dead_reason: Option<String>,
    pub assigned_children: Vec<([u8; 32], String)>,
    pub revoked_children: Vec<([u8; 32], String)>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrustPathStatus {
    /// Whether there is at least one non-revoked `introduced` path from `self` to `target`.
    pub in_trust_path: bool,
    /// Minimum hop count from `self` to `target` (`0` for `self`, `1` for direct QR/contact, `2+` for online intro).
    pub hop_depth: Option<usize>,
    /// Immediate introducer's `SubverseIdentity` address on the shortest trust path (`None` for `self`).
    pub introduced_by: Option<String>,
    /// Local petname override (`local_name`) recorded on the incoming `introduced` edge, if any.
    pub local_name: Option<String>,
    /// Whether there exists a non-revoked `introduced` path from `self` to `target` where every hop has `can_introduce == true`.
    pub can_introduce: bool,
}

fn encode_proof_blob(proof: &[Hash]) -> Vec<u8> {
    let mut out = Vec::with_capacity(proof.len() * 32);
    for h in proof {
        out.extend_from_slice(h);
    }
    out
}

fn decode_proof_blob(bytes: &[u8]) -> Result<Vec<Hash>> {
    if bytes.len() % 32 != 0 {
        return Err(StoreError::InvalidData(
            "corrupt inclusion_proof blob length".into(),
        ));
    }
    let mut out = Vec::with_capacity(bytes.len() / 32);
    for chunk in bytes.chunks_exact(32) {
        let mut h = [0u8; 32];
        h.copy_from_slice(chunk);
        out.push(h);
    }
    Ok(out)
}

struct IdentityRow {
    id: i64,
    kind: String,
    pubkey: Vec<u8>,
    auth_mode: String,
    root_id: Option<[u8; 32]>,
    next_seq: u64,
    sealed_seq: u64,
    tree_size: u64,
    root_hash: Option<Hash>,
    head_signature: Option<Vec<u8>>,
    head_timestamp: i64,
    encrypted: bool,
    frozen_tree_size: Option<u64>,
}

pub struct GraphStore {
    pub(crate) conn: Connection,
    blob_dir: PathBuf,
    owns_temp_blob_dir: bool,
    verifier: Option<Arc<dyn HeadVerifier>>,
    commit_hook: Option<CommitHook>,
}

impl Drop for GraphStore {
    fn drop(&mut self) {
        if self.owns_temp_blob_dir {
            let _ = std::fs::remove_dir_all(&self.blob_dir);
        }
    }
}

impl GraphStore {
    fn temp_mem_blob_dir() -> PathBuf {
        std::env::temp_dir().join(format!(
            "graph_store_mem_blobs_{}_{}",
            std::process::id(),
            NEXT_MEM_BLOB_ID.fetch_add(1, Ordering::Relaxed)
        ))
    }

    /// Opens (or creates) a SQLite-backed append-only property graph at `path`.
    pub fn open<P: AsRef<Path>>(path: P) -> Result<Self> {
        let p = path.as_ref();
        let conn = Connection::open(p)?;
        let (blob_dir, owns_temp_blob_dir) = if p == Path::new(":memory:") {
            (Self::temp_mem_blob_dir(), true)
        } else {
            let parent = p
                .parent()
                .filter(|d| !d.as_os_str().is_empty())
                .unwrap_or_else(|| Path::new("."));
            let abs_parent = std::fs::canonicalize(parent).unwrap_or_else(|_| parent.to_path_buf());
            (abs_parent.join("blobs"), false)
        };
        let store = Self {
            conn,
            blob_dir,
            owns_temp_blob_dir,
            verifier: None,
            commit_hook: None,
        };
        store.init_schema()?;
        Ok(store)
    }

    /// Opens an in-memory SQLite-backed store (ideal for tests and ephemeral weaves).
    pub fn open_in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        let store = Self {
            conn,
            blob_dir: Self::temp_mem_blob_dir(),
            owns_temp_blob_dir: true,
            verifier: None,
            commit_hook: None,
        };
        store.init_schema()?;
        Ok(store)
    }

    /// Directory where hybrid CAS `.blob` / `.encblob` files and read-only exports live.
    pub fn blob_dir(&self) -> &Path {
        &self.blob_dir
    }

    /// Overrides the script `HeadVerifier` for this `GraphStore` instance.
    pub fn set_head_verifier(&mut self, verifier: Arc<dyn HeadVerifier>) {
        self.verifier = Some(verifier);
    }

    /// Registers an in-process commit hook notified synchronously after any committed node/edge write.
    pub fn set_commit_hook(&mut self, hook: CommitHook) {
        self.commit_hook = Some(hook);
    }

    fn emit_commit(&self, notice: CommitNotice) {
        if let Some(ref hook) = self.commit_hook {
            hook(notice);
        }
    }

    fn table_exists(conn: &Connection, table: &str) -> Result<bool> {
        let exists: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?1 LIMIT 1",
                params![table],
                |r| r.get(0),
            )
            .optional()?;
        Ok(exists.is_some())
    }

    fn init_schema(&self) -> Result<()> {
        self.conn.execute_batch("PRAGMA synchronous = NORMAL;")?;
        // Pre-upgrade columns on existing tables before SCHEMA_SQL creates indexes/triggers on them.
        if Self::table_exists(&self.conn, "identities")? {
            Self::ensure_column(&self.conn, "identities", "frozen_tree_size", "INTEGER")?;
            Self::ensure_column(
                &self.conn,
                "identities",
                "auth_mode",
                "TEXT NOT NULL DEFAULT 'ed25519'",
            )?;
            Self::ensure_column(&self.conn, "identities", "root_id", "BLOB")?;
            Self::ensure_column(
                &self.conn,
                "identities",
                "asserter",
                "TEXT NOT NULL DEFAULT ''",
            )?;
            Self::ensure_column(
                &self.conn,
                "identities",
                "followed",
                "INTEGER NOT NULL DEFAULT 0",
            )?;
            Self::ensure_column(
                &self.conn,
                "identities",
                "follow_share",
                "INTEGER NOT NULL DEFAULT 0",
            )?;
        }
        if Self::table_exists(&self.conn, "nodes")? {
            Self::ensure_column(&self.conn, "nodes", "commit_seq", "INTEGER NOT NULL DEFAULT 0")?;
        }
        if Self::table_exists(&self.conn, "edges")? {
            Self::ensure_column(&self.conn, "edges", "commit_seq", "INTEGER NOT NULL DEFAULT 0")?;
        }

        self.conn.execute_batch(SCHEMA_SQL)?;
        // Idempotent schema upgrades for pre-existing database files:
        Self::ensure_column(&self.conn, "identities", "frozen_tree_size", "INTEGER")?;
        Self::ensure_column(
            &self.conn,
            "identities",
            "auth_mode",
            "TEXT NOT NULL DEFAULT 'ed25519'",
        )?;
        Self::ensure_column(&self.conn, "identities", "root_id", "BLOB")?;
        Self::ensure_column(
            &self.conn,
            "identities",
            "asserter",
            "TEXT NOT NULL DEFAULT ''",
        )?;
        Self::ensure_column(
            &self.conn,
            "identities",
            "followed",
            "INTEGER NOT NULL DEFAULT 0",
        )?;
        Self::ensure_column(
            &self.conn,
            "identities",
            "follow_share",
            "INTEGER NOT NULL DEFAULT 0",
        )?;
        Self::ensure_column(&self.conn, "nodes", "commit_seq", "INTEGER NOT NULL DEFAULT 0")?;
        Self::ensure_column(&self.conn, "edges", "commit_seq", "INTEGER NOT NULL DEFAULT 0")?;
        Self::ensure_column(&self.conn, "stream_chunks", "proof_tree_size", "INTEGER")?;
        Self::ensure_column(&self.conn, "stream_chunks", "inclusion_proof", "BLOB")?;
        Self::ensure_column(&self.conn, "stream_keyring", "auth_script", "TEXT")?;
        Self::ensure_column(&self.conn, "stream_keyring", "signer_prog", "TEXT")?;
        Self::ensure_column(&self.conn, "stream_heads", "auth_trace", "BLOB")?;
        Self::ensure_column(&self.conn, "stream_heads", "signer_hash", "BLOB")?;
        Self::ensure_column(&self.conn, "root_assignments", "parent_hash", "BLOB")?;
        Self::ensure_column(&self.conn, "root_assignments", "chain_blob", "BLOB")?;
        Self::ensure_column(
            &self.conn,
            "revoked_keys",
            "revoked_at_root_tree_size",
            "INTEGER",
        )?;

        // Backfill monotonic `commit_seq` for any pre-existing upgraded rows and synchronize clock.
        let unclocked_nodes: i64 = self.conn.query_row(
            "SELECT COUNT(*) FROM nodes WHERE commit_seq = 0",
            [],
            |r| r.get(0),
        )?;
        if unclocked_nodes > 0 {
            let base: i64 = self.conn.query_row(
                "SELECT MAX(v) FROM (
                    SELECT COALESCE(MAX(commit_seq), 0) AS v FROM nodes
                    UNION ALL
                    SELECT COALESCE(MAX(commit_seq), 0) AS v FROM edges
                )",
                [],
                |r| r.get(0),
            )?;
            self.conn.execute(
                "UPDATE nodes SET commit_seq = ?1 + row_id WHERE commit_seq = 0",
                params![base],
            )?;
        }
        let unclocked_edges: i64 = self.conn.query_row(
            "SELECT COUNT(*) FROM edges WHERE commit_seq = 0",
            [],
            |r| r.get(0),
        )?;
        if unclocked_edges > 0 {
            let base: i64 = self.conn.query_row(
                "SELECT MAX(v) FROM (
                    SELECT COALESCE(MAX(commit_seq), 0) AS v FROM nodes
                    UNION ALL
                    SELECT COALESCE(MAX(commit_seq), 0) AS v FROM edges
                )",
                [],
                |r| r.get(0),
            )?;
            self.conn.execute(
                "UPDATE edges SET commit_seq = ?1 + id WHERE commit_seq = 0",
                params![base],
            )?;
        }
        self.conn.execute_batch(
            "UPDATE commit_clock
             SET seq = MAX(
                 seq,
                 COALESCE((SELECT MAX(commit_seq) FROM nodes), 0),
                 COALESCE((SELECT MAX(commit_seq) FROM edges), 0)
             )
             WHERE id = 1;",
        )?;

        // Backfill `asserter` for any pre-existing streams upgraded in place
        {
            let mut stmt = self.conn.prepare(
                "SELECT id, pubkey, root_id FROM identities WHERE asserter = ''",
            )?;
            let rows: Vec<(i64, Vec<u8>, Option<Vec<u8>>)> = stmt
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            for (id, pk, rid) in rows {
                let eff = rid.as_deref().unwrap_or(pk.as_slice());
                let asserter = encode_b64(eff);
                self.conn.execute(
                    "UPDATE identities SET asserter = ?1 WHERE id = ?2",
                    params![asserter, id],
                )?;
            }
        }

        // Ensure `current_nodes` and `current_edges` views expose `_row_id`, `_stream_id`, `_asserter`, `_stream_kind`
        self.conn.execute_batch(
            "DROP VIEW IF EXISTS current_nodes;
             CREATE VIEW current_nodes AS
             SELECT n.row_id, n.commit_seq AS _row_id, n.identity_id, n.seq, n.id, n.type, n.name, n.properties, n.timestamp,
                    i.identifier AS _stream_id, i.asserter AS _asserter, i.kind AS _stream_kind
             FROM nodes n
             JOIN identities i ON i.id = n.identity_id
             WHERE n.is_latest = 1 AND n.op = 'upsert';

             DROP VIEW IF EXISTS current_edges;
             CREATE VIEW current_edges AS
             SELECT e.id, e.commit_seq AS _row_id, e.identity_id, e.seq, e.edge_id, e.source_id, e.target_id, e.relation, e.properties, e.timestamp,
                    i.identifier AS _stream_id, i.asserter AS _asserter, i.kind AS _stream_kind
             FROM edges e
             JOIN identities i ON i.id = e.identity_id
             WHERE e.is_latest = 1 AND e.op = 'upsert';

             CREATE TABLE IF NOT EXISTS persona_streams (
                 persona_root TEXT NOT NULL,
                 stream_row_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
                 PRIMARY KEY (persona_root, stream_row_id)
             ) WITHOUT ROWID;",
        )?;
        Ok(())
    }

    fn ensure_column(conn: &Connection, table: &str, column: &str, col_def: &str) -> Result<()> {
        let mut stmt = conn.prepare(&format!("PRAGMA table_info({table})"))?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let name: String = row.get(1)?;
            if name == column {
                return Ok(());
            }
        }
        drop(rows);
        drop(stmt);
        conn.execute(
            &format!("ALTER TABLE {table} ADD COLUMN {column} {col_def}"),
            [],
        )?;
        Ok(())
    }

    pub fn connection(&self) -> &Connection {
        &self.conn
    }

    /// Registers a new stream identity (either local-authored or remote peer stream).
    pub fn create_stream(
        &self,
        stream_id: &str,
        pubkey: &[u8; 32],
        kind: &str,
        encrypted: bool,
    ) -> Result<i64> {
        self.create_stream_with_auth(stream_id, pubkey, kind, encrypted, "ed25519", None)
    }

    /// Registers a new stream identity with explicit `auth_mode` (`"ed25519"` or `"script"`)
    /// and optional 32-byte `root_id` anchoring its revocation checks.
    pub fn create_stream_with_auth(
        &self,
        stream_id: &str,
        pubkey: &[u8; 32],
        kind: &str,
        encrypted: bool,
        auth_mode: &str,
        root_id: Option<&[u8; 32]>,
    ) -> Result<i64> {
        let eff_root = if kind == "root" {
            Some(pubkey)
        } else {
            root_id
        };
        let asserter = encode_b64(eff_root.unwrap_or(pubkey));
        self.conn.execute(
            "INSERT INTO identities (identifier, kind, pubkey, auth_mode, root_id, asserter, encrypted)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                stream_id,
                kind,
                pubkey.as_slice(),
                auth_mode,
                eff_root.map(|r| r.as_slice()),
                asserter,
                encrypted as i64
            ],
        )?;
        let ident_id = self.conn.last_insert_rowid();

        // If a root stream already published a revocation checkpoint for `(eff_root, stream_id)`
        // before this stream was registered locally, pin `(tree_size, root_hash)` immediately!
        if let Some(rid) = eff_root {
            if let Some((cp_size, cp_root)) = self.get_revocation_checkpoint(rid, stream_id)? {
                self.apply_checkpoint_to_identity(ident_id, cp_size, &cp_root)?;
            }
        }
        Ok(ident_id)
    }

    /// Idempotent stream registration: returns the existing `identity_id` if `stream_id`
    /// is already registered with the same `pubkey`, or creates it otherwise.
    pub fn ensure_stream(
        &self,
        stream_id: &str,
        pubkey: &[u8; 32],
        kind: &str,
        encrypted: bool,
    ) -> Result<i64> {
        self.ensure_stream_with_auth(stream_id, pubkey, kind, encrypted, "ed25519", None)
    }

    /// Idempotent stream registration with explicit `auth_mode` and optional `root_id`.
    pub fn ensure_stream_with_auth(
        &self,
        stream_id: &str,
        pubkey: &[u8; 32],
        kind: &str,
        encrypted: bool,
        auth_mode: &str,
        root_id: Option<&[u8; 32]>,
    ) -> Result<i64> {
        if let Ok(existing) = self.get_identity(stream_id) {
            if existing.pubkey.as_slice() != pubkey.as_slice() || existing.auth_mode != auth_mode {
                return Err(StoreError::InvalidKey(format!(
                    "stream '{stream_id}' already exists with a different pubkey or auth_mode"
                )));
            }
            if let Some(rid) = root_id {
                if existing.root_id.is_none() {
                    let asserter = encode_b64(rid);
                    self.conn.execute(
                        "UPDATE identities SET root_id = ?1, asserter = ?2, updated_at = unixepoch() WHERE id = ?3",
                        params![rid.as_slice(), asserter, existing.id],
                    )?;
                    if let Some((cp_size, cp_root)) =
                        self.get_revocation_checkpoint(rid, stream_id)?
                    {
                        self.apply_checkpoint_to_identity(existing.id, cp_size, &cp_root)?;
                    }
                }
            }
            return Ok(existing.id);
        }
        self.create_stream_with_auth(stream_id, pubkey, kind, encrypted, auth_mode, root_id)
    }

    fn apply_checkpoint_to_identity(
        &self,
        ident_id: i64,
        cp_size: u64,
        cp_root: &Hash,
    ) -> Result<()> {
        if cp_size > 0 {
            self.conn.execute(
                "INSERT OR IGNORE INTO stream_heads (identity_id, tree_size, seq_end, root_hash, timestamp, signature)
                 VALUES (?1, ?2, 0, ?3, 0, X'')",
                params![ident_id, cp_size as i64, cp_root.as_slice()],
            )?;
        }
        self.conn.execute(
            "UPDATE identities
             SET frozen_tree_size = COALESCE(frozen_tree_size, ?1),
                 tree_size = MAX(tree_size, ?1),
                 root_hash = COALESCE(root_hash, ?2),
                 updated_at = unixepoch()
             WHERE id = ?3",
            params![cp_size as i64, cp_root.as_slice(), ident_id],
        )?;
        Ok(())
    }

    fn get_identity(&self, stream_id: &str) -> Result<IdentityRow> {
        self.conn
            .query_row(
                "SELECT id, kind, pubkey, auth_mode, root_id, next_seq, sealed_seq, tree_size,
                        root_hash, head_signature, head_timestamp, encrypted, frozen_tree_size
                 FROM identities WHERE identifier = ?1",
                params![stream_id],
                |row| {
                    let root_id_blob: Option<Vec<u8>> = row.get(4)?;
                    let root_id = root_id_blob.and_then(|b| {
                        let arr: std::result::Result<[u8; 32], _> = b.try_into();
                        arr.ok()
                    });
                    let root_blob: Option<Vec<u8>> = row.get(8)?;
                    let root_hash = root_blob.and_then(|b| {
                        let arr: std::result::Result<Hash, _> = b.try_into();
                        arr.ok()
                    });
                    let frozen: Option<i64> = row.get(12)?;
                    Ok(IdentityRow {
                        id: row.get(0)?,
                        kind: row.get(1)?,
                        pubkey: row.get(2)?,
                        auth_mode: row.get(3)?,
                        root_id,
                        next_seq: row.get::<_, i64>(5)? as u64,
                        sealed_seq: row.get::<_, i64>(6)? as u64,
                        tree_size: row.get::<_, i64>(7)? as u64,
                        root_hash,
                        head_signature: row.get(9)?,
                        head_timestamp: row.get(10)?,
                        encrypted: row.get::<_, i64>(11)? != 0,
                        frozen_tree_size: frozen.map(|v| v as u64),
                    })
                },
            )
            .optional()?
            .ok_or_else(|| StoreError::StreamNotFound(stream_id.to_string()))
    }

    pub fn stream_info(&self, stream_id: &str) -> Result<StreamInfo> {
        let ident = self.get_identity(stream_id)?;
        let pubkey: [u8; 32] = ident
            .pubkey
            .try_into()
            .map_err(|_| StoreError::InvalidKey("corrupt 32-byte pubkey".into()))?;
        Ok(StreamInfo {
            stream_id: stream_id.to_string(),
            pubkey,
            auth_mode: ident.auth_mode,
            root_id: ident.root_id,
            kind: ident.kind,
            encrypted: ident.encrypted,
            next_seq: ident.next_seq,
            sealed_seq: ident.sealed_seq,
            tree_size: ident.tree_size,
            root_hash: ident.root_hash,
            frozen_tree_size: ident.frozen_tree_size,
        })
    }

    /// Stores or updates cryptographic keys for `stream_id` in the local keyring.
    pub fn put_keyring(
        &self,
        stream_id: &str,
        signing_secret: Option<&[u8; 32]>,
        stream_key: Option<&StreamKey>,
        stream_secret: Option<&[u8; 32]>,
    ) -> Result<()> {
        let existing_opt = self.get_keyring(stream_id)?;
        if let Some(ref existing) = existing_opt {
            let next_sk = signing_secret.copied().or(existing.signing_secret);
            let next_key = stream_key.copied().or(existing.stream_key);
            let next_sec = stream_secret.copied().or(existing.stream_secret);
            if next_sk == existing.signing_secret
                && next_key == existing.stream_key
                && next_sec == existing.stream_secret
            {
                return Ok(());
            }
        }
        let existing = existing_opt.unwrap_or_default();
        let next_sk = signing_secret.copied().or(existing.signing_secret);
        let next_key = stream_key.copied().or(existing.stream_key);
        let next_sec = stream_secret.copied().or(existing.stream_secret);

        self.conn.execute(
            "INSERT INTO stream_keyring (stream_id, signing_secret, stream_key, stream_secret, auth_script, signer_prog, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, unixepoch())
             ON CONFLICT(stream_id) DO UPDATE SET
                 signing_secret = excluded.signing_secret,
                 stream_key = excluded.stream_key,
                 stream_secret = excluded.stream_secret,
                 auth_script = excluded.auth_script,
                 signer_prog = excluded.signer_prog,
                 updated_at = unixepoch()",
            params![
                stream_id,
                next_sk.as_ref().map(|b| b.as_slice()),
                next_key.as_ref().map(|b| b.as_slice()),
                next_sec.as_ref().map(|b| b.as_slice()),
                existing.auth_script.as_deref(),
                existing.signer_prog.as_deref(),
            ],
        )?;
        Ok(())
    }

    /// Stores or updates script-authentication metadata (`auth_script`, `signer_prog`) in the local keyring.
    pub fn put_script_keyring(
        &self,
        stream_id: &str,
        auth_script: Option<&str>,
        signer_prog: Option<&str>,
    ) -> Result<()> {
        let existing_opt = self.get_keyring(stream_id)?;
        if let Some(ref existing) = existing_opt {
            let next_script = auth_script.or(existing.auth_script.as_deref());
            let next_signer = signer_prog.or(existing.signer_prog.as_deref());
            if next_script == existing.auth_script.as_deref()
                && next_signer == existing.signer_prog.as_deref()
            {
                return Ok(());
            }
        }
        let existing = existing_opt.unwrap_or_default();
        let next_script = auth_script
            .map(ToOwned::to_owned)
            .or(existing.auth_script);
        let next_signer = signer_prog
            .map(ToOwned::to_owned)
            .or(existing.signer_prog);

        self.conn.execute(
            "INSERT INTO stream_keyring (stream_id, signing_secret, stream_key, stream_secret, auth_script, signer_prog, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, unixepoch())
             ON CONFLICT(stream_id) DO UPDATE SET
                 auth_script = excluded.auth_script,
                 signer_prog = excluded.signer_prog,
                 updated_at = unixepoch()",
            params![
                stream_id,
                existing.signing_secret.as_ref().map(|b| b.as_slice()),
                existing.stream_key.as_ref().map(|b| b.as_slice()),
                existing.stream_secret.as_ref().map(|b| b.as_slice()),
                next_script.as_deref(),
                next_signer.as_deref(),
            ],
        )?;
        Ok(())
    }

    /// Fetches any stored keys for `stream_id` from the local keyring.
    pub fn get_keyring(&self, stream_id: &str) -> Result<Option<KeyringEntry>> {
        let row: Option<(
            Option<Vec<u8>>,
            Option<Vec<u8>>,
            Option<Vec<u8>>,
            Option<String>,
            Option<String>,
        )> = self
            .conn
            .query_row(
                "SELECT signing_secret, stream_key, stream_secret, auth_script, signer_prog
                 FROM stream_keyring WHERE stream_id = ?1",
                params![stream_id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
            )
            .optional()?;

        let Some((sk_opt, key_opt, sec_opt, auth_script, signer_prog)) = row else {
            return Ok(None);
        };
        let to_32 = |v: Vec<u8>, label: &str| -> Result<[u8; 32]> {
            v.try_into()
                .map_err(|_| StoreError::InvalidKey(format!("corrupt 32-byte {label} in keyring")))
        };
        Ok(Some(KeyringEntry {
            signing_secret: sk_opt.map(|v| to_32(v, "signing_secret")).transpose()?,
            stream_key: key_opt.map(|v| to_32(v, "stream_key")).transpose()?,
            stream_secret: sec_opt.map(|v| to_32(v, "stream_secret")).transpose()?,
            auth_script,
            signer_prog,
        }))
    }

    /// Appends a node upsert event to `stream_id`, returning its assigned `seq`.
    pub fn append_node_upsert(
        &mut self,
        stream_id: &str,
        node_id: &str,
        node_type: &str,
        name: &str,
        properties: &Value,
        timestamp: i64,
    ) -> Result<u64> {
        let canon_props = canonical_json_string(properties)?;
        let tx = self.conn.transaction()?;
        let (ident_id, seq) = Self::claim_next_seq_tx(&tx, stream_id)?;
        let commit_seq = Self::insert_node_event_tx(
            &tx,
            ident_id,
            seq,
            EventOp::Upsert,
            node_id,
            node_type,
            name,
            &canon_props,
            timestamp,
        )?;
        tx.commit()?;
        self.emit_commit(CommitNotice {
            prev_frontier: commit_seq.saturating_sub(1),
            new_frontier: commit_seq,
            touched_streams: vec![stream_id.to_string()],
            touched_node_types: if node_type.is_empty() {
                Vec::new()
            } else {
                vec![node_type.to_string()]
            },
            touched_relations: Vec::new(),
            has_tombstone: false,
        });
        Ok(seq)
    }

    /// Appends a node tombstone event to `stream_id`, superseding any prior version
    /// while preserving full history for stream reconstruction.
    pub fn append_node_tombstone(
        &mut self,
        stream_id: &str,
        node_id: &str,
        timestamp: i64,
    ) -> Result<u64> {
        let tx = self.conn.transaction()?;
        let (ident_id, seq) = Self::claim_next_seq_tx(&tx, stream_id)?;
        let commit_seq = Self::insert_node_event_tx(
            &tx,
            ident_id,
            seq,
            EventOp::Tombstone,
            node_id,
            "",
            "",
            "{}",
            timestamp,
        )?;
        tx.commit()?;
        self.emit_commit(CommitNotice {
            prev_frontier: commit_seq.saturating_sub(1),
            new_frontier: commit_seq,
            touched_streams: vec![stream_id.to_string()],
            touched_node_types: Vec::new(),
            touched_relations: Vec::new(),
            has_tombstone: true,
        });
        Ok(seq)
    }

    /// Appends an edge upsert event to `stream_id`, returning `(seq, edge_id)`.
    pub fn append_edge_upsert(
        &mut self,
        stream_id: &str,
        edge_id: Option<&str>,
        source_id: &str,
        relation: &str,
        target_id: &str,
        properties: &Value,
        timestamp: i64,
    ) -> Result<(u64, String)> {
        let canon_props = canonical_json_string(properties)?;
        let eid = match edge_id {
            Some(id) => id.to_string(),
            None => default_edge_id(source_id, relation, target_id),
        };
        let tx = self.conn.transaction()?;
        let (ident_id, seq) = Self::claim_next_seq_tx(&tx, stream_id)?;
        let commit_seq = Self::insert_edge_event_tx(
            &tx,
            ident_id,
            seq,
            EventOp::Upsert,
            &eid,
            source_id,
            relation,
            target_id,
            &canon_props,
            timestamp,
        )?;
        tx.commit()?;
        self.emit_commit(CommitNotice {
            prev_frontier: commit_seq.saturating_sub(1),
            new_frontier: commit_seq,
            touched_streams: vec![stream_id.to_string()],
            touched_node_types: Vec::new(),
            touched_relations: if relation.is_empty() {
                Vec::new()
            } else {
                vec![relation.to_string()]
            },
            has_tombstone: false,
        });
        Ok((seq, eid))
    }

    /// Appends an edge tombstone event to `stream_id`, returning its assigned `seq`.
    pub fn append_edge_tombstone(
        &mut self,
        stream_id: &str,
        edge_id: &str,
        source_id: &str,
        relation: &str,
        target_id: &str,
        timestamp: i64,
    ) -> Result<u64> {
        let tx = self.conn.transaction()?;
        let (ident_id, seq) = Self::claim_next_seq_tx(&tx, stream_id)?;
        let commit_seq = Self::insert_edge_event_tx(
            &tx,
            ident_id,
            seq,
            EventOp::Tombstone,
            edge_id,
            source_id,
            relation,
            target_id,
            "{}",
            timestamp,
        )?;
        tx.commit()?;
        self.emit_commit(CommitNotice {
            prev_frontier: commit_seq.saturating_sub(1),
            new_frontier: commit_seq,
            touched_streams: vec![stream_id.to_string()],
            touched_node_types: Vec::new(),
            touched_relations: Vec::new(),
            has_tombstone: true,
        });
        Ok(seq)
    }

    fn next_commit_seq_tx(tx: &rusqlite::Transaction<'_>) -> Result<u64> {
        let seq: i64 = tx.query_row(
            "UPDATE commit_clock SET seq = seq + 1 WHERE id = 1 RETURNING seq",
            [],
            |r| r.get(0),
        )?;
        Ok(seq as u64)
    }

    fn collect_event_commit_meta<'a, I>(
        ident_kind: &str,
        events: I,
        touched_node_types: &mut Vec<String>,
        touched_relations: &mut Vec<String>,
        has_tombstone: &mut bool,
    ) where
        I: IntoIterator<Item = &'a StreamEvent>,
    {
        for ev in events {
            match ev {
                StreamEvent::Node {
                    op,
                    node_type,
                    properties,
                    ..
                } => {
                    if *op == EventOp::Tombstone {
                        *has_tombstone = true;
                    } else if !node_type.is_empty() && !touched_node_types.contains(node_type) {
                        touched_node_types.push(node_type.clone());
                    }
                    if ident_kind == "root"
                        && (node_type == "KeyRevocation" || node_type == "RootOp")
                    {
                        if let Ok(v) = serde_json::from_str::<Value>(properties) {
                            let op_s = v.get("op").and_then(|x| x.as_str()).unwrap_or_default();
                            if node_type == "KeyRevocation"
                                || matches!(op_s, "revoke" | "revoke-self")
                            {
                                *has_tombstone = true;
                            }
                        }
                    }
                }
                StreamEvent::Edge { op, relation, .. } => {
                    if *op == EventOp::Tombstone {
                        *has_tombstone = true;
                    } else if !relation.is_empty() && !touched_relations.contains(relation) {
                        touched_relations.push(relation.clone());
                    }
                }
            }
        }
    }

    fn claim_next_seq_tx(tx: &rusqlite::Transaction<'_>, stream_id: &str) -> Result<(i64, u64)> {
        let row: Option<(i64, i64)> = tx
            .query_row(
                "SELECT id, next_seq FROM identities WHERE identifier = ?1",
                params![stream_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let (ident_id, next_seq) =
            row.ok_or_else(|| StoreError::StreamNotFound(stream_id.to_string()))?;
        tx.execute(
            "UPDATE identities SET next_seq = ?1, updated_at = unixepoch() WHERE id = ?2",
            params![next_seq + 1, ident_id],
        )?;
        Ok((ident_id, next_seq as u64))
    }

    /// Inserts a node event at a specific `seq`, safely handling out-of-order chunk arrival
    /// so `is_latest = 1` always points to the highest `seq` for `(identity_id, node_id)`.
    #[allow(clippy::too_many_arguments)]
    fn insert_node_event_tx(
        tx: &rusqlite::Transaction<'_>,
        identity_id: i64,
        seq: u64,
        op: EventOp,
        node_id: &str,
        node_type: &str,
        name: &str,
        canon_props: &str,
        timestamp: i64,
    ) -> Result<u64> {
        let ident_kind: String = tx.query_row(
            "SELECT kind FROM identities WHERE id = ?1",
            params![identity_id],
            |r| r.get(0),
        )?;
        if ident_kind == "root" {
            Self::validate_root_node_syntax(op, node_type, canon_props)?;
        }

        let newer_exists: bool = tx
            .query_row(
                "SELECT 1 FROM nodes WHERE identity_id = ?1 AND id = ?2 AND seq > ?3 LIMIT 1",
                params![identity_id, node_id, seq as i64],
                |_| Ok(()),
            )
            .optional()?
            .is_some();

        let is_latest = if newer_exists {
            0
        } else {
            tx.execute(
                "UPDATE nodes SET is_latest = 0
                 WHERE identity_id = ?1 AND id = ?2 AND is_latest = 1",
                params![identity_id, node_id],
            )?;
            1
        };

        let commit_seq = Self::next_commit_seq_tx(tx)?;
        tx.execute(
            "INSERT INTO nodes (commit_seq, identity_id, seq, op, id, type, name, properties, timestamp, is_latest)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
            params![
                commit_seq as i64,
                identity_id,
                seq as i64,
                op.as_str(),
                node_id,
                node_type,
                name,
                canon_props,
                timestamp,
                is_latest
            ],
        )?;
        Ok(commit_seq)
    }

    /// Inserts an edge event at a specific `seq`, safely handling out-of-order chunk arrival.
    #[allow(clippy::too_many_arguments)]
    fn insert_edge_event_tx(
        tx: &rusqlite::Transaction<'_>,
        identity_id: i64,
        seq: u64,
        op: EventOp,
        edge_id: &str,
        source_id: &str,
        relation: &str,
        target_id: &str,
        canon_props: &str,
        timestamp: i64,
    ) -> Result<u64> {
        let newer_exists: bool = tx
            .query_row(
                "SELECT 1 FROM edges WHERE identity_id = ?1 AND edge_id = ?2 AND seq > ?3 LIMIT 1",
                params![identity_id, edge_id, seq as i64],
                |_| Ok(()),
            )
            .optional()?
            .is_some();

        let is_latest = if newer_exists {
            0
        } else {
            tx.execute(
                "UPDATE edges SET is_latest = 0
                 WHERE identity_id = ?1 AND edge_id = ?2 AND is_latest = 1",
                params![identity_id, edge_id],
            )?;
            1
        };

        let commit_seq = Self::next_commit_seq_tx(tx)?;
        tx.execute(
            "INSERT INTO edges (commit_seq, identity_id, seq, op, edge_id, source_id, target_id, relation, properties, timestamp, is_latest)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)",
            params![
                commit_seq as i64,
                identity_id,
                seq as i64,
                op.as_str(),
                edge_id,
                source_id,
                target_id,
                relation,
                canon_props,
                timestamp,
                is_latest
            ],
        )?;
        Ok(commit_seq)
    }

    /// Reads canonical `StreamEvent`s directly from `nodes` and `edges` for `[seq_start, seq_end)`.
    fn load_events_range(
        conn: &Connection,
        identity_id: i64,
        seq_start: u64,
        seq_end: u64,
    ) -> Result<Vec<StreamEvent>> {
        let mut stmt = conn.prepare(
            "SELECT 'n' AS k, seq, op, id, type, name, properties, timestamp, '' AS edge_id, '' AS source_id, '' AS relation, '' AS target_id
             FROM nodes
             WHERE identity_id = ?1 AND seq >= ?2 AND seq < ?3
             UNION ALL
             SELECT 'e' AS k, seq, op, '' AS id, '' AS type, '' AS name, properties, timestamp, edge_id, source_id, relation, target_id
             FROM edges
             WHERE identity_id = ?1 AND seq >= ?2 AND seq < ?3
             ORDER BY seq ASC",
        )?;

        let rows = stmt.query_map(
            params![identity_id, seq_start as i64, seq_end as i64],
            |r| {
                let kind: String = r.get(0)?;
                let seq = r.get::<_, i64>(1)? as u64;
                let op_str: String = r.get(2)?;
                let id: String = r.get(3)?;
                let node_type: String = r.get(4)?;
                let name: String = r.get(5)?;
                let properties: String = r.get(6)?;
                let timestamp: i64 = r.get(7)?;
                let edge_id: String = r.get(8)?;
                let source_id: String = r.get(9)?;
                let relation: String = r.get(10)?;
                let target_id: String = r.get(11)?;
                Ok((
                    kind, seq, op_str, id, node_type, name, properties, timestamp, edge_id,
                    source_id, relation, target_id,
                ))
            },
        )?;

        let mut events = Vec::with_capacity((seq_end - seq_start) as usize);
        for row in rows {
            let (
                kind,
                seq,
                op_str,
                id,
                node_type,
                name,
                properties,
                timestamp,
                edge_id,
                source_id,
                relation,
                target_id,
            ) = row?;
            let op = EventOp::parse(&op_str)?;
            if kind == "n" {
                events.push(StreamEvent::Node {
                    seq,
                    op,
                    id,
                    node_type,
                    name,
                    properties,
                    timestamp,
                });
            } else {
                events.push(StreamEvent::Edge {
                    seq,
                    op,
                    edge_id,
                    source_id,
                    relation,
                    target_id,
                    properties,
                    timestamp,
                });
            }
        }
        Ok(events)
    }

    fn load_indexed_leaf_hashes(&self, identity_id: i64) -> Result<Vec<(u64, Hash)>> {
        let mut stmt = self.conn.prepare(
            "SELECT chunk_index, wire_hash FROM stream_chunks WHERE identity_id = ?1 ORDER BY chunk_index ASC",
        )?;
        let rows = stmt.query_map(params![identity_id], |r| {
            Ok((r.get::<_, i64>(0)? as u64, r.get::<_, Vec<u8>>(1)?))
        })?;
        let mut leaves = Vec::new();
        for row in rows {
            let (idx, b) = row?;
            let h: Hash = b
                .try_into()
                .map_err(|_| StoreError::InvalidData("corrupt 32-byte wire_hash".into()))?;
            leaves.push((idx, h));
        }
        Ok(leaves)
    }

    fn load_leaf_hashes(&self, identity_id: i64) -> Result<Vec<Hash>> {
        Ok(self
            .load_indexed_leaf_hashes(identity_id)?
            .into_iter()
            .map(|(_, h)| h)
            .collect())
    }

    /// Seals unsealed events using `signing_secret` and `stream_key` stored in `stream_keyring`.
    pub fn seal_chunk_with_keyring(
        &mut self,
        stream_id: &str,
        timestamp: i64,
    ) -> Result<Option<StreamHead>> {
        let kr = self
            .get_keyring(stream_id)?
            .ok_or_else(|| StoreError::InvalidKey(format!("no keyring entry for '{stream_id}'")))?;
        let sk_bytes = kr.signing_secret.ok_or_else(|| {
            StoreError::InvalidKey(format!("no signing_secret in keyring for '{stream_id}'"))
        })?;
        let sk = SigningKey::from_bytes(&sk_bytes);
        self.seal_chunk(stream_id, &sk, kr.stream_key.as_ref(), timestamp)
    }

    /// Seals all unsealed events `[sealed_seq, next_seq)` into a new immutable chunk,
    /// updates the Merkle tree, signs a new `StreamHead`, and persists only chunk metadata
    /// (zero payload duplication).
    ///
    /// Returns `Ok(None)` if there are no new unsealed events.
    pub fn seal_chunk(
        &mut self,
        stream_id: &str,
        signing_key: &SigningKey,
        stream_key: Option<&StreamKey>,
        timestamp: i64,
    ) -> Result<Option<StreamHead>> {
        let ident = self.get_identity(stream_id)?;
        if ident.kind == "view" {
            return Err(StoreError::InvalidData(format!(
                "cannot seal local view stream '{stream_id}' as P2P chunks"
            )));
        }
        if ident.next_seq <= ident.sealed_seq {
            return Ok(None);
        }
        if let Some(frozen) = ident.frozen_tree_size {
            return Err(StoreError::StreamFrozen {
                stream_id: stream_id.to_string(),
                frozen_tree_size: frozen,
                attempted_tree_size: ident.tree_size + 1,
            });
        }
        if ident.pubkey.as_slice() != signing_key.verifying_key().as_bytes() {
            return Err(StoreError::InvalidKey(
                "signing key does not match stream pubkey".into(),
            ));
        }
        if ident.auth_mode != "ed25519" {
            return Err(StoreError::InvalidKey(format!(
                "stream '{stream_id}' uses auth_mode '{}', not raw ed25519",
                ident.auth_mode
            )));
        }
        self.seal_chunk_custom(stream_id, stream_key, timestamp, |msg| {
            Ok(signing_key.sign(msg).to_bytes().to_vec())
        })
    }

    /// Seals unsealed events for an `auth_mode == "script"` (or custom-signed) stream,
    /// verifying the resulting `StreamHead` against the stream's lock & revocation state before committing.
    pub fn seal_chunk_script<F>(
        &mut self,
        stream_id: &str,
        stream_key: Option<&StreamKey>,
        timestamp: i64,
        sign_fn: F,
    ) -> Result<Option<StreamHead>>
    where
        F: FnOnce(&[u8]) -> Result<Vec<u8>>,
    {
        self.seal_chunk_custom(stream_id, stream_key, timestamp, sign_fn)
    }

    fn seal_chunk_custom<F>(
        &mut self,
        stream_id: &str,
        stream_key: Option<&StreamKey>,
        timestamp: i64,
        sign_fn: F,
    ) -> Result<Option<StreamHead>>
    where
        F: FnOnce(&[u8]) -> Result<Vec<u8>>,
    {
        let ident = self.get_identity(stream_id)?;
        if ident.kind == "view" {
            return Err(StoreError::InvalidData(format!(
                "cannot seal local view stream '{stream_id}' as P2P chunks"
            )));
        }
        if ident.next_seq <= ident.sealed_seq {
            return Ok(None);
        }
        if let Some(frozen) = ident.frozen_tree_size {
            return Err(StoreError::StreamFrozen {
                stream_id: stream_id.to_string(),
                frozen_tree_size: frozen,
                attempted_tree_size: ident.tree_size + 1,
            });
        }
        let keyring_key = if stream_key.is_none() && ident.encrypted {
            self.get_keyring(stream_id)?.and_then(|k| k.stream_key)
        } else {
            None
        };
        let eff_stream_key = stream_key.or(keyring_key.as_ref());
        if ident.encrypted && eff_stream_key.is_none() {
            return Err(StoreError::InvalidKey(
                "stream is marked encrypted but no stream_key was provided".into(),
            ));
        }

        let seq_start = ident.sealed_seq;
        let seq_end = ident.next_seq;
        let chunk_index = ident.tree_size;

        let events = Self::load_events_range(&self.conn, ident.id, seq_start, seq_end)?;
        if events.len() as u64 != (seq_end - seq_start) {
            return Err(StoreError::InvalidData(format!(
                "missing events in range [{seq_start}, {seq_end})"
            )));
        }

        let plaintext = encode_chunk_events(&events)?;
        let wire_bytes = if ident.encrypted {
            encrypt_chunk(
                eff_stream_key.unwrap(),
                stream_id,
                chunk_index,
                seq_start,
                seq_end,
                &plaintext,
            )?
        } else {
            plaintext
        };

        let wire_hash = hash_leaf(&wire_bytes);
        let mut leaves = self.load_leaf_hashes(ident.id)?;
        leaves.push(wire_hash);

        let new_tree_size = leaves.len() as u64;
        let new_root = root_from_leaves(&leaves);
        let self_proof =
            inclusion_proof(&leaves, chunk_index as usize, leaves.len()).unwrap_or_default();
        let proof_blob = encode_proof_blob(&self_proof);

        let signing_msg = StreamHead::signing_bytes(
            stream_id,
            new_tree_size,
            seq_end,
            &new_root,
            timestamp,
        );
        let signature = sign_fn(&signing_msg)?;
        let head = StreamHead {
            stream_id: stream_id.to_string(),
            tree_size: new_tree_size,
            seq_end,
            root_hash: new_root,
            timestamp,
            signature,
        };

        let (trace, signer_hash) = self.verify_head_crypto(&ident, &head)?;
        let trace_blob = encode_proof_blob(&trace);

        let tx = self.conn.transaction()?;
        if ident.kind == "root" {
            Self::apply_root_chunk_events_tx(
                &tx,
                &ident.pubkey,
                stream_id,
                new_tree_size,
                &trace,
                signer_hash.as_ref(),
                &events,
            )?;
        }
        tx.execute(
            "INSERT INTO stream_chunks
                (identity_id, chunk_index, seq_start, seq_end, wire_hash, wire_len, proof_tree_size, inclusion_proof)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                ident.id,
                chunk_index as i64,
                seq_start as i64,
                seq_end as i64,
                wire_hash.as_slice(),
                wire_bytes.len() as i64,
                new_tree_size as i64,
                proof_blob.as_slice()
            ],
        )?;
        tx.execute(
            "INSERT INTO stream_heads (identity_id, tree_size, seq_end, root_hash, timestamp, signature, auth_trace, signer_hash)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                ident.id,
                new_tree_size as i64,
                seq_end as i64,
                new_root.as_slice(),
                timestamp,
                head.signature.as_slice(),
                trace_blob.as_slice(),
                signer_hash.as_ref().map(|h| h.as_slice())
            ],
        )?;
        tx.execute(
            "UPDATE identities
             SET sealed_seq = ?1, tree_size = ?2, root_hash = ?3,
                 head_signature = ?4, head_timestamp = ?5, updated_at = unixepoch()
             WHERE id = ?6",
            params![
                seq_end as i64,
                new_tree_size as i64,
                new_root.as_slice(),
                head.signature.as_slice(),
                timestamp,
                ident.id
            ],
        )?;
        tx.commit()?;

        Ok(Some(head))
    }

    /// Discards any unsealed events (`seq >= sealed_seq`) for `stream_id` and resets
    /// `next_seq = sealed_seq`. Used to keep failed `put` + `seal` attempts atomic.
    pub fn discard_unsealed_tail(&mut self, stream_id: &str) -> Result<()> {
        let ident = self.get_identity(stream_id)?;
        if ident.kind == "view" {
            return Err(StoreError::InvalidData(format!(
                "cannot seal local view stream '{stream_id}' as P2P chunks"
            )));
        }
        if ident.next_seq <= ident.sealed_seq {
            return Ok(());
        }
        let tx = self.conn.transaction()?;
        tx.execute(
            "DELETE FROM nodes WHERE identity_id = ?1 AND seq >= ?2",
            params![ident.id, ident.sealed_seq as i64],
        )?;
        tx.execute(
            "DELETE FROM edges WHERE identity_id = ?1 AND seq >= ?2",
            params![ident.id, ident.sealed_seq as i64],
        )?;
        // Restore `is_latest = 1` on the highest remaining seq for any node/edge affected.
        tx.execute(
            "UPDATE nodes SET is_latest = 1
             WHERE identity_id = ?1 AND row_id IN (
                 SELECT MAX(row_id) FROM nodes WHERE identity_id = ?1 GROUP BY id
             ) AND is_latest = 0",
            params![ident.id],
        )?;
        tx.execute(
            "UPDATE edges SET is_latest = 1
             WHERE identity_id = ?1 AND id IN (
                 SELECT MAX(id) FROM edges WHERE identity_id = ?1 GROUP BY edge_id
             ) AND is_latest = 0",
            params![ident.id],
        )?;
        tx.execute(
            "UPDATE identities SET next_seq = sealed_seq, updated_at = unixepoch() WHERE id = ?1",
            params![ident.id],
        )?;
        tx.commit()?;
        Ok(())
    }

    /// Reconstructs a sealed chunk directly from SQLite (`nodes` + `edges`, or `opaque_chunks`
    /// for unreadable backup streams), verifies its Merkle leaf hash, and attaches an RFC 6962
    /// inclusion proof (freshly computed against `ident.tree_size` if all leaves are locally
    /// present, or using the saved `(proof_tree_size, inclusion_proof)` during partial swarming).
    pub fn reconstruct_chunk(
        &self,
        stream_id: &str,
        chunk_index: u64,
        stream_key: Option<&StreamKey>,
    ) -> Result<VerifiedChunk> {
        let ident = self.get_identity(stream_id)?;
        let chunk_meta: Option<(i64, i64, Vec<u8>, Option<i64>, Option<Vec<u8>>)> = self
            .conn
            .query_row(
                "SELECT seq_start, seq_end, wire_hash, proof_tree_size, inclusion_proof
                 FROM stream_chunks
                 WHERE identity_id = ?1 AND chunk_index = ?2",
                params![ident.id, chunk_index as i64],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
            )
            .optional()?;

        let (seq_start, seq_end, expected_hash_vec, saved_tree_size, saved_proof_blob) =
            chunk_meta.ok_or_else(|| StoreError::ChunkNotFound {
                stream_id: stream_id.to_string(),
                chunk_index,
            })?;
        let seq_start = seq_start as u64;
        let seq_end = seq_end as u64;
        let expected_hash: Hash = expected_hash_vec
            .try_into()
            .map_err(|_| StoreError::InvalidData("corrupt wire_hash".into()))?;

        // If stored as an opaque backup chunk (peer lacks decryption key), serve it directly.
        let opaque: Option<Vec<u8>> = self
            .conn
            .query_row(
                "SELECT wire_bytes FROM opaque_chunks WHERE identity_id = ?1 AND chunk_index = ?2",
                params![ident.id, chunk_index as i64],
                |r| r.get(0),
            )
            .optional()?;

        let wire_bytes = if let Some(raw) = opaque {
            raw
        } else {
            let events = Self::load_events_range(&self.conn, ident.id, seq_start, seq_end)?;
            let plaintext = encode_chunk_events(&events)?;
            if ident.encrypted {
                let kr_key = if stream_key.is_none() {
                    self.get_keyring(stream_id)?.and_then(|k| k.stream_key)
                } else {
                    None
                };
                let key = stream_key.or(kr_key.as_ref()).ok_or_else(|| {
                    StoreError::InvalidKey(
                        "stream is encrypted; stream_key required to reconstruct from DB".into(),
                    )
                })?;
                encrypt_chunk(key, stream_id, chunk_index, seq_start, seq_end, &plaintext)?
            } else {
                plaintext
            }
        };

        let computed_hash = hash_leaf(&wire_bytes);
        if computed_hash != expected_hash {
            return Err(StoreError::InvalidData(format!(
                "reconstructed chunk {chunk_index} hash mismatch (determinism violated)"
            )));
        }

        let indexed_leaves = self.load_indexed_leaf_hashes(ident.id)?;
        let have_contiguous_full_tree = ident.tree_size > 0
            && indexed_leaves.len() as u64 == ident.tree_size
            && indexed_leaves
                .iter()
                .enumerate()
                .all(|(pos, (idx, _))| *idx == pos as u64);

        let (tree_size, proof) = if have_contiguous_full_tree {
            let leaves: Vec<Hash> = indexed_leaves.into_iter().map(|(_, h)| h).collect();
            let p = inclusion_proof(&leaves, chunk_index as usize, leaves.len()).ok_or(
                StoreError::ChunkNotFound {
                    stream_id: stream_id.to_string(),
                    chunk_index,
                },
            )?;
            (leaves.len() as u64, p)
        } else if let (Some(pts), Some(blob)) = (saved_tree_size, saved_proof_blob) {
            (pts as u64, decode_proof_blob(&blob)?)
        } else {
            return Err(StoreError::InvalidInclusionProof {
                stream_id: stream_id.to_string(),
                chunk_index,
            });
        };

        Ok(VerifiedChunk {
            stream_id: stream_id.to_string(),
            chunk_index,
            seq_start,
            seq_end,
            tree_size,
            wire_bytes,
            inclusion_proof: proof,
        })
    }

    /// Returns a signed historical `StreamHead` for a specific `tree_size` if stored locally.
    pub fn head_at_tree_size(&self, stream_id: &str, tree_size: u64) -> Result<Option<StreamHead>> {
        let ident = self.get_identity(stream_id)?;
        let row: Option<(i64, Vec<u8>, i64, Vec<u8>)> = self
            .conn
            .query_row(
                "SELECT seq_end, root_hash, timestamp, signature
                 FROM stream_heads
                 WHERE identity_id = ?1 AND tree_size = ?2",
                params![ident.id, tree_size as i64],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()?;
        let Some((seq_end, root_vec, timestamp, signature)) = row else {
            return Ok(None);
        };
        if signature.is_empty() {
            return Ok(None);
        }
        let root_hash: Hash = root_vec
            .try_into()
            .map_err(|_| StoreError::InvalidData("corrupt root_hash in stream_heads".into()))?;
        Ok(Some(StreamHead {
            stream_id: stream_id.to_string(),
            tree_size,
            seq_end: seq_end as u64,
            root_hash,
            timestamp,
            signature,
        }))
    }

    /// Generates an RFC 6962 consistency proof between two tree sizes of `stream_id`.
    pub fn consistency_proof(
        &self,
        stream_id: &str,
        old_size: u64,
        new_size: u64,
    ) -> Result<Vec<Hash>> {
        let ident = self.get_identity(stream_id)?;
        let leaves = self.load_leaf_hashes(ident.id)?;
        consistency_proof(&leaves, old_size as usize, new_size as usize).ok_or(
            StoreError::InvalidConsistencyProof {
                stream_id: stream_id.to_string(),
                old_size,
                new_size,
            },
        )
    }

    /// Returns the latest verified `StreamHead` for `stream_id`, if any.
    pub fn latest_head(&self, stream_id: &str) -> Result<Option<StreamHead>> {
        let ident = self.get_identity(stream_id)?;
        match (ident.root_hash, ident.head_signature) {
            (Some(root_hash), Some(signature)) if ident.tree_size > 0 => Ok(Some(StreamHead {
                stream_id: stream_id.to_string(),
                tree_size: ident.tree_size,
                seq_end: ident.sealed_seq,
                root_hash,
                timestamp: ident.head_timestamp,
                signature,
            })),
            _ => Ok(None),
        }
    }

    fn is_head_covered_by_checkpoint(
        &self,
        eff_root: &[u8; 32],
        head: &StreamHead,
    ) -> Result<bool> {
        if let Some((cp_size, cp_root)) =
            self.get_revocation_checkpoint(eff_root, &head.stream_id)?
        {
            if head.tree_size < cp_size
                || (head.tree_size == cp_size && head.root_hash == cp_root)
            {
                return Ok(true);
            }
        }
        Ok(false)
    }

    fn check_head_dead_identity(
        &self,
        eff_root: &[u8; 32],
        pubkey_32: &[u8; 32],
        head: &StreamHead,
    ) -> Result<()> {
        if let Some(reason) = self.dead_identity_reason(eff_root)? {
            if !self.is_head_covered_by_checkpoint(eff_root, head)? {
                return Err(StoreError::IdentityDead {
                    root_id_hex: encode_b64(eff_root),
                    reason,
                });
            }
        }
        if eff_root != pubkey_32 {
            if let Some(reason) = self.dead_identity_reason(pubkey_32)? {
                if !self.is_head_covered_by_checkpoint(eff_root, head)? {
                    return Err(StoreError::IdentityDead {
                        root_id_hex: encode_b64(pubkey_32),
                        reason,
                    });
                }
            }
        }
        Ok(())
    }

    fn check_head_revocations(
        &self,
        eff_root: &[u8; 32],
        is_root_stream: bool,
        head: &StreamHead,
        trace: &[[u8; 32]],
    ) -> Result<()> {
        for step_hash in trace {
            if self.is_key_revoked_for_head(eff_root, step_hash, is_root_stream, head.tree_size)?
                && !self.is_head_covered_by_checkpoint(eff_root, head)?
            {
                return Err(StoreError::KeyRevoked {
                    stream_id: head.stream_id.clone(),
                    key_hex: encode_b64(step_hash),
                });
            }
        }
        Ok(())
    }

    fn verify_head_crypto(
        &self,
        ident: &IdentityRow,
        head: &StreamHead,
    ) -> Result<(Vec<[u8; 32]>, Option<[u8; 32]>)> {
        let pubkey_32: [u8; 32] = ident
            .pubkey
            .as_slice()
            .try_into()
            .map_err(|_| StoreError::InvalidKey("corrupt 32-byte stream pubkey".into()))?;
        let eff_root: [u8; 32] = ident.root_id.unwrap_or(pubkey_32);

        self.check_head_dead_identity(&eff_root, &pubkey_32, head)?;

        if ident.auth_mode == "script" {
            let verifier = self
                .verifier
                .as_ref()
                .cloned()
                .or_else(default_head_verifier)
                .ok_or_else(|| {
                    StoreError::InvalidKey(
                        "no script HeadVerifier registered for auth_mode='script'".into(),
                    )
                })?;
            let signing_bytes = StreamHead::signing_bytes(
                &head.stream_id,
                head.tree_size,
                head.seq_end,
                &head.root_hash,
                head.timestamp,
            );
            let verified = verifier.verify_script_head_with_preimages(
                &pubkey_32,
                &signing_bytes,
                &head.signature,
                &|h| self.get_lock_script(h).ok().flatten(),
            )?;
            self.check_head_revocations(&eff_root, ident.kind == "root", head, &verified.trace)?;
            Ok((verified.trace, verified.signer_hash))
        } else {
            head.verify(&ident.pubkey)?;
            let trace = vec![pubkey_32];
            self.check_head_revocations(&eff_root, ident.kind == "root", head, &trace)?;
            Ok((trace, Some(pubkey_32)))
        }
    }

    /// Verifies an incoming `StreamHead` (Ed25519 or `authenticate` script signature, revocation
    /// & dead-identity cache, and RFC 6962 anti-forking consistency proof) and advances our accepted stream head.
    pub fn verify_and_accept_head(
        &mut self,
        head: &StreamHead,
        proof: Option<&[Hash]>,
    ) -> Result<()> {
        let ident = self.get_identity(&head.stream_id)?;

        // Fast path: if this exact signed `(tree_size, root_hash, seq_end, timestamp, signature)`
        // tuple was already verified and persisted in `stream_heads`, re-check local death /
        // revocation policy and skip redundant cryptographic / `kcats` script verification.
        if head.tree_size > 0
            && head.tree_size <= ident.tree_size
            && ident.frozen_tree_size.is_none_or(|f| head.tree_size <= f)
        {
            let existing_verified: Option<(Vec<u8>, i64, i64, Vec<u8>, Option<Vec<u8>>)> = self
                .conn
                .query_row(
                    "SELECT root_hash, seq_end, timestamp, signature, auth_trace
                     FROM stream_heads
                     WHERE identity_id = ?1 AND tree_size = ?2",
                    params![ident.id, head.tree_size as i64],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                )
                .optional()?;
            if let Some((stored_root, stored_seq_end, stored_ts, stored_sig, stored_trace)) =
                existing_verified
            {
                if stored_root.as_slice() == head.root_hash.as_slice()
                    && stored_seq_end == head.seq_end as i64
                    && stored_ts == head.timestamp
                    && !stored_sig.is_empty()
                    && stored_sig.as_slice() == head.signature.as_slice()
                {
                    let pubkey_32: [u8; 32] = ident.pubkey.as_slice().try_into().map_err(|_| {
                        StoreError::InvalidKey("corrupt 32-byte stream pubkey".into())
                    })?;
                    let eff_root: [u8; 32] = ident.root_id.unwrap_or(pubkey_32);
                    self.check_head_dead_identity(&eff_root, &pubkey_32, head)?;
                    let trace = stored_trace
                        .and_then(|b| decode_proof_blob(&b).ok())
                        .filter(|t| !t.is_empty())
                        .unwrap_or_else(|| vec![pubkey_32]);
                    self.check_head_revocations(&eff_root, ident.kind == "root", head, &trace)?;
                    return Ok(());
                }
            }
        }

        let (trace, signer_hash) = self.verify_head_crypto(&ident, head)?;

        if let Some(frozen) = ident.frozen_tree_size {
            if head.tree_size > frozen {
                return Err(StoreError::StreamFrozen {
                    stream_id: head.stream_id.clone(),
                    frozen_tree_size: frozen,
                    attempted_tree_size: head.tree_size,
                });
            }
        }

        let res = self.accept_verified_head_inner(
            &ident,
            head,
            proof,
            &trace,
            signer_hash.as_ref(),
        );
        if let Err(StoreError::ForkDetected { .. }) = &res {
            if ident.kind == "root" {
                if let Ok(pk32) = ident.pubkey.as_slice().try_into() {
                    if Self::can_signer_revoke_conn(
                        &self.conn,
                        &pk32,
                        &trace,
                        signer_hash.as_ref(),
                        "self",
                        None,
                    )
                    .unwrap_or(false)
                    {
                        let existing_row: Option<(Option<Vec<u8>>, Option<Vec<u8>>)> = self
                            .conn
                            .query_row(
                                "SELECT auth_trace, signer_hash FROM stream_heads WHERE identity_id = ?1 AND tree_size = ?2",
                                params![ident.id, ident.tree_size as i64],
                                |r| Ok((r.get(0)?, r.get(1)?)),
                            )
                            .optional()?;
                        let existing_is_root = match existing_row {
                            Some((Some(tb), sh_opt)) => {
                                let ex_trace = decode_proof_blob(&tb).unwrap_or_default();
                                let ex_sh: Option<[u8; 32]> =
                                    sh_opt.and_then(|v| v.try_into().ok());
                                Self::can_signer_revoke_conn(
                                    &self.conn,
                                    &pk32,
                                    &ex_trace,
                                    ex_sh.as_ref(),
                                    "self",
                                    None,
                                )
                                .unwrap_or(true)
                            }
                            _ => true,
                        };
                        if existing_is_root {
                            let _ = self.mark_identity_dead(&pk32, "root stream fork detected");
                        }
                    }
                }
            }
        }
        res
    }

    fn accept_verified_head_inner(
        &mut self,
        ident: &IdentityRow,
        head: &StreamHead,
        proof: Option<&[Hash]>,
        trace: &[[u8; 32]],
        signer_hash: Option<&[u8; 32]>,
    ) -> Result<()> {
        let trace_blob = encode_proof_blob(trace);
        if let Some(current_root) = ident.root_hash {
            if ident.tree_size > 0 {
                if head.tree_size == ident.tree_size {
                    if head.root_hash != current_root {
                        return Err(StoreError::ForkDetected {
                            stream_id: head.stream_id.clone(),
                            reason: format!(
                                "equivocation at tree_size {}: root mismatch",
                                head.tree_size
                            ),
                        });
                    }
                    // Identical head already accepted; ensure signature & signer metadata are recorded if previously pinned.
                    if ident.head_signature.as_deref().map_or(true, |s| s.is_empty()) {
                        self.conn.execute(
                            "UPDATE stream_heads
                             SET seq_end = MAX(seq_end, ?1), timestamp = MAX(timestamp, ?2), signature = ?3,
                                 auth_trace = ?4, signer_hash = ?5
                             WHERE identity_id = ?6 AND tree_size = ?7 AND length(signature) = 0",
                            params![
                                head.seq_end as i64,
                                head.timestamp,
                                head.signature.as_slice(),
                                trace_blob.as_slice(),
                                signer_hash.map(|h| h.as_slice()),
                                ident.id,
                                head.tree_size as i64
                            ],
                        )?;
                    }
                    return Ok(());
                } else if head.tree_size > ident.tree_size {
                    let proof_hashes = proof.ok_or_else(|| StoreError::InvalidConsistencyProof {
                        stream_id: head.stream_id.clone(),
                        old_size: ident.tree_size,
                        new_size: head.tree_size,
                    })?;
                    if !verify_consistency_proof(
                        ident.tree_size,
                        &current_root,
                        head.tree_size,
                        &head.root_hash,
                        proof_hashes,
                    ) {
                        return Err(StoreError::ForkDetected {
                            stream_id: head.stream_id.clone(),
                            reason: format!(
                                "consistency proof failed from tree_size {} to {}",
                                ident.tree_size, head.tree_size
                            ),
                        });
                    }
                } else {
                    // Older head: check for equivocation (and optional consistency proof), then record in `stream_heads`
                    // so partial-swarm chunks proven against `head.tree_size` can be verified without regressing `identities`.
                    let known: Option<Vec<u8>> = self
                        .conn
                        .query_row(
                            "SELECT root_hash FROM stream_heads WHERE identity_id = ?1 AND tree_size = ?2",
                            params![ident.id, head.tree_size as i64],
                            |r| r.get(0),
                        )
                        .optional()?;
                    if let Some(known_root) = known {
                        if known_root.as_slice() != head.root_hash.as_slice() {
                            return Err(StoreError::ForkDetected {
                                stream_id: head.stream_id.clone(),
                                reason: format!(
                                    "historical equivocation at tree_size {}",
                                    head.tree_size
                                ),
                            });
                        }
                    } else if let Some(proof_hashes) = proof {
                        if !verify_consistency_proof(
                            head.tree_size,
                            &head.root_hash,
                            ident.tree_size,
                            &current_root,
                            proof_hashes,
                        ) {
                            return Err(StoreError::ForkDetected {
                                stream_id: head.stream_id.clone(),
                                reason: format!(
                                    "historical consistency proof failed from {} to {}",
                                    head.tree_size, ident.tree_size
                                ),
                            });
                        }
                    }
                    self.conn.execute(
                        "INSERT OR IGNORE INTO stream_heads (identity_id, tree_size, seq_end, root_hash, timestamp, signature, auth_trace, signer_hash)
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
                        params![
                            ident.id,
                            head.tree_size as i64,
                            head.seq_end as i64,
                            head.root_hash.as_slice(),
                            head.timestamp,
                            head.signature.as_slice(),
                            trace_blob.as_slice(),
                            signer_hash.map(|h| h.as_slice())
                        ],
                    )?;
                    return Ok(());
                }
            }
        }

        let tx = self.conn.transaction()?;
        tx.execute(
            "INSERT OR IGNORE INTO stream_heads (identity_id, tree_size, seq_end, root_hash, timestamp, signature, auth_trace, signer_hash)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                ident.id,
                head.tree_size as i64,
                head.seq_end as i64,
                head.root_hash.as_slice(),
                head.timestamp,
                head.signature.as_slice(),
                trace_blob.as_slice(),
                signer_hash.map(|h| h.as_slice())
            ],
        )?;
        tx.execute(
            "UPDATE identities
             SET tree_size = ?1, sealed_seq = MAX(sealed_seq, ?2), next_seq = MAX(next_seq, ?2),
                 root_hash = ?3, head_signature = ?4, head_timestamp = ?5, updated_at = unixepoch()
             WHERE id = ?6",
            params![
                head.tree_size as i64,
                head.seq_end as i64,
                head.root_hash.as_slice(),
                head.signature.as_slice(),
                head.timestamp,
                ident.id
            ],
        )?;
        tx.commit()?;
        Ok(())
    }

    /// Verifies a chunk's Merkle inclusion proof against our accepted `StreamHead` and
    /// ingests its events directly into `nodes`/`edges` (or `opaque_chunks` if encrypted
    /// and no `stream_key` is provided).
    ///
    /// Supports out-of-order chunk arrival for BitTorrent-style swarming.
    pub fn ingest_verified_chunk(
        &mut self,
        chunk: &VerifiedChunk,
        stream_key: Option<&StreamKey>,
    ) -> Result<()> {
        let ident = self.get_identity(&chunk.stream_id)?;

        // Look up the verified root for `chunk.tree_size` (falling back to latest if matching).
        let target_root_vec: Vec<u8> = self
            .conn
            .query_row(
                "SELECT root_hash FROM stream_heads WHERE identity_id = ?1 AND tree_size = ?2",
                params![ident.id, chunk.tree_size as i64],
                |r| r.get(0),
            )
            .optional()?
            .ok_or_else(|| StoreError::InvalidInclusionProof {
                stream_id: chunk.stream_id.clone(),
                chunk_index: chunk.chunk_index,
            })?;
        let target_root: Hash = target_root_vec
            .try_into()
            .map_err(|_| StoreError::InvalidData("corrupt root_hash".into()))?;

        let wire_hash = hash_leaf(&chunk.wire_bytes);
        if !verify_inclusion_proof(
            &wire_hash,
            chunk.chunk_index,
            chunk.tree_size,
            &target_root,
            &chunk.inclusion_proof,
        ) {
            return Err(StoreError::InvalidInclusionProof {
                stream_id: chunk.stream_id.clone(),
                chunk_index: chunk.chunk_index,
            });
        }

        // Idempotency: if chunk is already ingested, verify hash matches and return.
        let existing: Option<Vec<u8>> = self
            .conn
            .query_row(
                "SELECT wire_hash FROM stream_chunks WHERE identity_id = ?1 AND chunk_index = ?2",
                params![ident.id, chunk.chunk_index as i64],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(existing_hash) = existing {
            if existing_hash.as_slice() != wire_hash.as_slice() {
                return Err(StoreError::ForkDetected {
                    stream_id: chunk.stream_id.clone(),
                    reason: format!("conflicting wire_hash for chunk {}", chunk.chunk_index),
                });
            }
            return Ok(());
        }

        // Look up stream_key from keyring automatically if not explicitly provided.
        let kr_key = if stream_key.is_none() && ident.encrypted {
            self.get_keyring(&chunk.stream_id)?
                .and_then(|k| k.stream_key)
        } else {
            None
        };
        let eff_stream_key = stream_key.or(kr_key.as_ref());
        let proof_blob = encode_proof_blob(&chunk.inclusion_proof);

        // Opaque backup path: stream is encrypted and we don't hold the decryption key.
        if ident.encrypted && eff_stream_key.is_none() {
            let tx = self.conn.transaction()?;
            tx.execute(
                "INSERT INTO stream_chunks
                    (identity_id, chunk_index, seq_start, seq_end, wire_hash, wire_len, proof_tree_size, inclusion_proof)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
                params![
                    ident.id,
                    chunk.chunk_index as i64,
                    chunk.seq_start as i64,
                    chunk.seq_end as i64,
                    wire_hash.as_slice(),
                    chunk.wire_bytes.len() as i64,
                    chunk.tree_size as i64,
                    proof_blob.as_slice()
                ],
            )?;
            tx.execute(
                "INSERT INTO opaque_chunks (identity_id, chunk_index, wire_bytes)
                 VALUES (?1, ?2, ?3)",
                params![ident.id, chunk.chunk_index as i64, chunk.wire_bytes.as_slice()],
            )?;
            tx.commit()?;
            return Ok(());
        }

        // Readable path: decrypt (if encrypted), decode events, and project into `nodes`/`edges`.
        let plaintext = if ident.encrypted {
            decrypt_chunk(
                eff_stream_key.unwrap(),
                &chunk.stream_id,
                chunk.chunk_index,
                chunk.seq_start,
                chunk.seq_end,
                &chunk.wire_bytes,
            )?
        } else {
            chunk.wire_bytes.clone()
        };

        let events = decode_chunk_events(&plaintext)?;
        let expected_count = chunk.seq_end.saturating_sub(chunk.seq_start);
        if events.len() as u64 != expected_count {
            return Err(StoreError::InvalidData(format!(
                "chunk {} event count {} != seq range {}",
                chunk.chunk_index,
                events.len(),
                expected_count
            )));
        }

        let mut touched_node_types = Vec::new();
        let mut touched_relations = Vec::new();
        let mut has_tombstone = false;
        Self::collect_event_commit_meta(
            &ident.kind,
            events.iter(),
            &mut touched_node_types,
            &mut touched_relations,
            &mut has_tombstone,
        );

        let prev_frontier = self.commit_frontier()?;
        let mut max_commit_seq = prev_frontier;
        let tx = self.conn.transaction()?;
        for (offset, ev) in events.iter().enumerate() {
            let expected_seq = chunk.seq_start + offset as u64;
            if ev.seq() != expected_seq {
                return Err(StoreError::SequenceMismatch {
                    stream_id: chunk.stream_id.clone(),
                    expected: expected_seq,
                    actual: ev.seq(),
                });
            }
            match ev {
                StreamEvent::Node {
                    seq,
                    op,
                    id,
                    node_type,
                    name,
                    properties,
                    timestamp,
                } => {
                    let cs = Self::insert_node_event_tx(
                        &tx, ident.id, *seq, *op, id, node_type, name, properties, *timestamp,
                    )?;
                    max_commit_seq = max_commit_seq.max(cs);
                }
                StreamEvent::Edge {
                    seq,
                    op,
                    edge_id,
                    source_id,
                    relation,
                    target_id,
                    properties,
                    timestamp,
                } => {
                    let cs = Self::insert_edge_event_tx(
                        &tx, ident.id, *seq, *op, edge_id, source_id, relation, target_id,
                        properties, *timestamp,
                    )?;
                    max_commit_seq = max_commit_seq.max(cs);
                }
            }
        }

        if ident.kind == "root" {
            let own_head_ts = chunk.chunk_index + 1;
            let head_meta: Option<(Option<Vec<u8>>, Option<Vec<u8>>)> = tx
                .query_row(
                    "SELECT auth_trace, signer_hash FROM stream_heads WHERE identity_id = ?1 AND tree_size = ?2",
                    params![ident.id, own_head_ts as i64],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?
                .or_else(|| {
                    tx.query_row(
                        "SELECT auth_trace, signer_hash FROM stream_heads WHERE identity_id = ?1 AND tree_size = ?2",
                        params![ident.id, chunk.tree_size as i64],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )
                    .optional()
                    .ok()
                    .flatten()
                });
            let (tb_opt, sh_opt) = head_meta.unwrap_or((None, None));
            let chunk_trace = tb_opt
                .and_then(|b| decode_proof_blob(&b).ok())
                .unwrap_or_default();
            let sh_arr: Option<[u8; 32]> = sh_opt.and_then(|v| v.try_into().ok());
            Self::apply_root_chunk_events_tx(
                &tx,
                &ident.pubkey,
                &chunk.stream_id,
                own_head_ts,
                &chunk_trace,
                sh_arr.as_ref(),
                &events,
            )?;
        }

        tx.execute(
            "INSERT INTO stream_chunks
                (identity_id, chunk_index, seq_start, seq_end, wire_hash, wire_len, proof_tree_size, inclusion_proof)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                ident.id,
                chunk.chunk_index as i64,
                chunk.seq_start as i64,
                chunk.seq_end as i64,
                wire_hash.as_slice(),
                chunk.wire_bytes.len() as i64,
                chunk.tree_size as i64,
                proof_blob.as_slice()
            ],
        )?;
        tx.commit()?;
        self.emit_commit(CommitNotice {
            prev_frontier,
            new_frontier: max_commit_seq,
            touched_streams: vec![chunk.stream_id.clone()],
            touched_node_types,
            touched_relations,
            has_tombstone,
        });
        Ok(())
    }

    /// Registers `stream_key` in the local keyring and promotes any previously buffered
    /// `opaque_chunks` for `stream_id` into live `nodes`/`edges` (deleting the redundant
    /// `opaque_chunks` rows to restore single-copy storage).
    pub fn unlock_stream(&mut self, stream_id: &str, stream_key: &StreamKey) -> Result<usize> {
        let ident = self.get_identity(stream_id)?;
        self.put_keyring(stream_id, None, Some(stream_key), None)?;

        let mut stmt = self.conn.prepare(
            "SELECT oc.chunk_index, sc.seq_start, sc.seq_end, oc.wire_bytes
             FROM opaque_chunks oc
             JOIN stream_chunks sc ON sc.identity_id = oc.identity_id AND sc.chunk_index = oc.chunk_index
             WHERE oc.identity_id = ?1
             ORDER BY oc.chunk_index ASC",
        )?;
        let rows = stmt.query_map(params![ident.id], |r| {
            Ok((
                r.get::<_, i64>(0)? as u64,
                r.get::<_, i64>(1)? as u64,
                r.get::<_, i64>(2)? as u64,
                r.get::<_, Vec<u8>>(3)?,
            ))
        })?;

        let mut pending = Vec::new();
        for row in rows {
            pending.push(row?);
        }
        drop(stmt);

        if pending.is_empty() {
            return Ok(0);
        }

        let mut decoded_batches = Vec::with_capacity(pending.len());
        for (chunk_index, seq_start, seq_end, wire_bytes) in &pending {
            let plaintext = decrypt_chunk(
                stream_key,
                stream_id,
                *chunk_index,
                *seq_start,
                *seq_end,
                wire_bytes,
            )?;
            let events = decode_chunk_events(&plaintext)?;
            let expected_count = seq_end.saturating_sub(*seq_start);
            if events.len() as u64 != expected_count {
                return Err(StoreError::InvalidData(format!(
                    "opaque chunk {chunk_index} event count {} != seq range {expected_count}",
                    events.len()
                )));
            }
            decoded_batches.push((*chunk_index, *seq_start, events));
        }

        let count = decoded_batches.len();
        let mut touched_node_types = Vec::new();
        let mut touched_relations = Vec::new();
        let mut has_tombstone = false;
        let prev_frontier = self.commit_frontier()?;
        let mut max_commit_seq = prev_frontier;
        let tx = self.conn.transaction()?;
        for (chunk_index, seq_start, events) in decoded_batches {
            Self::collect_event_commit_meta(
                &ident.kind,
                events.iter(),
                &mut touched_node_types,
                &mut touched_relations,
                &mut has_tombstone,
            );
            for (offset, ev) in events.iter().enumerate() {
                let expected_seq = seq_start + offset as u64;
                if ev.seq() != expected_seq {
                    return Err(StoreError::SequenceMismatch {
                        stream_id: stream_id.to_string(),
                        expected: expected_seq,
                        actual: ev.seq(),
                    });
                }
                match ev {
                    StreamEvent::Node {
                        seq,
                        op,
                        id,
                        node_type,
                        name,
                        properties,
                        timestamp,
                    } => {
                        let cs = Self::insert_node_event_tx(
                            &tx, ident.id, *seq, *op, id, node_type, name, properties, *timestamp,
                        )?;
                        max_commit_seq = max_commit_seq.max(cs);
                    }
                    StreamEvent::Edge {
                        seq,
                        op,
                        edge_id,
                        source_id,
                        relation,
                        target_id,
                        properties,
                        timestamp,
                    } => {
                        let cs = Self::insert_edge_event_tx(
                            &tx, ident.id, *seq, *op, edge_id, source_id, relation, target_id,
                            properties, *timestamp,
                        )?;
                        max_commit_seq = max_commit_seq.max(cs);
                    }
                }
            }
            tx.execute(
                "DELETE FROM opaque_chunks WHERE identity_id = ?1 AND chunk_index = ?2",
                params![ident.id, chunk_index as i64],
            )?;
        }
        tx.execute(
            "UPDATE identities
             SET kind = CASE WHEN kind = 'opaque' THEN 'stream' ELSE kind END,
                 updated_at = unixepoch()
             WHERE id = ?1",
            params![ident.id],
        )?;
        tx.commit()?;
        if count > 0 {
            self.emit_commit(CommitNotice {
                prev_frontier,
                new_frontier: max_commit_seq,
                touched_streams: vec![stream_id.to_string()],
                touched_node_types,
                touched_relations,
                has_tombstone,
            });
        }
        Ok(count)
    }

    fn validate_root_node_syntax(op: EventOp, node_type: &str, canon_props: &str) -> Result<()> {
        if op == EventOp::Tombstone {
            return Ok(());
        }
        let val: Value = serde_json::from_str(canon_props)?;
        let decode_32_field = |fields: &[&str], ctx: &str| -> Result<[u8; 32]> {
            for &field in fields {
                if let Some(s) = val.get(field).and_then(|v| v.as_str()) {
                    return decode_digest_32(s);
                }
            }
            Err(StoreError::InvalidData(format!(
                "{ctx} missing 32-byte digest field ({})",
                fields.join(" or ")
            )))
        };

        match node_type {
            "SubverseIdentity"
            | "SubverseStream"
            | "Person"
            | "Organization"
            | "EmailAddress"
            | "PhoneNumber"
            | "AreaCode"
            | "CountryCode"
            | "PostalAddress"
            | "Street"
            | "Neighborhood"
            | "PostalCode"
            | "City"
            | "StateOrProvince"
            | "Country"
            | "MatrixAddress"
            | "WhatsAppAddress"
            | "DomainName"
            | "WebPage"
            | "Service" => Ok(()),
            "LockScript" => {
                let _ = decode_32_field(&["script_hash"], "LockScript")?;
                let edn = val
                    .get("script_edn")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| StoreError::InvalidData("LockScript missing 'script_edn'".into()))?;
                if edn.is_empty() {
                    return Err(StoreError::InvalidData("LockScript 'script_edn' cannot be empty".into()));
                }
                Ok(())
            }
            "DelegatedKey" => {
                let _ = decode_32_field(&["key_hash"], "DelegatedKey")?;
                Ok(())
            }
            "DiffieHellmanKey" => {
                let _ = decode_32_field(&["pubkey", "pubkey_b64", "pubkey_hex"], "DiffieHellmanKey")?;
                Ok(())
            }
            "KeyRevocation" => {
                let kind = val
                    .get("revocation_kind")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| StoreError::InvalidData("KeyRevocation missing 'revocation_kind'".into()))?;
                match kind {
                    "child" => {
                        let _ = decode_32_field(&["target_hash"], "KeyRevocation")?;
                        Ok(())
                    }
                    "self" => Ok(()),
                    other => Err(StoreError::InvalidData(format!(
                        "invalid KeyRevocation revocation_kind '{other}' (expected 'child' or 'self')"
                    ))),
                }
            }
            "RootOp" => {
                let root_op = val
                    .get("op")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| StoreError::InvalidData("RootOp missing 'op' field".into()))?;
                match root_op {
                    "assign" | "revoke" => {
                        let _ = decode_32_field(&["child", "child_b64", "child_hex"], "RootOp")?;
                        Ok(())
                    }
                    "revoke-self" => Ok(()),
                    other => Err(StoreError::InvalidData(format!(
                        "invalid RootOp '{other}': expected assign, revoke, or revoke-self"
                    ))),
                }
            }
            other => Err(StoreError::InvalidData(format!(
                "root stream does not permit arbitrary node type '{other}' (must conform to subverse_public or contact schemas)"
            ))),
        }
    }

    fn load_target_chain_conn(
        conn: &Connection,
        root_id: &[u8; 32],
        target: &[u8; 32],
    ) -> Result<Option<Vec<[u8; 32]>>> {
        let row_opt: Option<(Option<Vec<u8>>, Option<Vec<u8>>)> = conn
            .query_row(
                "SELECT chain_blob, parent_hash FROM root_assignments WHERE root_id = ?1 AND child_hash = ?2",
                params![root_id.as_slice(), target.as_slice()],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let Some((chain_opt, _)) = row_opt else {
            return Ok(None);
        };
        if let Some(cb) = chain_opt {
            if let Ok(c) = decode_proof_blob(&cb) {
                if !c.is_empty() {
                    return Ok(Some(c));
                }
            }
        }
        // Fallback if `chain_blob` wasn't stored: walk `parent_hash` up to `root_id`
        let mut rev = vec![*target];
        let mut cursor = *target;
        for _ in 0..16 {
            let p_opt: Option<Option<Vec<u8>>> = conn
                .query_row(
                    "SELECT parent_hash FROM root_assignments WHERE root_id = ?1 AND child_hash = ?2",
                    params![root_id.as_slice(), cursor.as_slice()],
                    |r| r.get(0),
                )
                .optional()?;
            let Some(Some(p_vec)) = p_opt else {
                break;
            };
            let Ok(p_arr): std::result::Result<[u8; 32], _> = p_vec.try_into() else {
                break;
            };
            if rev.contains(&p_arr) {
                break;
            }
            rev.push(p_arr);
            cursor = p_arr;
        }
        if !rev.contains(root_id) {
            rev.push(*root_id);
        }
        rev.reverse();
        Ok(Some(rev))
    }

    /// Checks whether a signer (`revoker_trace`, `signer_hash`) is authorized to issue a
    /// revocation of `revocation_kind` (`"self"` | `"child"`) against `target_opt` by comparing
    /// positions in the runtime `authenticate` trace (`target_index >= signer_index`!).
    pub fn can_signer_revoke(
        &self,
        root_id: &[u8; 32],
        revoker_trace: &[[u8; 32]],
        signer_hash: Option<&[u8; 32]>,
        revocation_kind: &str,
        target_opt: Option<&[u8; 32]>,
    ) -> Result<bool> {
        Self::can_signer_revoke_conn(
            &self.conn,
            root_id,
            revoker_trace,
            signer_hash,
            revocation_kind,
            target_opt,
        )
    }

    fn can_signer_revoke_conn(
        conn: &Connection,
        root_id: &[u8; 32],
        revoker_trace: &[[u8; 32]],
        signer_hash: Option<&[u8; 32]>,
        revocation_kind: &str,
        target_opt: Option<&[u8; 32]>,
    ) -> Result<bool> {
        let eff_signer = match signer_hash.or_else(|| revoker_trace.last()) {
            Some(s) => s,
            None => return Ok(false),
        };
        let is_direct_root = eff_signer == root_id;

        if revocation_kind == "self" {
            return Ok(is_direct_root);
        }

        let Some(target) = target_opt else {
            return Ok(false);
        };
        if target == root_id {
            return Ok(false);
        }

        // Direct Cold Root (0 delegation hops) can revoke any child key even without public registration.
        if is_direct_root {
            return Ok(true);
        }

        // A delegated device may always self-revoke itself without public registration.
        if eff_signer == target {
            return Ok(true);
        }

        // Otherwise, a delegated signer can ONLY revoke a target explicitly registered as its descendant.
        let Some(target_chain) = Self::load_target_chain_conn(conn, root_id, target)? else {
            return Ok(false);
        };
        let (Some(signer_idx), Some(target_idx)) = (
            target_chain.iter().position(|h| h == eff_signer),
            target_chain.iter().position(|h| h == target),
        ) else {
            return Ok(false);
        };
        Ok(target_idx >= signer_idx)
    }

    #[allow(clippy::too_many_arguments)]
    fn apply_root_chunk_events_tx(
        tx: &rusqlite::Transaction<'_>,
        root_pubkey: &[u8],
        stream_id: &str,
        chunk_tree_size: u64,
        chunk_trace: &[[u8; 32]],
        signer_hash: Option<&[u8; 32]>,
        events: &[StreamEvent],
    ) -> Result<()> {
        let root_id: [u8; 32] = root_pubkey
            .try_into()
            .map_err(|_| StoreError::InvalidKey("corrupt 32-byte root pubkey".into()))?;
        let is_own_public_stream: bool = tx
            .query_row(
                "SELECT 1 FROM stream_keyring WHERE stream_id = ?1 AND (signing_secret IS NOT NULL OR signer_prog IS NOT NULL) LIMIT 1",
                params![stream_id],
                |_| Ok(()),
            )
            .optional()?
            .is_some();

        let eff_signer = signer_hash.or_else(|| chunk_trace.last());
        let build_child_chain_blob = |child: &[u8; 32]| -> Vec<u8> {
            let mut chain = if chunk_trace.is_empty() {
                vec![root_id]
            } else if let Some(s) = eff_signer {
                if let Some(pos) = chunk_trace.iter().position(|h| h == s) {
                    chunk_trace[..=pos].to_vec()
                } else {
                    chunk_trace.to_vec()
                }
            } else {
                chunk_trace.to_vec()
            };
            if !chain.contains(child) {
                chain.push(*child);
            }
            encode_proof_blob(&chain)
        };

        for ev in events {
            let StreamEvent::Node {
                seq,
                op,
                node_type,
                properties,
                ..
            } = ev
            else {
                continue;
            };
            if *op == EventOp::Tombstone {
                continue;
            }
            let val: Value = serde_json::from_str(properties)?;
            let decode_32_field = |fields: &[&str], ctx: &str| -> Result<[u8; 32]> {
                for &field in fields {
                    if let Some(s) = val.get(field).and_then(|v| v.as_str()) {
                        return decode_digest_32(s);
                    }
                }
                Err(StoreError::InvalidData(format!(
                    "{ctx} missing 32-byte digest field ({})",
                    fields.join(" or ")
                )))
            };

            let apply_checkpoints = |tx: &rusqlite::Transaction<'_>| -> Result<()> {
                if let Some(cps) = val.get("checkpoints").and_then(|v| v.as_array()) {
                    for cp in cps {
                        let sid = cp
                            .get("stream")
                            .and_then(|v| v.as_str())
                            .ok_or_else(|| StoreError::InvalidData("checkpoint missing 'stream'".into()))?;
                        let ts = cp
                            .get("tree_size")
                            .and_then(|v| v.as_u64())
                            .ok_or_else(|| StoreError::InvalidData("checkpoint missing 'tree_size'".into()))?;
                        let rh_str = cp
                            .get("root_hash")
                            .or_else(|| cp.get("root_hash_b64"))
                            .or_else(|| cp.get("root_hash_hex"))
                            .and_then(|v| v.as_str())
                            .ok_or_else(|| StoreError::InvalidData("checkpoint missing 'root_hash'".into()))?;
                        let rh = decode_digest_32(rh_str)?;
                        tx.execute(
                            "INSERT OR IGNORE INTO revocation_checkpoints (root_id, stream_id, tree_size, root_hash)
                             VALUES (?1, ?2, ?3, ?4)",
                            params![root_id.as_slice(), sid, ts as i64, rh.as_slice()],
                        )?;
                        let target_ident: Option<i64> = tx
                            .query_row(
                                "SELECT id FROM identities WHERE identifier = ?1",
                                params![sid],
                                |r| r.get(0),
                            )
                            .optional()?;
                        if let Some(tid) = target_ident {
                            if ts > 0 {
                                tx.execute(
                                    "INSERT OR IGNORE INTO stream_heads (identity_id, tree_size, seq_end, root_hash, timestamp, signature)
                                     VALUES (?1, ?2, 0, ?3, 0, X'')",
                                    params![tid, ts as i64, rh.as_slice()],
                                )?;
                            }
                            tx.execute(
                                "UPDATE identities
                                 SET frozen_tree_size = COALESCE(frozen_tree_size, ?1),
                                     tree_size = MAX(tree_size, ?1),
                                     root_hash = COALESCE(root_hash, ?2),
                                     updated_at = unixepoch()
                                 WHERE id = ?3",
                                params![ts as i64, rh.as_slice(), tid],
                            )?;
                        }
                    }
                }
                Ok(())
            };

            let parent_slice: Option<&[u8]> = eff_signer
                .filter(|s| *s != &root_id)
                .map(|h| h.as_slice());

            match node_type.as_str() {
                "LockScript" => {
                    let sh = decode_32_field(&["script_hash"], "LockScript")?;
                    if let Some(edn) = val.get("script_edn").and_then(|v| v.as_str()) {
                        tx.execute(
                            "INSERT INTO lock_scripts (script_hash, script_edn, updated_at)
                             VALUES (?1, ?2, unixepoch())
                             ON CONFLICT(script_hash) DO UPDATE SET
                                 script_edn = excluded.script_edn,
                                 updated_at = unixepoch()",
                            params![sh.as_slice(), edn],
                        )?;
                    }
                }
                "DelegatedKey" => {
                    let child = decode_32_field(&["key_hash"], "DelegatedKey")?;
                    let label = val
                        .get("label")
                        .and_then(|v| v.as_str())
                        .unwrap_or_default();
                    let explicit_parent = val
                        .get("parent_hash")
                        .and_then(|v| v.as_str())
                        .and_then(|s| decode_digest_32(s).ok());
                    let eff_parent = explicit_parent
                        .as_ref()
                        .map(|a| a.as_slice())
                        .or(parent_slice);
                    let mut cblob = build_child_chain_blob(&child);
                    if let Some(ep) = explicit_parent {
                        if let Ok(Some(mut pchain)) = Self::load_target_chain_conn(tx, &root_id, &ep) {
                            if !pchain.contains(&child) {
                                pchain.push(child);
                            }
                            cblob = encode_proof_blob(&pchain);
                        }
                    }
                    tx.execute(
                        "INSERT INTO root_assignments (root_id, child_hash, parent_hash, chain_blob, seq, label, updated_at)
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, unixepoch())
                         ON CONFLICT(root_id, child_hash) DO UPDATE SET
                             seq = excluded.seq,
                             label = excluded.label,
                             parent_hash = excluded.parent_hash,
                             chain_blob = COALESCE(excluded.chain_blob, root_assignments.chain_blob),
                             updated_at = unixepoch()",
                        params![root_id.as_slice(), child.as_slice(), eff_parent, cblob.as_slice(), *seq as i64, label],
                    )?;
                }
                "DiffieHellmanKey" => {
                    let dh_pub = decode_32_field(&["pubkey", "pubkey_b64", "pubkey_hex"], "DiffieHellmanKey")?;
                    let label = val
                        .get("label")
                        .and_then(|v| v.as_str())
                        .unwrap_or("dh-x25519");
                    let cblob = build_child_chain_blob(&dh_pub);
                    tx.execute(
                        "INSERT INTO root_assignments (root_id, child_hash, parent_hash, chain_blob, seq, label, updated_at)
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6, unixepoch())
                         ON CONFLICT(root_id, child_hash) DO UPDATE SET
                             seq = excluded.seq,
                             label = excluded.label,
                             chain_blob = COALESCE(excluded.chain_blob, root_assignments.chain_blob),
                             updated_at = unixepoch()",
                        params![root_id.as_slice(), dh_pub.as_slice(), parent_slice, cblob.as_slice(), *seq as i64, label],
                    )?;
                }
                "KeyRevocation" => {
                    let kind = val
                        .get("revocation_kind")
                        .and_then(|v| v.as_str())
                        .unwrap_or_default();
                    let reason = val
                        .get("reason")
                        .and_then(|v| v.as_str())
                        .unwrap_or_default();
                    match kind {
                        "child" => {
                            let target = decode_32_field(&["target_hash"], "KeyRevocation")?;
                            if !Self::can_signer_revoke_conn(
                                tx,
                                &root_id,
                                chunk_trace,
                                eff_signer,
                                "child",
                                Some(&target),
                            )? {
                                if is_own_public_stream {
                                    eprintln!(
                                        "⚠️ Subverse warning: ignored unauthorized KeyRevocation for {} on own public stream '{stream_id}' (target_index < signer_index in authenticate trace)",
                                        encode_b64(&target)
                                    );
                                }
                                continue;
                            }
                            tx.execute(
                                "INSERT OR IGNORE INTO revoked_keys (root_id, child_hash, revoked_at_seq, revoked_at_root_tree_size, reason, updated_at)
                                 VALUES (?1, ?2, ?3, ?4, ?5, unixepoch())",
                                params![
                                    root_id.as_slice(),
                                    target.as_slice(),
                                    *seq as i64,
                                    chunk_tree_size as i64,
                                    reason
                                ],
                            )?;
                            apply_checkpoints(tx)?;
                        }
                        "self" => {
                            if !Self::can_signer_revoke_conn(
                                tx,
                                &root_id,
                                chunk_trace,
                                eff_signer,
                                "self",
                                None,
                            )? {
                                if is_own_public_stream {
                                    eprintln!(
                                        "⚠️ Subverse warning: ignored unauthorized self-revocation on own public stream '{stream_id}' (target_index < signer_index in authenticate trace)"
                                    );
                                }
                                continue;
                            }
                            let eff_reason = if reason.is_empty() { "self-revoked" } else { reason };
                            tx.execute(
                                "INSERT OR IGNORE INTO dead_identities (root_id, reason, created_at)
                                 VALUES (?1, ?2, unixepoch())",
                                params![root_id.as_slice(), eff_reason],
                            )?;
                            apply_checkpoints(tx)?;
                        }
                        _ => {}
                    }
                }
                "RootOp" => {
                    let root_op = val.get("op").and_then(|v| v.as_str()).unwrap_or_default();
                    let reason = val
                        .get("reason")
                        .and_then(|v| v.as_str())
                        .unwrap_or_default();
                    match root_op {
                        "assign" => {
                            let child = decode_32_field(&["child", "child_b64", "child_hex"], "RootOp 'assign'")?;
                            let label = val
                                .get("label")
                                .and_then(|v| v.as_str())
                                .unwrap_or_default();
                            let cblob = build_child_chain_blob(&child);
                            tx.execute(
                                "INSERT INTO root_assignments (root_id, child_hash, parent_hash, chain_blob, seq, label, updated_at)
                                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, unixepoch())
                                 ON CONFLICT(root_id, child_hash) DO UPDATE SET
                                     seq = excluded.seq,
                                     label = excluded.label,
                                     chain_blob = COALESCE(excluded.chain_blob, root_assignments.chain_blob),
                                     updated_at = unixepoch()",
                                params![root_id.as_slice(), child.as_slice(), parent_slice, cblob.as_slice(), *seq as i64, label],
                            )?;
                        }
                        "revoke" => {
                            let child = decode_32_field(&["child", "child_b64", "child_hex"], "RootOp 'revoke'")?;
                            if !Self::can_signer_revoke_conn(
                                tx,
                                &root_id,
                                chunk_trace,
                                eff_signer,
                                "child",
                                Some(&child),
                            )? {
                                if is_own_public_stream {
                                    eprintln!(
                                        "⚠️ Subverse warning: ignored unauthorized RootOp revoke for {} on own public stream '{stream_id}'",
                                        encode_b64(&child)
                                    );
                                }
                                continue;
                            }
                            tx.execute(
                                "INSERT OR IGNORE INTO revoked_keys (root_id, child_hash, revoked_at_seq, revoked_at_root_tree_size, reason, updated_at)
                                 VALUES (?1, ?2, ?3, ?4, ?5, unixepoch())",
                                params![
                                    root_id.as_slice(),
                                    child.as_slice(),
                                    *seq as i64,
                                    chunk_tree_size as i64,
                                    reason
                                ],
                            )?;
                            apply_checkpoints(tx)?;
                        }
                        "revoke-self" => {
                            if !Self::can_signer_revoke_conn(
                                tx,
                                &root_id,
                                chunk_trace,
                                eff_signer,
                                "self",
                                None,
                            )? {
                                if is_own_public_stream {
                                    eprintln!(
                                        "⚠️ Subverse warning: ignored unauthorized RootOp revoke-self on own public stream '{stream_id}'"
                                    );
                                }
                                continue;
                            }
                            let eff_reason = if reason.is_empty() { "self-revoked" } else { reason };
                            tx.execute(
                                "INSERT OR IGNORE INTO dead_identities (root_id, reason, created_at)
                                 VALUES (?1, ?2, unixepoch())",
                                params![root_id.as_slice(), eff_reason],
                            )?;
                        }
                        _ => {}
                    }
                }
                _ => {}
            }
        }
        Ok(())
    }

    /// Stores a content-addressed `LockScript` preimage (`script_hash -> script_edn`) in the local cache.
    pub fn put_lock_script(&self, script_hash: &[u8; 32], script_edn: &str) -> Result<()> {
        self.conn.execute(
            "INSERT INTO lock_scripts (script_hash, script_edn, updated_at)
             VALUES (?1, ?2, unixepoch())
             ON CONFLICT(script_hash) DO UPDATE SET
                 script_edn = excluded.script_edn,
                 updated_at = unixepoch()",
            params![script_hash.as_slice(), script_edn],
        )?;
        Ok(())
    }

    /// Looks up a cached `LockScript` preimage by its 32-byte SHA-256 `script_hash`.
    pub fn get_lock_script(&self, script_hash: &[u8; 32]) -> Result<Option<String>> {
        self.conn
            .query_row(
                "SELECT script_edn FROM lock_scripts WHERE script_hash = ?1",
                params![script_hash.as_slice()],
                |r| r.get(0),
            )
            .optional()
            .map_err(Into::into)
    }

    /// Permanently (monotonically) marks a 32-byte `root_id` dead in the local cache.
    pub fn mark_identity_dead(&self, root_id: &[u8; 32], reason: &str) -> Result<()> {
        let changed = self.conn.execute(
            "INSERT OR IGNORE INTO dead_identities (root_id, reason, created_at)
             VALUES (?1, ?2, unixepoch())",
            params![root_id.as_slice(), reason],
        )?;
        if changed > 0 {
            let new_frontier: i64 = self.conn.query_row(
                "UPDATE commit_clock SET seq = seq + 1 WHERE id = 1 RETURNING seq",
                [],
                |r| r.get(0),
            )?;
            let new_f = new_frontier as u64;
            self.emit_commit(CommitNotice {
                prev_frontier: new_f.saturating_sub(1),
                new_frontier: new_f,
                touched_streams: Vec::new(),
                touched_node_types: Vec::new(),
                touched_relations: Vec::new(),
                has_tombstone: true,
            });
        }
        Ok(())
    }

    /// Returns `Some(reason)` if `root_id` has been permanently marked dead (`revoke-self` or root fork).
    pub fn dead_identity_reason(&self, root_id: &[u8; 32]) -> Result<Option<String>> {
        self.conn
            .query_row(
                "SELECT reason FROM dead_identities WHERE root_id = ?1",
                params![root_id.as_slice()],
                |r| r.get(0),
            )
            .optional()
            .map_err(Into::into)
    }

    /// Returns true if `child_hash` has been revoked by `root_id`.
    pub fn is_key_revoked(&self, root_id: &[u8; 32], child_hash: &[u8; 32]) -> Result<bool> {
        Ok(self
            .conn
            .query_row(
                "SELECT 1 FROM revoked_keys WHERE root_id = ?1 AND child_hash = ?2 LIMIT 1",
                params![root_id.as_slice(), child_hash.as_slice()],
                |_| Ok(()),
            )
            .optional()?
            .is_some())
    }

    fn is_key_revoked_for_head(
        &self,
        root_id: &[u8; 32],
        child_hash: &[u8; 32],
        is_root_stream: bool,
        head_tree_size: u64,
    ) -> Result<bool> {
        let row: Option<Option<i64>> = self
            .conn
            .query_row(
                "SELECT revoked_at_root_tree_size FROM revoked_keys WHERE root_id = ?1 AND child_hash = ?2 LIMIT 1",
                params![root_id.as_slice(), child_hash.as_slice()],
                |r| r.get(0),
            )
            .optional()?;
        let Some(rev_ts_opt) = row else {
            return Ok(false);
        };
        if is_root_stream {
            if let Some(rev_ts) = rev_ts_opt {
                if head_tree_size <= rev_ts as u64 {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }

    /// Looks up a root-published revocation checkpoint `(tree_size, root_hash)` for `(root_id, stream_id)`.
    pub fn get_revocation_checkpoint(
        &self,
        root_id: &[u8; 32],
        stream_id: &str,
    ) -> Result<Option<(u64, Hash)>> {
        let row: Option<(i64, Vec<u8>)> = self
            .conn
            .query_row(
                "SELECT tree_size, root_hash FROM revocation_checkpoints WHERE root_id = ?1 AND stream_id = ?2",
                params![root_id.as_slice(), stream_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        let Some((ts, rh_vec)) = row else {
            return Ok(None);
        };
        let rh: Hash = rh_vec
            .try_into()
            .map_err(|_| StoreError::InvalidData("corrupt root_hash in revocation_checkpoints".into()))?;
        Ok(Some((ts as u64, rh)))
    }

    /// Returns the cached root identity lifecycle status (`dead`, `assigned_children`, `revoked_children`).
    pub fn identity_status(&self, root_id: &[u8; 32]) -> Result<IdentityStatus> {
        let dead_reason = self.dead_identity_reason(root_id)?;
        let mut assigned_children = Vec::new();
        {
            let mut stmt = self.conn.prepare(
                "SELECT child_hash, label FROM root_assignments WHERE root_id = ?1 ORDER BY seq ASC",
            )?;
            let rows = stmt.query_map(params![root_id.as_slice()], |r| {
                Ok((r.get::<_, Vec<u8>>(0)?, r.get::<_, String>(1)?))
            })?;
            for row in rows {
                let (b, label) = row?;
                if let Ok(arr) = b.try_into() {
                    assigned_children.push((arr, label));
                }
            }
        }
        let mut revoked_children = Vec::new();
        {
            let mut stmt = self.conn.prepare(
                "SELECT child_hash, reason FROM revoked_keys WHERE root_id = ?1 ORDER BY revoked_at_seq ASC",
            )?;
            let rows = stmt.query_map(params![root_id.as_slice()], |r| {
                Ok((r.get::<_, Vec<u8>>(0)?, r.get::<_, String>(1)?))
            })?;
            for row in rows {
                let (b, reason) = row?;
                if let Ok(arr) = b.try_into() {
                    revoked_children.push((arr, reason));
                }
            }
        }
        Ok(IdentityStatus {
            root_id: *root_id,
            is_dead: dead_reason.is_some(),
            dead_reason,
            assigned_children,
            revoked_children,
        })
    }

    /// Freezes/revokes `stream_id` at a root-authorized final checkpoint `(final_tree_size, final_root_hash)`.
    /// Late-joining peers can still safely download and verify pre-compromise chunks `0..final_tree_size`
    /// against `final_root_hash`, while any `StreamHead` with `tree_size > final_tree_size` is rejected.
    pub fn freeze_stream(
        &mut self,
        stream_id: &str,
        final_tree_size: u64,
        final_root_hash: &Hash,
        timestamp: i64,
    ) -> Result<()> {
        let ident = self.get_identity(stream_id)?;
        let existing_root: Option<Vec<u8>> = self
            .conn
            .query_row(
                "SELECT root_hash FROM stream_heads WHERE identity_id = ?1 AND tree_size = ?2",
                params![ident.id, final_tree_size as i64],
                |r| r.get(0),
            )
            .optional()?;
        if let Some(existing) = existing_root {
            if existing.as_slice() != final_root_hash.as_slice() {
                return Err(StoreError::ForkDetected {
                    stream_id: stream_id.to_string(),
                    reason: format!(
                        "freeze checkpoint root mismatch at tree_size {final_tree_size}"
                    ),
                });
            }
        }

        let tx = self.conn.transaction()?;
        if final_tree_size > 0 {
            tx.execute(
                "INSERT OR IGNORE INTO stream_heads (identity_id, tree_size, seq_end, root_hash, timestamp, signature)
                 VALUES (?1, ?2, 0, ?3, ?4, X'')",
                params![
                    ident.id,
                    final_tree_size as i64,
                    final_root_hash.as_slice(),
                    timestamp
                ],
            )?;
        }
        let next_tree_size = ident.tree_size.max(final_tree_size);
        let root_to_set = if ident.tree_size <= final_tree_size {
            final_root_hash.as_slice()
        } else {
            ident
                .root_hash
                .as_ref()
                .map(|h| h.as_slice())
                .unwrap_or(final_root_hash.as_slice())
        };
        tx.execute(
            "UPDATE identities
             SET frozen_tree_size = ?1, tree_size = ?2, root_hash = ?3, updated_at = unixepoch()
             WHERE id = ?4",
            params![
                final_tree_size as i64,
                next_tree_size as i64,
                root_to_set,
                ident.id
            ],
        )?;
        tx.commit()?;
        Ok(())
    }

    /// Lists all sealed chunk indices currently stored locally for `stream_id`.
    pub fn have_chunk_indices(&self, stream_id: &str) -> Result<Vec<u64>> {
        let ident = self.get_identity(stream_id)?;
        let mut stmt = self.conn.prepare(
            "SELECT chunk_index FROM stream_chunks WHERE identity_id = ?1 ORDER BY chunk_index ASC",
        )?;
        let rows = stmt.query_map(params![ident.id], |r| Ok(r.get::<_, i64>(0)? as u64))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// Lists chunk indices in `0..tree_size` not yet downloaded for `stream_id`.
    pub fn missing_chunk_indices(&self, stream_id: &str) -> Result<Vec<u64>> {
        let ident = self.get_identity(stream_id)?;
        let have: std::collections::HashSet<u64> =
            self.have_chunk_indices(stream_id)?.into_iter().collect();
        Ok((0..ident.tree_size).filter(|i| !have.contains(i)).collect())
    }

    /// Returns the exclusive sequence upper bound `frontier` such that all events `0..frontier`
    /// are decrypted and materialized in `nodes`/`edges` without gaps.
    pub fn contiguous_readable_seq(&self, stream_id: &str) -> Result<u64> {
        let ident = self.get_identity(stream_id)?;
        let mut stmt = self.conn.prepare(
            "SELECT sc.chunk_index, sc.seq_start, sc.seq_end,
                    EXISTS(SELECT 1 FROM opaque_chunks oc WHERE oc.identity_id = sc.identity_id AND oc.chunk_index = sc.chunk_index) AS is_opaque
             FROM stream_chunks sc
             WHERE sc.identity_id = ?1
             ORDER BY sc.chunk_index ASC",
        )?;
        let rows = stmt.query_map(params![ident.id], |r| {
            Ok((
                r.get::<_, i64>(0)? as u64,
                r.get::<_, i64>(1)? as u64,
                r.get::<_, i64>(2)? as u64,
                r.get::<_, i64>(3)? != 0,
            ))
        })?;

        let mut expected_chunk = 0u64;
        let mut frontier = 0u64;
        for row in rows {
            let (cidx, seq_start, seq_end, is_opaque) = row?;
            if cidx != expected_chunk || is_opaque || seq_start != frontier {
                return Ok(frontier);
            }
            frontier = seq_end;
            expected_chunk += 1;
        }

        // Include locally appended unsealed tail if contiguous with `sealed_seq`.
        if frontier == ident.sealed_seq && ident.next_seq > ident.sealed_seq {
            let tail_count: i64 = self.conn.query_row(
                "SELECT (SELECT COUNT(*) FROM nodes WHERE identity_id = ?1 AND seq >= ?2 AND seq < ?3)
                      + (SELECT COUNT(*) FROM edges WHERE identity_id = ?1 AND seq >= ?2 AND seq < ?3)",
                params![ident.id, ident.sealed_seq as i64, ident.next_seq as i64],
                |r| r.get(0),
            )?;
            if tail_count as u64 == ident.next_seq - ident.sealed_seq {
                frontier = ident.next_seq;
            }
        }
        Ok(frontier)
    }

    /// Reads canonical `StreamEvent`s in `[seq_start, seq_end)` in ascending `seq` order.
    pub fn read_events(
        &self,
        stream_id: &str,
        seq_start: u64,
        seq_end: u64,
    ) -> Result<Vec<StreamEvent>> {
        if seq_end <= seq_start {
            return Ok(Vec::new());
        }
        let ident = self.get_identity(stream_id)?;
        Self::load_events_range(&self.conn, ident.id, seq_start, seq_end)
    }

    /// Returns the global monotonic `commit_seq` frontier across both `nodes` and `edges`.
    pub fn commit_frontier(&self) -> Result<u64> {
        let seq: i64 = self.conn.query_row(
            "SELECT COALESCE(seq, 0) FROM commit_clock WHERE id = 1",
            [],
            |r| r.get(0),
        )?;
        Ok(seq as u64)
    }

    /// Marks whether `stream_id` should be continuously synced/followed across peer restarts.
    pub fn set_stream_followed(&self, stream_id: &str, followed: bool, share: bool) -> Result<()> {
        let changed = self.conn.execute(
            "UPDATE identities
             SET followed = ?1,
                 follow_share = CASE WHEN ?1 = 0 THEN 0 ELSE ?2 END,
                 updated_at = unixepoch()
             WHERE identifier = ?3",
            params![
                if followed { 1 } else { 0 },
                if share { 1 } else { 0 },
                stream_id
            ],
        )?;
        if changed == 0 {
            return Err(StoreError::StreamNotFound(stream_id.to_string()));
        }
        Ok(())
    }

    /// Lists all streams marked `followed != 0` along with their `follow_share` flag.
    pub fn list_followed_streams(&self) -> Result<Vec<(String, bool)>> {
        let mut stmt = self.conn.prepare(
            "SELECT identifier, follow_share != 0 FROM identities WHERE followed != 0 ORDER BY id ASC",
        )?;
        let rows = stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, bool>(1)?)))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// Gets the persisted read cursor `next_seq` for `(consumer_id, stream_id)` (defaults to `0`).
    pub fn get_cursor(&self, consumer_id: &str, stream_id: &str) -> Result<u64> {
        let seq_opt: Option<i64> = self
            .conn
            .query_row(
                "SELECT next_seq FROM stream_cursors WHERE consumer_id = ?1 AND stream_id = ?2",
                params![consumer_id, stream_id],
                |r| r.get(0),
            )
            .optional()?;
        Ok(seq_opt.unwrap_or(0) as u64)
    }

    /// Updates the persisted read cursor `next_seq` for `(consumer_id, stream_id)`.
    pub fn set_cursor(&self, consumer_id: &str, stream_id: &str, next_seq: u64) -> Result<()> {
        self.conn.execute(
            "INSERT INTO stream_cursors (consumer_id, stream_id, next_seq, updated_at)
             VALUES (?1, ?2, ?3, unixepoch())
             ON CONFLICT(consumer_id, stream_id) DO UPDATE SET
                 next_seq = excluded.next_seq,
                 updated_at = unixepoch()",
            params![consumer_id, stream_id, next_seq as i64],
        )?;
        Ok(())
    }

    // --- Live Graph Query Helpers (over `current_nodes`, `current_edges`, `nodes_fts`) ---

    pub fn get_live_node(&self, stream_id: &str, node_id: &str) -> Result<Option<NodeRecord>> {
        let ident = self.get_identity(stream_id)?;
        let rec = self
            .conn
            .query_row(
                "SELECT seq, id, type, name, properties, timestamp
                 FROM current_nodes
                 WHERE identity_id = ?1 AND id = ?2",
                params![ident.id, node_id],
                |r| {
                    Ok(NodeRecord {
                        seq: r.get::<_, i64>(0)? as u64,
                        id: r.get(1)?,
                        node_type: r.get(2)?,
                        name: r.get(3)?,
                        properties: r.get(4)?,
                        timestamp: r.get(5)?,
                    })
                },
            )
            .optional()?;
        Ok(rec)
    }

    pub fn list_live_nodes(&self, stream_id: &str) -> Result<Vec<NodeRecord>> {
        let ident = self.get_identity(stream_id)?;
        let mut stmt = self.conn.prepare(
            "SELECT seq, id, type, name, properties, timestamp
             FROM current_nodes
             WHERE identity_id = ?1
             ORDER BY seq ASC",
        )?;
        let rows = stmt.query_map(params![ident.id], |r| {
            Ok(NodeRecord {
                seq: r.get::<_, i64>(0)? as u64,
                id: r.get(1)?,
                node_type: r.get(2)?,
                name: r.get(3)?,
                properties: r.get(4)?,
                timestamp: r.get(5)?,
            })
        })?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    pub fn list_live_edges(&self, stream_id: &str) -> Result<Vec<EdgeRecord>> {
        let ident = self.get_identity(stream_id)?;
        let mut stmt = self.conn.prepare(
            "SELECT seq, edge_id, source_id, relation, target_id, properties, timestamp
             FROM current_edges
             WHERE identity_id = ?1
             ORDER BY seq ASC",
        )?;
        let rows = stmt.query_map(params![ident.id], |r| {
            Ok(EdgeRecord {
                seq: r.get::<_, i64>(0)? as u64,
                edge_id: r.get(1)?,
                source_id: r.get(2)?,
                relation: r.get(3)?,
                target_id: r.get(4)?,
                properties: r.get(5)?,
                timestamp: r.get(6)?,
            })
        })?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    /// Grants `persona_root` visibility to `stream_id` in `persona_streams`.
    pub fn grant_persona_stream(&self, persona_root: &str, stream_id: &str) -> Result<()> {
        let p = persona_root.trim();
        let s = stream_id.trim();
        if p.is_empty() || s.is_empty() {
            return Ok(());
        }
        let Some(row_id): Option<i64> = self
            .conn
            .query_row(
                "SELECT id FROM identities WHERE identifier = ?1 LIMIT 1",
                params![s],
                |r| r.get(0),
            )
            .optional()?
        else {
            return Ok(());
        };
        self.conn.execute(
            "INSERT OR IGNORE INTO persona_streams (persona_root, stream_row_id) VALUES (?1, ?2)",
            params![p, row_id],
        )?;
        Ok(())
    }

    /// Returns true if `persona_root` already holds visibility to `stream_id` (or if `stream_id` is a static `'schema'` stream).
    pub fn persona_has_stream(&self, persona_root: &str, stream_id: &str) -> Result<bool> {
        let p = persona_root.trim();
        let s = stream_id.trim();
        if p.is_empty() || s.is_empty() {
            return Ok(false);
        }
        let hit: Option<i64> = self
            .conn
            .query_row(
                "SELECT 1 FROM identities i
                 WHERE i.identifier = ?2
                   AND (i.kind = 'schema'
                        OR EXISTS (SELECT 1 FROM persona_streams ps
                                   WHERE ps.persona_root = ?1 AND ps.stream_row_id = i.id))
                 LIMIT 1",
                params![p, s],
                |r| r.get(0),
            )
            .optional()?;
        Ok(hit.is_some())
    }

    /// Lists all stream identifiers granted to `persona_root`.
    pub fn persona_stream_ids(&self, persona_root: &str) -> Result<Vec<String>> {
        let p = persona_root.trim();
        if p.is_empty() {
            return Ok(Vec::new());
        }
        let mut stmt = self.conn.prepare(
            "SELECT i.identifier
             FROM persona_streams ps
             JOIN identities i ON i.id = ps.stream_row_id
             WHERE ps.persona_root = ?1
             ORDER BY ps.stream_row_id",
        )?;
        let rows = stmt.query_map(params![p], |r| r.get::<_, String>(0))?;
        let mut out = Vec::new();
        for r in rows {
            out.push(r?);
        }
        Ok(out)
    }

    fn escape_like_prefix(prefix: &str) -> String {
        let mut out = String::with_capacity(prefix.len() + 2);
        for ch in prefix.chars() {
            match ch {
                '\\' | '%' | '_' => {
                    out.push('\\');
                    out.push(ch);
                }
                _ => out.push(ch),
            }
        }
        out.push_str("/%");
        out
    }

    /// Registers (or returns) a local derived materialized view stream (`kind = 'view'`).
    ///
    /// - When `source_stream_id` is `Some(src)` (1:1 deterministic materialization), inherits
    ///   `pubkey`, `auth_mode`, `root_id`, and `asserter` from `src` so `trusted` queries
    ///   attribute materialized rows directly to the source stream's author.
    /// - When `source_stream_id` is `None` (multi-source weave), uses `fallback_pubkey` as
    ///   `pubkey` and `asserter`.
    pub fn ensure_view_stream(
        &self,
        view_stream_id: &str,
        source_stream_id: Option<&str>,
        fallback_pubkey: &[u8; 32],
    ) -> Result<i64> {
        let existing: Option<(i64, String)> = self
            .conn
            .query_row(
                "SELECT id, kind FROM identities WHERE identifier = ?1 LIMIT 1",
                params![view_stream_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        if let Some((id, kind)) = existing {
            if kind != "view" {
                return Err(StoreError::InvalidData(format!(
                    "stream '{view_stream_id}' already exists with kind '{kind}', expected 'view'"
                )));
            }
            return Ok(id);
        }

        let (pubkey_bytes, auth_mode, root_id_opt, asserter): (
            Vec<u8>,
            String,
            Option<Vec<u8>>,
            String,
        ) = if let Some(src) = source_stream_id {
            let row: (Vec<u8>, String, Option<Vec<u8>>, String, String) = self
                .conn
                .query_row(
                    "SELECT pubkey, auth_mode, root_id, asserter, kind FROM identities WHERE identifier = ?1 LIMIT 1",
                    params![src],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                )
                .optional()?
                .ok_or_else(|| StoreError::StreamNotFound(src.to_string()))?;
            let eff_root = if row.2.is_some() {
                row.2
            } else if row.4 == "root" {
                Some(row.0.clone())
            } else {
                None
            };
            (row.0, row.1, eff_root, row.3)
        } else {
            (
                fallback_pubkey.to_vec(),
                "ed25519".to_string(),
                None,
                encode_b64(fallback_pubkey),
            )
        };

        self.conn.execute(
            "INSERT INTO identities (identifier, kind, pubkey, auth_mode, root_id, asserter, encrypted)
             VALUES (?1, 'view', ?2, ?3, ?4, ?5, 0)",
            params![
                view_stream_id,
                pubkey_bytes,
                auth_mode,
                root_id_opt,
                asserter
            ],
        )?;
        Ok(self.conn.last_insert_rowid())
    }

    /// Loads the live entity node `target_id` and all of its owned `target_id/*` sub-nodes
    /// and outgoing edges from `view_stream_id` in two indexed queries.
    pub fn load_view_entity_tree(
        &self,
        view_stream_id: &str,
        target_id: &str,
    ) -> Result<EntityTreeSnapshot> {
        let ident = self.get_identity(view_stream_id)?;
        let like_pat = Self::escape_like_prefix(target_id);

        let mut n_stmt = self.conn.prepare(
            "SELECT seq, id, type, name, properties, timestamp
             FROM nodes
             WHERE identity_id = ?1
               AND is_latest = 1
               AND op = 'upsert'
               AND (id = ?2 OR id LIKE ?3 ESCAPE '\\')
             ORDER BY id ASC",
        )?;
        let mut nodes = Vec::new();
        for r in n_stmt.query_map(params![ident.id, target_id, like_pat], |r| {
            Ok(NodeRecord {
                seq: r.get::<_, i64>(0)? as u64,
                id: r.get(1)?,
                node_type: r.get(2)?,
                name: r.get(3)?,
                properties: r.get(4)?,
                timestamp: r.get(5)?,
            })
        })? {
            nodes.push(r?);
        }

        let mut e_stmt = self.conn.prepare(
            "SELECT seq, edge_id, source_id, relation, target_id, properties, timestamp
             FROM edges
             WHERE identity_id = ?1
               AND is_latest = 1
               AND op = 'upsert'
               AND (source_id = ?2 OR source_id LIKE ?3 ESCAPE '\\')
             ORDER BY edge_id ASC",
        )?;
        let mut edges = Vec::new();
        for r in e_stmt.query_map(params![ident.id, target_id, like_pat], |r| {
            Ok(EdgeRecord {
                seq: r.get::<_, i64>(0)? as u64,
                edge_id: r.get(1)?,
                source_id: r.get(2)?,
                relation: r.get(3)?,
                target_id: r.get(4)?,
                properties: r.get(5)?,
                timestamp: r.get(6)?,
            })
        })? {
            edges.push(r?);
        }

        Ok(EntityTreeSnapshot { nodes, edges })
    }

    /// Atomically diffs `desired_nodes` and `desired_edges` against the current live tree for
    /// `target_id` (and `target_id/*`) inside local view stream `view_stream_id`, appending only
    /// changed upserts and tombstones for removed nodes/edges.
    pub fn apply_view_entity_diff(
        &mut self,
        view_stream_id: &str,
        target_id: &str,
        desired_nodes: &[DesiredNode],
        desired_edges: &[DesiredEdge],
        timestamp: i64,
    ) -> Result<ViewDiffStats> {
        use std::collections::{BTreeSet, HashMap, HashSet};

        let prefix_start = format!("{target_id}/");
        let prefix_end = format!("{target_id}0");
        let tx = self.conn.transaction()?;
        let (ident_id, ident_kind): (i64, String) = tx
            .query_row(
                "SELECT id, kind FROM identities WHERE identifier = ?1 LIMIT 1",
                params![view_stream_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?
            .ok_or_else(|| StoreError::StreamNotFound(view_stream_id.to_string()))?;
        if ident_kind != "view" {
            return Err(StoreError::InvalidData(format!(
                "apply_view_entity_diff requires kind='view' stream, got '{ident_kind}' for '{view_stream_id}'"
            )));
        }

        // Load existing live nodes for target_id and target_id/% using B-tree index range seek
        // on uidx_nodes_latest(identity_id, id) WHERE is_latest = 1.
        let mut existing_nodes: HashMap<String, (String, String, String)> = HashMap::new();
        {
            let mut stmt = tx.prepare(
                "SELECT id, type, name, properties
                 FROM nodes
                 WHERE identity_id = ?1
                   AND is_latest = 1
                   AND op = 'upsert'
                   AND (id = ?2 OR (id >= ?3 AND id < ?4))",
            )?;
            let rows = stmt.query_map(params![ident_id, target_id, prefix_start, prefix_end], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                ))
            })?;
            for r in rows {
                let (id, ty, name, props) = r?;
                existing_nodes.insert(id, (ty, name, props));
            }
        }

        // Load existing live edges for target_id and target_id/%
        // When deleting target_id completely (`desired_nodes.is_empty()`), also include incoming
        // edges inside this view stream pointing to `target_id` so no dangling edges remain.
        let mut existing_edges: HashMap<String, (String, String, String, String)> = HashMap::new();
        {
            let sql = if desired_nodes.is_empty() {
                "SELECT edge_id, source_id, relation, target_id, properties
                 FROM edges
                 WHERE identity_id = ?1
                   AND is_latest = 1
                   AND op = 'upsert'
                   AND (source_id = ?2 OR (source_id >= ?3 AND source_id < ?4) OR target_id = ?2)"
            } else {
                "SELECT edge_id, source_id, relation, target_id, properties
                 FROM edges
                 WHERE identity_id = ?1
                   AND is_latest = 1
                   AND op = 'upsert'
                   AND (source_id = ?2 OR (source_id >= ?3 AND source_id < ?4))"
            };
            let mut stmt = tx.prepare(sql)?;
            let rows = stmt.query_map(params![ident_id, target_id, prefix_start, prefix_end], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                ))
            })?;
            for r in rows {
                let (eid, src, rel, tgt, props) = r?;
                existing_edges.insert(eid, (src, rel, tgt, props));
            }
        }

        let mut stats = ViewDiffStats::default();
        let mut first_commit_seq: Option<u64> = None;
        let mut last_commit_seq: u64 = 0;
        let mut touched_node_types: BTreeSet<String> = BTreeSet::new();
        let mut touched_relations: BTreeSet<String> = BTreeSet::new();

        // 1. Node upserts
        let mut desired_node_ids: HashSet<&str> = HashSet::with_capacity(desired_nodes.len());
        for dn in desired_nodes {
            desired_node_ids.insert(dn.id.as_str());
            let canon_props = canonical_json_string(&dn.properties)?;
            let unchanged = existing_nodes.get(&dn.id).map_or(false, |(t, n, p)| {
                t == &dn.node_type && n == &dn.name && p == &canon_props
            });
            if !unchanged {
                let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
                let cs = Self::insert_node_event_tx(
                    &tx,
                    ident_id,
                    seq,
                    EventOp::Upsert,
                    &dn.id,
                    &dn.node_type,
                    &dn.name,
                    &canon_props,
                    timestamp,
                )?;
                if first_commit_seq.is_none() {
                    first_commit_seq = Some(cs);
                }
                last_commit_seq = cs;
                if !dn.node_type.is_empty() {
                    touched_node_types.insert(dn.node_type.clone());
                }
                stats.nodes_upserted += 1;
            }
        }

        // 2. Node tombstones (deterministic order)
        let mut removed_node_ids: Vec<&String> = existing_nodes
            .keys()
            .filter(|id| !desired_node_ids.contains(id.as_str()))
            .collect();
        removed_node_ids.sort();
        for rid in removed_node_ids {
            let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
            let cs = Self::insert_node_event_tx(
                &tx,
                ident_id,
                seq,
                EventOp::Tombstone,
                rid,
                "",
                "",
                "{}",
                timestamp,
            )?;
            if first_commit_seq.is_none() {
                first_commit_seq = Some(cs);
            }
            last_commit_seq = cs;
            stats.nodes_tombstoned += 1;
        }

        // 3. Edge upserts
        let mut desired_edge_ids: HashSet<&str> = HashSet::with_capacity(desired_edges.len());
        for de in desired_edges {
            desired_edge_ids.insert(de.edge_id.as_str());
            let canon_props = canonical_json_string(&de.properties)?;
            let unchanged = existing_edges
                .get(&de.edge_id)
                .map_or(false, |(s, r, t, p)| {
                    s == &de.source_id
                        && r == &de.relation
                        && t == &de.target_id
                        && p == &canon_props
                });
            if !unchanged {
                let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
                let cs = Self::insert_edge_event_tx(
                    &tx,
                    ident_id,
                    seq,
                    EventOp::Upsert,
                    &de.edge_id,
                    &de.source_id,
                    &de.relation,
                    &de.target_id,
                    &canon_props,
                    timestamp,
                )?;
                if first_commit_seq.is_none() {
                    first_commit_seq = Some(cs);
                }
                last_commit_seq = cs;
                if !de.relation.is_empty() {
                    touched_relations.insert(de.relation.clone());
                }
                stats.edges_upserted += 1;
            }
        }

        // 4. Edge tombstones (deterministic order)
        let mut removed_edge_ids: Vec<&String> = existing_edges
            .keys()
            .filter(|eid| !desired_edge_ids.contains(eid.as_str()))
            .collect();
        removed_edge_ids.sort();
        for eid in removed_edge_ids {
            let (src, rel, tgt, _) = &existing_edges[eid];
            let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
            let cs = Self::insert_edge_event_tx(
                &tx,
                ident_id,
                seq,
                EventOp::Tombstone,
                eid,
                src,
                rel,
                tgt,
                "{}",
                timestamp,
            )?;
            if first_commit_seq.is_none() {
                first_commit_seq = Some(cs);
            }
            last_commit_seq = cs;
            stats.edges_tombstoned += 1;
        }

        tx.commit()?;

        if let Some(first_cs) = first_commit_seq {
            self.emit_commit(CommitNotice {
                prev_frontier: first_cs.saturating_sub(1),
                new_frontier: last_commit_seq,
                touched_streams: vec![view_stream_id.to_string()],
                touched_node_types: touched_node_types.into_iter().collect(),
                touched_relations: touched_relations.into_iter().collect(),
                has_tombstone: stats.nodes_tombstoned > 0 || stats.edges_tombstoned > 0,
            });
        }

        Ok(stats)
    }

    /// Batched variant of [`apply_view_entity_diff`]: reconciles multiple target entities inside
    /// a single SQLite transaction, loading existing live nodes/edges for `view_stream_id` once
    /// so importing or reconciling hundreds of OS PIM records is $O(N)$ instead of $O(N \cdot M)$.
    pub fn apply_view_entity_diffs_batch(
        &mut self,
        view_stream_id: &str,
        batch: &[(String, Vec<DesiredNode>, Vec<DesiredEdge>)],
        timestamp: i64,
    ) -> Result<ViewDiffStats> {
        use std::collections::{BTreeSet, HashMap, HashSet};

        if batch.is_empty() {
            return Ok(ViewDiffStats::default());
        }
        if batch.len() == 1 {
            let (tid, nodes, edges) = &batch[0];
            return self.apply_view_entity_diff(view_stream_id, tid, nodes, edges, timestamp);
        }

        let tx = self.conn.transaction()?;
        let (ident_id, ident_kind): (i64, String) = tx
            .query_row(
                "SELECT id, kind FROM identities WHERE identifier = ?1 LIMIT 1",
                params![view_stream_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?
            .ok_or_else(|| StoreError::StreamNotFound(view_stream_id.to_string()))?;
        if ident_kind != "view" {
            return Err(StoreError::InvalidData(format!(
                "apply_view_entity_diffs_batch requires kind='view' stream, got '{ident_kind}' for '{view_stream_id}'"
            )));
        }

        let batch_targets: HashSet<&str> = batch.iter().map(|(tid, _, _)| tid.as_str()).collect();
        let owner_for = |id: &str| -> Option<&str> {
            if let Some(&t) = batch_targets.get(id) {
                return Some(t);
            }
            if let Some((prefix, _)) = id.split_once('/') {
                if let Some(&t) = batch_targets.get(prefix) {
                    return Some(t);
                }
            }
            None
        };

        // Load all live nodes for this view stream once and bucket by target_id.
        let mut nodes_by_target: HashMap<String, HashMap<String, (String, String, String)>> =
            HashMap::new();
        {
            let mut stmt = tx.prepare(
                "SELECT id, type, name, properties
                 FROM nodes
                 WHERE identity_id = ?1
                   AND is_latest = 1
                   AND op = 'upsert'",
            )?;
            let rows = stmt.query_map(params![ident_id], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                ))
            })?;
            for r in rows {
                let (id, ty, name, props) = r?;
                if let Some(owner) = owner_for(&id) {
                    nodes_by_target
                        .entry(owner.to_string())
                        .or_default()
                        .insert(id, (ty, name, props));
                }
            }
        }

        // Load all live edges for this view stream once and bucket by source root (+ incoming target for deletes).
        let mut edges_by_target: HashMap<
            String,
            HashMap<String, (String, String, String, String)>,
        > = HashMap::new();
        let mut incoming_edges_by_target: HashMap<
            String,
            HashMap<String, (String, String, String, String)>,
        > = HashMap::new();
        {
            let mut stmt = tx.prepare(
                "SELECT edge_id, source_id, relation, target_id, properties
                 FROM edges
                 WHERE identity_id = ?1
                   AND is_latest = 1
                   AND op = 'upsert'",
            )?;
            let rows = stmt.query_map(params![ident_id], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                ))
            })?;
            for r in rows {
                let (eid, src, rel, tgt, props) = r?;
                if let Some(owner) = owner_for(&src) {
                    edges_by_target
                        .entry(owner.to_string())
                        .or_default()
                        .insert(eid.clone(), (src.clone(), rel.clone(), tgt.clone(), props.clone()));
                }
                if batch_targets.contains(tgt.as_str()) {
                    incoming_edges_by_target
                        .entry(tgt.clone())
                        .or_default()
                        .insert(eid, (src, rel, tgt, props));
                }
            }
        }

        let mut stats = ViewDiffStats::default();
        let mut first_commit_seq: Option<u64> = None;
        let mut last_commit_seq: u64 = 0;
        let mut touched_node_types: BTreeSet<String> = BTreeSet::new();
        let mut touched_relations: BTreeSet<String> = BTreeSet::new();

        for (target_id, desired_nodes, desired_edges) in batch {
            let existing_nodes = nodes_by_target.entry(target_id.clone()).or_default();

            // 1. Node upserts
            let mut desired_node_ids: HashSet<&str> = HashSet::with_capacity(desired_nodes.len());
            for dn in desired_nodes {
                desired_node_ids.insert(dn.id.as_str());
                let canon_props = canonical_json_string(&dn.properties)?;
                let unchanged = existing_nodes.get(&dn.id).map_or(false, |(t, n, p)| {
                    t == &dn.node_type && n == &dn.name && p == &canon_props
                });
                if !unchanged {
                    let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
                    let cs = Self::insert_node_event_tx(
                        &tx,
                        ident_id,
                        seq,
                        EventOp::Upsert,
                        &dn.id,
                        &dn.node_type,
                        &dn.name,
                        &canon_props,
                        timestamp,
                    )?;
                    if first_commit_seq.is_none() {
                        first_commit_seq = Some(cs);
                    }
                    last_commit_seq = cs;
                    if !dn.node_type.is_empty() {
                        touched_node_types.insert(dn.node_type.clone());
                    }
                    existing_nodes.insert(
                        dn.id.clone(),
                        (dn.node_type.clone(), dn.name.clone(), canon_props),
                    );
                    stats.nodes_upserted += 1;
                }
            }

            // 2. Node tombstones
            let mut removed_node_ids: Vec<String> = existing_nodes
                .keys()
                .filter(|id| !desired_node_ids.contains(id.as_str()))
                .cloned()
                .collect();
            removed_node_ids.sort();
            for rid in removed_node_ids {
                let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
                let cs = Self::insert_node_event_tx(
                    &tx,
                    ident_id,
                    seq,
                    EventOp::Tombstone,
                    &rid,
                    "",
                    "",
                    "{}",
                    timestamp,
                )?;
                if first_commit_seq.is_none() {
                    first_commit_seq = Some(cs);
                }
                last_commit_seq = cs;
                existing_nodes.remove(&rid);
                stats.nodes_tombstoned += 1;
            }

            // 3. Edge upserts & tombstones
            let existing_edges = edges_by_target.entry(target_id.clone()).or_default();
            if desired_nodes.is_empty() {
                if let Some(inc) = incoming_edges_by_target.remove(target_id.as_str()) {
                    for (eid, tuple) in inc {
                        existing_edges.entry(eid).or_insert(tuple);
                    }
                }
            }

            let mut desired_edge_ids: HashSet<&str> = HashSet::with_capacity(desired_edges.len());
            for de in desired_edges {
                desired_edge_ids.insert(de.edge_id.as_str());
                let canon_props = canonical_json_string(&de.properties)?;
                let unchanged = existing_edges
                    .get(&de.edge_id)
                    .map_or(false, |(s, r, t, p)| {
                        s == &de.source_id
                            && r == &de.relation
                            && t == &de.target_id
                            && p == &canon_props
                    });
                if !unchanged {
                    let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
                    let cs = Self::insert_edge_event_tx(
                        &tx,
                        ident_id,
                        seq,
                        EventOp::Upsert,
                        &de.edge_id,
                        &de.source_id,
                        &de.relation,
                        &de.target_id,
                        &canon_props,
                        timestamp,
                    )?;
                    if first_commit_seq.is_none() {
                        first_commit_seq = Some(cs);
                    }
                    last_commit_seq = cs;
                    if !de.relation.is_empty() {
                        touched_relations.insert(de.relation.clone());
                    }
                    existing_edges.insert(
                        de.edge_id.clone(),
                        (
                            de.source_id.clone(),
                            de.relation.clone(),
                            de.target_id.clone(),
                            canon_props,
                        ),
                    );
                    stats.edges_upserted += 1;
                }
            }

            let mut removed_edge_ids: Vec<String> = existing_edges
                .keys()
                .filter(|eid| !desired_edge_ids.contains(eid.as_str()))
                .cloned()
                .collect();
            removed_edge_ids.sort();
            for eid in removed_edge_ids {
                if let Some((src, rel, tgt, _)) = existing_edges.remove(&eid) {
                    let (_, seq) = Self::claim_next_seq_tx(&tx, view_stream_id)?;
                    let cs = Self::insert_edge_event_tx(
                        &tx,
                        ident_id,
                        seq,
                        EventOp::Tombstone,
                        &eid,
                        &src,
                        &rel,
                        &tgt,
                        "{}",
                        timestamp,
                    )?;
                    if first_commit_seq.is_none() {
                        first_commit_seq = Some(cs);
                    }
                    last_commit_seq = cs;
                    stats.edges_tombstoned += 1;
                }
            }
        }

        tx.commit()?;

        if let Some(first_cs) = first_commit_seq {
            self.emit_commit(CommitNotice {
                prev_frontier: first_cs.saturating_sub(1),
                new_frontier: last_commit_seq,
                touched_streams: vec![view_stream_id.to_string()],
                touched_node_types: touched_node_types.into_iter().collect(),
                touched_relations: touched_relations.into_iter().collect(),
                has_tombstone: stats.nodes_tombstoned > 0 || stats.edges_tombstoned > 0,
            });
        }

        Ok(stats)
    }

    /// Grants `view_stream_id` in `persona_streams` to every persona that holds visibility to
    /// ALL non-schema streams in `input_stream_ids`.
    pub fn sync_view_persona_grants(
        &self,
        view_stream_id: &str,
        input_stream_ids: &[&str],
    ) -> Result<usize> {
        let Some(view_row_id): Option<i64> = self
            .conn
            .query_row(
                "SELECT id FROM identities WHERE identifier = ?1 LIMIT 1",
                params![view_stream_id],
                |r| r.get(0),
            )
            .optional()?
        else {
            return Err(StoreError::StreamNotFound(view_stream_id.to_string()));
        };

        let mut required_row_ids: Vec<i64> = Vec::new();
        for sid in input_stream_ids {
            let row: Option<(i64, String)> = self
                .conn
                .query_row(
                    "SELECT id, kind FROM identities WHERE identifier = ?1 LIMIT 1",
                    params![sid],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            if let Some((rid, kind)) = row {
                if kind != "schema" && !required_row_ids.contains(&rid) {
                    required_row_ids.push(rid);
                }
            } else {
                // Missing input stream -> no persona has all inputs.
                return Ok(0);
            }
        }
        if required_row_ids.is_empty() {
            return Ok(0);
        }

        let placeholders: String = (0..required_row_ids.len())
            .map(|i| format!("?{}", i + 1))
            .collect::<Vec<_>>()
            .join(", ");
        let count_param_idx = required_row_ids.len() + 1;
        let sql = format!(
            "SELECT persona_root
             FROM persona_streams
             WHERE stream_row_id IN ({placeholders})
             GROUP BY persona_root
             HAVING COUNT(DISTINCT stream_row_id) = ?{count_param_idx}"
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let mut param_vals: Vec<rusqlite::types::Value> = required_row_ids
            .iter()
            .map(|&id| rusqlite::types::Value::Integer(id))
            .collect();
        param_vals.push(rusqlite::types::Value::Integer(
            required_row_ids.len() as i64
        ));
        let personas: Vec<String> = stmt
            .query_map(rusqlite::params_from_iter(param_vals), |r| {
                r.get::<_, String>(0)
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;

        let mut synced = 0usize;
        for p in &personas {
            self.conn.execute(
                "INSERT OR IGNORE INTO persona_streams (persona_root, stream_row_id) VALUES (?1, ?2)",
                params![p, view_row_id],
            )?;
            synced += 1;
        }
        Ok(synced)
    }

    /// Searches live nodes using the FTS5 index.
    pub fn fts_search(&self, query: &str) -> Result<Vec<String>> {
        self.fts_search_scoped(query, None)
    }

    /// Searches live nodes using the FTS5 index, optionally restricted to streams visible to `persona_root` (plus `'schema'`).
    pub fn fts_search_scoped(&self, query: &str, persona_root: Option<&str>) -> Result<Vec<String>> {
        let mut out = Vec::new();
        match persona_root.map(str::trim).filter(|s| !s.is_empty()) {
            None => {
                let mut stmt = self
                    .conn
                    .prepare("SELECT id FROM nodes_fts WHERE nodes_fts MATCH ?1 ORDER BY rank")?;
                let rows = stmt.query_map(params![query], |r| r.get::<_, String>(0))?;
                for r in rows {
                    out.push(r?);
                }
            }
            Some(p) => {
                let mut stmt = self.conn.prepare(
                    "SELECT f.id
                     FROM nodes_fts f
                     JOIN current_nodes cn ON cn.row_id = f.rowid
                     WHERE f.nodes_fts MATCH ?1
                       AND (cn._stream_kind = 'schema'
                            OR cn.identity_id IN (SELECT stream_row_id FROM persona_streams WHERE persona_root = ?2))
                     ORDER BY f.rank",
                )?;
                let rows = stmt.query_map(params![query, p], |r| r.get::<_, String>(0))?;
                for r in rows {
                    out.push(r?);
                }
            }
        }
        Ok(out)
    }

    /// Computes the current Merkle root directly from stored chunk leaf hashes.
    pub fn computed_root(&self, stream_id: &str) -> Result<Hash> {
        let ident = self.get_identity(stream_id)?;
        let leaves = self.load_leaf_hashes(ident.id)?;
        Ok(merkle::root_from_leaves(&leaves))
    }

    /// Executes a Cypher query against the live append-only graph (`current_nodes` / `current_edges`),
    /// automatically expanding `DerivedRelation` macros and resolving `RelationType` inverses.
    pub fn execute_cypher(
        &self,
        cypher_query: &str,
        params: &std::collections::HashMap<String, Value>,
    ) -> Result<crate::cypher::CypherResult> {
        self.execute_cypher_with_config(
            cypher_query,
            params,
            crate::cypher::CompileConfig::default(),
        )
    }

    /// Executes a Cypher query with a custom [`crate::cypher::CompileConfig`] (e.g. with [`crate::cypher::TrustScope`]).
    pub fn execute_cypher_with_config(
        &self,
        cypher_query: &str,
        params: &std::collections::HashMap<String, Value>,
        config: crate::cypher::CompileConfig,
    ) -> Result<crate::cypher::CypherResult> {
        crate::cypher::execute_cypher(&self.conn, cypher_query, params, config)
    }

    /// Evaluates shortest trust path & `can_introduce` authorization from `self_root_address` to
    /// `candidate_root_address`, strictly scoped to `introduced` edges in `contacts_stream_id` and
    /// excluding any identities recorded in `dead_identities`.
    pub fn verify_trust_path(
        &self,
        self_root_address: &str,
        candidate_root_address: &str,
        contacts_stream_id: &str,
        max_hops: usize,
    ) -> Result<TrustPathStatus> {
        self.verify_trust_path_multi(
            self_root_address,
            candidate_root_address,
            &[contacts_stream_id],
            max_hops,
        )
    }

    /// Evaluates shortest trust path & `can_introduce` authorization across multiple per-device
    /// `contacts` stream IDs belonging to the same persona, resolving duplicate `(src, dst)`
    /// `introduced` edges via LWW (`e.timestamp`, tie-broken by stream identifier).
    pub fn verify_trust_path_multi(
        &self,
        self_root_address: &str,
        candidate_root_address: &str,
        contacts_stream_ids: &[&str],
        max_hops: usize,
    ) -> Result<TrustPathStatus> {
        let mut dead_addrs = std::collections::HashSet::new();
        {
            let mut stmt = self.conn.prepare("SELECT root_id FROM dead_identities")?;
            let rows = stmt.query_map([], |r| r.get::<_, Vec<u8>>(0))?;
            for row in rows {
                let blob = row?;
                dead_addrs.insert(encode_b64(&blob));
            }
        }

        if dead_addrs.contains(self_root_address) || dead_addrs.contains(candidate_root_address) {
            return Ok(TrustPathStatus {
                in_trust_path: false,
                hop_depth: None,
                introduced_by: None,
                local_name: None,
                can_introduce: false,
            });
        }

        if self_root_address == candidate_root_address {
            return Ok(TrustPathStatus {
                in_trust_path: true,
                hop_depth: Some(0),
                introduced_by: None,
                local_name: None,
                can_introduce: true,
            });
        }

        if max_hops == 0 {
            return Ok(TrustPathStatus {
                in_trust_path: false,
                hop_depth: None,
                introduced_by: None,
                local_name: None,
                can_introduce: false,
            });
        }

        let clean_streams: Vec<&str> = contacts_stream_ids
            .iter()
            .copied()
            .filter(|s| !s.is_empty())
            .collect();
        if clean_streams.is_empty() {
            return Ok(TrustPathStatus {
                in_trust_path: false,
                hop_depth: None,
                introduced_by: None,
                local_name: None,
                can_introduce: false,
            });
        }

        let resolve_addr = |node_id: &str| -> Result<String> {
            if let Some(stripped) = node_id.strip_prefix("subverse_") {
                return Ok(stripped.to_string());
            }
            let opt: Option<String> = self
                .conn
                .query_row(
                    "SELECT json_extract(properties, '$.address') FROM current_nodes WHERE id = ?1 LIMIT 1",
                    params![node_id],
                    |r| r.get(0),
                )
                .optional()?;
            Ok(opt.filter(|s| !s.is_empty()).unwrap_or_else(|| node_id.to_string()))
        };

        #[derive(Clone)]
        struct OutEdge {
            target_addr: String,
            can_intro: bool,
            local_name: Option<String>,
        }

        let mut latest_edges: std::collections::HashMap<(String, String), (i64, String, bool, Option<String>)> =
            std::collections::HashMap::new();
        {
            let placeholders: String = (1..=clean_streams.len())
                .map(|i| format!("?{i}"))
                .collect::<Vec<_>>()
                .join(", ");
            let sql = format!(
                "SELECT e.source_id, e.target_id, e.properties, e.timestamp, i.identifier
                 FROM edges e
                 JOIN identities i ON i.id = e.identity_id
                 WHERE i.identifier IN ({placeholders})
                   AND e.is_latest = 1
                   AND e.op = 'upsert'
                   AND e.relation = 'introduced'"
            );
            let mut stmt = self.conn.prepare(&sql)?;
            let params_vec: Vec<&dyn rusqlite::ToSql> = clean_streams
                .iter()
                .map(|s| s as &dyn rusqlite::ToSql)
                .collect();
            let rows = stmt.query_map(params_vec.as_slice(), |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                    r.get::<_, String>(4)?,
                ))
            })?;
            for row in rows {
                let (src_id, dst_id, props_str, ts, stream_ident) = row?;
                let src_addr = resolve_addr(&src_id)?;
                let dst_addr = resolve_addr(&dst_id)?;
                if dead_addrs.contains(&src_addr) || dead_addrs.contains(&dst_addr) {
                    continue;
                }
                let (can_intro, local_name) =
                    if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&props_str) {
                        let ci = match map.get("can_introduce") {
                            Some(Value::Bool(b)) => *b,
                            Some(Value::Number(n)) => n.as_i64().unwrap_or(0) != 0,
                            _ => false,
                        };
                        let ln = map
                            .get("local_name")
                            .and_then(|v| v.as_str())
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty());
                        (ci, ln)
                    } else {
                        (false, None)
                    };
                let key = (src_addr, dst_addr);
                let replace = match latest_edges.get(&key) {
                    None => true,
                    Some((prev_ts, prev_sid, _, _)) => {
                        ts > *prev_ts || (ts == *prev_ts && stream_ident > *prev_sid)
                    }
                };
                if replace {
                    latest_edges.insert(key, (ts, stream_ident, can_intro, local_name));
                }
            }
        }

        let mut adj: std::collections::HashMap<String, Vec<OutEdge>> =
            std::collections::HashMap::new();
        for ((src_addr, dst_addr), (_ts, _sid, can_intro, local_name)) in latest_edges {
            adj.entry(src_addr).or_default().push(OutEdge {
                target_addr: dst_addr,
                can_intro,
                local_name,
            });
        }

        // 1. Shortest general trust path (`in_trust_path`, `hop_depth`, `introduced_by`, `local_name`)
        let mut found_depth: Option<usize> = None;
        let mut found_by: Option<String> = None;
        let mut found_local_name: Option<String> = None;
        {
            let mut visited = std::collections::HashSet::new();
            let mut queue = std::collections::VecDeque::new();
            visited.insert(self_root_address.to_string());
            queue.push_back((self_root_address.to_string(), 0usize));

            while let Some((curr, depth)) = queue.pop_front() {
                if depth >= max_hops {
                    continue;
                }
                if let Some(neighbors) = adj.get(&curr) {
                    for edge in neighbors {
                        if edge.target_addr == candidate_root_address {
                            found_depth = Some(depth + 1);
                            found_by = Some(curr.clone());
                            found_local_name = edge.local_name.clone();
                            queue.clear();
                            break;
                        }
                        if visited.insert(edge.target_addr.clone()) {
                            queue.push_back((edge.target_addr.clone(), depth + 1));
                        }
                    }
                }
            }
        }

        // 2. Introducer-authorized path (every hop from `self` to `candidate` must have `can_introduce == true`)
        let mut can_introduce = false;
        if found_depth.is_some() {
            let mut visited_ci = std::collections::HashSet::new();
            let mut queue_ci = std::collections::VecDeque::new();
            visited_ci.insert(self_root_address.to_string());
            queue_ci.push_back((self_root_address.to_string(), 0usize));

            while let Some((curr, depth)) = queue_ci.pop_front() {
                if depth >= max_hops {
                    continue;
                }
                if let Some(neighbors) = adj.get(&curr) {
                    for edge in neighbors {
                        if !edge.can_intro {
                            continue;
                        }
                        if edge.target_addr == candidate_root_address {
                            can_introduce = true;
                            queue_ci.clear();
                            break;
                        }
                        if visited_ci.insert(edge.target_addr.clone()) {
                            queue_ci.push_back((edge.target_addr.clone(), depth + 1));
                        }
                    }
                }
            }
        }

        Ok(TrustPathStatus {
            in_trust_path: found_depth.is_some(),
            hop_depth: found_depth,
            introduced_by: found_by,
            local_name: found_local_name,
            can_introduce,
        })
    }

    /// Executes a Cypher write query (`CREATE`, `MERGE`, `SET`, `DELETE`, `DETACH DELETE`)
    /// by appending immutable `upsert`/`tombstone` events into `stream_id`.
    pub fn execute_cypher_write(
        &mut self,
        stream_id: &str,
        cypher_query: &str,
        params: &std::collections::HashMap<String, Value>,
        timestamp: i64,
    ) -> Result<crate::cypher::CypherResult> {
        let mut target = crate::cypher::WriteTarget::AppendOnly {
            store: self,
            stream_id,
            timestamp,
        };
        crate::cypher::execute_cypher_write(&mut target, cypher_query, params)
    }

    /// Runs multi-source degree-normalized spreading activation over the live graph.
    pub fn spreading_activation(
        &self,
        anchor_ids: &[String],
        config: &crate::activation::ActivationConfig,
    ) -> Result<Vec<crate::activation::ActivatedNode>> {
        crate::activation::spreading_activation(&self.conn, anchor_ids, config)
    }

    /// Loads one or more schema JSON files (or directories of `.json` schema files) into
    /// `'schema'` streams in this store. Idempotent for already-loaded `stream_id`s.
    pub fn load_schemas<P: AsRef<Path>>(
        &mut self,
        paths: &[P],
    ) -> Result<crate::schema_loader::SchemaLoadReport> {
        crate::schema_loader::load_schemas_from_paths(self, paths)
    }

    /// Loads all `.json` schema modules from a single file or directory path.
    pub fn load_schema_path<P: AsRef<Path>>(
        &mut self,
        path: P,
    ) -> Result<crate::schema_loader::SchemaLoadReport> {
        crate::schema_loader::load_schemas_from_paths(self, &[path])
    }
}
