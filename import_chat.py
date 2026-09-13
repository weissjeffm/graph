#!/usr/bin/env python3
"""
WhatsApp Chat Exporter & Property Graph Importer
Parses WhatsApp text chat exports into a structured property graph dataset
conforming to the schema (ChatSession, Message, Person, MediaAttachment, PhoneNumber, etc.),
runs schema validation, and optionally imports into the graph database.
"""

import argparse
from datetime import datetime
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
import unicodedata

from graph_engine import GraphEngine

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
DEFAULT_CHAT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "chats", "chat_obra.txt")
DEFAULT_OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "chats", "chat_obra.json")


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier from arbitrary unicode strings."""
    norm = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
    clean = re.sub(r'[^\w\s-]', '', norm).strip().lower()
    return re.sub(r'[-\s]+', '_', clean)

# Known participants mapping for this chat
PARTICIPANT_PROFILES = {
    "Danielle Duma": {
        "id": "person_danielle_duma",
        "type": "Person",
        "name": "Danielle Duma",
        "properties": {
            "first_name": "Danielle",
            "last_name": "Duma",
            "name": "Danielle Duma",
            "role": "Owner"
        },
        "chat_role": "creator"
    },
    "You": {
        "id": "person_me",
        "type": "Person",
        "name": "Jeff Weiss",
        "properties": {
            "first_name": "Jeff",
            "last_name": "Weiss",
            "name": "Jeff Weiss",
            "role": "Owner"
        },
        "chat_role": "member"
    },
    "Andressa Bettega": {
        "id": "person_andressa_bettega",
        "type": "Person",
        "name": "Andressa Bettega",
        "properties": {
            "first_name": "Andressa",
            "last_name": "Bettega",
            "name": "Andressa Bettega",
            "role": "Architect"
        },
        "chat_role": "member"
    },
    "Sueder Venancio": {
        "id": "person_sueder_venancio",
        "type": "Person",
        "name": "Sueder Venancio",
        "properties": {
            "first_name": "Sueder",
            "last_name": "Venancio",
            "name": "Sueder Venancio",
            "role": "Contractor / Mestre de Obra"
        },
        "chat_role": "member"
    }
}


def parse_vcard(vcard_text: str) -> Dict[str, Any]:
    """Extracts FN, phone, and company/description from a VCARD string."""
    fn_match = re.search(r'FN:\s*(.*)', vcard_text)
    fn = fn_match.group(1).strip() if fn_match else "Unknown Contact"

    tel_match = re.search(r'item\d*\.TEL.*?waid=(\d+):([^\r\n]+)', vcard_text) or re.search(r'TEL;.*?waid=(\d+):([^\r\n]+)', vcard_text)
    waid = tel_match.group(1).strip() if tel_match else None
    tel_formatted = tel_match.group(2).strip() if tel_match else None

    # Determine company / person
    is_org = False
    org_match = re.search(r'X-WA-BIZ-NAME:\s*(.*)', vcard_text)
    if org_match or any(k in fn.lower() for k in ["estofados", "serralheria", "limpeza", "empresa"]):
        is_org = True

    return {
        "fn": fn,
        "waid": waid,
        "tel": tel_formatted,
        "is_org": is_org,
        "raw": vcard_text
    }


def parse_chat_file(file_path: str) -> List[Dict[str, Any]]:
    """Parses WhatsApp chat log file into structured message entries."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"Chat file not found: {file_path}")

    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    line_pattern = re.compile(r'^\[(\d{1,2}/\d{1,2}/\d{2,4}),\s+(\d{1,2}:\d{2}:\d{2}\s+[AP]M)\]\s+(.*)$')

    entries = []
    current_entry: Optional[Dict[str, Any]] = None

    for raw_line in content.splitlines():
        line = raw_line.strip("\r")
        m = line_pattern.match(line)
        if m:
            if current_entry:
                entries.append(current_entry)
            date_part = m.group(1)
            time_part = m.group(2)
            try:
                dt = datetime.strptime(f"{date_part} {time_part}", "%m/%d/%y %I:%M:%S %p")
            except ValueError:
                dt = datetime.strptime(f"{date_part} {time_part}", "%m/%d/%Y %I:%M:%S %p")
            iso_timestamp = dt.isoformat()

            rest = m.group(3)
            if rest.startswith("- "):
                current_entry = {
                    "timestamp": iso_timestamp,
                    "author": None,
                    "is_system": True,
                    "text": rest[2:].strip()
                }
            else:
                auth_match = re.match(r'^([^:]+):\s*(.*)$', rest)
                if auth_match:
                    current_entry = {
                        "timestamp": iso_timestamp,
                        "author": auth_match.group(1).strip(),
                        "is_system": False,
                        "text": auth_match.group(2)
                    }
                else:
                    current_entry = {
                        "timestamp": iso_timestamp,
                        "author": None,
                        "is_system": True,
                        "text": rest.strip()
                    }
        else:
            if current_entry:
                current_entry["text"] += "\n" + line

    if current_entry:
        entries.append(current_entry)

    return entries


def build_graph_dataset(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Transforms parsed chat entries into a valid Property Graph JSON dataset."""
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    seen_node_ids = set()

    def add_node(node_dict: Dict[str, Any]):
        nid = node_dict["id"]
        if nid not in seen_node_ids:
            nodes.append(node_dict)
            seen_node_ids.add(nid)

    def add_edge(src: str, tgt: str, rel: str, props: Optional[Dict[str, Any]] = None):
        edges.append({
            "source_id": src,
            "target_id": tgt,
            "relation": rel,
            "properties": props or {}
        })

    # 1. WhatsApp Service node
    add_node({
        "id": "service_whatsapp",
        "type": "Service",
        "name": "WhatsApp",
        "properties": {"name": "WhatsApp"}
    })

    # 2. Main ChatSession node
    chat_id = "chat_obra_casa"
    start_date = entries[0]["timestamp"][:10] if entries else "2026-08-18"
    add_node({
        "id": chat_id,
        "type": "ChatSession",
        "name": "Obra Casa Nova",
        "properties": {
            "title": "Obra Casa Nova",
            "chat_type": "group",
            "date": start_date,
            "summary": "Coordination group for house construction and renovation between Danielle Duma, Jeff Weiss, Andressa Bettega, and Sueder Venancio."
        }
    })
    add_edge(chat_id, "service_whatsapp", "hosted_by")

    # 3. Known Participants
    for auth_name, profile in PARTICIPANT_PROFILES.items():
        add_node({
            "id": profile["id"],
            "type": profile["type"],
            "name": profile["name"],
            "properties": profile["properties"]
        })
        add_edge(profile["id"], chat_id, "part_of", {"role": profile["chat_role"]})

    # Common Telecommunications Infrastructure (Brazil +55, Curitiba 41)
    cc_br_id = "cc_br"
    add_node({
        "id": cc_br_id,
        "type": "CountryCode",
        "name": "+55",
        "properties": {"code": "+55"}
    })

    area_41_id = "area_41"
    add_node({
        "id": area_41_id,
        "type": "AreaCode",
        "name": "41",
        "properties": {"code": "41"}
    })

    # 4. Process each message entry
    doc_counter = 0
    contact_counter = 0

    for idx, entry in enumerate(entries, start=1):
        msg_id = f"msg_obra_{idx:04d}"
        text = entry["text"]
        timestamp = entry["timestamp"]
        author = entry["author"]
        is_system = entry["is_system"]

        # Classify message type and extract special entities
        msg_type = "text"
        attached_docs = []
        referenced_contacts = []

        if is_system:
            msg_type = "system"
        elif "BEGIN:VCARD" in text:
            msg_type = "contact"
            vcards = re.findall(r'BEGIN:VCARD.*?END:VCARD', text, re.DOTALL)
            clean_contacts_summary = []
            for v_str in vcards:
                v_info = parse_vcard(v_str)
                contact_counter += 1
                safe_slug = slugify(v_info['fn'])[:28].strip('_')
                cid = f"contact_{safe_slug}_{contact_counter}"
                
                # Check entity type
                c_type = "Organization" if v_info["is_org"] else "Person"
                if c_type == "Organization":
                    c_props = {"name": v_info["fn"]}
                else:
                    parts = v_info["fn"].split(None, 1)
                    first = parts[0] if parts else v_info["fn"]
                    last = parts[1] if len(parts) > 1 else ""
                    c_props = {"first_name": first, "last_name": last, "name": v_info["fn"]}

                add_node({
                    "id": cid,
                    "type": c_type,
                    "name": v_info["fn"],
                    "properties": c_props
                })
                referenced_contacts.append(cid)
                clean_contacts_summary.append(f"{v_info['fn']} ({v_info['tel'] or 'no phone'})")

                # Process phone number if present
                if v_info["waid"]:
                    waid = v_info["waid"]
                    # Extract line number (strip country code 55 and area code 41)
                    if waid.startswith("5541"):
                        line_num = waid[4:]
                    elif waid.startswith("55"):
                        line_num = waid[2:]
                    else:
                        line_num = waid

                    phone_id = f"phone_{safe_slug}_{contact_counter}"
                    formatted_phone = v_info["tel"] or f"+55 41 {line_num}"
                    add_node({
                        "id": phone_id,
                        "type": "PhoneNumber",
                        "name": formatted_phone,
                        "properties": {"line_number": line_num}
                    })
                    add_edge(cc_br_id, phone_id, "part_of")
                    add_edge(area_41_id, phone_id, "part_of")
                    add_edge(cid, phone_id, "reachable_by", {"type": "mobile", "is_primary": True})

        elif "<voice message omitted>" in text:
            msg_type = "voice"
        elif "<image omitted>" in text or "<album message>" in text:
            msg_type = "image"
        elif "<video omitted>" in text:
            msg_type = "video"
        elif "<audio omitted>" in text:
            msg_type = "audio"
        elif "<document omitted>" in text:
            msg_type = "document"
            doc_matches = re.findall(r'<document omitted>\s*([^\r\n]+)', text)
            for d_filename in doc_matches:
                doc_counter += 1
                media_id = f"media_obra_doc_{doc_counter:03d}"
                clean_fn = d_filename.strip()
                mime = "application/pdf" if clean_fn.lower().endswith(".pdf") else "application/octet-stream"
                add_node({
                    "id": media_id,
                    "type": "MediaAttachment",
                    "name": clean_fn,
                    "properties": {
                        "filename": clean_fn,
                        "mime_type": mime,
                        "file_path": f"/media/documents/{clean_fn}"
                    }
                })
                attached_docs.append(media_id)

        # Message text formatting
        msg_props: Dict[str, Any] = {
            "timestamp": timestamp,
            "message_type": msg_type
        }
        if msg_type == "contact" and referenced_contacts:
            stored_text = f"📇 Contact: {', '.join(clean_contacts_summary)}"
            msg_props["text"] = stored_text
            msg_props["raw_vcard"] = text
        else:
            stored_text = text
            msg_props["text"] = stored_text

        # Truncate clean label for display
        clean_text = stored_text.replace("\n", " ").strip()
        if len(clean_text) > 40:
            msg_name = clean_text[:37] + "..."
        else:
            msg_name = clean_text or f"Message {idx}"

        add_node({
            "id": msg_id,
            "type": "Message",
            "name": msg_name,
            "properties": msg_props
        })

        # Message is part_of ChatSession
        add_edge(msg_id, chat_id, "part_of")

        # Author sent message
        if author:
            author_profile = PARTICIPANT_PROFILES.get(author)
            if author_profile:
                add_edge(author_profile["id"], msg_id, "sent")

        # Attachments are part_of message
        for doc_id in attached_docs:
            add_edge(doc_id, msg_id, "part_of")

        # Referenced contacts
        for cont_id in referenced_contacts:
            add_edge(msg_id, cont_id, "references")

    dataset = {
        "name": "Obra Casa Nova Chat History",
        "description": f"Imported WhatsApp conversation history ({len(entries)} entries) with participants, media attachments, and shared contacts.",
        "nodes": nodes,
        "edges": edges
    }
    return dataset


def main():
    parser = argparse.ArgumentParser(description="WhatsApp Chat Exporter & Property Graph Importer")
    parser.add_argument("--file", "-f", default=DEFAULT_CHAT, help="Path to raw WhatsApp chat export text file")
    parser.add_argument("--output", "-o", default=DEFAULT_OUTPUT, help="Output JSON dataset filepath")
    parser.add_argument("--db", "-d", default=DEFAULT_DB, help="Path to SQLite Property Graph database")
    parser.add_argument("--import-db", action="store_true", help="Directly import into the SQLite database after validation")
    parser.add_argument("--check-only", action="store_true", help="Only validate against schema without writing files")

    args = parser.parse_args()

    print(f"📖 Reading chat export from: {args.file}...")
    entries = parse_chat_file(args.file)
    print(f"✓ Parsed {len(entries)} raw chat entries.")

    print("🔨 Transforming entries into Property Graph nodes and edges...")
    dataset = build_graph_dataset(entries)
    nodes_count = len(dataset["nodes"])
    edges_count = len(dataset["edges"])
    print(f"✓ Generated {nodes_count} nodes and {edges_count} edges.")

    # Schema Validation
    print(f"🔍 Validating dataset against database schema at {args.db}...")
    engine = GraphEngine(args.db)
    is_valid, errors, warnings = engine.validate_dataset(dataset)

    if warnings:
        print(f"⚠️  {len(warnings)} Schema Warnings:")
        for w in warnings[:10]:
            print(f"   - {w}")
        if len(warnings) > 10:
            print(f"   ... and {len(warnings) - 10} more warnings.")

    if not is_valid:
        print(f"❌ Schema Validation FAILED with {len(errors)} errors:")
        for e in errors[:15]:
            print(f"   - {e}")
        if len(errors) > 15:
            print(f"   ... and {len(errors) - 15} more errors.")
        sys.exit(1)
    else:
        print("✓ Schema Validation PASSED: 100% compliant with registered NodeTypes and RelationTypes.")

    if args.check_only:
        print("Done (check-only mode).")
        return

    # Write formatted JSON dataset
    print(f"💾 Writing JSON dataset to: {args.output}...")
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(dataset, f, indent=2, ensure_ascii=False)
    print(f"✓ Saved {args.output} ({os.path.getsize(args.output):,} bytes).")

    # Optional DB import
    if args.import_db:
        print(f"📥 Importing dataset into SQLite graph database at {args.db}...")
        res = engine.load_json(dataset)
        print(f"✓ Successfully imported {res['nodes']} nodes and {res['edges']} edges into {args.db}!")

    engine.close()
    print("✨ Processing complete.")


if __name__ == "__main__":
    main()
