//! C-ABI Foreign Function Interface (FFI) for `graph_store`.
//!
//! Designed for zero-dependency `ctypes` loading from Python (works across all
//! Python 3.x versions including 3.14 without PyO3/ABI coupling) and easy reuse
//! from C/Go/JNI.
//!
//! Every JSON-returning function returns a newly allocated UTF-8 C string of the form:
//!   `{"ok": <value>}` or `{"error": "<message>"}`
//! Callers MUST free returned strings with [`gs_free_string`].

use crate::activation::{spreading_activation, ActivationConfig};
use crate::crypto::{StreamHead, StreamKey};
use crate::cypher::{
    compile_cypher_to_sql, execute_cypher, execute_cypher_write, expand_all_macros,
    load_inverses_from_db, load_macros_from_db, CompileConfig, WriteTarget,
};
use crate::error::{Result, StoreError};
use crate::merkle::Hash;
use crate::migrate::migrate_legacy_db;
use crate::store::{GraphStore, VerifiedChunk};
use ed25519_dalek::SigningKey;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::os::raw::c_char;
use std::panic::{catch_unwind, AssertUnwindSafe};

pub struct GraphStoreHandle {
    store: Option<GraphStore>,
    /// Used when opening an existing legacy SQLite DB (which has `nodes`/`edges`
    /// without the append-only `current_nodes`/`current_edges` views).
    legacy_conn: Option<Connection>,
    is_legacy: bool,
}

impl GraphStoreHandle {
    fn conn(&self) -> Result<&Connection> {
        if let Some(s) = &self.store {
            Ok(s.connection())
        } else if let Some(c) = &self.legacy_conn {
            Ok(c)
        } else {
            Err(StoreError::InvalidData("closed handle".into()))
        }
    }

    fn store_mut(&mut self) -> Result<&mut GraphStore> {
        self.store.as_mut().ok_or_else(|| {
            StoreError::InvalidData(
                "operation requires an append-only graph_store DB (not legacy schema)".into(),
            )
        })
    }

    fn store_ref(&self) -> Result<&GraphStore> {
        self.store.as_ref().ok_or_else(|| {
            StoreError::InvalidData(
                "operation requires an append-only graph_store DB (not legacy schema)".into(),
            )
        })
    }

    fn compile_config(&self) -> CompileConfig {
        if self.is_legacy {
            CompileConfig::legacy_tables()
        } else {
            CompileConfig::default()
        }
    }

    fn tables(&self) -> (&'static str, &'static str) {
        if self.is_legacy {
            ("nodes", "edges")
        } else {
            ("current_nodes", "current_edges")
        }
    }
}

fn cstr_to_str<'a>(ptr: *const c_char) -> Result<&'a str> {
    if ptr.is_null() {
        return Err(StoreError::InvalidData("null string pointer".into()));
    }
    unsafe { CStr::from_ptr(ptr) }
        .to_str()
        .map_err(|e| StoreError::InvalidData(format!("invalid UTF-8: {e}")))
}

fn opt_cstr<'a>(ptr: *const c_char) -> Result<Option<&'a str>> {
    if ptr.is_null() {
        return Ok(None);
    }
    let s = cstr_to_str(ptr)?;
    if s.is_empty() {
        Ok(None)
    } else {
        Ok(Some(s))
    }
}

fn to_cstring_envelope(res: Result<Value>) -> *mut c_char {
    let payload = match res {
        Ok(v) => json!({ "ok": v }),
        Err(e) => json!({ "error": e.to_string() }),
    };
    let s = payload.to_string();
    CString::new(s)
        .unwrap_or_else(|_| CString::new(r#"{"error":"interior NUL in response"}"#).unwrap())
        .into_raw()
}

fn ffi_guard<F: FnOnce() -> Result<Value>>(f: F) -> *mut c_char {
    match catch_unwind(AssertUnwindSafe(f)) {
        Ok(res) => to_cstring_envelope(res),
        Err(_) => to_cstring_envelope(Err(StoreError::InvalidData(
            "panic across FFI boundary".into(),
        ))),
    }
}

fn parse_32_hex(hex_str: &str) -> Result<[u8; 32]> {
    let bytes = hex::decode(hex_str)?;
    bytes
        .try_into()
        .map_err(|_| StoreError::InvalidKey("expected 32-byte (64-hex-char) key".into()))
}

/// Frees a C string allocated by any `gs_*` function.
#[no_mangle]
pub extern "C" fn gs_free_string(ptr: *mut c_char) {
    if !ptr.is_null() {
        unsafe {
            let _ = CString::from_raw(ptr);
        }
    }
}

/// Opens a SQLite graph database.
///
/// If `db_path` is `":memory:"`, creates a fresh in-memory append-only `GraphStore`.
/// If `db_path` points to an existing legacy `graph_node` DB (has `nodes` table without
/// `current_nodes` view), opens it in legacy-compatible read/query mode without mutating its schema.
/// Otherwise opens/initializes an append-only `GraphStore`.
#[no_mangle]
pub extern "C" fn gs_open(db_path: *const c_char) -> *mut GraphStoreHandle {
    let res = catch_unwind(AssertUnwindSafe(|| -> Result<GraphStoreHandle> {
        let path = cstr_to_str(db_path)?;
        if path == ":memory:" {
            let store = GraphStore::open_in_memory()?;
            return Ok(GraphStoreHandle {
                store: Some(store),
                legacy_conn: None,
                is_legacy: false,
            });
        }

        // Probe whether this file already exists with legacy schema
        let probe = Connection::open(path)?;
        let _ = probe.busy_timeout(std::time::Duration::from_millis(5000));
        let has_current_view: bool = probe
            .query_row(
                "SELECT 1 FROM sqlite_master WHERE type='view' AND name='current_nodes'",
                [],
                |_| Ok(()),
            )
            .optional()?
            .is_some();
        let has_nodes_table: bool = probe
            .query_row(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'",
                [],
                |_| Ok(()),
            )
            .optional()?
            .is_some();

        if has_nodes_table && !has_current_view {
            Ok(GraphStoreHandle {
                store: None,
                legacy_conn: Some(probe),
                is_legacy: true,
            })
        } else {
            drop(probe);
            let store = GraphStore::open(path)?;
            Ok(GraphStoreHandle {
                store: Some(store),
                legacy_conn: None,
                is_legacy: false,
            })
        }
    }));

    match res {
        Ok(Ok(handle)) => Box::into_raw(Box::new(handle)),
        _ => std::ptr::null_mut(),
    }
}

/// Closes and frees a [`GraphStoreHandle`].
#[no_mangle]
pub extern "C" fn gs_close(handle: *mut GraphStoreHandle) {
    if !handle.is_null() {
        unsafe {
            let _ = Box::from_raw(handle);
        }
    }
}

/// Returns whether the opened DB is using legacy (`nodes`/`edges`) or append-only (`current_nodes`) mode.
#[no_mangle]
pub extern "C" fn gs_is_legacy(handle: *const GraphStoreHandle) -> i32 {
    if handle.is_null() {
        return -1;
    }
    let h = unsafe { &*handle };
    if h.is_legacy { 1 } else { 0 }
}

/// Registers a new stream identity in an append-only `GraphStore`.
#[no_mangle]
pub extern "C" fn gs_create_stream(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    pubkey_hex: *const c_char,
    kind: *const c_char,
    encrypted: i32,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let sid = cstr_to_str(stream_id)?;
        let pk = parse_32_hex(cstr_to_str(pubkey_hex)?)?;
        let k = opt_cstr(kind)?.unwrap_or("stream");
        let id = h.store_ref()?.create_stream(sid, &pk, k, encrypted != 0)?;
        Ok(json!({ "identity_id": id }))
    })
}

/// Appends a node upsert to `stream_id`.
#[no_mangle]
pub extern "C" fn gs_append_node_upsert(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    node_id: *const c_char,
    node_type: *const c_char,
    name: *const c_char,
    props_json: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let sid = cstr_to_str(stream_id)?;
        let nid = cstr_to_str(node_id)?;
        let ntype = cstr_to_str(node_type)?;
        let nname = cstr_to_str(name)?;
        let props_str = opt_cstr(props_json)?.unwrap_or("{}");
        let props: Value = serde_json::from_str(props_str)?;
        let seq = h
            .store_mut()?
            .append_node_upsert(sid, nid, ntype, nname, &props, timestamp)?;
        Ok(json!({ "seq": seq }))
    })
}

/// Appends a node tombstone to `stream_id`.
#[no_mangle]
pub extern "C" fn gs_append_node_tombstone(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    node_id: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let sid = cstr_to_str(stream_id)?;
        let nid = cstr_to_str(node_id)?;
        let seq = h.store_mut()?.append_node_tombstone(sid, nid, timestamp)?;
        Ok(json!({ "seq": seq }))
    })
}

/// Appends an edge upsert to `stream_id`.
#[no_mangle]
pub extern "C" fn gs_append_edge_upsert(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    edge_id: *const c_char,
    source_id: *const c_char,
    relation: *const c_char,
    target_id: *const c_char,
    props_json: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let sid = cstr_to_str(stream_id)?;
        let eid = opt_cstr(edge_id)?;
        let src = cstr_to_str(source_id)?;
        let rel = cstr_to_str(relation)?;
        let dst = cstr_to_str(target_id)?;
        let props_str = opt_cstr(props_json)?.unwrap_or("{}");
        let props: Value = serde_json::from_str(props_str)?;
        let (seq, assigned_id) =
            h.store_mut()?
                .append_edge_upsert(sid, eid, src, rel, dst, &props, timestamp)?;
        Ok(json!({ "seq": seq, "edge_id": assigned_id }))
    })
}

/// Appends an edge tombstone to `stream_id`.
#[no_mangle]
pub extern "C" fn gs_append_edge_tombstone(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    edge_id: *const c_char,
    source_id: *const c_char,
    relation: *const c_char,
    target_id: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let sid = cstr_to_str(stream_id)?;
        let eid = cstr_to_str(edge_id)?;
        let src = cstr_to_str(source_id)?;
        let rel = cstr_to_str(relation)?;
        let dst = cstr_to_str(target_id)?;
        let seq = h
            .store_mut()?
            .append_edge_tombstone(sid, eid, src, rel, dst, timestamp)?;
        Ok(json!({ "seq": seq }))
    })
}

/// Seals unsealed events in `stream_id` into a new Merkle-verified chunk and signs a `StreamHead`.
#[no_mangle]
pub extern "C" fn gs_seal_chunk(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    signing_key_hex: *const c_char,
    stream_key_hex: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let sid = cstr_to_str(stream_id)?;
        let sk_bytes = parse_32_hex(cstr_to_str(signing_key_hex)?)?;
        let sk = SigningKey::from_bytes(&sk_bytes);
        let stream_key: Option<StreamKey> = match opt_cstr(stream_key_hex)? {
            Some(s) => Some(parse_32_hex(s)?),
            None => None,
        };
        let head = h
            .store_mut()?
            .seal_chunk(sid, &sk, stream_key.as_ref(), timestamp)?;
        Ok(serde_json::to_value(head)?)
    })
}

/// Reconstructs a sealed chunk directly from SQLite and returns it as a JSON `VerifiedChunk`.
#[no_mangle]
pub extern "C" fn gs_reconstruct_chunk(
    handle: *const GraphStoreHandle,
    stream_id: *const c_char,
    chunk_index: u64,
    stream_key_hex: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_ref() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let sid = cstr_to_str(stream_id)?;
        let stream_key: Option<StreamKey> = match opt_cstr(stream_key_hex)? {
            Some(s) => Some(parse_32_hex(s)?),
            None => None,
        };
        let chunk = h
            .store_ref()?
            .reconstruct_chunk(sid, chunk_index, stream_key.as_ref())?;
        Ok(serde_json::to_value(chunk)?)
    })
}

/// Verifies and accepts an incoming `StreamHead` (with optional RFC 6962 consistency proof).
#[no_mangle]
pub extern "C" fn gs_verify_and_accept_head(
    handle: *mut GraphStoreHandle,
    head_json: *const c_char,
    proof_json: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let head: StreamHead = serde_json::from_str(cstr_to_str(head_json)?)?;
        let proof: Option<Vec<Hash>> = match opt_cstr(proof_json)? {
            Some(s) => Some(serde_json::from_str(s)?),
            None => None,
        };
        h.store_mut()?
            .verify_and_accept_head(&head, proof.as_deref())?;
        Ok(json!(true))
    })
}

/// Verifies and ingests a `VerifiedChunk` into SQLite.
#[no_mangle]
pub extern "C" fn gs_ingest_verified_chunk(
    handle: *mut GraphStoreHandle,
    chunk_json: *const c_char,
    stream_key_hex: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let chunk: VerifiedChunk = serde_json::from_str(cstr_to_str(chunk_json)?)?;
        let stream_key: Option<StreamKey> = match opt_cstr(stream_key_hex)? {
            Some(s) => Some(parse_32_hex(s)?),
            None => None,
        };
        h.store_mut()?
            .ingest_verified_chunk(&chunk, stream_key.as_ref())?;
        Ok(json!(true))
    })
}

/// Expands all `DerivedRelation` macros stored in the database on `cypher_query`.
#[no_mangle]
pub extern "C" fn gs_expand_macros(
    handle: *const GraphStoreHandle,
    cypher_query: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_ref() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let q = cstr_to_str(cypher_query)?;
        let (nodes_tbl, _) = h.tables();
        let macros = load_macros_from_db(h.conn()?, nodes_tbl).unwrap_or_default();
        let expanded = expand_all_macros(q, &macros);
        Ok(json!(expanded))
    })
}

/// Compiles a Cypher query to SQLite SQL (expanding macros and loading inverses from DB).
#[no_mangle]
pub extern "C" fn gs_compile_cypher(
    handle: *const GraphStoreHandle,
    cypher_query: *const c_char,
    params_json: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_ref() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let q = cstr_to_str(cypher_query)?;
        let params: HashMap<String, Value> = match opt_cstr(params_json)? {
            Some(s) => serde_json::from_str(s)?,
            None => HashMap::new(),
        };
        let mut cfg = h.compile_config();
        let macros = load_macros_from_db(h.conn()?, &cfg.nodes_table).unwrap_or_default();
        cfg.inverses_map = load_inverses_from_db(h.conn()?, &cfg.nodes_table).unwrap_or_default();
        let compiled = compile_cypher_to_sql(q, &params, &macros, cfg)?;
        Ok(json!({
            "sql": compiled.sql,
            "columns": compiled.columns,
        }))
    })
}

/// Executes a Cypher query against the database and returns `{columns, rows, sql}`.
#[no_mangle]
pub extern "C" fn gs_execute_cypher(
    handle: *const GraphStoreHandle,
    cypher_query: *const c_char,
    params_json: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_ref() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let q = cstr_to_str(cypher_query)?;
        let params: HashMap<String, Value> = match opt_cstr(params_json)? {
            Some(s) => serde_json::from_str(s)?,
            None => HashMap::new(),
        };
        let res = execute_cypher(h.conn()?, q, &params, h.compile_config())?;
        Ok(serde_json::to_value(res)?)
    })
}

/// Runs multi-source degree-normalized spreading activation over the database.
#[no_mangle]
pub extern "C" fn gs_spreading_activation(
    handle: *const GraphStoreHandle,
    anchors_json: *const c_char,
    config_json: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_ref() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let anchors: Vec<String> = serde_json::from_str(cstr_to_str(anchors_json)?)?;
        let (nodes_tbl, edges_tbl) = h.tables();
        let mut cfg = ActivationConfig {
            nodes_table: nodes_tbl.to_string(),
            edges_table: edges_tbl.to_string(),
            ..ActivationConfig::default()
        };
        if let Some(cfg_str) = opt_cstr(config_json)? {
            let v: Value = serde_json::from_str(cfg_str)?;
            if let Some(d) = v.get("max_depth").and_then(|x| x.as_u64()) {
                cfg.max_depth = d as usize;
            }
            if let Some(d) = v.get("decay").and_then(|x| x.as_f64()) {
                cfg.decay = d;
            }
            if let Some(c) = v.get("energy_cutoff").and_then(|x| x.as_f64()) {
                cfg.energy_cutoff = c;
            }
            if let Some(l) = v.get("limit").and_then(|x| x.as_u64()) {
                cfg.limit = l as usize;
            }
            if let Some(inc) = v.get("include_schema").and_then(|x| x.as_bool()) {
                cfg.include_schema = inc;
            }
            if let Some(sl) = v.get("schema_limit").and_then(|x| x.as_u64()) {
                cfg.schema_limit = sl as usize;
            }
        }
        let results = spreading_activation(h.conn()?, &anchors, &cfg)?;
        Ok(serde_json::to_value(results)?)
    })
}

/// Executes an FTS5 search on `nodes_fts` and returns matching node records.
#[no_mangle]
pub extern "C" fn gs_fts_search(
    handle: *const GraphStoreHandle,
    query: *const c_char,
    limit: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_ref() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let q = cstr_to_str(query)?;
        let (nodes_tbl, _) = h.tables();
        let lim = if limit <= 0 { 10 } else { limit };
        let sql = format!(
            "SELECT n.id, n.type, n.name, n.properties
             FROM nodes_fts f
             JOIN {nodes_tbl} n ON f.id = n.id
             WHERE nodes_fts MATCH ?1
             ORDER BY f.rank
             LIMIT ?2"
        );
        let mut stmt = h.conn()?.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params![q, lim], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?;
        let mut out = Vec::new();
        for row in rows {
            let (id, node_type, name, props_str) = row?;
            let props: Value =
                serde_json::from_str(&props_str).unwrap_or_else(|_| json!({}));
            out.push(json!({
                "id": id,
                "type": node_type,
                "name": name,
                "properties": props,
            }));
        }
        Ok(Value::Array(out))
    })
}

/// Executes a write Cypher query (`CREATE`, `MERGE`, `SET`, `DELETE`, `DETACH DELETE`).
/// For append-only DBs, `stream_id` specifies the target stream receiving immutable events.
/// For legacy DBs, `stream_id` may be NULL/empty and writes go directly to `nodes`/`edges`.
#[no_mangle]
pub extern "C" fn gs_execute_cypher_write(
    handle: *mut GraphStoreHandle,
    cypher_query: *const c_char,
    params_json: *const c_char,
    stream_id: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let q = cstr_to_str(cypher_query)?;
        let params: HashMap<String, Value> = match opt_cstr(params_json)? {
            Some(s) => serde_json::from_str(s)?,
            None => HashMap::new(),
        };
        let ts = if timestamp > 0 {
            timestamp
        } else {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs() as i64)
                .unwrap_or(0)
        };
        let res = if h.is_legacy {
            let conn = h.legacy_conn.as_ref().ok_or_else(|| {
                StoreError::InvalidData("missing legacy connection".into())
            })?;
            let mut target = WriteTarget::Legacy {
                conn,
                timestamp: ts,
            };
            execute_cypher_write(&mut target, q, &params)?
        } else {
            let sid = opt_cstr(stream_id)?.ok_or_else(|| {
                StoreError::InvalidData("stream_id is required for append-only write Cypher".into())
            })?;
            let store = h.store_mut()?;
            store.execute_cypher_write(sid, q, &params, ts)?
        };
        Ok(serde_json::to_value(res)?)
    })
}

/// Unified `upsert_node` supporting both append-only DBs (requires `stream_id`) and legacy DBs.
#[no_mangle]
pub extern "C" fn gs_upsert_node(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    node_id: *const c_char,
    node_type: *const c_char,
    name: *const c_char,
    props_json: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let nid = cstr_to_str(node_id)?;
        let ntype = cstr_to_str(node_type)?;
        let nname = opt_cstr(name)?.unwrap_or("");
        let props_str = opt_cstr(props_json)?.unwrap_or("{}");
        let props: Value = serde_json::from_str(props_str)?;
        let ts = if timestamp > 0 {
            timestamp
        } else {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs() as i64)
                .unwrap_or(0)
        };
        if h.is_legacy {
            let canon = crate::canonical::canonical_json_string(&props)?;
            h.conn()?.execute(
                "INSERT INTO nodes (id, type, name, properties, updated_at)
                 VALUES (?1, ?2, ?3, ?4, ?5)
                 ON CONFLICT(id) DO UPDATE SET
                   type = excluded.type,
                   name = excluded.name,
                   properties = excluded.properties,
                   updated_at = excluded.updated_at",
                rusqlite::params![nid, ntype, nname, canon, ts],
            )?;
            Ok(json!({ "id": nid }))
        } else {
            let sid = opt_cstr(stream_id)?.ok_or_else(|| {
                StoreError::InvalidData("stream_id is required in append-only mode".into())
            })?;
            let seq = h
                .store_mut()?
                .append_node_upsert(sid, nid, ntype, nname, &props, ts)?;
            Ok(json!({ "id": nid, "seq": seq }))
        }
    })
}

/// Unified `upsert_edge` supporting both append-only DBs and legacy DBs.
#[no_mangle]
pub extern "C" fn gs_upsert_edge(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    source_id: *const c_char,
    relation: *const c_char,
    target_id: *const c_char,
    props_json: *const c_char,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let src = cstr_to_str(source_id)?;
        let rel = cstr_to_str(relation)?;
        let dst = cstr_to_str(target_id)?;
        let props_str = opt_cstr(props_json)?.unwrap_or("{}");
        let props: Value = serde_json::from_str(props_str)?;
        let ts = if timestamp > 0 {
            timestamp
        } else {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs() as i64)
                .unwrap_or(0)
        };
        if h.is_legacy {
            let canon = crate::canonical::canonical_json_string(&props)?;
            h.conn()?.execute(
                "INSERT OR IGNORE INTO edges (source_id, target_id, relation, properties)
                 VALUES (?1, ?2, ?3, ?4)",
                rusqlite::params![src, dst, rel, canon],
            )?;
            Ok(json!({ "ok": true }))
        } else {
            let sid = opt_cstr(stream_id)?.ok_or_else(|| {
                StoreError::InvalidData("stream_id is required in append-only mode".into())
            })?;
            let (seq, eid) =
                h.store_mut()?
                    .append_edge_upsert(sid, None, src, rel, dst, &props, ts)?;
            Ok(json!({ "edge_id": eid, "seq": seq }))
        }
    })
}

/// Unified `delete_node` (tombstones in append-only mode, deletes in legacy mode).
#[no_mangle]
pub extern "C" fn gs_delete_node(
    handle: *mut GraphStoreHandle,
    stream_id: *const c_char,
    node_id: *const c_char,
    detach: i32,
    timestamp: i64,
) -> *mut c_char {
    ffi_guard(|| {
        let h = unsafe { handle.as_mut() }
            .ok_or_else(|| StoreError::InvalidData("null handle".into()))?;
        let nid = cstr_to_str(node_id)?;
        let ts = if timestamp > 0 {
            timestamp
        } else {
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_secs() as i64)
                .unwrap_or(0)
        };
        let q = if detach != 0 {
            format!("MATCH (n {{id: '{}'}}) DETACH DELETE n", nid.replace('\'', "''"))
        } else {
            format!("MATCH (n {{id: '{}'}}) DELETE n", nid.replace('\'', "''"))
        };
        let empty = HashMap::new();
        if h.is_legacy {
            let conn = h.legacy_conn.as_ref().unwrap();
            let mut target = WriteTarget::Legacy {
                conn,
                timestamp: ts,
            };
            execute_cypher_write(&mut target, &q, &empty)?;
        } else {
            let sid = opt_cstr(stream_id)?.ok_or_else(|| {
                StoreError::InvalidData("stream_id is required in append-only mode".into())
            })?;
            h.store_mut()?.execute_cypher_write(sid, &q, &empty, ts)?;
        }
        Ok(json!(true))
    })
}

/// One-shot migration: converts a legacy `graph.db` into a new append-only `GraphStore` DB
/// without modifying `src_path`.
#[no_mangle]
pub extern "C" fn gs_migrate_legacy_db(
    src_path: *const c_char,
    dst_path: *const c_char,
    default_stream_id: *const c_char,
) -> *mut c_char {
    ffi_guard(|| {
        let src = cstr_to_str(src_path)?;
        let dst = cstr_to_str(dst_path)?;
        let def_sid = opt_cstr(default_stream_id)?.unwrap_or("stream_local_manual_v1");
        let report = migrate_legacy_db(src, dst, def_sid)?;
        Ok(serde_json::to_value(report)?)
    })
}
