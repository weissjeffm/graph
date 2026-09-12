# Graph Node: Embedded Property Graph for LLMs & Humans

A lightweight, zero-dependency embedded Property Graph database built on **SQLite**, designed to act as a local node in a shared knowledge network.

---

## Key Features

1. **2-Table Property Graph (`nodes`, `edges`)**:
   - Universal storage for all entities, schemas, relations, documents, chats, and tables.
   - Dynamic JSON attributes via `properties JSON`.
   - Native bidirectional traversal indexes.

2. **Self-Grounding Metamodel (Bootstrap Core)**:
   - Root self-describing **`Type`** node.
   - **`NodeType`** (constrains entity properties & aliases).
   - **`RelationType`** (constrains source/target types, inverses, and edge fields).
   - **`DerivedRelation`** (virtual edges defined via Cypher pattern macros).

3. **Sub-Millisecond Spreading Activation**:
   - Multi-source relevance engine running directly inside SQLite via recursive CTEs in **<1ms** on 1M+ nodes.
   - Solves the "relevance problem" by finding structural intersections of query anchors.

4. **Cypher Macro Expansion**:
   - Write natural queries like `MATCH (s)-[:daughter_of]->(p)` or `MATCH (c)-[:coach_of]->(a)`.
   - Expands dynamically into concrete base paths (`[:child_of]` + `gender: female`, or `[:manages]->(:Organization)<-[:member_of]`).

5. **Integrated FTS5 Full-Text Search**:
   - Instant fuzzy search over node names, aliases, and JSON properties.

6. **Composite Document/Chat Nodes**:
   - Store linear streams (WhatsApp conversations, email threads, tabular datasets) as structured array payloads in a single node without linked-list traversal penalties.

---

## Seed Ontology Included

* **Node Types:** `Person`, `Organization`, `Place`, `Event`, `Document`, `Concept`, `ChatSession`, `Dataset`.
* **Base Relations:** `contains`, `member_of`, `located_at`, `occurs_at`, `manages`, `references`, `child_of`.
* **Derived Relations (Macros):** `daughter_of`, `son_of`, `teammate_of`, `coach_of`.

---

## Quick Start

### 1. Initialize Database & Load Bootstrap Schemas
```bash
python3 init_db.py
```

### 2. Run Test Suite
```bash
python3 test_graph.py
```

### 3. Python API Example
```python
from graph_engine import GraphEngine

engine = GraphEngine("graph.db")

# Add entities
engine.upsert_node("person_serena", "Person", "Serena Weiss", {"gender": "female", "birthday": "2012-05-14"})
engine.upsert_node("org_spikers", "Organization", "Spikers U14 Volleyball", {"sport": "volleyball"})
engine.upsert_edge("person_serena", "org_spikers", "member_of", {"jersey": 12})

# Spreading Activation (Relevance Search)
hotspots = engine.spreading_activation(anchor_ids=["person_serena"])

# Cypher Macro Expansion
expanded = engine.expand_cypher_macros("MATCH (s)-[:daughter_of]->(p) RETURN s")
print(expanded)
# -> MATCH (s:Person {gender: 'female'})-[:child_of]->(p:Person) RETURN s
```
