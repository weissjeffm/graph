#!/usr/bin/env python3
"""
Comprehensive Unit & Integration Tests for Graph Stream Synchronization.
Tests CRDT set-reconciliation, delta computation, LWW convergence,
cross-stream stub resolution, bundle export/import, and HTTP client/server sync.
"""

import http.server
import json
import os
import shutil
import socketserver
import tempfile
import threading
import time
import unittest

from sync import (
    StreamSyncClient,
    StreamSyncEngine,
    _compute_edge_hash,
    _compute_node_hash,
    _edge_key,
)


class TestStreamSyncEngine(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.src_db = os.path.join(self.test_dir, "src.db")
        self.tgt_db = os.path.join(self.test_dir, "tgt.db")

        # Load standard property graph schema into both test databases
        schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
        with open(schema_path, "r") as f:
            schema_sql = f.read()

        for p in (self.src_db, self.tgt_db):
            c = StreamSyncEngine(p).get_connection()
            c.executescript(schema_sql)
            c.close()

        self.src_engine = StreamSyncEngine(self.src_db)
        self.tgt_engine = StreamSyncEngine(self.tgt_db)

    def tearDown(self):
        self.src_engine.close()
        self.tgt_engine.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _seed_sample_stream(self, engine: StreamSyncEngine, stream_id: str = "stream_data_test_v1"):
        conn = engine.get_connection()
        with conn:
            # Stream node
            conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES (?, 'DataStream', 'Test Data Stream', ?, 1000, 1000);
            """, (stream_id, json.dumps({"stream_id": stream_id, "description": "Test stream"})))

            # Entity nodes
            conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('person_alice', 'Person', 'Alice', ?, 1000, 1000);
            """, (json.dumps({"stream_id": stream_id, "first_name": "Alice"}),))

            conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('person_bob', 'Person', 'Bob', ?, 1000, 1000);
            """, (json.dumps({"stream_id": stream_id, "first_name": "Bob"}),))

            # Edge between Alice and Bob
            conn.execute("""
                INSERT INTO edges (source_id, target_id, relation, properties, created_at)
                VALUES ('person_alice', 'person_bob', 'knows', ?, 1000);
            """, (json.dumps({"stream_id": stream_id}),))

    def test_list_streams_discovery(self):
        """Verifies discovery of registered streams and unpartitioned entity groups."""
        self._seed_sample_stream(self.src_engine, "stream_data_test_v1")
        streams = self.src_engine.list_streams()
        stream_ids = [s["stream_id"] for s in streams]
        self.assertIn("stream_data_test_v1", stream_ids)

        test_stream = next(s for s in streams if s["stream_id"] == "stream_data_test_v1")
        self.assertEqual(test_stream["node_count"], 3)  # stream node + Alice + Bob
        self.assertEqual(test_stream["edge_count"], 1)

    def test_stream_manifest_hash_determinism(self):
        """Verifies that identical stream contents produce identical cryptographic hashes."""
        self._seed_sample_stream(self.src_engine, "stream_data_test_v1")
        self._seed_sample_stream(self.tgt_engine, "stream_data_test_v1")

        src_man = self.src_engine.get_stream_manifest("stream_data_test_v1")
        tgt_man = self.tgt_engine.get_stream_manifest("stream_data_test_v1")

        self.assertEqual(src_man["stream_hash"], tgt_man["stream_hash"])
        self.assertEqual(src_man["node_count"], 3)
        self.assertEqual(src_man["edge_count"], 1)

    def test_stream_manifest_detects_mutation(self):
        """Verifies that modifying a node property alters the manifest hash."""
        self._seed_sample_stream(self.src_engine, "stream_data_test_v1")
        man_before = self.src_engine.get_stream_manifest("stream_data_test_v1")

        # Mutate Alice's title
        conn = self.src_engine.get_connection()
        conn.execute("""
            UPDATE nodes
            SET properties = '{"stream_id": "stream_data_test_v1", "first_name": "Alice", "role": "Engineer"}',
                updated_at = 2000
            WHERE id = 'person_alice';
        """)
        conn.commit()

        man_after = self.src_engine.get_stream_manifest("stream_data_test_v1")
        self.assertNotEqual(man_before["stream_hash"], man_after["stream_hash"])
        self.assertEqual(man_after["nodes"]["person_alice"]["u"], 2000)

    def test_compute_stream_delta_only_sends_diff(self):
        """Verifies that CRDT set difference transmits only missing or updated elements."""
        self._seed_sample_stream(self.src_engine, "stream_data_test_v1")
        self._seed_sample_stream(self.tgt_engine, "stream_data_test_v1")

        tgt_man = self.tgt_engine.get_stream_manifest("stream_data_test_v1")

        # When in sync, delta should contain 0 nodes and 0 edges
        delta_synced = self.src_engine.compute_stream_delta("stream_data_test_v1", target_manifest=tgt_man)
        self.assertEqual(len(delta_synced["nodes"]), 0)
        self.assertEqual(len(delta_synced["edges"]), 0)

        # Add Carol to source
        conn = self.src_engine.get_connection()
        conn.execute("""
            INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
            VALUES ('person_carol', 'Person', 'Carol', '{"stream_id": "stream_data_test_v1"}', 2000, 2000);
        """)
        conn.execute("""
            INSERT INTO edges (source_id, target_id, relation, properties, created_at)
            VALUES ('person_alice', 'person_carol', 'knows', '{"stream_id": "stream_data_test_v1"}', 2000);
        """)
        conn.commit()

        delta_diff = self.src_engine.compute_stream_delta("stream_data_test_v1", target_manifest=tgt_man)
        self.assertEqual(len(delta_diff["nodes"]), 1)
        self.assertEqual(delta_diff["nodes"][0]["id"], "person_carol")
        self.assertEqual(len(delta_diff["edges"]), 1)
        self.assertEqual(delta_diff["edges"][0]["target_id"], "person_carol")

    def test_cross_stream_stub_creation_and_overwrite(self):
        """
        Verifies that cross-stream edge references create stubs if target lacks endpoint,
        and that subsequent sync of the endpoint's owning stream cleanly overwrites the stub.
        """
        # Stream 1 has person_me
        conn = self.src_engine.get_connection()
        with conn:
            conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('stream_contacts', 'DataStream', 'Contacts', '{"stream_id": "stream_contacts"}', 100, 100);
            """)
            conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('person_me', 'Person', 'Jeff Weiss', '{"stream_id": "stream_contacts", "email": "me@jweiss.com"}', 100, 100);
            """)

            # Stream 2 (Calendar) has an event that references person_me across streams
            conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('stream_cal', 'DataStream', 'Calendar', '{"stream_id": "stream_cal"}', 100, 100);
            """)
            conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('event_dentist', 'CalendarEvent', 'Dentist', '{"stream_id": "stream_cal"}', 100, 100);
            """)
            conn.execute("""
                INSERT INTO edges (source_id, target_id, relation, properties, created_at)
                VALUES ('event_dentist', 'person_me', 'attendee', '{"stream_id": "stream_cal"}', 100);
            """)

        # Sync ONLY the calendar stream first (without contacts stream)
        res = self.src_engine.sync_to_database(self.tgt_engine, streams=["stream_cal"], resolve_dependencies=False)
        self.assertEqual(len(res["forward_sync"]), 1)
        cal_res = res["forward_sync"][0]
        self.assertEqual(cal_res["stubs_created"], 1)

        # Check target: person_me should exist as a stub
        tgt_conn = self.tgt_engine.get_connection()
        stub_node = tgt_conn.execute("SELECT * FROM nodes WHERE id = 'person_me';").fetchone()
        self.assertIsNotNone(stub_node)
        props = json.loads(stub_node["properties"])
        self.assertTrue(props.get("_is_stub"))

        # Now sync contacts stream: real person_me MUST overwrite the stub
        self.src_engine.sync_to_database(self.tgt_engine, streams=["stream_contacts"], resolve_dependencies=False)
        real_node = tgt_conn.execute("SELECT * FROM nodes WHERE id = 'person_me';").fetchone()
        real_props = json.loads(real_node["properties"])
        self.assertFalse(real_props.get("_is_stub", False))
        self.assertEqual(real_props["email"], "me@jweiss.com")

    def test_two_way_crdt_set_reconciliation(self):
        """Verifies bidirectional synchronization where source and target merge concurrently created records."""
        self._seed_sample_stream(self.src_engine, "stream_collab")
        self._seed_sample_stream(self.tgt_engine, "stream_collab")

        # Source adds person_charlie
        conn_s = self.src_engine.get_connection()
        conn_s.execute("""
            INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
            VALUES ('person_charlie', 'Person', 'Charlie', '{"stream_id": "stream_collab"}', 1500, 1500);
        """)
        conn_s.commit()

        # Target adds person_danielle
        conn_t = self.tgt_engine.get_connection()
        conn_t.execute("""
            INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
            VALUES ('person_danielle', 'Person', 'Danielle', '{"stream_id": "stream_collab"}', 1600, 1600);
        """)
        conn_t.commit()

        # Run two-way sync
        res = self.src_engine.sync_to_database(self.tgt_engine, streams=["stream_collab"], two_way=True)
        self.assertEqual(len(res["forward_sync"]), 1)
        self.assertEqual(len(res["reverse_sync"]), 1)

        # Verify both databases converge to identical state with 5 nodes
        m_s = self.src_engine.get_stream_manifest("stream_collab")
        m_t = self.tgt_engine.get_stream_manifest("stream_collab")

        self.assertEqual(m_s["node_count"], 5)  # stream_collab + Alice + Bob + Charlie + Danielle
        self.assertEqual(m_t["node_count"], 5)
        self.assertEqual(m_s["stream_hash"], m_t["stream_hash"])

    def test_export_and_import_compressed_bundle(self):
        """Verifies packaging streams into compressed bundles and importing them into fresh graphs."""
        self._seed_sample_stream(self.src_engine, "stream_bundle_test")
        bundle_bytes = self.src_engine.export_bundle(streams=["stream_bundle_test"], compress=True)
        self.assertIsInstance(bundle_bytes, bytes)
        self.assertTrue(len(bundle_bytes) > 0)

        # Import into fresh database
        import_res = self.tgt_engine.import_bundle(bundle_bytes)
        self.assertEqual(len(import_res), 1)
        self.assertEqual(import_res[0]["status"], "ok")

        # Manifest hashes must match
        src_man = self.src_engine.get_stream_manifest("stream_bundle_test")
        tgt_man = self.tgt_engine.get_stream_manifest("stream_bundle_test")
        self.assertEqual(src_man["stream_hash"], tgt_man["stream_hash"])

    def test_authenticated_stream_sync_and_verification(self):
        """Verifies end-to-end synchronization of a cryptographically signed stream and authenticity validation."""
        from graph_engine import GraphEngine
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from cryptography.hazmat.primitives import serialization

        # 1. Author (Alice) creates signed stream on source database
        g_src = GraphEngine(self.src_db, auto_init=False)
        sid = "stream:alice_authenticated_sync"
        alice_ident_id = g_src.get_or_create_identity(sid, kind="stream")

        n1 = g_src.upsert_node(node_id="person_alice_sync", node_type="Person", name="Alice Sync", properties={"team": "Core"}, identity_id=alice_ident_id)
        n2 = g_src.upsert_node(node_id="person_bob_sync", node_type="Person", name="Bob Sync", properties={"team": "Core"}, identity_id=alice_ident_id)
        g_src.upsert_edge(n1, n2, "reports_to", properties={"role": "Lead"}, identity_id=alice_ident_id)

        priv_key = ed25519.Ed25519PrivateKey.generate()
        priv_hex = priv_key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ).hex()

        sign_res = g_src.sign_identity_state(alice_ident_id, priv_hex)
        self.assertEqual(sign_res["version"], 1)
        src_ver = g_src.verify_identity_authenticity(alice_ident_id)
        self.assertTrue(src_ver["valid"])
        g_src.close()

        # 2. Sync to target database (e.g. downloaded by third party or intermediate relay)
        sync_res = self.src_engine.sync_to_database(self.tgt_engine, streams=[sid])
        self.assertEqual(len(sync_res["forward_sync"]), 1)

        # 3. Target verifies authenticity against Alice's public key
        tgt_ver = self.tgt_engine.verify_stream_authenticity(sid)
        self.assertTrue(tgt_ver["valid"], f"Target verification failed: {tgt_ver}")
        self.assertEqual(tgt_ver["root_hash"], sign_res["root_hash"])
        self.assertEqual(tgt_ver["pubkey"], sign_res["pubkey"])

        # 4. Tamper test on target (intermediate party modifies data)
        tgt_conn = self.tgt_engine.get_connection()
        with tgt_conn:
            tgt_conn.execute("UPDATE nodes SET name = 'Attacker' WHERE id = 'person_alice_sync';")

        tamper_ver = self.tgt_engine.verify_stream_authenticity(sid)
        self.assertFalse(tamper_ver["valid"], "Tampered data on target must fail authenticity check")
        self.assertIn("Live graph data does not match", tamper_ver["reason"])


class TestHTTPServerStreamSync(unittest.TestCase):
    """Integration test verifying HTTP push, pull, and sync using an in-process server."""

    @classmethod
    def setUpClass(cls):
        cls.test_dir = tempfile.mkdtemp()
        cls.server_db = os.path.join(cls.test_dir, "server.db")
        cls.client_db = os.path.join(cls.test_dir, "client.db")

        schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
        with open(schema_path, "r") as f:
            schema_sql = f.read()

        for p in (cls.server_db, cls.client_db):
            c = StreamSyncEngine(p).get_connection()
            c.executescript(schema_sql)
            c.close()

        # Seed data on server
        srv_conn = StreamSyncEngine(cls.server_db).get_connection()
        with srv_conn:
            srv_conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('stream_srv_data', 'DataStream', 'Server Stream', '{"stream_id": "stream_srv_data"}', 100, 100);
            """)
            srv_conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('srv_node_1', 'Document', 'Server Doc', '{"stream_id": "stream_srv_data"}', 100, 100);
            """)

        # Launch HTTP server on ephemeral port (port 0)
        from server import GraphServerHandler, DB_PATH
        import server
        server.DB_PATH = cls.server_db

        cls.httpd = socketserver.TCPServer(("127.0.0.1", 0), GraphServerHandler)
        cls.port = cls.httpd.server_address[1]
        cls.server_url = f"http://127.0.0.1:{cls.port}"

        cls.server_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.test_dir, ignore_errors=True)

    def test_http_pull_streams_from_server(self):
        """Client pulls stream from remote HTTP server."""
        client_engine = StreamSyncEngine(self.client_db)
        client = StreamSyncClient(self.server_url, client_engine)

        remote_streams = client.list_remote_streams()
        remote_ids = [s["stream_id"] for s in remote_streams]
        self.assertIn("stream_srv_data", remote_ids)

        pull_res = client.pull(streams=["stream_srv_data"])
        self.assertEqual(len(pull_res), 1)
        self.assertEqual(pull_res[0]["status"], "ok")

        # Verify client database received server data
        c_man = client_engine.get_stream_manifest("stream_srv_data")
        s_man = StreamSyncEngine(self.server_db).get_stream_manifest("stream_srv_data")
        self.assertEqual(c_man["stream_hash"], s_man["stream_hash"])
        self.assertEqual(c_man["node_count"], 2)

    def test_http_push_streams_to_server(self):
        """Client pushes locally created stream to remote HTTP server."""
        client_engine = StreamSyncEngine(self.client_db)
        c_conn = client_engine.get_connection()
        with c_conn:
            c_conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('stream_client_data', 'DataStream', 'Client Stream', '{"stream_id": "stream_client_data"}', 200, 200);
            """)
            c_conn.execute("""
                INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
                VALUES ('client_node_1', 'Event', 'Client Event', '{"stream_id": "stream_client_data"}', 200, 200);
            """)

        client = StreamSyncClient(self.server_url, client_engine)
        push_res = client.push(streams=["stream_client_data"])
        self.assertEqual(len(push_res), 1)
        self.assertEqual(push_res[0]["status"], "ok")

        # Verify server database received client data
        s_man = StreamSyncEngine(self.server_db).get_stream_manifest("stream_client_data")
        c_man = client_engine.get_stream_manifest("stream_client_data")
        self.assertEqual(s_man["stream_hash"], c_man["stream_hash"])
        self.assertEqual(s_man["node_count"], 2)


if __name__ == "__main__":
    unittest.main()
