"""
Zero-dependency Python wrapper for the Rust `graph_store` shared library (`libgraph_store.so`).

Uses `ctypes` over the C-ABI defined in `graph_store/src/ffi.rs`, so it works cleanly on
any Python 3.x version (including Python 3.14) without PyO3/ABI coupling.
"""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional


class RustGraphError(RuntimeError):
    """Error raised when an FFI call into `libgraph_store` returns an error."""


def _find_library_path() -> Path:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "graph_store" / "target" / "release" / "libgraph_store.so",
        here / "graph_store" / "target" / "debug" / "libgraph_store.so",
    ]
    env_path = os.environ.get("GRAPH_STORE_LIB")
    if env_path:
        candidates.insert(0, Path(env_path))
    for path in candidates:
        if path.exists():
            return path
    raise FileNotFoundError(
        "libgraph_store.so not found. Build it with: "
        "`cd graph_store && cargo build --release`"
    )


_LIB: Optional[ctypes.CDLL] = None


def _get_lib() -> ctypes.CDLL:
    global _LIB
    if _LIB is not None:
        return _LIB

    lib = ctypes.CDLL(str(_find_library_path()))

    c_str = ctypes.c_char_p
    c_void_p = ctypes.c_void_p
    c_int = ctypes.c_int
    c_int64 = ctypes.c_int64
    c_uint64 = ctypes.c_uint64
    # Return raw pointer as c_void_p so we can pass it back to gs_free_string without leak
    c_owned_str = ctypes.c_void_p

    lib.gs_free_string.argtypes = [c_void_p]
    lib.gs_free_string.restype = None

    lib.gs_open.argtypes = [c_str]
    lib.gs_open.restype = c_void_p

    lib.gs_close.argtypes = [c_void_p]
    lib.gs_close.restype = None

    lib.gs_is_legacy.argtypes = [c_void_p]
    lib.gs_is_legacy.restype = c_int

    lib.gs_create_stream.argtypes = [c_void_p, c_str, c_str, c_str, c_int]
    lib.gs_create_stream.restype = c_owned_str

    lib.gs_append_node_upsert.argtypes = [c_void_p, c_str, c_str, c_str, c_str, c_str, c_int64]
    lib.gs_append_node_upsert.restype = c_owned_str

    lib.gs_append_node_tombstone.argtypes = [c_void_p, c_str, c_str, c_int64]
    lib.gs_append_node_tombstone.restype = c_owned_str

    lib.gs_append_edge_upsert.argtypes = [c_void_p, c_str, c_str, c_str, c_str, c_str, c_str, c_int64]
    lib.gs_append_edge_upsert.restype = c_owned_str

    lib.gs_append_edge_tombstone.argtypes = [c_void_p, c_str, c_str, c_str, c_str, c_str, c_int64]
    lib.gs_append_edge_tombstone.restype = c_owned_str

    lib.gs_seal_chunk.argtypes = [c_void_p, c_str, c_str, c_str, c_int64]
    lib.gs_seal_chunk.restype = c_owned_str

    lib.gs_reconstruct_chunk.argtypes = [c_void_p, c_str, c_uint64, c_str]
    lib.gs_reconstruct_chunk.restype = c_owned_str

    lib.gs_verify_and_accept_head.argtypes = [c_void_p, c_str, c_str]
    lib.gs_verify_and_accept_head.restype = c_owned_str

    lib.gs_ingest_verified_chunk.argtypes = [c_void_p, c_str, c_str]
    lib.gs_ingest_verified_chunk.restype = c_owned_str

    lib.gs_expand_macros.argtypes = [c_void_p, c_str]
    lib.gs_expand_macros.restype = c_owned_str

    lib.gs_compile_cypher.argtypes = [c_void_p, c_str, c_str]
    lib.gs_compile_cypher.restype = c_owned_str

    lib.gs_execute_cypher.argtypes = [c_void_p, c_str, c_str]
    lib.gs_execute_cypher.restype = c_owned_str

    lib.gs_spreading_activation.argtypes = [c_void_p, c_str, c_str]
    lib.gs_spreading_activation.restype = c_owned_str

    lib.gs_fts_search.argtypes = [c_void_p, c_str, c_int64]
    lib.gs_fts_search.restype = c_owned_str

    lib.gs_execute_cypher_write.argtypes = [c_void_p, c_str, c_str, c_str, c_int64]
    lib.gs_execute_cypher_write.restype = c_owned_str

    lib.gs_upsert_node.argtypes = [c_void_p, c_str, c_str, c_str, c_str, c_str, c_int64]
    lib.gs_upsert_node.restype = c_owned_str

    lib.gs_upsert_edge.argtypes = [c_void_p, c_str, c_str, c_str, c_str, c_str, c_int64]
    lib.gs_upsert_edge.restype = c_owned_str

    lib.gs_delete_node.argtypes = [c_void_p, c_str, c_str, c_int, c_int64]
    lib.gs_delete_node.restype = c_owned_str

    lib.gs_migrate_legacy_db.argtypes = [c_str, c_str, c_str]
    lib.gs_migrate_legacy_db.restype = c_owned_str

    _LIB = lib
    return lib


def _enc(s: Optional[str]) -> Optional[bytes]:
    if s is None:
        return None
    return s.encode("utf-8")


def _consume_json(lib: ctypes.CDLL, ptr: Optional[int]) -> Any:
    if not ptr:
        raise RustGraphError("null response pointer from libgraph_store")
    try:
        raw = ctypes.cast(ptr, ctypes.c_char_p).value
        if raw is None:
            raise RustGraphError("empty response from libgraph_store")
        envelope = json.loads(raw.decode("utf-8"))
    finally:
        lib.gs_free_string(ptr)

    if "error" in envelope:
        raise RustGraphError(envelope["error"])
    return envelope.get("ok")


class RustGraphStore:
    """Python facade backed by the Rust `graph_store` SQLite/Cypher/Stream engine."""

    def __init__(self, db_path: str = ":memory:"):
        self._lib = _get_lib()
        self._handle = self._lib.gs_open(_enc(db_path))
        if not self._handle:
            raise RustGraphError(f"failed to open graph database: {db_path}")
        self.db_path = db_path

    @property
    def is_legacy(self) -> bool:
        return bool(self._lib.gs_is_legacy(self._handle))

    def close(self) -> None:
        if getattr(self, "_handle", None):
            self._lib.gs_close(self._handle)
            self._handle = None

    def __enter__(self) -> "RustGraphStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    # --- Append-only Stream & Graph Mutations ---

    def create_stream(
        self, stream_id: str, pubkey_hex: str, kind: str = "stream", encrypted: bool = False
    ) -> int:
        res = _consume_json(
            self._lib,
            self._lib.gs_create_stream(
                self._handle, _enc(stream_id), _enc(pubkey_hex), _enc(kind), int(encrypted)
            ),
        )
        return int(res["identity_id"])

    def append_node_upsert(
        self,
        stream_id: str,
        node_id: str,
        node_type: str,
        name: str = "",
        properties: Optional[Dict[str, Any]] = None,
        timestamp: int = 0,
    ) -> int:
        props_json = json.dumps(properties or {})
        res = _consume_json(
            self._lib,
            self._lib.gs_append_node_upsert(
                self._handle,
                _enc(stream_id),
                _enc(node_id),
                _enc(node_type),
                _enc(name),
                _enc(props_json),
                int(timestamp),
            ),
        )
        return int(res["seq"])

    def append_node_tombstone(self, stream_id: str, node_id: str, timestamp: int = 0) -> int:
        res = _consume_json(
            self._lib,
            self._lib.gs_append_node_tombstone(
                self._handle, _enc(stream_id), _enc(node_id), int(timestamp)
            ),
        )
        return int(res["seq"])

    def append_edge_upsert(
        self,
        stream_id: str,
        source_id: str,
        relation: str,
        target_id: str,
        properties: Optional[Dict[str, Any]] = None,
        edge_id: Optional[str] = None,
        timestamp: int = 0,
    ) -> Dict[str, Any]:
        props_json = json.dumps(properties or {})
        return _consume_json(
            self._lib,
            self._lib.gs_append_edge_upsert(
                self._handle,
                _enc(stream_id),
                _enc(edge_id),
                _enc(source_id),
                _enc(relation),
                _enc(target_id),
                _enc(props_json),
                int(timestamp),
            ),
        )

    def append_edge_tombstone(
        self,
        stream_id: str,
        edge_id: str,
        source_id: str,
        relation: str,
        target_id: str,
        timestamp: int = 0,
    ) -> int:
        res = _consume_json(
            self._lib,
            self._lib.gs_append_edge_tombstone(
                self._handle,
                _enc(stream_id),
                _enc(edge_id),
                _enc(source_id),
                _enc(relation),
                _enc(target_id),
                int(timestamp),
            ),
        )
        return int(res["seq"])

    def seal_chunk(
        self,
        stream_id: str,
        signing_key_hex: str,
        stream_key_hex: Optional[str] = None,
        timestamp: int = 0,
    ) -> Optional[Dict[str, Any]]:
        return _consume_json(
            self._lib,
            self._lib.gs_seal_chunk(
                self._handle,
                _enc(stream_id),
                _enc(signing_key_hex),
                _enc(stream_key_hex),
                int(timestamp),
            ),
        )

    def reconstruct_chunk(
        self,
        stream_id: str,
        chunk_index: int,
        stream_key_hex: Optional[str] = None,
    ) -> Dict[str, Any]:
        return _consume_json(
            self._lib,
            self._lib.gs_reconstruct_chunk(
                self._handle, _enc(stream_id), int(chunk_index), _enc(stream_key_hex)
            ),
        )

    def verify_and_accept_head(
        self, head: Dict[str, Any], consistency_proof: Optional[List[List[int]]] = None
    ) -> bool:
        proof_json = json.dumps(consistency_proof) if consistency_proof is not None else None
        return bool(
            _consume_json(
                self._lib,
                self._lib.gs_verify_and_accept_head(
                    self._handle, _enc(json.dumps(head)), _enc(proof_json)
                ),
            )
        )

    def ingest_verified_chunk(
        self, chunk: Dict[str, Any], stream_key_hex: Optional[str] = None
    ) -> bool:
        return bool(
            _consume_json(
                self._lib,
                self._lib.gs_ingest_verified_chunk(
                    self._handle, _enc(json.dumps(chunk)), _enc(stream_key_hex)
                ),
            )
        )

    # --- Cypher, FTS5 & Spreading Activation (works on both append-only and legacy DBs) ---

    def expand_cypher_macros(self, cypher_query: str) -> str:
        return str(
            _consume_json(
                self._lib,
                self._lib.gs_expand_macros(self._handle, _enc(cypher_query)),
            )
        )

    def compile_cypher_to_sql(
        self, cypher_query: str, params: Optional[Dict[str, Any]] = None
    ) -> str:
        params_json = json.dumps(params) if params else None
        res = _consume_json(
            self._lib,
            self._lib.gs_compile_cypher(self._handle, _enc(cypher_query), _enc(params_json)),
        )
        return str(res["sql"])

    def execute_cypher(
        self, cypher_query: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        params_json = json.dumps(params) if params else None
        return _consume_json(
            self._lib,
            self._lib.gs_execute_cypher(self._handle, _enc(cypher_query), _enc(params_json)),
        )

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
        cfg = {
            "max_depth": max_depth,
            "decay": decay,
            "energy_cutoff": energy_cutoff,
            "limit": limit,
            "include_schema": include_schema,
            "schema_limit": schema_limit,
        }
        rows = _consume_json(
            self._lib,
            self._lib.gs_spreading_activation(
                self._handle, _enc(json.dumps(anchor_ids)), _enc(json.dumps(cfg))
            ),
        )
        # Normalize `node_type` -> `type` to match GraphEngine's existing dict shape
        for r in rows:
            if "node_type" in r and "type" not in r:
                r["type"] = r.pop("node_type")
        return rows

    def search_fts(self, query_text: str, limit: int = 5) -> List[Dict[str, Any]]:
        return _consume_json(
            self._lib,
            self._lib.gs_fts_search(self._handle, _enc(query_text), int(limit)),
        )

    def execute_cypher_write(
        self,
        cypher_query: str,
        params: Optional[Dict[str, Any]] = None,
        stream_id: Optional[str] = None,
        timestamp: int = 0,
    ) -> Dict[str, Any]:
        params_json = json.dumps(params) if params else None
        return _consume_json(
            self._lib,
            self._lib.gs_execute_cypher_write(
                self._handle,
                _enc(cypher_query),
                _enc(params_json),
                _enc(stream_id),
                int(timestamp),
            ),
        )

    def upsert_node(
        self,
        node_id: str,
        node_type: str,
        name: str = "",
        properties: Optional[Dict[str, Any]] = None,
        stream_id: Optional[str] = None,
        timestamp: int = 0,
    ) -> Dict[str, Any]:
        return _consume_json(
            self._lib,
            self._lib.gs_upsert_node(
                self._handle,
                _enc(stream_id),
                _enc(node_id),
                _enc(node_type),
                _enc(name),
                _enc(json.dumps(properties or {})),
                int(timestamp),
            ),
        )

    def upsert_edge(
        self,
        source_id: str,
        relation: str,
        target_id: str,
        properties: Optional[Dict[str, Any]] = None,
        stream_id: Optional[str] = None,
        timestamp: int = 0,
    ) -> Dict[str, Any]:
        return _consume_json(
            self._lib,
            self._lib.gs_upsert_edge(
                self._handle,
                _enc(stream_id),
                _enc(source_id),
                _enc(relation),
                _enc(target_id),
                _enc(json.dumps(properties or {})),
                int(timestamp),
            ),
        )

    def delete_node(
        self,
        node_id: str,
        detach: bool = True,
        stream_id: Optional[str] = None,
        timestamp: int = 0,
    ) -> bool:
        return bool(
            _consume_json(
                self._lib,
                self._lib.gs_delete_node(
                    self._handle,
                    _enc(stream_id),
                    _enc(node_id),
                    int(detach),
                    int(timestamp),
                ),
            )
        )


def migrate_legacy_db(
    src_path: str, dst_path: str, default_stream_id: str = "stream_local_manual_v1"
) -> Dict[str, Any]:
    """Converts a legacy `graph.db` into a new append-only, Merkle-verifiable DB without modifying `src_path`."""
    lib = _get_lib()
    return _consume_json(
        lib,
        lib.gs_migrate_legacy_db(_enc(src_path), _enc(dst_path), _enc(default_stream_id)),
    )
