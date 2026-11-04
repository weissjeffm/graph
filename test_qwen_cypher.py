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
import urllib.request
from typing import Any, Dict, List, Optional

from graph_engine import GraphEngine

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


def call_qwen(messages: List[Dict[str, str]], temperature: float = 0.0, max_tokens: int = 4096, reasoning_effort: str = "low") -> str:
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
    with urllib.request.urlopen(req, timeout=180) as resp:
        data = json.loads(resp.read().decode("utf-8"))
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
    anchors = []
    stopwords = {"how", "what", "who", "where", "when", "why", "is", "are", "do", "does", "can", "could", "would", "tell", "please", "in"}
    # Extract capitalized names / phrases
    candidates = []
    for m in re.finditer(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\b", query):
        phrase = m.group(0).strip()
        if phrase.lower() not in stopwords:
            candidates.append(phrase)

    for cand in candidates:
        anchors.extend(engine.search_fts(cand, limit=4))

    # Also search full query
    anchors.extend(engine.search_fts(query, limit=4))

    # Deduplicate while preserving order
    seen = set()
    unique_anchors = []
    for a in anchors:
        if a["type"] in ("ValueType", "SchemaStream", "NodeType", "RelationType"):
            continue
        if a["id"] not in seen:
            seen.add(a["id"])
            unique_anchors.append(a)
    return unique_anchors[:8]


SCHEMA_GUIDE = """Database Schema Reference:
- Node Types:
  - (:Person {id, name, first_name, last_name, gender, birth_date})
  - (:PhoneNumber {id, name, line_number, e164})
  - (:EmailAddress {id, address, display_name})
  - (:PostalAddress {id, street_line1, address_type})
  - (:CalendarEvent {id, title, start_time, end_time, summary})
  - (:Message {id, text, timestamp, protocol, message_type})
  - (:City {id, name}), (:StateOrProvince {id, name}), (:Country {id, name})

- Relationships:
  - Communication:
    - (p:Person)-[:sent]->(m:Message)
    - (p:Person)-[:received]->(m:Message)
  - Reachability:
    - (p:Person)-[:reachable_by]->(c:PhoneNumber | EmailAddress)
    - (p:Person)-[:has_address]->(a:PostalAddress)
  - Family & Kinship:
    - (child:Person)-[:child_of]->(parent:Person)
    - (spouse1:Person)-[:spouse_of]-(spouse2:Person)
    - Siblings: connect through shared parents: (a:Person)-[:child_of]->(sharedParent:Person)<-[:child_of]-(b:Person) WHERE b.id <> a.id
    - Kinship paths: to find how two people are related, query:
      MATCH p = (a:Person {name: '...'})-[:child_of|parent_of|spouse_of*1..3]-(b:Person {name: '...'})
      RETURN p.summary, p.path
      (p.summary returns genealogical relationship titles like 'sister', 'brother', 'aunt', '1st_cousin').
  - Calendar:
    - (p:Person)-[:attends]->(e:CalendarEvent)

Rules:
1. Output ONLY the openCypher query or procedure call (e.g. MATCH ... RETURN ... or CALL procedure(...) YIELD ...) inside a ```cypher ... ``` code block.
2. If counting results from a procedure or query, invoke procedures directly and aggregate at the end (e.g. CALL query_family_cousins(first_name='Jeff') YIELD * RETURN count(*) AS first_cousin_count). Do NOT use CALL { ... } subqueries.
3. If the user's question implies a single entity (e.g. Joanne), ALWAYS include the subject entity's identifier/name (e.g. p.id, p.name) in the RETURN clause.
4. Use OPTIONAL MATCH for downstream hops so candidate entities lacking relationships are not silently filtered out.
5. Use collect(DISTINCT ...) for multi-valued aggregations like parents or siblings.
"""


def run_test(engine: GraphEngine, query: str):
    print(f"\n{BOLD}{CYAN}{'=' * 75}{RESET}")
    print(f"{BOLD}🎯 TEST QUESTION:{RESET} {query}")
    print(f"{BOLD}{CYAN}{'=' * 75}{RESET}")

    # 1. Grounding
    t0 = time.time()
    anchors = extract_grounding_anchors(engine, query)
    t_grounding = time.time() - t0
    print(f"\n{BOLD}{MAGENTA}[1. Graph Grounding Context]{RESET} ({t_grounding * 1000:.1f}ms)")
    if anchors:
        print(f"  Surfaced {len(anchors)} anchor entity(ies):")
        for idx, a in enumerate(anchors, 1):
            props = json.loads(a.get("properties") or "{}")
            p_clean = {k: v for k, v in props.items() if not k.startswith("_") and k != "stream_id"}
            print(f"    {DIM}{idx}.{RESET} [{a['type']}] {a['name']} (id: {a['id']}): {p_clean}")
    else:
        print(f"  {YELLOW}No anchor entities found via FTS.{RESET}")

    # Build prompt for Qwen
    anchor_str = ""
    if anchors:
        lines = []
        for a in anchors:
            props = json.loads(a.get("properties") or "{}")
            if a["type"] == "QueryFunction":
                params = props.get("params", {})
                param_sig = ", ".join(f"{k}='...'" for k in params.keys())
                lines.append(f"- [Callable Procedure] CALL {a['id']}({param_sig}) YIELD * — {props.get('description', '')}")
            else:
                p_clean = {k: v for k, v in props.items() if not k.startswith("_") and k != "stream_id"}
                lines.append(f"- [{a['type']}] '{a['name']}' (id: '{a['id']}'): {p_clean}")
        anchor_str = "Known Relevant Graph Entities & Callable Procedures:\n" + "\n".join(lines) + "\n\n"

    sys_prompt = f"{SCHEMA_GUIDE}\n{anchor_str}"

    # 2. Text2Cypher Generation with Qwen (with Pre-Execution Schema Validation & Self-Healing Retry)
    print(f"\n{BOLD}{MAGENTA}[2. Cypher Query Generation via {MODEL_NAME}]{RESET}")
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

    # 3. Database Execution
    print(f"\n{BOLD}{MAGENTA}[3. Database Execution Against graph.db]{RESET}")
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

    # 4. Answer Synthesis with Qwen
    print(f"\n{BOLD}{MAGENTA}[4. Answer Synthesis via {MODEL_NAME}]{RESET}")
    t3 = time.time()
    if query_success:
        if len(result_rows) > 40:
            formatted_results = f"{json.dumps(result_rows[:40], default=str)}\n(Total {len(result_rows)} records returned. Above shows the first 40 records.)"
        else:
            formatted_results = json.dumps(result_rows, default=str)
    else:
        formatted_results = f"Query failed with error: {error_msg}"

    synthesis_prompt = f"""User Question: {query}

Database Query Executed:
{cypher_query}

Database Results:
{formatted_results}

Instruction:
Answer the user's question clearly, concisely, and accurately based ONLY on the database query results.
If multiple distinct entities were returned for an implied singular referent (ambiguity), clearly explain the ambiguity and list the candidates.
If no records were found or the query failed, state what happened honestly.
"""
    answer = call_qwen([
        {"role": "system", "content": "You are a helpful and factual knowledge graph assistant. Rely strictly on the database query results."},
        {"role": "user", "content": synthesis_prompt}
    ], temperature=0.1, max_tokens=2048)
    t_llm2 = time.time() - t3
    print(f"  • Latency: {t_llm2:.2f}s")
    print(f"\n{BOLD}{GREEN}💡 FINAL ANSWER:{RESET}\n{answer}\n")


def main():
    parser = argparse.ArgumentParser(description="Test qwen3.8-27b on direct Text2Cypher + execution")
    parser.add_argument("query", nargs="?", default=None, help="Question to test")
    parser.add_argument("--batch", action="store_true", help="Run standard benchmark questions")
    args = parser.parse_args()

    db_path = os.environ.get("GRAPH_DB_PATH") or (
        "/home/jweiss/workspace/graph/graph.db"
        if os.path.exists("/home/jweiss/workspace/graph/graph.db")
        else "graph.db"
    )
    engine = GraphEngine(db_path)

    if args.batch:
        test_queries = [
            "What is Joanne's phone number?",
            "Who are Serena's parents and siblings?",
            "How is Lisa Weiss related to Jeff Weiss?",
        ]
        for q in test_queries:
            run_test(engine, q)
    elif args.query:
        run_test(engine, args.query)
    else:
        # Default test
        run_test(engine, "Who are Serena's parents and siblings?")


if __name__ == "__main__":
    main()
