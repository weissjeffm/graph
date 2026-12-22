#!/usr/bin/env python3
"""
Direct Text2Cypher + Graph Execution + Answer Synthesis evaluation for qwen3.8-27b.
Completely standalone: does not involve mybot or external agent harnesses.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from graph_engine import GraphEngine
from schema_discovery import SchemaDiscoverer

LOCALAI_URL = "http://192.168.11.22:8080/v1/chat/completions"
MODEL_NAME = "qwen3.8-27b"

# ANSI styling
BOLD = "\033[1m"
CYAN = "\033[96m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
MAGENTA = "\033[95m"
DIM = "\033[2m"
RED = "\033[91m"
RESET = "\033[0m"


def call_qwen(
    messages: List[Dict[str, str]],
    temperature: float = 0.0,
    max_tokens: int = 4096,
    reasoning_effort: Optional[str] = "low",
) -> str:
    payload = {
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
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} from {LOCALAI_URL}: {err_body}") from e
    choice = data["choices"][0]
    finish_reason = choice.get("finish_reason")
    msg = choice.get("message", {})
    content = msg.get("content", "").strip()
    if content:
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        return content
    if finish_reason == "length":
        print(f"  {RED}Warning: Generation cut off by max_tokens limit ({max_tokens}){RESET}")
    return msg.get("reasoning", "").strip()


def extract_grounding_anchors(engine: GraphEngine, query: str) -> List[Dict[str, Any]]:
    fts_hits = []
    stopwords = {
        "how", "what", "who", "where", "when", "why", "is", "are", "was", "were",
        "do", "does", "did", "can", "could", "would", "should", "tell", "please",
        "in", "on", "at", "to", "for", "of", "with", "by", "from", "the", "a", "an",
        "and", "or", "lives", "live", "living",
    }
    # Extract capitalized names / phrases
    candidates = []
    for m in re.finditer(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\b", query):
        phrase = m.group(0).strip()
        if phrase.lower() not in stopwords:
            candidates.append(phrase)

    for cand in candidates:
        fts_hits.extend(engine.search_fts(cand, limit=6))

    # Also search content words of the query (strip possessive 's so "serena's" -> "serena")
    clean_query = re.sub(r"['’]s\b", "", query)
    content_tokens = [w for w in re.findall(r"\w+", clean_query) if w.lower() not in stopwords and len(w) >= 3]
    if content_tokens:
        fts_hits.extend(engine.search_fts(" ".join(content_tokens), limit=6))

    # Exact node ID matches first (nodes_fts has `id UNINDEXED`, so IDs aren't found via FTS)
    id_seeds: List[Dict[str, Any]] = []
    seen_entity_ids = set()
    id_tokens = list(dict.fromkeys(
        t for t in re.findall(r"[A-Za-z0-9_-]+", clean_query)
        if "_" in t or "-" in t or len(t) >= 8
    ))
    if id_tokens:
        placeholders = ",".join("?" for _ in id_tokens)
        for row in engine.conn.execute(
            f"SELECT id, type, name, properties FROM nodes WHERE id IN ({placeholders})",
            id_tokens,
        ).fetchall():
            if row[0] not in seen_entity_ids:
                seen_entity_ids.add(row[0])
                id_seeds.append({
                    "id": row[0],
                    "type": row[1],
                    "name": row[2],
                    "properties": row[3],
                })

    # Prioritize exact/substring Person or Organization name matches for individual tokens
    # so lowercase entity names (e.g. "serena") aren't crowded out by short Topic titles
    entity_seeds: List[Dict[str, Any]] = []
    for tok in content_tokens:
        for row in engine.conn.execute(
            "SELECT id, type, name, properties FROM nodes "
            "WHERE type IN ('Person', 'Organization') AND lower(name) LIKE ? LIMIT 3",
            (f"%{tok.lower()}%",),
        ).fetchall():
            if row[0] not in seen_entity_ids:
                seen_entity_ids.add(row[0])
                entity_seeds.append({
                    "id": row[0],
                    "type": row[1],
                    "name": row[2],
                    "properties": row[3],
                })
        fts_hits.extend(engine.search_fts(tok, limit=3))

    # Deduplicate seeds while preserving order. If the user explicitly named node ID(s),
    # avoid diluting spreading activation with noisy generic FTS hits from words like "message".
    seen_seeds = set()
    seed_ids = []
    seed_pool = (id_seeds + entity_seeds) if id_seeds else (entity_seeds + fts_hits)
    for a in seed_pool:
        if a["type"] in ("ValueType",):
            continue
        if a["id"] not in seen_seeds:
            seen_seeds.add(a["id"])
            seed_ids.append(a["id"])

    if not seed_ids:
        return []

    # Run degree-normalized spreading activation with virtual schema edges & path traces
    if hasattr(engine, "spreading_activation"):
        activated = engine.spreading_activation(seed_ids[:8], max_depth=3, limit=20, include_schema=True)
        if activated:
            return activated

    return fts_hits[:20]


def run_test(engine: GraphEngine, query: str, allow_short_circuit: bool = True):
    print(f"\n{BOLD}{CYAN}{'=' * 75}{RESET}")
    print(f"{BOLD}🎯 TEST QUESTION:{RESET} {query}")
    print(f"{BOLD}{CYAN}{'=' * 75}{RESET}")

    # 1. Grounding
    t0 = time.time()
    anchors = extract_grounding_anchors(engine, query)
    t_grounding = time.time() - t0
    # Separate data entities from schema definitions
    schema_meta_types = {
        "Type", "NodeType", "RelationType", "DerivedRelation",
        "ValueType", "SchemaStream", "NamedQuery", "PathSummary", "QueryFunction",
    }
    data_anchors = [a for a in anchors if a.get("type") not in schema_meta_types]
    schema_anchors = [a for a in anchors if a.get("type") in schema_meta_types]

    def _clean_props(a: Dict[str, Any]) -> Dict[str, Any]:
        props = a.get("properties")
        if isinstance(props, str):
            props = json.loads(props or "{}")
        props = props or {}
        return {k: v for k, v in props.items() if not k.startswith("_") and k not in ("stream_id", "body_text", "text")}

    print(f"\n{BOLD}{MAGENTA}[1. Graph Grounding Context]{RESET} ({t_grounding * 1000:.1f}ms)")
    if data_anchors or schema_anchors:
        print(f"  Surfaced {len(data_anchors)} data node(s) (candidate answers / starting points):")
        for idx, a in enumerate(data_anchors, 1):
            p_clean = _clean_props(a)
            path_str = a.get("path", "")
            depth_str = f"d={a['depth']}, " if "depth" in a else ""
            path_part = f" | path: {path_str}" if path_str and path_str != a["name"] else ""
            print(f"    {DIM}{idx}.{RESET} [{a['type']}] {a['name']} ({depth_str}id: {a['id']}){path_part}: {p_clean}")
        if schema_anchors:
            print(f"  Surfaced {len(schema_anchors)} schema element(s) (use these to query for more of the same type):")
            for idx, a in enumerate(schema_anchors, 1):
                path_str = a.get("path", "")
                path_part = f" | {path_str}" if path_str and path_str != a["name"] else ""
                print(f"    {DIM}{idx}.{RESET} [{a['type']}] {a['name']} (id: {a['id']}){path_part}")
    else:
        print(f"  {YELLOW}No anchor entities found via FTS.{RESET}")

    # Build clearly separated data vs. schema context for Qwen
    anchor_parts = []
    if data_anchors:
        d_lines = []
        for a in data_anchors:
            p_clean = _clean_props(a)
            path_str = a.get("path", "")
            path_part = f" (via: {path_str})" if path_str and path_str != a["name"] else ""
            d_lines.append(f"- [{a['type']}] '{a['name']}' (id: '{a['id']}'){path_part}: {p_clean}")
        anchor_parts.append(
            "Activated Data Nodes & Traversal Paths (these specific nodes may be the answer, or 1-2 hops from it):\n"
            + "\n".join(d_lines)
        )
    if schema_anchors:
        s_lines = []
        for a in schema_anchors:
            p_clean = _clean_props(a)
            if a["type"] == "QueryFunction":
                params = p_clean.get("params", {})
                param_sig = ", ".join(f"{k}='...'" for k in params.keys())
                s_lines.append(f"- [Callable Procedure] CALL {a['id']}({param_sig}) YIELD * — {p_clean.get('description', '')}")
            else:
                s_lines.append(f"- [{a['type']}] '{a['name']}' (id: '{a['id']}'): {p_clean.get('description', '')}")
        anchor_parts.append(
            "Activated Schema & Procedures (use these NodeTypes, RelationTypes, and QueryFunctions to query for more records of the same type):\n"
            + "\n".join(s_lines)
        )
    anchor_str = ("\n\n".join(anchor_parts) + "\n\n") if anchor_parts else ""

    # 1b. Optional Fast Short-Circuit for obvious 1-2 hop entity lookups
    is_aggregate_query = bool(re.search(r"\b(how many|count|list all|all the|every|total|average|most|fewest)\b", query, re.IGNORECASE))
    if allow_short_circuit and data_anchors and not is_aggregate_query:
        t_sc = time.time()
        sc_resp = call_qwen([
            {
                "role": "system",
                "content": (
                    "You are a factual knowledge graph assistant. You are given activated graph nodes and 1-2 hop traversal paths.\n"
                    "If these activated nodes and paths COMPLETELY and UNAMBIGUOUSLY answer the user's question, output the concise final answer.\n"
                    "If ANY information might be missing, incomplete, or requires querying the full graph, reply with ONLY the exact token: NEED_CYPHER"
                ),
            },
            {
                "role": "user",
                "content": f"User Question: {query}\n\n{anchor_str}",
            },
        ], temperature=0.0, max_tokens=512, reasoning_effort="none")
        t_sc_elapsed = time.time() - t_sc
        if sc_resp and "NEED_CYPHER" not in sc_resp.upper():
            print(f"\n{BOLD}{GREEN}⚡ FAST SHORT-CIRCUIT ANSWER ({t_sc_elapsed:.2f}s):{RESET}\n{sc_resp}\n")
            return
        print(f"  {DIM}• Step-1 short-circuit deferred to Cypher ({t_sc_elapsed:.2f}s){RESET}")

    # 2. Dynamic Schema Discovery & Sufficiency Evaluation Loop
    # Use reasoning_effort="none" for trivial JSON schema-eval calls
    discoverer = SchemaDiscoverer(
        engine.conn,
        lambda msgs, temperature=0.0, max_tokens=1024: call_qwen(
            msgs, temperature=temperature, max_tokens=max_tokens, reasoning_effort="none"
        ),
    )
    try:
        discovered = discoverer.discover_schema(
            query,
            max_rounds=3,
            verbose=True,
            seed_anchors=anchors,
            fast_seeded=True,
        )
    except RuntimeError as e:
        print(f"\n{RED}❌ {e}{RESET}")
        return

    sys_prompt = (
        f"{discovered.schema_guide}\n\n{anchor_str}"
        "CRITICAL CYPHER RULES:\n"
        "- Follow the EXACT `[:relation]` and `:NodeType` chains shown in Known Relevant Graph Entities & Traversal Paths "
        "(for example, if a path shows `PostalAddress <-[:has_address]- Person` and `Street <-[:composed_of]- PostalAddress`, "
        "traverse through `:PostalAddress`—do NOT invent a 1-hop shortcut like `(Person)-[:lives_at]->(Street)`).\n"
        "- Use the exact `id` or `CONTAINS` on `name` from the surfaced entities.\n"
    )

    # 3. Text2Cypher Generation with Qwen (with Pre-Execution Schema Validation & Self-Healing Retry)
    print(f"\n{BOLD}{MAGENTA}[3. Cypher Query Generation via {MODEL_NAME}]{RESET}")
    max_retries = 2
    llm_messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": f"Write an openCypher query to answer: {query}"}
    ]

    cypher_query = ""
    for attempt in range(max_retries + 1):
        t1 = time.time()
        raw_cypher_resp = call_qwen(llm_messages, temperature=0.0, max_tokens=4096)
        t_llm1 = time.time() - t1

        # Extract Cypher block
        m_cypher = re.search(r"```(?:cypher)?\s*(.*?)\s*```", raw_cypher_resp, re.DOTALL | re.IGNORECASE)
        cypher_query = m_cypher.group(1).strip() if m_cypher else raw_cypher_resp.strip()
        print(f"  • Latency: {t_llm1:.2f}s")
        print(f"  • Generated Cypher:\n{CYAN}{cypher_query}{RESET}")

        # Pre-execution Schema Sanity Check
        schema_errors = engine.validate_cypher(cypher_query)
        if not schema_errors:
            break

        if attempt < max_retries:
            print(f"  {YELLOW}⚠️ Schema Validation Warning (Attempt {attempt + 1}/{max_retries + 1}):{RESET}")
            for err in schema_errors:
                print(f"    - {err}")
            print(f"  {DIM}Requesting self-correction from {MODEL_NAME}...{RESET}")
            llm_messages.append({"role": "assistant", "content": f"```cypher\n{cypher_query}\n```"})
            feedback = (
                "The openCypher query you generated contains schema errors:\n"
                + "\n".join(f"- {err}" for err in schema_errors)
                + "\nPlease rewrite the openCypher query, ensuring all properties and node labels strictly match the valid schema."
            )
            llm_messages.append({"role": "user", "content": feedback})
        else:
            print(f"  {RED}⚠️ Schema validation errors persisted after {max_retries + 1} attempts:{RESET}")
            for err in schema_errors:
                print(f"    - {err}")

    # 4. Database Execution + Fast Cypher-Only Repair Loop (before Synthesis)
    max_exec_retries = 2
    query_success = False
    result_rows = []
    error_msg = None

    for exec_attempt in range(max_exec_retries + 1):
        print(f"\n{BOLD}{MAGENTA}[4. Database Execution Against graph.db]{RESET}")
        t2 = time.time()
        query_success = False
        result_rows = []
        error_msg = None
        try:
            res = engine.execute_cypher(cypher_query)
            result_rows = res.rows
            query_success = True
            t_exec = time.time() - t2
            print(f"  ✅ Execution Succeeded in {t_exec * 1000:.1f}ms: {len(result_rows)} row(s) returned.")
            for idx, r in enumerate(result_rows[:10], 1):
                print(f"    Record {idx}: {json.dumps(r, default=str)}")
            if len(result_rows) > 10:
                print(f"    ... ({len(result_rows) - 10} more rows)")
        except Exception as e:
            t_exec = time.time() - t2
            error_msg = str(e)
            print(f"  ❌ Execution Failed in {t_exec * 1000:.1f}ms: {e}")

        if query_success and result_rows:
            break

        if exec_attempt < max_exec_retries:
            reason = f"failed with error: {error_msg}" if error_msg else "returned 0 rows"
            print(f"  {YELLOW}🔄 Query {reason}; requesting Cypher repair ({exec_attempt + 1}/{max_exec_retries})...{RESET}")
            # Keep context bounded: retain only the original [system, user] messages + latest failed query
            del llm_messages[2:]
            prev_q = cypher_query[:800] + ("..." if len(cypher_query) > 800 else "")
            llm_messages.append({"role": "assistant", "content": f"```cypher\n{prev_q}\n```"})
            llm_messages.append({
                "role": "user",
                "content": (
                    f"Executing that openCypher query {reason}.\n"
                    f"Original User Question: {query}\n"
                    "Do NOT drop relationship constraints from the user question just to get rows "
                    "(for example, if the question asks for someone's mom/mother, traverse `[:child_of]->(:Person {gender: 'female'})` "
                    "instead of querying the child directly). "
                    "Double-check the exact node IDs, relation directions, and property names from the schema and activated paths, "
                    "and output ONLY a corrected ```cypher ... ``` query."
                ),
            })
            t_rep = time.time()
            raw_rep = call_qwen(llm_messages, temperature=0.0, max_tokens=1536)
            m_rep = re.search(r"```(?:cypher)?\s*(.*?)\s*```", raw_rep, re.DOTALL | re.IGNORECASE)
            cypher_query = m_rep.group(1).strip() if m_rep else raw_rep.strip()
            print(f"  • Repair Latency: {time.time() - t_rep:.2f}s")
            print(f"  • Repaired Cypher:\n{CYAN}{cypher_query}{RESET}")
            val_errs = engine.validate_cypher(cypher_query)
            if val_errs:
                print(f"  {YELLOW}⚠️ Repaired Cypher validation warnings: {val_errs}{RESET}")

    # 5. Answer Synthesis
    print(f"\n{BOLD}{MAGENTA}[5. Answer Synthesis via {MODEL_NAME}]{RESET}")
    t3 = time.time()
    if query_success:
        def _truncate(val):
            if isinstance(val, str) and len(val) > 250:
                return val[:250] + "..."
            if isinstance(val, dict):
                return {k: _truncate(v) for k, v in val.items()}
            if isinstance(val, list):
                return [_truncate(x) for x in val[:25]]
            return val

        clean_rows = [_truncate(r) for r in result_rows[:25]]

        if len(result_rows) > 25:
            formatted_results = f"{json.dumps(clean_rows, default=str)}\n(Total {len(result_rows)} records returned. Above shows the first 25 records with text snippets.)"
        else:
            formatted_results = json.dumps(clean_rows, default=str)
        if len(formatted_results) > 12000:
            formatted_results = formatted_results[:12000] + "\n... (truncated)"
    else:
        formatted_results = f"Query failed with error: {error_msg}"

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
    answer = call_qwen([
        {
            "role": "system",
            "content": (
                "You are a helpful and factual knowledge graph assistant. "
                "Answer the user's question in clear, concise natural language relying strictly on the database query results. "
                "Do NOT output Cypher queries or code blocks."
            ),
        },
        {"role": "user", "content": synthesis_prompt},
    ], temperature=0.1, max_tokens=2048, reasoning_effort="none")
    t_llm2 = time.time() - t3
    print(f"  • Latency: {t_llm2:.2f}s")
    print(f"\n{BOLD}{GREEN}💡 FINAL ANSWER:{RESET}\n{answer}\n")


def main():
    parser = argparse.ArgumentParser(description="Test qwen3.8-27b on direct Text2Cypher + execution")
    parser.add_argument("query", nargs="?", default=None, help="Question to test")
    parser.add_argument("--batch", action="store_true", help="Run standard benchmark questions")
    parser.add_argument("--no-short-circuit", action="store_true", help="Always generate Cypher instead of short-circuiting Step 1")
    args = parser.parse_args()

    db_path = os.environ.get("GRAPH_DB_PATH") or (
        "/home/jweiss/workspace/graph/graph.db"
        if os.path.exists("/home/jweiss/workspace/graph/graph.db")
        else "graph.db"
    )
    engine = GraphEngine(db_path)

    allow_sc = not args.no_short_circuit
    if args.batch:
        test_queries = [
            "What is Joanne's phone number?",
            "Who are Serena's parents and siblings?",
            "How is Lisa Weiss related to Jeff Weiss?",
        ]
        for q in test_queries:
            run_test(engine, q, allow_short_circuit=allow_sc)
    elif args.query:
        run_test(engine, args.query, allow_short_circuit=allow_sc)
    else:
        # Default test
        run_test(engine, "Who are Serena's parents and siblings?", allow_short_circuit=allow_sc)


if __name__ == "__main__":
    main()
