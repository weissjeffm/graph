#!/usr/bin/env python3
"""
Evaluation script testing Gemma 2 27B (gemma-2-27b-it) via the Gemini / Google AI Studio API.
"""

import json
import os
import sys

import requests

from agent_harness import AgentGraphHarness

API_KEY = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
if len(sys.argv) > 1 and not API_KEY:
    API_KEY = sys.argv[1]

MODEL = os.environ.get("GEMINI_MODEL", "gemma-4-26b-a4b-it")


def call_gemma(prompt: str, api_key: str, model: str = MODEL) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 4096,
        },
    }
    resp = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=180)
    if resp.status_code != 200:
        raise RuntimeError(f"API Error ({resp.status_code}): {resp.text}")
    data = resp.json()
    candidates = data.get("candidates", [])
    if not candidates:
        raise RuntimeError(f"No response candidate: {data}")
    return candidates[0]["content"]["parts"][0]["text"]


def main():
    if not API_KEY:
        print("Error: GEMINI_API_KEY not set.")
        print("Usage: python3 test_gemma27b.py <API_KEY>  or  export GEMINI_API_KEY=...")
        sys.exit(1)

    print(f"=== Testing Open-Weights Model ({MODEL}) on Property Graph QA ===")
    harness = AgentGraphHarness("graph.db")

    question = (
        "Find all people in the database who have an address in Florida (FL), "
        "and list the city they live in along with any phone numbers on file for them."
    )
    print(f"Question: {question}\n")

    # Step 1: Catalog routing
    print(f"Step 1: Asking {MODEL} to select relevant SchemaStreams...")
    streams = harness.list_streams()
    catalog_str = json.dumps(streams, indent=2)

    prompt_step1 = (
        "You are an autonomous database query planner.\n"
        f"Given the following available SchemaStreams in our property graph:\n{catalog_str}\n\n"
        f'User Question: "{question}"\n\n'
        "Which SchemaStreams are required to answer this question?\n"
        "Output ONLY a valid JSON list of stream IDs without any preamble, explanation, or conversational markdown.\n"
        'Example: ["stream_schema_contacts_v1"]\n'
    )
    resp1 = call_gemma(prompt_step1, API_KEY)
    print(f"{MODEL} Raw Selection:\n{resp1.strip()}\n")

    clean_json = resp1.strip()
    if "```json" in clean_json:
        clean_json = clean_json.split("```json")[1].split("```")[0].strip()
    elif "```" in clean_json:
        clean_json = clean_json.split("```")[1].split("```")[0].strip()

    try:
        selected_streams = json.loads(clean_json)
    except Exception:
        selected_streams = [s["stream_id"] for s in streams if s["stream_id"] in resp1]

    print(f"Parsed Stream Selection: {selected_streams}\n")

    # Step 2: Fetch Schema
    print("Step 2: Fetching schema definitions for selected streams...")
    combined_schema = {"node_types": {}, "relations": {}}
    for sid in selected_streams:
        schema = harness.get_schema(sid, include_prerequisites=True)
        combined_schema["node_types"].update(schema["node_types"])
        combined_schema["relations"].update(schema["relations"])

    schema_str = json.dumps(combined_schema, indent=2)

    # Step 3: Ask Gemma 2 27B to write Cypher
    print("Step 3: Asking Gemma 2 27B to write Cypher query...")
    prompt_step2 = (
        "You are an expert Cypher query generator for a Property Graph database.\n"
        f"You have access to ONLY the following schema:\n{schema_str}\n\n"
        f'User Question: "{question}"\n\n'
        "Rules:\n"
        "1. Use ONLY the NodeTypes, property fields, and RelationTypes provided in the schema above.\n"
        "2. Note that addresses decompose: (:Person)-[:has_address]->(:PostalAddress)-[:composed_of]->(:City)-[:part_of]->(:StateOrProvince).\n"
        "3. Note that phones connect via: (:Person)-[:reachable_by]->(:PhoneNumber).\n"
        "4. Use standard MATCH clauses (do not use OPTIONAL MATCH; use MATCH or comma-separated MATCH patterns).\n"
        "5. Return the exact Cypher query inside a ```cypher code block.\n"
    )
    resp2 = call_gemma(prompt_step2, API_KEY)
    print(f"Model Response:\n{resp2.strip()}\n")

    import re

    def extract_cypher(text: str) -> str:
        blocks = re.findall(r"```(?:cypher)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
        if blocks:
            match_blocks = [b.strip() for b in blocks if "MATCH" in b.upper()]
            return match_blocks[-1] if match_blocks else blocks[-1].strip()
        m = re.search(r"(MATCH\s+.*?)(?:\n\n\w+|\Z)", text, re.DOTALL | re.IGNORECASE)
        return m.group(1).strip() if m else text.strip()

    cypher = extract_cypher(resp2)
    print(f"Extracted Cypher:\n{cypher}\n")

    # Step 4: Execute on graph.db
    print("Step 4: Executing query on graph.db...")
    exec_res = harness.execute_cypher(cypher)
    if exec_res["success"]:
        print(f"SUCCESS! Query returned {exec_res['row_count']} rows:")
        for r in exec_res["rows"]:
            print(f"  {r}")
    else:
        print(f"Initial Query Failed: {exec_res['error']}")
        print("Initiating Agentic Feedback Loop to repair query...")
        prompt_repair = (
            f"The Cypher query you provided:\n```cypher\n{cypher}\n```\n"
            f"Failed execution with error:\n{exec_res['error']}\n\n"
            "Please fix the query according to the schema and engine rules. "
            "Return the corrected query in a ```cypher code block."
        )
        resp_repair = call_gemma(prompt_repair, API_KEY)
        print(f"Model Repair Response:\n{resp_repair.strip()}\n")
        repaired_cypher = extract_cypher(resp_repair)
        print(f"Extracted Repaired Cypher:\n{repaired_cypher}\n")
        exec_res = harness.execute_cypher(repaired_cypher)
        if exec_res["success"]:
            print(f"REPAIR SUCCESS! Query returned {exec_res['row_count']} rows:")
            for r in exec_res["rows"]:
                print(f"  {r}")
        else:
            print(f"Repair Execution Failed: {exec_res['error']}")


if __name__ == "__main__":
    main()
