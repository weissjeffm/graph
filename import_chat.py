#!/usr/bin/env python3
"""
WhatsApp Chat Exporter & Property Graph Importer
Parses WhatsApp text chat exports into a structured property graph dataset
conforming to the schema (ChatSession, Message, WhatsAppAddress, PhoneNumber, MediaAttachment, etc.),
runs schema validation, and optionally imports into the graph database.
"""

import argparse
import glob
import json
import os
import re
import sys
import unicodedata
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from graph_engine import GraphEngine

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
DEFAULT_CHAT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "chats")
STREAM_ID = "stream_data_communication_v1"

# Known participant mappings to resolve reachable_by links to existing person entities
KNOWN_PERSON_MAP = {
    "you": "person_me",
    "me": "person_me",
    "jeff weiss": "person_me",
    "jeff duma weiss": "person_me",
    "danielle duma": "person_danielle_duma",
    "danielle duma weiss": "person_danielle_duma",
    "dani duma": "person_danielle_duma",
    "serena weiss": "person_serena",
    "gustavo weiss": "person_leo",
    "gus weiss": "person_leo",
    "andressa bettega": "person_andressa_bettega",
    "sueder venancio": "person_sueder_venancio",
    "coach dave": "person_coach_dave",
    "maya lin": "person_maya",
}


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier from arbitrary unicode strings."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
    clean = re.sub(r'[^\w\s-]', '', norm).strip().lower()
    slug = re.sub(r'[-\s]+', '_', clean)
    return slug or "unnamed"


ORG_KEYWORDS = {
    "automacao", "estofados", "serralheria", "limpeza", "empresa", "imobiliaria",
    "consultorio", "oficina", "pizzaria", "restaurante", "marmoraria", "vidracaria",
    "farmacia", "hospital", "escola", "colegio", "hotel", "loja", "auto eletrica",
    "posto", "portaria", "academia", "mercado", "supermercado", "condominio",
    "distribuidora", "material de construcao", "seguros", "pintura", "eletrica",
    "construcao", "piscinas", "tec", "decorhaus", "engenharia", "arquitetura",
    "marcenaria", "moveis", "planejados", "higienizacao", "impermeabilizacao",
    "corretora", "assistencia", "advocacia", "contabilidade", "clinica"
}

CORP_SUFFIXES = {"ltda", "sa", "s/a", "me", "epp", "eireli", "inc", "llc", "corp", "cnpj"}
ROLE_KEYWORDS = {"sindico", "sindica", "dr", "dra", "doutor", "doutora", "prof", "professor", "professora", "coach"}
NON_PERSON_PREFIXES = {
    "banheira", "piscina", "reforma", "iluminacao", "paisagismo", "seguro",
    "laudo", "parecer", "residencia", "condominio", "ar", "portaria", "vidro",
    "vidros", "escola", "colegio", "hospital", "clinica", "consultorio",
    "fase", "mobitec", "vicentin", "qualita", "decorhaus"
}


def normalize_token(text: str) -> str:
    """ASCII folding and lowercase for entity matching."""
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return norm.lower().strip()


def has_org_keywords(text: str) -> bool:
    """Returns True if the text contains business/corporate vocabulary."""
    norm = normalize_token(text)
    words = re.findall(r"\b\w+\b", norm)
    for w in words:
        if w in ORG_KEYWORDS or w in CORP_SUFFIXES:
            return True
    return any(k in norm for k in ["auto eletrica", "material de construcao", "higieniza"])


def parse_vcard(vcard_text: str) -> Dict[str, Any]:
    """
    Extracts structured contact details, classification (Person vs Organization),
    and decomposed role/company relationships from a VCARD block.
    """
    fn_match = re.search(r"FN:\s*(.*)", vcard_text)
    fn = fn_match.group(1).strip() if fn_match else "Unknown Contact"

    tel_match = re.search(r"item\d*\.TEL.*?waid=(\d+):([^\r\n]+)", vcard_text) or re.search(r"TEL;.*?waid=(\d+):([^\r\n]+)", vcard_text)
    waid = tel_match.group(1).strip() if tel_match else None
    tel_formatted = tel_match.group(2).strip() if tel_match else None

    biz_match = re.search(r"(?:item\d*\.)?X-WA-BIZ-NAME:\s*([^\r\n]+)", vcard_text)
    org_hdr_match = re.search(r"(?:item\d*\.)?ORG:\s*([^\r\n;]+)", vcard_text)
    explicit_org = (biz_match.group(1).strip() if biz_match else None) or (org_hdr_match.group(1).strip() if org_hdr_match else None)

    person_name = None
    org_name = None
    role = None

    if explicit_org and normalize_token(explicit_org) == normalize_token(fn):
        org_name = fn
    elif explicit_org and normalize_token(explicit_org) != normalize_token(fn):
        org_name = explicit_org
        person_name = fn
    else:
        first_tok = normalize_token(fn.split()[0]) if fn.split() else ""
        if first_tok in NON_PERSON_PREFIXES:
            org_name = fn
        else:
            found_delim = False
            for sep in [" - ", " / ", " @ ", " | ", ": "]:
                if sep in fn:
                    p1, p2 = [p.strip() for p in fn.split(sep, 1)]
                    norm1, norm2 = normalize_token(p1), normalize_token(p2)
                    if any(r in norm1.split() for r in ROLE_KEYWORDS):
                        person_name, role = p2, p1
                    elif any(r in norm2.split() for r in ROLE_KEYWORDS):
                        person_name, role = p1, p2
                    elif has_org_keywords(p2) and not has_org_keywords(p1):
                        person_name, org_name = p1, p2
                    elif has_org_keywords(p1) and not has_org_keywords(p2):
                        person_name, org_name = p2, p1
                    else:
                        person_name, org_name = p1, p2
                    found_delim = True
                    break

            if not found_delim:
                words = fn.split()
                if len(words) >= 2:
                    first_w = words[0]
                    rest = " ".join(words[1:])
                    if has_org_keywords(rest) and not has_org_keywords(first_w) and normalize_token(first_w) not in NON_PERSON_PREFIXES:
                        person_name, org_name = first_w, rest

                if not person_name and not org_name:
                    if has_org_keywords(fn):
                        org_name = fn
                    else:
                        person_name = fn

    # Derive first_name and last_name for Person
    first_name, last_name = None, None
    if person_name:
        clean_p = re.sub(r"^(?:dr\.|dra\.|prof\.|professora|doutor|doutora|sr\.|sra\.)\s+", "", person_name, flags=re.IGNORECASE).strip()
        parts = clean_p.split(None, 1)
        first_name = parts[0] if parts else clean_p
        last_name = parts[1] if len(parts) > 1 else ""

    return {
        "fn": fn,
        "waid": waid,
        "tel": tel_formatted,
        "person_name": person_name,
        "first_name": first_name,
        "last_name": last_name,
        "org_name": org_name,
        "role": role,
        "is_org": (org_name is not None and person_name is None),
        "raw": vcard_text,
    }


def parse_chat_file(file_path: str) -> List[Dict[str, Any]]:
    """Parses WhatsApp chat log file into structured message entries."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"Chat file not found: {file_path}")

    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    line_pattern = re.compile(r'^\[?(\d{1,2}/\d{1,2}/\d{2,4}),\s+(\d{1,2}:\d{2}(?::\d{2})?\s*[AP]?M?)\]?\s*(?:-\s*)?(.*)$')

    entries = []
    current_entry: Optional[Dict[str, Any]] = None

    for raw_line in content.splitlines():
        line = raw_line.strip("\r")
        m = line_pattern.match(line)
        if m:
            if current_entry:
                entries.append(current_entry)
            date_part = m.group(1)
            time_part = m.group(2).strip()
            
            # Try parsing various time/date representations
            dt = None
            for fmt in (
                "%m/%d/%y %I:%M:%S %p",
                "%m/%d/%Y %I:%M:%S %p",
                "%d/%m/%y %I:%M:%S %p",
                "%d/%m/%Y %I:%M:%S %p",
                "%m/%d/%y %H:%M:%S",
                "%m/%d/%Y %H:%M:%S",
                "%m/%d/%y %H:%M",
                "%m/%d/%Y %H:%M",
            ):
                try:
                    dt = datetime.strptime(f"{date_part} {time_part}", fmt)
                    break
                except ValueError:
                    continue
            
            iso_timestamp = dt.isoformat() if dt else f"{date_part}T{time_part}"

            rest = m.group(3)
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


def derive_chat_metadata(file_path: str, entries: List[Dict[str, Any]]) -> Dict[str, str]:
    """Infers chat title and identifier from filename and system messages."""
    base_name = os.path.basename(file_path)
    clean_name = os.path.splitext(base_name)[0]
    
    # Strip common WhatsApp export prefix
    if clean_name.lower().startswith("whatsapp chat with "):
        title = clean_name[19:].strip()
    elif clean_name.lower().startswith("chat_"):
        title = clean_name[5:].replace("_", " ").title()
    else:
        title = clean_name.replace("_", " ").title()

    # Check first system line for group name creation if generic
    for entry in entries[:5]:
        if entry.get("is_system"):
            m = re.search(r'created (?:group|the group)\s*(?:"([^"]+)"|“([^”]+)”)', entry.get("text", ""))
            if m:
                found_title = m.group(1) or m.group(2)
                if found_title:
                    title = found_title
                    break

    chat_id = f"chat_{slugify(title)}"
    return {"title": title, "id": chat_id}


def build_graph_dataset(
    entries: List[Dict[str, Any]],
    chat_title: Optional[str] = None,
    chat_id: Optional[str] = None,
    since: Optional[str] = None,
    db_engine: Optional[GraphEngine] = None,
) -> Dict[str, Any]:
    """Transforms parsed chat entries into a valid Property Graph JSON dataset without hardcoding."""
    if since:
        entries = [e for e in entries if e["timestamp"] >= since]

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    seen_node_ids: Set[str] = set()
    seen_edge_keys: Set[tuple] = set()

    def add_node(node_dict: Dict[str, Any]):
        nid = node_dict["id"]
        if nid not in seen_node_ids:
            node_dict.setdefault("properties", {})
            node_dict["properties"].setdefault("stream_id", STREAM_ID)
            nodes.append(node_dict)
            seen_node_ids.add(nid)

    def add_edge(src: str, tgt: str, rel: str, props: Optional[Dict[str, Any]] = None):
        key = (src, tgt, rel)
        if key not in seen_edge_keys:
            edge_props = props.copy() if props else {}
            edge_props.setdefault("stream_id", STREAM_ID)
            edges.append({
                "source_id": src,
                "target_id": tgt,
                "relation": rel,
                "properties": edge_props
            })
            seen_edge_keys.add(key)

    # 1. WhatsApp Service & Domain nodes
    add_node({
        "id": "service_whatsapp",
        "type": "Service",
        "name": "WhatsApp",
        "properties": {"name": "WhatsApp"}
    })

    dom_whatsapp_id = "domain_whatsapp_net"
    add_node({
        "id": dom_whatsapp_id,
        "type": "DomainName",
        "name": "whatsapp.net",
        "properties": {"name": "whatsapp.net", "is_subdomain": False}
    })

    # 2. Main ChatSession node
    chat_title = chat_title or "WhatsApp Conversation"
    chat_id = chat_id or f"chat_{slugify(chat_title)}"
    start_date = entries[0]["timestamp"][:10] if entries else datetime.now().strftime("%Y-%m-%d")

    add_node({
        "id": chat_id,
        "type": "ChatSession",
        "name": chat_title,
        "properties": {
            "title": chat_title,
            "chat_type": "group",
            "date": start_date,
            "summary": f"Imported WhatsApp conversation history '{chat_title}' ({len(entries)} entries)."
        }
    })
    add_edge(chat_id, "service_whatsapp", "hosted_by")

    topic_id = f"topic_{slugify(chat_title)[:32]}"
    add_node({
        "id": topic_id,
        "type": "Topic",
        "name": chat_title,
        "properties": {"name": chat_title}
    })
    add_edge(chat_id, topic_id, "has")

    # 3. Dynamic Participant resolution (Contact Info nodes instead of arbitrary new Person nodes)
    # Collect all unique authors across chat
    known_existing_persons: Dict[str, str] = {}
    if db_engine:
        try:
            for row in db_engine.conn.execute("SELECT id, name FROM nodes WHERE type = 'Person';").fetchall():
                known_existing_persons[row["name"].lower().strip()] = row["id"]
        except Exception:
            pass

    def resolve_existing_person(name_str: str) -> Optional[str]:
        """Resolves existing Person node ID without creating new Person nodes."""
        norm = name_str.lower().strip()
        if norm in KNOWN_PERSON_MAP:
            return KNOWN_PERSON_MAP[norm]
        if norm in known_existing_persons:
            return known_existing_persons[norm]
        return None

    known_wa_by_digits: Dict[str, str] = {}
    if db_engine:
        try:
            for row in db_engine.conn.execute(
                "SELECT id, json_extract(properties, '$.local_part') AS lp FROM nodes WHERE type = 'WhatsAppAddress';"
            ).fetchall():
                lp = (row["lp"] or "").strip()
                if lp.isdigit():
                    known_wa_by_digits.setdefault(lp, row["id"])
        except Exception:
            pass

    participant_addresses: Dict[str, str] = {}

    for entry in entries:
        author = entry.get("author")
        if not author or author in participant_addresses:
            continue

        sender_phone = re.sub(r"[^\d]", "", entry.get("sender_phone") or "")
        safe_slug = slugify(author)[:32].strip('_')
        is_phone = bool(re.match(r"^[\+\d\s\-()]+$", author.strip()))
        clean_digits = sender_phone or (re.sub(r"[^\d]", "", author) if is_phone else "")

        if clean_digits:
            wa_id = known_wa_by_digits.get(clean_digits, f"wa_{clean_digits}")
            addr_val = f"{clean_digits}@whatsapp.net"
            phone_val = entry.get("sender_phone_display") or (author if is_phone else f"+{clean_digits}")
            local_part_val = clean_digits
        else:
            wa_id = f"wa_{safe_slug}"
            addr_val = f"{safe_slug}@whatsapp.net"
            phone_val = ""
            local_part_val = safe_slug

        add_node({
            "id": wa_id,
            "type": "WhatsAppAddress",
            "name": author,
            "properties": {
                "address": addr_val,
                "phone_number": phone_val,
                "local_part": local_part_val,
                "display_name": author,
            }
        })
        add_edge(wa_id, dom_whatsapp_id, "part_of")
        add_edge(wa_id, chat_id, "part_of")

        # If a known Person exists in the graph, connect reachable_by
        existing_pid = resolve_existing_person(author)
        if existing_pid:
            add_edge(existing_pid, wa_id, "reachable_by")

        participant_addresses[author] = wa_id

    # 4. Process each message entry
    doc_counter = 0
    contact_counter = 0

    for idx, entry in enumerate(entries, start=1):
        msg_id = f"msg_{slugify(chat_title)}_{idx:04d}"
        text = entry["text"]
        timestamp = entry["timestamp"]
        author = entry["author"]
        is_system = entry["is_system"]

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

                # Classify into Person and/or Organization
                person_id = None
                org_id = None
                endpoint_owners = []

                # 1. Create or resolve Person
                if v_info.get("person_name"):
                    p_name = v_info["person_name"]
                    existing_pid = resolve_existing_person(p_name)
                    if existing_pid:
                        person_id = existing_pid
                    else:
                        p_slug = slugify(p_name)[:24].strip('_')
                        person_id = f"person_{p_slug}_{contact_counter}"
                        person_props = {
                            "name": p_name,
                            "first_name": v_info.get("first_name") or p_name,
                        }
                        if v_info.get("last_name"):
                            person_props["last_name"] = v_info["last_name"]
                        if v_info.get("tel") or v_info.get("waid"):
                            person_props["phone"] = v_info.get("tel") or f"+{v_info.get('waid')}"
                        if v_info.get("role"):
                            person_props["role"] = v_info["role"]
                        add_node({
                            "id": person_id,
                            "type": "Person",
                            "name": p_name,
                            "properties": person_props
                        })
                    referenced_contacts.append(person_id)
                    endpoint_owners.append(person_id)

                # 2. Create Organization if present
                if v_info.get("org_name"):
                    o_name = v_info["org_name"]
                    o_slug = slugify(o_name)[:24].strip('_')
                    org_id = f"org_{o_slug}_{contact_counter}"
                    add_node({
                        "id": org_id,
                        "type": "Organization",
                        "name": o_name,
                        "properties": {"name": o_name}
                    })
                    referenced_contacts.append(org_id)
                    endpoint_owners.append(org_id)

                # 3. Link Person to Organization
                if person_id and org_id:
                    add_edge(person_id, org_id, "employed_by")

                # If neither was resolved, fallback to fn as Person or Org
                if not endpoint_owners:
                    fallback_slug = safe_slug or f"contact_{contact_counter}"
                    if v_info.get("is_org"):
                        fallback_id = f"org_{fallback_slug}_{contact_counter}"
                        add_node({
                            "id": fallback_id,
                            "type": "Organization",
                            "name": v_info["fn"],
                            "properties": {"name": v_info["fn"]}
                        })
                    else:
                        fallback_id = f"person_{fallback_slug}_{contact_counter}"
                        add_node({
                            "id": fallback_id,
                            "type": "Person",
                            "name": v_info["fn"],
                            "properties": {
                                "name": v_info["fn"],
                                "first_name": v_info["fn"],
                            }
                        })
                    referenced_contacts.append(fallback_id)
                    endpoint_owners.append(fallback_id)

                # WhatsApp address endpoint
                wa_cid = f"wa_{safe_slug}_{contact_counter}"
                waid = v_info.get("waid") or ""
                tel = v_info.get("tel") or ""
                wa_addr = f"{waid}@whatsapp.net" if waid else f"{safe_slug}@whatsapp.net"

                add_node({
                    "id": wa_cid,
                    "type": "WhatsAppAddress",
                    "name": v_info["fn"],
                    "properties": {
                        "address": wa_addr,
                        "phone_number": tel,
                        "local_part": waid or safe_slug,
                        "display_name": v_info["fn"]
                    }
                })
                add_edge(wa_cid, dom_whatsapp_id, "part_of")
                referenced_contacts.append(wa_cid)

                # Process phone number if present
                if tel or waid:
                    phone_id = f"phone_{safe_slug}_{contact_counter}"
                    clean_line = tel.split("-")[-1].replace(" ", "") if tel else waid
                    add_node({
                        "id": phone_id,
                        "type": "PhoneNumber",
                        "name": tel or waid,
                        "properties": {"line_number": clean_line, "e164": tel or f"+{waid}"}
                    })
                    add_edge(wa_cid, phone_id, "part_of")
                    referenced_contacts.append(phone_id)

                    for owner_id in endpoint_owners:
                        add_edge(owner_id, phone_id, "reachable_by")
                        add_edge(owner_id, wa_cid, "reachable_by")

                summary_label = v_info["fn"]
                if v_info.get("person_name") and v_info.get("org_name"):
                    summary_label = f"{v_info['person_name']} [{v_info['org_name']}]"
                clean_contacts_summary.append(f"{summary_label} ({tel or 'no phone'})")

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
                media_id = f"media_{slugify(chat_title)}_doc_{doc_counter:03d}"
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

        clean_text = stored_text.replace("\n", " ").strip()
        msg_name = (clean_text[:37] + "...") if len(clean_text) > 40 else (clean_text or f"Message {idx}")

        add_node({
            "id": msg_id,
            "type": "Message",
            "name": msg_name,
            "properties": msg_props
        })

        add_edge(msg_id, chat_id, "part_of")

        if author:
            wa_addr_id = participant_addresses.get(author)
            if wa_addr_id:
                add_edge(wa_addr_id, msg_id, "sent")
            # If known person, also link person directly for historical query compatibility
            existing_pid = resolve_existing_person(author)
            if existing_pid:
                add_edge(existing_pid, msg_id, "sent")

            # In 1:1 conversation, connect recipient
            if len(participant_addresses) == 2:
                for other_author, other_addr in participant_addresses.items():
                    if other_author != author:
                        add_edge(other_addr, msg_id, "received")
                        other_pid = resolve_existing_person(other_author)
                        if other_pid:
                            add_edge(other_pid, msg_id, "received")

        for doc_id in attached_docs:
            add_edge(doc_id, msg_id, "part_of")

        for cont_id in referenced_contacts:
            add_edge(msg_id, cont_id, "references")

    dataset = {
        "name": f"{chat_title} History",
        "description": f"Imported WhatsApp conversation history ({len(entries)} entries) with participants, contact info nodes, and attachments.",
        "nodes": nodes,
        "edges": edges
    }
    return dataset


def process_chat_path(
    chat_paths: Any,
    output_path: Optional[str] = None,
    db_path: str = DEFAULT_DB,
    since: Optional[str] = None,
    import_db: bool = False,
    check_only: bool = False,
):
    """Processes chat files from paths, directories, or globs."""
    if isinstance(chat_paths, str):
        raw_paths = [chat_paths]
    elif isinstance(chat_paths, (list, tuple)):
        raw_paths = list(chat_paths)
    else:
        raw_paths = [DEFAULT_CHAT_DIR]

    txt_files = []
    for p in raw_paths:
        if os.path.isdir(p):
            txt_files.extend(glob.glob(os.path.join(p, "*.txt")))
            txt_files.extend(glob.glob(os.path.join(p, "**", "*.txt"), recursive=True))
        elif any(c in p for c in ("*", "?", "[")):
            txt_files.extend(glob.glob(p, recursive=True))
        elif os.path.isfile(p):
            txt_files.append(p)
        else:
            print(f"⚠️  Path not found: {p}")

    # Deduplicate while preserving order
    seen = set()
    unique_files = []
    for f in txt_files:
        norm = os.path.abspath(f)
        if norm not in seen and f.endswith(".txt"):
            seen.add(norm)
            unique_files.append(norm)

    if not unique_files:
        print(f"⚠️  No .txt chat export files found in: {raw_paths}")
        return

    print(f"📂 Found {len(unique_files)} chat export file(s) to process.")
    engine = GraphEngine(db_path) if (import_db or check_only or os.path.exists(db_path)) else None

    for fpath in unique_files:
        print(f"\n📖 Reading chat export from: {fpath}...")
        entries = parse_chat_file(fpath)
        print(f"✓ Parsed {len(entries)} raw chat entries.")

        meta = derive_chat_metadata(fpath, entries)
        print(f"🔨 Transforming '{meta['title']}' (ID: {meta['id']}) into Property Graph dataset...")
        dataset = build_graph_dataset(
            entries,
            chat_title=meta["title"],
            chat_id=meta["id"],
            since=since,
            db_engine=engine,
        )
        nodes_count = len(dataset["nodes"])
        edges_count = len(dataset["edges"])
        print(f"✓ Generated {nodes_count} nodes and {edges_count} edges.")

        # Schema Validation
        if engine:
            print(f"🔍 Validating dataset against database schema at {db_path}...")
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

        if check_only:
            print("Done (check-only mode).")
            continue

        out_file = output_path if (output_path and len(unique_files) == 1) else os.path.splitext(fpath)[0] + ".json"
        print(f"💾 Writing JSON dataset to: {out_file}...")
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(dataset, f, indent=2, ensure_ascii=False)
        print(f"✓ Saved {out_file} ({os.path.getsize(out_file):,} bytes).")

        if import_db and engine:
            print(f"📥 Importing dataset into SQLite graph database at {db_path}...")
            res = engine.load_json(dataset)
            print(f"✓ Successfully imported {res['nodes']} nodes and {res['edges']} edges into {db_path}!")

    if engine:
        engine.close()
    print("✨ Processing complete.")


def main():
    parser = argparse.ArgumentParser(description="WhatsApp Chat Exporter & Property Graph Importer")
    parser.add_argument("--file", "-f", nargs="*", default=[DEFAULT_CHAT_DIR], help="Path to raw WhatsApp chat export text file(s), directory(ies), or glob (defaults to datasets/chats)")
    parser.add_argument("--output", "-o", default=None, help="Output JSON dataset filepath (for single file import)")
    parser.add_argument("--db", "-d", default=DEFAULT_DB, help="Path to SQLite Property Graph database")
    parser.add_argument("--since", "-s", default=None, help="Import messages on or after this ISO date/datetime (e.g. 2026-08-01)")
    parser.add_argument("--import-db", action="store_true", help="Directly import into the SQLite database after validation")
    parser.add_argument("--sync", "--sync-whatsapp", action="store_true", help="Connect directly to WhatsApp via Multi-Device protocol to sync chats")
    parser.add_argument("--check-only", action="store_true", help="Only validate against schema without writing files")

    args = parser.parse_args()

    if args.sync:
        try:
            from sync_whatsapp import WhatsAppSynchronizer
            syncer = WhatsAppSynchronizer(
                graph_db=args.db,
                since=args.since,
                import_db=args.import_db or not args.check_only,
            )
            syncer.run()
            return
        except ImportError as e:
            print(f"❌ Error importing sync_whatsapp: {e}")
            sys.exit(1)

    process_chat_path(
        args.file,
        output_path=args.output,
        db_path=args.db,
        since=args.since,
        import_db=args.import_db,
        check_only=args.check_only
    )


if __name__ == "__main__":
    main()

