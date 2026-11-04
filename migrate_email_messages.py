#!/usr/bin/env python3
"""
Migration script: Elevate EmailMessage entities into generic Message nodes
and Topic nodes in the Property Graph (graph.db and datasets/imports/email_sample.json).

Conforms to the universal schema:
- (:Message) nodes created for all email content (text, timestamp, protocol='email').
- (:Topic) nodes created for email subjects.
- (:EmailMessage)-[:composed_of]->(:Message).
- (:EmailMessage)-[:has_topic]->(:Topic) and (:Message)-[:has_topic]->(:Topic).
- (:EmailAddress)-[:sent]->(:Message) and (:Person)-[:sent]->(:Message).
- (:EmailAddress)-[:received]->(:Message) and (:Person)-[:received]->(:Message).
- (:Message)-[:part_of]->(:EmailThread).
- (:Message)-[:replies_to]->(:Message).
"""

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from typing import Any, Dict, List, Optional, Set, Tuple

from graph_engine import GraphEngine

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
EMAIL_SAMPLE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "datasets", "imports", "email_sample.json"
)


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier from arbitrary unicode strings."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"[^\w\s-]", "", norm).strip().lower()
    slug = re.sub(r"[-\s]+", "_", clean)
    return slug or "unnamed"


def migrate_json_sample(engine: GraphEngine, sample_path: str = EMAIL_SAMPLE_PATH):
    """Updates datasets/imports/email_sample.json to include generic Message nodes and edges."""
    if not os.path.exists(sample_path):
        print(f"⚠️  Sample file {sample_path} not found, skipping JSON update.")
        return

    print(f"📄 Updating {sample_path}...")
    with open(sample_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Add stream_schema_communication_v1 to dependencies
    deps = data.get("dependencies", [])
    if "stream_schema_communication_v1" not in deps:
        deps.append("stream_schema_communication_v1")
    data["dependencies"] = deps

    nodes: List[Dict[str, Any]] = data.get("nodes", [])
    edges: List[Dict[str, Any]] = data.get("edges", [])

    existing_node_ids = {n["id"] for n in nodes}
    existing_edges_set = {
        (e["source_id"], e["target_id"], e["relation"]) for e in edges
    }

    # Map email address -> person if reachable_by exists
    addr_to_person: Dict[str, str] = {}
    for e in edges:
        if e["relation"] == "reachable_by":
            # (person)-[:reachable_by]->(email_address)
            addr_to_person[e["target_id"]] = e["source_id"]

    # Map email message id -> edges
    em_to_senders: Dict[str, List[str]] = {}
    em_to_recipients: Dict[str, List[str]] = {}
    em_to_thread: Dict[str, str] = {}
    em_to_parent: Dict[str, str] = {}

    for e in edges:
        src = e["source_id"]
        tgt = e["target_id"]
        rel = e["relation"]
        if rel == "from_sender":
            em_to_senders.setdefault(src, []).append(tgt)
        elif rel in ("to_recipient", "cc_recipient", "bcc_recipient"):
            em_to_recipients.setdefault(src, []).append(tgt)
        elif rel == "part_of" and tgt.startswith("thread_"):
            em_to_thread[src] = tgt
        elif rel == "replies_to" and src.startswith("email_msg_"):
            em_to_parent[src] = tgt

    new_nodes: List[Dict[str, Any]] = []
    new_edges: List[Dict[str, Any]] = []

    def add_node(n: Dict[str, Any]):
        if n["id"] not in existing_node_ids:
            existing_node_ids.add(n["id"])
            new_nodes.append(n)

    def add_edge(src: str, tgt: str, rel: str, props: Optional[Dict[str, Any]] = None):
        key = (src, tgt, rel)
        if key not in existing_edges_set:
            existing_edges_set.add(key)
            edge_obj = {
                "source_id": src,
                "target_id": tgt,
                "relation": rel,
            }
            if props:
                edge_obj["properties"] = props
            else:
                edge_obj["properties"] = {"stream_id": "stream_data_email_v1"}
            new_edges.append(edge_obj)

    # Process all EmailMessage nodes
    email_to_generic_msg: Dict[str, str] = {}

    for n in nodes:
        if n.get("type") != "EmailMessage":
            continue
        em_id = n["id"]
        props = n.get("properties", {})
        body_text = props.get("body_text", "")
        sent_at = props.get("sent_at", "")
        subject = props.get("subject", n.get("name", ""))

        # Derive message hash / id
        safe_hash = em_id.replace("email_msg_", "")
        generic_msg_id = f"msg_email_{safe_hash}"
        email_to_generic_msg[em_id] = generic_msg_id

        clean_body = body_text.replace("\n", " ").strip()
        fallback_text = clean_body or (subject or "").strip() or f"(Email {safe_hash})"
        msg_name = (
            (fallback_text[:37] + "...")
            if len(fallback_text) > 40
            else fallback_text
        )

        add_node(
            {
                "id": generic_msg_id,
                "type": "Message",
                "name": msg_name,
                "properties": {
                    "text": fallback_text,
                    "timestamp": sent_at,
                    "message_type": "email",
                    "protocol": "email",
                    "stream_id": "stream_data_email_v1",
                },
            }
        )

        # Subject Topic node
        subj_str = (subject or "").strip()
        if subj_str:
            top_slug = slugify(subj_str)[:32]
            top_hash = hashlib.sha256(subj_str.encode("utf-8")).hexdigest()[:8]
            topic_id = f"topic_{top_slug}_{top_hash}"
            add_node(
                {
                    "id": topic_id,
                    "type": "Topic",
                    "name": subj_str,
                    "properties": {
                        "name": subj_str,
                        "stream_id": "stream_data_email_v1",
                    },
                }
            )
            add_edge(em_id, topic_id, "has")
            add_edge(generic_msg_id, topic_id, "has")

        # Composition edge
        add_edge(em_id, generic_msg_id, "composed_of")

        # Thread edge
        thr_id = em_to_thread.get(em_id)
        if thr_id:
            add_edge(generic_msg_id, thr_id, "part_of")

        # Senders
        for s_aid in em_to_senders.get(em_id, []):
            add_edge(s_aid, generic_msg_id, "sent")
            if s_aid in addr_to_person:
                add_edge(addr_to_person[s_aid], generic_msg_id, "sent")

        # Recipients
        for r_aid in em_to_recipients.get(em_id, []):
            add_edge(r_aid, generic_msg_id, "received")
            if r_aid in addr_to_person:
                add_edge(addr_to_person[r_aid], generic_msg_id, "received")

    # Reply chains
    for em_id, parent_em_id in em_to_parent.items():
        if em_id in email_to_generic_msg and parent_em_id in email_to_generic_msg:
            add_edge(
                email_to_generic_msg[em_id],
                email_to_generic_msg[parent_em_id],
                "replies_to",
            )

    nodes.extend(new_nodes)
    edges.extend(new_edges)

    data["nodes"] = nodes
    data["edges"] = edges

    # Validate against updated schemas
    is_valid, errors, warnings = engine.validate_dataset(data)
    if not is_valid:
        print(f"❌ Validation failed on updated {sample_path} with {len(errors)} errors:")
        for err in errors[:10]:
            print("  -", err)
        raise RuntimeError("JSON dataset validation failed")

    print(
        f"✓ Validation passed! Added {len(new_nodes)} nodes and {len(new_edges)} edges to {sample_path}."
    )
    with open(sample_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print("✓ Successfully wrote updated JSON dataset.")


def migrate_database(db_path: str = DB_PATH):
    """Migrates SQLite graph.db in place."""
    print(f"\n🔄 Migrating live database: {db_path}...")
    engine = GraphEngine(db_path)
    engine.init_schema()

    # Step 1: Reload bootstrap ontology so new nodes/relations are active
    print("Reloading bootstrap ontology into graph.db...")
    engine.load_bootstrap_ontology()
    print("✓ Bootstrap ontology updated.")

    conn = engine.conn
    cursor = conn.cursor()

    # Step 2: Fetch all EmailMessage nodes
    cursor.execute("SELECT id, name, properties FROM nodes WHERE type = 'EmailMessage';")
    email_nodes = cursor.fetchall()
    print(f"Found {len(email_nodes)} EmailMessage nodes to migrate.")

    # Build lookup maps from edges table
    # Reachable by (person -> email address)
    cursor.execute("""
        SELECT source_id, target_id FROM edges
        WHERE relation = 'reachable_by' AND target_id LIKE 'email_%';
    """)
    addr_to_person: Dict[str, str] = {row[1]: row[0] for row in cursor.fetchall()}

    # Senders: (EmailMessage)-[:from_sender]->(EmailAddress)
    cursor.execute("""
        SELECT source_id, target_id FROM edges
        WHERE relation = 'from_sender';
    """)
    em_to_senders: Dict[str, List[str]] = {}
    for r in cursor.fetchall():
        em_to_senders.setdefault(r[0], []).append(r[1])

    # Recipients: (EmailMessage)-[:to_recipient|cc_recipient|bcc_recipient]->(EmailAddress)
    cursor.execute("""
        SELECT source_id, target_id FROM edges
        WHERE relation IN ('to_recipient', 'cc_recipient', 'bcc_recipient');
    """)
    em_to_recipients: Dict[str, List[str]] = {}
    for r in cursor.fetchall():
        em_to_recipients.setdefault(r[0], []).append(r[1])

    # Threads: (EmailMessage)-[:part_of]->(EmailThread)
    cursor.execute("""
        SELECT source_id, target_id FROM edges
        WHERE relation = 'part_of' AND target_id LIKE 'thread_%';
    """)
    em_to_thread: Dict[str, str] = {r[0]: r[1] for r in cursor.fetchall()}

    # Replies: (EmailMessage)-[:replies_to]->(EmailMessage)
    cursor.execute("""
        SELECT source_id, target_id FROM edges
        WHERE relation = 'replies_to' AND source_id LIKE 'email_msg_%';
    """)
    em_to_parent: Dict[str, str] = {r[0]: r[1] for r in cursor.fetchall()}

    # Existing node IDs
    cursor.execute("SELECT id FROM nodes;")
    existing_node_ids = {r[0] for r in cursor.fetchall()}

    # Existing edges
    cursor.execute("SELECT source_id, target_id, relation FROM edges;")
    existing_edges = {(r[0], r[1], r[2]) for r in cursor.fetchall()}

    nodes_to_insert: List[Tuple[str, str, str, str]] = []
    edges_to_insert: List[Tuple[str, str, str, str]] = []
    email_to_generic_msg: Dict[str, str] = {}

    def queue_node(nid: str, ntype: str, nname: str, props: Dict[str, Any]):
        if nid not in existing_node_ids:
            existing_node_ids.add(nid)
            nodes_to_insert.append((nid, ntype, nname, json.dumps(props)))

    def queue_edge(src: str, tgt: str, rel: str, props: Optional[Dict[str, Any]] = None):
        key = (src, tgt, rel)
        if key not in existing_edges:
            existing_edges.add(key)
            edge_props = props or {"stream_id": "stream_data_email_v1"}
            edges_to_insert.append((src, tgt, rel, json.dumps(edge_props)))

    for r in email_nodes:
        em_id = r["id"]
        em_name = r["name"]
        props = json.loads(r["properties"] or "{}")
        body_text = props.get("body_text", "")
        sent_at = props.get("sent_at", "")
        subject = props.get("subject", em_name)

        safe_hash = em_id.replace("email_msg_", "")
        generic_msg_id = f"msg_email_{safe_hash}"
        email_to_generic_msg[em_id] = generic_msg_id

        clean_body = body_text.replace("\n", " ").strip()
        fallback_text = clean_body or (subject or "").strip() or f"(Email {safe_hash})"
        msg_name = (
            (fallback_text[:37] + "...")
            if len(fallback_text) > 40
            else fallback_text
        )

        queue_node(
            generic_msg_id,
            "Message",
            msg_name,
            {
                "text": fallback_text,
                "timestamp": sent_at,
                "message_type": "email",
                "protocol": "email",
                "stream_id": "stream_data_email_v1",
            },
        )

        # Subject Topic node
        subj_str = (subject or "").strip()
        if subj_str:
            top_slug = slugify(subj_str)[:32]
            top_hash = hashlib.sha256(subj_str.encode("utf-8")).hexdigest()[:8]
            topic_id = f"topic_{top_slug}_{top_hash}"
            queue_node(
                topic_id,
                "Topic",
                subj_str,
                {"name": subj_str, "stream_id": "stream_data_email_v1"},
            )
            queue_edge(em_id, topic_id, "has")
            queue_edge(generic_msg_id, topic_id, "has")

        # Composition
        queue_edge(em_id, generic_msg_id, "composed_of")

        # Thread
        thr_id = em_to_thread.get(em_id)
        if thr_id:
            queue_edge(generic_msg_id, thr_id, "part_of")

        # Senders
        for s_aid in em_to_senders.get(em_id, []):
            queue_edge(s_aid, generic_msg_id, "sent")
            if s_aid in addr_to_person:
                queue_edge(addr_to_person[s_aid], generic_msg_id, "sent")

        # Recipients
        for r_aid in em_to_recipients.get(em_id, []):
            queue_edge(r_aid, generic_msg_id, "received")
            if r_aid in addr_to_person:
                queue_edge(addr_to_person[r_aid], generic_msg_id, "received")

    # Reply chains
    for em_id, parent_em_id in em_to_parent.items():
        if em_id in email_to_generic_msg and parent_em_id in email_to_generic_msg:
            queue_edge(
                email_to_generic_msg[em_id],
                email_to_generic_msg[parent_em_id],
                "replies_to",
            )

    print(f"Inserting {len(nodes_to_insert)} new nodes and {len(edges_to_insert)} new edges...")

    # Insert in transaction
    cursor.executemany(
        """
        INSERT INTO nodes (id, type, name, properties, created_at, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);
        """,
        nodes_to_insert,
    )

    cursor.executemany(
        """
        INSERT INTO edges (source_id, target_id, relation, properties, created_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP);
        """,
        edges_to_insert,
    )

    conn.commit()
    print("✓ Database migration committed successfully!")

    # Now update JSON sample dataset as well
    migrate_json_sample(engine)

    engine.close()


def main():
    migrate_database()


if __name__ == "__main__":
    main()
