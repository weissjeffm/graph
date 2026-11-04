-- Property Graph Schema for SQLite

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

-- 0. Unified Identities Registry (Interning table + Cryptographic State)
CREATE TABLE IF NOT EXISTS identities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identifier TEXT UNIQUE NOT NULL,
    kind TEXT DEFAULT 'stream',
    pubkey TEXT,
    root_hash TEXT,
    signature TEXT,
    version INTEGER DEFAULT 1,
    properties JSON DEFAULT '{}',
    created_at INTEGER DEFAULT (unixepoch()),
    updated_at INTEGER DEFAULT (unixepoch())
);

CREATE INDEX IF NOT EXISTS idx_identities_identifier ON identities(identifier);

-- State Buckets (Enables O(1) incremental root hash updates per identity)
CREATE TABLE IF NOT EXISTS identity_buckets (
    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    bucket_id INTEGER NOT NULL,
    bucket_hash TEXT NOT NULL,
    PRIMARY KEY (identity_id, bucket_id)
);

-- Item-level hashes for fast bucket recalculation
CREATE TABLE IF NOT EXISTS identity_items (
    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
    item_key TEXT NOT NULL,
    bucket_id INTEGER NOT NULL,
    item_hash TEXT NOT NULL,
    PRIMARY KEY (identity_id, item_key)
);

CREATE INDEX IF NOT EXISTS idx_identity_items_bucket ON identity_items(identity_id, bucket_id);

-- 1. Nodes (Entities, Types, Schemas, Documents, Events, Places)
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    name TEXT DEFAULT '',
    properties JSON DEFAULT '{}',
    identity_id INTEGER REFERENCES identities(id),
    created_at INTEGER DEFAULT (unixepoch()),
    updated_at INTEGER DEFAULT (unixepoch())
);

-- 2. Edges (Relationships & Connections)
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    relation TEXT NOT NULL,
    properties JSON DEFAULT '{}',
    identity_id INTEGER REFERENCES identities(id),
    created_at INTEGER DEFAULT (unixepoch())
);

-- Fast bidirectional graph traversal indexes
CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id, relation);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id, relation);
CREATE UNIQUE INDEX IF NOT EXISTS uidx_edges ON edges(source_id, target_id, relation, properties);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type);
CREATE INDEX IF NOT EXISTS idx_nodes_name ON nodes(name);
CREATE INDEX IF NOT EXISTS idx_nodes_identity ON nodes(identity_id);
CREATE INDEX IF NOT EXISTS idx_edges_identity ON edges(identity_id);

-- 3. Full-Text Search (FTS5) for fast fuzzy keyword matching on node names and properties
CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    id UNINDEXED,
    type,
    name,
    properties
);

-- Triggers to keep FTS5 in sync with nodes table
CREATE TRIGGER IF NOT EXISTS trg_nodes_insert AFTER INSERT ON nodes BEGIN
    INSERT INTO nodes_fts (id, type, name, properties) VALUES (new.id, new.type, new.name, new.properties);
END;

CREATE TRIGGER IF NOT EXISTS trg_nodes_update AFTER UPDATE OF type, name, properties ON nodes BEGIN
    DELETE FROM nodes_fts WHERE id = old.id;
    INSERT INTO nodes_fts (id, type, name, properties) VALUES (new.id, new.type, new.name, new.properties);
END;

CREATE TRIGGER IF NOT EXISTS trg_nodes_delete AFTER DELETE ON nodes BEGIN
    DELETE FROM nodes_fts WHERE id = old.id;
END;
