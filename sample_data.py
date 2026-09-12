"""
Populates graph.db with realistic sample data for testing.
"""

from graph_engine import GraphEngine

def populate_sample_data(db_path: str = "graph.db"):
    engine = GraphEngine(db_path)
    engine.init_schema()
    engine.load_bootstrap_ontology()

    # 1. People (demonstrating format_string: "$first_name $last_name")
    engine.upsert_node("person_me", "Person", properties={"first_name": "Jeff", "last_name": "Weiss", "role": "Parent"})
    engine.upsert_node("person_sarah", "Person", properties={"first_name": "Sarah", "last_name": "Weiss", "role": "Parent"})
    engine.upsert_node("person_serena", "Person", properties={"first_name": "Serena", "last_name": "Weiss", "gender": "female", "birthday": "2012-05-14", "allergy": "peanuts"})
    engine.upsert_node("person_leo", "Person", properties={"first_name": "Leo", "last_name": "Weiss", "gender": "male", "birthday": "2015-09-20"})
    engine.upsert_node("person_coach_dave", "Person", properties={"first_name": "Coach", "last_name": "Dave", "phone": "555-0199", "role": "Head Coach"})
    engine.upsert_node("person_maya", "Person", properties={"first_name": "Maya", "last_name": "Lin", "gender": "female", "role": "Teammate"})
    engine.upsert_node("person_dr_smith", "Person", properties={"first_name": "Dr.", "last_name": "Smith", "role": "Pediatrician", "clinic": "Metro Health"})

    # 2. Organizations
    engine.upsert_node("org_spikers", "Organization", properties={"name": "Spikers U14 Volleyball", "sport": "volleyball", "season": "Fall 2026"})
    engine.upsert_node("org_lincoln_school", "Organization", properties={"name": "Lincoln Middle School", "category": "School", "grade": 8})
    engine.upsert_node("org_soccer_club", "Organization", properties={"name": "Metro Soccer League", "sport": "soccer"})

    # 3. Places
    engine.upsert_node("place_gym", "Place", properties={"name": "High School Gym", "address": "100 Main St", "type": "Indoor"})
    engine.upsert_node("place_south_field", "Place", properties={"name": "South Field", "address": "400 Park Ave", "type": "Outdoor"})

    # 4. Events
    engine.upsert_node("event_volleyball_practice", "Event", properties={"title": "Volleyball Practice", "recurring_schedule": "Tuesdays 17:00 - 18:30, Saturdays 10:00 - 11:30"})
    engine.upsert_node("event_soccer_match", "Event", properties={"title": "Outdoor Soccer Match", "date": "2026-09-12", "time": "15:00"})

    # 5. Documents / Forecast
    engine.upsert_node("doc_forecast", "Document", properties={"title": "Today Weather Forecast", "summary": "90% chance of heavy rain at 15:00", "precipitation": "90%"})

    # 6. Concepts
    engine.upsert_node("concept_today", "Concept", properties={"name": "Today (2026-09-12)", "date": "2026-09-12"})
    engine.upsert_node("concept_rain", "Concept", properties={"name": "Rain & Weather", "severity": "High"})

    # 7. ChatSession
    engine.upsert_node("chat_volleyball_carpool", "ChatSession", properties={
        "title": "WhatsApp Carpool Chat",
        "channel": "WhatsApp",
        "date": "2026-09-08",
        "messages": [
            {"time": "14:02", "sender": "Coach Dave", "text": "Practice is moved to 16:30 today at High School Gym"},
            {"time": "14:04", "sender": "Me", "text": "Got it, I will drive Serena and Maya"}
        ],
        "summary": "Practice moved to 16:30. Coordinated ride for Serena and Maya."
    })

    # Edges
    # Family (spouse_of, child_of)
    engine.upsert_edge("person_me", "person_sarah", "spouse_of")
    engine.upsert_edge("person_serena", "person_me", "child_of")
    engine.upsert_edge("person_serena", "person_sarah", "child_of")
    engine.upsert_edge("person_leo", "person_me", "child_of")
    engine.upsert_edge("person_leo", "person_sarah", "child_of")
    
    # Sports & School
    engine.upsert_edge("person_serena", "org_spikers", "member_of", {"jersey": 12, "position": "Setter"})
    engine.upsert_edge("person_maya", "org_spikers", "member_of", {"jersey": 7})
    engine.upsert_edge("person_coach_dave", "org_spikers", "manages", {"title": "Head Coach"})
    engine.upsert_edge("person_serena", "org_lincoln_school", "member_of", {"role": "Student"})
    engine.upsert_edge("person_serena", "person_dr_smith", "references", {"relationship": "Patient"})

    # Events & Locations
    engine.upsert_edge("org_spikers", "event_volleyball_practice", "occurs_at")
    engine.upsert_edge("event_volleyball_practice", "place_gym", "located_at")

    # Soccer, Weather & Umbrella scenario
    engine.upsert_edge("person_me", "event_soccer_match", "member_of", {"role": "Spectator"})
    engine.upsert_edge("event_soccer_match", "concept_today", "occurs_at")
    engine.upsert_edge("event_soccer_match", "place_south_field", "located_at")
    engine.upsert_edge("place_south_field", "doc_forecast", "references")
    engine.upsert_edge("doc_forecast", "concept_rain", "references")

    # Chat references
    engine.upsert_edge("chat_volleyball_carpool", "person_coach_dave", "references")
    engine.upsert_edge("chat_volleyball_carpool", "person_serena", "references")
    engine.upsert_edge("chat_volleyball_carpool", "event_volleyball_practice", "references")

    engine.conn.commit()
    engine.close()
    print("✓ Sample data loaded into", db_path)

if __name__ == "__main__":
    populate_sample_data("graph.db")
