"""
Test suite for GraphEngine and SQLite Property Graph.
"""

import os
import unittest
from graph_engine import GraphEngine

TEST_DB = "test_graph.db"


class TestGraphEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.path.exists(TEST_DB):
            os.remove(TEST_DB)
        cls.engine = GraphEngine(TEST_DB)
        cls.engine.init_schema()
        cls.engine.load_bootstrap_ontology()

    @classmethod
    def tearDownClass(cls):
        cls.engine.close()
        if os.path.exists(TEST_DB):
            os.remove(TEST_DB)

    def test_01_bootstrap_loaded(self):
        vocab = self.engine.get_schema_vocabulary()
        self.assertIn("Type", vocab["node_types"])
        self.assertIn("NodeType", vocab["node_types"])
        self.assertIn("RelationType", vocab["node_types"])
        self.assertIn("DerivedRelation", vocab["node_types"])

        # Check that seed NodeTypes are present
        rows = self.engine.conn.execute("SELECT name FROM nodes WHERE type = 'NodeType';").fetchall()
        seed_names = [r["name"] for r in rows]
        self.assertIn("Person", seed_names)
        self.assertIn("Organization", seed_names)
        self.assertIn("Place", seed_names)
        self.assertIn("Event", seed_names)
        self.assertIn("ChatSession", seed_names)

        # Check registered relations
        registered = self.engine.get_registered_relations()
        self.assertIn("member_of", registered)
        self.assertIn("lives_at", registered)
        self.assertIn("participant", registered)
        self.assertIn("spouse_of", registered)
        self.assertIn("sibling_of", registered)

        # Check canonical schema type-to-type edges
        schema_edges = self.engine.conn.execute(
            "SELECT source_id, target_id, relation FROM edges WHERE source_id LIKE 'node_%' AND target_id LIKE 'node_%';"
        ).fetchall()
        schema_tuples = [(r["source_id"], r["relation"], r["target_id"]) for r in schema_edges]
        self.assertIn(("node_person", "member_of", "node_organization"), schema_tuples)
        self.assertIn(("node_person", "lives_at", "node_place"), schema_tuples)
        self.assertIn(("node_event", "located_at", "node_place"), schema_tuples)
        self.assertIn(("node_event", "participant", "node_person"), schema_tuples)

    def test_02_insert_and_fts_search(self):
        self.engine.upsert_node(
            "person_serena", "Person", "Serena Weiss",
            {"gender": "female", "birthday": "2012-05-14", "role": "student"}
        )
        self.engine.upsert_node(
            "org_spikers", "Organization", "Spikers U14 Volleyball Club",
            {"sport": "volleyball", "season": "Fall 2026"}
        )
        self.engine.upsert_node(
            "person_coach_dave", "Person", "Coach Dave",
            {"phone": "555-0199", "role": "Head Coach"}
        )
        self.engine.upsert_node(
            "event_volleyball_practice", "Event", "Volleyball Practice",
            {"recurring_schedule": "Tuesdays 17:00 - 18:30, Saturdays 10:00 - 11:30"}
        )
        self.engine.upsert_node(
            "place_gym", "Place", "High School Gym",
            {"address": "100 Main St"}
        )

        # Edges
        self.engine.upsert_edge("person_serena", "org_spikers", "member_of", {"jersey": 12})
        self.engine.upsert_edge("person_coach_dave", "org_spikers", "manages", {"title": "Head Coach"})
        self.engine.upsert_edge("org_spikers", "event_volleyball_practice", "occurs_at", {})
        self.engine.upsert_edge("event_volleyball_practice", "place_gym", "located_at", {})

        # Test FTS5 Search
        hits = self.engine.search_fts("Serena volleyball")
        self.assertTrue(len(hits) >= 1)
        found_names = [h["name"] for h in hits]
        self.assertIn("Serena Weiss", found_names)

    def test_03_spreading_activation(self):
        results = self.engine.spreading_activation(
            anchor_ids=["person_serena"],
            max_depth=3,
            decay=0.5,
            energy_cutoff=0.1
        )
        self.assertTrue(len(results) > 0)
        found_ids = [r["id"] for r in results]
        self.assertIn("person_serena", found_ids)
        self.assertIn("org_spikers", found_ids)
        self.assertIn("person_coach_dave", found_ids)
        self.assertIn("event_volleyball_practice", found_ids)

    def test_04_cypher_macro_expansion(self):
        q1 = "MATCH (s)-[:daughter_of]->(p) WHERE p.name = 'Jeff' RETURN s.name"
        exp1 = self.engine.expand_cypher_macros(q1)
        self.assertIn("[:child_of]", exp1)
        self.assertIn("gender: 'female'", exp1)

        q2 = "MATCH (c)-[:coach_of]->(s) WHERE s.name = 'Serena' RETURN c.name"
        exp2 = self.engine.expand_cypher_macros(q2)
        self.assertIn("[:manages]", exp2)
        self.assertIn("[:member_of]", exp2)

    def test_05_chat_session_composite_node(self):
        self.engine.upsert_node(
            "chat_session_001", "ChatSession", "Carpool Coordination",
            {
                "channel": "WhatsApp",
                "messages": [
                    {"time": "14:02", "sender": "Coach Dave", "text": "Practice is at 16:30 today"},
                    {"time": "14:04", "sender": "Jeff", "text": "I will drop Serena off"}
                ],
                "summary": "Practice moved to 16:30 today."
            }
        )
        self.engine.upsert_edge("chat_session_001", "person_coach_dave", "references")
        self.engine.upsert_edge("chat_session_001", "person_serena", "references")

        hits = self.engine.search_fts("Carpool 16:30")
        self.assertTrue(len(hits) >= 1)
        self.assertEqual(hits[0]["id"], "chat_session_001")

    def test_06_delete_node_and_edge(self):
        self.engine.upsert_node("temp_node", "Concept", "Temporary", {})
        self.engine.upsert_edge("person_serena", "temp_node", "references")
        
        self.assertTrue(len(self.engine.search_fts("Temporary")) >= 1)
        
        self.engine.delete_edge("person_serena", "temp_node", "references")
        rows = self.engine.conn.execute("SELECT * FROM edges WHERE source_id = 'person_serena' AND target_id = 'temp_node';").fetchall()
        self.assertEqual(len(rows), 0)
        
        self.engine.delete_node("temp_node")
        rows = self.engine.conn.execute("SELECT * FROM nodes WHERE id = 'temp_node';").fetchall()
        self.assertEqual(len(rows), 0)

    def test_07_format_string_and_auto_id(self):
        # 1. Person with first_name and last_name (no ID, no explicit name passed)
        auto_id = self.engine.upsert_node(
            node_type="Person",
            properties={"first_name": "Maya", "last_name": "Lin", "jersey": 7}
        )
        self.assertTrue(auto_id.startswith("person_"))
        
        row = self.engine.conn.execute("SELECT * FROM nodes WHERE id = ?;", (auto_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Maya Lin")
        
        # 2. Event with title format string
        event_id = self.engine.upsert_node(
            node_type="Event",
            properties={"title": "Championship Finals"}
        )
        self.assertTrue(event_id.startswith("event_"))
        row_ev = self.engine.conn.execute("SELECT * FROM nodes WHERE id = ?;", (event_id,)).fetchone()
        self.assertEqual(row_ev["name"], "Championship Finals")

        # 3. Fallback when format_string fields missing
        concept_id = self.engine.upsert_node(
            node_type="Concept",
            properties={"name": "Fallback Name"}
        )
        self.assertTrue(concept_id.startswith("concept_"))
        row_c = self.engine.conn.execute("SELECT * FROM nodes WHERE id = ?;", (concept_id,)).fetchone()
        self.assertEqual(row_c["name"], "Fallback Name")

    def test_08_symmetric_and_sibling_macro(self):
        # Sibling macro expansion
        q = "MATCH (s)-[:sibling_of]->(t) WHERE s.name = 'Serena' RETURN t.name"
        expanded = self.engine.expand_cypher_macros(q)
        self.assertIn("[:child_of]", expanded)
        self.assertIn("_gen_parent", expanded)

        # Symmetry check
        self.assertTrue(self.engine.is_symmetric_relation("spouse_of"))
        self.assertTrue(self.engine.is_symmetric_relation("sibling_of"))
        self.assertFalse(self.engine.is_symmetric_relation("child_of"))

    def test_09_relation_registration(self):
        self.assertFalse(self.engine.is_registered_relation("carpools_with"))
        rel_id = self.engine.register_relation_type("carpools_with", {"description": "Rideshare partner"})
        self.assertTrue(self.engine.is_registered_relation("carpools_with"))
        self.assertTrue(rel_id.startswith("rel_"))

    def test_10_modular_json_datasets_and_loaders(self):
        # Test loading sample datasets into a fresh in-memory / temp database
        temp_db = "temp_modular_test.db"
        if os.path.exists(temp_db):
            os.remove(temp_db)
        
        temp_engine = GraphEngine(temp_db, auto_init=True)
        # Verify schema was auto-loaded from schemas/
        self.assertTrue(temp_engine.is_registered_relation("member_of"))
        self.assertTrue(temp_engine.is_registered_relation("spouse_of"))
        
        # Load sample datasets from datasets/
        res = temp_engine.load_sample_data()
        self.assertTrue(res["nodes"] >= 15)
        self.assertTrue(res["edges"] >= 15)

        # Check nodes from family.json, athletics.json, daily_log.json
        p_row = temp_engine.conn.execute("SELECT name FROM nodes WHERE id = 'person_serena';").fetchone()
        self.assertIsNotNone(p_row)
        self.assertEqual(p_row["name"], "Serena Weiss")

        org_row = temp_engine.conn.execute("SELECT name FROM nodes WHERE id = 'org_spikers';").fetchone()
        self.assertIsNotNone(org_row)
        self.assertEqual(org_row["name"], "Spikers U14 Volleyball")

        doc_row = temp_engine.conn.execute("SELECT name FROM nodes WHERE id = 'doc_forecast';").fetchone()
        self.assertIsNotNone(doc_row)
        self.assertEqual(doc_row["name"], "Today Weather Forecast")

        temp_engine.close()
        if os.path.exists(temp_db):
            os.remove(temp_db)

    def test_11_value_types_and_has_field_schema(self):
        vocab = self.engine.get_schema_vocabulary()
        self.assertIn("TimeRange", vocab["value_types"])
        self.assertIn("GeoPoint", vocab["value_types"])
        self.assertIn("Money", vocab["value_types"])
        self.assertIn("String", vocab["value_types"])
        self.assertIn("DateTime", vocab["value_types"])
        self.assertIn("has_field", vocab["edge_relations"])

        # Check declared fields on Event
        event_fields = self.engine.get_type_fields("Event")
        event_field_names = [f["name"] for f in event_fields]
        self.assertIn("title", event_field_names)
        self.assertIn("time_range", event_field_names)
        self.assertIn("ticket_price", event_field_names)

        # Check declared subfields on TimeRange
        tr_fields = self.engine.get_type_fields("TimeRange")
        tr_field_names = [f["name"] for f in tr_fields]
        self.assertIn("start", tr_field_names)
        self.assertIn("end", tr_field_names)

        # Check declared fields on Person
        person_fields = self.engine.get_type_fields("Person")
        person_field_names = [f["name"] for f in person_fields]
        self.assertIn("first_name", person_field_names)
        self.assertIn("last_name", person_field_names)
        self.assertIn("birthday", person_field_names)

        # Test composite value label formatting
        label = self.engine.format_node_label(
            "Event",
            {"title": "Soccer Championship", "time_range": {"start": "15:00", "end": "16:30"}}
        )
        self.assertEqual(label, "Soccer Championship")

        # Test value types helper
        composites = self.engine.get_value_types(include_primitives=False)
        composite_names = [c["name"] for c in composites]
        self.assertIn("TimeRange", composite_names)
        self.assertIn("GeoPoint", composite_names)
        self.assertIn("Money", composite_names)
        self.assertNotIn("String", composite_names)

    def test_12_generic_types_and_parameterization(self):
        vocab = self.engine.get_schema_vocabulary()
        # Generic constructors
        self.assertIn("List", vocab["value_types"])
        self.assertIn("Set", vocab["value_types"])
        self.assertIn("Map", vocab["value_types"])

        # Parameterized types
        self.assertIn("List<Message>", vocab["value_types"])
        self.assertIn("List<String>", vocab["value_types"])
        self.assertIn("Message", vocab["value_types"])

        # Generic relations
        self.assertIn("type_param", vocab["edge_relations"])
        self.assertIn("instance_of_generic", vocab["edge_relations"])

        # Introspect List<Message>
        info = self.engine.get_generic_type_info("List<Message>")
        self.assertIsNotNone(info)
        self.assertEqual(info["generic_base"], "List")
        self.assertEqual(len(info["params"]), 1)
        self.assertEqual(info["params"][0]["param"], "Item")
        self.assertEqual(info["params"][0]["target_name"], "Message")

        # Check ChatSession declared fields
        cs_fields = self.engine.get_type_fields("ChatSession")
        cs_field_types = {f["name"]: f["type"] for f in cs_fields}
        self.assertIn("messages", cs_field_types)
        self.assertEqual(cs_field_types["messages"], "List<Message>")

        # Check subfields on Message ValueType
        msg_fields = self.engine.get_type_fields("Message")
        msg_field_names = [f["name"] for f in msg_fields]
        self.assertIn("sender", msg_field_names)
        self.assertIn("text", msg_field_names)
        self.assertIn("time", msg_field_names)


if __name__ == "__main__":
    unittest.main()
