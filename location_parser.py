#!/usr/bin/env python3
"""
Location and Address Parser for Property Graph Ingestion.
Uses geopy (OpenStreetMap Photon / Nominatim) to parse international addresses
and resolve named places/venues into structured Place and PostalAddress entities
(Street, City, StateOrProvince, PostalCode, Country).
"""

import json
import re
import sqlite3
import unicodedata
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

VIRTUAL_NAMES = {
    "zoom", "google meet", "microsoft teams meeting", "teams",
    "phone", "phone call", "call", "webex",
}


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"[^\w\s-]", "", norm).strip().lower()
    slug = re.sub(r"[-\s]+", "_", clean)
    return slug or "unnamed"


def clean_address_query(query: str) -> Tuple[str, Optional[str]]:
    """
    Cleans up secondary unit designators (suite, apt, sala, andar) and 'CEP:' / 'ZIP:'
    prefixes before querying geocoders. Returns (cleaned_query, unit_string).
    """
    unit: Optional[str] = None
    m_unit = re.search(
        r"[-,\s]*(?:sala|apt|apto|suite|ste|andar|bloco|room|rm|unit|#)\s+([^\s,]+(?:\s+e\s+[^\s,]+)?)",
        query,
        re.IGNORECASE,
    )
    if m_unit:
        unit = m_unit.group(0).strip(" -,\t\r\n")

    cleaned = re.sub(
        r"[-,\s]*(?:sala|apt|apto|suite|ste|andar|bloco|room|rm|unit|#)\s+[^\s,]+(?:\s+e\s+[^\s,]+)?",
        "",
        query,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\b(cep|zip|postal|code)\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -,\t\r\n")
    return cleaned, unit


@lru_cache(maxsize=1024)
def geocode_address(query: str) -> Optional[Dict[str, Any]]:
    """
    Uses geopy (Photon first for speed, falling back to Nominatim) to resolve
    an international address or place name into structured components.
    """
    if not query or not query.strip():
        return None

    cleaned_q, extracted_unit = clean_address_query(query)

    res: Optional[Dict[str, Any]] = None
    coords: Optional[Tuple[float, float]] = None
    is_photon = False

    try:
        from geopy.geocoders import Nominatim, Photon

        photon = Photon(user_agent="graph_node/1.0", timeout=5)
        loc = photon.geocode(cleaned_q, exactly_one=True)
        if not loc and cleaned_q != query:
            loc = photon.geocode(query, exactly_one=True)

        if loc:
            res = loc.raw.get("properties", {})
            coords = (loc.latitude, loc.longitude)
            is_photon = True
        else:
            nominatim = Nominatim(user_agent="graph_node/1.0", timeout=5)
            loc = nominatim.geocode(cleaned_q, addressdetails=True)
            if not loc and cleaned_q != query:
                loc = nominatim.geocode(query, addressdetails=True)

            if loc:
                res = loc.raw.get("address", {})
                coords = (loc.latitude, loc.longitude)
                is_photon = False
    except Exception:
        return None

    if not res:
        return None

    if is_photon:
        street = res.get("street")
        num = res.get("housenumber")
        full_street = f"{num} {street}".strip() if num and street else (street or num)
        name = res.get("name")
        place_name = name if name and name != full_street and name != street else None

        city = res.get("city") or res.get("district") or res.get("locality") or res.get("county")
        state = res.get("state")
        postal_code = res.get("postcode")
        country = res.get("country")
        country_code = res.get("countrycode", "").upper() if res.get("countrycode") else None

        return {
            "place_name": place_name,
            "street_line1": full_street or name,
            "street_line2": extracted_unit,
            "city": city,
            "state": state,
            "postal_code": postal_code,
            "country": country,
            "country_code": country_code,
            "latitude": coords[0] if coords else None,
            "longitude": coords[1] if coords else None,
        }
    else:
        num = res.get("house_number")
        street = res.get("road") or res.get("pedestrian") or res.get("footway")
        full_street = f"{num} {street}".strip() if num and street else (street or num)
        place_name = (
            res.get("amenity") or res.get("tourism") or res.get("leisure") or res.get("office") or res.get("name")
        )

        city = (
            res.get("city")
            or res.get("town")
            or res.get("municipality")
            or res.get("village")
            or res.get("suburb")
            or res.get("county")
        )
        state = res.get("state") or res.get("province") or res.get("region")
        postal_code = res.get("postcode")
        country = res.get("country")
        country_code = res.get("country_code", "").upper() if res.get("country_code") else None

        return {
            "place_name": place_name,
            "street_line1": full_street,
            "street_line2": extracted_unit,
            "city": city,
            "state": state,
            "postal_code": postal_code,
            "country": country,
            "country_code": country_code,
            "latitude": coords[0] if coords else None,
            "longitude": coords[1] if coords else None,
        }


def parse_calendar_location(raw_loc: str) -> Dict[str, Any]:
    """
    Parses a raw calendar LOCATION string into structured components:
    - is_virtual (bool)
    - url (Optional[str])
    - place_name (Optional[str])
    - address_str (Optional[str])
    """
    if not raw_loc or not raw_loc.strip():
        return {"is_virtual": False, "url": None, "place_name": None, "address_str": None}

    loc = raw_loc.strip()

    # 1. URL detection
    if loc.startswith("http://") or loc.startswith("https://"):
        return {"is_virtual": True, "url": loc, "place_name": None, "address_str": None}

    # 2. Virtual meeting name detection
    loc_lower = loc.lower().strip()
    if loc_lower in VIRTUAL_NAMES or loc_lower.startswith("call him") or loc_lower.startswith("dial +"):
        return {"is_virtual": True, "url": None, "place_name": None, "address_str": None}

    place_name: Optional[str] = None
    address_str: Optional[str] = None

    lines = [line.strip() for line in loc.splitlines() if line.strip()]

    if len(lines) > 1:
        place_name = lines[0]
        address_str = ", ".join(lines[1:])
    elif " / " in loc:
        parts = loc.split(" / ", 1)
        place_name = parts[0].strip()
        address_str = parts[1].strip()
    elif ": " in loc and not loc_lower.startswith("call") and not re.search(r"\b(cep|zip|postal|code)\s*:\s*", loc, re.IGNORECASE):
        parts = loc.split(": ", 1)
        if re.search(r"\d+", parts[1]):
            place_name = parts[0].strip()
            address_str = parts[1].strip()
        else:
            place_name = loc
    elif " - Edifício " in loc or " - Edificio " in loc:
        parts = re.split(r"\s*-\s*(?=Edif[íi]cio)", loc, flags=re.IGNORECASE)
        address_str = parts[0].strip()
        place_name = parts[1].rstrip(".").strip() if len(parts) > 1 else None
    else:
        # Check if comma splits venue name from street address (e.g. 'Venue, 123 Main St...')
        m = re.match(r"^([^,]+),\s*(\d+\s+[A-Za-z0-9\s\.,-]+)$", loc)
        starts_street = bool(re.match(r"^\d+\s+[A-Za-z]", loc) or re.match(r"^(rua|av|avenida|rod|rodovia|alameda|travessa|via|estrada)\b", loc, re.IGNORECASE))
        if m and not starts_street:
            place_name = m.group(1).strip()
            address_str = m.group(2).strip()
        else:
            has_zip = bool(re.search(r"\b\d{5}(?:-\d{4})?\b", loc) or re.search(r"\b\d{5}-?\d{3}\b", loc))
            has_state_or_country = bool(re.search(r",\s*[A-Za-z]{2,}\b", loc))
            if has_zip or starts_street or (has_state_or_country and re.search(r"\d+", loc)):
                address_str = loc
            else:
                place_name = loc

    return {
        "is_virtual": False,
        "url": None,
        "place_name": place_name.strip() if place_name else None,
        "address_str": address_str.strip() if address_str else None,
    }


def parse_address_components(addr_str: str) -> Dict[str, Optional[str]]:
    """
    Parses an address string into structured components using geopy with fallback.
    """
    geo = geocode_address(addr_str)
    if geo:
        return {
            "street_line1": geo.get("street_line1"),
            "street_line2": geo.get("street_line2"),
            "city": geo.get("city"),
            "state": geo.get("state"),
            "postal_code": geo.get("postal_code"),
            "country": geo.get("country"),
        }

    # Fallback if offline or unresolved
    return {
        "street_line1": addr_str.strip(),
        "street_line2": None,
        "city": None,
        "state": None,
        "postal_code": None,
        "country": None,
    }


def build_location_graph(
    raw_location: str,
    event_id: Optional[str] = None,
    stream_id: str = "stream_data_calendar_v1",
) -> Tuple[Optional[str], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Parses a raw location string into Property Graph nodes and edges.
    Returns:
        (event_url, nodes, edges)
    """
    if isinstance(event_id, str) and event_id.strip().lower() in ("none", "null", ""):
        event_id = None
    target_entity_id = event_id or "target_entity"
    parsed = parse_calendar_location(raw_location)
    if parsed["is_virtual"]:
        return parsed.get("url"), [], []

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    explicit_place = parsed["place_name"]
    address_str = parsed["address_str"] or raw_location

    # Geocode the address or venue
    geo = geocode_address(address_str) if address_str else None
    if not geo and explicit_place:
        geo = geocode_address(explicit_place)

    place_name = explicit_place or (geo.get("place_name") if geo else None)
    place_id: Optional[str] = None
    addr_id: Optional[str] = None

    # 1. Place node
    if place_name:
        place_id = f"place_{slugify(place_name)[:30].strip('_')}"
        place_props: Dict[str, Any] = {
            "name": place_name,
            "stream_id": stream_id,
        }
        if geo and geo.get("latitude") is not None:
            place_props["latitude"] = geo["latitude"]
            place_props["longitude"] = geo["longitude"]

        nodes.append({
            "id": place_id,
            "type": "Place",
            "name": place_name,
            "properties": place_props,
        })
        if event_id:
            edges.append({
                "source_id": target_entity_id,
                "target_id": place_id,
                "relation": "located_at",
                "properties": {"stream_id": stream_id},
            })

    # 2. PostalAddress node and decomposition
    s1 = (geo.get("street_line1") if geo else None) or address_str
    city = geo.get("city") if geo else None
    state = geo.get("state") if geo else None
    country = geo.get("country") if geo else None
    pc = geo.get("postal_code") if geo else None

    if s1 or city:
        if city:
            addr_slug = f"{slugify(s1)[:25]}_{slugify(city)[:15]}".strip("_")
        else:
            addr_slug = slugify(s1)[:35].strip("_")
        addr_id = f"addr_{addr_slug}"

        display_name = f"{s1}, {city}" if (city and s1 and city not in s1) else (s1 or address_str)
        addr_props: Dict[str, Any] = {
            "street_line1": s1,
            "address_type": "venue" if place_name else "event",
            "stream_id": stream_id,
        }
        if geo:
            if geo.get("street_line2"):
                addr_props["street_line2"] = geo["street_line2"]
            if geo.get("latitude") is not None:
                addr_props["latitude"] = geo["latitude"]
                addr_props["longitude"] = geo["longitude"]
            if geo.get("country_code"):
                addr_props["country_code"] = geo["country_code"]

        nodes.append({
            "id": addr_id,
            "type": "PostalAddress",
            "name": display_name,
            "properties": addr_props,
        })

        if event_id:
            edges.append({
                "source_id": target_entity_id,
                "target_id": addr_id,
                "relation": "has_address",
                "properties": {"stream_id": stream_id},
            })

        if place_id:
            edges.append({
                "source_id": place_id,
                "target_id": addr_id,
                "relation": "has_address",
                "properties": {"stream_id": stream_id},
            })

        # Decompose Street
        if s1:
            street_id = f"street_{slugify(s1)[:35].strip('_')}"
            nodes.append({
                "id": street_id,
                "type": "Street",
                "name": s1,
                "properties": {"name": s1, "stream_id": stream_id},
            })
            edges.append({
                "source_id": addr_id,
                "target_id": street_id,
                "relation": "composed_of",
                "properties": {"stream_id": stream_id},
            })

        # Decompose City
        if city:
            city_id = f"city_{slugify(city)}"
            nodes.append({
                "id": city_id,
                "type": "City",
                "name": city,
                "properties": {"name": city, "stream_id": stream_id},
            })
            edges.append({
                "source_id": addr_id,
                "target_id": city_id,
                "relation": "composed_of",
                "properties": {"stream_id": stream_id},
            })

            # Decompose State
            if state:
                state_id = f"state_{slugify(state)}"
                nodes.append({
                    "id": state_id,
                    "type": "StateOrProvince",
                    "name": state,
                    "properties": {"name": state, "code": state, "stream_id": stream_id},
                })
                edges.append({
                    "source_id": city_id,
                    "target_id": state_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })

                # Decompose Country
                if country:
                    country_id = f"country_{slugify(country)}"
                    nodes.append({
                        "id": country_id,
                        "type": "Country",
                        "name": country,
                        "properties": {"name": country, "stream_id": stream_id},
                    })
                    edges.append({
                        "source_id": state_id,
                        "target_id": country_id,
                        "relation": "part_of",
                        "properties": {"stream_id": stream_id},
                    })
        elif state:
            state_id = f"state_{slugify(state)}"
            nodes.append({
                "id": state_id,
                "type": "StateOrProvince",
                "name": state,
                "properties": {"name": state, "code": state, "stream_id": stream_id},
            })
            edges.append({
                "source_id": addr_id,
                "target_id": state_id,
                "relation": "composed_of",
                "properties": {"stream_id": stream_id},
            })
            if country:
                country_id = f"country_{slugify(country)}"
                nodes.append({
                    "id": country_id,
                    "type": "Country",
                    "name": country,
                    "properties": {"name": country, "stream_id": stream_id},
                })
                edges.append({
                    "source_id": state_id,
                    "target_id": country_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })

        # Decompose PostalCode
        if pc:
            pc_id = f"postal_code_{slugify(pc)}"
            nodes.append({
                "id": pc_id,
                "type": "PostalCode",
                "name": pc,
                "properties": {"code": pc, "stream_id": stream_id},
            })
            edges.append({
                "source_id": addr_id,
                "target_id": pc_id,
                "relation": "composed_of",
                "properties": {"stream_id": stream_id},
            })

    return None, nodes, edges


def ingest_location_to_graph(
    engine_or_conn: Any,
    raw_location: str,
    attach_to_id: Optional[str] = None,
    stream_id: str = "stream_data_contacts_v1",
) -> Dict[str, Any]:
    """
    Parses an address or venue string and directly upserts all decomposed nodes
    (Place, PostalAddress, Street, City, StateOrProvince, Country, PostalCode)
    and edges into the given GraphEngine or sqlite3.Connection database.
    """
    if isinstance(attach_to_id, str) and attach_to_id.strip().lower() in ("none", "null", ""):
        attach_to_id = None

    if attach_to_id:
        if isinstance(engine_or_conn, sqlite3.Connection):
            row = engine_or_conn.execute("SELECT 1 FROM nodes WHERE id = ? LIMIT 1;", (attach_to_id,)).fetchone()
            if not row:
                attach_to_id = None
        else:
            engine_obj = engine_or_conn
            conn_obj = getattr(engine_obj, "conn", None)
            if conn_obj:
                row = conn_obj.execute("SELECT 1 FROM nodes WHERE id = ? LIMIT 1;", (attach_to_id,)).fetchone()
                if not row:
                    attach_to_id = None
            elif not getattr(engine_obj, "get_node", lambda _: None)(attach_to_id):
                attach_to_id = None

    url, nodes, edges = build_location_graph(raw_location, event_id=attach_to_id, stream_id=stream_id)

    node_ids: List[str] = []
    edges_added = 0

    if isinstance(engine_or_conn, sqlite3.Connection):
        conn = engine_or_conn
        for n in nodes:
            props_json = json.dumps(n.get("properties") or {})
            sql_n = """
            INSERT INTO nodes (id, type, name, properties, updated_at)
            VALUES (?, ?, ?, ?, unixepoch())
            ON CONFLICT(id) DO UPDATE SET
                type = excluded.type,
                name = excluded.name,
                properties = json_patch(COALESCE(nodes.properties, '{}'), excluded.properties),
                updated_at = unixepoch();
            """
            conn.execute(sql_n, (n["id"], n["type"], n["name"], props_json))
            node_ids.append(n["id"])

        for e in edges:
            if not attach_to_id and (e["source_id"] == "target_entity" or e["target_id"] == "target_entity"):
                continue
            props_json = json.dumps(e.get("properties") or {})
            existing = conn.execute(
                "SELECT id FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? LIMIT 1;",
                (e["source_id"], e["target_id"], e["relation"]),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE edges SET properties = ? WHERE id = ?;",
                    (props_json, existing[0] if isinstance(existing, tuple) else existing["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO edges (source_id, target_id, relation, properties) VALUES (?, ?, ?, ?);",
                    (e["source_id"], e["target_id"], e["relation"], props_json),
                )
            edges_added += 1
        conn.commit()
    else:
        engine = engine_or_conn
        for n in nodes:
            engine.upsert_node(n["id"], n["type"], n["name"], n.get("properties"))
            node_ids.append(n["id"])

        for e in edges:
            if not attach_to_id and (e["source_id"] == "target_entity" or e["target_id"] == "target_entity"):
                continue
            engine.upsert_edge(e["source_id"], e["target_id"], e["relation"], e.get("properties"))
            edges_added += 1

    addr_id = next((n["id"] for n in nodes if n["type"] == "PostalAddress"), None)
    place_id = next((n["id"] for n in nodes if n["type"] == "Place"), None)

    return {
        "url": url,
        "nodes_added": len(nodes),
        "edges_added": edges_added,
        "node_ids": node_ids,
        "address_id": addr_id,
        "place_id": place_id,
    }


def main():
    import argparse
    import os
    import sys

    from graph_engine import GraphEngine

    parser = argparse.ArgumentParser(
        description="Parse and ingest places and street addresses into SQLite property graph from stdin or arguments."
    )
    parser.add_argument(
        "locations",
        nargs="*",
        help="One or more address/location strings. If omitted, reads line-by-line from stdin.",
    )
    parser.add_argument(
        "--db",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db"),
        help="Target SQLite graph database (default: graph.db)",
    )
    parser.add_argument(
        "--attach-to",
        dest="attach_to",
        help="Optional entity ID (Place, Person, CalendarEvent) to attach address to via :has_address or :located_at",
    )
    parser.add_argument(
        "--stream",
        default="stream_data_contacts_v1",
        help="Target stream_id for ingested nodes (default: stream_data_contacts_v1)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and display decomposed nodes and edges without writing to the database",
    )

    args = parser.parse_args()

    lines = []
    if args.locations:
        lines = args.locations
    else:
        if sys.stdin.isatty():
            print("📖 Reading places / addresses from stdin (one per line, press Ctrl+D when finished):", file=sys.stderr)
        for line in sys.stdin:
            line_str = line.strip()
            if line_str:
                lines.append(line_str)

    if not lines:
        print("No locations provided.", file=sys.stderr)
        return

    engine = None if args.dry_run else GraphEngine(args.db)
    total_nodes = 0
    total_edges = 0

    mode_label = "[DRY RUN] " if args.dry_run else ""
    print(f"📥 {mode_label}Processing {len(lines)} location(s)...")

    for idx, raw_loc in enumerate(lines, start=1):
        if args.dry_run:
            url, nodes, edges = build_location_graph(
                raw_loc, event_id=args.attach_to or "target_entity", stream_id=args.stream
            )
            print(f"\n--- Location {idx}: {raw_loc} ---")
            if url:
                print(f"  URL: {url}")
            for n in nodes:
                coords_str = ""
                if "latitude" in n.get("properties", {}):
                    coords_str = f" ({n['properties']['latitude']}, {n['properties']['longitude']})"
                print(f"  Node [{n['type']}]: {n['name']}{coords_str} (ID: {n['id']})")
            for e in edges:
                if not args.attach_to and (e["source_id"] == "target_entity" or e["target_id"] == "target_entity"):
                    continue
                print(f"  Edge: {e['source_id']} --[:{e['relation']}]--> {e['target_id']}")
            total_nodes += len(nodes)
            total_edges += len(edges)
        else:
            res = ingest_location_to_graph(engine, raw_loc, attach_to_id=args.attach_to, stream_id=args.stream)
            total_nodes += res["nodes_added"]
            total_edges += res["edges_added"]
            print(f"✓ [{idx}] {raw_loc}")
            print(f"   -> {res['nodes_added']} nodes, {res['edges_added']} edges ({', '.join(res['node_ids'])})")

    if engine:
        engine.close()

    print(f"\n✨ Ingestion complete: {total_nodes} nodes, {total_edges} edges processed.")


if __name__ == "__main__":
    main()
