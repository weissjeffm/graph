//! Loads JSON schema ontology modules (e.g. `schemas/*.json`) into an append-only
//! `GraphStore` database, creating one `'schema'` stream per schema module.
//!
//! Matches the exact `SchemaStream`, `NodeType`, `RelationType`, `DerivedRelation`,
//! `ValueType`, `QueryFunction`, `PathSummary`, and schema edge conventions used by
//! `graph_node`'s Explorer GUI and LLM `schema_discovery.py`.

use crate::canonical::{canonical_json_string, default_edge_id};
use crate::error::{Result, StoreError};
use crate::store::GraphStore;
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SchemaLoadReport {
    pub streams_loaded: usize,
    pub streams_skipped: usize,
    pub nodes_loaded: usize,
    pub edges_loaded: usize,
}

fn now_unix() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn slugify(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut prev_us = false;
    for ch in s.chars() {
        if ch.is_ascii_alphanumeric() || ch == '_' {
            out.push(ch.to_ascii_lowercase());
            prev_us = false;
        } else if !prev_us && !out.is_empty() {
            out.push('_');
            prev_us = true;
        }
    }
    out.trim_matches('_').to_string()
}

fn deterministic_schema_pubkey(stream_id: &str) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(b"subverse-schema-stream-v1:");
    h.update(stream_id.as_bytes());
    h.finalize().into()
}

fn resolve_type_node_id(conn: &Connection, target: &str) -> Option<String> {
    if target.is_empty() {
        return None;
    }
    if let Ok(Some(id)) = conn
        .query_row(
            "SELECT id FROM current_nodes WHERE id = ?1 LIMIT 1",
            params![target],
            |r| r.get::<_, String>(0),
        )
        .optional()
    {
        return Some(id);
    }
    if let Ok(Some(id)) = conn
        .query_row(
            "SELECT id FROM current_nodes \
             WHERE name = ?1 \
               AND type IN ('NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'Type') \
             LIMIT 1",
            params![target],
            |r| r.get::<_, String>(0),
        )
        .optional()
    {
        return Some(id);
    }
    let slug = slugify(target);
    for prefix in ["node_", "type_", "rel_", "val_"] {
        let cand = format!("{prefix}{slug}");
        if let Ok(Some(id)) = conn
            .query_row(
                "SELECT id FROM current_nodes WHERE id = ?1 LIMIT 1",
                params![cand],
                |r| r.get::<_, String>(0),
            )
            .optional()
        {
            return Some(id);
        }
    }
    None
}

fn collect_json_files<P: AsRef<Path>>(paths: &[P]) -> Result<Vec<PathBuf>> {
    let mut files = Vec::new();
    let mut seen = HashSet::new();
    for p in paths {
        let path = p.as_ref();
        if path.is_dir() {
            let mut dir_files: Vec<PathBuf> = fs::read_dir(path)
                .map_err(|e| StoreError::InvalidData(format!("read_dir {}: {e}", path.display())))?
                .filter_map(|e| e.ok().map(|de| de.path()))
                .filter(|fp| fp.is_file() && fp.extension().and_then(|s| s.to_str()) == Some("json"))
                .collect();
            dir_files.sort();
            for fp in dir_files {
                if seen.insert(fp.clone()) {
                    files.push(fp);
                }
            }
        } else if path.is_file() {
            let fp = path.to_path_buf();
            if seen.insert(fp.clone()) {
                files.push(fp);
            }
        } else {
            return Err(StoreError::InvalidData(format!(
                "schema path does not exist: {}",
                path.display()
            )));
        }
    }
    Ok(files)
}

/// Loads all schema JSON files from `paths` (each entry may be a `.json` file or a directory
/// of `.json` files) into `store`.
///
/// Idempotent: any schema module whose `stream_id` already exists in `identities` with
/// `next_seq > 0` is skipped cleanly.
pub fn load_schemas_from_paths<P: AsRef<Path>>(
    store: &mut GraphStore,
    paths: &[P],
) -> Result<SchemaLoadReport> {
    let files = collect_json_files(paths)?;
    let mut report = SchemaLoadReport::default();
    if files.is_empty() {
        return Ok(report);
    }

    let mut payloads: Vec<(String, Value)> = Vec::new();
    for fp in &files {
        let raw = fs::read_to_string(fp)
            .map_err(|e| StoreError::InvalidData(format!("read {}: {e}", fp.display())))?;
        let data: Value = serde_json::from_str(&raw)
            .map_err(|e| StoreError::InvalidData(format!("parse {}: {e}", fp.display())))?;
        let stream_id = data
            .get("stream_id")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
            .unwrap_or_else(|| {
                let stem = fp.file_stem().and_then(|s| s.to_str()).unwrap_or("custom");
                format!("stream_schema_{}", slugify(stem))
            });

        // Skip streams already populated in this DB
        if let Ok(info) = store.stream_info(&stream_id) {
            if info.next_seq > 0 {
                report.streams_skipped += 1;
                continue;
            }
        }
        payloads.push((stream_id, data));
    }

    if payloads.is_empty() {
        return Ok(report);
    }

    // Ensure an identity row exists for each schema stream
    let mut ident_by_stream: HashMap<String, i64> = HashMap::new();
    let mut next_seq_by_ident: HashMap<i64, u64> = HashMap::new();
    for (stream_id, _) in &payloads {
        if !ident_by_stream.contains_key(stream_id) {
            let pk = deterministic_schema_pubkey(stream_id);
            let ident_id = store.ensure_stream(stream_id, &pk, "schema", false)?;
            let cur_seq = store.stream_info(stream_id)?.next_seq;
            ident_by_stream.insert(stream_id.clone(), ident_id);
            next_seq_by_ident.insert(ident_id, cur_seq);
        }
    }

    let ts = now_unix();
    let conn = store.connection();
    conn.execute_batch("BEGIN TRANSACTION;")?;

    let tx_res: Result<()> = (|| {
        let mut ins_node = conn.prepare(
            "INSERT INTO nodes (identity_id, seq, op, id, type, name, properties, timestamp, is_latest)
             VALUES (?1, ?2, 'upsert', ?3, ?4, ?5, ?6, ?7, 1)",
        )?;
        let mut mark_node_old = conn.prepare(
            "UPDATE nodes SET is_latest = 0 WHERE identity_id = ?1 AND id = ?2 AND is_latest = 1",
        )?;
        let mut seen_nodes: HashSet<(i64, String)> = HashSet::new();

        let mut push_node = |ident_id: i64,
                             node_id: &str,
                             node_type: &str,
                             name: &str,
                             props: &Value|
         -> Result<()> {
            if !seen_nodes.insert((ident_id, node_id.to_string())) {
                mark_node_old.execute(params![ident_id, node_id])?;
            }
            let seq = next_seq_by_ident.entry(ident_id).or_insert(0);
            let canon = canonical_json_string(props)?;
            ins_node.execute(params![
                ident_id,
                *seq as i64,
                node_id,
                node_type,
                name,
                canon,
                ts
            ])?;
            *seq += 1;
            report.nodes_loaded += 1;
            Ok(())
        };

        // Phase 1: Insert all schema nodes across all payloads
        for (stream_id, data) in &payloads {
            let ident_id = ident_by_stream[stream_id];

            // 1a. SchemaStream / DataStream descriptor node
            let stream_name = data
                .get("name")
                .and_then(|v| v.as_str())
                .unwrap_or(stream_id.as_str());
            let nodes_arr = data.get("nodes").and_then(|v| v.as_array());
            let is_schema = stream_id.starts_with("stream_schema_")
                || data.get("kcats_module").is_some_and(|v| v.is_object())
                || data.get("kcats_modules").is_some_and(|v| v.as_array().is_some_and(|a| !a.is_empty()))
                || nodes_arr.is_some_and(|arr| {
                    arr.iter().any(|n| {
                        matches!(
                            n.get("type").and_then(|v| v.as_str()),
                            Some(
                                "NodeType"
                                    | "RelationType"
                                    | "DerivedRelation"
                                    | "ValueType"
                                    | "NamedQuery"
                                    | "PathSummary"
                                    | "QueryFunction"
                                    | "KcatsModule"
                            )
                        )
                    })
                });
            let stream_type = if is_schema {
                "SchemaStream"
            } else {
                "DataStream"
            };
            let stream_props = json!({
                "stream_id": stream_id,
                "description": data.get("description").and_then(|v| v.as_str()).unwrap_or(""),
                "icon": data.get("icon").and_then(|v| v.as_str()).unwrap_or("📦"),
                "queries": data.get("queries").cloned().unwrap_or_else(|| json!([])),
                "functions": data.get("functions").cloned().unwrap_or_else(|| json!([])),
                "path_summaries": data.get("path_summaries").cloned().unwrap_or_else(|| json!([])),
            });
            push_node(ident_id, stream_id, stream_type, stream_name, &stream_props)?;

            // 1b. Declared schema nodes (NodeType, RelationType, DerivedRelation, ValueType, ...)
            if let Some(arr) = nodes_arr {
                for n in arr {
                    let Some(nid) = n.get("id").and_then(|v| v.as_str()) else {
                        continue;
                    };
                    let ntype = n.get("type").and_then(|v| v.as_str()).unwrap_or("Concept");
                    let nname = n.get("name").and_then(|v| v.as_str()).unwrap_or(nid);
                    let mut n_props = n
                        .get("properties")
                        .and_then(|v| v.as_object())
                        .cloned()
                        .unwrap_or_else(Map::new);
                    n_props
                        .entry("stream_id".to_string())
                        .or_insert_with(|| Value::String(stream_id.clone()));
                    push_node(ident_id, nid, ntype, nname, &Value::Object(n_props))?;
                }
            }

            // 1c. Queries -> QueryFunction nodes
            if let Some(arr) = data.get("queries").and_then(|v| v.as_array()) {
                for q in arr {
                    let q_name = q.get("name").and_then(|v| v.as_str()).unwrap_or("query");
                    let qid = q
                        .get("id")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| format!("query_{}_{}", stream_id, slugify(q_name)));
                    let q_props = json!({
                        "name": q_name,
                        "description": q.get("description").and_then(|v| v.as_str()).unwrap_or(""),
                        "implementation_type": "cypher",
                        "cypher": q.get("cypher").and_then(|v| v.as_str()).unwrap_or(""),
                        "python_handler": "",
                        "params": q.get("params").cloned().unwrap_or_else(|| json!({})),
                        "returns": q.get("returns").cloned().unwrap_or_else(|| json!({})),
                        "stream_id": stream_id,
                    });
                    push_node(ident_id, &qid, "QueryFunction", q_name, &q_props)?;
                }
            }

            // 1d. Functions -> QueryFunction nodes
            if let Some(arr) = data.get("functions").and_then(|v| v.as_array()) {
                for func in arr {
                    let f_name = func.get("name").and_then(|v| v.as_str()).unwrap_or("func");
                    let fid = func
                        .get("id")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| format!("func_{}_{}", stream_id, slugify(f_name)));
                    let f_props = json!({
                        "name": f_name,
                        "description": func.get("description").and_then(|v| v.as_str()).unwrap_or(""),
                        "implementation_type": func.get("implementation_type").and_then(|v| v.as_str()).unwrap_or("cypher"),
                        "cypher": func.get("cypher").and_then(|v| v.as_str()).unwrap_or(""),
                        "python_handler": func.get("python_handler").and_then(|v| v.as_str()).unwrap_or(""),
                        "params": func.get("params").cloned().unwrap_or_else(|| json!({})),
                        "returns": func.get("returns").cloned().unwrap_or_else(|| json!({})),
                        "stream_id": stream_id,
                    });
                    push_node(ident_id, &fid, "QueryFunction", f_name, &f_props)?;
                }
            }

            // 1e. Path summaries -> PathSummary nodes
            if let Some(arr) = data.get("path_summaries").and_then(|v| v.as_array()) {
                for ps in arr {
                    let ps_summary = ps
                        .get("summary")
                        .and_then(|v| v.as_str())
                        .unwrap_or("summary");
                    let psid = ps
                        .get("id")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| format!("summary_{}_{}", stream_id, slugify(ps_summary)));
                    let ps_props = json!({
                        "summary": ps_summary,
                        "pattern": ps.get("pattern").and_then(|v| v.as_str()).unwrap_or(""),
                        "description": ps.get("description").and_then(|v| v.as_str()).unwrap_or(""),
                        "stream_id": stream_id,
                    });
                    push_node(ident_id, &psid, "PathSummary", ps_summary, &ps_props)?;
                }
            }

            // 1f. Schema-packaged kcats modules (`kcats_module` / `kcats_modules`) -> KcatsModule nodes
            let mut kcats_mods: Vec<(&Value, bool)> = Vec::new();
            if let Some(m) = data.get("kcats_module").filter(|v| v.is_object()) {
                kcats_mods.push((m, true));
            }
            if let Some(arr) = data.get("kcats_modules").and_then(|v| v.as_array()) {
                for m in arr {
                    if m.is_object() {
                        kcats_mods.push((m, false));
                    }
                }
            }
            for (km, is_singular) in kcats_mods {
                let m_name = km
                    .get("name")
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or(stream_name);
                let mid = km
                    .get("id")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string())
                    .unwrap_or_else(|| {
                        if is_singular {
                            format!("module_{stream_id}")
                        } else {
                            format!("module_{}_{}", stream_id, slugify(m_name))
                        }
                    });
                let schemas_val = km
                    .get("schemas")
                    .cloned()
                    .unwrap_or_else(|| json!([stream_id]));
                let m_props = json!({
                    "name": m_name,
                    "description": km.get("description").and_then(|v| v.as_str()).unwrap_or(""),
                    "code": km.get("code").and_then(|v| v.as_str()).unwrap_or(""),
                    "suggest": km.get("suggest").and_then(|v| v.as_str()).unwrap_or(""),
                    "schemas": schemas_val,
                    "stream_id": stream_id,
                });
                push_node(ident_id, &mid, "KcatsModule", m_name, &m_props)?;
            }
        }
        drop(ins_node);
        drop(mark_node_old);

        // Phase 2: Insert all schema edges across all payloads
        let mut ins_edge = conn.prepare(
            "INSERT INTO edges (identity_id, seq, op, edge_id, source_id, target_id, relation, properties, timestamp, is_latest)
             VALUES (?1, ?2, 'upsert', ?3, ?4, ?5, ?6, ?7, ?8, 1)",
        )?;
        let mut seen_edge_keys: HashMap<(i64, String), usize> = HashMap::new();
        let mut seen_exact_edges: HashSet<(String, String, String, String)> = HashSet::new();

        let mut push_edge = |ident_id: i64,
                             source_id: &str,
                             relation: &str,
                             target_id: &str,
                             props: &Value|
         -> Result<()> {
            let canon = canonical_json_string(props)?;
            if !seen_exact_edges.insert((
                source_id.to_string(),
                target_id.to_string(),
                relation.to_string(),
                canon.clone(),
            )) {
                return Ok(());
            }
            let base_eid = default_edge_id(source_id, relation, target_id);
            let count = seen_edge_keys
                .entry((ident_id, base_eid.clone()))
                .and_modify(|c| *c += 1)
                .or_insert(0);
            let eid = if *count == 0 {
                base_eid
            } else {
                format!("{base_eid}_{count}")
            };
            let seq = next_seq_by_ident.entry(ident_id).or_insert(0);
            ins_edge.execute(params![
                ident_id,
                *seq as i64,
                eid,
                source_id,
                target_id,
                relation,
                canon,
                ts
            ])?;
            *seq += 1;
            report.edges_loaded += 1;
            Ok(())
        };

        for (stream_id, data) in &payloads {
            let ident_id = ident_by_stream[stream_id];
            let stream_ref_props = json!({ "stream_id": stream_id });

            if let Some(arr) = data.get("nodes").and_then(|v| v.as_array()) {
                for n in arr {
                    let Some(nid) = n.get("id").and_then(|v| v.as_str()) else {
                        continue;
                    };
                    match n.get("type").and_then(|v| v.as_str()) {
                        Some("NodeType" | "Type" | "ValueType") => {
                            push_edge(ident_id, stream_id, "defines_type", nid, &stream_ref_props)?;
                        }
                        Some("RelationType" | "DerivedRelation") => {
                            push_edge(
                                ident_id,
                                stream_id,
                                "defines_relation",
                                nid,
                                &stream_ref_props,
                            )?;
                        }
                        Some("KcatsModule") => {
                            push_edge(ident_id, nid, "part_of", stream_id, &stream_ref_props)?;
                        }
                        _ => {}
                    }
                }
            }

            let mut kcats_mod_ids: Vec<String> = Vec::new();
            if let Some(m) = data.get("kcats_module").filter(|v| v.is_object()) {
                let mid = m
                    .get("id")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string())
                    .unwrap_or_else(|| format!("module_{stream_id}"));
                kcats_mod_ids.push(mid);
            }
            if let Some(arr) = data.get("kcats_modules").and_then(|v| v.as_array()) {
                for m in arr {
                    if m.is_object() {
                        let m_name = m
                            .get("name")
                            .and_then(|v| v.as_str())
                            .filter(|s| !s.trim().is_empty())
                            .unwrap_or(stream_id.as_str());
                        let mid = m
                            .get("id")
                            .and_then(|v| v.as_str())
                            .map(|s| s.to_string())
                            .unwrap_or_else(|| format!("module_{}_{}", stream_id, slugify(m_name)));
                        kcats_mod_ids.push(mid);
                    }
                }
            }
            for mid in kcats_mod_ids {
                push_edge(ident_id, &mid, "part_of", stream_id, &stream_ref_props)?;
            }

            if let Some(arr) = data.get("queries").and_then(|v| v.as_array()) {
                for q in arr {
                    let q_name = q.get("name").and_then(|v| v.as_str()).unwrap_or("query");
                    let qid = q
                        .get("id")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| format!("query_{}_{}", stream_id, slugify(q_name)));
                    push_edge(
                        ident_id,
                        stream_id,
                        "defines_function",
                        &qid,
                        &stream_ref_props,
                    )?;
                    push_edge(
                        ident_id,
                        stream_id,
                        "defines_query",
                        &qid,
                        &stream_ref_props,
                    )?;
                }
            }

            if let Some(arr) = data.get("functions").and_then(|v| v.as_array()) {
                for func in arr {
                    let f_name = func.get("name").and_then(|v| v.as_str()).unwrap_or("func");
                    let fid = func
                        .get("id")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| format!("func_{}_{}", stream_id, slugify(f_name)));
                    push_edge(
                        ident_id,
                        stream_id,
                        "defines_function",
                        &fid,
                        &stream_ref_props,
                    )?;
                    if let Some(ops) = func.get("operates_on").and_then(|v| v.as_array()) {
                        for op in ops {
                            if let Some(op_s) = op.as_str() {
                                if let Some(op_id) = resolve_type_node_id(conn, op_s) {
                                    push_edge(
                                        ident_id,
                                        &fid,
                                        "operates_on",
                                        &op_id,
                                        &stream_ref_props,
                                    )?;
                                }
                            }
                        }
                    }
                    if let Some(rets) = func.get("returns_type").and_then(|v| v.as_array()) {
                        for ret in rets {
                            if let Some(ret_s) = ret.as_str() {
                                if let Some(ret_id) = resolve_type_node_id(conn, ret_s) {
                                    push_edge(
                                        ident_id,
                                        &fid,
                                        "returns_type",
                                        &ret_id,
                                        &stream_ref_props,
                                    )?;
                                }
                            }
                        }
                    }
                }
            }

            if let Some(arr) = data.get("path_summaries").and_then(|v| v.as_array()) {
                for ps in arr {
                    let ps_summary = ps
                        .get("summary")
                        .and_then(|v| v.as_str())
                        .unwrap_or("summary");
                    let psid = ps
                        .get("id")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| format!("summary_{}_{}", stream_id, slugify(ps_summary)));
                    push_edge(
                        ident_id,
                        stream_id,
                        "defines_summary",
                        &psid,
                        &stream_ref_props,
                    )?;
                }
            }

            if let Some(deps) = data.get("dependencies").and_then(|v| v.as_array()) {
                for dep in deps {
                    if let Some(dep_id) = dep.as_str() {
                        push_edge(ident_id, stream_id, "depends_on", dep_id, &stream_ref_props)?;
                    }
                }
            }

            if let Some(arr) = data.get("edges").and_then(|v| v.as_array()) {
                for e in arr {
                    let (Some(src), Some(dst), Some(rel)) = (
                        e.get("source_id").and_then(|v| v.as_str()),
                        e.get("target_id").and_then(|v| v.as_str()),
                        e.get("relation").and_then(|v| v.as_str()),
                    ) else {
                        continue;
                    };
                    let mut e_props = e
                        .get("properties")
                        .and_then(|v| v.as_object())
                        .cloned()
                        .unwrap_or_else(Map::new);
                    e_props
                        .entry("stream_id".to_string())
                        .or_insert_with(|| Value::String(stream_id.clone()));
                    push_edge(ident_id, src, rel, dst, &Value::Object(e_props))?;
                }
            }

            report.streams_loaded += 1;
        }
        drop(ins_edge);

        let mut upd_seq =
            conn.prepare("UPDATE identities SET next_seq = ?1, updated_at = ?2 WHERE id = ?3")?;
        for (ident_id, seq) in &next_seq_by_ident {
            upd_seq.execute(params![*seq as i64, ts, *ident_id])?;
        }
        Ok(())
    })();

    match tx_res {
        Ok(()) => {
            conn.execute_batch("COMMIT;")?;
            Ok(report)
        }
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK;");
            Err(e)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn loads_schemas_directory_and_is_idempotent() {
        let schemas_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .join("schemas");
        let mut store = GraphStore::open_in_memory().unwrap();

        let r1 = store.load_schema_path(&schemas_dir).unwrap();
        assert!(r1.streams_loaded >= 19, "expected >=19 schema streams, got {r1:?}");
        assert_eq!(r1.streams_skipped, 0);
        assert!(r1.nodes_loaded > 200);
        assert!(r1.edges_loaded > 400);

        // Verify SubverseIdentity NodeType and schema edges are queryable via Cypher
        let res = store
            .execute_cypher(
                "MATCH (s:SchemaStream)-[:defines_type]->(nt:NodeType {name: 'SubverseIdentity'}) RETURN s.id AS sid, nt.id AS ntid",
                &HashMap::new(),
            )
            .unwrap();
        assert_eq!(res.rows.len(), 1);
        assert_eq!(res.rows[0]["sid"], json!("stream_schema_subverse_public_v1"));
        assert_eq!(res.rows[0]["ntid"], json!("node_subverse_identity"));

        // Second call should skip every stream idempotently
        let r2 = store.load_schema_path(&schemas_dir).unwrap();
        assert_eq!(r2.streams_loaded, 0);
        assert_eq!(r2.streams_skipped, r1.streams_loaded);
        assert_eq!(r2.nodes_loaded, 0);
        assert_eq!(r2.edges_loaded, 0);
    }

    #[test]
    fn loads_kcats_module_in_schema_stream() {
        let schemas_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .join("schemas");
        let mut store = GraphStore::open_in_memory().unwrap();
        store.load_schema_path(&schemas_dir).unwrap();

        let res = store
            .execute_cypher(
                "MATCH (m:KcatsModule)-[:part_of]->(s:SchemaStream {id: 'stream_schema_subverse_backup_v1'}) RETURN m.id AS mid, m.name AS name, m.code AS code",
                &HashMap::new(),
            )
            .unwrap();
        assert_eq!(res.rows.len(), 1);
        assert_eq!(
            res.rows[0]["mid"],
            json!("module_stream_schema_subverse_backup_v1")
        );
        assert!(res.rows[0]["code"]
            .as_str()
            .is_some_and(|c| c.contains("backup-targets")));
    }
}
