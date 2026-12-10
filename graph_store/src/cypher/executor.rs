use crate::cypher::compiler::{CompileConfig, CompiledQuery, CypherCompiler};
use crate::cypher::macro_expand::{expand_all_macros, DerivedMacro};
use crate::cypher::parser::{parse_cypher, substitute_cypher_params};
use crate::error::Result;
use rusqlite::types::ValueRef;
use rusqlite::Connection;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::HashMap;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CypherResult {
    pub columns: Vec<String>,
    pub rows: Vec<Map<String, Value>>,
    pub sql: String,
}

/// Loads all `DerivedRelation` macros from the graph's self-grounding metamodel.
pub fn load_macros_from_db(conn: &Connection, nodes_table: &str) -> Result<Vec<DerivedMacro>> {
    let sql = format!(
        "SELECT name, properties FROM {nodes_table} WHERE type = 'DerivedRelation'"
    );
    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?;

    let re_py_group = regex::Regex::new(r"\\g<([a-zA-Z_][a-zA-Z0-9_]*)>").unwrap();
    let mut macros = Vec::new();
    for row in rows {
        let (name, props_str) = row?;
        if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&props_str) {
            let pattern = map
                .get("pattern")
                .or_else(|| map.get("macro_expansion"))
                .and_then(|v| v.as_str())
                .map(|s| re_py_group.replace_all(s, "$1").to_string());
            let symmetric = map
                .get("symmetric")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            if let Some(pat) = pattern {
                if !name.is_empty() && !pat.is_empty() {
                    macros.push(DerivedMacro {
                        name,
                        pattern: pat,
                        symmetric,
                    });
                }
            }
        }
    }
    Ok(macros)
}

/// Loads `RelationType` inverse mappings (e.g. `parent_of` <-> `child_of`) from the metamodel.
pub fn load_inverses_from_db(conn: &Connection, nodes_table: &str) -> Result<HashMap<String, String>> {
    let sql = format!("SELECT name, properties FROM {nodes_table} WHERE type = 'RelationType'");
    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?;

    let mut inverses = HashMap::new();
    for row in rows {
        let (name, props_str) = row?;
        if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&props_str) {
            if let Some(inv) = map.get("inverse").and_then(|v| v.as_str()) {
                if !name.is_empty() && !inv.is_empty() {
                    // Only map the virtual inverse name -> canonical stored relation name
                    // (e.g., "parent_of" -> "child_of"), so canonical relations keep fast
                    // single-index SQLite joins without OR-branch table scans.
                    inverses.insert(inv.to_string(), name);
                }
            }
        }
    }
    Ok(inverses)
}

/// Expands macros, substitutes parameters, and compiles a Cypher query into SQLite SQL.
pub fn compile_cypher_to_sql(
    cypher_query: &str,
    params: &HashMap<String, Value>,
    macros: &[DerivedMacro],
    config: CompileConfig,
) -> Result<CompiledQuery> {
    let substituted = substitute_cypher_params(cypher_query, params);
    let expanded = expand_all_macros(&substituted, macros);
    let ast = parse_cypher(&expanded)?;
    let mut compiler = CypherCompiler::new(config);
    compiler.compile(&ast)
}

/// Executes a Cypher query directly against a SQLite connection (auto-loading `DerivedRelation`
/// macros and `RelationType` inverses from `config.nodes_table`).
pub fn execute_cypher(
    conn: &Connection,
    cypher_query: &str,
    params: &HashMap<String, Value>,
    mut config: CompileConfig,
) -> Result<CypherResult> {
    let macros = load_macros_from_db(conn, &config.nodes_table).unwrap_or_default();
    if config.inverses_map.is_empty() {
        config.inverses_map = load_inverses_from_db(conn, &config.nodes_table).unwrap_or_default();
    }

    let compiled = compile_cypher_to_sql(cypher_query, params, &macros, config)?;
    let mut stmt = conn.prepare(&compiled.sql)?;
    let col_count = compiled.columns.len();

    let mut rows = Vec::new();
    let mut sql_rows = stmt.query([])?;
    while let Some(row) = sql_rows.next()? {
        let mut obj = Map::with_capacity(col_count);
        for (idx, col_name) in compiled.columns.iter().enumerate() {
            let val = match row.get_ref(idx)? {
                ValueRef::Null => Value::Null,
                ValueRef::Integer(i) => Value::Number(i.into()),
                ValueRef::Real(f) => serde_json::Number::from_f64(f)
                    .map(Value::Number)
                    .unwrap_or(Value::Null),
                ValueRef::Text(bytes) => {
                    let s = String::from_utf8_lossy(bytes).into_owned();
                    if compiled.json_columns.contains(col_name) {
                        match serde_json::from_str(&s) {
                            Ok(Value::Array(arr)) => {
                                // Standard Cypher collect() omits NULLs from OPTIONAL MATCH
                                Value::Array(arr.into_iter().filter(|v| !v.is_null()).collect())
                            }
                            Ok(other) => other,
                            Err(_) => Value::String(s),
                        }
                    } else {
                        Value::String(s)
                    }
                }
                ValueRef::Blob(b) => Value::String(hex::encode(b)),
            };
            obj.insert(col_name.clone(), val);
        }
        rows.push(obj);
    }

    Ok(CypherResult {
        columns: compiled.columns,
        rows,
        sql: compiled.sql,
    })
}
