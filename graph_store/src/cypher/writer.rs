//! Write Cypher executor (`CREATE`, `MERGE`, `SET`, `DELETE`, `DETACH DELETE`).
//!
//! Supports both:
//! - Append-only `GraphStore` (every `CREATE`/`MERGE`/`SET` appends an immutable `upsert`
//!   event to `stream_id`; every `DELETE`/`DETACH DELETE` appends `tombstone` events).
//! - Legacy mutable SQLite tables (`nodes`/`edges`) for compatibility with existing `graph.db`.

use crate::canonical::{canonical_json_string, default_edge_id};
use crate::cypher::compiler::CompileConfig;
use crate::cypher::executor::{execute_cypher, CypherResult};
use crate::cypher::parser::{
    parse_cypher, parse_literal_value, substitute_cypher_params, CypherQuery, EdgeDirection,
    NodePattern, PathElement,
};
use crate::error::Result;
use crate::store::GraphStore;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};
use std::collections::HashMap;

pub enum WriteTarget<'a> {
    AppendOnly {
        store: &'a mut GraphStore,
        stream_id: &'a str,
        timestamp: i64,
    },
    Legacy {
        conn: &'a Connection,
        timestamp: i64,
    },
}

impl<'a> WriteTarget<'a> {
    fn conn(&self) -> &Connection {
        match self {
            WriteTarget::AppendOnly { store, .. } => store.connection(),
            WriteTarget::Legacy { conn, .. } => conn,
        }
    }

    fn compile_config(&self) -> CompileConfig {
        match self {
            WriteTarget::AppendOnly { .. } => CompileConfig::default(),
            WriteTarget::Legacy { .. } => CompileConfig::legacy_tables(),
        }
    }

    fn tables(&self) -> (&'static str, &'static str) {
        match self {
            WriteTarget::AppendOnly { .. } => ("current_nodes", "current_edges"),
            WriteTarget::Legacy { .. } => ("nodes", "edges"),
        }
    }

    fn find_node(
        &self,
        id: Option<&str>,
        label: Option<&str>,
        name: Option<&str>,
    ) -> Result<Option<(String, String, String, Map<String, Value>)>> {
        let (nodes_tbl, _) = self.tables();
        let row: Option<(String, String, String, String)> = if let Some(nid) = id {
            self.conn()
                .query_row(
                    &format!("SELECT id, type, name, properties FROM {nodes_tbl} WHERE id = ?1 LIMIT 1"),
                    params![nid],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
                )
                .optional()?
        } else if let (Some(lbl), Some(nm)) = (label, name) {
            self.conn()
                .query_row(
                    &format!("SELECT id, type, name, properties FROM {nodes_tbl} WHERE type = ?1 AND name = ?2 LIMIT 1"),
                    params![lbl, nm],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
                )
                .optional()?
        } else if let Some(nm) = name {
            self.conn()
                .query_row(
                    &format!("SELECT id, type, name, properties FROM {nodes_tbl} WHERE name = ?1 LIMIT 1"),
                    params![nm],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
                )
                .optional()?
        } else {
            None
        };

        Ok(row.map(|(id, ty, nm, p_str)| {
            let map = match serde_json::from_str::<Value>(&p_str) {
                Ok(Value::Object(m)) => m,
                _ => Map::new(),
            };
            (id, ty, nm, map)
        }))
    }

    fn edge_exists(&self, src: &str, rel: &str, dst: &str) -> Result<bool> {
        let (_, edges_tbl) = self.tables();
        let found: Option<i64> = self
            .conn()
            .query_row(
                &format!(
                    "SELECT 1 FROM {edges_tbl} WHERE source_id = ?1 AND relation = ?2 AND target_id = ?3 LIMIT 1"
                ),
                params![src, rel, dst],
                |r| r.get(0),
            )
            .optional()?;
        Ok(found.is_some())
    }

    fn upsert_node(
        &mut self,
        node_id: &str,
        node_type: &str,
        name: &str,
        props: &Map<String, Value>,
    ) -> Result<()> {
        let props_val = Value::Object(props.clone());
        match self {
            WriteTarget::AppendOnly {
                store,
                stream_id,
                timestamp,
            } => {
                store.append_node_upsert(stream_id, node_id, node_type, name, &props_val, *timestamp)?;
                Ok(())
            }
            WriteTarget::Legacy { conn, timestamp } => {
                let canon = canonical_json_string(&props_val)?;
                conn.execute(
                    "INSERT INTO nodes (id, type, name, properties, updated_at)
                     VALUES (?1, ?2, ?3, ?4, ?5)
                     ON CONFLICT(id) DO UPDATE SET
                       type = excluded.type,
                       name = excluded.name,
                       properties = excluded.properties,
                       updated_at = excluded.updated_at",
                    params![node_id, node_type, name, canon, *timestamp],
                )?;
                Ok(())
            }
        }
    }

    fn upsert_edge(
        &mut self,
        src: &str,
        rel: &str,
        dst: &str,
        props: &Map<String, Value>,
    ) -> Result<String> {
        let props_val = Value::Object(props.clone());
        match self {
            WriteTarget::AppendOnly {
                store,
                stream_id,
                timestamp,
            } => {
                let (_, eid) = store.append_edge_upsert(
                    stream_id, None, src, rel, dst, &props_val, *timestamp,
                )?;
                Ok(eid)
            }
            WriteTarget::Legacy { conn, .. } => {
                let canon = canonical_json_string(&props_val)?;
                conn.execute(
                    "INSERT OR IGNORE INTO edges (source_id, target_id, relation, properties)
                     VALUES (?1, ?2, ?3, ?4)",
                    params![src, dst, rel, canon],
                )?;
                Ok(default_edge_id(src, rel, dst))
            }
        }
    }

    fn delete_node(&mut self, node_id: &str, detach: bool) -> Result<()> {
        match self {
            WriteTarget::AppendOnly {
                store,
                stream_id,
                timestamp,
            } => {
                if detach {
                    // Tombstone all live incident edges in this stream first
                    let incident: Vec<(String, String, String, String)> = {
                        let mut stmt = store.connection().prepare(
                            "SELECT e.edge_id, e.source_id, e.relation, e.target_id
                             FROM current_edges e
                             JOIN identities i ON e.identity_id = i.id
                             WHERE i.identifier = ?1 AND (e.source_id = ?2 OR e.target_id = ?2)",
                        )?;
                        let rows = stmt.query_map(params![*stream_id, node_id], |r| {
                            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
                        })?;
                        let mut out = Vec::new();
                        for r in rows {
                            out.push(r?);
                        }
                        out
                    };
                    for (eid, src, rel, dst) in incident {
                        store.append_edge_tombstone(stream_id, &eid, &src, &rel, &dst, *timestamp)?;
                    }
                }
                store.append_node_tombstone(stream_id, node_id, *timestamp)?;
                Ok(())
            }
            WriteTarget::Legacy { conn, .. } => {
                if detach {
                    conn.execute(
                        "DELETE FROM edges WHERE source_id = ?1 OR target_id = ?1",
                        params![node_id],
                    )?;
                }
                conn.execute("DELETE FROM nodes WHERE id = ?1", params![node_id])?;
                Ok(())
            }
        }
    }

    fn delete_edge(&mut self, src: &str, rel: &str, dst: &str) -> Result<()> {
        match self {
            WriteTarget::AppendOnly {
                store,
                stream_id,
                timestamp,
            } => {
                let edge_ids: Vec<String> = {
                    let mut stmt = store.connection().prepare(
                        "SELECT e.edge_id
                         FROM current_edges e
                         JOIN identities i ON e.identity_id = i.id
                         WHERE i.identifier = ?1 AND e.source_id = ?2 AND e.relation = ?3 AND e.target_id = ?4",
                    )?;
                    let rows = stmt.query_map(params![*stream_id, src, rel, dst], |r| r.get(0))?;
                    let mut out = Vec::new();
                    for r in rows {
                        out.push(r?);
                    }
                    out
                };
                for eid in edge_ids {
                    store.append_edge_tombstone(stream_id, &eid, src, rel, dst, *timestamp)?;
                }
                Ok(())
            }
            WriteTarget::Legacy { conn, .. } => {
                conn.execute(
                    "DELETE FROM edges WHERE source_id = ?1 AND relation = ?2 AND target_id = ?3",
                    params![src, rel, dst],
                )?;
                Ok(())
            }
        }
    }
}

fn slugify(text: &str) -> String {
    let mut out = String::new();
    let mut prev_us = false;
    for ch in text.chars() {
        if ch.is_ascii_alphanumeric() {
            out.push(ch.to_ascii_lowercase());
            prev_us = false;
        } else if !prev_us && !out.is_empty() {
            out.push('_');
            prev_us = true;
        }
    }
    out.trim_matches('_').to_string()
}

fn generate_node_id(label: &str, name: &str, seq_hint: usize) -> String {
    let prefix = if label.is_empty() {
        "node".to_string()
    } else {
        slugify(label)
    };
    let suffix = if !name.is_empty() {
        slugify(name)
    } else {
        format!("n{seq_hint}")
    };
    format!("{prefix}_{suffix}")
}

fn extract_node_fields(
    np: &NodePattern,
    seq_hint: usize,
) -> (Option<String>, String, String, Map<String, Value>) {
    let mut props = Map::new();
    let mut explicit_id: Option<String> = None;
    let mut name = String::new();
    let mut node_type = np.label.clone().unwrap_or_else(|| "Concept".to_string());

    for (k, v) in &np.props {
        match k.as_str() {
            "id" => {
                if let Some(s) = v.as_str() {
                    explicit_id = Some(s.to_string());
                }
            }
            "name" => {
                if let Some(s) = v.as_str() {
                    name = s.to_string();
                } else {
                    name = v.to_string();
                }
            }
            "type" => {
                if let Some(s) = v.as_str() {
                    node_type = s.to_string();
                }
            }
            _ => {
                props.insert(k.clone(), v.clone());
            }
        }
    }
    let _ = seq_hint;
    (explicit_id, node_type, name, props)
}

fn node_value_to_obj(id: &str, node_type: &str, name: &str, props: &Map<String, Value>) -> Value {
    json!({
        "id": id,
        "type": node_type,
        "name": name,
        "properties": Value::Object(props.clone()),
    })
}

fn apply_path_write(
    target: &mut WriteTarget<'_>,
    elems: &[PathElement],
    is_merge: bool,
    scope: &mut HashMap<String, Value>,
    gen_counter: &mut usize,
) -> Result<()> {
    let mut resolved_node_ids: Vec<String> = Vec::new();

    // 1. Resolve or create all nodes in the pattern
    for elem in elems {
        if let PathElement::Node(np) = elem {
            // If variable is already bound in scope (e.g. from MATCH or earlier CREATE/MERGE), reuse it
            if let Some(var) = &np.var {
                if let Some(existing) = scope.get(var) {
                    if let Some(id) = existing.get("id").and_then(|v| v.as_str()) {
                        resolved_node_ids.push(id.to_string());
                        continue;
                    }
                }
            }

            *gen_counter += 1;
            let (explicit_id, node_type, name, mut props) = extract_node_fields(np, *gen_counter);

            let (final_id, final_type, final_name, final_props) = if is_merge {
                if let Some((eid, etype, ename, mut eprops)) = target.find_node(
                    explicit_id.as_deref(),
                    np.label.as_deref(),
                    if name.is_empty() { None } else { Some(&name) },
                )? {
                    if !props.is_empty() {
                        for (k, v) in props {
                            eprops.insert(k, v);
                        }
                        target.upsert_node(&eid, &etype, &ename, &eprops)?;
                    }
                    (eid, etype, ename, eprops)
                } else {
                    let nid = explicit_id
                        .unwrap_or_else(|| generate_node_id(&node_type, &name, *gen_counter));
                    target.upsert_node(&nid, &node_type, &name, &props)?;
                    (nid, node_type, name, props)
                }
            } else {
                let nid = explicit_id
                    .unwrap_or_else(|| generate_node_id(&node_type, &name, *gen_counter));
                target.upsert_node(&nid, &node_type, &name, &props)?;
                (nid, node_type, name, std::mem::take(&mut props))
            };

            if let Some(var) = &np.var {
                scope.insert(
                    var.clone(),
                    node_value_to_obj(&final_id, &final_type, &final_name, &final_props),
                );
            }
            resolved_node_ids.push(final_id);
        }
    }

    // 2. Resolve or create edges between adjacent nodes
    let mut node_idx = 0usize;
    for elem in elems {
        if let PathElement::Edge(ep) = elem {
            if node_idx + 1 >= resolved_node_ids.len() {
                break;
            }
            let left_id = &resolved_node_ids[node_idx];
            let right_id = &resolved_node_ids[node_idx + 1];
            let (src, dst) = match ep.direction {
                EdgeDirection::Left => (right_id.as_str(), left_id.as_str()),
                EdgeDirection::Right | EdgeDirection::Undirected => {
                    (left_id.as_str(), right_id.as_str())
                }
            };
            let rel = ep
                .relations
                .first()
                .map(|s| s.as_str())
                .unwrap_or("references");

            let props: Map<String, Value> = ep
                .props
                .iter()
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect();

            if !is_merge || !target.edge_exists(src, rel, dst)? {
                target.upsert_edge(src, rel, dst, &props)?;
            }

            if let Some(var) = &ep.var {
                scope.insert(
                    var.clone(),
                    json!({
                        "source_id": src,
                        "target_id": dst,
                        "relation": rel,
                        "properties": Value::Object(props),
                    }),
                );
            }
            node_idx += 1;
        }
    }

    Ok(())
}

/// Executes a write Cypher query (`CREATE`, `MERGE`, `SET`, `DELETE`, `DETACH DELETE`,
/// optionally preceded by `MATCH ... WHERE ...` and followed by `RETURN ...`).
pub fn execute_cypher_write(
    target: &mut WriteTarget<'_>,
    cypher_query: &str,
    params: &HashMap<String, Value>,
) -> Result<CypherResult> {
    let substituted = substitute_cypher_params(cypher_query, params);
    let query = parse_cypher(&substituted)?;
    if !query.is_write() {
        return execute_cypher(target.conn(), &substituted, params, target.compile_config());
    }

    // 1. Evaluate any leading MATCH/WHERE into bound scopes
    let mut scopes: Vec<HashMap<String, Value>> = if !query.paths.is_empty() {
        let mut bound_vars: Vec<String> = Vec::new();
        for path in &query.paths {
            for elem in path {
                match elem {
                    PathElement::Node(n) => {
                        if let Some(v) = &n.var {
                            if !bound_vars.contains(v) {
                                bound_vars.push(v.clone());
                            }
                        }
                    }
                    PathElement::Edge(e) => {
                        if let Some(v) = &e.var {
                            if !bound_vars.contains(v) {
                                bound_vars.push(v.clone());
                            }
                        }
                    }
                }
            }
        }
        if bound_vars.is_empty() {
            vec![HashMap::new()]
        } else {
            let match_ast = CypherQuery {
                paths: query.paths.clone(),
                optional_path_indices: query.optional_path_indices.clone(),
                path_where_clauses: query.path_where_clauses.clone(),
                where_clause: query.where_clause.clone(),
                return_items: bound_vars.clone(),
                ..CypherQuery::default()
            };
            let mut compiler = crate::cypher::CypherCompiler::new(target.compile_config());
            let compiled = compiler.compile(&match_ast)?;
            let res = run_compiled_query(target.conn(), &compiled)?;
            res.rows
                .into_iter()
                .map(|m| m.into_iter().collect())
                .collect()
        }
    } else {
        vec![HashMap::new()]
    };

    // 2. Apply CREATE, MERGE, SET, DELETE per matched scope
    let mut gen_counter = 0usize;
    for scope in &mut scopes {
        for path in &query.creates {
            apply_path_write(target, path, false, scope, &mut gen_counter)?;
        }
        for path in &query.merges {
            apply_path_write(target, path, true, scope, &mut gen_counter)?;
        }
        for (var, prop, val_expr) in &query.sets {
            let val = parse_literal_value(val_expr);
            if let Some(obj_val) = scope.get_mut(var) {
                if let Some(obj) = obj_val.as_object_mut() {
                    if let Some(nid) = obj.get("id").and_then(|v| v.as_str()).map(|s| s.to_string())
                    {
                        let mut ntype = obj
                            .get("type")
                            .and_then(|v| v.as_str())
                            .unwrap_or("Concept")
                            .to_string();
                        let mut nname = obj
                            .get("name")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string();
                        let mut props = obj
                            .get("properties")
                            .and_then(|v| v.as_object())
                            .cloned()
                            .unwrap_or_default();

                        match prop.as_str() {
                            "name" => {
                                nname = val
                                    .as_str()
                                    .map(|s| s.to_string())
                                    .unwrap_or_else(|| val.to_string());
                                obj.insert("name".into(), Value::String(nname.clone()));
                            }
                            "type" => {
                                ntype = val
                                    .as_str()
                                    .map(|s| s.to_string())
                                    .unwrap_or_else(|| val.to_string());
                                obj.insert("type".into(), Value::String(ntype.clone()));
                            }
                            _ => {
                                props.insert(prop.clone(), val);
                                obj.insert("properties".into(), Value::Object(props.clone()));
                            }
                        }
                        target.upsert_node(&nid, &ntype, &nname, &props)?;
                    }
                }
            }
        }
        for var in &query.deletes {
            if let Some(val) = scope.get(var).cloned() {
                if let Some(nid) = val.get("id").and_then(|v| v.as_str()) {
                    target.delete_node(nid, query.detach_delete)?;
                } else if let (Some(src), Some(rel), Some(dst)) = (
                    val.get("source_id").and_then(|v| v.as_str()),
                    val.get("relation").and_then(|v| v.as_str()),
                    val.get("target_id").and_then(|v| v.as_str()),
                ) {
                    target.delete_edge(src, rel, dst)?;
                }
            }
        }
    }

    // 3. Project RETURN items (if any)
    if query.return_items.is_empty() {
        return Ok(CypherResult {
            columns: vec!["affected".to_string()],
            rows: vec![{
                let mut m = Map::new();
                m.insert("affected".to_string(), json!(scopes.len()));
                m
            }],
            sql: "-- write cypher executed".to_string(),
        });
    }

    let mut columns = Vec::new();
    let mut out_rows = Vec::new();
    let re_as = regex::Regex::new(r"(?i)^(.+?)\s+AS\s+([a-zA-Z_][a-zA-Z0-9_]*)$").unwrap();

    for (r_idx, scope) in scopes.iter().enumerate() {
        let mut row = Map::new();
        for item in &query.return_items {
            let trimmed = item.trim();
            let (expr, alias) = if let Some(caps) = re_as.captures(trimmed) {
                (caps[1].trim().to_string(), caps[2].trim().to_string())
            } else {
                (trimmed.to_string(), trimmed.to_string())
            };
            if r_idx == 0 {
                columns.push(alias.clone());
            }
            let val = eval_scope_expr(scope, &expr);
            row.insert(alias, val);
        }
        out_rows.push(row);
    }

    Ok(CypherResult {
        columns,
        rows: out_rows,
        sql: "-- write cypher executed".to_string(),
    })
}

fn eval_scope_expr(scope: &HashMap<String, Value>, expr: &str) -> Value {
    if let Some(v) = scope.get(expr) {
        return v.clone();
    }
    if let Some(dot) = expr.find('.') {
        let var = &expr[..dot];
        let prop = &expr[dot + 1..];
        if let Some(obj) = scope.get(var).and_then(|v| v.as_object()) {
            if let Some(direct) = obj.get(prop) {
                return direct.clone();
            }
            if let Some(p) = obj
                .get("properties")
                .and_then(|v| v.as_object())
                .and_then(|m| m.get(prop))
            {
                return p.clone();
            }
        }
    }
    Value::Null
}

fn run_compiled_query(
    conn: &Connection,
    compiled: &crate::cypher::CompiledQuery,
) -> Result<CypherResult> {
    let mut stmt = conn.prepare(&compiled.sql)?;
    let mut rows = Vec::new();
    let mut sql_rows = stmt.query([])?;
    while let Some(row) = sql_rows.next()? {
        let mut obj = Map::with_capacity(compiled.columns.len());
        for (idx, col_name) in compiled.columns.iter().enumerate() {
            let val = match row.get_ref(idx)? {
                rusqlite::types::ValueRef::Null => Value::Null,
                rusqlite::types::ValueRef::Integer(i) => Value::Number(i.into()),
                rusqlite::types::ValueRef::Real(f) => serde_json::Number::from_f64(f)
                    .map(Value::Number)
                    .unwrap_or(Value::Null),
                rusqlite::types::ValueRef::Text(bytes) => {
                    let s = String::from_utf8_lossy(bytes).into_owned();
                    if compiled.json_columns.contains(col_name) {
                        serde_json::from_str(&s).unwrap_or(Value::String(s))
                    } else {
                        Value::String(s)
                    }
                }
                rusqlite::types::ValueRef::Blob(b) => Value::String(hex::encode(b)),
            };
            obj.insert(col_name.clone(), val);
        }
        rows.push(obj);
    }
    Ok(CypherResult {
        columns: compiled.columns.clone(),
        rows,
        sql: compiled.sql.clone(),
    })
}
