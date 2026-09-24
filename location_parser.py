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


US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC"
}

STREET_SUFFIXES_PATTERN = (
    r"(?:Street|St\.?|Avenue|Ave\.?|Boulevard|Blvd\.?|Road|Rd\.?|Drive|Dr\.?|Lane|Ln\.?|"
    r"Court|Ct\.?|Place|Pl\.?|Circle|Cir\.?|Way|Terrace|Ter\.?|Parkway|Pkwy\.?|Highway|Hwy\.?|Trail|Trl\.?)"
)


def clean_address_query(query: str) -> Tuple[str, Optional[str]]:
    """
    Cleans up vCard backslashes, door/gate codes, secondary unit designators
    (suite, apt, sala, andar, casa no) and 'CEP:' / 'ZIP:' prefixes before querying
    geocoders. Returns (cleaned_query, unit_string).
    """
    if not query:
        return "", None

    # Strip whole door/gate instruction lines (leading, trailing, or embedded)
    s = re.sub(r"(?im)(?:\\n|\r?\n|^)\s*\d{3,5}\s+(?:door|gate)\b.*?(?:\\n|\r?\n|$)", " ", query)
    # Unescape vCard backslashes and raw newlines
    s = s.replace("\\,", ",").replace("\\n", " ").replace("\n", ", ")
    s = re.sub(r"\b\d{3,5}\s+door\s*#?\s*\d*\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bdoor\s*#\s*\d+\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\([^\)]*door[^\)]*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*\(laguna\)", "", s, flags=re.IGNORECASE)

    unit: Optional[str] = None
    m_unit = re.search(
        r"[-,\s]*(?:sala|apt\.?|apto|suite|ste\.?|andar|bloco|room|rm\.?|unit|casa(?:\s*n[ºo°]?)?)\s*#?\s*([^\s,]+(?:\s+e\s+[^\s,]+|\s+[A-Za-z]\b)?)",
        s,
        re.IGNORECASE,
    )
    if not m_unit:
        m_unit = re.search(r"[-,\s]*#\s*([0-9a-zA-Z-]+)", s)

    if m_unit:
        unit = m_unit.group(0).strip(" -,\t\r\n")

    cleaned = re.sub(
        r"[-,\s]*(?:sala|apt\.?|apto|suite|ste\.?|andar|bloco|room|rm\.?|unit|casa(?:\s*n[ºo°]?)?)\s*#?\s*[^\s,]+(?:\s+e\s+[^\s,]+|\s+[A-Za-z]\b)?",
        "",
        s,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[-,\s]*#\s*[0-9a-zA-Z-]+", "", cleaned)
    cleaned = re.sub(r"\b(cep|zip|postal|code)\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -,\t\r\n")
    return cleaned, unit


def regex_parse_fallback(query: str, unit: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Heuristic regex parser for US and common international address strings when
    online geocoding is unavailable, times out, or fails to resolve.
    """
    if not query:
        return None
    s = query.replace("\\,", ",").replace("\\n", " ").replace("\n", ", ")
    s = re.sub(r"\s+", " ", s).strip(" ,")

    # 1. Street with suffix + City + State + ZIP (e.g. '1564 Dale Ave San Mateo CA 94401')
    p1 = rf"^(.*?\b{STREET_SUFFIXES_PATTERN})\s*(?:,\s*|\s+)([A-Za-z\s\.]+?)(?:,\s*|\s+)\b([A-Za-z]{{2}})\b(?:\s+(\d{{5}}(?:-\d{{4}})?))?\s*$"
    m1 = re.search(p1, s, re.IGNORECASE)
    if m1 and m1.group(3).upper() in US_STATE_CODES:
        return {
            "place_name": None,
            "street_line1": m1.group(1).strip(" ,"),
            "street_line2": unit,
            "district": None,
            "city": m1.group(2).strip(" ,"),
            "state": m1.group(3).upper(),
            "postal_code": m1.group(4),
            "country": "United States",
            "country_code": "US",
            "latitude": None,
            "longitude": None,
        }

    # 2. Comma separated: Street, City, State ZIP (e.g. '112 Lynwood Place, Chapel Hill NC')
    p2 = r"^(.*?),\s*([A-Za-z\s\.]+?)(?:,\s*|\s+)\b([A-Za-z]{2})\b(?:\s+(\d{5}(?:-\d{4})?))?\s*$"
    m2 = re.search(p2, s, re.IGNORECASE)
    if m2 and m2.group(3).upper() in US_STATE_CODES:
        return {
            "place_name": None,
            "street_line1": m2.group(1).strip(" ,"),
            "street_line2": unit,
            "district": None,
            "city": m2.group(2).strip(" ,"),
            "state": m2.group(3).upper(),
            "postal_code": m2.group(4),
            "country": "United States",
            "country_code": "US",
            "latitude": None,
            "longitude": None,
        }

    # 3. City, State ZIP without street (e.g. 'San Mateo, CA 94401')
    p3 = r"^\s*([A-Za-z\s\.]+?)(?:,\s*|\s+)\b([A-Za-z]{2})\b(?:\s+(\d{5}(?:-\d{4})?))?\s*$"
    m3 = re.search(p3, s, re.IGNORECASE)
    if m3 and m3.group(2).upper() in US_STATE_CODES:
        return {
            "place_name": None,
            "street_line1": None,
            "street_line2": unit,
            "district": None,
            "city": m3.group(1).strip(" ,"),
            "state": m3.group(2).upper(),
            "postal_code": m3.group(3),
            "country": "United States",
            "country_code": "US",
            "latitude": None,
            "longitude": None,
        }

    # 4. Postal Code detection (e.g. Brazilian CEP or US ZIP)
    m_zip = re.search(r"\b(\d{5}(?:-\d{4})?|\d{5}-\d{3})\b", s)
    if m_zip:
        code = m_zip.group(1)
        is_br = "-" in code and len(code) == 9
        return {
            "place_name": None,
            "street_line1": s,
            "street_line2": unit,
            "district": None,
            "city": None,
            "state": None,
            "postal_code": code,
            "country": "Brasil" if is_br else ("United States" if len(code) in (5, 10) else None),
            "country_code": "BR" if is_br else ("US" if len(code) in (5, 10) else None),
            "latitude": None,
            "longitude": None,
        }

    return None


@lru_cache(maxsize=1024)
def geocode_address(query: str) -> Optional[Dict[str, Any]]:
    """
    Uses geopy (Photon first for speed, falling back to Nominatim, with progressive relaxation
    and regex parsing fallback) to resolve an address or place into structured components.
    """
    if not query or not query.strip():
        return None

    cleaned_q, extracted_unit = clean_address_query(query)
    if not cleaned_q:
        return None

    # Form progressive relaxation candidates
    candidates = [cleaned_q]
    if cleaned_q != query:
        candidates.append(query)
    # If starts with house number, try candidate dropping house number
    m_hn = re.match(r"^\d+\s+(.+)$", cleaned_q)
    if m_hn:
        candidates.append(m_hn.group(1))
    # If comma separated, try dropping the first segment
    parts = [p.strip() for p in cleaned_q.split(",") if p.strip()]
    if len(parts) > 1:
        candidates.append(", ".join(parts[1:]))
        if len(parts) > 2:
            candidates.append(", ".join(parts[-2:]))

    seen_cand = set()
    unique_candidates = []
    for c in candidates:
        c_clean = c.strip(" ,")
        if c_clean and c_clean not in seen_cand:
            seen_cand.add(c_clean)
            unique_candidates.append(c_clean)

    res: Optional[Dict[str, Any]] = None
    coords: Optional[Tuple[float, float]] = None
    is_photon = False

    # 1. Try Photon first (isolated try/except)
    try:
        from geopy.geocoders import Photon

        photon = Photon(user_agent="graph_node/1.0", timeout=5)
        for cand in unique_candidates:
            try:
                loc = photon.geocode(cand, exactly_one=True)
                if loc:
                    res = loc.raw.get("properties", {})
                    coords = (loc.latitude, loc.longitude)
                    is_photon = True
                    break
            except Exception:
                pass
    except Exception:
        pass

    # 2. If Photon failed, try Nominatim (isolated try/except)
    if not res:
        try:
            from geopy.geocoders import Nominatim

            nominatim = Nominatim(user_agent="graph_node/1.0", timeout=5)
            for cand in unique_candidates:
                try:
                    loc = nominatim.geocode(cand, addressdetails=True)
                    if loc:
                        res = loc.raw.get("address", {})
                        coords = (loc.latitude, loc.longitude)
                        is_photon = False
                        break
                except Exception:
                    pass
        except Exception:
            pass

    # 3. If online geocoding failed or returned nothing, try regex heuristic fallback
    if not res:
        fallback = regex_parse_fallback(query, extracted_unit)
        if fallback:
            return fallback
        return None

    if is_photon:
        street = res.get("street")
        num = res.get("housenumber")
        full_street = f"{num} {street}".strip() if num and street else (street or num)
        name = res.get("name")

        res_type = str(res.get("type") or "").lower()
        district = res.get("district") or res.get("suburb") or res.get("locality")
        city = (
            res.get("city")
            or res.get("town")
            or res.get("village")
            or res.get("municipality")
            or res.get("county")
        )
        if not city and res_type in ("city", "town", "village", "municipality") and name:
            city = name
        elif not city and district:
            city = district
            district = None

        if city and district and city.strip().lower() == district.strip().lower():
            district = None

        place_name = (
            name
            if (name and name != full_street and name != street and name != city and name != district)
            else None
        )

        state = res.get("state")
        postal_code = res.get("postcode")
        country = res.get("country")
        country_code = res.get("countrycode", "").upper() if res.get("countrycode") else None

        return {
            "place_name": place_name,
            "street_line1": full_street or (name if not place_name else None) or cleaned_q,
            "street_line2": extracted_unit,
            "district": district,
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

        district = (
            res.get("suburb")
            or res.get("neighbourhood")
            or res.get("quarter")
            or res.get("city_district")
        )
        city = (
            res.get("city")
            or res.get("town")
            or res.get("municipality")
            or res.get("village")
            or res.get("county")
        )
        if not city and district:
            city = district
            district = None

        if city and district and city.strip().lower() == district.strip().lower():
            district = None

        state = res.get("state") or res.get("province") or res.get("region")
        postal_code = res.get("postcode")
        country = res.get("country")
        country_code = res.get("country_code", "").upper() if res.get("country_code") else None

        return {
            "place_name": place_name,
            "street_line1": full_street or cleaned_q,
            "street_line2": extracted_unit,
            "district": district,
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
            "district": geo.get("district"),
            "city": geo.get("city"),
            "state": geo.get("state"),
            "postal_code": geo.get("postal_code"),
            "country": geo.get("country"),
        }

    # Fallback if offline or unresolved
    return {
        "street_line1": addr_str.strip(),
        "street_line2": None,
        "district": None,
        "city": None,
        "state": None,
        "postal_code": None,
        "country": None,
    }


def build_location_graph(
    raw_location: str,
    event_id: Optional[str] = None,
    stream_id: str = "stream_data_calendar_v1",
    target_address_id: Optional[str] = None,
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
        if event_id and event_id != target_address_id:
            edges.append({
                "source_id": target_entity_id,
                "target_id": place_id,
                "relation": "located_at",
                "properties": {"stream_id": stream_id},
            })

    # 2. PostalAddress node and decomposition
    s1 = (geo.get("street_line1") if geo else None) or address_str
    district = geo.get("district") if geo else None
    city = geo.get("city") if geo else None
    state = geo.get("state") if geo else None
    country = geo.get("country") if geo else None
    pc = geo.get("postal_code") if geo else None
    unit = geo.get("street_line2") if geo else None

    if s1 or city or target_address_id:
        if target_address_id:
            addr_id = target_address_id
        elif city:
            addr_slug = f"{slugify(s1)[:25]}_{slugify(city)[:15]}".strip("_")
            addr_id = f"addr_{addr_slug}"
        else:
            addr_slug = slugify(s1)[:35].strip("_")
            addr_id = f"addr_{addr_slug}"

        # Construct readable display name: street, unit, district, city
        name_parts = []
        if s1:
            name_parts.append(s1)
        if unit and unit not in s1:
            name_parts.append(unit)
        if district and district not in s1:
            name_parts.append(district)
        if city and city not in s1 and (not district or city.lower() != district.lower()):
            name_parts.append(city)
        display_name = ", ".join(name_parts) if name_parts else (s1 or address_str)

        addr_props: Dict[str, Any] = {
            "street_line1": s1,
            "address_type": "venue" if place_name else "event",
            "stream_id": stream_id,
        }
        if unit:
            addr_props["street_line2"] = unit
            addr_props["unit"] = unit
        if district:
            addr_props["district"] = district
        if geo:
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

        if event_id and event_id != addr_id:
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
        city_id: Optional[str] = None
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

        # Decompose Neighborhood
        neighborhood_id: Optional[str] = None
        if district:
            neighborhood_id = f"neighborhood_{slugify(district)}"
            nodes.append({
                "id": neighborhood_id,
                "type": "Neighborhood",
                "name": district,
                "properties": {"name": district, "stream_id": stream_id},
            })
            edges.append({
                "source_id": addr_id,
                "target_id": neighborhood_id,
                "relation": "composed_of",
                "properties": {"stream_id": stream_id},
            })
            if city_id:
                edges.append({
                    "source_id": neighborhood_id,
                    "target_id": city_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })

        # Decompose State
        state_id: Optional[str] = None
        if state:
            state_id = f"state_{slugify(state)}"
            nodes.append({
                "id": state_id,
                "type": "StateOrProvince",
                "name": state,
                "properties": {"name": state, "code": state, "stream_id": stream_id},
            })
            if city_id:
                edges.append({
                    "source_id": city_id,
                    "target_id": state_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })
            elif neighborhood_id:
                edges.append({
                    "source_id": neighborhood_id,
                    "target_id": state_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })
            else:
                edges.append({
                    "source_id": addr_id,
                    "target_id": state_id,
                    "relation": "composed_of",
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
            if state_id:
                edges.append({
                    "source_id": state_id,
                    "target_id": country_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })
            elif city_id:
                edges.append({
                    "source_id": city_id,
                    "target_id": country_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })
            elif neighborhood_id:
                edges.append({
                    "source_id": neighborhood_id,
                    "target_id": country_id,
                    "relation": "part_of",
                    "properties": {"stream_id": stream_id},
                })
            else:
                edges.append({
                    "source_id": addr_id,
                    "target_id": country_id,
                    "relation": "composed_of",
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
    If attach_to_id is an existing PostalAddress node, normalizes it in place.
    """
    if isinstance(attach_to_id, str) and attach_to_id.strip().lower() in ("none", "null", ""):
        attach_to_id = None

    target_is_address = False
    if attach_to_id:
        conn_check = engine_or_conn if isinstance(engine_or_conn, sqlite3.Connection) else getattr(engine_or_conn, "conn", None)
        if conn_check:
            row = conn_check.execute("SELECT type FROM nodes WHERE id = ? LIMIT 1;", (attach_to_id,)).fetchone()
            if row:
                ntype = row[0] if isinstance(row, tuple) else row["type"]
                if ntype == "PostalAddress":
                    target_is_address = True
            else:
                attach_to_id = None
        elif hasattr(engine_or_conn, "get_node"):
            n = engine_or_conn.get_node(attach_to_id)
            if n:
                if n.get("type") == "PostalAddress":
                    target_is_address = True
            else:
                attach_to_id = None

    target_addr = attach_to_id if target_is_address else None
    url, nodes, edges = build_location_graph(
        raw_location,
        event_id=attach_to_id if not target_is_address else None,
        stream_id=stream_id,
        target_address_id=target_addr,
    )

    node_ids: List[str] = []
    edges_added = 0

    if isinstance(engine_or_conn, sqlite3.Connection):
        conn = engine_or_conn
        # If normalizing existing address, clean up legacy un-normalized Street composed_of edges
        if target_is_address:
            new_streets = [n["id"] for n in nodes if n["type"] == "Street"]
            if new_streets:
                conn.execute(
                    """
                    DELETE FROM edges
                    WHERE source_id = ?
                    AND relation = 'composed_of'
                    AND target_id IN (SELECT id FROM nodes WHERE type = 'Street' AND id NOT IN (%s));
                    """ % ",".join("?" for _ in new_streets),
                    [attach_to_id] + new_streets,
                )
            new_neighborhoods = [n["id"] for n in nodes if n["type"] == "Neighborhood"]
            if new_neighborhoods:
                conn.execute(
                    """
                    DELETE FROM edges
                    WHERE source_id = ?
                    AND relation = 'composed_of'
                    AND target_id IN (SELECT id FROM nodes WHERE type = 'Neighborhood' AND id NOT IN (%s));
                    """ % ",".join("?" for _ in new_neighborhoods),
                    [attach_to_id] + new_neighborhoods,
                )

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
        if target_is_address and hasattr(engine, "conn"):
            new_streets = [n["id"] for n in nodes if n["type"] == "Street"]
            if new_streets:
                engine.conn.execute(
                    """
                    DELETE FROM edges
                    WHERE source_id = ?
                    AND relation = 'composed_of'
                    AND target_id IN (SELECT id FROM nodes WHERE type = 'Street' AND id NOT IN (%s));
                    """ % ",".join("?" for _ in new_streets),
                    [attach_to_id] + new_streets,
                )
            new_neighborhoods = [n["id"] for n in nodes if n["type"] == "Neighborhood"]
            if new_neighborhoods:
                engine.conn.execute(
                    """
                    DELETE FROM edges
                    WHERE source_id = ?
                    AND relation = 'composed_of'
                    AND target_id IN (SELECT id FROM nodes WHERE type = 'Neighborhood' AND id NOT IN (%s));
                    """ % ",".join("?" for _ in new_neighborhoods),
                    [attach_to_id] + new_neighborhoods,
                )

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
    street_val = next((n["name"] for n in nodes if n["type"] == "Street"), None)
    neighborhood_val = next((n["name"] for n in nodes if n["type"] == "Neighborhood"), None)
    city_val = next((n["name"] for n in nodes if n["type"] == "City"), None)
    state_val = next((n["name"] for n in nodes if n["type"] == "StateOrProvince"), None)
    country_val = next((n["name"] for n in nodes if n["type"] == "Country"), None)
    pc_val = next((n["name"] for n in nodes if n["type"] == "PostalCode"), None)

    return {
        "url": url,
        "nodes_added": len(nodes),
        "edges_added": edges_added,
        "node_ids": node_ids,
        "address_id": addr_id or target_addr,
        "place_id": place_id,
        "street": street_val,
        "district": neighborhood_val,
        "city": city_val,
        "state": state_val,
        "postal_code": pc_val,
        "country": country_val,
    }


def normalize_address_node(
    engine_or_conn: Any,
    address_id: str,
    stream_id: str = "stream_data_contacts_v1",
) -> Optional[Dict[str, Any]]:
    """
    Normalizes a single existing PostalAddress node in the graph, extracting
    its address components and attaching missing City, State, Country, PostalCode, and Street nodes.
    """
    conn = engine_or_conn if isinstance(engine_or_conn, sqlite3.Connection) else getattr(engine_or_conn, "conn", None)
    if not conn:
        return None

    row = conn.execute(
        "SELECT id, name, properties FROM nodes WHERE id = ? AND type = 'PostalAddress';",
        (address_id,),
    ).fetchone()
    if not row:
        # Check if address_id matches name or street_line1
        row = conn.execute(
            """
            SELECT id, name, properties FROM nodes
            WHERE type = 'PostalAddress'
            AND (name = ? OR json_extract(properties, '$.street_line1') = ?)
            LIMIT 1;
            """,
            (address_id, address_id),
        ).fetchone()
        if not row:
            # Treat address_id as a raw query to ingest
            return ingest_location_to_graph(engine_or_conn, address_id, stream_id=stream_id)

    matched_id = row[0] if isinstance(row, tuple) else row["id"]
    raw_name = row[1] if isinstance(row, tuple) else row["name"]
    props_raw = row[2] if isinstance(row, tuple) else row["properties"]
    props = json.loads(props_raw) if isinstance(props_raw, str) else (props_raw or {})

    s1 = props.get("street_line1")
    s2 = props.get("street_line2") or props.get("unit")
    city_row = conn.execute(
        """
        SELECT c.name FROM edges e
        JOIN nodes c ON e.target_id = c.id
        WHERE e.source_id = ? AND c.type = 'City'
        LIMIT 1;
        """,
        (matched_id,),
    ).fetchone()
    connected_city = (city_row[0] if isinstance(city_row, tuple) else city_row["name"]) if city_row else None

    q_parts = []
    if s1:
        q_parts.append(s1)
    if s2 and s2 not in (s1 or ""):
        q_parts.append(s2)
    if connected_city and connected_city not in (s1 or ""):
        q_parts.append(connected_city)

    raw_addr = ", ".join(q_parts) if q_parts else (props.get("street_line1") or raw_name or address_id)
    if not raw_addr:
        return None

    return ingest_location_to_graph(engine_or_conn, raw_addr, attach_to_id=matched_id, stream_id=stream_id)


def normalize_all_addresses(
    engine_or_conn: Any,
    stream_id: str = "stream_data_contacts_v1",
) -> Dict[str, Any]:
    """
    Finds all PostalAddress nodes in the graph that lack a connection to a City node,
    and normalizes them in place.
    """
    conn = engine_or_conn if isinstance(engine_or_conn, sqlite3.Connection) else getattr(engine_or_conn, "conn", None)
    if not conn:
        return {"addresses_normalized": 0, "nodes_created": 0, "edges_created": 0}

    # Find PostalAddress nodes without outgoing edge to City
    q = """
    SELECT a.id, a.name, a.properties
    FROM nodes a
    WHERE a.type = 'PostalAddress'
    AND NOT EXISTS (
        SELECT 1 FROM edges e
        JOIN nodes c ON e.target_id = c.id
        WHERE e.source_id = a.id AND c.type = 'City'
    );
    """
    rows = conn.execute(q).fetchall()
    total_normalized = 0
    total_nodes = 0
    total_edges = 0

    for r in rows:
        aid = r[0] if isinstance(r, tuple) else r["id"]
        res = normalize_address_node(engine_or_conn, aid, stream_id=stream_id)
        if res:
            total_normalized += 1
            total_nodes += res.get("nodes_added", 0)
            total_edges += res.get("edges_added", 0)

    return {
        "addresses_normalized": total_normalized,
        "nodes_created": total_nodes,
        "edges_created": total_edges,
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
