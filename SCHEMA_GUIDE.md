# Graph Node Schema Design Guide

This guide establishes the architectural principles, metamodel structure, and best practices for authoring schemas in the **Graph Node** embedded property graph.

---

## 1. Core Philosophy & The Queryability Contract

**Graph Node** is an embedded property graph built on SQLite, designed as the personal world-model and working memory for AI assistants and humans. 

### The Queryability Contract
> **"If a relation or entity is not documented so that it can be queried effectively, there is no point in putting it in the graph."**

In this architecture, schemas are **prescriptive**, not merely suggestive:
1. **No Invisible Data**: An agent (or human) relies on `AgentGraphHarness.list_streams()` and `get_schema()` to discover what exists. An arbitrary, undeclared edge type (e.g. `contains_secret_widget`) is invisible to the LLM agent, ignored by Cypher macro expanders, and unaccounted for by spreading activation algorithms.
2. **Schema-First Evolution**: If an ingestion stream or user domain introduces a new entity or relationship, define it within a `SchemaStream` module first (or alongside the data). This guarantees every node and edge has defined semantics, query templates, and indexing.

---

## 2. Universal Physical Model vs. Self-Grounding Metamodel

### 2.1 Universal 2-Table Physical Storage
The database maintains strict physical minimalism using two core tables and an FTS5 full-text index:

```sql
nodes     (id TEXT PRIMARY KEY, type TEXT, name TEXT, properties JSON, created_at, updated_at)
edges     (id INTEGER PK, source_id, target_id, relation TEXT, properties JSON, created_at)
nodes_fts (FTS5 virtual table synchronized via SQLite triggers for instant fuzzy search)
```

### 2.2 The Self-Grounding Metamodel
The ontology is stored **inside the graph itself**. All schemas are loaded as first-class nodes:

* **`Type`**: The root metatype of all types and relations.
* **`NodeType`**: Defines an entity schema, required/optional fields, formatting string, and aliases.
* **`RelationType`**: Declares valid edge relationships, inverse relations, and symmetry.
* **`DerivedRelation`**: Declares virtual/computed edges expanded via Cypher regex macros.
* **`ValueType`**: Defines primitive scalars (`String`, `Integer`, `Date`) or composite/generic types (`List<T>`, `TimeRange`).
* **`SchemaStream`**: A modular, versioned ontology package with explicit prerequisites (`dependencies`).
* **`NamedQuery`**: A parameterized, schema-packaged Cypher query template.
* **`QueryFunction`**: A composable, callable procedure (implemented in Cypher or Python) that automatically exports as an OpenAI/Claude tool-calling schema.
* **`PathSummary`**: Semantic path contraction rules that translate raw traversal paths into human-friendly relationship titles (e.g., `(a)-[:child_of]->(p)<-[:child_of]-(b)` $\rightarrow$ `"sibling"`).

---

## 3. The 6 Principles of Good Schema Design

### Principle 1: Re-Use Generic Edge Verbs — Avoid Relational Proliferation
> **Rule**: Do not bake the entity type or subtype into the edge name. Let the connected nodes provide the domain specificity.

* ❌ **Anti-Pattern (Proliferation)**:
  - `(:Folder)-[:contains_folder]->(:Folder)`
  - `(:Folder)-[:contains_file]->(:File)`
  - `(:Person)-[:member_of_volleyball_team]->(:Team)`
  - `(:Person)-[:owns_car]->(:Vehicle)`
  - `(:Person)-[:has_daughter]->(:Person)`

* ✅ **Canonical Pattern (Generic & Normalized)**:
  - `(:File)-[:part_of]->(:Folder)` and `(:Folder)-[:part_of]->(:Filesystem)`
  - `(:Person)-[:member_of]->(:Organization {sport: 'volleyball'})`
  - `(:Person)-[:owns]->(:Vehicle)`
  - `(:Person {gender: 'female'})-[:child_of]->(:Person)`

**Why this matters**:
- **Universal Traversal**: A query like `MATCH (child)-[:part_of*]->(root)` traverses file hierarchies, administrative geographic divisions (Street $\rightarrow$ City $\rightarrow$ State), and organizational charts using the exact same query syntax.
- **Spreading Activation**: Spreading activation algorithms diffuse relevance energy across standard structural edges (`part_of`, `references`, `member_of`) without needing special-case rules for dozens of one-off relation names.

---

### Principle 2: Composition Over Subclassing (`composed_of` instead of `subclass_of`)
`subclass_of` / `is_a` is explicitly **deprecated** in this metamodel.

* **The Rule**: Model specialization as composition:
  $$\text{(BaseType)}-[\text{:composed\_of}]\rightarrow\text{(SpecializedType)}$$
  Define specialized properties directly on the specialized node.
* **Examples**:
  - `(Organization)-[:composed_of]->(FinancialInstitution)`
  - `(Organization)-[:composed_of]->(Insurer)`
  - `(Organization)-[:composed_of]->(TelecomCarrier)`
  - `(Property)-[:composed_of]->(RealEstateProperty)`

**Why this matters**:
This avoids brittle, deep object-oriented inheritance hierarchies. An entity can participate in general organizational queries while extending specialized insurance or banking fields when needed.

* **Edge `retention` coupling for half-life GC**:
  Every `NodeType` declares an integer `half_life` in seconds (defaulting to `5184000` / 60 days if omitted). Unannotated edges default to `"retention": "independent"`. On schema template edges (or individual instance edges), set `"retention"` when lifetimes are coupled:
  - `"co_expire"` on subtyping `composed_of` edges (`EmailMessage -> Message`, `Organization -> Insurer`) so both halves live and expire as one unit.
  - `"owned_by_target"` / `"owned_by_source"` on dependent sub-parts (`Coverage -[:part_of]-> InsurancePolicy`) so parts cascade with their owner.
  - `"pin_target"` / `"pin_source"` on shared normalized components or active containers (`PostalAddress -> City`, `EmailAddress -> DomainName`, `Message -> ChatSession`) so targets stay alive while referenced.

---

### Principle 3: Virtual Derived Relations (Macros) Over Redundant Storage
> **Rule**: Never persist a redundant edge in the database if it can be deterministically inferred from base edges and node attributes.

Instead of writing data ingestion scripts that insert duplicate edges (`daughter_of`, `son_of`, `sibling_of`, `teammate_of`), declare a `DerivedRelation` in the schema with a regex expansion:

#### Example A: Offspring Specialization (`daughter_of`)
```json
{
  "id": "macro_daughter_of",
  "type": "DerivedRelation",
  "name": "daughter_of",
  "properties": {
    "description": "Virtual edge for female offspring.",
    "macro_regex": "\\((?P<a>\\w+)\\)-\\[:daughter_of\\]->\\((?P<b>\\w+)\\)",
    "macro_expansion": "(\\g<a>:Person {gender: 'female'})-[:child_of]->(\\g<b>:Person)"
  }
}
```
* **User/Agent Query**: `MATCH (s)-[:daughter_of]->(p) RETURN s`
* **Underlying Query**: `MATCH (s:Person {gender: 'female'})-[:child_of]->(p:Person) RETURN s`

#### Example B: Peer Relationships (`teammate_of`)
```json
{
  "id": "macro_teammate_of",
  "type": "DerivedRelation",
  "name": "teammate_of",
  "properties": {
    "description": "Virtual edge connecting athletes who share a team organization.",
    "macro_regex": "\\((?P<a>\\w+)\\)-\\[:teammate_of\\]->\\((?P<b>\\w+)\\)",
    "macro_expansion": "(\\g<a>)-[:member_of]->(_gen_team:Organization)<-[:member_of]-(\\g<b>)"
  }
}
```

#### Example C: Transaction Endpoints (`transferred_to`)
```json
{
  "id": "macro_transferred_to",
  "type": "DerivedRelation",
  "name": "transferred_to",
  "properties": {
    "description": "Virtual edge connecting sender account to receiver account via payment.",
    "macro_regex": "\\((?P<a>\\w+)\\)-\\[:transferred_to\\]->\\((?P<b>\\w+)\\)",
    "macro_expansion": "(\\g<a>)<-[:source]-(_gen_pay:Payment)-[:destination]->(\\g<b>)"
  }
}
```

**Why this matters**:
Storage remains strictly normalized. If a person's team or parent changes, there are zero secondary edges to update or synchronize.

---

### Principle 4: Composable Predefined Queries & QueryFunctions
Schemas package both raw data definitions and the operations performed upon them.

#### 1. `NamedQuery` (Templates)
Provide pre-tested, parameterized Cypher statements for common operations to eliminate LLM syntax errors:
```json
{
  "id": "query_family_immediate_kin",
  "name": "Immediate Kinship",
  "description": "Find direct family members (parents, children, spouse) of a person.",
  "params": {
    "first_name": { "type": "string", "default": "Jeff", "description": "First name of person" }
  },
  "cypher": "MATCH (p:Person)-[r:child_of|spouse_of]-(rel:Person)\nWHERE p.first_name = $first_name\nRETURN p.first_name AS me, r.relation AS relation, rel.first_name AS relative"
}
```

#### 2. `QueryFunction` (Procedures for Tool Calling)
Define discrete procedures that specify strict parameters and typed return values:
```json
{
  "id": "func_family_blood_relatives",
  "name": "family.blood_relatives",
  "description": "Finds all biological relatives connected to a person via child_of parentage up to max hops.",
  "implementation_type": "cypher",
  "params": {
    "person_id": { "type": "string", "description": "ID of person node" },
    "max_distance": { "type": "integer", "default": 2, "description": "Maximum hops" }
  },
  "returns": {
    "relative": { "type": "Person", "description": "Matched biological relative node" },
    "distance": { "type": "integer", "description": "Hops of separation" }
  },
  "cypher": "MATCH (origin:Person)-[r:child_of*1..$max_distance]-(relative:Person)\nWHERE origin.id = $person_id AND relative.id <> origin.id\nRETURN DISTINCT relative, r.depth AS distance",
  "operates_on": ["Person"],
  "returns_type": ["Person"]
}
```
* **Auto Tool-Calling Export**: `AgentGraphHarness.get_callable_tools()` automatically translates these definitions into standard OpenAI and Claude function calling schemas.
* **Composability**: Returning canonical entity nodes (like `Person` or `CalendarEvent`) allows callers to immediately chain the output into follow-up queries or service calls.

---

### Principle 5: Entity Decomposition Over Blob Strings
> **Rule**: Break complex real-world entities into structured subgraphs so any component can be filtered, indexed, or traversed independently.

#### Decomposed Addresses (`contacts_and_address.json`):
Instead of storing a raw address string (`"123 Main St, Apt 4B, Hillsborough, NC 27278"`), decompose into:
```text
(:PostalAddress {street_line1: "123 Main St", unit: "Apt 4B"})
    -[:part_of]-> (:Street {name: "Main St"})
    -[:part_of]-> (:Neighborhood {name: "West End"})
    -[:part_of]-> (:City {name: "Hillsborough"})
    -[:part_of]-> (:StateProvince {name: "North Carolina"})
    -[:part_of]-> (:Country {name: "United States"})
```
* **Query Power**: Allows direct structural queries:
  - *"Find all events located in Hillsborough"*
  - *"Group contacts by neighborhood"*
  - *"Match all properties on Main St"*
  without requiring regex parsing of text strings on the fly.

---

### Principle 6: Canonical Enum Singletons
Categorical concepts that appear across multiple entities should be modeled as shared singleton nodes rather than duplicate string literals:
* **`TimeUnit`**: Shared nodes `unit_seconds`, `unit_minutes`, `unit_days`.
* **`DayOfWeek`**: Shared nodes `weekday_monday`, `weekday_tuesday`, etc.
* **`EventReminder`**: Shared node `reminder_15m` with incoming `[:has_reminder]` edges from multiple `CalendarEvent` nodes.

---

## 4. Schema Authoring Template

When creating a new domain schema file in `schemas/your_domain.json`, follow this standard structure:

```json
{
  "name": "Your Domain Schema",
  "description": "High-level description of entities and relationships.",
  "stream_id": "stream_schema_your_domain_v1",
  "icon": "📦",
  "dependencies": [
    "stream_schema_core_v1"
  ],
  "nodes": [
    {
      "id": "node_your_entity",
      "type": "NodeType",
      "name": "YourEntity",
      "properties": {
        "aliases": ["AlternativeName"],
        "description": "Description of the entity.",
        "format_string": "$title",
        "fields": {
          "title": "string (required)",
          "status": "string (optional)"
        },
        "is_core": false,
        "stream_id": "stream_schema_your_domain_v1"
      }
    },
    {
      "id": "macro_your_relation",
      "type": "DerivedRelation",
      "name": "your_relation",
      "properties": {
        "description": "Virtual edge expanded to base relations.",
        "macro_regex": "\\((?P<a>\\w+)\\)-\\[:your_relation\\]->\\((?P<b>\\w+)\\)",
        "macro_expansion": "(\\g<a>)-[:part_of]->(:Intermediate)<-[:part_of]-(\\g<b>)",
        "is_core": false
      }
    }
  ],
  "edges": [
    {
      "source_id": "node_your_entity",
      "target_id": "val_string",
      "relation": "has_field",
      "properties": {
        "name": "title",
        "required": true
      }
    }
  ],
  "queries": [
    {
      "id": "query_your_domain_search",
      "name": "Search Your Entities",
      "description": "Finds entities by title keyword.",
      "params": {
        "keyword": { "type": "string", "default": "", "description": "Title keyword" }
      },
      "cypher": "MATCH (e:YourEntity) WHERE e.title CONTAINS $keyword RETURN e"
    }
  ],
  "functions": [
    {
      "id": "func_your_domain_action",
      "name": "your_domain.find_active",
      "description": "Finds active instances of YourEntity.",
      "implementation_type": "cypher",
      "params": {},
      "returns": {
        "entity": { "type": "YourEntity", "description": "The active entity" }
      },
      "cypher": "MATCH (e:YourEntity {status: 'active'}) RETURN e AS entity",
      "operates_on": ["YourEntity"],
      "returns_type": ["YourEntity"]
    }
  ]
}
```

---

## 5. Summary Checklist Before Adding Schema

1. [ ] **Queryability**: Are all node types, relations, and fields declared so an LLM or user can discover them?
2. [ ] **Edge Generality**: Did you use a generic verb (`part_of`, `composed_of`, `member_of`, `owns`, `references`) instead of a `verb_noun` anti-pattern?
3. [ ] **Composition**: Did you avoid inheritance (`subclass_of`) and use `composed_of` instead?
4. [ ] **Macros**: Can any secondary or intuitive relationship be modeled as a `DerivedRelation` macro rather than stored as physical edges?
5. [ ] **Composability**: Do your `QueryFunction` and `NamedQuery` definitions accept explicit parameters and return entity nodes?
6. [ ] **Decomposition**: Are complex entities (locations, schedules) decomposed into clean subgraphs rather than unstructured text blobs?
