# Graph Node Usage Guide

For Python Quick Start, Desktop UI Explorer, and Seed Ontology basics, see [README.md](README.md). This guide covers the Rust `graph_store` crate and its multi-persona `persona_streams` query scoping.

---

## 1. Building & Testing `graph_store`

`graph_store` (`graph_store/Cargo.toml`) provides the embedded append-only SQLite property graph, Merkle chunk verification, encrypted blob/stream store, Cypher compiler, FTS5 search, and spreading activation used by `kcats` and Subverse.

```bash
export RUSTUP_HOME="/home/v/.rustup" CARGO_HOME="/home/v/.cargo" PATH="/home/v/.cargo/bin:${PATH}"
timeout 60s cargo test --manifest-path /home/jweiss/workspace/graph_node/graph_store/Cargo.toml
```

Expected: all unit and integration tests pass (`29 passed; 0 failed`).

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
