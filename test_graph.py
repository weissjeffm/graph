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
            {"gender": "female", "birth_date": "2012-05-14"}
        )
        self.engine.upsert_node(
            "org_spikers", "Organization", "Spikers U14 Volleyball Club",
            {"sport": "volleyball", "season": "Fall 2026"}
        )
        self.engine.upsert_node(
            "person_coach_dave", "Person", "Coach Dave",
            {"phone": "555-0199"}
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
            energy_cutoff=0.1,
            limit=30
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
        hit_ids = [h["id"] for h in hits]
        self.assertIn("chat_session_001", hit_ids)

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
        self.assertIn("birth_date", person_field_names)
        self.assertIn("birth_place", person_field_names)
        self.assertIn("death_date", person_field_names)
        self.assertNotIn("birthday", person_field_names)
        self.assertNotIn("email", person_field_names)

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
        self.assertIn("JOIN edges AS e__e1 ON e__e1.source_id = n_p.id AND e__e1.target_id = n_o.id AND e__e1.relation = 'member_of'", sql2)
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
        self.engine.upsert_node("person_me", "Person", "Jeff Weiss", {"first_name": "Jeff", "last_name": "Weiss", "gender": "male"})
        self.engine.upsert_node("person_sarah", "Person", "Sarah Weiss", {"first_name": "Sarah", "last_name": "Weiss", "gender": "female"})
        self.engine.upsert_edge("person_serena", "person_me", "child_of")
        self.engine.upsert_edge("person_me", "person_sarah", "spouse_of")

        # 7. Test Query Execution against graph data
        res_org = self.engine.execute_cypher("MATCH (p:Person)-[:member_of]->(o:Organization) RETURN p.name, o.name")
        self.assertGreater(len(res_org.rows), 0)
        names = [r["p.name"] for r in res_org.rows]
        self.assertIn("Serena Weiss", names)
        self.assertIn("person_serena", res_org.matched_node_ids)

        # 8. Test Macro Query Execution (:daughter_of expanded to :child_of + female)
        res_macro = self.engine.execute_cypher("MATCH (s)-[:daughter_of]->(p) WHERE p.name CONTAINS 'Jeff' RETURN s.name, p.name")
        self.assertEqual(len(res_macro.rows), 1)
        self.assertEqual(res_macro.rows[0]["s.name"], "Serena Weiss")
        self.assertEqual(res_macro.rows[0]["p.name"], "Jeff Weiss")

        # 9. Test Undirected Query Execution (:spouse_of)
        res_spouse = self.engine.execute_cypher("MATCH (p:Person)-[:spouse_of]-(s:Person) RETURN p.first_name, s.first_name")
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
                    "properties": {
                        "text": "Hello test",
                        "timestamp": "2026-09-13T10:00:00"
                    }
                }
            ],
            "edges": [
                {
                    "source_id": "person_me",
                    "target_id": "msg_val_test_01",
                    "relation": "sent",
                    "properties": {}
                }
            ]
        }
        is_valid, errors, warnings = self.engine.validate_dataset(valid_data)
        self.assertTrue(is_valid)
        self.assertEqual(len(errors), 0)

        # 2. Invalid dataset checks
        invalid_data = {
            "nodes": [
                {"id": "bad_msg", "type": "Message", "properties": {}},
                {"id": "mystery_node", "type": "Spaceship", "properties": {}}
            ],
            "edges": [
                {"source_id": "bad_msg", "target_id": "nonexistent_target", "relation": "teleported_to"}
            ]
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
        
        qapp = QApplication.instance() or QApplication([])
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
        self.assertIn("David Weiss", rel_names)     # father (1 hop)
        self.assertIn("Sarah Weiss", rel_names)     # spouse (1 hop)
        self.assertIn("Serena Weiss", rel_names)    # child (1 hop)
        self.assertIn("Leo Weiss", rel_names)       # child (1 hop)
        self.assertIn("Lisa Weiss", rel_names)      # sister (2 hops via David Weiss)
        self.assertEqual(len(res1.rows), 5)

        # 2. Verify canvas tracking IDs capture all traversed nodes and edges
        self.assertIn("person_me", res1.matched_node_ids)
        self.assertIn("person_lisa", res1.matched_node_ids)  # Lisa
        self.assertIn("person_david", res1.matched_node_ids) # David
        self.assertGreaterEqual(len(res1.matched_edge_ids), 5)

        # 3. Exact hop filter (*2)
        q2 = "MATCH (me:Person)-[:child_of|spouse_of*2]-(rel:Person) WHERE me.first_name = 'Jeff' RETURN DISTINCT rel.name"
        res2 = self.engine.execute_cypher(q2)
        names_hop2 = {r["rel.name"] for r in res2.rows}
        self.assertIn("Lisa Weiss", names_hop2)
        self.assertNotIn("David Weiss", names_hop2) # David is strictly 1 hop

        # 4. Traversal depth expression access (r.depth)
        q3 = "MATCH (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person) WHERE me.first_name = 'Jeff' AND rel.first_name = 'Lisa' RETURN rel.name, r.depth"
        res3 = self.engine.execute_cypher(q3)
        self.assertEqual(len(res3.rows), 1)
        self.assertEqual(res3.rows[0]["rel.name"], "Lisa Weiss")
        self.assertEqual(res3.rows[0]["r.depth"], 2)

        # 5. Verify shortest path deduplication (spouse is depth 1, not duplicated via children)
        q4 = "MATCH (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person) WHERE me.first_name = 'Jeff' RETURN rel.name, r.depth"
        res4 = self.engine.execute_cypher(q4)
        self.assertEqual(len(res4.rows), 5) # Exactly 1 row per relative
        sarah_hops = [r["r.depth"] for r in res4.rows if r["rel.name"] == "Sarah Weiss"]
        self.assertEqual(sarah_hops, [1])

        # 6. Verify allPaths(...) wrapper returns all alternate combinatorial paths
        q5 = "MATCH allPaths((me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person)) WHERE me.first_name = 'Jeff' RETURN rel.name, r.depth"
        res5 = self.engine.execute_cypher(q5)
        self.assertGreater(len(res5.rows), 5) # Multiple paths to same relative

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

        app = QApplication.instance() or QApplication([])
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
        self.assertEqual(extracted["custom_prop"], 999)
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
        from explorer_gui import NodeItem, EdgeItem

        app = QApplication.instance() or QApplication([])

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
        self.assertEqual(len(offsets), 3, "Parallel edges between Person and String must receive distinct curve offsets")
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
        from explorer_gui import NodeItem, EdgeItem, GraphView
        from PySide6.QtWidgets import QApplication, QGraphicsScene
        from PySide6.QtCore import QPointF

        app = QApplication.instance() or QApplication([])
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
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QPointF
        from explorer_gui import GraphExplorerApp

        qapp = QApplication.instance() or QApplication([])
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
            pos_y=888.0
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
        from PySide6.QtWidgets import QApplication
        from unittest.mock import patch
        from explorer_gui import GraphExplorerApp

        qapp = QApplication.instance() or QApplication([])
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
            pos_y=240.0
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
        app.form_node_props.set_type_and_values("Person", properties={"first_name": "UpdatedChild", "last_name": "Weiss"})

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
        from PySide6.QtWidgets import QApplication, QMessageBox
        from unittest.mock import patch
        from explorer_gui import GraphExplorerApp, EdgeItem

        qapp = QApplication.instance() or QApplication([])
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
        self.engine.upsert_node("person_nyc_contact", "Person", "NYC Contact", {"first_name": "NYC", "last_name": "Contact"})
        self.engine.upsert_node("person_ist_contact", "Person", "Istanbul Contact", {"first_name": "Istanbul", "last_name": "Contact"})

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


if __name__ == "__main__":
    unittest.main()



