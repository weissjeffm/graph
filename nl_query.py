#!/usr/bin/env python3
"""
Reusable Natural Language Query, Ranked FTS, Spreading Activation,
and Shortest-Path backend for graph.db (used by spotlight.py).
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from graph_engine import GraphEngine
from schema_discovery import SchemaDiscoverer

LOCALAI_URL = os.environ.get("LOCALAI_URL", "http://192.168.11.22:8080/v1/chat/completions")
MODEL_NAME = os.environ.get("LOCALAI_MODEL", "qwen3.8-27b")

SCHEMA_META_TYPES = {
    "Type", "NodeType", "RelationType", "DerivedRelation",
    "ValueType", "SchemaStream", "NamedQuery", "PathSummary", "QueryFunction",
}

STOPWORDS = {
    "how", "what", "who", "where", "when", "why", "is", "are", "was", "were",
    "do", "does", "did", "can", "could", "would", "should", "tell", "please",
    "in", "on", "at", "to", "for", "of", "with", "by", "from", "the", "a", "an",
    "and", "or", "lives", "live", "living", "about", "me", "my", "find", "show",
}


class QueryCancelled(Exception):
    """Raised when an in-flight NL query is cancelled by the user."""


@dataclass
class NLQueryResult:
    query: str
    answer: str = ""
    cypher: str = ""
    rows: List[Dict[str, Any]] = field(default_factory=list)
    columns: List[str] = field(default_factory=list)
    data_anchors: List[Dict[str, Any]] = field(default_factory=list)
    schema_anchors: List[Dict[str, Any]] = field(default_factory=list)
    short_circuited: bool = False
    error: Optional[str] = None
    cancelled: bool = False
    elapsed_s: float = 0.0
    used_seed_ids: List[str] = field(default_factory=list)


def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise QueryCancelled()


def call_qwen(
    messages: List[Dict[str, str]],
    temperature: float = 0.0,
    max_tokens: int = 4096,
    reasoning_effort: Optional[str] = "low",
    cancel_event: Optional[threading.Event] = None,
    timeout: int = 180,
) -> str:
    _check_cancel(cancel_event)
    payload: Dict[str, Any] = {
        "model": MODEL_NAME,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort

    req = urllib.request.Request(
        LOCALAI_URL,
        headers={"Content-Type": "application/json"},
        data=json.dumps(payload).encode("utf-8"),
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        _check_cancel(cancel_event)
        data = json.loads(resp.read().decode("utf-8"))
        choice = data["choices"][0]
        msg = choice.get("message", {})
        content = msg.get("content", "").strip()
        if content:
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
            return content
        return msg.get("reasoning", "").strip()


def _parse_props(props: Any) -> Dict[str, Any]:
    if isinstance(props, dict):
        return props
    if isinstance(props, str) and props:
        try:
            return json.loads(props)
        except Exception:
            return {}
    return {}


def clean_props(props: Any) -> Dict[str, Any]:
    d = _parse_props(props)
    return {
        k: v for k, v in d.items()
        if not k.startswith("_") and k not in ("stream_id", "body_text", "text")
    }


def _get_degrees(conn, node_ids: List[str]) -> Dict[str, int]:
    if not node_ids:
        return {}
    placeholders = ",".join("?" for _ in node_ids)
    deg: Dict[str, int] = {nid: 0 for nid in node_ids}
    for row in conn.execute(
        f"SELECT source_id, COUNT(*) FROM edges WHERE source_id IN ({placeholders}) GROUP BY source_id",
        node_ids,
    ):
        deg[row[0]] = deg.get(row[0], 0) + row[1]
    for row in conn.execute(
        f"SELECT target_id, COUNT(*) FROM edges WHERE target_id IN ({placeholders}) GROUP BY target_id",
        node_ids,
    ):
        deg[row[0]] = deg.get(row[0], 0) + row[1]
    return deg


def search_fts_ranked(
    engine: GraphEngine,
    query: str,
    limit: int = 35,
    include_schema: bool = False,
) -> List[Dict[str, Any]]:
    """
    Instant FTS search with degree-penalized specificity scoring.
    Surfaces exact/substring Person & Organization matches and specific low-degree
    nodes above noisy high-degree hubs (like spreading activation without traversing yet).
    """
    q = (query or "").strip()
    if not q:
        return []

    clean_q = re.sub(r"['’]s\b", "", q)
    raw_tokens = re.findall(r"\w+", clean_q)
    content_tokens = [w for w in raw_tokens if w.lower() not in STOPWORDS and len(w) >= 2]
    if not content_tokens:
        content_tokens = [w for w in raw_tokens if len(w) >= 1]
    if not content_tokens:
        return []

    candidates: Dict[str, Dict[str, Any]] = {}
    base_scores: Dict[str, float] = {}

    def _add(hit: Dict[str, Any], boost: float) -> None:
        nid = hit["id"]
        ntype = hit.get("type", "")
        if ntype == "ValueType":
            return
        if not include_schema and ntype in SCHEMA_META_TYPES:
            return
        if nid not in candidates:
            candidates[nid] = dict(hit)
            base_scores[nid] = boost
        else:
            base_scores[nid] = max(base_scores[nid], boost) + 0.15 * min(base_scores[nid], boost)

    # 0. Exact node ID matches (nodes_fts has `id UNINDEXED`, so IDs aren't matched by FTS)
    id_tokens = list(dict.fromkeys(
        t for t in re.findall(r"[A-Za-z0-9_-]+", clean_q)
        if "_" in t or "-" in t or len(t) >= 8
    ))
    if id_tokens:
        placeholders = ",".join("?" for _ in id_tokens)
        for row in engine.conn.execute(
            f"SELECT id, type, name, properties FROM nodes WHERE id IN ({placeholders})",
            id_tokens,
        ).fetchall():
            _add({"id": row[0], "type": row[1], "name": row[2], "properties": row[3]}, 12.0)

    # 1. Exact/substring matches on Person / Organization names
    full_lower = clean_q.lower()
    for row in engine.conn.execute(
        "SELECT id, type, name, properties FROM nodes "
        "WHERE type IN ('Person', 'Organization', 'Place', 'Topic') AND lower(name) LIKE ? LIMIT 10",
        (f"%{full_lower}%",),
    ).fetchall():
        name_l = (row[2] or "").lower()
        boost = 4.0 if name_l == full_lower else 2.8
        _add({"id": row[0], "type": row[1], "name": row[2], "properties": row[3]}, boost)

    for tok in content_tokens[:6]:
        if len(tok) < 3:
            continue
        for row in engine.conn.execute(
            "SELECT id, type, name, properties FROM nodes "
            "WHERE type IN ('Person', 'Organization') AND lower(name) LIKE ? LIMIT 6",
            (f"%{tok.lower()}%",),
        ).fetchall():
            name_l = (row[2] or "").lower()
            boost = 3.2 if tok.lower() in name_l.split() else 2.2
            _add({"id": row[0], "type": row[1], "name": row[2], "properties": row[3]}, boost)

    # 2. Full query FTS5 search
    fts_phrase = " ".join(content_tokens)
    for rank, hit in enumerate(engine.search_fts(fts_phrase, limit=limit)):
        _add(hit, 2.0 / (1.0 + 0.12 * rank))

    # 3. Capitalized phrase FTS5 hits
    for m in re.finditer(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\b", q):
        phrase = m.group(0).strip()
        if phrase.lower() not in STOPWORDS:
            for rank, hit in enumerate(engine.search_fts(phrase, limit=6)):
                _add(hit, 2.4 / (1.0 + 0.15 * rank))

    # 4. Individual token FTS5 fallback if few results
    if len(candidates) < limit // 2:
        for tok in content_tokens[:4]:
            if len(tok) >= 3:
                for rank, hit in enumerate(engine.search_fts(tok, limit=6)):
                    _add(hit, 1.3 / (1.0 + 0.2 * rank))

    if not candidates:
        return []

    # Degree-penalized specificity ranking (inspired by SA hub dampening)
    degrees = _get_degrees(engine.conn, list(candidates.keys()))
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for nid, node in candidates.items():
        deg = degrees.get(nid, 0)
        name_str = (node.get("name") or "").strip()
        name_lower = name_str.lower()
        name_words = re.findall(r"\w+", name_lower)
        haystack = f"{name_lower} {str(node.get('properties', '')).lower()}"
        tok_hits = sum(1 for t in content_tokens if t.lower() in haystack)
        name_tok_hits = sum(1 for t in content_tokens if t.lower() in name_lower)
        coverage = 1.0 + 0.45 * (tok_hits / max(len(content_tokens), 1))
        # Favor compact names where the query tokens make up a high fraction of the node's name
        name_precision = 1.0 + 0.9 * (name_tok_hits / max(len(name_words), 1)) if name_words else 1.0
        # Gentle hub penalty: avoids crushing well-connected People while still demoting giant hubs
        hub_penalty = math.log2(4.0 + deg) ** 0.35
        ntype = node.get("type", "")
        if ntype in ("Person", "Organization"):
            type_mult = 1.85
        elif ntype in ("Place", "CalendarEvent", "PhoneNumber", "PostalAddress"):
            type_mult = 1.25
        elif ntype in ("Message", "EmailMessage"):
            type_mult = 0.85
        else:
            type_mult = 0.95
        final_score = (base_scores[nid] * coverage * name_precision * type_mult) / hub_penalty
        node["degree"] = deg
        node["score"] = round(final_score, 3)
        scored.append((final_score, node))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [n for _, n in scored[:limit]]


def get_node_details(engine: GraphEngine, node_id: str, edge_limit: int = 40) -> Optional[Dict[str, Any]]:
    row = engine.conn.execute(
        "SELECT id, type, name, properties FROM nodes WHERE id = ?",
        (node_id,),
    ).fetchone()
    if not row:
        return None
    node = {
        "id": row[0],
        "type": row[1],
        "name": row[2],
        "properties": _parse_props(row[3]),
    }
    outgoing = []
    for r in engine.conn.execute(
        "SELECT e.relation, n.id, n.type, n.name, e.properties "
        "FROM edges e JOIN nodes n ON e.target_id = n.id "
        "WHERE e.source_id = ? LIMIT ?",
        (node_id, edge_limit),
    ).fetchall():
        outgoing.append({
            "relation": r[0],
            "target_id": r[1],
            "target_type": r[2],
            "target_name": r[3] or r[1],
            "properties": _parse_props(r[4]),
        })
    incoming = []
    for r in engine.conn.execute(
        "SELECT e.relation, n.id, n.type, n.name, e.properties "
        "FROM edges e JOIN nodes n ON e.source_id = n.id "
        "WHERE e.target_id = ? LIMIT ?",
        (node_id, edge_limit),
    ).fetchall():
        incoming.append({
            "relation": r[0],
            "source_id": r[1],
            "source_type": r[2],
            "source_name": r[3] or r[1],
            "properties": _parse_props(r[4]),
        })
    node["outgoing"] = outgoing
    node["incoming"] = incoming
    return node


def find_shortest_paths(
    engine: GraphEngine,
    source_id: str,
    target_id: str,
    max_depth: int = 4,
    max_paths: int = 8,
) -> List[List[Dict[str, Any]]]:
    """
    Undirected BFS in SQLite to find shortest connection paths between two nodes.
    Each returned path is a list of step dicts:
      {"node_id", "node_type", "node_name", "via_relation", "direction"}
    """
    if not source_id or not target_id or source_id == target_id:
        return []

    conn = engine.conn
    node_cache: Dict[str, Tuple[str, str]] = {}

    def _node_info(nid: str) -> Tuple[str, str]:
        if nid not in node_cache:
            r = conn.execute("SELECT type, name FROM nodes WHERE id = ?", (nid,)).fetchone()
            node_cache[nid] = (r[0], r[1] or nid) if r else ("Unknown", nid)
        return node_cache[nid]

    # BFS queue stores (current_id, path_steps)
    src_t, src_n = _node_info(source_id)
    start_step = {"node_id": source_id, "node_type": src_t, "node_name": src_n, "via_relation": None, "direction": None}
    queue: deque[Tuple[str, List[Dict[str, Any]]]] = deque([(source_id, [start_step])])
    best_depth_seen: Dict[str, int] = {source_id: 0}
    found_paths: List[List[Dict[str, Any]]] = []
    shortest_found_len: Optional[int] = None

    while queue and len(found_paths) < max_paths:
        curr_id, path = queue.popleft()
        depth = len(path) - 1
        if shortest_found_len is not None and depth >= shortest_found_len:
            break
        if depth >= max_depth:
            continue

        # Fetch neighbors (outgoing & incoming), capped to avoid giant hub explosion
        neighbors: List[Tuple[str, str, str]] = []
        for r in conn.execute(
            "SELECT target_id, relation FROM edges WHERE source_id = ? LIMIT 120",
            (curr_id,),
        ):
            neighbors.append((r[0], r[1], "out"))
        for r in conn.execute(
            "SELECT source_id, relation FROM edges WHERE target_id = ? LIMIT 120",
            (curr_id,),
        ):
            neighbors.append((r[0], r[1], "in"))

        for nxt_id, rel, direction in neighbors:
            if any(step["node_id"] == nxt_id for step in path):
                continue
            nt, nn = _node_info(nxt_id)
            if nt in SCHEMA_META_TYPES:
                continue
            step = {
                "node_id": nxt_id,
                "node_type": nt,
                "node_name": nn,
                "via_relation": rel,
                "direction": direction,
            }
            new_path = path + [step]
            if nxt_id == target_id:
                found_paths.append(new_path)
                if shortest_found_len is None:
                    shortest_found_len = len(new_path)
                if len(found_paths) >= max_paths:
                    break
            else:
                prev_d = best_depth_seen.get(nxt_id)
                if prev_d is None or depth + 1 <= prev_d:
                    best_depth_seen[nxt_id] = depth + 1
                    queue.append((nxt_id, new_path))

    return found_paths


def extract_grounding_anchors(
    engine: GraphEngine,
    query: str,
    pinned_seed_ids: Optional[List[str]] = None,
    max_depth: int = 3,
    limit: int = 20,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Runs spreading activation either from user-pinned seed_ids or from automatic FTS seeds.
    Returns (activated_nodes, seed_ids_used).
    """
    if pinned_seed_ids:
        seed_ids = list(dict.fromkeys(pinned_seed_ids))
    else:
        ranked = search_fts_ranked(engine, query, limit=12, include_schema=False)
        seed_ids = [h["id"] for h in ranked[:8]]

    if not seed_ids:
        return [], []

    if hasattr(engine, "spreading_activation"):
        activated = engine.spreading_activation(
            seed_ids[:12],
            max_depth=max_depth,
            limit=limit,
            include_schema=True,
        )
        if activated:
            return activated, seed_ids

    return [], seed_ids


def _build_anchor_context(
    anchors: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    data_anchors = [a for a in anchors if a.get("type") not in SCHEMA_META_TYPES]
    schema_anchors = [a for a in anchors if a.get("type") in SCHEMA_META_TYPES]

    anchor_parts = []
    if data_anchors:
        d_lines = []
        for a in data_anchors:
            p_clean = clean_props(a.get("properties"))
            path_str = a.get("path", "")
            path_part = f" (via: {path_str})" if path_str and path_str != a.get("name") else ""
            d_lines.append(f"- [{a['type']}] '{a['name']}' (id: '{a['id']}'){path_part}: {p_clean}")
        anchor_parts.append(
            "Activated Data Nodes & Traversal Paths (these specific nodes may be the answer, or 1-2 hops from it):\n"
            + "\n".join(d_lines)
        )
    if schema_anchors:
        s_lines = []
        for a in schema_anchors:
            p_clean = clean_props(a.get("properties"))
            if a["type"] == "QueryFunction":
                params = p_clean.get("params", {})
                param_sig = ", ".join(f"{k}='...'" for k in params.keys())
                s_lines.append(
                    f"- [Callable Procedure] CALL {a['id']}({param_sig}) YIELD * — {p_clean.get('description', '')}"
                )
            else:
                s_lines.append(f"- [{a['type']}] '{a['name']}' (id: '{a['id']}'): {p_clean.get('description', '')}")
        anchor_parts.append(
            "Activated Schema & Procedures (use these NodeTypes, RelationTypes, and QueryFunctions to query for more records of the same type):\n"
            + "\n".join(s_lines)
        )
    anchor_str = ("\n\n".join(anchor_parts) + "\n\n") if anchor_parts else ""
    return data_anchors, schema_anchors, anchor_str


def run_nl_query(
    db_path: str,
    query: str,
    pinned_seed_ids: Optional[List[str]] = None,
    allow_short_circuit: bool = True,
    on_status: Optional[Callable[[str, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> NLQueryResult:
    """
    Thread-safe, cancellable natural-language Q&A pipeline against graph.db.
    Opens its own SQLite GraphEngine connection so it can safely run in a QThread.
    """
    t_start = time.time()
    result = NLQueryResult(query=query)

    def _emit(stage: str, detail: str = "") -> None:
        if on_status:
            on_status(stage, detail)

    engine = GraphEngine(db_path, read_only=True)
    try:
        _check_cancel(cancel_event)
        seed_label = f"{len(pinned_seed_ids)} pinned seed(s)" if pinned_seed_ids else "auto FTS seeds"
        _emit("Grounding", f"Running spreading activation ({seed_label})...")

        anchors, used_seeds = extract_grounding_anchors(
            engine,
            query,
            pinned_seed_ids=pinned_seed_ids,
            max_depth=3,
            limit=20,
        )
        result.used_seed_ids = used_seeds
        data_anchors, schema_anchors, anchor_str = _build_anchor_context(anchors)
        result.data_anchors = data_anchors
        result.schema_anchors = schema_anchors
        _check_cancel(cancel_event)

        # 1b. Fast short-circuit for obvious 1-2 hop entity lookups
        is_aggregate = bool(
            re.search(r"\b(how many|count|list all|all the|every|total|average|most|fewest)\b", query, re.IGNORECASE)
        )
        if allow_short_circuit and data_anchors and not is_aggregate:
            _emit("Fast Check", f"Checking {len(data_anchors)} activated nodes for direct answer...")
            sc_resp = call_qwen(
                [
                    {
                        "role": "system",
                        "content": (
                            "You are a factual knowledge graph assistant. You are given activated graph nodes and 1-2 hop traversal paths.\n"
                            "If these activated nodes and paths COMPLETELY and UNAMBIGUOUSLY answer the user's question, output the concise final answer.\n"
                            "If ANY information might be missing, incomplete, or requires querying the full graph, reply with ONLY the exact token: NEED_CYPHER"
                        ),
                    },
                    {"role": "user", "content": f"User Question: {query}\n\n{anchor_str}"},
                ],
                temperature=0.0,
                max_tokens=512,
                reasoning_effort="none",
                cancel_event=cancel_event,
            )
            _check_cancel(cancel_event)
            if sc_resp and "NEED_CYPHER" not in sc_resp.upper():
                result.answer = sc_resp
                result.short_circuited = True
                result.elapsed_s = time.time() - t_start
                _emit("Done", f"Fast short-circuit answer in {result.elapsed_s:.1f}s")
                return result

        # 2. Schema Discovery
        _emit("Schema", "Discovering relevant graph schema...")
        discoverer = SchemaDiscoverer(
            engine.conn,
            lambda msgs, temperature=0.0, max_tokens=1024: call_qwen(
                msgs,
                temperature=temperature,
                max_tokens=max_tokens,
                reasoning_effort="none",
                cancel_event=cancel_event,
            ),
        )
        discovered = discoverer.discover_schema(
            query,
            max_rounds=3,
            verbose=False,
            seed_anchors=anchors,
            fast_seeded=True,
        )
        _check_cancel(cancel_event)

        sys_prompt = (
            f"{discovered.schema_guide}\n\n{anchor_str}"
            "CRITICAL CYPHER RULES:\n"
            "- Follow the EXACT `[:relation]` and `:NodeType` chains shown in Known Relevant Graph Entities & Traversal Paths "
            "(for example, if a path shows `PostalAddress <-[:has_address]- Person` and `Street <-[:composed_of]- PostalAddress`, "
            "traverse through `:PostalAddress`—do NOT invent a 1-hop shortcut like `(Person)-[:lives_at]->(Street)`).\n"
            "- Use the exact `id` or `CONTAINS` on `name` from the surfaced entities.\n"
        )

        # 3. Text2Cypher Generation + Schema Validation
        _emit("Cypher", f"Generating openCypher via {MODEL_NAME}...")
        llm_messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": f"Write an openCypher query to answer: {query}"},
        ]

        cypher_query = ""
        for attempt in range(3):
            _check_cancel(cancel_event)
            raw_cypher_resp = call_qwen(
                llm_messages,
                temperature=0.0,
                max_tokens=4096,
                cancel_event=cancel_event,
            )
            m_cypher = re.search(r"```(?:cypher)?\s*(.*?)\s*```", raw_cypher_resp, re.DOTALL | re.IGNORECASE)
            cypher_query = m_cypher.group(1).strip() if m_cypher else raw_cypher_resp.strip()
            schema_errors = engine.validate_cypher(cypher_query)
            if not schema_errors or attempt == 2:
                break
            _emit("Cypher", f"Refining Cypher (schema check retry {attempt + 1})...")
            llm_messages.append({"role": "assistant", "content": f"```cypher\n{cypher_query}\n```"})
            llm_messages.append({
                "role": "user",
                "content": (
                    "The openCypher query you generated contains schema errors:\n"
                    + "\n".join(f"- {err}" for err in schema_errors)
                    + "\nPlease rewrite the openCypher query, ensuring all properties and node labels strictly match the valid schema."
                ),
            })

        # 4. Execution + Repair Loop
        query_success = False
        result_rows: List[Dict[str, Any]] = []
        result_cols: List[str] = []
        error_msg: Optional[str] = None

        for exec_attempt in range(3):
            _check_cancel(cancel_event)
            _emit("Execute", f"Executing Cypher against graph.db (attempt {exec_attempt + 1})...")
            query_success = False
            result_rows = []
            result_cols = []
            error_msg = None
            try:
                res = engine.execute_cypher(cypher_query)
                result_rows = res.rows
                result_cols = res.columns or []
                query_success = True
            except Exception as e:
                error_msg = str(e)

            if query_success and result_rows:
                break

            if exec_attempt < 2:
                reason = f"failed with error: {error_msg}" if error_msg else "returned 0 rows"
                _emit("Repair", f"Query {reason}; repairing Cypher...")
                llm_messages.append({"role": "assistant", "content": f"```cypher\n{cypher_query}\n```"})
                llm_messages.append({
                    "role": "user",
                    "content": (
                        f"Executing that openCypher query {reason}.\n"
                        f"Original User Question: {query}\n"
                        "Do NOT drop relationship constraints from the user question just to get rows. "
                        "Double-check the exact node IDs, relation directions, and property names from the schema and activated paths, "
                        "and output a corrected ```cypher ... ``` query."
                    ),
                })
                raw_rep = call_qwen(
                    llm_messages,
                    temperature=0.0,
                    max_tokens=4096,
                    cancel_event=cancel_event,
                )
                m_rep = re.search(r"```(?:cypher)?\s*(.*?)\s*```", raw_rep, re.DOTALL | re.IGNORECASE)
                cypher_query = m_rep.group(1).strip() if m_rep else raw_rep.strip()

        result.cypher = cypher_query
        result.rows = result_rows
        result.columns = result_cols

        # 5. Answer Synthesis
        _check_cancel(cancel_event)
        _emit("Synthesize", f"Synthesizing answer from {len(result_rows)} row(s)...")
        if query_success:
            clean_rows = []
            for r in result_rows[:25]:
                clean_r = {}
                for k, v in r.items():
                    if isinstance(v, str) and len(v) > 250:
                        clean_r[k] = v[:250] + "..."
                    else:
                        clean_r[k] = v
                clean_rows.append(clean_r)
            if len(result_rows) > 25:
                formatted_results = (
                    f"{json.dumps(clean_rows, default=str)}\n"
                    f"(Total {len(result_rows)} records returned. Above shows the first 25 records.)"
                )
            else:
                formatted_results = json.dumps(clean_rows, default=str)
        else:
            formatted_results = f"Query failed with error: {error_msg}"
            result.error = error_msg

        synthesis_prompt = f"""User Question: {query}

{anchor_str}Database Query Executed:
{cypher_query}

Database Results:
{formatted_results}

Instruction:
Answer the user's question clearly, concisely, and accurately based ONLY on the database query results and verified graph paths.
If multiple distinct entities were returned for an implied singular referent (ambiguity), clearly explain the ambiguity and list the candidates.
If no records were found or the query failed, state what happened honestly.
"""
        answer = call_qwen(
            [
                {
                    "role": "system",
                    "content": (
                        "You are a helpful and factual knowledge graph assistant. "
                        "Answer the user's question in clear, concise natural language relying strictly on the database query results. "
                        "Do NOT output Cypher queries or code blocks."
                    ),
                },
                {"role": "user", "content": synthesis_prompt},
            ],
            temperature=0.1,
            max_tokens=2048,
            reasoning_effort="none",
            cancel_event=cancel_event,
        )
        _check_cancel(cancel_event)
        result.answer = answer
        result.elapsed_s = time.time() - t_start
        _emit("Done", f"Answered in {result.elapsed_s:.1f}s ({len(result_rows)} row(s))")
        return result

    except QueryCancelled:
        result.cancelled = True
        result.elapsed_s = time.time() - t_start
        return result
    except Exception as e:
        result.error = str(e)
        result.elapsed_s = time.time() - t_start
        _emit("Error", str(e))
        return result
    finally:
        engine.close()
