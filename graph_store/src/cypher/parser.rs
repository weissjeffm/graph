use crate::error::{Result, StoreError};
use regex::Regex;
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet};

#[derive(Debug, Clone, PartialEq)]
pub struct NodePattern {
    pub var: Option<String>,
    pub label: Option<String>,
    pub props: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EdgeDirection {
    Right,      // ->
    Left,       // <-
    Undirected, // -
}

#[derive(Debug, Clone, PartialEq)]
pub struct EdgePattern {
    pub var: Option<String>,
    pub relations: Vec<String>,
    pub direction: EdgeDirection,
    pub props: BTreeMap<String, Value>,
    pub is_var_length: bool,
    pub min_hops: usize,
    pub max_hops: Option<usize>,
    pub is_shortest: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub enum PathElement {
    Node(NodePattern),
    Edge(EdgePattern),
}

#[derive(Debug, Clone, Default)]
pub struct CypherQuery {
    pub paths: Vec<Vec<PathElement>>,
    pub optional_path_indices: HashSet<usize>,
    pub path_where_clauses: HashMap<usize, String>,
    pub path_vars: HashMap<String, Vec<PathElement>>,
    pub unwinds: Vec<(String, String)>,
    pub where_clause: Option<String>,
    pub creates: Vec<Vec<PathElement>>,
    pub merges: Vec<Vec<PathElement>>,
    pub sets: Vec<(String, String, String)>,
    pub deletes: Vec<String>,
    pub detach_delete: bool,
    pub return_items: Vec<String>,
    pub distinct: bool,
    pub order_by: Option<String>,
    pub limit: Option<i64>,
    pub skip: Option<i64>,
}

impl CypherQuery {
    pub fn is_write(&self) -> bool {
        !self.creates.is_empty()
            || !self.merges.is_empty()
            || !self.sets.is_empty()
            || !self.deletes.is_empty()
    }
}

/// Splits a string on top-level commas (ignoring commas inside quotes, parens, braces, brackets).
pub fn split_top_level_commas(text: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut in_quote: Option<char> = None;
    let mut depth: i32 = 0;
    let chars: Vec<char> = text.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        if let Some(q) = in_quote {
            current.push(ch);
            if ch == '\\' && i + 1 < chars.len() {
                i += 1;
                current.push(chars[i]);
            } else if ch == q {
                if i + 1 < chars.len() && chars[i + 1] == q {
                    i += 1;
                    current.push(chars[i]);
                } else {
                    in_quote = None;
                }
            }
        } else {
            match ch {
                '\'' | '"' => {
                    in_quote = Some(ch);
                    current.push(ch);
                }
                '(' | '{' | '[' => {
                    depth += 1;
                    current.push(ch);
                }
                ')' | '}' | ']' => {
                    if depth > 0 {
                        depth -= 1;
                    }
                    current.push(ch);
                }
                ',' if depth == 0 => {
                    let trimmed = current.trim().to_string();
                    if !trimmed.is_empty() {
                        parts.push(trimmed);
                    }
                    current.clear();
                }
                _ => current.push(ch),
            }
        }
        i += 1;
    }
    let trimmed = current.trim().to_string();
    if !trimmed.is_empty() {
        parts.push(trimmed);
    }
    parts
}

/// Splits a Cypher boolean expression on top-level `AND` keywords.
pub fn split_top_level_and(text: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut in_quote: Option<char> = None;
    let mut depth: i32 = 0;
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let ch = text[i..].chars().next().unwrap();
        let ch_len = ch.len_utf8();
        if let Some(q) = in_quote {
            current.push(ch);
            if ch == '\\' && i + ch_len < bytes.len() {
                i += ch_len;
                let next_ch = text[i..].chars().next().unwrap();
                current.push(next_ch);
                i += next_ch.len_utf8();
                continue;
            } else if ch == q {
                in_quote = None;
            }
            i += ch_len;
            continue;
        }
        match ch {
            '\'' | '"' => {
                in_quote = Some(ch);
                current.push(ch);
                i += ch_len;
            }
            '(' | '{' | '[' => {
                depth += 1;
                current.push(ch);
                i += ch_len;
            }
            ')' | '}' | ']' => {
                if depth > 0 {
                    depth -= 1;
                }
                current.push(ch);
                i += ch_len;
            }
            _ if depth == 0 => {
                let rem = &text[i..];
                if rem.len() >= 3 && rem[..3].eq_ignore_ascii_case("AND") {
                    let before_ok = i == 0
                        || !text[..i]
                            .chars()
                            .next_back()
                            .unwrap()
                            .is_ascii_alphanumeric()
                            && text[..i].chars().next_back().unwrap() != '_';
                    let after_ok = rem.len() == 3
                        || !rem[3..].chars().next().unwrap().is_ascii_alphanumeric()
                            && rem[3..].chars().next().unwrap() != '_';
                    if before_ok && after_ok {
                        let trimmed = current.trim().to_string();
                        if !trimmed.is_empty() {
                            parts.push(trimmed);
                        }
                        current.clear();
                        i += 3;
                        continue;
                    }
                }
                current.push(ch);
                i += ch_len;
            }
            _ => {
                current.push(ch);
                i += ch_len;
            }
        }
    }
    let trimmed = current.trim().to_string();
    if !trimmed.is_empty() {
        parts.push(trimmed);
    }
    parts
}

/// Parses a Cypher property map literal like `{gender: 'female', age: 12}`.
pub fn parse_props_dict(props_str: &str) -> BTreeMap<String, Value> {
    let mut props = BTreeMap::new();
    let mut s = props_str.trim();
    if s.starts_with('{') && s.ends_with('}') {
        s = s[1..s.len() - 1].trim();
    }
    if s.is_empty() {
        return props;
    }

    for entry in split_top_level_commas(s) {
        if let Some(colon_idx) = entry.find(':') {
            let k = entry[..colon_idx]
                .trim()
                .trim_matches('\'')
                .trim_matches('"')
                .to_string();
            let raw_val = entry[colon_idx + 1..].trim();
            let val = parse_literal_value(raw_val);
            if !k.is_empty() {
                props.insert(k, val);
            }
        }
    }
    props
}

pub fn parse_literal_value(raw: &str) -> Value {
    let s = raw.trim();
    if s.starts_with('\'') && s.ends_with('\'') && s.len() >= 2 {
        let inner = &s[1..s.len() - 1];
        return Value::String(
            inner
                .replace("\\'", "'")
                .replace("''", "'")
                .replace("\\\\", "\\"),
        );
    }
    if s.starts_with('"') && s.ends_with('"') && s.len() >= 2 {
        let inner = &s[1..s.len() - 1];
        return Value::String(inner.replace("\\\"", "\"").replace("\\\\", "\\"));
    }
    if s.eq_ignore_ascii_case("true") {
        return Value::Bool(true);
    }
    if s.eq_ignore_ascii_case("false") {
        return Value::Bool(false);
    }
    if s.eq_ignore_ascii_case("null") {
        return Value::Null;
    }
    if let Ok(i) = s.parse::<i64>() {
        return Value::Number(i.into());
    }
    if let Ok(f) = s.parse::<f64>() {
        if let Some(n) = serde_json::Number::from_f64(f) {
            return Value::Number(n);
        }
    }
    Value::String(s.to_string())
}

pub fn parse_node_pattern(chunk: &str) -> NodePattern {
    let mut s = chunk.trim();
    if s.starts_with('(') && s.ends_with(')') {
        s = s[1..s.len() - 1].trim();
    }

    let mut props = BTreeMap::new();
    if let Some(brace_start) = s.find('{') {
        if let Some(brace_end) = s.rfind('}') {
            if brace_end > brace_start {
                props = parse_props_dict(&s[brace_start..=brace_end]);
                s = s[..brace_start].trim();
            }
        }
    }

    let (var, label) = if let Some(colon) = s.find(':') {
        let v = s[..colon].trim();
        let l = s[colon + 1..].trim();
        (
            if v.is_empty() {
                None
            } else {
                Some(v.to_string())
            },
            if l.is_empty() {
                None
            } else {
                Some(l.to_string())
            },
        )
    } else if s.is_empty() {
        (None, None)
    } else {
        (Some(s.to_string()), None)
    };

    NodePattern { var, label, props }
}

pub fn parse_edge_pattern(chunk: &str) -> EdgePattern {
    let s = chunk.trim();
    let direction = if s.starts_with("<-") && s.ends_with('-') {
        EdgeDirection::Left
    } else if s.starts_with('-') && s.ends_with("->") {
        EdgeDirection::Right
    } else {
        EdgeDirection::Undirected
    };

    let (b_start, b_end) = match (s.find('['), s.rfind(']')) {
        (Some(a), Some(b)) if b > a => (a, b),
        _ => {
            return EdgePattern {
                var: None,
                relations: Vec::new(),
                direction,
                props: BTreeMap::new(),
                is_var_length: false,
                min_hops: 1,
                max_hops: Some(1),
                is_shortest: true,
            };
        }
    };

    let mut inner = s[b_start + 1..b_end].trim().to_string();
    let mut props = BTreeMap::new();
    if let Some(brace_start) = inner.find('{') {
        if let Some(brace_end) = inner.rfind('}') {
            if brace_end > brace_start {
                props = parse_props_dict(&inner[brace_start..=brace_end]);
                inner = inner[..brace_start].trim().to_string();
            }
        }
    }

    // Parse variable-length quantifier e.g. *1..4, *..5, *2, *
    let mut is_var_length = false;
    let mut min_hops: usize = 1;
    let mut max_hops: Option<usize> = Some(1);
    if let Some(star_idx) = inner.find('*') {
        is_var_length = true;
        let quant = inner[star_idx + 1..].trim().to_string();
        inner = inner[..star_idx].trim().to_string();
        if quant.is_empty() {
            min_hops = 1;
            max_hops = None;
        } else if let Some(dots) = quant.find("..") {
            let min_s = quant[..dots].trim();
            let max_s = quant[dots + 2..].trim();
            min_hops = if min_s.is_empty() {
                1
            } else {
                min_s.parse().unwrap_or(1)
            };
            max_hops = if max_s.is_empty() {
                None
            } else {
                max_s.parse().ok()
            };
        } else if let Ok(exact) = quant.parse::<usize>() {
            min_hops = exact;
            max_hops = Some(exact);
        }
    }

    let (var, relations) = if let Some(colon) = inner.find(':') {
        let v = inner[..colon].trim();
        let r_str = inner[colon + 1..].trim();
        let rels: Vec<String> = r_str
            .split('|')
            .map(|r| r.trim().trim_start_matches(':').to_string())
            .filter(|r| !r.is_empty())
            .collect();
        (
            if v.is_empty() {
                None
            } else {
                Some(v.to_string())
            },
            rels,
        )
    } else if inner.is_empty() {
        (None, Vec::new())
    } else {
        (Some(inner.trim().to_string()), Vec::new())
    };

    EdgePattern {
        var,
        relations,
        direction,
        props,
        is_var_length,
        min_hops,
        max_hops,
        is_shortest: true,
    }
}

/// Parses a path pattern like `(a:Person)-[:child_of]->(b:Person)` into alternating Node/Edge elements.
pub fn parse_path_pattern(path_str: &str) -> Result<Vec<PathElement>> {
    let mut elems = Vec::new();
    let s = path_str.trim();
    let bytes = s.as_bytes();
    let mut i = 0;

    while i < bytes.len() {
        // Skip whitespace
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }

        if bytes[i] == b'(' {
            // Scan balanced parentheses respecting quotes
            let start = i;
            let mut depth = 0;
            let mut in_quote: Option<u8> = None;
            while i < bytes.len() {
                let b = bytes[i];
                if let Some(q) = in_quote {
                    if b == b'\\' && i + 1 < bytes.len() {
                        i += 2;
                        continue;
                    } else if b == q {
                        in_quote = None;
                    }
                } else if b == b'\'' || b == b'"' {
                    in_quote = Some(b);
                } else if b == b'(' {
                    depth += 1;
                } else if b == b')' {
                    depth -= 1;
                    if depth == 0 {
                        i += 1;
                        break;
                    }
                }
                i += 1;
            }
            elems.push(PathElement::Node(parse_node_pattern(&s[start..i])));
        } else if bytes[i] == b'-' || bytes[i] == b'<' {
            // Scan edge until next '(' at depth 0
            let start = i;
            let mut depth = 0;
            let mut in_quote: Option<u8> = None;
            while i < bytes.len() {
                let b = bytes[i];
                if let Some(q) = in_quote {
                    if b == b'\\' && i + 1 < bytes.len() {
                        i += 2;
                        continue;
                    } else if b == q {
                        in_quote = None;
                    }
                } else if b == b'\'' || b == b'"' {
                    in_quote = Some(b);
                } else if b == b'[' || b == b'{' {
                    depth += 1;
                } else if b == b']' || b == b'}' {
                    if depth > 0 {
                        depth -= 1;
                    }
                } else if b == b'(' && depth == 0 {
                    break;
                }
                i += 1;
            }
            elems.push(PathElement::Edge(parse_edge_pattern(&s[start..i])));
        } else {
            return Err(StoreError::CypherParse(format!(
                "unexpected character in path pattern near: {}",
                &s[i..]
            )));
        }
    }

    Ok(elems)
}

/// Substitutes `$param` placeholders in a Cypher query with formatted Cypher literals.
pub fn substitute_cypher_params(cypher_query: &str, params: &HashMap<String, Value>) -> String {
    if params.is_empty() {
        return cypher_query.to_string();
    }
    let re = Regex::new(r"\$([a-zA-Z_][a-zA-Z0-9_]*)").unwrap();
    re.replace_all(cypher_query, |caps: &regex::Captures| {
        let name = &caps[1];
        if let Some(val) = params.get(name) {
            format_cypher_literal(val)
        } else {
            caps[0].to_string()
        }
    })
    .to_string()
}

fn format_cypher_literal(val: &Value) -> String {
    match val {
        Value::Null => "null".to_string(),
        Value::Bool(b) => if *b { "true" } else { "false" }.to_string(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => format!("'{}'", s.replace('\'', "''")),
        Value::Array(arr) => {
            let items: Vec<String> = arr.iter().map(format_cypher_literal).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(_) => format!("'{}'", val.to_string().replace('\'', "''")),
    }
}

/// Parses a read-only Cypher query string into a [`CypherQuery`] AST.
pub fn parse_cypher(cypher_query: &str) -> Result<CypherQuery> {
    let q = cypher_query.trim();
    if q.is_empty() {
        return Err(StoreError::CypherParse("empty Cypher query".into()));
    }

    let keywords = [
        "OPTIONAL MATCH",
        "DETACH DELETE",
        "ORDER BY",
        "MATCH",
        "UNWIND",
        "WHERE",
        "CREATE",
        "MERGE",
        "SET",
        "DELETE",
        "RETURN",
        "LIMIT",
        "SKIP",
        "OFFSET",
    ];

    let mut matches: Vec<(&str, usize, usize)> = Vec::new();
    let mut in_quote: Option<char> = None;
    let mut depth: i32 = 0;
    let bytes = q.as_bytes();
    let mut i = 0;

    while i < bytes.len() {
        let ch = q[i..].chars().next().unwrap();
        let ch_len = ch.len_utf8();
        if let Some(qc) = in_quote {
            if ch == '\\' && i + ch_len < bytes.len() {
                i += ch_len;
                let next_ch = q[i..].chars().next().unwrap();
                i += next_ch.len_utf8();
                continue;
            } else if ch == qc {
                if i + ch_len < bytes.len() && q[i + ch_len..].starts_with(qc) {
                    i += ch_len * 2;
                    continue;
                }
                in_quote = None;
            }
            i += ch_len;
            continue;
        }

        match ch {
            '\'' | '"' => {
                in_quote = Some(ch);
                i += ch_len;
            }
            '(' | '{' | '[' => {
                depth += 1;
                i += ch_len;
            }
            ')' | '}' | ']' => {
                if depth > 0 {
                    depth -= 1;
                }
                i += ch_len;
            }
            _ if depth == 0 => {
                let mut matched_kw = None;
                let before_ok = i == 0 || {
                    let prev = q[..i].chars().next_back().unwrap();
                    !prev.is_ascii_alphanumeric() && prev != '_'
                };
                if before_ok {
                    let rem = &q[i..];
                    for &kw in &keywords {
                        if let Some(end_offset) = match_keyword_ci(rem, kw) {
                            matched_kw = Some((kw, i, i + end_offset));
                            break;
                        }
                    }
                }
                if let Some((kw, start, end)) = matched_kw {
                    matches.push((kw, start, end));
                    i = end;
                } else {
                    i += ch_len;
                }
            }
            _ => i += ch_len,
        }
    }

    if matches.is_empty() {
        return Err(StoreError::CypherParse(
            "no valid Cypher clauses found".into(),
        ));
    }

    let mut query = CypherQuery::default();
    let mut last_path_idx: Option<usize> = None;

    let re_path_var = Regex::new(r"(?s)^([a-zA-Z_]\w*)\s*=\s*(.*)$").unwrap();
    let re_sp = Regex::new(r"(?is)^(?:shortestPath|allShortestPaths)\s*\((.*)\)$").unwrap();
    let re_ap = Regex::new(r"(?is)^allPaths\s*\((.*)\)$").unwrap();
    let re_as = Regex::new(r"(?i)\s+AS\s+").unwrap();
    let re_set = Regex::new(r"(?s)^([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\s*=\s*(.*)$").unwrap();

    for idx in 0..matches.len() {
        let (kw, _, end) = matches[idx];
        let next_start = if idx + 1 < matches.len() {
            matches[idx + 1].1
        } else {
            q.len()
        };
        let content = q[end..next_start].trim();

        match kw {
            "MATCH" | "OPTIONAL MATCH" => {
                let is_optional = kw == "OPTIONAL MATCH";
                for mut p_raw in split_top_level_commas(content) {
                    let mut is_shortest = true;
                    let mut path_var = None;

                    if let Some(caps) = re_path_var.captures(&p_raw) {
                        path_var = Some(caps[1].to_string());
                        p_raw = caps[2].trim().to_string();
                    }
                    if let Some(caps) = re_sp.captures(&p_raw) {
                        is_shortest = true;
                        p_raw = caps[1].trim().to_string();
                    } else if let Some(caps) = re_ap.captures(&p_raw) {
                        is_shortest = false;
                        p_raw = caps[1].trim().to_string();
                    }

                    let mut elems = parse_path_pattern(&p_raw)?;
                    if !elems.is_empty() {
                        for elem in &mut elems {
                            if let PathElement::Edge(ep) = elem {
                                if ep.is_var_length {
                                    ep.is_shortest = is_shortest;
                                }
                            }
                        }
                        let curr_idx = query.paths.len();
                        if let Some(pv) = path_var {
                            query.path_vars.insert(pv, elems.clone());
                        }
                        query.paths.push(elems);
                        if is_optional {
                            query.optional_path_indices.insert(curr_idx);
                        }
                        last_path_idx = Some(curr_idx);
                    }
                }
            }
            "CREATE" => {
                last_path_idx = None;
                for p_raw in split_top_level_commas(content.trim_end_matches(';')) {
                    let elems = parse_path_pattern(&p_raw)?;
                    if !elems.is_empty() {
                        query.creates.push(elems);
                    }
                }
            }
            "MERGE" => {
                last_path_idx = None;
                for p_raw in split_top_level_commas(content.trim_end_matches(';')) {
                    let elems = parse_path_pattern(&p_raw)?;
                    if !elems.is_empty() {
                        query.merges.push(elems);
                    }
                }
            }
            "SET" => {
                last_path_idx = None;
                for s_item in split_top_level_commas(content.trim_end_matches(';')) {
                    if let Some(caps) = re_set.captures(s_item.trim()) {
                        query.sets.push((
                            caps[1].trim().to_string(),
                            caps[2].trim().to_string(),
                            caps[3].trim().to_string(),
                        ));
                    } else {
                        return Err(StoreError::CypherParse(format!(
                            "invalid SET assignment: {s_item}"
                        )));
                    }
                }
            }
            "DELETE" | "DETACH DELETE" => {
                last_path_idx = None;
                if kw == "DETACH DELETE" {
                    query.detach_delete = true;
                }
                for v_raw in split_top_level_commas(content.trim_end_matches(';')) {
                    let v = v_raw.trim().to_string();
                    if !v.is_empty() {
                        query.deletes.push(v);
                    }
                }
            }
            "UNWIND" => {
                last_path_idx = None;
                let parts: Vec<&str> = re_as.split(content).collect();
                if parts.len() == 2 {
                    query
                        .unwinds
                        .push((parts[0].trim().to_string(), parts[1].trim().to_string()));
                }
            }
            "WHERE" => {
                let cond = content.trim_end_matches(';').trim().to_string();
                if let Some(p_idx) = last_path_idx {
                    if query.optional_path_indices.contains(&p_idx) {
                        query
                            .path_where_clauses
                            .entry(p_idx)
                            .and_modify(|prev| *prev = format!("({prev}) AND ({cond})"))
                            .or_insert(cond);
                        last_path_idx = None;
                        continue;
                    }
                }
                if let Some(prev) = &query.where_clause {
                    query.where_clause = Some(format!("({prev}) AND ({cond})"));
                } else {
                    query.where_clause = Some(cond);
                }
                last_path_idx = None;
            }
            "RETURN" => {
                let mut ret = content.trim_end_matches(';').trim();
                if ret.len() >= 9 && ret[..9].eq_ignore_ascii_case("DISTINCT ") {
                    query.distinct = true;
                    ret = ret[9..].trim();
                }
                query.return_items = split_top_level_commas(ret);
            }
            "ORDER BY" => {
                query.order_by = Some(content.trim_end_matches(';').trim().to_string());
            }
            "LIMIT" => {
                let n = content
                    .trim_end_matches(';')
                    .trim()
                    .parse::<i64>()
                    .map_err(|_| StoreError::CypherParse(format!("invalid LIMIT: {content}")))?;
                query.limit = Some(n);
            }
            "SKIP" | "OFFSET" => {
                let n = content
                    .trim_end_matches(';')
                    .trim()
                    .parse::<i64>()
                    .map_err(|_| StoreError::CypherParse(format!("invalid SKIP/OFFSET: {content}")))?;
                query.skip = Some(n);
            }
            _ => {}
        }
    }

    if !query.is_write() {
        if query.paths.is_empty() && query.unwinds.is_empty() {
            return Err(StoreError::CypherParse(
                "MATCH or UNWIND clause missing or empty".into(),
            ));
        }
        if query.return_items.is_empty() {
            return Err(StoreError::CypherParse(
                "RETURN clause missing or empty".into(),
            ));
        }
    }

    Ok(query)
}

/// Case-insensitive match of a multi-word keyword (allowing arbitrary whitespace between words)
/// with a trailing word boundary check.
fn match_keyword_ci(rem: &str, kw: &str) -> Option<usize> {
    let words: Vec<&str> = kw.split(' ').collect();
    let mut pos = 0;
    for (idx, word) in words.iter().enumerate() {
        if idx > 0 {
            let ws_start = pos;
            while pos < rem.len() && rem.as_bytes()[pos].is_ascii_whitespace() {
                pos += 1;
            }
            if pos == ws_start {
                return None;
            }
        }
        if rem.len() < pos + word.len() {
            return None;
        }
        if !rem[pos..pos + word.len()].eq_ignore_ascii_case(word) {
            return None;
        }
        pos += word.len();
    }
    // Check trailing word boundary
    if pos < rem.len() {
        let next = rem[pos..].chars().next().unwrap();
        if next.is_ascii_alphanumeric() || next == '_' {
            return None;
        }
    }
    Some(pos)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_basic_match_where_return() {
        let q = parse_cypher(
            "MATCH (a:Person {gender: 'female'})-[r:child_of]->(p:Person)
             WHERE p.name = 'John'
             RETURN DISTINCT a.name AS child, p.name
             ORDER BY a.name ASC
             LIMIT 10 SKIP 2",
        )
        .unwrap();
        assert_eq!(q.paths.len(), 1);
        assert_eq!(q.paths[0].len(), 3);
        assert!(q.distinct);
        assert_eq!(q.return_items, vec!["a.name AS child", "p.name"]);
        assert_eq!(q.limit, Some(10));
        assert_eq!(q.skip, Some(2));
    }

    #[test]
    fn parse_var_length_edge() {
        let ep = parse_edge_pattern("-[r:part_of*1..4]->");
        assert!(ep.is_var_length);
        assert_eq!(ep.min_hops, 1);
        assert_eq!(ep.max_hops, Some(4));
        assert_eq!(ep.relations, vec!["part_of"]);
        assert_eq!(ep.direction, EdgeDirection::Right);
    }
}
