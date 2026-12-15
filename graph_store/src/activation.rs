//! Multi-source degree-normalized Spreading Activation over SQLite property graphs.
//!
//! Works against either the append-only live views (`current_nodes` / `current_edges`)
//! or legacy mutable tables (`nodes` / `edges`).

use crate::error::Result;
use regex::Regex;
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{HashMap, HashSet};

#[derive(Debug, Clone)]
pub struct ActivationConfig {
    pub nodes_table: String,
    pub edges_table: String,
    pub max_depth: usize,
    pub decay: f64,
    pub energy_cutoff: f64,
    pub limit: usize,
    pub include_schema: bool,
    pub schema_limit: usize,
    pub persona_root: Option<String>,
}

impl Default for ActivationConfig {
    fn default() -> Self {
        Self {
            nodes_table: "current_nodes".to_string(),
            edges_table: "current_edges".to_string(),
            max_depth: 3,
            decay: 0.75,
            energy_cutoff: 0.01,
            limit: 15,
            include_schema: true,
            schema_limit: 8,
            persona_root: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ActivatedNode {
    pub id: String,
    pub node_type: String,
    pub name: String,
    pub properties: Value,
    pub energy: f64,
    pub depth: usize,
    pub path: String,
}

pub fn spreading_activation(
    conn: &Connection,
    anchor_ids: &[String],
    config: &ActivationConfig,
) -> Result<Vec<ActivatedNode>> {
    if anchor_ids.is_empty() {
        return Ok(Vec::new());
    }

    let base_nodes_tbl = &config.nodes_table;
    let base_edges_tbl = &config.edges_table;
    let (persona_cte, nodes_tbl, edges_tbl): (String, &str, &str) = match config
        .persona_root
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        Some(p_root) if base_nodes_tbl != "nodes" && base_edges_tbl != "edges" => {
            let p_esc = p_root.replace('\'', "''");
            (
                format!(
                    "WITH _persona_nodes AS (SELECT * FROM {base_nodes_tbl} WHERE _stream_kind = 'schema' OR identity_id IN (SELECT stream_row_id FROM persona_streams WHERE persona_root = '{p_esc}')),\n\
                     _persona_edges AS (SELECT * FROM {base_edges_tbl} WHERE _stream_kind = 'schema' OR identity_id IN (SELECT stream_row_id FROM persona_streams WHERE persona_root = '{p_esc}'))\n"
                ),
                "_persona_nodes",
                "_persona_edges",
            )
        }
        _ => (String::new(), base_nodes_tbl.as_str(), base_edges_tbl.as_str()),
    };

    let eff_cutoff = if config.energy_cutoff >= 0.05 {
        config.energy_cutoff.min(0.012)
    } else {
        config.energy_cutoff.max(0.0001)
    };
    let eff_decay = if (config.decay - 0.5).abs() < f64::EPSILON {
        0.7
    } else {
        config.decay
    };

    // Deduplicate anchors preserving order
    let mut unique_anchors = Vec::new();
    let mut seen_anchors = HashSet::new();
    for a in anchor_ids {
        if seen_anchors.insert(a.clone()) {
            unique_anchors.push(a.clone());
        }
    }

    let mut boosted_node_types: HashSet<String> = HashSet::new();
    let mut boosted_relations: HashSet<String> = HashSet::new();
    let mut frontier: Vec<(String, String, f64, usize, String)> = Vec::new();
    let mut total_energy: HashMap<String, f64> = HashMap::new();
    let mut min_depth: HashMap<String, usize> = HashMap::new();
    let mut best_path: HashMap<String, String> = HashMap::new();
    let mut best_path_energy: HashMap<String, f64> = HashMap::new();
    let mut activated_instance_types: HashMap<String, f64> = HashMap::new();
    let mut traversed_relations: HashMap<String, f64> = HashMap::new();

    let re_rel = Regex::new(r":([a-zA-Z_][a-zA-Z0-9_]*)").unwrap();

    // Load anchor rows & inspect top-down virtual schema edges
    let mut found_any = false;
    for aid in &unique_anchors {
        let row: Option<(String, String, String, String)> = conn
            .query_row(
                &format!("{persona_cte}SELECT id, type, name, properties FROM {nodes_tbl} WHERE id = ?1 LIMIT 1"),
                params![aid],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()?;
        if let Some((nid, ntype, nname, props_raw)) = row {
            found_any = true;
            let label = if nname.is_empty() { nid.clone() } else { nname };

            match ntype.as_str() {
                "NodeType" => {
                    boosted_node_types.insert(label.clone());
                }
                "RelationType" => {
                    boosted_relations.insert(label.clone());
                }
                "DerivedRelation" | "PathSummary" => {
                    for caps in re_rel.captures_iter(&props_raw) {
                        boosted_relations.insert(caps[1].to_string());
                    }
                }
                "SchemaStream" => {
                    let mut st_t = conn.prepare(&format!(
                        "{persona_cte}SELECT n.name FROM {edges_tbl} e JOIN {nodes_tbl} n ON e.target_id = n.id
                         WHERE e.source_id = ?1 AND e.relation = 'defines_type'"
                    ))?;
                    for name in st_t.query_map(params![&nid], |r| r.get::<_, String>(0))? {
                        let nm = name?;
                        if !nm.is_empty() {
                            boosted_node_types.insert(nm);
                        }
                    }
                    let mut st_r = conn.prepare(&format!(
                        "{persona_cte}SELECT n.name FROM {edges_tbl} e JOIN {nodes_tbl} n ON e.target_id = n.id
                         WHERE e.source_id = ?1 AND e.relation = 'defines_relation'"
                    ))?;
                    for name in st_r.query_map(params![&nid], |r| r.get::<_, String>(0))? {
                        let nm = name?;
                        if !nm.is_empty() {
                            boosted_relations.insert(nm);
                        }
                    }
                }
                _ => {
                    *activated_instance_types.entry(ntype.clone()).or_insert(0.0) += 1.0;
                }
            }

            total_energy.insert(nid.clone(), 1.0);
            min_depth.insert(nid.clone(), 0);
            best_path.insert(nid.clone(), label.clone());
            best_path_energy.insert(nid.clone(), 1.0);
            frontier.push((nid, String::new(), 1.0, 0, label));
        }
    }

    if !found_any {
        return Ok(Vec::new());
    }

    // Caches for per-relation degrees
    let mut rel_deg_cache: HashMap<String, HashMap<(String, bool), usize>> = HashMap::new();
    let mut single_rel_deg_cache: HashMap<(String, String), usize> = HashMap::new();

    let mut get_rel_counts = |nid: &str| -> Result<HashMap<(String, bool), usize>> {
        if let Some(cached) = rel_deg_cache.get(nid) {
            return Ok(cached.clone());
        }
        let mut counts = HashMap::new();
        {
            let mut st_out = conn.prepare(&format!(
                "{persona_cte}SELECT relation, COUNT(*) FROM {edges_tbl} WHERE source_id = ?1 GROUP BY relation"
            ))?;
            for row in st_out.query_map(params![nid], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)? as usize))
            })? {
                let (rel, cnt) = row?;
                counts.insert((rel, true), cnt);
            }
        }
        {
            let mut st_in = conn.prepare(&format!(
                "{persona_cte}SELECT relation, COUNT(*) FROM {edges_tbl} WHERE target_id = ?1 GROUP BY relation"
            ))?;
            for row in st_in.query_map(params![nid], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)? as usize))
            })? {
                let (rel, cnt) = row?;
                counts.insert((rel, false), cnt);
            }
        }
        rel_deg_cache.insert(nid.to_string(), counts.clone());
        Ok(counts)
    };

    let mut get_single_rel_deg = |nid: &str, rel: &str| -> Result<usize> {
        let key = (nid.to_string(), rel.to_string());
        if let Some(&d) = single_rel_deg_cache.get(&key) {
            return Ok(d);
        }
        let c_out: i64 = conn.query_row(
            &format!("{persona_cte}SELECT COUNT(*) FROM {edges_tbl} WHERE source_id = ?1 AND relation = ?2"),
            params![nid, rel],
            |r| r.get(0),
        )?;
        let c_in: i64 = conn.query_row(
            &format!("{persona_cte}SELECT COUNT(*) FROM {edges_tbl} WHERE target_id = ?1 AND relation = ?2"),
            params![nid, rel],
            |r| r.get(0),
        )?;
        let total = (c_out + c_in) as usize;
        single_rel_deg_cache.insert(key, total);
        Ok(total)
    };

    // BFS-style energy diffusion
    for depth in 0..config.max_depth {
        if frontier.is_empty() {
            break;
        }
        let mut next_frontier_map: HashMap<String, (String, f64, usize, String)> = HashMap::new();

        for (curr_id, prev_id, energy, _d, curr_path) in &frontier {
            let counts = get_rel_counts(curr_id)?;
            for ((rel, is_out), fan_out) in counts {
                if fan_out == 0 {
                    continue;
                }
                let rel_boost = if boosted_relations.contains(&rel) {
                    1.5
                } else {
                    1.0
                };
                let step_energy = (*energy * eff_decay * rel_boost) / (fan_out as f64).sqrt();
                if step_energy < eff_cutoff {
                    continue;
                }

                let neighbors: Vec<(String, String, String)> = if is_out {
                    let mut st = conn.prepare(&format!(
                        "{persona_cte}SELECT e.target_id, COALESCE(n.type, ''), COALESCE(n.name, '')
                         FROM {edges_tbl} e
                         LEFT JOIN {nodes_tbl} n ON e.target_id = n.id
                         WHERE e.source_id = ?1 AND e.relation = ?2"
                    ))?;
                    let mut out = Vec::new();
                    for row in st.query_map(params![curr_id, &rel], |r| {
                        Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                    })? {
                        out.push(row?);
                    }
                    out
                } else {
                    let mut st = conn.prepare(&format!(
                        "{persona_cte}SELECT e.source_id, COALESCE(n.type, ''), COALESCE(n.name, '')
                         FROM {edges_tbl} e
                         LEFT JOIN {nodes_tbl} n ON e.source_id = n.id
                         WHERE e.target_id = ?1 AND e.relation = ?2"
                    ))?;
                    let mut out = Vec::new();
                    for row in st.query_map(params![curr_id, &rel], |r| {
                        Ok((r.get(0)?, r.get(1)?, r.get(2)?))
                    })? {
                        out.push(row?);
                    }
                    out
                };

                for (next_id, next_type, next_name) in neighbors {
                    if &next_id == prev_id || &next_id == curr_id {
                        continue; // Bounce-back cycle prevention
                    }
                    let target_deg = get_single_rel_deg(&next_id, &rel)?.max(1);
                    let type_boost = if boosted_node_types.contains(&next_type) {
                        1.4
                    } else {
                        1.0
                    };
                    let received = (step_energy * type_boost) / (target_deg as f64).sqrt();
                    if received < eff_cutoff {
                        continue;
                    }

                    *total_energy.entry(next_id.clone()).or_insert(0.0) += received;
                    min_depth
                        .entry(next_id.clone())
                        .and_modify(|d| *d = (*d).min(depth + 1))
                        .or_insert(depth + 1);

                    let next_label = if next_name.is_empty() {
                        next_id.clone()
                    } else {
                        next_name
                    };
                    let arrow = if is_out {
                        format!(" -[:{rel}]-> ")
                    } else {
                        format!(" <-[:{rel}]- ")
                    };
                    let new_path = format!("{curr_path}{arrow}{next_label}");

                    let is_better = best_path_energy
                        .get(&next_id)
                        .map(|&e| received > e)
                        .unwrap_or(true);
                    if is_better {
                        best_path_energy.insert(next_id.clone(), received);
                        best_path.insert(next_id.clone(), new_path.clone());
                    }

                    if !next_type.is_empty() {
                        *activated_instance_types.entry(next_type).or_insert(0.0) += received;
                    }
                    *traversed_relations.entry(rel.clone()).or_insert(0.0) += received;

                    next_frontier_map
                        .entry(next_id.clone())
                        .and_modify(|entry| {
                            entry.1 += received;
                        })
                        .or_insert((curr_id.clone(), received, depth + 1, new_path));
                }
            }
        }

        frontier = next_frontier_map
            .into_iter()
            .map(|(nid, (prev, en, d, p))| (nid, prev, en, d, p))
            .collect();
    }

    // Bottom-up virtual schema projection (if enabled)
    let schema_meta_types: HashSet<&str> = [
        "Type",
        "NodeType",
        "RelationType",
        "DerivedRelation",
        "ValueType",
        "SchemaStream",
        "NamedQuery",
        "PathSummary",
        "QueryFunction",
        "KcatsModule",
    ]
    .into_iter()
    .collect();

    if config.include_schema {
        for (ntype, en) in &activated_instance_types {
            if let Some(schema_id) = conn
                .query_row(
                    &format!(
                        "{persona_cte}SELECT id FROM {nodes_tbl} WHERE type = 'NodeType' AND name = ?1 LIMIT 1"
                    ),
                    params![ntype],
                    |r| r.get::<_, String>(0),
                )
                .optional()?
            {
                let bonus = en * 0.25;
                *total_energy.entry(schema_id.clone()).or_insert(0.0) += bonus;
                min_depth.entry(schema_id.clone()).or_insert(1);
                best_path
                    .entry(schema_id)
                    .or_insert_with(|| format!("(virtual schema: {ntype})"));
            }
        }
        for (rel, en) in &traversed_relations {
            if let Some(schema_id) = conn
                .query_row(
                    &format!(
                        "{persona_cte}SELECT id FROM {nodes_tbl} WHERE type = 'RelationType' AND name = ?1 LIMIT 1"
                    ),
                    params![rel],
                    |r| r.get::<_, String>(0),
                )
                .optional()?
            {
                let bonus = en * 0.25;
                *total_energy.entry(schema_id.clone()).or_insert(0.0) += bonus;
                min_depth.entry(schema_id.clone()).or_insert(1);
                best_path
                    .entry(schema_id)
                    .or_insert_with(|| format!("(virtual relation: {rel})"));
            }
        }
    }

    // Hydrate and sort results by descending energy
    let mut instance_results = Vec::new();
    let mut schema_results = Vec::new();

    for (nid, energy) in total_energy {
        let row: Option<(String, String, String)> = conn
            .query_row(
                &format!("{persona_cte}SELECT type, name, properties FROM {nodes_tbl} WHERE id = ?1 LIMIT 1"),
                params![&nid],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;
        if let Some((node_type, name, props_str)) = row {
            let props: Value = serde_json::from_str(&props_str).unwrap_or(Value::Object(Default::default()));
            let rec = ActivatedNode {
                id: nid.clone(),
                node_type: node_type.clone(),
                name,
                properties: props,
                energy,
                depth: *min_depth.get(&nid).unwrap_or(&0),
                path: best_path.get(&nid).cloned().unwrap_or_default(),
            };
            if schema_meta_types.contains(node_type.as_str()) {
                schema_results.push(rec);
            } else {
                instance_results.push(rec);
            }
        }
    }

    instance_results.sort_by(|a, b| {
        b.energy
            .partial_cmp(&a.energy)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.id.cmp(&b.id))
    });
    instance_results.truncate(config.limit);

    if config.include_schema {
        schema_results.sort_by(|a, b| {
            b.energy
                .partial_cmp(&a.energy)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.id.cmp(&b.id))
        });
        schema_results.truncate(config.schema_limit);
        instance_results.extend(schema_results);
    }

    Ok(instance_results)
}
