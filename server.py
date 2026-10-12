#!/usr/bin/env python3
"""
Lightweight Web Server & API for Graph Node Explorer.
Zero external dependencies (uses standard library http.server).
Usage: python3 server.py [port] [db_path]
"""

import argparse
import http.server
import json
import os
import socketserver
import sys
import urllib.parse

from graph_engine import GraphEngine
from sync import StreamSyncEngine

PORT = 8080
DB_PATH = "graph.db"
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


class GraphServerHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=STATIC_DIR, **kwargs)

    @classmethod
    def get_db_path(cls):
        return getattr(cls, "db_path", DB_PATH)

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
        engine = GraphEngine(self.get_db_path())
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
        engine = GraphEngine(self.get_db_path())
        results = engine.search_fts(query, limit=10)
        engine.close()
        for r in results:
            r["properties"] = json.loads(r["properties"] or "{}")
        self._send_json({"results": results})

    def _handle_vocabulary(self):
        engine = GraphEngine(self.get_db_path())
        vocab = engine.get_schema_vocabulary()
        engine.close()
        self._send_json(vocab)

    def _handle_macros(self):
        engine = GraphEngine(self.get_db_path())
        engine.refresh_macro_cache()
        macros = engine._macro_cache
        engine.close()
        self._send_json({"macros": macros})

    def _handle_activation(self, data):
        anchor_ids = data.get("anchor_ids", [])
        max_depth = int(data.get("max_depth", 3))
        decay = float(data.get("decay", 0.5))
        cutoff = float(data.get("cutoff", 0.12))

        engine = GraphEngine(self.get_db_path())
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
        engine = GraphEngine(self.get_db_path())
        expanded = engine.expand_cypher_macros(query)
        engine.close()
        self._send_json({"original": query, "expanded": expanded})

    def _handle_upsert_node(self, data):
        engine = GraphEngine(self.get_db_path())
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
        engine = GraphEngine(self.get_db_path())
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
        engine = StreamSyncEngine(self.get_db_path())
        streams = engine.list_streams()
        engine.close()
        self._send_json({"status": "ok", "streams": streams})

    def _handle_sync_manifests(self, data):
        stream_ids = data.get("streams")
        engine = StreamSyncEngine(self.get_db_path())
        bundle = engine.get_manifests_bundle(stream_ids=stream_ids)
        engine.close()
        self._send_json({"status": "ok", "manifests": bundle["streams"]})

    def _handle_sync_pull(self, data):
        client_manifests = data.get("manifests", {})
        engine = StreamSyncEngine(self.get_db_path())
        deltas = []
        for sid, c_man in client_manifests.items():
            delta = engine.compute_stream_delta(sid, target_manifest=c_man)
            deltas.append(delta)
        engine.close()
        self._send_json({"status": "ok", "deltas": deltas})

    def _handle_sync_push(self, data):
        deltas = data.get("deltas", [])
        engine = StreamSyncEngine(self.get_db_path())
        results = []
        for delta in deltas:
            res = engine.apply_stream_delta(delta)
            results.append(res)
        engine.close()
        self._send_json({"status": "ok", "results": results})


def parse_server_args(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(
        description="Lightweight Web Server & API for Graph Node Explorer",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("pos1", nargs="?", default=None, help="Port number or database file path (positional)")
    parser.add_argument("pos2", nargs="?", default=None, help="Database file path or port number (positional)")
    parser.add_argument("-p", "--port", type=int, default=None, help="Port to listen on (e.g. --port 8085 or -p 8085)")
    parser.add_argument("-d", "--db", "--db-path", dest="db_path", default=None, help="Database path (default: graph.db)")
    parser.add_argument("-H", "--host", default="", help="Host interface to bind (default: '' for all interfaces)")

    args = parser.parse_args(argv)

    port = args.port
    db_path = args.db_path

    # Positional fallback (allows e.g. 'python3 server.py 8085' or 'python3 server.py 8085 mydb.db' or 'python3 server.py mydb.db 8085')
    for pos in [args.pos1, args.pos2]:
        if pos is not None:
            if pos.isdigit() and port is None:
                port = int(pos)
            elif not pos.isdigit() and db_path is None:
                db_path = pos

    port = port if port is not None else 8080
    db_path = db_path or "graph.db"
    return port, db_path, args.host


def run_server(port=None, db_path=None, host=""):
    global PORT, DB_PATH

    if port is None or db_path is None:
        cli_port, cli_db_path, cli_host = parse_server_args()
        if port is None:
            port = cli_port
        if db_path is None:
            db_path = cli_db_path
        if not host:
            host = cli_host

    PORT = port
    DB_PATH = db_path
    GraphServerHandler.db_path = db_path

    # Ensure database exists and is loaded
    if not os.path.exists(db_path):
        print(f"Creating & bootstrapping initial database at {db_path}...")
        engine = GraphEngine(db_path)
        engine.init_schema()
        engine.load_bootstrap_ontology()
        engine.close()

    server_address = (host, port)
    # Enable address reuse so restarting works without port conflicts
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(server_address, GraphServerHandler) as httpd:
        host_display = host if host else "localhost"
        print("==================================================")
        print("  Graph Node Explorer UI is running at:")
        print(f"  http://{host_display}:{port}")
        print(f"  Database: {db_path}")
        print("==================================================")
        print("Press Ctrl+C to stop.")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server.")


if __name__ == "__main__":
    run_server()
