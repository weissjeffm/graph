-- Property Graph Schema for SQLite

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

-- 1. Nodes (Entities, Types, Schemas, Documents, Events, Places)
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    name TEXT DEFAULT '',
    properties JSON DEFAULT '{}',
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
    created_at INTEGER DEFAULT (unixepoch())
);

-- Fast bidirectional graph traversal indexes
CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id, relation);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id, relation);
CREATE UNIQUE INDEX IF NOT EXISTS uidx_edges ON edges(source_id, target_id, relation, properties);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type);
CREATE INDEX IF NOT EXISTS idx_nodes_name ON nodes(name);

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

CREATE TRIGGER IF NOT EXISTS trg_nodes_update AFTER UPDATE ON nodes BEGIN
    DELETE FROM nodes_fts WHERE id = old.id;
    INSERT INTO nodes_fts (id, type, name, properties) VALUES (new.id, new.type, new.name, new.properties);
END;

CREATE TRIGGER IF NOT EXISTS trg_nodes_delete AFTER DELETE ON nodes BEGIN
    DELETE FROM nodes_fts WHERE id = old.id;
END;
