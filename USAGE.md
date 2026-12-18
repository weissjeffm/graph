# Graph Node Usage Guide

For Python Quick Start, Desktop UI Explorer, and Seed Ontology basics, see [README.md](README.md). This guide covers the Rust `graph_store` crate and its multi-persona `persona_streams` query scoping.

---

## 1. Building & Testing `graph_store`

`graph_store` (`graph_store/Cargo.toml`) provides the embedded append-only SQLite property graph, Merkle chunk verification, encrypted blob/stream store, Cypher compiler, FTS5 search, and spreading activation used by `kcats` and Subverse.

```bash
export RUSTUP_HOME="/home/v/.rustup" CARGO_HOME="/home/v/.cargo" PATH="/home/v/.cargo/bin:${PATH}"
timeout 60s cargo test --manifest-path /home/jweiss/workspace/graph_node/graph_store/Cargo.toml
```

Expected: all unit and integration tests pass (`30 passed; 0 failed`).

---

## 2. Unified Store & `persona_streams` Query Scoping

Multiple identities ("personas") share one SQLite `GraphStore` (`GraphStore::open(path)` / `GraphStore::open_in_memory()`), while egress-capable queries isolate knowledge across circles using the `persona_streams(persona_root, stream_row_id)` table:

- **Unscoped (`persona_root: None`)**: Reads across all locally indexed streams (plus `'schema'` streams). Used for human/display-only queries with zero external outputs.
- **Scoped (`persona_root: Some("...")`)**: Restricts Cypher reads, FTS5 full-text search, and spreading activation to `'schema'` streams plus stream IDs explicitly granted to `persona_root` via `grant_persona_stream`. Streams shared between personas (such as public feeds granted to multiple personas) require only one storage copy with a grant row per persona.

### Public Rust APIs (`graph_store`)

| Method / Config Field | Purpose |
| :--- | :--- |
| `GraphStore::open(path)` / `GraphStore::open_in_memory()` | Open an embedded SQLite graph store (`blobs/` beside file or temp dir in-memory). |
| `store.grant_persona_stream(persona_root, stream_id)` | Grant read visibility of an existing `identities.stream_id` to `persona_root`. |
| `store.persona_has_stream(persona_root, stream_id)` | Returns `true` if `persona_root` is granted `stream_id`. |
| `store.persona_stream_ids(persona_root)` | Lists all `stream_id`s granted to `persona_root`. |
| `CompileConfig { persona_root: Some(root), .. }` + `store.execute_cypher_with_config(...)` | Compiles and executes Cypher filtered to `'schema'` streams + `persona_streams` rows for `root`. |
| `store.fts_search_scoped(query, Some(root))` | Runs FTS5 search restricted to streams granted to `root` (and `'schema'`). |
| `ActivationConfig { persona_root: Some(root), .. }` + `store.spreading_activation(anchors, &cfg)` | Runs recursive spreading activation restricted to streams granted to `root` (and `'schema'`). |

### Concrete Usage Example

```rust
use graph_store::{
    generate_signing_key, ActivationConfig, CompileConfig, GraphStore,
};
use serde_json::json;
use std::collections::HashMap;

let mut store = GraphStore::open_in_memory()?;
let sk = generate_signing_key();
let pk = sk.verifying_key().to_bytes();

// 1. Register streams and ingest persona-isolated records
store.create_stream("stream_work", &pk, "stream", false)?;
store.create_stream("stream_anon", &pk, "stream", false)?;
store.create_stream("stream_public", &pk, "stream", false)?;

store.append_node_upsert("stream_work", "p_work", "Person", "Work Secret", &json!({}), 10)?;
store.append_node_upsert("stream_anon", "dm_anon", "Message", "Anon Secret", &json!({}), 11)?;
store.append_node_upsert("stream_public", "pub_1", "Document", "Public Note", &json!({}), 12)?;

store.grant_persona_stream("persona_work", "stream_work")?;
store.grant_persona_stream("persona_anon", "stream_anon")?;
store.grant_persona_stream("persona_anon", "stream_public")?;

// 2. Scoped Cypher: `persona_anon` sees only `dm_anon` and `pub_1` (never `p_work`)
let res = store.execute_cypher_with_config(
    "MATCH (n) RETURN n.id AS id ORDER BY n.id",
    &HashMap::new(),
    CompileConfig {
        persona_root: Some("persona_anon".into()),
        ..CompileConfig::default()
    },
)?;
// res.rows id values => ["dm_anon", "pub_1"] (+ any loaded schema nodes)

// 3. Scoped FTS5 & spreading activation respect the same boundary
let hits = store.fts_search_scoped("Secret", Some("persona_anon"))?;
assert_eq!(hits, vec!["dm_anon"]);

let act = store.spreading_activation(
    &["dm_anon".to_string()],
    &ActivationConfig {
        persona_root: Some("persona_work".into()),
        ..ActivationConfig::default()
    },
)?;
assert!(act.is_empty());
```

---

## 3. Local Materialized View Streams (`kind = 'view'`)

Materialized views are stored as local-only derived streams (`identities.kind = 'view'`) that participate automatically in `current_nodes`, `current_edges`, `nodes_fts`, Cypher, `graph-query`, `graph-watch`, spreading activation, and `persona_streams`, while refusing P2P chunk sealing (`seal_chunk`).

| Method | Purpose |
| :--- | :--- |
| `store.ensure_view_stream(view_id, source_id_opt, fallback_pk)` | Register/fetch a `kind = 'view'` stream. When `source_id_opt` is `Some(src)`, inherits `pubkey`, `auth_mode`, `root_id`, and `asserter` from `src`. |
| `store.load_view_entity_tree(view_id, target_id)` | Hydrate live node `target_id` and its owned `target_id/*` sub-nodes and outgoing edges in two indexed queries ($O(\text{entity size})$). |
| `store.apply_view_entity_diff(view_id, target_id, &nodes, &edges, ts)` | Atomically diff desired nodes/edges against live `target_id` + `target_id/*` rows, appending only changed upserts and tombstones for removed nodes/edges (emitting a single `CommitNotice`). |
| `store.sync_view_persona_grants(view_id, &input_stream_ids)` | Grant `view_id` in `persona_streams` to every persona holding access to all non-schema `input_stream_ids`. |

### Concrete Usage Example

```rust
use graph_store::{DesiredEdge, DesiredNode, GraphStore};
use serde_json::json;

store.ensure_view_stream("view:jeff_raw", Some("jeff_raw"), &local_pk)?;
let stats = store.apply_view_entity_diff(
    "view:jeff_raw",
    "root",
    &[
        DesiredNode {
            id: "root".into(),
            node_type: "SubverseIdentity".into(),
            name: "jeff".into(),
            properties: json!({}),
        },
        DesiredNode {
            id: "root/has_email/work".into(),
            node_type: "EmailAddress".into(),
            name: "".into(),
            properties: json!({"address": "bar@bar.com"}),
        },
    ],
    &[DesiredEdge {
        edge_id: "root:has_email:root/has_email/work".into(),
        source_id: "root".into(),
        relation: "has_email".into(),
        target_id: "root/has_email/work".into(),
        properties: json!({"_key": "work"}),
    }],
    1700000000,
)?;
```

---

## 4. Schema-Packaged `KcatsModule` Nodes (`kcats_module`)

Schema JSON files loaded by `GraphStore::load_schema_path` (without adding any `kcats` or `subverse` crate dependency to `graph_store`) can package pure-data `KcatsModule` nodes alongside `NodeType` and `RelationType` declarations inside the same `SchemaStream`:

- **Top-level schema JSON field**: `"kcats_module": { ... }` (or `"kcats_modules": [ ... ]`), or an explicit node with `"type": "KcatsModule"` inside `"nodes"`.
- **Properties**: `name` (required), `code` (required EDN module source string), `suggest` (optional EDN quotation for local functional stack scoring), `description` (optional), and `schemas` (optional list of governing `SchemaStream` IDs; defaults to `[stream_id]`).
- **Graph representation**: `schema_loader` inserts a `KcatsModule` node (`id` defaults to `module_<stream_id>` or `module_<stream_id>_<slug>`) and emits `(KcatsModule)-[:part_of]->(SchemaStream)`.

### Example (`schemas/subverse_backup.json`)

```json
"kcats_module": {
  "id": "module_stream_schema_subverse_backup_v1",
  "name": "Backup",
  "description": "Composable kcats graph-query builders for BackupTarget manifests and BackupAcceptance leases.",
  "schemas": ["stream_schema_subverse_backup_v1"],
  "code": "[[backup-targets [[spec [🔳 [list list]]] [doc \"Query builder for BackupTarget descriptors (compose with `graph-query` or `graph-watch`).\"] [definition [[[t? BackupTarget]] [t?]]]]] [backup-acceptances [[spec [🔳 [list list]]] [doc \"Query builder for BackupAcceptance leases (compose with `graph-query` or `graph-watch`).\"] [definition [[[a? BackupAcceptance]] [a?]]]]]]"
}
```

Verify via Cypher:

```cypher
MATCH (m:KcatsModule)-[:part_of]->(s:SchemaStream {id: 'stream_schema_subverse_backup_v1'})
RETURN m.id AS id, m.name AS name, m.code AS code
```

`schemas/subverse_public.json` also defines `NodeType` entries (`SubverseIdentity`, `Persona`, `Stream`, `StreamMeta`, `Weave`, etc.) and a `kcats_module` (`module_stream_schema_subverse_public_v1`, `"Subverse"`) packaging domain-typed query builders (`identity-keys`, `identity-contacts`, `introduced-peers`, `identity-links`, `identity-streams`, `person-endpoints`) plus a contextual `"suggest"` booster for Subverse entity types.

`schemas/subverse_tutorial.json` (`stream_schema_subverse_tutorial_v1`) defines `TutorialLesson` and `TutorialProgress` `NodeType`s used by Subverse's `🎓 Learn kcats` interactive tutorial weave to sync chapter curriculum lessons over public keyed streams and merge cross-device progress/reset records via the `"tutorial"` role stream.

---

## 5. Half-Life Garbage Collection & Edge `retention` Coupling

Both Python `GraphEngine.cleanup_expired_data` (`graph_engine.py`, exposed via MCP tool `cleanup_expired_data`) and Rust `GraphStore::cleanup_expired_data` (`graph_store/src/gc.rs`) prune expired data nodes using a cycle-safe SQLite `WITH RECURSIVE` mark-and-sweep pass:

- **Default fallback `half_life`**: All `NodeType` declarations in `schemas/*.json` carry an integer `half_life` (in seconds). Any custom or unregistered `NodeType` omitting `half_life` falls back to `DEFAULT_SCHEMA_HALF_LIFE_SECS = 5_184_000` (60 days / ~2 months).
- **Exemptions**: Meta/system node types, `is_enum: true` singleton types (e.g. `EventReminder`), `'schema'`/`'root'` streams, and nodes with `pinned: true`, `is_starred: true`, or `half_life <= 0` are exempt.
- **Gradual-typed edge `retention` property** (declared as a default on schema template edges `(NodeType)-[:rel {retention: ...}]->(NodeType)` in `schemas/*.json`, with optional per-instance edge override):
  - `"independent"` (default when omitted): neither endpoint affects the other's lifetime.
  - `"pin_target"` / `"pin_source"`: a live `source` (or `target`) keeps the other endpoint alive while referenced (e.g., `EmailAddress -[:part_of {retention: "pin_target"}]-> DomainName`, `Message -[:part_of {retention: "pin_target"}]-> ChatSession`).
  - `"owned_by_target"` / `"owned_by_source"`: child delegates its lifetime to its owning parent(s), staying alive while any owner lives and cascading when all owners expire (e.g., `Coverage -[:part_of {retention: "owned_by_target"}]-> InsurancePolicy`).
  - `"co_expire"`: bidirectional atomic coupling for subtyping composition ("whoever expires last", e.g., `EmailMessage -[:composed_of {retention: "co_expire"}]-> Message`, `Organization -[:composed_of {retention: "co_expire"}]-> Insurer`).

### Python & Rust Usage

```python
from graph_engine import GraphEngine

engine = GraphEngine("graph.db")
preview = engine.cleanup_expired_data(n=7.0, dry_run=True)
result = engine.cleanup_expired_data(n=7.0, dry_run=False)
```

```rust
use graph_store::{GcOptions, GraphStore};

let mut store = GraphStore::open("subverse.db")?;
let report = store.cleanup_expired_data(&GcOptions {
    threshold_half_lives: 7.0,
    dry_run: false,
    ..Default::default()
})?;
```

