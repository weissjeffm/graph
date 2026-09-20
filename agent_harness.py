#!/usr/bin/env python3
"""
Agent Query Harness for Antigravity Property Graph.

Provides an isolated, step-by-step API for LLM agents to:
1. Discover available SchemaStreams without loading full graph into context.
2. Fetch schema definitions (NodeTypes, RelationTypes, properties, dependencies) for selected streams.
3. Execute Cypher queries against the property graph with compiler error feedback.
"""

import argparse
import json
import os
from typing import Any, Dict, List

from graph_engine import GraphEngine

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")


class AgentGraphHarness:
    """Tool harness exposing a clean, token-efficient query interface for AI agents."""

    def __init__(self, db_path: str = DEFAULT_DB):
        self.db_path = db_path
        self.engine = GraphEngine(db_path)

    def list_streams(self) -> List[Dict[str, Any]]:
        """
        Returns a high-level catalog of all available SchemaStreams in the graph.
        Use this first to determine which streams are relevant to a user's question.
        """
        streams = self.engine.get_schema_streams()
        catalog = []
        for s in streams:
            sid = s["id"]
            if sid.startswith("stream_schema_"):
                catalog.append(
                    {
                        "stream_id": sid,
                        "name": s["name"],
                        "icon": s.get("icon", "📦"),
                        "description": s.get("description", ""),
                        "prerequisites": s.get("dependencies", []),
                    }
                )
        return catalog

    def get_schema(self, stream_id: str, include_prerequisites: bool = True) -> Dict[str, Any]:
        """
        Returns detailed schema definitions for a given stream, including declared
        NodeTypes (with property fields), RelationTypes (with descriptions/inverses),
        and prerequisite dependencies.
        """
        all_stream_ids = [stream_id]
        if include_prerequisites:
            all_stream_ids.extend(self.engine.get_stream_dependencies(stream_id))

        result: Dict[str, Any] = {
            "requested_stream": stream_id,
            "included_streams": all_stream_ids,
            "node_types": {},
            "relations": {},
            "functions": {},
        }

        for sid in all_stream_ids:
            t_sql = """
                SELECT n.name, n.properties FROM edges e
                JOIN nodes n ON e.target_id = n.id
                WHERE e.source_id = ? AND e.relation = 'defines_type';
            """
            for r in self.engine.conn.execute(t_sql, (sid,)).fetchall():
                props = json.loads(r["properties"] or "{}")
                result["node_types"][r["name"]] = {
                    "defined_by": sid,
                    "fields": props.get("fields", {}),
                    "description": props.get("description", ""),
                }

            r_sql = """
                SELECT n.name, n.properties FROM edges e
                JOIN nodes n ON e.target_id = n.id
                WHERE e.source_id = ? AND e.relation = 'defines_relation';
            """
            for r in self.engine.conn.execute(r_sql, (sid,)).fetchall():
                props = json.loads(r["properties"] or "{}")
                result["relations"][r["name"]] = {
                    "defined_by": sid,
                    "description": props.get("description", ""),
                    "inverse": props.get("inverse", ""),
                    "symmetric": props.get("symmetric", False),
                }

            f_sql = """
                SELECT n.name, n.properties FROM edges e
                JOIN nodes n ON e.target_id = n.id
                WHERE e.source_id = ? AND e.relation = 'defines_function';
            """
            for r in self.engine.conn.execute(f_sql, (sid,)).fetchall():
                props = json.loads(r["properties"] or "{}")
                result["functions"][r["name"]] = {
                    "defined_by": sid,
                    "description": props.get("description", ""),
                    "params": props.get("params", {}),
                    "returns": props.get("returns", {}),
                    "example_call": props.get("example_call", ""),
                }

        return result

    def get_callable_tools(self, stream_id: str = None) -> List[Dict[str, Any]]:
        """
        Returns JSON tool calling schemas directly from QueryFunction graph nodes,
        compatible with OpenAI, Anthropic, and Gemini function calling interfaces.
        """
        return self.engine.get_callable_functions_schema(stream_id=stream_id)

    def execute_cypher(self, query: str) -> Dict[str, Any]:
        """
        Executes a Cypher query against the property graph.
        Returns columns and matching rows, or detailed error if execution fails.
        """
        clean_query = query.strip()
        try:
            res = self.engine.execute_cypher(clean_query)
            return {
                "success": True,
                "row_count": len(res.rows),
                "columns": res.columns,
                "rows": res.rows,
                "error": None,
            }
        except Exception as e:
            return {
                "success": False,
                "row_count": 0,
                "columns": [],
                "rows": [],
                "error": str(e),
            }


def main():
    parser = argparse.ArgumentParser(description="Agent Graph Query Harness CLI")
    parser.add_argument("--db", default=DEFAULT_DB, help="Path to SQLite property graph database")
    parser.add_argument("--list-streams", action="store_true", help="List all available SchemaStreams")
    parser.add_argument("--list-functions", action="store_true", help="List all callable QueryFunctions")
    parser.add_argument("--get-tools", action="store_true", help="Export LLM tool definitions for all functions")
    parser.add_argument("--get-schema", metavar="STREAM_ID", help="Fetch schema for a specific stream ID")
    parser.add_argument("--query", metavar="CYPHER", help="Execute a Cypher query")

    args = parser.parse_args()
    harness = AgentGraphHarness(args.db)

    if args.list_streams:
        streams = harness.list_streams()
        print(json.dumps(streams, indent=2))
    elif args.list_functions:
        funcs = harness.engine.get_query_functions()
        print(json.dumps(funcs, indent=2))
    elif args.get_tools:
        tools = harness.get_callable_tools()
        print(json.dumps(tools, indent=2))
    elif args.get_schema:
        schema = harness.get_schema(args.get_schema)
        print(json.dumps(schema, indent=2))
    elif args.query:
        result = harness.execute_cypher(args.query)
        print(json.dumps(result, indent=2, default=str))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
