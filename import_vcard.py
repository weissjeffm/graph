#!/usr/bin/env python3
"""
vCard (.vcf) Exporter & Property Graph Importer
Parses RFC 2425/2426/6350 vCard files into structured property graph datasets
conforming to the schema (Person, PhoneNumber, EmailAddress, DomainName,
PostalAddress, Street, City, StateOrProvince, Country, Organization, ContactGroup),
validates against the database schema, and imports into the SQLite graph database.
"""

import argparse
import hashlib
import json
import os
import quopri
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
import unicodedata

from graph_engine import GraphEngine

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
DEFAULT_OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "imports", "contacts_sample.json")
STREAM_ID = "stream_data_contacts_v1"

# Mapping to preserve identity with existing known graph entities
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
    "david weiss": "person_59b6703f",
    "lisa weiss": "person_4fe269bb",
    "cristiano duma": "person_27afe612",
    "zenilda duma": "person_ca06a3d5",
    "susan weiss": "person_ac38f690",
    "leonis duma": "person_60e028df",
    "nina duma": "person_6a2e9c5d",
    "kamille cunha": "person_207acce5",
}


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier from arbitrary unicode strings."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
    clean = re.sub(r'[^\w\s-]', '', norm).strip().lower()
    slug = re.sub(r'[-\s]+', '_', clean)
    return slug or "unnamed"


def parse_vcard_content(raw_text: str) -> List[Dict[str, Any]]:
    """Unfolds vCard lines, decodes quoted-printable values, and returns card dicts."""
    unfolded = re.sub(r'\r?\n[ \t]', '', raw_text)
    cards = re.split(r'BEGIN:VCARD', unfolded, flags=re.IGNORECASE)
    parsed_cards = []

    for chunk in cards[1:]:
        lines = chunk.splitlines()
        card: Dict[str, Any] = {
            "fn": "",
            "first_name": "",
            "last_name": "",
            "emails": [],
            "tels": [],
            "adrs": [],
            "org": "",
            "categories": [],
            "notes": ""
        }

        for line in lines:
            line_str = line.strip()
            if not line_str or line_str.upper().startswith("END:VCARD"):
                continue
            if ":" not in line_str:
                continue

            header_part, val = line_str.split(":", 1)
            header_upper = header_part.upper()

            if "ENCODING=QUOTED-PRINTABLE" in header_upper:
                try:
                    val = quopri.decodestring(val.encode("latin1")).decode("utf-8", errors="replace")
                except Exception:
                    pass
            val = val.strip()

            if header_upper.startswith("FN"):
                card["fn"] = val
            elif header_upper.startswith("N") and not header_upper.startswith("NICK"):
                n_parts = val.split(";")
                card["last_name"] = n_parts[0].strip() if len(n_parts) > 0 else ""
                card["first_name"] = n_parts[1].strip() if len(n_parts) > 1 else ""
            elif "EMAIL" in header_upper:
                if val and "@" in val:
                    card["emails"].append(val)
            elif "TEL" in header_upper:
                if val:
                    card["tels"].append(val)
            elif "ADR" in header_upper:
                parts = [p.strip() for p in val.split(";")]
                if any(parts):
                    card["adrs"].append(parts)
            elif "ORG" in header_upper:
                org_val = val.split(";")[0].strip()
                if org_val:
                    card["org"] = org_val
            elif "CATEGORIES" in header_upper or "X-GROUP" in header_upper:
                cats = [c.strip() for c in val.split(",") if c.strip()]
                card["categories"].extend(cats)
            elif header_upper.startswith("NOTE"):
                card["notes"] = val

        if not card["fn"]:
            if card["first_name"] or card["last_name"]:
                card["fn"] = f"{card['first_name']} {card['last_name']}".strip()
            elif card["emails"]:
                card["fn"] = card["emails"][0].split("@")[0]

        if card["fn"] or card["emails"] or card["tels"]:
            if not card["first_name"] and card["fn"]:
                parts = card["fn"].split(None, 1)
                card["first_name"] = parts[0]
                if len(parts) > 1:
                    card["last_name"] = parts[1]
            parsed_cards.append(card)

    return parsed_cards


def parse_phone_number(raw_phone: str) -> Dict[str, Optional[str]]:
    """Normalizes phone number and extracts country/area code if feasible."""
    cleaned = re.sub(r'[\s\(\)\-\.]', '', raw_phone)
    country_code: Optional[str] = None
    area_code: Optional[str] = None
    line_number: str = raw_phone.strip()

    if cleaned.startswith("+1") and len(cleaned) == 12:
        country_code = "+1"
        area_code = cleaned[2:5]
        line_number = f"{cleaned[5:8]}-{cleaned[8:]}"
    elif len(cleaned) == 10 and cleaned.isdigit():
        country_code = "+1"
        area_code = cleaned[:3]
        line_number = f"{cleaned[3:6]}-{cleaned[6:]}"
    elif cleaned.startswith("+55") and len(cleaned) in (13, 14):
        country_code = "+55"
        area_code = cleaned[3:5]
        line_number = f"{cleaned[5:-4]}-{cleaned[-4:]}"
    elif len(cleaned) in (10, 11) and cleaned.startswith("41"):
        country_code = "+55"
        area_code = "41"
        line_number = f"{cleaned[2:-4]}-{cleaned[-4:]}"

    return {
        "raw": raw_phone.strip(),
        "country_code": country_code,
        "area_code": area_code,
        "line_number": line_number,
        "e164": (country_code + area_code + line_number.replace("-", "")) if (country_code and area_code) else None
    }


def build_contacts_graph(cards: List[Dict[str, Any]], limit: Optional[int] = None) -> Dict[str, Any]:
    """Transforms parsed vCards into Property Graph nodes and edges."""
    if limit is not None and limit > 0:
        cards = cards[:limit]

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    seen_nodes: set = set()
    seen_edges: set = set()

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
            edges.append({
                "source_id": src,
                "target_id": tgt,
                "relation": rel,
                "properties": edge_props
            })

    for card in cards:
        full_name = card["fn"] or "Unknown Contact"
        lookup_key = full_name.lower().strip()
        person_id = KNOWN_PERSON_MAP.get(lookup_key)
        if not person_id:
            person_id = f"person_{slugify(full_name)}"

        person_props: Dict[str, Any] = {
            "name": full_name,
            "first_name": card["first_name"] or full_name,
            "last_name": card["last_name"] or ""
        }
        add_node({
            "id": person_id,
            "type": "Person",
            "name": full_name,
            "properties": person_props
        })

        # 1. Phone Numbers
        for idx, raw_tel in enumerate(card["tels"], start=1):
            parsed_phone = parse_phone_number(raw_tel)
            phone_id = f"phone_{slugify(full_name)}_{idx}"
            add_node({
                "id": phone_id,
                "type": "PhoneNumber",
                "name": parsed_phone["line_number"],
                "properties": {
                    "line_number": parsed_phone["line_number"],
                    "e164": parsed_phone.get("e164") or raw_tel
                }
            })
            add_edge(person_id, phone_id, "reachable_by")

            if parsed_phone["country_code"]:
                cc_code = parsed_phone["country_code"]
                cc_id = f"cc_{slugify(cc_code)}"
                add_node({
                    "id": cc_id,
                    "type": "CountryCode",
                    "name": cc_code,
                    "properties": {"code": cc_code}
                })
                add_edge(phone_id, cc_id, "part_of")

            if parsed_phone["area_code"]:
                area_code = parsed_phone["area_code"]
                area_id = f"area_{slugify(area_code)}"
                add_node({
                    "id": area_id,
                    "type": "AreaCode",
                    "name": area_code,
                    "properties": {"code": area_code}
                })
                add_edge(phone_id, area_id, "part_of")

        # 2. Email Addresses & Domains
        for idx, email_raw in enumerate(card["emails"], start=1):
            email_clean = email_raw.lower().strip()
            if "@" not in email_clean:
                continue
            local_part, domain_part = email_clean.split("@", 1)
            email_id = f"email_{slugify(email_clean)}"
            add_node({
                "id": email_id,
                "type": "EmailAddress",
                "name": email_clean,
                "properties": {
                    "address": email_clean,
                    "local_part": local_part,
                    "display_name": full_name
                }
            })
            add_edge(person_id, email_id, "reachable_by")

            # Domain Name
            domain_id = f"domain_{slugify(domain_part)}"
            add_node({
                "id": domain_id,
                "type": "DomainName",
                "name": domain_part,
                "properties": {
                    "name": domain_part,
                    "is_subdomain": domain_part.count(".") > 1
                }
            })
            add_edge(email_id, domain_id, "part_of")

        # 3. Organization (Employer)
        if card["org"]:
            org_name = card["org"]
            org_id = f"org_{slugify(org_name)}"
            add_node({
                "id": org_id,
                "type": "Organization",
                "name": org_name,
                "properties": {"name": org_name}
            })
            add_edge(person_id, org_id, "employed_by")

        # 4. Contact Groups / Categories
        for cat in card["categories"]:
            cat_name = cat.strip()
            if not cat_name:
                continue
            group_id = f"group_{slugify(cat_name)}"
            add_node({
                "id": group_id,
                "type": "ContactGroup",
                "name": cat_name,
                "properties": {"name": cat_name}
            })
            add_edge(person_id, group_id, "member_of")

        # 5. Postal Address & Geographic Decomposition
        for a_idx, adr in enumerate(card["adrs"], start=1):
            pobox = adr[0] if len(adr) > 0 else ""
            ext = adr[1] if len(adr) > 1 else ""
            street = adr[2] if len(adr) > 2 else ""
            city = adr[3] if len(adr) > 3 else ""
            state = adr[4] if len(adr) > 4 else ""
            postal_code = adr[5] if len(adr) > 5 else ""
            country = adr[6] if len(adr) > 6 else ""

            if not street and not city:
                continue

            street_line = street or ext or pobox or "Address"
            addr_id = f"addr_{slugify(full_name)}_{a_idx}"
            add_node({
                "id": addr_id,
                "type": "PostalAddress",
                "name": f"{street_line}, {city}" if city else street_line,
                "properties": {
                    "street_line1": street_line,
                    "street_line2": ext if street else "",
                    "address_type": "home"
                }
            })
            add_edge(person_id, addr_id, "has_address")

            # Street node
            if street_line:
                street_id = f"street_{slugify(street_line)}"
                add_node({
                    "id": street_id,
                    "type": "Street",
                    "name": street_line,
                    "properties": {"name": street_line}
                })
                add_edge(addr_id, street_id, "composed_of")

            # City node
            if city:
                city_id = f"city_{slugify(city)}"
                add_node({
                    "id": city_id,
                    "type": "City",
                    "name": city,
                    "properties": {"name": city}
                })
                add_edge(addr_id, city_id, "composed_of")

                # State / Province node
                if state:
                    state_id = f"state_{slugify(state)}"
                    add_node({
                        "id": state_id,
                        "type": "StateOrProvince",
                        "name": state,
                        "properties": {"name": state, "code": state}
                    })
                    add_edge(city_id, state_id, "part_of")

                    # Country node
                    country_name = country or ("United States" if len(state) == 2 else "")
                    if country_name:
                        country_id = f"country_{slugify(country_name)}"
                        add_node({
                            "id": country_id,
                            "type": "Country",
                            "name": country_name,
                            "properties": {"name": country_name}
                        })
                        add_edge(state_id, country_id, "part_of")

            # Postal Code node
            if postal_code:
                pc_id = f"postal_code_{slugify(postal_code)}"
                add_node({
                    "id": pc_id,
                    "type": "PostalCode",
                    "name": postal_code,
                    "properties": {"code": postal_code}
                })
                add_edge(addr_id, pc_id, "composed_of")

    dataset = {
        "name": "Personal Contacts & Decomposed Addresses",
        "description": f"Imported vCard contacts ({len(cards)} cards) with phone numbers, emails, organizations, and decomposed postal addresses.",
        "stream_id": STREAM_ID,
        "nodes": nodes,
        "edges": edges
    }
    return dataset


def main():
    parser = argparse.ArgumentParser(description="vCard Exporter & Property Graph Importer")
    parser.add_argument("--file", "-f", required=True, help="Path to vCard (.vcf) file")
    parser.add_argument("--output", "-o", default=DEFAULT_OUTPUT, help="Output JSON dataset filepath")
    parser.add_argument("--db", "-d", default=DEFAULT_DB, help="Path to SQLite Property Graph database")
    parser.add_argument("--import-db", action="store_true", help="Directly import into SQLite database after validation")
    parser.add_argument("--check-only", action="store_true", help="Only validate against schema without writing files")
    parser.add_argument("--limit", "-l", type=int, default=None, help="Maximum number of vCards to import")

    args = parser.parse_args()

    if not os.path.exists(args.file):
        print(f"Error: File not found: {args.file}", file=sys.stderr)
        sys.exit(1)

    print(f"📖 Reading vCards from: {args.file}...")
    with open(args.file, "r", encoding="utf-8", errors="replace") as f:
        raw_content = f.read()

    cards = parse_vcard_content(raw_content)
    print(f"✓ Parsed {len(cards)} contact cards.")

    print("🔨 Transforming into Property Graph nodes and edges...")
    dataset = build_contacts_graph(cards, limit=args.limit)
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
    print("✨ vCard import processing complete.")


if __name__ == "__main__":
    main()
