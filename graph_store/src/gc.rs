//! Half-life garbage collection with edge-retention mark-and-sweep (`WITH RECURSIVE`).
//!
//! Supports gradual typing of retention coupling on schema template edges
//! (`(NodeType)-[rel {retention: ...}]->(NodeType)`) with optional per-instance edge overrides:
//! - `"independent"` (default): neither endpoint affects the other's lifetime.
//! - `"pin_target"`: a live `source` keeps `target` alive (not vice versa).
//! - `"pin_source"`: a live `target` keeps `source` alive (not vice versa).
//! - `"owned_by_target"`: `source` delegates its lifetime to `target` (stays alive iff at least
//!   one owning target is alive, and expires atomically when all owners expire).
//! - `"owned_by_source"`: `target` delegates its lifetime to `source`.
//! - `"co_expire"`: bidirectional atomic coupling ("whoever expires last" across the cluster).

use crate::error::Result;
use crate::store::GraphStore;
use rusqlite::params;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

/// Conservative ~2-month (60-day) fallback half-life in seconds when a `NodeType` schema
/// omits `half_life` or when a data node uses an unregistered type.
pub const DEFAULT_SCHEMA_HALF_LIFE_SECS: i64 = 60 * 86_400; // 5_184_000

/// Default threshold multiplier in half-lives (`7.0` => < 0.8% remaining value).
pub const DEFAULT_THRESHOLD_HALF_LIVES: f64 = 7.0;

/// Meta and system node types that are never subject to half-life expiration.
pub const PROTECTED_META_TYPES: &[&str] = &[
    "NodeType",
    "RelationType",
    "DerivedRelation",
    "ValueType",
    "Type",
    "SchemaStream",
    "DataStream",
    "QueryFunction",
    "PathSummary",
    "NamedQuery",
    "KcatsModule",
    "StreamMeta",
    "Weave",
    "Persona",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EdgeRetention {
    Independent,
    PinTarget,
    PinSource,
    OwnedByTarget,
    OwnedBySource,
    CoExpire,
}

impl EdgeRetention {
    pub fn from_str_opt(s: &str) -> Option<Self> {
        match s.trim() {
            "independent" => Some(Self::Independent),
            "pin_target" => Some(Self::PinTarget),
            "pin_source" => Some(Self::PinSource),
            "owned_by_target" => Some(Self::OwnedByTarget),
            "owned_by_source" => Some(Self::OwnedBySource),
            "co_expire" => Some(Self::CoExpire),
            _ => None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct GcOptions {
    /// Number of half-lives elapsed before an unpinned node expires (`age >= n * half_life`).
    pub threshold_half_lives: f64,
    /// Fallback half-life (seconds) when a `NodeType` omits `half_life`.
    pub default_half_life_secs: i64,
    /// Preview candidate counts without mutating SQLite.
    pub dry_run: bool,
    /// Optional unix epoch timestamp (seconds) override; defaults to current wall clock.
    pub now_secs: Option<i64>,
    /// Optional subset of node types to sweep (full-graph coupled liveness is still respected).
    pub node_types: Option<Vec<String>>,
    /// Optional stream identifiers completely exempted from expiration (e.g. vault streams).
    pub protected_stream_ids: HashSet<String>,
}

impl Default for GcOptions {
    fn default() -> Self {
        Self {
            threshold_half_lives: DEFAULT_THRESHOLD_HALF_LIVES,
            default_half_life_secs: DEFAULT_SCHEMA_HALF_LIFE_SECS,
            dry_run: false,
            now_secs: None,
            node_types: None,
            protected_stream_ids: HashSet::new(),
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct GcTypeStats {
    pub half_life: i64,
    pub nodes_expired: usize,
    pub view_nodes_deleted: usize,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct GcReport {
    pub threshold_half_lives: f64,
    pub dry_run: bool,
    pub current_time: i64,
    pub total_nodes_expired: usize,
    pub total_edges_expired: usize,
    pub stream_nodes_superseded: usize,
    pub stream_edges_superseded: usize,
    pub view_nodes_deleted: usize,
    pub view_edges_deleted: usize,
    pub view_history_purged: usize,
    pub details: BTreeMap<String, GcTypeStats>,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct StorageSpaceStats {
    pub db_bytes: u64,
    pub free_disk_bytes: Option<u64>,
    pub total_disk_bytes: Option<u64>,
}

/// Sums on-disk bytes used by `db_path` (including `-wal` and `-shm`) plus optional `blob_dir`.
pub fn measure_db_bytes(db_path: &Path, blob_dir: Option<&Path>) -> u64 {
    let mut total = 0u64;
    if let Ok(meta) = std::fs::metadata(db_path) {
        total = total.saturating_add(meta.len());
    }
    let base = db_path.as_os_str();
    for suffix in ["-wal", "-shm"] {
        let mut p = base.to_os_string();
        p.push(suffix);
        if let Ok(meta) = std::fs::metadata(Path::new(&p)) {
            total = total.saturating_add(meta.len());
        }
    }
    if let Some(bdir) = blob_dir {
        total = total.saturating_add(dir_bytes_recursive(bdir));
    }
    total
}

fn dir_bytes_recursive(dir: &Path) -> u64 {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return 0;
    };
    let mut sum = 0u64;
    for entry in entries.flatten() {
        let p = entry.path();
        if let Ok(ft) = entry.file_type() {
            if ft.is_file() {
                if let Ok(m) = entry.metadata() {
                    sum = sum.saturating_add(m.len());
                }
            } else if ft.is_dir() {
                sum = sum.saturating_add(dir_bytes_recursive(&p));
            }
        }
    }
    sum
}

/// Computes an effective half-life threshold adjusted for disk pressure when `target_space_pct`
/// is configured (`Some(pct)` in `(0, 95]`).
///
/// - `None`: constant threshold mode — returns `base_threshold` unchanged.
/// - `Some(pct)`: target budget is `(pct / 100.0) * total_disk_bytes` (falling back to
///   `db_bytes + free_disk_bytes` if `total_disk_bytes` is unavailable).
///   - Below 50% of budget: returns `base_threshold`.
///   - Between 50% and 100% of budget: smoothly scales linearly down to `min_threshold`
///     (`1.0_f64.min(base_threshold)`).
///   - Above 100% of budget: scales below `min_threshold` (`min_threshold / ratio`, floor `0.25`).
pub fn compute_pressure_adjusted_threshold(
    base_threshold: f64,
    target_space_pct: Option<f64>,
    space: &StorageSpaceStats,
) -> f64 {
    let base = base_threshold.max(0.0);
    let Some(raw_pct) = target_space_pct else {
        return base;
    };
    if raw_pct <= 0.0 {
        return base;
    }
    let pct = raw_pct.clamp(0.01, 95.0);
    let total_basis = space
        .total_disk_bytes
        .filter(|&t| t > 0)
        .or_else(|| {
            space
                .free_disk_bytes
                .map(|free| free.saturating_add(space.db_bytes))
                .filter(|&t| t > 0)
        });
    let Some(total) = total_basis else {
        return base;
    };
    let limit_bytes = (total as f64) * (pct / 100.0);
    if limit_bytes <= 0.0 {
        return base;
    }
    let ratio = (space.db_bytes as f64) / limit_bytes;
    let min_thresh = 1.0_f64.min(base);
    if ratio <= 0.5 {
        base
    } else if ratio <= 1.0 {
        let t = ((ratio - 0.5) / 0.5).clamp(0.0, 1.0);
        base - t * (base - min_thresh)
    } else {
        (min_thresh / ratio).max(0.25_f64.min(base))
    }
}

#[derive(Debug, Clone)]
struct TypeConfig {
    half_life: Option<i64>,
    date_fields: Vec<String>,
    is_enum: bool,
}

fn days_from_civil(y: i32, m: u32, d: u32) -> i64 {
    let y = y as i64 - if m <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let m = m as i64;
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// Parses epoch seconds/milliseconds, 4-digit years (when `is_year_field` is true), or ISO-8601
/// date/datetime strings (with optional fractional seconds and `Z` / `±HH:MM` / `±HHMM` offsets)
/// into unix epoch seconds.
pub fn parse_epoch_value(val: &Value, is_year_field: bool) -> Option<i64> {
    match val {
        Value::Null | Value::Bool(_) | Value::Array(_) | Value::Object(_) => None,
        Value::Number(n) => {
            let num = n.as_f64()?;
            if is_year_field && (1000.0..=3000.0).contains(&num) {
                return Some(days_from_civil(num as i32, 1, 1) * 86_400);
            }
            Some(normalize_epoch_num(num))
        }
        Value::String(s) => parse_epoch_str(s, is_year_field),
    }
}

fn normalize_epoch_num(num: f64) -> i64 {
    if num.abs() > 1e11 {
        (num / 1000.0) as i64
    } else {
        num as i64
    }
}

pub fn parse_epoch_str(raw: &str, is_year_field: bool) -> Option<i64> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    if let Ok(num) = s.parse::<f64>() {
        if is_year_field && (1000.0..=3000.0).contains(&num) {
            return Some(days_from_civil(num as i32, 1, 1) * 86_400);
        }
        return Some(normalize_epoch_num(num));
    }
    // ISO-8601: YYYY-MM-DD[T| HH:MM[:SS[.fff]][Z|+HH:MM|-HH:MM|+HHMM|-HHMM]]
    if s.len() < 10 {
        return None;
    }
    let b = s.as_bytes();
    if b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let year: i32 = s[0..4].parse().ok()?;
    let month: u32 = s[5..7].parse().ok()?;
    let day: u32 = s[8..10].parse().ok()?;
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }
    let base_days = days_from_civil(year, month, day);
    let rest = s[10..].trim();
    if rest.is_empty() {
        return Some(base_days * 86_400);
    }
    let rest = if rest.starts_with('T') || rest.starts_with('t') || rest.starts_with(' ') {
        &rest[1..]
    } else {
        rest
    };
    if rest.len() < 5 || rest.as_bytes()[2] != b':' {
        return None;
    }
    let hour: i64 = rest[0..2].parse().ok()?;
    let min: i64 = rest[3..5].parse().ok()?;
    if !(0..=23).contains(&hour) || !(0..=59).contains(&min) {
        return None;
    }
    let mut idx = 5;
    let mut sec: i64 = 0;
    if idx < rest.len() && rest.as_bytes()[idx] == b':' {
        if idx + 3 > rest.len() {
            return None;
        }
        sec = rest[idx + 1..idx + 3].parse().ok()?;
        idx += 3;
        if idx < rest.len() && rest.as_bytes()[idx] == b'.' {
            idx += 1;
            while idx < rest.len() && rest.as_bytes()[idx].is_ascii_digit() {
                idx += 1;
            }
        }
    }
    let tz = rest[idx..].trim();
    let offset_secs: i64 = if tz.is_empty() || tz.eq_ignore_ascii_case("Z") {
        0
    } else if tz.starts_with('+') || tz.starts_with('-') {
        let sign: i64 = if tz.starts_with('+') { 1 } else { -1 };
        let digits: String = tz[1..].chars().filter(|c| c.is_ascii_digit()).collect();
        if digits.len() == 2 {
            let oh: i64 = digits[0..2].parse().ok()?;
            sign * oh * 3600
        } else if digits.len() >= 4 {
            let oh: i64 = digits[0..2].parse().ok()?;
            let om: i64 = digits[2..4].parse().ok()?;
            sign * (oh * 3600 + om * 60)
        } else {
            return None;
        }
    } else {
        return None;
    };

    Some(base_days * 86_400 + hour * 3600 + min * 60 + sec - offset_secs)
}

fn is_truthy_json_flag(v: &Value) -> bool {
    match v {
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_i64().is_some_and(|i| i != 0),
        Value::String(s) => matches!(s.trim(), "true" | "1" | "✅"),
        _ => false,
    }
}

fn extract_node_props_meta(
    props_str: &str,
    date_fields: &[String],
) -> (bool, Option<i64>, Option<i64>) {
    let mut exempt = false;
    let mut override_hl: Option<i64> = None;
    let mut parsed_date: Option<i64> = None;

    if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(props_str) {
        if map.get("pinned").is_some_and(is_truthy_json_flag)
            || map.get("is_starred").is_some_and(is_truthy_json_flag)
        {
            exempt = true;
        }
        if let Some(hl_val) = map.get("half_life").or_else(|| map.get("half_life_seconds")) {
            override_hl = match hl_val {
                Value::Number(n) => n.as_i64(),
                Value::String(s) => s.trim().parse::<i64>().ok(),
                _ => None,
            };
        }
        for df in date_fields {
            if df == "created_at" {
                if let Some(v) = map.get("created_at") {
                    if let Some(ts) = parse_epoch_value(v, false) {
                        parsed_date = Some(ts);
                        break;
                    }
                }
                continue;
            }
            if let Some(v) = map.get(df) {
                let is_year = df.ends_with("_year");
                if let Some(ts) = parse_epoch_value(v, is_year) {
                    parsed_date = Some(ts);
                    break;
                }
            }
        }
        if (!exempt || override_hl.is_none()) && map.contains_key("_kcats") {
            if let Some(Value::String(edn)) = map.get("_kcats") {
                let (e_ex, e_hl) = scan_kcats_edn_flags_and_hl(edn);
                exempt |= e_ex;
                if override_hl.is_none() {
                    override_hl = e_hl;
                }
            }
        }
    } else {
        let (e_ex, e_hl) = scan_kcats_edn_flags_and_hl(props_str);
        exempt |= e_ex;
        override_hl = e_hl;
    }

    (exempt, override_hl, parsed_date)
}

fn scan_kcats_edn_flags_and_hl(edn: &str) -> (bool, Option<i64>) {
    let exempt = edn.contains("[pinned ✅]")
        || edn.contains("[pinned true]")
        || edn.contains("[is_starred ✅]")
        || edn.contains("[is_starred true]");
    let mut hl_opt = None;
    for pat in ["[half_life ", "[half_life_seconds "] {
        if let Some(pos) = edn.find(pat) {
            let after = edn[pos + pat.len()..].trim_start();
            let digits: String = after
                .chars()
                .take_while(|c| c.is_ascii_digit() || *c == '-')
                .collect();
            if let Ok(v) = digits.parse::<i64>() {
                hl_opt = Some(v);
                break;
            }
        }
    }
    (exempt, hl_opt)
}

fn normalize_row_timestamp_secs(ts: i64) -> i64 {
    if ts.abs() > 1_000_000_000_000 {
        ts / 1000
    } else {
        ts
    }
}

impl GraphStore {
    /// Runs mark-and-sweep half-life garbage collection across live data nodes and edges.
    ///
    /// - Evaluates intrinsic node liveness using per-node `half_life` overrides, `NodeType`
    ///   `half_life` defaults, or `opts.default_half_life_secs` (~2 months), plus `date_fields`
    ///   and `pinned` / `is_starred` / `is_enum` exemptions.
    /// - Propagates liveness across schema-annotated and instance-overridden `retention` edges
    ///   (`co_expire`, `pin_target`, `pin_source`, `owned_by_target`, `owned_by_source`) using a
    ///   cycle-safe SQLite `WITH RECURSIVE` query.
    /// - Physically deletes expired rows (and superseded history) in local `kind = 'view'` streams,
    ///   and marks expired rows (`is_latest = 0`) in Merkle `kind = 'stream'` logs so they vanish
    ///   from `current_nodes`, `current_edges`, and `nodes_fts` without breaking sealed chunk
    ///   reconstruction or P2P sync.
    pub fn cleanup_expired_data(&mut self, opts: &GcOptions) -> Result<GcReport> {
        let now = opts.now_secs.unwrap_or_else(|| {
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_secs() as i64)
                .unwrap_or(0)
        });
        let n = opts.threshold_half_lives.max(0.0);
        let default_hl = if opts.default_half_life_secs > 0 {
            opts.default_half_life_secs
        } else {
            DEFAULT_SCHEMA_HALF_LIFE_SECS
        };

        let meta_set: HashSet<&str> = PROTECTED_META_TYPES.iter().copied().collect();
        let target_type_filter: Option<HashSet<&str>> = opts
            .node_types
            .as_ref()
            .map(|v| v.iter().map(String::as_str).collect());

        // 1. Load registered NodeType configs
        let mut type_configs: HashMap<String, TypeConfig> = HashMap::new();
        {
            let mut stmt = self.conn.prepare(
                "SELECT name, properties FROM current_nodes WHERE type = 'NodeType' AND name <> ''",
            )?;
            let rows = stmt.query_map([], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })?;
            for r in rows {
                let (t_name, props_str) = r?;
                let mut hl: Option<i64> = None;
                let mut dfs: Vec<String> = Vec::new();
                let mut is_enum = false;
                if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&props_str) {
                    if let Some(v) = map.get("half_life") {
                        hl = v
                            .as_i64()
                            .or_else(|| v.as_str().and_then(|s| s.trim().parse::<i64>().ok()));
                    }
                    if let Some(Value::Array(arr)) = map.get("date_fields") {
                        for item in arr {
                            if let Some(s) = item.as_str() {
                                dfs.push(s.to_string());
                            }
                        }
                    } else if let Some(s) = map.get("date_field").and_then(|v| v.as_str()) {
                        dfs.push(s.to_string());
                    }
                    if map.get("is_enum").is_some_and(is_truthy_json_flag) {
                        is_enum = true;
                    }
                }
                if dfs.is_empty() {
                    dfs.push("created_at".to_string());
                }
                type_configs.insert(
                    t_name,
                    TypeConfig {
                        half_life: hl,
                        date_fields: dfs,
                        is_enum,
                    },
                );
            }
        }

        // 2. Stage candidate node rows into a transaction-scoped temp table and compute liveness
        let sp = self.conn.savepoint()?;
        sp.execute_batch(
            "DROP TABLE IF EXISTS temp._gc_candidates;
             CREATE TEMP TABLE _gc_candidates (
                 row_id INTEGER PRIMARY KEY,
                 identity_id INTEGER NOT NULL,
                 id TEXT NOT NULL,
                 type TEXT NOT NULL,
                 stream_kind TEXT NOT NULL,
                 eff_hl INTEGER NOT NULL,
                 always_alive INTEGER NOT NULL,
                 within_hl INTEGER NOT NULL
             );
             CREATE INDEX temp._idx_gc_cand_id ON _gc_candidates(id);",
        )?;

        {
            let fallback_dfs = vec!["created_at".to_string()];
            let mut sel = sp.prepare(
                "SELECT row_id, identity_id, id, type, properties, timestamp, _stream_id, _stream_kind
                 FROM current_nodes",
            )?;
            let mut ins = sp.prepare(
                "INSERT INTO temp._gc_candidates
                    (row_id, identity_id, id, type, stream_kind, eff_hl, always_alive, within_hl)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            )?;

            let rows = sel.query_map([], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, i64>(5)?,
                    r.get::<_, String>(6)?,
                    r.get::<_, String>(7)?,
                ))
            })?;

            for r in rows {
                let (row_id, ident_id, id, ty, props_str, row_ts, stream_id, stream_kind) = r?;
                let cfg = type_configs.get(&ty);
                let dfs = cfg
                    .map(|c| c.date_fields.as_slice())
                    .unwrap_or(fallback_dfs.as_slice());

                let is_protected_stream = matches!(stream_kind.as_str(), "schema" | "root")
                    || opts.protected_stream_ids.contains(&stream_id);
                let is_protected_type =
                    ty.is_empty() || meta_set.contains(ty.as_str()) || cfg.is_some_and(|c| c.is_enum);

                let (prop_exempt, override_hl, parsed_date) =
                    extract_node_props_meta(&props_str, dfs);

                let raw_hl = override_hl
                    .or_else(|| cfg.and_then(|c| c.half_life))
                    .unwrap_or(default_hl);

                let always_alive = is_protected_stream || is_protected_type || prop_exempt || raw_hl <= 0;
                let within_hl = if always_alive {
                    true
                } else {
                    let anchor_ts = parsed_date.unwrap_or_else(|| normalize_row_timestamp_secs(row_ts));
                    let max_age = (n * (raw_hl as f64)) as i64;
                    anchor_ts.saturating_add(max_age) > now
                };

                ins.execute(params![
                    row_id,
                    ident_id,
                    id,
                    ty,
                    stream_kind,
                    raw_hl.max(0),
                    if always_alive { 1i64 } else { 0i64 },
                    if within_hl { 1i64 } else { 0i64 },
                ])?;
            }
        }

        // 3. Mark-and-sweep via cycle-safe SQLite `WITH RECURSIVE`
        let expired_rows: Vec<(i64, String, String, String, i64)> = {
            let mut stmt = sp.prepare(
                "WITH RECURSIVE
                 schema_ret(src_type, relation, tgt_type, retention) AS (
                     SELECT DISTINCT ns.name, e.relation, nt.name,
                            json_extract(e.properties, '$.retention')
                     FROM current_edges e
                     JOIN current_nodes ns ON ns.id = e.source_id AND ns.type = 'NodeType'
                     JOIN current_nodes nt ON nt.id = e.target_id AND nt.type = 'NodeType'
                     WHERE json_extract(e.properties, '$.retention') IS NOT NULL
                 ),
                 live_id_types(id, type) AS (
                     SELECT DISTINCT id, type FROM temp._gc_candidates
                 ),
                 resolved_edges(source_id, target_id, ret) AS (
                     SELECT e.source_id, e.target_id,
                            COALESCE(json_extract(e.properties, '$.retention'), sr.retention, 'independent')
                     FROM current_edges e
                     JOIN live_id_types ns ON ns.id = e.source_id
                     JOIN live_id_types nt ON nt.id = e.target_id
                     LEFT JOIN schema_ret sr
                       ON sr.src_type = ns.type AND sr.relation = e.relation AND sr.tgt_type = nt.type
                     WHERE COALESCE(json_extract(e.properties, '$.retention'), sr.retention, 'independent') <> 'independent'
                 ),
                 owned_ids(id) AS (
                     SELECT source_id FROM resolved_edges WHERE ret = 'owned_by_target'
                     UNION
                     SELECT target_id FROM resolved_edges WHERE ret = 'owned_by_source'
                 ),
                 keep_alive(keeper_id, kept_id) AS (
                     SELECT source_id, target_id FROM resolved_edges
                     WHERE ret IN ('pin_target', 'owned_by_source', 'co_expire')
                     UNION ALL
                     SELECT target_id, source_id FROM resolved_edges
                     WHERE ret IN ('pin_source', 'owned_by_target', 'co_expire')
                 ),
                 base_alive_rows(row_id, id) AS (
                     SELECT row_id, id FROM temp._gc_candidates
                     WHERE always_alive = 1
                        OR (within_hl = 1 AND id NOT IN (SELECT id FROM owned_ids))
                 ),
                 alive_ids(id) AS (
                     SELECT DISTINCT id FROM base_alive_rows
                     UNION
                     SELECT k.kept_id
                     FROM alive_ids a
                     JOIN keep_alive k ON k.keeper_id = a.id
                 ),
                 kept_ids(id) AS (
                     SELECT DISTINCT k.kept_id
                     FROM alive_ids a
                     JOIN keep_alive k ON k.keeper_id = a.id
                 )
                 SELECT c.row_id, c.id, c.type, c.stream_kind, c.eff_hl
                 FROM temp._gc_candidates c
                 WHERE c.row_id NOT IN (SELECT row_id FROM base_alive_rows)
                   AND c.id NOT IN (SELECT id FROM kept_ids)",
            )?;
            let rows = stmt.query_map([], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, i64>(4)?,
                ))
            })?;
            let mut out = Vec::new();
            for r in rows {
                let item = r?;
                if let Some(ref allowed) = target_type_filter {
                    if !allowed.contains(item.2.as_str()) {
                        continue;
                    }
                }
                out.push(item);
            }
            out
        };

        // Determine which logical node IDs lose ALL remaining live rows after this sweep
        let expired_row_set: HashSet<i64> = expired_rows.iter().map(|r| r.0).collect();
        let mut surviving_ids: HashSet<String> = HashSet::new();
        {
            let mut stmt = sp.prepare("SELECT row_id, id FROM temp._gc_candidates")?;
            let rows = stmt.query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?;
            for r in rows {
                let (rid, id) = r?;
                if !expired_row_set.contains(&rid) {
                    surviving_ids.insert(id);
                }
            }
        }
        let dead_ids: HashSet<String> = expired_rows
            .iter()
            .map(|r| r.1.clone())
            .filter(|id| !surviving_ids.contains(id))
            .collect();

        // Find live incident edges in non-schema/non-root streams touching `dead_ids`
        let mut dead_view_edge_ids: Vec<i64> = Vec::new();
        let mut dead_stream_edge_ids: Vec<i64> = Vec::new();
        if !dead_ids.is_empty() {
            let mut stmt = sp.prepare(
                "SELECT id, source_id, target_id, _stream_id, _stream_kind
                 FROM current_edges
                 WHERE _stream_kind NOT IN ('schema', 'root')",
            )?;
            let rows = stmt.query_map([], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                ))
            })?;
            for r in rows {
                let (eid, src, tgt, sid, skind) = r?;
                if opts.protected_stream_ids.contains(&sid) {
                    continue;
                }
                if dead_ids.contains(&src) || dead_ids.contains(&tgt) {
                    if skind == "view" {
                        dead_view_edge_ids.push(eid);
                    } else {
                        dead_stream_edge_ids.push(eid);
                    }
                }
            }
        }

        let mut report = GcReport {
            threshold_half_lives: n,
            dry_run: opts.dry_run,
            current_time: now,
            ..Default::default()
        };

        let mut view_node_row_ids: Vec<i64> = Vec::new();
        let mut stream_node_row_ids: Vec<i64> = Vec::new();
        for (row_id, _id, ty, skind, eff_hl) in &expired_rows {
            let entry = report.details.entry(ty.clone()).or_insert(GcTypeStats {
                half_life: *eff_hl,
                nodes_expired: 0,
                view_nodes_deleted: 0,
            });
            entry.nodes_expired += 1;
            if skind == "view" {
                entry.view_nodes_deleted += 1;
                view_node_row_ids.push(*row_id);
            } else {
                stream_node_row_ids.push(*row_id);
            }
        }

        report.view_nodes_deleted = view_node_row_ids.len();
        report.stream_nodes_superseded = stream_node_row_ids.len();
        report.total_nodes_expired = expired_rows.len();
        report.view_edges_deleted = dead_view_edge_ids.len();
        report.stream_edges_superseded = dead_stream_edge_ids.len();
        report.total_edges_expired = dead_view_edge_ids.len() + dead_stream_edge_ids.len();

        if !opts.dry_run {
            for chunk in dead_view_edge_ids.chunks(500) {
                let ph = vec!["?"; chunk.len()].join(",");
                let sql = format!("DELETE FROM edges WHERE id IN ({ph})");
                sp.execute(&sql, rusqlite::params_from_iter(chunk.iter()))?;
            }
            for chunk in dead_stream_edge_ids.chunks(500) {
                let ph = vec!["?"; chunk.len()].join(",");
                let sql = format!("UPDATE edges SET is_latest = 0 WHERE id IN ({ph})");
                sp.execute(&sql, rusqlite::params_from_iter(chunk.iter()))?;
            }
            for chunk in view_node_row_ids.chunks(500) {
                let ph = vec!["?"; chunk.len()].join(",");
                let sql = format!("DELETE FROM nodes WHERE row_id IN ({ph})");
                sp.execute(&sql, rusqlite::params_from_iter(chunk.iter()))?;
            }
            for chunk in stream_node_row_ids.chunks(500) {
                let ph = vec!["?"; chunk.len()].join(",");
                let sql = format!("UPDATE nodes SET is_latest = 0 WHERE row_id IN ({ph})");
                sp.execute(&sql, rusqlite::params_from_iter(chunk.iter()))?;
            }

            // Reclaim superseded history rows (`is_latest = 0`) in unsealed local `'view'` streams
            let purged_nodes = sp.execute(
                "DELETE FROM nodes
                 WHERE is_latest = 0
                   AND identity_id IN (SELECT id FROM identities WHERE kind = 'view')",
                [],
            )?;
            let purged_edges = sp.execute(
                "DELETE FROM edges
                 WHERE is_latest = 0
                   AND identity_id IN (SELECT id FROM identities WHERE kind = 'view')",
                [],
            )?;
            report.view_history_purged = purged_nodes + purged_edges;
        }

        sp.execute_batch("DROP TABLE IF EXISTS temp._gc_candidates;")?;
        sp.commit()?;
        Ok(report)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::crypto::{generate_signing_key, generate_stream_key};
    use serde_json::json;
    use std::path::PathBuf;

    fn schemas_dir() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .join("schemas")
    }

    #[test]
    fn gc_honors_co_expire_owned_by_pin_target_enum_and_default_half_life() {
        let mut store = GraphStore::open_in_memory().unwrap();
        store.load_schema_path(schemas_dir()).unwrap();

        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let skey = generate_stream_key();
        let sid = "user_data_stream";
        store.create_stream(sid, &pk, "stream", true).unwrap();

        let old_ts = 1_577_836_800i64; // 2020-01-01T00:00:00Z
        let now_ts = 1_800_000_000i64; // 2027-01-15T08:00:00Z

        // 1. `co_expire`: Starred EmailMessage (old) composed_of unstarred Message (old) -> BOTH survive!
        store
            .append_node_upsert(
                sid,
                "email_starred",
                "EmailMessage",
                "Starred Email",
                &json!({"subject": "Important", "sent_at": "2020-01-01T00:00:00Z", "is_starred": true}),
                old_ts,
            )
            .unwrap();
        store
            .append_node_upsert(
                sid,
                "msg_starred_half",
                "Message",
                "Starred Body",
                &json!({"text": "Keep me alive via co_expire", "timestamp": "2020-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();
        store
            .append_edge_upsert(
                sid,
                None,
                "email_starred",
                "composed_of",
                "msg_starred_half",
                &json!({}),
                old_ts,
            )
            .unwrap();

        // Unstarred old EmailMessage + Message -> BOTH expire!
        store
            .append_node_upsert(
                sid,
                "email_old",
                "EmailMessage",
                "Old Email",
                &json!({"subject": "Stale", "sent_at": "2020-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();
        store
            .append_node_upsert(
                sid,
                "msg_old_half",
                "Message",
                "Old Body",
                &json!({"text": "Drop us both", "timestamp": "2020-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();
        store
            .append_edge_upsert(
                sid,
                None,
                "email_old",
                "composed_of",
                "msg_old_half",
                &json!({}),
                old_ts,
            )
            .unwrap();

        // 2. `co_expire` with mismatched half-lives: Organization (25y) -> Insurer (1y), 7.04y old -> BOTH survive!
        store
            .append_node_upsert(
                sid,
                "org_carrier",
                "Organization",
                "Acme Mutual",
                &json!({"name": "Acme Mutual"}),
                old_ts,
            )
            .unwrap();
        store
            .append_node_upsert(
                sid,
                "insurer_carrier",
                "Insurer",
                "Acme Mutual Insurer",
                &json!({"name": "Acme Mutual", "naic_code": "12345"}),
                old_ts,
            )
            .unwrap();
        store
            .append_edge_upsert(
                sid,
                None,
                "org_carrier",
                "composed_of",
                "insurer_carrier",
                &json!({}),
                old_ts,
            )
            .unwrap();

        // 3. `owned_by_target`: Coverage (created 2020) part_of active InsurancePolicy (end_date 2028) -> survives!
        store
            .append_node_upsert(
                sid,
                "pol_active",
                "InsurancePolicy",
                "Active Policy",
                &json!({"policy_number": "P-1", "end_date": "2028-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();
        store
            .append_node_upsert(
                sid,
                "cov_active",
                "Coverage",
                "Dwelling",
                &json!({"coverage_type": "Dwelling", "limit_amount": 500000}),
                old_ts,
            )
            .unwrap();
        store
            .append_edge_upsert(
                sid,
                None,
                "cov_active",
                "part_of",
                "pol_active",
                &json!({}),
                old_ts,
            )
            .unwrap();

        // `owned_by_target` cascade: brand-new Coverage (created `now_ts`) part_of expired InsurancePolicy (end_date 2018) -> BOTH expire!
        store
            .append_node_upsert(
                sid,
                "pol_dead",
                "InsurancePolicy",
                "Dead Policy",
                &json!({"policy_number": "P-0", "end_date": "2018-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();
        store
            .append_node_upsert(
                sid,
                "cov_orphan_fresh",
                "Coverage",
                "Fresh Endorsement on Dead Policy",
                &json!({"coverage_type": "Rider", "limit_amount": 1000}),
                now_ts,
            )
            .unwrap();
        store
            .append_edge_upsert(
                sid,
                None,
                "cov_orphan_fresh",
                "part_of",
                "pol_dead",
                &json!({}),
                now_ts,
            )
            .unwrap();

        // 4. `pin_target`: EmailAddress (25y) part_of DomainName (1y, created 2018) -> DomainName stays alive!
        store
            .append_node_upsert(
                sid,
                "addr_alice",
                "EmailAddress",
                "alice@old-domain.org",
                &json!({"address": "alice@old-domain.org"}),
                old_ts,
            )
            .unwrap();
        store
            .append_node_upsert(
                sid,
                "dom_pinned",
                "DomainName",
                "old-domain.org",
                &json!({"name": "old-domain.org", "registered_at": "2018-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();
        store
            .append_edge_upsert(
                sid,
                None,
                "addr_alice",
                "part_of",
                "dom_pinned",
                &json!({}),
                old_ts,
            )
            .unwrap();

        // Unreferenced old DomainName -> expires!
        store
            .append_node_upsert(
                sid,
                "dom_unreferenced",
                "DomainName",
                "abandoned.org",
                &json!({"name": "abandoned.org", "registered_at": "2018-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();

        // 5. Unregistered custom node type falls back to conservative 60-day default half-life
        store
            .append_node_upsert(
                sid,
                "custom_old",
                "UnregisteredWidget",
                "Old Widget",
                &json!({}),
                now_ts - (8 * DEFAULT_SCHEMA_HALF_LIFE_SECS),
            )
            .unwrap();
        store
            .append_node_upsert(
                sid,
                "custom_fresh",
                "UnregisteredWidget",
                "Fresh Widget",
                &json!({}),
                now_ts - (2 * DEFAULT_SCHEMA_HALF_LIFE_SECS),
            )
            .unwrap();

        // Seal into a verified encrypted chunk to verify GC preserves byte-for-byte chunk reconstruction!
        let head = store.seal_chunk(sid, &sk, Some(&skey), now_ts).unwrap().unwrap();
        assert_eq!(head.tree_size, 1);

        // Also test `'view'` stream physical deletion
        store.ensure_view_stream("view:ephemeral", None, &pk).unwrap();
        store
            .append_node_upsert(
                "view:ephemeral",
                "view_msg_old",
                "Message",
                "Old View Msg",
                &json!({"text": "ephemeral", "timestamp": "2020-01-01T00:00:00Z"}),
                old_ts,
            )
            .unwrap();

        let report = store
            .cleanup_expired_data(&GcOptions {
                threshold_half_lives: 7.0,
                now_secs: Some(now_ts),
                ..Default::default()
            })
            .unwrap();

        // Expired: email_old, msg_old_half, pol_dead, cov_orphan_fresh, dom_unreferenced, custom_old, view_msg_old = 7
        assert_eq!(report.total_nodes_expired, 7, "report: {report:?}");
        assert_eq!(report.view_nodes_deleted, 1);
        assert_eq!(report.stream_nodes_superseded, 6);

        // Survivors must all remain live
        for alive_id in [
            "email_starred",
            "msg_starred_half",
            "org_carrier",
            "insurer_carrier",
            "pol_active",
            "cov_active",
            "addr_alice",
            "dom_pinned",
            "custom_fresh",
            "reminder_15m", // `is_enum: true` singleton!
        ] {
            let cnt: i64 = store
                .connection()
                .query_row(
                    "SELECT COUNT(*) FROM current_nodes WHERE id = ?1",
                    params![alive_id],
                    |r| r.get(0),
                )
                .unwrap();
            assert!(cnt >= 1, "expected '{alive_id}' to survive GC");
        }

        // Expired nodes must vanish from `current_nodes` and `nodes_fts`
        for dead_id in [
            "email_old",
            "msg_old_half",
            "pol_dead",
            "cov_orphan_fresh",
            "dom_unreferenced",
            "custom_old",
            "view_msg_old",
        ] {
            let cnt: i64 = store
                .connection()
                .query_row(
                    "SELECT COUNT(*) FROM current_nodes WHERE id = ?1",
                    params![dead_id],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(cnt, 0, "expected '{dead_id}' to be expired");
        }

        // Sealed chunk 0 must still reconstruct and verify its Merkle hash byte-for-byte!
        let chunk0 = store.reconstruct_chunk(sid, 0, Some(&skey)).unwrap();
        assert_eq!(chunk0.chunk_index, 0);
    }

    #[test]
    fn pressure_adjusted_threshold_scales_smoothly_when_enabled() {
        let space = StorageSpaceStats {
            db_bytes: 800,
            free_disk_bytes: Some(9_200),
            total_disk_bytes: Some(10_000),
        };
        // Constant mode (`None`) -> unchanged
        assert_eq!(compute_pressure_adjusted_threshold(7.0, None, &space), 7.0);
        // 20% budget = 2000 bytes; 800/2000 = 0.4 <= 0.5 -> full 7.0
        assert_eq!(
            compute_pressure_adjusted_threshold(7.0, Some(20.0), &space),
            7.0
        );
        // 10% budget = 1000 bytes; 800/1000 = 0.8 -> t = 0.6 -> 7.0 - 0.6 * 6.0 = 3.4
        let mid = compute_pressure_adjusted_threshold(7.0, Some(10.0), &space);
        assert!((mid - 3.4).abs() < 1e-6, "got {mid}");
        // 8% budget = 800 bytes; 800/800 = 1.0 -> 1.0
        let at_limit = compute_pressure_adjusted_threshold(7.0, Some(8.0), &space);
        assert!((at_limit - 1.0).abs() < 1e-6, "got {at_limit}");
        // 4% budget = 400 bytes; 800/400 = 2.0 (over limit) -> 0.5
        let over = compute_pressure_adjusted_threshold(7.0, Some(4.0), &space);
        assert!((over - 0.5).abs() < 1e-6, "got {over}");
    }
}
