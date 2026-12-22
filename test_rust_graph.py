#!/usr/bin/env python3
"""Integration tests for the Rust `graph_store` backend via `rust_graph.py`."""

import os
import tempfile
import unittest

from rust_graph import RustGraphError, RustGraphStore, migrate_legacy_db


class TestRustGraphStore(unittest.TestCase):
    def test_01_append_only_cypher_fts_and_activation(self):
        with RustGraphStore(":memory:") as gs:
            self.assertFalse(gs.is_legacy)
            gs.create_stream("family", "11" * 32, kind="stream", encrypted=False)

            # Metamodel: NodeType, RelationType (with inverse), DerivedRelation
            gs.append_node_upsert("family", "type_person", "NodeType", "Person", {}, 1)
            gs.append_node_upsert(
                "family", "rel_child", "RelationType", "child_of", {"inverse": "parent_of"}, 2
            )
            gs.append_node_upsert(
                "family",
                "mac_daughter",
                "DerivedRelation",
                "daughter_of",
                {"pattern": "(:Person {gender: 'female'})-[:child_of]->(:Person)"},
                3,
            )

            # Data + update + tombstone
            gs.append_node_upsert(
                "family", "p_john", "Person", "John", {"gender": "male", "city": "Denver"}, 10
            )
            gs.append_node_upsert(
                "family", "p_john", "Person", "John", {"gender": "male", "city": "Boulder"}, 11
            )
            gs.append_node_upsert(
                "family", "p_serena", "Person", "Serena", {"gender": "female"}, 12
            )
            gs.append_node_upsert(
                "family", "p_ghost", "Person", "Ghost", {"gender": "female"}, 13
            )
            gs.append_edge_upsert("family", "p_serena", "child_of", "p_john", {}, timestamp=14)
            gs.append_edge_upsert("family", "p_ghost", "child_of", "p_john", {}, timestamp=15)
            gs.append_node_tombstone("family", "p_ghost", 16)

            # Macro expansion + tombstone exclusion
            res = gs.execute_cypher(
                "MATCH (d)-[:daughter_of]->(p) WHERE p.name = $name RETURN d.name AS name",
                params={"name": "John"},
            )
            self.assertEqual(res["rows"], [{"name": "Serena"}])

            # Inverse relation resolution
            inv = gs.execute_cypher(
                "MATCH (p:Person {name: 'John'})-[:parent_of]->(c:Person) RETURN c.name AS name"
            )
            self.assertEqual(inv["rows"], [{"name": "Serena"}])

            # FTS5 excludes superseded ("Denver") and tombstoned ("Ghost")
            self.assertEqual([r["id"] for r in gs.search_fts("Boulder")], ["p_john"])
            self.assertEqual(gs.search_fts("Denver"), [])
            self.assertEqual(gs.search_fts("Ghost"), [])

            # Spreading activation
            act = gs.spreading_activation(["p_serena"], max_depth=2, limit=5)
            ids = {r["id"] for r in act}
            self.assertIn("p_john", ids)
            self.assertIn("type_person", ids)
            self.assertNotIn("p_ghost", ids)

    def test_02_variable_length_path_depth(self):
        with RustGraphStore(":memory:") as gs:
            gs.create_stream("fs", "22" * 32)
            gs.append_node_upsert("fs", "r", "Folder", "root", {}, 1)
            gs.append_node_upsert("fs", "d", "Folder", "docs", {}, 2)
            gs.append_node_upsert("fs", "f", "File", "spec.md", {}, 3)
            gs.append_edge_upsert("fs", "d", "part_of", "r", {}, timestamp=4)
            gs.append_edge_upsert("fs", "f", "part_of", "d", {}, timestamp=5)

            res = gs.execute_cypher(
                "MATCH (f:File {name: 'spec.md'})-[e:part_of*1..4]->(anc:Folder) "
                "RETURN anc.name AS folder, e.depth AS hops ORDER BY e.depth ASC"
            )
            self.assertEqual(
                res["rows"],
                [{"folder": "docs", "hops": 1}, {"folder": "root", "hops": 2}],
            )

    def test_03_graph_engine_delegates_to_rust_on_file_db(self):
        from graph_engine import GraphEngine

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "delegate_test.db")
            eng = GraphEngine(db_path=db_path, auto_init=True)
            eng.upsert_node("p_a", "Person", "Alice", {"role": "engineer"})
            eng.upsert_node("p_b", "Person", "Bob", {"role": "designer"})
            eng.upsert_edge("p_a", "p_b", "references", {})

            # Verify Rust backend is active
            rust_store = eng._get_rust_store()
            self.assertIsNotNone(rust_store)
            self.assertTrue(rust_store.is_legacy)

            res = eng.execute_cypher(
                "MATCH (a:Person)-[:references]->(b:Person) RETURN a.name AS a, b.name AS b"
            )
            self.assertIn({"a": "Alice", "b": "Bob"}, res.rows)

            act = eng.spreading_activation(["p_a"], max_depth=2, limit=5)
            self.assertTrue(any(r["id"] == "p_b" for r in act))

            if eng._rust_store:
                eng._rust_store.close()
            eng.conn.close()

    def test_04_error_propagation(self):
        with RustGraphStore(":memory:") as gs:
            with self.assertRaises(RustGraphError):
                gs.execute_cypher("NOT A VALID CYPHER QUERY")

    def test_05_write_cypher_and_legacy_migration(self):
        from graph_engine import GraphEngine

        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = os.path.join(tmp, "legacy.db")
            append_only_path = os.path.join(tmp, "append_only.db")

            # 1. Populate a legacy DB via GraphEngine (including write Cypher through Rust!)
            eng = GraphEngine(db_path=legacy_path, auto_init=True)
            eng.execute_cypher(
                "CREATE (a:Person {id: 'p_alice', name: 'Alice', city: 'Denver'})"
                "-[:references]->(b:Person {id: 'p_bob', name: 'Bob'}) RETURN a.id"
            )
            eng.execute_cypher(
                "MATCH (a:Person {id: 'p_alice'}) SET a.city = 'Boulder' RETURN a.city"
            )
            if eng._rust_store:
                eng._rust_store.close()
            eng.conn.close()

            # 2. One-shot migrate legacy.db -> append_only.db (read-only on legacy.db)
            report = migrate_legacy_db(legacy_path, append_only_path)
            self.assertGreater(report["nodes_migrated"], 0)
            self.assertGreater(report["chunks_sealed"], 0)

            # 3. Verify migrated append-only DB works with Cypher, write Cypher, and chunk reconstruction
            with RustGraphStore(append_only_path) as gs:
                self.assertFalse(gs.is_legacy)
                res = gs.execute_cypher(
                    "MATCH (a:Person {id: 'p_alice'})-[:references]->(b:Person) "
                    "RETURN a.city AS city, b.name AS friend"
                )
                self.assertEqual(res["rows"], [{"city": "Boulder", "friend": "Bob"}])

                # Tombstone Bob via write Cypher in append-only mode
                gs.execute_cypher_write(
                    "MATCH (b:Person {id: 'p_bob'}) DETACH DELETE b",
                    stream_id="stream_local_manual_v1",
                )
                after = gs.execute_cypher("MATCH (b:Person {id: 'p_bob'}) RETURN b.id")
                self.assertEqual(after["rows"], [])

                # Chunk 0 reconstructed directly from SQLite still exists and verifies!
                chunk0 = gs.reconstruct_chunk("stream_local_manual_v1", 0)
                self.assertGreater(len(chunk0["wire_bytes"]), 0)
                self.assertEqual(chunk0["chunk_index"], 0)


if __name__ == "__main__":
    unittest.main()
