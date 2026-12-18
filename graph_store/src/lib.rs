pub mod activation;
pub mod blob;
pub mod canonical;
pub mod crypto;
pub mod cypher;
pub mod error;
pub mod ffi;
pub mod gc;
pub mod merkle;
pub mod migrate;
pub mod schema_loader;
pub mod store;

pub use activation::{spreading_activation, ActivatedNode, ActivationConfig};
pub use blob::{
    blob_chunk_range_for_slice, expected_chunk_count, BlobPutOpts, BlobRef, BlobStatus,
    VerifiedBlobChunk, DEFAULT_BLOB_CHUNK_SIZE, RANDOM_ACCESS_BLOB_CHUNK_SIZE,
};
pub use canonical::{canonical_json_string, default_edge_id, EventOp, StreamEvent};
pub use crypto::{
    aead_open, aead_seal, decode_digest_32, decrypt_blob_chunk, default_head_verifier,
    derive_blob_dht_key, derive_dht_key, derive_rendezvous_capability, derive_stream_capability,
    dh_keypair_from_seed, dh_shared_secret, encode_b64, encrypt_blob_chunk, generate_dh_keypair,
    generate_signing_key, generate_stream_key, generate_stream_secret, hkdf_derive_32,
    set_default_head_verifier, signing_keypair_from_seed, HeadVerifier, StreamHead, StreamKey,
    VerifiedScriptHead,
};
pub use cypher::{
    compile_cypher_to_sql, execute_cypher, execute_cypher_write, CompileConfig, CompiledQuery,
    CypherResult, DerivedMacro, TrustScope, WriteTarget,
};
pub use ed25519_dalek;
pub use error::{Result, StoreError};
pub use gc::{
    compute_pressure_adjusted_threshold, measure_db_bytes, parse_epoch_str, parse_epoch_value,
    EdgeRetention, GcOptions, GcReport, GcTypeStats, StorageSpaceStats,
    DEFAULT_SCHEMA_HALF_LIFE_SECS, DEFAULT_THRESHOLD_HALF_LIVES, PROTECTED_META_TYPES,
};
pub use merkle::Hash;
pub use migrate::{migrate_legacy_db, MigrationReport};
pub use schema_loader::{load_schemas_from_paths, SchemaLoadReport};
pub use store::{
    CommitHook, CommitNotice, DesiredEdge, DesiredNode, EdgeRecord, EntityTreeSnapshot, GraphStore,
    IdentityStatus, KeyringEntry, NodeRecord, StreamInfo, TrustPathStatus, VerifiedChunk,
    ViewDiffStats,
};

#[cfg(test)]
mod integration_tests {
    use super::*;
    use serde_json::json;

    /// Full end-to-end test:
    /// - DB A appends nodes, edges, updates, and tombstones across multiple encrypted chunks.
    /// - DB A reconstructs chunks directly from SQLite (no duplicate payload log).
    /// - DB B ingests chunks OUT OF ORDER (simulating BitTorrent swarming), verifying Merkle inclusion proofs.
    /// - Asserts DB B has identical live graph, identical FTS5 results (excluding superseded/tombstoned rows),
    ///   and reconstructs byte-for-byte identical encrypted chunks and Merkle root!
    #[test]
    fn encrypted_stream_round_trip_and_out_of_order_swarming() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let stream_key = generate_stream_key();
        let stream_id = "alice_book_club";

        let mut db_a = GraphStore::open_in_memory().unwrap();
        db_a.create_stream(stream_id, &pk, "stream", true).unwrap();

        // Chunk 0: initial nodes and edge
        db_a.append_node_upsert(
            stream_id,
            "person_alice",
            "Person",
            "Alice",
            &json!({"role": "founder", "city": "Denver"}),
            1000,
        )
        .unwrap();
        db_a.append_node_upsert(
            stream_id,
            "org_club",
            "Organization",
            "Eel Book Club",
            &json!({"topic": "marine_biology"}),
            1001,
        )
        .unwrap();
        let (_, edge_id) = db_a
            .append_edge_upsert(
                stream_id,
                None,
                "person_alice",
                "member_of",
                "org_club",
                &json!({"since": 2024}),
                1002,
            )
            .unwrap();
        let head0 = db_a
            .seal_chunk(stream_id, &sk, Some(&stream_key), 1010)
            .unwrap()
            .unwrap();
        assert_eq!(head0.tree_size, 1);

        // Chunk 1: update Alice (supersedes old city) + add temporary node
        db_a.append_node_upsert(
            stream_id,
            "person_alice",
            "Person",
            "Alice",
            &json!({"role": "founder", "city": "Boulder"}),
            1020,
        )
        .unwrap();
        db_a.append_node_upsert(
            stream_id,
            "note_temp",
            "Document",
            "Draft Agenda",
            &json!({"body": "ephemeral secret"}),
            1021,
        )
        .unwrap();
        let head1 = db_a
            .seal_chunk(stream_id, &sk, Some(&stream_key), 1030)
            .unwrap()
            .unwrap();
        assert_eq!(head1.tree_size, 2);

        // Chunk 2: tombstone temporary node and edge
        db_a.append_node_tombstone(stream_id, "note_temp", 1040)
            .unwrap();
        db_a.append_edge_tombstone(
            stream_id,
            &edge_id,
            "person_alice",
            "member_of",
            "org_club",
            1041,
        )
        .unwrap();
        let head2 = db_a
            .seal_chunk(stream_id, &sk, Some(&stream_key), 1050)
            .unwrap()
            .unwrap();
        assert_eq!(head2.tree_size, 3);

        // Verify FTS5 on DB A only indexes live versions (Boulder yes, Denver no, Draft Agenda no)
        assert_eq!(db_a.fts_search("Boulder").unwrap(), vec!["person_alice"]);
        assert!(db_a.fts_search("Denver").unwrap().is_empty());
        assert!(db_a.fts_search("ephemeral").unwrap().is_empty());

        // Reconstruct all 3 chunks directly from DB A
        let c0 = db_a
            .reconstruct_chunk(stream_id, 0, Some(&stream_key))
            .unwrap();
        let c1 = db_a
            .reconstruct_chunk(stream_id, 1, Some(&stream_key))
            .unwrap();
        let c2 = db_a
            .reconstruct_chunk(stream_id, 2, Some(&stream_key))
            .unwrap();

        // Peer DB B accepts head0, then advances to head2 via consistency proof
        let mut db_b = GraphStore::open_in_memory().unwrap();
        db_b.create_stream(stream_id, &pk, "stream", true).unwrap();
        db_b.verify_and_accept_head(&head0, None).unwrap();

        let cproof = db_a.consistency_proof(stream_id, 1, 3).unwrap();
        db_b.verify_and_accept_head(&head2, Some(&cproof)).unwrap();

        // Ingest chunks OUT OF ORDER (2, then 0, then 1) to test BitTorrent-style swarming!
        db_b.ingest_verified_chunk(&c2, Some(&stream_key)).unwrap();
        db_b.ingest_verified_chunk(&c0, Some(&stream_key)).unwrap();
        db_b.ingest_verified_chunk(&c1, Some(&stream_key)).unwrap();

        // Live state on DB B must match DB A identically
        assert_eq!(
            db_b.list_live_nodes(stream_id).unwrap(),
            db_a.list_live_nodes(stream_id).unwrap()
        );
        assert_eq!(
            db_b.list_live_edges(stream_id).unwrap(),
            db_a.list_live_edges(stream_id).unwrap()
        );
        assert!(db_b.get_live_node(stream_id, "note_temp").unwrap().is_none());
        assert_eq!(db_b.fts_search("Boulder").unwrap(), vec!["person_alice"]);
        assert!(db_b.fts_search("Denver").unwrap().is_empty());
        assert!(db_b.fts_search("ephemeral").unwrap().is_empty());

        // DB B must reconstruct byte-for-byte identical encrypted chunks and Merkle root!
        for idx in 0..3 {
            let from_a = db_a
                .reconstruct_chunk(stream_id, idx, Some(&stream_key))
                .unwrap();
            let from_b = db_b
                .reconstruct_chunk(stream_id, idx, Some(&stream_key))
                .unwrap();
            assert_eq!(from_a.wire_bytes, from_b.wire_bytes);
            assert_eq!(from_a.inclusion_proof, from_b.inclusion_proof);
        }
        assert_eq!(
            db_b.computed_root(stream_id).unwrap(),
            db_a.computed_root(stream_id).unwrap()
        );
    }

    /// Tests that an opaque backup peer (without `stream_key`) can verify Merkle proofs,
    /// store encrypted chunks without reading them, and serve them to another peer who HAS the key.
    #[test]
    fn opaque_backup_peer_can_verify_and_relay_encrypted_stream() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let stream_key = generate_stream_key();
        let stream_id = "private_diary";

        let mut author = GraphStore::open_in_memory().unwrap();
        author
            .create_stream(stream_id, &pk, "stream", true)
            .unwrap();
        author
            .append_node_upsert(
                stream_id,
                "entry_1",
                "Note",
                "Secret",
                &json!({"text": "only for authorized readers"}),
                2000,
            )
            .unwrap();
        let head = author
            .seal_chunk(stream_id, &sk, Some(&stream_key), 2001)
            .unwrap()
            .unwrap();
        let chunk = author
            .reconstruct_chunk(stream_id, 0, Some(&stream_key))
            .unwrap();

        // Relay peer has NO stream_key
        let mut relay = GraphStore::open_in_memory().unwrap();
        relay.create_stream(stream_id, &pk, "opaque", true).unwrap();
        relay.verify_and_accept_head(&head, None).unwrap();
        relay.ingest_verified_chunk(&chunk, None).unwrap();
        assert!(relay.list_live_nodes(stream_id).unwrap().is_empty());

        // Relay reconstructs/serves the opaque chunk to authorized reader
        let relayed_chunk = relay.reconstruct_chunk(stream_id, 0, None).unwrap();
        assert_eq!(relayed_chunk.wire_bytes, chunk.wire_bytes);

        let mut reader = GraphStore::open_in_memory().unwrap();
        reader
            .create_stream(stream_id, &pk, "stream", true)
            .unwrap();
        reader.verify_and_accept_head(&head, None).unwrap();
        reader
            .ingest_verified_chunk(&relayed_chunk, Some(&stream_key))
            .unwrap();

        let note = reader
            .get_live_node(stream_id, "entry_1")
            .unwrap()
            .unwrap();
        assert_eq!(note.name, "Secret");
    }

    /// Tests fork detection (both equivocation at same tree_size and forged consistency proof).
    #[test]
    fn detects_stream_forks_and_equivocation() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let stream_id = "fork_test";

        // Honest stream A
        let mut honest = GraphStore::open_in_memory().unwrap();
        honest
            .create_stream(stream_id, &pk, "stream", false)
            .unwrap();
        honest
            .append_node_upsert(stream_id, "n1", "Note", "Honest", &json!({}), 100)
            .unwrap();
        let head_honest = honest
            .seal_chunk(stream_id, &sk, None, 101)
            .unwrap()
            .unwrap();

        // Forked stream B signed by the SAME author key with different content at chunk 0
        let mut evil = GraphStore::open_in_memory().unwrap();
        evil.create_stream(stream_id, &pk, "stream", false).unwrap();
        evil.append_node_upsert(stream_id, "n1", "Note", "Forked!", &json!({}), 100)
            .unwrap();
        let head_evil_1 = evil.seal_chunk(stream_id, &sk, None, 101).unwrap().unwrap();
        evil.append_node_upsert(stream_id, "n2", "Note", "More evil", &json!({}), 102)
            .unwrap();
        let head_evil_2 = evil.seal_chunk(stream_id, &sk, None, 103).unwrap().unwrap();
        let evil_cproof = evil.consistency_proof(stream_id, 1, 2).unwrap();

        // Observer accepts honest head first
        let mut observer = GraphStore::open_in_memory().unwrap();
        observer
            .create_stream(stream_id, &pk, "stream", false)
            .unwrap();
        observer.verify_and_accept_head(&head_honest, None).unwrap();

        // 1. Equivocation at same tree_size=1 must be rejected as ForkDetected
        let err1 = observer
            .verify_and_accept_head(&head_evil_1, None)
            .unwrap_err();
        assert!(matches!(err1, StoreError::ForkDetected { .. }));

        // 2. Attempting to jump to forked tree_size=2 must also be rejected as ForkDetected
        let err2 = observer
            .verify_and_accept_head(&head_evil_2, Some(&evil_cproof))
            .unwrap_err();
        assert!(matches!(err2, StoreError::ForkDetected { .. }));
    }

    /// Tests Cypher compilation, execution, macro expansion (`daughter_of`), inverse relations
    /// (`parent_of` <-> `child_of`), variable-length paths (`*1..4`), OPTIONAL MATCH, aggregates,
    /// tombstone exclusion, and multi-source spreading activation over the append-only graph.
    #[test]
    fn cypher_and_spreading_activation_on_append_only_graph() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let stream_id = "family_graph";

        let mut store = GraphStore::open_in_memory().unwrap();
        store.create_stream(stream_id, &pk, "stream", false).unwrap();

        // Seed metamodel nodes: NodeType, RelationType (with inverse), DerivedRelation (macro)
        store
            .append_node_upsert(stream_id, "type_person", "NodeType", "Person", &json!({}), 1)
            .unwrap();
        store
            .append_node_upsert(
                stream_id,
                "rel_child_of",
                "RelationType",
                "child_of",
                &json!({"inverse": "parent_of"}),
                2,
            )
            .unwrap();
        store
            .append_node_upsert(
                stream_id,
                "macro_daughter_of",
                "DerivedRelation",
                "daughter_of",
                &json!({"pattern": "(:Person {gender: 'female'})-[:child_of]->(:Person)"}),
                3,
            )
            .unwrap();

        // Seed family & org data
        store
            .append_node_upsert(
                stream_id,
                "p_john",
                "Person",
                "John",
                &json!({"gender": "male", "age": 48}),
                10,
            )
            .unwrap();
        store
            .append_node_upsert(
                stream_id,
                "p_serena",
                "Person",
                "Serena",
                &json!({"gender": "female", "age": 14}),
                11,
            )
            .unwrap();
        store
            .append_node_upsert(
                stream_id,
                "p_leo",
                "Person",
                "Leo",
                &json!({"gender": "male", "age": 11}),
                12,
            )
            .unwrap();
        store
            .append_node_upsert(
                stream_id,
                "p_ghost",
                "Person",
                "Ghost",
                &json!({"gender": "female", "age": 99}),
                13,
            )
            .unwrap();
        store
            .append_node_upsert(
                stream_id,
                "org_spikers",
                "Organization",
                "Spikers U14",
                &json!({"sport": "volleyball"}),
                14,
            )
            .unwrap();

        store
            .append_edge_upsert(stream_id, None, "p_serena", "child_of", "p_john", &json!({}), 20)
            .unwrap();
        store
            .append_edge_upsert(stream_id, None, "p_leo", "child_of", "p_john", &json!({}), 21)
            .unwrap();
        store
            .append_edge_upsert(stream_id, None, "p_ghost", "child_of", "p_john", &json!({}), 22)
            .unwrap();
        store
            .append_edge_upsert(
                stream_id,
                None,
                "p_serena",
                "member_of",
                "org_spikers",
                &json!({"jersey": 12}),
                23,
            )
            .unwrap();

        // Tombstone p_ghost — Cypher & activation must NOT see p_ghost!
        store.append_node_tombstone(stream_id, "p_ghost", 30).unwrap();

        // Hierarchy for variable-length path test: file -> folder -> root
        store
            .append_node_upsert(stream_id, "fs_root", "Folder", "root", &json!({}), 40)
            .unwrap();
        store
            .append_node_upsert(stream_id, "fs_docs", "Folder", "docs", &json!({}), 41)
            .unwrap();
        store
            .append_node_upsert(stream_id, "fs_spec", "File", "spec.md", &json!({}), 42)
            .unwrap();
        store
            .append_edge_upsert(stream_id, None, "fs_docs", "part_of", "fs_root", &json!({}), 43)
            .unwrap();
        store
            .append_edge_upsert(stream_id, None, "fs_spec", "part_of", "fs_docs", &json!({}), 44)
            .unwrap();

        let empty_params = std::collections::HashMap::new();

        // 1. DerivedRelation macro expansion (`daughter_of`) + tombstone exclusion
        let res_daughter = store
            .execute_cypher(
                "MATCH (d)-[:daughter_of]->(p) WHERE p.name = 'John' RETURN d.name AS name",
                &empty_params,
            )
            .unwrap();
        assert_eq!(res_daughter.rows.len(), 1);
        assert_eq!(res_daughter.rows[0]["name"], json!("Serena"));

        // 2. Inverse relation (`parent_of` resolves to reverse `child_of`) + ORDER BY
        let res_children = store
            .execute_cypher(
                "MATCH (p:Person {name: 'John'})-[:parent_of]->(c:Person) RETURN c.name AS child ORDER BY c.name ASC",
                &empty_params,
            )
            .unwrap();
        let child_names: Vec<&str> = res_children
            .rows
            .iter()
            .map(|r| r["child"].as_str().unwrap())
            .collect();
        assert_eq!(child_names, vec!["Leo", "Serena"]);

        // 3. Aggregate COUNT + parameter substitution ($parent)
        let mut params = std::collections::HashMap::new();
        params.insert("parent".to_string(), json!("John"));
        let res_count = store
            .execute_cypher(
                "MATCH (p:Person)-[:parent_of]->(c:Person) WHERE p.name = $parent RETURN p.name AS parent, COUNT(c) AS cnt",
                &params,
            )
            .unwrap();
        assert_eq!(res_count.rows.len(), 1);
        assert_eq!(res_count.rows[0]["cnt"], json!(2));

        // 4. OPTIONAL MATCH (Leo has no org, Serena has Spikers U14)
        let res_opt = store
            .execute_cypher(
                "MATCH (c:Person)-[:child_of]->(p:Person {name: 'John'}) OPTIONAL MATCH (c)-[:member_of]->(o:Organization) RETURN c.name AS child, o.name AS org ORDER BY c.name ASC",
                &empty_params,
            )
            .unwrap();
        assert_eq!(res_opt.rows.len(), 2);
        assert_eq!(res_opt.rows[0]["child"], json!("Leo"));
        assert_eq!(res_opt.rows[0]["org"], serde_json::Value::Null);
        assert_eq!(res_opt.rows[1]["child"], json!("Serena"));
        assert_eq!(res_opt.rows[1]["org"], json!("Spikers U14"));

        // 5. Variable-length path (*1..4)
        let res_vlp = store
            .execute_cypher(
                "MATCH (f:File {name: 'spec.md'})-[:part_of*1..4]->(anc:Folder) RETURN anc.name AS folder ORDER BY anc.name ASC",
                &empty_params,
            )
            .unwrap();
        let folders: Vec<&str> = res_vlp
            .rows
            .iter()
            .map(|r| r["folder"].as_str().unwrap())
            .collect();
        assert_eq!(folders, vec!["docs", "root"]);

        // 6. Multi-source spreading activation (Serena + Leo should strongly activate John & Person NodeType)
        let act = store
            .spreading_activation(
                &["p_serena".to_string(), "p_leo".to_string()],
                &ActivationConfig::default(),
            )
            .unwrap();
        let ids: Vec<&str> = act.iter().map(|n| n.id.as_str()).collect();
        assert!(ids.contains(&"p_john"), "John should be activated: {ids:?}");
        assert!(ids.contains(&"org_spikers"), "Spikers should be activated: {ids:?}");
        assert!(ids.contains(&"type_person"), "Virtual schema NodeType Person should be activated: {ids:?}");
        assert!(!ids.contains(&"p_ghost"), "Tombstoned p_ghost must not be activated");
    }

    /// Tests write Cypher (`CREATE`, `MERGE`, `SET`, `DELETE`, `DETACH DELETE`) on an
    /// append-only `GraphStore`, verifying that every mutation emits immutable events
    /// and can be reconstructed into a verified stream chunk.
    #[test]
    fn write_cypher_emits_append_only_events_and_tombstones() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let stream_id = "write_cypher_test";

        let mut store = GraphStore::open_in_memory().unwrap();
        store.create_stream(stream_id, &pk, "stream", false).unwrap();
        let empty = std::collections::HashMap::new();

        // 1. CREATE nodes + edge
        let r1 = store
            .execute_cypher_write(
                stream_id,
                "CREATE (a:Person {id: 'p_a', name: 'Alice', city: 'Denver'})-[:knows]->(b:Person {id: 'p_b', name: 'Bob'}) RETURN a.id AS aid, b.name AS bname",
                &empty,
                100,
            )
            .unwrap();
        assert_eq!(r1.rows, vec![{
            let mut m = serde_json::Map::new();
            m.insert("aid".into(), json!("p_a"));
            m.insert("bname".into(), json!("Bob"));
            m
        }]);

        // 2. MERGE existing node should NOT duplicate it
        store
            .execute_cypher_write(
                stream_id,
                "MERGE (a:Person {name: 'Alice'}) RETURN a.id",
                &empty,
                101,
            )
            .unwrap();
        assert_eq!(store.list_live_nodes(stream_id).unwrap().len(), 2);

        // 3. MATCH ... SET updates Alice's city via append-only upsert
        store
            .execute_cypher_write(
                stream_id,
                "MATCH (a:Person {name: 'Alice'}) SET a.city = 'Boulder' RETURN a.city AS city",
                &empty,
                102,
            )
            .unwrap();
        let alice = store.get_live_node(stream_id, "p_a").unwrap().unwrap();
        assert!(alice.properties.contains("Boulder"));

        // 4. DETACH DELETE Bob tombstones Bob AND the knows edge
        store
            .execute_cypher_write(
                stream_id,
                "MATCH (b:Person {name: 'Bob'}) DETACH DELETE b",
                &empty,
                103,
            )
            .unwrap();
        assert!(store.get_live_node(stream_id, "p_b").unwrap().is_none());
        assert!(store.list_live_edges(stream_id).unwrap().is_empty());

        // 5. All write-Cypher mutations seal & reconstruct cleanly as a verifiable chunk!
        let head = store.seal_chunk(stream_id, &sk, None, 104).unwrap().unwrap();
        assert_eq!(head.tree_size, 1);
        let chunk = store.reconstruct_chunk(stream_id, 0, None).unwrap();
        assert!(!chunk.wire_bytes.is_empty());
    }

    #[test]
    fn partial_50_50_swarming_completes_both_peers() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let secret = generate_stream_secret();
        let (stream_id, stream_key) = derive_stream_capability(&secret);

        let mut author = GraphStore::open_in_memory().unwrap();
        author
            .create_stream(&stream_id, &pk, "stream", true)
            .unwrap();
        author
            .put_keyring(&stream_id, Some(&sk.to_bytes()), Some(&stream_key), Some(&secret))
            .unwrap();

        let mut latest_head = None;
        for idx in 0..6u64 {
            author
                .append_node_upsert(
                    &stream_id,
                    &format!("n_{idx}"),
                    "Item",
                    &format!("Item {idx}"),
                    &json!({"idx": idx}),
                    1000 + idx as i64,
                )
                .unwrap();
            latest_head = author
                .seal_chunk_with_keyring(&stream_id, 2000 + idx as i64)
                .unwrap();
        }
        let head6 = latest_head.unwrap();
        assert_eq!(head6.tree_size, 6);

        // Peer A gets even chunks {0, 2, 4}; Peer B gets odd chunks {1, 3, 5}. Author goes offline.
        let mut peer_a = GraphStore::open_in_memory().unwrap();
        peer_a
            .create_stream(&stream_id, &pk, "stream", true)
            .unwrap();
        peer_a
            .put_keyring(&stream_id, None, Some(&stream_key), None)
            .unwrap();
        peer_a.verify_and_accept_head(&head6, None).unwrap();

        let mut peer_b = GraphStore::open_in_memory().unwrap();
        peer_b
            .create_stream(&stream_id, &pk, "opaque", true)
            .unwrap();
        peer_b.verify_and_accept_head(&head6, None).unwrap();

        for idx in [0u64, 2, 4] {
            let c = author.reconstruct_chunk(&stream_id, idx, None).unwrap();
            peer_a.ingest_verified_chunk(&c, None).unwrap();
        }
        for idx in [1u64, 3, 5] {
            let c = author.reconstruct_chunk(&stream_id, idx, None).unwrap();
            peer_b.ingest_verified_chunk(&c, None).unwrap();
        }

        // Before swapping, Peer A's contiguous readable frontier stops at chunk 1 (seq 1)!
        assert_eq!(peer_a.contiguous_readable_seq(&stream_id).unwrap(), 1);
        assert_eq!(peer_a.missing_chunk_indices(&stream_id).unwrap(), vec![1, 3, 5]);
        assert_eq!(peer_b.missing_chunk_indices(&stream_id).unwrap(), vec![0, 2, 4]);

        // Peer A and Peer B (even though Peer B is a blind durability peer without stream_key!)
        // swap their missing halves using persisted inclusion proofs!
        for idx in peer_a.missing_chunk_indices(&stream_id).unwrap() {
            let c_from_b = peer_b.reconstruct_chunk(&stream_id, idx, None).unwrap();
            peer_a.ingest_verified_chunk(&c_from_b, None).unwrap();
        }
        for idx in peer_b.missing_chunk_indices(&stream_id).unwrap() {
            let c_from_a = peer_a.reconstruct_chunk(&stream_id, idx, None).unwrap();
            peer_b.ingest_verified_chunk(&c_from_a, None).unwrap();
        }

        assert_eq!(peer_a.contiguous_readable_seq(&stream_id).unwrap(), 6);
        assert!(peer_a.missing_chunk_indices(&stream_id).unwrap().is_empty());
        assert!(peer_b.missing_chunk_indices(&stream_id).unwrap().is_empty());
        assert_eq!(peer_a.list_live_nodes(&stream_id).unwrap().len(), 6);

        // Now test Late Unlock on Peer B once Peer B receives `stream_key`!
        assert!(peer_b.list_live_nodes(&stream_id).unwrap().is_empty());
        let promoted = peer_b.unlock_stream(&stream_id, &stream_key).unwrap();
        assert_eq!(promoted, 6);
        assert_eq!(peer_b.contiguous_readable_seq(&stream_id).unwrap(), 6);
        assert_eq!(
            peer_b.list_live_nodes(&stream_id).unwrap(),
            author.list_live_nodes(&stream_id).unwrap()
        );
    }

    #[test]
    fn frozen_stream_allows_late_joiners_up_to_checkpoint_and_rejects_post_compromise_heads() {
        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let stream_id = "compromised_stream";

        let mut author = GraphStore::open_in_memory().unwrap();
        author
            .create_stream(stream_id, &pk, "stream", false)
            .unwrap();
        author
            .append_node_upsert(stream_id, "m1", "Msg", "Pre-compromise 1", &json!({}), 10)
            .unwrap();
        let _head1 = author.seal_chunk(stream_id, &sk, None, 11).unwrap().unwrap();
        author
            .append_node_upsert(stream_id, "m2", "Msg", "Pre-compromise 2", &json!({}), 12)
            .unwrap();
        let head2 = author.seal_chunk(stream_id, &sk, None, 13).unwrap().unwrap();
        let c0 = author.reconstruct_chunk(stream_id, 0, None).unwrap();
        let c1 = author.reconstruct_chunk(stream_id, 1, None).unwrap();

        // Attacker steals `sk` and signs chunk 2 (tree_size = 3)
        author
            .append_node_upsert(stream_id, "m_evil", "Msg", "Attacker post", &json!({}), 99)
            .unwrap();
        let head3_evil = author.seal_chunk(stream_id, &sk, None, 100).unwrap().unwrap();
        let cproof_2_to_3 = author.consistency_proof(stream_id, 2, 3).unwrap();

        // Late-joining peer learns from Alice's root stream that `compromised_stream` was frozen at `(2, head2.root_hash)`
        let mut late_peer = GraphStore::open_in_memory().unwrap();
        late_peer
            .create_stream(stream_id, &pk, "stream", false)
            .unwrap();
        late_peer
            .freeze_stream(stream_id, 2, &head2.root_hash, 50)
            .unwrap();

        // Late-joining peer CAN safely verify & ingest pre-compromise chunks 0 and 1!
        late_peer.ingest_verified_chunk(&c0, None).unwrap();
        late_peer.ingest_verified_chunk(&c1, None).unwrap();
        assert_eq!(late_peer.list_live_nodes(stream_id).unwrap().len(), 2);

        // Attacker's head3_evil (even with a valid signature and consistency proof!) is rejected!
        let err = late_peer
            .verify_and_accept_head(&head3_evil, Some(&cproof_2_to_3))
            .unwrap_err();
        assert!(matches!(err, StoreError::StreamFrozen { .. }));
    }

    #[test]
    fn script_head_delegation_revocation_and_root_self_revoke_or_fork_death() {
        use ed25519_dalek::{Signature, Signer, Verifier, VerifyingKey};
        use sha2::{Digest, Sha256};
        use std::sync::Arc;

        // Mock `HeadVerifier` simulating delegated script lock:
        // - Direct root proof: `[0x00 || root_pk(32) || sig(64)]` where `SHA256(root_pk) == script_hash`
        // - Delegated child proof: `[0x01 || root_pk(32) || del_sig(64) || child_pk(32) || child_sig(64)]`
        struct MockDelegatedVerifier;
        impl HeadVerifier for MockDelegatedVerifier {
            fn verify_script_head(
                &self,
                script_hash: &[u8; 32],
                signing_bytes: &[u8],
                sig_payload: &[u8],
            ) -> Result<VerifiedScriptHead> {
                if sig_payload.is_empty() {
                    return Err(StoreError::InvalidSignature("empty".into()));
                }
                match sig_payload[0] {
                    0 => {
                        if sig_payload.len() != 1 + 32 + 64 {
                            return Err(StoreError::InvalidSignature("bad direct len".into()));
                        }
                        let rpk: [u8; 32] = sig_payload[1..33].try_into().unwrap();
                        let h: [u8; 32] = Sha256::digest(rpk).into();
                        if &h != script_hash {
                            return Err(StoreError::InvalidSignature("script hash mismatch".into()));
                        }
                        let vk = VerifyingKey::from_bytes(&rpk).unwrap();
                        let sig = Signature::from_bytes(sig_payload[33..97].try_into().unwrap());
                        vk.verify(signing_bytes, &sig)
                            .map_err(|_| StoreError::InvalidSignature("bad root sig".into()))?;
                        Ok(VerifiedScriptHead {
                            trace: vec![*script_hash],
                            signer_hash: Some(*script_hash),
                        })
                    }
                    1 => {
                        if sig_payload.len() != 1 + 32 + 64 + 32 + 64 {
                            return Err(StoreError::InvalidSignature("bad delegated len".into()));
                        }
                        let rpk: [u8; 32] = sig_payload[1..33].try_into().unwrap();
                        let h: [u8; 32] = Sha256::digest(rpk).into();
                        if &h != script_hash {
                            return Err(StoreError::InvalidSignature("script hash mismatch".into()));
                        }
                        let rvk = VerifyingKey::from_bytes(&rpk).unwrap();
                        let del_sig =
                            Signature::from_bytes(sig_payload[33..97].try_into().unwrap());
                        let cpk: [u8; 32] = sig_payload[97..129].try_into().unwrap();
                        let child_hash: [u8; 32] = Sha256::digest(cpk).into();
                        rvk.verify(&child_hash, &del_sig)
                            .map_err(|_| StoreError::InvalidSignature("bad delegation".into()))?;
                        let cvk = VerifyingKey::from_bytes(&cpk).unwrap();
                        let csig =
                            Signature::from_bytes(sig_payload[129..193].try_into().unwrap());
                        cvk.verify(signing_bytes, &csig)
                            .map_err(|_| StoreError::InvalidSignature("bad child sig".into()))?;
                        Ok(VerifiedScriptHead {
                            trace: vec![*script_hash, child_hash],
                            signer_hash: Some(child_hash),
                        })
                    }
                    _ => Err(StoreError::InvalidSignature("unknown tag".into())),
                }
            }
        }

        let verifier = Arc::new(MockDelegatedVerifier);
        let root_sk = generate_signing_key();
        let root_pk = root_sk.verifying_key().to_bytes();
        let root_id: [u8; 32] = Sha256::digest(root_pk).into();
        let root_stream_id = hex::encode(root_id);

        let dev1_sk = generate_signing_key();
        let dev1_pk = dev1_sk.verifying_key().to_bytes();
        let dev1_hash: [u8; 32] = Sha256::digest(dev1_pk).into();
        let del1 = root_sk.sign(&dev1_hash).to_bytes();

        let dev2_sk = generate_signing_key();
        let dev2_pk = dev2_sk.verifying_key().to_bytes();
        let dev2_hash: [u8; 32] = Sha256::digest(dev2_pk).into();
        let del2 = root_sk.sign(&dev2_hash).to_bytes();

        let sign_direct = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![0u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&root_sk.sign(msg).to_bytes());
            Ok(out)
        };
        let sign_dev1 = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![1u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&del1);
            out.extend_from_slice(&dev1_pk);
            out.extend_from_slice(&dev1_sk.sign(msg).to_bytes());
            Ok(out)
        };
        let sign_dev2 = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![1u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&del2);
            out.extend_from_slice(&dev2_pk);
            out.extend_from_slice(&dev2_sk.sign(msg).to_bytes());
            Ok(out)
        };

        let mut alice = GraphStore::open_in_memory().unwrap();
        alice.set_head_verifier(verifier.clone());
        alice
            .create_stream_with_auth(&root_stream_id, &root_id, "root", false, "script", None)
            .unwrap();

        // Root stream rejects arbitrary non-schema nodes, allows root assignment, AND allows
        // delegated keys to publish contact updates while ignoring unauthorized revocations!
        assert!(alice
            .append_node_upsert(&root_stream_id, "bad", "Post", "nope", &json!({}), 1)
            .is_err());
        alice
            .append_node_upsert(
                &root_stream_id,
                "op_assign_1",
                "RootOp",
                "assign",
                &json!({"op": "assign", "child_hex": hex::encode(dev1_hash), "label": "laptop-1"}),
                1,
            )
            .unwrap();
        let root_h1 = alice
            .seal_chunk_script(&root_stream_id, None, 2, sign_direct)
            .unwrap()
            .unwrap();
        let root_c0 = alice.reconstruct_chunk(&root_stream_id, 0, None).unwrap();

        // Delegated `dev1` CAN update contact info (`PhoneNumber`) on Alice's public stream,
        // while any unauthorized attempt by `dev1` to revoke `root` or sibling `dev2` is ignored!
        alice
            .append_node_upsert(
                &root_stream_id,
                "phone_alice",
                "PhoneNumber",
                "+1-555-0199",
                &json!({"number": "+1-555-0199"}),
                3,
            )
            .unwrap();
        alice
            .append_node_upsert(
                &root_stream_id,
                "bad_rev_root",
                "KeyRevocation",
                "unauthorized-self",
                &json!({"revocation_kind": "self", "target_hash": hex::encode(root_id)}),
                4,
            )
            .unwrap();
        alice
            .append_node_upsert(
                &root_stream_id,
                "bad_rev_sib",
                "KeyRevocation",
                "unauthorized-sibling",
                &json!({"revocation_kind": "child", "target_hash": hex::encode(dev2_hash)}),
                5,
            )
            .unwrap();
        let root_h_dev1 = alice
            .seal_chunk_script(&root_stream_id, None, 6, sign_dev1)
            .unwrap()
            .unwrap();
        let root_c1_contact = alice.reconstruct_chunk(&root_stream_id, 1, None).unwrap();
        assert!(!alice.identity_status(&root_id).unwrap().is_dead);
        assert!(!alice.is_key_revoked(&root_id, &dev2_hash).unwrap());

        // Data stream signed by dev1 (chunk 0), then dev1 is compromised & revoked, and dev2 continues in-place (chunk 1)!
        let feed_id = "alice_public_feed";
        alice
            .create_stream_with_auth(feed_id, &root_id, "stream", false, "script", Some(&root_id))
            .unwrap();
        alice
            .append_node_upsert(feed_id, "p1", "Post", "Post 1 from dev1", &json!({}), 10)
            .unwrap();
        let _feed_h1 = alice
            .seal_chunk_script(feed_id, None, 11, sign_dev1)
            .unwrap()
            .unwrap();
        let feed_c0 = alice.reconstruct_chunk(feed_id, 0, None).unwrap();

        // Attacker crafts a forged head at tree_size=2 using stolen dev1
        let mut attacker = GraphStore::open_in_memory().unwrap();
        attacker.set_head_verifier(verifier.clone());
        attacker
            .create_stream_with_auth(feed_id, &root_id, "stream", false, "script", Some(&root_id))
            .unwrap();
        attacker.verify_and_accept_head(&_feed_h1, None).unwrap();
        attacker.ingest_verified_chunk(&feed_c0, None).unwrap();
        attacker
            .append_node_upsert(feed_id, "p_evil", "Post", "Forged by dev1", &json!({}), 15)
            .unwrap();
        let evil_h2 = attacker
            .seal_chunk_script(feed_id, None, 16, sign_dev1)
            .unwrap()
            .unwrap();

        // Alice revokes dev1 on her root stream and continues `alice_public_feed` in-place with dev2!
        alice
            .append_node_upsert(
                &root_stream_id,
                "op_revoke_1",
                "RootOp",
                "revoke",
                &json!({"op": "revoke", "child_hex": hex::encode(dev1_hash), "reason": "stolen"}),
                20,
            )
            .unwrap();
        let root_h3 = alice
            .seal_chunk_script(&root_stream_id, None, 21, sign_direct)
            .unwrap()
            .unwrap();
        let root_c2 = alice.reconstruct_chunk(&root_stream_id, 2, None).unwrap();

        alice
            .append_node_upsert(feed_id, "p2", "Post", "Post 2 from dev2", &json!({}), 22)
            .unwrap();
        let feed_h2 = alice
            .seal_chunk_script(feed_id, None, 23, sign_dev2)
            .unwrap()
            .unwrap();
        let feed_c1 = alice.reconstruct_chunk(feed_id, 1, None).unwrap();

        // Late-joining Carol syncs Alice's root stream first (with historical heads so per-chunk
        // signers are verified!), then syncs `alice_public_feed`:
        // - `root_c1_contact` (signed by `dev1` BEFORE `dev1` was revoked at tree_size=3!) still verifies!
        // - `dev1`'s unauthorized self/sibling revocations inside `root_c1_contact` are NOT acted upon!
        // - Attacker's `evil_h2` on `alice_public_feed` (signed by revoked dev1) is REJECTED with `KeyRevoked`!
        let mut carol = GraphStore::open_in_memory().unwrap();
        carol.set_head_verifier(verifier.clone());
        carol
            .create_stream_with_auth(&root_stream_id, &root_id, "root", false, "script", None)
            .unwrap();
        carol.verify_and_accept_head(&root_h3, None).unwrap();
        carol.verify_and_accept_head(&root_h1, None).unwrap();
        carol.verify_and_accept_head(&root_h_dev1, None).unwrap();
        let root_c0_full = alice.reconstruct_chunk(&root_stream_id, 0, None).unwrap();
        let root_c1_full = alice.reconstruct_chunk(&root_stream_id, 1, None).unwrap();
        let _ = (root_c0, root_c1_contact);
        carol.ingest_verified_chunk(&root_c0_full, None).unwrap();
        carol.ingest_verified_chunk(&root_c1_full, None).unwrap();
        carol.ingest_verified_chunk(&root_c2, None).unwrap();
        assert!(!carol.identity_status(&root_id).unwrap().is_dead);
        assert!(!carol.is_key_revoked(&root_id, &dev2_hash).unwrap());
        assert!(carol.is_key_revoked(&root_id, &dev1_hash).unwrap());
        assert!(carol.get_live_node(&root_stream_id, "phone_alice").unwrap().is_some());

        carol
            .create_stream_with_auth(feed_id, &root_id, "stream", false, "script", Some(&root_id))
            .unwrap();
        let rev_err = carol.verify_and_accept_head(&evil_h2, None).unwrap_err();
        assert!(matches!(rev_err, StoreError::KeyRevoked { .. }));

        carol.verify_and_accept_head(&feed_h2, None).unwrap();
        let feed_c0_full = alice.reconstruct_chunk(feed_id, 0, None).unwrap();
        carol.ingest_verified_chunk(&feed_c0_full, None).unwrap();
        carol.ingest_verified_chunk(&feed_c1, None).unwrap();
        assert_eq!(carol.list_live_nodes(feed_id).unwrap().len(), 2);

        // Finally: a root-stream fork permanently kills the root identity (`IdentityDead`)!
        let mut fork_root = GraphStore::open_in_memory().unwrap();
        fork_root.set_head_verifier(verifier.clone());
        fork_root
            .create_stream_with_auth(&root_stream_id, &root_id, "root", false, "script", None)
            .unwrap();
        fork_root
            .append_node_upsert(
                &root_stream_id,
                "op_fork",
                "RootOp",
                "assign",
                &json!({"op": "assign", "child_hex": hex::encode(dev2_hash)}),
                99,
            )
            .unwrap();
        let conflicting_root_h1 = fork_root
            .seal_chunk_script(&root_stream_id, None, 100, sign_direct)
            .unwrap()
            .unwrap();
        let mut conflicting_h2 = conflicting_root_h1;
        conflicting_h2.tree_size = 3;
        let msg_h2 = StreamHead::signing_bytes(
            &root_stream_id,
            3,
            conflicting_h2.seq_end,
            &conflicting_h2.root_hash,
            conflicting_h2.timestamp,
        );
        conflicting_h2.signature = sign_direct(&msg_h2).unwrap();

        let fork_err = carol
            .verify_and_accept_head(&conflicting_h2, None)
            .unwrap_err();
        assert!(matches!(fork_err, StoreError::ForkDetected { .. }));
        assert!(carol.identity_status(&root_id).unwrap().is_dead);

        // Any subsequent head under `root_id` (even signed by unrevoked dev2!) is now rejected with `IdentityDead`!
        alice
            .append_node_upsert(feed_id, "p3", "Post", "After root death", &json!({}), 110)
            .unwrap();
        let feed_h3 = alice
            .seal_chunk_script(feed_id, None, 111, sign_dev2)
            .unwrap()
            .unwrap();
        let cproof = alice.consistency_proof(feed_id, 2, 3).unwrap();
        let dead_err = carol
            .verify_and_accept_head(&feed_h3, Some(&cproof))
            .unwrap_err();
        assert!(matches!(dead_err, StoreError::IdentityDead { .. }));
    }

    #[test]
    fn revocation_only_root_stream_blocks_delegated_attacks_and_cascades_2hop() {
        use ed25519_dalek::{Signature, Signer, Verifier, VerifyingKey};
        use sha2::{Digest, Sha256};
        use std::sync::Arc;

        // Mock `HeadVerifier`:
        // - tag 0 (0-hop Cold Root): `[0x00 || root_pk(32) || sig(64)]`
        // - tag 1 (1-hop delegate): `[0x01 || root_pk(32) || del1(64) || dev1_pk(32) || sig(64)]`
        // - tag 2 (2-hop delegate): `[0x02 || root_pk(32) || del1(64) || dev1_pk(32) || del2(64) || dev2_pk(32) || sig(64)]`
        struct MockMultiHopVerifier;
        impl HeadVerifier for MockMultiHopVerifier {
            fn verify_script_head(
                &self,
                script_hash: &[u8; 32],
                signing_bytes: &[u8],
                sig_payload: &[u8],
            ) -> Result<VerifiedScriptHead> {
                match *sig_payload.first().unwrap_or(&255) {
                    0 => {
                        let rpk: [u8; 32] = sig_payload[1..33].try_into().unwrap();
                        let h: [u8; 32] = Sha256::digest(rpk).into();
                        assert_eq!(&h, script_hash);
                        VerifyingKey::from_bytes(&rpk)
                            .unwrap()
                            .verify(signing_bytes, &Signature::from_bytes(sig_payload[33..97].try_into().unwrap()))
                            .unwrap();
                        Ok(VerifiedScriptHead {
                            trace: vec![*script_hash],
                            signer_hash: Some(*script_hash),
                        })
                    }
                    1 => {
                        let rpk: [u8; 32] = sig_payload[1..33].try_into().unwrap();
                        assert_eq!(Sha256::digest(rpk).as_slice(), script_hash);
                        let cpk: [u8; 32] = sig_payload[97..129].try_into().unwrap();
                        let ch: [u8; 32] = Sha256::digest(cpk).into();
                        VerifyingKey::from_bytes(&rpk)
                            .unwrap()
                            .verify(&ch, &Signature::from_bytes(sig_payload[33..97].try_into().unwrap()))
                            .unwrap();
                        VerifyingKey::from_bytes(&cpk)
                            .unwrap()
                            .verify(signing_bytes, &Signature::from_bytes(sig_payload[129..193].try_into().unwrap()))
                            .unwrap();
                        Ok(VerifiedScriptHead {
                            trace: vec![*script_hash, ch],
                            signer_hash: Some(ch),
                        })
                    }
                    2 => {
                        let rpk: [u8; 32] = sig_payload[1..33].try_into().unwrap();
                        assert_eq!(Sha256::digest(rpk).as_slice(), script_hash);
                        let p1: [u8; 32] = sig_payload[97..129].try_into().unwrap();
                        let h1: [u8; 32] = Sha256::digest(p1).into();
                        let p2: [u8; 32] = sig_payload[193..225].try_into().unwrap();
                        let h2: [u8; 32] = Sha256::digest(p2).into();
                        VerifyingKey::from_bytes(&rpk)
                            .unwrap()
                            .verify(&h1, &Signature::from_bytes(sig_payload[33..97].try_into().unwrap()))
                            .unwrap();
                        VerifyingKey::from_bytes(&p1)
                            .unwrap()
                            .verify(&h2, &Signature::from_bytes(sig_payload[129..193].try_into().unwrap()))
                            .unwrap();
                        VerifyingKey::from_bytes(&p2)
                            .unwrap()
                            .verify(signing_bytes, &Signature::from_bytes(sig_payload[225..289].try_into().unwrap()))
                            .unwrap();
                        Ok(VerifiedScriptHead {
                            trace: vec![*script_hash, h1, h2],
                            signer_hash: Some(h2),
                        })
                    }
                    _ => Err(StoreError::InvalidSignature("bad tag".into())),
                }
            }
        }

        let verifier = Arc::new(MockMultiHopVerifier);
        let root_sk = generate_signing_key();
        let root_pk = root_sk.verifying_key().to_bytes();
        let root_id: [u8; 32] = Sha256::digest(root_pk).into();
        let root_sid = hex::encode(root_id);

        let dev1_sk = generate_signing_key();
        let dev1_pk = dev1_sk.verifying_key().to_bytes();
        let dev1_hash: [u8; 32] = Sha256::digest(dev1_pk).into();
        let del1 = root_sk.sign(&dev1_hash).to_bytes();

        let dev2_sk = generate_signing_key();
        let dev2_pk = dev2_sk.verifying_key().to_bytes();
        let dev2_hash: [u8; 32] = Sha256::digest(dev2_pk).into();
        let del2_from_1 = dev1_sk.sign(&dev2_hash).to_bytes();
        let del2_direct = root_sk.sign(&dev2_hash).to_bytes();

        let sign_root = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![0u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&root_sk.sign(msg).to_bytes());
            Ok(out)
        };
        let sign_dev1 = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![1u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&del1);
            out.extend_from_slice(&dev1_pk);
            out.extend_from_slice(&dev1_sk.sign(msg).to_bytes());
            Ok(out)
        };
        let sign_dev2_2hop = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![2u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&del1);
            out.extend_from_slice(&dev1_pk);
            out.extend_from_slice(&del2_from_1);
            out.extend_from_slice(&dev2_pk);
            out.extend_from_slice(&dev2_sk.sign(msg).to_bytes());
            Ok(out)
        };
        let sign_dev2_1hop = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![1u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&del2_direct);
            out.extend_from_slice(&dev2_pk);
            out.extend_from_slice(&dev2_sk.sign(msg).to_bytes());
            Ok(out)
        };

        let mut alice = GraphStore::open_in_memory().unwrap();
        alice.set_head_verifier(verifier.clone());
        alice
            .create_stream_with_auth(&root_sid, &root_id, "root", false, "script", None)
            .unwrap();

        // Seal Chunk 0 of root stream directly with 1-hop `dev1` (NO public DelegatedKey registrations!),
        // including unauthorized `revoke-self` and unregistered sibling `dev2` revocation attacks!
        alice
            .append_node_upsert(
                &root_sid,
                "ident",
                "SubverseIdentity",
                "Alice",
                &json!({"address": root_sid, "status": "active"}),
                1,
            )
            .unwrap();
        alice
            .append_node_upsert(
                &root_sid,
                "bad_self_rev",
                "KeyRevocation",
                "bad-self",
                &json!({"revocation_kind": "self", "target_hash": hex::encode(root_id)}),
                2,
            )
            .unwrap();
        alice
            .append_node_upsert(
                &root_sid,
                "bad_sib_rev",
                "KeyRevocation",
                "bad-sib",
                &json!({"revocation_kind": "child", "target_hash": hex::encode(dev2_hash)}),
                3,
            )
            .unwrap();
        let root_h0 = alice
            .seal_chunk_script(&root_sid, None, 4, sign_dev1)
            .unwrap()
            .unwrap();
        let root_c0 = alice.reconstruct_chunk(&root_sid, 0, None).unwrap();

        assert!(!alice.identity_status(&root_id).unwrap().is_dead);
        assert!(!alice.is_key_revoked(&root_id, &dev2_hash).unwrap());
        assert!(!alice.can_signer_revoke(&root_id, &[root_id, dev1_hash], Some(&dev1_hash), "self", None).unwrap());
        assert!(!alice.can_signer_revoke(&root_id, &[root_id, dev1_hash], Some(&dev1_hash), "child", Some(&dev2_hash)).unwrap());
        assert!(alice.can_signer_revoke(&root_id, &[root_id, dev1_hash], Some(&dev1_hash), "child", Some(&dev1_hash)).unwrap());
        assert!(alice.can_signer_revoke(&root_id, &[root_id], Some(&root_id), "child", Some(&dev1_hash)).unwrap());

        // Data stream written by 2-hop dev2 (before dev1 is revoked)
        let dm_sid = "dm_dev2_slot";
        alice
            .create_stream_with_auth(dm_sid, &root_id, "stream", false, "script", Some(&root_id))
            .unwrap();
        alice.append_node_upsert(dm_sid, "m1", "Post", "msg 1 (2-hop)", &json!({}), 10).unwrap();
        let dm_h0 = alice.seal_chunk_script(dm_sid, None, 11, sign_dev2_2hop).unwrap().unwrap();
        let dm_c0 = alice.reconstruct_chunk(dm_sid, 0, None).unwrap();

        // Bob syncs root Chunk 0 and DM Chunk 0 cleanly with ZERO DelegatedKey rows
        let mut bob = GraphStore::open_in_memory().unwrap();
        bob.set_head_verifier(verifier.clone());
        bob.create_stream_with_auth(&root_sid, &root_id, "root", false, "script", None).unwrap();
        bob.verify_and_accept_head(&root_h0, None).unwrap();
        bob.ingest_verified_chunk(&root_c0, None).unwrap();
        assert!(!bob.identity_status(&root_id).unwrap().is_dead);
        assert!(!bob.is_key_revoked(&root_id, &dev2_hash).unwrap());
        assert!(bob
            .list_live_nodes(&root_sid)
            .unwrap()
            .iter()
            .all(|n| n.node_type != "DelegatedKey"));

        bob.create_stream_with_auth(dm_sid, &root_id, "stream", false, "script", Some(&root_id)).unwrap();
        bob.verify_and_accept_head(&dm_h0, None).unwrap();
        bob.ingest_verified_chunk(&dm_c0, None).unwrap();

        // Cold Root (0-hop) revokes unregistered `dev1` with KeyRevocation(child)
        alice
            .append_node_upsert(
                &root_sid,
                "rev_dev1",
                "KeyRevocation",
                "revoke-dev1",
                &json!({"revocation_kind": "child", "target_hash": hex::encode(dev1_hash), "reason": "stolen"}),
                20,
            )
            .unwrap();
        let root_h1 = alice.seal_chunk_script(&root_sid, None, 21, sign_root).unwrap().unwrap();
        let root_c1 = alice.reconstruct_chunk(&root_sid, 1, None).unwrap();
        let root_cp = alice.consistency_proof(&root_sid, 1, 2).unwrap();
        bob.verify_and_accept_head(&root_h1, Some(&root_cp)).unwrap();
        bob.ingest_verified_chunk(&root_c1, None).unwrap();
        assert!(bob.is_key_revoked(&root_id, &dev1_hash).unwrap());
        assert!(!bob.is_key_revoked(&root_id, &dev2_hash).unwrap());

        // Rogue 2-hop dev2 write STILL traces through revoked dev1 -> Bob MUST reject with KeyRevoked!
        let mut rogue = GraphStore::open_in_memory().unwrap();
        rogue.set_head_verifier(verifier.clone());
        rogue.create_stream_with_auth(dm_sid, &root_id, "stream", false, "script", Some(&root_id)).unwrap();
        rogue.verify_and_accept_head(&dm_h0, None).unwrap();
        rogue.ingest_verified_chunk(&dm_c0, None).unwrap();
        rogue.append_node_upsert(dm_sid, "m_evil", "Post", "stale 2-hop", &json!({}), 22).unwrap();
        let rogue_h1 = rogue.seal_chunk_script(dm_sid, None, 23, sign_dev2_2hop).unwrap().unwrap();
        let dm_cp = rogue.consistency_proof(dm_sid, 1, 2).unwrap();
        let err = bob.verify_and_accept_head(&rogue_h1, Some(&dm_cp)).unwrap_err();
        assert!(matches!(err, StoreError::KeyRevoked { .. }));

        // Upgraded 1-hop dev2 write (trace = [root_id, dev2_hash]) skips revoked dev1 -> Bob ACCEPTS!
        alice.append_node_upsert(dm_sid, "m2", "Post", "msg 2 (1-hop)", &json!({}), 25).unwrap();
        let dm_h1 = alice.seal_chunk_script(dm_sid, None, 26, sign_dev2_1hop).unwrap().unwrap();
        let alice_cp = alice.consistency_proof(dm_sid, 1, 2).unwrap();
        bob.verify_and_accept_head(&dm_h1, Some(&alice_cp)).unwrap();
    }

    #[test]
    fn trust_scope_asserter_attribution_and_can_introduce_gatekeeping() {
        let mut store = GraphStore::open_in_memory().unwrap();
        let empty = std::collections::HashMap::new();

        let alice_root = [1u8; 32];
        let bob_root = [2u8; 32];
        let carol_root = [3u8; 32];
        let mallory_root = [9u8; 32];

        let alice_addr = encode_b64(&alice_root);
        let bob_addr = encode_b64(&bob_root);
        let carol_addr = encode_b64(&carol_root);
        let mallory_addr = encode_b64(&mallory_root);

        let contacts_sid = "alice_private_contacts";
        let vault_sid = "alice_private_vault";

        store
            .create_stream_with_auth(&alice_addr, &alice_root, "root", false, "script", None)
            .unwrap();
        store
            .create_stream_with_auth(
                contacts_sid,
                &alice_root,
                "stream",
                true,
                "ed25519",
                Some(&alice_root),
            )
            .unwrap();
        store
            .create_stream_with_auth(
                vault_sid,
                &alice_root,
                "stream",
                true,
                "ed25519",
                Some(&alice_root),
            )
            .unwrap();
        store
            .create_stream_with_auth(&bob_addr, &bob_root, "root", false, "script", None)
            .unwrap();
        store
            .create_stream_with_auth(&carol_addr, &carol_root, "root", false, "script", None)
            .unwrap();
        store
            .create_stream_with_auth(&mallory_addr, &mallory_root, "root", false, "script", None)
            .unwrap();

        // Each identity publishes a Person node on its own public stream
        for (sid, pid, name) in [
            (&alice_addr, "person_alice", "Alice"),
            (&bob_addr, "person_bob", "Bob"),
            (&carol_addr, "person_carol", "Carol"),
            (&mallory_addr, "person_mallory", "Mallory"),
        ] {
            store
                .append_node_upsert(sid, pid, "Person", name, &json!({"first_name": name}), 10)
                .unwrap();
        }

        // Alice records QR meet with Bob (can_introduce: true) and online intro of Carol via Bob (can_introduce: false)
        store
            .append_edge_upsert(
                contacts_sid,
                None,
                &format!("subverse_{alice_addr}"),
                "introduced",
                &format!("subverse_{bob_addr}"),
                &json!({"method": "qr", "can_introduce": true, "local_name": "Bobby"}),
                20,
            )
            .unwrap();
        store
            .append_edge_upsert(
                contacts_sid,
                None,
                &format!("subverse_{bob_addr}"),
                "introduced",
                &format!("subverse_{carol_addr}"),
                &json!({"method": "online", "can_introduce": false}),
                21,
            )
            .unwrap();

        // Mallory attempts to spoof an `introduced` edge from Bob to Mallory in Mallory's own public stream!
        store
            .append_edge_upsert(
                &mallory_addr,
                None,
                &format!("subverse_{bob_addr}"),
                "introduced",
                &format!("subverse_{mallory_addr}"),
                &json!({"method": "online", "can_introduce": true}),
                22,
            )
            .unwrap();

        // 1. Verify `verify_trust_path` enforces stream-origin isolation and `can_introduce`
        let bob_tp = store
            .verify_trust_path(&alice_addr, &bob_addr, contacts_sid, 6)
            .unwrap();
        assert!(bob_tp.in_trust_path);
        assert!(bob_tp.can_introduce);
        assert_eq!(bob_tp.hop_depth, Some(1));
        assert_eq!(bob_tp.introduced_by.as_deref(), Some(alice_addr.as_str()));
        assert_eq!(bob_tp.local_name.as_deref(), Some("Bobby"));

        let carol_tp = store
            .verify_trust_path(&alice_addr, &carol_addr, contacts_sid, 6)
            .unwrap();
        assert!(carol_tp.in_trust_path);
        assert!(!carol_tp.can_introduce);
        assert_eq!(carol_tp.hop_depth, Some(2));
        assert_eq!(carol_tp.introduced_by.as_deref(), Some(bob_addr.as_str()));

        let mallory_tp = store
            .verify_trust_path(&alice_addr, &mallory_addr, contacts_sid, 6)
            .unwrap();
        assert!(!mallory_tp.in_trust_path);
        assert!(!mallory_tp.can_introduce);

        // 2. Raw Cypher sees all 4 Person nodes AND exposes `_asserter` and `_stream_id`
        let raw_res = store
            .execute_cypher(
                "MATCH (p:Person) RETURN p.name AS name, p._asserter AS asserter, p._stream_id AS sid ORDER BY p.name ASC",
                &empty,
            )
            .unwrap();
        assert_eq!(raw_res.rows.len(), 4);
        assert_eq!(raw_res.rows[3]["name"], json!("Mallory"));
        assert_eq!(raw_res.rows[3]["asserter"], json!(mallory_addr));
        assert_eq!(raw_res.rows[3]["sid"], json!(mallory_addr));

        // 3. Variable-length CTE with inline edge properties (`can_introduce: true`, `_stream_id`)
        for (addr, id) in [
            (&alice_addr, format!("subverse_{alice_addr}")),
            (&bob_addr, format!("subverse_{bob_addr}")),
            (&carol_addr, format!("subverse_{carol_addr}")),
            (&mallory_addr, format!("subverse_{mallory_addr}")),
        ] {
            store
                .append_node_upsert(
                    addr,
                    &id,
                    "SubverseIdentity",
                    addr,
                    &json!({"address": addr}),
                    25,
                )
                .unwrap();
        }
        let vlp_sql = format!(
            "MATCH (me:SubverseIdentity {{address: '{alice_addr}'}})-[:introduced*1..6 {{_stream_id: '{contacts_sid}', can_introduce: true}}]->(x:SubverseIdentity) RETURN x.address AS addr"
        );
        let vlp_res = store.execute_cypher(&vlp_sql, &empty).unwrap();
        assert_eq!(vlp_res.rows.len(), 1);
        assert_eq!(vlp_res.rows[0]["addr"], json!(bob_addr));

        // 4. `TrustScope` filters queries to trusted streams (Alice, Bob, Carol + own Vault streams), excluding Mallory!
        let cfg = CompileConfig {
            trust_scope: Some(TrustScope {
                self_root_address: alice_addr.clone(),
                contacts_stream_id: contacts_sid.to_string(),
                extra_contacts_streams: vec![],
                extra_trusted_streams: vec![vault_sid.to_string()],
                max_hops: 6,
            }),
            ..CompileConfig::default()
        };
        let trusted_res = store
            .execute_cypher_with_config(
                "MATCH (p:Person) RETURN p.name AS name ORDER BY p.name ASC",
                &empty,
                cfg.clone(),
            )
            .unwrap();
        let names: Vec<&str> = trusted_res
            .rows
            .iter()
            .map(|r| r["name"].as_str().unwrap())
            .collect();
        assert_eq!(names, vec!["Alice", "Bob", "Carol"]);

        // 5. Self-revoking Carol (`dead_identities`) removes Carol from both `verify_trust_path` and `TrustScope`!
        store
            .connection()
            .execute(
                "INSERT INTO dead_identities (root_id, reason) VALUES (?1, 'self-revoked')",
                rusqlite::params![carol_root.as_slice()],
            )
            .unwrap();
        let carol_dead_tp = store
            .verify_trust_path(&alice_addr, &carol_addr, contacts_sid, 6)
            .unwrap();
        assert!(!carol_dead_tp.in_trust_path);

        let trusted_after_death = store
            .execute_cypher_with_config(
                "MATCH (p:Person) RETURN p.name AS name ORDER BY p.name ASC",
                &empty,
                cfg,
            )
            .unwrap();
        let names_after: Vec<&str> = trusted_after_death
            .rows
            .iter()
            .map(|r| r["name"].as_str().unwrap())
            .collect();
        assert_eq!(names_after, vec!["Alice", "Bob"]);
    }

    #[test]
    fn multi_device_contacts_streams_trust_path_and_lww_override() {
        let mut store = GraphStore::open_in_memory().unwrap();
        let alice_addr = encode_b64(&[0x11u8; 32]);
        let bob_addr = encode_b64(&[0x22u8; 32]);
        let carol_addr = encode_b64(&[0x33u8; 32]);
        let mallory_addr = encode_b64(&[0x44u8; 32]);

        let c_phone = "contacts_phone";
        let c_laptop = "contacts_laptop";
        store
            .create_stream(c_phone, &[0x11u8; 32], "contacts", false)
            .unwrap();
        store
            .create_stream(c_laptop, &[0x11u8; 32], "contacts", false)
            .unwrap();
        for (sid, pk) in [
            (bob_addr.as_str(), [0x22u8; 32]),
            (carol_addr.as_str(), [0x33u8; 32]),
            (mallory_addr.as_str(), [0x44u8; 32]),
        ] {
            store.create_stream(sid, &pk, "root", false).unwrap();
        }
        store
            .append_node_upsert(&bob_addr, "person_bob", "Person", "Bob", &json!({"first_name": "Bob"}), 10)
            .unwrap();
        store
            .append_node_upsert(&carol_addr, "person_carol", "Person", "Carol", &json!({"first_name": "Carol"}), 10)
            .unwrap();
        store
            .append_node_upsert(&mallory_addr, "person_mallory", "Person", "Mallory", &json!({"first_name": "Mallory"}), 10)
            .unwrap();

        // Phone knows Bob (can_introduce: true at t=100); Laptop knows Carol via Bob (can_introduce: true at t=110)
        store
            .append_edge_upsert(
                c_phone,
                None,
                &format!("subverse_{alice_addr}"),
                "introduced",
                &format!("subverse_{bob_addr}"),
                &json!({"method": "qr", "can_introduce": true, "local_name": "Bob Phone"}),
                100,
            )
            .unwrap();
        store
            .append_edge_upsert(
                c_laptop,
                None,
                &format!("subverse_{bob_addr}"),
                "introduced",
                &format!("subverse_{carol_addr}"),
                &json!({"method": "online", "can_introduce": true}),
                110,
            )
            .unwrap();

        // Across BOTH device contacts streams, Carol is reachable in 2 hops with can_introduce = true
        let carol_tp = store
            .verify_trust_path_multi(&alice_addr, &carol_addr, &[c_phone, c_laptop], 6)
            .unwrap();
        assert!(carol_tp.in_trust_path);
        assert!(carol_tp.can_introduce);
        assert_eq!(carol_tp.hop_depth, Some(2));

        // Now Laptop downgrades Bob's `can_introduce` to `false` at newer timestamp t=200!
        store
            .append_edge_upsert(
                c_laptop,
                None,
                &format!("subverse_{alice_addr}"),
                "introduced",
                &format!("subverse_{bob_addr}"),
                &json!({"method": "qr", "can_introduce": false, "local_name": "Bob Laptop"}),
                200,
            )
            .unwrap();

        let bob_after = store
            .verify_trust_path_multi(&alice_addr, &bob_addr, &[c_phone, c_laptop], 6)
            .unwrap();
        assert!(bob_after.in_trust_path);
        assert!(!bob_after.can_introduce, "newer LWW edge on laptop must revoke Bob's can_introduce");
        assert_eq!(bob_after.local_name.as_deref(), Some("Bob Laptop"));

        let carol_after = store
            .verify_trust_path_multi(&alice_addr, &carol_addr, &[c_phone, c_laptop], 6)
            .unwrap();
        assert!(carol_after.in_trust_path);
        assert!(!carol_after.can_introduce);

        // TrustScope querying across multi-device contacts streams finds Bob & Carol, never Mallory
        let cfg = CompileConfig {
            trust_scope: Some(TrustScope {
                self_root_address: alice_addr,
                contacts_stream_id: c_phone.to_string(),
                extra_contacts_streams: vec![c_laptop.to_string()],
                extra_trusted_streams: vec![],
                max_hops: 6,
            }),
            ..CompileConfig::default()
        };
        let empty = std::collections::HashMap::new();
        let res = store
            .execute_cypher_with_config(
                "MATCH (p:Person) RETURN p.name AS name ORDER BY p.name ASC",
                &empty,
                cfg,
            )
            .unwrap();
        let names: Vec<&str> = res.rows.iter().map(|r| r["name"].as_str().unwrap()).collect();
        assert_eq!(names, vec!["Bob", "Carol"]);
    }

    #[test]
    fn commit_clock_virtual_columns_followed_streams_and_commit_hook() {
        use std::sync::{Arc, Mutex};

        let sk = generate_signing_key();
        let pk = sk.verifying_key().to_bytes();
        let sid_a = "stream_alpha";
        let sid_b = "stream_beta";

        let mut store = GraphStore::open_in_memory().unwrap();
        let notices: Arc<Mutex<Vec<CommitNotice>>> = Arc::new(Mutex::new(Vec::new()));
        let notices_hook = Arc::clone(&notices);
        store.set_commit_hook(Arc::new(move |n| {
            notices_hook.lock().unwrap().push(n);
        }));

        assert_eq!(store.commit_frontier().unwrap(), 0);
        store.create_stream(sid_a, &pk, "stream", false).unwrap();
        store.create_stream(sid_b, &pk, "stream", false).unwrap();

        // Followed persistence
        assert!(store.list_followed_streams().unwrap().is_empty());
        store.set_stream_followed(sid_a, true, true).unwrap();
        store.set_stream_followed(sid_b, true, false).unwrap();
        assert_eq!(
            store.list_followed_streams().unwrap(),
            vec![(sid_a.to_string(), true), (sid_b.to_string(), false)]
        );
        store.set_stream_followed(sid_b, false, true).unwrap();
        assert_eq!(
            store.list_followed_streams().unwrap(),
            vec![(sid_a.to_string(), true)]
        );

        // Local upserts advance unified commit_frontier and fire CommitNotice
        store
            .append_node_upsert(sid_a, "n1", "Note", "First", &json!({}), 100)
            .unwrap();
        store
            .append_node_upsert(sid_a, "n2", "Note", "Second", &json!({}), 105)
            .unwrap();
        store
            .append_edge_upsert(sid_a, None, "n2", "responds_to", "n1", &json!({}), 110)
            .unwrap();
        assert_eq!(store.commit_frontier().unwrap(), 3);

        // Cypher exposes _row_id, _seq, _timestamp on both current_nodes and current_edges
        let empty = std::collections::HashMap::new();
        let qn = store
            .execute_cypher(
                "MATCH (n:Note) WHERE n._row_id > 1 RETURN n.id AS id, n._row_id AS rid, n._seq AS seq, n._timestamp AS ts, n._stream_id AS sid",
                &empty,
            )
            .unwrap();
        assert_eq!(qn.rows.len(), 1);
        assert_eq!(qn.rows[0]["id"], "n2");
        assert_eq!(qn.rows[0]["rid"], 2);
        assert_eq!(qn.rows[0]["seq"], 1);
        assert_eq!(qn.rows[0]["ts"], 105);
        assert_eq!(qn.rows[0]["sid"], sid_a);

        let qe = store
            .execute_cypher(
                "MATCH (a:Note)-[r:responds_to]->(b:Note) WHERE r._row_id >= 3 RETURN r._row_id AS erid, r._seq AS eseq, r._timestamp AS ets, a.id AS src, b.id AS dst",
                &empty,
            )
            .unwrap();
        assert_eq!(qe.rows.len(), 1);
        assert_eq!(qe.rows[0]["erid"], 3);
        assert_eq!(qe.rows[0]["eseq"], 2);
        assert_eq!(qe.rows[0]["ets"], 110);

        // TrustScope also exposes _row_id / _seq / _timestamp
        let alice_addr = encode_b64(&pk);
        let cfg = CompileConfig {
            trust_scope: Some(TrustScope {
                self_root_address: alice_addr,
                contacts_stream_id: String::new(),
                extra_contacts_streams: vec![],
                extra_trusted_streams: vec![sid_a.to_string()],
                max_hops: 2,
            }),
            ..CompileConfig::default()
        };
        let qt = store
            .execute_cypher_with_config(
                "MATCH (n:Note) WHERE n._row_id = 2 RETURN n.id AS id, n._row_id AS rid",
                &empty,
                cfg,
            )
            .unwrap();
        assert_eq!(qt.rows.len(), 1);
        assert_eq!(qt.rows[0]["rid"], 2);

        // Verified remote chunk ingestion fires CommitNotice with batch frontier and metadata
        let mut remote_author = GraphStore::open_in_memory().unwrap();
        remote_author
            .create_stream(sid_b, &pk, "stream", false)
            .unwrap();
        remote_author
            .append_node_upsert(sid_b, "b1", "Document", "Post", &json!({}), 200)
            .unwrap();
        let head = remote_author
            .seal_chunk(sid_b, &sk, None, 201)
            .unwrap()
            .unwrap();
        let chunk = remote_author.reconstruct_chunk(sid_b, 0, None).unwrap();

        store.verify_and_accept_head(&head, None).unwrap();
        store.ingest_verified_chunk(&chunk, None).unwrap();
        assert_eq!(store.commit_frontier().unwrap(), 4);

        let recorded = notices.lock().unwrap();
        assert_eq!(recorded.len(), 4);
        assert_eq!(recorded[0].touched_node_types, vec!["Note"]);
        assert_eq!(recorded[2].touched_relations, vec!["responds_to"]);
        assert_eq!(recorded[3].prev_frontier, 3);
        assert_eq!(recorded[3].new_frontier, 4);
        assert_eq!(recorded[3].touched_streams, vec![sid_b]);
        assert_eq!(recorded[3].touched_node_types, vec!["Document"]);
    }

    #[test]
    fn persona_streams_isolates_cypher_fts_and_activation_while_sharing_schemas_and_public_streams() {
        let mut store = GraphStore::open_in_memory().unwrap();
        let pk_a = [1u8; 32];
        let pk_b = [2u8; 32];
        let pk_third = [3u8; 32];
        let pk_pub = [4u8; 32];
        let pk_schema = [5u8; 32];

        store.create_stream("stream_a", &pk_a, "stream", true).unwrap();
        store.create_stream("stream_b_own", &pk_b, "stream", true).unwrap();
        store.create_stream("stream_b_inbound", &pk_third, "stream", true).unwrap();
        store.create_stream("stream_public", &pk_pub, "stream", false).unwrap();
        store.create_stream("schema_core", &pk_schema, "schema", false).unwrap();

        // Schema node visible to all personas even when persona_streams is empty
        store
            .append_node_upsert("schema_core", "node_person", "NodeType", "Person", &json!({}), 1)
            .unwrap();

        // Persona A private contact
        store
            .append_node_upsert(
                "stream_a",
                "p_a",
                "Person",
                "Alice Secret",
                &json!({"street": "123 Hidden Ave"}),
                2,
            )
            .unwrap();
        store
            .append_node_upsert("stream_a", "loc_a", "PostalAddress", "Hidden Ave", &json!({}), 3)
            .unwrap();
        store
            .append_edge_upsert("stream_a", None, "p_a", "lives_at", "loc_a", &json!({}), 4)
            .unwrap();

        // Persona B private node + inbound DM from a third party
        store
            .append_node_upsert(
                "stream_b_own",
                "p_b",
                "Person",
                "Bob Realname",
                &json!({"street": "999 Private Rd"}),
                5,
            )
            .unwrap();
        store
            .append_node_upsert(
                "stream_b_inbound",
                "dm_b",
                "Message",
                "Secret Inbound To Bob",
                &json!({"text": "Secret package arrived"}),
                6,
            )
            .unwrap();
        store
            .append_edge_upsert("stream_b_inbound", None, "p_b", "received", "dm_b", &json!({}), 7)
            .unwrap();

        // Shared public stream (only granted to Persona A at first)
        store
            .append_node_upsert("stream_public", "pub_1", "Note", "Public Article", &json!({}), 8)
            .unwrap();

        store.grant_persona_stream("persona_a", "stream_a").unwrap();
        store.grant_persona_stream("persona_a", "stream_public").unwrap();
        store.grant_persona_stream("persona_b", "stream_b_own").unwrap();
        store.grant_persona_stream("persona_b", "stream_b_inbound").unwrap();

        assert!(store.persona_has_stream("persona_a", "stream_a").unwrap());
        assert!(store.persona_has_stream("persona_a", "schema_core").unwrap());
        assert!(!store.persona_has_stream("persona_a", "stream_b_own").unwrap());
        assert!(!store.persona_has_stream("persona_a", "stream_b_inbound").unwrap());
        assert!(!store.persona_has_stream("persona_c", "stream_public").unwrap());
        assert_eq!(
            store.persona_stream_ids("persona_a").unwrap(),
            vec!["stream_a".to_string(), "stream_public".to_string()]
        );

        let empty = std::collections::HashMap::new();

        // Unscoped sees everything
        let all_res = store
            .execute_cypher("MATCH (n) RETURN n.id AS id", &empty)
            .unwrap();
        assert_eq!(all_res.rows.len(), 6);

        // Fresh empty Persona C sees ONLY static schema nodes (not even stream_public!)
        let res_c = store
            .execute_cypher_with_config(
                "MATCH (n) RETURN n.id AS id",
                &empty,
                CompileConfig {
                    persona_root: Some("persona_c".into()),
                    ..CompileConfig::default()
                },
            )
            .unwrap();
        assert_eq!(res_c.rows.len(), 1);
        assert_eq!(res_c.rows[0]["id"], "node_person");

        // Persona A sees stream_a + stream_public + schema_core, ZERO of Bob's own or Bob's inbound DMs
        let res_a = store
            .execute_cypher_with_config(
                "MATCH (n) RETURN n.id AS id ORDER BY n.id",
                &empty,
                CompileConfig {
                    persona_root: Some("persona_a".into()),
                    ..CompileConfig::default()
                },
            )
            .unwrap();
        let ids_a: Vec<String> = res_a
            .rows
            .iter()
            .filter_map(|r| r.get("id").and_then(|v| v.as_str()).map(str::to_string))
            .collect();
        assert_eq!(ids_a, vec!["loc_a", "node_person", "p_a", "pub_1"]);

        // Persona B sees stream_b_own + stream_b_inbound + schema_core, ZERO of Alice or stream_public
        let res_b = store
            .execute_cypher_with_config(
                "MATCH (n) RETURN n.id AS id ORDER BY n.id",
                &empty,
                CompileConfig {
                    persona_root: Some("persona_b".into()),
                    ..CompileConfig::default()
                },
            )
            .unwrap();
        let ids_b: Vec<String> = res_b
            .rows
            .iter()
            .filter_map(|r| r.get("id").and_then(|v| v.as_str()).map(str::to_string))
            .collect();
        assert_eq!(ids_b, vec!["dm_b", "node_person", "p_b"]);

        // Granting stream_public to Persona B makes it visible to both without duplicating storage rows
        store.grant_persona_stream("persona_b", "stream_public").unwrap();
        let res_b2 = store
            .execute_cypher_with_config(
                "MATCH (n) RETURN n.id AS id ORDER BY n.id",
                &empty,
                CompileConfig {
                    persona_root: Some("persona_b".into()),
                    ..CompileConfig::default()
                },
            )
            .unwrap();
        let ids_b2: Vec<String> = res_b2
            .rows
            .iter()
            .filter_map(|r| r.get("id").and_then(|v| v.as_str()).map(str::to_string))
            .collect();
        assert_eq!(ids_b2, vec!["dm_b", "node_person", "p_b", "pub_1"]);

        // Scoped FTS5 isolates hits by persona
        assert_eq!(store.fts_search_scoped("Secret", Some("persona_a")).unwrap(), vec!["p_a"]);
        assert_eq!(store.fts_search_scoped("Secret", Some("persona_b")).unwrap(), vec!["dm_b"]);
        assert!(store.fts_search_scoped("Secret", Some("persona_c")).unwrap().is_empty());

        // Scoped spreading activation never crosses persona_streams boundary
        let act_a_on_b = store
            .spreading_activation(
                &["p_b".to_string()],
                &ActivationConfig {
                    persona_root: Some("persona_a".into()),
                    ..ActivationConfig::default()
                },
            )
            .unwrap();
        assert!(act_a_on_b.is_empty());
        let act_b = store
            .spreading_activation(
                &["p_b".to_string()],
                &ActivationConfig {
                    persona_root: Some("persona_b".into()),
                    ..ActivationConfig::default()
                },
            )
            .unwrap();
        let act_b_ids: Vec<&str> = act_b.iter().map(|n| n.id.as_str()).collect();
        assert!(act_b_ids.contains(&"p_b") && act_b_ids.contains(&"dm_b"));
        assert!(!act_b_ids.contains(&"p_a"));
    }

    #[test]
    fn view_stream_provenance_diff_tombstone_and_isolation() {
        let sk_jeff = generate_signing_key();
        let pk_jeff = sk_jeff.verifying_key().to_bytes();
        let sk_geo = generate_signing_key();
        let pk_geo = sk_geo.verifying_key().to_bytes();
        let sk_local = generate_signing_key();
        let pk_local = sk_local.verifying_key().to_bytes();

        let mut store = GraphStore::open_in_memory().unwrap();
        // Raw source stream authored by Jeff, plus a separate geography stream asserting city_austin.
        store
            .create_stream_with_auth("jeff_raw", &pk_jeff, "stream", false, "ed25519", Some(&pk_jeff))
            .unwrap();
        store
            .create_stream("geo_stream", &pk_geo, "stream", false)
            .unwrap();
        store
            .append_node_upsert("geo_stream", "city_austin", "City", "Austin", &json!({}), 100)
            .unwrap();

        // 1:1 view stream inherits Jeff's root_id and asserter
        store
            .ensure_view_stream("view:jeff_raw", Some("jeff_raw"), &pk_local)
            .unwrap();
        let info = store.stream_info("view:jeff_raw").unwrap();
        assert_eq!(info.kind, "view");
        assert_eq!(info.pubkey, pk_jeff);
        assert_eq!(info.root_id, Some(pk_jeff));

        // Guard: view streams cannot be sealed as P2P chunks
        let stats1 = store
            .apply_view_entity_diff(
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
                        properties: json!({"address": "foo@bar.com"}),
                    },
                    DesiredNode {
                        id: "root/has_email/home".into(),
                        node_type: "EmailAddress".into(),
                        name: "".into(),
                        properties: json!({"address": "jeff@home.org"}),
                    },
                ],
                &[
                    DesiredEdge {
                        edge_id: "root:has_email:root/has_email/work".into(),
                        source_id: "root".into(),
                        relation: "has_email".into(),
                        target_id: "root/has_email/work".into(),
                        properties: json!({"_key": "work"}),
                    },
                    DesiredEdge {
                        edge_id: "root:has_email:root/has_email/home".into(),
                        source_id: "root".into(),
                        relation: "has_email".into(),
                        target_id: "root/has_email/home".into(),
                        properties: json!({"_key": "home"}),
                    },
                    DesiredEdge {
                        edge_id: "root:lives_in:city_austin".into(),
                        source_id: "root".into(),
                        relation: "lives_in".into(),
                        target_id: "city_austin".into(),
                        properties: json!({}),
                    },
                ],
                200,
            )
            .unwrap();
        assert_eq!(stats1.nodes_upserted, 3);
        assert_eq!(stats1.edges_upserted, 3);
        assert!(store.seal_chunk("view:jeff_raw", &sk_jeff, None, 201).is_err());

        // No-op diff produces zero writes
        let snap1 = store.load_view_entity_tree("view:jeff_raw", "root").unwrap();
        assert_eq!(snap1.nodes.len(), 3);
        assert_eq!(snap1.edges.len(), 3);

        let stats_noop = store
            .apply_view_entity_diff(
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
                        properties: json!({"address": "foo@bar.com"}),
                    },
                    DesiredNode {
                        id: "root/has_email/home".into(),
                        node_type: "EmailAddress".into(),
                        name: "".into(),
                        properties: json!({"address": "jeff@home.org"}),
                    },
                ],
                &[
                    DesiredEdge {
                        edge_id: "root:has_email:root/has_email/work".into(),
                        source_id: "root".into(),
                        relation: "has_email".into(),
                        target_id: "root/has_email/work".into(),
                        properties: json!({"_key": "work"}),
                    },
                    DesiredEdge {
                        edge_id: "root:has_email:root/has_email/home".into(),
                        source_id: "root".into(),
                        relation: "has_email".into(),
                        target_id: "root/has_email/home".into(),
                        properties: json!({"_key": "home"}),
                    },
                    DesiredEdge {
                        edge_id: "root:lives_in:city_austin".into(),
                        source_id: "root".into(),
                        relation: "lives_in".into(),
                        target_id: "city_austin".into(),
                        properties: json!({}),
                    },
                ],
                205,
            )
            .unwrap();
        assert_eq!(stats_noop.total_writes(), 0);

        // Update work email + remove home email + remove lives_in edge to city_austin
        let stats2 = store
            .apply_view_entity_diff(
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
                210,
            )
            .unwrap();
        assert_eq!(stats2.nodes_upserted, 1); // only work email changed
        assert_eq!(stats2.nodes_tombstoned, 1); // home email tombstoned
        assert_eq!(stats2.edges_upserted, 0);
        assert_eq!(stats2.edges_tombstoned, 2); // home email edge + lives_in edge

        // FTS5 reflects updated email and excludes tombstoned home email
        assert_eq!(store.fts_search("\"bar@bar.com\"").unwrap(), vec!["root/has_email/work"]);
        assert!(store.fts_search("\"jeff@home.org\"").unwrap().is_empty());

        // city_austin in geo_stream is completely untouched!
        assert_eq!(store.fts_search("Austin").unwrap(), vec!["city_austin"]);

        // Persona visibility sync: only personas holding all input streams get the view stream
        store.grant_persona_stream("persona_a", "jeff_raw").unwrap();
        store.grant_persona_stream("persona_b", "geo_stream").unwrap();
        let synced = store
            .sync_view_persona_grants("view:jeff_raw", &["jeff_raw"])
            .unwrap();
        assert_eq!(synced, 1);
        assert!(store.persona_has_stream("persona_a", "view:jeff_raw").unwrap());
        assert!(!store.persona_has_stream("persona_b", "view:jeff_raw").unwrap());
    }

    #[test]
    fn verify_and_accept_head_fast_paths_already_verified_heads_while_enforcing_policy() {
        use ed25519_dalek::{Signature, Signer, Verifier, VerifyingKey};
        use sha2::{Digest, Sha256};
        use std::sync::atomic::{AtomicUsize, Ordering};
        use std::sync::Arc;

        struct CountingVerifier {
            calls: Arc<AtomicUsize>,
        }

        impl HeadVerifier for CountingVerifier {
            fn verify_script_head(
                &self,
                script_hash: &[u8; 32],
                signing_bytes: &[u8],
                sig_payload: &[u8],
            ) -> Result<VerifiedScriptHead> {
                self.calls.fetch_add(1, Ordering::SeqCst);
                if sig_payload.len() != 1 + 32 + 64 + 32 + 64 || sig_payload[0] != 1 {
                    return Err(StoreError::InvalidSignature("bad proof".into()));
                }
                let rpk: [u8; 32] = sig_payload[1..33].try_into().unwrap();
                let h: [u8; 32] = Sha256::digest(rpk).into();
                if &h != script_hash {
                    return Err(StoreError::InvalidSignature("script hash mismatch".into()));
                }
                let rvk = VerifyingKey::from_bytes(&rpk).unwrap();
                let del_sig = Signature::from_bytes(sig_payload[33..97].try_into().unwrap());
                let cpk: [u8; 32] = sig_payload[97..129].try_into().unwrap();
                let child_hash: [u8; 32] = Sha256::digest(cpk).into();
                rvk.verify(&child_hash, &del_sig)
                    .map_err(|_| StoreError::InvalidSignature("bad delegation".into()))?;
                let cvk = VerifyingKey::from_bytes(&cpk).unwrap();
                let csig = Signature::from_bytes(sig_payload[129..193].try_into().unwrap());
                cvk.verify(signing_bytes, &csig)
                    .map_err(|_| StoreError::InvalidSignature("bad child sig".into()))?;
                Ok(VerifiedScriptHead {
                    trace: vec![*script_hash, child_hash],
                    signer_hash: Some(child_hash),
                })
            }
        }

        let alice_calls = Arc::new(AtomicUsize::new(0));
        let bob_calls = Arc::new(AtomicUsize::new(0));
        let alice_verifier = Arc::new(CountingVerifier {
            calls: alice_calls.clone(),
        });
        let bob_verifier = Arc::new(CountingVerifier {
            calls: bob_calls.clone(),
        });

        let root_sk = generate_signing_key();
        let root_pk = root_sk.verifying_key().to_bytes();
        let root_id: [u8; 32] = Sha256::digest(root_pk).into();
        let root_sid = hex::encode(root_id);

        let dev1_sk = generate_signing_key();
        let dev1_pk = dev1_sk.verifying_key().to_bytes();
        let dev1_hash: [u8; 32] = Sha256::digest(dev1_pk).into();
        let del1 = root_sk.sign(&dev1_hash).to_bytes();

        let sign_dev1 = |msg: &[u8]| -> Result<Vec<u8>> {
            let mut out = vec![1u8];
            out.extend_from_slice(&root_pk);
            out.extend_from_slice(&del1);
            out.extend_from_slice(&dev1_pk);
            out.extend_from_slice(&dev1_sk.sign(msg).to_bytes());
            Ok(out)
        };

        let mut alice = GraphStore::open_in_memory().unwrap();
        alice.set_head_verifier(alice_verifier);
        let feed_id = "fast_path_feed";
        alice
            .create_stream_with_auth(feed_id, &root_id, "stream", false, "script", Some(&root_id))
            .unwrap();
        alice
            .append_node_upsert(feed_id, "n1", "Post", "one", &json!({}), 10)
            .unwrap();
        let h1 = alice
            .seal_chunk_script(feed_id, None, 11, sign_dev1)
            .unwrap()
            .unwrap();
        alice
            .append_node_upsert(feed_id, "n2", "Post", "two", &json!({}), 12)
            .unwrap();
        let h2 = alice
            .seal_chunk_script(feed_id, None, 13, sign_dev1)
            .unwrap()
            .unwrap();
        let cproof_1_to_2 = alice.consistency_proof(feed_id, 1, 2).unwrap();

        let mut bob = GraphStore::open_in_memory().unwrap();
        bob.set_head_verifier(bob_verifier);
        bob.create_stream_with_auth(&root_sid, &root_id, "root", false, "script", None)
            .unwrap();
        bob.create_stream_with_auth(feed_id, &root_id, "stream", false, "script", Some(&root_id))
            .unwrap();

        // First acceptance of latest (h2) and historical (h1) heads calls HeadVerifier twice.
        bob.verify_and_accept_head(&h2, None).unwrap();
        bob.verify_and_accept_head(&h1, Some(&cproof_1_to_2)).unwrap();
        assert_eq!(bob_calls.load(Ordering::SeqCst), 2);

        // Re-submitting identical latest and historical heads hits fast path with 0 verifier calls.
        bob.verify_and_accept_head(&h2, None).unwrap();
        bob.verify_and_accept_head(&h1, Some(&cproof_1_to_2)).unwrap();
        assert_eq!(bob_calls.load(Ordering::SeqCst), 2);

        // Conflicting root_hash at already-verified tree_size still runs verifier & detects fork.
        let mut forked_h2 = h2.clone();
        forked_h2.root_hash[0] ^= 0xff;
        let msg = StreamHead::signing_bytes(
            &forked_h2.stream_id,
            forked_h2.tree_size,
            forked_h2.seq_end,
            &forked_h2.root_hash,
            forked_h2.timestamp,
        );
        forked_h2.signature = sign_dev1(&msg).unwrap();
        let fork_err = bob.verify_and_accept_head(&forked_h2, None).unwrap_err();
        assert!(matches!(fork_err, StoreError::ForkDetected { .. }));
        assert_eq!(bob_calls.load(Ordering::SeqCst), 3);

        // Revoking dev1 causes fast-pathed re-submission of h2 to fail with KeyRevoked without calling verifier.
        bob.connection()
            .execute(
                "INSERT INTO revoked_keys (root_id, child_hash, revoked_at_seq, revoked_at_root_tree_size, reason, updated_at)
                 VALUES (?1, ?2, 1, 1, 'compromised', unixepoch())",
                rusqlite::params![root_id.as_slice(), dev1_hash.as_slice()],
            )
            .unwrap();
        let rev_err = bob.verify_and_accept_head(&h2, None).unwrap_err();
        assert!(matches!(rev_err, StoreError::KeyRevoked { .. }));
        assert_eq!(bob_calls.load(Ordering::SeqCst), 3);

        // Marking root identity dead causes fast-pathed re-submission to fail with IdentityDead without calling verifier.
        bob.mark_identity_dead(&root_id, "compromised root").unwrap();
        let dead_err = bob.verify_and_accept_head(&h2, None).unwrap_err();
        assert!(matches!(dead_err, StoreError::IdentityDead { .. }));
        assert_eq!(bob_calls.load(Ordering::SeqCst), 3);
    }
}
