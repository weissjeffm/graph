#!/usr/bin/env python3
import json
import re
import sqlite3
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from dateutil import rrule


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
    pattern = r"([a-zA-Z_][a-zA-Z0-9_]*|'[^']*'|\"[^\"]*\")\s*:\s*('(?:\\.|''|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|-?\d+(?:\.\d+)?|true|false|null|\$[a-zA-Z0-9_]+|[a-zA-Z_][a-zA-Z0-9_\.]*)"
    for m in re.finditer(pattern, props_str):
        k = m.group(1).strip("'\"")
        raw_val = m.group(2)
        if raw_val.startswith("'"):
            val = raw_val[1:-1].replace(r"\'", "'").replace("''", "'").replace(r"\\", "\\")
        elif raw_val.startswith('"'):
            val = raw_val[1:-1].replace(r'\"', '"').replace(r"\\", "\\")
        elif raw_val == "true":
            val = True
        elif raw_val == "false":
            val = False
        elif raw_val == "null":
            val = None
        elif "." in raw_val and re.match(r"^-?\d+\.\d+$", raw_val):
            val = float(raw_val)
        elif re.match(r"^-?\d+$", raw_val):
            val = int(raw_val)
        else:
            val = raw_val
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
            lbl = match.group('l') or (pat.label or '')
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

            label_part = f':{lbl}' if lbl else ''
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
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if (in_single_quote or in_double_quote) and ch == '\\':
            current.append(text[i:i+2])
            i += 2
            continue
        if in_single_quote and ch == "'" and i + 1 < n and text[i+1] == "'":
            current.append("''")
            i += 2
            continue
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
        i += 1
    if current:
        items.append("".join(current).strip())
    return [item for item in items if item]


def split_top_level_and(text: str) -> List[str]:
    items = []
    current = []
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0
    in_single_quote = False
    in_double_quote = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if (in_single_quote or in_double_quote) and ch == '\\':
            current.append(text[i:i+2])
            i += 2
            continue
        if in_single_quote and ch == "'" and i + 1 < n and text[i+1] == "'":
            current.append("''")
            i += 2
            continue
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
        elif (
            depth_paren == 0
            and depth_bracket == 0
            and depth_brace == 0
            and text[i:i+4].upper() == "AND "
            and (i == 0 or text[i-1].isspace())
        ):
            part = "".join(current).strip()
            if part:
                items.append(part)
            current = []
            i += 4
            continue
        else:
            current.append(ch)
        i += 1
    if current:
        part = "".join(current).strip()
        if part:
            items.append(part)
    return [item for item in items if item]

class CypherQuery:
    def __init__(self):
        self.paths: List[List[Any]] = []
        self.optional_path_indices: Set[int] = set()
        self.path_where_clauses: Dict[int, str] = {}
        self.path_vars: Dict[str, List[Any]] = {}
        self.unwinds: List[Tuple[str, str]] = []
        self.where_clause: Optional[str] = None
        self.creates: List[List[Any]] = []
        self.merges: List[List[Any]] = []
        self.sets: List[Tuple[str, str, str]] = []
        self.deletes: List[str] = []
        self.detach_delete: bool = False
        self.return_items: List[str] = []
        self.distinct: bool = False
        self.order_by: Optional[str] = None
        self.limit: Optional[int] = None
        self.skip: Optional[int] = None

def parse_cypher(cypher_query: str) -> CypherQuery:
    query = CypherQuery()
    q = cypher_query.strip()

    clause_kw = [
        'OPTIONAL MATCH', 'MATCH', 'UNWIND', 'WHERE',
        'CREATE', 'MERGE', 'SET',
        'DETACH DELETE', 'DELETE',
        'RETURN', 'ORDER BY', 'LIMIT', 'SKIP', 'OFFSET'
    ]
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
                if i + 1 < n and q[i+1] == in_quote:
                    i += 2
                    continue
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
        raise CypherParseError("No valid Cypher clauses found")

    sections = []
    for idx, (kw, start, end) in enumerate(matches):
        next_start = matches[idx+1][1] if idx + 1 < len(matches) else len(q)
        content = q[end:next_start].strip()
        sections.append((kw, content))

    last_path_idx = None
    for kw, content in sections:
        if kw in ("MATCH", "OPTIONAL MATCH"):
            is_optional = (kw == "OPTIONAL MATCH")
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
                    curr_idx = len(query.paths)
                    query.paths.append(elems)
                    if is_optional:
                        query.optional_path_indices.add(curr_idx)
                    last_path_idx = curr_idx
                    if path_var:
                        query.path_vars[path_var] = elems
        elif kw == "CREATE":
            last_path_idx = None
            paths_raw = split_top_level_commas(content)
            for p_raw in paths_raw:
                p_raw = p_raw.strip()
                elems = parse_path_pattern(p_raw)
                if elems:
                    query.creates.append(elems)
        elif kw == "MERGE":
            last_path_idx = None
            paths_raw = split_top_level_commas(content)
            for p_raw in paths_raw:
                p_raw = p_raw.strip()
                elems = parse_path_pattern(p_raw)
                if elems:
                    query.merges.append(elems)
        elif kw == "SET":
            last_path_idx = None
            set_items = split_top_level_commas(content)
            for s_item in set_items:
                s_item = s_item.strip()
                m_set = re.match(r"^([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\s*=\s*(.*)$", s_item, re.DOTALL)
                if m_set:
                    var = m_set.group(1).strip()
                    prop = m_set.group(2).strip()
                    val_expr = m_set.group(3).strip()
                    query.sets.append((var, prop, val_expr))
        elif kw in ("DELETE", "DETACH DELETE"):
            last_path_idx = None
            query.detach_delete = (kw == "DETACH DELETE")
            vars_raw = split_top_level_commas(content)
            for v_raw in vars_raw:
                v = v_raw.strip()
                if v:
                    query.deletes.append(v)
        elif kw == "UNWIND":
            last_path_idx = None
            as_parts = re.split(r"\s+AS\s+", content, flags=re.IGNORECASE)
            if len(as_parts) == 2:
                query.unwinds.append((as_parts[0].strip(), as_parts[1].strip()))
        elif kw == "WHERE":
            content = content.rstrip(";").strip()
            if last_path_idx is not None and last_path_idx in query.optional_path_indices:
                if last_path_idx in query.path_where_clauses:
                    query.path_where_clauses[last_path_idx] = f"({query.path_where_clauses[last_path_idx]}) AND ({content})"
                else:
                    query.path_where_clauses[last_path_idx] = content
            else:
                if query.where_clause:
                    query.where_clause = f"({query.where_clause}) AND ({content})"
                else:
                    query.where_clause = content
            last_path_idx = None
        elif kw == "RETURN":
            content = content.rstrip(";").strip()
            if content.upper().startswith("DISTINCT "):
                query.distinct = True
                content = content[9:].strip()
            query.return_items = split_top_level_commas(content)
        elif kw.startswith("ORDER"):
            query.order_by = content.rstrip(";").strip()
        elif kw == "LIMIT":
            query.limit = int(content.strip().rstrip(";").strip())
        elif kw in ("SKIP", "OFFSET"):
            query.skip = int(content.strip().rstrip(";").strip())

    is_write = bool(query.creates or query.merges or query.sets or query.deletes)
    if not is_write:
        if not query.paths and not query.unwinds:
            raise CypherParseError("MATCH or UNWIND clause missing or empty")
        if not query.return_items:
            raise CypherParseError("RETURN clause missing or empty")
    return query

def derive_output_type(item_or_cypher: Any) -> str:
    """
    Derives the output type ('graph', 'table', or 'scalar') of a query or function definition.
    - 'graph': Returns whole graph entities (nodes, relationships, or paths) / subgraphs.
    - 'scalar': Returns single aggregate values or metrics without grouping (count, sum, avg, min, max).
    - 'table': Returns rows/columns of projected properties, attributes, or tabular datasets.
    """
    if isinstance(item_or_cypher, dict):
        returns_type = item_or_cypher.get("returns_type", [])
        if returns_type:
            return "graph"
        returns = item_or_cypher.get("returns", {})
        if returns:
            for r_name, r_spec in returns.items():
                t = r_spec.get("type", "") if isinstance(r_spec, dict) else str(r_spec)
                if t and t[0].isupper() and t not in ("String", "Integer", "Float", "Boolean", "Number", "List", "Dict", "Map"):
                    return "graph"
        cypher = (item_or_cypher.get("cypher", "") or item_or_cypher.get("definition_cypher", "")).strip()
    elif isinstance(item_or_cypher, str):
        cypher = item_or_cypher.strip()
    else:
        return "table"

    if not cypher:
        return "table"

    if cypher.upper().startswith("CALL "):
        return "graph"

    try:
        q = parse_cypher(cypher)
        if not q.return_items:
            return "table"

        # Check scalar aggregate: every return item is an aggregate function without non-aggregate grouping items
        is_all_agg = True
        for it in q.return_items:
            it_clean = re.sub(r"\s+AS\s+\w+", "", it, flags=re.IGNORECASE).strip().lower()
            if not any(it_clean.startswith(agg + "(") for agg in ("count", "sum", "avg", "min", "max")):
                is_all_agg = False
                break
        if is_all_agg:
            return "scalar"

        # Collect graph entity variable names (nodes, edges, paths)
        graph_vars = set(q.path_vars.keys())
        for path in q.paths:
            for elem in path:
                if isinstance(elem, (NodePattern, EdgePattern)) and elem.var:
                    graph_vars.add(elem.var)

        for it in q.return_items:
            it_clean = re.sub(r"\s+AS\s+\w+", "", it, flags=re.IGNORECASE).strip()
            if it_clean in graph_vars:
                return "graph"

        return "table"
    except Exception:
        return "table"

def get_output_type_icon(output_type: str) -> str:
    """Returns the visual icon corresponding to the derived output type."""
    ot = (output_type or "table").lower()
    if ot == "graph":
        return "🕸️"
    elif ot == "scalar":
        return "🔢"
    return "📊"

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
    def __init__(
        self,
        inverses_map: Optional[Dict[str, str]] = None,
        multi_macros: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ):
        self.inverses_map = inverses_map or {}
        self.multi_macros = multi_macros or {}
        self.node_var_count = 0
        self.edge_var_count = 0

    def _compile_multi_macro_cte(self, cte_name: str, rel_name: str, entries: List[Dict[str, Any]]) -> str:
        """Build a UNION CTE (source_id, target_id, relation) for a multi-pattern macro."""
        branches: List[str] = []
        for idx, entry in enumerate(entries):
            pat_str = (entry.get("pattern") or "").strip()
            if not pat_str:
                continue
            elems = parse_path_pattern(pat_str)
            node_pats = [e for e in elems if isinstance(e, NodePattern)]
            if len(node_pats) < 2:
                continue

            # Ensure every node has a non-empty variable name so RETURN can reference endpoints
            rebuilt_parts: List[str] = []
            anon_idx = 0
            node_vars: List[str] = []
            for el in elems:
                if isinstance(el, NodePattern):
                    v = el.var or f"_mm{idx}_{anon_idx}"
                    if not el.var:
                        anon_idx += 1
                    node_vars.append(v)
                    lbl = f":{el.label}" if el.label else ""
                    props = ""
                    if el.props:
                        props = " {" + ", ".join(
                            f"{k}: {repr(val) if isinstance(val, str) else val}"
                            for k, val in el.props.items()
                        ) + "}"
                    rebuilt_parts.append(f"({v}{lbl}{props})")
                elif isinstance(el, EdgePattern):
                    r = f":{el.relation}" if el.relation else ""
                    v = el.var or ""
                    body = f"[{v}{r}]" if (v or r) else ""
                    if el.direction == "->":
                        rebuilt_parts.append(f"-{body}->")
                    elif el.direction == "<-":
                        rebuilt_parts.append(f"<-{body}-")
                    else:
                        rebuilt_parts.append(f"-{body}-")
            norm_pat = "".join(rebuilt_parts)
            first_v, last_v = node_vars[0], node_vars[-1]

            # Prevent 2-hop self-bounces like (p)-[:child_of]->(gp)<-[:child_of]-(au) matching p == au
            ineq_conds: List[str] = []
            if first_v != last_v:
                ineq_conds.append(f"{first_v}.id <> {last_v}.id")
            for k in range(len(node_vars) - 2):
                e_left = elems[2 * k + 1]
                e_right = elems[2 * k + 3]
                if isinstance(e_left, EdgePattern) and isinstance(e_right, EdgePattern):
                    if e_left.relation == e_right.relation and e_left.direction != e_right.direction:
                        v_a, v_b = node_vars[k], node_vars[k + 2]
                        if v_a != v_b:
                            cond = f"{v_a}.id <> {v_b}.id"
                            if cond not in ineq_conds:
                                ineq_conds.append(cond)
            where_clause = f" WHERE {' AND '.join(ineq_conds)}" if ineq_conds else ""

            sub_inverses = {} if "parent_of" in norm_pat else self.inverses_map
            sub_ast = parse_cypher(
                f"MATCH {norm_pat}{where_clause} RETURN {first_v}.id AS source_id, {last_v}.id AS target_id, '{rel_name}' AS relation"
            )
            sub_sql, _ = CypherCompiler(inverses_map=sub_inverses).compile(sub_ast)
            branches.append(f"SELECT NULL AS id, source_id, target_id, relation FROM (\n{sub_sql.rstrip(';')}\n)")
            if entry.get("symmetric"):
                sym_ast = parse_cypher(
                    f"MATCH {norm_pat}{where_clause} RETURN {last_v}.id AS source_id, {first_v}.id AS target_id, '{rel_name}' AS relation"
                )
                sym_sql, _ = CypherCompiler(inverses_map=sub_inverses).compile(sym_ast)
                branches.append(f"SELECT NULL AS id, source_id, target_id, relation FROM (\n{sym_sql.rstrip(';')}\n)")

        if not branches:
            return f"{cte_name}(id, source_id, target_id, relation) AS (SELECT NULL, NULL, NULL, NULL WHERE 0)"
        return f"{cte_name}(id, source_id, target_id, relation) AS (\n" + "\nUNION\n".join(branches) + "\n)"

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
        joined_edges = set()
        known_vars = set(node_map.keys()) | set(edge_map.keys())
        self.optional_vars = set()
        optional_vars = self.optional_vars
        self.unwind_map: Dict[str, str] = {}
        self.unwind_kinds: Dict[str, str] = {}
        ctes = []

        # Start with the first node in the first path
        first_node = query.paths[0][0]
        from_clause = f"FROM nodes AS n_{first_node.var}"
        joined_nodes.add(first_node.var)

        for p_idx, path in enumerate(query.paths):
            is_optional = p_idx in query.optional_path_indices
            join_prefix = "LEFT JOIN " if is_optional else "JOIN "
            pending_conds = []
            if is_optional and p_idx in query.path_where_clauses:
                pending_conds = split_top_level_and(query.path_where_clauses[p_idx])

            def check_and_extract_conds(current_var: str, force_remaining: bool = False) -> List[str]:
                if not pending_conds:
                    return []
                available = joined_nodes | joined_edges | {current_var}
                matched = []
                remaining = []
                for cond in pending_conds:
                    cond_vars = set(re.findall(r"\b([a-zA-Z_]\w*)\b", cond)) & known_vars
                    if force_remaining or cond_vars.issubset(available):
                        matched.append(cond)
                    else:
                        remaining.append(cond)
                pending_conds[:] = remaining
                res = []
                for cond in matched:
                    trans = self._translate_where(cond, node_map, edge_map, self.unwind_map)
                    if trans:
                        res.append(f"({trans})")
                return res

            # path is [Node, Edge, Node, Edge, Node, ...]
            # If path has only 1 node, it is handled by from_clause or cross-join
            if len(path) == 1:
                single_n = path[0]
                if single_n.var not in joined_nodes:
                    if is_optional:
                        on_conds = ["1=1"]
                        if single_n.label:
                            on_conds.append(f"n_{single_n.var}.type = '{single_n.label}'")
                        for prop_k, prop_v in single_n.props.items():
                            on_conds.append(f"{self._format_node_prop(single_n.var, prop_k)} = {self._format_literal(prop_v)}")
                        on_conds.extend(check_and_extract_conds(single_n.var, force_remaining=True))
                        join_clauses.append(f"LEFT JOIN nodes AS n_{single_n.var} ON {' AND '.join(on_conds)}")
                        optional_vars.add(single_n.var)
                    else:
                        join_clauses.append(f"JOIN nodes AS n_{single_n.var}")
                    joined_nodes.add(single_n.var)
                continue

            # If a 1-hop path has its target already joined but its source not joined,
            # reorient the path so traversal starts from the already joined anchor.
            if len(path) == 3:
                n1, e, n2 = path
                if isinstance(n1, NodePattern) and isinstance(n2, NodePattern) and isinstance(e, EdgePattern):
                    if n1.var not in joined_nodes and n2.var in joined_nodes:
                        flipped_dir = "<-" if e.direction == "->" else ("->" if e.direction == "<-" else "-")
                        new_e = EdgePattern(
                            var=e.var,
                            relation=e.relation,
                            direction=flipped_dir,
                            props=e.props,
                            is_var_length=e.is_var_length,
                            min_hops=e.min_hops,
                            max_hops=e.max_hops,
                            is_shortest=e.is_shortest,
                        )
                        path = [n2, new_e, n1]

            for i in range(1, len(path), 2):
                curr_node: NodePattern = path[i - 1]
                edge: EdgePattern = path[i]
                next_node: NodePattern = path[i + 1]
                is_last_hop = (i == len(path) - 2)

                # Check if curr_node is joined
                if curr_node.var not in joined_nodes:
                    if is_optional:
                        on_conds = ["1=1"]
                        if curr_node.label:
                            on_conds.append(f"n_{curr_node.var}.type = '{curr_node.label}'")
                        join_clauses.append(f"LEFT JOIN nodes AS n_{curr_node.var} ON {' AND '.join(on_conds)}")
                        optional_vars.add(curr_node.var)
                    else:
                        join_clauses.append(f"JOIN nodes AS n_{curr_node.var}")
                    joined_nodes.add(curr_node.var)

                edge_rel = edge.relation
                edge_dir = edge.direction

                # Check for inverse relation alias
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

                    if is_optional:
                        optional_vars.add(edge.var)

                    if next_node.var in joined_nodes:
                        cte_conds = [
                            f"vp_{edge.var}.start_id = n_{curr_node.var}.id",
                            f"vp_{edge.var}.end_id = n_{next_node.var}.id",
                            f"vp_{edge.var}.depth >= {edge.min_hops}"
                        ]
                        if is_optional:
                            cte_conds.extend(check_and_extract_conds(edge.var, force_remaining=is_last_hop))
                        join_clauses.append(
                            f"{join_prefix}{target_cte} AS vp_{edge.var} ON {' AND '.join(cte_conds)}"
                        )
                        joined_edges.add(edge.var)
                    else:
                        cte_conds = [
                            f"vp_{edge.var}.start_id = n_{curr_node.var}.id",
                            f"vp_{edge.var}.depth >= {edge.min_hops}"
                        ]
                        if is_optional:
                            cte_conds.extend(check_and_extract_conds(edge.var, force_remaining=False))
                        join_clauses.append(
                            f"{join_prefix}{target_cte} AS vp_{edge.var} ON {' AND '.join(cte_conds)}"
                        )
                        joined_edges.add(edge.var)
                        node_on_conds = [f"n_{next_node.var}.id = vp_{edge.var}.end_id"]
                        if is_optional:
                            if next_node.label:
                                node_on_conds.append(f"n_{next_node.var}.type = '{next_node.label}'")
                            for prop_k, prop_v in next_node.props.items():
                                node_on_conds.append(f"{self._format_node_prop(next_node.var, prop_k)} = {self._format_literal(prop_v)}")
                            node_on_conds.extend(check_and_extract_conds(next_node.var, force_remaining=is_last_hop))
                            optional_vars.add(next_node.var)
                        join_clauses.append(
                            f"{join_prefix}nodes AS n_{next_node.var} ON {' AND '.join(node_on_conds)}"
                        )
                        joined_nodes.add(next_node.var)
                else:
                    if is_optional:
                        optional_vars.add(edge.var)
                    # Edge join conditions
                    edge_conds = []
                    if edge_dir == "->":
                        edge_conds.append(f"e_{edge.var}.source_id = n_{curr_node.var}.id")
                        if not is_optional or next_node.var in joined_nodes:
                            edge_conds.append(f"e_{edge.var}.target_id = n_{next_node.var}.id")
                    elif edge_dir == "<-":
                        edge_conds.append(f"e_{edge.var}.target_id = n_{curr_node.var}.id")
                        if not is_optional or next_node.var in joined_nodes:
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

                    if is_optional:
                        for prop_k, prop_v in edge.props.items():
                            edge_conds.append(f"{self._format_edge_prop(edge.var, prop_k, edge)} = {self._format_literal(prop_v)}")
                        if next_node.var in joined_nodes:
                            edge_conds.extend(check_and_extract_conds(edge.var, force_remaining=is_last_hop))
                        else:
                            edge_conds.extend(check_and_extract_conds(edge.var, force_remaining=False))

                    # Join edge table (or multi-pattern macro CTE)
                    edge_table = "edges"
                    if edge_rel and "|" not in edge_rel and edge_rel in self.multi_macros:
                        macro_cte_name = f"_macro_{edge.var}"
                        ctes.append(self._compile_multi_macro_cte(macro_cte_name, edge_rel, self.multi_macros[edge_rel]))
                        edge_table = macro_cte_name

                    join_clauses.append(f"{join_prefix}{edge_table} AS e_{edge.var} ON {' AND '.join(edge_conds)}")
                    joined_edges.add(edge.var)

                    # Join next node table if not yet joined
                    if next_node.var not in joined_nodes:
                        node_on_conds = []
                        if edge_dir == "->":
                            node_on_conds.append(f"n_{next_node.var}.id = e_{edge.var}.target_id")
                        elif edge_dir == "<-":
                            node_on_conds.append(f"n_{next_node.var}.id = e_{edge.var}.source_id")
                        else: # undirected '-'
                            node_on_conds.append(f"n_{next_node.var}.id = (CASE WHEN e_{edge.var}.source_id = n_{curr_node.var}.id THEN e_{edge.var}.target_id ELSE e_{edge.var}.source_id END)")

                        if is_optional:
                            if next_node.label:
                                node_on_conds.append(f"n_{next_node.var}.type = '{next_node.label}'")
                            for prop_k, prop_v in next_node.props.items():
                                node_on_conds.append(f"{self._format_node_prop(next_node.var, prop_k)} = {self._format_literal(prop_v)}")
                            node_on_conds.extend(check_and_extract_conds(next_node.var, force_remaining=is_last_hop))
                            optional_vars.add(next_node.var)

                        join_clauses.append(f"{join_prefix}nodes AS n_{next_node.var} ON {' AND '.join(node_on_conds)}")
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
            if var in optional_vars:
                continue
            if node.label:
                where_conds.append(f"n_{var}.type = '{node.label}'")
            for prop_k, prop_v in node.props.items():
                where_conds.append(f"{self._format_node_prop(var, prop_k)} = {self._format_literal(prop_v)}")

        # Inline edge properties
        for var, edge in edge_map.items():
            if var in optional_vars:
                continue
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
        self.path_var_map = path_var_map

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

            # Check for path helper expressions like nodes(p), relationships(p), [n in nodes(p) | ...], [r in relationships(p) | ...]
            m_nodes = re.match(r"^\[\s*([a-zA-Z_]\w*)\s+IN\s+nodes\s*\(\s*([a-zA-Z_]\w*)\s*\)\s*\|\s*\1\.(?:name|id)\s*\]$", expr, re.IGNORECASE)
            if not m_nodes:
                m_nodes = re.match(r"^nodes\s*\(\s*([a-zA-Z_]\w*)\s*\)$", expr, re.IGNORECASE)
            if m_nodes:
                pv = m_nodes.group(2) if m_nodes.lastindex == 2 else m_nodes.group(1)
                e_var = path_var_map.get(pv) or (pv if pv in edge_map else None)
                if e_var and e_var in edge_map:
                    edge = edge_map[e_var]
                    if edge.is_var_length:
                        select_exprs.append(f"vp_{e_var}.depth AS \"{alias}.__depth\"")
                        select_exprs.append(f"vp_{e_var}.path_nodes AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"vp_{e_var}.path_edges AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_property", "prop": "nodes", "var": e_var, "alias": alias})
                    else:
                        select_exprs.append(f"1 AS \"{alias}.__depth\"")
                        select_exprs.append(f"',' || e_{e_var}.source_id || ',' || e_{e_var}.target_id || ',' AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"',' || e_{e_var}.id || ',' AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_property", "prop": "nodes", "var": e_var, "alias": alias})
                    continue

            m_rels = re.match(r"^\[\s*([a-zA-Z_]\w*)\s+IN\s+relationships\s*\(\s*([a-zA-Z_]\w*)\s*\)\s*\|\s*type\s*\(\s*\1\s*\)\s*\]$", expr, re.IGNORECASE)
            if not m_rels:
                m_rels = re.match(r"^relationships\s*\(\s*([a-zA-Z_]\w*)\s*\)$", expr, re.IGNORECASE)
            if m_rels:
                pv = m_rels.group(2) if m_rels.lastindex == 2 else m_rels.group(1)
                e_var = path_var_map.get(pv) or (pv if pv in edge_map else None)
                if e_var and e_var in edge_map:
                    edge = edge_map[e_var]
                    if edge.is_var_length:
                        select_exprs.append(f"vp_{e_var}.depth AS \"{alias}.__depth\"")
                        select_exprs.append(f"vp_{e_var}.path_nodes AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"vp_{e_var}.path_edges AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_property", "prop": "relationships", "var": e_var, "alias": alias})
                    else:
                        select_exprs.append(f"1 AS \"{alias}.__depth\"")
                        select_exprs.append(f"',' || e_{e_var}.source_id || ',' || e_{e_var}.target_id || ',' AS \"{alias}.__path_nodes\"")
                        select_exprs.append(f"',' || e_{e_var}.id || ',' AS \"{alias}.__path_edges\"")
                        return_meta.append({"type": "path_property", "prop": "relationships", "var": e_var, "alias": alias})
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

        # Check if any select expression contains an aggregation function
        agg_pattern = re.compile(r"\b(json_group_array|count|sum|avg|min|max|total|group_concat)\s*\(", re.IGNORECASE)
        has_aggregates = any(agg_pattern.search(expr) for expr in select_exprs)

        group_by_clause = ""
        if has_aggregates:
            group_keys = []
            for item in query.return_items:
                as_parts = re.split(r"\s+AS\s+", item, flags=re.IGNORECASE)
                raw_expr = as_parts[0].strip()
                if not agg_pattern.search(raw_expr) and not re.search(r"\bcollect\s*\(", raw_expr, re.IGNORECASE):
                    sql_k = self._translate_expr(raw_expr, node_map, edge_map, unwind_map)
                    group_keys.append(sql_k)
            if group_keys:
                group_by_clause = "GROUP BY " + ", ".join(dict.fromkeys(group_keys))

        # Also add hidden helper columns for tracking all matched nodes & edges on canvas
        for var in node_map:
            if has_aggregates:
                select_exprs.append(f"group_concat(DISTINCT n_{var}.id) AS \"__nid_{var}\"")
            else:
                select_exprs.append(f"n_{var}.id AS \"__nid_{var}\"")
        for var, edge in edge_map.items():
            if edge.is_var_length:
                select_exprs.append(f"vp_{var}.path_nodes AS \"__path_nodes_{var}\"")
                select_exprs.append(f"vp_{var}.path_edges AS \"__path_edges_{var}\"")
            else:
                if has_aggregates:
                    select_exprs.append(f"group_concat(DISTINCT e_{var}.id) AS \"__eid_{var}\"")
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
        if group_by_clause:
            sql_parts.append(group_by_clause)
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
        elif prop == "identity_id":
            return f"n_{var}.identity_id"
        elif prop in ("identity", "stream_id"):
            return f"COALESCE((SELECT identifier FROM identities WHERE id = n_{var}.identity_id), json_extract(n_{var}.properties, '$.stream_id'))"
        elif prop in ("number", "phone"):
            return f"COALESCE(json_extract(n_{var}.properties, '$.line_number'), json_extract(n_{var}.properties, '$.e164'), json_extract(n_{var}.properties, '$.number'), json_extract(n_{var}.properties, '$.phone'))"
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
        elif prop == "identity_id":
            return f"e_{var}.identity_id"
        elif prop in ("identity", "stream_id"):
            return f"COALESCE((SELECT identifier FROM identities WHERE id = e_{var}.identity_id), json_extract(e_{var}.properties, '$.stream_id'))"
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
        # Replace labels(var) -> json_array(n_var.type)
        expr = re.sub(r"\blabels\s*\(\s*([a-zA-Z_]\w*)\s*\)", lambda m: f"json_array(n_{m.group(1)}.type)" if m.group(1) in node_map else m.group(0), expr, flags=re.IGNORECASE)
        # Replace properties(var) -> n_var.properties or e_var.properties
        expr = re.sub(r"\bproperties\s*\(\s*([a-zA-Z_]\w*)\s*\)", lambda m: f"n_{m.group(1)}.properties" if m.group(1) in node_map else (f"e_{m.group(1)}.properties" if m.group(1) in edge_map else m.group(0)), expr, flags=re.IGNORECASE)
        # Replace length(r) or length(p) -> vp_r.depth
        def repl_length(m):
            v = m.group(1)
            e_var = None
            if hasattr(self, "path_var_map") and v in self.path_var_map:
                e_var = self.path_var_map[v]
            elif v in edge_map:
                e_var = v
            if e_var and e_var in edge_map and edge_map[e_var].is_var_length:
                return f"vp_{e_var}.depth"
            return m.group(0)
        expr = re.sub(r"\blength\s*\(\s*([a-zA-Z_]\w*)\s*\)", repl_length, expr, flags=re.IGNORECASE)

        # Replace collect(...) with json_group_array(...) FILTER (WHERE ... IS NOT NULL)
        c_idx = 0
        while True:
            m = re.search(r"\bcollect\s*\(", expr[c_idx:], re.IGNORECASE)
            if not m:
                break
            start = c_idx + m.start()
            arg_start = c_idx + m.end()
            depth = 1
            pos = arg_start
            while pos < len(expr) and depth > 0:
                if expr[pos] == "(":
                    depth += 1
                elif expr[pos] == ")":
                    depth -= 1
                pos += 1
            if depth != 0:
                break
            arg_str = expr[arg_start:pos-1].strip()
            is_distinct = False
            m_dist = re.match(r"^DISTINCT\s+", arg_str, re.IGNORECASE)
            if m_dist:
                is_distinct = True
                arg_str = arg_str[m_dist.end():].strip()
            trans_inner = self._translate_expr(arg_str, node_map, edge_map, unwind_map)
            dist_kw = "DISTINCT " if is_distinct else ""
            replacement = f"json_group_array({dist_kw}{trans_inner}) FILTER (WHERE {trans_inner} IS NOT NULL)"
            expr = expr[:start] + replacement + expr[pos:]
            c_idx = start + len(replacement)

        expr = re.sub(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\b", repl, expr)

        # 3. Replace standalone unwound variable references (e.g. WHERE prop != 'stream_id')
        for alias, tbl in u_map.items():
            col = "key" if u_kinds.get(alias) == "keys" else "value"
            expr = re.sub(r"(?<![a-zA-Z0-9_\.])\b" + re.escape(alias) + r"\b(?![a-zA-Z0-9_\[\.])", f"{tbl}.{col}", expr)

        # 4. Replace standalone node and edge variable references (e.g. WHERE n IS NULL or WHERE r IS NOT NULL)
        for var in node_map:
            expr = re.sub(r"(?<![a-zA-Z0-9_\.])\b" + re.escape(var) + r"\b(?![a-zA-Z0-9_\[\.])", f"n_{var}.id", expr)
        for var in edge_map:
            expr = re.sub(r"(?<![a-zA-Z0-9_\.])\b" + re.escape(var) + r"\b(?![a-zA-Z0-9_\[\.])", f"e_{var}.id", expr)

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

        # Convert Cypher string literals ('...' or "...") to SQLite format (single quotes, doubled apostrophes)
        pattern_str_lit = r"('(?:\\.|''|[^'\\])*'|\"(?:\\.|[^\"\\])*\")"
        def repl_str_lit(m):
            token = m.group(0)
            if token.startswith("'"):
                inner = token[1:-1].replace(r"\'", "'").replace("''", "'").replace(r"\\", "\\")
            else:
                inner = token[1:-1].replace(r'\"', '"').replace(r"\\", "\\")
            return "'" + inner.replace("'", "''") + "'"
        s = re.sub(pattern_str_lit, repl_str_lit, s)

        # Translate Cypher toLower() and toUpper() to SQLite lower() and upper()
        s = re.sub(r"\btoLower\s*\(", "lower(", s, flags=re.IGNORECASE)
        s = re.sub(r"\btoUpper\s*\(", "upper(", s, flags=re.IGNORECASE)

        # Replace functional contains(a, b), startsWith(a, b), endsWith(a, b)
        def repl_func_contains(match):
            arg1 = match.group(1).strip()
            arg2 = match.group(2).strip()
            return f"({arg1} LIKE ('%' || {arg2} || '%'))"
        s = re.sub(r"\bcontains\s*\(\s*([^,]+?)\s*,\s*([^)]+?)\s*\)", repl_func_contains, s, flags=re.IGNORECASE)

        def repl_func_startswith(match):
            arg1 = match.group(1).strip()
            arg2 = match.group(2).strip()
            return f"({arg1} LIKE ({arg2} || '%'))"
        s = re.sub(r"\bstartsWith\s*\(\s*([^,]+?)\s*,\s*([^)]+?)\s*\)", repl_func_startswith, s, flags=re.IGNORECASE)

        def repl_func_endswith(match):
            arg1 = match.group(1).strip()
            arg2 = match.group(2).strip()
            return f"({arg1} LIKE ('%' || {arg2}))"
        s = re.sub(r"\bendsWith\s*\(\s*([^,]+?)\s*,\s*([^)]+?)\s*\)", repl_func_endswith, s, flags=re.IGNORECASE)

        # Replace CONTAINS: a.b CONTAINS 'foo' or toLower(a.b) CONTAINS 'foo'
        def repl_contains(match):
            left = match.group(1).strip()
            right = match.group(2).strip()
            return f"{left} LIKE ('%' || {right} || '%')"
        s = re.sub(r"((?:[a-zA-Z_]\w*\s*\([^)]*\)|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?))\s+CONTAINS\s+('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?)", repl_contains, s, flags=re.IGNORECASE)

        # Replace STARTS WITH
        def repl_starts(match):
            left = match.group(1).strip()
            right = match.group(2).strip()
            return f"{left} LIKE ({right} || '%')"
        s = re.sub(r"((?:[a-zA-Z_]\w*\s*\([^)]*\)|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?))\s+STARTS\s+WITH\s+('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?)", repl_starts, s, flags=re.IGNORECASE)

        # Replace ENDS WITH
        def repl_ends(match):
            left = match.group(1).strip()
            right = match.group(2).strip()
            return f"{left} LIKE ('%' || {right})"
        s = re.sub(r"((?:[a-zA-Z_]\w*\s*\([^)]*\)|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?))\s+ENDS\s+WITH\s+('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)?)", repl_ends, s, flags=re.IGNORECASE)

        # Replace openCypher regex match operator =~ with SQLite REGEXP
        s = re.sub(r"\s*=~\s*", " REGEXP ", s)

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

def calendar_upcoming_handler(conn: sqlite3.Connection, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Expands one-off and recurring calendar events over a forward time window from today."""
    days = int(params.get("days", 7))
    today = date.today()
    window_start = datetime.combine(today, datetime.min.time())
    window_end = datetime.combine(today + timedelta(days=days), datetime.max.time())

    sql_events = "SELECT id, name, type, properties FROM nodes WHERE type = 'CalendarEvent'"
    conn.row_factory = sqlite3.Row
    events = conn.execute(sql_events).fetchall()

    sql_rel = """
    SELECT e1.source_id as event_id, e1.target_id as rule_id,
           r.name as rule_name, r.properties as rule_props,
           cad.type as cad_type, cad.name as cad_name, cad.properties as cad_props
    FROM edges e1
    JOIN nodes r ON e1.target_id = r.id
    LEFT JOIN edges e2 ON e2.source_id = r.id AND e2.relation = 'every'
    LEFT JOIN nodes cad ON e2.target_id = cad.id
    WHERE e1.relation IN ('repeats_with', 'has_recurrence', 'recurrence') AND r.type = 'RecurrenceRule'
    """
    rel_rows = conn.execute(sql_rel).fetchall()

    freq_map = {
        "YEARLY": rrule.YEARLY,
        "MONTHLY": rrule.MONTHLY,
        "WEEKLY": rrule.WEEKLY,
        "DAILY": rrule.DAILY,
        "HOURLY": rrule.HOURLY,
    }
    unit_to_freq = {
        "day": rrule.DAILY,
        "days": rrule.DAILY,
        "week": rrule.WEEKLY,
        "weeks": rrule.WEEKLY,
        "month": rrule.MONTHLY,
        "months": rrule.MONTHLY,
        "year": rrule.YEARLY,
        "years": rrule.YEARLY,
    }
    weekday_map = {
        "MO": rrule.MO,
        "TU": rrule.TU,
        "WE": rrule.WE,
        "TH": rrule.TH,
        "FR": rrule.FR,
        "SA": rrule.SA,
        "SU": rrule.SU,
    }
    day_name_to_weekday = {
        "monday": rrule.MO,
        "tuesday": rrule.TU,
        "wednesday": rrule.WE,
        "thursday": rrule.TH,
        "friday": rrule.FR,
        "saturday": rrule.SA,
        "sunday": rrule.SU,
    }

    event_to_rules: Dict[str, List[Dict[str, Any]]] = {}
    for r in rel_rows:
        rp = json.loads(r["rule_props"] or "{}")
        cad_props = json.loads(r["cad_props"] or "{}") if r["cad_props"] else {}
        cad_type = r["cad_type"]
        cad_name = r["cad_name"] or ""

        freq = None
        interval = 1
        byweekday = None

        if "frequency" in rp:
            freq_name = str(rp["frequency"]).upper()
            freq = freq_map.get(freq_name)
            interval = int(rp.get("interval") or 1)
            byday_raw = rp.get("by_day") or rp.get("byday")
            if byday_raw:
                if isinstance(byday_raw, str):
                    byday_tokens = [t.strip().upper() for t in byday_raw.split(",") if t.strip()]
                elif isinstance(byday_raw, list):
                    byday_tokens = [str(t).strip().upper() for t in byday_raw]
                else:
                    byday_tokens = []
                byweekday = [weekday_map[t[:2]] for t in byday_tokens if t[:2] in weekday_map]
        elif cad_type == "TimeInterval":
            interval = int(cad_props.get("amount") or 1)
            u = str(cad_props.get("unit") or "").lower()
            freq = unit_to_freq.get(u, rrule.WEEKLY)
        elif cad_type == "WeekdayRecurrence":
            freq = rrule.WEEKLY
            interval = 1
            tokens = [t.strip().lower() for t in cad_name.split(",") if t.strip()]
            byweekday = [day_name_to_weekday[t] for t in tokens if t in day_name_to_weekday]

        event_to_rules.setdefault(r["event_id"], []).append({
            "freq": freq,
            "interval": interval,
            "byweekday": byweekday,
            "until": rp.get("until"),
            "count": rp.get("count"),
        })

    def parse_dt(val: str) -> Optional[datetime]:
        if not val:
            return None
        val = str(val).strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(val, fmt)
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            return None

    results = []
    for ev in events:
        props = json.loads(ev["properties"] or "{}")
        start_str = props.get("start_date") or props.get("start_time")
        start_dt = parse_dt(start_str)
        rules = event_to_rules.get(ev["id"], [])
        ev_node = {
            "id": ev["id"],
            "type": ev["type"],
            "name": ev["name"] or props.get("title", ev["id"]),
            "properties": props,
        }
        if not rules:
            if start_dt and window_start <= start_dt <= window_end:
                results.append({
                    "event": ev_node,
                    "start_time": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                })
        else:
            for rspec in rules:
                if not rspec["freq"] or not start_dt:
                    continue
                kwargs = {
                    "freq": rspec["freq"],
                    "dtstart": start_dt,
                    "interval": rspec["interval"],
                }
                until_dt = parse_dt(rspec.get("until"))
                if until_dt:
                    kwargs["until"] = until_dt
                if rspec.get("count"):
                    kwargs["count"] = int(rspec["count"])
                if rspec.get("byweekday"):
                    kwargs["byweekday"] = rspec["byweekday"]

                try:
                    rule = rrule.rrule(**kwargs)
                    occurrences = rule.between(window_start, window_end, inc=True)
                    for occ in occurrences:
                        results.append({
                            "event": ev_node,
                            "start_time": occ.strftime("%Y-%m-%d %H:%M:%S"),
                        })
                except Exception:
                    pass

    results.sort(key=lambda x: x["start_time"])
    return results

def address_parse_handler(conn: sqlite3.Connection, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    from location_parser import geocode_address

    query = params.get("query")
    if not query:
        return []
    res = geocode_address(query)
    if not res:
        return [{
            "street": query,
            "district": None,
            "city": None,
            "state": None,
            "postal_code": None,
            "country": None,
            "place_name": None,
            "latitude": None,
            "longitude": None,
        }]
    return [{
        "street": res.get("street_line1"),
        "district": res.get("district"),
        "city": res.get("city"),
        "state": res.get("state"),
        "postal_code": res.get("postal_code"),
        "country": res.get("country"),
        "place_name": res.get("place_name"),
        "latitude": res.get("latitude"),
        "longitude": res.get("longitude"),
    }]

def address_ingest_handler(conn: sqlite3.Connection, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    from location_parser import ingest_location_to_graph

    query = params.get("query")
    if not query:
        return []
    attach_to = params.get("attach_to")
    if isinstance(attach_to, str) and attach_to.strip().lower() in ("none", "null", ""):
        attach_to = None
    stream_id = params.get("stream_id") or "stream_data_contacts_v1"
    if isinstance(stream_id, str) and stream_id.strip().lower() in ("none", "null", ""):
        stream_id = "stream_data_contacts_v1"
    res = ingest_location_to_graph(conn, query, attach_to_id=attach_to, stream_id=stream_id)
    return [{
        "address_id": res.get("address_id"),
        "place_id": res.get("place_id"),
        "district": res.get("district"),
        "nodes_created": res.get("nodes_added", 0),
        "edges_created": res.get("edges_added", 0),
    }]

def address_normalize_handler(conn: sqlite3.Connection, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    from location_parser import normalize_address_node, normalize_all_addresses

    addr_id = params.get("address_id")
    if isinstance(addr_id, str) and addr_id.strip().lower() in ("none", "null", ""):
        addr_id = None
    stream_id = params.get("stream_id") or "stream_data_contacts_v1"
    if isinstance(stream_id, str) and stream_id.strip().lower() in ("none", "null", ""):
        stream_id = "stream_data_contacts_v1"

    if not addr_id:
        res = normalize_all_addresses(conn, stream_id=stream_id)
        return [{
            "address_id": None,
            "street": None,
            "district": None,
            "city": None,
            "state": None,
            "postal_code": None,
            "country": None,
            "addresses_normalized": res.get("addresses_normalized", 0),
            "nodes_created": res.get("nodes_created", 0),
            "edges_created": res.get("edges_created", 0),
        }]
    else:
        res = normalize_address_node(conn, addr_id, stream_id=stream_id)
        if not res:
            return []

        target_id = res.get("address_id") or addr_id
        return [{
            "address_id": target_id,
            "street": res.get("street"),
            "district": res.get("district"),
            "city": res.get("city"),
            "state": res.get("state"),
            "postal_code": res.get("postal_code"),
            "country": res.get("country"),
            "addresses_normalized": 1,
            "nodes_created": res.get("nodes_added", 0),
            "edges_created": res.get("edges_added", 0),
        }]

PYTHON_QUERY_HANDLERS = {
    "calendar_upcoming": calendar_upcoming_handler,
    "address_parse": address_parse_handler,
    "address_ingest": address_ingest_handler,
    "address_normalize": address_normalize_handler,
}

CALL_PATTERN = re.compile(
    r"^\s*CALL\s+([a-zA-Z0-9_\.]+)(?:\s*\((.*?)\))?\s+YIELD\s+([a-zA-Z0-9_,\s\*]+?)(?=\s+(?:WHERE|MATCH|CREATE|MERGE|SET|DELETE|RETURN|WITH|ORDER\s+BY|LIMIT|SKIP)\b|$)(.*)$",
    re.IGNORECASE | re.DOTALL,
)

def parse_call_args(args_str: str, params_def: Dict[str, Any]) -> Dict[str, Any]:
    args_str = (args_str or "").strip()
    result = {}
    for p_name, p_spec in params_def.items():
        if isinstance(p_spec, dict) and "default" in p_spec:
            result[p_name] = p_spec["default"]

    if not args_str:
        return result

    tokens = []
    current = []
    in_quote = None
    for ch in args_str:
        if in_quote:
            current.append(ch)
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
                current.append(ch)
            elif ch == ",":
                tokens.append("".join(current).strip())
                current = []
            else:
                current.append(ch)
    if current:
        tokens.append("".join(current).strip())

    param_names = list(params_def.keys())
    for idx, token in enumerate(tokens):
        if not token:
            continue
        m_kw = re.match(r"^([a-zA-Z0-9_]+)\s*[:=]\s*(.*)$", token)
        if m_kw:
            k = m_kw.group(1).strip()
            v_raw = m_kw.group(2).strip()
            result[k] = parse_literal_value(v_raw)
        else:
            if idx < len(param_names):
                k = param_names[idx]
                result[k] = parse_literal_value(token)
    return result

def parse_literal_value(v_raw: str) -> Any:
    v_raw = v_raw.strip()
    if (v_raw.startswith("'") and v_raw.endswith("'")) or (v_raw.startswith('"') and v_raw.endswith('"')):
        inner = v_raw[1:-1]
        if inner.lower() in ("null", "none"):
            return None
        return inner
    if v_raw.lower() in ("null", "none"):
        return None
    if v_raw.lower() == "true":
        return True
    if v_raw.lower() == "false":
        return False
    try:
        if "." in v_raw:
            return float(v_raw)
        return int(v_raw)
    except ValueError:
        return v_raw

def extract_entity_property(val: Any, prop: Optional[str] = None) -> Any:
    if prop is None:
        return val
    if isinstance(val, dict):
        if prop == "id":
            return val.get("id")
        if prop == "type":
            return val.get("type")
        if prop == "name":
            return val.get("name")
        props = val.get("properties", {})
        if isinstance(props, dict) and prop in props:
            return props[prop]
        return val.get(prop)
    return getattr(val, prop, None)

def eval_row_expr(row: Dict[str, Any], expr: str) -> Any:
    expr = expr.strip()
    expr = re.sub(r"^\s*DISTINCT\s+", "", expr, flags=re.IGNORECASE).strip()
    if (expr.startswith("'") and expr.endswith("'")) or (expr.startswith('"') and expr.endswith('"')):
        return expr[1:-1]
    if expr.isdigit() or (expr.startswith("-") and expr[1:].isdigit()):
        return int(expr)
    try:
        return float(expr)
    except ValueError:
        pass
    if "." in expr:
        var, prop = expr.split(".", 1)
        var = var.strip()
        prop = prop.strip()
        if var in row:
            return extract_entity_property(row[var], prop)
        return None
    if expr in row:
        return row[expr]
    return expr

def split_top_level_logical(text: str, operator: str) -> List[str]:
    """Splits expression text by a logical operator ('AND' or 'OR') only at the top level
    outside of quotes, parentheses, brackets, and braces.
    """
    op = operator.upper()
    op_len = len(op)
    parts = []
    current = []
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0
    in_single_quote = False
    in_double_quote = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if (in_single_quote or in_double_quote) and ch == '\\':
            current.append(text[i:i+2])
            i += 2
            continue
        if in_single_quote and ch == "'" and i + 1 < n and text[i+1] == "'":
            current.append("''")
            i += 2
            continue
        if ch == "'" and not in_double_quote:
            in_single_quote = not in_single_quote
            current.append(ch)
            i += 1
        elif ch == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
            current.append(ch)
            i += 1
        elif in_single_quote or in_double_quote:
            current.append(ch)
            i += 1
        elif ch == '(':
            depth_paren += 1
            current.append(ch)
            i += 1
        elif ch == ')':
            depth_paren -= 1
            current.append(ch)
            i += 1
        elif ch == '[':
            depth_bracket += 1
            current.append(ch)
            i += 1
        elif ch == ']':
            depth_bracket -= 1
            current.append(ch)
            i += 1
        elif ch == '{':
            depth_brace += 1
            current.append(ch)
            i += 1
        elif ch == '}':
            depth_brace -= 1
            current.append(ch)
            i += 1
        elif (
            depth_paren == 0
            and depth_bracket == 0
            and depth_brace == 0
            and text[i : i + op_len].upper() == op
            and (i == 0 or text[i - 1].isspace())
            and (i + op_len == n or text[i + op_len].isspace())
        ):
            parts.append("".join(current).strip())
            current = []
            i += op_len
        else:
            current.append(ch)
            i += 1

    if current:
        parts.append("".join(current).strip())
    return [p for p in parts if p]

def evaluate_row_predicate(row: Dict[str, Any], predicate_str: str) -> bool:
    if not predicate_str or not predicate_str.strip():
        return True
    pred = predicate_str.strip()

    # Strip matching outer parentheses if whole expression is enclosed
    while pred.startswith("(") and pred.endswith(")"):
        depth = 0
        matches_outer = True
        for c in pred[:-1]:
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    matches_outer = False
                    break
        if matches_outer and depth == 1:
            pred = pred[1:-1].strip()
        else:
            break

    or_parts = split_top_level_logical(pred, "OR")
    if len(or_parts) > 1:
        return any(evaluate_row_predicate(row, sp) for sp in or_parts)

    and_parts = split_top_level_logical(pred, "AND")
    if len(and_parts) > 1:
        return all(evaluate_row_predicate(row, sp) for sp in and_parts)

    m_func_contains = re.match(r"^contains\s*\(\s*(.*?)\s*,\s*(.*?)\s*\)$", pred, re.IGNORECASE)
    if m_func_contains:
        left_val = str(eval_row_expr(row, m_func_contains.group(1).strip()) or "")
        right_val = str(parse_literal_value(m_func_contains.group(2).strip()) or "")
        return right_val.lower() in left_val.lower()

    m_contains = re.match(r"^(.*?)\s+CONTAINS\s+(.*)$", pred, re.IGNORECASE)
    if m_contains:
        left_val = str(eval_row_expr(row, m_contains.group(1)) or "")
        right_val = str(parse_literal_value(m_contains.group(2)) or "")
        return right_val.lower() in left_val.lower()

    m_starts = re.match(r"^(.*?)\s+STARTS\s+WITH\s+(.*)$", pred, re.IGNORECASE)
    if m_starts:
        left_val = str(eval_row_expr(row, m_starts.group(1)) or "")
        right_val = str(parse_literal_value(m_starts.group(2)) or "")
        return left_val.lower().startswith(right_val.lower())

    m_ends = re.match(r"^(.*?)\s+ENDS\s+WITH\s+(.*)$", pred, re.IGNORECASE)
    if m_ends:
        left_val = str(eval_row_expr(row, m_ends.group(1)) or "")
        right_val = str(parse_literal_value(m_ends.group(2)) or "")
        return left_val.lower().endswith(right_val.lower())

    m_regex = re.match(r"^(.*?)\s*=~\s*(.*)$", pred)
    if m_regex:
        left_val = str(eval_row_expr(row, m_regex.group(1).strip()) or "")
        raw_pat = parse_literal_value(m_regex.group(2).strip()) or m_regex.group(2).strip().strip("'\"")
        try:
            return bool(re.search(str(raw_pat), left_val))
        except Exception:
            return False

    m_is_not_null = re.match(r"^(.*?)\s+IS\s+NOT\s+NULL$", pred, re.IGNORECASE)
    if m_is_not_null:
        val = eval_row_expr(row, m_is_not_null.group(1).strip())
        return val is not None and val != ""

    m_is_null = re.match(r"^(.*?)\s+IS\s+NULL$", pred, re.IGNORECASE)
    if m_is_null:
        val = eval_row_expr(row, m_is_null.group(1).strip())
        return val is None or val == ""

    ops = [
        ("<=", lambda a, b: a <= b),
        (">=", lambda a, b: a >= b),
        ("<>", lambda a, b: a != b),
        ("!=", lambda a, b: a != b),
        ("=", lambda a, b: a == b),
        ("<", lambda a, b: a < b),
        (">", lambda a, b: a > b),
    ]
    for op_sym, op_fn in ops:
        pattern = rf"^(.*?)\s*{re.escape(op_sym)}\s*(.*)$"
        m = re.match(pattern, pred)
        if m:
            left_val = eval_row_expr(row, m.group(1))
            right_val = eval_row_expr(row, m.group(2))
            try:
                if isinstance(left_val, (int, float)) and isinstance(right_val, (int, float)):
                    return op_fn(left_val, right_val)
                elif isinstance(left_val, (int, float)) and isinstance(right_val, str):
                    return op_fn(left_val, float(right_val) if "." in right_val else int(right_val))
                elif isinstance(right_val, (int, float)) and isinstance(left_val, str):
                    return op_fn(float(left_val) if "." in left_val else int(left_val), right_val)
                else:
                    return op_fn(str(left_val), str(right_val))
            except Exception:
                return False

    return True

def project_row(row: Dict[str, Any], return_clause: str) -> Tuple[List[str], Dict[str, Any]]:
    tokens = split_top_level_commas(return_clause)
    out_cols = []
    out_dict = {}
    for tok in tokens:
        tok = tok.strip()
        tok = re.sub(r"^\s*DISTINCT\s+", "", tok, flags=re.IGNORECASE).strip()
        m_as = re.match(r"^(.*?)\s+AS\s+([a-zA-Z0-9_]+)$", tok, re.IGNORECASE)
        if m_as:
            expr = m_as.group(1).strip()
            alias = m_as.group(2).strip()
        else:
            expr = tok
            alias = tok
        val = eval_row_expr(row, expr)
        out_cols.append(alias)
        out_dict[alias] = val
    return out_cols, out_dict

BUILTIN_PROCEDURES = {
    "address.parse": {
        "id": "func_address_parse",
        "name": "address.parse",
        "implementation_type": "python",
        "python_handler": "address_parse",
        "params": {"query": {"type": "string"}},
        "returns": {
            "street": {"type": "string"},
            "city": {"type": "string"},
            "state": {"type": "string"},
            "postal_code": {"type": "string"},
            "country": {"type": "string"},
            "place_name": {"type": "string"},
            "latitude": {"type": "float"},
            "longitude": {"type": "float"},
        },
    },
    "address.ingest": {
        "id": "func_address_ingest",
        "name": "address.ingest",
        "implementation_type": "python",
        "python_handler": "address_ingest",
        "params": {
            "query": {"type": "string"},
            "attach_to": {"type": "string", "default": None},
            "stream_id": {"type": "string", "default": "stream_data_contacts_v1"},
        },
        "returns": {
            "address_id": {"type": "string"},
            "place_id": {"type": "string"},
            "nodes_created": {"type": "integer"},
            "edges_created": {"type": "integer"},
        },
    },
    "address.normalize": {
        "id": "func_address_normalize",
        "name": "address.normalize",
        "implementation_type": "python",
        "python_handler": "address_normalize",
        "params": {
            "address_id": {"type": "string", "default": None},
            "stream_id": {"type": "string", "default": "stream_data_contacts_v1"},
        },
        "returns": {
            "address_id": {"type": "string"},
            "street": {"type": "string"},
            "city": {"type": "string"},
            "state": {"type": "string"},
            "postal_code": {"type": "string"},
            "country": {"type": "string"},
            "addresses_normalized": {"type": "integer"},
            "nodes_created": {"type": "integer"},
            "edges_created": {"type": "integer"},
        },
    },
}

def resolve_query_function(conn: sqlite3.Connection, name_or_id: str, function_resolver=None) -> Optional[Dict[str, Any]]:
    if function_resolver:
        try:
            f = function_resolver(name_or_id)
            if f:
                return f
        except Exception:
            pass
    row = conn.execute(
        "SELECT id, name, properties FROM nodes WHERE type = 'QueryFunction' AND (name = ? OR id = ? OR lower(name) = lower(?)) LIMIT 1;",
        (name_or_id, name_or_id, name_or_id)
    ).fetchone()
    if not row:
        return BUILTIN_PROCEDURES.get(name_or_id)
    props = json.loads(row["properties"] or "{}")
    return {
        "id": row["id"],
        "name": row["name"] or props.get("name", ""),
        "description": props.get("description", ""),
        "implementation_type": props.get("implementation_type", "cypher"),
        "cypher": props.get("cypher", ""),
        "python_handler": props.get("python_handler", ""),
        "params": props.get("params", {}),
        "returns": props.get("returns", {}),
    }

def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"[^\w\s-]", "", norm).strip().lower()
    slug = re.sub(r"[-\s]+", "_", clean)
    return slug or "unnamed"

def eval_write_expr(expr: Any, scope: Dict[str, Any]) -> Any:
    if not isinstance(expr, str):
        return expr
    expr_str = expr.strip()
    if expr_str.startswith("'") and expr_str.endswith("'"):
        return expr_str[1:-1].replace(r"\'", "'").replace("''", "'").replace(r"\\", "\\")
    if expr_str.startswith('"') and expr_str.endswith('"'):
        return expr_str[1:-1].replace(r'\"', '"').replace(r"\\", "\\")
    if expr_str.lower() == "true":
        return True
    if expr_str.lower() == "false":
        return False
    if expr_str.lower() == "null":
        return None
    if re.match(r"^-?\d+$", expr_str):
        return int(expr_str)
    if re.match(r"^-?\d+\.\d+$", expr_str):
        return float(expr_str)
    if "." in expr_str:
        parts = expr_str.split(".", 1)
        var_name, prop_name = parts[0].strip(), parts[1].strip()
        if var_name in scope:
            ent = scope[var_name]
            if isinstance(ent, dict):
                props = ent.get("properties", {})
                if isinstance(props, dict) and prop_name in props:
                    return props[prop_name]
                return ent.get(prop_name)
    if expr_str in scope:
        ent = scope[expr_str]
        if isinstance(ent, dict) and "id" in ent:
            return ent["id"]
        return ent
    return expr_str

def execute_cypher_write(
    conn: sqlite3.Connection,
    ast: CypherQuery,
    expanded_cypher: str,
    start_time: float,
    initial_rows: Optional[List[Dict[str, Any]]] = None,
    inverses_map: Optional[Dict[str, str]] = None,
    path_summaries: Optional[List[Dict[str, Any]]] = None,
    function_resolver=None,
) -> CypherResult:
    """
    Executes openCypher write operations (CREATE, MERGE, SET, DETACH DELETE, DELETE)
    against the SQLite nodes and edges tables.
    """
    created_node_ids: Set[str] = set()
    created_edge_ids: Set[str] = set()
    matched_node_ids: Set[str] = set()
    matched_edge_ids: Set[str] = set()
    modified_node_ids: Set[str] = set()
    modified_edge_ids: Set[str] = set()
    nodes_deleted = 0
    edges_deleted = 0
    properties_set = 0
    final_output_rows: List[Dict[str, Any]] = []

    # Assign internal synthetic variables to anonymous nodes in CREATE/MERGE patterns
    for path in ast.merges + ast.creates:
        for elem in path:
            if isinstance(elem, NodePattern) and not elem.var:
                elem.var = f"_anon_{uuid.uuid4().hex[:8]}"

    working_rows: List[Dict[str, Any]] = []

    # 1. If MATCH paths exist, execute the read query to get matched entity rows
    if ast.paths:
        read_ast = CypherQuery()
        read_ast.paths = ast.paths
        read_ast.optional_path_indices = ast.optional_path_indices
        read_ast.path_where_clauses = ast.path_where_clauses
        read_ast.path_vars = ast.path_vars
        read_ast.unwinds = ast.unwinds
        read_ast.where_clause = ast.where_clause
        vars_in_paths = []
        seen_vars = set()
        for p in ast.paths:
            for elem in p:
                if elem.var and elem.var not in seen_vars:
                    vars_in_paths.append(elem.var)
                    seen_vars.add(elem.var)
        for expr, alias in ast.unwinds:
            if alias not in seen_vars:
                vars_in_paths.append(alias)
                seen_vars.add(alias)
        read_ast.return_items = vars_in_paths
        compiler = CypherCompiler(inverses_map=inverses_map)
        read_sql, read_meta = compiler.compile(read_ast)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(read_sql)
        for r in cur.fetchall():
            row_dict = {}
            for rm in read_meta["return_meta"]:
                alias = rm["alias"]
                rtype = rm.get("type")
                if rtype == "node_entity":
                    nid = r[f"{alias}.__id"]
                    if nid is not None:
                        row_dict[alias] = {
                            "id": nid,
                            "type": r[f"{alias}.__type"],
                            "name": r[f"{alias}.__name"],
                            "properties": json.loads(r[f"{alias}.__properties"] or "{}"),
                        }
                        matched_node_ids.add(nid)
                    else:
                        row_dict[alias] = None
                elif rtype == "edge_entity":
                    eid = r[f"{alias}.__id"]
                    if eid is not None:
                        row_dict[alias] = {
                            "id": str(eid),
                            "source_id": r[f"{alias}.__source_id"],
                            "target_id": r[f"{alias}.__target_id"],
                            "relation": r[f"{alias}.__relation"],
                            "properties": json.loads(r[f"{alias}.__properties"] or "{}"),
                        }
                        matched_edge_ids.add(str(eid))
                    else:
                        row_dict[alias] = None
                elif rtype == "unwind_item":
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
            working_rows.append(row_dict)

        if initial_rows:
            combined = []
            for y_row in initial_rows:
                for w_row in working_rows:
                    m = dict(y_row)
                    m.update(w_row)
                    combined.append(m)
            working_rows = combined

        if not working_rows:
            duration_ms = (time.perf_counter() - start_time) * 1000.0
            return CypherResult(
                columns=["nodes_created", "edges_created", "properties_set", "nodes_deleted", "edges_deleted"],
                rows=[{"nodes_created": 0, "edges_created": 0, "properties_set": 0, "nodes_deleted": 0, "edges_deleted": 0}],
                matched_node_ids=set(),
                matched_edge_ids=set(),
                execution_time_ms=duration_ms,
                compiled_sql="-- Cypher write with 0 MATCH results",
                expanded_cypher=expanded_cypher,
            )
    else:
        working_rows = [dict(r) for r in initial_rows] if initial_rows else [{}]

    try:
        for row in working_rows:
            scope: Dict[str, Any] = dict(row)

            # --- A. MERGE CLAUSES ---
            for path in ast.merges:
                for idx in range(0, len(path), 2):
                    node_elem: NodePattern = path[idx]
                    if node_elem.var and node_elem.var in scope and scope[node_elem.var]:
                        continue
                    props_eval = {
                        k: eval_write_expr(v, scope)
                        for k, v in node_elem.props.items()
                    }
                    node_id = props_eval.get("id")
                    node_type = node_elem.label
                    existing = None
                    if node_id:
                        existing = conn.execute(
                            "SELECT id, type, name, properties FROM nodes WHERE id = ? LIMIT 1;",
                            (node_id,),
                        ).fetchone()
                    elif node_type and props_eval.get("name"):
                        existing = conn.execute(
                            "SELECT id, type, name, properties FROM nodes WHERE type = ? AND (name = ? OR json_extract(properties, '$.name') = ?) LIMIT 1;",
                            (node_type, props_eval["name"], props_eval["name"]),
                        ).fetchone()
                    elif node_type and props_eval:
                        where_parts = ["type = ?"]
                        where_args: List[Any] = [node_type]
                        for pk, pv in props_eval.items():
                            where_parts.append("json_extract(properties, ?) = ?")
                            where_args.extend([f"$.{pk}", pv])
                        existing = conn.execute(
                            f"SELECT id, type, name, properties FROM nodes WHERE {' AND '.join(where_parts)} LIMIT 1;",
                            where_args,
                        ).fetchone()
                    elif node_type:
                        existing = conn.execute(
                            "SELECT id, type, name, properties FROM nodes WHERE type = ? LIMIT 1;",
                            (node_type,),
                        ).fetchone()

                    if existing:
                        ent_id = existing["id"]
                        ent_dict = {
                            "id": ent_id,
                            "type": existing["type"],
                            "name": existing["name"],
                            "properties": json.loads(existing["properties"] or "{}"),
                        }
                        matched_node_ids.add(ent_id)
                    else:
                        ent_id = node_id or f"node_{slugify(node_type or 'concept')}_{uuid.uuid4().hex[:8]}"
                        ent_type = node_type or "Concept"
                        ent_name = props_eval.get("name") or ent_id
                        conn.execute(
                            "INSERT INTO nodes (id, type, name, properties, updated_at) VALUES (?, ?, ?, ?, unixepoch());",
                            (ent_id, ent_type, ent_name, json.dumps(props_eval)),
                        )
                        created_node_ids.add(ent_id)
                        ent_dict = {"id": ent_id, "type": ent_type, "name": ent_name, "properties": props_eval}

                    if node_elem.var:
                        scope[node_elem.var] = ent_dict

                for idx in range(1, len(path), 2):
                    edge_elem: EdgePattern = path[idx]
                    prev_node_var = path[idx - 1].var
                    next_node_var = path[idx + 1].var
                    prev_id = scope[prev_node_var]["id"] if isinstance(scope.get(prev_node_var), dict) else scope.get(prev_node_var)
                    next_id = scope[next_node_var]["id"] if isinstance(scope.get(next_node_var), dict) else scope.get(next_node_var)
                    src_id = next_id if edge_elem.direction == "<-" else prev_id
                    tgt_id = prev_id if edge_elem.direction == "<-" else next_id
                    rel = edge_elem.relation or "related_to"
                    props_eval = {k: eval_write_expr(v, scope) for k, v in edge_elem.props.items()}

                    existing = conn.execute(
                        "SELECT id, properties FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? LIMIT 1;",
                        (src_id, tgt_id, rel),
                    ).fetchone()
                    if existing:
                        matched_edge_ids.add(existing["id"])
                        if edge_elem.var:
                            scope[edge_elem.var] = {
                                "id": existing["id"],
                                "source_id": src_id,
                                "target_id": tgt_id,
                                "relation": rel,
                                "properties": json.loads(existing["properties"] or "{}"),
                            }
                    else:
                        cur_e = conn.execute(
                            "INSERT INTO edges (source_id, target_id, relation, properties) VALUES (?, ?, ?, ?);",
                            (src_id, tgt_id, rel, json.dumps(props_eval)),
                        )
                        edge_id = str(cur_e.lastrowid)
                        created_edge_ids.add(edge_id)
                        if edge_elem.var:
                            scope[edge_elem.var] = {
                                "id": edge_id,
                                "source_id": src_id,
                                "target_id": tgt_id,
                                "relation": rel,
                                "properties": props_eval,
                            }

            # --- B. CREATE CLAUSES ---
            for path in ast.creates:
                for idx in range(0, len(path), 2):
                    node_elem: NodePattern = path[idx]
                    if node_elem.var and node_elem.var in scope and scope[node_elem.var]:
                        continue
                    props_eval = {
                        k: eval_write_expr(v, scope)
                        for k, v in node_elem.props.items()
                    }
                    node_type = node_elem.label or "Concept"
                    node_id = props_eval.get("id") or f"node_{slugify(node_type)}_{uuid.uuid4().hex[:8]}"
                    node_name = props_eval.get("name") or node_id
                    conn.execute(
                        "INSERT INTO nodes (id, type, name, properties, updated_at) VALUES (?, ?, ?, ?, unixepoch());",
                        (node_id, node_type, node_name, json.dumps(props_eval)),
                    )
                    created_node_ids.add(node_id)
                    ent_dict = {"id": node_id, "type": node_type, "name": node_name, "properties": props_eval}
                    if node_elem.var:
                        scope[node_elem.var] = ent_dict

                for idx in range(1, len(path), 2):
                    edge_elem: EdgePattern = path[idx]
                    prev_node_var = path[idx - 1].var
                    next_node_var = path[idx + 1].var
                    prev_id = scope[prev_node_var]["id"] if isinstance(scope.get(prev_node_var), dict) else scope.get(prev_node_var)
                    next_id = scope[next_node_var]["id"] if isinstance(scope.get(next_node_var), dict) else scope.get(next_node_var)
                    src_id = next_id if edge_elem.direction == "<-" else prev_id
                    tgt_id = prev_id if edge_elem.direction == "<-" else next_id
                    rel = edge_elem.relation or "related_to"
                    props_eval = {k: eval_write_expr(v, scope) for k, v in edge_elem.props.items()}
                    cur_e = conn.execute(
                        "INSERT INTO edges (source_id, target_id, relation, properties) VALUES (?, ?, ?, ?);",
                        (src_id, tgt_id, rel, json.dumps(props_eval)),
                    )
                    edge_id = str(cur_e.lastrowid)
                    created_edge_ids.add(edge_id)
                    if edge_elem.var:
                        scope[edge_elem.var] = {
                            "id": edge_id,
                            "source_id": src_id,
                            "target_id": tgt_id,
                            "relation": rel,
                            "properties": props_eval,
                        }

            # --- C. SET CLAUSES ---
            for var, prop_name, val_expr in ast.sets:
                if var in scope:
                    ent = scope[var]
                    if isinstance(ent, dict) and "id" in ent:
                        ent_id = ent["id"]
                        val = eval_write_expr(val_expr, scope)
                        if ent.get("source_id"):
                            conn.execute(
                                "UPDATE edges SET properties = json_set(COALESCE(properties, '{}'), ?, ?) WHERE id = ?;",
                                (f"$.{prop_name}", val, ent_id),
                            )
                            modified_edge_ids.add(str(ent_id))
                        else:
                            conn.execute(
                                "UPDATE nodes SET properties = json_set(COALESCE(properties, '{}'), ?, ?), updated_at = unixepoch() WHERE id = ?;",
                                (f"$.{prop_name}", val, ent_id),
                            )
                            if prop_name == "name":
                                conn.execute("UPDATE nodes SET name = ? WHERE id = ?;", (str(val), ent_id))
                                ent["name"] = str(val)
                            modified_node_ids.add(ent_id)
                        properties_set += 1
                        ent.setdefault("properties", {})[prop_name] = val

            # --- D. DELETE CLAUSES ---
            for del_var in ast.deletes:
                if del_var in scope:
                    ent = scope[del_var]
                    if isinstance(ent, dict) and "id" in ent:
                        ent_id = ent["id"]
                        if ent.get("source_id"):
                            conn.execute("DELETE FROM edges WHERE id = ?;", (ent_id,))
                            edges_deleted += 1
                        else:
                            if ast.detach_delete:
                                cur_del = conn.execute("DELETE FROM edges WHERE source_id = ? OR target_id = ?;", (ent_id, ent_id))
                                edges_deleted += cur_del.rowcount
                            else:
                                has_edges = conn.execute(
                                    "SELECT 1 FROM edges WHERE source_id = ? OR target_id = ? LIMIT 1;",
                                    (ent_id, ent_id),
                                ).fetchone()
                                if has_edges:
                                    raise CypherParseError(f"Cannot delete node '{ent_id}' because it still has relationships. Use DETACH DELETE.")
                            conn.execute("DELETE FROM nodes WHERE id = ?;", (ent_id,))
                            nodes_deleted += 1

            # --- E. RETURN CLAUSE ---
            if ast.return_items:
                ret_clause = ", ".join(ast.return_items)
                cols, prow = project_row(scope, ret_clause)
                final_output_rows.append(prow)

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    if ast.return_items:
        ret_clause = ", ".join(ast.return_items)
        cols, _ = project_row(scope if working_rows else {}, ret_clause)
        columns = cols
        rows = final_output_rows
    else:
        columns = ["nodes_created", "edges_created", "properties_set", "nodes_deleted", "edges_deleted"]
        rows = [{
            "nodes_created": len(created_node_ids),
            "edges_created": len(created_edge_ids),
            "properties_set": properties_set,
            "nodes_deleted": nodes_deleted,
            "edges_deleted": edges_deleted,
        }]

    duration_ms = (time.perf_counter() - start_time) * 1000.0
    return CypherResult(
        columns=columns,
        rows=rows,
        matched_node_ids=set(created_node_ids) | set(matched_node_ids) | set(modified_node_ids),
        matched_edge_ids=set(created_edge_ids) | set(matched_edge_ids) | set(modified_edge_ids),
        execution_time_ms=duration_ms,
        compiled_sql=f"-- Cypher write: {len(created_node_ids)} nodes, {len(created_edge_ids)} edges created",
        expanded_cypher=expanded_cypher,
    )

def _build_multi_macros_from_summaries(path_summaries: Optional[List[Dict[str, Any]]]) -> Dict[str, List[Dict[str, Any]]]:
    """Group PathSummary entries by summary/name; return those with >= 2 distinct patterns."""
    if not path_summaries:
        return {}
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    seen_pats: Dict[str, set] = {}
    for ps in path_summaries:
        pat = (ps.get("pattern") or "").strip()
        if not pat:
            continue
        keys = set()
        if ps.get("summary"):
            keys.add(ps["summary"])
        if ps.get("name"):
            keys.add(ps["name"])
        for k in keys:
            seen_pats.setdefault(k, set())
            if pat not in seen_pats[k]:
                seen_pats[k].add(pat)
                grouped.setdefault(k, []).append({"pattern": pat, "symmetric": bool(ps.get("symmetric", False))})
    return {k: v for k, v in grouped.items() if len(v) > 1}


def execute_cypher(
    conn: sqlite3.Connection,
    cypher_query: str,
    params: Optional[dict] = None,
    macro_expander=None,
    inverses_map: Optional[Dict[str, str]] = None,
    path_summaries: Optional[List[Dict[str, Any]]] = None,
    function_resolver=None,
    multi_macros: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> CypherResult:
    start_time = time.perf_counter()

    # 0. Substitute parameters if provided
    parameterized = substitute_cypher_params(cypher_query, params)

    # Check for CALL <func> YIELD <vars> [remainder]
    call_m = CALL_PATTERN.match(parameterized)
    if call_m:
        func_name = call_m.group(1).strip()
        args_raw = call_m.group(2) or ""
        yield_str = call_m.group(3).strip()
        remainder = (call_m.group(4) or "").strip()

        func_meta = resolve_query_function(conn, func_name, function_resolver)
        if not func_meta:
            raise CypherParseError(f"Unknown function or procedure: '{func_name}'")

        call_params = parse_call_args(args_raw, func_meta.get("params", {}))
        if params:
            call_params.update(params)

        if yield_str == "*":
            yield_vars = list(func_meta.get("returns", {}).keys())
        else:
            yield_vars = [v.strip() for v in yield_str.split(",") if v.strip()]

        impl_type = (func_meta.get("implementation_type") or "cypher").lower()
        if impl_type == "python":
            handler_name = func_meta.get("python_handler")
            handler = PYTHON_QUERY_HANDLERS.get(handler_name)
            if not handler:
                raise CypherParseError(f"Python handler '{handler_name}' not registered for function '{func_name}'")
            yielded_rows = handler(conn, call_params)
        else:
            inner_cypher = func_meta.get("cypher")
            if not inner_cypher:
                raise CypherParseError(f"Cypher definition missing for function '{func_name}'")
            inner_res = execute_cypher(
                conn,
                inner_cypher,
                params=call_params,
                macro_expander=macro_expander,
                inverses_map=inverses_map,
                path_summaries=path_summaries,
                function_resolver=function_resolver,
            )
            yielded_rows = inner_res.rows

        # Check for downstream CREATE / MERGE / SET / DELETE without prior MATCH
        m_write = re.search(r"\b(CREATE|MERGE|SET|DELETE)\b", remainder, re.IGNORECASE)
        m_match = re.search(r"\bMATCH\b", remainder, re.IGNORECASE)
        if m_write and (not m_match or m_write.start() < m_match.start()):
            write_cypher = remainder[m_write.start():].strip()
            write_ast = parse_cypher(write_cypher)
            return execute_cypher_write(
                conn,
                write_ast,
                parameterized,
                start_time,
                initial_rows=yielded_rows,
                function_resolver=function_resolver,
            )

        # If there is a downstream MATCH in remainder
        if m_match:
            downstream_cypher = remainder[m_match.start():].strip()
            matched_downstream_rows = []
            combined_matched_nodes = set()
            combined_matched_edges = set()

            # Separate downstream RETURN items into graph expressions vs yielded projections
            m_ret = re.search(r"\bRETURN\b\s+(.*?)(?=\s+(?:ORDER\s+BY|LIMIT|SKIP)\b|$)", downstream_cypher, re.IGNORECASE | re.DOTALL)
            yield_projections = []
            cleaned_downstream_cypher = downstream_cypher
            ordered_return_aliases = []

            if m_ret:
                ret_content = m_ret.group(1).strip()
                items = split_top_level_commas(ret_content)
                ds_items = []
                for item in items:
                    item_clean = re.sub(r"^\s*DISTINCT\s+", "", item.strip(), flags=re.IGNORECASE).strip()
                    as_parts = re.split(r"\s+AS\s+", item_clean, flags=re.IGNORECASE)
                    expr = as_parts[0].strip()
                    alias = as_parts[1].strip() if len(as_parts) > 1 else expr
                    ordered_return_aliases.append(alias)
                    if expr in yield_vars or (yielded_rows and expr in yielded_rows[0]):
                        yield_projections.append((expr, alias))
                    else:
                        ds_items.append(item_clean)

                if ds_items:
                    new_ret_clause = "RETURN " + ", ".join(ds_items)
                else:
                    new_ret_clause = "RETURN 1 AS _dummy"
                cleaned_downstream_cypher = (
                    downstream_cypher[:m_ret.start()] +
                    new_ret_clause
                )
            cleaned_downstream_cypher = re.sub(r"\b(?:ORDER\s+BY|LIMIT|SKIP)\b.*", "", cleaned_downstream_cypher, flags=re.IGNORECASE | re.DOTALL).strip()

            for y_row in yielded_rows:
                extra_wheres = []
                for y_var, y_val in y_row.items():
                    if isinstance(y_val, dict) and "id" in y_val:
                        if re.search(rf"\(\s*{re.escape(y_var)}\b", cleaned_downstream_cypher):
                            esc_id = str(y_val['id']).replace("'", "''")
                            extra_wheres.append(f"{y_var}.id = '{esc_id}'")

                if extra_wheres:
                    m_ds_where = re.search(r"\bWHERE\b", cleaned_downstream_cypher, re.IGNORECASE)
                    if m_ds_where:
                        ds_q = (
                            cleaned_downstream_cypher[:m_ds_where.end()] + " " +
                            " AND ".join(extra_wheres) + " AND " +
                            cleaned_downstream_cypher[m_ds_where.end():]
                        )
                    else:
                        m_ds_ret_kw = re.search(r"\b(?:RETURN|WITH)\b", cleaned_downstream_cypher, re.IGNORECASE)
                        if m_ds_ret_kw:
                            ds_q = (
                                cleaned_downstream_cypher[:m_ds_ret_kw.start()] +
                                " WHERE " + " AND ".join(extra_wheres) + " " +
                                cleaned_downstream_cypher[m_ds_ret_kw.start():]
                            )
                        else:
                            ds_q = cleaned_downstream_cypher + " WHERE " + " AND ".join(extra_wheres)
                else:
                    ds_q = cleaned_downstream_cypher

                ds_res = execute_cypher(
                    conn,
                    ds_q,
                    params=params,
                    macro_expander=macro_expander,
                    inverses_map=inverses_map,
                    path_summaries=path_summaries,
                    function_resolver=function_resolver,
                )

                for r in ds_res.rows:
                    row_dict = {k: v for k, v in r.items() if k != "_dummy"}
                    for expr, alias in yield_projections:
                        row_dict[alias] = y_row.get(expr)
                    if not yield_projections and not ordered_return_aliases:
                        for yk, yv in y_row.items():
                            if yk not in row_dict:
                                row_dict[yk] = yv
                    matched_downstream_rows.append(row_dict)

                combined_matched_nodes.update(ds_res.matched_node_ids)
                combined_matched_edges.update(ds_res.matched_edge_ids)
                for y_val in y_row.values():
                    if isinstance(y_val, dict) and "id" in y_val:
                        combined_matched_nodes.add(y_val["id"])

            final_cols = ordered_return_aliases if ordered_return_aliases else (
                list(matched_downstream_rows[0].keys()) if matched_downstream_rows else yield_vars
            )

            m_ord = re.search(r"\bORDER\s+BY\b\s+(.*?)(?=\s+(?:LIMIT|SKIP)\b|$)", remainder, re.IGNORECASE | re.DOTALL)
            if m_ord:
                ord_field = m_ord.group(1).strip()
                is_desc = bool(re.search(r"\bDESC\b", ord_field, re.IGNORECASE))
                clean_ord = re.sub(r"\b(ASC|DESC)\b", "", ord_field, flags=re.IGNORECASE).strip()
                matched_downstream_rows.sort(key=lambda r: str(eval_row_expr(r, clean_ord) or ""), reverse=is_desc)

            m_lim = re.search(r"\bLIMIT\b\s+(\d+)", remainder, re.IGNORECASE)
            if m_lim:
                lim = int(m_lim.group(1))
                matched_downstream_rows = matched_downstream_rows[:lim]

            duration_ms = (time.perf_counter() - start_time) * 1000.0
            return CypherResult(
                columns=final_cols,
                rows=matched_downstream_rows,
                matched_node_ids=combined_matched_nodes,
                matched_edge_ids=combined_matched_edges,
                execution_time_ms=duration_ms,
                compiled_sql=f"-- Composable CALL {func_name} + Downstream Cypher\n{cleaned_downstream_cypher}",
                expanded_cypher=parameterized,
            )

        # No downstream MATCH: Check WHERE / RETURN / ORDER BY / LIMIT
        filtered_rows = []
        m_where = re.search(r"\bWHERE\b\s+(.*?)(?=\s+(?:RETURN|ORDER\s+BY|LIMIT|SKIP)\b|$)", remainder, re.IGNORECASE | re.DOTALL)
        where_cond = m_where.group(1).strip() if m_where else None

        for r in yielded_rows:
            if where_cond and not evaluate_row_predicate(r, where_cond):
                continue
            filtered_rows.append(r)

        m_ret = re.search(r"\bRETURN\b\s+(.*?)(?=\s+(?:ORDER\s+BY|LIMIT|SKIP)\b|$)", remainder, re.IGNORECASE | re.DOTALL)
        if m_ret:
            ret_content = m_ret.group(1).strip()
            is_distinct = bool(re.match(r"^\s*DISTINCT\b", ret_content, re.IGNORECASE))
            has_agg = bool(re.search(r"\b(count|sum|avg|min|max|collect)\s*\(", ret_content, re.IGNORECASE))
            if has_agg:
                tokens = split_top_level_commas(re.sub(r"^\s*DISTINCT\s+", "", ret_content, flags=re.IGNORECASE))
                final_cols = []
                agg_dict = {}
                for tok in tokens:
                    tok = tok.strip()
                    m_as = re.match(r"^(.*?)\s+AS\s+([a-zA-Z0-9_]+)$", tok, re.IGNORECASE)
                    if m_as:
                        expr = m_as.group(1).strip()
                        alias = m_as.group(2).strip()
                    else:
                        expr = tok
                        alias = tok
                    final_cols.append(alias)
                    m_cnt = re.match(r"^count\s*\((.*?)\)$", expr, re.IGNORECASE)
                    if m_cnt:
                        inner = m_cnt.group(1).strip()
                        is_cnt_distinct = bool(re.match(r"^DISTINCT\s+", inner, re.IGNORECASE))
                        inner_expr = re.sub(r"^DISTINCT\s+", "", inner, flags=re.IGNORECASE).strip()
                        if inner_expr in ("*", ""):
                            agg_dict[alias] = len(filtered_rows)
                        else:
                            vals = [eval_row_expr(r, inner_expr) for r in filtered_rows]
                            vals = [v for v in vals if v is not None]
                            if is_cnt_distinct:
                                vals = list(set(vals))
                            agg_dict[alias] = len(vals)
                    elif re.match(r"^collect\s*\((.*?)\)$", expr, re.IGNORECASE):
                        m_col = re.match(r"^collect\s*\((.*?)\)$", expr, re.IGNORECASE)
                        inner = m_col.group(1).strip()
                        is_col_distinct = bool(re.match(r"^DISTINCT\s+", inner, re.IGNORECASE))
                        inner_expr = re.sub(r"^DISTINCT\s+", "", inner, flags=re.IGNORECASE).strip()
                        vals = [eval_row_expr(r, inner_expr) for r in filtered_rows if eval_row_expr(r, inner_expr) is not None]
                        if is_col_distinct:
                            vals = list(set(vals))
                        agg_dict[alias] = vals
                    else:
                        agg_dict[alias] = eval_row_expr(filtered_rows[0], expr) if filtered_rows else None
                final_rows = [agg_dict]
                columns = final_cols
            else:
                final_cols = None
                projected_rows = []
                for r in filtered_rows:
                    cols, prow = project_row(r, ret_content)
                    if final_cols is None:
                        final_cols = cols
                    projected_rows.append(prow)
                if is_distinct:
                    seen_keys = set()
                    deduped = []
                    for pr in projected_rows:
                        k = tuple((col, json.dumps(pr.get(col), sort_keys=True) if isinstance(pr.get(col), (dict, list)) else pr.get(col)) for col in (final_cols or []))
                        if k not in seen_keys:
                            seen_keys.add(k)
                            deduped.append(pr)
                    final_rows = deduped
                else:
                    final_rows = projected_rows
                columns = final_cols or []
        else:
            columns = yield_vars if yield_vars else (list(filtered_rows[0].keys()) if filtered_rows else [])
            final_rows = [
                {k: r.get(k) for k in columns}
                for r in filtered_rows
            ]

        m_ord = re.search(r"\bORDER\s+BY\b\s+(.*?)(?=\s+(?:LIMIT|SKIP)\b|$)", remainder, re.IGNORECASE | re.DOTALL)
        if m_ord:
            ord_field = m_ord.group(1).strip()
            is_desc = bool(re.search(r"\bDESC\b", ord_field, re.IGNORECASE))
            clean_ord = re.sub(r"\b(ASC|DESC)\b", "", ord_field, flags=re.IGNORECASE).strip()
            # Sort using pre-projection rows when available so `relative.birth_date` still resolves
            # even if RETURN aliased `relative.name AS relative`. Place NULLs last.
            if len(final_rows) == len(filtered_rows):
                paired = list(zip(final_rows, filtered_rows))
                def _sort_key(pair):
                    proj_r, raw_r = pair
                    v = eval_row_expr(raw_r, clean_ord)
                    if v is None:
                        v = eval_row_expr(proj_r, clean_ord)
                    if v is None:
                        return (1, "")
                    return (0, str(v))
                paired.sort(key=lambda p: _sort_key(p)[1], reverse=is_desc)
                paired.sort(key=lambda p: _sort_key(p)[0])
                final_rows = [p[0] for p in paired]
            else:
                final_rows.sort(key=lambda r: (eval_row_expr(r, clean_ord) is None, str(eval_row_expr(r, clean_ord) or "")), reverse=is_desc)

        m_lim = re.search(r"\bLIMIT\b\s+(\d+)", remainder, re.IGNORECASE)
        if m_lim:
            lim = int(m_lim.group(1))
            final_rows = final_rows[:lim]

        matched_node_ids = set()
        matched_edge_ids = set()
        for r in final_rows:
            for v in r.values():
                if isinstance(v, dict) and "id" in v:
                    matched_node_ids.add(v["id"])
        for r in yielded_rows:
            for v in r.values():
                if isinstance(v, dict) and "id" in v:
                    matched_node_ids.add(v["id"])

        duration_ms = (time.perf_counter() - start_time) * 1000.0
        return CypherResult(
            columns=columns,
            rows=final_rows,
            matched_node_ids=matched_node_ids,
            matched_edge_ids=matched_edge_ids,
            execution_time_ms=duration_ms,
            compiled_sql=f"-- Composable CALL {func_name} YIELD {', '.join(yield_vars)}",
            expanded_cypher=parameterized,
        )

    # 1. Expand macros if available
    expanded = parameterized
    if macro_expander:
        expanded = macro_expander(parameterized)

    # 2. Parse & Compile
    ast = parse_cypher(expanded)
    if ast.creates or ast.merges or ast.sets or ast.deletes:
        return execute_cypher_write(
            conn,
            ast,
            expanded,
            start_time,
            inverses_map=inverses_map,
            path_summaries=path_summaries,
            function_resolver=function_resolver,
        )

    resolved_multi_macros = multi_macros if multi_macros is not None else _build_multi_macros_from_summaries(path_summaries)
    compiler = CypherCompiler(inverses_map=inverses_map, multi_macros=resolved_multi_macros)
    sql, meta = compiler.compile(ast)

    # 3. Execute
    conn.row_factory = sqlite3.Row
    try:
        conn.create_function("contains", 2, lambda s, sub: False if s is None or sub is None else (str(sub).lower() in str(s).lower()))
        conn.create_function("startswith", 2, lambda s, pre: False if s is None or pre is None else str(s).lower().startswith(str(pre).lower()))
        conn.create_function("endswith", 2, lambda s, suf: False if s is None or suf is None else str(s).lower().endswith(str(suf).lower()))
        conn.create_function("regexp", 2, lambda pat, val: False if pat is None or val is None else bool(re.search(str(pat), str(val))))
    except Exception:
        pass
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
                val = r[alias]
                if isinstance(val, str) and (val.startswith("{") or val.startswith("[")):
                    try:
                        row_dict[alias] = json.loads(val)
                    except Exception:
                        row_dict[alias] = val
                else:
                    row_dict[alias] = val

        # Collect matched nodes and edges
        for k in r.keys():
            if k.startswith("__nid_") and r[k]:
                for nid in str(r[k]).split(","):
                    if nid:
                        matched_node_ids.add(nid)
            elif k.startswith("__eid_") and r[k]:
                for eid in str(r[k]).split(","):
                    if eid.isdigit():
                        matched_edge_ids.add(int(eid))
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


def compile_cypher_to_sql(
    cypher_query: str,
    expand_macros: bool = True,
    macro_expander=None,
    inverses_map: Optional[Dict[str, str]] = None,
    params: Optional[dict] = None,
    multi_macros: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> str:
    """Compiles a Cypher query string into an executable SQLite SQL string."""
    expanded = substitute_cypher_params(cypher_query, params)
    if expand_macros and macro_expander:
        expanded = macro_expander(expanded)
    ast = parse_cypher(expanded)
    compiler = CypherCompiler(inverses_map=inverses_map, multi_macros=multi_macros)
    sql, _ = compiler.compile(ast)
    return sql

