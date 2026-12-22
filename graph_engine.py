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

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple, Union

try:
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives import serialization
    from cryptography.exceptions import InvalidSignature
    HAS_CRYPTOGRAPHY = True
except ImportError:
    HAS_CRYPTOGRAPHY = False


NUM_IDENTITY_BUCKETS = 256
EMPTY_BUCKET_HASH = hashlib.sha256(b"").hexdigest()


def _normalize_json_props(val: Any) -> str:
    """Returns canonical sorted JSON string for deterministic hashing and comparisons."""
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            return val
    if not val:
        return "{}"
    return json.dumps(val, sort_keys=True, separators=(',', ':'))


def _compute_node_hash(node_type: str, name: str, properties: Any) -> str:
    canon_props = _normalize_json_props(properties)
    content = f"{node_type or ''}:{name or ''}:{canon_props}"
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _compute_edge_hash(source_id: str, relation: str, target_id: str, properties: Any) -> str:
    canon_props = _normalize_json_props(properties)
    content = f"{source_id}:{relation}:{target_id}:{canon_props}"
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _edge_key(source_id: str, relation: str, target_id: str, properties: Any) -> str:
    canon_props = _normalize_json_props(properties)
    h = hashlib.sha256(canon_props.encode("utf-8")).hexdigest()[:8]
    return f"{source_id}|{relation}|{target_id}|{h}"


def _parse_epoch(val: Any) -> Optional[int]:
    """Converts ISO 8601 strings, epoch timestamps, or integers to unix epoch seconds."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        if val > 1e11:  # Milliseconds
            return int(val / 1000)
        return int(val)
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
        try:
            num = float(val)
            if num > 1e11:
                return int(num / 1000)
            return int(num)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(val)
            return int(dt.timestamp())
        except Exception:
            pass
    return None


class GraphEngine:
    def __init__(
        self,
        db_path: Union[str, sqlite3.Connection] = "graph.db",
        auto_init: bool = True,
        read_only: bool = False,
    ):
        self.read_only = read_only
        if isinstance(db_path, sqlite3.Connection):
            self.db_path = None
            self.conn = db_path
        else:
            self.db_path = str(db_path)
            if read_only:
                self.conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5.0)
            else:
                self.conn = sqlite3.connect(self.db_path, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self._configure_db()
        self._macro_cache: Dict[str, Dict[str, str]] = {}
        self._format_cache: Dict[str, str] = {}
        self._registered_relations_cache: Set[str] = set()
        self._symmetric_cache: Set[str] = set()
        self._inverses_cache: Dict[str, str] = {}
        self._identity_id_cache: Dict[str, int] = {}
        self._identity_name_cache: Dict[int, str] = {}
        self._batch_identity_mode: bool = False
        self._batch_affected_buckets: Dict[int, Set[int]] = {}
        self._rust_store = None
        if auto_init:
            self.ensure_initialized()

    def _get_rust_store(self):
        """Lazily opens the Rust `graph_store` backend for file-backed SQLite databases."""
        if not self.db_path or self.db_path == ":memory:":
            return None
        # Flush any open Python sqlite3 write transaction so Rust sees latest writes immediately
        if not self.read_only and getattr(self.conn, "in_transaction", False):
            self.conn.commit()
        if self._rust_store is not None:
            return self._rust_store
        try:
            from rust_graph import RustGraphStore
            self._rust_store = RustGraphStore(self.db_path)
            return self._rust_store
        except Exception:
            return None

    def _configure_db(self):
        if self.read_only:
            self.conn.execute("PRAGMA query_only = ON;")
            self.conn.execute("PRAGMA busy_timeout = 5000;")
        else:
            self.conn.execute("PRAGMA busy_timeout = 30000;")
            self.conn.execute("PRAGMA foreign_keys = ON;")
            self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.create_function("parse_epoch", 1, _parse_epoch)
        self.conn.create_function("contains", 2, lambda s, sub: False if s is None or sub is None else (str(sub).lower() in str(s).lower()))
        self.conn.create_function("startswith", 2, lambda s, pre: False if s is None or pre is None else str(s).lower().startswith(str(pre).lower()))
        self.conn.create_function("endswith", 2, lambda s, suf: False if s is None or suf is None else str(s).lower().endswith(str(suf).lower()))
        self.conn.create_function("regexp", 2, lambda pat, val: False if pat is None or val is None else bool(re.search(str(pat), str(val))))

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
                if self.read_only:
                    return
                self.init_schema()
                self.load_bootstrap_ontology()
                self.load_sample_data()
            else:
                self.refresh_macro_cache()
                self.refresh_format_cache()
                self.refresh_relation_cache()
                if not self.read_only:
                    self.migrate_named_queries_to_functions()
            if not self.read_only:
                self.migrate_identities_schema()
        except Exception:
            pass

    def migrate_named_queries_to_functions(self):
        """Unifies legacy NamedQuery nodes and defines_query edges into QueryFunction in SQLite."""
        try:
            legacy_nodes = self.conn.execute("SELECT 1 FROM nodes WHERE type = 'NamedQuery' LIMIT 1;").fetchone()
            has_idx = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='uidx_edges';").fetchone()

            if not legacy_nodes and has_idx:
                return

            if legacy_nodes:
                self.conn.execute("UPDATE nodes SET type = 'QueryFunction' WHERE type = 'NamedQuery';")

            self.conn.execute("""
                INSERT OR IGNORE INTO edges (source_id, target_id, relation, properties)
                SELECT source_id, target_id, 'defines_function', properties
                FROM edges
                WHERE relation = 'defines_query';
            """)

            if not has_idx:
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
            self.conn.rollback()

    def migrate_identities_schema(self):
        """Ensures identities, identity_buckets, identity_items tables and identity_id columns exist."""
        try:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS identities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    identifier TEXT UNIQUE NOT NULL,
                    kind TEXT DEFAULT 'stream',
                    pubkey TEXT,
                    root_hash TEXT,
                    signature TEXT,
                    version INTEGER DEFAULT 1,
                    properties JSON DEFAULT '{}',
                    created_at INTEGER DEFAULT (unixepoch()),
                    updated_at INTEGER DEFAULT (unixepoch())
                );
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_identities_identifier ON identities(identifier);")

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS identity_buckets (
                    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
                    bucket_id INTEGER NOT NULL,
                    bucket_hash TEXT NOT NULL,
                    PRIMARY KEY (identity_id, bucket_id)
                );
            """)

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS identity_items (
                    identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
                    item_key TEXT NOT NULL,
                    bucket_id INTEGER NOT NULL,
                    item_hash TEXT NOT NULL,
                    PRIMARY KEY (identity_id, item_key)
                );
            """)
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_identity_items_bucket ON identity_items(identity_id, bucket_id);")

            node_cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(nodes);").fetchall()]
            if "identity_id" not in node_cols:
                self.conn.execute("ALTER TABLE nodes ADD COLUMN identity_id INTEGER REFERENCES identities(id);")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_nodes_identity ON nodes(identity_id);")

            edge_cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(edges);").fetchall()]
            if "identity_id" not in edge_cols:
                self.conn.execute("ALTER TABLE edges ADD COLUMN identity_id INTEGER REFERENCES identities(id);")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_identity ON edges(identity_id);")

            # Ensure trg_nodes_update only triggers on actual text field modifications
            self.conn.execute("DROP TRIGGER IF EXISTS trg_nodes_update;")
            self.conn.execute("""
                CREATE TRIGGER IF NOT EXISTS trg_nodes_update AFTER UPDATE OF type, name, properties ON nodes BEGIN
                    DELETE FROM nodes_fts WHERE id = old.id;
                    INSERT INTO nodes_fts (id, type, name, properties) VALUES (new.id, new.type, new.name, new.properties);
                END;
            """)

            stream_rows = self.conn.execute("""
                SELECT DISTINCT json_extract(properties, '$.stream_id') AS sid
                FROM nodes
                WHERE identity_id IS NULL AND json_extract(properties, '$.stream_id') IS NOT NULL
                UNION
                SELECT DISTINCT json_extract(properties, '$.stream_id') AS sid
                FROM edges
                WHERE identity_id IS NULL AND json_extract(properties, '$.stream_id') IS NOT NULL;
            """).fetchall()

            for r in stream_rows:
                sid = r["sid"]
                if sid:
                    self.get_or_create_identity(identifier=sid, kind="stream")

            # Fast batch UPDATE FROM join
            self.conn.execute("""
                UPDATE nodes
                SET identity_id = i.id
                FROM identities i
                WHERE i.identifier = json_extract(nodes.properties, '$.stream_id')
                  AND nodes.identity_id IS NULL;
            """)
            self.conn.execute("""
                UPDATE edges
                SET identity_id = i.id
                FROM identities i
                WHERE i.identifier = json_extract(edges.properties, '$.stream_id')
                  AND edges.identity_id IS NULL;
            """)
            self.conn.commit()
        except Exception:
            self.conn.rollback()

    def get_or_create_identity(
        self,
        identifier: str,
        kind: str = "stream",
        pubkey: Optional[str] = None,
        properties: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Resolves or creates an identity in the identities table, returning its integer primary key."""
        if not identifier:
            raise ValueError("identifier must not be empty")
        if identifier in self._identity_id_cache:
            return self._identity_id_cache[identifier]

        row = self.conn.execute("SELECT id FROM identities WHERE identifier = ?;", (identifier,)).fetchone()
        if row:
            ident_id = row["id"]
            if pubkey:
                self.conn.execute("UPDATE identities SET pubkey = ? WHERE id = ? AND pubkey IS NULL;", (pubkey, ident_id))
                self.conn.commit()
        else:
            props_json = json.dumps(properties or {})
            cur = self.conn.execute(
                "INSERT INTO identities (identifier, kind, pubkey, properties) VALUES (?, ?, ?, ?);",
                (identifier, kind, pubkey, props_json),
            )
            self.conn.commit()
            ident_id = cur.lastrowid

        self._identity_id_cache[identifier] = ident_id
        self._identity_name_cache[ident_id] = identifier
        return ident_id

    def get_identity(self, identifier_or_id: Union[str, int]) -> Optional[Dict[str, Any]]:
        """Retrieves an identity record by its integer ID or string identifier."""
        if isinstance(identifier_or_id, int) or (isinstance(identifier_or_id, str) and identifier_or_id.isdigit()):
            row = self.conn.execute("SELECT * FROM identities WHERE id = ?;", (int(identifier_or_id),)).fetchone()
        else:
            row = self.conn.execute("SELECT * FROM identities WHERE identifier = ?;", (str(identifier_or_id),)).fetchone()
        if not row:
            return None
        res = dict(row)
        res["properties"] = json.loads(res.get("properties") or "{}")
        return res

    def resolve_identity_id(self, identifier_or_id: Optional[Union[str, int]]) -> Optional[int]:
        """Resolves an integer identity ID from an integer or string identifier."""
        if identifier_or_id is None:
            return None
        if isinstance(identifier_or_id, int):
            return identifier_or_id
        if isinstance(identifier_or_id, str) and identifier_or_id.isdigit():
            return int(identifier_or_id)
        if identifier_or_id in self._identity_id_cache:
            return self._identity_id_cache[identifier_or_id]
        row = self.conn.execute("SELECT id FROM identities WHERE identifier = ?;", (identifier_or_id,)).fetchone()
        if row:
            ident_id = row["id"]
            self._identity_id_cache[identifier_or_id] = ident_id
            self._identity_name_cache[ident_id] = identifier_or_id
            return ident_id
        return None

    def _get_bucket_id(self, item_key: str) -> int:
        h = hashlib.sha256(item_key.encode("utf-8")).hexdigest()
        return int(h[:4], 16) % NUM_IDENTITY_BUCKETS

    @contextlib.contextmanager
    def batch_identity_updates(self):
        """Batches identity item hashing, deferring bucket & root hash recomputation until exit."""
        old_mode = getattr(self, "_batch_identity_mode", False)
        self._batch_identity_mode = True
        try:
            yield
        finally:
            if not old_mode:
                self._batch_identity_mode = False
                affected = getattr(self, "_batch_affected_buckets", {})
                for ident_id, buckets in list(affected.items()):
                    for b in buckets:
                        self._recompute_bucket_hash(ident_id, b)
                    self.recompute_identity_root_hash(ident_id)
                affected.clear()

    def _update_identity_item(
        self,
        identity_id: int,
        item_key: str,
        item_hash: str,
        auto_recompute_root: bool = True,
    ):
        """Updates an item in identity_items, recalculates its bucket hash, and optionally updates the root hash."""
        bucket_id = self._get_bucket_id(item_key)
        self.conn.execute("""
            INSERT INTO identity_items (identity_id, item_key, bucket_id, item_hash)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(identity_id, item_key) DO UPDATE SET
                bucket_id = excluded.bucket_id,
                item_hash = excluded.item_hash;
        """, (identity_id, item_key, bucket_id, item_hash))

        if getattr(self, "_batch_identity_mode", False):
            self._batch_affected_buckets.setdefault(identity_id, set()).add(bucket_id)
            return

        self._recompute_bucket_hash(identity_id, bucket_id)
        if auto_recompute_root:
            self.recompute_identity_root_hash(identity_id)

    def _delete_identity_item(
        self,
        identity_id: int,
        item_key: str,
        auto_recompute_root: bool = True,
    ):
        """Removes an item from identity_items, recalculates its bucket hash, and optionally updates the root hash."""
        bucket_id = self._get_bucket_id(item_key)
        self.conn.execute("""
            DELETE FROM identity_items WHERE identity_id = ? AND item_key = ?;
        """, (identity_id, item_key))

        if getattr(self, "_batch_identity_mode", False):
            self._batch_affected_buckets.setdefault(identity_id, set()).add(bucket_id)
            return

        self._recompute_bucket_hash(identity_id, bucket_id)
        if auto_recompute_root:
            self.recompute_identity_root_hash(identity_id)

    def _recompute_bucket_hash(self, identity_id: int, bucket_id: int) -> str:
        """Recomputes and stores the bucket_hash for a specific bucket of an identity."""
        rows = self.conn.execute("""
            SELECT item_key, item_hash
            FROM identity_items
            WHERE identity_id = ? AND bucket_id = ?
            ORDER BY item_key ASC;
        """, (identity_id, bucket_id)).fetchall()

        if not rows:
            bucket_hash = EMPTY_BUCKET_HASH
        else:
            payload = "\n".join(f"{r['item_key']}:{r['item_hash']}" for r in rows).encode("utf-8")
            bucket_hash = hashlib.sha256(payload).hexdigest()

        self.conn.execute("""
            INSERT INTO identity_buckets (identity_id, bucket_id, bucket_hash)
            VALUES (?, ?, ?)
            ON CONFLICT(identity_id, bucket_id) DO UPDATE SET
                bucket_hash = excluded.bucket_hash;
        """, (identity_id, bucket_id, bucket_hash))
        return bucket_hash

    def recompute_identity_root_hash(self, identity_id: int) -> str:
        """
        Assembles all 256 bucket hashes for an identity in order, computes the root hash,
        and saves it to the identities table.
        """
        rows = self.conn.execute("""
            SELECT bucket_id, bucket_hash
            FROM identity_buckets
            WHERE identity_id = ?;
        """, (identity_id,)).fetchall()

        bucket_map = {r["bucket_id"]: r["bucket_hash"] for r in rows}
        concatenated = "".join(bucket_map.get(b, EMPTY_BUCKET_HASH) for b in range(NUM_IDENTITY_BUCKETS))
        root_hash = hashlib.sha256(concatenated.encode("utf-8")).hexdigest()

        self.conn.execute("""
            UPDATE identities
            SET root_hash = ?, updated_at = unixepoch()
            WHERE id = ?;
        """, (root_hash, identity_id))
        return root_hash

    def rebuild_identity_hashes(self, identity_id: int) -> str:
        """
        Full rebuild: scans all nodes and edges with this identity_id,
        populates identity_items, recomputes all bucket hashes, and updates root_hash.
        """
        self.conn.execute("DELETE FROM identity_items WHERE identity_id = ?;", (identity_id,))
        self.conn.execute("DELETE FROM identity_buckets WHERE identity_id = ?;", (identity_id,))

        # Nodes
        node_rows = self.conn.execute("""
            SELECT id, type, name, properties
            FROM nodes
            WHERE identity_id = ?;
        """, (identity_id,)).fetchall()

        for nr in node_rows:
            nh = _compute_node_hash(nr["type"], nr["name"], nr["properties"])
            ikey = f"n:{nr['id']}"
            bid = self._get_bucket_id(ikey)
            self.conn.execute("""
                INSERT INTO identity_items (identity_id, item_key, bucket_id, item_hash)
                VALUES (?, ?, ?, ?);
            """, (identity_id, ikey, bid, nh))

        # Edges
        edge_rows = self.conn.execute("""
            SELECT source_id, relation, target_id, properties
            FROM edges
            WHERE identity_id = ?;
        """, (identity_id,)).fetchall()

        for er in edge_rows:
            eh = _compute_edge_hash(er["source_id"], er["relation"], er["target_id"], er["properties"])
            ekey = f"e:{_edge_key(er['source_id'], er['relation'], er['target_id'], er['properties'])}"
            bid = self._get_bucket_id(ekey)
            self.conn.execute("""
                INSERT INTO identity_items (identity_id, item_key, bucket_id, item_hash)
                VALUES (?, ?, ?, ?);
            """, (identity_id, ekey, bid, eh))

        distinct_buckets = self.conn.execute("""
            SELECT DISTINCT bucket_id FROM identity_items WHERE identity_id = ?;
        """, (identity_id,)).fetchall()

        for b_row in distinct_buckets:
            self._recompute_bucket_hash(identity_id, b_row["bucket_id"])

        root_hash = self.recompute_identity_root_hash(identity_id)
        self.conn.commit()
        return root_hash

    def sign_identity_state(
        self,
        identifier_or_id: Union[str, int],
        private_key_hex_or_bytes: Union[str, bytes],
    ) -> Dict[str, Any]:
        """
        Signs the current state root hash of an identity using Ed25519.
        Updates root_hash, signature, pubkey, and increments version.
        """
        if not HAS_CRYPTOGRAPHY:
            raise RuntimeError("cryptography library is required for Ed25519 signing")

        ident = self.get_identity(identifier_or_id)
        if not ident:
            raise ValueError(f"Identity not found: {identifier_or_id}")

        ident_id = ident["id"]
        identifier = ident["identifier"]

        if isinstance(private_key_hex_or_bytes, str):
            priv_bytes = bytes.fromhex(private_key_hex_or_bytes.strip())
        else:
            priv_bytes = private_key_hex_or_bytes

        priv_key = ed25519.Ed25519PrivateKey.from_private_bytes(priv_bytes)
        pub_key = priv_key.public_key()
        pub_hex = pub_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw
        ).hex()

        root_hash = self.recompute_identity_root_hash(ident_id)

        current_version = ident.get("version") or 1
        new_version = current_version + 1 if ident.get("signature") else current_version

        msg = f"{identifier}:{new_version}:{root_hash}".encode("utf-8")
        signature_bytes = priv_key.sign(msg)
        signature_hex = signature_bytes.hex()

        self.conn.execute("""
            UPDATE identities
            SET root_hash = ?,
                signature = ?,
                pubkey = ?,
                version = ?,
                updated_at = unixepoch()
            WHERE id = ?;
        """, (root_hash, signature_hex, pub_hex, new_version, ident_id))
        self.conn.commit()

        return {
            "identity_id": ident_id,
            "identifier": identifier,
            "version": new_version,
            "root_hash": root_hash,
            "pubkey": pub_hex,
            "signature": signature_hex,
        }

    def verify_identity_authenticity(
        self,
        identifier_or_id: Union[str, int],
        pubkey_hex: Optional[str] = None,
        check_live_graph: bool = True,
    ) -> Dict[str, Any]:
        """
        Verifies the cryptographic signature and optionally checks that live graph data
        matches the signed root hash.
        """
        if not HAS_CRYPTOGRAPHY:
            raise RuntimeError("cryptography library is required for Ed25519 verification")

        ident = self.get_identity(identifier_or_id)
        if not ident:
            return {"valid": False, "reason": f"Identity not found: {identifier_or_id}"}

        ident_id = ident["id"]
        identifier = ident["identifier"]
        version = ident.get("version", 1)
        root_hash = ident.get("root_hash")
        sig_hex = ident.get("signature")
        stored_pubkey = pubkey_hex or ident.get("pubkey")

        if not sig_hex:
            return {"valid": False, "reason": "No signature found for identity"}
        if not stored_pubkey:
            return {"valid": False, "reason": "No public key provided or stored for identity"}
        if not root_hash:
            return {"valid": False, "reason": "No root hash found for identity"}

        try:
            pub_bytes = bytes.fromhex(stored_pubkey.strip())
            pub_key = ed25519.Ed25519PublicKey.from_public_bytes(pub_bytes)
            msg = f"{identifier}:{version}:{root_hash}".encode("utf-8")
            pub_key.verify(bytes.fromhex(sig_hex.strip()), msg)
        except InvalidSignature:
            return {"valid": False, "reason": "Cryptographic signature verification failed"}
        except Exception as e:
            return {"valid": False, "reason": f"Signature decoding error: {e}"}

        if check_live_graph:
            live_root = self.rebuild_identity_hashes(ident_id)
            if live_root != root_hash:
                return {
                    "valid": False,
                    "reason": "Live graph data does not match signed root hash (tampered or out of sync)",
                    "expected_root": root_hash,
                    "live_root": live_root,
                }

        return {
            "valid": True,
            "identity_id": ident_id,
            "identifier": identifier,
            "version": version,
            "root_hash": root_hash,
            "pubkey": stored_pubkey,
        }

    def init_schema(self, schema_file: Optional[str] = None):
        """Initializes database schema from schema.sql."""
        if schema_file is None:
            schema_file = os.path.join(os.path.dirname(__file__), "schema.sql")
        with open(schema_file, "r") as f:
            self.conn.executescript(f.read())
        self.conn.commit()

    def load_json(self, source: Union[str, dict], prune: bool = True) -> Dict[str, int]:
        """
        Unified importer for schemas and datasets in standard JSON format.
        Source can be a file path (str) or a parsed dictionary.
        Set prune=False for incremental/batched upserts that share a stream_id.
        Returns count of inserted nodes and edges: {'nodes': int, 'edges': int}.
        """
        with self.batch_identity_updates():
            return self._load_json_internal(source, prune=prune)

    def _load_json_internal(self, source: Union[str, dict], prune: bool = True) -> Dict[str, int]:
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
        if stream_id and prune:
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
        ident_id = None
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
            ident_id = self.get_or_create_identity(identifier=stream_id, kind=stream_type, pubkey=data.get("pubkey"))
            self.upsert_node(node_id=stream_id, node_type=stream_type, name=stream_name, properties=stream_props, identity_id=ident_id)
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
                identity_id=ident_id,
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
                identity_id=ident_id,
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
                identity_id=ident_id,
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
                identity_id=ident_id,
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
                        identity_id=ident_id,
                    )
                    edges_count += 1
                elif ntype in ("RelationType", "DerivedRelation"):
                    self.upsert_edge(
                        source_id=stream_id,
                        target_id=n.get("id"),
                        relation="defines_relation",
                        properties={"stream_id": stream_id},
                        identity_id=ident_id,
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
                    identity_id=ident_id,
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
                    identity_id=ident_id,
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
                            identity_id=ident_id,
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
                            identity_id=ident_id,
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
                    identity_id=ident_id,
                )
                edges_count += 1

            for dep_id in data.get("dependencies", []):
                self.upsert_edge(
                    source_id=stream_id,
                    target_id=dep_id,
                    relation="depends_on",
                    properties={"stream_id": stream_id},
                    identity_id=ident_id,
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
                identity_id=ident_id,
            )
            edges_count += 1

        self.conn.commit()
        if ident_id:
            self.rebuild_identity_hashes(ident_id)
            if data.get("signature"):
                self.conn.execute(
                    "UPDATE identities SET signature = ?, version = ? WHERE id = ?;",
                    (data["signature"], data.get("version", 1), ident_id),
                )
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
                src_id = e.get("source_id") or e.get("source")
                tgt_id = e.get("target_id") or e.get("target")
                rel_name = e.get("relation")
                if not src_id or not tgt_id or not rel_name:
                    continue
                e_props = dict(e.get("properties") or {})
                if stream_id and "stream_id" not in e_props:
                    e_props["stream_id"] = stream_id
                self.upsert_edge(
                    source_id=src_id,
                    target_id=tgt_id,
                    relation=rel_name,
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
        identity_id: Optional[Union[int, str]] = None,
    ) -> str:
        """
        Inserts or updates a node.
        If node_id is omitted, an ID is auto-generated.
        If name is omitted, it is computed using the Type's format_string and properties.
        Returns the node_id.
        """
        if properties is None:
            properties = {}

        if identity_id is None:
            identity_id = properties.get("identity_id") or properties.get("stream_id")
        resolved_identity_id = self.resolve_identity_id(identity_id) if identity_id is not None else None
        if resolved_identity_id is None and identity_id is not None:
            resolved_identity_id = self.get_or_create_identity(str(identity_id))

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
        INSERT INTO nodes (id, type, name, properties, identity_id, updated_at)
        VALUES (?, ?, ?, ?, ?, unixepoch())
        ON CONFLICT(id) DO UPDATE SET
            type = excluded.type,
            name = excluded.name,
            identity_id = COALESCE(excluded.identity_id, nodes.identity_id),
            properties = CASE
                WHEN excluded.type IN ('NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'Type', 'SchemaStream', 'NamedQuery', 'PathSummary', 'QueryFunction') THEN excluded.properties
                ELSE json_patch(COALESCE(nodes.properties, '{}'), excluded.properties)
            END,
            updated_at = unixepoch();
        """
        self.conn.execute(sql, (node_id, node_type, name, props_json, resolved_identity_id))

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

        actual_ident_id = resolved_identity_id
        if not actual_ident_id:
            row = self.conn.execute("SELECT identity_id FROM nodes WHERE id = ?;", (node_id,)).fetchone()
            if row and row["identity_id"]:
                actual_ident_id = row["identity_id"]
        if actual_ident_id:
            nh = _compute_node_hash(node_type, name, properties)
            self._update_identity_item(actual_ident_id, f"n:{node_id}", nh)

        return node_id

    def upsert_edge(
        self,
        source_id: str,
        target_id: str,
        relation: str,
        properties: Optional[Dict[str, Any]] = None,
        identity_id: Optional[Union[int, str]] = None,
    ):
        props = properties or {}
        props_json = json.dumps(props)
        field_name = props.get("name")

        if identity_id is None:
            identity_id = props.get("identity_id") or props.get("stream_id")
        resolved_identity_id = self.resolve_identity_id(identity_id) if identity_id is not None else None
        if resolved_identity_id is None and identity_id is not None:
            resolved_identity_id = self.get_or_create_identity(str(identity_id))

        if relation == "has_field" and field_name:
            existing = self.conn.execute(
                "SELECT id, identity_id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? AND json_extract(properties, '$.name') = ? LIMIT 1;",
                (source_id, target_id, relation, field_name),
            ).fetchone()
            if existing:
                self.conn.execute(
                    "UPDATE edges SET properties = ?, identity_id = COALESCE(?, identity_id) WHERE id = ?;",
                    (props_json, resolved_identity_id, existing["id"]),
                )
            else:
                self.conn.execute(
                    "INSERT INTO edges (source_id, target_id, relation, properties, identity_id) VALUES (?, ?, ?, ?, ?);",
                    (source_id, target_id, relation, props_json, resolved_identity_id),
                )
        else:
            # For regular domain edges, match on (source_id, target_id, relation)
            existing = self.conn.execute(
                "SELECT id, identity_id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? LIMIT 1;",
                (source_id, target_id, relation),
            ).fetchone()
            if existing:
                self.conn.execute(
                    "UPDATE edges SET properties = ?, identity_id = COALESCE(?, identity_id) WHERE id = ?;",
                    (props_json, resolved_identity_id, existing["id"]),
                )
            else:
                self.conn.execute(
                    "INSERT INTO edges (source_id, target_id, relation, properties, identity_id) VALUES (?, ?, ?, ?, ?);",
                    (source_id, target_id, relation, props_json, resolved_identity_id),
                )

        target_ident_id = resolved_identity_id or (existing["identity_id"] if existing else None)
        if target_ident_id:
            eh = _compute_edge_hash(source_id, relation, target_id, props)
            ekey = f"e:{_edge_key(source_id, relation, target_id, props)}"
            self._update_identity_item(target_ident_id, ekey, eh)

    def search_fts(self, query_text: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Finds candidate anchor nodes using density-normalized FTS5 BM25 (no hardcoded type blacklists)."""
        import math

        safe_query = re.sub(r"[^\w\s]", " ", query_text).strip()
        if not safe_query:
            return []
        tokens = safe_query.split()
        fetch_limit = max(limit * 5, 30)
        sql = """
        SELECT id, type, name, properties, bm25(nodes_fts, 2.0, 8.0, 1.0) AS raw_bm25
        FROM nodes_fts
        WHERE nodes_fts MATCH ?
        ORDER BY raw_bm25
        LIMIT ?;
        """

        def _score_rows(rows):
            scored = []
            for r in rows:
                d = dict(r)
                plen = len(d.get("properties") or "")
                exact_boost = 2.0 if (d.get("name") or "").lower() == safe_query.lower() else 1.0
                len_penalty = 1.0 + 0.5 * math.log1p(plen / 120.0)
                d["rank"] = (d.pop("raw_bm25") * exact_boost) / len_penalty
                scored.append(d)
            scored.sort(key=lambda x: x["rank"])
            return scored

        results: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        try:
            if len(tokens) > 1:
                and_expr = " AND ".join(tokens)
                and_rows = _score_rows(self.conn.execute(sql, (and_expr, fetch_limit)).fetchall())
                for d in and_rows:
                    results.append(d)
                    seen_ids.add(d["id"])
                if any((d.get("name") or "").lower() == safe_query.lower() for d in results):
                    return results[:limit]

            if len(results) < limit:
                or_expr = " OR ".join(tokens)
                or_rows = _score_rows(self.conn.execute(sql, (or_expr, fetch_limit)).fetchall())
                for d in or_rows:
                    if d["id"] not in seen_ids:
                        results.append(d)
                        seen_ids.add(d["id"])
                        if len(results) >= limit:
                            break
            return results[:limit]
        except sqlite3.OperationalError:
            return results[:limit]

    def spreading_activation(
        self,
        anchor_ids: List[str],
        max_depth: int = 3,
        decay: float = 0.75,
        energy_cutoff: float = 0.01,
        limit: int = 15,
        include_schema: bool = True,
        schema_limit: int = 8,
    ) -> List[Dict[str, Any]]:
        """
        Executes degree-normalized multi-source spreading activation with:
        1. Per-relation forward fan-out normalization (pruning massive hubs before edge fetch).
        2. Target relation-hub penalty (1 / sqrt(target_rel_degree)).
        3. Bounce-back cycle prevention (next_id != prev_id).
        4. Full traversal path tracking (`path` and `depth` on every returned record).
        5. Virtual Schema Edges:
           - Top-down: Schema anchors (NodeType, RelationType, PathSummary, SchemaStream)
             boost matching instance types and edge relations during traversal.
           - Bottom-up: Activated instance types and traversed relations project virtual
             energy onto their NodeType, RelationType, SchemaStream, and QueryFunction nodes.
        """
        if not anchor_ids:
            return []

        rust_store = self._get_rust_store()
        if rust_store is not None:
            try:
                return rust_store.spreading_activation(
                    anchor_ids=anchor_ids,
                    max_depth=max_depth,
                    decay=decay,
                    energy_cutoff=energy_cutoff,
                    limit=limit,
                    include_schema=include_schema,
                    schema_limit=schema_limit,
                )
            except Exception:
                pass

        import math

        # Scale legacy high cutoffs (e.g. 0.1 or 0.12 designed for un-normalized walks)
        eff_cutoff = min(energy_cutoff, 0.012) if energy_cutoff >= 0.05 else max(0.0001, energy_cutoff)
        eff_decay = max(0.7, decay) if decay == 0.5 else decay

        # Deduplicate anchor_ids preserving order
        unique_anchors = list(dict.fromkeys(anchor_ids))
        ph = ",".join("?" for _ in unique_anchors)
        anchor_rows = self.conn.execute(
            f"SELECT id, type, name, properties FROM nodes WHERE id IN ({ph});",
            unique_anchors,
        ).fetchall()
        if not anchor_rows:
            return []

        # 1. Inspect anchors for Top-Down Virtual Schema Edges
        boosted_node_types: Set[str] = set()
        boosted_relations: Set[str] = set()

        for r in anchor_rows:
            ntype = r["type"]
            nid = r["id"]
            nname = r["name"] or nid
            if ntype == "NodeType":
                boosted_node_types.add(nname)
            elif ntype == "RelationType":
                boosted_relations.add(nname)
            elif ntype in ("DerivedRelation", "PathSummary"):
                props_raw = r["properties"] or ""
                for m in re.finditer(r":([a-zA-Z_][a-zA-Z0-9_]*)", props_raw):
                    boosted_relations.add(m.group(1))
            elif ntype == "SchemaStream":
                for t_row in self.conn.execute(
                    "SELECT n.name FROM edges e JOIN nodes n ON e.target_id = n.id WHERE e.source_id = ? AND e.relation = 'defines_type';",
                    (nid,),
                ).fetchall():
                    if t_row[0]:
                        boosted_node_types.add(t_row[0])
                for r_row in self.conn.execute(
                    "SELECT n.name FROM edges e JOIN nodes n ON e.target_id = n.id WHERE e.source_id = ? AND e.relation = 'defines_relation';",
                    (nid,),
                ).fetchall():
                    if r_row[0]:
                        boosted_relations.add(r_row[0])

        rel_deg_cache: Dict[str, Dict[Tuple[str, str], int]] = {}
        single_rel_deg_cache: Dict[Tuple[str, str], int] = {}

        def get_rel_counts(nid: str) -> Dict[Tuple[str, str], int]:
            if nid not in rel_deg_cache:
                counts: Dict[Tuple[str, str], int] = {}
                for row in self.conn.execute(
                    "SELECT relation, COUNT(*) FROM edges WHERE source_id = ? GROUP BY relation;",
                    (nid,),
                ).fetchall():
                    counts[(row[0], "out")] = row[1]
                for row in self.conn.execute(
                    "SELECT relation, COUNT(*) FROM edges WHERE target_id = ? GROUP BY relation;",
                    (nid,),
                ).fetchall():
                    counts[(row[0], "in")] = row[1]
                rel_deg_cache[nid] = counts
            return rel_deg_cache[nid]

        def get_single_rel_deg(nid: str, rel: str) -> int:
            if nid in rel_deg_cache:
                c = rel_deg_cache[nid]
                return c.get((rel, "out"), 0) + c.get((rel, "in"), 0)
            key = (nid, rel)
            if key not in single_rel_deg_cache:
                c_out = self.conn.execute(
                    "SELECT COUNT(*) FROM edges WHERE source_id = ? AND relation = ?;",
                    (nid, rel),
                ).fetchone()[0]
                c_in = self.conn.execute(
                    "SELECT COUNT(*) FROM edges WHERE target_id = ? AND relation = ?;",
                    (nid, rel),
                ).fetchone()[0]
                single_rel_deg_cache[key] = c_out + c_in
            return single_rel_deg_cache[key]

        frontier: List[Tuple[str, str, float, int, str]] = []
        total_energy: Dict[str, float] = {}
        min_depth: Dict[str, int] = {}
        best_path: Dict[str, str] = {}
        best_path_energy: Dict[str, float] = {}
        activated_instance_types: Dict[str, float] = {}
        traversed_relations: Dict[str, float] = {}

        schema_meta_types = {
            "Type", "NodeType", "RelationType", "DerivedRelation",
            "ValueType", "SchemaStream", "NamedQuery", "PathSummary", "QueryFunction",
        }

        ephemeral_types = {"Message", "EmailMessage", "EmailThread", "Topic"}
        for r in anchor_rows:
            nid = r["id"]
            name = r["name"] or nid
            ntype = r["type"]
            init_energy = 0.2 if ntype in ephemeral_types else 1.0
            frontier.append((nid, "", init_energy, 0, name))
            total_energy[nid] = total_energy.get(nid, 0.0) + init_energy
            min_depth[nid] = 0
            best_path[nid] = name
            best_path_energy[nid] = init_energy
            if ntype not in schema_meta_types:
                activated_instance_types[ntype] = max(activated_instance_types.get(ntype, 0.0), init_energy)

        # 2. Multi-hop degree-normalized wave propagation
        for _ in range(max_depth):
            if not frontier:
                break
            next_frontier: List[Tuple[str, str, float, int, str]] = []
            by_node: Dict[str, Tuple[str, str, float, int, str]] = {}
            for nid, prev_id, energy, d, path in frontier:
                if nid not in by_node:
                    by_node[nid] = (nid, prev_id, energy, d, path)
                else:
                    cur = by_node[nid]
                    if energy > cur[2]:
                        by_node[nid] = (nid, prev_id, cur[2] + energy, d, path)
                    else:
                        by_node[nid] = (cur[0], cur[1], cur[2] + energy, cur[3], cur[4])

            for nid, prev_id, energy, d, path in by_node.values():
                counts = get_rel_counts(nid)
                num_rel_types = max(1, len({rel for (rel, _) in counts.keys()}))
                rel_type_factor = 1.0 / (1.0 + 0.15 * (num_rel_types - 1))

                for (rel, direction), _ in counts.items():
                    rel_tot = counts.get((rel, "out"), 0) + counts.get((rel, "in"), 0)
                    branching_src = max(1, rel_tot - (1 if d > 0 else 0))
                    rel_boost = 2.0 if rel in boosted_relations else 1.0
                    base_step_energy = (energy * eff_decay * rel_type_factor * rel_boost) / branching_src
                    if base_step_energy < eff_cutoff:
                        continue

                    if direction == "out":
                        q = "SELECT e.target_id, n.name, n.type FROM edges e JOIN nodes n ON n.id = e.target_id WHERE e.source_id = ? AND e.relation = ?;"
                        arrow = f" -[:{rel}]-> "
                    else:
                        q = "SELECT e.source_id, n.name, n.type FROM edges e JOIN nodes n ON n.id = e.source_id WHERE e.target_id = ? AND e.relation = ?;"
                        arrow = f" <-[:{rel}]- "

                    for erow in self.conn.execute(q, (nid, rel)).fetchall():
                        next_id = erow[0]
                        if next_id == prev_id or next_id == nid:
                            continue
                        next_name = erow[1] or next_id
                        next_type = erow[2]

                        tgt_deg = max(1, get_single_rel_deg(next_id, rel) - 1)
                        step_energy = base_step_energy / math.sqrt(tgt_deg)
                        if next_type in boosted_node_types:
                            step_energy *= 2.5
                        if step_energy < eff_cutoff:
                            continue

                        new_path = path + arrow + next_name
                        total_energy[next_id] = total_energy.get(next_id, 0.0) + step_energy
                        if next_id not in min_depth or (d + 1) < min_depth[next_id]:
                            min_depth[next_id] = d + 1
                        if next_id not in best_path_energy or step_energy > best_path_energy[next_id]:
                            best_path_energy[next_id] = step_energy
                            best_path[next_id] = new_path

                        traversed_relations[rel] = max(traversed_relations.get(rel, 0.0), step_energy)
                        if next_type not in schema_meta_types:
                            activated_instance_types[next_type] = max(
                                activated_instance_types.get(next_type, 0.0), step_energy
                            )

                        next_frontier.append((next_id, nid, step_energy, d + 1, new_path))
            frontier = next_frontier

        # 3. Bottom-Up Virtual Schema Edges (Instance -> NodeType / RelationType -> SchemaStream)
        schema_energy: Dict[str, float] = {}
        if include_schema and (activated_instance_types or traversed_relations):
            t_names = list(activated_instance_types.keys())
            if t_names:
                t_ph = ",".join("?" for _ in t_names)
                for row in self.conn.execute(
                    f"SELECT id, name FROM nodes WHERE type = 'NodeType' AND name IN ({t_ph});",
                    t_names,
                ).fetchall():
                    nt_id, nt_name = row[0], row[1]
                    v_energy = activated_instance_types.get(nt_name, 0.1) * 0.35
                    schema_energy[nt_id] = max(schema_energy.get(nt_id, 0.0), v_energy)
                    min_depth.setdefault(nt_id, 1)
                    best_path.setdefault(nt_id, f"[virtual :instance_of] -> :{nt_name}")
                # Also project onto SchemaStreams that define these NodeTypes
                for row in self.conn.execute(
                    f"""
                    SELECT DISTINCT s.id, s.name, nt.name
                    FROM edges e
                    JOIN nodes s ON e.source_id = s.id
                    JOIN nodes nt ON e.target_id = nt.id
                    WHERE e.relation = 'defines_type'
                      AND nt.name IN ({t_ph})
                      AND s.id NOT LIKE '%_core_v1';
                    """,
                    t_names,
                ).fetchall():
                    s_id, s_name, nt_name = row[0], row[1], row[2]
                    v_energy = activated_instance_types.get(nt_name, 0.1) * 0.25
                    schema_energy[s_id] = schema_energy.get(s_id, 0.0) + v_energy
                    min_depth.setdefault(s_id, 2)
                    best_path.setdefault(s_id, f":{nt_name} <-[:defines_type]- {s_name}")

            r_names = list(traversed_relations.keys())
            if r_names:
                r_ph = ",".join("?" for _ in r_names)
                for row in self.conn.execute(
                    f"SELECT id, name FROM nodes WHERE type = 'RelationType' AND name IN ({r_ph});",
                    r_names,
                ).fetchall():
                    rt_id, rt_name = row[0], row[1]
                    v_energy = traversed_relations.get(rt_name, 0.1) * 0.30
                    schema_energy[rt_id] = max(schema_energy.get(rt_id, 0.0), v_energy)
                    min_depth.setdefault(rt_id, 1)
                    best_path.setdefault(rt_id, f"[virtual :traversed_edge] -> [:{rt_name}]")

        # Separate entity budget (limit) from schema budget (schema_limit) so neither crowds out the other
        candidate_ids = list(set(total_energy.keys()) | set(schema_energy.keys()))
        if not candidate_ids:
            return []

        ph_all = ",".join("?" for _ in candidate_ids)
        node_map = {
            r["id"]: dict(r)
            for r in self.conn.execute(
                f"SELECT id, type, name, properties FROM nodes WHERE id IN ({ph_all});",
                candidate_ids,
            ).fetchall()
        }

        entity_ids = []
        schema_ids = []
        for nid in candidate_ids:
            n = node_map.get(nid)
            if not n:
                continue
            if n["type"] in schema_meta_types:
                schema_ids.append(nid)
            else:
                entity_ids.append(nid)

        def _score(nid: str) -> float:
            return total_energy.get(nid, 0.0) + schema_energy.get(nid, 0.0)

        entity_ids.sort(key=_score, reverse=True)
        schema_ids.sort(key=_score, reverse=True)

        selected_ids = entity_ids[:limit]
        if include_schema and schema_limit > 0:
            selected_ids.extend(schema_ids[:schema_limit])

        results = []
        for rid in selected_ids:
            d = node_map[rid]
            d["properties"] = json.loads(d["properties"] or "{}")
            d["relevance_score"] = round(_score(rid), 4)
            d["depth"] = min_depth.get(rid, 0)
            d["path"] = best_path.get(rid, d["name"] or rid)
            results.append(d)
        return results

    def refresh_macro_cache(self):
        """Loads all DerivedRelation and PathSummary rules into memory as bidirectional macros."""
        self._macro_cache = {}
        self._multi_macro_patterns = {}
        grouped_patterns: Dict[str, List[Dict[str, Any]]] = {}
        seen_patterns: Dict[str, set] = {}

        def _register_pattern(key: str, entry: Dict[str, Any]):
            pat = (entry.get("pattern") or "").strip()
            if not key or not pat:
                return
            seen_patterns.setdefault(key, set())
            if pat not in seen_patterns[key]:
                seen_patterns[key].add(pat)
                grouped_patterns.setdefault(key, []).append(entry)

        # 1. Load legacy DerivedRelation nodes
        sql_dr = "SELECT id, name, properties FROM nodes WHERE type = 'DerivedRelation';"
        for r in self.conn.execute(sql_dr).fetchall():
            props = json.loads(r["properties"] or "{}")
            if "pattern" in props and props["pattern"]:
                entry = {
                    "type": "pattern",
                    "id": r["id"],
                    "name": r["name"],
                    "summary": props.get("summary") or r["name"],
                    "pattern": props["pattern"],
                    "symmetric": bool(props.get("symmetric", False)),
                    "description": props.get("description", ""),
                    "stream_id": props.get("stream_id", ""),
                }
                self._macro_cache[r["name"]] = entry
                _register_pattern(r["name"], entry)
            elif "macro_regex" in props and "macro_expansion" in props:
                raw_exp = props["macro_expansion"]
                converted_pat = re.sub(r"\\g<([a-zA-Z0-9_]+)>", r"\1", raw_exp)
                entry = {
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
                self._macro_cache[r["name"]] = entry
                _register_pattern(r["name"], entry)

        def _reverse_pattern(pat_str: str) -> str:
            """Reverse a Cypher path pattern so (subject)-...->(rel) becomes (rel)-...->(subject)."""
            import cypher_engine
            elems = cypher_engine.parse_path_pattern(pat_str)
            out: List[str] = []
            for el in reversed(elems):
                if isinstance(el, cypher_engine.NodePattern):
                    v = el.var or ""
                    lbl = f":{el.label}" if el.label else ""
                    props = ""
                    if el.props:
                        props = " {" + ", ".join(
                            f"{k}: {repr(val) if isinstance(val, str) else val}"
                            for k, val in el.props.items()
                        ) + "}"
                    out.append(f"({v}{lbl}{props})")
                elif isinstance(el, cypher_engine.EdgePattern):
                    r = f":{el.relation}" if el.relation else ""
                    v = el.var or ""
                    body = f"[{v}{r}]" if (v or r) else ""
                    if el.direction == "->":
                        out.append(f"<-{body}-")
                    elif el.direction == "<-":
                        out.append(f"-{body}->")
                    else:
                        out.append(f"-{body}-")
            return "".join(out)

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
                _register_pattern(rule_name, entry)
                if summary_label and summary_label != rule_name:
                    self._macro_cache[summary_label] = entry
                    _register_pattern(summary_label, entry)

                # Also register consistent `<summary>_of` form: (relative)-[:<summary>_of]->(person)
                if summary_label and not summary_label.endswith("_of"):
                    of_name = f"{summary_label}_of"
                    if of_name not in self._macro_cache or self._macro_cache[of_name].get("from_path_summary"):
                        rev_pat = _reverse_pattern(pat)
                        of_entry = {
                            "type": "pattern",
                            "id": f"{r['id']}_of",
                            "name": of_name,
                            "summary": of_name,
                            "pattern": rev_pat,
                            "symmetric": bool(props.get("symmetric", False)),
                            "description": props.get("description", ""),
                            "stream_id": r["stream_id"] or props.get("stream_id", ""),
                            "from_path_summary": True,
                        }
                        self._macro_cache[of_name] = of_entry
                        _register_pattern(of_name, of_entry)

        # Any macro name with >= 2 distinct patterns uses SQL-level UNION CTE expansion
        # instead of single-pattern string replacement.
        for key, entries in grouped_patterns.items():
            if len(entries) > 1:
                self._multi_macro_patterns[key] = entries
                self._macro_cache.pop(key, None)

    def expand_cypher_macros(self, cypher_query: str) -> str:
        """Expands virtual derived edges into concrete base paths in Cypher."""
        if not self._macro_cache and not getattr(self, "_multi_macro_patterns", None):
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

    def _can_use_rust_cypher(self, cypher_query: str) -> bool:
        """Returns True if `cypher_query` is supported by the Rust Cypher compiler."""
        if getattr(self, "_multi_macro_patterns", None):
            for rel_name in self._multi_macro_patterns:
                if f":{rel_name}" in cypher_query:
                    return False
        if re.search(r"\b(CALL|UNWIND|SHORTESTPATH|ALLPATHS)\b", cypher_query, re.IGNORECASE):
            return False
        return True

    def _is_write_cypher(self, cypher_query: str) -> bool:
        return bool(re.search(r"\b(CREATE|MERGE|SET|DELETE)\b", cypher_query, re.IGNORECASE))

    def compile_cypher_to_sql(self, cypher_query: str, expand_macros: bool = True) -> str:
        """Compiles an openCypher query to an executable SQLite SQL string."""
        import cypher_engine
        if not self._macro_cache and not getattr(self, "_multi_macro_patterns", None):
            self.refresh_macro_cache()

        rust_store = self._get_rust_store()
        if rust_store is not None and expand_macros and self._can_use_rust_cypher(cypher_query):
            try:
                expanded = self.expand_cypher_macros(cypher_query)
                return rust_store.compile_cypher_to_sql(expanded)
            except Exception:
                pass

        return cypher_engine.compile_cypher_to_sql(
            cypher_query,
            expand_macros=expand_macros,
            macro_expander=self.expand_cypher_macros,
            inverses_map=self.get_inverses_map(),
            multi_macros=getattr(self, "_multi_macro_patterns", None),
        )

    def execute_cypher(self, cypher_query: str, params: Optional[dict] = None):
        """Executes an openCypher query with automatic macro expansion against SQLite."""
        import cypher_engine
        if not self._macro_cache and not getattr(self, "_multi_macro_patterns", None):
            self.refresh_macro_cache()

        rust_store = self._get_rust_store()
        if rust_store is not None and self._can_use_rust_cypher(cypher_query):
            try:
                import time as _time
                _t0 = _time.perf_counter()
                if self._is_write_cypher(cypher_query):
                    expanded = cypher_query
                    res = rust_store.execute_cypher_write(cypher_query, params=params)
                else:
                    expanded = self.expand_cypher_macros(cypher_query)
                    res = rust_store.execute_cypher(expanded, params=params)
                _elapsed_ms = (_time.perf_counter() - _t0) * 1000.0
                return cypher_engine.CypherResult(
                    columns=res["columns"],
                    rows=res["rows"],
                    matched_node_ids=set(),
                    matched_edge_ids=set(),
                    execution_time_ms=_elapsed_ms,
                    compiled_sql=res["sql"],
                    expanded_cypher=expanded,
                )
            except Exception:
                pass

        return cypher_engine.execute_cypher(
            self.conn,
            cypher_query,
            params=params,
            macro_expander=self.expand_cypher_macros,
            inverses_map=self.get_inverses_map(),
            path_summaries=self.get_path_summaries(),
            function_resolver=self.get_query_function_by_name,
            multi_macros=getattr(self, "_multi_macro_patterns", None),
        )

    def validate_cypher(self, cypher_query: str) -> List[str]:
        """
        Sanity checks an openCypher query against the active graph schema before execution.
        Returns a list of human- and LLM-friendly diagnostic errors if invalid syntax,
        nonexistent node types, or nonexistent properties are detected.
        Returns an empty list if validation passes.
        """
        import cypher_engine
        import difflib

        errors = []
        q_stripped = cypher_query.strip()
        if q_stripped.upper().startswith("CALL "):
            return []

        try:
            ast = cypher_engine.parse_cypher(cypher_query)
        except Exception as e:
            return [f"Cypher Syntax Error: {e}"]

        # 1. Map variables to node labels
        var_labels: Dict[str, str] = {}
        for path in ast.paths + ast.creates + ast.merges:
            for elem in path:
                if isinstance(elem, cypher_engine.NodePattern) and elem.var and elem.label:
                    var_labels[elem.var] = elem.label

        # 2. Check Node labels against registered schema types
        vocab = self.get_schema_vocabulary()
        known_node_types = set(vocab.get("node_types", []))
        for var, label in var_labels.items():
            if label not in known_node_types:
                close = difflib.get_close_matches(label, list(known_node_types))
                sug = f" Did you mean '{close[0]}'?" if close else ""
                errors.append(f"Unknown Node label '{label}' on variable '{var}'.{sug}")

        # 3. Check Edge relationships against registered schema types, inverses, and macros
        if not self._macro_cache and not getattr(self, "_multi_macro_patterns", None):
            self.refresh_macro_cache()
        known_relations = (
            set(vocab.get("edge_relations", []))
            | set(self.get_inverses_map().keys())
            | set(self._macro_cache.keys())
            | set(getattr(self, "_multi_macro_patterns", {}).keys())
        )
        for path in ast.paths + ast.creates + ast.merges:
            for elem in path:
                if isinstance(elem, cypher_engine.EdgePattern) and elem.relation:
                    rels = [r.strip() for r in elem.relation.split("|") if r.strip()]
                    for r in rels:
                        if r not in known_relations:
                            stem = r.replace("_message", "")
                            if stem in known_relations:
                                close = [stem]
                            else:
                                close = difflib.get_close_matches(r, list(known_relations), n=3, cutoff=0.4)
                                if not close:
                                    close = [k for k in known_relations if k in r or r in k][:3]
                            sug = f" Did you mean ':{close[0]}'?" if close else ""
                            errors.append(
                                f"Unknown relationship type ':{r}'.{sug} Check the schema for valid relation names."
                            )

        # 4. Collect all property dereferences (var.property)
        text_chunks = [
            ast.where_clause or "",
            " ".join(ast.return_items),
            ast.order_by or "",
            " ".join(clause for clause in ast.path_where_clauses.values()),
        ]
        all_text = " ".join(text_chunks)
        derefs = set(re.findall(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\b", all_text))

        # Check inline pattern properties
        for path in ast.paths + ast.creates + ast.merges:
            for elem in path:
                if isinstance(elem, cypher_engine.NodePattern) and elem.var and elem.props:
                    for p in elem.props.keys():
                        derefs.add((elem.var, p))

        # 4. Validate properties against schema fields
        base_properties = {"id", "type", "name", "identity", "identity_id", "stream_id", "summary", "path"}
        for var, prop in derefs:
            if var in var_labels:
                label = var_labels[var]
                fields = self.get_type_fields(label)
                valid_fields = base_properties.union({f["name"] for f in fields})
                if prop not in valid_fields:
                    close = difflib.get_close_matches(prop, [f["name"] for f in fields] + ["name"])
                    sug = f" Did you mean '{close[0]}'?" if close else ""
                    errors.append(
                        f"Property '{prop}' does not exist on :{label} (variable '{var}').{sug} "
                        f"Valid properties for :{label} are: {sorted([f['name'] for f in fields] + ['name', 'id'])}"
                    )

        return errors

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
            from cypher_engine import BUILTIN_PROCEDURES
            bp = BUILTIN_PROCEDURES.get(name_or_id)
            if bp:
                return bp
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
        node_row = self.conn.execute("SELECT identity_id FROM nodes WHERE id = ?;", (node_id,)).fetchone()
        if node_row and node_row["identity_id"]:
            self._delete_identity_item(node_row["identity_id"], f"n:{node_id}")

        edge_rows = self.conn.execute(
            "SELECT identity_id, source_id, relation, target_id, properties FROM edges WHERE source_id = ? OR target_id = ?;",
            (node_id, node_id),
        ).fetchall()
        for er in edge_rows:
            if er["identity_id"]:
                ekey = f"e:{_edge_key(er['source_id'], er['relation'], er['target_id'], er['properties'])}"
                self._delete_identity_item(er["identity_id"], ekey)

        self.conn.execute("DELETE FROM edges WHERE source_id = ? OR target_id = ?;", (node_id, node_id))
        self.conn.execute("DELETE FROM nodes WHERE id = ?;", (node_id,))
        self.conn.commit()
        self.refresh_relation_cache()
        self.refresh_format_cache()

    def delete_edge_by_id(self, edge_id: int):
        """Deletes a specific edge by its primary key ID."""
        edge = self.conn.execute(
            "SELECT source_id, relation, target_id, properties, identity_id FROM edges WHERE id = ?;", (edge_id,)
        ).fetchone()
        if edge:
            if edge["relation"] == "has_field":
                props = json.loads(edge["properties"] or "{}")
                if "name" in props:
                    self._remove_schema_field(edge["source_id"], props["name"])
            if edge["identity_id"]:
                ekey = f"e:{_edge_key(edge['source_id'], edge['relation'], edge['target_id'], edge['properties'])}"
                self._delete_identity_item(edge["identity_id"], ekey)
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

        query_sql = "SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ?"
        params = [source_id, target_id, relation]
        if relation == "has_field" and properties and "name" in properties:
            query_sql += " AND json_extract(properties, '$.name') = ?"
            params.append(properties["name"])
        elif relation == "type_param" and properties and "param" in properties:
            query_sql += " AND json_extract(properties, '$.param') = ?"
            params.append(properties["param"])
        elif properties:
            query_sql += " AND properties = ?"
            params.append(json.dumps(properties))

        matching_edges = self.conn.execute(query_sql, params).fetchall()
        for me in matching_edges:
            self.delete_edge_by_id(me["id"])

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

    def get_node_type_info(self, type_name_or_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves schema NodeType definition properties (half_life, date_fields, format_string, etc.)."""
        target_id = self._resolve_type_node_id(type_name_or_id)
        if not target_id:
            return None
        row = self.conn.execute("SELECT id, name, properties FROM nodes WHERE id = ? LIMIT 1;", (target_id,)).fetchone()
        if not row:
            return None
        props = json.loads(row["properties"] or "{}")
        props["id"] = row["id"]
        props["name"] = row["name"]
        return props

    DEFAULT_SCHEMA_HALF_LIFE_SECS = 60 * 86400  # ~2 months (5,184,000s) conservative fallback
    PROTECTED_META_TYPES = {
        "NodeType", "RelationType", "DerivedRelation", "ValueType", "Type",
        "SchemaStream", "DataStream", "QueryFunction", "PathSummary",
        "NamedQuery", "KcatsModule", "StreamMeta", "Weave", "Persona",
    }

    def get_effective_half_life(
        self,
        node_type: str,
        node_id: Optional[str] = None,
        node_props: Optional[Dict[str, Any]] = None,
        default_half_life: int = DEFAULT_SCHEMA_HALF_LIFE_SECS,
    ) -> Optional[int]:
        """
        Calculates the effective half-life in seconds for a node or node type.
        Returns None when the node/type is exempt from expiration.
        """
        if not node_type or node_type in self.PROTECTED_META_TYPES:
            return None

        # 1. Node-level overrides
        if node_props:
            if node_props.get("is_starred") or node_props.get("pinned"):
                return None  # Exempt from expiration
            raw_override = node_props.get("half_life", node_props.get("half_life_seconds"))
            if raw_override is not None:
                try:
                    val = int(raw_override)
                    return val if val > 0 else None
                except (ValueError, TypeError):
                    pass

        # 2. Schema NodeType definition (with `is_enum` exemption)
        type_info = self.get_node_type_info(node_type)
        if type_info:
            if type_info.get("is_enum"):
                return None
            if "half_life" in type_info and type_info["half_life"] is not None:
                try:
                    val = int(type_info["half_life"])
                    return val if val > 0 else None
                except (ValueError, TypeError):
                    pass

        # 3. Conservative ~2-month fallback when schema omits half_life
        return int(default_half_life) if default_half_life and default_half_life > 0 else None

    def cleanup_expired_data(
        self,
        n: float = 7.0,
        dry_run: bool = False,
        node_types: Optional[List[str]] = None,
        batch_size: int = 1000,
        current_time: Optional[int] = None,
        default_half_life: int = DEFAULT_SCHEMA_HALF_LIFE_SECS,
    ) -> Dict[str, Any]:
        """
        Prunes expired data nodes and their connected edges via half-life mark-and-sweep,
        honoring schema and instance edge `retention` coupling (`independent`, `pin_target`,
        `pin_source`, `owned_by_target`, `owned_by_source`, `co_expire`).

        Args:
            n: Threshold multiplier for number of half-lives elapsed (e.g., 7.0 = <1% value remaining).
            dry_run: If True, calculates candidate counts and estimated edges without deleting.
            node_types: Optional list of node types to restrict deletion to (coupled liveness across
                all node types is still respected).
            batch_size: Chunk size for batched deletion to prevent memory bloat and long locks.
            current_time: Optional unix epoch timestamp override (defaults to current time).
            default_half_life: Fallback half-life in seconds when a NodeType omits `half_life`.

        Returns:
            Dictionary summarizing cleanup results per node type and overall totals.
        """
        now = current_time if current_time is not None else int(time.time())
        eff_default_hl = int(default_half_life) if default_half_life and default_half_life > 0 else self.DEFAULT_SCHEMA_HALF_LIFE_SECS
        allowed_types = set(node_types) if node_types else None

        # 1. Load registered NodeTypes
        rows = self.conn.execute("SELECT id, name, properties FROM nodes WHERE type = 'NodeType';").fetchall()
        type_configs: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            t_name = r["name"]
            if not t_name:
                continue
            p = json.loads(r["properties"] or "{}")
            is_enum = bool(p.get("is_enum"))
            raw_hl = p.get("half_life")
            hl_opt: Optional[int] = None
            if raw_hl is not None:
                try:
                    hl_opt = int(raw_hl)
                except (ValueError, TypeError):
                    hl_opt = None
            dfs = p.get("date_fields")
            if not dfs:
                single_df = p.get("date_field")
                dfs = [single_df] if single_df else ["created_at"]
            type_configs[t_name] = {
                "half_life": hl_opt,
                "date_fields": list(dfs),
                "is_enum": is_enum,
            }

        # 2. Stage per-node intrinsic liveness into temp._gc_candidates
        self.conn.execute("DROP TABLE IF EXISTS temp._gc_candidates;")
        self.conn.execute(
            """
            CREATE TEMP TABLE _gc_candidates (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                eff_hl INTEGER NOT NULL,
                always_alive INTEGER NOT NULL,
                within_hl INTEGER NOT NULL
            );
            """
        )

        cand_rows = self.conn.execute("SELECT id, type, properties, created_at FROM nodes;").fetchall()
        to_stage = []
        for r in cand_rows:
            nid = r["id"]
            nty = r["type"] or ""
            cfg = type_configs.get(nty)
            dfs = cfg["date_fields"] if cfg else ["created_at"]
            is_protected_type = (not nty) or (nty in self.PROTECTED_META_TYPES) or bool(cfg and cfg["is_enum"])

            props: Dict[str, Any] = {}
            if r["properties"]:
                try:
                    parsed = json.loads(r["properties"])
                    if isinstance(parsed, dict):
                        props = parsed
                except Exception:
                    props = {}

            prop_exempt = bool(props.get("is_starred") or props.get("pinned"))
            override_hl: Optional[int] = None
            raw_ov = props.get("half_life", props.get("half_life_seconds"))
            if raw_ov is not None:
                try:
                    override_hl = int(raw_ov)
                except (ValueError, TypeError):
                    override_hl = None

            eff_hl = override_hl if override_hl is not None else (cfg["half_life"] if (cfg and cfg["half_life"] is not None) else eff_default_hl)
            always_alive = is_protected_type or prop_exempt or (eff_hl <= 0)

            if always_alive:
                within_hl = True
            else:
                anchor_ts: Optional[int] = None
                for df in dfs:
                    if df == "created_at":
                        anchor_ts = _parse_epoch(props.get("created_at")) or _parse_epoch(r["created_at"])
                    else:
                        raw_dt = props.get(df)
                        if df.endswith("_year") and isinstance(raw_dt, (int, float)) and 1000 <= int(raw_dt) <= 3000:
                            anchor_ts = int(datetime(int(raw_dt), 1, 1).timestamp())
                        else:
                            anchor_ts = _parse_epoch(raw_dt)
                    if anchor_ts is not None:
                        break
                if anchor_ts is None:
                    anchor_ts = _parse_epoch(r["created_at"]) or now
                within_hl = (anchor_ts + int(n * eff_hl)) > now

            to_stage.append((nid, nty, max(0, eff_hl), 1 if always_alive else 0, 1 if within_hl else 0))

        self.conn.executemany(
            "INSERT INTO temp._gc_candidates (id, type, eff_hl, always_alive, within_hl) VALUES (?, ?, ?, ?, ?);",
            to_stage,
        )

        # 3. Mark-and-sweep via cycle-safe SQLite WITH RECURSIVE
        expired_rows = self.conn.execute(
            """
            WITH RECURSIVE
            schema_ret(src_type, relation, tgt_type, retention) AS (
                SELECT DISTINCT ns.name, e.relation, nt.name,
                       json_extract(e.properties, '$.retention')
                FROM edges e
                JOIN nodes ns ON ns.id = e.source_id AND ns.type = 'NodeType'
                JOIN nodes nt ON nt.id = e.target_id AND nt.type = 'NodeType'
                WHERE json_extract(e.properties, '$.retention') IS NOT NULL
            ),
            resolved_edges(source_id, target_id, ret) AS (
                SELECT e.source_id, e.target_id,
                       COALESCE(json_extract(e.properties, '$.retention'), sr.retention, 'independent')
                FROM edges e
                JOIN temp._gc_candidates ns ON ns.id = e.source_id
                JOIN temp._gc_candidates nt ON nt.id = e.target_id
                LEFT JOIN schema_ret sr
                  ON sr.src_type = ns.type AND sr.relation = e.relation AND sr.tgt_type = nt.type
                WHERE COALESCE(json_extract(e.properties, '$.retention'), sr.retention, 'independent') <> 'independent'
            ),
            owned_ids(id) AS (
                SELECT source_id FROM resolved_edges WHERE ret = 'owned_by_target'
                UNION
                SELECT target_id FROM resolved_edges WHERE ret = 'owned_by_source'
            ),
            keep_alive(keeper_id, kept_id) AS (
                SELECT source_id, target_id FROM resolved_edges
                WHERE ret IN ('pin_target', 'owned_by_source', 'co_expire')
                UNION ALL
                SELECT target_id, source_id FROM resolved_edges
                WHERE ret IN ('pin_source', 'owned_by_target', 'co_expire')
            ),
            alive(id) AS (
                SELECT id FROM temp._gc_candidates
                WHERE always_alive = 1
                   OR (within_hl = 1 AND id NOT IN (SELECT id FROM owned_ids))
                UNION
                SELECT k.kept_id
                FROM alive a
                JOIN keep_alive k ON k.keeper_id = a.id
            )
            SELECT id, type, eff_hl
            FROM temp._gc_candidates
            WHERE id NOT IN (SELECT id FROM alive);
            """
        ).fetchall()

        self.conn.execute("DROP TABLE IF EXISTS temp._gc_candidates;")

        by_type: Dict[str, List[Tuple[str, int]]] = {}
        all_target_ids: List[str] = []
        for r in expired_rows:
            nty = r["type"]
            if allowed_types is not None and nty not in allowed_types:
                continue
            by_type.setdefault(nty, []).append((r["id"], int(r["eff_hl"])))
            all_target_ids.append(r["id"])

        total_nodes = len(all_target_ids)
        total_edges = 0
        details: Dict[str, Any] = {}

        if all_target_ids:
            # Compute distinct incident edge count across the sweep set
            seen_edge_ids: Set[int] = set()
            for start in range(0, len(all_target_ids), batch_size):
                chunk = all_target_ids[start:start + batch_size]
                ph = ",".join("?" for _ in chunk)
                erows = self.conn.execute(
                    f"SELECT id FROM edges WHERE source_id IN ({ph}) OR target_id IN ({ph});",
                    chunk + chunk,
                ).fetchall()
                for er in erows:
                    seen_edge_ids.add(er["id"])
            total_edges = len(seen_edge_ids)

        for t_name, items in sorted(by_type.items()):
            cfg = type_configs.get(t_name)
            hl = cfg["half_life"] if (cfg and cfg["half_life"] is not None) else items[0][1]
            dfs = cfg["date_fields"] if cfg else ["created_at"]
            cutoff = now - int(n * hl)
            ids_for_type = [x[0] for x in items]

            type_edges: Set[int] = set()
            for start in range(0, len(ids_for_type), batch_size):
                chunk = ids_for_type[start:start + batch_size]
                ph = ",".join("?" for _ in chunk)
                erows = self.conn.execute(
                    f"SELECT id FROM edges WHERE source_id IN ({ph}) OR target_id IN ({ph});",
                    chunk + chunk,
                ).fetchall()
                for er in erows:
                    type_edges.add(er["id"])

            if dry_run:
                details[t_name] = {
                    "half_life": hl,
                    "date_fields": dfs,
                    "cutoff_timestamp": cutoff,
                    "nodes_to_delete": len(ids_for_type),
                    "edges_to_delete": len(type_edges),
                }
            else:
                for start in range(0, len(ids_for_type), batch_size):
                    chunk = ids_for_type[start:start + batch_size]
                    ph = ",".join("?" for _ in chunk)
                    self.conn.execute(f"DELETE FROM nodes WHERE id IN ({ph});", chunk)
                    self.conn.commit()
                details[t_name] = {
                    "half_life": hl,
                    "date_fields": dfs,
                    "cutoff_timestamp": cutoff,
                    "nodes_deleted": len(ids_for_type),
                    "edges_deleted": len(type_edges),
                }

        return {
            "n": n,
            "dry_run": dry_run,
            "current_time": now,
            "total_nodes_deleted": total_nodes,
            "total_edges_deleted": total_edges,
            "details": details,
        }

    def close(self):
        if getattr(self, "_rust_store", None) is not None:
            try:
                self._rust_store.close()
            except Exception:
                pass
            self._rust_store = None
        self.conn.close()
