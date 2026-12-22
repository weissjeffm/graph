#!/usr/bin/env python3
"""
Maildir & RFC 822 Email Exporter & Property Graph Importer
Parses email messages from Maildir folders or .eml files into structured property graph datasets
conforming to the schema (EmailMessage, EmailAddress, EmailThread, Mailbox, DomainName, Person),
validates against the database schema, and imports into the SQLite graph database.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from typing import Any, Dict, List, Optional, Set, Tuple

from graph_engine import GraphEngine

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
DEFAULT_OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "imports", "email_sample.json")
STREAM_ID = "stream_data_email_v1"

# Known person mappings for address reconciliation
KNOWN_PERSON_MAP = {
    "jeff weiss": "person_me",
    "danielle duma": "person_danielle_duma",
    "danielle duma weiss": "person_danielle_duma",
    "serena weiss": "person_serena",
    "gustavo weiss": "person_leo",
    "andressa bettega": "person_andressa_bettega",
    "sueder venancio": "person_sueder_venancio",
    "coach dave": "person_coach_dave",
    "maya lin": "person_maya",
}

KNOWN_EMAIL_MAP = {
    "jeff@": "person_me",
    "jweiss@": "person_me",
    "me@jweiss.com": "person_me",
    "danielle": "person_danielle_duma",
}


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier from arbitrary unicode strings."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"[^\w\s-]", "", norm).strip().lower()
    slug = re.sub(r"[-\s]+", "_", clean)
    return slug or "unnamed"


def normalize_thread_subject(subject: str) -> str:
    """Strips reply and forward prefixes to cluster messages into threads."""
    s = subject.strip()
    while True:
        cleaned = re.sub(r"^(re|fwd|fw|res|enc):\s*", "", s, flags=re.IGNORECASE)
        if cleaned == s:
            break
        s = cleaned
    return s.strip() or "General Discussion"


def parse_email_file(file_path: str, mailbox_name: str = "INBOX") -> Optional[Dict[str, Any]]:
    """Parses a single RFC 822 email file into a structured dictionary."""
    try:
        with open(file_path, "rb") as fp:
            msg = BytesParser(policy=policy.default).parse(fp)
    except Exception as e:
        print(f"⚠️  Could not parse {file_path}: {e}", file=sys.stderr)
        return None

    # Flags from Maildir filename suffix (e.g. :2,S or :2,RS)
    filename = os.path.basename(file_path)
    flags = filename.split(":2,")[1] if ":2," in filename else ""
    is_read = "S" in flags
    is_starred = "F" in flags

    # Subject
    subject = str(msg["subject"] or "").strip() or "(No Subject)"
    thread_subject = normalize_thread_subject(subject)

    # Date / Sent Time
    sent_at_iso = None
    try:
        date_hdr = msg["date"]
        if date_hdr and hasattr(date_hdr, "datetime"):
            dt = date_hdr.datetime
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            sent_at_iso = dt.isoformat()
    except Exception:
        pass

    if not sent_at_iso:
        # Fallback to file mtime
        mtime = os.path.getmtime(file_path)
        sent_at_iso = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()

    # Message IDs
    msg_id = str(msg["message-id"] or "").strip("<> ").strip()
    if not msg_id:
        hash_seed = f"{subject}_{sent_at_iso}_{filename}"
        msg_id = hashlib.sha256(hash_seed.encode("utf-8")).hexdigest()[:24]

    in_reply_to = str(msg["in-reply-to"] or "").strip("<> ").strip() or None

    # Addresses helper
    def extract_addrs(header_name: str) -> List[Dict[str, str]]:
        res = []
        hdr = msg[header_name]
        if hdr and hasattr(hdr, "addresses"):
            for a in hdr.addresses:
                addr = str(a.addr_spec or "").lower().strip()
                if addr and "@" in addr:
                    res.append(
                        {
                            "address": addr,
                            "display_name": str(a.display_name or "").strip(),
                            "username": str(a.username or addr.split("@")[0]).strip(),
                            "domain": str(a.domain or addr.split("@")[1]).lower().strip(),
                        }
                    )
        return res

    senders = extract_addrs("from")
    to_recipients = extract_addrs("to")
    cc_recipients = extract_addrs("cc")
    bcc_recipients = extract_addrs("bcc")

    # Body text preview (first 400 characters)
    body_text = ""
    try:
        body_part = msg.get_body(preferencelist=("plain", "html"))
        if body_part:
            content = body_part.get_content()
            if isinstance(content, str):
                # Clean whitespace
                clean_body = re.sub(r"\s+", " ", content).strip()
                body_text = clean_body[:400]
    except Exception:
        body_text = ""

    return {
        "file_path": file_path,
        "mailbox": mailbox_name,
        "message_id": msg_id,
        "in_reply_to": in_reply_to,
        "subject": subject,
        "thread_subject": thread_subject,
        "sent_at": sent_at_iso,
        "is_read": is_read,
        "is_starred": is_starred,
        "body_text": body_text,
        "senders": senders,
        "to_recipients": to_recipients,
        "cc_recipients": cc_recipients,
        "bcc_recipients": bcc_recipients,
    }


def find_maildir_messages(
    base_path: str, limit: Optional[int] = None, most_recent: bool = True
) -> List[Tuple[str, str]]:
    """Discovers message files in a Maildir or directory tree, optionally sorted by newest first."""
    base_path = os.path.expanduser(base_path)

    # Check if single file
    if os.path.isfile(base_path):
        return [(base_path, "Inbox")]

    raw_items: List[Tuple[float, str, str]] = []

    # Scan for Maildir subdirectories (cur, new)
    for root, dirs, files in os.walk(base_path):
        folder_name = os.path.basename(os.path.normpath(root))
        if folder_name in ("cur", "new"):
            parent_folder = os.path.basename(os.path.dirname(os.path.normpath(root)))
            mailbox_name = parent_folder.lstrip(".") if parent_folder else "INBOX"
            for f in files:
                if not f.startswith("."):
                    fp = os.path.join(root, f)
                    try:
                        mt = os.path.getmtime(fp) if most_recent else 0.0
                    except OSError:
                        mt = 0.0
                    raw_items.append((mt, fp, mailbox_name))
        elif not any(sub in dirs for sub in ("cur", "new")):
            for f in files:
                if not f.startswith(".") and not f.endswith((".json", ".sqlite", ".db", ".txt")):
                    fp = os.path.join(root, f)
                    try:
                        mt = os.path.getmtime(fp) if most_recent else 0.0
                    except OSError:
                        mt = 0.0
                    raw_items.append((mt, fp, folder_name or "INBOX"))

    if most_recent:
        raw_items.sort(key=lambda x: x[0], reverse=True)

    if limit and limit > 0:
        raw_items = raw_items[:limit]

    return [(fp, mbox) for _, fp, mbox in raw_items]


def build_email_graph(messages: List[Dict[str, Any]], limit: Optional[int] = None) -> Dict[str, Any]:
    """Builds Property Graph nodes and edges conforming to Email and Internet schemas."""
    if limit is not None and limit > 0:
        messages = messages[:limit]

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    seen_nodes: Set[str] = set()
    seen_edges: Set[Tuple[str, str, str]] = set()

    # Map message_id to node_id for replies_to resolution
    msg_id_map: Dict[str, str] = {}

    def add_node(n: Dict[str, Any]):
        nid = n["id"]
        if nid not in seen_nodes:
            seen_nodes.add(nid)
            n.setdefault("properties", {})
            n["properties"]["stream_id"] = STREAM_ID
            nodes.append(n)

    def add_edge(src: str, tgt: str, rel: str, props: Optional[Dict[str, Any]] = None):
        key = (src, tgt, rel)
        if key not in seen_edges:
            seen_edges.add(key)
            edge_props = props.copy() if props else {}
            edge_props["stream_id"] = STREAM_ID
            edges.append({"source_id": src, "target_id": tgt, "relation": rel, "properties": edge_props})

    addr_to_person_map: Dict[str, str] = {}

    def process_address(addr_info: Dict[str, str]) -> str:
        addr = addr_info["address"].lower().strip()
        aid = f"email_{slugify(addr)}"
        dname = addr_info.get("display_name") or addr.split("@")[0]
        username = addr_info.get("username") or addr.split("@")[0]
        domain = addr_info.get("domain") or addr.split("@")[1]

        add_node(
            {
                "id": aid,
                "type": "EmailAddress",
                "name": addr,
                "properties": {"address": addr, "local_part": username, "display_name": dname},
            }
        )

        # Domain Name
        dom_id = f"domain_{slugify(domain)}"
        add_node(
            {
                "id": dom_id,
                "type": "DomainName",
                "name": domain,
                "properties": {"name": domain, "is_subdomain": domain.count(".") > 1},
            }
        )
        add_edge(aid, dom_id, "part_of")

        # Check Person match
        person_id = None
        if dname:
            person_id = KNOWN_PERSON_MAP.get(dname.lower().strip())
        if not person_id:
            for k, pid in KNOWN_EMAIL_MAP.items():
                if k in addr:
                    person_id = pid
                    break

        if person_id:
            addr_to_person_map[aid] = person_id
            parts = dname.split(None, 1)
            first = parts[0] if parts else dname
            last = parts[1] if len(parts) > 1 else ""
            add_node(
                {
                    "id": person_id,
                    "type": "Person",
                    "name": dname,
                    "properties": {"name": dname, "first_name": first, "last_name": last},
                }
            )
            add_edge(person_id, aid, "reachable_by")

        return aid

    generic_msg_id_map: Dict[str, str] = {}

    # 1. First pass: Register all messages
    for msg in messages:
        m_id = msg["message_id"]
        safe_hash = hashlib.sha256(m_id.encode("utf-8")).hexdigest()[:12]
        node_id = f"email_msg_{safe_hash}"
        generic_msg_id = f"msg_email_{safe_hash}"
        msg_id_map[m_id] = node_id
        generic_msg_id_map[m_id] = generic_msg_id

        # Mailbox
        mbox_name = msg["mailbox"]
        mbox_id = f"mailbox_{slugify(mbox_name)}"
        add_node({"id": mbox_id, "type": "Mailbox", "name": mbox_name, "properties": {"name": mbox_name}})

        # Thread
        thr_subject = msg["thread_subject"]
        thr_id = f"thread_{slugify(thr_subject)[:28]}_{hashlib.sha256(thr_subject.encode('utf-8')).hexdigest()[:8]}"
        add_node(
            {
                "id": thr_id,
                "type": "EmailThread",
                "name": thr_subject,
                "properties": {"subject": thr_subject, "last_activity": msg["sent_at"]},
            }
        )

        # Generic Message node
        body_content = msg.get("body_text", "")
        clean_body = body_content.replace("\n", " ").strip()
        fallback_text = clean_body or (msg.get("subject") or "").strip() or f"(Email {safe_hash})"
        msg_name = (fallback_text[:37] + "...") if len(fallback_text) > 40 else fallback_text
        add_node(
            {
                "id": generic_msg_id,
                "type": "Message",
                "name": msg_name,
                "properties": {
                    "text": fallback_text,
                    "timestamp": msg["sent_at"],
                    "message_type": "email",
                    "protocol": "email",
                },
            }
        )

        # EmailMessage node (holds email-specific attributes)
        add_node(
            {
                "id": node_id,
                "type": "EmailMessage",
                "name": msg["subject"],
                "properties": {
                    "subject": msg["subject"],
                    "sent_at": msg["sent_at"],
                    "message_id": m_id,
                    "in_reply_to": msg.get("in_reply_to"),
                    "is_read": msg["is_read"],
                    "is_starred": msg["is_starred"],
                    "body_text": body_content,
                },
            }
        )

        # Composition & Thread connections
        add_edge(node_id, generic_msg_id, "composed_of")
        add_edge(node_id, mbox_id, "in_mailbox")
        add_edge(node_id, thr_id, "part_of")
        add_edge(generic_msg_id, thr_id, "part_of")

        # Subject Topic node
        subj = (msg.get("subject") or "").strip()
        if subj:
            top_slug = slugify(subj)[:32]
            top_hash = hashlib.sha256(subj.encode("utf-8")).hexdigest()[:8]
            topic_id = f"topic_{top_slug}_{top_hash}"
            add_node(
                {
                    "id": topic_id,
                    "type": "Topic",
                    "name": subj,
                    "properties": {"name": subj},
                }
            )
            add_edge(node_id, topic_id, "has")
            add_edge(generic_msg_id, topic_id, "has")

        # Senders
        for s in msg.get("senders", []):
            s_aid = process_address(s)
            add_edge(node_id, s_aid, "from_sender")
            add_edge(s_aid, generic_msg_id, "sent")
            if s_aid in addr_to_person_map:
                add_edge(addr_to_person_map[s_aid], generic_msg_id, "sent")

        # Recipients
        for t in msg.get("to_recipients", []):
            t_aid = process_address(t)
            add_edge(node_id, t_aid, "to_recipient")
            add_edge(t_aid, generic_msg_id, "received")
            if t_aid in addr_to_person_map:
                add_edge(addr_to_person_map[t_aid], generic_msg_id, "received")

        for c in msg.get("cc_recipients", []):
            c_aid = process_address(c)
            add_edge(node_id, c_aid, "cc_recipient")
            add_edge(c_aid, generic_msg_id, "received")
            if c_aid in addr_to_person_map:
                add_edge(addr_to_person_map[c_aid], generic_msg_id, "received")

        for b in msg.get("bcc_recipients", []):
            b_aid = process_address(b)
            add_edge(node_id, b_aid, "bcc_recipient")
            add_edge(b_aid, generic_msg_id, "received")
            if b_aid in addr_to_person_map:
                add_edge(addr_to_person_map[b_aid], generic_msg_id, "received")

    # 2. Second pass: link replies_to
    for msg in messages:
        parent_mid = msg.get("in_reply_to")
        if parent_mid and parent_mid in msg_id_map:
            curr_nid = msg_id_map[msg["message_id"]]
            parent_nid = msg_id_map[parent_mid]
            add_edge(curr_nid, parent_nid, "replies_to")

            curr_gid = generic_msg_id_map[msg["message_id"]]
            parent_gid = generic_msg_id_map[parent_mid]
            add_edge(curr_gid, parent_gid, "replies_to")

    dataset = {
        "name": "Personal & Professional Emails",
        "description": f"Imported email messages ({len(messages)} items) with sender/recipient connections, mailboxes, threads, and domains.",
        "stream_id": STREAM_ID,
        "dependencies": ["stream_schema_email_v1", "stream_schema_communication_v1"],
        "nodes": nodes,
        "edges": edges,
    }
    return dataset


def _load_email_sync_state(state_file: str) -> Dict[str, Any]:
    if os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("seen"), dict):
                    return data
        except Exception:
            pass
    return {"seen": {}, "last_sync": None}


def _save_email_sync_state(state_file: str, state: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(state_file)), exist_ok=True)
    tmp_path = f"{state_file}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp_path, state_file)


def sync_maildir_incremental(
    mail_dir: str,
    db_path: str = DEFAULT_DB,
    state_file: Optional[str] = None,
    batch_size: int = 100,
    since_ts: Optional[float] = None,
    initial_limit: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Incrementally discovers new or modified Maildir/RFC822 files since the last sync,
    transforms them into Property Graph datasets, validates, and upserts into graph.db.
    """
    mail_dir = os.path.expanduser(mail_dir)
    if state_file is None:
        state_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "email_sync_state.json")

    state = _load_email_sync_state(state_file)
    seen: Dict[str, float] = state["seen"]
    is_first_run = not os.path.exists(state_file)

    if not os.path.exists(mail_dir):
        return {"discovered": 0, "parsed": 0, "nodes": 0, "edges": 0, "errors": [f"Path not found: {mail_dir}"]}

    pending: List[Tuple[float, str, str, str]] = []
    for root, dirs, files in os.walk(mail_dir):
        folder_name = os.path.basename(os.path.normpath(root))
        if folder_name in ("cur", "new"):
            parent_folder = os.path.basename(os.path.dirname(os.path.normpath(root)))
            mailbox_name = parent_folder.lstrip(".") if parent_folder else "INBOX"
            for f in files:
                if f.startswith("."):
                    continue
                fp = os.path.join(root, f)
                try:
                    mt = os.path.getmtime(fp)
                except OSError:
                    continue
                if since_ts is not None and mt < since_ts:
                    continue
                rel = os.path.relpath(fp, mail_dir)
                prev_mt = seen.get(rel)
                if prev_mt is None or abs(mt - prev_mt) > 1e-6:
                    pending.append((mt, fp, rel, mailbox_name))
        elif not any(sub in dirs for sub in ("cur", "new")):
            for f in files:
                if f.startswith(".") or f.endswith((".json", ".sqlite", ".db", ".txt")):
                    continue
                fp = os.path.join(root, f)
                try:
                    mt = os.path.getmtime(fp)
                except OSError:
                    continue
                if since_ts is not None and mt < since_ts:
                    continue
                rel = os.path.relpath(fp, mail_dir)
                prev_mt = seen.get(rel)
                if prev_mt is None or abs(mt - prev_mt) > 1e-6:
                    pending.append((mt, fp, rel, folder_name or "INBOX"))

    pending.sort(key=lambda x: x[0], reverse=True)
    if is_first_run and initial_limit and initial_limit > 0:
        pending = pending[:initial_limit]

    stats: Dict[str, Any] = {
        "discovered": len(pending),
        "parsed": 0,
        "nodes": 0,
        "edges": 0,
        "errors": [],
    }

    if not pending:
        state["last_sync"] = datetime.now(timezone.utc).isoformat()
        _save_email_sync_state(state_file, state)
        return stats

    engine = GraphEngine(db_path)
    try:
        for i in range(0, len(pending), batch_size):
            chunk = pending[i : i + batch_size]
            parsed_msgs: List[Dict[str, Any]] = []
            chunk_rels: List[Tuple[str, float]] = []
            for mt, fp, rel, mbox in chunk:
                p = parse_email_file(fp, mailbox_name=mbox)
                if p:
                    parsed_msgs.append(p)
                chunk_rels.append((rel, mt))

            stats["parsed"] += len(parsed_msgs)
            if parsed_msgs:
                dataset = build_email_graph(parsed_msgs)
                is_valid, errors, _warnings = engine.validate_dataset(dataset)
                if not is_valid:
                    stats["errors"].extend(errors[:10])
                    continue
                res = engine.load_json(dataset, prune=False)
                stats["nodes"] += res.get("nodes", 0)
                stats["edges"] += res.get("edges", 0)

            for rel, mt in chunk_rels:
                seen[rel] = mt
            state["last_sync"] = datetime.now(timezone.utc).isoformat()
            _save_email_sync_state(state_file, state)
    finally:
        engine.close()

    return stats


def main():
    parser = argparse.ArgumentParser(description="Maildir / RFC 822 Email Exporter & Property Graph Importer")
    parser.add_argument("--dir", "-d", help="Path to Maildir folder or base mail directory")
    parser.add_argument("--file", "-f", help="Path to a single .eml file")
    parser.add_argument("--output", "-o", default=DEFAULT_OUTPUT, help="Output JSON dataset filepath")
    parser.add_argument("--db", default=DEFAULT_DB, help="Path to SQLite Property Graph database")
    parser.add_argument(
        "--import-db", action="store_true", help="Directly import into SQLite database after validation"
    )
    parser.add_argument("--check-only", action="store_true", help="Only validate against schema without writing files")
    parser.add_argument("--limit", "-l", type=int, default=50, help="Maximum number of emails to parse")

    args = parser.parse_args()

    default_mail = (
        os.path.expanduser("~/Maildir")
        if os.path.exists(os.path.expanduser("~/Maildir"))
        else os.path.expanduser("~/Mail")
    )
    target_path = args.dir or args.file or default_mail
    if not os.path.exists(target_path):
        print(f"Error: Path not found: {target_path}", file=sys.stderr)
        sys.exit(1)

    print(f"🔍 Discovering email messages in: {target_path} (limit={args.limit})...")
    file_tuples = find_maildir_messages(target_path, limit=args.limit)
    print(f"✓ Found {len(file_tuples)} message files.")

    parsed_msgs = []
    for fpath, mbox in file_tuples:
        p = parse_email_file(fpath, mailbox_name=mbox)
        if p:
            parsed_msgs.append(p)

    print(f"✓ Successfully parsed {len(parsed_msgs)} messages.")

    print("🔨 Transforming into Property Graph nodes and edges...")
    dataset = build_email_graph(parsed_msgs)
    print(f"✓ Generated {len(dataset['nodes'])} nodes and {len(dataset['edges'])} edges.")

    print(f"🔍 Validating dataset against database schema at {args.db}...")
    engine = GraphEngine(args.db)
    is_valid, errors, warnings = engine.validate_dataset(dataset)

    if warnings:
        print(f"⚠️  {len(warnings)} Schema Warnings:")
        for w in warnings[:10]:
            print(f"   - {w}")
        if len(warnings) > 10:
            print(f"   ... and {len(warnings) - 10} more.")

    if not is_valid:
        print(f"❌ Schema Validation FAILED with {len(errors)} errors:", file=sys.stderr)
        for e in errors[:15]:
            print(f"   - {e}", file=sys.stderr)
        if len(errors) > 15:
            print(f"   ... and {len(errors) - 15} more.", file=sys.stderr)
        sys.exit(1)
    else:
        print("✓ Schema Validation PASSED: 100% compliant with registered NodeTypes and RelationTypes.")

    if args.check_only:
        print("Done (check-only mode).")
        return

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    print(f"💾 Writing JSON dataset to: {args.output}...")
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(dataset, f, indent=2, ensure_ascii=False)
    print(f"✓ Saved {args.output} ({os.path.getsize(args.output):,} bytes).")

    if args.import_db:
        print(f"📥 Importing dataset into SQLite graph database at {args.db}...")
        res = engine.load_json(dataset)
        print(f"✓ Successfully imported {res['nodes']} nodes and {res['edges']} edges into {args.db}!")

    engine.close()
    print("✨ Email import processing complete.")


if __name__ == "__main__":
    main()
