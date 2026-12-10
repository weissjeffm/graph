-- Append-Only Property Graph Schema for Subverse / Graph Node (SQLite)
--
-- Design goals:
--   1. Append-only history per stream (identity_id, seq) so original stream
--      chunks can be reconstructed byte-for-byte directly from SQLite without
--      storing a duplicate payload log.
--   2. Fast live graph queries via `is_latest` indexes and `current_nodes` /
--      `current_edges` views, plus FTS5 synced strictly to live nodes.
--   3. Verified append-only Merkle log metadata (`stream_chunks`, `stream_heads`)
--      enabling BitTorrent-style chunk verification and fork detection.
--   4. Optional `opaque_chunks` table for encrypted streams whose decryption key
--      this peer does not hold (durability/backup peers).

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

-- 0. Stream Identities & Cryptographic State
CREATE TABLE IF NOT EXISTS identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identifier TEXT UNIQUE NOT NULL,       -- Stream ID (e.g. capability digest / root hash hex)
    kind TEXT NOT NULL DEFAULT 'stream',   -- 'stream', 'root', 'schema', 'opaque', etc.
    pubkey BLOB NOT NULL,                  -- 32-byte Ed25519 pubkey ('ed25519') or lock script_hash ('script')
    auth_mode TEXT NOT NULL DEFAULT 'ed25519', -- 'ed25519' or 'script'
    root_id BLOB,                          -- Optional 32-byte root identity hash anchoring revocations
    asserter TEXT NOT NULL DEFAULT '',     -- URL-safe Base64 digest of COALESCE(root_id, pubkey)
    next_seq INTEGER NOT NULL DEFAULT 0,   -- Next monotonic event sequence number
    sealed_seq INTEGER NOT NULL DEFAULT 0, -- Exclusive upper bound of events sealed into chunks
    tree_size INTEGER NOT NULL DEFAULT 0,  -- Number of sealed chunks in Merkle tree
    root_hash BLOB,                        -- Latest verified 32-byte Merkle root
    head_signature BLOB,                   -- Ed25519 sig ('ed25519') or serialized [script proof] ('script')
    head_timestamp INTEGER DEFAULT 0,      -- Timestamp of latest signed head
    encrypted INTEGER NOT NULL DEFAULT 0,  -- 1 if stream chunks are AEAD-encrypted on the wire
    frozen_tree_size INTEGER,              -- Non-null when revoked/superseded at a pinned tree_size
    followed INTEGER NOT NULL DEFAULT 0,   -- 1 if peer should auto-sync/swarm this stream across restarts
    follow_share INTEGER NOT NULL DEFAULT 0, -- 1 if peer should also seed/provide this stream in DHT
    properties TEXT NOT NULL DEFAULT '{}', -- Canonical JSON metadata
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

CREATE INDEX IF NOT EXISTS idx_identities_identifier ON identities(identifier);

-- 0b. Per-Persona Visible Stream Membership (Positive Scoping Across Personas)
CREATE TABLE IF NOT EXISTS persona_streams (
    persona_root TEXT NOT NULL,
    stream_row_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    PRIMARY KEY (persona_root, stream_row_id)
) WITHOUT ROWID;

-- Global monotonic commit clock across both `nodes` and `edges` (used as `_row_id` by `graph-watch`)
CREATE TABLE IF NOT EXISTS commit_clock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    seq INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO commit_clock (id, seq) VALUES (1, 0);

-- 1. Append-Only Nodes Table
-- Every upsert or tombstone appends a new immutable row with the stream's next `seq`.
-- `is_latest = 1` marks the current head version for `(identity_id, id)`.
CREATE TABLE IF NOT EXISTS nodes (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_seq INTEGER NOT NULL DEFAULT 0,
    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    op TEXT NOT NULL CHECK (op IN ('upsert', 'tombstone')),
    id TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    properties TEXT NOT NULL DEFAULT '{}', -- Canonical sorted compact JSON
    timestamp INTEGER NOT NULL,
    is_latest INTEGER NOT NULL DEFAULT 1 CHECK (is_latest IN (0, 1)),
    UNIQUE(identity_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_nodes_identity_seq ON nodes(identity_id, seq);
CREATE INDEX IF NOT EXISTS idx_nodes_commit_seq ON nodes(commit_seq);
CREATE UNIQUE INDEX IF NOT EXISTS uidx_nodes_latest ON nodes(identity_id, id) WHERE is_latest = 1;
CREATE INDEX IF NOT EXISTS idx_nodes_id ON nodes(id);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type);
CREATE INDEX IF NOT EXISTS idx_nodes_live_id ON nodes(id) WHERE is_latest = 1 AND op = 'upsert';
CREATE INDEX IF NOT EXISTS idx_nodes_live_type ON nodes(type) WHERE is_latest = 1 AND op = 'upsert';
CREATE INDEX IF NOT EXISTS idx_nodes_live_name ON nodes(name) WHERE is_latest = 1 AND op = 'upsert';

CREATE TRIGGER IF NOT EXISTS trg_nodes_commit_seq AFTER INSERT ON nodes
WHEN new.commit_seq = 0
BEGIN
    UPDATE commit_clock SET seq = seq + 1 WHERE id = 1;
    UPDATE nodes SET commit_seq = (SELECT seq FROM commit_clock WHERE id = 1) WHERE row_id = new.row_id;
END;

-- 2. Append-Only Edges Table
-- Every edge upsert or tombstone appends a new immutable row with the stream's next `seq`.
-- `edge_id` uniquely identifies the logical edge within the stream so it can be updated/tombstoned.
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    commit_seq INTEGER NOT NULL DEFAULT 0,
    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    op TEXT NOT NULL CHECK (op IN ('upsert', 'tombstone')),
    edge_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    properties TEXT NOT NULL DEFAULT '{}', -- Canonical sorted compact JSON
    timestamp INTEGER NOT NULL,
    is_latest INTEGER NOT NULL DEFAULT 1 CHECK (is_latest IN (0, 1)),
    UNIQUE(identity_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_edges_identity_seq ON edges(identity_id, seq);
CREATE INDEX IF NOT EXISTS idx_edges_commit_seq ON edges(commit_seq);
CREATE UNIQUE INDEX IF NOT EXISTS uidx_edges_latest ON edges(identity_id, edge_id) WHERE is_latest = 1;
CREATE INDEX IF NOT EXISTS idx_edges_source_rel ON edges(source_id, relation);
CREATE INDEX IF NOT EXISTS idx_edges_target_rel ON edges(target_id, relation);
CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(relation, source_id, target_id);
CREATE INDEX IF NOT EXISTS idx_edges_live_source ON edges(source_id, relation) WHERE is_latest = 1 AND op = 'upsert';
CREATE INDEX IF NOT EXISTS idx_edges_live_target ON edges(target_id, relation) WHERE is_latest = 1 AND op = 'upsert';

CREATE TRIGGER IF NOT EXISTS trg_edges_commit_seq AFTER INSERT ON edges
WHEN new.commit_seq = 0
BEGIN
    UPDATE commit_clock SET seq = seq + 1 WHERE id = 1;
    UPDATE edges SET commit_seq = (SELECT seq FROM commit_clock WHERE id = 1) WHERE id = new.id;
END;

-- 3. Live Views (Used by Cypher queries, spreading activation, and normal reads)
CREATE VIEW IF NOT EXISTS current_nodes AS
SELECT n.row_id, n.commit_seq AS _row_id, n.identity_id, n.seq, n.id, n.type, n.name, n.properties, n.timestamp,
       i.identifier AS _stream_id, i.asserter AS _asserter, i.kind AS _stream_kind
FROM nodes n
JOIN identities i ON i.id = n.identity_id
WHERE n.is_latest = 1 AND n.op = 'upsert';

CREATE VIEW IF NOT EXISTS current_edges AS
SELECT e.id, e.commit_seq AS _row_id, e.identity_id, e.seq, e.edge_id, e.source_id, e.target_id, e.relation, e.properties, e.timestamp,
       i.identifier AS _stream_id, i.asserter AS _asserter, i.kind AS _stream_kind
FROM edges e
JOIN identities i ON i.id = e.identity_id
WHERE e.is_latest = 1 AND e.op = 'upsert';

-- 4. Sealed Stream Chunk Index (Metadata & Merkle Proofs - No Payload Duplication)
-- Each chunk covers a permanent, contiguous range `[seq_start, seq_end)` of events.
-- `proof_tree_size` and `inclusion_proof` allow peers holding a partial subset of chunks
-- to immediately re-serve verified chunks during out-of-order swarming without holding all leaves.
CREATE TABLE IF NOT EXISTS stream_chunks (
    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    seq_start INTEGER NOT NULL,
    seq_end INTEGER NOT NULL,
    wire_hash BLOB NOT NULL,      -- SHA-256(0x00 || wire_bytes), the RFC 6962 Merkle leaf hash
    wire_len INTEGER NOT NULL,
    proof_tree_size INTEGER,
    inclusion_proof BLOB,         -- Concatenated 32-byte sibling hashes against `proof_tree_size`
    PRIMARY KEY (identity_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_stream_chunks_seq ON stream_chunks(identity_id, seq_start, seq_end);

-- 5. Signed Stream Heads History (For fork detection & consistency proof auditing)
CREATE TABLE IF NOT EXISTS stream_heads (
    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    tree_size INTEGER NOT NULL,
    seq_end INTEGER NOT NULL,
    root_hash BLOB NOT NULL,
    timestamp INTEGER NOT NULL,
    signature BLOB NOT NULL,
    auth_trace BLOB,
    signer_hash BLOB,
    PRIMARY KEY (identity_id, tree_size)
);

-- 6. Opaque Encrypted Chunks (Only used when backing up streams without the decryption key)
CREATE TABLE IF NOT EXISTS opaque_chunks (
    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    wire_bytes BLOB NOT NULL,
    PRIMARY KEY (identity_id, chunk_index)
);

-- 6b. Local Stream Keyring (Signing & Symmetric StreamKeys for background P2P seeding/ingestion)
CREATE TABLE IF NOT EXISTS stream_keyring (
    stream_id TEXT PRIMARY KEY,
    signing_secret BLOB,          -- Optional 32-byte Ed25519 signing secret (only for locally authored streams)
    stream_key BLOB,              -- Optional 32-byte ChaCha20-Poly1305 StreamKey
    stream_secret BLOB,           -- Optional 32-byte capability secret from which (stream_id, stream_key) derived
    auth_script TEXT,             -- Optional canonical EDN lock script for locally-authored 'script' streams
    signer_prog TEXT,             -- Optional canonical EDN signer quotation ( head_bytes -- proof_list )
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

-- 6c. Persistent Stream Read Cursors (Allows weavers / Out::Stream pipes to resume across restarts)
CREATE TABLE IF NOT EXISTS stream_cursors (
    consumer_id TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    next_seq INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY (consumer_id, stream_id)
);

-- 6d. Root Identity Lifecycle & LockScript Preimage Cache (Populated from verified 'root' streams)
CREATE TABLE IF NOT EXISTS lock_scripts (
    script_hash BLOB PRIMARY KEY,
    script_edn TEXT NOT NULL,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

CREATE TABLE IF NOT EXISTS root_assignments (
    root_id BLOB NOT NULL,
    child_hash BLOB NOT NULL,
    parent_hash BLOB,
    chain_blob BLOB,
    seq INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY (root_id, child_hash)
);

CREATE TABLE IF NOT EXISTS revoked_keys (
    root_id BLOB NOT NULL,
    child_hash BLOB NOT NULL,
    revoked_at_seq INTEGER NOT NULL,
    revoked_at_root_tree_size INTEGER,
    reason TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY (root_id, child_hash)
);

CREATE TABLE IF NOT EXISTS revocation_checkpoints (
    root_id BLOB NOT NULL,
    stream_id TEXT NOT NULL,
    tree_size INTEGER NOT NULL,
    root_hash BLOB NOT NULL,
    PRIMARY KEY (root_id, stream_id)
);

CREATE TABLE IF NOT EXISTS dead_identities (
    root_id BLOB PRIMARY KEY,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);

-- 7. Full-Text Search (FTS5) synchronized strictly with live (is_latest=1, op='upsert') nodes
CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    id UNINDEXED,
    type,
    name,
    properties
);

CREATE TRIGGER IF NOT EXISTS trg_nodes_insert AFTER INSERT ON nodes
WHEN new.is_latest = 1 AND new.op = 'upsert'
BEGIN
    INSERT INTO nodes_fts (rowid, id, type, name, properties)
    VALUES (new.row_id, new.id, new.type, new.name, new.properties);
END;

CREATE TRIGGER IF NOT EXISTS trg_nodes_superseded AFTER UPDATE OF is_latest ON nodes
WHEN old.is_latest = 1 AND new.is_latest = 0 AND old.op = 'upsert'
BEGIN
    DELETE FROM nodes_fts WHERE rowid = old.row_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_nodes_delete AFTER DELETE ON nodes
WHEN old.is_latest = 1 AND old.op = 'upsert'
BEGIN
    DELETE FROM nodes_fts WHERE rowid = old.row_id;
END;

-- 8. Hybrid Content-Addressed Binary Blob Manifests & Cached Chunk Proofs
CREATE TABLE IF NOT EXISTS blob_manifests (
    merkle_root BLOB PRIMARY KEY,
    byte_size INTEGER NOT NULL,
    chunk_size INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    encrypted INTEGER NOT NULL DEFAULT 0 CHECK (encrypted IN (0, 1)),
    blob_key BLOB,
    plaintext_sha256 BLOB,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    filename TEXT NOT NULL DEFAULT '',
    present_bitmap BLOB NOT NULL,
    leaf_hashes BLOB,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

CREATE TABLE IF NOT EXISTS blob_chunk_proofs (
    merkle_root BLOB NOT NULL REFERENCES blob_manifests(merkle_root) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    wire_len INTEGER NOT NULL,
    inclusion_proof BLOB NOT NULL,
    PRIMARY KEY (merkle_root, chunk_index)
);
