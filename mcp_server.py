#!/usr/bin/env python3
"""
Zero-Dependency Stdio MCP Server for Antigravity Property Graph Memory.
Exposes graph_discover, graph_query, graph_upsert, graph_upsert_node,
graph_upsert_edge, and graph_define_schema over JSON-RPC 2.0 stdio.
"""

import json
import os
import sys
from typing import Any, Dict, Optional

GRAPH_DIR = os.path.dirname(os.path.abspath(__file__))
MYBOT_DIR = os.path.abspath(os.path.join(GRAPH_DIR, "..", "mybot"))

if GRAPH_DIR not in sys.path:
    sys.path.insert(0, GRAPH_DIR)
if MYBOT_DIR not in sys.path and os.path.exists(MYBOT_DIR):
    sys.path.insert(0, MYBOT_DIR)

os.environ.setdefault("GRAPH_DB_PATH", os.path.join(GRAPH_DIR, "graph.db"))

from tools.graph import (  # noqa: E402
    graph_cleanup,
    graph_define_schema,
    graph_discover,
    graph_query,
    graph_upsert,
    graph_upsert_edge,
    graph_upsert_node,
)

TOOLS_SPEC = [
    {
        "name": "graph_discover",
        "description": (
            "Search and retrieve relevant graph schemas, NodeTypes, RelationTypes, QueryFunctions, "
            "and activated entities with multi-hop traversal paths using FTS5 + degree-normalized "
            "Spreading Activation. Call this FIRST before writing Cypher queries or creating nodes. "
            "Pass 'catalog' to list all schema domains."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "intent": {
                    "type": "string",
                    "description": "Natural language query, entity name, keywords, or 'catalog'.",
                }
            },
            "required": ["intent"],
        },
    },
    {
        "name": "graph_query",
        "description": (
            "Execute an openCypher query (MATCH ... WHERE ... RETURN ...) or composable procedure "
            "call (CALL ... YIELD ...) against the property graph database."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The openCypher query or CALL ... YIELD statement.",
                },
                "params": {
                    "type": "object",
                    "description": "Optional dictionary of query parameters.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "graph_upsert",
        "description": "Update or merge properties on an existing node by ID or name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": "The ID or exact/partial name of the existing node.",
                },
                "properties": {
                    "type": "object",
                    "description": "Key-value properties to merge into the node.",
                },
            },
            "required": ["node_id", "properties"],
        },
    },
    {
        "name": "graph_upsert_node",
        "description": (
            "Create or update an instance node of an existing declared NodeType in the graph. "
            "Rejects undeclared NodeTypes and schema metamodel types (use graph_define_schema after user approval)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {
                    "type": "string",
                    "description": "Deterministic ID for the node (e.g. 'person_jane_doe', 'task_fix_bug').",
                },
                "node_type": {
                    "type": "string",
                    "description": "Existing declared NodeType name (e.g. 'Person', 'Task', 'Goal', 'Concept').",
                },
                "name": {
                    "type": "string",
                    "description": "Human-readable name or title of the entity.",
                },
                "properties": {
                    "type": "object",
                    "description": "Optional dictionary of node properties.",
                },
            },
            "required": ["node_id", "node_type", "name"],
        },
    },
    {
        "name": "graph_upsert_edge",
        "description": (
            "Create or update a directed relationship edge (source_id)-[:relation]->(target_id) "
            "using an existing registered RelationType (e.g. 'part_of', 'references', 'composed_of', 'member_of')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "Source node ID."},
                "target_id": {"type": "string", "description": "Target node ID."},
                "relation": {"type": "string", "description": "Registered RelationType name."},
                "properties": {"type": "object", "description": "Optional dictionary of edge properties."},
            },
            "required": ["source_id", "target_id", "relation"],
        },
    },
    {
        "name": "graph_define_schema",
        "description": (
            "Create or update a schema definition (NodeType, RelationType, DerivedRelation, PathSummary, "
            "or SchemaStream). IMPORTANT: Always propose the schema to the user and get explicit approval "
            "BEFORE calling this tool."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["NodeType", "RelationType", "DerivedRelation", "PathSummary", "SchemaStream"],
                    "description": "Metamodel kind to define.",
                },
                "name": {"type": "string", "description": "Canonical name of the type or relation."},
                "description": {"type": "string", "description": "Semantic description."},
                "stream_id": {
                    "type": "string",
                    "description": "SchemaStream ID that owns this definition (e.g. 'stream_schema_core_v1').",
                },
                "fields": {
                    "type": "object",
                    "description": "For NodeType: map of field_name -> 'type (required/optional)'.",
                },
                "aliases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of synonyms/aliases.",
                },
                "format_string": {"type": "string", "description": "Optional display template (e.g. '$name')."},
                "inverse": {"type": "string", "description": "For RelationType: optional inverse relation name."},
                "symmetric": {"type": "boolean", "description": "Whether the relation is symmetric."},
                "pattern": {"type": "string", "description": "For DerivedRelation/PathSummary: Cypher pattern."},
                "half_life": {"type": "integer", "description": "Optional half-life in seconds."},
            },
            "required": ["kind", "name", "description"],
        },
    },
    {
        "name": "graph_cleanup",
        "description": "Preview or execute half-life cache cleanup of expired nodes/edges.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "n": {"type": "number", "description": "Number of half-lives elapsed threshold (default 7.0)."},
                "dry_run": {"type": "boolean", "description": "True to preview only, False to delete."},
                "node_types": {"type": "string", "description": "Optional comma-separated node types."},
            },
        },
    },
]


def handle_call_tool(name: str, arguments: Dict[str, Any]) -> str:
    args = arguments or {}
    if name == "graph_discover":
        return graph_discover(intent=args.get("intent", ""))
    elif name == "graph_query":
        return graph_query(query=args.get("query", ""), params=args.get("params"))
    elif name == "graph_upsert":
        return graph_upsert(node_id=args.get("node_id", ""), properties=args.get("properties") or {})
    elif name == "graph_upsert_node":
        return graph_upsert_node(
            node_id=args.get("node_id", ""),
            node_type=args.get("node_type", ""),
            name=args.get("name", ""),
            properties=args.get("properties"),
        )
    elif name == "graph_upsert_edge":
        return graph_upsert_edge(
            source_id=args.get("source_id", ""),
            target_id=args.get("target_id", ""),
            relation=args.get("relation", ""),
            properties=args.get("properties"),
        )
    elif name == "graph_define_schema":
        return graph_define_schema(
            kind=args.get("kind", ""),
            name=args.get("name", ""),
            description=args.get("description", ""),
            stream_id=args.get("stream_id", "stream_schema_core_v1"),
            fields=args.get("fields"),
            aliases=args.get("aliases"),
            format_string=args.get("format_string"),
            inverse=args.get("inverse"),
            symmetric=bool(args.get("symmetric", False)),
            pattern=args.get("pattern"),
            half_life=args.get("half_life"),
        )
    elif name == "graph_cleanup":
        return graph_cleanup(
            n=args.get("n", 7.0),
            dry_run=args.get("dry_run", True),
            node_types=args.get("node_types"),
        )
    else:
        raise ValueError(f"Unknown tool: {name}")


def handle_jsonrpc(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications (no id) do not receive a response
    if msg_id is None:
        return None

    if method == "initialize":
        client_Version = params.get("protocolVersion", "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": client_Version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "graph-memory", "version": "1.0.0"},
            },
        }
    elif method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    elif method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS_SPEC}}
    elif method == "tools/call":
        t_name = params.get("name", "")
        t_args = params.get("arguments") or {}
        try:
            text_out = handle_call_tool(t_name, t_args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": str(text_out)}],
                    "isError": False,
                },
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {e}"}],
                    "isError": True,
                },
            }
    else:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def main():
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    while True:
        line = stdin.readline()
        if not line:
            break
        stripped = line.strip()
        if not stripped:
            continue

        use_content_length = False
        if stripped.lower().startswith(b"content-length:"):
            use_content_length = True
            length = int(stripped.split(b":", 1)[1].strip())
            # Read remaining headers until blank line
            while True:
                hline = stdin.readline()
                if not hline or hline.strip() == b"":
                    break
            body = stdin.read(length)
        else:
            body = stripped

        try:
            msg = json.loads(body.decode("utf-8"))
        except Exception:
            continue

        resp = handle_jsonrpc(msg)
        if resp is not None:
            payload = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            if use_content_length:
                header = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                stdout.write(header + payload)
            else:
                stdout.write(payload + b"\n")
            stdout.flush()


if __name__ == "__main__":
    main()
