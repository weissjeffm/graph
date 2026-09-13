"""
Graph Engine for Embedded Property Graph on SQLite.
Provides:
- Schema initialization & Bootstrap ontology loader
- Node & Edge CRUD operations
- Sub-millisecond Spreading Activation for context relevance
- Dynamic Cypher Macro Expansion for virtual/derived relations
- Full-Text Search (FTS5) for fuzzy anchor discovery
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

        # Phase 1: Nodes
        for n in data.get("nodes", []):
            self.upsert_node(
                node_id=n.get("id"),
                node_type=n.get("type", "Concept"),
                name=n.get("name"),
                properties=n.get("properties", {})
            )
            nodes_count += 1

        # Phase 2: Edges
        for e in data.get("edges", []):
            self.upsert_edge(
                source_id=e["source_id"],
                target_id=e["target_id"],
                relation=e["relation"],
                properties=e.get("properties", {})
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

        json_files = sorted([
            os.path.join(dir_path, f) for f in os.listdir(dir_path)
            if f.endswith(".json") and not f.startswith(".")
        ])

        payloads = []
        for jf in json_files:
            with open(jf, "r", encoding="utf-8") as f:
                payloads.append(json.load(f))

        nodes_count = 0
        edges_count = 0

        # Phase 1: Upsert all nodes across all files first
        for data in payloads:
            for n in data.get("nodes", []):
                self.upsert_node(
                    node_id=n.get("id"),
                    node_type=n.get("type", "Concept"),
                    name=n.get("name"),
                    properties=n.get("properties", {})
                )
                nodes_count += 1

        # Phase 2: Upsert all edges across all files
        for data in payloads:
            for e in data.get("edges", []):
                self.upsert_edge(
                    source_id=e["source_id"],
                    target_id=e["target_id"],
                    relation=e["relation"],
                    properties=e.get("properties", {})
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
        if not self._registered_relations_cache:
            self.refresh_relation_cache()
        return relation in self._registered_relations_cache or relation in self._inverses_cache

    def is_symmetric_relation(self, relation: str) -> bool:
        """Checks whether a relation is symmetric (undirected, e.g. spouse_of)."""
        if not self._registered_relations_cache:
            self.refresh_relation_cache()
        return relation in self._symmetric_cache

    def get_registered_relations(self) -> List[str]:
        """Returns a sorted list of registered RelationType, DerivedRelation, and declared inverse names."""
        if not self._registered_relations_cache:
            self.refresh_relation_cache()
        return sorted(list(self._registered_relations_cache | set(self._inverses_cache.keys())))

    def register_relation_type(self, name: str, properties: Optional[Dict[str, Any]] = None) -> str:
        """Dynamically registers an ad-hoc relation as a formal RelationType."""
        clean_name = re.sub(r'[^a-zA-Z0-9_]', '', name.strip())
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
                (node_type,)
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
        node_id: Optional[str] = None
    ) -> str:
        """
        Computes the human-readable display label for a node based on its Type's format_string
        (e.g., "$first_name $last_name" for Person, "$title ($time_range)" for Event).
        Recursively formats nested composite ValueType dictionaries.
        Falls back to 'name', 'title', 'label', 'summary', fallback_name, or node_id if empty.
        """
        props = properties or {}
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
                    if "lat" in val and "lng" in val:
                        return f"({val['lat']}, {val['lng']})"
                    if "amount" in val:
                        curr = val.get("currency", "USD")
                        return f"{val['amount']} {curr}"
                    return json.dumps(val)
                return str(val)
            formatted = re.sub(r'\$\{([a-zA-Z0-9_]+)\}|\$([a-zA-Z0-9_]+)', _repl, fmt)
            formatted = re.sub(r'\s+', ' ', formatted).strip()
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
        Returns declared fields for a NodeType or ValueType from schema :has_field edges.
        """
        sql = """
        SELECT e.properties as edge_props, v.name as target_type, v.properties as target_props
        FROM edges e
        JOIN nodes n ON e.source_id = n.id
        JOIN nodes v ON e.target_id = v.id
        WHERE (n.name = ? OR n.id = ? OR n.id = ('node_' || lower(?))) AND e.relation = 'has_field';
        """
        try:
            rows = self.conn.execute(sql, (type_name_or_id, type_name_or_id, type_name_or_id)).fetchall()
            fields = []
            for r in rows:
                eprops = json.loads(r["edge_props"] or "{}")
                vprops = json.loads(r["target_props"] or "{}")
                fields.append({
                    "name": eprops.get("name", "unnamed"),
                    "type": r["target_type"],
                    "required": eprops.get("required", False),
                    "primitive": vprops.get("primitive", False),
                    "description": eprops.get("description") or vprops.get("description", "")
                })
            return fields
        except Exception:
            return []

    def get_type_template_properties(self, type_name_or_id: str) -> Dict[str, Any]:
        """
        Returns a dictionary of dummy/starter properties for a NodeType based on schema declarations.
        """
        fields = self.get_type_fields(type_name_or_id)
        if not fields:
            # Fallback: check if node has format_string or field declarations in properties
            fmt = self.get_type_format_string(type_name_or_id)
            if fmt:
                import re
                vars_found = re.findall(r'\$([a-zA-Z0-9_]+)', fmt)
                if vars_found:
                    return {v: "Sample" if v == "name" else f"Sample {v}" for v in vars_found}
            return {"name": f"Sample {type_name_or_id}"}

        def _dummy_val(fn: str, ft: str) -> Any:
            fn_l = fn.lower()
            if ft == "String":
                if "first" in fn_l: return "Alex"
                if "last" in fn_l: return "Smith"
                if "place" in fn_l or "city" in fn_l: return "New York, NY"
                if "email" in fn_l: return "alex@example.com"
                if "phone" in fn_l or "line_number" in fn_l: return "+1-555-0100"
                if "code" in fn_l: return "123"
                if "address" in fn_l: return "123 Main St"
                if "filename" in fn_l: return "file.pdf"
                if "mime" in fn_l: return "text/plain"
                if "text" in fn_l: return "Sample text"
                if "gender" in fn_l: return "female"
                if "sport" in fn_l: return "Soccer"
                if "season" in fn_l: return "2026"
                if "title" in fn_l: return f"Sample {type_name_or_id}"
                if "name" in fn_l: return f"Sample {type_name_or_id}"
                if "summary" in fn_l: return "Brief summary"
                if "description" in fn_l: return f"{type_name_or_id} description"
                return f"Sample {fn}"
            elif ft == "Integer":
                return 0
            elif ft == "Float":
                return 0.0
            elif ft == "Boolean":
                return True
            elif ft == "DateTime":
                if "birth" in fn_l: return "1990-01-01"
                if "death" in fn_l: return ""
                return "2026-09-13T12:00:00Z"
            elif ft == "GeoPoint":
                return {"lat": 40.7128, "lng": -74.0060}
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
                results.append({
                    "id": r["id"],
                    "name": r["name"],
                    "primitive": is_prim,
                    "description": props.get("description", ""),
                    "format_string": props.get("format_string")
                })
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
                    params.append({
                        "param": eprops.get("param", "Item"),
                        "target_id": r["param_target_id"],
                        "target_name": r["param_target_name"]
                    })
            return {
                "id": rows[0]["id"],
                "name": rows[0]["name"],
                "is_generic": node_props.get("is_generic", False),
                "generic_base": node_props.get("generic_base"),
                "params": params
            }
        except Exception:
            return None

    def generate_node_id(self, node_type: str = "node") -> str:
        """Generates a collision-resistant clean node ID, e.g. 'person_3f8a9b2c'."""
        clean_type = re.sub(r'[^a-zA-Z0-9]', '', node_type or "node").lower()
        uid = uuid.uuid4().hex[:8]
        return f"{clean_type}_{uid}"

    def upsert_node(
        self,
        node_id: Optional[str] = None,
        node_type: str = "Concept",
        name: Optional[str] = None,
        properties: Optional[Dict[str, Any]] = None
    ) -> str:
        """
        Inserts or updates a node.
        If node_id is omitted, an ID is auto-generated.
        If name is omitted, it is computed using the Type's format_string and properties.
        Returns the node_id.
        """
        if not node_id:
            node_id = self.generate_node_id(node_type)
        if properties is None:
            properties = {}
        if not name:
            name = self.format_node_label(node_type, properties, fallback_name="", node_id=node_id)
            
        props_json = json.dumps(properties)
        sql = """
        INSERT INTO nodes (id, type, name, properties, updated_at)
        VALUES (?, ?, ?, ?, unixepoch())
        ON CONFLICT(id) DO UPDATE SET
            type = excluded.type,
            name = excluded.name,
            properties = excluded.properties,
            updated_at = unixepoch();
        """
        self.conn.execute(sql, (node_id, node_type, name, props_json))
        return node_id

    def upsert_edge(self, source_id: str, target_id: str, relation: str, properties: Optional[Dict[str, Any]] = None):
        props = properties or {}
        props_json = json.dumps(props)
        field_name = props.get("name")
        
        if relation == "has_field" and field_name:
            existing = self.conn.execute(
                "SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND json_extract(properties, '$.name') = ? LIMIT 1;",
                (source_id, target_id, relation, field_name)
            ).fetchone()
            if existing:
                self.conn.execute(
                    "UPDATE edges SET properties = ? WHERE id = ?;",
                    (props_json, existing["id"])
                )
                return
            else:
                self.conn.execute(
                    "INSERT INTO edges (source_id, target_id, relation, properties) VALUES (?, ?, ?, ?);",
                    (source_id, target_id, relation, props_json)
                )
                return

        # For regular domain edges, match on (source_id, target_id, relation)
        existing = self.conn.execute(
            "SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? LIMIT 1;",
            (source_id, target_id, relation)
        ).fetchone()
        if existing:
            self.conn.execute(
                "UPDATE edges SET properties = ? WHERE id = ?;",
                (props_json, existing["id"])
            )
        else:
            self.conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, properties) VALUES (?, ?, ?, ?);",
                (source_id, target_id, relation, props_json)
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
        limit: int = 15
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
        """Loads all DerivedRelation macros from the database into memory."""
        sql = "SELECT id, name, properties FROM nodes WHERE type = 'DerivedRelation';"
        rows = self.conn.execute(sql).fetchall()
        self._macro_cache = {}
        for r in rows:
            props = json.loads(r["properties"])
            if "macro_regex" in props and "macro_expansion" in props:
                self._macro_cache[r["name"]] = {
                    "regex": props["macro_regex"],
                    "expansion": props["macro_expansion"]
                }

    def expand_cypher_macros(self, cypher_query: str) -> str:
        """Expands virtual derived edges into concrete base paths in Cypher."""
        if not self._macro_cache:
            self.refresh_macro_cache()
        expanded = cypher_query
        for rel_name, macro in self._macro_cache.items():
            if f":{rel_name}" in expanded:
                rgx = macro["regex"]
                rgx_flex = rgx.replace(r"(?P<a>\w+)", r"(?P<a>[a-zA-Z0-9_]+(?::[a-zA-Z0-9_]+)?)")
                rgx_flex = rgx_flex.replace(r"(?P<b>\w+)", r"(?P<b>[a-zA-Z0-9_]+(?::[a-zA-Z0-9_]+)?)")
                try:
                    expanded = re.sub(rgx_flex, macro["expansion"], expanded)
                except Exception:
                    expanded = re.sub(rgx, macro["expansion"], expanded)
        return expanded

    def compile_cypher_to_sql(self, cypher_query: str, expand_macros: bool = True) -> str:
        """Compiles an openCypher query to an executable SQLite SQL string."""
        import cypher_engine
        return cypher_engine.compile_cypher_to_sql(
            cypher_query,
            expand_macros=expand_macros,
            macro_expander=self.expand_cypher_macros,
            inverses_map=self.get_inverses_map()
        )

    def execute_cypher(self, cypher_query: str, params: Optional[dict] = None):
        """Executes an openCypher query with automatic macro expansion against SQLite."""
        import cypher_engine
        return cypher_engine.execute_cypher(
            self.conn,
            cypher_query,
            params=params,
            macro_expander=self.expand_cypher_macros,
            inverses_map=self.get_inverses_map()
        )


    def get_schema_vocabulary(self) -> Dict[str, List[str]]:
        """Returns the dynamic vocabulary of all schema types, relations, value types, and property keys."""
        # 1. Registered Schema NodeTypes and MetaTypes
        meta_types = [r[0] for r in self.conn.execute("SELECT DISTINCT type FROM nodes;").fetchall()]
        seed_types = [r[0] for r in self.conn.execute("SELECT name FROM nodes WHERE type IN ('NodeType', 'Type', 'ValueType');").fetchall()]
        node_types = sorted(list(set(meta_types + seed_types)))
            
        # 2. Registered Schema RelationTypes, Inverses & DerivedRelations
        relations = [r[0] for r in self.conn.execute("SELECT name FROM nodes WHERE type IN ('RelationType', 'DerivedRelation');").fetchall()]
        inverses = list(self.get_inverses_map().keys())
        edge_instances = [r[0] for r in self.conn.execute("SELECT DISTINCT relation FROM edges;").fetchall()]
        all_relations = sorted(list(set(relations + inverses + edge_instances)))

        # 3. Value Types
        value_types = [r[0] for r in self.conn.execute("SELECT name FROM nodes WHERE type = 'ValueType';").fetchall()]

        # 4. Property keys across all nodes
        keys = [r[0] for r in self.conn.execute("SELECT DISTINCT key FROM nodes, json_each(nodes.properties);").fetchall()]
        
        return {
            "node_types": sorted(node_types),
            "edge_relations": all_relations,
            "value_types": sorted(value_types),
            "property_keys": sorted(keys)
        }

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
        registered_node_types = set(vocab["node_types"])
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

    def delete_edge_by_id(self, edge_id: int):
        """Deletes a specific edge by its primary key ID."""
        edge = self.conn.execute("SELECT source_id, relation, properties FROM edges WHERE id = ?;", (edge_id,)).fetchone()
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
        edge_id: Optional[int] = None
    ):
        """Deletes a specific edge by ID or by (source, target, relation, properties)."""
        if edge_id is not None:
            self.delete_edge_by_id(edge_id)
            return

        if relation == "has_field" and properties and "name" in properties:
            self._remove_schema_field(source_id, properties["name"])
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND json_extract(properties, '$.name') = ?;",
                (source_id, target_id, relation, properties["name"])
            )
        elif relation == "type_param" and properties and "param" in properties:
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND json_extract(properties, '$.param') = ?;",
                (source_id, target_id, relation, properties["param"])
            )
        elif properties:
            self.conn.execute(
                "DELETE FROM edges WHERE id IN (SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND properties = ? LIMIT 1);",
                (source_id, target_id, relation, json.dumps(properties))
            )
        else:
            self.conn.execute(
                "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND relation = ?;",
                (source_id, target_id, relation)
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
                            cc = cand_cc; rem = digits[1:]; break
                        elif cand_cc in (
                            "20", "27", "30", "31", "32", "33", "34", "39", "41", "44", "49",
                            "51", "52", "53", "54", "55", "56", "57", "58", "60", "61", "62",
                            "63", "64", "65", "66", "81", "82", "84", "86", "90", "91", "92",
                            "93", "94", "95", "98"
                        ) and cc_len == 2:
                            cc = cand_cc; rem = digits[2:]; break
                        elif cc_len == 3 and len(digits) >= 10:
                            cc = cand_cc; rem = digits[3:]; break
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
            
        return {
            "country_code": cc,
            "area_code": area,
            "line_number": line,
            "formatted": formatted,
            "e164": e164
        }

    def ingest_phone_number(
        self,
        phone_str: str,
        entity_id: Optional[str] = None,
        default_country_code: str = "1",
        phone_type: str = "mobile"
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
            (cc_clean, f"+{cc_clean}", f"+{cc_clean}", cc_clean)
        ).fetchone()
        if cc_row:
            cc_id = cc_row["id"]
            props = json.loads(cc_row["properties"] or "{}")
            if props.get("code") != cc_clean:
                props["code"] = cc_clean
                self.conn.execute("UPDATE nodes SET properties = ? WHERE id = ?;", (json.dumps(props), cc_id))
        else:
            cc_id = self.upsert_node(
                node_type="CountryCode",
                name=f"+{cc_clean}",
                properties={"code": cc_clean}
            )
            
        # 2. Find or create AreaCode node (disambiguated by edge to CountryCode!)
        area_id = None
        if area:
            area_row = self.conn.execute(
                """
                SELECT a.id FROM nodes a
                JOIN edges e ON e.source_id = a.id AND e.target_id = ? AND e.relation = 'part_of'
                WHERE a.type = 'AreaCode' AND (json_extract(a.properties, '$.code') = ? OR a.name = ? OR a.name = ?);
                """,
                (cc_id, area, f"({area})", area)
            ).fetchone()
            if area_row:
                area_id = area_row["id"]
            else:
                area_id = self.upsert_node(
                    node_type="AreaCode",
                    name=f"({area})",
                    properties={"code": area}
                )
                self.upsert_edge(area_id, cc_id, "part_of")
                
        # 3. Find or create PhoneNumber node
        phone_row = self.conn.execute(
            "SELECT id FROM nodes WHERE type = 'PhoneNumber' AND (json_extract(properties, '$.e164') = ? OR name = ?);",
            (e164, formatted)
        ).fetchone()
        if phone_row:
            phone_id = phone_row["id"]
        else:
            phone_id = self.upsert_node(
                node_type="PhoneNumber",
                name=formatted,
                properties={"e164": e164, "line_number": line}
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

