#!/usr/bin/env python3
"""
Graph Stream Synchronization Engine (CRDT / Set-Reconciliation Protocol).

Provides append-only and LWW-reconciled stream synchronization across hosts
and database files for the Antigravity Property Graph.

Core Capabilities:
1. Stream-Partitioned Export & Ingestion (SchemaStream and DataStream).
2. CRDT Set-Reconciliation (StreamManifest digest exchange before data transfer).
3. Delta Computation: Only transmits new, updated, or missing nodes and edges.
4. Cross-Stream Foreign Key Safety: Ingests referenced stubs for dangling endpoints.
5. Topological Dependency Ordering: Automatically orders schema prerequisites.
6. Multi-Transport: Local DB-to-DB, Export/Import Bundle, and Remote HTTP Client/Server.
7. Zero external dependencies (uses standard library sqlite3, json, hashlib, urllib).
"""

import argparse
import gzip
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple, Union

try:
    from graph_engine import GraphEngine
except ImportError:
    GraphEngine = None


# --- 1. DATA MODELS & SERIALIZATION ---

def _normalize_json(val: Any) -> str:
    """Returns canonical sorted JSON string for deterministic hashing and comparisons."""
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            return val
    return json.dumps(val, sort_keys=True, separators=(',', ':'))


def _compute_node_hash(node_type: str, name: str, properties: Any) -> str:
    """Computes SHA-256 fingerprint for a node's semantic content."""
    canon_props = _normalize_json(properties)
    content = f"{node_type}:{name}:{canon_props}"
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def _compute_edge_hash(source_id: str, relation: str, target_id: str, properties: Any) -> str:
    """Computes SHA-256 fingerprint for an edge's semantic content."""
    canon_props = _normalize_json(properties)
    content = f"{source_id}:{relation}:{target_id}:{canon_props}"
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


def _edge_key(source_id: str, relation: str, target_id: str, properties: Any) -> str:
    """Deterministic primary key representation for an edge."""
    eh = _compute_edge_hash(source_id, relation, target_id, properties)
    return f"{source_id}|{relation}|{target_id}|{eh[:8]}"


# --- 2. STREAM SYNC ENGINE ---

class StreamSyncEngine:
    """
    Core engine managing stream extraction, manifest digests, delta reconciliation,
    and CRDT Last-Write-Wins (LWW) graph merges.
    """

    def __init__(self, db_or_conn: Union[str, sqlite3.Connection]):
        self._db_path = db_or_conn if isinstance(db_or_conn, str) else None
        self._conn = db_or_conn if isinstance(db_or_conn, sqlite3.Connection) else None

    def get_connection(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def close(self):
        if self._db_path and self._conn is not None:
            self._conn.close()
            self._conn = None

    def _fetch_stream_nodes(self, conn: sqlite3.Connection, stream_id: str) -> List[sqlite3.Row]:
        """Fetches nodes associated with a stream by identity_id or legacy properties."""
        is_unpart = stream_id == "__unpartitioned__"
        has_id_tbl = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities';").fetchone())
        has_node_ident = bool(conn.execute("SELECT 1 FROM pragma_table_info('nodes') WHERE name='identity_id';").fetchone())

        ident_id = None
        if has_id_tbl and not is_unpart:
            i_row = conn.execute("SELECT id FROM identities WHERE identifier = ?;", (stream_id,)).fetchone()
            if i_row:
                ident_id = i_row["id"]

        if is_unpart:
            if has_node_ident:
                return conn.execute("""
                    SELECT id, type, name, properties, created_at, updated_at
                    FROM nodes
                    WHERE identity_id IS NULL AND json_extract(properties, '$.stream_id') IS NULL;
                """).fetchall()
            else:
                return conn.execute("""
                    SELECT id, type, name, properties, created_at, updated_at
                    FROM nodes
                    WHERE json_extract(properties, '$.stream_id') IS NULL;
                """).fetchall()
        else:
            if has_node_ident and ident_id is not None:
                return conn.execute("""
                    SELECT id, type, name, properties, created_at, updated_at
                    FROM nodes
                    WHERE identity_id = ? OR json_extract(properties, '$.stream_id') = ? OR id = ?;
                """, (ident_id, stream_id, stream_id)).fetchall()
            else:
                return conn.execute("""
                    SELECT id, type, name, properties, created_at, updated_at
                    FROM nodes
                    WHERE json_extract(properties, '$.stream_id') = ? OR id = ?;
                """, (stream_id, stream_id)).fetchall()

    def _fetch_stream_edges(self, conn: sqlite3.Connection, stream_id: str) -> List[sqlite3.Row]:
        """Fetches edges associated with a stream by identity_id or legacy properties."""
        is_unpart = stream_id == "__unpartitioned__"
        has_id_tbl = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities';").fetchone())
        has_edge_ident = bool(conn.execute("SELECT 1 FROM pragma_table_info('edges') WHERE name='identity_id';").fetchone())

        ident_id = None
        if has_id_tbl and not is_unpart:
            i_row = conn.execute("SELECT id FROM identities WHERE identifier = ?;", (stream_id,)).fetchone()
            if i_row:
                ident_id = i_row["id"]

        if is_unpart:
            if has_edge_ident:
                return conn.execute("""
                    SELECT source_id, target_id, relation, properties, created_at
                    FROM edges
                    WHERE identity_id IS NULL AND json_extract(properties, '$.stream_id') IS NULL;
                """).fetchall()
            else:
                return conn.execute("""
                    SELECT source_id, target_id, relation, properties, created_at
                    FROM edges
                    WHERE json_extract(properties, '$.stream_id') IS NULL;
                """).fetchall()
        else:
            if has_edge_ident and ident_id is not None:
                return conn.execute("""
                    SELECT source_id, target_id, relation, properties, created_at
                    FROM edges
                    WHERE identity_id = ?
                       OR json_extract(properties, '$.stream_id') = ?
                       OR (source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_query', 'defines_function', 'defines_summary', 'depends_on'));
                """, (ident_id, stream_id, stream_id)).fetchall()
            else:
                return conn.execute("""
                    SELECT source_id, target_id, relation, properties, created_at
                    FROM edges
                    WHERE json_extract(properties, '$.stream_id') = ?
                       OR (source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_query', 'defines_function', 'defines_summary', 'depends_on'));
                """, (stream_id, stream_id)).fetchall()

    # --- Discovery & Cataloging ---

    def list_streams(self) -> List[Dict[str, Any]]:
        """
        Discovers all streams present in the graph database.
        Returns catalog with stream_id, type, name, node_count, and edge_count.
        """
        conn = self.get_connection()
        should_close = self._conn is None

        try:
            # 1. Registered Stream nodes
            stream_sql = """
                SELECT id, type, name, properties
                FROM nodes
                WHERE type LIKE '%Stream' OR id LIKE 'stream_%'
                ORDER BY name ASC;
            """
            stream_rows = conn.execute(stream_sql).fetchall()
            streams_by_id: Dict[str, Dict[str, Any]] = {}

            for r in stream_rows:
                sid = r["id"]
                props = json.loads(r["properties"] or "{}")
                streams_by_id[sid] = {
                    "stream_id": sid,
                    "stream_type": r["type"],
                    "name": r["name"] or sid,
                    "description": props.get("description", ""),
                    "dependencies": props.get("dependencies", []),
                    "icon": props.get("icon", "📦"),
                }

            has_id_tbl = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities';").fetchone())
            has_node_ident = bool(conn.execute("SELECT 1 FROM pragma_table_info('nodes') WHERE name='identity_id';").fetchone())
            has_edge_ident = bool(conn.execute("SELECT 1 FROM pragma_table_info('edges') WHERE name='identity_id';").fetchone())

            if has_id_tbl:
                i_rows = conn.execute("SELECT id, identifier, kind, pubkey FROM identities;").fetchall()
                for ir in i_rows:
                    ident = ir["identifier"]
                    if ident not in streams_by_id:
                        kind = ir["kind"] or "stream"
                        streams_by_id[ident] = {
                            "stream_id": ident,
                            "stream_type": "IdentityStream" if kind == "stream" else f"{kind.capitalize()}Stream",
                            "name": ident,
                            "description": f"Authenticated {kind} identity: {ident}",
                            "dependencies": [],
                            "icon": "🔐" if ir["pubkey"] else "📦",
                        }

            # 2. Count nodes per stream_id
            if has_id_tbl and has_node_ident:
                node_counts = conn.execute("""
                    SELECT COALESCE(i.identifier, json_extract(n.properties, '$.stream_id')) AS sid, count(*) AS cnt
                    FROM nodes n
                    LEFT JOIN identities i ON n.identity_id = i.id
                    GROUP BY sid;
                """).fetchall()
            else:
                node_counts = conn.execute("""
                    SELECT json_extract(properties, '$.stream_id') AS sid, count(*) AS cnt
                    FROM nodes
                    GROUP BY sid;
                """).fetchall()

            for r in node_counts:
                sid = r["sid"]
                if sid:
                    if sid not in streams_by_id:
                        streams_by_id[sid] = {
                            "stream_id": sid,
                            "stream_type": "DataStream" if sid.startswith("stream_data_") else "SchemaStream",
                            "name": sid,
                            "description": "",
                            "dependencies": [],
                            "icon": "📦",
                        }
                    streams_by_id[sid]["node_count"] = r["cnt"]

            # 3. Count edges per stream_id
            if has_id_tbl and has_edge_ident:
                edge_counts = conn.execute("""
                    SELECT COALESCE(i.identifier, json_extract(e.properties, '$.stream_id')) AS sid, count(*) AS cnt
                    FROM edges e
                    LEFT JOIN identities i ON e.identity_id = i.id
                    GROUP BY sid;
                """).fetchall()
            else:
                edge_counts = conn.execute("""
                    SELECT json_extract(properties, '$.stream_id') AS sid, count(*) AS cnt
                    FROM edges
                    GROUP BY sid;
                """).fetchall()

            for r in edge_counts:
                sid = r["sid"]
                if sid and sid in streams_by_id:
                    streams_by_id[sid]["edge_count"] = r["cnt"]

            # Fill missing zero counts
            for sid, sinfo in streams_by_id.items():
                sinfo.setdefault("node_count", 0)
                sinfo.setdefault("edge_count", 0)

            # Check for unpartitioned entities (stream_id IS NULL)
            if has_id_tbl and has_node_ident:
                unpart_nodes = conn.execute(
                    "SELECT count(*) AS cnt FROM nodes WHERE identity_id IS NULL AND json_extract(properties, '$.stream_id') IS NULL;"
                ).fetchone()["cnt"]
            else:
                unpart_nodes = conn.execute(
                    "SELECT count(*) AS cnt FROM nodes WHERE json_extract(properties, '$.stream_id') IS NULL;"
                ).fetchone()["cnt"]

            if has_id_tbl and has_edge_ident:
                unpart_edges = conn.execute(
                    "SELECT count(*) AS cnt FROM edges WHERE identity_id IS NULL AND json_extract(properties, '$.stream_id') IS NULL;"
                ).fetchone()["cnt"]
            else:
                unpart_edges = conn.execute(
                    "SELECT count(*) AS cnt FROM edges WHERE json_extract(properties, '$.stream_id') IS NULL;"
                ).fetchone()["cnt"]

            results = list(streams_by_id.values())
            if unpart_nodes > 0 or unpart_edges > 0:
                results.append({
                    "stream_id": "__unpartitioned__",
                    "stream_type": "LegacyStream",
                    "name": "Legacy Unpartitioned Entities",
                    "description": "Historical nodes and edges lacking an explicit stream_id",
                    "dependencies": [],
                    "icon": "🗄️",
                    "node_count": unpart_nodes,
                    "edge_count": unpart_edges,
                })

            return results
        finally:
            if should_close:
                conn.close()

    def get_stream_dependencies(self, stream_id: str) -> List[str]:
        """Returns ordered prerequisites for a given stream."""
        conn = self.get_connection()
        should_close = self._conn is None
        try:
            # Check edge-based dependencies
            rows = conn.execute(
                "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'depends_on' ORDER BY target_id ASC;",
                (stream_id,)
            ).fetchall()
            deps = [r["target_id"] for r in rows]
            if not deps:
                # Check property-based dependencies
                p_row = conn.execute("SELECT properties FROM nodes WHERE id = ?;", (stream_id,)).fetchone()
                if p_row:
                    props = json.loads(p_row["properties"] or "{}")
                    deps = props.get("dependencies", [])
            return deps
        finally:
            if should_close:
                conn.close()

    def order_streams_by_dependencies(self, stream_ids: List[str]) -> List[str]:
        """Topologically sorts requested streams so prerequisites strictly precede dependents."""
        deps_map: Dict[str, Set[str]] = {}
        for sid in stream_ids:
            if sid == "__unpartitioned__":
                deps_map[sid] = set()
                continue
            direct_deps = set(self.get_stream_dependencies(sid))
            # Only consider dependencies in the requested stream set
            deps_map[sid] = direct_deps.intersection(stream_ids)

        ordered: List[str] = []
        visited: Set[str] = set()
        visiting: Set[str] = set()

        def visit(n: str):
            if n in visiting:
                # Cycle detected: break loop deterministically
                return
            if n not in visited:
                visiting.add(n)
                for dep in sorted(deps_map.get(n, set())):
                    visit(dep)
                visiting.remove(n)
                visited.add(n)
                ordered.append(n)

        for sid in sorted(stream_ids):
            visit(sid)
        return ordered

    # --- CRDT Manifest & Digest Generation ---

    def get_stream_manifest(self, stream_id: str, include_items: bool = True) -> Dict[str, Any]:
        """
        Computes a cryptographic manifest digest for a stream.
        Enables O(1) identity checking and fine-grained set difference.
        """
        conn = self.get_connection()
        should_close = self._conn is None

        try:
            is_unpart = stream_id == "__unpartitioned__"

            # 1. Fetch Stream Node
            stream_node_data = None
            if not is_unpart:
                s_row = conn.execute("SELECT id, type, name, properties, created_at, updated_at FROM nodes WHERE id = ?;", (stream_id,)).fetchone()
                if s_row:
                    stream_node_data = {
                        "id": s_row["id"],
                        "type": s_row["type"],
                        "name": s_row["name"],
                        "properties": json.loads(s_row["properties"] or "{}"),
                        "created_at": s_row["created_at"],
                        "updated_at": s_row["updated_at"],
                    }

            # 2. Fetch Nodes
            node_rows = self._fetch_stream_nodes(conn, stream_id)

            nodes_digest: Dict[str, Dict[str, Any]] = {}
            max_updated_at = 0
            node_hashes = []

            for r in node_rows:
                nid = r["id"]
                u = r["updated_at"] or 0
                if u > max_updated_at:
                    max_updated_at = u
                nh = _compute_node_hash(r["type"], r["name"], r["properties"])
                node_hashes.append(f"{nid}:{nh}")
                if include_items:
                    nodes_digest[nid] = {"u": u, "h": nh}

            # 3. Fetch Edges
            edge_rows = self._fetch_stream_edges(conn, stream_id)

            edges_digest: Dict[str, Dict[str, Any]] = {}
            edge_hashes = []

            for r in edge_rows:
                c = r["created_at"] or 0
                if c > max_updated_at:
                    max_updated_at = c
                ekey = _edge_key(r["source_id"], r["relation"], r["target_id"], r["properties"])
                eh = _compute_edge_hash(r["source_id"], r["relation"], r["target_id"], r["properties"])
                edge_hashes.append(f"{ekey}:{eh}")
                if include_items:
                    edges_digest[ekey] = {"c": c, "h": eh}

            # 4. Overall Stream Hash
            node_hashes.sort()
            edge_hashes.sort()
            combined_hash = hashlib.sha256(
                f"{''.join(node_hashes)}|{''.join(edge_hashes)}".encode("utf-8")
            ).hexdigest()

            dependencies = []
            if stream_node_data:
                dependencies = stream_node_data["properties"].get("dependencies", [])

            manifest = {
                "stream_id": stream_id,
                "stream_type": stream_node_data["type"] if stream_node_data else ("LegacyStream" if is_unpart else "DataStream"),
                "name": stream_node_data["name"] if stream_node_data else stream_id,
                "node_count": len(node_rows),
                "edge_count": len(edge_rows),
                "max_updated_at": max_updated_at,
                "stream_hash": combined_hash,
                "dependencies": dependencies,
            }

            # Cryptographic identity authentication (if present in identities table)
            if not is_unpart and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities';").fetchone():
                i_row = conn.execute(
                    "SELECT id, pubkey, signature, version, root_hash FROM identities WHERE identifier = ?;",
                    (stream_id,),
                ).fetchone()
                if i_row:
                    manifest["identity_id"] = i_row["id"]
                    manifest["pubkey"] = i_row["pubkey"]
                    manifest["signature"] = i_row["signature"]
                    manifest["version"] = i_row["version"]
                    manifest["root_hash"] = i_row["root_hash"]

            if include_items:
                manifest["nodes"] = nodes_digest
                manifest["edges"] = edges_digest

            return manifest
        finally:
            if should_close:
                conn.close()

    def get_manifests_bundle(self, stream_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Generates a bundle of manifests for all or selected streams."""
        all_catalog = self.list_streams()
        catalog_ids = [s["stream_id"] for s in all_catalog]

        if stream_ids is None:
            target_ids = catalog_ids
        else:
            target_ids = [sid for sid in stream_ids if sid in catalog_ids]

        manifests: Dict[str, Any] = {}
        for sid in target_ids:
            manifests[sid] = self.get_stream_manifest(sid, include_items=True)
        return {
            "version": 1,
            "timestamp": int(time.time()),
            "streams": manifests
        }

    # --- Delta Computation (Set Difference) ---

    def compute_stream_delta(
        self,
        stream_id: str,
        target_manifest: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Computes the minimal delta of nodes, edges, and referenced foreign stubs
        to bring the target stream up to date with the local stream.
        """
        conn = self.get_connection()
        should_close = self._conn is None

        try:
            is_unpart = stream_id == "__unpartitioned__"

            # Target digest maps
            tgt_nodes = (target_manifest or {}).get("nodes", {})
            tgt_edges = (target_manifest or {}).get("edges", {})

            # 1. Fetch Local Stream Node
            stream_node = None
            if not is_unpart:
                s_row = conn.execute("SELECT id, type, name, properties, created_at, updated_at FROM nodes WHERE id = ?;", (stream_id,)).fetchone()
                if s_row:
                    stream_node = {
                        "id": s_row["id"],
                        "type": s_row["type"],
                        "name": s_row["name"],
                        "properties": json.loads(s_row["properties"] or "{}"),
                        "created_at": s_row["created_at"],
                        "updated_at": s_row["updated_at"],
                    }

            # 2. Fetch All Local Nodes
            node_rows = self._fetch_stream_nodes(conn, stream_id)

            nodes_to_send: List[Dict[str, Any]] = []
            local_node_ids: Set[str] = set()

            for r in node_rows:
                nid = r["id"]
                local_node_ids.add(nid)
                u = r["updated_at"] or 0
                nh = _compute_node_hash(r["type"], r["name"], r["properties"])

                # Determine if target needs this node
                needs_node = False
                if nid not in tgt_nodes:
                    needs_node = True
                else:
                    tgt_u = tgt_nodes[nid].get("u", 0)
                    tgt_h = tgt_nodes[nid].get("h", "")
                    if u > tgt_u or (u == tgt_u and nh != tgt_h):
                        needs_node = True

                if needs_node:
                    nodes_to_send.append({
                        "id": nid,
                        "type": r["type"],
                        "name": r["name"],
                        "properties": json.loads(r["properties"] or "{}"),
                        "created_at": r["created_at"],
                        "updated_at": u,
                    })

            # 3. Fetch All Local Edges
            edge_rows = self._fetch_stream_edges(conn, stream_id)

            edges_to_send: List[Dict[str, Any]] = []
            external_endpoints: Set[str] = set()

            for r in edge_rows:
                src = r["source_id"]
                tgt = r["target_id"]
                rel = r["relation"]
                props = json.loads(r["properties"] or "{}")
                c = r["created_at"] or 0

                ekey = _edge_key(src, rel, tgt, props)
                if ekey not in tgt_edges:
                    edges_to_send.append({
                        "source_id": src,
                        "target_id": tgt,
                        "relation": rel,
                        "properties": props,
                        "created_at": c,
                    })
                    # Track external endpoints that need stubbing
                    if src not in local_node_ids:
                        external_endpoints.add(src)
                    if tgt not in local_node_ids:
                        external_endpoints.add(tgt)

            # 4. Resolve Referenced Stubs (endpoints outside the stream that target may lack)
            referenced_stubs: List[Dict[str, Any]] = []
            if external_endpoints:
                placeholders = ",".join(["?"] * len(external_endpoints))
                stub_rows = conn.execute(
                    f"SELECT id, type, name, properties FROM nodes WHERE id IN ({placeholders});",
                    list(external_endpoints)
                ).fetchall()
                for sr in stub_rows:
                    sid = sr["id"]
                    # If target already has this node in its manifest, no stub needed
                    if sid not in tgt_nodes:
                        referenced_stubs.append({
                            "id": sid,
                            "type": sr["type"],
                            "name": sr["name"],
                            "properties": json.loads(sr["properties"] or "{}"),
                            "_is_stub": True,
                        })

            ident_info = None
            if not is_unpart and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities';").fetchone():
                i_row = conn.execute("SELECT * FROM identities WHERE identifier = ?;", (stream_id,)).fetchone()
                if i_row:
                    ident_info = {
                        "identifier": i_row["identifier"],
                        "kind": i_row["kind"],
                        "pubkey": i_row["pubkey"],
                        "signature": i_row["signature"],
                        "version": i_row["version"],
                        "root_hash": i_row["root_hash"],
                    }

            return {
                "stream_id": stream_id,
                "stream_node": stream_node,
                "identity_info": ident_info,
                "nodes": nodes_to_send,
                "edges": edges_to_send,
                "referenced_stubs": referenced_stubs,
                "stats": {
                    "nodes_sent": len(nodes_to_send),
                    "edges_sent": len(edges_to_send),
                    "stubs_sent": len(referenced_stubs),
                    "total_local_nodes": len(node_rows),
                    "total_local_edges": len(edge_rows),
                }
            }
        finally:
            if should_close:
                conn.close()

    # --- Applying Stream Deltas (CRDT LWW Merge) ---

    def apply_stream_delta(self, delta: Dict[str, Any], conflict_resolution: str = "lww") -> Dict[str, Any]:
        """
        Applies a stream delta into the local database transactionally.
        Uses Last-Write-Wins (LWW) based on updated_at for node convergence.
        """
        conn = self.get_connection()
        should_close = self._conn is None

        nodes_inserted = 0
        nodes_updated = 0
        edges_inserted = 0
        stubs_created = 0

        try:
            with conn:
                target_ident_id = None
                stream_id = delta.get("stream_id")
                ident_info = delta.get("identity_info")
                has_id_tbl = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='identities';").fetchone())

                if stream_id and stream_id != "__unpartitioned__" and has_id_tbl:
                    i_row = conn.execute("SELECT id FROM identities WHERE identifier = ?;", (stream_id,)).fetchone()
                    if i_row:
                        target_ident_id = i_row["id"]
                    else:
                        kind = ident_info.get("kind", "stream") if ident_info else "stream"
                        pubkey = ident_info.get("pubkey") if ident_info else None
                        cur = conn.execute("INSERT INTO identities (identifier, kind, pubkey) VALUES (?, ?, ?);", (stream_id, kind, pubkey))
                        target_ident_id = cur.lastrowid
                    if ident_info and ident_info.get("signature"):
                        conn.execute("""
                            UPDATE identities
                            SET pubkey = COALESCE(?, pubkey),
                                signature = ?,
                                version = ?,
                                root_hash = ?,
                                updated_at = unixepoch()
                            WHERE id = ?;
                        """, (
                            ident_info.get("pubkey"),
                            ident_info["signature"],
                            ident_info.get("version", 1),
                            ident_info.get("root_hash"),
                            target_ident_id
                        ))

                has_node_ident = bool(conn.execute("SELECT 1 FROM pragma_table_info('nodes') WHERE name='identity_id';").fetchone())
                has_edge_ident = bool(conn.execute("SELECT 1 FROM pragma_table_info('edges') WHERE name='identity_id';").fetchone())

                # 1. Insert Referenced Stubs first (ensures foreign key satisfaction)
                for stub in delta.get("referenced_stubs", []):
                    sid = stub["id"]
                    existing = conn.execute("SELECT id FROM nodes WHERE id = ?;", (sid,)).fetchone()
                    if not existing:
                        s_props = dict(stub.get("properties") or {})
                        s_props["_is_stub"] = True
                        s_created = stub.get("created_at") or 0
                        conn.execute("""
                            INSERT OR IGNORE INTO nodes (id, type, name, properties, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, 0);
                        """, (sid, stub.get("type", "EntityStub"), stub.get("name", ""), json.dumps(s_props), s_created))
                        stubs_created += 1

                # 2. Upsert Stream Node itself
                stream_node = delta.get("stream_node")
                if stream_node:
                    sid = stream_node["id"]
                    existing = conn.execute("SELECT updated_at, json_extract(properties, '$._is_stub') AS is_stub FROM nodes WHERE id = ?;", (sid,)).fetchone()
                    props_str = json.dumps(stream_node.get("properties", {}))
                    s_created = stream_node.get("created_at") or int(time.time())
                    s_updated = stream_node.get("updated_at") or int(time.time())
                    if not existing:
                        if has_node_ident:
                            conn.execute("""
                                INSERT INTO nodes (id, type, name, properties, identity_id, created_at, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?);
                            """, (
                                sid,
                                stream_node.get("type", "DataStream"),
                                stream_node.get("name", sid),
                                props_str,
                                target_ident_id,
                                s_created,
                                s_updated,
                            ))
                        else:
                            conn.execute("""
                                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?);
                            """, (
                                sid,
                                stream_node.get("type", "DataStream"),
                                stream_node.get("name", sid),
                                props_str,
                                s_created,
                                s_updated,
                            ))
                    elif bool(existing["is_stub"]) or (conflict_resolution == "lww" and (s_updated >= existing["updated_at"])):
                        if has_node_ident:
                            conn.execute("""
                                UPDATE nodes
                                SET type = ?, name = ?, properties = ?, identity_id = COALESCE(?, identity_id), created_at = ?, updated_at = ?
                                WHERE id = ?;
                            """, (
                                stream_node.get("type", "DataStream"),
                                stream_node.get("name", sid),
                                props_str,
                                target_ident_id,
                                s_created,
                                s_updated,
                                sid,
                            ))
                        else:
                            conn.execute("""
                                UPDATE nodes
                                SET type = ?, name = ?, properties = ?, created_at = ?, updated_at = ?
                                WHERE id = ?;
                            """, (
                                stream_node.get("type", "DataStream"),
                                stream_node.get("name", sid),
                                props_str,
                                s_created,
                                s_updated,
                                sid,
                            ))

                # 3. Upsert Nodes with LWW Conflict Resolution
                for n in delta.get("nodes", []):
                    nid = n["id"]
                    n_type = n.get("type", "Concept")
                    n_name = n.get("name", "")
                    n_props = json.dumps(n.get("properties", {}))
                    n_created = n.get("created_at") or int(time.time())
                    n_updated = n.get("updated_at") or int(time.time())

                    existing = conn.execute("SELECT updated_at, json_extract(properties, '$._is_stub') AS is_stub FROM nodes WHERE id = ?;", (nid,)).fetchone()
                    if not existing:
                        if has_node_ident:
                            conn.execute("""
                                INSERT INTO nodes (id, type, name, properties, identity_id, created_at, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?);
                            """, (nid, n_type, n_name, n_props, target_ident_id, n_created, n_updated))
                        else:
                            conn.execute("""
                                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?);
                            """, (nid, n_type, n_name, n_props, n_created, n_updated))
                        nodes_inserted += 1
                    else:
                        is_stub = bool(existing["is_stub"])
                        if is_stub or (conflict_resolution == "lww" and (n_updated >= existing["updated_at"])):
                            if has_node_ident:
                                conn.execute("""
                                    UPDATE nodes
                                    SET type = ?, name = ?, properties = ?, identity_id = COALESCE(?, identity_id), created_at = ?, updated_at = ?
                                    WHERE id = ?;
                                """, (n_type, n_name, n_props, target_ident_id, n_created, n_updated, nid))
                            else:
                                conn.execute("""
                                    UPDATE nodes
                                    SET type = ?, name = ?, properties = ?, created_at = ?, updated_at = ?
                                    WHERE id = ?;
                                """, (n_type, n_name, n_props, n_created, n_updated, nid))
                            nodes_updated += 1

                # 4. Insert Edges (Idempotent via unique constraint)
                for e in delta.get("edges", []):
                    src = e["source_id"]
                    tgt = e["target_id"]
                    rel = e["relation"]
                    e_props = json.dumps(e.get("properties", {}))
                    e_created = e.get("created_at") or int(time.time())

                    # Verify endpoints exist to strictly respect foreign keys
                    endpoints_exist = conn.execute(
                        "SELECT count(*) AS cnt FROM nodes WHERE id IN (?, ?);", (src, tgt)
                    ).fetchone()["cnt"] == (1 if src == tgt else 2)

                    if endpoints_exist:
                        if has_edge_ident:
                            cur = conn.execute("""
                                INSERT OR IGNORE INTO edges (source_id, target_id, relation, properties, identity_id, created_at)
                                VALUES (?, ?, ?, ?, ?, ?);
                            """, (src, tgt, rel, e_props, target_ident_id, e_created))
                        else:
                            cur = conn.execute("""
                                INSERT OR IGNORE INTO edges (source_id, target_id, relation, properties, created_at)
                                VALUES (?, ?, ?, ?, ?);
                            """, (src, tgt, rel, e_props, e_created))
                        if cur.rowcount > 0:
                            edges_inserted += 1

                if GraphEngine and target_ident_id:
                    try:
                        g = GraphEngine(conn, auto_init=False)
                        g.rebuild_identity_hashes(target_ident_id)
                    except Exception:
                        pass

            return {
                "status": "ok",
                "stream_id": delta.get("stream_id"),
                "nodes_inserted": nodes_inserted,
                "nodes_updated": nodes_updated,
                "edges_inserted": edges_inserted,
                "stubs_created": stubs_created,
            }
        finally:
            if should_close:
                conn.close()

    # --- High-Level Synchronization (Direct DB-to-DB) ---

    def sync_to_database(
        self,
        target_engine_or_path: Union[str, 'StreamSyncEngine'],
        streams: Optional[List[str]] = None,
        two_way: bool = False,
        resolve_dependencies: bool = True
    ) -> Dict[str, Any]:
        """
        Synchronizes all or selected streams between two local SQLite databases.
        Performs CRDT set resolution beforehand to transmit only deltas.
        """
        target = target_engine_or_path if isinstance(target_engine_or_path, StreamSyncEngine) else StreamSyncEngine(target_engine_or_path)

        # 1. Determine Streams
        source_catalog = {s["stream_id"]: s for s in self.list_streams()}
        if streams is None:
            chosen_streams = list(source_catalog.keys())
        else:
            chosen_streams = list(streams)

        # 2. Resolve Prerequisites & Ordering
        if resolve_dependencies:
            expanded = set(chosen_streams)
            for sid in list(chosen_streams):
                if sid != "__unpartitioned__":
                    expanded.update(self.get_stream_dependencies(sid))
            chosen_streams = list(expanded)

        ordered_streams = self.order_streams_by_dependencies(chosen_streams)

        results: List[Dict[str, Any]] = []
        reverse_results: List[Dict[str, Any]] = []

        # 3. Forward Pass: Source -> Target
        for sid in ordered_streams:
            src_manifest = self.get_stream_manifest(sid, include_items=True)
            # Check if target already has this stream
            try:
                tgt_manifest = target.get_stream_manifest(sid, include_items=True)
            except Exception:
                tgt_manifest = None

            # CRDT Optimization: If stream hashes match and identity signatures match, 0 transfer needed
            if (
                tgt_manifest
                and src_manifest["stream_hash"] == tgt_manifest["stream_hash"]
                and src_manifest.get("root_hash") == tgt_manifest.get("root_hash")
                and src_manifest.get("signature") == tgt_manifest.get("signature")
            ):
                results.append({
                    "stream_id": sid,
                    "status": "already_in_sync",
                    "nodes_inserted": 0,
                    "nodes_updated": 0,
                    "edges_inserted": 0,
                })
                continue

            delta = self.compute_stream_delta(sid, target_manifest=tgt_manifest)
            apply_res = target.apply_stream_delta(delta)
            results.append(apply_res)

        # 4. Reverse Pass (Two-way reconciliation): Target -> Source
        if two_way:
            target_catalog = {s["stream_id"]: s for s in target.list_streams()}
            rev_streams = self.order_streams_by_dependencies(list(target_catalog.keys()))
            for sid in rev_streams:
                tgt_manifest = target.get_stream_manifest(sid, include_items=True)
                src_manifest = self.get_stream_manifest(sid, include_items=True)

                if (
                    src_manifest
                    and tgt_manifest["stream_hash"] == src_manifest["stream_hash"]
                    and tgt_manifest.get("root_hash") == src_manifest.get("root_hash")
                    and tgt_manifest.get("signature") == src_manifest.get("signature")
                ):
                    continue

                rev_delta = target.compute_stream_delta(sid, target_manifest=src_manifest)
                rev_res = self.apply_stream_delta(rev_delta)
                reverse_results.append(rev_res)

        return {
            "forward_sync": results,
            "reverse_sync": reverse_results if two_way else [],
            "streams_processed": len(ordered_streams),
        }

    # --- Bundles (Export / Import) ---

    def export_bundle(self, streams: Optional[List[str]] = None, compress: bool = True) -> bytes:
        """Exports full stream definitions and delta payloads into a portable bundle."""
        catalog = self.list_streams()
        stream_ids = [s["stream_id"] for s in catalog] if streams is None else streams

        deltas = []
        for sid in stream_ids:
            # Full delta with empty target manifest contains all data for the stream
            delta = self.compute_stream_delta(sid, target_manifest=None)
            deltas.append(delta)

        bundle_data = {
            "version": 1,
            "exported_at": int(time.time()),
            "streams_count": len(deltas),
            "deltas": deltas,
        }
        raw_bytes = json.dumps(bundle_data).encode("utf-8")
        return gzip.compress(raw_bytes) if compress else raw_bytes

    def import_bundle(self, bundle_bytes: bytes) -> List[Dict[str, Any]]:
        """Imports and merges a stream bundle into the database."""
        try:
            raw_bytes = gzip.decompress(bundle_bytes)
        except Exception:
            raw_bytes = bundle_bytes

        bundle = json.loads(raw_bytes.decode("utf-8"))
        results = []
        for delta in bundle.get("deltas", []):
            res = self.apply_stream_delta(delta)
            results.append(res)
        return results

    def verify_stream_authenticity(self, stream_id: str, pubkey: Optional[str] = None) -> Dict[str, Any]:
        """Verifies the cryptographic Ed25519 signature and live graph state of a synchronized stream."""
        if not GraphEngine:
            return {"valid": False, "reason": "GraphEngine not available"}
        conn = self.get_connection()
        should_close = self._conn is None
        try:
            g = GraphEngine(conn, auto_init=False)
            return g.verify_identity_authenticity(stream_id, pubkey_hex=pubkey)
        finally:
            if should_close:
                conn.close()


# --- 3. REMOTE HTTP SYNC CLIENT ---

class StreamSyncClient:
    """
    HTTP client for remote host synchronization over the Graph Node Server API.
    Zero external dependencies (uses standard library urllib.request).
    """

    def __init__(self, remote_url: str, local_engine: StreamSyncEngine):
        self.remote_url = remote_url.rstrip("/")
        self.engine = local_engine

    def _http_request(self, endpoint: str, data: Optional[Dict[str, Any]] = None, method: str = "GET") -> Dict[str, Any]:
        url = f"{self.remote_url}{endpoint}"
        body = None
        headers = {"Accept": "application/json"}
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_body = resp.read().decode("utf-8")
            return json.loads(resp_body)

    def list_remote_streams(self) -> List[Dict[str, Any]]:
        """Lists streams available on the remote server."""
        res = self._http_request("/api/sync/streams")
        return res.get("streams", [])

    def push(self, streams: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        Pushes local streams to the remote server.
        1. Requests remote manifests.
        2. Computes local deltas against remote manifests.
        3. Pushes only the deltas to the remote host.
        """
        local_catalog = self.engine.list_streams()
        chosen = [s["stream_id"] for s in local_catalog] if streams is None else streams
        ordered = self.engine.order_streams_by_dependencies(chosen)

        # 1. Fetch remote manifests for the target streams
        remote_resp = self._http_request("/api/sync/manifests", data={"streams": ordered}, method="POST")
        remote_manifests = remote_resp.get("manifests", {})

        # 2. Compute deltas
        deltas = []
        for sid in ordered:
            r_man = remote_manifests.get(sid)
            delta = self.engine.compute_stream_delta(sid, target_manifest=r_man)
            deltas.append(delta)

        # 3. Send deltas to remote server
        push_resp = self._http_request("/api/sync/push", data={"deltas": deltas}, method="POST")
        return push_resp.get("results", [])

    def pull(self, streams: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        Pulls streams from the remote server into the local database.
        1. Generates local manifests.
        2. Sends local manifests to remote server to request deltas.
        3. Applies received deltas into the local graph.
        """
        remote_streams = [s["stream_id"] for s in self.list_remote_streams()]
        chosen = remote_streams if streams is None else [s for s in streams if s in remote_streams]

        # 1. Local manifests for chosen streams
        local_manifests = {}
        for sid in chosen:
            try:
                local_manifests[sid] = self.engine.get_stream_manifest(sid, include_items=True)
            except Exception:
                local_manifests[sid] = None

        # 2. Request remote deltas
        pull_resp = self._http_request("/api/sync/pull", data={"manifests": local_manifests}, method="POST")
        deltas = pull_resp.get("deltas", [])

        # 3. Apply deltas locally
        results = []
        for delta in deltas:
            res = self.engine.apply_stream_delta(delta)
            results.append(res)
        return results

    def sync(self, streams: Optional[List[str]] = None) -> Dict[str, Any]:
        """Two-way synchronization: pulls updates from remote, then pushes local updates."""
        pull_res = self.pull(streams=streams)
        push_res = self.push(streams=streams)
        return {"pulled": pull_res, "pushed": push_res}


# --- 4. CLI INTERFACE ---

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Graph Node Stream Synchronization CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # local: DB-to-DB sync
    p_local = subparsers.add_parser("local", help="Synchronize between two local database files")
    p_local.add_argument("source", help="Source database file path")
    p_local.add_argument("target", help="Target database file path")
    p_local.add_argument("--streams", nargs="+", help="Specific stream IDs to sync (default: all)")
    p_local.add_argument("--two-way", action="store_true", help="Perform bidirectional sync")

    # push: Push to remote HTTP server
    p_push = subparsers.add_parser("push", help="Push streams to a remote Graph server")
    p_push.add_argument("remote_url", help="Remote server URL (e.g. http://192.168.1.50:8080)")
    p_push.add_argument("--db", default="graph.db", help="Local database file (default: graph.db)")
    p_push.add_argument("--streams", nargs="+", help="Specific stream IDs to push (default: all)")

    # pull: Pull from remote HTTP server
    p_pull = subparsers.add_parser("pull", help="Pull streams from a remote Graph server")
    p_pull.add_argument("remote_url", help="Remote server URL")
    p_pull.add_argument("--db", default="graph.db", help="Local database file (default: graph.db)")
    p_pull.add_argument("--streams", nargs="+", help="Specific stream IDs to pull (default: all)")

    # export: Export bundle to file
    p_export = subparsers.add_parser("export", help="Export streams to a compressed bundle file")
    p_export.add_argument("output_file", help="Destination file path (.bundle or .json.gz)")
    p_export.add_argument("--db", default="graph.db", help="Local database file")
    p_export.add_argument("--streams", nargs="+", help="Specific stream IDs to export (default: all)")

    # import: Import bundle from file
    p_import = subparsers.add_parser("import", help="Import streams from a bundle file")
    p_import.add_argument("bundle_file", help="Source bundle file path")
    p_import.add_argument("--db", default="graph.db", help="Target database file")

    return parser


def _summarize_stream_results(label: str, items: List[Dict[str, Any]]) -> str:
    """Format an aggregate summary for a list of per-stream sync result dicts."""
    total_streams = len(items)
    already_in_sync = sum(1 for r in items if r.get("status") == "already_in_sync")
    changed_streams = [
        r for r in items
        if (r.get("nodes_inserted", 0) + r.get("nodes_updated", 0) + r.get("edges_inserted", 0) + r.get("stubs_created", 0)) > 0
    ]
    nodes_ins = sum(int(r.get("nodes_inserted", 0) or 0) for r in items)
    nodes_upd = sum(int(r.get("nodes_updated", 0) or 0) for r in items)
    edges_ins = sum(int(r.get("edges_inserted", 0) or 0) for r in items)
    stubs = sum(int(r.get("stubs_created", 0) or 0) for r in items)

    lines = [
        f"  {label}: {total_streams} stream(s) ({len(changed_streams)} updated, {already_in_sync} already in sync) | "
        f"+{nodes_ins} nodes, ~{nodes_upd} updated, +{edges_ins} edges, +{stubs} stubs"
    ]
    for r in changed_streams:
        lines.append(
            f"    - {r.get('stream_id')}: +{r.get('nodes_inserted', 0)} nodes, "
            f"~{r.get('nodes_updated', 0)} updated, +{r.get('edges_inserted', 0)} edges"
        )
    return "\n".join(lines)


def format_sync_summary(res: Union[List[Dict[str, Any]], Dict[str, Any]]) -> str:
    """Build a human-readable aggregate sync summary from CLI sync results."""
    parts = ["📊 Sync Summary:"]
    if isinstance(res, dict):
        fwd = res.get("forward_sync") or []
        rev = res.get("reverse_sync") or []
        parts.append(_summarize_stream_results("Forward", fwd))
        if rev:
            parts.append(_summarize_stream_results("Reverse", rev))
    elif isinstance(res, list):
        parts.append(_summarize_stream_results("Total", res))
    return "\n".join(parts)


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "local":
        src_engine = StreamSyncEngine(args.source)
        tgt_engine = StreamSyncEngine(args.target)
        print(f"🔄 Syncing '{args.source}' -> '{args.target}' (two_way={args.two_way})...")
        res = src_engine.sync_to_database(tgt_engine, streams=args.streams, two_way=args.two_way)
        print(f"✅ Sync complete: {json.dumps(res, indent=2)}")
        print(format_sync_summary(res))

    elif args.command == "push":
        engine = StreamSyncEngine(args.db)
        client = StreamSyncClient(args.remote_url, engine)
        print(f"📤 Pushing streams to {args.remote_url}...")
        res = client.push(streams=args.streams)
        print(f"✅ Push complete: {json.dumps(res, indent=2)}")
        print(format_sync_summary(res))

    elif args.command == "pull":
        engine = StreamSyncEngine(args.db)
        client = StreamSyncClient(args.remote_url, engine)
        print(f"📥 Pulling streams from {args.remote_url}...")
        res = client.pull(streams=args.streams)
        print(f"✅ Pull complete: {json.dumps(res, indent=2)}")
        print(format_sync_summary(res))

    elif args.command == "export":
        engine = StreamSyncEngine(args.db)
        bundle_bytes = engine.export_bundle(streams=args.streams)
        with open(args.output_file, "wb") as f:
            f.write(bundle_bytes)
        print(f"📦 Exported {len(bundle_bytes)} bytes to '{args.output_file}'")

    elif args.command == "import":
        engine = StreamSyncEngine(args.db)
        with open(args.bundle_file, "rb") as f:
            bundle_bytes = f.read()
        res = engine.import_bundle(bundle_bytes)
        print(f"✅ Imported bundle: {json.dumps(res, indent=2)}")
        print(format_sync_summary(res))


if __name__ == "__main__":
    main()
