use crate::cypher::parser::{
    split_top_level_and, split_top_level_commas, CypherQuery, EdgeDirection, EdgePattern,
    NodePattern, PathElement,
};
use crate::error::{Result, StoreError};
use regex::Regex;
use serde_json::Value;
use std::collections::{HashMap, HashSet};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TrustScope {
    /// Root `SubverseIdentity` address (`b64(root_id)`) anchoring the trust graph.
    pub self_root_address: String,
    /// Private Vault `contacts` stream ID storing locally accepted `introduced` edges.
    pub contacts_stream_id: String,
    /// Additional device `contacts` stream IDs belonging to the same persona.
    pub extra_contacts_streams: Vec<String>,
    /// Additional locally authored stream IDs (e.g. Vault, weaves, media, settings).
    pub extra_trusted_streams: Vec<String>,
    /// Maximum hop depth when walking `introduced` edges from `self_root_address`.
    pub max_hops: usize,
}

#[derive(Debug, Clone)]
pub struct CompileConfig {
    pub nodes_table: String,
    pub edges_table: String,
    pub inverses_map: HashMap<String, String>,
    pub trust_scope: Option<TrustScope>,
    pub persona_root: Option<String>,
}

impl Default for CompileConfig {
    fn default() -> Self {
        Self {
            nodes_table: "current_nodes".to_string(),
            edges_table: "current_edges".to_string(),
            inverses_map: HashMap::new(),
            trust_scope: None,
            persona_root: None,
        }
    }
}

impl CompileConfig {
    /// Targets the legacy mutable `nodes`/`edges` tables (for compatibility with existing `graph.db`).
    pub fn legacy_tables() -> Self {
        Self {
            nodes_table: "nodes".to_string(),
            edges_table: "edges".to_string(),
            inverses_map: HashMap::new(),
            trust_scope: None,
            persona_root: None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct CompiledQuery {
    pub sql: String,
    pub columns: Vec<String>,
    /// Columns whose SQL expression produces a serialized JSON object/array to be parsed on read.
    pub json_columns: HashSet<String>,
}

pub struct CypherCompiler {
    config: CompileConfig,
    node_var_count: usize,
    edge_var_count: usize,
    cte_count: usize,
    vlp_aliases: HashMap<String, String>,
}

impl CypherCompiler {
    pub fn new(config: CompileConfig) -> Self {
        Self {
            config,
            node_var_count: 0,
            edge_var_count: 0,
            cte_count: 0,
            vlp_aliases: HashMap::new(),
        }
    }

    pub fn compile(&mut self, query: &CypherQuery) -> Result<CompiledQuery> {
        let mut paths = query.paths.clone();
        let mut node_map: HashMap<String, NodePattern> = HashMap::new();
        let mut edge_map: HashMap<String, EdgePattern> = HashMap::new();

        // 1. Assign anonymous variable names and register node/edge metadata
        for path in &mut paths {
            for elem in path.iter_mut() {
                match elem {
                    PathElement::Node(n) => {
                        if n.var.is_none() {
                            self.node_var_count += 1;
                            n.var = Some(format!("_n{}", self.node_var_count));
                        }
                        let v = n.var.clone().unwrap();
                        node_map
                            .entry(v)
                            .and_modify(|existing| {
                                if existing.label.is_none() {
                                    existing.label = n.label.clone();
                                }
                                for (k, val) in &n.props {
                                    existing.props.insert(k.clone(), val.clone());
                                }
                            })
                            .or_insert_with(|| n.clone());
                    }
                    PathElement::Edge(e) => {
                        if e.var.is_none() {
                            self.edge_var_count += 1;
                            e.var = Some(format!("_e{}", self.edge_var_count));
                        }
                        let v = e.var.clone().unwrap();
                        edge_map.entry(v).or_insert_with(|| e.clone());
                    }
                }
            }
        }

        if paths.is_empty() {
            return Err(StoreError::CypherCompile(
                "at least one MATCH path is required".into(),
            ));
        }

        let mut nodes_tbl = self.config.nodes_table.clone();
        let mut edges_tbl = self.config.edges_table.clone();

        let mut ctes: Vec<String> = Vec::new();
        let mut needs_recursive = false;

        if let Some(ref p_root) = self.config.persona_root {
            if nodes_tbl != "nodes" && edges_tbl != "edges" {
                let p_esc = p_root.replace('\'', "''");
                ctes.push(format!(
                    "_persona_nodes AS (\n\
                     \x20 SELECT * FROM {nodes_tbl} pn\n\
                     \x20 WHERE pn._stream_kind = 'schema'\n\
                     \x20    OR pn.identity_id IN (SELECT stream_row_id FROM persona_streams WHERE persona_root = '{p_esc}')\n\
                     )"
                ));
                ctes.push(format!(
                    "_persona_edges AS (\n\
                     \x20 SELECT * FROM {edges_tbl} pe\n\
                     \x20 WHERE pe._stream_kind = 'schema'\n\
                     \x20    OR pe.identity_id IN (SELECT stream_row_id FROM persona_streams WHERE persona_root = '{p_esc}')\n\
                     )"
                ));
                nodes_tbl = "_persona_nodes".to_string();
                edges_tbl = "_persona_edges".to_string();
            }
        }

        if let Some(ref scope) = self.config.trust_scope {
            if nodes_tbl != "nodes" && edges_tbl != "edges" {
                needs_recursive = true;
                ctes.extend(Self::build_trust_scope_ctes(scope, &nodes_tbl, &edges_tbl));
                nodes_tbl = "_trusted_nodes".to_string();
                edges_tbl = "_trusted_edges".to_string();
            }
        }
        let mut join_clauses: Vec<String> = Vec::new();
        let mut where_conds: Vec<String> = Vec::new();
        let mut joined_nodes: HashSet<String> = HashSet::new();
        let mut joined_edges: HashSet<String> = HashSet::new();
        let mut optional_vars: HashSet<String> = HashSet::new();
        let known_vars: HashSet<String> = node_map
            .keys()
            .chain(edge_map.keys())
            .cloned()
            .collect();

        // Start FROM clause with the first node of the first path
        let first_node_var = match &paths[0][0] {
            PathElement::Node(n) => n.var.clone().unwrap(),
            _ => {
                return Err(StoreError::CypherCompile(
                    "path must start with a node pattern".into(),
                ))
            }
        };
        let from_clause = format!("FROM {nodes_tbl} AS n_{first_node_var}");
        joined_nodes.insert(first_node_var.clone());

        // Apply inline label/props of the first node (if first path is not optional)
        if !query.optional_path_indices.contains(&0) {
            if let Some(first_np) = node_map.get(&first_node_var) {
                self.push_node_filters(&first_node_var, first_np, &mut where_conds);
            }
        }

        let mut filtered_nodes: HashSet<String> = HashSet::new();
        if !query.optional_path_indices.contains(&0) {
            filtered_nodes.insert(first_node_var.clone());
        }

        // 2. Process each path
        for (p_idx, path) in paths.iter().enumerate() {
            let is_optional = query.optional_path_indices.contains(&p_idx);
            let join_kw = if is_optional { "LEFT JOIN" } else { "JOIN" };
            let mut pending_opt_conds: Vec<String> = if is_optional {
                query
                    .path_where_clauses
                    .get(&p_idx)
                    .map(|w| split_top_level_and(w))
                    .unwrap_or_default()
            } else {
                Vec::new()
            };

            // Single-node path
            if path.len() == 1 {
                if let PathElement::Node(n) = &path[0] {
                    let nv = n.var.as_ref().unwrap();
                    if !joined_nodes.contains(nv) {
                        if is_optional {
                            let mut on_conds = vec!["1=1".to_string()];
                            self.push_node_filters(nv, n, &mut on_conds);
                            for c in pending_opt_conds.drain(..) {
                                on_conds.push(format!(
                                    "({})",
                                    self.translate_where(&c, &node_map, &edge_map)
                                ));
                            }
                            join_clauses.push(format!(
                                "LEFT JOIN {nodes_tbl} AS n_{nv} ON {}",
                                on_conds.join(" AND ")
                            ));
                            optional_vars.insert(nv.clone());
                        } else {
                            join_clauses.push(format!("JOIN {nodes_tbl} AS n_{nv}"));
                            if filtered_nodes.insert(nv.clone()) {
                                self.push_node_filters(nv, n, &mut where_conds);
                            }
                        }
                        joined_nodes.insert(nv.clone());
                    } else if !is_optional && filtered_nodes.insert(nv.clone()) {
                        self.push_node_filters(nv, n, &mut where_conds);
                    }
                }
                continue;
            }

            // Reorient a 1-hop path if the target is already joined and the source is not
            let effective_path: Vec<PathElement> = if path.len() == 3 {
                if let (
                    PathElement::Node(n1),
                    PathElement::Edge(e),
                    PathElement::Node(n2),
                ) = (&path[0], &path[1], &path[2])
                {
                    let v1 = n1.var.as_ref().unwrap();
                    let v2 = n2.var.as_ref().unwrap();
                    if !joined_nodes.contains(v1) && joined_nodes.contains(v2) {
                        let mut flipped = e.clone();
                        flipped.direction = match e.direction {
                            EdgeDirection::Right => EdgeDirection::Left,
                            EdgeDirection::Left => EdgeDirection::Right,
                            EdgeDirection::Undirected => EdgeDirection::Undirected,
                        };
                        vec![
                            PathElement::Node(n2.clone()),
                            PathElement::Edge(flipped),
                            PathElement::Node(n1.clone()),
                        ]
                    } else {
                        path.clone()
                    }
                } else {
                    path.clone()
                }
            } else {
                path.clone()
            };

            // Walk hops: (n_left)-[edge]-(n_right)
            let mut idx = 0;
            while idx + 2 < effective_path.len() {
                let (n_left, edge, n_right) = match (
                    &effective_path[idx],
                    &effective_path[idx + 1],
                    &effective_path[idx + 2],
                ) {
                    (PathElement::Node(a), PathElement::Edge(e), PathElement::Node(b)) => (a, e, b),
                    _ => {
                        return Err(StoreError::CypherCompile(
                            "malformed alternating node-edge-node pattern".into(),
                        ))
                    }
                };

                let lv = n_left.var.as_ref().unwrap();
                let ev = edge.var.as_ref().unwrap();
                let rv = n_right.var.as_ref().unwrap();

                // Ensure left node is joined
                if !joined_nodes.contains(lv) {
                    if is_optional {
                        let mut on_conds = vec!["1=1".to_string()];
                        self.push_node_filters(lv, n_left, &mut on_conds);
                        join_clauses.push(format!(
                            "LEFT JOIN {nodes_tbl} AS n_{lv} ON {}",
                            on_conds.join(" AND ")
                        ));
                        optional_vars.insert(lv.clone());
                    } else {
                        join_clauses.push(format!("JOIN {nodes_tbl} AS n_{lv}"));
                        if filtered_nodes.insert(lv.clone()) {
                            self.push_node_filters(lv, n_left, &mut where_conds);
                        }
                    }
                    joined_nodes.insert(lv.clone());
                } else if !is_optional && filtered_nodes.insert(lv.clone()) {
                    self.push_node_filters(lv, n_left, &mut where_conds);
                }

                if edge.is_var_length {
                    needs_recursive = true;
                    self.cte_count += 1;
                    let cte_name = format!("_vlp_{}", self.cte_count);
                    let cte_alias = format!("{cte_name}_{ev}");
                    self.vlp_aliases.insert(ev.clone(), cte_alias.clone());
                    let cte_sql = self.build_var_length_cte(&cte_name, edge, &edges_tbl);
                    ctes.push(cte_sql);

                    let mut on_edge = vec![format!("{cte_alias}.start_id = n_{lv}.id")];
                    if joined_nodes.contains(rv) {
                        on_edge.push(format!("{cte_alias}.end_id = n_{rv}.id"));
                    }
                    joined_edges.insert(ev.clone());
                    if is_optional {
                        optional_vars.insert(ev.clone());
                        self.drain_ready_opt_conds(
                            &mut pending_opt_conds,
                            &joined_nodes,
                            &joined_edges,
                            ev,
                            &known_vars,
                            &node_map,
                            &edge_map,
                            &mut on_edge,
                        );
                    }
                    join_clauses.push(format!(
                        "{join_kw} {cte_name} AS {cte_alias} ON {}",
                        on_edge.join(" AND ")
                    ));

                    if !joined_nodes.contains(rv) {
                        let mut on_right = vec![format!("n_{rv}.id = {cte_alias}.end_id")];
                        if is_optional {
                            self.push_node_filters(rv, n_right, &mut on_right);
                            self.drain_ready_opt_conds(
                                &mut pending_opt_conds,
                                &joined_nodes,
                                &joined_edges,
                                rv,
                                &known_vars,
                                &node_map,
                                &edge_map,
                                &mut on_right,
                            );
                            optional_vars.insert(rv.clone());
                        } else if filtered_nodes.insert(rv.clone()) {
                            self.push_node_filters(rv, n_right, &mut where_conds);
                        }
                        join_clauses.push(format!(
                            "{join_kw} {nodes_tbl} AS n_{rv} ON {}",
                            on_right.join(" AND ")
                        ));
                        joined_nodes.insert(rv.clone());
                    }
                } else {
                    // Fixed 1-hop edge join
                    let edge_cond = self.build_edge_join_condition(ev, lv, rv, edge, joined_nodes.contains(rv));
                    let mut on_edge = vec![edge_cond];
                    for (pk, pv) in &edge.props {
                        on_edge.push(format!(
                            "{} = {}",
                            self.format_edge_prop(ev, pk),
                            format_sql_literal(pv)
                        ));
                    }
                    joined_edges.insert(ev.clone());
                    if is_optional {
                        optional_vars.insert(ev.clone());
                        self.drain_ready_opt_conds(
                            &mut pending_opt_conds,
                            &joined_nodes,
                            &joined_edges,
                            ev,
                            &known_vars,
                            &node_map,
                            &edge_map,
                            &mut on_edge,
                        );
                    }
                    join_clauses.push(format!(
                        "{join_kw} {edges_tbl} AS e_{ev} ON {}",
                        on_edge.join(" AND ")
                    ));

                    if !joined_nodes.contains(rv) {
                        let right_id_expr = self.edge_other_endpoint_expr(ev, lv, edge);
                        let mut on_right = vec![format!("n_{rv}.id = {right_id_expr}")];

                        // Prevent 2-hop self-bounces like (a)-[:child_of]->(p)<-[:child_of]-(b)
                        // from matching a == b (e.g. a person being their own sibling).
                        if idx >= 2 {
                            if let (PathElement::Node(prev_n), PathElement::Edge(prev_e)) =
                                (&effective_path[idx - 2], &effective_path[idx - 1])
                            {
                                let prev_v = prev_n.var.as_ref().unwrap();
                                if prev_v != rv
                                    && !prev_e.relations.is_empty()
                                    && prev_e.relations == edge.relations
                                    && prev_e.direction != edge.direction
                                {
                                    let neq = format!("n_{prev_v}.id <> n_{rv}.id");
                                    if is_optional {
                                        on_right.push(neq);
                                    } else {
                                        where_conds.push(neq);
                                    }
                                }
                            }
                        }

                        if is_optional {
                            self.push_node_filters(rv, n_right, &mut on_right);
                            self.drain_ready_opt_conds(
                                &mut pending_opt_conds,
                                &joined_nodes,
                                &joined_edges,
                                rv,
                                &known_vars,
                                &node_map,
                                &edge_map,
                                &mut on_right,
                            );
                            optional_vars.insert(rv.clone());
                        } else if filtered_nodes.insert(rv.clone()) {
                            self.push_node_filters(rv, n_right, &mut where_conds);
                        }
                        join_clauses.push(format!(
                            "{join_kw} {nodes_tbl} AS n_{rv} ON {}",
                            on_right.join(" AND ")
                        ));
                        joined_nodes.insert(rv.clone());
                    } else if !is_optional && filtered_nodes.insert(rv.clone()) {
                        self.push_node_filters(rv, n_right, &mut where_conds);
                    }
                }

                idx += 2;
            }
        }

        // 3. Global WHERE clause
        if let Some(wc) = &query.where_clause {
            let translated = self.translate_where(wc, &node_map, &edge_map);
            if !translated.is_empty() {
                where_conds.push(format!("({translated})"));
            }
        }

        // 4. SELECT projection + GROUP BY detection
        let mut select_exprs = Vec::new();
        let mut columns = Vec::new();
        let mut json_columns = HashSet::new();
        let mut group_by_exprs = Vec::new();
        let mut has_aggregate = false;

        let re_as = Regex::new(r"(?i)^(.+?)\s+AS\s+`?([a-zA-Z_][a-zA-Z0-9_-]*)`?$").unwrap();
        let re_agg = Regex::new(r"(?i)\b(COUNT|SUM|AVG|MIN|MAX|COLLECT)\s*\(").unwrap();

        for raw_item in &query.return_items {
            let item = raw_item.trim();
            let (expr_str, alias) = if let Some(caps) = re_as.captures(item) {
                (caps[1].trim().to_string(), caps[2].trim().to_string())
            } else {
                (item.to_string(), item.to_string())
            };

            let is_agg = re_agg.is_match(&expr_str);
            if is_agg {
                has_aggregate = true;
            }

            let sql_expr = if node_map.contains_key(&expr_str) {
                json_columns.insert(alias.clone());
                if nodes_tbl != "nodes" {
                    format!(
                        "CASE WHEN n_{v}.id IS NULL THEN NULL ELSE json_object('id', n_{v}.id, 'type', n_{v}.type, 'name', n_{v}.name, 'stream_id', n_{v}._stream_id, 'properties', json(n_{v}.properties)) END",
                        v = expr_str
                    )
                } else {
                    format!(
                        "CASE WHEN n_{v}.id IS NULL THEN NULL ELSE json_object('id', n_{v}.id, 'type', n_{v}.type, 'name', n_{v}.name, 'properties', json(n_{v}.properties)) END",
                        v = expr_str
                    )
                }
            } else if edge_map.contains_key(&expr_str) {
                json_columns.insert(alias.clone());
                if edges_tbl != "edges" {
                    format!(
                        "CASE WHEN e_{v}.source_id IS NULL THEN NULL ELSE json_object('source_id', e_{v}.source_id, 'target_id', e_{v}.target_id, 'relation', e_{v}.relation, 'stream_id', e_{v}._stream_id, 'properties', json(e_{v}.properties)) END",
                        v = expr_str
                    )
                } else {
                    format!(
                        "CASE WHEN e_{v}.source_id IS NULL THEN NULL ELSE json_object('source_id', e_{v}.source_id, 'target_id', e_{v}.target_id, 'relation', e_{v}.relation, 'properties', json(e_{v}.properties)) END",
                        v = expr_str
                    )
                }
            } else {
                if expr_str.to_ascii_lowercase().contains("collect(") {
                    json_columns.insert(alias.clone());
                }
                self.translate_expr(&expr_str, &node_map, &edge_map)
            };

            if !is_agg {
                group_by_exprs.push(sql_expr.clone());
            }

            select_exprs.push(format!("{sql_expr} AS \"{}\"", alias.replace('"', "\"\"")));
            columns.push(alias);
        }

        // 5. Assemble final SQL
        let mut sql = String::new();
        if !ctes.is_empty() {
            sql.push_str(if needs_recursive {
                "WITH RECURSIVE\n"
            } else {
                "WITH\n"
            });
            sql.push_str(&ctes.join(",\n"));
            sql.push('\n');
        }

        sql.push_str("SELECT ");
        if query.distinct {
            sql.push_str("DISTINCT ");
        }
        sql.push_str(&select_exprs.join(", "));
        sql.push('\n');
        sql.push_str(&from_clause);

        for jc in &join_clauses {
            sql.push('\n');
            sql.push_str(jc);
        }

        if !where_conds.is_empty() {
            sql.push_str("\nWHERE ");
            sql.push_str(&where_conds.join(" AND "));
        }

        if has_aggregate && !group_by_exprs.is_empty() {
            sql.push_str("\nGROUP BY ");
            sql.push_str(&group_by_exprs.join(", "));
        }

        if let Some(ob) = &query.order_by {
            let translated_ob = self.translate_order_by(ob, &node_map, &edge_map);
            sql.push_str("\nORDER BY ");
            sql.push_str(&translated_ob);
        }

        if let Some(limit) = query.limit {
            sql.push_str(&format!("\nLIMIT {limit}"));
            if let Some(skip) = query.skip {
                sql.push_str(&format!(" OFFSET {skip}"));
            }
        } else if let Some(skip) = query.skip {
            sql.push_str(&format!("\nLIMIT -1 OFFSET {skip}"));
        }

        Ok(CompiledQuery {
            sql,
            columns,
            json_columns,
        })
    }

    fn push_node_filters(&self, var: &str, np: &NodePattern, out: &mut Vec<String>) {
        if let Some(lbl) = &np.label {
            out.push(format!("n_{var}.type = '{}'", lbl.replace('\'', "''")));
        }
        for (k, v) in &np.props {
            out.push(format!(
                "{} = {}",
                self.format_node_prop(var, k),
                format_sql_literal(v)
            ));
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn drain_ready_opt_conds(
        &self,
        pending: &mut Vec<String>,
        joined_nodes: &HashSet<String>,
        joined_edges: &HashSet<String>,
        current_var: &str,
        known_vars: &HashSet<String>,
        node_map: &HashMap<String, NodePattern>,
        edge_map: &HashMap<String, EdgePattern>,
        out: &mut Vec<String>,
    ) {
        if pending.is_empty() {
            return;
        }
        let re_ident = Regex::new(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\b").unwrap();
        let mut remaining = Vec::new();
        for cond in pending.drain(..) {
            let mut ready = true;
            for caps in re_ident.captures_iter(&cond) {
                let id = &caps[1];
                if known_vars.contains(id)
                    && id != current_var
                    && !joined_nodes.contains(id)
                    && !joined_edges.contains(id)
                {
                    ready = false;
                    break;
                }
            }
            if ready {
                out.push(format!(
                    "({})",
                    self.translate_where(&cond, node_map, edge_map)
                ));
            } else {
                remaining.push(cond);
            }
        }
        *pending = remaining;
    }

    /// Builds the `ON` condition for a single-hop edge join, supporting directed, reverse,
    /// undirected, multi-relation (`REL1|REL2`), and inverse relation mappings.
    fn build_edge_join_condition(
        &self,
        ev: &str,
        lv: &str,
        rv: &str,
        edge: &EdgePattern,
        right_joined: bool,
    ) -> String {
        let mut forward_rels = Vec::new();
        let mut reverse_rels = Vec::new();

        for r in &edge.relations {
            forward_rels.push(r.clone());
            if let Some(inv) = self.config.inverses_map.get(r) {
                reverse_rels.push(inv.clone());
            }
        }

        let fmt_in = |rels: &[String]| -> String {
            if rels.len() == 1 {
                format!("e_{ev}.relation = '{}'", rels[0].replace('\'', "''"))
            } else {
                let list: Vec<String> = rels
                    .iter()
                    .map(|r| format!("'{}'", r.replace('\'', "''")))
                    .collect();
                format!("e_{ev}.relation IN ({})", list.join(", "))
            }
        };

        let make_branch = |src_is_left: bool, rels: &[String]| -> String {
            let mut parts = Vec::new();
            if src_is_left {
                parts.push(format!("e_{ev}.source_id = n_{lv}.id"));
                if right_joined {
                    parts.push(format!("e_{ev}.target_id = n_{rv}.id"));
                }
            } else {
                parts.push(format!("e_{ev}.target_id = n_{lv}.id"));
                if right_joined {
                    parts.push(format!("e_{ev}.source_id = n_{rv}.id"));
                }
            }
            if !rels.is_empty() {
                parts.push(fmt_in(rels));
            }
            format!("({})", parts.join(" AND "))
        };

        match edge.direction {
            EdgeDirection::Right => {
                if reverse_rels.is_empty() {
                    make_branch(true, &forward_rels)
                } else {
                    format!(
                        "({} OR {})",
                        make_branch(true, &forward_rels),
                        make_branch(false, &reverse_rels)
                    )
                }
            }
            EdgeDirection::Left => {
                if reverse_rels.is_empty() {
                    make_branch(false, &forward_rels)
                } else {
                    format!(
                        "({} OR {})",
                        make_branch(false, &forward_rels),
                        make_branch(true, &reverse_rels)
                    )
                }
            }
            EdgeDirection::Undirected => {
                let mut all_rels = forward_rels;
                for r in reverse_rels {
                    if !all_rels.contains(&r) {
                        all_rels.push(r);
                    }
                }
                format!(
                    "({} OR {})",
                    make_branch(true, &all_rels),
                    make_branch(false, &all_rels)
                )
            }
        }
    }

    fn edge_other_endpoint_expr(&self, ev: &str, lv: &str, edge: &EdgePattern) -> String {
        let has_inverse = edge
            .relations
            .iter()
            .any(|r| self.config.inverses_map.contains_key(r));
        match edge.direction {
            EdgeDirection::Right if !has_inverse => format!("e_{ev}.target_id"),
            EdgeDirection::Left if !has_inverse => format!("e_{ev}.source_id"),
            _ => format!(
                "CASE WHEN e_{ev}.source_id = n_{lv}.id THEN e_{ev}.target_id ELSE e_{ev}.source_id END"
            ),
        }
    }

    /// Generates a SQLite `WITH RECURSIVE` CTE for a variable-length path edge (`*min..max`).
    fn build_var_length_cte(&self, cte_name: &str, edge: &EdgePattern, edges_tbl: &str) -> String {
        let max_hops = edge.max_hops.unwrap_or(8);
        let min_hops = edge.min_hops;

        let rel_filter = if edge.relations.is_empty() {
            String::new()
        } else {
            let list: Vec<String> = edge
                .relations
                .iter()
                .map(|r| format!("'{}'", r.replace('\'', "''")))
                .collect();
            format!(" AND e.relation IN ({})", list.join(", "))
        };

        let mut prop_filter = String::new();
        for (pk, pv) in &edge.props {
            let col = match pk.as_str() {
                "source_id" | "target_id" | "relation" => format!("e.{pk}"),
                "type" => "e.relation".to_string(),
                "_seq" => "e.seq".to_string(),
                "_timestamp" => "e.timestamp".to_string(),
                "_edge_id" => "e.edge_id".to_string(),
                "_row_id" | "_stream_id" | "_asserter" | "_stream_kind" if edges_tbl != "edges" => {
                    format!("e.{pk}")
                }
                _ => format!("json_extract(e.properties, '$.{pk}')"),
            };
            prop_filter.push_str(&format!(" AND {col} = {}", format_sql_literal(pv)));
        }
        let edge_filter = format!("{rel_filter}{prop_filter}");

        let (base_select, step_join) = match edge.direction {
            EdgeDirection::Right => (
                format!(
                    "SELECT e.source_id AS start_id, e.target_id AS end_id, 1 AS depth, ',' || e.source_id || ',' || e.target_id || ',' AS visited\n  FROM {edges_tbl} AS e WHERE 1=1{edge_filter}"
                ),
                format!(
                    "SELECT r.start_id, e.target_id, r.depth + 1, r.visited || e.target_id || ','\n  FROM {cte_name}_raw AS r\n  JOIN {edges_tbl} AS e ON e.source_id = r.end_id{edge_filter}\n  WHERE r.depth < {max_hops} AND instr(r.visited, ',' || e.target_id || ',') = 0"
                ),
            ),
            EdgeDirection::Left => (
                format!(
                    "SELECT e.target_id AS start_id, e.source_id AS end_id, 1 AS depth, ',' || e.target_id || ',' || e.source_id || ',' AS visited\n  FROM {edges_tbl} AS e WHERE 1=1{edge_filter}"
                ),
                format!(
                    "SELECT r.start_id, e.source_id, r.depth + 1, r.visited || e.source_id || ','\n  FROM {cte_name}_raw AS r\n  JOIN {edges_tbl} AS e ON e.target_id = r.end_id{edge_filter}\n  WHERE r.depth < {max_hops} AND instr(r.visited, ',' || e.source_id || ',') = 0"
                ),
            ),
            EdgeDirection::Undirected => (
                format!(
                    "SELECT e.source_id AS start_id, e.target_id AS end_id, 1 AS depth, ',' || e.source_id || ',' || e.target_id || ',' AS visited\n  FROM {edges_tbl} AS e WHERE 1=1{edge_filter}\n  UNION ALL\n  SELECT e.target_id AS start_id, e.source_id AS end_id, 1 AS depth, ',' || e.target_id || ',' || e.source_id || ',' AS visited\n  FROM {edges_tbl} AS e WHERE 1=1{edge_filter}"
                ),
                format!(
                    "SELECT r.start_id, CASE WHEN e.source_id = r.end_id THEN e.target_id ELSE e.source_id END AS end_id, r.depth + 1, r.visited || (CASE WHEN e.source_id = r.end_id THEN e.target_id ELSE e.source_id END) || ','\n  FROM {cte_name}_raw AS r\n  JOIN {edges_tbl} AS e ON (e.source_id = r.end_id OR e.target_id = r.end_id){edge_filter}\n  WHERE r.depth < {max_hops} AND instr(r.visited, ',' || (CASE WHEN e.source_id = r.end_id THEN e.target_id ELSE e.source_id END) || ',') = 0"
                ),
            ),
        };

        let raw_cte = format!(
            "{cte_name}_raw(start_id, end_id, depth, visited) AS (\n  {base_select}\n  UNION ALL\n  {step_join}\n)"
        );

        let final_cte = if edge.is_shortest {
            format!(
                "{cte_name}(start_id, end_id, depth) AS (\n  SELECT start_id, end_id, MIN(depth) AS depth\n  FROM {cte_name}_raw\n  WHERE depth >= {min_hops}\n  GROUP BY start_id, end_id\n)"
            )
        } else {
            format!(
                "{cte_name}(start_id, end_id, depth) AS (\n  SELECT start_id, end_id, depth\n  FROM {cte_name}_raw\n  WHERE depth >= {min_hops}\n)"
            )
        };

        format!("{raw_cte},\n{final_cte}")
    }

    fn build_trust_scope_ctes(
        scope: &TrustScope,
        base_nodes_tbl: &str,
        base_edges_tbl: &str,
    ) -> Vec<String> {
        let self_esc = scope.self_root_address.replace('\'', "''");
        let max_hops = scope.max_hops.max(1);

        let mut contact_streams: Vec<String> = Vec::new();
        if !scope.contacts_stream_id.is_empty() {
            contact_streams.push(scope.contacts_stream_id.clone());
        }
        for s in &scope.extra_contacts_streams {
            if !s.is_empty() && !contact_streams.contains(s) {
                contact_streams.push(s.clone());
            }
        }
        let contact_filter_sql = if contact_streams.is_empty() {
            "1 = 0".to_string()
        } else {
            let quoted: Vec<String> = contact_streams
                .iter()
                .map(|s| format!("'{}'", s.replace('\'', "''")))
                .collect();
            format!("te._stream_id IN ({})", quoted.join(", "))
        };

        let mut own_streams: Vec<String> = contact_streams
            .iter()
            .map(|s| format!("'{}'", s.replace('\'', "''")))
            .collect();
        for s in &scope.extra_trusted_streams {
            if !s.is_empty() {
                let q = format!("'{}'", s.replace('\'', "''"));
                if !own_streams.contains(&q) {
                    own_streams.push(q);
                }
            }
        }
        let own_streams_in = if own_streams.is_empty() {
            "''".to_string()
        } else {
            own_streams.join(", ")
        };

        let target_addr_expr = format!(
            "CASE WHEN te.target_id LIKE 'subverse_%' THEN substr(te.target_id, 10) \
             ELSE COALESCE((SELECT json_extract(tn.properties, '$.address') FROM {base_nodes_tbl} tn WHERE tn.id = te.target_id LIMIT 1), te.target_id) END"
        );

        let roots_raw = format!(
            "_trusted_roots_raw(addr, depth, visited) AS (\n\
             \x20 SELECT '{self_esc}', 0, ',{self_esc},'\n\
             \x20 UNION ALL\n\
             \x20 SELECT {target_addr_expr}, tr.depth + 1, tr.visited || ({target_addr_expr}) || ','\n\
             \x20 FROM _trusted_roots_raw tr\n\
             \x20 JOIN {base_edges_tbl} te\n\
             \x20   ON (te.source_id = ('subverse_' || tr.addr) OR te.source_id = tr.addr)\n\
             \x20  AND te.relation = 'introduced'\n\
             \x20  AND {contact_filter_sql}\n\
             \x20 WHERE tr.depth < {max_hops}\n\
             \x20   AND instr(tr.visited, ',' || ({target_addr_expr}) || ',') = 0\n\
             )"
        );

        let roots_clean = "_trusted_roots(addr) AS (\n\
            \x20 SELECT DISTINCT addr FROM _trusted_roots_raw r\n\
            \x20 WHERE addr <> ''\n\
            \x20   AND NOT EXISTS (\n\
            \x20     SELECT 1 FROM dead_identities d\n\
            \x20     JOIN identities di ON di.root_id = d.root_id\n\
            \x20     WHERE di.asserter = r.addr OR di.identifier = r.addr\n\
            \x20   )\n\
            )"
        .to_string();

        let trusted_nodes = format!(
            "_trusted_nodes AS (\n\
             \x20 SELECT * FROM {base_nodes_tbl} cn\n\
             \x20 WHERE cn._stream_kind = 'schema'\n\
             \x20    OR cn._stream_id IN ({own_streams_in})\n\
             \x20    OR (cn._asserter IN (SELECT addr FROM _trusted_roots)\n\
             \x20        AND NOT EXISTS (\n\
             \x20          SELECT 1 FROM dead_identities d\n\
             \x20          JOIN identities di ON di.id = cn.identity_id\n\
             \x20          WHERE di.root_id = d.root_id\n\
             \x20        ))\n\
             )"
        );

        let trusted_edges = format!(
            "_trusted_edges AS (\n\
             \x20 SELECT * FROM {base_edges_tbl} ce\n\
             \x20 WHERE ce._stream_kind = 'schema'\n\
             \x20    OR ce._stream_id IN ({own_streams_in})\n\
             \x20    OR (ce._asserter IN (SELECT addr FROM _trusted_roots)\n\
             \x20        AND NOT EXISTS (\n\
             \x20          SELECT 1 FROM dead_identities d\n\
             \x20          JOIN identities di ON di.id = ce.identity_id\n\
             \x20          WHERE di.root_id = d.root_id\n\
             \x20        ))\n\
             )"
        );

        vec![roots_raw, roots_clean, trusted_nodes, trusted_edges]
    }

    fn format_node_prop(&self, var: &str, prop: &str) -> String {
        match prop {
            "id" | "type" | "name" => format!("n_{var}.{prop}"),
            "label" => format!("n_{var}.type"),
            "_seq" if self.config.nodes_table != "nodes" => format!("n_{var}.seq"),
            "_timestamp" if self.config.nodes_table != "nodes" => format!("n_{var}.timestamp"),
            "_row_id" | "_stream_id" | "_asserter" | "_stream_kind"
                if self.config.nodes_table != "nodes" =>
            {
                format!("n_{var}.{prop}")
            }
            _ => format!("json_extract(n_{var}.properties, '$.{prop}')"),
        }
    }

    fn format_edge_prop(&self, var: &str, prop: &str) -> String {
        if let Some(vlp_alias) = self.vlp_aliases.get(var) {
            if prop == "depth" || prop == "start_id" || prop == "end_id" {
                return format!("{vlp_alias}.{prop}");
            }
        }
        match prop {
            "source_id" | "target_id" | "relation" => format!("e_{var}.{prop}"),
            "type" => format!("e_{var}.relation"),
            "_seq" if self.config.edges_table != "edges" => format!("e_{var}.seq"),
            "_timestamp" if self.config.edges_table != "edges" => format!("e_{var}.timestamp"),
            "_edge_id" if self.config.edges_table != "edges" => format!("e_{var}.edge_id"),
            "_row_id" | "_stream_id" | "_asserter" | "_stream_kind"
                if self.config.edges_table != "edges" =>
            {
                format!("e_{var}.{prop}")
            }
            _ => format!("json_extract(e_{var}.properties, '$.{prop}')"),
        }
    }

    fn translate_expr(
        &self,
        expr: &str,
        node_map: &HashMap<String, NodePattern>,
        edge_map: &HashMap<String, EdgePattern>,
    ) -> String {
        let mut s = expr.trim().to_string();

        // Rewrite Cypher built-in functions to SQLite equivalents
        let re_tolower = Regex::new(r"(?i)\btoLower\s*\(").unwrap();
        s = re_tolower.replace_all(&s, "LOWER(").to_string();

        let re_toupper = Regex::new(r"(?i)\btoUpper\s*\(").unwrap();
        s = re_toupper.replace_all(&s, "UPPER(").to_string();

        let re_size = Regex::new(r"(?i)\bsize\s*\(").unwrap();
        s = re_size.replace_all(&s, "LENGTH(").to_string();

        let re_collect = Regex::new(r"(?i)\bcollect\s*\(").unwrap();
        s = re_collect.replace_all(&s, "json_group_array(").to_string();

        // Rewrite id(n), type(r), labels(n)
        let re_fn_var = Regex::new(r"(?i)\b(id|type|labels)\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)").unwrap();
        s = re_fn_var
            .replace_all(&s, |caps: &regex::Captures| {
                let fn_name = caps[1].to_ascii_lowercase();
                let var = &caps[2];
                if node_map.contains_key(var) {
                    match fn_name.as_str() {
                        "id" => format!("n_{var}.id"),
                        "labels" | "type" => format!("n_{var}.type"),
                        _ => caps[0].to_string(),
                    }
                } else if edge_map.contains_key(var) && fn_name == "type" {
                    format!("e_{var}.relation")
                } else {
                    caps[0].to_string()
                }
            })
            .to_string();

        // Replace `var.prop` outside string literals
        s = replace_outside_quotes(&s, |segment| {
            let re_prop = Regex::new(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\.([a-zA-Z_][a-zA-Z0-9_]*)\b").unwrap();
            let replaced_props = re_prop
                .replace_all(segment, |caps: &regex::Captures| {
                    let var = &caps[1];
                    let prop = &caps[2];
                    if node_map.contains_key(var) {
                        self.format_node_prop(var, prop)
                    } else if edge_map.contains_key(var) {
                        self.format_edge_prop(var, prop)
                    } else {
                        caps[0].to_string()
                    }
                })
                .to_string();

            // Replace COUNT(n) / COUNT(DISTINCT n) bare node var with n_var.id
            let re_count_var =
                Regex::new(r"(?i)\bCOUNT\s*\(\s*(DISTINCT\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\)").unwrap();
            re_count_var
                .replace_all(&replaced_props, |caps: &regex::Captures| {
                    let dist = caps.get(1).map(|m| m.as_str()).unwrap_or("");
                    let var = &caps[2];
                    if node_map.contains_key(var) {
                        format!("COUNT({dist}n_{var}.id)")
                    } else if edge_map.contains_key(var) {
                        format!("COUNT({dist}e_{var}.source_id)")
                    } else {
                        caps[0].to_string()
                    }
                })
                .to_string()
        });

        s
    }

    fn translate_where(
        &self,
        where_str: &str,
        node_map: &HashMap<String, NodePattern>,
        edge_map: &HashMap<String, EdgePattern>,
    ) -> String {
        let mut s = self.translate_expr(where_str, node_map, edge_map);

        // CONTAINS / STARTS WITH / ENDS WITH (with single-quoted literal)
        let re_contains = Regex::new(r"(?i)\s+CONTAINS\s+'((?:''|[^'])*)'").unwrap();
        s = re_contains
            .replace_all(&s, |caps: &regex::Captures| {
                format!(" LIKE '%{}%'", &caps[1])
            })
            .to_string();

        let re_starts = Regex::new(r"(?i)\s+STARTS\s+WITH\s+'((?:''|[^'])*)'").unwrap();
        s = re_starts
            .replace_all(&s, |caps: &regex::Captures| {
                format!(" LIKE '{}%'", &caps[1])
            })
            .to_string();

        let re_ends = Regex::new(r"(?i)\s+ENDS\s+WITH\s+'((?:''|[^'])*)'").unwrap();
        s = re_ends
            .replace_all(&s, |caps: &regex::Captures| {
                format!(" LIKE '%{}'", &caps[1])
            })
            .to_string();

        // Cypher list literal `IN [a, b, c]` -> SQL `IN (a, b, c)`
        let re_in = Regex::new(r"(?i)\bIN\s*\[([^\]]*)\]").unwrap();
        s = re_in.replace_all(&s, "IN ($1)").to_string();

        // Boolean literals true/false -> 1/0 outside quotes (SQLite JSON/comparison compat)
        s = replace_outside_quotes(&s, |seg| {
            let re_true = Regex::new(r"(?i)\btrue\b").unwrap();
            let seg = re_true.replace_all(seg, "1").to_string();
            let re_false = Regex::new(r"(?i)\bfalse\b").unwrap();
            re_false.replace_all(&seg, "0").to_string()
        });

        s
    }

    fn translate_order_by(
        &self,
        order_str: &str,
        node_map: &HashMap<String, NodePattern>,
        edge_map: &HashMap<String, EdgePattern>,
    ) -> String {
        let items = split_top_level_commas(order_str);
        let re_dir = Regex::new(r"(?i)^(.+?)\s+(ASC|DESC)$").unwrap();
        let translated: Vec<String> = items
            .into_iter()
            .map(|item| {
                if let Some(caps) = re_dir.captures(item.trim()) {
                    let expr = self.translate_expr(caps[1].trim(), node_map, edge_map);
                    let dir = caps[2].to_ascii_uppercase();
                    format!("{expr} {dir}")
                } else {
                    self.translate_expr(item.trim(), node_map, edge_map)
                }
            })
            .collect();
        translated.join(", ")
    }
}

fn format_sql_literal(val: &Value) -> String {
    match val {
        Value::Null => "NULL".to_string(),
        Value::Bool(b) => if *b { "1" } else { "0" }.to_string(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => format!("'{}'", s.replace('\'', "''")),
        other => format!("'{}'", other.to_string().replace('\'', "''")),
    }
}

/// Applies `transform` only to substrings outside single/double quoted string literals.
fn replace_outside_quotes<F: Fn(&str) -> String>(input: &str, transform: F) -> String {
    let mut out = String::with_capacity(input.len());
    let mut seg = String::new();
    let mut in_quote: Option<char> = None;
    let chars: Vec<char> = input.chars().collect();
    let mut i = 0;

    while i < chars.len() {
        let ch = chars[i];
        if let Some(q) = in_quote {
            out.push(ch);
            if ch == '\\' && i + 1 < chars.len() {
                i += 1;
                out.push(chars[i]);
            } else if ch == q {
                if i + 1 < chars.len() && chars[i + 1] == q {
                    i += 1;
                    out.push(chars[i]);
                } else {
                    in_quote = None;
                }
            }
        } else if ch == '\'' || ch == '"' {
            if !seg.is_empty() {
                out.push_str(&transform(&seg));
                seg.clear();
            }
            in_quote = Some(ch);
            out.push(ch);
        } else {
            seg.push(ch);
        }
        i += 1;
    }

    if !seg.is_empty() {
        out.push_str(&transform(&seg));
    }
    out
}
