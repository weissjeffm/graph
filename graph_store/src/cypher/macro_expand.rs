use crate::cypher::parser::{
    parse_node_pattern, parse_path_pattern, EdgeDirection, NodePattern, PathElement,
};
use regex::Regex;
use serde_json::Value;
use std::collections::BTreeMap;

/// Definition of a `DerivedRelation` macro stored in the graph metamodel.
#[derive(Debug, Clone)]
pub struct DerivedMacro {
    pub name: String,
    pub pattern: String,
    pub symmetric: bool,
}

fn format_node_pattern(node: &NodePattern) -> String {
    let mut s = String::from("(");
    if let Some(v) = &node.var {
        s.push_str(v);
    }
    if let Some(l) = &node.label {
        s.push(':');
        s.push_str(l);
    }
    if !node.props.is_empty() {
        s.push_str(" {");
        let pairs: Vec<String> = node
            .props
            .iter()
            .map(|(k, v)| format!("{k}: {}", format_prop_val(v)))
            .collect();
        s.push_str(&pairs.join(", "));
        s.push('}');
    }
    s.push(')');
    s
}

fn format_prop_val(v: &Value) -> String {
    match v {
        Value::String(s) => format!("'{}'", s.replace('\'', "''")),
        Value::Bool(b) => if *b { "true" } else { "false" }.to_string(),
        Value::Null => "null".to_string(),
        Value::Number(n) => n.to_string(),
        other => format!("'{}'", other.to_string().replace('\'', "''")),
    }
}

fn merge_nodes(outer: &NodePattern, inner: &NodePattern) -> NodePattern {
    let var = outer.var.clone().or_else(|| inner.var.clone());
    let label = outer.label.clone().or_else(|| inner.label.clone());
    let mut props: BTreeMap<String, Value> = inner.props.clone();
    for (k, v) in &outer.props {
        props.insert(k.clone(), v.clone());
    }
    NodePattern { var, label, props }
}

/// Expands a single `DerivedRelation` macro (e.g., `daughter_of` ->
/// `(:Person {gender: 'female'})-[:child_of]->(:Person)`) wherever it appears
/// in `query`.
pub fn expand_pattern_macro(query: &str, rel_name: &str, pattern_str: &str) -> String {
    let elems = match parse_path_pattern(pattern_str) {
        Ok(e) if e.len() >= 3 => e,
        _ => return query.to_string(),
    };

    let (first_pat, last_pat) = match (elems.first(), elems.last()) {
        (Some(PathElement::Node(a)), Some(PathElement::Node(b))) => (a, b),
        _ => return query.to_string(),
    };

    // Match `(left)-[... :rel_name ...]->(right)` or `<-[... :rel_name ...]-`
    let escaped_rel = regex::escape(rel_name);
    let pat = format!(
        r"(\([^)]*\))\s*(<?-\s*\[[^\]]*:{escaped_rel}\b[^\]]*\]\s*->?)\s*(\([^)]*\))"
    );
    let re = match Regex::new(&pat) {
        Ok(r) => r,
        Err(_) => return query.to_string(),
    };

    let mut counter: usize = 0;
    re.replace_all(query, |caps: &regex::Captures| {
        counter += 1;
        let left_outer = parse_node_pattern(&caps[1]);
        let edge_raw = caps[2].trim();
        let right_outer = parse_node_pattern(&caps[3]);

        let is_reversed = edge_raw.starts_with("<-") && !edge_raw.ends_with("->");

        if !is_reversed {
            let merged_left = merge_nodes(&left_outer, first_pat);
            let merged_right = merge_nodes(&right_outer, last_pat);
            rebuild_expanded_path(&elems, merged_left, merged_right, false, counter)
        } else {
            let merged_left = merge_nodes(&left_outer, last_pat);
            let merged_right = merge_nodes(&right_outer, first_pat);
            rebuild_expanded_path(&elems, merged_left, merged_right, true, counter)
        }
    })
    .to_string()
}

fn rebuild_expanded_path(
    elems: &[PathElement],
    start_node: NodePattern,
    end_node: NodePattern,
    reverse: bool,
    gen_id: usize,
) -> String {
    let mut out = String::new();
    let ordered: Vec<&PathElement> = if reverse {
        elems.iter().rev().collect()
    } else {
        elems.iter().collect()
    };

    let last_idx = ordered.len() - 1;
    let mut mid_idx = 0usize;

    for (idx, elem) in ordered.iter().enumerate() {
        if idx == 0 {
            out.push_str(&format_node_pattern(&start_node));
        } else if idx == last_idx {
            out.push_str(&format_node_pattern(&end_node));
        } else {
            match elem {
                PathElement::Node(n) => {
                    mid_idx += 1;
                    let mut renamed = n.clone();
                    if let Some(v) = &n.var {
                        renamed.var = Some(format!("_mac{gen_id}_{v}"));
                    } else {
                        renamed.var = Some(format!("_mac{gen_id}_m{mid_idx}"));
                    }
                    out.push_str(&format_node_pattern(&renamed));
                }
                PathElement::Edge(e) => {
                    let dir = if reverse {
                        match e.direction {
                            EdgeDirection::Right => EdgeDirection::Left,
                            EdgeDirection::Left => EdgeDirection::Right,
                            EdgeDirection::Undirected => EdgeDirection::Undirected,
                        }
                    } else {
                        e.direction
                    };
                    let rel_part = if e.relations.is_empty() {
                        String::new()
                    } else {
                        format!(":{}", e.relations.join("|"))
                    };
                    let body = if rel_part.is_empty() {
                        String::new()
                    } else {
                        format!("[{rel_part}]")
                    };
                    match dir {
                        EdgeDirection::Right => out.push_str(&format!("-{body}->")),
                        EdgeDirection::Left => out.push_str(&format!("<-{body}-")),
                        EdgeDirection::Undirected => out.push_str(&format!("-{body}-")),
                    }
                }
            }
        }
    }

    out
}

/// Applies all registered `DerivedMacro`s iteratively (up to 3 passes for nested macros).
pub fn expand_all_macros(query: &str, macros: &[DerivedMacro]) -> String {
    let mut current = query.to_string();
    for _ in 0..3 {
        let mut changed = false;
        for m in macros {
            let next = expand_pattern_macro(&current, &m.name, &m.pattern);
            if next != current {
                current = next;
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }
    current
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn expands_daughter_of_and_coach_of() {
        let macros = vec![
            DerivedMacro {
                name: "daughter_of".into(),
                pattern: "(:Person {gender: 'female'})-[:child_of]->(:Person)".into(),
                symmetric: false,
            },
            DerivedMacro {
                name: "coach_of".into(),
                pattern: "(:Person)-[:manages]->(t:Organization)<-[:member_of]-(:Person)".into(),
                symmetric: false,
            },
        ];

        let q1 = expand_all_macros("MATCH (s)-[:daughter_of]->(p) RETURN s", &macros);
        assert_eq!(
            q1,
            "MATCH (s:Person {gender: 'female'})-[:child_of]->(p:Person) RETURN s"
        );

        let q2 = expand_all_macros("MATCH (c)-[:coach_of]->(a) RETURN c, a", &macros);
        assert!(q2.contains("(c:Person)-[:manages]->(_mac1_t:Organization)<-[:member_of]-(a:Person)"));
    }
}
