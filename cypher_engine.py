#!/usr/bin/env python3
import re
import json
import sqlite3
import time
from typing import Dict, List, Any, Optional, Tuple, Set

class CypherParseError(Exception):
    pass

class NodePattern:
    def __init__(self, var: Optional[str], label: Optional[str], props: Dict[str, Any]):
        self.var = var
        self.label = label
        self.props = props

    def __repr__(self):
        return f"NodePattern({self.var}:{self.label} {self.props})"

class EdgePattern:
    def __init__(self, var: Optional[str], relation: Optional[str], direction: str, props: Dict[str, Any],
                 is_var_length: bool = False, min_hops: int = 1, max_hops: Optional[int] = 1,
                 is_shortest: bool = True):
        self.var = var
        self.relation = relation
        self.direction = direction  # '->', '<-', or '-'
        self.props = props
        self.is_var_length = is_var_length
        self.min_hops = min_hops
        self.max_hops = max_hops
        self.is_shortest = is_shortest

    def __repr__(self):
        hop_str = f"*{self.min_hops}..{self.max_hops}" if self.is_var_length else ""
        return f"EdgePattern({self.direction[0]}[{self.var}:{self.relation}{hop_str} {self.props}]{self.direction[1:]})"

def parse_props_dict(props_str: str) -> Dict[str, Any]:
    if not props_str:
        return {}
    props_str = props_str.strip()
    if props_str.startswith("{") and props_str.endswith("}"):
        props_str = props_str[1:-1].strip()
    if not props_str:
        return {}
    
    props = {}
    pattern = r"([a-zA-Z_][a-zA-Z0-9_]*|'[^']*'|\"[^\"]*\")\s*:\s*('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|-?\d+(?:\.\d+)?|true|false|null)"
    for m in re.finditer(pattern, props_str):
        k = m.group(1).strip("'\"")
        raw_val = m.group(2)
        if raw_val.startswith("'") or raw_val.startswith('"'):
            val = raw_val[1:-1]
        elif raw_val == "true":
            val = True
        elif raw_val == "false":
            val = False
        elif raw_val == "null":
            val = None
        elif "." in raw_val:
            val = float(raw_val)
        else:
            val = int(raw_val)
        props[k] = val
    return props

def parse_node_pattern(chunk: str) -> NodePattern:
    chunk = chunk.strip()
    if chunk.startswith("(") and chunk.endswith(")"):
        chunk = chunk[1:-1].strip()
    
    props = {}
    props_match = re.search(r"\{([^}]*)\}", chunk)
    if props_match:
        props = parse_props_dict(props_match.group(0))
        chunk = chunk[:props_match.start()].strip()
    
    var = None
    label = None
    if ":" in chunk:
        parts = chunk.split(":", 1)
        var = parts[0].strip() or None
        label = parts[1].strip() or None
    else:
        var = chunk.strip() or None
    return NodePattern(var, label, props)

def parse_edge_pattern(chunk: str) -> EdgePattern:
    direction = "->"
    if chunk.startswith("<-") and chunk.endswith("-"):
        direction = "<-"
    elif chunk.startswith("-") and chunk.endswith("->"):
        direction = "->"
    elif chunk.startswith("-") and chunk.endswith("-"):
        direction = "-"
    
    inner_match = re.search(r"\[([^\]]*)\]", chunk)
    if not inner_match:
        return EdgePattern(None, None, direction, {})
    
    inner = inner_match.group(1).strip()
    props = {}
    props_match = re.search(r"\{([^}]*)\}", inner)
    if props_match:
        props = parse_props_dict(props_match.group(0))
        inner = inner[:props_match.start()].strip()
    
    # Parse variable-length quantifier e.g. *1..4, *..5, *2, *
    is_var_length = False
    min_hops = 1
    max_hops = 1
    star_match = re.search(r"\*([0-9]*)(?:\.\.([0-9]*))?", inner)
    if star_match:
        is_var_length = True
        g1 = star_match.group(1)
        g2 = star_match.group(2)
        has_range = ".." in star_match.group(0)
        if has_range:
            min_hops = int(g1) if g1 else 1
            max_hops = int(g2) if g2 else 10
        else:
            if g1:
                min_hops = int(g1)
                max_hops = int(g1)
            else:
                min_hops = 1
                max_hops = 10
        inner = inner[:star_match.start()] + inner[star_match.end():]
        inner = inner.strip()

    var = None
    rel = None
    if ":" in inner:
        parts = inner.split(":", 1)
        var = parts[0].strip() or None
        rel = parts[1].strip() or None
    else:
        var = inner.strip() or None
    return EdgePattern(var, rel, direction, props, is_var_length=is_var_length, min_hops=min_hops, max_hops=max_hops)

def parse_path_pattern(path_str: str) -> List[Any]:
    elements = []
    token_regex = r"(\([^\)]*\))|(<-\[[^\]]*\]-|<--|-\[[^\]]*\]->|-->|-\[[^\]]*\]-|--)"
    for m in re.finditer(token_regex, path_str):
        tok = m.group(0)
        if tok.startswith("("):
            elements.append(parse_node_pattern(tok))
        else:
            elements.append(parse_edge_pattern(tok))
    return elements

def expand_pattern_macro(query: str, rel_name: str, pattern_str: str, symmetric: bool = False) -> str:
    """
    Expands high-level macro edge -[:rel_name]-> into its constituent base Cypher path pattern.
    Supports single-hop property constraints, multi-hop subgraphs, and incoming/outgoing/undirected edges.
    """
    elems = parse_path_pattern(pattern_str)
    np = [e for e in elems if isinstance(e, NodePattern)]
    ep = [e for e in elems if isinstance(e, EdgePattern)]
    if len(np) < 2 or not ep:
        return query

    macro_edge_pat = rf'(?P<src>\([^\)]*\))\s*(?P<arrow1><-|-)\s*\[(?:\s*[a-zA-Z0-9_]*\s*:)?\s*{re.escape(rel_name)}\s*\]\s*(?P<arrow2>->|-)\s*(?P<tgt>\([^\)]*\))'
    
    counter = 0
    def repl(m):
        nonlocal counter
        counter += 1
        src_str = m.group('src').strip()
        arr1 = m.group('arrow1')
        arr2 = m.group('arrow2')
        tgt_str = m.group('tgt').strip()
        
        is_incoming = (arr1 == '<-' and arr2 == '-')
        is_outgoing = (arr1 == '-' and arr2 == '->')
        is_undirected = (arr1 == '-' and arr2 == '-')
        
        if is_incoming:
            first_pat = np[-1]
            last_pat = np[0]
        else:
            first_pat = np[0]
            last_pat = np[-1]
            
        def merge_node(n_str: str, pat: NodePattern) -> str:
            match = re.match(r'\((?P<v>[a-zA-Z0-9_]*)(?::(?P<l>[a-zA-Z0-9_]+))?(?:\s*\{(?P<p>[^}]*)\})?\)', n_str)
            if not match:
                return n_str
            v = match.group('v') or ''
            l = match.group('l') or (pat.label or '')
            p_str = match.group('p') or ''
            
            merged_props = {}
            if p_str:
                for part in p_str.split(','):
                    if ':' in part:
                        k, val = part.split(':', 1)
                        merged_props[k.strip()] = val.strip()
            if pat.props:
                for k, val in pat.props.items():
                    if k not in merged_props:
                        merged_props[k] = repr(val) if isinstance(val, str) else str(val)
            
            label_part = f':{l}' if l else ''
            props_part = ''
            if merged_props:
                props_part = ' {' + ', '.join(f'{k}: {v}' for k, v in merged_props.items()) + '}'
            return f'({v}{label_part}{props_part})'

        new_src = merge_node(src_str, first_pat)
        new_tgt = merge_node(tgt_str, last_pat)
        
        if len(ep) == 1:
            edge = ep[0]
            if is_incoming:
                if edge.direction == '->':
                    arr = f'<-[:{edge.relation}]-'
                elif edge.direction == '<-':
                    arr = f'-[:{edge.relation}]->'
                else:
                    arr = f'-[:{edge.relation}]-'
            elif is_outgoing:
                if edge.direction == '->':
                    arr = f'-[:{edge.relation}]->'
                elif edge.direction == '<-':
                    arr = f'<-[:{edge.relation}]-'
                else:
                    arr = f'-[:{edge.relation}]-'
            else:
                arr = f'-[:{edge.relation}]-'
            return f'{new_src}{arr}{new_tgt}'
        
        mid_elems = elems[1:-1]
        if is_incoming:
            rev_mid = []
            for item in reversed(mid_elems):
                if isinstance(item, EdgePattern):
                    if item.direction == '->':
                        rev_mid.append(f'<-[:{item.relation}]-')
                    elif item.direction == '<-':
                        rev_mid.append(f'-[:{item.relation}]->')
                    else:
                        rev_mid.append(f'-[:{item.relation}]-')
                elif isinstance(item, NodePattern):
                    var_name = f'_gen_{rel_name}_{counter}_{item.var or "n"}'
                    lbl = f':{item.label}' if item.label else ''
                    prp = ''
                    if item.props:
                        prp = ' {' + ', '.join(f'{k}: {repr(v) if isinstance(v, str) else str(v)}' for k, v in item.props.items()) + '}'
                    rev_mid.append(f'({var_name}{lbl}{prp})')
            return f'{new_src}' + ''.join(rev_mid) + f'{new_tgt}'
        else:
            mid_strs = []
            for item in mid_elems:
                if isinstance(item, EdgePattern):
                    if item.direction == '->':
                        mid_strs.append(f'-[:{item.relation}]->')
                    elif item.direction == '<-':
                        mid_strs.append(f'<-[:{item.relation}]-')
                    else:
                        mid_strs.append(f'-[:{item.relation}]-')
                elif isinstance(item, NodePattern):
                    var_name = f'_gen_{rel_name}_{counter}_{item.var or "n"}'
                    lbl = f':{item.label}' if item.label else ''
                    prp = ''
                    if item.props:
                        prp = ' {' + ', '.join(f'{k}: {repr(v) if isinstance(v, str) else str(v)}' for k, v in item.props.items()) + '}'
                    mid_strs.append(f'({var_name}{lbl}{prp})')
            return f'{new_src}' + ''.join(mid_strs) + f'{new_tgt}'

    return re.sub(macro_edge_pat, repl, query)

def split_top_level_commas(text: str) -> List[str]:
    items = []
    current = []
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0
    in_single_quote = False
    in_double_quote = False
    
    for ch in text:
        if ch == "'" and not in_double_quote:
            in_single_quote = not in_single_quote
            current.append(ch)
        elif ch == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
            current.append(ch)
        elif in_single_quote or in_double_quote:
            current.append(ch)
        elif ch == '(':
            depth_paren += 1
            current.append(ch)
        elif ch == ')':
            depth_paren -= 1
            current.append(ch)
        elif ch == '[':
            depth_bracket += 1
            current.append(ch)
        elif ch == ']':
            depth_bracket -= 1
            current.append(ch)
        elif ch == '{':
            depth_brace += 1
            current.append(ch)
        elif ch == '}':
            depth_brace -= 1
            current.append(ch)
        elif ch == ',' and depth_paren == 0 and depth_bracket == 0 and depth_brace == 0:
            items.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        items.append("".join(current).strip())
    return [item for item in items if item]

class CypherQuery:
    def __init__(self):
        self.paths: List[List[Any]] = []
        self.path_vars: Dict[str, List[Any]] = {}
        self.unwinds: List[Tuple[str, str]] = []
        self.where_clause: Optional[str] = None
        self.return_items: List[str] = []
        self.distinct: bool = False
        self.order_by: Optional[str] = None
        self.limit: Optional[int] = None
        self.skip: Optional[int] = None

def parse_cypher(cypher_query: str) -> CypherQuery:
    query = CypherQuery()
    q = cypher_query.strip()
    
    clause_kw = ['MATCH', 'UNWIND', 'WHERE', 'RETURN', 'ORDER BY', 'LIMIT', 'SKIP', 'OFFSET']
    in_quote = None
    depth = 0
    i = 0
    n = len(q)
    matches = []
    while i < n:
        ch = q[i]
        if in_quote:
            if ch == '\\':
                i += 2
                continue
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch in ('{', '('):
                depth += 1
            elif ch in ('}', ')'):
                if depth > 0:
                    depth -= 1
            elif depth == 0:
                for kw in sorted(clause_kw, key=len, reverse=True):
                    pattern = r"\b" + kw.replace(" ", r"\s+") + r"\b"
                    m = re.match(pattern, q[i:], re.IGNORECASE)
                    if m:
                        matches.append((kw.upper(), i, i + m.end()))
                        i += m.end() - 1
                        break
        i += 1

    if not matches:
        raise CypherParseError("No valid Cypher clauses found (must contain at least MATCH and RETURN)")

    sections = []
    for idx, (kw, start, end) in enumerate(matches):
        next_start = matches[idx+1][1] if idx + 1 < len(matches) else len(q)
        content = q[end:next_start].strip()
        sections.append((kw, content))
    
    for kw, content in sections:
        if kw == "MATCH":
            paths_raw = split_top_level_commas(content)
            for p_raw in paths_raw:
                p_raw = p_raw.strip()
                is_shortest = True  # Default to shortest path for variable-length traversal
                path_var = None

                # Check for path variable assignment: p = ...
                m_var = re.match(r"^([a-zA-Z_]\w*)\s*=\s*(.*)$", p_raw, re.DOTALL)
                if m_var:
                    path_var = m_var.group(1).strip()
                    p_raw = m_var.group(2).strip()

                m_sp = re.match(r"^(?:shortestPath|allShortestPaths)\s*\((.*)\)$", p_raw, re.IGNORECASE | re.DOTALL)
                m_ap = re.match(r"^allPaths\s*\((.*)\)$", p_raw, re.IGNORECASE | re.DOTALL)
                if m_sp:
                    is_shortest = True
                    p_raw = m_sp.group(1).strip()
                elif m_ap:
                    is_shortest = False
                    p_raw = m_ap.group(1).strip()

                elems = parse_path_pattern(p_raw)
                if elems:
                    for elem in elems:
                        if isinstance(elem, EdgePattern) and elem.is_var_length:
                            elem.is_shortest = is_shortest
                    query.paths.append(elems)
                    if path_var:
                        query.path_vars[path_var] = elems
        elif kw == "UNWIND":
            as_parts = re.split(r"\s+AS\s+", content, flags=re.IGNORECASE)
            if len(as_parts) == 2:
                query.unwinds.append((as_parts[0].strip(), as_parts[1].strip()))
        elif kw == "WHERE":
            if query.where_clause:
                query.where_clause = f"({query.where_clause}) AND ({content})"
            else:
                query.where_clause = content
        elif kw == "RETURN":
            if content.upper().startswith("DISTINCT "):
                query.distinct = True
                content = content[9:].strip()
            query.return_items = split_top_level_commas(content)
        elif kw.startswith("ORDER"):
            query.order_by = content
        elif kw == "LIMIT":
            query.limit = int(content.strip().rstrip(";").strip())
        elif kw in ("SKIP", "OFFSET"):
            query.skip = int(content.strip().rstrip(";").strip())
            
    if not query.paths:
        raise CypherParseError("MATCH clause missing or empty")
    if not query.return_items:
        raise CypherParseError("RETURN clause missing or empty")
    return query

class CypherResult:
    def __init__(self, columns: List[str], rows: List[Dict[str, Any]],
                 matched_node_ids: Set[str], matched_edge_ids: Set[int],
                 execution_time_ms: float, compiled_sql: str,
                 expanded_cypher: str = ""):
        self.columns = columns
        self.rows = rows
        self.matched_node_ids = matched_node_ids
        self.matched_edge_ids = matched_edge_ids
        self.execution_time_ms = execution_time_ms
        self.compiled_sql = compiled_sql
        self.expanded_cypher = expanded_cypher

    def __repr__(self):
        return f"<CypherResult columns={self.columns} count={len(self.rows)} time={self.execution_time_ms:.2f}ms>"

class CypherCompiler:
    def __init__(self, inverses_map: Optional[Dict[str, str]] = None):
        self.inverses_map = inverses_map or {}
        self.node_var_count = 0
        self.edge_var_count = 0

    def compile(self, query: CypherQuery) -> Tuple[str, Dict[str, Any]]:
        node_map: Dict[str, NodePattern] = {}
        edge_map: Dict[str, EdgePattern] = {}
        
        # 1. Assign variables and register patterns
        for path in query.paths:
            for elem in path:
                if isinstance(elem, NodePattern):
                    if not elem.var:
                        self.node_var_count += 1
                        elem.var = f"_n{self.node_var_count}"
                    if elem.var not in node_map:
                        node_map[elem.var] = elem
                elif isinstance(elem, EdgePattern):
                    if not elem.var:
                        self.edge_var_count += 1
                        elem.var = f"_e{self.edge_var_count}"
                    if elem.var not in edge_map:
                        edge_map[elem.var] = elem
        
        # 2. Build FROM and JOIN clauses
        from_clause = ""
        join_clauses = []
        joined_nodes = set()
        ctes = []
        
        # Start with the first node in the first path
        first_node = query.paths[0][0]
        from_clause = f"FROM nodes AS n_{first_node.var}"
        joined_nodes.add(first_node.var)
        
        for path in query.paths:
            # path is [Node, Edge, Node, Edge, Node, ...]
            # If path has only 1 node, it is handled by from_clause or cross-join
            if len(path) == 1:
                single_n = path[0]
                if single_n.var not in joined_nodes:
                    join_clauses.append(f"JOIN nodes AS n_{single_n.var}")
                    joined_nodes.add(single_n.var)
                continue
                
            for i in range(1, len(path), 2):
                curr_node: NodePattern = path[i - 1]
                edge: EdgePattern = path[i]
                next_node: NodePattern = path[i + 1]
                
                # Check if curr_node is joined
                if curr_node.var not in joined_nodes:
                    join_clauses.append(f"JOIN nodes AS n_{curr_node.var}")
                    joined_nodes.add(curr_node.var)
                
                # Check for inverse relation alias
                edge_rel = edge.relation
                edge_dir = edge.direction
                if edge_rel and "|" not in edge_rel and edge_rel in self.inverses_map:
                    edge_rel = self.inverses_map[edge_rel]
                    if edge_dir == "->":
                        edge_dir = "<-"
                    elif edge_dir == "<-":
                        edge_dir = "->"

                if edge.is_var_length:
                    cte_name = f"_varpath_{edge.var}"
                    max_h = edge.max_hops if edge.max_hops is not None else 10

                    if edge_rel:
                        if "|" in edge_rel:
                            rels = [r.strip() for r in edge_rel.split("|") if r.strip()]
                            resolved_rels = set(rels)
                            if edge_dir == "-":
                                for r in rels:
                                    if r in self.inverses_map:
                                        resolved_rels.add(self.inverses_map[r])
                                    for inv_k, inv_v in self.inverses_map.items():
                                        if inv_v == r:
                                            resolved_rels.add(inv_k)
                            in_list = ", ".join(f"'{r}'" for r in sorted(resolved_rels))
                            rel_filter = f"e.relation IN ({in_list})"
                        else:
                            resolved_rels = {edge_rel}
                            if edge_dir == "-":
                                if edge_rel in self.inverses_map:
                                    resolved_rels.add(self.inverses_map[edge_rel])
                                for inv_k, inv_v in self.inverses_map.items():
                                    if inv_v == edge_rel:
                                        resolved_rels.add(inv_k)
                            if len(resolved_rels) > 1:
                                in_list = ", ".join(f"'{r}'" for r in sorted(resolved_rels))
                                rel_filter = f"e.relation IN ({in_list})"
                            else:
                                rel_filter = f"e.relation = '{edge_rel}'"
                    else:
                        rel_filter = "1=1"

                    extra_conds = []
                    for prop_k, prop_v in edge.props.items():
                        val_str = self._format_literal(prop_v)
                        if prop_k == "relation":
                            extra_conds.append(f"e.relation = {val_str}")
                        else:
                            extra_conds.append(f"json_extract(e.properties, '$.{prop_k}') = {val_str}")
                    if extra_conds:
                        rel_filter += " AND " + " AND ".join(extra_conds)

                    base_queries = []
                    if edge.min_hops == 0:
                        base_queries.append(
                            "SELECT n.id AS start_id, n.id AS end_id, 0 AS depth, "
                            "',' || n.id || ',' AS path_nodes, '' AS path_edges "
                            "FROM nodes n"
                        )

                    if edge_dir == "->":
                        base_queries.append(
                            f"SELECT e.source_id AS start_id, e.target_id AS end_id, 1 AS depth, "
                            f"',' || e.source_id || ',' || e.target_id || ',' AS path_nodes, "
                            f"',' || e.id || ',' AS path_edges "
                            f"FROM edges e WHERE {rel_filter}"
                        )
                        rec_step = (
                            f"SELECT vp.start_id, e.target_id AS end_id, vp.depth + 1, "
                            f"vp.path_nodes || e.target_id || ',', "
                            f"vp.path_edges || e.id || ',' "
                            f"FROM {cte_name} vp "
                            f"JOIN edges e ON e.source_id = vp.end_id "
                            f"WHERE {rel_filter} "
                            f"AND vp.depth < {max_h} "
                            f"AND instr(vp.path_nodes, ',' || e.target_id || ',') = 0"
                        )
                    elif edge_dir == "<-":
                        base_queries.append(
                            f"SELECT e.target_id AS start_id, e.source_id AS end_id, 1 AS depth, "
                            f"',' || e.target_id || ',' || e.source_id || ',' AS path_nodes, "
                            f"',' || e.id || ',' AS path_edges "
                            f"FROM edges e WHERE {rel_filter}"
                        )
                        rec_step = (
                            f"SELECT vp.start_id, e.source_id AS end_id, vp.depth + 1, "
                            f"vp.path_nodes || e.source_id || ',', "
                            f"vp.path_edges || e.id || ',' "
                            f"FROM {cte_name} vp "
                            f"JOIN edges e ON e.target_id = vp.end_id "
                            f"WHERE {rel_filter} "
                            f"AND vp.depth < {max_h} "
                            f"AND instr(vp.path_nodes, ',' || e.source_id || ',') = 0"
                        )
                    else: # undirected '-'
                        base_queries.append(
                            f"SELECT e.source_id AS start_id, e.target_id AS end_id, 1 AS depth, "
                            f"',' || e.source_id || ',' || e.target_id || ',' AS path_nodes, "
                            f"',' || e.id || ',' AS path_edges "
                            f"FROM edges e WHERE {rel_filter}"
                        )
                        base_queries.append(
                            f"SELECT e.target_id AS start_id, e.source_id AS end_id, 1 AS depth, "
                            f"',' || e.target_id || ',' || e.source_id || ',' AS path_nodes, "
                            f"',' || e.id || ',' AS path_edges "
                            f"FROM edges e WHERE {rel_filter}"
                        )
                        rec_step = (
                            f"SELECT vp.start_id, "
                            f"CASE WHEN e.source_id = vp.end_id THEN e.target_id ELSE e.source_id END AS end_id, "
                            f"vp.depth + 1, "
                            f"vp.path_nodes || (CASE WHEN e.source_id = vp.end_id THEN e.target_id ELSE e.source_id END) || ',', "
                            f"vp.path_edges || e.id || ',' "
                            f"FROM {cte_name} vp "
                            f"JOIN edges e ON (e.source_id = vp.end_id OR e.target_id = vp.end_id) "
                            f"WHERE {rel_filter} "
                            f"AND vp.depth < {max_h} "
                            f"AND instr(vp.path_nodes, ',' || (CASE WHEN e.source_id = vp.end_id THEN e.target_id ELSE e.source_id END) || ',') = 0"
                        )

                    cte_sql = f"{cte_name}(start_id, end_id, depth, path_nodes, path_edges) AS (\n"
                    cte_sql += "\nUNION ALL\n".join(base_queries)
                    cte_sql += f"\nUNION ALL\n{rec_step}\n)"
                    ctes.append(cte_sql)

                    target_cte = cte_name
                    if edge.is_shortest:
                        shortest_cte_name = f"_shortest_{edge.var}"
                        shortest_cte_sql = (
                            f"{shortest_cte_name}(start_id, end_id, depth, path_nodes, path_edges) AS (\n"
                            f"    SELECT start_id, end_id, MIN(depth) AS depth, path_nodes, path_edges\n"
                            f"    FROM {cte_name}\n"
                            f"    GROUP BY start_id, end_id\n"
                            f")"
                        )
                        ctes.append(shortest_cte_sql)
                        target_cte = shortest_cte_name

                    if next_node.var in joined_nodes:
                        join_clauses.append(
                            f"JOIN {target_cte} AS vp_{edge.var} ON vp_{edge.var}.start_id = n_{curr_node.var}.id "
                            f"AND vp_{edge.var}.end_id = n_{next_node.var}.id AND vp_{edge.var}.depth >= {edge.min_hops}"
                        )
                    else:
                        join_clauses.append(
                            f"JOIN {target_cte} AS vp_{edge.var} ON vp_{edge.var}.start_id = n_{curr_node.var}.id "
                            f"AND vp_{edge.var}.depth >= {edge.min_hops}"
                        )
                        join_clauses.append(
                            f"JOIN nodes AS n_{next_node.var} ON n_{next_node.var}.id = vp_{edge.var}.end_id"
                        )
                        joined_nodes.add(next_node.var)
                else:
                    # Edge join conditions
                    edge_conds = []
                    if edge_dir == "->":
                        edge_conds.append(f"e_{edge.var}.source_id = n_{curr_node.var}.id")
                        edge_conds.append(f"e_{edge.var}.target_id = n_{next_node.var}.id")
                    elif edge_dir == "<-":
                        edge_conds.append(f"e_{edge.var}.target_id = n_{curr_node.var}.id")
                        edge_conds.append(f"e_{edge.var}.source_id = n_{next_node.var}.id")
                    else: # undirected '-'
                        if next_node.var in joined_nodes:
                            edge_conds.append(
                                f"((e_{edge.var}.source_id = n_{curr_node.var}.id AND e_{edge.var}.target_id = n_{next_node.var}.id) "
                                f"OR (e_{edge.var}.source_id = n_{next_node.var}.id AND e_{edge.var}.target_id = n_{curr_node.var}.id))"
                            )
                        else:
                            edge_conds.append(
                                f"((e_{edge.var}.source_id = n_{curr_node.var}.id) OR (e_{edge.var}.target_id = n_{curr_node.var}.id))"
                            )
                    
                    if edge_rel:
                        if "|" in edge_rel:
                            rels = [r.strip() for r in edge_rel.split("|") if r.strip()]
                            resolved_rels = [self.inverses_map.get(r, r) for r in rels]
                            in_list = ", ".join(f"'{r}'" for r in resolved_rels)
                            edge_conds.append(f"e_{edge.var}.relation IN ({in_list})")
                        else:
                            edge_conds.append(f"e_{edge.var}.relation = '{edge_rel}'")
                    
                    # Join edge table
                    join_clauses.append(f"JOIN edges AS e_{edge.var} ON {' AND '.join(edge_conds)}")
                    
                    # Join next node table if not yet joined
                    if next_node.var not in joined_nodes:
                        if edge_dir == "->":
                            join_clauses.append(f"JOIN nodes AS n_{next_node.var} ON n_{next_node.var}.id = e_{edge.var}.target_id")
                        elif edge_dir == "<-":
                            join_clauses.append(f"JOIN nodes AS n_{next_node.var} ON n_{next_node.var}.id = e_{edge.var}.source_id")
                        else: # undirected '-'
                            join_clauses.append(f"JOIN nodes AS n_{next_node.var} ON n_{next_node.var}.id = (CASE WHEN e_{edge.var}.source_id = n_{curr_node.var}.id THEN e_{edge.var}.target_id ELSE e_{edge.var}.source_id END)")
                        joined_nodes.add(next_node.var)

        # UNWIND processing (e.g. UNWIND c.messages AS msg or UNWIND keys(n) AS prop)
        self.unwind_map: Dict[str, str] = {}
        self.unwind_kinds: Dict[str, str] = {}
        for expr, alias in query.unwinds:
            m_keys = re.match(r"^keys\s*\(\s*([a-zA-Z_]\w*)\s*\)$", expr, flags=re.IGNORECASE)
            if m_keys:
                src_var = m_keys.group(1)
                if src_var in node_map:
                    tbl_alias = f"json_{alias}"
                    join_clauses.append(f"JOIN json_each(COALESCE(n_{src_var}.properties, '{{}}')) AS {tbl_alias}")
                    self.unwind_map[alias] = tbl_alias
                    self.unwind_kinds[alias] = "keys"
            elif "." in expr:
                src_var, prop = expr.split(".", 1)
                if src_var in node_map:
                    tbl_alias = f"json_{alias}"
                    join_clauses.append(f"JOIN json_each(n_{src_var}.properties, '$.{prop}') AS {tbl_alias}")
                    self.unwind_map[alias] = tbl_alias
                    self.unwind_kinds[alias] = "property"
        unwind_map = self.unwind_map

        # 3. Build WHERE conditions
        where_conds = []
        
        # Inline node labels and properties
        for var, node in node_map.items():
            if node.label:
                where_conds.append(f"n_{var}.type = '{node.label}'")
            for prop_k, prop_v in node.props.items():
                where_conds.append(f"{self._format_node_prop(var, prop_k)} = {self._format_literal(prop_v)}")
        
        # Inline edge properties
        for var, edge in edge_map.items():
            if not edge.is_var_length:
                for prop_k, prop_v in edge.props.items():
                    where_conds.append(f"{self._format_edge_prop(var, prop_k, edge)} = {self._format_literal(prop_v)}")
                
        # Explicit WHERE clause
        if query.where_clause:
            translated_where = self._translate_where(query.where_clause, node_map, edge_map, unwind_map)
            if translated_where:
                where_conds.append(f"({translated_where})")
                
        where_clause = ""
        if where_conds:
            where_clause = "WHERE " + " AND ".join(where_conds)

        # 4. Build SELECT expressions
        select_exprs = []
        return_meta = []
        
        # Build path variable lookup map: path_var -> edge_var
        path_var_map = {}
        for pv, p_elems in query.path_vars.items():
            for elem in p_elems:
                if isinstance(elem, EdgePattern):
                    path_var_map[pv] = elem.var

        for item in query.return_items:
            as_parts = re.split(r"\s+AS\s+", item, flags=re.IGNORECASE)
            expr = as_parts[0].strip()
            alias = as_parts[1].strip() if len(as_parts) > 1 else expr
            
            # Check if expr is a whole path variable (e.g. RETURN p)
            if expr in query.path_vars:
                p_var = expr
                e_var = path_var_map.get(p_var)
                if e_var and e_var in edge_map:
                    edge = edge_map[e_var]
                    if edge.is_var_length:
                        select_exprs.append(f"vp_{e_var}.depth AS \"{alias}.__depth\"")
                        select_exprs.append(f"vp_{e_var}.path_nodes AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"vp_{e_var}.path_edges AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_entity", "var": e_var, "alias": alias})
                    else:
                        select_exprs.append(f"1 AS \"{alias}.__depth\"")
                        select_exprs.append(f"',' || e_{e_var}.source_id || ',' || e_{e_var}.target_id || ',' AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"',' || e_{e_var}.id || ',' AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_entity", "var": e_var, "alias": alias})
                continue

            # Check if expr is a path property (e.g. r.path, r.steps, p.path, p.steps)
            if "." in expr:
                v, prop = expr.split(".", 1)
                e_var = None
                if v in query.path_vars:
                    e_var = path_var_map.get(v)
                elif v in edge_map:
                    e_var = v
                if e_var and e_var in edge_map and prop in ("path", "steps", "nodes", "relationships", "summary", "relationship", "role"):
                    edge = edge_map[e_var]
                    if edge.is_var_length:
                        select_exprs.append(f"vp_{e_var}.depth AS \"{alias}.__depth\"")
                        select_exprs.append(f"vp_{e_var}.path_nodes AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"vp_{e_var}.path_edges AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_property", "prop": prop, "var": e_var, "alias": alias})
                    else:
                        select_exprs.append(f"1 AS \"{alias}.__depth\"")
                        select_exprs.append(f"',' || e_{e_var}.source_id || ',' || e_{e_var}.target_id || ',' AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"',' || e_{e_var}.id || ',' AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_property", "prop": prop, "var": e_var, "alias": alias})
                    continue

            # Check if expr is a whole node entity
            if expr in node_map:
                var = expr
                select_exprs.append(f"n_{var}.id AS \"{alias}.__id\"")
                select_exprs.append(f"n_{var}.type AS \"{alias}.__type\"")
                select_exprs.append(f"n_{var}.name AS \"{alias}.__name\"")
                select_exprs.append(f"n_{var}.properties AS \"{alias}.__properties\"")
                return_meta.append({"type": "node_entity", "var": var, "alias": alias})
            # Check if expr is a whole edge entity
            elif expr in edge_map:
                var = expr
                edge = edge_map[var]
                if edge.is_var_length:
                    select_exprs.append(f"vp_{var}.depth AS \"{alias}.__depth\"")
                    select_exprs.append(f"vp_{var}.path_nodes AS \"{alias}.__path_nodes\"")
                    select_exprs.append(f"vp_{var}.path_edges AS \"{alias}.__path_edges\"")
                    return_meta.append({"type": "var_edge_entity", "var": var, "alias": alias})
                else:
                    select_exprs.append(f"e_{var}.id AS \"{alias}.__id\"")
                    select_exprs.append(f"e_{var}.source_id AS \"{alias}.__source_id\"")
                    select_exprs.append(f"e_{var}.target_id AS \"{alias}.__target_id\"")
                    select_exprs.append(f"e_{var}.relation AS \"{alias}.__relation\"")
                    select_exprs.append(f"e_{var}.properties AS \"{alias}.__properties\"")
                    return_meta.append({"type": "edge_entity", "var": var, "alias": alias})
            # Check if expr is an unwound item
            elif expr in unwind_map:
                col = "key" if self.unwind_kinds.get(expr) == "keys" else "value"
                select_exprs.append(f"{unwind_map[expr]}.{col} AS \"{alias}\"")
                return_meta.append({"type": "unwind_item", "alias": alias})
            else:
                # Property or aggregate expression
                sql_expr = self._translate_expr(expr, node_map, edge_map, unwind_map)
                select_exprs.append(f"{sql_expr} AS \"{alias}\"")
                return_meta.append({"type": "scalar", "alias": alias})

        # Also add hidden helper columns for tracking all matched nodes & edges on canvas
        for var in node_map:
            select_exprs.append(f"n_{var}.id AS \"__nid_{var}\"")
        for var, edge in edge_map.items():
            if edge.is_var_length:
                select_exprs.append(f"vp_{var}.path_nodes AS \"__path_nodes_{var}\"")
                select_exprs.append(f"vp_{var}.path_edges AS \"__path_edges_{var}\"")
            else:
                select_exprs.append(f"e_{var}.id AS \"__eid_{var}\"")

        distinct_kw = "DISTINCT " if query.distinct else ""
        select_clause = f"SELECT {distinct_kw}" + ", ".join(select_exprs)
        
        # 5. Order By, Limit, Skip
        order_clause = ""
        if query.order_by:
            translated_order = self._translate_order_by(query.order_by, node_map, edge_map, unwind_map)
            order_clause = f"ORDER BY {translated_order}"
            
        limit_clause = ""
        if query.limit is not None:
            limit_clause = f"LIMIT {query.limit}"
            if query.skip is not None:
                limit_clause += f" OFFSET {query.skip}"
        elif query.skip is not None:
            limit_clause = f"LIMIT -1 OFFSET {query.skip}"

        # Combine SQL parts
        sql_parts = []
        if ctes:
            sql_parts.append("WITH RECURSIVE " + ",\n".join(ctes))
        sql_parts.append(select_clause)
        sql_parts.append(from_clause)
        if join_clauses:
            sql_parts.extend(join_clauses)
        if where_clause:
            sql_parts.append(where_clause)
        if order_clause:
            sql_parts.append(order_clause)
        if limit_clause:
            sql_parts.append(limit_clause)
            
        compiled_sql = "\n".join(sql_parts) + ";"
        meta = {
            "node_map": node_map,
            "edge_map": edge_map,
            "return_meta": return_meta
        }
        return compiled_sql, meta

    def _format_node_prop(self, var: str, prop: str) -> str:
        if prop == "id":
            return f"n_{var}.id"
        elif prop == "type":
            return f"n_{var}.type"
        elif prop == "name":
            return f"COALESCE(NULLIF(n_{var}.name, ''), json_extract(n_{var}.properties, '$.name'))"
        elif prop == "properties":
            return f"n_{var}.properties"
        else:
            return f"json_extract(n_{var}.properties, '$.{prop}')"

    def _format_edge_prop(self, var: str, prop: str, edge: Optional[EdgePattern] = None) -> str:
        if edge and edge.is_var_length:
            if prop in ("depth", "length", "hops"):
                return f"vp_{var}.depth"
            elif prop == "path_nodes":
                return f"vp_{var}.path_nodes"
            elif prop == "path_edges":
                return f"vp_{var}.path_edges"
            else:
                return "NULL"
        if prop == "id":
            return f"e_{var}.id"
        elif prop in ("relation", "type"):
            return f"e_{var}.relation"
        elif prop == "source_id":
            return f"e_{var}.source_id"
        elif prop == "target_id":
            return f"e_{var}.target_id"
        else:
            return f"json_extract(e_{var}.properties, '$.{prop}')"

    def _format_literal(self, val: Any) -> str:
        if val is None:
            return "NULL"
        elif isinstance(val, bool):
            return "1" if val else "0"
        elif isinstance(val, (int, float)):
            return str(val)
        else:
            escaped = str(val).replace("'", "''")
            return f"'{escaped}'"

    def _translate_expr(self, expr: str, node_map: Dict[str, NodePattern], edge_map: Dict[str, EdgePattern], unwind_map: Optional[Dict[str, str]] = None) -> str:
        u_map = unwind_map if unwind_map is not None else getattr(self, "unwind_map", {})
        u_kinds = getattr(self, "unwind_kinds", {})

        # 0. Translate Cypher temporal expressions: date() + duration(...), datetime() + duration(...), date(), datetime()
        def repl_dur_math(m):
            base = m.group(1).strip()
            op = m.group(2)
            dur_body = m.group(3).strip()
            mods = []
            if dur_body.startswith("{") and dur_body.endswith("}"):
                inner = dur_body[1:-1]
                pairs = re.findall(r"([a-zA-Z_]\w*)\s*:\s*([+-]?\d+(?:\.\d+)?)", inner)
                for unit, val in pairs:
                    val_num = int(float(val))
                    unit = unit.lower()
                    if op == "-":
                        val_num = -val_num
                    prefix = "+" if val_num >= 0 else ""
                    if unit in ("days", "day"):
                        mods.append(f"'{prefix}{val_num} days'")
                    elif unit in ("weeks", "week"):
                        mods.append(f"'{prefix}{val_num * 7} days'")
                    elif unit in ("months", "month"):
                        mods.append(f"'{prefix}{val_num} months'")
                    elif unit in ("years", "year"):
                        mods.append(f"'{prefix}{val_num} years'")
                    elif unit in ("hours", "hour"):
                        mods.append(f"'{prefix}{val_num} hours'")
                    elif unit in ("minutes", "minute"):
                        mods.append(f"'{prefix}{val_num} minutes'")
                    elif unit in ("seconds", "second"):
                        mods.append(f"'{prefix}{val_num} seconds'")
            else:
                s_val = dur_body.strip("\"'")
                m_iso = re.match(r"^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", s_val, re.IGNORECASE)
                if m_iso and any(m_iso.groups()):
                    y, m, w, d, h, mn, s = m_iso.groups()
                    prefix = "-" if op == "-" else "+"
                    if y: mods.append(f"'{prefix}{y} years'")
                    if m: mods.append(f"'{prefix}{m} months'")
                    if w: mods.append(f"'{prefix}{int(w)*7} days'")
                    if d: mods.append(f"'{prefix}{d} days'")
                    if h: mods.append(f"'{prefix}{h} hours'")
                    if mn: mods.append(f"'{prefix}{mn} minutes'")
                    if s: mods.append(f"'{prefix}{s} seconds'")
                else:
                    m_simple = re.match(r"^([+-]?\d+)\s*([a-zA-Z]+)$", s_val)
                    if m_simple:
                        num = int(m_simple.group(1))
                        unit = m_simple.group(2).lower().rstrip("s") + "s"
                        if op == "-":
                            num = -num
                        prefix = "+" if num >= 0 else ""
                        mods.append(f"'{prefix}{num} {unit}'")

            mods_str = ", ".join(mods)
            if re.match(r"^date\s*\(\s*\)$", base, re.IGNORECASE):
                return f"date('now'{', ' + mods_str if mods_str else ''})"
            elif re.match(r"^datetime\s*\(\s*\)$", base, re.IGNORECASE):
                return f"datetime('now'{', ' + mods_str if mods_str else ''})"
            elif re.match(r"^localdatetime\s*\(\s*\)$", base, re.IGNORECASE):
                return f"datetime('now', 'localtime'{', ' + mods_str if mods_str else ''})"
            else:
                fn = "date" if "date" in base.lower() else "datetime"
                return f"{fn}({base}{', ' + mods_str if mods_str else ''})"

        pat = r"((?:date|datetime|localdatetime)\s*\([^)]*\)|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?)\s*([+-])\s*duration\s*\(([^)]+)\)"
        expr = re.sub(pat, repl_dur_math, expr, flags=re.IGNORECASE)
        expr = re.sub(r"\bdate\s*\(\s*\)", "date('now')", expr, flags=re.IGNORECASE)
        expr = re.sub(r"\bdatetime\s*\(\s*\)", "datetime('now')", expr, flags=re.IGNORECASE)
        expr = re.sub(r"\blocaldatetime\s*\(\s*\)", "datetime('now', 'localtime')", expr, flags=re.IGNORECASE)

        # 1. Translate bracketed dictionary access: v.fields[key_var] or v[key_var]
        def repl_bracket_fields(match):
            v, p = match.group(1), match.group(2)
            if v in node_map:
                if p in u_map:
                    tbl = u_map[p]
                    col = "key" if u_kinds.get(p) == "keys" else "value"
                    return f"json_extract(n_{v}.properties, '$.fields.' || {tbl}.{col})"
                else:
                    return f"json_extract(n_{v}.properties, '$.fields.' || '{p}')"
            return match.group(0)

        expr = re.sub(r"\b([a-zA-Z_]\w*)\.fields\[([a-zA-Z_]\w*)\]", repl_bracket_fields, expr)

        def repl_bracket(match):
            v, p = match.group(1), match.group(2)
            if v in node_map:
                if p in u_map:
                    tbl = u_map[p]
                    col = "key" if u_kinds.get(p) == "keys" else "value"
                    return f"json_extract(n_{v}.properties, '$.' || {tbl}.{col})"
                else:
                    return f"json_extract(n_{v}.properties, '$.' || '{p}')"
            return match.group(0)

        expr = re.sub(r"\b([a-zA-Z_]\w*)\[([a-zA-Z_]\w*)\]", repl_bracket, expr)

        # 2. Translate dot property access: v.p
        def repl(match):
            v = match.group(1)
            p = match.group(2)
            if u_map and v in u_map:
                return f"json_extract({u_map[v]}.value, '$.{p}')"
            elif v in node_map:
                return self._format_node_prop(v, p)
            elif v in edge_map:
                return self._format_edge_prop(v, p, edge_map[v])
            return match.group(0)

        # Replace count(var) -> count(n_var.id)
        expr = re.sub(r"\bcount\s*\(\s*([a-zA-Z_]\w*)\s*\)", lambda m: f"COUNT(n_{m.group(1)}.id)" if m.group(1) in node_map else m.group(0), expr, flags=re.IGNORECASE)
        # Replace type(r) -> e_r.relation
        expr = re.sub(r"\btype\s*\(\s*([a-zA-Z_]\w*)\s*\)", lambda m: f"e_{m.group(1)}.relation" if m.group(1) in edge_map else m.group(0), expr, flags=re.IGNORECASE)
        expr = re.sub(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\b", repl, expr)

        # 3. Replace standalone unwound variable references (e.g. WHERE prop != 'stream_id')
        for alias, tbl in u_map.items():
            col = "key" if u_kinds.get(alias) == "keys" else "value"
            expr = re.sub(r"(?<![a-zA-Z0-9_\.])\b" + re.escape(alias) + r"\b(?![a-zA-Z0-9_\[\.])", f"{tbl}.{col}", expr)

        return expr

    def _translate_where(self, where_str: str, node_map: Dict[str, NodePattern], edge_map: Dict[str, EdgePattern], unwind_map: Optional[Dict[str, str]] = None) -> str:
        s = where_str

        # Replace Cypher list literal syntax in IN expressions: IN ['a', 'b'] -> IN ('a', 'b')
        s = re.sub(r"\bIN\s*\[([^\]]+)\]", r"IN (\1)", s, flags=re.IGNORECASE)

        # Replace EXISTS { MATCH (var:Label) WHERE sub_where }
        def repl_exists(match):
            raw_sub = match.group(1).strip()
            m_match = re.search(r"MATCH\s*\(([a-zA-Z_]\w*)(?::([a-zA-Z_]\w*))?\)\s*WHERE\s*(.*)", raw_sub, re.IGNORECASE | re.DOTALL)
            if not m_match:
                return match.group(0)
            sub_var, sub_label, sub_where = m_match.group(1), m_match.group(2), m_match.group(3).strip()
            tbl_alias = f"_sub_{sub_var}"
            
            def repl_sub_node_prop(v, p):
                if v == sub_var:
                    if p == "type":
                        return f"{tbl_alias}.type"
                    elif p == "name":
                        return f"COALESCE(NULLIF({tbl_alias}.name, ''), json_extract({tbl_alias}.properties, '$.name'))"
                    elif p == "properties":
                        return f"{tbl_alias}.properties"
                    else:
                        return f"json_extract({tbl_alias}.properties, '$.{p}')"
                elif v in node_map:
                    return self._format_node_prop(v, p)
                return f"{v}.{p}"

            trans_sub_where = re.sub(r"\bIN\s*\[([^\]]+)\]", r"IN (\1)", sub_where, flags=re.IGNORECASE)
            trans_sub_where = re.sub(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\b", lambda m: repl_sub_node_prop(m.group(1), m.group(2)), trans_sub_where)
            label_cond = f"{tbl_alias}.type = '{sub_label}' AND " if sub_label else ""
            return f"EXISTS (SELECT 1 FROM nodes AS {tbl_alias} WHERE {label_cond}{trans_sub_where})"

        s = re.sub(r"\bEXISTS\s*\{\s*(.*?)\s*\}", repl_exists, s, flags=re.IGNORECASE | re.DOTALL)
        
        # Replace CONTAINS: a.b CONTAINS 'foo' or a.b CONTAINS c.d
        def repl_contains(match):
            left = match.group(1).strip()
            right = match.group(2).strip()
            return f"{left} LIKE ('%' || {right} || '%')"
        s = re.sub(r"([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?)\s+CONTAINS\s+('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|[a-zA-Z_]\w*\.[a-zA-Z_]\w*)", repl_contains, s, flags=re.IGNORECASE)

        # Replace STARTS WITH
        def repl_starts(match):
            left = match.group(1).strip()
            right = match.group(2).strip()
            return f"{left} LIKE ({right} || '%')"
        s = re.sub(r"([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?)\s+STARTS\s+WITH\s+('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|[a-zA-Z_]\w*\.[a-zA-Z_]\w*)", repl_starts, s, flags=re.IGNORECASE)

        # Replace ENDS WITH
        def repl_ends(match):
            left = match.group(1).strip()
            right = match.group(2).strip()
            return f"{left} LIKE ('%' || {right})"
        s = re.sub(r"([a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?)\s+ENDS\s+WITH\s+('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|[a-zA-Z_]\w*\.[a-zA-Z_]\w*)", repl_ends, s, flags=re.IGNORECASE)

        # Replace boolean literals true/false
        s = re.sub(r"\btrue\b", "1", s, flags=re.IGNORECASE)
        s = re.sub(r"\bfalse\b", "0", s, flags=re.IGNORECASE)
        
        # Replace variable property lookups
        return self._translate_expr(s, node_map, edge_map, unwind_map)

    def _translate_order_by(self, order_str: str, node_map: Dict[str, NodePattern], edge_map: Dict[str, EdgePattern], unwind_map: Optional[Dict[str, str]] = None) -> str:
        return self._translate_expr(order_str, node_map, edge_map, unwind_map)

def substitute_cypher_params(cypher_query: str, params: Optional[Dict[str, Any]] = None) -> str:
    """Substitutes $param and ${param} placeholders in a Cypher query with properly formatted literals."""
    if not params:
        return cypher_query

    def _format_cypher_val(val: Any) -> str:
        if val is None:
            return "null"
        elif isinstance(val, bool):
            return "true" if val else "false"
        elif isinstance(val, (int, float)):
            return str(val)
        elif isinstance(val, list):
            return "[" + ", ".join(_format_cypher_val(v) for v in val) + "]"
        elif isinstance(val, dict):
            items = [f"{k}: {_format_cypher_val(v)}" for k, v in val.items()]
            return "{" + ", ".join(items) + "}"
        else:
            escaped = str(val).replace("\\", "\\\\").replace("'", "\\'")
            return f"'{escaped}'"

    def _repl(m: re.Match) -> str:
        k = m.group(1) or m.group(2)
        if k in params:
            return _format_cypher_val(params[k])
        return m.group(0)

    pattern = r"(?:\$\{([a-zA-Z_][a-zA-Z0-9_]*)\}|\$([a-zA-Z_][a-zA-Z0-9_]*))"
    return re.sub(pattern, _repl, cypher_query)

KNOWN_FIRST_NAME_GENDERS = {
    "serena": "female", "danielle": "female", "dani": "female", "susan": "female",
    "lisa": "female", "zenilda": "female", "nina": "female", "kamille": "female",
    "barb": "female", "barbara": "female", "linda": "female", "lauren": "female",
    "laney": "female", "sarah": "female", "audrey": "female", "veronica": "female",
    "isabella": "female", "emily": "female", "christine": "female", "nicola": "female",
    "phyllis": "female", "daisy": "female", "carol": "female", "eve": "female", "alice": "female",
    "joanne": "female", "joanna": "female", "samantha": "female", "krysten": "female",
    "kristen": "female", "amanda": "female", "andrea": "female", "andressa": "female",
    "anna": "female", "ashley": "female", "caroline": "female", "claudia": "female",
    "diana": "female", "elizabeth": "female", "erica": "female", "erin": "female",
    "evelyn": "female", "fernanda": "female", "gabriela": "female", "hannah": "female",
    "heather": "female", "jessica": "female", "julia": "female", "julie": "female",
    "karen": "female", "kathy": "female", "katrina": "female", "kelly": "female",
    "kimberly": "female", "mariana": "female", "mary": "female", "megan": "female",
    "meghan": "female", "melissa": "female", "michelle": "female", "natalie": "female",
    "nicole": "female", "patricia": "female", "rachel": "female", "rebecca": "female",
    "renee": "female", "sandra": "female", "stephanie": "female", "vanessa": "female",

    "jeff": "male", "jeffrey": "male", "gustavo": "male", "leo": "male",
    "david": "male", "cristiano": "male", "leonis": "male", "brian": "male",
    "brett": "male", "irwin": "male", "walt": "male", "walter": "male",
    "mark": "male", "kevin": "male", "stefano": "male", "terry": "male",
    "victor": "male", "jon": "male", "john": "male", "bob": "male",
    "charlie": "male", "dan": "male", "frank": "male", "gary": "male", "howard": "male",
    "steve": "male", "steven": "male", "stephen": "male", "alexandre": "male",
    "alex": "male", "lucas": "male", "luke": "male", "robert": "male",
    "arthur": "male", "carlos": "male", "marcelo": "male", "marcos": "male",
    "richard": "male", "murilo": "male", "fernando": "male", "francisco": "male",
    "rafael": "male", "rodrigo": "male", "roger": "male", "russell": "male",
    "ryan": "male", "sean": "male", "thomas": "male", "timothy": "male",
    "tony": "male", "wesley": "male", "xavier": "male"
}


def resolve_node_gender(node: Dict[str, Any]) -> Optional[str]:
    """Resolves gender from explicit node properties or known first name heuristic."""
    props = node.get("properties") or {}
    g = props.get("gender")
    if g and isinstance(g, str) and g.lower() in ("female", "male"):
        return g.lower()
    fn = props.get("first_name") or ""
    if not fn and node.get("name"):
        fn = str(node["name"]).split()[0]
    fn = str(fn).strip().lower()
    return KNOWN_FIRST_NAME_GENDERS.get(fn)


def match_path_pattern(nodes: List[dict], edges: List[dict], node_pats: List[NodePattern], edge_pats: List[EdgePattern]) -> bool:
    if len(edges) != len(edge_pats) or len(nodes) != len(node_pats):
        return False
    for i, ep in enumerate(edge_pats):
        e = edges[i]
        curr_n = nodes[i]
        next_n = nodes[i + 1]

        if ep.relation:
            allowed = [r.strip() for r in ep.relation.split("|") if r.strip()]
            if e.get("relation") not in allowed:
                return False

        if ep.direction == "->":
            if not (e.get("source_id") == curr_n["id"] and e.get("target_id") == next_n["id"]):
                return False
        elif ep.direction == "<-":
            if not (e.get("source_id") == next_n["id"] and e.get("target_id") == curr_n["id"]):
                return False
        elif ep.direction == "-":
            if not ((e.get("source_id") == curr_n["id"] and e.get("target_id") == next_n["id"]) or
                    (e.get("source_id") == next_n["id"] and e.get("target_id") == curr_n["id"])):
                return False

    bindings = {}
    for i, np in enumerate(node_pats):
        n = nodes[i]
        if np.label and n.get("type") != np.label:
            return False
        if np.props:
            n_props = n.get("properties") or {}
            for pk, pv in np.props.items():
                if pk == "gender":
                    if resolve_node_gender(n) != pv:
                        return False
                elif n_props.get(pk) != pv:
                    return False
        if np.var:
            if np.var in bindings and bindings[np.var] != n["id"]:
                return False
            bindings[np.var] = n["id"]

    if len(nodes) > 1 and nodes[0]["id"] == nodes[-1]["id"]:
        return False

    return True


def compute_kinship_coordinates(u: int, d: int, gender: Optional[str] = "unknown") -> str:
    """Computes genealogical kinship relationship title from tree coordinates (u hops up to MRCA, d hops down to relative)."""
    ordinal = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th", 6: "6th"}
    times = {1: "once", 2: "twice", 3: "thrice", 4: "4_times"}

    # Direct descendants
    if u == 0:
        if d == 1:
            return "daughter" if gender == "female" else ("son" if gender == "male" else "child")
        elif d == 2:
            return "granddaughter" if gender == "female" else ("grandson" if gender == "male" else "grandchild")
        elif d > 2:
            prefix = "great_" * (d - 2)
            suffix = "granddaughter" if gender == "female" else ("grandson" if gender == "male" else "grandchild")
            return f"{prefix}{suffix}"

    # Direct ancestors
    if d == 0:
        if u == 1:
            return "mother" if gender == "female" else ("father" if gender == "male" else "parent")
        elif u == 2:
            return "grandmother" if gender == "female" else ("grandfather" if gender == "male" else "grandparent")
        elif u > 2:
            prefix = "great_" * (u - 2)
            suffix = "grandmother" if gender == "female" else ("grandfather" if gender == "male" else "grandparent")
            return f"{prefix}{suffix}"

    # Collateral / Siblings (u=1, d=1)
    if u == 1 and d == 1:
        return "sister" if gender == "female" else ("brother" if gender == "male" else "sibling")

    # Aunt / Uncle (u >= 2, d == 1)
    if d == 1:
        base = "aunt" if gender == "female" else ("uncle" if gender == "male" else "aunt_or_uncle")
        if u == 2:
            return base
        elif u == 3:
            return f"great_{base}"
        else:
            return f"great^{u-2}_{base}"

    # Niece / Nephew (u == 1, d >= 2)
    if u == 1:
        base = "niece" if gender == "female" else ("nephew" if gender == "male" else "niece_or_nephew")
        if d == 2:
            return base
        elif d == 3:
            return f"great_{base}"
        else:
            return f"great^{d-2}_{base}"

    # Cousins (u >= 2, d >= 2)
    if u >= 2 and d >= 2:
        n = min(u, d) - 1
        r = abs(u - d)
        ord_str = ordinal.get(n, f"{n}th")
        if r == 0:
            return f"{ord_str}_cousin"
        else:
            rem_str = times.get(r, f"{r}_times")
            return f"{ord_str}_cousin_{rem_str}_removed"

    return "kin"


def calculate_kinship_summary(
    nodes_or_u: Any,
    edges_or_d: Any = None,
    conn_or_gender: Any = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[str]:
    # Allow calling as calculate_kinship_summary(u, d, gender)
    if isinstance(nodes_or_u, int) and isinstance(edges_or_d, int):
        gender = conn_or_gender if isinstance(conn_or_gender, str) else "unknown"
        return compute_kinship_coordinates(nodes_or_u, edges_or_d, gender)

    nodes = nodes_or_u
    edges = edges_or_d or []
    if conn is None and isinstance(conn_or_gender, sqlite3.Connection):
        conn = conn_or_gender

    if len(nodes) < 2:
        return "self"

    target_node = nodes[-1]
    t_gender = resolve_node_gender(target_node)

    # 1. Direct spouse
    if len(edges) == 1 and edges[0]["relation"] == "spouse_of":
        return "wife" if t_gender == "female" else ("husband" if t_gender == "male" else "spouse")

    # 2. In-laws or step connections
    has_spouse = any(e["relation"] == "spouse_of" for e in edges)
    if has_spouse:
        # Spouse's relatives (me -[:spouse_of]- partner -> ...)
        if edges[0]["relation"] == "spouse_of" and len(edges) > 1:
            sub_title = calculate_kinship_summary(nodes[1:], edges[1:], conn=conn)
            if sub_title:
                if sub_title in ("mother", "grandmother", "great_grandmother"):
                    return f"{sub_title}_in_law"
                elif sub_title in ("father", "grandfather", "great_grandfather"):
                    return f"{sub_title}_in_law"
                elif sub_title in ("parent", "grandparent", "great_grandparent"):
                    return "mother_in_law" if t_gender == "female" else ("father_in_law" if t_gender == "male" else f"{sub_title}_in_law")
                elif sub_title in ("sister", "sister_in_law"):
                    return "sister_in_law"
                elif sub_title in ("brother", "brother_in_law"):
                    return "brother_in_law"
                elif sub_title in ("sibling", "sibling_in_law"):
                    return "sister_in_law" if t_gender == "female" else ("brother_in_law" if t_gender == "male" else "sibling_in_law")
                elif sub_title == "daughter":
                    return "stepdaughter"
                elif sub_title == "son":
                    return "stepson"
                elif sub_title == "child":
                    return "stepdaughter" if t_gender == "female" else ("stepson" if t_gender == "male" else "stepchild")
                elif sub_title in ("niece", "nephew", "niece_or_nephew"):
                    return sub_title
                elif sub_title in ("aunt", "uncle", "aunt_or_uncle", "great_aunt", "great_uncle"):
                    return sub_title
                elif "cousin" in sub_title:
                    return f"{sub_title}_by_marriage"

        # Stepparent: me -[:child_of]-> parent -[:spouse_of]- step_partner
        if edges[0]["relation"] in ("child_of", "parent_of") and len(edges) == 2 and edges[1]["relation"] == "spouse_of":
            is_up = (edges[0]["relation"] == "child_of" and edges[0]["source_id"] == nodes[0]["id"]) or \
                    (edges[0]["relation"] == "parent_of" and edges[0]["target_id"] == nodes[0]["id"])
            if is_up:
                return "stepmother" if t_gender == "female" else ("stepfather" if t_gender == "male" else "stepparent")

        # Relative's spouse at the end of the path (... -[:spouse_of]- spouse)
        if edges[-1]["relation"] == "spouse_of" and len(edges) > 1:
            sub_title = calculate_kinship_summary(nodes[:-1], edges[:-1], conn=conn)
            if sub_title:
                if sub_title in ("son", "daughter", "child"):
                    return "daughter_in_law" if t_gender == "female" else ("son_in_law" if t_gender == "male" else "child_in_law")
                if sub_title in ("brother", "sister", "sibling"):
                    return "sister_in_law" if t_gender == "female" else ("brother_in_law" if t_gender == "male" else "sibling_in_law")
                if sub_title in ("nephew", "niece", "niece_or_nephew"):
                    return "niece" if t_gender == "female" else ("nephew" if t_gender == "male" else "niece_or_nephew")
                if "uncle" in sub_title or "aunt" in sub_title:
                    prefix = "great_" if "great_" in sub_title else ""
                    return f"{prefix}aunt" if t_gender == "female" else (f"{prefix}uncle" if t_gender == "male" else f"{prefix}aunt_or_uncle")
                if "cousin" in sub_title:
                    return f"{sub_title}_spouse"

    # 3. Up/Down Biological Traversal
    u = 0
    d = 0
    going_down = False
    is_pure_bio = True

    for i, e in enumerate(edges):
        rel = e["relation"]
        curr_n = nodes[i]
        next_n = nodes[i + 1]

        if rel == "sibling_of":
            u += 1
            d += 1
            going_down = True
            continue

        is_up = (rel == "child_of" and e["source_id"] == curr_n["id"]) or (rel == "parent_of" and e["source_id"] == next_n["id"])
        is_down = (rel == "child_of" and e["source_id"] == next_n["id"]) or (rel == "parent_of" and e["source_id"] == curr_n["id"])

        if is_up:
            if going_down:
                is_pure_bio = False
                break
            u += 1
        elif is_down:
            going_down = True
            d += 1
        else:
            is_pure_bio = False
            break

    if is_pure_bio:
        if u == 1 and d == 1:
            is_half = False
            if conn:
                try:
                    p1_parents = set(r[0] for r in conn.execute("SELECT target_id FROM edges WHERE source_id = ? AND relation = 'child_of';", (nodes[0]["id"],)).fetchall())
                    p2_parents = set(r[0] for r in conn.execute("SELECT target_id FROM edges WHERE source_id = ? AND relation = 'child_of';", (nodes[-1]["id"],)).fetchall())
                    if len(p1_parents) >= 2 and len(p2_parents) >= 2 and len(p1_parents & p2_parents) == 1:
                        is_half = True
                except Exception:
                    pass
            if is_half:
                return "half_sister" if t_gender == "female" else ("half_brother" if t_gender == "male" else "half_sibling")

        return compute_kinship_coordinates(u, d, t_gender)

    return None


def execute_cypher(
    conn: sqlite3.Connection,
    cypher_query: str,
    params: Optional[dict] = None,
    macro_expander=None,
    inverses_map: Optional[Dict[str, str]] = None,
    path_summaries: Optional[List[Dict[str, Any]]] = None,
) -> CypherResult:
    start_time = time.perf_counter()

    # 0. Substitute parameters if provided
    parameterized = substitute_cypher_params(cypher_query, params)

    # 1. Expand macros if available
    expanded = parameterized
    if macro_expander:
        expanded = macro_expander(parameterized)

    # 2. Parse & Compile
    ast = parse_cypher(expanded)
    compiler = CypherCompiler(inverses_map=inverses_map)
    sql, meta = compiler.compile(ast)

    # 3. Execute
    conn.row_factory = sqlite3.Row
    cursor = conn.execute(sql)
    raw_rows = cursor.fetchall()
    duration_ms = (time.perf_counter() - start_time) * 1000.0

    # 4. Format results
    return_meta = meta["return_meta"]
    columns = [rm["alias"] for rm in return_meta]

    formatted_rows = []
    matched_node_ids = set()
    matched_edge_ids = set()
    seen_distinct_rows = set()

    # Pre-parse path summary rules
    parsed_rules = []
    if path_summaries:
        for ps in path_summaries:
            pat = ps.get("pattern", "")
            summary = ps.get("summary", "")
            if pat and summary:
                try:
                    elems = parse_path_pattern(pat)
                    np = [elem for elem in elems if isinstance(elem, NodePattern)]
                    ep = [elem for elem in elems if isinstance(elem, EdgePattern)]
                    if np and ep:
                        prop_count = sum(len(n.props) for n in np)
                        parsed_rules.append((len(ep), prop_count, summary, np, ep, ps.get("description", "")))
                except Exception:
                    pass
        parsed_rules.sort(key=lambda x: (x[0], x[1]), reverse=True)

    # Pre-fetch node info and edge info for any path formatting requests
    needed_node_ids = set()
    needed_edge_ids = set()
    for rm in return_meta:
        if rm["type"] in ("var_edge_entity", "path_entity", "path_property"):
            alias = rm["alias"]
            for r in raw_rows:
                p_nodes = r[f"{alias}.__path_nodes"] or ""
                p_edges = r[f"{alias}.__path_edges"] or ""
                needed_node_ids.update(x for x in p_nodes.split(",") if x)
                needed_edge_ids.update(int(x) for x in p_edges.split(",") if x.isdigit())

    node_name_cache = {}
    node_info_cache = {}
    edge_info_cache = {}
    if needed_node_ids:
        n_list = list(needed_node_ids)
        q_marks = ",".join("?" for _ in n_list)
        for row in conn.execute(f"SELECT id, type, name, properties FROM nodes WHERE id IN ({q_marks})", n_list):
            node_name_cache[row["id"]] = row["name"] or row["id"]
            node_info_cache[row["id"]] = {
                "id": row["id"],
                "type": row["type"],
                "name": row["name"] or row["id"],
                "properties": json.loads(row["properties"] or "{}"),
            }
    if needed_edge_ids:
        e_list = list(needed_edge_ids)
        q_marks = ",".join("?" for _ in e_list)
        for row in conn.execute(f"SELECT id, source_id, target_id, relation, properties FROM edges WHERE id IN ({q_marks})", e_list):
            edge_info_cache[row["id"]] = {
                "id": row["id"],
                "source_id": row["source_id"],
                "target_id": row["target_id"],
                "relation": row["relation"],
                "properties": json.loads(row["properties"] or "{}"),
            }

    def _format_path_details(n_ids, e_ids):
        if not n_ids:
            return "", "", [], [], ""
        parts = [node_name_cache.get(n_ids[0], n_ids[0])]
        steps = []
        node_names = [node_name_cache.get(nid, nid) for nid in n_ids]
        rels = []
        path_nodes = [node_info_cache.get(nid, {"id": nid, "type": "Concept", "name": nid, "properties": {}}) for nid in n_ids]
        path_edges = [edge_info_cache.get(eid, {"id": eid, "source_id": "", "target_id": "", "relation": "", "properties": {}}) for eid in e_ids]

        for i, eid in enumerate(e_ids):
            if eid not in edge_info_cache or i + 1 >= len(n_ids):
                continue
            e = edge_info_cache[eid]
            prev_nid = n_ids[i]
            next_nid = n_ids[i + 1]
            next_name = node_name_cache.get(next_nid, next_nid)
            rel = e["relation"]
            rels.append(rel)
            if e["source_id"] == prev_nid and e["target_id"] == next_nid:
                arrow = f"-[:{rel}]->"
                if rel == "child_of":
                    step_semantic = f"parent ({next_name})"
                elif rel == "parent_of":
                    step_semantic = f"child ({next_name})"
                else:
                    step_semantic = f"{rel} ({next_name})"
            else:
                arrow = f"<-[:{rel}]-"
                if rel == "child_of":
                    step_semantic = f"child ({next_name})"
                elif rel == "parent_of":
                    step_semantic = f"parent ({next_name})"
                else:
                    step_semantic = f"{rel} ({next_name})"
            parts.append(arrow)
            parts.append(next_name)
            steps.append(step_semantic)
        path_str = " ".join(parts)
        steps_str = " -> ".join(steps)

        # Compute summary
        summary_str = None
        # Tier 1: Pattern rules
        for _, _, label, np, ep, _ in parsed_rules:
            if match_path_pattern(path_nodes, path_edges, np, ep):
                summary_str = label
                break
        # Refine sibling to half-sibling if only one parent is shared
        if summary_str in ("sibling", "brother", "sister") and conn:
            try:
                p1_parents = set(r[0] for r in conn.execute("SELECT target_id FROM edges WHERE source_id = ? AND relation = 'child_of';", (path_nodes[0]["id"],)).fetchall())
                p2_parents = set(r[0] for r in conn.execute("SELECT target_id FROM edges WHERE source_id = ? AND relation = 'child_of';", (path_nodes[-1]["id"],)).fetchall())
                if len(p1_parents) >= 2 and len(p2_parents) >= 2 and len(p1_parents & p2_parents) == 1:
                    t_gender = resolve_node_gender(path_nodes[-1])
                    summary_str = "half_sister" if t_gender == "female" else ("half_brother" if t_gender == "male" else "half_sibling")
            except Exception:
                pass
        # Tier 2: Universal Kinship Calculator
        if not summary_str:
            summary_str = calculate_kinship_summary(path_nodes, path_edges, conn=conn)
        if not summary_str:
            summary_str = f"{len(e_ids)} hops" if len(e_ids) > 1 else (rels[0] if rels else "connected")

        return path_str, steps_str, node_names, rels, summary_str

    for r in raw_rows:
        row_dict = {}
        for rm in return_meta:
            alias = rm["alias"]
            if rm["type"] == "node_entity":
                row_dict[alias] = {
                    "id": r[f"{alias}.__id"],
                    "type": r[f"{alias}.__type"],
                    "name": r[f"{alias}.__name"],
                    "properties": json.loads(r[f"{alias}.__properties"] or "{}")
                }
            elif rm["type"] == "edge_entity":
                row_dict[alias] = {
                    "id": r[f"{alias}.__id"],
                    "source_id": r[f"{alias}.__source_id"],
                    "target_id": r[f"{alias}.__target_id"],
                    "relation": r[f"{alias}.__relation"],
                    "properties": json.loads(r[f"{alias}.__properties"] or "{}")
                }
            elif rm["type"] == "var_edge_entity":
                raw_nodes = r[f"{alias}.__path_nodes"] or ""
                raw_edges = r[f"{alias}.__path_edges"] or ""
                n_ids = [x for x in raw_nodes.split(",") if x]
                e_ids = [int(x) for x in raw_edges.split(",") if x.isdigit()]
                path_str, steps_str, n_names, rels, summary_str = _format_path_details(n_ids, e_ids)
                row_dict[alias] = {
                    "depth": r[f"{alias}.__depth"],
                    "path": path_str,
                    "steps": steps_str,
                    "summary": summary_str,
                    "relationship": summary_str,
                    "nodes": n_names,
                    "relationships": rels,
                    "path_node_ids": n_ids,
                    "path_edge_ids": e_ids
                }
            elif rm["type"] == "path_entity":
                raw_nodes = r[f"{alias}.__path_nodes"] or ""
                raw_edges = r[f"{alias}.__path_edges"] or ""
                n_ids = [x for x in raw_nodes.split(",") if x]
                e_ids = [int(x) for x in raw_edges.split(",") if x.isdigit()]
                path_str, steps_str, n_names, rels, summary_str = _format_path_details(n_ids, e_ids)
                row_dict[alias] = {
                    "length": r[f"{alias}.__depth"],
                    "path": path_str,
                    "steps": steps_str,
                    "summary": summary_str,
                    "relationship": summary_str,
                    "nodes": n_names,
                    "relationships": rels
                }
            elif rm["type"] == "path_property":
                raw_nodes = r[f"{alias}.__path_nodes"] or ""
                raw_edges = r[f"{alias}.__path_edges"] or ""
                n_ids = [x for x in raw_nodes.split(",") if x]
                e_ids = [int(x) for x in raw_edges.split(",") if x.isdigit()]
                path_str, steps_str, n_names, rels, summary_str = _format_path_details(n_ids, e_ids)
                prop = rm["prop"]
                if prop == "path":
                    row_dict[alias] = path_str
                elif prop == "steps":
                    row_dict[alias] = steps_str
                elif prop == "nodes":
                    row_dict[alias] = n_names
                elif prop == "relationships":
                    row_dict[alias] = rels
                elif prop in ("summary", "relationship", "role"):
                    row_dict[alias] = summary_str
                else:
                    row_dict[alias] = path_str
            elif rm["type"] == "unwind_item":
                val = r[alias]
                if isinstance(val, str) and (val.startswith("{") or val.startswith("[")):
                    try:
                        row_dict[alias] = json.loads(val)
                    except Exception:
                        row_dict[alias] = val
                else:
                    row_dict[alias] = val
            else:
                row_dict[alias] = r[alias]
        
        # Collect matched nodes and edges
        for k in r.keys():
            if k.startswith("__nid_") and r[k]:
                matched_node_ids.add(r[k])
            elif k.startswith("__eid_") and r[k]:
                matched_edge_ids.add(r[k])
            elif k.startswith("__path_nodes_") and r[k]:
                for nid in r[k].split(","):
                    if nid:
                        matched_node_ids.add(nid)
            elif k.startswith("__path_edges_") and r[k]:
                for eid in r[k].split(","):
                    if eid.isdigit():
                        matched_edge_ids.add(int(eid))

        # Check DISTINCT deduplication for user-visible columns
        if ast.distinct:
            try:
                row_key = json.dumps(row_dict, sort_keys=True)
            except Exception:
                row_key = repr(sorted(row_dict.items()))
            if row_key in seen_distinct_rows:
                continue
            seen_distinct_rows.add(row_key)
                
        formatted_rows.append(row_dict)
        
    return CypherResult(
        columns=columns,
        rows=formatted_rows,
        matched_node_ids=matched_node_ids,
        matched_edge_ids=matched_edge_ids,
        execution_time_ms=duration_ms,
        compiled_sql=sql,
        expanded_cypher=expanded
    )


def compile_cypher_to_sql(cypher_query: str, expand_macros: bool = True, macro_expander=None, inverses_map: Optional[Dict[str, str]] = None, params: Optional[dict] = None) -> str:
    """Compiles a Cypher query string into an executable SQLite SQL string."""
    expanded = substitute_cypher_params(cypher_query, params)
    if expand_macros and macro_expander:
        expanded = macro_expander(expanded)
    ast = parse_cypher(expanded)
    compiler = CypherCompiler(inverses_map=inverses_map)
    sql, _ = compiler.compile(ast)
    return sql

