"""
Graph Engine for Embedded Property Graph on SQLite.
Provides:
- Schema initialization & Bootstrap ontology loader
- Node & Edge CRUD operations
- Sub-millisecond Spreading Activation for context relevance
- Dynamic Cypher Macro Expansion for virtual/derived relations
- Full-Text Search (FTS5) for fuzzy anchor discovery

Ontological Design Conventions:
- Composition over Inheritance: Do NOT use subclass_of. If entity type Y is a specialization/type
  of base type X, express as (X)-[:composed_of]->(Y), and place the specialized extension fields
  directly on Y (e.g. Organization composed_of FinancialInstitution, Property composed_of RealEstateProperty).
- Whole-to-Part: Use part_of to link components back to their containing whole (e.g. Structure part_of RealEstateProperty).
"""

import json
import os
import re
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple, Union


class GraphEngine:
    def __init__(self, db_path: str = "graph.db", auto_init: bool = True):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._configure_db()
        self._macro_cache: Dict[str, Dict[str, str]] = {}
        self._format_cache: Dict[str, str] = {}
        self._registered_relations_cache: Set[str] = set()
        self._symmetric_cache: Set[str] = set()
        self._inverses_cache: Dict[str, str] = {}
        if auto_init:
            self.ensure_initialized()

    def _configure_db(self):
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA synchronous = NORMAL;")

    def _resolve_type_node_id(self, target: str) -> Optional[str]:
        """Resolves a type identifier (name, slug, or explicit node_id) to an existing schema node ID."""
        if not target:
            return None
        row = self.conn.execute("SELECT id FROM nodes WHERE id = ? LIMIT 1;", (target,)).fetchone()
        if row:
            return row["id"]
        row = self.conn.execute(
            "SELECT id FROM nodes WHERE name = ? AND type IN ('NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'Type') LIMIT 1;",
            (target,),
        ).fetchone()
        if row:
            return row["id"]
        slug = re.sub(r"[^a-zA-Z0-9_]+", "_", target.lower()).strip("_")
        for prefix in ("node_", "type_", "rel_", "val_"):
            row = self.conn.execute("SELECT id FROM nodes WHERE id = ? LIMIT 1;", (f"{prefix}{slug}",)).fetchone()
            if row:
                return row["id"]
        return None

    def ensure_initialized(self):
        """Ensures schema is initialized and caches are loaded."""
        try:
            table_check = self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='nodes';"
            ).fetchone()
            if not table_check:
                self.init_schema()
                self.load_bootstrap_ontology()
                self.load_sample_data()
            else:
                self.refresh_macro_cache()
                self.refresh_format_cache()
                self.refresh_relation_cache()
                self.migrate_named_queries_to_functions()
        except Exception:
            pass

    def migrate_named_queries_to_functions(self):
        """Unifies legacy NamedQuery nodes and defines_query edges into QueryFunction in SQLite."""
        try:
            self.conn.execute("UPDATE nodes SET type = 'QueryFunction' WHERE type = 'NamedQuery';")
            self.conn.execute("UPDATE edges SET relation = 'defines_function' WHERE relation = 'defines_query';")
            self.conn.execute("""
                DELETE FROM edges
                WHERE id NOT IN (
                    SELECT min(id)
                    FROM edges
                    GROUP BY source_id, target_id, relation, properties
                );
            """)
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uidx_edges ON edges(source_id, target_id, relation, properties);")
            self.conn.commit()
        except Exception:
            pass

    def init_schema(self, schema_file: Optional[str] = None):
        """Initializes database schema from schema.sql."""
        if schema_file is None:
            schema_file = os.path.join(os.path.dirname(__file__), "schema.sql")
        with open(schema_file, "r") as f:
            self.conn.executescript(f.read())
        self.conn.commit()

    def load_json(self, source: Union[str, dict]) -> Dict[str, int]:
        """
        Unified importer for schemas and datasets in standard JSON format.
        Source can be a file path (str) or a parsed dictionary.
        Returns count of inserted nodes and edges: {'nodes': int, 'edges': int}.
        """
        if isinstance(source, str):
            with open(source, "r", encoding="utf-8") as f:
                data = json.load(f)
        elif isinstance(source, dict):
            data = source
        else:
            raise ValueError(f"Expected file path or dict, got {type(source)}")

        nodes_count = 0
        edges_count = 0

        # Phase 0: Prune obsolete schema elements if stream_id is provided
        stream_id = data.get("stream_id")
        if stream_id:
            new_node_ids = {stream_id}
            for n in data.get("nodes", []):
                if n.get("id"):
                    new_node_ids.add(n["id"])
            for q in data.get("queries", []):
                q_name = q.get("name")
                q_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (q_name or "query").lower()).strip("_")
                qid = q.get("id") or f"query_{stream_id}_{q_slug}"
                new_node_ids.add(qid)
            for func in data.get("functions", []):
                f_name = func.get("name")
                f_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (f_name or "func").lower()).strip("_")
                fid = func.get("id") or f"func_{stream_id}_{f_slug}"
                new_node_ids.add(fid)
            for ps in data.get("path_summaries", []):
                ps_summary = ps.get("summary")
                ps_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (ps_summary or "summary").lower()).strip("_")
                psid = ps.get("id") or f"summary_{stream_id}_{ps_slug}"
                new_node_ids.add(psid)

            old_nodes = self.conn.execute(
                """
                SELECT id FROM nodes 
                WHERE json_extract(properties, '$.stream_id') = ?
                   OR id IN (
                       SELECT target_id FROM edges 
                       WHERE source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_query', 'defines_function', 'defines_summary')
                   );
                """,
                (stream_id, stream_id),
            ).fetchall()
            for r in old_nodes:
                if r["id"] not in new_node_ids:
                    self.conn.execute("DELETE FROM nodes WHERE id = ?;", (r["id"],))

            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_query', 'defines_function', 'defines_summary', 'depends_on');",
                (stream_id,),
            )
            self.conn.execute(
                "DELETE FROM edges WHERE json_extract(properties, '$.stream_id') = ?;",
                (stream_id,),
            )

        # Phase 1: Nodes
        if stream_id:
            stream_name = data.get("name") or stream_id
            stream_props = {
                "stream_id": stream_id,
                "description": data.get("description", ""),
                "icon": data.get("icon", "📦"),
                "queries": data.get("queries", []),
                "functions": data.get("functions", []),
                "path_summaries": data.get("path_summaries", []),
            }
            is_schema = stream_id.startswith("stream_schema_") or any(
                n.get("type") in ("NodeType", "RelationType", "DerivedRelation", "ValueType", "NamedQuery", "PathSummary", "QueryFunction")
                for n in data.get("nodes", [])
            )
            stream_type = "SchemaStream" if is_schema else "DataStream"
            self.upsert_node(node_id=stream_id, node_type=stream_type, name=stream_name, properties=stream_props)
            nodes_count += 1

        for n in data.get("nodes", []):
            n_props = dict(n.get("properties") or {})
            if stream_id and "stream_id" not in n_props:
                n_props["stream_id"] = stream_id
            self.upsert_node(
                node_id=n.get("id"),
                node_type=n.get("type", "Concept"),
                name=n.get("name"),
                properties=n_props,
            )
            nodes_count += 1

        # Phase 1b: Schema-Packaged Queries
        for q in data.get("queries", []):
            q_name = q.get("name")
            q_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (q_name or "query").lower()).strip("_")
            qid = q.get("id") or f"query_{stream_id or 'custom'}_{q_slug}"
            q_props = {
                "name": q_name,
                "description": q.get("description", ""),
                "implementation_type": "cypher",
                "cypher": q.get("cypher", ""),
                "python_handler": "",
                "params": q.get("params", {}),
                "returns": q.get("returns", {}),
                "stream_id": stream_id,
            }
            self.upsert_node(
                node_id=qid,
                node_type="QueryFunction",
                name=q_name,
                properties=q_props,
            )
            nodes_count += 1

        # Phase 1c: Schema QueryFunctions
        for func in data.get("functions", []):
            f_name = func.get("name")
            f_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (f_name or "func").lower()).strip("_")
            fid = func.get("id") or f"func_{stream_id or 'custom'}_{f_slug}"
            f_props = {
                "name": f_name,
                "description": func.get("description", ""),
                "implementation_type": func.get("implementation_type", "cypher"),
                "cypher": func.get("cypher", ""),
                "python_handler": func.get("python_handler", ""),
                "params": func.get("params", {}),
                "returns": func.get("returns", {}),
                "stream_id": stream_id,
            }
            self.upsert_node(
                node_id=fid,
                node_type="QueryFunction",
                name=f_name,
                properties=f_props,
            )
            nodes_count += 1

        # Phase 1d: Schema Path Summaries
        for ps in data.get("path_summaries", []):
            ps_summary = ps.get("summary")
            ps_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (ps_summary or "summary").lower()).strip("_")
            psid = ps.get("id") or f"summary_{stream_id or 'custom'}_{ps_slug}"
            ps_props = {
                "summary": ps_summary,
                "pattern": ps.get("pattern", ""),
                "description": ps.get("description", ""),
                "stream_id": stream_id,
            }
            self.upsert_node(
                node_id=psid,
                node_type="PathSummary",
                name=ps_summary,
                properties=ps_props,
            )
            nodes_count += 1

        # Phase 2: Edges
        if stream_id:
            for n in data.get("nodes", []):
                ntype = n.get("type")
                if ntype in ("NodeType", "Type", "ValueType"):
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=n.get("id"),
                        relation="defines_type",
                        properties={"stream_id": stream_id},
                    )
                    edges_count += 1
                elif ntype in ("RelationType", "DerivedRelation"):
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=n.get("id"),
                        relation="defines_relation",
                        properties={"stream_id": stream_id},
                    )
                    edges_count += 1

            for q in data.get("queries", []):
                q_name = q.get("name")
                q_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (q_name or "query").lower()).strip("_")
                qid = q.get("id") or f"query_{stream_id}_{q_slug}"
                self.upsert_edge(
                    source_id=stream_id,
                    target_id=qid,
                    relation="defines_function",
                    properties={"stream_id": stream_id},
                )
                edges_count += 1
                self.upsert_edge(
                    source_id=stream_id,
                    target_id=qid,
                    relation="defines_query",
                    properties={"stream_id": stream_id},
                )
                edges_count += 1

            for func in data.get("functions", []):
                f_name = func.get("name")
                f_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (f_name or "func").lower()).strip("_")
                fid = func.get("id") or f"func_{stream_id}_{f_slug}"
                self.upsert_edge(
                    source_id=stream_id,
                    target_id=fid,
                    relation="defines_function",
                    properties={"stream_id": stream_id},
                )
                edges_count += 1
                for op in func.get("operates_on", []):
                    op_id = self._resolve_type_node_id(op)
                    if op_id:
                        self.upsert_edge(
                            source_id=fid,
                            target_id=op_id,
                            relation="operates_on",
                            properties={"stream_id": stream_id},
                        )
                        edges_count += 1
                for ret in func.get("returns_type", []):
                    ret_id = self._resolve_type_node_id(ret)
                    if ret_id:
                        self.upsert_edge(
                            source_id=fid,
                            target_id=ret_id,
                            relation="returns_type",
                            properties={"stream_id": stream_id},
                        )
                        edges_count += 1

            for ps in data.get("path_summaries", []):
                ps_summary = ps.get("summary")
                ps_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (ps_summary or "summary").lower()).strip("_")
                psid = ps.get("id") or f"summary_{stream_id}_{ps_slug}"
                self.upsert_edge(
                    source_id=stream_id,
                    target_id=psid,
                    relation="defines_summary",
                    properties={"stream_id": stream_id},
                )
                edges_count += 1

            for dep_id in data.get("dependencies", []):
                self.upsert_edge(
                    source_id=stream_id, target_id=dep_id, relation="depends_on", properties={"stream_id": stream_id}
                )
                edges_count += 1

        for e in data.get("edges", []):
            e_props = dict(e.get("properties") or {})
            if stream_id and "stream_id" not in e_props:
                e_props["stream_id"] = stream_id
            self.upsert_edge(
                source_id=e["source_id"],
                target_id=e["target_id"],
                relation=e["relation"],
                properties=e_props,
            )
            edges_count += 1

        self.conn.commit()
        self.refresh_macro_cache()
        self.refresh_format_cache()
        self.refresh_relation_cache()

        return {"nodes": nodes_count, "edges": edges_count}

    def load_directory(self, dir_path: str) -> Dict[str, int]:
        """Imports all *.json schema or dataset files in a directory using two-phase node and edge loading."""
        if not os.path.exists(dir_path):
            raise FileNotFoundError(f"Directory not found: {dir_path}")

        json_files = sorted(
            [os.path.join(dir_path, f) for f in os.listdir(dir_path) if f.endswith(".json") and not f.startswith(".")]
        )

        payloads = []
        for jf in json_files:
            with open(jf, "r", encoding="utf-8") as f:
                payloads.append(json.load(f))

        nodes_count = 0
        edges_count = 0

        # Phase 0: Prune obsolete schema elements for any stream in payloads
        for data in payloads:
            stream_id = data.get("stream_id")
            if not stream_id:
                continue
            new_node_ids = {stream_id}
            for n in data.get("nodes", []):
                if n.get("id"):
                    new_node_ids.add(n["id"])
            for q in data.get("queries", []):
                q_name = q.get("name")
                q_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (q_name or "query").lower()).strip("_")
                qid = q.get("id") or f"query_{stream_id}_{q_slug}"
                new_node_ids.add(qid)
            for func in data.get("functions", []):
                f_name = func.get("name")
                f_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (f_name or "func").lower()).strip("_")
                fid = func.get("id") or f"func_{stream_id}_{f_slug}"
                new_node_ids.add(fid)
            for ps in data.get("path_summaries", []):
                ps_summary = ps.get("summary")
                ps_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (ps_summary or "summary").lower()).strip("_")
                psid = ps.get("id") or f"summary_{stream_id}_{ps_slug}"
                new_node_ids.add(psid)

            old_nodes = self.conn.execute(
                """
                SELECT id FROM nodes 
                WHERE json_extract(properties, '$.stream_id') = ?
                   OR id IN (
                       SELECT target_id FROM edges 
                       WHERE source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_query', 'defines_function', 'defines_summary')
                   );
                """,
                (stream_id, stream_id),
            ).fetchall()
            for r in old_nodes:
                if r["id"] not in new_node_ids:
                    self.conn.execute("DELETE FROM nodes WHERE id = ?;", (r["id"],))

            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_query', 'defines_function', 'defines_summary', 'depends_on');",
                (stream_id,),
            )
            self.conn.execute(
                "DELETE FROM edges WHERE json_extract(properties, '$.stream_id') = ?;",
                (stream_id,),
            )

        # Phase 1: Upsert all nodes across all files first
        for data in payloads:
            stream_id = data.get("stream_id")
            if stream_id:
                stream_name = data.get("name") or stream_id
                stream_props = {
                    "stream_id": stream_id,
                    "description": data.get("description", ""),
                    "icon": data.get("icon", "📦"),
                    "queries": data.get("queries", []),
                    "functions": data.get("functions", []),
                    "path_summaries": data.get("path_summaries", []),
                }
                is_schema = stream_id.startswith("stream_schema_") or any(
                    n.get("type") in ("NodeType", "RelationType", "DerivedRelation", "ValueType", "NamedQuery", "PathSummary", "QueryFunction")
                    for n in data.get("nodes", [])
                )
                stream_type = "SchemaStream" if is_schema else "DataStream"
                self.upsert_node(node_id=stream_id, node_type=stream_type, name=stream_name, properties=stream_props)
                nodes_count += 1

            for n in data.get("nodes", []):
                n_props = dict(n.get("properties") or {})
                if stream_id and "stream_id" not in n_props:
                    n_props["stream_id"] = stream_id
                self.upsert_node(
                    node_id=n.get("id"),
                    node_type=n.get("type", "Concept"),
                    name=n.get("name"),
                    properties=n_props,
                )
                nodes_count += 1

            for q in data.get("queries", []):
                q_name = q.get("name")
                q_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (q_name or "query").lower()).strip("_")
                qid = q.get("id") or f"query_{stream_id or 'custom'}_{q_slug}"
                q_props = {
                    "name": q_name,
                    "description": q.get("description", ""),
                    "implementation_type": "cypher",
                    "cypher": q.get("cypher", ""),
                    "python_handler": "",
                    "params": q.get("params", {}),
                    "returns": q.get("returns", {}),
                    "stream_id": stream_id,
                }
                self.upsert_node(
                    node_id=qid,
                    node_type="QueryFunction",
                    name=q_name,
                    properties=q_props,
                )
                nodes_count += 1

            for func in data.get("functions", []):
                f_name = func.get("name")
                f_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (f_name or "func").lower()).strip("_")
                fid = func.get("id") or f"func_{stream_id or 'custom'}_{f_slug}"
                f_props = {
                    "name": f_name,
                    "description": func.get("description", ""),
                    "implementation_type": func.get("implementation_type", "cypher"),
                    "cypher": func.get("cypher", ""),
                    "python_handler": func.get("python_handler", ""),
                    "params": func.get("params", {}),
                    "returns": func.get("returns", {}),
                    "stream_id": stream_id,
                }
                self.upsert_node(
                    node_id=fid,
                    node_type="QueryFunction",
                    name=f_name,
                    properties=f_props,
                )
                nodes_count += 1

            for ps in data.get("path_summaries", []):
                ps_summary = ps.get("summary")
                ps_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (ps_summary or "summary").lower()).strip("_")
                psid = ps.get("id") or f"summary_{stream_id or 'custom'}_{ps_slug}"
                ps_props = {
                    "summary": ps_summary,
                    "pattern": ps.get("pattern", ""),
                    "description": ps.get("description", ""),
                    "stream_id": stream_id,
                }
                self.upsert_node(
                    node_id=psid,
                    node_type="PathSummary",
                    name=ps_summary,
                    properties=ps_props,
                )
                nodes_count += 1

        # Phase 2: Upsert all edges across all files
        for data in payloads:
            stream_id = data.get("stream_id")
            if stream_id:
                for n in data.get("nodes", []):
                    ntype = n.get("type")
                    if ntype in ("NodeType", "Type", "ValueType"):
                        self.upsert_edge(
                            source_id=stream_id,
                            target_id=n.get("id"),
                            relation="defines_type",
                            properties={"stream_id": stream_id},
                        )
                        edges_count += 1
                    elif ntype in ("RelationType", "DerivedRelation"):
                        self.upsert_edge(
                            source_id=stream_id,
                            target_id=n.get("id"),
                            relation="defines_relation",
                            properties={"stream_id": stream_id},
                        )
                        edges_count += 1

                for q in data.get("queries", []):
                    q_name = q.get("name")
                    q_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (q_name or "query").lower()).strip("_")
                    qid = q.get("id") or f"query_{stream_id}_{q_slug}"
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=qid,
                        relation="defines_function",
                        properties={"stream_id": stream_id},
                    )
                    edges_count += 1
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=qid,
                        relation="defines_query",
                        properties={"stream_id": stream_id},
                    )
                    edges_count += 1

                for func in data.get("functions", []):
                    f_name = func.get("name")
                    f_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (f_name or "func").lower()).strip("_")
                    fid = func.get("id") or f"func_{stream_id}_{f_slug}"
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=fid,
                        relation="defines_function",
                        properties={"stream_id": stream_id},
                    )
                    edges_count += 1
                    for op in func.get("operates_on", []):
                        op_id = self._resolve_type_node_id(op)
                        if op_id:
                            self.upsert_edge(
                                source_id=fid,
                                target_id=op_id,
                                relation="operates_on",
                                properties={"stream_id": stream_id},
                            )
                            edges_count += 1
                    for ret in func.get("returns_type", []):
                        ret_id = self._resolve_type_node_id(ret)
                        if ret_id:
                            self.upsert_edge(
                                source_id=fid,
                                target_id=ret_id,
                                relation="returns_type",
                                properties={"stream_id": stream_id},
                            )
                            edges_count += 1

                for ps in data.get("path_summaries", []):
                    ps_summary = ps.get("summary")
                    ps_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", (ps_summary or "summary").lower()).strip("_")
                    psid = ps.get("id") or f"summary_{stream_id}_{ps_slug}"
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=psid,
                        relation="defines_summary",
                        properties={"stream_id": stream_id},
                    )
                    edges_count += 1

                for dep_id in data.get("dependencies", []):
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=dep_id,
                        relation="depends_on",
                        properties={"stream_id": stream_id},
                    )
                    edges_count += 1

            stream_id = data.get("stream_id")
            for e in data.get("edges", []):
                e_props = dict(e.get("properties") or {})
                if stream_id and "stream_id" not in e_props:
                    e_props["stream_id"] = stream_id
                self.upsert_edge(
                    source_id=e["source_id"],
                    target_id=e["target_id"],
                    relation=e["relation"],
                    properties=e_props,
                )
                edges_count += 1

        self.conn.commit()
        self.refresh_macro_cache()
        self.refresh_format_cache()
        self.refresh_relation_cache()

        return {"nodes": nodes_count, "edges": edges_count}

    def load_bootstrap_ontology(self, schema_path: Optional[str] = None):
        """Loads seed ontology modules from schemas/ directory (or fallback file)."""
        if schema_path is None:
            schema_path = os.path.join(os.path.dirname(__file__), "schemas")

        if os.path.isdir(schema_path):
            self.load_directory(schema_path)
        elif os.path.isfile(schema_path):
            self.load_json(schema_path)
        else:
            old_file = os.path.join(os.path.dirname(__file__), "bootstrap_ontology.json")
            if os.path.isfile(old_file):
                self.load_json(old_file)

    def load_sample_data(self, dataset_path: Optional[str] = None) -> Dict[str, int]:
        """Loads sample dataset modules from datasets/ directory (or fallback file)."""
        if dataset_path is None:
            dataset_path = os.path.join(os.path.dirname(__file__), "datasets")

        if os.path.isdir(dataset_path):
            return self.load_directory(dataset_path)
        elif os.path.isfile(dataset_path):
            return self.load_json(dataset_path)
        return {"nodes": 0, "edges": 0}

    def refresh_relation_cache(self):
        """Caches registered RelationType names, symmetric flags, and declared inverses."""
        self._registered_relations_cache = set()
        self._symmetric_cache = set()
        self._inverses_cache = {}
        try:
            sql = "SELECT name, properties FROM nodes WHERE type IN ('RelationType', 'DerivedRelation');"
            rows = self.conn.execute(sql).fetchall()
            for r in rows:
                name = r["name"]
                self._registered_relations_cache.add(name)
                props = json.loads(r["properties"] or "{}")
                if props.get("symmetric") is True:
                    self._symmetric_cache.add(name)
                inv = props.get("inverse")
                if inv and isinstance(inv, str):
                    self._inverses_cache[inv] = name
        except sqlite3.OperationalError:
            pass

    def get_inverses_map(self) -> Dict[str, str]:
        """Returns mapping from inverse relation names to their canonical stored relation names."""
        if not hasattr(self, "_inverses_cache") or not self._inverses_cache:
            self.refresh_relation_cache()
        return dict(self._inverses_cache)

    def is_registered_relation(self, relation: str) -> bool:
        """Checks whether a relation name is formally declared in the schema or as an inverse."""
        if not hasattr(self, "_registered_relations_cache") or self._registered_relations_cache is None:
            self.refresh_relation_cache()
        if relation in self._registered_relations_cache or relation in self._inverses_cache:
            return True
        # Live fallback check: re-query DB to catch relations added live
        self.refresh_relation_cache()
        return relation in self._registered_relations_cache or relation in self._inverses_cache

    def is_symmetric_relation(self, relation: str) -> bool:
        """Checks whether a relation is symmetric (undirected, e.g. spouse_of)."""
        if not hasattr(self, "_symmetric_cache") or self._symmetric_cache is None:
            self.refresh_relation_cache()
        if relation in self._symmetric_cache:
            return True
        self.refresh_relation_cache()
        return relation in self._symmetric_cache

    def get_registered_relations(self) -> List[str]:
        """Returns a sorted list of registered RelationType, DerivedRelation, and declared inverse names."""
        self.refresh_relation_cache()
        return sorted(list(self._registered_relations_cache | set(self._inverses_cache.keys())))

    def register_relation_type(self, name: str, properties: Optional[Dict[str, Any]] = None) -> str:
        """Dynamically registers an ad-hoc relation as a formal RelationType."""
        clean_name = re.sub(r"[^a-zA-Z0-9_]", "", name.strip())
        rel_id = f"rel_{clean_name.lower()}"
        props = properties or {}
        self.upsert_node(node_id=rel_id, node_type="RelationType", name=clean_name, properties=props)
        self.conn.commit()
        self.refresh_relation_cache()
        return rel_id

    def refresh_format_cache(self):
        """Caches format_string definitions from NodeType and ValueType nodes."""
        self._format_cache = {}
        try:
            sql = "SELECT name, properties FROM nodes WHERE type IN ('NodeType', 'Type', 'ValueType');"
            rows = self.conn.execute(sql).fetchall()
            for r in rows:
                props = json.loads(r["properties"] or "{}")
                if "format_string" in props and props["format_string"]:
                    self._format_cache[r["name"]] = props["format_string"]
        except sqlite3.OperationalError:
            pass

    def get_type_format_string(self, node_type: str) -> Optional[str]:
        """Returns the format string for a given node or value type."""
        if not self._format_cache:
            self.refresh_format_cache()
        if node_type in self._format_cache:
            return self._format_cache[node_type]
        # Query DB directly in case new type was inserted
        try:
            row = self.conn.execute(
                "SELECT properties FROM nodes WHERE name = ? AND type IN ('NodeType', 'Type', 'ValueType') LIMIT 1;",
                (node_type,),
            ).fetchone()
            if row:
                props = json.loads(row["properties"] or "{}")
                fmt = props.get("format_string")
                if fmt:
                    self._format_cache[node_type] = fmt
                    return fmt
        except Exception:
            pass
        return None

    def format_node_label(
        self,
        node_type: str,
        properties: Optional[Dict[str, Any]] = None,
        fallback_name: Optional[str] = None,
        node_id: Optional[str] = None,
    ) -> str:
        """
        Computes the human-readable display label for a node based on its Type's format_string
        (e.g., "$first_name $last_name" for Person, "$title ($time_range)" for Event).
        Recursively formats nested composite ValueType dictionaries.
        Falls back to 'name', 'title', 'label', 'summary', fallback_name, or node_id if empty.
        """
        props = properties or {}
        if node_type == "TimeInterval" and "amount" in props and "unit" in props:
            amt = props["amount"]
            u = props["unit"]
            plural = f"{u}s" if amt != 1 and not str(u).endswith("s") else str(u)
            return f"{amt} {plural}"

        fmt = self.get_type_format_string(node_type)
        if fmt:

            def _repl(match):
                key = match.group(1) or match.group(2)
                val = props.get(key)
                if val is None:
                    return ""
                if isinstance(val, dict):
                    # Check for standard composite value conventions
                    if "start" in val and "end" in val:
                        return f"{val['start']} → {val['end']}"
                    if "lat" in val and ("lng" in val or "lon" in val):
                        lng_val = val.get("lng", val.get("lon"))
                        return f"({val['lat']}, {lng_val})"
                    if "amount" in val and "unit" in val:
                        amt = val["amount"]
                        u = val["unit"]
                        plural = f"{u}s" if amt != 1 and not u.endswith("s") else u
                        return f"{amt} {plural}"
                    if "amount" in val:
                        curr = val.get("currency", "USD")
                        return f"{val['amount']} {curr}"
                    return json.dumps(val)
                return str(val)

            formatted = re.sub(r"\$\{([a-zA-Z0-9_]+)\}|\$([a-zA-Z0-9_]+)", _repl, fmt)
            formatted = re.sub(r"\s+", " ", formatted).strip()
            if formatted:
                return formatted

        # Fallback cascade
        for k in ("name", "title", "label", "summary"):
            val = props.get(k)
            if val is not None and str(val).strip():
                return str(val).strip()

        if fallback_name and fallback_name.strip():
            return fallback_name.strip()
        if node_id and node_id.strip():
            return node_id.strip()
        return f"[{node_type}]"

    def get_type_fields(self, type_name_or_id: str) -> List[Dict[str, Any]]:
        """
        Returns declared fields for a NodeType or ValueType.
        Prioritizes the canonical declared 'fields' dictionary on the schema node itself
        (preserving schema declaration order), enriched with :has_field edge metadata,
        and falls back to :has_field edges if properties.fields is not defined.
        """
        try:
            node_row = self.conn.execute(
                """SELECT id, name, properties FROM nodes 
                   WHERE (name = ? OR id = ? OR id = ('node_' || lower(?)) OR id = ('val_' || lower(?)) OR id = ('val_' || replace(lower(?), ' ', '_'))) 
                     AND type IN ('NodeType', 'Type', 'ValueType') LIMIT 1;""",
                (type_name_or_id, type_name_or_id, type_name_or_id, type_name_or_id, type_name_or_id),
            ).fetchone()

            edge_fields_map = {}
            sql_edges = """
            SELECT e.properties as edge_props, v.name as target_type, v.properties as target_props
            FROM edges e
            JOIN nodes n ON e.source_id = n.id
            JOIN nodes v ON e.target_id = v.id
            WHERE (n.name = ? OR n.id = ? OR n.id = ('node_' || lower(?)) OR n.id = ('val_' || lower(?)) OR n.id = ('val_' || replace(lower(?), ' ', '_'))) AND e.relation = 'has_field';
            """
            rows = self.conn.execute(
                sql_edges, (type_name_or_id, type_name_or_id, type_name_or_id, type_name_or_id, type_name_or_id)
            ).fetchall()
            for r in rows:
                eprops = json.loads(r["edge_props"] or "{}")
                vprops = json.loads(r["target_props"] or "{}")
                fname = eprops.get("name")
                if fname:
                    edge_fields_map[fname] = {
                        "name": fname,
                        "type": r["target_type"],
                        "required": eprops.get("required", False),
                        "primitive": vprops.get("primitive", False),
                        "description": eprops.get("description") or vprops.get("description", ""),
                    }

            if node_row and node_row["properties"]:
                p = json.loads(node_row["properties"])
                fields_def = p.get("fields")
                if isinstance(fields_def, str):
                    try:
                        fields_def = json.loads(fields_def)
                    except Exception:
                        fields_def = {}
                if isinstance(fields_def, dict) and fields_def:
                    fields = []
                    for fname, fdef in fields_def.items():
                        if fname in edge_fields_map:
                            fields.append(edge_fields_map[fname])
                        else:
                            fdef_str = str(fdef).strip()
                            fdef_l = fdef_str.lower()
                            req = "required" in fdef_l
                            m = re.match(r"^([a-zA-Z0-9_<>]+)", fdef_str)
                            token_raw = m.group(1) if m else fdef_str
                            token = token_raw.lower()
                            token_snake = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", token_raw)
                            token_snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", token_snake).lower().strip("_")

                            matched_node = self.conn.execute(
                                """SELECT name, properties FROM nodes 
                                   WHERE id = ? OR id = ('val_' || ?) OR id = ('node_' || ?) 
                                      OR (type IN ('ValueType', 'NodeType', 'Type') AND lower(name) = lower(?)) LIMIT 1;""",
                                (token_raw, token_snake, token_snake, token_raw),
                            ).fetchone()

                            ftype = "String"
                            is_prim = True
                            if matched_node:
                                ftype = matched_node[0]
                                mn_props = json.loads(matched_node[1] or "{}")
                                is_prim = bool(mn_props.get("primitive", False))
                            elif token in ("geopoint", "geo_point") or "geopoint" in fdef_l or "geo_point" in fdef_l:
                                ftype = "GeoPoint"
                                is_prim = False
                            elif token in ("money", "currency") or "money" in fdef_l:
                                ftype = "Money"
                                is_prim = False
                            elif (
                                token in ("timerange", "time_range") or "timerange" in fdef_l or "time_range" in fdef_l
                            ):
                                ftype = "TimeRange"
                                is_prim = False
                            elif token in ("int", "integer") or ("int" in fdef_l and "point" not in fdef_l):
                                ftype = "Integer"
                            elif token in ("float", "number", "decimal", "double") or "float" in fdef_l or "decimal" in fdef_l:
                                ftype = "Float"
                            elif token in ("bool", "boolean") or "bool" in fdef_l:
                                ftype = "Boolean"
                            elif token in ("date", "datetime", "timestamp") or "date" in fdef_l or "datetime" in fdef_l:
                                ftype = "DateTime"
                            elif token in ("json", "dict", "map") or "json" in fdef_l or "dict" in fdef_l:
                                ftype = "JSON"

                            fields.append(
                                {
                                    "name": fname,
                                    "type": ftype,
                                    "required": req,
                                    "primitive": is_prim,
                                    "description": fdef_str,
                                }
                            )
                    return fields

            return list(edge_fields_map.values())
        except Exception:
            return []

    def get_type_template_properties(self, type_name_or_id: str) -> Dict[str, Any]:
        """
        Returns a dictionary of dummy/starter properties for a NodeType based on schema declarations.
        """
        if type_name_or_id == "NodeType":
            return {
                "name": "Vehicle",
                "description": "A motorized passenger vehicle",
                "format_string": "$make $model ($year)",
                "aliases": "Car, Automobile",
                "fields": {"make": "string (required)", "model": "string (required)", "year": "integer (optional)"},
            }
        elif type_name_or_id == "RelationType":
            return {
                "name": "owns",
                "description": "Indicates ownership of an asset",
                "inverse": "owned_by",
                "symmetric": False,
                "aliases": "possesses, holds",
            }
        elif type_name_or_id == "ValueType":
            return {
                "name": "Rating",
                "description": "Star rating score from 1 to 5",
                "primitive": True,
                "format_string": "$score",
            }

        fields = self.get_type_fields(type_name_or_id)
        if not fields:
            # Fallback: check if node has format_string or field declarations in properties
            fmt = self.get_type_format_string(type_name_or_id)
            if fmt:
                import re

                vars_found = re.findall(r"\$([a-zA-Z0-9_]+)", fmt)
                if vars_found:
                    return {v: "Sample" if v == "name" else f"Sample {v}" for v in vars_found}
            return {"name": f"Sample {type_name_or_id}"}

        def _dummy_val(fn: str, ft: str) -> Any:
            fn_l = fn.lower()
            if ft == "String":
                if "first" in fn_l:
                    return "Alex"
                if "last" in fn_l:
                    return "Smith"
                if "place" in fn_l or "city" in fn_l:
                    return "New York, NY"
                if "email" in fn_l:
                    return "alex@example.com"
                if "phone" in fn_l or "line_number" in fn_l:
                    return "+1-555-0100"
                if "code" in fn_l:
                    return "123"
                if "address" in fn_l:
                    return "123 Main St"
                if "filename" in fn_l:
                    return "file.pdf"
                if "mime" in fn_l:
                    return "text/plain"
                if "text" in fn_l:
                    return "Sample text"
                if "gender" in fn_l:
                    return "female"
                if "sport" in fn_l:
                    return "Soccer"
                if "season" in fn_l:
                    return "2026"
                if "title" in fn_l:
                    return f"Sample {type_name_or_id}"
                if "name" in fn_l:
                    return f"Sample {type_name_or_id}"
                if "summary" in fn_l:
                    return "Brief summary"
                if "description" in fn_l:
                    return f"{type_name_or_id} description"
                return f"Sample {fn}"
            elif ft == "Integer":
                return 0
            elif ft == "Float":
                return 0.0
            elif ft == "Boolean":
                return True
            elif ft == "DateTime":
                if "birth" in fn_l:
                    return "1990-01-01"
                if "death" in fn_l:
                    return ""
                return "2026-09-13T12:00:00Z"
            elif ft == "GeoPoint":
                return {"lat": 0.0, "lng": 0.0}
            elif ft == "Money":
                return {"amount": 25.0, "currency": "USD"}
            elif ft == "TimeRange":
                return {"start": "2026-09-13T10:00:00Z", "end": "2026-09-13T12:00:00Z", "timezone": "UTC"}
            elif "List" in ft or "Set" in ft:
                return []
            elif ft in ("Map", "JSON"):
                return {}
            return ""

        template = {}
        for f in fields:
            template[f["name"]] = _dummy_val(f["name"], f["type"])
        return template

    def get_value_types(self, include_primitives: bool = True) -> List[Dict[str, Any]]:
        """Returns all registered ValueTypes in the schema."""
        try:
            rows = self.conn.execute("SELECT id, name, properties FROM nodes WHERE type = 'ValueType';").fetchall()
            results = []
            for r in rows:
                props = json.loads(r["properties"] or "{}")
                is_prim = props.get("primitive", False)
                if not include_primitives and is_prim:
                    continue
                results.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "primitive": is_prim,
                        "description": props.get("description", ""),
                        "format_string": props.get("format_string"),
                    }
                )
            return results
        except Exception:
            return []

    def get_generic_type_info(self, type_name_or_id: str) -> Optional[Dict[str, Any]]:
        """
        Returns generic parameterization info for a ValueType (e.g. List<Message> -> generic_base: List, type_params: [Message]).
        """
        sql = """
        SELECT n.id, n.name, n.properties as node_props,
               e.properties as edge_props, v.id as param_target_id, v.name as param_target_name
        FROM nodes n
        LEFT JOIN edges e ON n.id = e.source_id AND e.relation = 'type_param'
        LEFT JOIN nodes v ON e.target_id = v.id
        WHERE (n.name = ? OR n.id = ?) AND n.type = 'ValueType';
        """
        try:
            rows = self.conn.execute(sql, (type_name_or_id, type_name_or_id)).fetchall()
            if not rows:
                return None
            node_props = json.loads(rows[0]["node_props"] or "{}")
            params = []
            for r in rows:
                if r["param_target_id"]:
                    eprops = json.loads(r["edge_props"] or "{}")
                    params.append(
                        {
                            "param": eprops.get("param", "Item"),
                            "target_id": r["param_target_id"],
                            "target_name": r["param_target_name"],
                        }
                    )
            return {
                "id": rows[0]["id"],
                "name": rows[0]["name"],
                "is_generic": node_props.get("is_generic", False),
                "generic_base": node_props.get("generic_base"),
                "params": params,
            }
        except Exception:
            return None

    def generate_node_id(self, node_type: str = "node") -> str:
        """Generates a collision-resistant clean node ID, e.g. 'person_3f8a9b2c'."""
        clean_type = re.sub(r"[^a-zA-Z0-9]", "", node_type or "node").lower()
        uid = uuid.uuid4().hex[:8]
        return f"{clean_type}_{uid}"

    def upsert_node(
        self,
        node_id: Optional[str] = None,
        node_type: str = "Concept",
        name: Optional[str] = None,
        properties: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Inserts or updates a node.
        If node_id is omitted, an ID is auto-generated.
        If name is omitted, it is computed using the Type's format_string and properties.
        Returns the node_id.
        """
        if properties is None:
            properties = {}

        if not node_id:
            raw_name = name or properties.get("name", "")
            if node_type == "NodeType" and raw_name:
                cname = re.sub(r"[^a-zA-Z0-9_]", "", str(raw_name).lower())
                node_id = f"node_{cname}" if cname else self.generate_node_id(node_type)
            elif node_type == "RelationType" and raw_name:
                cname = re.sub(r"[^a-zA-Z0-9_]", "", str(raw_name).lower())
                node_id = f"rel_{cname}" if cname else self.generate_node_id(node_type)
            elif node_type == "ValueType" and raw_name:
                cname = re.sub(r"[^a-zA-Z0-9_]", "", str(raw_name).lower())
                node_id = f"val_{cname}" if cname else self.generate_node_id(node_type)
            elif node_type == "QueryFunction" and raw_name:
                cname = re.sub(r"[^a-zA-Z0-9_]", "_", str(raw_name).lower()).strip("_")
                node_id = f"func_{cname}" if cname else self.generate_node_id(node_type)
            else:
                node_id = self.generate_node_id(node_type)

        if not name:
            name = self.format_node_label(node_type, properties, fallback_name="", node_id=node_id)

        props_json = json.dumps(properties)
        sql = """
        INSERT INTO nodes (id, type, name, properties, updated_at)
        VALUES (?, ?, ?, ?, unixepoch())
        ON CONFLICT(id) DO UPDATE SET
            type = excluded.type,
            name = excluded.name,
            properties = CASE
                WHEN excluded.type IN ('NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'Type', 'SchemaStream', 'NamedQuery', 'PathSummary', 'QueryFunction') THEN excluded.properties
                ELSE json_patch(COALESCE(nodes.properties, '{}'), excluded.properties)
            END,
            updated_at = unixepoch();
        """
        self.conn.execute(sql, (node_id, node_type, name, props_json))

        # Auto-sync :has_field edges if creating a NodeType or ValueType with declared fields
        if node_type in ("NodeType", "ValueType") and "fields" in properties:
            fields_def = properties["fields"]
            if isinstance(fields_def, str):
                try:
                    fields_def = json.loads(fields_def)
                except Exception:
                    fields_def = {}
            if isinstance(fields_def, dict):
                declared_field_names = set(fields_def.keys())
                # Delete any obsolete has_field edges no longer declared in schema
                existing_hf = self.conn.execute(
                    "SELECT id, properties FROM edges WHERE source_id = ? AND relation = 'has_field';",
                    (node_id,),
                ).fetchall()
                for hf in existing_hf:
                    hf_props = json.loads(hf["properties"] or "{}")
                    if hf_props.get("name") not in declared_field_names:
                        self.conn.execute("DELETE FROM edges WHERE id = ?;", (hf["id"],))

                for fname, ftype_val in fields_def.items():
                    f_raw = str(ftype_val).strip()
                    f_clean = f_raw.lower()
                    req = "required" in f_clean
                    m = re.match(r"^([a-zA-Z0-9_<>]+)", f_raw)
                    token_raw = m.group(1) if m else f_raw
                    token = token_raw.lower()

                    token_snake = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", token_raw)
                    token_snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", token_snake).lower().strip("_")

                    matched_node = self.conn.execute(
                        """SELECT id FROM nodes 
                           WHERE id = ? OR id = ('val_' || ?) OR id = ('node_' || ?) 
                              OR (type IN ('ValueType', 'NodeType', 'Type') AND lower(name) = lower(?)) LIMIT 1;""",
                        (token_raw, token_snake, token_snake, token_raw),
                    ).fetchone()

                    target_val = "val_string"
                    if matched_node:
                        target_val = matched_node[0]
                    elif token in ("geopoint", "geo_point") or "geopoint" in f_clean or "geo_point" in f_clean:
                        target_val = "val_geo_point"
                    elif token in ("timerange", "time_range") or "timerange" in f_clean or "time_range" in f_clean:
                        target_val = "val_time_range"
                    elif token in ("money", "currency") or "money" in f_clean:
                        target_val = "val_money"
                    elif token in ("int", "integer") or ("int" in f_clean and "point" not in f_clean):
                        target_val = "val_integer"
                    elif token in ("float", "number", "decimal", "double") or "float" in f_clean or "decimal" in f_clean:
                        target_val = "val_float"
                    elif token in ("bool", "boolean") or "bool" in f_clean:
                        target_val = "val_boolean"
                    elif token in ("date", "datetime", "timestamp") or "date" in f_clean or "datetime" in f_clean:
                        target_val = "val_datetime"
                    elif token in ("json", "dict", "map") or "json" in f_clean or "dict" in f_clean:
                        target_val = "val_json"
                    else:
                        custom_cand = f"val_{token}"
                        if self.conn.execute("SELECT 1 FROM nodes WHERE id = ?;", (custom_cand,)).fetchone():
                            target_val = custom_cand
                    target_exists = self.conn.execute("SELECT 1 FROM nodes WHERE id = ?;", (target_val,)).fetchone()
                    if target_exists:
                        try:
                            self.upsert_edge(
                                node_id,
                                target_val,
                                "has_field",
                                {"name": fname, "required": req, "description": str(ftype_val)},
                            )
                        except Exception:
                            pass

        if node_type in ("NodeType", "Type", "ValueType"):
            self.refresh_format_cache()
        if node_type in ("RelationType", "DerivedRelation", "Type"):
            self.refresh_relation_cache()

        return node_id

    def upsert_edge(self, source_id: str, target_id: str, relation: str, properties: Optional[Dict[str, Any]] = None):
        props = properties or {}
        props_json = json.dumps(props)
        field_name = props.get("name")

        if relation == "has_field" and field_name:
            existing = self.conn.execute(
                "SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND json_extract(properties, '$.name') = ? LIMIT 1;",
                (source_id, target_id, relation, field_name),
            ).fetchone()
            if existing:
                self.conn.execute("UPDATE edges SET properties = ? WHERE id = ?;", (props_json, existing["id"]))
                return
            else:
                self.conn.execute(
                    "INSERT INTO edges (source_id, target_id, relation, properties) VALUES (?, ?, ?, ?);",
                    (source_id, target_id, relation, props_json),
                )
                return

        # For regular domain edges, match on (source_id, target_id, relation)
        existing = self.conn.execute(
            "SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? LIMIT 1;",
            (source_id, target_id, relation),
        ).fetchone()
        if existing:
            self.conn.execute("UPDATE edges SET properties = ? WHERE id = ?;", (props_json, existing["id"]))
        else:
            self.conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, properties) VALUES (?, ?, ?, ?);",
                (source_id, target_id, relation, props_json),
            )

    def search_fts(self, query_text: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Finds candidate anchor nodes using FTS5 full-text search."""
        safe_query = re.sub(r"[^\w\s]", " ", query_text).strip()
        if not safe_query:
            return []
        match_expr = " OR ".join(safe_query.split())
        sql = """
        SELECT id, type, name, properties, rank
        FROM nodes_fts
        WHERE nodes_fts MATCH ?
        ORDER BY rank
        LIMIT ?;
        """
        try:
            rows = self.conn.execute(sql, (match_expr, limit)).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []

    def spreading_activation(
        self,
        anchor_ids: List[str],
        max_depth: int = 3,
        decay: float = 0.5,
        energy_cutoff: float = 0.12,
        limit: int = 15,
    ) -> List[Dict[str, Any]]:
        """
        Executes multi-source spreading activation in <2ms using SQLite recursive CTE.
        Returns the highest-energy activated subgraph hotspots.
        """
        if not anchor_ids:
            return []

        anchor_selects = " UNION ALL ".join(["SELECT ? AS node_id, 1.0 AS energy, 0 AS depth" for _ in anchor_ids])

        sql = f"""
        WITH RECURSIVE activation(node_id, energy, depth) AS (
            {anchor_selects}

            UNION ALL

            SELECT
                CASE WHEN e.source_id = a.node_id THEN e.target_id ELSE e.source_id END,
                a.energy * ?,
                a.depth + 1
            FROM activation a
            JOIN edges e ON (e.source_id = a.node_id OR e.target_id = a.node_id)
            WHERE a.depth < ? AND a.energy > ?
        )
        SELECT
            n.id,
            n.type,
            n.name,
            n.properties,
            ROUND(SUM(a.energy), 2) AS relevance_score
        FROM activation a
        JOIN nodes n ON n.id = a.node_id
        GROUP BY n.id
        ORDER BY relevance_score DESC
        LIMIT ?;
        """
        params = list(anchor_ids) + [decay, max_depth, energy_cutoff, limit]
        rows = self.conn.execute(sql, params).fetchall()

        results = []
        for r in rows:
            d = dict(r)
            d["properties"] = json.loads(d["properties"])
            results.append(d)
        return results

    def refresh_macro_cache(self):
        """Loads all DerivedRelation and PathSummary rules into memory as bidirectional macros."""
        self._macro_cache = {}
        # 1. Load legacy DerivedRelation nodes
        sql_dr = "SELECT id, name, properties FROM nodes WHERE type = 'DerivedRelation';"
        for r in self.conn.execute(sql_dr).fetchall():
            props = json.loads(r["properties"] or "{}")
            if "pattern" in props and props["pattern"]:
                self._macro_cache[r["name"]] = {
                    "type": "pattern",
                    "id": r["id"],
                    "name": r["name"],
                    "summary": props.get("summary") or r["name"],
                    "pattern": props["pattern"],
                    "symmetric": bool(props.get("symmetric", False)),
                    "description": props.get("description", ""),
                    "stream_id": props.get("stream_id", ""),
                }
            elif "macro_regex" in props and "macro_expansion" in props:
                raw_exp = props["macro_expansion"]
                converted_pat = re.sub(r"\\g<([a-zA-Z0-9_]+)>", r"\1", raw_exp)
                self._macro_cache[r["name"]] = {
                    "type": "pattern",
                    "id": r["id"],
                    "name": r["name"],
                    "summary": props.get("summary") or r["name"],
                    "pattern": converted_pat,
                    "regex": props["macro_regex"],
                    "expansion": props["macro_expansion"],
                    "symmetric": bool(props.get("symmetric", False)),
                    "description": props.get("description", ""),
                    "stream_id": props.get("stream_id", ""),
                }

        # 2. Load PathSummary nodes (each pattern automatically functions as a Cypher macro!)
        sql_ps = """
            SELECT n.id, n.name, n.properties, e.source_id as stream_id
            FROM nodes n
            LEFT JOIN edges e ON e.target_id = n.id AND e.relation = 'defines_summary'
            WHERE n.type = 'PathSummary';
        """
        for r in self.conn.execute(sql_ps).fetchall():
            props = json.loads(r["properties"] or "{}")
            pat = props.get("pattern", "")
            if pat:
                rule_name = r["name"]
                summary_label = props.get("summary") or rule_name
                entry = {
                    "type": "pattern",
                    "id": r["id"],
                    "name": rule_name,
                    "summary": summary_label,
                    "pattern": pat,
                    "symmetric": bool(props.get("symmetric", False)),
                    "description": props.get("description", ""),
                    "stream_id": r["stream_id"] or props.get("stream_id", ""),
                }
                self._macro_cache[rule_name] = entry
                if summary_label and summary_label != rule_name:
                    self._macro_cache[summary_label] = entry

    def expand_cypher_macros(self, cypher_query: str) -> str:
        """Expands virtual derived edges into concrete base paths in Cypher."""
        if not self._macro_cache:
            self.refresh_macro_cache()
        from cypher_engine import expand_pattern_macro

        expanded = cypher_query
        for _ in range(5):  # allow chained macro expansion up to 5 hops
            modified = False
            for rel_name, macro in self._macro_cache.items():
                if f":{rel_name}" in expanded:
                    mtype = macro.get("type", "regex")
                    if mtype == "pattern":
                        new_expanded = expand_pattern_macro(
                            expanded, rel_name, macro["pattern"], symmetric=macro.get("symmetric", False)
                        )
                        if new_expanded != expanded:
                            expanded = new_expanded
                            modified = True
                    else:
                        rgx = macro["regex"]
                        rgx_flex = rgx.replace(r"(?P<a>\w+)", r"(?P<a>[a-zA-Z0-9_]+(?::[a-zA-Z0-9_]+)?)")
                        rgx_flex = rgx_flex.replace(r"(?P<b>\w+)", r"(?P<b>[a-zA-Z0-9_]+(?::[a-zA-Z0-9_]+)?)")
                        try:
                            new_expanded = re.sub(rgx_flex, macro["expansion"], expanded)
                        except Exception:
                            new_expanded = re.sub(rgx, macro["expansion"], expanded)
                        if new_expanded != expanded:
                            expanded = new_expanded
                            modified = True
            if not modified:
                break
        return expanded

    def compile_cypher_to_sql(self, cypher_query: str, expand_macros: bool = True) -> str:
        """Compiles an openCypher query to an executable SQLite SQL string."""
        import cypher_engine

        return cypher_engine.compile_cypher_to_sql(
            cypher_query,
            expand_macros=expand_macros,
            macro_expander=self.expand_cypher_macros,
            inverses_map=self.get_inverses_map(),
        )

    def execute_cypher(self, cypher_query: str, params: Optional[dict] = None):
        """Executes an openCypher query with automatic macro expansion against SQLite."""
        import cypher_engine

        return cypher_engine.execute_cypher(
            self.conn,
            cypher_query,
            params=params,
            macro_expander=self.expand_cypher_macros,
            inverses_map=self.get_inverses_map(),
            path_summaries=self.get_path_summaries(),
            function_resolver=self.get_query_function_by_name,
        )

    def get_path_summaries(self, stream_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns registered PathSummary rules, optionally filtered by schema stream."""
        if stream_id:
            sql = """
            SELECT n.id, n.name, n.properties, e.source_id as stream_id
            FROM nodes n
            JOIN edges e ON e.target_id = n.id AND e.relation = 'defines_summary'
            WHERE n.type = 'PathSummary' AND e.source_id = ?
            ORDER BY n.id;
            """
            rows = self.conn.execute(sql, (stream_id,)).fetchall()
        else:
            sql = """
            SELECT n.id, n.name, n.properties, e.source_id as stream_id
            FROM nodes n
            LEFT JOIN edges e ON e.target_id = n.id AND e.relation = 'defines_summary'
            WHERE n.type = 'PathSummary'
            ORDER BY n.id;
            """
            rows = self.conn.execute(sql).fetchall()

        summaries = []
        for r in rows:
            props = json.loads(r["properties"] or "{}")
            summaries.append({
                "id": r["id"],
                "name": r["name"],
                "summary": props.get("summary") or r["name"],
                "pattern": props.get("pattern", ""),
                "description": props.get("description", ""),
                "symmetric": bool(props.get("symmetric", False)),
                "stream_id": r["stream_id"] or props.get("stream_id", ""),
            })
        return summaries

    def save_named_query(
        self,
        query_id: Optional[str],
        name: str,
        description: str,
        cypher: str,
        params: Optional[Dict[str, Any]] = None,
        stream_id: Optional[str] = None,
    ) -> str:
        """Saves a query as a first-class QueryFunction node in SQLite and connects it to a SchemaStream."""
        if not stream_id:
            streams = [r[0] for r in self.conn.execute("SELECT id FROM nodes WHERE type = 'SchemaStream' ORDER BY id;").fetchall()]
            stream_id = streams[0] if streams else "stream_schema_core"

        q_name = name.strip() or "Unnamed Query"
        q_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", q_name.lower()).strip("_")
        stream_slug = stream_id.replace("stream_schema_", "").replace("stream_", "")
        qid = query_id or f"query_{stream_slug}_{q_slug}"

        return self.save_query_function(
            func_id=qid,
            name=name,
            description=description,
            implementation_type="cypher",
            cypher=cypher,
            params=params,
            stream_id=stream_id,
        )

    def delete_named_query(self, query_id: str) -> bool:
        """Deletes a QueryFunction / NamedQuery node and its incident edges from SQLite."""
        return self.delete_query_function(query_id)

    def save_query_function(
        self,
        func_id: Optional[str],
        name: str,
        description: str,
        implementation_type: str = "cypher",
        cypher: str = "",
        python_handler: str = "",
        params: Optional[dict] = None,
        returns: Optional[dict] = None,
        operates_on: Optional[List[str]] = None,
        returns_type: Optional[List[str]] = None,
        stream_id: Optional[str] = None,
    ) -> str:
        """Saves a QueryFunction as a first-class node in SQLite and updates semantic schema edges."""
        if not stream_id:
            streams = [r[0] for r in self.conn.execute("SELECT id FROM nodes WHERE type = 'SchemaStream' ORDER BY id;").fetchall()]
            stream_id = streams[0] if streams else "stream_schema_core"

        f_name = name.strip() or "Unnamed Function"
        f_slug = re.sub(r"[^a-zA-Z0-9_]+", "_", f_name.lower()).strip("_")
        stream_slug = stream_id.replace("stream_schema_", "").replace("stream_", "")
        fid = func_id or f"func_{stream_slug}_{f_slug}"

        props = {
            "name": f_name,
            "description": description or "",
            "implementation_type": implementation_type or "cypher",
            "cypher": cypher or "",
            "python_handler": python_handler or "",
            "params": params or {},
            "returns": returns or {},
            "stream_id": stream_id,
        }
        self.upsert_node(
            node_id=fid,
            node_type="QueryFunction",
            name=f_name,
            properties=props,
        )

        # Update defines_function and defines_query edge from owning stream
        self.conn.execute(
            "DELETE FROM edges WHERE target_id = ? AND relation IN ('defines_function', 'defines_query');",
            (fid,),
        )
        self.upsert_edge(
            source_id=stream_id,
            target_id=fid,
            relation="defines_function",
            properties={"stream_id": stream_id},
        )
        self.upsert_edge(
            source_id=stream_id,
            target_id=fid,
            relation="defines_query",
            properties={"stream_id": stream_id},
        )

        # Update operates_on edges if provided
        if operates_on is not None:
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND relation = 'operates_on';",
                (fid,),
            )
            for t_name in operates_on:
                t_node = self.conn.execute("SELECT id FROM nodes WHERE (name = ? OR id = ?) AND type IN ('NodeType', 'Type');", (t_name, t_name)).fetchone()
                if t_node:
                    self.upsert_edge(fid, t_node["id"], "operates_on")

        # Update returns_type edges if provided
        if returns_type is not None:
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND relation = 'returns_type';",
                (fid,),
            )
            for r_name in returns_type:
                r_node = self.conn.execute("SELECT id FROM nodes WHERE (name = ? OR id = ?) AND type IN ('NodeType', 'ValueType', 'Type');", (r_name, r_name)).fetchone()
                if r_node:
                    self.upsert_edge(fid, r_node["id"], "returns_type")

        self.conn.commit()
        return fid

    def delete_query_function(self, func_id: str) -> bool:
        """Deletes a QueryFunction node and its incident edges from SQLite."""
        self.conn.execute("DELETE FROM edges WHERE source_id = ? OR target_id = ?;", (func_id, func_id))
        self.conn.execute("DELETE FROM nodes WHERE id = ?;", (func_id,))
        self.conn.commit()
        return True

    def save_path_summary(
        self,
        summary_id: Optional[str],
        name: str,
        summary: str,
        pattern: str,
        description: str = "",
        stream_id: Optional[str] = None,
        symmetric: bool = False,
    ) -> str:
        """Saves a PathSummary rule as a first-class node in SQLite and connects it to a SchemaStream."""
        if not stream_id:
            streams = [r[0] for r in self.conn.execute("SELECT id FROM nodes WHERE type = 'SchemaStream' ORDER BY id;").fetchall()]
            stream_id = streams[0] if streams else "stream_schema_core"

        ps_name = name.strip() or summary.strip() or "custom_rule"
        ps_summary = summary.strip() or ps_name
        slug = re.sub(r"[^a-zA-Z0-9_]+", "_", ps_summary.lower()).strip("_")
        stream_slug = stream_id.replace("stream_schema_", "").replace("stream_", "")
        psid = summary_id or f"summary_{stream_slug}_{slug}"

        props = {
            "name": ps_name,
            "summary": ps_summary,
            "pattern": pattern.strip(),
            "description": description or "",
            "symmetric": bool(symmetric),
            "stream_id": stream_id,
        }
        self.upsert_node(
            node_id=psid,
            node_type="PathSummary",
            name=ps_name,
            properties=props,
        )
        self.conn.execute(
            "DELETE FROM edges WHERE target_id = ? AND relation = 'defines_summary';",
            (psid,),
        )
        self.upsert_edge(
            source_id=stream_id,
            target_id=psid,
            relation="defines_summary",
            properties={"stream_id": stream_id},
        )
        self.conn.commit()
        self.refresh_macro_cache()
        return psid

    def delete_path_summary(self, summary_id: str) -> bool:
        """Deletes a PathSummary node and its incident edges from SQLite."""
        self.conn.execute("DELETE FROM edges WHERE source_id = ? OR target_id = ?;", (summary_id, summary_id))
        self.conn.execute("DELETE FROM nodes WHERE id = ?;", (summary_id,))
        self.conn.commit()
        self.refresh_macro_cache()
        return True

    def get_schema_vocabulary(self) -> Dict[str, List[str]]:
        """Returns the dynamic vocabulary of all schema types, relations, value types, and property keys."""
        # 1. Value Types
        value_types = [r[0] for r in self.conn.execute("SELECT name FROM nodes WHERE type = 'ValueType';").fetchall()]
        primitive_types = [
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM nodes WHERE type = 'ValueType' AND json_extract(properties, '$.primitive') = 1;"
            ).fetchall()
        ]

        # 2. Registered Schema NodeTypes and MetaTypes (excluding ValueType, NamedQuery, PathSummary, and QueryFunction instances)
        meta_types = [
            r[0]
            for r in self.conn.execute(
                "SELECT DISTINCT type FROM nodes WHERE type NOT IN ('ValueType', 'NamedQuery', 'PathSummary', 'QueryFunction');"
            ).fetchall()
        ]
        seed_types = [
            r[0] for r in self.conn.execute("SELECT name FROM nodes WHERE type IN ('NodeType', 'Type');").fetchall()
        ]
        node_types = sorted(list((set(meta_types) | set(seed_types)) - set(primitive_types)))

        # 3. Registered Schema RelationTypes, Inverses & DerivedRelations
        relations = [
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM nodes WHERE type IN ('RelationType', 'DerivedRelation');"
            ).fetchall()
        ]
        inverses = list(self.get_inverses_map().keys())
        edge_instances = [r[0] for r in self.conn.execute("SELECT DISTINCT relation FROM edges;").fetchall()]
        all_relations = sorted(list(set(relations + inverses + edge_instances)))

        # 4. Property keys across all nodes
        keys = [
            r[0] for r in self.conn.execute("SELECT DISTINCT key FROM nodes, json_each(nodes.properties);").fetchall()
        ]

        return {
            "node_types": sorted(node_types),
            "edge_relations": all_relations,
            "value_types": sorted(value_types),
            "property_keys": sorted(keys),
        }

    def get_schema_streams(self) -> List[Dict[str, Any]]:
        """Returns all SchemaStream nodes from the graph along with their declared node types, relation types, and queries."""
        query = """
            SELECT s.id, s.name, s.properties,
                   (SELECT GROUP_CONCAT(n.name) FROM edges e JOIN nodes n ON e.target_id = n.id WHERE e.source_id = s.id AND e.relation = 'defines_type') as declared_types,
                   (SELECT GROUP_CONCAT(r.name) FROM edges e2 JOIN nodes r ON e2.target_id = r.id WHERE e2.source_id = s.id AND e2.relation = 'defines_relation') as declared_relations,
                   (SELECT GROUP_CONCAT(q.name) FROM edges e4 JOIN nodes q ON e4.target_id = q.id WHERE e4.source_id = s.id AND e4.relation = 'defines_query') as declared_queries,
                   (SELECT GROUP_CONCAT(f.name) FROM edges e5 JOIN nodes f ON e5.target_id = f.id WHERE e5.source_id = s.id AND e5.relation = 'defines_function') as declared_functions,
                   (SELECT GROUP_CONCAT(e3.target_id) FROM edges e3 WHERE e3.source_id = s.id AND e3.relation = 'depends_on') as dependencies
            FROM nodes s
            WHERE s.type = 'SchemaStream'
            ORDER BY s.name ASC;
        """
        rows = self.conn.execute(query).fetchall()
        streams = []
        for r in rows:
            props = json.loads(r["properties"] or "{}")
            types = [t.strip() for t in (r["declared_types"] or "").split(",") if t.strip()]
            rels = [rel.strip() for rel in (r["declared_relations"] or "").split(",") if rel.strip()]
            queries = [q.strip() for q in (r["declared_queries"] or "").split(",") if q.strip()]
            funcs = [f.strip() for f in (r["declared_functions"] or "").split(",") if f.strip()]
            deps = [d.strip() for d in (r["dependencies"] or "").split(",") if d.strip()]
            streams.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "description": props.get("description", ""),
                    "icon": props.get("icon", "📦"),
                    "types": sorted(list(set(types))),
                    "declared_types": sorted(list(set(types))),
                    "relations": sorted(list(set(rels))),
                    "declared_relations": sorted(list(set(rels))),
                    "queries": sorted(list(set(queries))),
                    "declared_queries": sorted(list(set(queries))),
                    "functions": sorted(list(set(funcs))),
                    "declared_functions": sorted(list(set(funcs))),
                    "dependencies": sorted(list(set(deps))),
                    "properties": props,
                }
            )
        return streams

    def get_stream_node_types(self, stream_id: str) -> List[str]:
        """Returns all NodeType names declared by a given SchemaStream."""
        query = """
            SELECT DISTINCT n.name
            FROM edges e
            JOIN nodes n ON e.target_id = n.id
            WHERE e.source_id = ? AND e.relation = 'defines_type';
        """
        rows = self.conn.execute(query, (stream_id,)).fetchall()
        return [r["name"] for r in rows]

    def get_stream_relation_types(self, stream_id: str) -> List[str]:
        """Returns all RelationType and DerivedRelation names declared by a given SchemaStream."""
        query = """
            SELECT DISTINCT n.name
            FROM edges e
            JOIN nodes n ON e.target_id = n.id
            WHERE e.source_id = ? AND e.relation = 'defines_relation';
        """
        rows = self.conn.execute(query, (stream_id,)).fetchall()
        return [r["name"] for r in rows]

    def get_stream_queries(self, stream_id: str) -> List[Dict[str, Any]]:
        """Returns all NamedQuery objects declared by a given SchemaStream."""
        return self.get_schema_queries(stream_id=stream_id)

    def get_query_functions(self, stream_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all registered QueryFunction and NamedQuery definitions with their derived output types, icons, and relations."""
        from cypher_engine import derive_output_type, get_output_type_icon
        sql = """
            SELECT n.id, n.name, n.properties, s.name as stream_name, s.id as stream_id, json_extract(s.properties, '$.icon') as stream_icon,
                   (SELECT GROUP_CONCAT(tgt.name) FROM edges e2 JOIN nodes tgt ON e2.target_id = tgt.id WHERE e2.source_id = n.id AND e2.relation = 'operates_on') as operates_on,
                   (SELECT GROUP_CONCAT(tgt2.name) FROM edges e3 JOIN nodes tgt2 ON e3.target_id = tgt2.id WHERE e3.source_id = n.id AND e3.relation = 'returns_type') as returns_type
            FROM nodes n
            LEFT JOIN edges e ON e.target_id = n.id AND e.relation IN ('defines_function', 'defines_query')
            LEFT JOIN nodes s ON e.source_id = s.id
            WHERE n.type IN ('QueryFunction', 'NamedQuery')
        """
        params = []
        if stream_id:
            sql += " AND (s.id = ? OR json_extract(n.properties, '$.stream_id') = ?)"
            params = [stream_id, stream_id]
        sql += " ORDER BY s.name ASC, n.name ASC;"
        rows = self.conn.execute(sql, params).fetchall()
        results = []
        seen_ids = set()
        for r in rows:
            if r["id"] in seen_ids:
                continue
            seen_ids.add(r["id"])
            props = json.loads(r["properties"] or "{}")
            op_list = [x.strip() for x in (r["operates_on"] or "").split(",") if x.strip()]
            ret_list = [x.strip() for x in (r["returns_type"] or "").split(",") if x.strip()]
            item = {
                "id": r["id"],
                "name": r["name"] or props.get("name", "unnamed_function"),
                "description": props.get("description", ""),
                "implementation_type": props.get("implementation_type", "cypher"),
                "cypher": props.get("cypher", ""),
                "python_handler": props.get("python_handler", ""),
                "params": props.get("params", {}),
                "returns": props.get("returns", {}),
                "operates_on": op_list,
                "returns_type": ret_list,
                "stream_id": r["stream_id"] or props.get("stream_id", ""),
                "stream_name": r["stream_name"] or "Global",
                "stream_icon": r["stream_icon"] or "⚡",
            }
            output_type = derive_output_type(item)
            item["output_type"] = output_type
            item["output_icon"] = get_output_type_icon(output_type)
            results.append(item)
        return results

    def get_schema_queries(self, stream_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all registered query and function definitions, aliased to get_query_functions."""
        return self.get_query_functions(stream_id=stream_id)

    def get_query_function_by_name(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        """Finds a QueryFunction or NamedQuery by its name or ID."""
        from cypher_engine import derive_output_type, get_output_type_icon
        sql = """
            SELECT n.id, n.name, n.properties, s.name as stream_name, s.id as stream_id, json_extract(s.properties, '$.icon') as stream_icon,
                   (SELECT GROUP_CONCAT(tgt.name) FROM edges e2 JOIN nodes tgt ON e2.target_id = tgt.id WHERE e2.source_id = n.id AND e2.relation = 'operates_on') as operates_on,
                   (SELECT GROUP_CONCAT(tgt2.name) FROM edges e3 JOIN nodes tgt2 ON e3.target_id = tgt2.id WHERE e3.source_id = n.id AND e3.relation = 'returns_type') as returns_type
            FROM nodes n
            LEFT JOIN edges e ON e.target_id = n.id AND e.relation IN ('defines_function', 'defines_query')
            LEFT JOIN nodes s ON e.source_id = s.id
            WHERE n.type IN ('QueryFunction', 'NamedQuery') AND (n.name = ? OR n.id = ? OR lower(n.name) = lower(?))
            LIMIT 1;
        """
        row = self.conn.execute(sql, (name_or_id, name_or_id, name_or_id)).fetchone()
        if not row:
            return None
        props = json.loads(row["properties"] or "{}")
        op_list = [x.strip() for x in (row["operates_on"] or "").split(",") if x.strip()]
        ret_list = [x.strip() for x in (row["returns_type"] or "").split(",") if x.strip()]
        item = {
            "id": row["id"],
            "name": row["name"] or props.get("name", "unnamed_function"),
            "description": props.get("description", ""),
            "implementation_type": props.get("implementation_type", "cypher"),
            "cypher": props.get("cypher", ""),
            "python_handler": props.get("python_handler", ""),
            "params": props.get("params", {}),
            "returns": props.get("returns", {}),
            "operates_on": op_list,
            "returns_type": ret_list,
            "stream_id": row["stream_id"] or props.get("stream_id", ""),
            "stream_name": row["stream_name"] or "Global",
            "stream_icon": row["stream_icon"] or "⚡",
        }
        output_type = derive_output_type(item)
        item["output_type"] = output_type
        item["output_icon"] = get_output_type_icon(output_type)
        return item

    def get_query_by_name(self, name_or_id: str) -> Optional[Dict[str, Any]]:
        """Finds a QueryFunction or NamedQuery by its name or ID."""
        return self.get_query_function_by_name(name_or_id)

    def execute_named_query(self, name_or_id: str, params: Optional[Dict[str, Any]] = None):
        """Executes a schema-packaged QueryFunction or NamedQuery by name or ID with optional parameter overrides."""
        q = self.get_query_function_by_name(name_or_id)
        if not q:
            raise ValueError(f"NamedQuery or QueryFunction not found: '{name_or_id}'")
        merged_params = {}
        for p_name, p_def in q.get("params", {}).items():
            if isinstance(p_def, dict) and "default" in p_def:
                merged_params[p_name] = p_def["default"]
        if params:
            merged_params.update(params)

        if q.get("implementation_type") == "python" and q.get("python_handler"):
            param_str = ", ".join(f"${k}" for k in q.get("params", {}).keys())
            yield_str = ", ".join(q.get("returns", {}).keys())
            call_cypher = f"CALL {q['name']}({param_str}) YIELD {yield_str}"
            return self.execute_cypher(call_cypher, params=merged_params)
        return self.execute_cypher(q["cypher"], params=merged_params)
        if not row:
            return None
        props = json.loads(row["properties"] or "{}")
        op_list = [x.strip() for x in (row["operates_on"] or "").split(",") if x.strip()]
        ret_list = [x.strip() for x in (row["returns_type"] or "").split(",") if x.strip()]
        return {
            "id": row["id"],
            "name": row["name"] or props.get("name", "unnamed_function"),
            "description": props.get("description", ""),
            "implementation_type": props.get("implementation_type", "cypher"),
            "cypher": props.get("cypher", ""),
            "python_handler": props.get("python_handler", ""),
            "params": props.get("params", {}),
            "returns": props.get("returns", {}),
            "operates_on": op_list,
            "returns_type": ret_list,
            "stream_id": row["stream_id"] or props.get("stream_id", ""),
            "stream_name": row["stream_name"] or "Global",
            "stream_icon": row["stream_icon"] or "⚡",
        }

    def get_callable_functions_schema(self, stream_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Exports all registered QueryFunctions in OpenAI / Claude / Gemini compatible tool-calling schema format.
        Useful for feeding directly into LLMs for text-to-query reasoning.
        """
        funcs = self.get_query_functions()
        if stream_id:
            funcs = [f for f in funcs if f.get("stream_id") == stream_id]
        tool_schemas = []
        for f in funcs:
            properties_schema = {}
            required_params = []
            for p_name, p_def in f.get("params", {}).items():
                if isinstance(p_def, dict):
                    properties_schema[p_name] = {
                        "type": p_def.get("type", "string"),
                        "description": p_def.get("description", ""),
                    }
                    if "default" in p_def:
                        properties_schema[p_name]["default"] = p_def["default"]
                    else:
                        required_params.append(p_name)
                else:
                    properties_schema[p_name] = {"type": "string"}
            returns_info = {
                ret_name: (r_info.get("type") if isinstance(r_info, dict) else str(r_info))
                for ret_name, r_info in f.get("returns", {}).items()
            }
            desc = f.get("description", "")
            output_type = f.get("output_type", "table")
            output_icon = f.get("output_icon", "📊")
            prefix = f"[{output_icon} Output: {output_type.capitalize()}]"
            desc = f"{prefix} {desc}".strip()
            if f.get("operates_on"):
                desc += f" Operates on: {', '.join(f['operates_on'])}."
            if returns_info:
                desc += f" Yields: {json.dumps(returns_info)}."

            tool_schemas.append({
                "type": "function",
                "function": {
                    "name": f["name"],
                    "description": desc,
                    "parameters": {
                        "type": "object",
                        "properties": properties_schema,
                        "required": required_params,
                    },
                },
                "metadata": {
                    "output_type": output_type,
                    "output_icon": output_icon,
                    "implementation_type": f.get("implementation_type"),
                    "operates_on": f.get("operates_on", []),
                    "returns_type": f.get("returns_type", []),
                    "returns": f.get("returns", {}),
                    "cypher_example": f"CALL {f['name']}(...) YIELD {', '.join(f.get('returns', {}).keys()) or '*'}",
                }
            })
        return tool_schemas

    def audit_schema_conformance(self) -> Dict[str, List[Dict[str, Any]]]:
        """
        Audits all nodes and edges in the database against loaded ontology schemas.
        Returns:
            {
                "unrecognized_types": [{"node_id": ..., "type": ..., "reason": ...}, ...],
                "unexpected_properties": [{"node_id": ..., "type": ..., "property": ..., "properties": ...}, ...],
                "disallowed_edges": [{"edge_id": ..., "source_id": ..., "source_type": ..., "relation": ..., "target_id": ..., "target_type": ...}, ...],
            }
        """
        # 1. Unrecognized Types
        sql_unrec = """
        SELECT n.id, n.type
        FROM nodes n
        WHERE n.type NOT IN (SELECT name FROM nodes WHERE type IN ('NodeType', 'ValueType', 'Type'))
          AND n.type NOT IN ('NodeType', 'ValueType', 'Type', 'RelationType', 'DerivedRelation', 'SchemaStream', 'DataStream', 'NamedQuery', 'PathSummary', 'QueryFunction');
        """
        unrec_rows = self.conn.execute(sql_unrec).fetchall()
        unrecognized_types = [
            {"node_id": r["id"], "type": r["type"], "reason": f"Type '{r['type']}' is not declared in any schema"}
            for r in unrec_rows
        ]

        # 2. Undeclared Properties (excluding stream_id and extra_properties)
        sql_props = """
        SELECT n.id, n.type, p.key, n.properties
        FROM nodes n
        JOIN json_each(n.properties) p
        JOIN nodes t ON t.type IN ('NodeType', 'ValueType') AND t.name = n.type
        WHERE p.key NOT IN ('stream_id', 'extra_properties')
          AND json_extract(t.properties, '$.fields.' || p.key) IS NULL;
        """
        prop_rows = self.conn.execute(sql_props).fetchall()
        unexpected_properties = [
            {
                "node_id": r["id"],
                "type": r["type"],
                "property": r["key"],
                "properties": json.loads(r["properties"] or "{}"),
                "reason": f"Property '{r['key']}' is not declared on {r['type']}",
            }
            for r in prop_rows
        ]

        # 3. Disallowed Edges between data nodes
        sql_edges = """
        SELECT e.id, e.source_id, src.type AS source_type, e.relation, e.target_id, tgt.type AS target_type
        FROM edges e
        JOIN nodes src ON e.source_id = src.id
        JOIN nodes tgt ON e.target_id = tgt.id
        WHERE src.type NOT IN ('NodeType', 'ValueType', 'Type', 'RelationType', 'DerivedRelation', 'SchemaStream', 'DataStream', 'NamedQuery', 'PathSummary', 'QueryFunction')
          AND tgt.type NOT IN ('NodeType', 'ValueType', 'Type', 'RelationType', 'DerivedRelation', 'SchemaStream', 'DataStream', 'NamedQuery', 'PathSummary', 'QueryFunction')
          AND NOT EXISTS (
              SELECT 1 FROM edges se
              JOIN nodes s_src ON se.source_id = s_src.id
              JOIN nodes s_tgt ON se.target_id = s_tgt.id
              WHERE s_src.name = src.type AND s_tgt.name = tgt.type AND se.relation = e.relation
          )
          AND NOT EXISTS (
              SELECT 1 FROM edges se
              JOIN nodes s_src ON se.source_id = s_src.id
              JOIN nodes s_tgt ON se.target_id = s_tgt.id
              JOIN nodes r ON r.type IN ('RelationType', 'DerivedRelation') AND r.name = e.relation
              WHERE s_src.name = tgt.type AND s_tgt.name = src.type AND se.relation = e.relation
                AND json_extract(r.properties, '$.symmetric') = 1
          )
          AND NOT EXISTS (
              SELECT 1 FROM edges se
              JOIN nodes s_src ON se.source_id = s_src.id
              JOIN nodes s_tgt ON se.target_id = s_tgt.id
              JOIN nodes r ON r.type IN ('RelationType', 'DerivedRelation') AND r.name = se.relation
              WHERE s_src.name = tgt.type AND s_tgt.name = src.type
                AND json_extract(r.properties, '$.inverse') = e.relation
          );
        """
        edge_rows = self.conn.execute(sql_edges).fetchall()
        disallowed_edges = [
            {
                "edge_id": r["id"],
                "source_id": r["source_id"],
                "source_type": r["source_type"],
                "relation": r["relation"],
                "target_id": r["target_id"],
                "target_type": r["target_type"],
                "reason": f"Relation ':{r['relation']}' between [{r['source_type']}] and [{r['target_type']}] is not allowed",
            }
            for r in edge_rows
        ]

        return {
            "unrecognized_types": unrecognized_types,
            "unexpected_properties": unexpected_properties,
            "disallowed_edges": disallowed_edges,
        }

    def get_stream_dependencies(self, stream_id: str) -> List[str]:
        """Returns direct prerequisite stream IDs that the given stream depends on."""
        query = """
            SELECT DISTINCT target_id
            FROM edges
            WHERE source_id = ? AND relation = 'depends_on'
            ORDER BY target_id ASC;
        """
        rows = self.conn.execute(query, (stream_id,)).fetchall()
        return [r["target_id"] for r in rows]

    def get_stream_dependents(self, stream_id: str) -> List[str]:
        """Returns direct stream IDs that depend on the given stream as a prerequisite."""
        query = """
            SELECT DISTINCT source_id
            FROM edges
            WHERE target_id = ? AND relation = 'depends_on'
            ORDER BY source_id ASC;
        """
        rows = self.conn.execute(query, (stream_id,)).fetchall()
        return [r["source_id"] for r in rows]

    def get_streams_in_dependency_order(self, stream_type: Optional[str] = "SchemaStream") -> List[str]:
        """
        Computes a topological sort (Kahn's algorithm) of streams such that all prerequisite
        streams strictly precede the streams that depend on them.

        Args:
            stream_type: If provided, restricts considered stream nodes to this type (e.g. 'SchemaStream').
                         If None, includes all nodes involved in depends_on relations or SchemaStream.

        Returns:
            List of stream IDs in deterministic topological order.

        Raises:
            ValueError: If a cyclic dependency is detected.
        """
        if stream_type:
            rows = self.conn.execute("SELECT id FROM nodes WHERE type = ?;", (stream_type,)).fetchall()
            stream_pool = {r["id"] for r in rows}
        else:
            rows = self.conn.execute("SELECT id FROM nodes WHERE type = 'SchemaStream';").fetchall()
            stream_pool = {r["id"] for r in rows}

        edge_rows = self.conn.execute(
            "SELECT source_id, target_id FROM edges WHERE relation = 'depends_on';"
        ).fetchall()
        for r in edge_rows:
            if not stream_type or (r["source_id"] in stream_pool and r["target_id"] in stream_pool):
                stream_pool.add(r["source_id"])
                stream_pool.add(r["target_id"])

        prereqs: Dict[str, Set[str]] = {s: set() for s in stream_pool}
        dependents: Dict[str, Set[str]] = {s: set() for s in stream_pool}

        for r in edge_rows:
            u = r["source_id"]  # dependent
            v = r["target_id"]  # prerequisite
            if u in stream_pool and v in stream_pool:
                prereqs[u].add(v)
                dependents[v].add(u)

        unresolved_count = {s: len(prereqs[s]) for s in stream_pool}
        ready = sorted([s for s in stream_pool if unresolved_count[s] == 0])
        ordered: List[str] = []

        while ready:
            curr = ready.pop(0)
            ordered.append(curr)

            for dep in sorted(dependents[curr]):
                unresolved_count[dep] -= 1
                if unresolved_count[dep] == 0:
                    ready.append(dep)
                    ready.sort()

        if len(ordered) < len(stream_pool):
            unresolved = [s for s in stream_pool if s not in ordered]
            raise ValueError(f"Cyclic dependency detected among streams: {unresolved}")

        return ordered

    def validate_dataset(self, data: Dict[str, Any]) -> Tuple[bool, List[str], List[str]]:
        """
        Validates an incoming dataset dictionary (containing 'nodes' and 'edges')
        against the registered schema in the database.

        Checks:
        1. Node Type validity: Every node type must be registered as a NodeType/Type/ValueType in the DB.
        2. Required properties: Every node must satisfy required fields declared on its NodeType.
        3. Edge Relation validity: Every edge relation must be a registered RelationType or valid inverse relation.
        4. Edge endpoint integrity: Every source_id and target_id must exist in either the dataset or the DB.

        Returns:
            (is_valid: bool, errors: List[str], warnings: List[str])
        """
        errors = []
        warnings = []

        vocab = self.get_schema_vocabulary()
        registered_node_types = set(vocab["node_types"]) | set(vocab.get("value_types", [])) | {"ValueType"}
        registered_relations = set(vocab["edge_relations"])

        # Fetch required fields for all node types
        type_rows = self.conn.execute(
            "SELECT name, properties FROM nodes WHERE type IN ('NodeType', 'Type');"
        ).fetchall()
        required_fields_map: Dict[str, List[str]] = {}
        for row in type_rows:
            type_name = row[0]
            props = json.loads(row[1] or "{}")
            fields = props.get("fields", {})
            req = [k for k, v in fields.items() if "required" in str(v).lower()]
            required_fields_map[type_name] = req

        # Collect existing node IDs in the DB
        db_node_ids = {r[0] for r in self.conn.execute("SELECT id FROM nodes;").fetchall()}

        # Nodes in dataset
        dataset_nodes = data.get("nodes", [])
        dataset_node_ids = set()

        for idx, n in enumerate(dataset_nodes):
            nid = n.get("id")
            if not nid:
                errors.append(f"Node at index {idx} has no 'id'.")
                continue
            dataset_node_ids.add(nid)

            ntype = n.get("type")
            if not ntype:
                errors.append(f"Node '{nid}' has no 'type'.")
            elif ntype not in registered_node_types:
                errors.append(f"Node '{nid}': Unknown/unregistered type '{ntype}'.")
            else:
                # Check required fields
                props = n.get("properties", {})
                req_fields = required_fields_map.get(ntype, [])
                for req_f in req_fields:
                    if req_f not in props or props[req_f] is None or props[req_f] == "":
                        errors.append(f"Node '{nid}' of type '{ntype}' missing required property '{req_f}'.")

        all_node_ids = db_node_ids | dataset_node_ids

        # Edges in dataset
        dataset_edges = data.get("edges", [])
        for idx, e in enumerate(dataset_edges):
            src = e.get("source_id")
            tgt = e.get("target_id")
            rel = e.get("relation")

            if not src:
                errors.append(f"Edge at index {idx} missing 'source_id'.")
            elif src not in all_node_ids:
                errors.append(f"Edge at index {idx}: source_id '{src}' does not exist in dataset or database.")

            if not tgt:
                errors.append(f"Edge at index {idx} missing 'target_id'.")
            elif tgt not in all_node_ids:
                errors.append(f"Edge at index {idx}: target_id '{tgt}' does not exist in dataset or database.")

            if not rel:
                errors.append(f"Edge at index {idx} missing 'relation'.")
            elif rel not in registered_relations:
                warnings.append(f"Edge '{src} -[:{rel}]-> {tgt}': Relation '{rel}' is not registered in schema.")

        is_valid = len(errors) == 0
        return is_valid, errors, warnings

    def delete_node(self, node_id: str):
        """Deletes a node and its attached edges."""
        self.conn.execute("DELETE FROM edges WHERE source_id = ? OR target_id = ?;", (node_id, node_id))
        self.conn.execute("DELETE FROM nodes WHERE id = ?;", (node_id,))
        self.conn.commit()
        self.refresh_relation_cache()
        self.refresh_format_cache()

    def delete_edge_by_id(self, edge_id: int):
        """Deletes a specific edge by its primary key ID."""
        edge = self.conn.execute(
            "SELECT source_id, relation, properties FROM edges WHERE id = ?;", (edge_id,)
        ).fetchone()
        if edge and edge["relation"] == "has_field":
            props = json.loads(edge["properties"] or "{}")
            if "name" in props:
                self._remove_schema_field(edge["source_id"], props["name"])
        self.conn.execute("DELETE FROM edges WHERE id = ?;", (edge_id,))
        self.conn.commit()

    def delete_edge(
        self,
        source_id: str,
        target_id: str,
        relation: str,
        properties: Optional[Dict[str, Any]] = None,
        edge_id: Optional[int] = None,
    ):
        """Deletes a specific edge by ID or by (source, target, relation, properties)."""
        if edge_id is not None:
            self.delete_edge_by_id(edge_id)
            return

        if relation == "has_field" and properties and "name" in properties:
            self._remove_schema_field(source_id, properties["name"])
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND json_extract(properties, '$.name') = ?;",
                (source_id, target_id, relation, properties["name"]),
            )
        elif relation == "type_param" and properties and "param" in properties:
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND json_extract(properties, '$.param') = ?;",
                (source_id, target_id, relation, properties["param"]),
            )
        elif properties:
            self.conn.execute(
                "DELETE FROM edges WHERE id IN (SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND properties = ? LIMIT 1);",
                (source_id, target_id, relation, json.dumps(properties)),
            )
        else:
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND relation = ?;",
                (source_id, target_id, relation),
            )
        self.conn.commit()

    def _remove_schema_field(self, node_id: str, field_name: str):
        """Syncs deletion of a :has_field edge to the schema node's properties.fields dictionary if present."""
        row = self.conn.execute("SELECT properties FROM nodes WHERE id = ?;", (node_id,)).fetchone()
        if row and row["properties"]:
            try:
                p = json.loads(row["properties"])
                if "fields" in p and isinstance(p["fields"], dict) and field_name in p["fields"]:
                    del p["fields"][field_name]
                    self.conn.execute("UPDATE nodes SET properties = ? WHERE id = ?;", (json.dumps(p), node_id))
            except Exception:
                pass

    def parse_phone_number(self, phone_str: str, default_country_code: str = "1") -> Optional[Dict[str, Any]]:
        """
        Parses raw telephone strings into normalized telecom components:
        country_code, area_code, line_number, formatted, e164.
        """
        if not phone_str:
            return None
        raw = str(phone_str).strip()
        has_plus = raw.startswith("+")
        digits = re.sub(r"\D", "", raw)
        if not digits:
            return None

        cc = None
        rem = digits

        if has_plus:
            if digits.startswith("1") and len(digits) == 11:
                cc = "1"
                rem = digits[1:]
            elif digits.startswith("55") and len(digits) in (12, 13):
                cc = "55"
                rem = digits[2:]
            elif digits.startswith("90") and len(digits) == 12:
                cc = "90"
                rem = digits[2:]
            else:
                for cc_len in (1, 2, 3):
                    if cc_len < len(digits):
                        cand_cc = digits[:cc_len]
                        if cand_cc in ("1", "7") and cc_len == 1:
                            cc = cand_cc
                            rem = digits[1:]
                            break
                        elif (
                            cand_cc
                            in (
                                "20",
                                "27",
                                "30",
                                "31",
                                "32",
                                "33",
                                "34",
                                "39",
                                "41",
                                "44",
                                "49",
                                "51",
                                "52",
                                "53",
                                "54",
                                "55",
                                "56",
                                "57",
                                "58",
                                "60",
                                "61",
                                "62",
                                "63",
                                "64",
                                "65",
                                "66",
                                "81",
                                "82",
                                "84",
                                "86",
                                "90",
                                "91",
                                "92",
                                "93",
                                "94",
                                "95",
                                "98",
                            )
                            and cc_len == 2
                        ):
                            cc = cand_cc
                            rem = digits[2:]
                            break
                        elif cc_len == 3 and len(digits) >= 10:
                            cc = cand_cc
                            rem = digits[3:]
                            break
                if not cc:
                    cc = default_country_code
                    rem = digits
        else:
            if len(digits) == 11 and digits.startswith("1"):
                cc = "1"
                rem = digits[1:]
            elif len(digits) in (12, 13) and digits.startswith("55"):
                cc = "55"
                rem = digits[2:]
            else:
                cc = default_country_code
                rem = digits

        area = None
        if cc == "1" and len(rem) == 10:
            area = rem[:3]
            line = f"{rem[3:6]}-{rem[6:]}"
            formatted = f"+1 ({area}) {line}"
            e164 = f"+1{rem}"
        elif cc == "55" and len(rem) in (10, 11):
            area = rem[:2]
            rest = rem[2:]
            split_idx = 5 if len(rest) == 9 else 4
            line = f"{rest[:split_idx]}-{rest[split_idx:]}"
            formatted = f"+55 ({area}) {line}"
            e164 = f"+55{rem}"
        elif len(rem) == 10:
            area = rem[:3]
            line = f"{rem[3:6]}-{rem[6:]}"
            formatted = f"+{cc} ({area}) {line}"
            e164 = f"+{cc}{rem}"
        elif len(rem) == 7:
            line = f"{rem[:3]}-{rem[3:]}"
            formatted = f"+{cc} {line}"
            e164 = f"+{cc}{rem}"
        else:
            line = rem
            formatted = f"+{cc} {rem}"
            e164 = f"+{cc}{rem}"

        return {"country_code": cc, "area_code": area, "line_number": line, "formatted": formatted, "e164": e164}

    def ingest_phone_number(
        self,
        phone_str: str,
        entity_id: Optional[str] = None,
        default_country_code: str = "1",
        phone_type: str = "mobile",
    ) -> Optional[str]:
        """
        Parses and ingests a phone number into the graph hierarchy:
        (entity) -[:reachable_by]-> (PhoneNumber) -[:part_of]-> (AreaCode) -[:part_of]-> (CountryCode).
        Disambiguates area codes by topology (connecting to the matching country code).
        Returns the PhoneNumber node_id.
        """
        parsed = self.parse_phone_number(phone_str, default_country_code=default_country_code)
        if not parsed:
            return None

        cc = parsed["country_code"]
        area = parsed["area_code"]
        line = parsed["line_number"]
        formatted = parsed["formatted"]
        e164 = parsed["e164"]

        # 1. Find or create CountryCode node
        cc_clean = cc.lstrip("+")
        cc_row = self.conn.execute(
            """
            SELECT id, properties FROM nodes
            WHERE type = 'CountryCode'
              AND (json_extract(properties, '$.code') = ?
                OR json_extract(properties, '$.code') = ?
                OR name = ?
                OR name = ?);
            """,
            (cc_clean, f"+{cc_clean}", f"+{cc_clean}", cc_clean),
        ).fetchone()
        if cc_row:
            cc_id = cc_row["id"]
            props = json.loads(cc_row["properties"] or "{}")
            if props.get("code") != cc_clean:
                props["code"] = cc_clean
                self.conn.execute("UPDATE nodes SET properties = ? WHERE id = ?;", (json.dumps(props), cc_id))
        else:
            cc_id = self.upsert_node(node_type="CountryCode", name=f"+{cc_clean}", properties={"code": cc_clean})

        # 2. Find or create AreaCode node (disambiguated by edge to CountryCode!)
        area_id = None
        if area:
            area_row = self.conn.execute(
                """
                SELECT a.id FROM nodes a
                JOIN edges e ON e.source_id = a.id AND e.target_id = ? AND e.relation = 'part_of'
                WHERE a.type = 'AreaCode' AND (json_extract(a.properties, '$.code') = ? OR a.name = ? OR a.name = ?);
                """,
                (cc_id, area, f"({area})", area),
            ).fetchone()
            if area_row:
                area_id = area_row["id"]
            else:
                area_id = self.upsert_node(node_type="AreaCode", name=f"({area})", properties={"code": area})
                self.upsert_edge(area_id, cc_id, "part_of")

        # 3. Find or create PhoneNumber node
        phone_row = self.conn.execute(
            "SELECT id FROM nodes WHERE type = 'PhoneNumber' AND (json_extract(properties, '$.e164') = ? OR name = ?);",
            (e164, formatted),
        ).fetchone()
        if phone_row:
            phone_id = phone_row["id"]
        else:
            phone_id = self.upsert_node(
                node_type="PhoneNumber", name=formatted, properties={"e164": e164, "line_number": line}
            )

        # 4. Link PhoneNumber -> AreaCode (or CountryCode if no area code)
        if area_id:
            self.upsert_edge(phone_id, area_id, "part_of")
        else:
            self.upsert_edge(phone_id, cc_id, "part_of")

        # 5. Link entity -> PhoneNumber
        if entity_id:
            self.upsert_edge(entity_id, phone_id, "reachable_by", {"type": phone_type})

        self.conn.commit()
        return phone_id

    def close(self):
        self.conn.close()
