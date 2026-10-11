#!/usr/bin/env python3
"""
Lightweight Web Server & API for Graph Node Explorer.
Zero external dependencies (uses standard library http.server).
Usage: python3 server.py [port] [db_path]
"""

import http.server
import json
import os
import socketserver
import sys
import urllib.parse

from graph_engine import GraphEngine
from sync import StreamSyncEngine

PORT = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 8080
DB_PATH = sys.argv[2] if len(sys.argv) > 2 else "graph.db"
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


class GraphServerHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=STATIC_DIR, **kwargs)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query)

        if path == "/api/graph":
            self._handle_get_graph(params)
        elif path == "/api/search":
            self._handle_search(params)
        elif path == "/api/vocabulary":
            self._handle_vocabulary()
        elif path == "/api/macros":
            self._handle_macros()
        elif path == "/api/sync/streams":
            self._handle_sync_streams()
        else:
            # Serve static files (index.html, js, css)
            if path == "/" or path == "":
                self.path = "/index.html"
            return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length) if content_length > 0 else b"{}"
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            data = {}

        if path == "/api/activation":
            self._handle_activation(data)
        elif path == "/api/macro-expand":
            self._handle_macro_expand(data)
        elif path == "/api/node":
            self._handle_upsert_node(data)
        elif path == "/api/edge":
            self._handle_upsert_edge(data)
        elif path == "/api/sync/manifests":
            self._handle_sync_manifests(data)
        elif path == "/api/sync/pull":
            self._handle_sync_pull(data)
        elif path == "/api/sync/push":
            self._handle_sync_push(data)
        else:
            self._send_json({"error": "Not found"}, status=404)

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _handle_get_graph(self, params):
        engine = GraphEngine(DB_PATH)
        mode = params.get("mode", ["all"])[0]  # all, data, schema

        if mode == "schema":
            sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation');"
        elif mode == "data":
            sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation');"
        else:
            sql_nodes = "SELECT id, type, name, properties FROM nodes;"

        node_rows = engine.conn.execute(sql_nodes).fetchall()
        node_ids = set()
        nodes = []
        for r in node_rows:
            node_ids.add(r["id"])
            nodes.append({
                "id": r["id"],
                "type": r["type"],
                "name": r["name"],
                "properties": json.loads(r["properties"] or "{}")
            })

        # Fetch edges where both source and target exist in returned nodes
        edge_rows = engine.conn.execute("SELECT source_id, target_id, relation, properties FROM edges;").fetchall()
        edges = []
        for r in edge_rows:
            if r["source_id"] in node_ids and r["target_id"] in node_ids:
                edges.append({
                    "source": r["source_id"],
                    "target": r["target_id"],
                    "relation": r["relation"],
                    "properties": json.loads(r["properties"] or "{}")
                })

        engine.close()
        self._send_json({"nodes": nodes, "edges": edges, "mode": mode})

    def _handle_search(self, params):
        query = params.get("q", [""])[0]
        engine = GraphEngine(DB_PATH)
        results = engine.search_fts(query, limit=10)
        engine.close()
        for r in results:
            r["properties"] = json.loads(r["properties"] or "{}")
        self._send_json({"results": results})

    def _handle_vocabulary(self):
        engine = GraphEngine(DB_PATH)
        vocab = engine.get_schema_vocabulary()
        engine.close()
        self._send_json(vocab)

    def _handle_macros(self):
        engine = GraphEngine(DB_PATH)
        engine.refresh_macro_cache()
        macros = engine._macro_cache
        engine.close()
        self._send_json({"macros": macros})

    def _handle_activation(self, data):
        anchor_ids = data.get("anchor_ids", [])
        max_depth = int(data.get("max_depth", 3))
        decay = float(data.get("decay", 0.5))
        cutoff = float(data.get("cutoff", 0.12))

        engine = GraphEngine(DB_PATH)
        hotspots = engine.spreading_activation(
            anchor_ids=anchor_ids,
            max_depth=max_depth,
            decay=decay,
            energy_cutoff=cutoff,
            limit=25
        )
        engine.close()
        self._send_json({"hotspots": hotspots})

    def _handle_macro_expand(self, data):
        query = data.get("query", "")
        engine = GraphEngine(DB_PATH)
        expanded = engine.expand_cypher_macros(query)
        engine.close()
        self._send_json({"original": query, "expanded": expanded})

    def _handle_upsert_node(self, data):
        engine = GraphEngine(DB_PATH)
        engine.upsert_node(
            node_id=data["id"],
            node_type=data["type"],
            name=data["name"],
            properties=data.get("properties", {})
        )
        engine.conn.commit()
        engine.close()
        self._send_json({"status": "ok", "id": data["id"]})

    def _handle_upsert_edge(self, data):
        engine = GraphEngine(DB_PATH)
        engine.upsert_edge(
            source_id=data["source_id"],
            target_id=data["target_id"],
            relation=data["relation"],
            properties=data.get("properties", {})
        )
        engine.conn.commit()
        engine.close()
        self._send_json({"status": "ok"})

    def _handle_sync_streams(self):
        engine = StreamSyncEngine(DB_PATH)
        streams = engine.list_streams()
        engine.close()
        self._send_json({"status": "ok", "streams": streams})

    def _handle_sync_manifests(self, data):
        stream_ids = data.get("streams")
        engine = StreamSyncEngine(DB_PATH)
        bundle = engine.get_manifests_bundle(stream_ids=stream_ids)
        engine.close()
        self._send_json({"status": "ok", "manifests": bundle["streams"]})

    def _handle_sync_pull(self, data):
        client_manifests = data.get("manifests", {})
        engine = StreamSyncEngine(DB_PATH)
        deltas = []
        for sid, c_man in client_manifests.items():
            delta = engine.compute_stream_delta(sid, target_manifest=c_man)
            deltas.append(delta)
        engine.close()
        self._send_json({"status": "ok", "deltas": deltas})

    def _handle_sync_push(self, data):
        deltas = data.get("deltas", [])
        engine = StreamSyncEngine(DB_PATH)
        results = []
        for delta in deltas:
            res = engine.apply_stream_delta(delta)
            results.append(res)
        engine.close()
        self._send_json({"status": "ok", "results": results})


def run_server():
    # Ensure database exists and is loaded
    if not os.path.exists(DB_PATH):
        print(f"Creating & bootstrapping initial database at {DB_PATH}...")
        engine = GraphEngine(DB_PATH)
        engine.init_schema()
        engine.load_bootstrap_ontology()
        engine.close()

    server_address = ("", PORT)
    # Enable address reuse so restarting works without port conflicts
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(server_address, GraphServerHandler) as httpd:
        print("==================================================")
        print("  Graph Node Explorer UI is running at:")
        print(f"  http://localhost:{PORT}")
        print("==================================================")
        print("Press Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server.")


if __name__ == "__main__":
    run_server()
