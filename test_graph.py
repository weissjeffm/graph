"""
Test suite for GraphEngine and SQLite Property Graph.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import json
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

    def tearDown(self):
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app:
                for widget in list(app.topLevelWidgets()):
                    try:
                        widget.close()
                    except Exception:
                        pass
        except ImportError:
            pass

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
            "person_serena", "Person", "Serena Weiss", {"gender": "female", "birth_date": "2012-05-14"}
        )
        self.engine.upsert_node(
            "org_spikers", "Organization", "Spikers U14 Volleyball Club", {"sport": "volleyball", "season": "Fall 2026"}
        )
        self.engine.upsert_node("person_coach_dave", "Person", "Coach Dave", {"phone": "555-0199"})
        self.engine.upsert_node(
            "event_volleyball_practice",
            "Event",
            "Volleyball Practice",
            {"recurring_schedule": "Tuesdays 17:00 - 18:30, Saturdays 10:00 - 11:30"},
        )
        self.engine.upsert_node("place_gym", "Place", "High School Gym", {"address": "100 Main St"})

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
            anchor_ids=["person_serena"], max_depth=3, decay=0.5, energy_cutoff=0.1, limit=30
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
            "chat_session_001",
            "ChatSession",
            "Carpool Coordination",
            {
                "channel": "WhatsApp",
                "messages": [
                    {"time": "14:02", "sender": "Coach Dave", "text": "Practice is at 16:30 today"},
                    {"time": "14:04", "sender": "Jeff", "text": "I will drop Serena off"},
                ],
                "summary": "Practice moved to 16:30 today.",
            },
        )
        self.engine.upsert_edge("chat_session_001", "person_coach_dave", "references")
        self.engine.upsert_edge("chat_session_001", "person_serena", "references")

        hits = self.engine.search_fts("Carpool 16:30")
        self.assertTrue(len(hits) >= 1)
        hit_ids = [h["id"] for h in hits]
        self.assertIn("chat_session_001", hit_ids)

    def test_06_delete_node_and_edge(self):
        self.engine.upsert_node("temp_node", "Concept", "Temporary", {})
        self.engine.upsert_edge("person_serena", "temp_node", "references")

        self.assertTrue(len(self.engine.search_fts("Temporary")) >= 1)

        self.engine.delete_edge("person_serena", "temp_node", "references")
        rows = self.engine.conn.execute(
            "SELECT * FROM edges WHERE source_id = 'person_serena' AND target_id = 'temp_node';"
        ).fetchall()
        self.assertEqual(len(rows), 0)

        self.engine.delete_node("temp_node")
        rows = self.engine.conn.execute("SELECT * FROM nodes WHERE id = 'temp_node';").fetchall()
        self.assertEqual(len(rows), 0)

    def test_07_format_string_and_auto_id(self):
        # 1. Person with first_name and last_name (no ID, no explicit name passed)
        auto_id = self.engine.upsert_node(
            node_type="Person", properties={"first_name": "Maya", "last_name": "Lin", "jersey": 7}
        )
        self.assertTrue(auto_id.startswith("person_"))

        row = self.engine.conn.execute("SELECT * FROM nodes WHERE id = ?;", (auto_id,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Maya Lin")

        # 2. Event with title format string
        event_id = self.engine.upsert_node(node_type="Event", properties={"title": "Championship Finals"})
        self.assertTrue(event_id.startswith("event_"))
        row_ev = self.engine.conn.execute("SELECT * FROM nodes WHERE id = ?;", (event_id,)).fetchone()
        self.assertEqual(row_ev["name"], "Championship Finals")

        # 3. Fallback when format_string fields missing
        concept_id = self.engine.upsert_node(node_type="Concept", properties={"name": "Fallback Name"})
        self.assertTrue(concept_id.startswith("concept_"))
        row_c = self.engine.conn.execute("SELECT * FROM nodes WHERE id = ?;", (concept_id,)).fetchone()
        self.assertEqual(row_c["name"], "Fallback Name")

        self.engine.delete_node(auto_id)
        self.engine.delete_node(event_id)
        self.engine.delete_node(concept_id)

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
        self.assertIn("birth_date", person_field_names)
        self.assertIn("birth_place", person_field_names)
        self.assertIn("death_date", person_field_names)
        self.assertNotIn("birthday", person_field_names)
        self.assertNotIn("email", person_field_names)

        # Test composite value label formatting
        label = self.engine.format_node_label(
            "Event", {"title": "Soccer Championship", "time_range": {"start": "15:00", "end": "16:30"}}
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

        # Parameterized types & NodeType
        self.assertIn("List<String>", vocab["value_types"])
        self.assertNotIn("List<Message>", vocab["value_types"])
        self.assertIn("Message", vocab["node_types"])
        self.assertIn("ChatSession", vocab["node_types"])
        self.assertIn("Service", vocab["node_types"])
        self.assertIn("PhoneNumber", vocab["node_types"])
        self.assertIn("AreaCode", vocab["node_types"])
        self.assertIn("CountryCode", vocab["node_types"])
        self.assertIn("MediaAttachment", vocab["node_types"])

        # Generic relations & communication relations
        self.assertIn("type_param", vocab["edge_relations"])
        self.assertIn("instance_of_generic", vocab["edge_relations"])
        self.assertIn("sent", vocab["edge_relations"])
        self.assertIn("sent_by", vocab["edge_relations"])
        self.assertIn("part_of", vocab["edge_relations"])
        self.assertIn("has_part", vocab["edge_relations"])
        self.assertIn("reachable_by", vocab["edge_relations"])
        self.assertIn("reaches", vocab["edge_relations"])
        self.assertIn("hosted_by", vocab["edge_relations"])
        self.assertIn("hosts", vocab["edge_relations"])
        self.assertIn("replies_to", vocab["edge_relations"])

        # Introspect List<String>
        info = self.engine.get_generic_type_info("List<String>")
        self.assertIsNotNone(info)
        self.assertEqual(info["generic_base"], "List")
        self.assertEqual(len(info["params"]), 1)
        self.assertEqual(info["params"][0]["param"], "Item")
        self.assertEqual(info["params"][0]["target_name"], "String")

        # Check declared fields on Message NodeType
        msg_fields = self.engine.get_type_fields("Message")
        msg_field_names = [f["name"] for f in msg_fields]
        self.assertIn("text", msg_field_names)
        self.assertIn("timestamp", msg_field_names)

    def test_13_cypher_sql_expansion_and_execution(self):
        # 1. Test Cypher query compilation to expected SQL
        q1 = "MATCH (p:Person) RETURN p.first_name"
        sql1 = self.engine.compile_cypher_to_sql(q1)
        self.assertIn("FROM nodes AS n_p", sql1)
        self.assertIn("WHERE n_p.type = 'Person'", sql1)
        self.assertIn("json_extract(n_p.properties, '$.first_name') AS \"p.first_name\"", sql1)

        # 2. Test Path Join SQL compilation
        q2 = "MATCH (p:Person)-[:member_of]->(o:Organization) RETURN p.first_name, o.name"
        sql2 = self.engine.compile_cypher_to_sql(q2)
        self.assertIn("FROM nodes AS n_p", sql2)
        self.assertIn(
            "JOIN edges AS e__e1 ON e__e1.source_id = n_p.id AND e__e1.target_id = n_o.id AND e__e1.relation = 'member_of'",
            sql2,
        )
        self.assertIn("JOIN nodes AS n_o ON n_o.id = e__e1.target_id", sql2)
        self.assertIn("WHERE n_p.type = 'Person' AND n_o.type = 'Organization'", sql2)

        # 3. Test Cypher Macro expansion to expected SQL (:daughter_of -> :child_of + female)
        q3 = "MATCH (s)-[:daughter_of]->(p) WHERE p.first_name = 'Jeff' RETURN s.first_name, p.first_name"
        sql3 = self.engine.compile_cypher_to_sql(q3)
        self.assertIn("e__e1.relation = 'child_of'", sql3)
        self.assertIn("n_s.type = 'Person'", sql3)
        self.assertIn("json_extract(n_s.properties, '$.gender') = 'female'", sql3)
        self.assertIn("n_p.type = 'Person'", sql3)
        self.assertIn("json_extract(n_p.properties, '$.first_name') = 'Jeff'", sql3)

        # 4. Test Undirected Edge SQL compilation
        q4 = "MATCH (p:Person)-[:spouse_of]-(s:Person) RETURN p.first_name, s.first_name"
        sql4 = self.engine.compile_cypher_to_sql(q4)
        self.assertIn("e__e1.relation = 'spouse_of'", sql4)
        self.assertIn("CASE WHEN e__e1.source_id = n_p.id THEN e__e1.target_id ELSE e__e1.source_id END", sql4)

        # 5. Test WHERE predicates (CONTAINS, comparison)
        q5 = "MATCH (p:Person) WHERE p.name CONTAINS 'Serena' AND p.gender = 'female' RETURN p.name"
        sql5 = self.engine.compile_cypher_to_sql(q5)
        self.assertIn("LIKE ('%' || 'Serena' || '%')", sql5)
        self.assertIn("json_extract(n_p.properties, '$.gender') = 'female'", sql5)

        # 6. Insert test data for execution verification
        self.engine.upsert_node(
            "person_me", "Person", "Jeff Weiss", {"first_name": "Jeff", "last_name": "Weiss", "gender": "male"}
        )
        self.engine.upsert_node(
            "person_sarah", "Person", "Sarah Weiss", {"first_name": "Sarah", "last_name": "Weiss", "gender": "female"}
        )
        self.engine.upsert_edge("person_serena", "person_me", "child_of")
        self.engine.upsert_edge("person_me", "person_sarah", "spouse_of")

        # 7. Test Query Execution against graph data
        res_org = self.engine.execute_cypher("MATCH (p:Person)-[:member_of]->(o:Organization) RETURN p.name, o.name")
        self.assertGreater(len(res_org.rows), 0)
        names = [r["p.name"] for r in res_org.rows]
        self.assertIn("Serena Weiss", names)
        self.assertIn("person_serena", res_org.matched_node_ids)

        # 8. Test Macro Query Execution (:daughter_of expanded to :child_of + female)
        res_macro = self.engine.execute_cypher(
            "MATCH (s)-[:daughter_of]->(p) WHERE p.name CONTAINS 'Jeff' RETURN s.name, p.name"
        )
        self.assertEqual(len(res_macro.rows), 1)
        self.assertEqual(res_macro.rows[0]["s.name"], "Serena Weiss")
        self.assertEqual(res_macro.rows[0]["p.name"], "Jeff Weiss")

        # 9. Test Undirected Query Execution (:spouse_of)
        res_spouse = self.engine.execute_cypher(
            "MATCH (p:Person)-[:spouse_of]-(s:Person) RETURN p.first_name, s.first_name"
        )
        self.assertEqual(len(res_spouse.rows), 2)

        # 10. Test Entity Return
        res_entity = self.engine.execute_cypher("MATCH (p:Person {gender: 'female'}) RETURN p")
        self.assertGreater(len(res_entity.rows), 0)
        found_serena = next((r["p"] for r in res_entity.rows if r["p"]["id"] == "person_serena"), None)
        self.assertIsNotNone(found_serena)
        self.assertEqual(found_serena["type"], "Person")
        self.assertEqual(found_serena["properties"]["gender"], "female")

        # 11. Test ORDER BY and LIMIT
        res_sorted = self.engine.execute_cypher("MATCH (p:Person) RETURN p.name ORDER BY p.name DESC LIMIT 2")
        self.assertEqual(len(res_sorted.rows), 2)
        self.assertGreater(res_sorted.rows[0]["p.name"], res_sorted.rows[1]["p.name"])

        # 12. Test UNWIND clause compilation and execution
        q_unwind = "MATCH (c:ChatSession) UNWIND c.messages AS msg WHERE msg.sender = 'Coach Dave' RETURN c.name, msg.time, msg.text"
        sql_unwind = self.engine.compile_cypher_to_sql(q_unwind)
        self.assertIn("JOIN json_each(n_c.properties, '$.messages') AS json_msg", sql_unwind)
        self.assertIn("json_extract(json_msg.value, '$.sender') = 'Coach Dave'", sql_unwind)

        res_unwind = self.engine.execute_cypher(q_unwind)
        self.assertGreater(len(res_unwind.rows), 0)
        self.assertEqual(res_unwind.rows[0]["msg.time"], "14:02")

        # 13. Test querying OUT of a nested value into graph node traversal
        q_bridge = """
        MATCH (c:ChatSession), (p:Person)-[:spouse_of]-(wife:Person)
        UNWIND c.messages AS msg
        WHERE msg.text CONTAINS 'Serena' AND (p.first_name = msg.sender OR p.name CONTAINS msg.sender)
        RETURN msg.sender, p.name AS husband, wife.name AS wife
        """
        res_bridge = self.engine.execute_cypher(q_bridge)
        self.assertGreater(len(res_bridge.rows), 0)
        self.assertEqual(res_bridge.rows[0]["husband"], "Jeff Weiss")
        self.assertEqual(res_bridge.rows[0]["wife"], "Sarah Weiss")

        # 14. Test first-class Message node graph traversal (steak -> husband -> wife)
        q_msg_traversal = """
        MATCH (c:ChatSession)<-[:part_of]-(m:Message)<-[:sent]-(p:Person)-[:spouse_of]-(w:Person)
        WHERE m.text CONTAINS 'steak'
        RETURN p.name AS speaker, w.name AS wife, m.text AS msg_text
        """
        res_msg = self.engine.execute_cypher(q_msg_traversal)
        self.assertEqual(len(res_msg.rows), 1)
        self.assertEqual(res_msg.rows[0]["speaker"], "Jeff Weiss")
        self.assertEqual(res_msg.rows[0]["wife"], "Sarah Weiss")

        # 15. Test inverse traversal macro: (c:ChatSession)-[:has_part]->(m:Message)
        q_inv = """
        MATCH (c:ChatSession)-[:has_part]->(m:Message)
        WHERE m.text CONTAINS 'steak'
        RETURN c.name AS chat, m.text AS text
        """
        res_inv = self.engine.execute_cypher(q_inv)
        self.assertEqual(len(res_inv.rows), 1)
        self.assertEqual(res_inv.rows[0]["chat"], "Neighborhood WhatsApp")

        # 16. Test telecom decomposition traversal:
        q_telecom = """
        MATCH (p:Person)-[:reachable_by]->(pn:PhoneNumber)-[:part_of]->(a:AreaCode {code: '212'})
        RETURN p.name AS person, a.code AS area_code
        """
        res_tel = self.engine.execute_cypher(q_telecom)
        self.assertEqual(len(res_tel.rows), 1)
        self.assertEqual(res_tel.rows[0]["person"], "Jeff Weiss")
        self.assertEqual(res_tel.rows[0]["area_code"], "212")

        # 17. Test reaction reply traversal:
        q_reaction = """
        MATCH (r:Message {message_type: 'reaction'})-[:replies_to]->(orig:Message)
        RETURN r.text AS reaction, orig.text AS original_text
        """
        res_react = self.engine.execute_cypher(q_reaction)
        self.assertEqual(len(res_react.rows), 1)
        self.assertEqual(res_react.rows[0]["reaction"], "❤️")
        self.assertIn("drive Serena and Maya", res_react.rows[0]["original_text"])

        # 18. Test platform hosting:
        q_service = """
        MATCH (c:ChatSession)-[:hosted_by]->(s:Service {name: 'WhatsApp'})
        RETURN c.name AS chat, s.name AS service
        """
        res_svc = self.engine.execute_cypher(q_service)
        self.assertEqual(len(res_svc.rows), 2)

    def test_14_validate_dataset(self):
        # 1. Valid dataset check
        valid_data = {
            "nodes": [
                {
                    "id": "msg_val_test_01",
                    "type": "Message",
                    "name": "Hello test",
                    "properties": {"text": "Hello test", "timestamp": "2026-09-13T10:00:00"},
                }
            ],
            "edges": [{"source_id": "person_me", "target_id": "msg_val_test_01", "relation": "sent", "properties": {}}],
        }
        is_valid, errors, warnings = self.engine.validate_dataset(valid_data)
        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)

        # 2. Invalid dataset checks
        invalid_data = {
            "nodes": [
                {"id": "bad_msg", "type": "Message", "properties": {}},
                {"id": "mystery_node", "type": "Spaceship", "properties": {}},
            ],
            "edges": [{"source_id": "bad_msg", "target_id": "nonexistent_target", "relation": "teleported_to"}],
        }
        is_valid, errors, warnings = self.engine.validate_dataset(invalid_data)
        self.assertFalse(is_valid)
        self.assertTrue(any("missing required property 'text'" in e for e in errors))
        self.assertTrue(any("Unknown/unregistered type 'Spaceship'" in e for e in errors))
        self.assertTrue(any("target_id 'nonexistent_target' does not exist" in e for e in errors))
        self.assertTrue(any("Relation 'teleported_to' is not registered" in w for w in warnings))

    def test_15_chat_export_json_validity(self):
        # Verify the generated chat_obra.json passes full schema validation
        import json

        chat_json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "chats", "chat_obra.json")
        if os.path.exists(chat_json_path):
            with open(chat_json_path, "r", encoding="utf-8") as f:
                dataset = json.load(f)
            is_valid, errors, warnings = self.engine.validate_dataset(dataset)
            self.assertTrue(is_valid, f"Validation errors: {errors}")
            self.assertEqual(len(errors), 0)
            self.assertGreater(len(dataset["nodes"]), 300)
            self.assertGreater(len(dataset["edges"]), 600)

    def test_16_cluster_collapse_logic(self):
        # Verify headless collapse/expand behavior with PySide6 Qt
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        app = GraphExplorerApp("graph.db")
        self.assertIn("chat_obra_casa", app.node_items_map)
        hub = app.node_items_map["chat_obra_casa"]
        self.assertTrue(hub.is_collapsed)
        self.assertGreater(hub.total_cluster_count, 300)

        # Expand
        app.expand_node("chat_obra_casa")
        self.assertFalse(hub.is_collapsed)
        self.assertGreater(len(app.node_items_map), 350)

        # Collapse
        app.collapse_node("chat_obra_casa")
        self.assertTrue(hub.is_collapsed)

    def test_17_variable_length_cypher_traversal(self):
        # Setup multi-generational kinship in test DB
        self.engine.upsert_node("person_david", "Person", "David Weiss", {"first_name": "David", "last_name": "Weiss"})
        self.engine.upsert_node("person_lisa", "Person", "Lisa Weiss", {"first_name": "Lisa", "last_name": "Weiss"})
        self.engine.upsert_edge("person_me", "person_david", "child_of", {})
        self.engine.upsert_edge("person_lisa", "person_david", "child_of", {})

        # 1. Multi-hop transitive reachability across family kin
        q1 = "MATCH (me:Person)-[:child_of|spouse_of*1..4]-(rel:Person) WHERE me.first_name = 'Jeff' RETURN DISTINCT rel.name, rel.type"
        res1 = self.engine.execute_cypher(q1)
        rel_names = {r["rel.name"] for r in res1.rows}
        self.assertIn("David Weiss", rel_names)  # father (1 hop)
        self.assertIn("Sarah Weiss", rel_names)  # spouse (1 hop)
        self.assertIn("Serena Weiss", rel_names)  # child (1 hop)
        self.assertIn("Leo Weiss", rel_names)  # child (1 hop)
        self.assertIn("Lisa Weiss", rel_names)  # sister (2 hops via David Weiss)
        self.assertEqual(len(res1.rows), 5)

        # 2. Verify canvas tracking IDs capture all traversed nodes and edges
        self.assertIn("person_me", res1.matched_node_ids)
        self.assertIn("person_lisa", res1.matched_node_ids)  # Lisa
        self.assertIn("person_david", res1.matched_node_ids)  # David
        self.assertGreaterEqual(len(res1.matched_edge_ids), 5)

        # 3. Exact hop filter (*2)
        q2 = "MATCH (me:Person)-[:child_of|spouse_of*2]-(rel:Person) WHERE me.first_name = 'Jeff' RETURN DISTINCT rel.name"
        res2 = self.engine.execute_cypher(q2)
        names_hop2 = {r["rel.name"] for r in res2.rows}
        self.assertIn("Lisa Weiss", names_hop2)
        self.assertNotIn("David Weiss", names_hop2)  # David is strictly 1 hop

        # 4. Traversal depth expression access (r.depth)
        q3 = "MATCH (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person) WHERE me.first_name = 'Jeff' AND rel.first_name = 'Lisa' RETURN rel.name, r.depth"
        res3 = self.engine.execute_cypher(q3)
        self.assertEqual(len(res3.rows), 1)
        self.assertEqual(res3.rows[0]["rel.name"], "Lisa Weiss")
        self.assertEqual(res3.rows[0]["r.depth"], 2)

        # 5. Verify shortest path deduplication (spouse is depth 1, not duplicated via children)
        q4 = "MATCH (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person) WHERE me.first_name = 'Jeff' RETURN rel.name, r.depth"
        res4 = self.engine.execute_cypher(q4)
        self.assertEqual(len(res4.rows), 5)  # Exactly 1 row per relative
        sarah_hops = [r["r.depth"] for r in res4.rows if r["rel.name"] == "Sarah Weiss"]
        self.assertEqual(sarah_hops, [1])

        # 6. Verify allPaths(...) wrapper returns all alternate combinatorial paths
        q5 = "MATCH allPaths((me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person)) WHERE me.first_name = 'Jeff' RETURN rel.name, r.depth"
        res5 = self.engine.execute_cypher(q5)
        self.assertGreater(len(res5.rows), 5)  # Multiple paths to same relative

        # 7. Verify path string, semantic steps, nodes, and relationships
        q6 = "MATCH (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person) WHERE me.first_name = 'Jeff' AND rel.first_name = 'Lisa' RETURN rel.name, r.depth, r.path, r.steps, r.nodes, r.relationships"
        res6 = self.engine.execute_cypher(q6)
        self.assertEqual(len(res6.rows), 1)
        row6 = res6.rows[0]
        self.assertEqual(row6["r.path"], "Jeff Weiss -[:child_of]-> David Weiss <-[:child_of]- Lisa Weiss")
        self.assertEqual(row6["r.steps"], "parent (David Weiss) -> child (Lisa Weiss)")
        self.assertEqual(row6["r.nodes"], ["Jeff Weiss", "David Weiss", "Lisa Weiss"])
        self.assertEqual(row6["r.relationships"], ["child_of", "child_of"])

        # 8. Verify path assignment entity 'p' (MATCH p = ... RETURN p)
        q7 = "MATCH p = (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person) WHERE me.first_name = 'Jeff' AND rel.first_name = 'Lisa' RETURN p"
        res7 = self.engine.execute_cypher(q7)
        self.assertEqual(len(res7.rows), 1)
        p_val = res7.rows[0]["p"]
        self.assertEqual(p_val["length"], 2)
        self.assertEqual(p_val["path"], "Jeff Weiss -[:child_of]-> David Weiss <-[:child_of]- Lisa Weiss")
        self.assertEqual(p_val["steps"], "parent (David Weiss) -> child (Lisa Weiss)")
        self.assertEqual(p_val["nodes"], ["Jeff Weiss", "David Weiss", "Lisa Weiss"])

    def test_18_type_template_properties(self):
        # Verify schema-based starter properties template generation for node creation
        p_template = self.engine.get_type_template_properties("Person")
        self.assertIn("first_name", p_template)
        self.assertIn("last_name", p_template)

        org_template = self.engine.get_type_template_properties("Organization")
        self.assertIn("name", org_template)
        self.assertIn("sport", org_template)

        evt_template = self.engine.get_type_template_properties("Event")
        self.assertIn("title", evt_template)
        self.assertIn("time_range", evt_template)
        self.assertIn("ticket_price", evt_template)

    def test_19_gui_schema_property_form(self):
        # Verify SchemaPropertyForm generates typed primitive inputs and correctly extracts values
        from PySide6.QtWidgets import QApplication

        from explorer_gui import SchemaPropertyForm

        QApplication.instance() or QApplication([])
        form = SchemaPropertyForm(self.engine, show_extra_json=True)

        # Test Person schema fields
        form.set_type_and_values("Person", {"first_name": "Carol", "last_name": "Danvers", "custom_prop": 999})
        widgets = form._widgets
        self.assertIn("first_name", widgets)
        self.assertIn("last_name", widgets)
        self.assertIn("birth_date", widgets)
        self.assertIn("birth_place", widgets)
        self.assertIn("death_date", widgets)
        self.assertIn("gender", widgets)
        self.assertIn("phone", widgets)
        self.assertNotIn("birthday", widgets)
        self.assertNotIn("email", widgets)
        self.assertNotIn("role", widgets)
        self.assertNotIn("allergy", widgets)

        extracted = form.get_properties()
        self.assertEqual(extracted["first_name"], "Carol")
        self.assertEqual(extracted["last_name"], "Danvers")
        self.assertEqual(extracted["extra_properties"]["custom_prop"], 999)
        # Because custom_prop was present, Extra JSON editor is not hidden
        self.assertFalse(form.txt_extra_json.isHidden())
        self.assertTrue(form.btn_toggle_extra.isHidden())

        # Test Person without extra properties - Extra JSON is hidden, toggle button is shown
        form.set_type_and_values("Person", {"first_name": "Bob", "last_name": "Vance"})
        self.assertTrue(form.txt_extra_json.isHidden())
        self.assertFalse(form.btn_toggle_extra.isHidden())
        bob_props = form.get_properties()
        self.assertEqual(bob_props["first_name"], "Bob")
        self.assertEqual(bob_props["last_name"], "Vance")
        self.assertNotIn("extra", bob_props)

        # Test switching to Document
        form.set_type_and_values("Document", {"title": "Design Spec", "mime_type": "text/markdown"})
        doc_widgets = form._widgets
        self.assertIn("title", doc_widgets)
        self.assertIn("mime_type", doc_widgets)
        self.assertIn("summary", doc_widgets)
        doc_extracted = form.get_properties()
        self.assertEqual(doc_extracted["title"], "Design Spec")
        self.assertEqual(doc_extracted["mime_type"], "text/markdown")

    def test_20_parallel_edge_curved_geometry(self):
        from PySide6.QtWidgets import QApplication

        from explorer_gui import EdgeItem, NodeItem

        QApplication.instance() or QApplication([])

        n1 = NodeItem("node_person", "Person", "Person", {})
        n1.setPos(100, 100)
        n2 = NodeItem("val_string", "ValueType", "String", {})
        n2.setPos(400, 100)

        # Add 3 edges between Person and String
        e1 = EdgeItem(n1, n2, "has_field", {"name": "first_name", "required": True})
        e2 = EdgeItem(n1, n2, "has_field", {"name": "last_name", "required": False})
        e3 = EdgeItem(n1, n2, "has_field", {"name": "gender", "required": False})

        # All 3 edges should be attached to n1 and n2
        self.assertEqual(len(n1.edges), 3)
        self.assertEqual(len(n2.edges), 3)

        # Trigger adjust
        e1.adjust()
        e2.adjust()
        e3.adjust()

        # Check distinct offsets
        step = getattr(EdgeItem, "PARALLEL_EDGE_SPACING", 36.0)
        offsets = {e1.curve_offset, e2.curve_offset, e3.curve_offset}
        self.assertEqual(
            len(offsets), 3, "Parallel edges between Person and String must receive distinct curve offsets"
        )
        self.assertIn(0.0, offsets)
        self.assertIn(-step, offsets)
        self.assertIn(step, offsets)

        # Verify paths are non-empty
        self.assertFalse(e1.path.isEmpty())
        self.assertFalse(e2.path.isEmpty())
        self.assertFalse(e3.path.isEmpty())

        # Detach one edge and verify remaining two readjust to -step/2 and +step/2
        e3.detach()
        self.assertEqual(len(n1.edges), 2)
        e1.adjust()
        e2.adjust()
        rem_offsets = {e1.curve_offset, e2.curve_offset}
        self.assertEqual(rem_offsets, {-step / 2.0, step / 2.0})

    def test_21_node_pinning_and_physics(self):
        """Verifies that pinned nodes stay fixed during force-directed physics iterations."""
        from PySide6.QtCore import QPointF
        from PySide6.QtWidgets import QApplication, QGraphicsScene

        from explorer_gui import GraphView, NodeItem

        QApplication.instance() or QApplication([])
        scene = QGraphicsScene()
        view = GraphView(scene)

        n1 = NodeItem("n1", "Person", "Alice", {})
        n2 = NodeItem("n2", "Person", "Bob", {})
        n1.setPos(100, 100)
        n2.setPos(120, 100)
        scene.addItem(n1)
        scene.addItem(n2)

        # Pin n1 at its custom position
        n1.is_pinned = True
        init_pos = QPointF(n1.pos())

        # Simulate physics step
        view.initial_physics_steps = 10
        view.physics_steps = 10
        view._step_physics()

        # n1 must not have moved from its pinned position
        self.assertEqual(n1.pos(), init_pos)

    def test_22_single_edge_deletion_among_parallel_edges(self):
        """Verifies that deleting an edge among parallel edges deletes only that edge and preserves siblings."""
        # Create temporary test node and parallel field edges
        self.engine.upsert_node("test_entity", "NodeType", "TestEntity", {"fields": {"f1": "string", "f2": "string"}})
        self.engine.upsert_edge("test_entity", "val_string", "has_field", {"name": "f1"})
        self.engine.upsert_edge("test_entity", "val_string", "has_field", {"name": "f2"})

        edges = self.engine.conn.execute(
            "SELECT id, properties FROM edges WHERE source_id = 'test_entity' AND target_id = 'val_string' AND relation = 'has_field';"
        ).fetchall()
        self.assertEqual(len(edges), 2)
        f1_id = [r["id"] for r in edges if json.loads(r["properties"]).get("name") == "f1"][0]

        # Delete f1 by edge_id
        self.engine.delete_edge("test_entity", "val_string", "has_field", properties={"name": "f1"}, edge_id=f1_id)

        # Verify f2 is preserved
        rem_edges = self.engine.conn.execute(
            "SELECT id, properties FROM edges WHERE source_id = 'test_entity' AND target_id = 'val_string' AND relation = 'has_field';"
        ).fetchall()
        self.assertEqual(len(rem_edges), 1)
        self.assertEqual(json.loads(rem_edges[0]["properties"]).get("name"), "f2")

        # Clean up
        self.engine.delete_node("test_entity")

    def test_23_inplace_node_creation_preserves_layout_and_clusters(self):
        """Verifies that adding a node in-place does not wipe the canvas, does not move existing nodes, and preserves expanded clusters."""
        from PySide6.QtCore import QPointF
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        app = GraphExplorerApp("graph.db")

        # Record initial position of an existing node
        self.assertIn("person_me", app.node_items_map)
        pos_before = QPointF(app.node_items_map["person_me"].pos())

        # Expand a collapsed cluster
        self.assertIn("chat_obra_casa", app.node_items_map)
        app.expand_node("chat_obra_casa")
        self.assertFalse(app.node_items_map["chat_obra_casa"].is_collapsed)
        nodes_count_before = len(app.node_items_map)

        # Add node in-place
        new_nid = "test_inplace_node"
        node_item = app._add_node_in_place(
            nid=new_nid,
            ntype="Person",
            computed_name="Inplace Node",
            props={"first_name": "Inplace", "last_name": "Node"},
            pos_x=777.0,
            pos_y=888.0,
        )

        # 1. New node exists at the exact given coordinates
        self.assertIn(new_nid, app.node_items_map)
        self.assertEqual(node_item.pos().x(), 777.0)
        self.assertEqual(node_item.pos().y(), 888.0)
        self.assertTrue(node_item.is_pinned)

        # 2. Existing node did NOT change position
        pos_after = app.node_items_map["person_me"].pos()
        self.assertEqual(pos_before.x(), pos_after.x())
        self.assertEqual(pos_before.y(), pos_after.y())

        # 3. Expanded cluster stayed expanded
        self.assertFalse(app.node_items_map["chat_obra_casa"].is_collapsed)

        # 4. Total count incremented by 1
        self.assertEqual(len(app.node_items_map), nodes_count_before + 1)

        # Clean up
        app.engine.delete_node(new_nid)

    def test_24_subgraph_view_persistence_on_edit_and_create(self):
        """Verifies that creating and editing nodes in a query result subgraph maintains subgraph mode and membership."""
        from unittest.mock import patch

        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        app = GraphExplorerApp("graph.db")

        # Enter subgraph view mode with 2 nodes
        app.load_graph_data(mode="subgraph", node_ids={"person_me", "person_serena"}, edge_ids=set())
        self.assertEqual(app.current_view_mode, "subgraph")
        self.assertEqual(app._current_mode(), "subgraph")
        self.assertEqual(len(app.node_items_map), 2)

        # Create a new node in subgraph view
        new_nid = "test_subgraph_child"
        app._add_node_in_place(
            nid=new_nid,
            ntype="Person",
            computed_name="Child Node",
            props={"first_name": "Child"},
            pos_x=120.0,
            pos_y=240.0,
        )

        # Verify still in subgraph mode and child is in current_subgraph_node_ids
        self.assertEqual(app.current_view_mode, "subgraph")
        self.assertEqual(app._current_mode(), "subgraph")
        self.assertEqual(len(app.node_items_map), 3)
        self.assertIn(new_nid, app.current_subgraph_node_ids)

        # Edit the node in the inspector
        app.selected_node_item = app.node_items_map[new_nid]
        app.edit_node_id.setText(new_nid)
        app.edit_node_type.setCurrentText("Person")
        app.form_node_props.set_type_and_values(
            "Person", properties={"first_name": "UpdatedChild", "last_name": "Weiss"}
        )

        with patch("PySide6.QtWidgets.QMessageBox.information"):
            app._save_node_changes()

        # Verify edited node reflected in-place and view mode remains subgraph
        self.assertEqual(app.current_view_mode, "subgraph")
        self.assertEqual(app._current_mode(), "subgraph")
        self.assertEqual(len(app.node_items_map), 3)
        self.assertIn("UpdatedChild", app.node_items_map[new_nid].name)

        # Clean up
        app.engine.delete_node(new_nid)

    def test_25_inplace_edge_creation_and_deletion(self):
        """Verifies that creating and deleting an edge in-place preserves subgraph mode and does not redraw."""
        from unittest.mock import patch

        from PySide6.QtWidgets import QApplication, QMessageBox

        from explorer_gui import EdgeItem, GraphExplorerApp

        QApplication.instance() or QApplication([])
        app = GraphExplorerApp("graph.db")

        # Enter subgraph view mode with 2 nodes
        app.load_graph_data(mode="subgraph", node_ids={"person_me", "person_serena"}, edge_ids=set())
        self.assertEqual(app.current_view_mode, "subgraph")
        edges_count_before = len([item for item in app.scene.items() if isinstance(item, EdgeItem)])
        self.assertEqual(edges_count_before, 0)

        # Connect the two nodes with an edge
        with patch("PySide6.QtWidgets.QDialog.exec", return_value=1):
            with patch("PySide6.QtWidgets.QComboBox.currentText", return_value="parent_of"):
                app._prompt_create_edge("person_me", "person_serena")

        # Verify edge exists in scene, in all_edge_rows, and in current_subgraph_edge_ids
        edges_now = [item for item in app.scene.items() if isinstance(item, EdgeItem)]
        self.assertEqual(len(edges_now), 1)
        created_edge = edges_now[0]
        self.assertEqual(created_edge.relation, "parent_of")
        self.assertIn(created_edge.edge_id, app.current_subgraph_edge_ids)
        self.assertEqual(app.current_view_mode, "subgraph")

        # Delete the edge in-place
        app.selected_edge_item = created_edge
        with patch("PySide6.QtWidgets.QMessageBox.question", return_value=QMessageBox.Yes):
            app._delete_selected_edge()

        # Verify edge removed in-place and still in subgraph mode
        edges_after = [item for item in app.scene.items() if isinstance(item, EdgeItem)]
        self.assertEqual(len(edges_after), 0)
        self.assertEqual(app.current_view_mode, "subgraph")

    def test_26_phone_number_parsing_and_ingestion(self):
        """Verifies phone number parsing, automated hierarchical ingestion, and topology-based disambiguation of shared area codes (e.g. 212 in US vs 212 in Turkey)."""
        # 1. Test parse_phone_number
        us_parsed = self.engine.parse_phone_number("+1 (212) 555-0100")
        self.assertIsNotNone(us_parsed)
        self.assertEqual(us_parsed["country_code"], "1")
        self.assertEqual(us_parsed["area_code"], "212")
        self.assertEqual(us_parsed["e164"], "+12125550100")
        self.assertEqual(us_parsed["formatted"], "+1 (212) 555-0100")

        br_parsed = self.engine.parse_phone_number("+55 41 9183-9688")
        self.assertIsNotNone(br_parsed)
        self.assertEqual(br_parsed["country_code"], "55")
        self.assertEqual(br_parsed["area_code"], "41")
        self.assertEqual(br_parsed["e164"], "+554191839688")

        tr_parsed = self.engine.parse_phone_number("+90 212 555-0200")
        self.assertIsNotNone(tr_parsed)
        self.assertEqual(tr_parsed["country_code"], "90")
        self.assertEqual(tr_parsed["area_code"], "212")
        self.assertEqual(tr_parsed["e164"], "+902125550200")

        # 2. Test ingest_phone_number for two distinct people with area code 212 in different countries
        self.engine.upsert_node(
            "person_nyc_contact", "Person", "NYC Contact", {"first_name": "NYC", "last_name": "Contact"}
        )
        self.engine.upsert_node(
            "person_ist_contact", "Person", "Istanbul Contact", {"first_name": "Istanbul", "last_name": "Contact"}
        )

        phone_nyc_id = self.engine.ingest_phone_number("+1 212 555-0100", entity_id="person_nyc_contact")
        phone_ist_id = self.engine.ingest_phone_number("+90 212 555-0200", entity_id="person_ist_contact")

        self.assertIsNotNone(phone_nyc_id)
        self.assertIsNotNone(phone_ist_id)
        self.assertNotEqual(phone_nyc_id, phone_ist_id)

        # 3. Test Cypher query disambiguation: each 212 area code resolves to its respective country code
        q_us = """
        MATCH (p:Person)-[:reachable_by]->(pn:PhoneNumber)-[:part_of]->(a:AreaCode {code: '212'})-[:part_of]->(c:CountryCode {code: '1'})
        WHERE p.id IN ('person_nyc_contact', 'person_ist_contact')
        RETURN p.name AS person, a.name AS area, c.name AS country
        """
        res_us = self.engine.execute_cypher(q_us)
        self.assertEqual(len(res_us.rows), 1)
        self.assertEqual(res_us.rows[0]["person"], "NYC Contact")
        self.assertEqual(res_us.rows[0]["country"], "+1")

        q_tr = """
        MATCH (p:Person)-[:reachable_by]->(pn:PhoneNumber)-[:part_of]->(a:AreaCode {code: '212'})-[:part_of]->(c:CountryCode {code: '90'})
        WHERE p.id IN ('person_nyc_contact', 'person_ist_contact')
        RETURN p.name AS person, a.name AS area, c.name AS country
        """
        res_tr = self.engine.execute_cypher(q_tr)
        self.assertEqual(len(res_tr.rows), 1)
        self.assertEqual(res_tr.rows[0]["person"], "Istanbul Contact")
        self.assertEqual(res_tr.rows[0]["country"], "+90")

        # 4. Clean up test nodes
        self.engine.delete_node("person_nyc_contact")
        self.engine.delete_node("person_ist_contact")

    def test_27_node_type_schema_and_form_filling(self):
        """Verifies NodeType fields declaration, canonical ID generation, automatic has_field sync, and UI form-filling."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp, SchemaPropertyForm

        # 1. Verify NodeType schema fields declaration
        fields = self.engine.get_type_fields("NodeType")
        field_names = [f["name"] for f in fields]
        self.assertIn("name", field_names)
        self.assertIn("description", field_names)
        self.assertIn("format_string", field_names)
        self.assertIn("aliases", field_names)
        self.assertIn("fields", field_names)

        # 2. Verify template properties
        template = self.engine.get_type_template_properties("NodeType")
        self.assertEqual(template["format_string"], "$make $model ($year)")
        self.assertIn("make", template["fields"])

        # 3. Create a new NodeType via upsert_node with declared fields
        node_id = self.engine.upsert_node(
            node_id=None,
            node_type="NodeType",
            name="Vehicle",
            properties={
                "description": "A motorized passenger vehicle",
                "format_string": "$make $model ($year)",
                "aliases": ["Car", "Automobile"],
                "fields": {"make": "string (required)", "model": "string (required)", "year": "integer (optional)"},
            },
        )
        self.engine.conn.commit()
        self.assertEqual(node_id, "node_vehicle")

        # 4. Verify auto-generated :has_field edges for the new NodeType
        veh_fields = self.engine.get_type_fields("Vehicle")
        veh_names = {f["name"]: f for f in veh_fields}
        self.assertIn("make", veh_names)
        self.assertEqual(veh_names["make"]["type"], "String")
        self.assertTrue(veh_names["make"]["required"])
        self.assertIn("model", veh_names)
        self.assertIn("year", veh_names)
        self.assertEqual(veh_names["year"]["type"], "Integer")
        self.assertFalse(veh_names["year"]["required"])

        # 5. Verify vocabulary and instantiating an entity of the new NodeType
        vocab = self.engine.get_schema_vocabulary()["node_types"]
        self.assertIn("Vehicle", vocab)

        car_id = self.engine.upsert_node(
            node_id=None, node_type="Vehicle", name=None, properties={"make": "Toyota", "model": "Prius", "year": 2022}
        )
        self.engine.conn.commit()
        car_row = self.engine.conn.execute("SELECT name FROM nodes WHERE id = ?;", (car_id,)).fetchone()
        self.assertEqual(car_row["name"], "Toyota Prius (2022)")

        # 6. Verify UI SchemaPropertyForm behavior for NodeType
        QApplication.instance() or QApplication([])
        form = SchemaPropertyForm(self.engine, show_extra_json=True)
        form.set_type_and_values("NodeType", use_defaults=True)
        self.assertIn("name", form._widgets)
        self.assertIn("description", form._widgets)
        self.assertIn("format_string", form._widgets)
        self.assertIn("aliases", form._widgets)
        self.assertIn("fields", form._widgets)

        # 7. Verify UI SchemaPropertyForm behavior for the newly created Vehicle type
        veh_form = SchemaPropertyForm(self.engine, show_extra_json=True)
        veh_form.set_type_and_values("Vehicle", use_defaults=False)
        self.assertIn("make", veh_form._widgets)
        self.assertIn("model", veh_form._widgets)
        self.assertIn("year", veh_form._widgets)

        # 8. Verify Schema Explorer view mode includes NodeType, RelationType, and Type
        app = GraphExplorerApp(TEST_DB)
        app.load_graph_data(mode="schema")
        self.assertIn("type_node_type", app.node_items_map)
        self.assertIn("type_relation_type", app.node_items_map)
        self.assertIn("rel_child_of", app.node_items_map)
        self.assertIn("node_vehicle", app.node_items_map)
        app.close()

        # Clean up test nodes & edges
        self.engine.delete_node(car_id)
        self.engine.delete_node("node_vehicle")
        self.engine.conn.commit()

    def test_28_value_type_fields_defaults_and_vocabulary_filtering(self):
        # 1. GeoPoint declares inner fields (lat, lng)
        geo_fields = self.engine.get_type_fields("GeoPoint")
        geo_field_names = [f["name"] for f in geo_fields]
        self.assertIn("lat", geo_field_names)
        self.assertIn("lng", geo_field_names)

        # 2. Vocabulary filtering excludes ValueTypes from node_types
        vocab = self.engine.get_schema_vocabulary()
        self.assertIn("GeoPoint", vocab["value_types"])
        self.assertIn("Money", vocab["value_types"])
        self.assertIn("String", vocab["value_types"])
        self.assertNotIn("GeoPoint", vocab["node_types"])
        self.assertNotIn("Money", vocab["node_types"])
        self.assertNotIn("String", vocab["node_types"])
        self.assertIn("Person", vocab["node_types"])
        self.assertIn("NodeType", vocab["node_types"])

        # 3. Default dummy value for GeoPoint is (0.0, 0.0)
        school_id = self.engine.upsert_node(
            node_id="nodetype_school_test",
            node_type="NodeType",
            name="SchoolTest",
            properties={
                "fields": {"name": "string (required)", "location": "GeoPoint (optional)"},
                "format_string": "$name",
            },
        )
        self.engine.conn.commit()
        try:
            tmpl = self.engine.get_type_template_properties("SchoolTest")
            self.assertEqual(tmpl["location"], {"lat": 0.0, "lng": 0.0})

            # 4. SchemaPropertyForm with GeoPoint
            from PySide6.QtWidgets import QApplication

            from explorer_gui import SchemaPropertyForm

            QApplication.instance() or QApplication([])
            form = SchemaPropertyForm(self.engine, show_extra_json=True)
            form.set_type_and_values("SchoolTest", use_defaults=True)
            self.assertIn("location", form._widgets)
            # Default value loaded in text box
            self.assertEqual(form.get_properties()["location"], {"lat": 0.0, "lng": 0.0})

            # Test lon alias parsing
            form._widgets["location"][1].setText('{"lat": -25.369, "lon": -49.329}')
            props = form.get_properties()
            self.assertEqual(props["location"], {"lat": -25.369, "lng": -49.329})

            # Test comma shorthand parsing
            form._widgets["location"][1].setText("-25.369, -49.329")
            props2 = form.get_properties()
            self.assertEqual(props2["location"], {"lat": -25.369, "lng": -49.329})
        finally:
            self.engine.delete_node(school_id)
            self.engine.conn.commit()

    def test_29_live_relation_registration_and_physics_duration(self):
        # 1. Verify live registration of RelationType without engine restart
        self.assertFalse(self.engine.is_registered_relation("composed_of_test_rel"))

        # Insert a RelationType via upsert_node (just like creating it in the UI)
        rel_node_id = self.engine.upsert_node(
            node_id="rel_composed_of_test",
            node_type="RelationType",
            name="composed_of_test_rel",
            properties={"description": "Test composed_of relation"},
        )
        self.engine.conn.commit()
        try:
            # is_registered_relation must return True immediately!
            self.assertTrue(self.engine.is_registered_relation("composed_of_test_rel"))
            self.assertIn("composed_of_test_rel", self.engine.get_registered_relations())

            # 2. Verify physics steps duration is boosted ~3x
            from PySide6.QtWidgets import QApplication

            from explorer_gui import GraphExplorerApp

            QApplication.instance() or QApplication([])
            app = GraphExplorerApp(TEST_DB)
            app.view.start_physics(420)
            self.assertEqual(app.view.physics_steps, 420)

            # Test relayout trigger
            app._on_relayout_clicked()
            self.assertEqual(app.view.physics_steps, 420)
            app.close()
        finally:
            if "app" in locals():
                app.close()
            self.engine.delete_node(rel_node_id)
            self.engine.conn.commit()
            self.assertFalse(self.engine.is_registered_relation("composed_of_test_rel"))

    def test_30_self_loop_gestures_and_neighbors_tab_actions(self):
        """Tests that self-loops can be created via Shift-click, loop-drag, and managed via Neighbors tab."""
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication, QMessageBox

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        app = GraphExplorerApp(TEST_DB)
        app.view.physics_timer.stop()
        app.load_graph_data(mode="schema")
        app.view.physics_timer.stop()

        org_item = app.node_items_map.get("node_organization")
        self.assertIsNotNone(org_item)

        # 1. Test Shift-click on already selected node emits self-loop signal
        app.scene.clearSelection()
        org_item.setSelected(True)
        app._on_node_selected(org_item)

        app.view.create_edge_requested.disconnect()
        signals = []
        app.view.create_edge_requested.connect(lambda s, t: signals.append((s, t)))

        view_pos = app.view.mapFromScene(org_item.pos())
        press_ev = QMouseEvent(
            QMouseEvent.MouseButtonPress, QPointF(view_pos), Qt.LeftButton, Qt.LeftButton, Qt.ShiftModifier
        )
        app.view.mousePressEvent(press_ev)
        release_ev = QMouseEvent(
            QMouseEvent.MouseButtonRelease, QPointF(view_pos), Qt.LeftButton, Qt.NoButton, Qt.ShiftModifier
        )
        app.view.mouseReleaseEvent(release_ev)

        self.assertIn(("node_organization", "node_organization"), signals)

        # 2. Test loop-back Shift-drag emits self-loop signal
        signals.clear()
        app.scene.clearSelection()
        app._on_node_selected(None)

        app.view.mousePressEvent(press_ev)
        move_ev = QMouseEvent(
            QMouseEvent.MouseMove,
            QPointF(view_pos.x() + 35, view_pos.y() + 35),
            Qt.NoButton,
            Qt.LeftButton,
            Qt.ShiftModifier,
        )
        app.view.mouseMoveEvent(move_ev)
        app.view.mouseReleaseEvent(release_ev)

        self.assertIn(("node_organization", "node_organization"), signals)

        # 3. Test Neighbors tab buttons & self-loop display
        self.assertTrue(hasattr(app, "btn_add_neighbor"))
        self.assertTrue(hasattr(app, "btn_del_neighbor"))
        self.assertFalse(app.btn_del_neighbor.isEnabled())

        # Upsert self-loop edge
        self.engine.upsert_edge("node_organization", "node_organization", "composed_of")
        self.engine.conn.commit()

        try:
            app._on_node_selected(org_item)
            # Verify self loop text
            found = False
            target_list_item = None
            for i in range(app.list_neighbors.count()):
                it = app.list_neighbors.item(i)
                if "(Self Loop)" in it.text() and ":composed_of" in it.text():
                    found = True
                    target_list_item = it
                    break
            self.assertTrue(found, "Self loop must appear in Neighbors list")

            # Select neighbor item -> enables delete button
            target_list_item.setSelected(True)
            app._on_neighbor_selection_changed()
            self.assertTrue(app.btn_del_neighbor.isEnabled())

            # Delete from Neighbors tab with mocked confirmation
            orig_q = QMessageBox.question
            QMessageBox.question = lambda *args, **kwargs: QMessageBox.Yes
            try:
                app._on_delete_neighbor_clicked()
            finally:
                QMessageBox.question = orig_q

            # Verify edge deleted from DB and refreshed from list
            row = self.engine.conn.execute(
                "SELECT count(*) as c FROM edges WHERE source_id='node_organization' AND target_id='node_organization' AND relation='composed_of'"
            ).fetchone()
            self.assertEqual(row["c"], 0)

            remaining_texts = [app.list_neighbors.item(i).text() for i in range(app.list_neighbors.count())]
            self.assertFalse(any("(Self Loop)" in t for t in remaining_texts))
        finally:
            self.engine.delete_edge("node_organization", "node_organization", "composed_of")
            self.engine.conn.commit()

    def test_31_extended_domain_schemas(self):
        """Tests that Contacts, Calendar, Internet/Web, and Email schemas are loaded with stream IDs."""
        vocab = self.engine.get_schema_vocabulary()
        node_types = set(vocab["node_types"])
        registered_rels = set(self.engine.get_registered_relations())

        # 1. Contacts & Postal Address schema
        self.assertIn("PostalAddress", node_types)
        self.assertIn("Street", node_types)
        self.assertIn("Neighborhood", node_types)
        self.assertIn("PostalCode", node_types)
        self.assertIn("City", node_types)
        self.assertIn("StateOrProvince", node_types)
        self.assertIn("Country", node_types)
        self.assertIn("ContactGroup", node_types)
        self.assertIn("has_address", registered_rels)
        self.assertIn("employed_by", registered_rels)

        # 2. Calendar schema
        self.assertIn("Calendar", node_types)
        self.assertIn("CalendarEvent", node_types)
        self.assertIn("RecurrenceRule", node_types)
        self.assertIn("EventReminder", node_types)
        self.assertIn("occurs_during", registered_rels)
        self.assertIn("has_attendee", registered_rels)
        self.assertIn("organized_by", registered_rels)
        self.assertIn("repeats_with", registered_rels)
        self.assertIn("has_reminder", registered_rels)

        # 3. Internet & Web schema
        self.assertIn("TopLevelDomain", node_types)
        self.assertIn("DomainName", node_types)
        self.assertIn("Website", node_types)
        self.assertIn("WebPage", node_types)
        self.assertIn("subdomain_of", registered_rels)
        self.assertIn("hosted_on", registered_rels)
        self.assertIn("operates", registered_rels)
        self.assertIn("links_to", registered_rels)
        self.assertIn("owns_domain", registered_rels)

        # 4. Email schema
        self.assertIn("EmailAddress", node_types)
        self.assertIn("EmailMessage", node_types)
        self.assertIn("EmailThread", node_types)
        self.assertIn("Mailbox", node_types)
        self.assertIn("from_sender", registered_rels)
        self.assertIn("to_recipient", registered_rels)
        self.assertIn("cc_recipient", registered_rels)
        self.assertIn("bcc_recipient", registered_rels)
        self.assertIn("in_mailbox", registered_rels)

        # 5. Verify Stream IDs can be queried from SQLite
        streams = [
            ("stream_schema_contacts_v1", 10, 28),
            ("stream_schema_calendar_v1", 9, 26),
            ("stream_schema_internet_and_web_v1", 9, 23),
            ("stream_schema_email_v1", 9, 28),
        ]
        cursor = self.engine.conn.cursor()
        for sid, min_nodes, min_edges in streams:
            n_count = cursor.execute(
                "SELECT count(*) FROM nodes WHERE json_extract(properties, '$.stream_id') = ?", (sid,)
            ).fetchone()[0]
            e_count = cursor.execute(
                "SELECT count(*) FROM edges WHERE json_extract(properties, '$.stream_id') = ?", (sid,)
            ).fetchone()[0]
            self.assertGreaterEqual(n_count, min_nodes, f"Stream {sid} should have at least {min_nodes} nodes")
            self.assertGreaterEqual(e_count, min_edges, f"Stream {sid} should have at least {min_edges} edges")

    def test_32_vcard_importer(self):
        """Validates vCard parsing, address decomposition, and schema compliance."""
        from import_vcard import build_contacts_graph, parse_vcard_content

        sample_vcard = """BEGIN:VCARD
VERSION:3.0
FN:Arthur Dent
N:Dent;Arthur;;;
ORG:Megadodo Publications
TITLE:Sandwich Maker
EMAIL;TYPE=WORK:arthur@megadodo.com
TEL;TYPE=CELL:+1-415-555-0199
ADR;TYPE=HOME:;;15 Country Lane;Cottington;Wessex;12345;United Kingdom
CATEGORIES:Friends,Travelers
END:VCARD"""

        cards = parse_vcard_content(sample_vcard)
        self.assertEqual(len(cards), 1)
        dataset = build_contacts_graph(cards)

        is_valid, errors, warnings = self.engine.validate_dataset(dataset)
        self.assertTrue(is_valid, f"vCard schema validation failed: {errors}")

        node_types = {n["type"] for n in dataset["nodes"]}
        self.assertIn("Person", node_types)
        self.assertIn("PhoneNumber", node_types)
        self.assertIn("EmailAddress", node_types)
        self.assertIn("DomainName", node_types)
        self.assertIn("PostalAddress", node_types)
        self.assertIn("Street", node_types)
        self.assertIn("City", node_types)
        self.assertIn("StateOrProvince", node_types)
        self.assertIn("Organization", node_types)
        self.assertIn("ContactGroup", node_types)

        edge_rels = {e["relation"] for e in dataset["edges"]}
        self.assertIn("reachable_by", edge_rels)
        self.assertIn("part_of", edge_rels)
        self.assertIn("has_address", edge_rels)
        self.assertIn("composed_of", edge_rels)
        self.assertIn("employed_by", edge_rels)
        self.assertIn("member_of", edge_rels)

    def test_33_vcal_importer(self):
        """Validates iCalendar event parsing, recurrence, time ranges, and attendees."""
        import tempfile

        from import_vcal import build_calendar_graph, parse_calendar_file

        sample_ics = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Calendar//EN
BEGIN:VEVENT
UID:test-event-001@example.com
DTSTART:20260601T140000Z
DTEND:20260601T150000Z
SUMMARY:Project Strategy Sync
DESCRIPTION:Quarterly architecture alignment meeting
LOCATION:Room 404
RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO
ATTENDEE;CN=Arthur Dent:mailto:arthur@megadodo.com
ORGANIZER;CN=Ford Prefect:mailto:ford@megadodo.com
BEGIN:VALARM
TRIGGER:-PT15M
ACTION:DISPLAY
END:VALARM
END:VEVENT
END:VCALENDAR"""

        with tempfile.NamedTemporaryFile(suffix=".ics", delete=False) as f:
            f.write(sample_ics)
            tmp_path = f.name

        try:
            cal_name, events = parse_calendar_file(tmp_path)
            self.assertEqual(len(events), 1)
            dataset = build_calendar_graph(cal_name, events)

            is_valid, errors, warnings = self.engine.validate_dataset(dataset)
            self.assertTrue(is_valid, f"iCal schema validation failed: {errors}")

            node_types = {n["type"] for n in dataset["nodes"]}
            self.assertIn("Calendar", node_types)
            self.assertIn("CalendarEvent", node_types)
            self.assertNotIn("TimeRange", node_types)
            self.assertIn("RecurrenceRule", node_types)
            self.assertIn("EventReminder", node_types)
            self.assertIn("Person", node_types)
            self.assertIn("EmailAddress", node_types)

            cal_event = [n for n in dataset["nodes"] if n["type"] == "CalendarEvent"][0]
            self.assertIn("time_range", cal_event["properties"])
            self.assertIn("start", cal_event["properties"]["time_range"])
            self.assertIn("start_time", cal_event["properties"])

            edge_rels = {e["relation"] for e in dataset["edges"]}
            self.assertIn("part_of", edge_rels)
            self.assertNotIn("occurs_during", edge_rels)
            self.assertIn("repeats_with", edge_rels)
            self.assertIn("has_reminder", edge_rels)
            self.assertIn("has_attendee", edge_rels)
            self.assertIn("organized_by", edge_rels)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_34_email_importer(self):
        """Validates RFC 822 email parsing, senders, recipients, threads, and domains."""
        import tempfile

        from import_email import build_email_graph, parse_email_file

        sample_email = b"""From: Arthur Dent <arthur@megadodo.com>
To: Ford Prefect <ford@megadodo.com>
Cc: Trillian Astra <trillian@magrathea.org>
Subject: Re: Don't Panic Guide Updates
Date: Mon, 1 Jun 2026 10:00:00 +0000
Message-ID: <msg-002@megadodo.com>
In-Reply-To: <msg-001@megadodo.com>

Here are the revised hitchhiker guide sections.
"""

        with tempfile.NamedTemporaryFile(suffix=".eml", delete=False) as f:
            f.write(sample_email)
            tmp_path = f.name

        try:
            msg_data = parse_email_file(tmp_path, mailbox_name="Inbox")
            self.assertIsNotNone(msg_data)
            dataset = build_email_graph([msg_data])

            is_valid, errors, warnings = self.engine.validate_dataset(dataset)
            self.assertTrue(is_valid, f"Email schema validation failed: {errors}")

            node_types = {n["type"] for n in dataset["nodes"]}
            self.assertIn("EmailMessage", node_types)
            self.assertIn("EmailAddress", node_types)
            self.assertIn("EmailThread", node_types)
            self.assertIn("Mailbox", node_types)
            self.assertIn("DomainName", node_types)

            edge_rels = {e["relation"] for e in dataset["edges"]}
            self.assertIn("from_sender", edge_rels)
            self.assertIn("to_recipient", edge_rels)
            self.assertIn("cc_recipient", edge_rels)
            self.assertIn("part_of", edge_rels)
            self.assertIn("in_mailbox", edge_rels)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_35_cross_domain_cypher_queries(self):
        """Executes new Cypher Studio query presets on the real graph database."""
        # Load imported sample datasets to populate test_graph.db
        import os

        base = os.path.dirname(os.path.abspath(__file__))
        self.engine.load_json(os.path.join(base, "datasets", "imports", "contacts_sample.json"))
        self.engine.load_json(os.path.join(base, "datasets", "imports", "calendar_sample.json"))
        self.engine.load_json(os.path.join(base, "datasets", "imports", "email_sample.json"))

        # 1. Event Attendees & Email Addresses
        q14 = """MATCH (ev:CalendarEvent)-[:has_attendee]->(p:Person)-[:reachable_by]->(e:EmailAddress)
                 RETURN ev.title AS event, p.name AS attendee, e.address AS email"""
        res14 = self.engine.execute_cypher(q14)
        self.assertGreater(len(res14.rows), 0, "Query 14 should return attendee emails")

        # 2. Person-to-Person Email Conversations
        q15 = """MATCH (p1:Person)-[:reachable_by]->(e1:EmailAddress)<-[:from_sender]-(m:EmailMessage)-[:to_recipient]->(e2:EmailAddress)<-[:reachable_by]-(p2:Person)
                 RETURN p1.name AS sender, p2.name AS recipient, m.subject AS subject, m.sent_at AS sent_at"""
        res15 = self.engine.execute_cypher(q15)
        self.assertGreater(len(res15.rows), 0, "Query 15 should return person-to-person messages")

        # 3. Emails & Sender Hosting Domains
        q16 = """MATCH (m:EmailMessage)-[:from_sender]->(e:EmailAddress)-[:part_of]->(d:DomainName)
                 RETURN m.subject AS subject, e.address AS sender, d.name AS domain, m.sent_at AS sent_at"""
        res16 = self.engine.execute_cypher(q16)
        self.assertGreater(len(res16.rows), 0, "Query 16 should return email domains")

        # 4. Contacts & Decomposed Addresses
        q17 = """MATCH (p:Person)-[:has_address]->(a:PostalAddress)-[:composed_of]->(c:City)
                 RETURN p.name AS person, a.street_line1 AS street, c.name AS city"""
        res17 = self.engine.execute_cypher(q17)
        self.assertGreater(len(res17.rows), 0, "Query 17 should return decomposed city addresses")

        # 5. Recurring Events & Scheduling Time
        q18 = """MATCH (ev:CalendarEvent)-[:repeats_with]->(r:RecurrenceRule)
                 RETURN ev.title AS event, r.name AS recurrence, ev.start_time AS start_time"""
        res18 = self.engine.execute_cypher(q18)
        self.assertGreater(len(res18.rows), 0, "Query 18 should return recurring calendar events")

    def test_36_domain_filtering_and_memory_capacity(self):
        """Verify GUI domain filtering, increased memory capacity, and cross-domain search."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # 1. Capacity check
        self.assertGreaterEqual(win.MAX_CANVAS_NODES, 2000)
        self.assertTrue(hasattr(win, "spin_max_nodes"))
        self.assertGreaterEqual(win.spin_max_nodes.value(), 2000)

        # 2. Default All Domains load contains calendar, email, and contacts
        win.view.physics_timer.stop()
        types_on_canvas = {item.node_type for item in win.node_items_map.values()}
        self.assertIn("CalendarEvent", types_on_canvas, "All Domains must include CalendarEvent")
        self.assertIn("EmailMessage", types_on_canvas, "All Domains must include EmailMessage")
        self.assertIn("Person", types_on_canvas, "All Domains must include Person")

        # 3. Calendar Stream filtering
        cal_idx = [i for i in range(win.domain_combo.count()) if "calendar" in win.domain_combo.itemText(i).lower()][0]
        win.domain_combo.setCurrentIndex(cal_idx)  # 📅 Calendar
        win.view.physics_timer.stop()
        cal_types = {item.node_type for item in win.node_items_map.values()}
        self.assertIn("CalendarEvent", cal_types)
        self.assertNotIn("TimeRange", cal_types)
        self.assertNotIn("EmailMessage", cal_types, "Calendar stream should not show EmailMessage")

        # 4. Email Stream filtering
        email_idx = [i for i in range(win.domain_combo.count()) if "email" in win.domain_combo.itemText(i).lower()][0]
        win.domain_combo.setCurrentIndex(email_idx)  # ✉️ Email
        win.view.physics_timer.stop()
        email_types = {item.node_type for item in win.node_items_map.values()}
        self.assertIn("EmailMessage", email_types)
        self.assertIn("EmailThread", email_types)
        self.assertNotIn("CalendarEvent", email_types, "Email domain should not show CalendarEvent")

        # 5. Search cross-domain jump
        win.search_input.setText("Dentista")
        win._on_search()
        win.view.physics_timer.stop()
        self.assertEqual(
            win.domain_combo.currentIndex(),
            0,
            "Searching a calendar event from email domain should jump to All Domains",
        )
        self.assertIsNotNone(win.selected_node_item)
        self.assertIn("dentista", win.selected_node_item.name.lower())
        win.close()

    def test_37_schema_stream_nodes_in_graph(self):
        """Verify SchemaStream first-class nodes, defines_type, and defines_relation edges."""
        streams = self.engine.get_schema_streams()
        self.assertGreaterEqual(len(streams), 9, "Expected at least 9 SchemaStream nodes")
        stream_ids = {s["id"] for s in streams}
        self.assertIn("stream_schema_calendar_v1", stream_ids)
        self.assertIn("stream_schema_email_v1", stream_ids)
        self.assertIn("stream_schema_core_v1", stream_ids)
        self.assertIn("stream_schema_contacts_v1", stream_ids)
        self.assertIn("stream_schema_people_and_family_v1", stream_ids)

        # Check declared node types for calendar
        cal_types = self.engine.get_stream_node_types("stream_schema_calendar_v1")
        self.assertIn("CalendarEvent", cal_types)
        self.assertIn("Calendar", cal_types)

        # Check defines_type edges
        defines_edges = self.engine.conn.execute(
            "SELECT COUNT(*) as c FROM edges WHERE relation = 'defines_type';"
        ).fetchone()["c"]
        self.assertGreaterEqual(defines_edges, 30)

        # Check Place is in Contacts & Postal Address, NOT in People & Family
        people_types = self.engine.get_stream_node_types("stream_schema_people_and_family_v1")
        self.assertIn("Person", people_types)
        self.assertNotIn("Place", people_types, "Place should not be defined in People & Family schema")

        contacts_types = self.engine.get_stream_node_types("stream_schema_contacts_v1")
        self.assertIn("Place", contacts_types, "Place should be defined in Contacts & Address schema")
        self.assertIn("PostalAddress", contacts_types)

        # Check defines_relation edges
        defines_rel_edges = self.engine.conn.execute(
            "SELECT COUNT(*) as c FROM edges WHERE relation = 'defines_relation';"
        ).fetchone()["c"]
        self.assertGreaterEqual(defines_rel_edges, 30, "Expected at least 30 defines_relation edges")

        people_rels = self.engine.get_stream_relation_types("stream_schema_people_and_family_v1")
        self.assertIn("child_of", people_rels)
        self.assertIn("spouse_of", people_rels)
        self.assertIn("lives_at", people_rels)
        self.assertIn("sibling_of", people_rels)

        contacts_rels = self.engine.get_stream_relation_types("stream_schema_contacts_v1")
        self.assertIn("has_address", contacts_rels)
        self.assertIn("employed_by", contacts_rels)

        email_rels = self.engine.get_stream_relation_types("stream_schema_email_v1")
        self.assertIn("from_sender", email_rels)
        self.assertIn("to_recipient", email_rels)

        calendar_rels = self.engine.get_stream_relation_types("stream_schema_calendar_v1")
        self.assertIn("occurs_during", calendar_rels)
        self.assertIn("has_attendee", calendar_rels)

    def test_38_dynamic_stream_filtering_no_hardcoding(self):
        """Verify GUI stream dropdown is dynamically populated from SchemaStream nodes and filters correctly."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp(TEST_DB)
        win.view.physics_timer.stop()

        # Check that stream_combo items match graph SchemaStream nodes (plus index 0 Overview)
        streams = self.engine.get_schema_streams()
        self.assertEqual(win.stream_combo.count(), len(streams) + 1)
        self.assertIn("All Streams", win.stream_combo.itemText(0))

        # Test selecting Calendar stream dynamically
        cal_idx = [
            i for i in range(win.stream_combo.count()) if win.stream_combo.itemData(i) == "stream_schema_calendar_v1"
        ][0]
        win.stream_combo.setCurrentIndex(cal_idx)
        win.view.physics_timer.stop()
        cal_canvas_types = {item.node_type for item in win.node_items_map.values()}
        self.assertIn("CalendarEvent", cal_canvas_types)
        self.assertNotIn("TimeRange", cal_canvas_types)
        self.assertNotIn("EmailMessage", cal_canvas_types)

        # Test interactive default_stream initialization
        win_cal = GraphExplorerApp(TEST_DB, default_stream="stream_schema_calendar_v1")
        win_cal.view.physics_timer.stop()
        self.assertEqual(win_cal.stream_combo.currentIndex(), cal_idx)
        self.assertIn("CalendarEvent", {item.node_type for item in win_cal.node_items_map.values()})

    def test_39_topological_auto_collapse(self):
        """Verify progressive hub collapse and chunked expansion."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # 1. chat_obra_casa hub starts collapsed with > 300 spokes in cluster badge
        self.assertIn("chat_obra_casa", win.node_items_map)
        hub = win.node_items_map["chat_obra_casa"]
        self.assertTrue(hub.is_collapsed)
        self.assertGreater(hub.total_cluster_count, 300)
        initial_hidden = len(hub.collapsed_node_ids)
        self.assertGreater(initial_hidden, 300)

        # 2. Initial visible entities include sampled spokes (e.g. 10 CalendarEvents, 10 EmailMessages)
        cal_events = [nid for nid, item in win.node_items_map.items() if item.node_type == "CalendarEvent"]
        self.assertGreaterEqual(len(cal_events), 10)
        emails = [nid for nid, item in win.node_items_map.items() if item.node_type == "EmailMessage"]
        self.assertGreaterEqual(len(emails), 10)

        # 3. Progressive expansion on double-click / toggle: expands exactly 10 nodes
        win._on_toggle_collapse("chat_obra_casa")
        after_first_expand = len(hub.collapsed_node_ids)
        self.assertEqual(initial_hidden - after_first_expand, 10)
        self.assertTrue(hub.is_collapsed)

        # 4. Expand second batch: expands 10 more nodes
        win._on_toggle_collapse("chat_obra_casa")
        after_second_expand = len(hub.collapsed_node_ids)
        self.assertEqual(after_first_expand - after_second_expand, 10)

        # 5. Expand all remaining nodes
        win.expand_all_cluster("chat_obra_casa", confirm=False)
        self.assertFalse(hub.is_collapsed)
        self.assertNotIn("chat_obra_casa", win.collapsed_clusters)

        # 6. Re-collapse all spokes
        win.collapse_node("chat_obra_casa")
        self.assertTrue(hub.is_collapsed)
        self.assertGreater(len(hub.collapsed_node_ids), 300)

    def test_40_stream_dependency_edges_and_topological_sort(self):
        """Verify depends_on relation, stream dependency edges, and Kahn's topological sort."""
        # 1. Check depends_on is in registered relations
        registered = self.engine.get_registered_relations()
        self.assertIn("depends_on", registered)

        # 2. Check get_schema_streams returns dependencies
        streams = {s["id"]: s for s in self.engine.get_schema_streams()}
        self.assertIn("stream_schema_core_v1", streams)
        self.assertEqual(streams["stream_schema_core_v1"]["dependencies"], [])

        # 3. Check specific prerequisite queries
        cal_deps = self.engine.get_stream_dependencies("stream_schema_calendar_v1")
        self.assertIn("stream_schema_core_v1", cal_deps)
        self.assertIn("stream_schema_people_and_family_v1", cal_deps)
        self.assertIn("stream_schema_contacts_v1", cal_deps)
        self.assertIn("stream_schema_email_v1", cal_deps)

        contacts_deps = self.engine.get_stream_dependencies("stream_schema_contacts_v1")
        self.assertIn("stream_schema_core_v1", contacts_deps)
        self.assertIn("stream_schema_people_and_family_v1", contacts_deps)
        self.assertIn("stream_schema_athletics_v1", contacts_deps)
        self.assertIn("stream_schema_telecom_v1", contacts_deps)

        # 4. Check stream dependents (inverse direction)
        core_dependents = self.engine.get_stream_dependents("stream_schema_core_v1")
        self.assertIn("stream_schema_people_and_family_v1", core_dependents)
        self.assertIn("stream_schema_calendar_v1", core_dependents)
        self.assertIn("stream_schema_contacts_v1", core_dependents)

        # 5. Check topological sorting for schema streams
        top_schemas = self.engine.get_streams_in_dependency_order("SchemaStream")
        self.assertGreaterEqual(len(top_schemas), 9)
        self.assertEqual(top_schemas[0], "stream_schema_core_v1", "Core metamodel must be first in topological order")

        # Verify every prerequisite appears strictly before its dependent
        for sid in top_schemas:
            deps = self.engine.get_stream_dependencies(sid)
            for d in deps:
                if d in top_schemas:
                    self.assertLess(
                        top_schemas.index(d),
                        top_schemas.index(sid),
                        f"Prerequisite stream {d} must precede dependent {sid} in loading order",
                    )

        # 6. Check data stream dependencies
        # In temporary engine, load sample import datasets
        import glob
        import tempfile

        from graph_engine import GraphEngine

        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            temp_engine = GraphEngine(tmp.name)
            temp_engine.init_schema()
            temp_engine.load_bootstrap_ontology()

            for f in sorted(glob.glob("datasets/imports/*.json")):
                temp_engine.load_json(f)

            contacts_data_deps = temp_engine.get_stream_dependencies("stream_data_contacts_v1")
            self.assertIn("stream_schema_contacts_v1", contacts_data_deps)

            cal_data_deps = temp_engine.get_stream_dependencies("stream_data_calendar_v1")
            self.assertIn("stream_schema_calendar_v1", cal_data_deps)

            email_data_deps = temp_engine.get_stream_dependencies("stream_data_email_v1")
            self.assertIn("stream_schema_email_v1", email_data_deps)

            # Topological order with all streams
            top_all = temp_engine.get_streams_in_dependency_order(None)
            for sid in top_all:
                deps = temp_engine.get_stream_dependencies(sid)
                for d in deps:
                    if d in top_all:
                        self.assertLess(top_all.index(d), top_all.index(sid))
            temp_engine.close()

    def test_41_schema_packaged_queries_and_execution(self):
        """Verify schema-packaged NamedQuery ingestion, parameter substitution, named execution, and UI studio binding."""
        from cypher_engine import substitute_cypher_params

        # 1. Parameter substitution engine tests
        template = "MATCH (p:Person) WHERE p.name = $name AND p.age >= $age AND p.active = $active RETURN p"
        sub = substitute_cypher_params(template, {"name": "Alice O'Connor", "age": 30, "active": True})
        self.assertEqual(
            sub,
            "MATCH (p:Person) WHERE p.name = 'Alice O\\'Connor' AND p.age >= 30 AND p.active = true RETURN p",
        )

        # 2. Ingested queries across schemas
        queries = self.engine.get_schema_queries()
        self.assertGreaterEqual(len(queries), 27)

        # Verify all queries have required fields
        for q in queries:
            self.assertTrue(q["id"])
            self.assertTrue(q["name"])
            self.assertIn("cypher", q)
            self.assertIn("params", q)
            self.assertIn("stream_id", q)
            self.assertIn("stream_name", q)

        # 3. Stream filtering
        fam_queries = self.engine.get_schema_queries(stream_id="stream_schema_people_and_family_v1")
        self.assertEqual(len(fam_queries), 8)
        fam_names = {q["name"] for q in fam_queries}
        self.assertIn("Immediate Kinship", fam_names)
        self.assertIn("Spouses (Undirected)", fam_names)
        self.assertIn("Family Daughters (Macro)", fam_names)
        self.assertIn("Siblings (Shared Parents)", fam_names)
        self.assertIn("All Reachable Kin (Variable Hops)", fam_names)
        self.assertIn("First Cousins", fam_names)
        self.assertIn("family.blood_relatives", fam_names)
        self.assertIn("family.reachable_kin", fam_names)

        # 4. (SchemaStream)-[:defines_query]->(NamedQuery) edges
        query_edges = self.engine.conn.execute(
            "SELECT count(*) as c FROM edges WHERE relation = 'defines_query';"
        ).fetchone()["c"]
        self.assertGreaterEqual(query_edges, 27)

        # 5. Query lookup by name / ID
        q_by_name = self.engine.get_query_by_name("Immediate Kinship")
        self.assertIsNotNone(q_by_name)
        self.assertEqual(q_by_name["id"], "query_family_immediate_kin")

        q_by_id = self.engine.get_query_by_name("query_family_immediate_kin")
        self.assertIsNotNone(q_by_id)
        self.assertEqual(q_by_id["name"], "Immediate Kinship")

        q_case_insensitive = self.engine.get_query_by_name("immediate kinship")
        self.assertIsNotNone(q_case_insensitive)

        # 6. Execute named query with parameter overrides
        res = self.engine.execute_named_query("Immediate Kinship", {"first_name": "Jeff"})
        self.assertIn("me", res.columns)
        self.assertIn("relative", res.columns)

        # Nonexistent query raises ValueError
        with self.assertRaises(ValueError):
            self.engine.execute_named_query("NonExistentQueryXYZ")

        # 7. Cypher Studio UI integration
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # Stream combo populated
        self.assertGreaterEqual(win.combo_query_stream.count(), 10)  # "All Streams" + 9 schemas
        self.assertGreaterEqual(win.combo_cypher_templates.count(), 27)

        # Filter by Family stream
        fam_idx = -1
        for i in range(win.combo_query_stream.count()):
            if win.combo_query_stream.itemData(i) == "stream_schema_people_and_family_v1":
                fam_idx = i
                break
        self.assertNotEqual(fam_idx, -1)
        win.combo_query_stream.setCurrentIndex(fam_idx)

        # Query dropdown should now be filtered to 6 family queries + 1 query function (+1 placeholder)
        self.assertEqual(win.combo_cypher_templates.count(), 8)

        # Select "Immediate Kinship"
        kin_idx = -1
        for i in range(win.combo_cypher_templates.count()):
            data = win.combo_cypher_templates.itemData(i)
            if data and data.get("id") == "query_family_immediate_kin":
                kin_idx = i
                break
        self.assertNotEqual(kin_idx, -1)
        win.combo_cypher_templates.setCurrentIndex(kin_idx)

        # Verify parameter panel is visible and contains $first_name input
        self.assertFalse(win.box_params.isHidden())
        self.assertIn("first_name", win.param_inputs)
        self.assertEqual(win.param_inputs["first_name"].text(), "Jeff")
        self.assertIn("'Jeff'", win.txt_cypher_input.toPlainText())

        # Live edit parameter input
        win.param_inputs["first_name"].setText("Danielle")
        self.assertIn("'Danielle'", win.txt_cypher_input.toPlainText())

        # Run query via UI button
        win._on_run_cypher()
        self.assertIn("rows returned", win.lbl_cypher_status.text())
        self.assertGreater(win.table_cypher_results.rowCount(), 0)

    def test_34_personal_archive_schemas(self):
        """Validates the 5 new ontology schema streams for personal archive modeling."""
        # 1. Verify schema streams are loaded
        streams = {s["id"]: s for s in self.engine.get_schema_streams()}
        self.assertIn("stream_schema_filesystem_and_media_v1", streams)
        self.assertIn("stream_schema_property_and_assets_v1", streams)
        self.assertIn("stream_schema_contracts_and_proposals_v1", streams)
        self.assertIn("stream_schema_insurance_v1", streams)
        self.assertIn("stream_schema_finance_v1", streams)

        # 2. Verify registered NodeTypes and Edge Relations
        vocab = self.engine.get_schema_vocabulary()
        node_types = set(vocab["node_types"])
        expected_types = {
            "Folder", "File", "Image", "Model3D",
            "Property", "RealEstateProperty", "Structure", "Zone",
            "Quote", "QuoteOption", "Contract", "ContractParty", "Invoice",
            "InsuranceQuote", "InsurancePolicy", "Coverage", "Insurer", "InsuranceBroker",
            "FinancialInstitution", "FinancialAccount", "CryptoAddress", "Payment",
            "TelecomCarrier"
        }
        for et in expected_types:
            self.assertIn(et, node_types, f"Expected NodeType {et} not found in vocabulary")

        edge_relations = set(vocab["edge_relations"])
        expected_relations = {
            "owns", "owned_by", "part_of", "has_part", "composed_of",
            "evidenced_by", "evidences",
            "has_party", "party_in", "party_entity", "acts_as_party", "party_to", "has_direct_party",
            "references", "referenced_by", "fulfills_quote", "fulfilled_by", "bills_for", "billed_in",
            "underwritten_by", "underwrites", "brokered_by", "brokers",
            "insures", "insured_by",
            "has_coverage", "coverage_of",
            "manages", "managed_by",
            "source", "source_for", "destination", "destination_for",
            "subclass_of", "has_subclass",
            "pays_for", "paid_by", "transferred_to", "received_transfer_from"
        }
        for er in expected_relations:
            self.assertIn(er, edge_relations, f"Expected relation {er} not found in vocabulary")

        # 3. Insert end-to-end multi-stream test scenario
        # Filesystem
        self.engine.upsert_node("fld_durham", "Folder", "durham", {"path": "~/family/home/durham", "name": "durham"})
        self.engine.upsert_node("file_quote_pdf", "File", "dickerson-estimate.pdf", {
            "path": "~/family/home/durham/dickerson-estimate.pdf",
            "filename": "dickerson-estimate.pdf",
            "extension": "pdf",
            "byte_size": 245000,
            "mime_type": "application/pdf"
        })
        self.engine.upsert_node("doc_canonical_quote", "Document", "Dickerson Fencing Estimate Q26-08072", {
            "title": "Dickerson Fencing Estimate Q26-08072",
            "file_path": "~/family/home/durham/dickerson-estimate.pdf"
        })
        self.engine.upsert_edge("file_quote_pdf", "fld_durham", "part_of", {})
        self.engine.upsert_edge("doc_canonical_quote", "fld_durham", "part_of", {})

        # Generic Property & RealEstateProperty & Structure & Zone
        self.engine.upsert_node("person_me", "Person", "Jeff Weiss", {
            "first_name": "Jeff", "last_name": "Weiss"
        })
        self.engine.upsert_node("prop_pickett", "RealEstateProperty", "3614 Pickett Rd", {
            "name": "3614 Pickett Rd", "property_type": "single_family",
            "acquisition_date": "2020-06-15T00:00:00Z", "acquisition_price": 540000.0, "currency": "USD"
        })
        self.engine.upsert_node("struct_house", "Structure", "Main House", {
            "name": "Main House", "structure_type": "main_house", "square_feet": 3200.0
        })
        self.engine.upsert_node("zone_yard", "Zone", "Backyard Perimeter", {
            "name": "Backyard Perimeter", "floor_level": "outdoor"
        })
        self.engine.upsert_edge("struct_house", "prop_pickett", "part_of", {})
        self.engine.upsert_edge("zone_yard", "prop_pickett", "part_of", {})
        self.engine.upsert_edge("person_me", "prop_pickett", "owns", {})

        # Contractor & Proposal
        self.engine.upsert_node("org_dickerson", "Organization", "Dickerson Fencing LLC", {})
        self.engine.upsert_node("quote_fence", "Quote", "Aluminum Fence Installation", {
            "title": "Aluminum Fence Installation", "quote_number": "Q26-08072",
            "total_amount": 7832.0, "currency": "USD", "status": "accepted"
        })
        self.engine.upsert_node("opt_fence_line", "QuoteOption", "Aluminum Fence 240ft", {
            "name": "Aluminum Fence 240ft", "amount": 7832.0, "currency": "USD", "is_selected": True
        })
        self.engine.upsert_edge("opt_fence_line", "quote_fence", "part_of", {})
        self.engine.upsert_edge("quote_fence", "prop_pickett", "references", {})
        self.engine.upsert_edge("quote_fence", "doc_canonical_quote", "evidenced_by", {})

        # Contract Parties
        self.engine.upsert_node("party_contractor", "ContractParty", "Party: Contractor", {"role": "Contractor"})
        self.engine.upsert_node("party_client", "ContractParty", "Party: Client", {"role": "Client"})
        self.engine.upsert_edge("quote_fence", "party_contractor", "has_party", {})
        self.engine.upsert_edge("quote_fence", "party_client", "has_party", {})
        self.engine.upsert_edge("party_contractor", "org_dickerson", "party_entity", {})
        self.engine.upsert_edge("party_client", "person_me", "party_entity", {})

        # Finance & Payment (with generic source/destination/manages)
        self.engine.upsert_node("bank_fidelity", "FinancialInstitution", "Fidelity Investments", {})
        self.engine.upsert_node("acc_checking", "FinancialAccount", "Checking Account", {
            "name": "Checking Account", "mask": "...4321", "currency": "USD"
        })
        self.engine.upsert_node("acc_contractor", "FinancialAccount", "Dickerson Operating", {
            "name": "Dickerson Operating", "currency": "USD"
        })
        self.engine.upsert_edge("bank_fidelity", "acc_checking", "manages", {})
        self.engine.upsert_edge("person_me", "acc_checking", "owns", {})
        self.engine.upsert_edge("org_dickerson", "acc_contractor", "owns", {})

        self.engine.upsert_node("pay_fence_deposit", "Payment", "Payment: 7832.0 USD", {
            "amount": 7832.0, "currency": "USD", "payment_date": "2026-08-15T14:30:00Z",
            "payment_method": "ach", "status": "completed"
        })
        self.engine.upsert_edge("pay_fence_deposit", "acc_checking", "source", {})
        self.engine.upsert_edge("pay_fence_deposit", "acc_contractor", "destination", {})
        self.engine.upsert_edge("pay_fence_deposit", "opt_fence_line", "pays_for", {})
        self.engine.upsert_edge("pay_fence_deposit", "doc_canonical_quote", "evidenced_by", {})

        # 4. Test Packaged Queries & Cypher Execution
        # (a) Unix-style fs_find
        res_find = self.engine.execute_named_query("Find Files by Name Pattern", {
            "folder_path": "~/family/home/durham",
            "name_pattern": "dickerson"
        })
        self.assertEqual(len(res_find.rows), 2)
        find_paths = [r["path"] for r in res_find.rows if r.get("path")]
        self.assertIn("~/family/home/durham/dickerson-estimate.pdf", find_paths)

        # (b) Quotes referencing Property
        res_prop_quote = self.engine.execute_named_query("Quotes and Proposals by Property", {})
        prop_titles = [r["quote_title"] for r in res_prop_quote.rows]
        self.assertIn("Aluminum Fence Installation", prop_titles)

        # (c) Contracts/Quotes by Party Role
        res_roles = self.engine.execute_cypher(
            "MATCH (q:Quote)-[:has_party]->(cp:ContractParty)-[:party_entity]->(e) "
            "WHERE cp.role = 'Contractor' "
            "RETURN q.title AS quote, e.name AS contractor"
        )
        self.assertEqual(len(res_roles.rows), 1)
        self.assertEqual(res_roles.rows[0]["contractor"], "Dickerson Fencing LLC")

        # (d) Payments by Purpose (via generic source & destination)
        res_pay = self.engine.execute_named_query("Payments by Purpose and Accounts", {})
        self.assertGreaterEqual(len(res_pay.rows), 1)
        pay_rec = [r for r in res_pay.rows if r.get("item_name") == "Aluminum Fence 240ft"][0]
        self.assertEqual(pay_rec["amount"], 7832.0)
        self.assertEqual(pay_rec["from_account"], "Checking Account")
        self.assertEqual(pay_rec["to_payee"], "Dickerson Operating")

        # (e) DerivedRelation: transferred_to macro (using source and destination)
        res_transfer = self.engine.execute_cypher(
            "MATCH (src:FinancialAccount)-[:transferred_to]->(dst:FinancialAccount) "
            "RETURN src.name AS sender_account, dst.name AS receiver_account"
        )
        self.assertEqual(len(res_transfer.rows), 1)
        self.assertEqual(res_transfer.rows[0]["sender_account"], "Checking Account")
        self.assertEqual(res_transfer.rows[0]["receiver_account"], "Dickerson Operating")

        # (f) Accounts managed_by Financial Institution
        res_inst = self.engine.execute_named_query("Accounts by Financial Institution", {})
        self.assertGreaterEqual(len(res_inst.rows), 1)
        self.assertEqual(res_inst.rows[0]["institution"], "Fidelity Investments")
        self.assertEqual(res_inst.rows[0]["account_name"], "Checking Account")

        # (g) DerivedRelation: party_to macro
        res_party_to = self.engine.execute_cypher(
            "MATCH (p:Person)-[:party_to]->(q:Quote) "
            "RETURN p.name AS person, q.title AS quote"
        )
        self.assertEqual(len(res_party_to.rows), 1)
        self.assertEqual(res_party_to.rows[0]["quote"], "Aluminum Fence Installation")

        # (h) Provenance: facts evidenced_by canonical document
        res_ev = self.engine.execute_cypher(
            "MATCH (entity)-[:evidenced_by]->(doc:Document) "
            "RETURN entity.type AS type, entity.name AS name, doc.title AS document"
        )
        ev_types = {r["type"] for r in res_ev.rows}
        self.assertIn("Quote", ev_types)
        self.assertIn("Payment", ev_types)

    def test_35_gui_db_change_detection_and_refresh(self):
        """Validates manual refresh button, F5/Ctrl+R shortcuts, and automatic PRAGMA data_version detection."""
        import sqlite3

        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # 1. Verify refresh shortcuts exist and are bound
        self.assertEqual(win._shortcut_f5.key().toString(), "F5")
        self.assertEqual(win._shortcut_ctrl_r.key().toString(), "Ctrl+R")

        # 2. Verify obsolete relation types (from_source, to_destination, held_at, applies_to_asset) are not present
        registered_rels = win.engine.get_registered_relations()
        self.assertNotIn("from_source", registered_rels)
        self.assertNotIn("to_destination", registered_rels)
        self.assertNotIn("held_at", registered_rels)
        self.assertNotIn("applies_to_asset", registered_rels)
        self.assertIn("source", registered_rels)
        self.assertIn("destination", registered_rels)
        self.assertIn("manages", registered_rels)

        # 3. Test manual refresh_from_db
        win.refresh_from_db(force_reload=True)
        self.assertIn("Refreshed", win.lbl_canvas_status.text())

        # 4. Test automatic external database change detection
        v_initial = win._last_data_version
        other_conn = sqlite3.connect("graph.db")
        other_conn.execute("UPDATE nodes SET name = name WHERE id = 'person_me';")
        other_conn.commit()
        other_conn.close()

        # Polling data_version detects the external commit
        win._check_db_data_version()
        self.assertNotEqual(win._last_data_version, v_initial)
        self.assertTrue(win._debounce_refresh_timer.isActive())

        win.close()

    def test_36_boundary_and_external_neighbors_loading(self):
        """Validates cross-stream boundary clustering, Boundary dropdown modes, and external neighbor loading."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # Switch to Schema View
        schema_idx = win.mode_combo.findText("Schema / Metamodel Only")
        win.mode_combo.setCurrentIndex(schema_idx)

        # Select Personal Finance & Payments stream
        stream_combo = getattr(win, "stream_combo", None) or getattr(win, "domain_combo", None)
        finance_idx = -1
        for i in range(stream_combo.count()):
            if "stream_schema_finance_v1" == stream_combo.itemData(i):
                finance_idx = i
                break
        self.assertGreater(finance_idx, 0, "Finance stream not found in dropdown")
        stream_combo.setCurrentIndex(finance_idx)

        # 1. Test Default Mode: Boundary: Collapsed
        self.assertEqual(win.combo_boundary.currentData(), "collapsed")
        # In Finance schema: node_financial_institution connects to node_organization (external) via composed_of
        self.assertIn("node_financial_institution", win.node_items_map)
        fi_item = win.node_items_map["node_financial_institution"]
        self.assertTrue(fi_item.is_collapsed)
        self.assertTrue(getattr(fi_item, "is_external_cluster", False))
        self.assertIn("node_organization", fi_item.collapsed_node_ids)

        # node_organization should NOT be on canvas yet
        self.assertNotIn("node_organization", win.node_items_map)

        # node_payment also has external boundary nodes (Person, Organization, Invoice, Quote, etc.)
        self.assertIn("node_payment", win.node_items_map)
        pmt_item = win.node_items_map["node_payment"]
        self.assertTrue(pmt_item.is_collapsed)
        self.assertGreater(len(pmt_item.collapsed_node_ids), 0)

        # 2. Test expand_node on collapsed boundary hub
        win.expand_node("node_financial_institution")
        self.assertFalse(fi_item.is_collapsed)
        self.assertIn("node_organization", win.node_items_map)
        org_item = win.node_items_map["node_organization"]
        self.assertTrue(getattr(org_item, "is_external_boundary", False))

        # Verify composed_of edge is rendered connecting them
        has_composed_edge = any(
            (e.source_node == fi_item and e.target_node == org_item and e.relation == "composed_of")
            or (e.source_node == org_item and e.target_node == fi_item and e.relation == "composed_of")
            for e in fi_item.edges
        )
        self.assertTrue(has_composed_edge, "Expected composed_of edge between FinancialInstitution and Organization")

        # 3. Test get_external_neighbors on a node
        ext_nbrs = win.get_external_neighbors("node_financial_account")
        # In SQLite, node_financial_account connects to Person and Organization via 'owns'
        # Since Organization is now on canvas, ext_nbrs should include Person!
        ext_ids = [n["node_id"] for n in ext_nbrs]
        self.assertIn("node_person", ext_ids)

        # 4. Test expand_external_neighbors on node_financial_account
        added = win.expand_external_neighbors("node_financial_account", candidate_ids=["node_person"])
        self.assertIn("node_person", added)
        self.assertIn("node_person", win.node_items_map)
        person_item = win.node_items_map["node_person"]
        self.assertTrue(getattr(person_item, "is_external_boundary", False))

        # 5. Test Boundary Mode: Visible
        win.combo_boundary.setCurrentIndex(win.combo_boundary.findData("visible"))
        self.assertEqual(win.combo_boundary.currentData(), "visible")
        # In Visible mode, external boundary nodes are loaded directly onto canvas
        self.assertIn("node_organization", win.node_items_map)
        self.assertTrue(getattr(win.node_items_map["node_organization"], "is_external_boundary", False))
        self.assertIn("node_person", win.node_items_map)
        self.assertTrue(getattr(win.node_items_map["node_person"], "is_external_boundary", False))

        # 6. Test Boundary Mode: Hidden
        win.combo_boundary.setCurrentIndex(win.combo_boundary.findData("hidden"))
        self.assertEqual(win.combo_boundary.currentData(), "hidden")
        # In Hidden mode, boundary nodes are not loaded and core nodes are not collapsed with boundary badges
        self.assertNotIn("node_organization", win.node_items_map)
        self.assertNotIn("node_person", win.node_items_map)
        fi_hidden = win.node_items_map.get("node_financial_institution")
        self.assertIsNotNone(fi_hidden)
        self.assertFalse(fi_hidden.is_collapsed)

        win.close()

    def test_37_node_click_priority_and_drag_physics(self):
        """Validates that nodes have strict click focus priority over underlying edges, and dragging has live physics."""
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp
        from gui.items import EdgeItem, NodeItem

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # 1. Verify Z-value hierarchy: NodeItem strictly above EdgeItem
        node_a = NodeItem("node_test_a", "TestType", "Node A", {})
        node_b = NodeItem("node_test_b", "TestType", "Node B", {})
        edge = EdgeItem(node_a, node_b, "relates_to", {})

        # Base Z values
        self.assertEqual(node_a.zValue(), 10)
        self.assertEqual(edge.zValue(), 1)
        self.assertGreater(node_a.zValue(), edge.zValue())

        # Hovered Z values
        edge.hoverEnterEvent(None)
        self.assertEqual(edge.zValue(), 4)
        self.assertGreater(node_a.zValue(), edge.zValue())

        # Selected Z values
        edge.setSelected(True)
        self.assertEqual(edge.zValue(), 3)
        self.assertGreater(node_a.zValue(), edge.zValue())

        node_a.setSelected(True)
        self.assertEqual(node_a.zValue(), 15)
        self.assertGreater(node_a.zValue(), edge.zValue())

        # 2. Test Hit Priority: Node item over underlying edge
        # Position node_a at (0, 100) and node_b at (200, 100). Place intermediate node_c at (100, 100)
        # where edge passes directly beneath node_c!
        node_c = NodeItem("node_test_c", "TestType", "Node C", {})
        win.scene.addItem(node_a)
        win.scene.addItem(node_b)
        win.scene.addItem(node_c)
        win.scene.addItem(edge)

        node_a.setPos(0, 100)
        node_b.setPos(200, 100)
        node_c.setPos(100, 100)
        edge.adjust()

        # Check view position of node_c
        c_view_pos = win.view.mapFromScene(node_c.pos())
        c_global_pos = win.view.mapToGlobal(c_view_pos)
        items_at_c = win.view.items(c_view_pos)
        self.assertIn(node_c, items_at_c)
        self.assertIn(edge, items_at_c)

        # Simulate left-click directly on node_c
        selected_nodes = []
        selected_edges = []
        win.view.node_selected.connect(lambda n: selected_nodes.append(n))
        win.view.edge_selected.connect(lambda e: selected_edges.append(e))

        press_ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(c_view_pos),
            QPointF(c_view_pos),
            QPointF(c_global_pos),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        win.view.mousePressEvent(press_ev)

        # Node C MUST be selected, and Edge MUST NOT be selected
        self.assertTrue(node_c.isSelected())
        self.assertFalse(edge.isSelected())
        self.assertEqual(len(selected_nodes), 1)
        self.assertEqual(selected_nodes[0], node_c)
        self.assertEqual(len(selected_edges), 0)
        self.assertEqual(win.view.dragged_node, node_c)

        # 3. Test Live Drag Physics
        # Before drag starts, is_node_dragging is False
        self.assertFalse(win.view.is_node_dragging)

        # Move mouse > 3px to trigger dragging
        move_pos = QPointF(c_view_pos.x() + 25, c_view_pos.y() + 25)
        move_gp = QPointF(c_global_pos.x() + 25, c_global_pos.y() + 25)
        move_ev = QMouseEvent(
            QEvent.Type.MouseMove,
            move_pos,
            move_pos,
            move_gp,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        win.view.mouseMoveEvent(move_ev)

        # Dragging is active, node is pinned, physics timer is running
        self.assertTrue(win.view.is_node_dragging)
        self.assertTrue(node_c.is_pinned)
        self.assertTrue(win.view.physics_timer.isActive())
        self.assertGreaterEqual(win.view.physics_steps, 80)

        # 4. Test Release smooth settling
        release_ev = QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            move_pos,
            move_pos,
            move_gp,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        win.view.mouseReleaseEvent(release_ev)

        # Dragging flag cleared, dragged_node cleared, but physics continues settling
        self.assertFalse(win.view.is_node_dragging)
        self.assertIsNone(win.view.dragged_node)
        self.assertTrue(win.view.physics_timer.isActive())
        self.assertGreaterEqual(win.view.physics_steps, 90)

        win.view.physics_timer.stop()
        win.close()

    def test_38_valuetype_collapse_and_expand_stability(self):
        """Validates that collapsing and expanding high-degree ValueType nodes (like String) does not crash or corrupt the scene."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        app = QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db", default_stream="all")
        win.load_graph_data(mode="schema")
        app.processEvents()

        val_string = win.node_items_map.get("val_string")
        self.assertIsNotNone(val_string, "val_string should exist in schema mode")
        initial_edges = len(val_string.edges)
        self.assertGreater(initial_edges, 20, "val_string should have many field connections")
        initial_node_count = len(win.node_items_map)

        # 1. Collapse val_string with > 60 incident spokes
        win.collapse_node("val_string")
        for _ in range(25):
            app.processEvents()

        self.assertTrue(val_string.is_collapsed)
        self.assertIn("val_string", win.collapsed_clusters)
        collapsed_spokes_count = len(win.collapsed_clusters["val_string"])
        self.assertGreater(collapsed_spokes_count, 20)
        self.assertEqual(len(win.node_items_map), initial_node_count - collapsed_spokes_count)

        # 2. Progressive chunked expansion (10 nodes)
        win.expand_node("val_string", count=10)
        for _ in range(25):
            app.processEvents()

        self.assertTrue(val_string.is_collapsed)
        self.assertEqual(len(win.collapsed_clusters["val_string"]), collapsed_spokes_count - 10)
        self.assertEqual(len(win.node_items_map), initial_node_count - collapsed_spokes_count + 10)

        # 3. Full expansion of remaining cluster
        win.expand_node("val_string", count=None)
        for _ in range(25):
            app.processEvents()

        self.assertFalse(val_string.is_collapsed)
        self.assertNotIn("val_string", win.collapsed_clusters)
        self.assertEqual(len(win.node_items_map), initial_node_count)

        win.view.physics_timer.stop()
        win.close()

    def test_42_cousins_and_reachable_kin_queries(self):
        """Validates that reachable kin query traverses up to 6 hops reaching cousins, and validates First Cousins query and sibling_of shortcut."""
        from graph_engine import GraphEngine

        engine = GraphEngine("graph.db")

        # 1. Check rel_sibling_of exists in schema vocabulary
        vocab = engine.get_schema_vocabulary()
        self.assertIn("sibling_of", vocab["edge_relations"])

        sibling_node = engine.conn.execute("SELECT properties FROM nodes WHERE id = 'rel_sibling_of';").fetchone()
        self.assertIsNotNone(sibling_node)
        s_props = json.loads(sibling_node["properties"])
        self.assertTrue(s_props.get("symmetric"))

        # 2. Test query_family_reachable_kin from Serena
        q_kin = engine.conn.execute("SELECT properties FROM nodes WHERE id = 'query_family_reachable_kin';").fetchone()
        self.assertIsNotNone(q_kin)
        kin_cypher = json.loads(q_kin["properties"])["cypher"]
        res_kin = engine.execute_cypher(kin_cypher, {"first_name": "Serena"})

        kin_map = {r["relative"]: r for r in res_kin.rows}
        dani_key = "Danielle Duma Weiss" if "Danielle Duma Weiss" in kin_map else "Danielle Duma"
        self.assertIn(dani_key, kin_map)
        self.assertEqual(kin_map[dani_key]["hops"], 1)

        self.assertIn("Cristiano Duma", kin_map)
        self.assertEqual(kin_map["Cristiano Duma"]["hops"], 3)

        # Serena's cousin Nina Duma must be reached
        self.assertIn("Nina Duma", kin_map)
        self.assertEqual(kin_map["Nina Duma"]["hops"], 4)

        # Extended relatives within 6 hops
        self.assertIn("Irwin Deutsch", kin_map)
        self.assertIn("Linda Korn", kin_map)
        self.assertIn("Lauren Korn", kin_map)

        # 3. Test query_family_cousins ("First Cousins")
        q_cousins = engine.conn.execute("SELECT properties FROM nodes WHERE id = 'query_family_cousins';").fetchone()
        self.assertIsNotNone(q_cousins)
        cousins_cypher = json.loads(q_cousins["properties"])["cypher"]
        res_cousins = engine.execute_cypher(cousins_cypher, {"first_name": "Serena"})

        self.assertGreaterEqual(len(res_cousins.rows), 1)
        cousin_row = next(r for r in res_cousins.rows if r["cousin"] == "Nina Duma")
        self.assertEqual(cousin_row["aunt_or_uncle"], "Cristiano Duma")
        self.assertIn(cousin_row["grandparent"], ("Zenilda Duma", "LEONIS DUMA", "Leonis Duma"))

        # 4. Test sibling_of shortcut when parents are unmodeled (in-memory graph)
        mem_engine = GraphEngine(":memory:")
        with open("schema.sql") as f:
            mem_engine.conn.executescript(f.read())
        mem_engine.load_bootstrap_ontology()
        mem_engine.upsert_node("p_a", "Person", "Parent A", {"first_name": "ParentA"})
        mem_engine.upsert_node("p_b", "Person", "Parent B", {"first_name": "ParentB"})
        mem_engine.upsert_node("c_a", "Person", "Child A", {"first_name": "ChildA"})
        mem_engine.upsert_node("c_b", "Person", "Child B", {"first_name": "ChildB"})

        # Direct sibling edge between parents (no grandparents modeled)
        mem_engine.upsert_edge("p_a", "p_b", "sibling_of")
        mem_engine.upsert_edge("c_a", "p_a", "child_of")
        mem_engine.upsert_edge("c_b", "p_b", "child_of")

        res_shortcut = mem_engine.execute_cypher(kin_cypher, {"first_name": "ChildA"})
        shortcut_relatives = {r["relative"]: r for r in res_shortcut.rows}
        self.assertIn("Child B", shortcut_relatives)
        self.assertEqual(shortcut_relatives["Child B"]["hops"], 3)
        self.assertIn("sibling_of", shortcut_relatives["Child B"]["steps"])

    def test_43_cypher_path_summaries_and_kinship_calculator(self):
        """Validates PathSummary schema ingestion, Cypher pattern matching against paths, and universal kinship calculation."""
        from cypher_engine import calculate_kinship_summary, compute_kinship_coordinates
        from graph_engine import GraphEngine

        engine = GraphEngine("graph.db")

        # 1. Verify PathSummary nodes and schema ingestion
        summaries = engine.get_path_summaries()
        self.assertGreaterEqual(len(summaries), 30)
        summary_names = {s["name"] for s in summaries}
        self.assertIn("brother", summary_names)
        self.assertIn("sister", summary_names)
        self.assertIn("mother_in_law", summary_names)
        self.assertIn("father_in_law", summary_names)
        self.assertIn("niece", summary_names)
        self.assertIn("nephew", summary_names)
        self.assertIn("first_cousin", summary_names)

        # Verify defines_summary edges in SQLite
        summary_edges = engine.conn.execute(
            "SELECT count(*) as c FROM edges WHERE relation = 'defines_summary';"
        ).fetchone()["c"]
        self.assertGreaterEqual(summary_edges, 30)

        # 2. Test live reachable kin query with r.summary and delegated procedure
        q_kin = engine.conn.execute("SELECT properties FROM nodes WHERE id = 'query_family_reachable_kin';").fetchone()
        self.assertIsNotNone(q_kin)
        kin_cypher = json.loads(q_kin["properties"])["cypher"]
        q_func = engine.conn.execute("SELECT properties FROM nodes WHERE id = 'func_family_reachable_kin';").fetchone()
        self.assertIsNotNone(q_func)
        func_cypher = json.loads(q_func["properties"])["cypher"]
        self.assertIn("r.summary", func_cypher)
        self.assertIn("family.reachable_kin", kin_cypher)

        res_kin = engine.execute_cypher(kin_cypher, {"first_name": "Serena"})
        kin_map = {r["relative"]: r for r in res_kin.rows}

        # Check path summaries returned for Serena's relatives
        self.assertEqual(kin_map["Gustavo Weiss"]["relationship"], "brother")
        self.assertEqual(kin_map["Nina Duma"]["relationship"], "first_cousin")
        self.assertEqual(kin_map["Cristiano Duma"]["relationship"], "uncle")
        self.assertEqual(kin_map["Brian Sokolow"]["relationship"], "1st_cousin_once_removed")
        self.assertEqual(kin_map["Linda Korn"]["relationship"], "great_aunt")
        self.assertEqual(kin_map["Irwin Deutsch"]["relationship"], "great_grandfather")

        # Check path summaries returned for Jeff's relatives
        res_jeff = engine.execute_cypher(kin_cypher, {"first_name": "Jeff"})
        jeff_map = {r["relative"]: r for r in res_jeff.rows}
        self.assertEqual(jeff_map["Serena Weiss"]["relationship"], "daughter")
        self.assertEqual(jeff_map["Gustavo Weiss"]["relationship"], "son")
        dani_key = "Danielle Duma Weiss" if "Danielle Duma Weiss" in jeff_map else "Danielle Duma"
        self.assertEqual(jeff_map[dani_key]["relationship"], "wife")
        self.assertEqual(jeff_map["David Weiss"]["relationship"], "father")
        self.assertEqual(jeff_map["Susan Weiss"]["relationship"], "mother")
        self.assertEqual(jeff_map["Lisa Weiss"]["relationship"], "sister")
        self.assertEqual(jeff_map["Cristiano Duma"]["relationship"], "brother_in_law")
        self.assertEqual(jeff_map["Zenilda Duma"]["relationship"], "mother_in_law")
        leonis_key = "Leonis Duma" if "Leonis Duma" in jeff_map else "LEONIS DUMA"
        self.assertEqual(jeff_map[leonis_key]["relationship"], "father_in_law")
        self.assertEqual(jeff_map["Nina Duma"]["relationship"], "niece")
        self.assertEqual(jeff_map["Kamille Cunha"]["relationship"], "sister_in_law")

        # 3. Test mathematical kinship coordinate calculator directly
        # u=2, d=2 -> 1st cousin
        self.assertEqual(calculate_kinship_summary(2, 2, "male"), "1st_cousin")
        # u=3, d=3 -> 2nd cousin
        self.assertEqual(calculate_kinship_summary(3, 3, "female"), "2nd_cousin")
        # u=2, d=3 -> 1st cousin once removed (descendant)
        self.assertEqual(calculate_kinship_summary(2, 3, "male"), "1st_cousin_once_removed")
        # u=3, d=2 -> 1st cousin once removed (ascendant)
        self.assertEqual(calculate_kinship_summary(3, 2, "female"), "1st_cousin_once_removed")
        # u=3, d=4 -> 2nd cousin once removed
        self.assertEqual(compute_kinship_coordinates(3, 4, "unknown"), "2nd_cousin_once_removed")
        # u=1, d=2 -> niece / nephew
        self.assertEqual(calculate_kinship_summary(1, 2, "male"), "nephew")
        self.assertEqual(calculate_kinship_summary(1, 2, "female"), "niece")
        # u=2, d=1 -> aunt / uncle
        self.assertEqual(calculate_kinship_summary(2, 1, "male"), "uncle")
        self.assertEqual(calculate_kinship_summary(2, 1, "female"), "aunt")
        # u=3, d=1 -> great-uncle / great-aunt
        self.assertEqual(calculate_kinship_summary(3, 1, "male"), "great_uncle")
        self.assertEqual(calculate_kinship_summary(3, 1, "female"), "great_aunt")
        # u=3, d=0 -> great-grandparent
        self.assertEqual(calculate_kinship_summary(3, 0, "male"), "great_grandfather")
        self.assertEqual(calculate_kinship_summary(3, 0, "female"), "great_grandmother")
        # u=0, d=3 -> great-grandchild
        self.assertEqual(calculate_kinship_summary(0, 3, "male"), "great_grandson")
        self.assertEqual(calculate_kinship_summary(0, 3, "female"), "great_granddaughter")

        # 4. Test in-memory graph for in-laws, half-siblings, niece/nephew, and great-uncle via Cypher
        mem = GraphEngine(":memory:")
        mem.load_directory("schemas")

        # Setup Family:
        # Alice (F) + Bob (M) married
        # Bob's mother Carol (F), Bob's father Dan (M)
        # Alice + Bob have child Charlie (M)
        # Bob + Eve have child Frank (M) (half-brother to Charlie)
        # Charlie has sister Daisy (F) (child of Alice & Bob)
        # Daisy has child Gary (M) (Charlie's nephew)
        # Dan has brother Howard (M) (Charlie's great-uncle)
        mem.upsert_node("p_alice", "Person", "Alice", {"first_name": "Alice", "gender": "female"})
        mem.upsert_node("p_bob", "Person", "Bob", {"first_name": "Bob", "gender": "male"})
        mem.upsert_node("p_carol", "Person", "Carol", {"first_name": "Carol", "gender": "female"})
        mem.upsert_node("p_dan", "Person", "Dan", {"first_name": "Dan", "gender": "male"})
        mem.upsert_node("p_eve", "Person", "Eve", {"first_name": "Eve", "gender": "female"})
        mem.upsert_node("p_charlie", "Person", "Charlie", {"first_name": "Charlie", "gender": "male"})
        mem.upsert_node("p_frank", "Person", "Frank", {"first_name": "Frank", "gender": "male"})
        mem.upsert_node("p_daisy", "Person", "Daisy", {"first_name": "Daisy", "gender": "female"})
        mem.upsert_node("p_gary", "Person", "Gary", {"first_name": "Gary", "gender": "male"})
        mem.upsert_node("p_howard", "Person", "Howard", {"first_name": "Howard", "gender": "male"})

        # Relationships
        mem.upsert_edge("p_bob", "p_alice", "spouse_of")
        mem.upsert_edge("p_bob", "p_carol", "child_of")
        mem.upsert_edge("p_bob", "p_dan", "child_of")
        mem.upsert_edge("p_howard", "p_dan", "sibling_of")

        mem.upsert_edge("p_charlie", "p_alice", "child_of")
        mem.upsert_edge("p_charlie", "p_bob", "child_of")

        mem.upsert_edge("p_daisy", "p_alice", "child_of")
        mem.upsert_edge("p_daisy", "p_bob", "child_of")

        mem.upsert_edge("p_frank", "p_eve", "child_of")
        mem.upsert_edge("p_frank", "p_bob", "child_of")

        mem.upsert_edge("p_gary", "p_daisy", "child_of")

        # Query Alice's kin -> Bob's mother Carol should be mother_in_law
        q_alice = "MATCH path = (me:Person {first_name: 'Alice'})-[r:child_of|parent_of|spouse_of|sibling_of*1..4]-(rel:Person) RETURN rel.name AS relative, r.summary AS relationship"
        res_alice = mem.execute_cypher(q_alice)
        alice_kin = {r["relative"]: r["relationship"] for r in res_alice.rows}
        self.assertEqual(alice_kin.get("Carol"), "mother_in_law")
        self.assertEqual(alice_kin.get("Dan"), "father_in_law")

        # Query Charlie's kin:
        # Frank shares Bob as parent, but has different mother (Eve != Alice) -> half_brother
        # Daisy is full sister
        # Gary is Charlie's nephew (Daisy's son)
        # Howard is Charlie's great-uncle (Dan's brother)
        q_charlie = "MATCH path = (me:Person {first_name: 'Charlie'})-[r:child_of|parent_of|spouse_of|sibling_of*1..5]-(rel:Person) RETURN rel.name AS relative, r.summary AS relationship"
        res_charlie = mem.execute_cypher(q_charlie)
        charlie_kin = {r["relative"]: r["relationship"] for r in res_charlie.rows}
        self.assertEqual(charlie_kin.get("Frank"), "half_brother")
        self.assertEqual(charlie_kin.get("Daisy"), "sister")
        self.assertEqual(charlie_kin.get("Gary"), "nephew")
        self.assertEqual(charlie_kin.get("Howard"), "great_uncle")

    def test_44_unified_bidirectional_pattern_macros_and_crud(self):
        """Validates unified bidirectional pattern macro expansion, path summarization, and query/rule CRUD."""
        from graph_engine import GraphEngine

        mem = GraphEngine(":memory:")
        mem.load_bootstrap_ontology()

        # 1. Test Unified Pattern Macro Expansion from PathSummary nodes
        mem.refresh_macro_cache()
        self.assertGreaterEqual(len(mem._macro_cache), 20)

        # Forward outgoing expansion
        q_daughter = "MATCH (d:Person)-[:daughter_of]->(p:Person) RETURN d, p"
        exp_d = mem.expand_cypher_macros(q_daughter)
        self.assertIn("gender: 'female'", exp_d)
        self.assertIn("-[:child_of]->", exp_d)

        # Forward incoming expansion
        q_in = "MATCH (p:Person)<-[:daughter_of]-(d:Person) RETURN p, d"
        exp_in = mem.expand_cypher_macros(q_in)
        self.assertIn("gender: 'female'", exp_in)
        self.assertIn("<-[:child_of]-", exp_in)

        # Multi-hop uncle expansion (uses UNION CTE when multiple uncle PathSummaries exist)
        q_uncle = "MATCH (me:Person)-[:uncle]->(u:Person) RETURN me, u"
        sql_u = mem.compile_cypher_to_sql(q_uncle)
        self.assertIn("sibling_of", sql_u)
        self.assertIn("male", sql_u)

        # Multi-hop mother-in-law expansion
        q_mil = "MATCH (me:Person)-[:mother_in_law]->(mil:Person) RETURN me, mil"
        exp_mil = mem.expand_cypher_macros(q_mil)
        self.assertIn("spouse_of", exp_mil)
        self.assertIn("gender: 'female'", exp_mil)

        # 2. Test NamedQuery CRUD as First-Class Nodes in Schema Streams
        streams = mem.get_schema_streams()
        stream_id = streams[0]["id"]

        qid = mem.save_named_query(
            query_id=None,
            name="Test Custom Query",
            description="A test query for testing CRUD",
            cypher="MATCH (n:Person) RETURN n.name",
            params={"limit": 10},
            stream_id=stream_id,
        )
        self.assertTrue(qid.startswith("query_"))

        # Verify node in SQLite
        row = mem.conn.execute("SELECT * FROM nodes WHERE id = ?;", (qid,)).fetchone()
        self.assertIsNotNone(row)
        self.assertIn(row["type"], ("NamedQuery", "QueryFunction"))
        self.assertEqual(row["name"], "Test Custom Query")

        # Verify edge in SQLite
        edge = mem.conn.execute(
            "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND relation = 'defines_query';",
            (stream_id, qid),
        ).fetchone()
        self.assertIsNotNone(edge)

        # Verify get_schema_queries
        queries = mem.get_schema_queries(stream_id=stream_id)
        self.assertTrue(any(q["id"] == qid for q in queries))

        # Update NamedQuery
        mem.save_named_query(
            query_id=qid,
            name="Test Custom Query Updated",
            description="Updated description",
            cypher="MATCH (n:Person) RETURN count(n)",
            params={"limit": 5},
            stream_id=stream_id,
        )
        row_up = mem.conn.execute("SELECT * FROM nodes WHERE id = ?;", (qid,)).fetchone()
        self.assertEqual(row_up["name"], "Test Custom Query Updated")
        props = json.loads(row_up["properties"])
        self.assertEqual(props["cypher"], "MATCH (n:Person) RETURN count(n)")

        # Delete NamedQuery
        deleted = mem.delete_named_query(qid)
        self.assertTrue(deleted)
        self.assertIsNone(mem.conn.execute("SELECT * FROM nodes WHERE id = ?;", (qid,)).fetchone())
        self.assertIsNone(mem.conn.execute("SELECT * FROM edges WHERE target_id = ?;", (qid,)).fetchone())

        # 3. Test PathSummary / Macro Rule CRUD as First-Class Nodes
        psid = mem.save_path_summary(
            summary_id=None,
            name="granddaughter_of",
            summary="granddaughter",
            pattern="(a:Person {gender: 'female'})-[:child_of]->()-[:child_of]->(b:Person)",
            description="Female second generation descendant",
            stream_id=stream_id,
            symmetric=False,
        )
        self.assertTrue(psid.startswith("summary_"))

        # Verify node and edge in SQLite
        ps_node = mem.conn.execute("SELECT * FROM nodes WHERE id = ?;", (psid,)).fetchone()
        self.assertIsNotNone(ps_node)
        self.assertEqual(ps_node["type"], "PathSummary")

        ps_edge = mem.conn.execute(
            "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND relation = 'defines_summary';",
            (stream_id, psid),
        ).fetchone()
        self.assertIsNotNone(ps_edge)

        # Verify macro cache and expansion
        self.assertIn("granddaughter_of", mem._macro_cache)
        exp_gd = mem.expand_cypher_macros("MATCH (g)-[:granddaughter_of]->(gp) RETURN g, gp")
        self.assertIn("gender: 'female'", exp_gd)
        self.assertIn("-[:child_of]->", exp_gd)

        # Delete PathSummary rule
        del_ps = mem.delete_path_summary(psid)
        self.assertTrue(del_ps)
        self.assertIsNone(mem.conn.execute("SELECT * FROM nodes WHERE id = ?;", (psid,)).fetchone())
        self.assertIsNone(mem.conn.execute("SELECT * FROM edges WHERE target_id = ?;", (psid,)).fetchone())
        self.assertNotIn("granddaughter_of", mem._macro_cache)

    def test_45_canvas_2d_field_layout_and_unrestricted_zoom(self):
        """Verifies that large node collections are laid out in a 2D organic sparse field rather than a 1D perimeter ring, and that sceneRect dynamically encloses all nodes."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db", default_stream="all")
        win.spin_max_nodes.setValue(1000)
        win.load_graph_data(mode="data")

        nodes = [item for item in win.scene.items() if hasattr(item, "node_id")]
        self.assertGreater(len(nodes), 200, "Should load over 200 nodes")

        xs = [n.x() for n in nodes]
        ys = [n.y() for n in nodes]
        radii = [(n.x() ** 2 + n.y() ** 2) ** 0.5 for n in nodes]
        mean_r = sum(radii) / len(radii)
        max_r = max(radii)

        # In a 1D perimeter circle, mean_r / max_r is ~1.0.
        # In a uniform 2D disc field, mean_r / max_r is ~0.667.
        ratio = mean_r / max_r
        self.assertLess(ratio, 0.80, f"Expected 2D disc distribution with ratio < 0.80, got {ratio:.3f}")

        # Verify dynamic sceneRect encompasses all nodes with comfortable margin
        s_rect = win.scene.sceneRect()
        self.assertTrue(s_rect.contains(min(xs), min(ys)), "SceneRect must contain minimum node coordinate")
        self.assertTrue(s_rect.contains(max(xs), max(ys)), "SceneRect must contain maximum node coordinate")
        self.assertEqual(win.view.MAX_ZOOM, 12.00)

    def test_46_calendar_event_reminder_enum_deduplication(self):
        """Verifies that EventReminder nodes are modeled as canonical enum singletons with shared incoming edges."""
        # 1. Verify graph.db has deduplicated EventReminder singletons
        main_engine = GraphEngine("graph.db")
        rem_rows = main_engine.conn.execute(
            "SELECT id, name FROM nodes WHERE type = 'EventReminder';"
        ).fetchall()
        self.assertLess(len(rem_rows), 50, "EventReminder count in graph.db should be < 50 canonical singletons")
        rem_names = [r["name"] for r in rem_rows]
        self.assertIn("15 minutes before", rem_names)
        self.assertEqual(rem_names.count("15 minutes before"), 1, "There must be only ONE '15 minutes before' node in graph.db")

        # 2. Verify multiple events link to the canonical reminder node in graph.db
        rem_15_edges = main_engine.conn.execute(
            "SELECT count(*) FROM edges WHERE target_id = 'reminder_15m' AND relation = 'has_reminder';"
        ).fetchone()[0]
        self.assertGreater(rem_15_edges, 10, "Multiple calendar events should link to reminder_15m in graph.db")
        main_engine.close()

        # 3. Verify calendar_sample.json contains canonical singletons and only one '15 minutes before' node
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "datasets", "imports", "calendar_sample.json"), "r", encoding="utf-8") as f:
            sample_data = json.load(f)

        sample_rems = [n for n in sample_data.get("nodes", []) if n.get("type") == "EventReminder"]
        self.assertLess(len(sample_rems), 50, "calendar_sample.json should have < 50 reminder enum singletons")
        fifteen_min_nodes = [
            n for n in sample_rems if n.get("name") == "15 minutes before" or n.get("id") == "reminder_15m"
        ]
        self.assertEqual(len(fifteen_min_nodes), 1, "calendar_sample.json must have exactly one 15 minutes before node")

        # 4. Verify test database loading calendar_sample.json creates shared singleton edges
        c_events = self.engine.conn.execute("SELECT count(*) FROM nodes WHERE type = 'CalendarEvent';").fetchone()[0]
        if c_events == 0:
            self.engine.load_json(os.path.join(base, "datasets", "imports", "calendar_sample.json"))

        test_rem_15_edges = self.engine.conn.execute(
            "SELECT count(*) FROM edges WHERE target_id = 'reminder_15m' AND relation = 'has_reminder';"
        ).fetchone()[0]
        self.assertGreater(test_rem_15_edges, 10, "Calendar sample should link multiple events to reminder_15m")

        # 5. Verify Cypher query traverses from singleton reminder to multiple events
        res = self.engine.execute_cypher(
            "MATCH (ev:CalendarEvent)-[:has_reminder]->(r:EventReminder {name: '15 minutes before'}) RETURN ev.title, r.name LIMIT 5;"
        )
        self.assertGreater(len(res.rows), 0, "Cypher query traversing from singleton reminder should return events")

    def test_47_recurrence_intervals_time_units_and_weekday_patterns(self):
        """Verifies canonical TimeUnit, DayOfWeek, TimeInterval, WeekdayRecurrence, and :every recurrence rules."""
        # 1. Verify graph.db contains canonical TimeUnit and DayOfWeek enums
        main_engine = GraphEngine("graph.db")
        unit_rows = main_engine.conn.execute("SELECT id, name FROM nodes WHERE type = 'TimeUnit';").fetchall()
        unit_names = {u["name"] for u in unit_rows}
        self.assertEqual(
            unit_names,
            {"second", "minute", "hour", "day", "week", "month", "year"},
            "All canonical time units must be present in graph.db",
        )

        day_rows = main_engine.conn.execute("SELECT id, name FROM nodes WHERE type = 'DayOfWeek';").fetchall()
        day_names = {d["name"] for d in day_rows}
        self.assertEqual(
            day_names,
            {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"},
            "All 7 days of week must be present in graph.db",
        )

        # 2. Verify all RecurrenceRules have an outgoing :every edge
        rrule_count = main_engine.conn.execute("SELECT count(*) FROM nodes WHERE type = 'RecurrenceRule';").fetchone()[0]
        every_edge_count = main_engine.conn.execute(
            "SELECT count(*) FROM edges WHERE source_id IN (SELECT id FROM nodes WHERE type = 'RecurrenceRule') AND relation = 'every';"
        ).fetchone()[0]
        self.assertGreaterEqual(rrule_count, 40)
        self.assertEqual(rrule_count, every_edge_count, "All RecurrenceRule nodes must have an :every edge")

        # 3. Verify WeekdayRecurrence nodes have incoming :part_of edges from DayOfWeek
        part_of_count = main_engine.conn.execute(
            "SELECT count(*) FROM edges WHERE source_id IN (SELECT id FROM nodes WHERE type = 'DayOfWeek') AND relation = 'part_of';"
        ).fetchone()[0]
        self.assertGreaterEqual(part_of_count, 7, "DayOfWeek nodes must link to WeekdayRecurrence with :part_of")

        # 4. Verify TimeInterval nodes have outgoing :has_unit edges to TimeUnit
        has_unit_count = main_engine.conn.execute(
            "SELECT count(*) FROM edges WHERE target_id IN (SELECT id FROM nodes WHERE type = 'TimeUnit') AND relation = 'has_unit';"
        ).fetchone()[0]
        self.assertGreaterEqual(has_unit_count, 7, "TimeInterval nodes must link to TimeUnit with :has_unit")

        # 5. Cypher query: events repeating on Tuesdays via WeekdayRecurrence
        res_tue = main_engine.execute_cypher(
            "MATCH (ev:CalendarEvent)-[:repeats_with]->(r:RecurrenceRule)-[:every]->(w:WeekdayRecurrence)<-[:part_of]-(d:DayOfWeek {name: 'Tuesday'}) RETURN ev.title, r.until, r.count LIMIT 10;"
        )
        self.assertGreater(len(res_tue.rows), 0, "Should match calendar events recurring on Tuesdays")
        for row in res_tue.rows:
            self.assertIn("ev.title", row)

        # 6. Cypher query: events repeating every week via TimeInterval
        res_wk = main_engine.execute_cypher(
            "MATCH (ev:CalendarEvent)-[:repeats_with]->(r:RecurrenceRule)-[:every]->(i:TimeInterval)-[:has_unit]->(u:TimeUnit {name: 'week'}) RETURN ev.title, i.amount LIMIT 10;"
        )
        self.assertGreater(len(res_wk.rows), 0, "Should match calendar events recurring every week")
        for row in res_wk.rows:
            self.assertEqual(row["i.amount"], 1)

        # 7. Verify RecurrenceRule declared fields have until: DateTime and count: Integer (no duplicate ends)
        rr_fields = main_engine.get_type_fields("RecurrenceRule")
        rr_field_map = {f["name"]: f for f in rr_fields}
        self.assertIn("until", rr_field_map, "RecurrenceRule must declare until: DateTime")
        self.assertEqual(rr_field_map["until"]["type"], "DateTime")
        self.assertIn("count", rr_field_map, "RecurrenceRule must declare count: Integer")
        self.assertEqual(rr_field_map["count"]["type"], "Integer")
        self.assertNotIn("ends", rr_field_map, "RecurrenceRule must not have redundant ends field")

        # 8. Verify TimeInterval declared fields have unit: TimeUnit (not String)
        ti_fields = main_engine.get_type_fields("TimeInterval")
        ti_field_map = {f["name"]: f for f in ti_fields}
        self.assertIn("unit", ti_field_map)
        self.assertEqual(ti_field_map["unit"]["type"], "TimeUnit", "TimeInterval.unit must be of type TimeUnit, not String")
        self.assertFalse(ti_field_map["unit"]["primitive"], "TimeUnit is a non-primitive enum ValueType")

        # 9. Verify time unit enum nodes link to val_time_unit with :part_of
        enum_part_of = main_engine.conn.execute(
            "SELECT count(*) FROM edges WHERE target_id = 'val_time_unit' AND relation = 'part_of';"
        ).fetchone()[0]
        self.assertEqual(enum_part_of, 7, "All 7 TimeUnit nodes must link to val_time_unit with :part_of")

        main_engine.close()

        # 9. Verify schema files have correct ValueType definitions
        base = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(base, "schemas", "core.json"), "r", encoding="utf-8") as f:
            core_schema = json.load(f)
        core_val_ids = {n["id"] for n in core_schema.get("nodes", []) if n.get("type") == "ValueType"}
        self.assertIn("val_time_unit", core_val_ids)
        self.assertIn("val_day_of_week", core_val_ids)
        self.assertIn("val_time_interval", core_val_ids)

        with open(os.path.join(base, "schemas", "calendar.json"), "r", encoding="utf-8") as f:
            cal_schema = json.load(f)
        cal_val_ids = {n["id"] for n in cal_schema.get("nodes", []) if n.get("type") == "ValueType"}
        self.assertIn("val_weekday_recurrence", cal_val_ids)

    def test_48_stream_schema_value_types_and_initial_canvas_visibility(self):
        """Validates that SchemaStreams bind their declared ValueTypes via defines_type,
        and that TimeUnit, DayOfWeek, TimeInterval, and WeekdayRecurrence appear initially
        in both Schema View and Data View when filtering by Core or Calendar stream."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        main_engine = GraphEngine("graph.db")

        # 1. Verify get_stream_node_types includes ValueTypes defined by each stream
        core_types = main_engine.get_stream_node_types("stream_schema_core_v1")
        self.assertIn("TimeUnit", core_types, "Core stream must declare TimeUnit")
        self.assertIn("DayOfWeek", core_types, "Core stream must declare DayOfWeek")
        self.assertIn("TimeInterval", core_types, "Core stream must declare TimeInterval")

        cal_types = main_engine.get_stream_node_types("stream_schema_calendar_v1")
        self.assertIn("WeekdayRecurrence", cal_types, "Calendar stream must declare WeekdayRecurrence")

        # 2. Verify schema vocabulary includes non-primitive ValueTypes in node_types
        vocab = main_engine.get_schema_vocabulary()
        self.assertIn("TimeUnit", vocab["node_types"])
        self.assertIn("DayOfWeek", vocab["node_types"])
        self.assertIn("TimeInterval", vocab["node_types"])
        self.assertIn("WeekdayRecurrence", vocab["node_types"])
        self.assertNotIn("String", vocab["node_types"], "Primitive ValueType should not be in node_types")
        self.assertNotIn("Integer", vocab["node_types"], "Primitive ValueType should not be in node_types")

        # 3. Verify GUI initial canvas loading
        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        stream_combo = getattr(win, "stream_combo", None) or getattr(win, "domain_combo", None)

        def switch_stream(stream_id):
            idx = 0
            for i in range(stream_combo.count()):
                if stream_combo.itemData(i) == stream_id:
                    idx = i
                    break
            stream_combo.setCurrentIndex(idx)

        # 3a. Core Stream in Schema View: TimeUnit, DayOfWeek, TimeInterval visible
        switch_stream("stream_schema_core_v1")
        win.load_graph_data(mode="schema")
        self.assertIn("val_time_unit", win.node_items_map, "val_time_unit must be visible in Core Schema view")
        self.assertIn("val_day_of_week", win.node_items_map, "val_day_of_week must be visible in Core Schema view")
        self.assertIn("val_time_interval", win.node_items_map, "val_time_interval must be visible in Core Schema view")

        # 3b. Core Stream in Data View: 7 TimeUnit nodes, 7 DayOfWeek nodes, and TimeInterval nodes visible
        win.load_graph_data(mode="data")
        expected_time_units = {"unit_second", "unit_minute", "unit_hour", "unit_day", "unit_week", "unit_month", "unit_year"}
        for tu in expected_time_units:
            self.assertIn(tu, win.node_items_map, f"{tu} must be visible in Core Data view")

        expected_days = {"day_monday", "day_tuesday", "day_wednesday", "day_thursday", "day_friday", "day_saturday", "day_sunday"}
        for d in expected_days:
            self.assertIn(d, win.node_items_map, f"{d} must be visible in Core Data view")

        self.assertIn("interval_1_day", win.node_items_map, "interval_1_day must be visible in Core Data view")
        self.assertIn("interval_1_week", win.node_items_map, "interval_1_week must be visible in Core Data view")

        # 3c. Calendar Stream in Schema View: WeekdayRecurrence visible
        switch_stream("stream_schema_calendar_v1")
        win.load_graph_data(mode="schema")
        self.assertIn("val_weekday_recurrence", win.node_items_map, "val_weekday_recurrence must be visible in Calendar Schema view")
        self.assertIn("node_recurrence_rule", win.node_items_map, "node_recurrence_rule must be visible in Calendar Schema view")

        # 3d. Calendar Stream in Data View: WeekdayRecurrence nodes visible
        win.load_graph_data(mode="data")
        self.assertIn("weekday_recurrence_tu_th", win.node_items_map, "weekday_recurrence_tu_th must be visible in Calendar Data view")
        self.assertIn("weekday_recurrence_mo_we", win.node_items_map, "weekday_recurrence_mo_we must be visible in Calendar Data view")

        win.close()
        main_engine.close()

    def test_54_schema_conformance_audit(self):
        """Verify GraphEngine.audit_schema_conformance(), Cypher schema audit queries, extra_properties, and UI field syncing."""
        import json

        from PySide6.QtWidgets import QApplication

        from gui.forms import SchemaPropertyForm

        # 1. Audit clean database
        clean_audit = self.engine.audit_schema_conformance()
        self.assertEqual(len(clean_audit["unrecognized_types"]), 0, "Clean database should have 0 unrecognized types")
        self.assertEqual(len(clean_audit["unexpected_properties"]), 0, "Clean database should have 0 unexpected properties")
        self.assertEqual(len(clean_audit["disallowed_edges"]), 0, "Clean database should have 0 disallowed edges")

        # 2. RecurrenceRule nodes must not contain obsolete frequency, interval, by_day properties
        if os.path.exists("graph.db"):
            ge_prod = GraphEngine("graph.db")
            prod_rrules = ge_prod.conn.execute("SELECT properties FROM nodes WHERE type = 'RecurrenceRule';").fetchall()
            self.assertGreater(len(prod_rrules), 0, "There should be RecurrenceRule nodes in graph.db")
            for r in prod_rrules:
                props = json.loads(r["properties"])
                self.assertNotIn("frequency", props, "RecurrenceRule should not have obsolete property frequency")
                self.assertNotIn("interval", props, "RecurrenceRule should not have obsolete property interval")
                self.assertNotIn("by_day", props, "RecurrenceRule should not have obsolete property by_day")
            ge_prod.close()

        # Insert clean RecurrenceRule in test db and verify conformance
        self.engine.upsert_node("test_rrule_sample", "RecurrenceRule", "Sample Rule", {"until": "2026-12-31", "count": 5})

        # 3. get_type_fields canonical schema order and coverage
        org_fields = self.engine.get_type_fields("Organization")
        org_field_names = [f["name"] for f in org_fields]
        self.assertEqual(org_field_names, ["name", "sport", "season", "category", "grade"])

        rrule_fields = self.engine.get_type_fields("RecurrenceRule")
        rrule_field_names = [f["name"] for f in rrule_fields]
        self.assertIn("until", rrule_field_names)
        self.assertIn("count", rrule_field_names)
        self.assertNotIn("frequency", rrule_field_names)

        cal_fields = self.engine.get_type_fields("CalendarEvent")
        cal_field_names = [f["name"] for f in cal_fields]
        self.assertIn("duration_seconds", cal_field_names)
        self.assertIn("time_range", cal_field_names)

        # 4. Injected invalid violations detection
        # 4a. Unrecognized type
        self.engine.upsert_node("test_alien_1", "AlienLifeform", "Zorblax", {"name": "Zorblax"})
        # 4b. Undeclared top-level property
        self.engine.upsert_node("test_bad_person_1", "Person", "Dr. Laser", {"first_name": "Dr", "last_name": "Laser", "laser_vision": True})
        # 4c. Valid extra_properties container (must NOT be flagged as undeclared)
        self.engine.upsert_node("test_good_person_1", "Person", "Custom User", {"first_name": "Custom", "last_name": "User", "extra_properties": {"custom_tag": "vip"}})
        # 4d. Disallowed edge
        self.engine.upsert_node("test_bad_event_1", "CalendarEvent", "Bad Event", {"title": "Bad Event"})
        self.engine.upsert_edge("test_bad_person_1", "test_bad_event_1", "spouse_of", {})

        injected_audit = self.engine.audit_schema_conformance()

        # Check unrecognized types caught
        unrecognized_ids = {u["node_id"] for u in injected_audit["unrecognized_types"]}
        self.assertIn("test_alien_1", unrecognized_ids)

        # Check unexpected property caught
        unexpected_props = {(u["node_id"], u["property"]) for u in injected_audit["unexpected_properties"]}
        self.assertIn(("test_bad_person_1", "laser_vision"), unexpected_props)
        # Extra properties container must NOT be flagged
        for u in injected_audit["unexpected_properties"]:
            self.assertNotEqual(u["node_id"], "test_good_person_1", "extra_properties container must not be flagged")

        # Check disallowed edge caught
        disallowed_edges = {(d["source_id"], d["relation"], d["target_id"]) for d in injected_audit["disallowed_edges"]}
        self.assertIn(("test_bad_person_1", "spouse_of", "test_bad_event_1"), disallowed_edges)

        # 5. Test Cypher schema audit queries
        q_props = """MATCH (n), (t:NodeType)
                     WHERE n.type = t.name AND t.fields IS NOT NULL
                     UNWIND keys(n) AS prop
                     WHERE prop != 'stream_id' AND prop != 'extra_properties' AND t.fields[prop] IS NULL
                     RETURN n.id AS NodeID, n.type AS NodeType, prop AS UnexpectedProperty"""
        res_props = self.engine.execute_cypher(q_props)
        flagged_props = {(r["NodeID"], r["UnexpectedProperty"]) for r in res_props.rows}
        self.assertIn(("test_bad_person_1", "laser_vision"), flagged_props)
        for r in res_props.rows:
            self.assertNotEqual(r["NodeID"], "test_good_person_1")

        # Test named query for unrecognized types
        res_named_unrec = self.engine.execute_named_query("query_core_schema_unrecognized_types")
        unrec_ids = {r["NodeID"] for r in res_named_unrec.rows}
        self.assertIn("test_alien_1", unrec_ids)
        self.assertNotIn("test_bad_person_1", unrec_ids)
        self.assertNotIn("test_good_person_1", unrec_ids)

        # Cleanup injected nodes & edges
        self.engine.delete_node("test_alien_1")
        self.engine.delete_node("test_bad_person_1")
        self.engine.delete_node("test_good_person_1")
        self.engine.delete_node("test_bad_event_1")
        self.engine.delete_node("test_rrule_sample")

        # 6. Test UI SchemaPropertyForm extra_properties integration
        QApplication.instance() or QApplication([])
        form = SchemaPropertyForm(self.engine, show_extra_json=True)
        form.set_type_and_values("Person", {
            "first_name": "Ada",
            "last_name": "Lovelace",
            "stream_id": "stream_data_calendar_v1",
            "extra_properties": {"custom_metric": 42}
        })
        # stream_id should NOT appear in extra JSON text edit
        extra_text = form.txt_extra_json.toPlainText()
        self.assertNotIn("stream_id", extra_text)
        self.assertIn("custom_metric", extra_text)

        # get_properties should place extra JSON into extra_properties and preserve stream_id
        saved_props = form.get_properties()
        self.assertEqual(saved_props["first_name"], "Ada")
        self.assertEqual(saved_props["last_name"], "Lovelace")
        self.assertEqual(saved_props["stream_id"], "stream_data_calendar_v1")
        self.assertEqual(saved_props.get("extra_properties"), {"custom_metric": 42})
        self.assertNotIn("custom_metric", saved_props, "custom_metric must not leak to top-level properties")

    def test_55_cypher_temporal_expressions_and_durations(self):
        """Verify Cypher engine support for date/datetime temporal functions and duration arithmetic."""
        import datetime
        now = datetime.datetime.now()
        t_past = (now - datetime.timedelta(days=2)).isoformat()
        t_soon = (now + datetime.timedelta(days=3)).isoformat()
        t_far = (now + datetime.timedelta(days=20)).isoformat()

        self.engine.upsert_node("test_cal_temp", "Calendar", "Personal", {})
        self.engine.upsert_node("test_ev_past", "CalendarEvent", "Past Event", {"title": "Past Event", "start_time": t_past})
        self.engine.upsert_node("test_ev_soon", "CalendarEvent", "Soon Event", {"title": "Soon Event", "start_time": t_soon})
        self.engine.upsert_node("test_ev_far", "CalendarEvent", "Far Event", {"title": "Far Event", "start_time": t_far})
        self.engine.upsert_edge("test_ev_soon", "test_cal_temp", "part_of", {})

        try:
            # 1. Test basic date() and datetime() evaluation
            q1 = "MATCH (n) RETURN date() AS today, datetime() AS now LIMIT 1"
            res1 = self.engine.execute_cypher(q1)
            self.assertEqual(len(res1.rows), 1)
            self.assertRegex(res1.rows[0]["today"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertRegex(res1.rows[0]["now"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

            # 2. Test duration map syntax: duration({days: 7}), duration({weeks: 1})
            q2 = "MATCH (n) RETURN date() + duration({days: 7}) AS in_week, date() - duration({weeks: 2}) AS past LIMIT 1"
            res2 = self.engine.execute_cypher(q2)
            self.assertEqual(len(res2.rows), 1)
            self.assertRegex(res2.rows[0]["in_week"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertRegex(res2.rows[0]["past"], r"^\d{4}-\d{2}-\d{2}$")

            # 3. Test ISO duration syntax: duration('P7D'), duration('P1W')
            q3 = "MATCH (n) RETURN date() + duration('P7D') AS p7d, date() + duration('P1W') AS p1w LIMIT 1"
            res3 = self.engine.execute_cypher(q3)
            self.assertEqual(len(res3.rows), 1)
            self.assertEqual(res3.rows[0]["p7d"], res3.rows[0]["p1w"])

            # 4. Test CalendarEvent query for next 7 days using duration vs sqlite native date('now', '+7 days')
            q_dur = """MATCH (e:CalendarEvent)
                       WHERE e.start_time >= date() AND e.start_time <= date() + duration({days: 7})
                       RETURN e.id AS EventID, e.title AS Title, e.start_time AS StartTime"""
            q_sql = """MATCH (e:CalendarEvent)
                       WHERE e.start_time >= date('now') AND e.start_time <= date('now', '+7 days')
                       RETURN e.id AS EventID, e.title AS Title, e.start_time AS StartTime"""
            res_dur = self.engine.execute_cypher(q_dur)
            res_sql = self.engine.execute_cypher(q_sql)
            ids_dur = {r["EventID"] for r in res_dur.rows}
            ids_sql = {r["EventID"] for r in res_sql.rows}
            self.assertEqual(ids_dur, ids_sql)
            self.assertIn("test_ev_soon", ids_dur)
            self.assertNotIn("test_ev_past", ids_dur)
            self.assertNotIn("test_ev_far", ids_dur)

            # 5. Test type(r) and r.type in relationships
            q_rel = """MATCH (e:CalendarEvent)-[r]->(c:Calendar)
                       WHERE e.id = 'test_ev_soon'
                       RETURN type(r) AS rel_type, r.type AS rel_type2
                       LIMIT 1"""
            res_rel = self.engine.execute_cypher(q_rel)
            self.assertEqual(len(res_rel.rows), 1)
            self.assertEqual(res_rel.rows[0]["rel_type"], "part_of")
            self.assertEqual(res_rel.rows[0]["rel_type2"], "part_of")
        finally:
            self.engine.delete_node("test_cal_temp")
            self.engine.delete_node("test_ev_past")
            self.engine.delete_node("test_ev_soon")
            self.engine.delete_node("test_ev_far")

    def test_56_cypher_studio_dynamic_parameter_extraction(self):
        """Verify Cypher Studio dynamically auto-detects $parameters as user types, creates inputs, and executes parameterized queries."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # Initially, with an unparameterized query, box_params should be hidden
        win.txt_cypher_input.setPlainText("MATCH (e:CalendarEvent) RETURN e.title LIMIT 5")
        self.assertTrue(win.box_params.isHidden())
        self.assertEqual(len(win.param_inputs), 0)

        # Type expression with two parameters: $start_date and $end_date
        win.txt_cypher_input.setPlainText(
            "MATCH (e:CalendarEvent) WHERE e.start_time >= $start_date AND e.start_time <= $end_date RETURN e.title, e.start_time"
        )
        self.assertFalse(win.box_params.isHidden())
        self.assertIn("start_date", win.param_inputs)
        self.assertIn("end_date", win.param_inputs)

        # Missing parameters warn on run
        win._on_run_cypher()
        self.assertIn("Missing parameter value", win.lbl_cypher_status.text())

        # Set values into dynamic parameter inputs
        win.param_inputs["start_date"].setText("2026-09-19")
        win.param_inputs["end_date"].setText("2026-09-26")

        params = win._get_current_params()
        self.assertEqual(params.get("start_date"), "2026-09-19")
        self.assertEqual(params.get("end_date"), "2026-09-26")

        # Run query with parameters
        win._on_run_cypher()
        self.assertIn("rows returned", win.lbl_cypher_status.text())
        self.assertGreaterEqual(win.table_cypher_results.rowCount(), 1)

        # Remove $end_date from query text: end_date should be pruned, start_date preserved with value
        win.txt_cypher_input.setPlainText(
            "MATCH (e:CalendarEvent) WHERE e.start_time >= $start_date RETURN e.title, e.start_time"
        )
        self.assertFalse(win.box_params.isHidden())
        self.assertIn("start_date", win.param_inputs)
        self.assertNotIn("end_date", win.param_inputs)
        self.assertEqual(win.param_inputs["start_date"].text(), "2026-09-19")

        # Remove all parameters
        win.txt_cypher_input.setPlainText("MATCH (e:CalendarEvent) RETURN count(e) AS cnt")
        self.assertTrue(win.box_params.isHidden())
        self.assertEqual(len(win.param_inputs), 0)

    def test_57_query_function_schema_introspection(self):
        """Verifies QueryFunction nodes and defines_function, operates_on, returns_type edges in graph schema."""
        funcs = self.engine.get_query_functions()
        self.assertGreaterEqual(len(funcs), 2, "Must register at least calendar.upcoming and family.blood_relatives")
        func_map = {f["name"]: f for f in funcs}

        # 1. Inspect calendar.upcoming
        self.assertIn("calendar.upcoming", func_map)
        f_cal = func_map["calendar.upcoming"]
        self.assertEqual(f_cal["implementation_type"], "python")
        self.assertEqual(f_cal["python_handler"], "calendar_upcoming")
        self.assertIn("CalendarEvent", f_cal["operates_on"])
        self.assertIn("CalendarEvent", f_cal["returns_type"])
        self.assertIn("days", f_cal["params"])
        self.assertIn("event", f_cal["returns"])
        self.assertIn("start_time", f_cal["returns"])

        # 2. Inspect family.blood_relatives
        self.assertIn("family.blood_relatives", func_map)
        f_fam = func_map["family.blood_relatives"]
        self.assertEqual(f_fam["implementation_type"], "cypher")
        self.assertIn("Person", f_fam["operates_on"])
        self.assertIn("Person", f_fam["returns_type"])
        self.assertIn("person_id", f_fam["params"])
        self.assertIn("max_distance", f_fam["params"])
        self.assertIn("relative", f_fam["returns"])
        self.assertIn("distance", f_fam["returns"])

        # 3. Check SQLite edges
        cal_fid = f_cal["id"]
        operates_on_targets = self.engine.conn.execute(
            "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'operates_on';",
            (cal_fid,),
        ).fetchall()
        op_target_ids = {r[0] for r in operates_on_targets}
        self.assertIn("node_calendar_event", op_target_ids)
        self.assertIn("node_recurrence_rule", op_target_ids)

        returns_type_targets = self.engine.conn.execute(
            "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'returns_type';",
            (cal_fid,),
        ).fetchall()
        ret_target_ids = {r[0] for r in returns_type_targets}
        self.assertIn("node_calendar_event", ret_target_ids)

        # 4. Verify lookup by name or ID
        looked_up = self.engine.get_query_function_by_name("calendar.upcoming")
        self.assertIsNotNone(looked_up)
        self.assertEqual(looked_up["id"], cal_fid)

        # 5. Schema audit should report 0 issues
        audit = self.engine.audit_schema_conformance()
        self.assertEqual(len(audit["unrecognized_types"]), 0)
        self.assertEqual(len(audit["disallowed_edges"]), 0)

    def test_58_cypher_function_execution_blood_relatives(self):
        """Verifies CALL execution for pure-Cypher QueryFunction family.blood_relatives with filtering and chaining."""
        # Ensure parent David Weiss and sister Lisa Weiss exist so test is deterministic in isolation and full suite
        self.engine.upsert_node("person_david", "Person", "David Weiss", {"first_name": "David", "last_name": "Weiss"})
        self.engine.upsert_node("person_lisa", "Person", "Lisa Weiss", {"first_name": "Lisa", "last_name": "Weiss"})
        self.engine.upsert_edge("person_me", "person_david", "child_of", {})
        self.engine.upsert_edge("person_lisa", "person_david", "child_of", {})

        # 1. Direct CALL with positional args
        q1 = "CALL family.blood_relatives('person_me', 1) YIELD relative, distance"
        res1 = self.engine.execute_cypher(q1)
        self.assertEqual(res1.columns, ["relative", "distance"])
        self.assertEqual(len(res1.rows), 3, "person_me has 3 first-degree biological relatives in test DB: Serena, Leo/Gustavo, and David")
        first_deg_ids = {r["relative"]["id"] for r in res1.rows}
        self.assertEqual(first_deg_ids, {"person_serena", "person_leo", "person_david"})
        first_deg_names = {r["relative"]["name"] for r in res1.rows}
        self.assertIn("Serena Weiss", first_deg_names)
        self.assertIn("David Weiss", first_deg_names)
        self.assertTrue("Leo Weiss" in first_deg_names or "Gustavo Weiss" in first_deg_names)
        for r in res1.rows:
            self.assertEqual(r["distance"], 1)

        # 2. CALL with WHERE and projection
        q2 = "CALL family.blood_relatives('person_me', 2) YIELD relative, distance WHERE distance = 2 RETURN relative.name, distance"
        res2 = self.engine.execute_cypher(q2)
        self.assertEqual(res2.columns, ["relative.name", "distance"])
        self.assertEqual(len(res2.rows), 2)
        deg2_names = {r["relative.name"] for r in res2.rows}
        self.assertIn("Sarah Weiss", deg2_names)
        self.assertIn("Lisa Weiss", deg2_names)
        for r in res2.rows:
            self.assertEqual(r["distance"], 2)

        # 3. CALL with downstream MATCH traversal
        q3 = "CALL family.blood_relatives('person_me', 1) YIELD relative, distance MATCH (relative)-[:child_of]->(parent:Person) WHERE parent.id = 'person_sarah' RETURN relative.name, parent.name, distance"
        res3 = self.engine.execute_cypher(q3)
        self.assertIn("relative.name", res3.columns)
        self.assertIn("parent.name", res3.columns)
        self.assertIn("distance", res3.columns)
        self.assertEqual(len(res3.rows), 2)
        # Verify matched nodes are tracked
        self.assertIn("person_serena", res3.matched_node_ids)
        self.assertIn("person_leo", res3.matched_node_ids)

    def test_59_python_function_execution_calendar_upcoming(self):
        """Verifies CALL execution for Python-backed QueryFunction calendar.upcoming with recurrence expansion and downstream chaining."""
        from datetime import date, timedelta
        soon_str = (date.today() + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        far_str = (date.today() + timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")

        cal_id = self.engine.upsert_node(node_type="Calendar", name="Test Calendar 59", properties={"name": "Test Calendar 59"})
        ev_soon_id = self.engine.upsert_node(
            node_type="CalendarEvent",
            name="Test Soon Event 59",
            properties={"title": "Test Soon Event 59", "start_time": soon_str},
        )
        ev_far_id = self.engine.upsert_node(
            node_type="CalendarEvent",
            name="Test Far Event 59",
            properties={"title": "Test Far Event 59", "start_time": far_str},
        )
        self.engine.upsert_edge(source_id=ev_soon_id, target_id=cal_id, relation="part_of")
        self.engine.upsert_edge(source_id=ev_far_id, target_id=cal_id, relation="part_of")

        try:
            # 1. Basic CALL
            q1 = "CALL calendar.upcoming(7) YIELD event, start_time"
            res1 = self.engine.execute_cypher(q1)
            self.assertEqual(res1.columns, ["event", "start_time"])
            event_ids = {r["event"]["id"] for r in res1.rows}
            self.assertIn(ev_soon_id, event_ids)
            self.assertNotIn(ev_far_id, event_ids, "Far event 45 days away should not appear in 7-day upcoming query")

            # 2. CALL with filter and projection
            q2 = "CALL calendar.upcoming(7) YIELD event, start_time WHERE event.title CONTAINS 'Soon' RETURN event.title, start_time"
            res2 = self.engine.execute_cypher(q2)
            self.assertEqual(res2.columns, ["event.title", "start_time"])
            self.assertEqual(len(res2.rows), 1)
            self.assertEqual(res2.rows[0]["event.title"], "Test Soon Event 59")
            self.assertEqual(res2.rows[0]["start_time"], soon_str)

            # 3. CALL with downstream MATCH
            q3 = "CALL calendar.upcoming(7) YIELD event, start_time MATCH (event)-[:part_of]->(cal:Calendar) RETURN event.title, cal.name, start_time"
            res3 = self.engine.execute_cypher(q3)
            self.assertIn("event.title", res3.columns)
            self.assertIn("cal.name", res3.columns)
            self.assertIn("start_time", res3.columns)
            matching_rows = [r for r in res3.rows if r.get("event.title") == "Test Soon Event 59"]
            self.assertEqual(len(matching_rows), 1)
            self.assertEqual(matching_rows[0]["cal.name"], "Test Calendar 59")
            self.assertEqual(matching_rows[0]["start_time"], soon_str)

            # 4. CALL with downstream MATCH and ORDER BY on yielded variable
            q4 = "CALL calendar.upcoming(7) YIELD event, start_time MATCH (event)-[:part_of]->(cal:Calendar) RETURN event.title, cal.name, start_time ORDER BY start_time ASC"
            res4 = self.engine.execute_cypher(q4)
            self.assertIn("start_time", res4.columns)
            self.assertGreaterEqual(len(res4.rows), 1)
        finally:
            self.engine.delete_node(ev_soon_id)
            self.engine.delete_node(ev_far_id)
            self.engine.delete_node(cal_id)

    def test_59b_cypher_function_execution_reachable_kin(self):
        """Verifies CALL execution for QueryFunction family.reachable_kin yields Person nodes and enables composable chaining."""
        # 1. Direct procedure call yields Person node dictionary
        q1 = "CALL family.reachable_kin('person_me') YIELD relative, relationship, hops"
        res1 = self.engine.execute_cypher(q1)
        self.assertEqual(res1.columns, ["relative", "relationship", "hops"])
        self.assertGreaterEqual(len(res1.rows), 1)
        first_rel = res1.rows[0]["relative"]
        self.assertIsInstance(first_rel, dict)
        self.assertIn("id", first_rel)
        self.assertEqual(first_rel.get("type"), "Person")

        # 2. Procedure call with named parameter and projection of node property
        q2 = "CALL family.reachable_kin(first_name='Jeff') YIELD relative, relationship, hops WHERE hops = 1 RETURN relative.name, relationship"
        res2 = self.engine.execute_cypher(q2)
        self.assertEqual(res2.columns, ["relative.name", "relationship"])
        self.assertGreaterEqual(len(res2.rows), 1)
        rel_names = {r["relative.name"] for r in res2.rows}
        self.assertIn("Serena Weiss", rel_names)

        # 3. Procedure call with downstream MATCH traversal
        q3 = (
            "CALL family.reachable_kin(first_name='Jeff') YIELD relative, relationship, hops "
            "MATCH (relative)-[:child_of]->(parent:Person) "
            "RETURN relative.name, parent.name, relationship"
        )
        res3 = self.engine.execute_cypher(q3)
        self.assertIn("relative.name", res3.columns)
        self.assertIn("parent.name", res3.columns)
        self.assertGreaterEqual(len(res3.rows), 1)

    def test_60_callable_functions_schema_llm_export(self):
        """Verifies get_callable_functions_schema export format and Cypher Studio template integration."""
        tools = self.engine.get_callable_functions_schema()
        self.assertGreaterEqual(len(tools), 3)
        tool_names = {t["function"]["name"] for t in tools}
        self.assertIn("calendar.upcoming", tool_names)
        self.assertIn("family.blood_relatives", tool_names)
        self.assertIn("family.reachable_kin", tool_names)

        cal_tool = next(t for t in tools if t["function"]["name"] == "calendar.upcoming")
        self.assertEqual(cal_tool["type"], "function")
        self.assertIn("days", cal_tool["function"]["parameters"]["properties"])
        self.assertIn("operates_on", cal_tool["metadata"])
        self.assertIn("cypher_example", cal_tool["metadata"])

        fam_tool = next(t for t in tools if t["function"]["name"] == "family.blood_relatives")
        self.assertIn("person_id", fam_tool["function"]["parameters"]["properties"])
        self.assertIn("max_distance", fam_tool["function"]["parameters"]["properties"])
        self.assertEqual(fam_tool["metadata"]["implementation_type"], "cypher")

        # Test Cypher Studio integration
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()
        win._populate_schema_queries()

        # Check that combo_cypher_templates contains CALL function items
        template_texts = [win.combo_cypher_templates.itemText(i) for i in range(win.combo_cypher_templates.count())]
        has_cal_func = any("calendar.upcoming" in t for t in template_texts)
        has_fam_func = any("family.blood_relatives" in t for t in template_texts)
        self.assertTrue(has_cal_func, "Cypher Studio must show calendar.upcoming in templates dropdown")
        self.assertTrue(has_fam_func, "Cypher Studio must show family.blood_relatives in templates dropdown")

        # Select the family function
        fam_idx = next(i for i, t in enumerate(template_texts) if "family.blood_relatives" in t)
        win.combo_cypher_templates.setCurrentIndex(fam_idx)
        self.assertIn("person_id", win.param_inputs)
        self.assertIn("max_distance", win.param_inputs)
        self.assertIn("CALL family.blood_relatives", win.txt_cypher_input.toPlainText())
        # Function definition panel must be visible and display underlying Cypher snippet
        self.assertFalse(win.box_func_def.isHidden())
        self.assertIn("Cypher", win.lbl_func_type.text())
        self.assertIn("child_of", win.txt_func_body.toPlainText())

        # Metamodel Canvas Schema Mode must display QueryFunction nodes
        win.load_graph_data(mode="schema")
        self.assertIn("func_family_blood_relatives", win.node_items_map)
        self.assertIn("func_calendar_upcoming", win.node_items_map)
        qf_item = win.node_items_map["func_family_blood_relatives"]
        self.assertEqual(qf_item.node_type, "QueryFunction")
        win.close()

        # Test save_query_function and delete_query_function
        test_fid = self.engine.save_query_function(
            func_id="func_test_custom",
            name="test.custom",
            description="Test custom function",
            implementation_type="cypher",
            cypher="MATCH (n:Person) RETURN n LIMIT 1",
            params={"limit": {"type": "integer", "default": 1}},
            returns={"person": {"type": "Person"}},
            stream_id="stream_schema_people_and_family_v1",
        )
        self.assertEqual(test_fid, "func_test_custom")
        saved_f = self.engine.get_query_function_by_name("test.custom")
        self.assertIsNotNone(saved_f)
        self.assertEqual(saved_f["description"], "Test custom function")

        # Clean up
        self.assertTrue(self.engine.delete_query_function("func_test_custom"))
        self.assertIsNone(self.engine.get_query_function_by_name("test.custom"))

    def test_61_unified_query_function_and_derived_output_types(self):
        """Validates derivation of output types (graph, table, scalar), icon mapping, and Cypher Studio unification."""
        from PySide6.QtWidgets import QApplication

        from cypher_engine import derive_output_type, get_output_type_icon
        from explorer_gui import GraphExplorerApp

        # 1. Test derivation on Cypher patterns
        self.assertEqual(derive_output_type("MATCH (p:Person) RETURN count(p) AS total"), "scalar")
        self.assertEqual(get_output_type_icon("scalar"), "🔢")

        self.assertEqual(derive_output_type("MATCH (p:Person)-[r:child_of]->(c:Person) RETURN p, c"), "graph")
        self.assertEqual(get_output_type_icon("graph"), "🕸️")

        self.assertEqual(derive_output_type("MATCH (p:Person) RETURN p.name, p.age"), "table")
        self.assertEqual(get_output_type_icon("table"), "📊")

        # Procedural return spec
        self.assertEqual(derive_output_type({"returns_type": ["CalendarEvent"]}), "graph")
        self.assertEqual(derive_output_type({"returns": {"event": {"type": "CalendarEvent"}}}), "graph")

        # 2. Test engine unified retrieval
        funcs = self.engine.get_query_functions()
        self.assertGreaterEqual(len(funcs), 50)
        by_name = {f["name"]: f for f in funcs}

        self.assertIn("calendar.upcoming", by_name)
        self.assertEqual(by_name["calendar.upcoming"]["output_type"], "graph")
        self.assertEqual(by_name["calendar.upcoming"]["output_icon"], "🕸️")

        self.assertIn("family.blood_relatives", by_name)
        self.assertEqual(by_name["family.blood_relatives"]["output_type"], "graph")
        self.assertEqual(by_name["family.blood_relatives"]["output_icon"], "🕸️")

        self.assertIn("Immediate Kinship", by_name)
        self.assertEqual(by_name["Immediate Kinship"]["output_type"], "table")
        self.assertEqual(by_name["Immediate Kinship"]["output_icon"], "📊")

        # Verify get_schema_queries returns same unified list
        queries = self.engine.get_schema_queries()
        self.assertEqual(len(queries), len(funcs))

        # 3. Cypher Studio UI unification and canvas integration
        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()
        win._populate_schema_queries()

        # All template items have output-kind icon prefixes
        template_texts = [win.combo_cypher_templates.itemText(i) for i in range(win.combo_cypher_templates.count())]
        for t in template_texts[1:]:  # skip placeholder
            self.assertTrue(t.startswith("🕸️") or t.startswith("📊") or t.startswith("🔢"), f"Template text '{t}' missing output icon prefix")

        # Select calendar.upcoming
        cal_idx = next(i for i, t in enumerate(template_texts) if "calendar.upcoming" in t)
        win.combo_cypher_templates.setCurrentIndex(cal_idx)
        self.assertIn("Output: 🕸️ Graph", win.lbl_func_type.text())

        # Select Immediate Kinship
        kin_idx = next(i for i, t in enumerate(template_texts) if "Immediate Kinship" in t)
        win.combo_cypher_templates.setCurrentIndex(kin_idx)
        self.assertIn("Output: 📊 Table", win.lbl_func_type.text())

        # Canvas mode schema tooltip
        win.load_graph_data(mode="schema")
        self.assertIn("func_calendar_upcoming", win.node_items_map)
        item = win.node_items_map["func_calendar_upcoming"]
        self.assertIn("🕸️ Graph", item.toolTip())
        win.close()

    def test_62_thunderbird_fastmail_calendar_import(self):
        """Verifies Thunderbird Fastmail calendar discovery, schema compliance, and graph ingestion."""
        from import_thunderbird_calendar import (
            DEFAULT_CACHE,
            DEFAULT_PREFS,
            DEFAULT_USER,
            extract_calendar_data,
            parse_thunderbird_prefs,
        )

        # 1. Calendar discovery from prefs.js
        configs = parse_thunderbird_prefs(DEFAULT_PREFS, DEFAULT_USER)
        self.assertEqual(len(configs), 4)
        names = {c["name"] for c in configs.values()}
        self.assertEqual(names, {"Jeff", "Dani", "Gus", "Serena"})

        # Check colors
        by_name = {c["name"]: c for c in configs.values()}
        self.assertEqual(by_name["Jeff"]["color"], "#f57c00")
        self.assertTrue(by_name["Jeff"]["is_primary"])
        self.assertEqual(by_name["Dani"]["color"], "#b71c1c")
        self.assertEqual(by_name["Gus"]["color"], "#388e3c")
        self.assertEqual(by_name["Serena"]["color"], "#243959")

        # 2. Extract and validate calendar dataset
        dataset = extract_calendar_data(DEFAULT_CACHE, configs)
        self.assertGreater(len(dataset["nodes"]), 200)
        self.assertGreater(len(dataset["edges"]), 400)

        is_valid, errors, warnings = self.engine.validate_dataset(dataset)
        self.assertTrue(is_valid, f"Dataset validation failed: {errors}")
        self.assertEqual(len(errors), 0)

        # 3. Verify database state
        self.engine.load_json(dataset)
        cals = self.engine.execute_cypher("MATCH (c:Calendar) RETURN c.id, c.name, c.color ORDER BY c.name").rows
        self.assertEqual(len(cals), 4)
        cal_names = [c["c.name"] for c in cals]
        self.assertEqual(cal_names, ["Dani Calendar", "Gus Calendar", "Jeff Calendar", "Serena Calendar"])

        # Check upcoming events
        res = self.engine.execute_cypher("CALL calendar.upcoming(7) YIELD event, start_time RETURN event.title, start_time")
        self.assertGreater(len(res.rows), 0)

        # Check core person preservation
        p_me = self.engine.execute_cypher("MATCH (p:Person {id: 'person_me'}) RETURN p.stream_id, p.name").rows[0]
        self.assertEqual(p_me["p.name"], "Jeff Weiss")
        self.assertEqual(p_me["p.stream_id"], "stream_data_contacts_v1")

    def test_63_cypher_studio_query_save_persistence(self):
        """Verifies that editing a Cypher query in Cypher Studio and clicking Save persists changes without resetting."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp(TEST_DB)
        win.view.physics_timer.stop()

        # Find a query template in combo
        kin_idx = -1
        for i in range(win.combo_cypher_templates.count()):
            qdata = win.combo_cypher_templates.itemData(i)
            if qdata and qdata.get("id") == "query_family_immediate_kin":
                kin_idx = i
                break
        self.assertNotEqual(kin_idx, -1)
        win.combo_cypher_templates.setCurrentIndex(kin_idx)

        # 1. Edit query text directly in editor
        original_text = win.txt_cypher_input.toPlainText()
        modified_text = original_text + " // Modified for test 63"
        win.txt_cypher_input.setText(modified_text)

        # Save query
        win._on_save_current_query()

        # Verify that editor retains modified text instead of resetting
        self.assertIn("// Modified for test 63", win.txt_cypher_input.toPlainText())

        # Verify persisted in database
        saved_q = win.engine.get_query_function_by_name("Immediate Kinship")
        self.assertIsNotNone(saved_q)
        self.assertIn("// Modified for test 63", saved_q["cypher"])

        # 2. Update parameter default without editing query text
        win.param_inputs["first_name"].setText("Danielle")
        win._on_save_current_query()

        saved_q2 = win.engine.get_query_function_by_name("Immediate Kinship")
        self.assertEqual(saved_q2["params"]["first_name"]["default"], "Danielle")
        self.assertIn("// Modified for test 63", win.txt_cypher_input.toPlainText())

        # 3. Test procedure function query customization (e.g. calendar.upcoming)
        cal_idx = -1
        for i in range(win.combo_cypher_templates.count()):
            qdata = win.combo_cypher_templates.itemData(i)
            if qdata and qdata.get("name") == "calendar.upcoming":
                cal_idx = i
                break
        self.assertNotEqual(cal_idx, -1)
        win.combo_cypher_templates.setCurrentIndex(cal_idx)

        custom_upcoming_query = (
            "CALL calendar.upcoming(7) YIELD event, start_time\n"
            "MATCH (event)-[:part-of]->(c:Calendar)\n"
            "RETURN c.name as Calendar, event.name as Event, start_time as Time"
        )
        win.txt_cypher_input.setText(custom_upcoming_query)

        # Save query
        win._on_save_current_query()

        # Verify that editor retains custom query text instead of resetting
        self.assertEqual(win.txt_cypher_input.toPlainText().strip(), custom_upcoming_query.strip())

        # Verify persisted in database
        saved_cal = win.engine.get_query_function_by_name("calendar.upcoming")
        self.assertIsNotNone(saved_cal)
        self.assertIn("MATCH (event)-[:part-of]->(c:Calendar)", saved_cal["cypher"])

        # Switch away and switch back to verify reload persistence
        win.combo_cypher_templates.setCurrentIndex(kin_idx)
        self.assertIn("// Modified for test 63", win.txt_cypher_input.toPlainText())

        win.combo_cypher_templates.setCurrentIndex(cal_idx)
        self.assertEqual(win.txt_cypher_input.toPlainText().strip(), custom_upcoming_query.strip())

        # Restore modified queries
        win.combo_cypher_templates.setCurrentIndex(kin_idx)
        win.txt_cypher_input.setText(original_text)
        win.param_inputs["first_name"].setText("Jeff")
        win._on_save_current_query()

        win.combo_cypher_templates.setCurrentIndex(cal_idx)
        win.txt_cypher_input.setText("CALL calendar.upcoming(7) YIELD event, start_time")
        win._on_save_current_query()

        win.close()

    def test_64_predicate_parser_and_engine_wtf_fixes(self):
        """Verifies fixes for WTFs: quote-aware logical splitting, STARTS/ENDS WITH, None on missing props, quote escaping, and inspector reset."""
        from PySide6.QtWidgets import QApplication

        from cypher_engine import eval_row_expr, evaluate_row_predicate, split_top_level_logical
        from explorer_gui import GraphExplorerApp

        # 1. Quote-aware logical splitting (no breaking on ' AND ' or ' OR ' inside string literals)
        parts_and = split_top_level_logical("event.title CONTAINS 'Rock AND Roll' AND start_time > '2026-09-01'", "AND")
        self.assertEqual(len(parts_and), 2)
        self.assertEqual(parts_and[0], "event.title CONTAINS 'Rock AND Roll'")
        self.assertEqual(parts_and[1], "start_time > '2026-09-01'")

        parts_or = split_top_level_logical("event.desc CONTAINS 'Rain OR Shine' OR priority = 1", "OR")
        self.assertEqual(len(parts_or), 2)
        self.assertEqual(parts_or[0], "event.desc CONTAINS 'Rain OR Shine'")
        self.assertEqual(parts_or[1], "priority = 1")

        # 2. In-memory predicate evaluation with embedded operators
        test_row = {
            "event": {
                "id": "ev_rock",
                "name": "Rock AND Roll Concert",
                "properties": {"title": "Rock AND Roll Concert", "category": "Live Music Show"},
            },
            "start_time": "2026-09-25 20:00:00",
        }
        self.assertTrue(evaluate_row_predicate(test_row, "event.title CONTAINS 'Rock AND Roll'"))
        self.assertTrue(evaluate_row_predicate(test_row, "event.title STARTS WITH 'Rock'"))
        self.assertTrue(evaluate_row_predicate(test_row, "event.title ENDS WITH 'Concert'"))
        self.assertFalse(evaluate_row_predicate(test_row, "event.title STARTS WITH 'Jazz'"))
        self.assertFalse(evaluate_row_predicate(test_row, "event.title ENDS WITH 'Festival'"))

        # Parenthesized expressions
        self.assertTrue(evaluate_row_predicate(test_row, "(event.title STARTS WITH 'Rock') AND (start_time > '2026-01-01')"))

        # 3. eval_row_expr returning None for missing property lookups
        self.assertIsNone(eval_row_expr(test_row, "event.missing_field"))
        self.assertIsNone(eval_row_expr(test_row, "nonexistent_entity.prop"))
        self.assertEqual(eval_row_expr(test_row, "event.title"), "Rock AND Roll Concert")

        # 4. Engine migration idempotency & fast-path check
        # Calling migrate on clean db returns without error
        self.engine.migrate_named_queries_to_functions()

        # 5. Downstream CALL chaining quote-escaping
        nid_quote = self.engine.upsert_node(
            node_type="Person",
            node_id="person_o'connor_test",
            name="Brian O'Connor",
            properties={"first_name": "Brian", "last_name": "O'Connor"},
        )
        res_quote = self.engine.execute_cypher(r"MATCH (p:Person {id: 'person_o\'connor_test'}) RETURN p.name, p.last_name")
        self.assertEqual(len(res_quote.rows), 1)
        self.assertEqual(res_quote.rows[0]["p.last_name"], "O'Connor")

        # Double-quoted literal test
        res_quote2 = self.engine.execute_cypher('MATCH (p:Person {id: "person_o\'connor_test"}) RETURN p.name, p.last_name')
        self.assertEqual(len(res_quote2.rows), 1)
        self.assertEqual(res_quote2.rows[0]["p.last_name"], "O'Connor")

        # WHERE clause quote escaping test
        res_quote3 = self.engine.execute_cypher(r"MATCH (p:Person) WHERE p.last_name = 'O\'Connor' AND p.id = 'person_o\'connor_test' RETURN p.name, p.last_name")
        self.assertEqual(len(res_quote3.rows), 1)
        self.assertEqual(res_quote3.rows[0]["p.last_name"], "O'Connor")

        self.engine.delete_node(nid_quote)

        # 6. Inspector reset on canvas clear
        QApplication.instance() or QApplication([])
        win = GraphExplorerApp(TEST_DB)
        win.view.physics_timer.stop()

        # Simulate node selected in inspector
        first_node = next(iter(win.node_items_map.values()), None)
        if first_node:
            win._on_node_selected(first_node)
            self.assertFalse(win.inspector_node_tabs.isHidden())

            # Clear/reload graph data -> Inspector must reset
            win.load_graph_data(mode="data")
            self.assertTrue(win.inspector_node_tabs.isHidden(), "Inspector tabs must be hidden when canvas is cleared")
            self.assertFalse(win.lbl_no_selection.isHidden(), "Empty selection banner must be visible after canvas clear")

        win.close()

    def test_65_all_nodes_mode_and_stream_boundary_loading(self):
        """Verifies switching to All Nodes (Data + Schema) mode and stream filtering with boundary loading."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        all_idx = win.mode_combo.findText("All Nodes (Data + Schema)")
        self.assertGreaterEqual(all_idx, 0, "Mode combo must contain 'All Nodes (Data + Schema)'")
        win.mode_combo.setCurrentIndex(all_idx)
        win.view.physics_timer.stop()
        self.assertEqual(win.current_view_mode, "all")
        self.assertGreater(len(win.node_items_map), 0, "All Nodes mode should load nodes onto canvas")

        # Switch to Calendar stream in All mode (exercises boundary node SQL query)
        cal_idx = [i for i in range(win.stream_combo.count()) if "calendar" in win.stream_combo.itemText(i).lower()]
        if cal_idx:
            win.stream_combo.setCurrentIndex(cal_idx[0])
            win.view.physics_timer.stop()
            self.assertGreater(len(win.node_items_map), 0)
            self.assertGreater(len(win.boundary_node_ids), 0)

        win.close()

    def test_66_search_tab_and_canvas_selection(self):
        """Verifies dedicated Search tab, exact-match ranking, and universal canvas selection/pull-in."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        # 1. Verify dedicated Search Tab in right panel
        self.assertTrue(hasattr(win, "tab_search"), "GraphExplorerApp must have tab_search")
        search_tab_idx = -1
        for i in range(win.right_panel.count()):
            if win.right_panel.tabText(i) == "Search":
                search_tab_idx = i
                break
        self.assertGreaterEqual(search_tab_idx, 0, "Right panel must contain 'Search' tab")

        # 2. Test search execution with exact-match prioritization
        win.right_panel.setCurrentWidget(win.tab_search)
        win._run_search("Jeff")
        self.assertIsNotNone(win._last_search_result)
        self.assertGreater(len(win._last_search_result.rows), 0, "Search for 'Jeff' should return results")
        first_row = win._last_search_result.rows[0]["n"]
        # Exact match (name='Jeff' or id='Jeff') should be at the top
        self.assertTrue(
            first_row["name"].lower() == "jeff" or first_row["id"].lower() == "jeff",
            f"First match should be exact match, got: {first_row}",
        )

        # 3. Test universal canvas pull-in for unrendered node
        # Find a node in DB that is not currently rendered on canvas
        unrendered_id = None
        db_node_ids = [r[0] for r in win.engine.conn.execute("SELECT id FROM nodes LIMIT 200;").fetchall()]
        for nid in db_node_ids:
            if nid not in win.node_items_map:
                unrendered_id = nid
                break

        if unrendered_id:
            revealed = win.reveal_node_on_canvas(unrendered_id, select=True, switch_tab=False)
            self.assertIsNotNone(revealed, f"Should reveal unrendered node {unrendered_id}")
            self.assertIn(unrendered_id, win.node_items_map)
            self.assertTrue(revealed.isSelected())
            # Active tab should remain on Search tab (index 1), not forcibly changed to Inspector (index 0)
            self.assertEqual(win.right_panel.currentIndex(), search_tab_idx)

        # 4. Test selecting row in Search results table updates canvas selection
        if win.table_search_results.rowCount() > 1:
            win.table_search_results.selectRow(1)
            selected_node = win.selected_node_item
            expected_id = win._last_search_result.rows[1]["n"]["id"]
            self.assertIsNotNone(selected_node)
            self.assertEqual(selected_node.node_id, expected_id)

        # 5. Test top toolbar search routing
        win.search_input.setText("Serena")
        win._on_search()
        self.assertEqual(win.right_panel.currentWidget(), win.tab_search)
        self.assertGreater(win.table_search_results.rowCount(), 0)

        # 6. Test Inspector Neighbors tab selection canvas reveal
        # Select a node that has neighbors
        node_with_nbrs = None
        for nid, n_item in win.node_items_map.items():
            db_cnt = win.engine.conn.execute(
                "SELECT COUNT(*) FROM edges WHERE source_id = ? OR target_id = ?;", (nid, nid)
            ).fetchone()[0]
            if db_cnt > 0:
                node_with_nbrs = n_item
                break

        if node_with_nbrs:
            win._on_node_selected(node_with_nbrs, switch_tab=True)
            self.assertGreater(win.list_neighbors.count(), 0)
            win.list_neighbors.setCurrentRow(0)
            # Neighbor selection should highlight/select without closing Inspector
            self.assertEqual(win.right_panel.currentIndex(), 0)

        # 7. Test Cypher Studio results selection canvas reveal
        win.right_panel.setCurrentWidget(win.tab_cypher)
        win.txt_cypher_input.setText("MATCH (n:Person) RETURN n LIMIT 3")
        win._on_run_cypher()
        self.assertGreater(win.table_cypher_results.rowCount(), 0)
        win.table_cypher_results.selectRow(0)
        studio_selected_id = win._last_cypher_result.rows[0]["n"]["id"]
        self.assertIn(studio_selected_id, win.node_items_map)
        self.assertTrue(win.node_items_map[studio_selected_id].isSelected())

        # 8. Test double-click to open Inspector
        # Double-clicking search result opens Inspector
        win.right_panel.setCurrentWidget(win.tab_search)
        first_search_item = win.table_search_results.item(0, 0)
        win._on_entity_row_double_clicked(win.table_search_results, win._last_search_result, item=first_search_item)
        self.assertEqual(win.right_panel.currentIndex(), 0, "Double-clicking search row must open Inspector tab")

        # Double-clicking Cypher Studio result opens Inspector
        win.right_panel.setCurrentWidget(win.tab_cypher)
        first_studio_item = win.table_cypher_results.item(0, 0)
        win._on_entity_row_double_clicked(win.table_cypher_results, win._last_cypher_result, item=first_studio_item)
        self.assertEqual(win.right_panel.currentIndex(), 0, "Double-clicking Cypher row must open Inspector tab")

        win.close()

    def test_67_edge_inspector_endpoints_and_navigation(self):
        """Verifies Edge Inspector displays source and target node details and allows jumping to them."""
        from PySide6.QtWidgets import QApplication

        from explorer_gui import GraphExplorerApp

        QApplication.instance() or QApplication([])
        win = GraphExplorerApp("graph.db")
        win.view.physics_timer.stop()

        edges = [item for item in win.scene.items() if hasattr(item, "source_node")]
        self.assertGreater(len(edges), 0, "Graph must contain rendered edges")

        test_edge = edges[0]
        src_node = test_edge.source_node
        tgt_node = test_edge.target_node

        # Select edge
        win._on_edge_selected(test_edge)

        # 1. Verify source and target endpoint displays
        self.assertIn(src_node.name, win.lbl_edge_src.text())
        self.assertIn(src_node.node_type, win.lbl_edge_src.text())
        self.assertIn(src_node.node_id, win.lbl_edge_src.text())

        self.assertIn(tgt_node.name, win.lbl_edge_tgt.text())
        self.assertIn(tgt_node.node_type, win.lbl_edge_tgt.text())
        self.assertIn(tgt_node.node_id, win.lbl_edge_tgt.text())

        # 2. Jump to Source Node
        win._on_jump_to_edge_source()
        self.assertEqual(win.selected_node_item, src_node)
        self.assertTrue(src_node.isSelected())
        self.assertEqual(win.right_panel.currentIndex(), 0, "Inspector tab must be active after jump")

        # 3. Re-select edge and Jump to Target Node
        win._on_edge_selected(test_edge)
        win._on_jump_to_edge_target()
        self.assertEqual(win.selected_node_item, tgt_node)
        self.assertTrue(tgt_node.isSelected())
        self.assertEqual(win.right_panel.currentIndex(), 0, "Inspector tab must be active after jump")

        win.close()

    def test_68_calendar_location_and_address_import(self):
        """Verifies calendar location parsing into Place, PostalAddress, and geographic decomposition."""
        from location_parser import build_location_graph, parse_address_components, parse_calendar_location

        # 1. Test location string classifier
        parsed_venue = parse_calendar_location("Triangle Volleyball Club")
        self.assertEqual(parsed_venue["place_name"], "Triangle Volleyball Club")
        self.assertIsNone(parsed_venue["address_str"])
        self.assertFalse(parsed_venue["is_virtual"])

        parsed_addr = parse_calendar_location("8520 Glenwood Ave, Raleigh, NC 27612")
        self.assertIsNone(parsed_addr["place_name"])
        self.assertEqual(parsed_addr["address_str"], "8520 Glenwood Ave, Raleigh, NC 27612")

        parsed_both = parse_calendar_location("Orange County Sportsplex, 101 Meadowlands Dr, Hillsborough, NC 27278, USA")
        self.assertEqual(parsed_both["place_name"], "Orange County Sportsplex")
        self.assertEqual(parsed_both["address_str"], "101 Meadowlands Dr, Hillsborough, NC 27278, USA")

        parsed_url = parse_calendar_location("https://zoom.us/j/987654321")
        self.assertTrue(parsed_url["is_virtual"])
        self.assertEqual(parsed_url["url"], "https://zoom.us/j/987654321")

        # 2. Test address decomposition
        comp_us = parse_address_components("101 Meadowlands Dr, Hillsborough, NC 27278, USA")
        self.assertIn("101 Meadowlands", comp_us["street_line1"])
        self.assertEqual(comp_us["city"], "Hillsborough")
        self.assertIn(comp_us["state"], ("NC", "North Carolina"))
        self.assertEqual(comp_us["postal_code"], "27278")
        self.assertEqual(comp_us["country"], "United States")

        comp_br = parse_address_components("Engenheiro Serafim Voloschen, 346 - sala 1 e 2, Campina do Siqueira - Curitiba CEP: 80740-040")
        self.assertIn("Serafim Voloschen", comp_br["street_line1"])
        self.assertEqual(comp_br["street_line2"], "sala 1 e 2")
        self.assertEqual(comp_br["city"], "Curitiba")
        self.assertIn(comp_br["state"], ("PR", "Paraná"))
        self.assertIn(comp_br["country"], ("Brazil", "Brasil"))

        comp_uk = parse_address_components("10 Downing St, London SW1A 2AA, UK")
        self.assertIn("10 Downing Street", comp_uk["street_line1"])
        self.assertEqual(comp_uk["city"], "London")
        self.assertEqual(comp_uk["postal_code"], "SW1A 2AA")
        self.assertEqual(comp_uk["country"], "United Kingdom")

        # 3. Test graph building
        url, nodes, edges = build_location_graph(
            "Orange County Sportsplex, 101 Meadowlands Dr, Hillsborough, NC 27278, USA",
            event_id="ev_test_1"
        )
        self.assertIsNone(url)
        node_types = {n["type"] for n in nodes}
        self.assertIn("Place", node_types)
        self.assertIn("PostalAddress", node_types)
        self.assertIn("Street", node_types)
        self.assertIn("City", node_types)
        self.assertIn("StateOrProvince", node_types)
        self.assertIn("Country", node_types)
        self.assertIn("PostalCode", node_types)

        relations = {e["relation"] for e in edges}
        self.assertIn("located_at", relations)
        self.assertIn("has_address", relations)
        self.assertIn("composed_of", relations)
        self.assertIn("part_of", relations)

        # 4. Verify canonical place reconciliation (International School of Curitiba)
        _, isc_nodes, _ = build_location_graph("International School of Curitiba", event_id="ev_test_isc")
        isc_place = next(n for n in isc_nodes if n["type"] == "Place")
        self.assertEqual(isc_place["name"], "International School of Curitiba")
        self.assertEqual(isc_place["id"], "place_international_school_of_curiti")
        self.assertTrue(any(n["type"] == "City" for n in isc_nodes))

        # 5. Verify database Cypher queries on ingested calendar data
        with open("datasets/imports/calendar_sample.json", encoding="utf-8") as f:
            cal_data = json.load(f)
        self.engine.load_json(cal_data)

        res_place = self.engine.execute_cypher(
            "MATCH (ev:CalendarEvent)-[:located_at]->(p:Place) "
            "WHERE p.name = 'Triangle Volleyball Club' "
            "RETURN ev.title, p.name"
        )
        self.assertGreater(len(res_place.rows), 0)

        res_addr = self.engine.execute_cypher(
            "MATCH (ev:CalendarEvent)-[:has_address]->(a:PostalAddress)-[:composed_of]->(c:City) "
            "WHERE c.name = 'Raleigh' "
            "RETURN ev.title, a.name, c.name"
        )
        self.assertGreater(len(res_addr.rows), 0)

        # 6. Verify schema: Place has no address field spoke
        schema_place_fields = self.engine.conn.execute(
            "SELECT json_extract(e.properties, '$.name') FROM edges e "
            "WHERE e.source_id = 'node_place' AND e.relation = 'has_field';"
        ).fetchall()
        field_names = [r[0] for r in schema_place_fields]
        self.assertNotIn("address", field_names, "Place should not have address field spoke")
        self.assertIn("name", field_names)

    def test_69_cypher_write_operations_and_address_procedures(self):
        """Verifies full openCypher write operations (CREATE, MERGE, SET, DETACH DELETE) and address procedures."""
        conn = self.engine.conn

        # 1. CALL address.parse
        res1 = self.engine.execute_cypher('CALL address.parse("3614 Pickett Road, Durham, NC 27705") YIELD street, city, state, postal_code')
        self.assertEqual(len(res1.rows), 1)
        self.assertEqual(res1.rows[0].get("city"), "Durham")
        self.assertEqual(res1.rows[0].get("state"), "NC")

        # 2. CREATE single node with props and RETURN
        res2 = self.engine.execute_cypher("CREATE (n:Person {name: 'Alice Cooper', age: 75}) RETURN n")
        self.assertEqual(len(res2.rows), 1)
        node_n = res2.rows[0]["n"]
        self.assertEqual(node_n["name"], "Alice Cooper")
        self.assertEqual(node_n["properties"]["age"], 75)

        # 3. CREATE connected pattern
        res3 = self.engine.execute_cypher("CREATE (p:Place {name: 'Duke Chapel'})-[:has_address]->(a:PostalAddress {name: '401 Chapel Dr'}) RETURN p.name, a.name")
        self.assertEqual(len(res3.rows), 1)
        self.assertEqual(res3.rows[0]["p.name"], "Duke Chapel")
        self.assertEqual(res3.rows[0]["a.name"], "401 Chapel Dr")

        # 4. MERGE (idempotent creation)
        res4a = self.engine.execute_cypher("MERGE (c:City {name: 'Durham'}) RETURN c")
        c_id = res4a.rows[0]["c"]["id"]
        res4b = self.engine.execute_cypher("MERGE (c:City {name: 'Durham'}) RETURN c")
        self.assertEqual(res4b.rows[0]["c"]["id"], c_id)

        # 5. MATCH ... SET
        res5 = self.engine.execute_cypher("MATCH (p:Person {name: 'Alice Cooper'}) SET p.age = 76 RETURN p.name, p.age")
        self.assertEqual(len(res5.rows), 1)
        self.assertEqual(res5.rows[0]["p.age"], 76)

        # 6. MATCH ... CREATE connected edge
        res6 = self.engine.execute_cypher("MATCH (p:Person {name: 'Alice Cooper'}) CREATE (p)-[:lives_in]->(c:City {name: 'Durham'}) RETURN p.name, c.name")
        self.assertEqual(len(res6.rows), 1)
        self.assertEqual(res6.rows[0]["p.name"], "Alice Cooper")
        self.assertEqual(res6.rows[0]["c.name"], "Durham")
        edge_chk = conn.execute("SELECT relation FROM edges WHERE relation = 'lives_in'").fetchone()
        self.assertIsNotNone(edge_chk)

        # 7. MATCH ... DETACH DELETE
        res7 = self.engine.execute_cypher("MATCH (p:Person {name: 'Alice Cooper'}) DETACH DELETE p")
        self.assertEqual(res7.rows[0]["nodes_deleted"], 1)
        self.assertGreaterEqual(res7.rows[0]["edges_deleted"], 1)
        alice_chk = conn.execute("SELECT id FROM nodes WHERE name = 'Alice Cooper'").fetchone()
        self.assertIsNone(alice_chk)

        # 8. CALL address.ingest
        res8 = self.engine.execute_cypher('CALL address.ingest("3614 Pickett Road, Durham, NC 27705") YIELD address_id, place_id, nodes_created, edges_created')
        self.assertEqual(len(res8.rows), 1)
        self.assertGreater(res8.rows[0]["nodes_created"], 0)
        self.assertGreater(res8.rows[0]["edges_created"], 0)

        # 8b. CALL address.ingest with venue name and string 'None' attach_to parameter
        res8b = self.engine.execute_cypher('CALL address.ingest("180bpm merces", "None") YIELD address_id, place_id, nodes_created, edges_created')
        self.assertEqual(len(res8b.rows), 1)
        self.assertEqual(res8b.rows[0]["place_id"], "place_180bpm_merces")
        self.assertGreater(res8b.rows[0]["nodes_created"], 0)

        # 9. CALL address.parse chained with downstream CREATE
        res9 = self.engine.execute_cypher('CALL address.parse("10 Downing St, London") YIELD city, country CREATE (c:City {name: city, country: country}) RETURN c.name, c.country')
        self.assertEqual(len(res9.rows), 1)
        self.assertEqual(res9.rows[0]["c.name"], "London")
        self.assertEqual(res9.rows[0]["c.country"], "United Kingdom")

        # 10. CALL address.normalize on a single half-parsed PostalAddress
        self.engine.upsert_node(
            "addr_test_half",
            "PostalAddress",
            "1564 Dale Ave San Mateo CA 94401",
            {"street_line1": "1564 Dale Ave San Mateo CA 94401", "stream_id": "stream_data_contacts_v1"},
        )
        res10 = self.engine.execute_cypher('CALL address.normalize("addr_test_half") YIELD address_id, street, city, state, postal_code, country, nodes_created, edges_created')
        self.assertEqual(len(res10.rows), 1)
        self.assertEqual(res10.rows[0]["address_id"], "addr_test_half")
        self.assertEqual(res10.rows[0]["city"], "San Mateo")
        self.assertEqual(res10.rows[0]["postal_code"], "94401")
        self.assertGreater(res10.rows[0]["nodes_created"], 0)
        # Verify decomposed nodes and edges exist in DB
        city_chk = conn.execute("SELECT id FROM nodes WHERE id = 'city_san_mateo'").fetchone()
        self.assertIsNotNone(city_chk)
        edge_chk = conn.execute("SELECT relation FROM edges WHERE source_id = 'addr_test_half' AND target_id = 'city_san_mateo'").fetchone()
        self.assertEqual(edge_chk[0], "composed_of")

        # 11. CALL address.ingest in-place normalization when attach_to is an existing PostalAddress
        self.engine.upsert_node(
            "addr_inplace_target",
            "PostalAddress",
            "2693 Elmira St Denver CO 80238",
            {"street_line1": "2693 Elmira St Denver CO 80238", "stream_id": "stream_data_contacts_v1"},
        )
        res11 = self.engine.execute_cypher('CALL address.ingest("2693 Elmira St Denver CO 80238", "addr_inplace_target") YIELD address_id, nodes_created, edges_created')
        self.assertEqual(len(res11.rows), 1)
        self.assertEqual(res11.rows[0]["address_id"], "addr_inplace_target")
        denver_chk = conn.execute("SELECT id FROM nodes WHERE id = 'city_denver'").fetchone()
        self.assertIsNotNone(denver_chk)
        # Verify no duplicate PostalAddress was created
        dup_chk = conn.execute("SELECT COUNT(*) FROM nodes WHERE type = 'PostalAddress' AND id LIKE 'addr_2693%'").fetchone()
        self.assertEqual(dup_chk[0], 0)

        # 12. CALL address.normalize batch mode on isolated engine
        mem_engine = GraphEngine(":memory:")
        mem_engine.upsert_node(
            "addr_batch_1",
            "PostalAddress",
            "112 Lynwood Place, Chapel Hill NC",
            {"street_line1": "112 Lynwood Place, Chapel Hill NC", "stream_id": "stream_data_contacts_v1"},
        )
        res12 = mem_engine.execute_cypher("CALL address.normalize() YIELD addresses_normalized, nodes_created, edges_created")
        self.assertEqual(res12.rows[0]["addresses_normalized"], 1)
        chapel_chk = mem_engine.conn.execute("SELECT id FROM nodes WHERE id = 'city_chapel_hill'").fetchone()
        self.assertIsNotNone(chapel_chk)
        mem_engine.close()

        # 13. Heuristic / regex fallback parsing
        from location_parser import regex_parse_fallback
        fb = regex_parse_fallback("4203 Tyndrum drive, Durham NC 27705")
        self.assertIsNotNone(fb)
        self.assertEqual(fb["city"], "Durham")
        self.assertEqual(fb["state"], "NC")
        self.assertEqual(fb["postal_code"], "27705")
        self.assertEqual(fb["country"], "United States")

        # 14. CALL address.ingest on address with unit and neighborhood (Campo Comprido, casa 19)
        res14 = self.engine.execute_cypher(
            'CALL address.ingest("Rua Eduardo Sprada, 3439, casa Nº 19, Campo Comprido, Curitiba, PR, 81210-370") '
            'YIELD address_id, district, nodes_created, edges_created'
        )
        self.assertEqual(len(res14.rows), 1)
        self.assertEqual(res14.rows[0]["district"], "Campo Comprido")
        self.assertGreater(res14.rows[0]["nodes_created"], 0)

        # Verify PostalAddress name contains unit and neighborhood
        addr_row = conn.execute("SELECT name, properties FROM nodes WHERE id = ?", (res14.rows[0]["address_id"],)).fetchone()
        self.assertIsNotNone(addr_row)
        self.assertIn("casa Nº 19", addr_row[0])
        self.assertIn("Campo Comprido", addr_row[0])
        self.assertIn("Curitiba", addr_row[0])

        # Verify Neighborhood node exists
        neigh_row = conn.execute("SELECT id, name FROM nodes WHERE id = 'neighborhood_campo_comprido'").fetchone()
        self.assertIsNotNone(neigh_row)
        self.assertEqual(neigh_row[1], "Campo Comprido")

        # Verify edges: (PostalAddress)-[:composed_of]->(Neighborhood) and (Neighborhood)-[:part_of]->(City)
        e_neigh = conn.execute(
            "SELECT relation FROM edges WHERE source_id = ? AND target_id = 'neighborhood_campo_comprido'",
            (res14.rows[0]["address_id"],),
        ).fetchone()
        self.assertIsNotNone(e_neigh)
        self.assertEqual(e_neigh[0], "composed_of")

        e_city = conn.execute(
            "SELECT relation FROM edges WHERE source_id = 'neighborhood_campo_comprido' AND target_id = 'city_curitiba'"
        ).fetchone()
        self.assertIsNotNone(e_city)
        self.assertEqual(e_city[0], "part_of")

    def test_70_generic_message_and_email_composition(self):
        """Verifies universal Message node schema, Topic nodes, and EmailMessage composition."""
        vocab = self.engine.get_schema_vocabulary()
        self.assertIn("Message", vocab["node_types"])
        self.assertIn("Topic", vocab["node_types"])
        self.assertIn("EmailMessage", vocab["node_types"])
        self.assertIn("composed_of", vocab["edge_relations"])
        self.assertIn("has", vocab["edge_relations"])
        self.assertIn("received", vocab["edge_relations"])
        self.assertIn("sent", vocab["edge_relations"])

        # Load updated email sample dataset
        import os
        base = os.path.dirname(os.path.abspath(__file__))
        sample_path = os.path.join(base, "datasets", "imports", "email_sample.json")
        res = self.engine.load_json(sample_path)
        self.assertGreater(res["nodes"], 0)
        self.assertGreater(res["edges"], 0)

        # 1. Generic query: messages sent by person across protocols
        q1 = """MATCH (p:Person)-[:sent]->(m:Message)
                RETURN p.name AS sender, m.text AS text, m.timestamp AS timestamp"""
        res1 = self.engine.execute_cypher(q1)
        self.assertGreater(len(res1.rows), 0, "Should find messages sent by person")

        # 2. Composition query: EmailMessage composed_of Message
        q2 = """MATCH (em:EmailMessage)-[:composed_of]->(m:Message)
                RETURN em.subject AS subject, m.text AS text, m.timestamp AS timestamp"""
        res2 = self.engine.execute_cypher(q2)
        self.assertGreater(len(res2.rows), 0, "Should find EmailMessage composed_of Message")

        # 3. Topic query: Message has Topic
        q3 = """MATCH (m:Message)-[:has]->(t:Topic)
                RETURN t.name AS topic, m.text AS text"""
        res3 = self.engine.execute_cypher(q3)
        self.assertGreater(len(res3.rows), 0, "Should find Messages associated with Topics")

        # 4. Received query: Person received Message
        q4 = """MATCH (p:Person)-[:received]->(m:Message)
                RETURN p.name AS recipient, m.text AS text"""
        res4 = self.engine.execute_cypher(q4)
        self.assertGreater(len(res4.rows), 0, "Should find Messages received by Person")

    def test_72_cleanup_expired_data_and_schema_half_life(self):
        """Verifies schema half-life defaults, date resolution, exemptions, and batched cleanup."""
        # 1. Verify schema defaults are registered
        msg_info = self.engine.get_node_type_info("Message")
        self.assertIsNotNone(msg_info)
        self.assertEqual(msg_info.get("half_life"), 2592000)
        self.assertEqual(msg_info.get("date_fields"), ["timestamp", "date"])

        person_info = self.engine.get_node_type_info("Person")
        self.assertIsNotNone(person_info)
        self.assertEqual(person_info.get("half_life"), 788940000)
        self.assertEqual(person_info.get("date_fields"), ["birth_date"])

        attachment_info = self.engine.get_node_type_info("MediaAttachment")
        self.assertEqual(attachment_info.get("half_life"), 864000)

        # 2. Verify get_effective_half_life and exemptions
        self.assertEqual(self.engine.get_effective_half_life("Message"), 2592000)
        self.assertIsNone(self.engine.get_effective_half_life("Message", node_props={"pinned": True}))
        self.assertIsNone(self.engine.get_effective_half_life("Message", node_props={"is_starred": True}))
        self.assertEqual(self.engine.get_effective_half_life("Message", node_props={"half_life": 500}), 500)

        # 3. Insert test nodes with various dates & statuses
        old_id = self.engine.upsert_node(
            node_type="Message",
            properties={"text": "Old ephemeral chat", "timestamp": "2020-01-01T12:00:00"}
        )
        pinned_id = self.engine.upsert_node(
            node_type="Message",
            properties={"text": "Old pinned chat", "timestamp": "2020-01-01T12:00:00", "pinned": True}
        )
        starred_id = self.engine.upsert_node(
            node_type="Message",
            properties={"text": "Old starred chat", "timestamp": "2020-01-01T12:00:00", "is_starred": True}
        )
        recent_id = self.engine.upsert_node(
            node_type="Message",
            properties={"text": "Recent chat", "timestamp": "2026-10-11T12:00:00"}
        )
        topic_id = self.engine.upsert_node(node_type="Topic", name="CleanupTestTopic")
        self.engine.upsert_edge(old_id, topic_id, "has")
        self.engine.upsert_edge(pinned_id, topic_id, "has")

        # 4. Test dry_run=True
        preview = self.engine.cleanup_expired_data(n=7.0, dry_run=True, node_types=["Message"])
        self.assertGreaterEqual(preview["total_nodes_deleted"], 1)
        self.assertGreaterEqual(preview["total_edges_deleted"], 1)

        # Confirm old_id still exists in DB
        self.assertIsNotNone(self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (old_id,)).fetchone())

        # 5. Test dry_run=False execution
        res = self.engine.cleanup_expired_data(n=7.0, dry_run=False, node_types=["Message"])
        self.assertGreaterEqual(res["total_nodes_deleted"], 1)
        self.assertGreaterEqual(res["total_edges_deleted"], 1)

        # Old unpinned message must be DELETED
        self.assertIsNone(self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (old_id,)).fetchone())
        # Attached edge must be CASCADE DELETED
        self.assertIsNone(self.engine.conn.execute(
            "SELECT id FROM edges WHERE source_id = ? AND target_id = ?;", (old_id, topic_id)
        ).fetchone())

        # Pinned, starred, and recent messages must SURVIVE
        self.assertIsNotNone(self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (pinned_id,)).fetchone())
        self.assertIsNotNone(self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (starred_id,)).fetchone())
        self.assertIsNotNone(self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (recent_id,)).fetchone())
        # Pinned message edge must survive
        self.assertIsNotNone(self.engine.conn.execute(
            "SELECT id FROM edges WHERE source_id = ? AND target_id = ?;", (pinned_id, topic_id)
        ).fetchone())

        # Cleanup test nodes
        self.engine.delete_node(pinned_id)
        self.engine.delete_node(starred_id)
        self.engine.delete_node(recent_id)
        self.engine.delete_node(topic_id)

    def test_72b_cleanup_edge_retention_and_fallback_half_life(self):
        """Verifies co_expire, owned_by_target, pin_target, is_enum exemption, and 60d fallback half_life."""
        now_ts = 1_800_000_000  # 2027-01-15T08:00:00Z
        self.assertIsNone(self.engine.get_effective_half_life("EventReminder"))
        self.assertEqual(
            self.engine.get_effective_half_life("UnregisteredCustomWidget"),
            self.engine.DEFAULT_SCHEMA_HALF_LIFE_SECS,
        )

        # 1. co_expire: Starred EmailMessage keeps its composed Message alive (even when node_types=["Message"])
        em_star = self.engine.upsert_node(
            node_type="EmailMessage",
            name="Starred Email",
            properties={"subject": "Keep", "sent_at": "2020-01-01T00:00:00Z", "is_starred": True},
        )
        msg_star_half = self.engine.upsert_node(
            node_type="Message",
            name="Starred Body",
            properties={"text": "Protected via co_expire", "timestamp": "2020-01-01T00:00:00Z"},
        )
        self.engine.upsert_edge(em_star, msg_star_half, "composed_of")

        # 2. owned_by_target: Coverage survives while InsurancePolicy is active, cascades when Policy expires
        pol_live = self.engine.upsert_node(
            node_type="InsurancePolicy",
            name="Active Policy",
            properties={"policy_number": "P-LIVE", "end_date": "2028-01-01T00:00:00Z"},
        )
        cov_live = self.engine.upsert_node(
            node_type="Coverage",
            name="Dwelling",
            properties={"coverage_type": "Dwelling", "limit_amount": 500000, "created_at": "2018-01-01T00:00:00Z"},
        )
        self.engine.upsert_edge(cov_live, pol_live, "part_of")

        pol_dead = self.engine.upsert_node(
            node_type="InsurancePolicy",
            name="Dead Policy",
            properties={"policy_number": "P-DEAD", "end_date": "2018-01-01T00:00:00Z"},
        )
        cov_cascade = self.engine.upsert_node(
            node_type="Coverage",
            name="Orphan Rider",
            properties={"coverage_type": "Rider", "limit_amount": 1000, "created_at": "2027-01-10T00:00:00Z"},
        )
        self.engine.upsert_edge(cov_cascade, pol_dead, "part_of")

        # 3. pin_target: Live EmailAddress keeps old DomainName alive
        addr_live = self.engine.upsert_node(
            node_type="EmailAddress",
            name="alice@pinned-test.org",
            properties={"address": "alice@pinned-test.org", "created_at": "2026-01-01T00:00:00Z"},
        )
        dom_pinned = self.engine.upsert_node(
            node_type="DomainName",
            name="pinned-test.org",
            properties={"name": "pinned-test.org", "registered_at": "2015-01-01T00:00:00Z"},
        )
        self.engine.upsert_edge(addr_live, dom_pinned, "part_of")

        dom_dead = self.engine.upsert_node(
            node_type="DomainName",
            name="unpinned-test.org",
            properties={"name": "unpinned-test.org", "registered_at": "2015-01-01T00:00:00Z"},
        )

        # Targeted Message pass must NOT tear starred EmailMessage's Message
        self.engine.cleanup_expired_data(n=7.0, dry_run=False, node_types=["Message"], current_time=now_ts)
        self.assertIsNotNone(self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (msg_star_half,)).fetchone())

        # Full pass on test types
        self.engine.cleanup_expired_data(
            n=7.0,
            dry_run=False,
            node_types=["EmailMessage", "Message", "InsurancePolicy", "Coverage", "DomainName", "EventReminder"],
            current_time=now_ts,
        )

        for alive in (em_star, msg_star_half, pol_live, cov_live, addr_live, dom_pinned, "reminder_15m"):
            self.assertIsNotNone(
                self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (alive,)).fetchone(),
                f"Expected {alive} to survive GC",
            )
        for dead in (pol_dead, cov_cascade, dom_dead):
            self.assertIsNone(
                self.engine.conn.execute("SELECT id FROM nodes WHERE id = ?;", (dead,)).fetchone(),
                f"Expected {dead} to expire in GC",
            )

        for cleanup_id in (em_star, msg_star_half, pol_live, cov_live, addr_live, dom_pinned):
            self.engine.delete_node(cleanup_id)

    def test_73_optional_match_cypher(self):
        """Verifies openCypher OPTIONAL MATCH compilation and left-outer-join semantics."""
        # 1. Setup test nodes
        p1 = self.engine.upsert_node(
            node_type="Person",
            name="Joanne Smith",
            properties={"first_name": "Joanne", "last_name": "Smith", "tag": "test_opt"}
        )
        p2 = self.engine.upsert_node(
            node_type="Person",
            name="Joanne Miller",
            properties={"first_name": "Joanne", "last_name": "Miller", "tag": "test_opt"}
        )
        addr1 = self.engine.upsert_node(
            node_type="PostalAddress",
            name="100 Main Street",
            properties={"street": "100 Main Street"}
        )
        comp1 = self.engine.upsert_node(
            node_type="Organization",
            name="Acme Tech",
            properties={"industry": "Technology"}
        )
        self.engine.upsert_edge(p1, addr1, "has_address")
        self.engine.upsert_edge(p1, comp1, "member_of")

        try:
            # 2. Basic OPTIONAL MATCH preserving nodes without downstream relationships
            q1 = """
            MATCH (p:Person)
            WHERE p.tag = 'test_opt'
            OPTIONAL MATCH (p)-[:has_address]->(addr:PostalAddress)
            RETURN p.name AS person_name, addr.name AS address
            ORDER BY p.name
            """
            res1 = self.engine.execute_cypher(q1)
            self.assertEqual(len(res1.rows), 2)
            self.assertEqual(res1.rows[0]["person_name"], "Joanne Miller")
            self.assertIsNone(res1.rows[0]["address"])
            self.assertEqual(res1.rows[1]["person_name"], "Joanne Smith")
            self.assertEqual(res1.rows[1]["address"], "100 Main Street")

            # 3. OPTIONAL MATCH with predicate in optional WHERE clause
            q2 = """
            MATCH (p:Person)
            WHERE p.tag = 'test_opt'
            OPTIONAL MATCH (p)-[:member_of]->(org:Organization)
            WHERE org.industry = 'Finance'
            RETURN p.name AS person_name, org.name AS org_name
            ORDER BY p.name
            """
            res2 = self.engine.execute_cypher(q2)
            self.assertEqual(len(res2.rows), 2)
            # Neither worked in Finance, so org_name should be None for both, but persons preserved
            self.assertIsNone(res2.rows[0]["org_name"])
            self.assertIsNone(res2.rows[1]["org_name"])

            # 4. Multi-hop multiple OPTIONAL MATCH clauses
            q3 = """
            MATCH (p:Person)
            WHERE p.tag = 'test_opt'
            OPTIONAL MATCH (p)-[:has_address]->(addr:PostalAddress)
            OPTIONAL MATCH (p)-[:member_of]->(org:Organization)
            RETURN p.name AS person_name, addr.name AS address, org.name AS org_name
            ORDER BY p.name
            """
            res3 = self.engine.execute_cypher(q3)
            self.assertEqual(len(res3.rows), 2)
            self.assertEqual(res3.rows[0], {"person_name": "Joanne Miller", "address": None, "org_name": None})
            self.assertEqual(res3.rows[1], {"person_name": "Joanne Smith", "address": "100 Main Street", "org_name": "Acme Tech"})

            # 5. Multi-hop OPTIONAL MATCH with predicate referencing terminal node
            p3 = self.engine.upsert_node(
                node_type="Person",
                name="Joanne Kid",
                properties={"first_name": "Kid", "tag": "test_opt"}
            )
            self.engine.upsert_edge(p3, p1, "child_of")
            p4 = self.engine.upsert_node(
                node_type="Person",
                name="Joanne Sibling",
                properties={"first_name": "Sibling", "tag": "test_opt"}
            )
            self.engine.upsert_edge(p4, p1, "child_of")

            q4 = """
            MATCH (p:Person {name: 'Joanne Kid'})
            OPTIONAL MATCH (p)-[:child_of]->(parent:Person)<-[:child_of]-(sib:Person)
            WHERE sib.id <> p.id
            RETURN p.name AS child_name, collect(DISTINCT parent.name) AS parents, collect(DISTINCT sib.name) AS siblings
            """
            res4 = self.engine.execute_cypher(q4)
            self.assertEqual(len(res4.rows), 1)
            self.assertEqual(res4.rows[0]["child_name"], "Joanne Kid")
            self.assertEqual(res4.rows[0]["parents"], ["Joanne Smith"])
            self.assertEqual(res4.rows[0]["siblings"], ["Joanne Sibling"])
        finally:
            self.engine.delete_node(p1)
            self.engine.delete_node(p2)
            try:
                self.engine.delete_node(p3)
            except Exception:
                pass
            try:
                self.engine.delete_node(p4)
            except Exception:
                pass
            self.engine.delete_node(addr1)
            self.engine.delete_node(comp1)

    def test_74_identity_registry_and_signed_state_roots(self):
        """Verifies unified identities registry, compact integer attribution, bucketed state hashing, and Ed25519 signing/verification."""
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from cryptography.hazmat.primitives import serialization

        # 1. Verify schema tables and columns
        id_tbl = self.engine.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='identities';").fetchone()
        self.assertIsNotNone(id_tbl, "identities table must exist")
        bucket_tbl = self.engine.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='identity_buckets';").fetchone()
        self.assertIsNotNone(bucket_tbl, "identity_buckets table must exist")
        items_tbl = self.engine.conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='identity_items';").fetchone()
        self.assertIsNotNone(items_tbl, "identity_items table must exist")

        node_cols = [r["name"] for r in self.engine.conn.execute("PRAGMA table_info(nodes);").fetchall()]
        self.assertIn("identity_id", node_cols, "nodes table must have identity_id column")
        edge_cols = [r["name"] for r in self.engine.conn.execute("PRAGMA table_info(edges);").fetchall()]
        self.assertIn("identity_id", edge_cols, "edges table must have identity_id column")

        # 2. Register identity and test interning
        ident_str = "stream:test_signed_actor_74"
        ident_id = self.engine.get_or_create_identity(ident_str, kind="stream")
        self.assertIsInstance(ident_id, int)
        self.assertGreater(ident_id, 0)
        # Idempotence check
        self.assertEqual(self.engine.get_or_create_identity(ident_str), ident_id)
        # Retrieval check
        rec = self.engine.get_identity(ident_id)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["identifier"], ident_str)

        # 3. Attributed Graph Insertions
        p1 = self.engine.upsert_node(
            node_type="Person",
            name="Alice Verified",
            properties={"role": "Lead Architect", "tag": "test_74"},
            identity_id=ident_id,
        )
        p2 = self.engine.upsert_node(
            node_type="Person",
            name="Bob Verified",
            properties={"role": "Security Researcher", "tag": "test_74"},
            identity_id=ident_id,
        )
        self.engine.upsert_edge(p1, p2, "collaborates_with", properties={"project": "CryptoGraph"}, identity_id=ident_id)

        try:
            # Check integer foreign key on nodes and edges
            n1_row = self.engine.conn.execute("SELECT identity_id FROM nodes WHERE id = ?;", (p1,)).fetchone()
            self.assertEqual(n1_row["identity_id"], ident_id)
            n2_row = self.engine.conn.execute("SELECT identity_id FROM nodes WHERE id = ?;", (p2,)).fetchone()
            self.assertEqual(n2_row["identity_id"], ident_id)
            e_row = self.engine.conn.execute("SELECT identity_id FROM edges WHERE source_id = ? AND target_id = ?;", (p1, p2)).fetchone()
            self.assertEqual(e_row["identity_id"], ident_id)

            # 4. Verify bucketed items and initial root hash
            item_count = self.engine.conn.execute("SELECT count(*) AS c FROM identity_items WHERE identity_id = ?;", (ident_id,)).fetchone()["c"]
            self.assertEqual(item_count, 3, "2 nodes and 1 edge must be tracked in identity_items")
            initial_ident = self.engine.get_identity(ident_id)
            self.assertIsNotNone(initial_ident["root_hash"])

            # 5. Ed25519 Key Generation and Signing
            priv_key = ed25519.Ed25519PrivateKey.generate()
            priv_hex = priv_key.private_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PrivateFormat.Raw,
                encryption_algorithm=serialization.NoEncryption(),
            ).hex()

            sign_res = self.engine.sign_identity_state(ident_id, priv_hex)
            self.assertEqual(sign_res["version"], 1)
            self.assertIsNotNone(sign_res["signature"])
            self.assertIsNotNone(sign_res["pubkey"])

            # 6. Verify Authenticity against Live Graph
            ver_res = self.engine.verify_identity_authenticity(ident_id)
            self.assertTrue(ver_res["valid"], f"Authenticity verification should pass: {ver_res}")
            self.assertEqual(ver_res["root_hash"], sign_res["root_hash"])

            # 7. In-place Update and Re-signing
            self.engine.upsert_node(
                node_id=p1,
                node_type="Person",
                name="Alice Verified Principal",
                properties={"role": "Chief Architect", "tag": "test_74"},
                identity_id=ident_id,
            )
            # Prior signature should fail live check because state changed
            pre_resign_ver = self.engine.verify_identity_authenticity(ident_id)
            self.assertFalse(pre_resign_ver["valid"], "Prior signature should not match modified live state")

            # Re-sign updated state
            sign2_res = self.engine.sign_identity_state(ident_id, priv_hex)
            self.assertEqual(sign2_res["version"], 2, "Version must increment on second sign")
            post_resign_ver = self.engine.verify_identity_authenticity(ident_id)
            self.assertTrue(post_resign_ver["valid"], "Signature over updated state must verify")

            # 8. Tamper Detection (Direct SQLite mutation)
            self.engine.conn.execute("UPDATE nodes SET name = 'Tampered Alice' WHERE id = ?;", (p1,))
            self.engine.conn.commit()
            tamper_ver = self.engine.verify_identity_authenticity(ident_id)
            self.assertFalse(tamper_ver["valid"])
            self.assertIn("Live graph data does not match", tamper_ver["reason"])

            # Revert tamper and re-sign for cypher tests
            self.engine.conn.execute("UPDATE nodes SET name = 'Alice Verified Principal' WHERE id = ?;", (p1,))
            self.engine.conn.commit()
            self.engine.sign_identity_state(ident_id, priv_hex)

            # 9. openCypher Integration
            # Query by integer identity_id
            q1 = f"MATCH (p:Person) WHERE p.identity_id = {ident_id} RETURN p.name, p.identity ORDER BY p.name"
            res1 = self.engine.execute_cypher(q1)
            self.assertEqual(len(res1.rows), 2)
            self.assertEqual(res1.rows[0]["p.name"], "Alice Verified Principal")
            self.assertEqual(res1.rows[0]["p.identity"], ident_str)

            # Query by string identity
            q2 = f"MATCH (p:Person) WHERE p.identity = '{ident_str}' RETURN p.name, p.identity_id ORDER BY p.name"
            res2 = self.engine.execute_cypher(q2)
            self.assertEqual(len(res2.rows), 2)
            self.assertEqual(res2.rows[0]["p.name"], "Alice Verified Principal")
            self.assertEqual(res2.rows[0]["p.identity_id"], ident_id)

        finally:
            self.engine.delete_node(p1)
            self.engine.delete_node(p2)
            self.engine.conn.execute("DELETE FROM identities WHERE id = ?;", (ident_id,))
            self.engine.conn.commit()


if __name__ == "__main__":
    unittest.main()



