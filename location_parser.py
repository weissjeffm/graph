#!/usr/bin/env python3
"""
Location and Address Parser for Property Graph Ingestion.
Extracts structured Place and decomposed PostalAddress entities (Street, City,
StateOrProvince, PostalCode, Country) from calendar location strings.
"""

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

US_STATES: Dict[str, str] = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "DC": "District of Columbia",
}
STATE_BY_NAME: Dict[str, str] = {v.lower(): k for k, v in US_STATES.items()}

BR_STATES: Dict[str, str] = {
    "PR": "Parana", "SP": "Sao Paulo", "RJ": "Rio de Janeiro", "SC": "Santa Catarina",
    "RS": "Rio Grande do Sul", "MG": "Minas Gerais", "BA": "Bahia", "DF": "Distrito Federal",
}

KNOWN_CITIES: Dict[str, Tuple[str, str, str]] = {
    "chapel hill": ("Chapel Hill", "NC", "United States"),
    "durham": ("Durham", "NC", "United States"),
    "raleigh": ("Raleigh", "NC", "United States"),
    "cary": ("Cary", "NC", "United States"),
    "morrisville": ("Morrisville", "NC", "United States"),
    "apex": ("Apex", "NC", "United States"),
    "hillsborough": ("Hillsborough", "NC", "United States"),
    "holly springs": ("Holly Springs", "NC", "United States"),
    "charlotte": ("Charlotte", "NC", "United States"),
    "surf city": ("Surf City", "NC", "United States"),
    "elon": ("Elon", "NC", "United States"),
    "curitiba": ("Curitiba", "PR", "Brazil"),
    "sao paulo": ("São Paulo", "SP", "Brazil"),
    "florianopolis": ("Florianópolis", "SC", "Brazil"),
    "miami": ("Miami", "FL", "United States"),
    "new york": ("New York", "NY", "United States"),
    "oakland": ("Oakland", "CA", "United States"),
    "san francisco": ("San Francisco", "CA", "United States"),
    "washington dc": ("Washington DC", "DC", "United States"),
    "washington": ("Washington DC", "DC", "United States"),
}

KNOWN_PLACES: Dict[str, str] = {
    "international school of curitiba": "place_733f35eb",
    "high school gym": "place_gym",
    "new york city": "place_nyc",
    "san francisco": "place_sf",
    "curitiba": "place_curitiba",
}

STREET_PREFIX_PATTERN = re.compile(
    r"^(rua\b|r\.\s*|av\b|av\.\s*|avenida\b|estrada\b|rodovia\b|travessa\b|praca\b|praça\b|alameda\b|engenheiro\b|\d+\s*)",
    re.IGNORECASE,
)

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


def is_street_address_start(text: str) -> bool:
    """Returns True if the text starts like a street address."""
    s = text.strip()
    return bool(STREET_PREFIX_PATTERN.match(s))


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
        if not is_street_address_start(lines[0]):
            place_name = lines[0]
            address_str = ", ".join(lines[1:])
        else:
            address_str = ", ".join(lines)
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
        # Check for 'Venue Name, 123 Street Address...'
        m = re.match(r"^([^,]+),\s*(\d+\s+[A-Za-z0-9\s\.,-]+(?:,\s*[A-Za-z\s]+)?(?:,\s*[A-Z]{2}\b.*)?)$", loc)
        if m and not is_street_address_start(m.group(1)):
            place_name = m.group(1).strip()
            address_str = m.group(2).strip()
        else:
            # Check if entire string is an address vs place
            has_zip = bool(re.search(r"\b\d{5}(?:-\d{4})?\b", loc))
            has_cep = bool(re.search(r"\b\d{5}-?\d{3}\b", loc))
            starts_street = is_street_address_start(loc)
            has_state_suffix = bool(re.search(r",\s*(NC|CA|NY|FL|SC|VA|GA|PR|SP|RJ)\b", loc))

            if has_zip or has_cep or starts_street or has_state_suffix:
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
    """Decomposes an address string into street_line1, street_line2, city, state, postal_code, country."""
    raw = addr_str.strip().replace("\n", ", ")
    raw = re.sub(r"\s+", " ", raw)

    country: Optional[str] = None
    state: Optional[str] = None
    city: Optional[str] = None
    postal_code: Optional[str] = None
    street_line1: Optional[str] = None
    street_line2: Optional[str] = None

    # 1. Country extraction
    m_country = re.search(r"\b(USA|United States|Brazil|Brasil|UK|United Kingdom)\b", raw, re.IGNORECASE)
    if m_country:
        c_found = m_country.group(1).title()
        country = "United States" if c_found.upper() in ("USA", "UNITED STATES") else ("Brazil" if c_found.upper() in ("BRAZIL", "BRASIL") else c_found)
        raw = raw[:m_country.start()] + raw[m_country.end():]
        raw = raw.strip().rstrip(",").strip()

    # 2. Postal Code (BR CEP or US ZIP)
    m_cep = re.search(r"(?:CEP:?\s*)?(\b\d{5}-\d{3}\b|\b\d{8}\b)", raw)
    if m_cep:
        code_clean = m_cep.group(1)
        if len(code_clean) == 8 and "-" not in code_clean:
            code_clean = f"{code_clean[:5]}-{code_clean[5:]}"
        postal_code = code_clean
        raw = raw[:m_cep.start()] + raw[m_cep.end():]
        raw = raw.strip().rstrip(",").strip()
        if not country:
            country = "Brazil"

    m_zip = re.search(r"\b(\d{5}(?:-\d{4})?)\b", raw)
    if m_zip and not postal_code:
        postal_code = m_zip.group(1)
        raw = raw[:m_zip.start()] + raw[m_zip.end():]
        raw = raw.strip().rstrip(",").strip()
        if not country:
            country = "United States"

    # 3. State extraction
    for st_code in US_STATES.keys():
        m_st = re.search(rf"\b{st_code}\b", raw)
        if m_st:
            state = st_code
            raw = raw[:m_st.start()] + raw[m_st.end():]
            raw = raw.strip().rstrip(",").strip()
            if not country:
                country = "United States"
            break

    if not state:
        for st_code in BR_STATES.keys():
            m_st = re.search(rf"[-,\s]\s*{st_code}\b", raw)
            if m_st:
                state = st_code
                raw = raw[:m_st.start()] + raw[m_st.end():]
                raw = raw.strip().rstrip(",").strip()
                if not country:
                    country = "Brazil"
                break

    if not state:
        for name, code in STATE_BY_NAME.items():
            m_st = re.search(rf"\b{name}\b", raw, re.IGNORECASE)
            if m_st:
                state = code
                raw = raw[:m_st.start()] + raw[m_st.end():]
                raw = raw.strip().rstrip(",").strip()
                if not country:
                    country = "United States"
                break

    # 4. City extraction
    for c_name, (canonical_city, def_st, def_country) in KNOWN_CITIES.items():
        m_c = re.search(rf"[-,\s]\s*{c_name}\b|\b{c_name}\b", raw, re.IGNORECASE)
        if m_c:
            city = canonical_city
            if not state:
                state = def_st
            if not country:
                country = def_country
            raw = raw[:m_c.start()] + raw[m_c.end():]
            raw = raw.strip().strip(",").strip("-").strip()
            break

    raw = re.sub(r"[,;\-\s]+$", "", raw).strip()
    raw = re.sub(r"^[,;\-\s]+", "", raw).strip()

    # 5. Street lines
    parts = [p.strip() for p in re.split(r"[,–-]\s*", raw) if p.strip()]
    if parts:
        # If part 0 is just a street prefix without number, and part 1 is numeric (e.g. 'Rua X', '910')
        if len(parts) > 1 and not re.search(r"\d+", parts[0]) and re.match(r"^\d+", parts[1]):
            street_line1 = f"{parts[0]}, {parts[1]}"
            if len(parts) > 2:
                street_line2 = ", ".join(parts[2:])
        else:
            street_line1 = parts[0]
            if len(parts) > 1:
                street_line2 = ", ".join(parts[1:])
    else:
        street_line1 = addr_str.strip()

    return {
        "street_line1": street_line1 or addr_str.strip(),
        "street_line2": street_line2,
        "city": city,
        "state": state,
        "postal_code": postal_code,
        "country": country,
    }


def build_location_graph(
    raw_location: str,
    event_id: str,
    stream_id: str = "stream_data_calendar_v1",
) -> Tuple[Optional[str], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Parses a raw calendar location and generates Property Graph nodes and edges.
    Returns:
        (event_url, nodes, edges)
    """
    parsed = parse_calendar_location(raw_location)
    if parsed["is_virtual"]:
        return parsed.get("url"), [], []

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    place_name = parsed["place_name"]
    address_str = parsed["address_str"]

    place_id: Optional[str] = None
    addr_id: Optional[str] = None

    # 1. Place node
    if place_name:
        lookup_name = place_name.lower().strip()
        place_id = KNOWN_PLACES.get(lookup_name)
        if not place_id:
            place_id = f"place_{slugify(place_name)[:30].strip('_')}"

        nodes.append({
            "id": place_id,
            "type": "Place",
            "name": place_name,
            "properties": {
                "name": place_name,
                "stream_id": stream_id,
            },
        })
        edges.append({
            "source_id": event_id,
            "target_id": place_id,
            "relation": "located_at",
            "properties": {"stream_id": stream_id},
        })

    # 2. PostalAddress node and decomposition
    if address_str:
        comp = parse_address_components(address_str)
        s1 = comp["street_line1"] or address_str
        city = comp["city"]
        state = comp["state"]
        country = comp["country"]
        pc = comp["postal_code"]

        if city:
            addr_slug = f"{slugify(s1)[:25]}_{slugify(city)[:15]}".strip("_")
        else:
            addr_slug = slugify(s1)[:35].strip("_")
        addr_id = f"addr_{addr_slug}"

        display_name = f"{s1}, {city}" if city else s1
        addr_props: Dict[str, Any] = {
            "street_line1": s1,
            "address_type": "venue" if place_name else "event",
            "stream_id": stream_id,
        }
        if comp["street_line2"]:
            addr_props["street_line2"] = comp["street_line2"]

        nodes.append({
            "id": addr_id,
            "type": "PostalAddress",
            "name": display_name,
            "properties": addr_props,
        })

        # Link event to address
        edges.append({
            "source_id": event_id,
            "target_id": addr_id,
            "relation": "has_address",
            "properties": {"stream_id": stream_id},
        })

        # If place also created, link place to address
        if place_id:
            edges.append({
                "source_id": place_id,
                "target_id": addr_id,
                "relation": "has_address",
                "properties": {"stream_id": stream_id},
            })

        # Decompose Street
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
    engine: Any,
    raw_location: str,
    attach_to_id: Optional[str] = None,
    stream_id: str = "stream_data_contacts_v1",
) -> Dict[str, Any]:
    """
    Parses an address or venue string and directly upserts all decomposed nodes
    (Place, PostalAddress, Street, City, StateOrProvince, Country, PostalCode)
    and edges into the given GraphEngine database.

    If attach_to_id is provided:
    - If a Place node is created, links (attach_to_id)-[:located_at]->(Place).
    - If a PostalAddress node is created, links (attach_to_id)-[:has_address]->(PostalAddress).

    Returns:
        {"url": str or None, "nodes_added": int, "edges_added": int, "node_ids": List[str]}
    """
    temp_event_id = attach_to_id or "target_entity"
    url, nodes, edges = build_location_graph(raw_location, event_id=temp_event_id, stream_id=stream_id)

    node_ids: List[str] = []
    for n in nodes:
        engine.upsert_node(n["id"], n["type"], n["name"], n["properties"])
        node_ids.append(n["id"])

    edges_added = 0
    for e in edges:
        if not attach_to_id and (e["source_id"] == temp_event_id or e["target_id"] == temp_event_id):
            continue
        engine.upsert_edge(e["source_id"], e["target_id"], e["relation"], e.get("properties"))
        edges_added += 1

    return {
        "url": url,
        "nodes_added": len(nodes),
        "edges_added": edges_added,
        "node_ids": node_ids,
    }

