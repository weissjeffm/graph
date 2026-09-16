#!/usr/bin/env python3
"""
iCalendar / vCal (.ics) Exporter & Property Graph Importer
Parses RFC 5545 iCalendar files into structured property graph datasets
conforming to the schema (Calendar, CalendarEvent, TimeRange, RecurrenceRule,
EventReminder, Person, EmailAddress, DomainName, Place),
validates against the database schema, and imports into the SQLite graph database.
"""

import argparse
from datetime import date, datetime, timedelta
import hashlib
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
import unicodedata

import icalendar
from graph_engine import GraphEngine

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
DEFAULT_OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "imports", "calendar_sample.json")
STREAM_ID = "stream_data_calendar_v1"

# Known person mappings for attendee reconciliation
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


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier from arbitrary unicode strings."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
    clean = re.sub(r'[^\w\s-]', '', norm).strip().lower()
    slug = re.sub(r'[-\s]+', '_', clean)
    return slug or "unnamed"


def format_iso_datetime(val: Any) -> Optional[str]:
    """Converts datetime or date objects to standard ISO strings."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat() + "T00:00:00"
    return str(val)


def normalize_ics_content(raw_bytes: bytes) -> bytes:
    """Normalizes mixed CRLF/LF line endings to prevent icalendar parsing errors."""
    return (
        raw_bytes
        .replace(b'\r\r\n', b'\r\n')
        .replace(b'\r\n', b'\n')
        .replace(b'\r', b'\n')
        .replace(b'\n', b'\r\n')
    )


def extract_email_address(raw_str: str) -> Tuple[Optional[str], Optional[str]]:
    """Extracts (email, display_name) from mailto or header-like string."""
    clean = raw_str.replace("mailto:", "").replace("MAILTO:", "").strip()
    match = re.search(r'([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)', clean)
    if match:
        email = match.group(1).lower()
        return email, None
    return None, None


def parse_calendar_file(file_path: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Parses .ics file into calendar name and raw event dicts."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"Calendar file not found: {file_path}")

    with open(file_path, "rb") as f:
        raw = f.read()

    normalized = normalize_ics_content(raw)
    cal = icalendar.Calendar.from_ical(normalized)

    cal_name = str(cal.get("X-WR-CALNAME") or cal.get("PRODID") or os.path.splitext(os.path.basename(file_path))[0])
    # Clean up name
    cal_name = re.sub(r'^-//.*//EN$', 'Primary Calendar', cal_name).strip() or "Calendar"

    events = []
    for component in cal.walk():
        if component.name != "VEVENT":
            continue

        uid = str(component.get("uid") or "")
        summary = str(component.get("summary") or "Untitled Event").strip()
        description = str(component.get("description") or "").strip()
        location = str(component.get("location") or "").strip()
        status = str(component.get("status") or "CONFIRMED").upper()

        # Dates & TimeRange
        dtstart_prop = component.get("dtstart")
        dtend_prop = component.get("dtend")
        duration_prop = component.get("duration")

        start_dt = dtstart_prop.dt if dtstart_prop else None
        end_dt = dtend_prop.dt if dtend_prop else None
        is_all_day = isinstance(start_dt, date) and not isinstance(start_dt, datetime)

        duration_sec: Optional[int] = None
        if start_dt and end_dt:
            if isinstance(start_dt, datetime) and isinstance(end_dt, datetime):
                duration_sec = int((end_dt - start_dt).total_seconds())
            elif isinstance(start_dt, date) and isinstance(end_dt, date):
                duration_sec = int((end_dt - start_dt).total_seconds())
        elif duration_prop:
            if hasattr(duration_prop, "dt") and isinstance(duration_prop.dt, timedelta):
                duration_sec = int(duration_prop.dt.total_seconds())

        # Recurrence (RRULE)
        rrule_prop = component.get("rrule")
        rrule_info: Optional[Dict[str, Any]] = None
        if rrule_prop:
            freq_raw = rrule_prop.get("FREQ")
            freq = str(freq_raw[0] if isinstance(freq_raw, list) else freq_raw) if freq_raw else "WEEKLY"
            interval_raw = rrule_prop.get("INTERVAL")
            interval = int(interval_raw[0] if isinstance(interval_raw, list) else interval_raw) if interval_raw else 1
            count_raw = rrule_prop.get("COUNT")
            count = int(count_raw[0] if isinstance(count_raw, list) else count_raw) if count_raw else None
            until_raw = rrule_prop.get("UNTIL")
            until = format_iso_datetime(until_raw[0] if isinstance(until_raw, list) else until_raw) if until_raw else None
            by_day_raw = rrule_prop.get("BYDAY")
            by_day = ",".join(str(d) for d in by_day_raw) if isinstance(by_day_raw, list) else (str(by_day_raw) if by_day_raw else None)
            rrule_info = {
                "frequency": freq,
                "interval": interval,
                "count": count,
                "until": until,
                "by_day": by_day
            }

        # Attendees
        attendees_raw = component.get("attendee")
        attendees_list = []
        if attendees_raw:
            raw_list = attendees_raw if isinstance(attendees_raw, list) else [attendees_raw]
            for att in raw_list:
                email_addr, _ = extract_email_address(str(att))
                cn = str(att.params.get("CN") or "") if hasattr(att, "params") else ""
                if email_addr or cn:
                    attendees_list.append({"email": email_addr, "name": cn})

        # Organizer
        organizer_raw = component.get("organizer")
        organizer_info: Optional[Dict[str, Any]] = None
        if organizer_raw:
            org_email, _ = extract_email_address(str(organizer_raw))
            org_cn = str(organizer_raw.params.get("CN") or "") if hasattr(organizer_raw, "params") else ""
            if org_email or org_cn:
                organizer_info = {"email": org_email, "name": org_cn}

        # Alarms / Reminders
        reminders = []
        for sub in component.subcomponents:
            if sub.name == "VALARM":
                trigger = sub.get("trigger")
                action = str(sub.get("action") or "DISPLAY").lower()
                mins_before = 15  # Default 15 min
                if trigger and hasattr(trigger, "dt") and isinstance(trigger.dt, timedelta):
                    total_sec = abs(int(trigger.dt.total_seconds()))
                    mins_before = total_sec // 60
                reminders.append({"minutes_before": mins_before, "method": action})

        events.append({
            "uid": uid,
            "summary": summary,
            "description": description,
            "location": location,
            "status": status,
            "is_all_day": is_all_day,
            "start_time": format_iso_datetime(start_dt),
            "end_dt": format_iso_datetime(end_dt),
            "duration_seconds": duration_sec,
            "rrule": rrule_info,
            "attendees": attendees_list,
            "organizer": organizer_info,
            "reminders": reminders
        })

    return cal_name, events


def build_calendar_graph(cal_name: str, events: List[Dict[str, Any]], limit: Optional[int] = None) -> Dict[str, Any]:
    """Builds Property Graph nodes and edges conforming to Calendar schema."""
    if limit is not None and limit > 0 and len(events) > limit:
        # Balanced sampling: ensure representation of recurring events, attendee meetings, and general events
        rrule_events = [e for e in events if e.get("rrule")]
        attendee_events = [e for e in events if e.get("attendees") and not e.get("rrule")]
        other_events = [e for e in events if not e.get("rrule") and not e.get("attendees")]

        n_rrule = min(10, len(rrule_events))
        n_att = min(20, len(attendee_events))
        n_rem = max(0, limit - n_rrule - n_att)

        selected = rrule_events[:n_rrule] + attendee_events[:n_att] + other_events[:n_rem]
        events = selected[:limit]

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

    # Calendar node
    calendar_id = f"calendar_{slugify(cal_name)}"
    add_node({
        "id": calendar_id,
        "type": "Calendar",
        "name": cal_name,
        "properties": {
            "name": cal_name,
            "is_primary": True
        }
    })

    for idx, ev in enumerate(events, start=1):
        raw_uid = ev["uid"] or f"cal_event_{idx}"
        uid_hash = hashlib.sha256(raw_uid.encode("utf-8")).hexdigest()[:12]
        event_id = f"cal_event_{uid_hash}"
        title = ev["summary"] or "Event"

        add_node({
            "id": event_id,
            "type": "CalendarEvent",
            "name": title,
            "properties": {
                "title": title,
                "description": ev["description"],
                "status": ev["status"],
                "is_all_day": ev["is_all_day"]
            }
        })
        add_edge(event_id, calendar_id, "part_of")

        # 1. Temporal TimeRange
        if ev["start_time"]:
            tr_key = f"{ev['start_time']}_{ev.get('end_dt', '')}"
            tr_hash = hashlib.sha256(tr_key.encode("utf-8")).hexdigest()[:10]
            timerange_id = f"timerange_{tr_hash}"
            tr_name = f"{ev['start_time']} - {ev.get('end_dt') or ''}".strip(" -")
            add_node({
                "id": timerange_id,
                "type": "TimeRange",
                "name": tr_name,
                "properties": {
                    "start_time": ev["start_time"],
                    "end_time": ev.get("end_dt"),
                    "duration_seconds": ev.get("duration_seconds")
                }
            })
            add_edge(event_id, timerange_id, "occurs_during")

        # 2. Recurrence Rule
        if ev.get("rrule"):
            rr = ev["rrule"]
            rrule_id = f"rrule_{uid_hash}"
            rr_name = f"Repeats {rr['frequency']}" + (f" (every {rr['interval']})" if rr.get("interval", 1) > 1 else "")
            add_node({
                "id": rrule_id,
                "type": "RecurrenceRule",
                "name": rr_name,
                "properties": {
                    "frequency": rr["frequency"],
                    "interval": rr.get("interval", 1),
                    "count": rr.get("count"),
                    "until": rr.get("until"),
                    "by_day": rr.get("by_day")
                }
            })
            add_edge(event_id, rrule_id, "repeats_with")

        # 3. Reminders / Alarms
        for r_idx, rem in enumerate(ev.get("reminders", []), start=1):
            rem_id = f"rem_{uid_hash}_{r_idx}"
            add_node({
                "id": rem_id,
                "type": "EventReminder",
                "name": f"{rem['minutes_before']}m before",
                "properties": {
                    "minutes_before": rem["minutes_before"],
                    "method": rem["method"]
                }
            })
            add_edge(event_id, rem_id, "has_reminder")

        # 4. Location / Place
        if ev.get("location"):
            loc_str = ev["location"]
            if not loc_str.startswith("http"):
                loc_id = f"place_{slugify(loc_str)[:30].strip('_')}"
                add_node({
                    "id": loc_id,
                    "type": "Place",
                    "name": loc_str,
                    "properties": {"name": loc_str}
                })
                add_edge(event_id, loc_id, "located_at")

        # Helper for linking a participant (organizer / attendee)
        def link_participant(p_data: Dict[str, Any], edge_rel: str):
            email = p_data.get("email")
            name = p_data.get("name") or (email.split("@")[0] if email else "Guest")

            person_id = None
            if name:
                person_id = KNOWN_PERSON_MAP.get(name.lower().strip())
                if not person_id:
                    person_id = f"person_{slugify(name)}"

            if person_id:
                parts = name.split(None, 1)
                first = parts[0] if parts else name
                last = parts[1] if len(parts) > 1 else ""
                add_node({
                    "id": person_id,
                    "type": "Person",
                    "name": name,
                    "properties": {
                        "name": name,
                        "first_name": first,
                        "last_name": last
                    }
                })
                add_edge(event_id, person_id, edge_rel)

            if email and "@" in email:
                email_id = f"email_{slugify(email)}"
                local_part, domain_part = email.split("@", 1)
                add_node({
                    "id": email_id,
                    "type": "EmailAddress",
                    "name": email,
                    "properties": {
                        "address": email,
                        "local_part": local_part,
                        "display_name": name
                    }
                })
                add_edge(event_id, email_id, edge_rel)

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

                if person_id:
                    add_edge(person_id, email_id, "reachable_by")

        # 5. Organizer
        if ev.get("organizer"):
            link_participant(ev["organizer"], "organized_by")

        # 6. Attendees
        for att in ev.get("attendees", []):
            link_participant(att, "has_attendee")

    dataset = {
        "name": f"{cal_name} Events",
        "description": f"Imported calendar schedule ({len(events)} events) with time ranges, recurrence rules, reminders, and attendees.",
        "stream_id": STREAM_ID,
        "nodes": nodes,
        "edges": edges
    }
    return dataset


def main():
    parser = argparse.ArgumentParser(description="iCalendar / vCal Exporter & Property Graph Importer")
    parser.add_argument("--file", "-f", required=True, help="Path to .ics file")
    parser.add_argument("--output", "-o", default=DEFAULT_OUTPUT, help="Output JSON dataset filepath")
    parser.add_argument("--db", "-d", default=DEFAULT_DB, help="Path to SQLite Property Graph database")
    parser.add_argument("--import-db", action="store_true", help="Directly import into SQLite database after validation")
    parser.add_argument("--check-only", action="store_true", help="Only validate against schema without writing files")
    parser.add_argument("--limit", "-l", type=int, default=None, help="Maximum number of calendar events to import")

    args = parser.parse_args()

    if not os.path.exists(args.file):
        print(f"Error: File not found: {args.file}", file=sys.stderr)
        sys.exit(1)

    print(f"📖 Reading calendar events from: {args.file}...")
    cal_name, events = parse_calendar_file(args.file)
    print(f"✓ Parsed calendar '{cal_name}' with {len(events)} events.")

    print("🔨 Transforming into Property Graph nodes and edges...")
    dataset = build_calendar_graph(cal_name, events, limit=args.limit)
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
    print("✨ Calendar import processing complete.")


if __name__ == "__main__":
    main()
