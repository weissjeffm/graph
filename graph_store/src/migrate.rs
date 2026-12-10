//! One-shot migration utility: converts a legacy mutable `graph_node` SQLite database
//! (`nodes`, `edges`, `identities`) into a fresh append-only, Merkle-verifiable `GraphStore`
//! database without modifying the source file.

use crate::canonical::{canonical_json_string, default_edge_id};
use crate::crypto::generate_signing_key;
use crate::error::Result;
use crate::store::GraphStore;
use rusqlite::{params, Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashMap;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MigrationReport {
    pub streams_migrated: usize,
    pub nodes_migrated: usize,
    pub edges_migrated: usize,
    pub chunks_sealed: usize,
}

/// Copies all identities, nodes, and edges from a legacy `graph.db` at `src_path` into a
/// brand-new append-only `GraphStore` at `dst_path`, assigning monotonic `seq` numbers per
/// stream inside a single transaction and sealing an initial signed Merkle chunk for every
/// non-empty stream.
///
/// Any legacy nodes/edges with `identity_id IS NULL` (e.g. manually created in the Explorer UI)
/// are placed into `default_stream_id` (e.g. `"stream_local_manual_v1"`).
pub fn migrate_legacy_db<P: AsRef<Path>, Q: AsRef<Path>>(
    src_path: P,
    dst_path: Q,
    default_stream_id: &str,
) -> Result<MigrationReport> {
    let src = Connection::open_with_flags(src_path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let mut dst = GraphStore::open(dst_path)?;

    let signing_key = generate_signing_key();
    let pubkey = signing_key.verifying_key().to_bytes();

    // 1. Load legacy identities and create streams
    let mut legacy_id_to_new: HashMap<i64, (i64, String)> = HashMap::new();
    let mut stream_ids: Vec<(i64, String)> = Vec::new();
    let mut next_seq_by_ident: HashMap<i64, u64> = HashMap::new();

    {
        let mut stmt = src.prepare(
            "SELECT id, identifier, COALESCE(kind, 'stream') FROM identities ORDER BY id ASC",
        )?;
        let rows = stmt.query_map([], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
            ))
        })?;
        for row in rows {
            let (legacy_id, identifier, kind) = row?;
            let new_ident_id = dst.create_stream(&identifier, &pubkey, &kind, false)?;
            legacy_id_to_new.insert(legacy_id, (new_ident_id, identifier.clone()));
            stream_ids.push((new_ident_id, identifier));
            next_seq_by_ident.insert(new_ident_id, 0);
        }
    }

    // Ensure default stream exists for NULL-identity manual entries
    let default_ident_id = if let Some((id, _)) = stream_ids.iter().find(|(_, s)| s == default_stream_id)
    {
        *id
    } else {
        let new_id = dst.create_stream(default_stream_id, &pubkey, "stream", false)?;
        stream_ids.push((new_id, default_stream_id.to_string()));
        next_seq_by_ident.insert(new_id, 0);
        new_id
    };

    // 2. Bulk-insert all nodes & edges inside a single SQLite transaction for speed
    let mut nodes_migrated = 0usize;
    let mut edges_migrated = 0usize;
    {
        let conn = dst.connection();
        conn.execute_batch("PRAGMA synchronous = OFF; BEGIN TRANSACTION;")?;

        let mut ins_node = conn.prepare(
            "INSERT INTO nodes (identity_id, seq, op, id, type, name, properties, timestamp, is_latest)
             VALUES (?1, ?2, 'upsert', ?3, ?4, ?5, ?6, ?7, 1)",
        )?;

        let mut src_nodes = src.prepare(
            "SELECT id, type, COALESCE(name, ''), COALESCE(properties, '{}'), identity_id, COALESCE(updated_at, created_at, 0)
             FROM nodes
             ORDER BY rowid ASC",
        )?;
        let node_rows = src_nodes.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, Option<i64>>(4)?,
                r.get::<_, i64>(5)?,
            ))
        })?;
        for row in node_rows {
            let (id, node_type, name, props_raw, ident_opt, ts) = row?;
            let ident_id = ident_opt
                .and_then(|lid| legacy_id_to_new.get(&lid).map(|(nid, _)| *nid))
                .unwrap_or(default_ident_id);
            let seq = next_seq_by_ident.entry(ident_id).or_insert(0);
            let props_val: Value = serde_json::from_str(&props_raw)
                .unwrap_or_else(|_| Value::Object(Default::default()));
            let canon_props = canonical_json_string(&props_val)?;
            ins_node.execute(params![ident_id, *seq as i64, id, node_type, name, canon_props, ts])?;
            *seq += 1;
            nodes_migrated += 1;
        }
        drop(ins_node);

        let mut ins_edge = conn.prepare(
            "INSERT INTO edges (identity_id, seq, op, edge_id, source_id, target_id, relation, properties, timestamp, is_latest)
             VALUES (?1, ?2, 'upsert', ?3, ?4, ?5, ?6, ?7, ?8, 1)",
        )?;
        let mut seen_edge_keys: HashMap<(i64, String), usize> = HashMap::new();

        let mut src_edges = src.prepare(
            "SELECT source_id, relation, target_id, COALESCE(properties, '{}'), identity_id, COALESCE(created_at, 0)
             FROM edges
             ORDER BY id ASC",
        )?;
        let edge_rows = src_edges.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, Option<i64>>(4)?,
                r.get::<_, i64>(5)?,
            ))
        })?;
        for row in edge_rows {
            let (src_id, rel, dst_id, props_raw, ident_opt, ts) = row?;
            let ident_id = ident_opt
                .and_then(|lid| legacy_id_to_new.get(&lid).map(|(nid, _)| *nid))
                .unwrap_or(default_ident_id);
            let seq = next_seq_by_ident.entry(ident_id).or_insert(0);
            let props_val: Value = serde_json::from_str(&props_raw)
                .unwrap_or_else(|_| Value::Object(Default::default()));
            let canon_props = canonical_json_string(&props_val)?;

            // Disambiguate parallel edges with identical (src, rel, dst) within the same stream
            let base_eid = default_edge_id(&src_id, &rel, &dst_id);
            let count = seen_edge_keys
                .entry((ident_id, base_eid.clone()))
                .and_modify(|c| *c += 1)
                .or_insert(0);
            let eid = if *count == 0 {
                base_eid
            } else {
                format!("{base_eid}_{count}")
            };

            ins_edge.execute(params![
                ident_id,
                *seq as i64,
                eid,
                src_id,
                dst_id,
                rel,
                canon_props,
                ts
            ])?;
            *seq += 1;
            edges_migrated += 1;
        }
        drop(ins_edge);

        let mut upd_ident = conn.prepare("UPDATE identities SET next_seq = ?1 WHERE id = ?2")?;
        for (ident_id, next_seq) in &next_seq_by_ident {
            upd_ident.execute(params![*next_seq as i64, ident_id])?;
        }
        drop(upd_ident);

        conn.execute_batch("COMMIT; PRAGMA synchronous = NORMAL;")?;
    }

    // 3. Seal initial chunk for every non-empty stream
    let mut chunks_sealed = 0usize;
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    for (_, sid) in &stream_ids {
        if dst.seal_chunk(sid, &signing_key, None, now)?.is_some() {
            chunks_sealed += 1;
        }
    }

    Ok(MigrationReport {
        streams_migrated: stream_ids.len(),
        nodes_migrated,
        edges_migrated,
        chunks_sealed,
    })
}
