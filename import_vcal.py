#!/usr/bin/env python3
"""
iCalendar / vCal (.ics) Exporter & Property Graph Importer
Parses RFC 5545 iCalendar files into structured property graph datasets
conforming to the schema (Calendar, CalendarEvent, TimeRange, RecurrenceRule,
EventReminder, Person, EmailAddress, DomainName, Place),
validates against the database schema, and imports into the SQLite graph database.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import icalendar

from graph_engine import GraphEngine
from location_parser import build_location_graph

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
    "gus weiss": "person_leo",
    "gus": "person_leo",
    "andressa bettega": "person_andressa_bettega",
    "sueder venancio": "person_sueder_venancio",
    "coach dave": "person_coach_dave",
    "maya lin": "person_maya",
}

CANONICAL_PERSON_NAMES = {
    "person_me": ("Jeff Weiss", "Jeff", "Weiss"),
    "person_danielle_duma": ("Danielle Duma", "Danielle", "Duma"),
    "person_serena": ("Serena Weiss", "Serena", "Weiss"),
    "person_leo": ("Gustavo Weiss", "Gustavo", "Weiss"),
}

DAY_CODE_MAP = {
    "MO": ("Monday", "day_monday", 1),
    "TU": ("Tuesday", "day_tuesday", 2),
    "WE": ("Wednesday", "day_wednesday", 3),
    "TH": ("Thursday", "day_thursday", 4),
    "FR": ("Friday", "day_friday", 5),
    "SA": ("Saturday", "day_saturday", 6),
    "SU": ("Sunday", "day_sunday", 7),
}

FREQ_UNIT_MAP = {
    "DAILY": ("day", "unit_day"),
    "WEEKLY": ("week", "unit_week"),
    "MONTHLY": ("month", "unit_month"),
    "YEARLY": ("year", "unit_year"),
    "HOURLY": ("hour", "unit_hour"),
}


def slugify(text: str) -> str:
    """Creates a clean ASCII snake_case identifier from arbitrary unicode strings."""
    if not text:
        return "unnamed"
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"[^\w\s-]", "", norm).strip().lower()
    slug = re.sub(r"[-\s]+", "_", clean)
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
    return raw_bytes.replace(b"\r\r\n", b"\r\n").replace(b"\r\n", b"\n").replace(b"\r", b"\n").replace(b"\n", b"\r\n")


def extract_email_address(raw_str: str) -> Tuple[Optional[str], Optional[str]]:
    """Extracts (email, display_name) from mailto or header-like string."""
    clean = raw_str.replace("mailto:", "").replace("MAILTO:", "").strip()
    match = re.search(r"([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)", clean)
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
    cal_name = re.sub(r"^-//.*//EN$", "Primary Calendar", cal_name).strip() or "Calendar"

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
            rrule_obj = rrule_prop[0] if isinstance(rrule_prop, list) else rrule_prop
            freq_raw = rrule_obj.get("FREQ") if hasattr(rrule_obj, "get") else None
            freq = str(freq_raw[0] if isinstance(freq_raw, list) else freq_raw) if freq_raw else "WEEKLY"
            interval_raw = rrule_obj.get("INTERVAL") if hasattr(rrule_obj, "get") else None
            interval = int(interval_raw[0] if isinstance(interval_raw, list) else interval_raw) if interval_raw else 1
            count_raw = rrule_obj.get("COUNT") if hasattr(rrule_obj, "get") else None
            count = int(count_raw[0] if isinstance(count_raw, list) else count_raw) if count_raw else None
            until_raw = rrule_obj.get("UNTIL") if hasattr(rrule_obj, "get") else None
            until = (
                format_iso_datetime(until_raw[0] if isinstance(until_raw, list) else until_raw) if until_raw else None
            )
            by_day_raw = rrule_obj.get("BYDAY") if hasattr(rrule_obj, "get") else None
            by_day = (
                ",".join(str(d) for d in by_day_raw)
                if isinstance(by_day_raw, list)
                else (str(by_day_raw) if by_day_raw else None)
            )
            rrule_info = {"frequency": freq, "interval": interval, "count": count, "until": until, "by_day": by_day}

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

        events.append(
            {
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
                "reminders": reminders,
            }
        )

    return cal_name, events


def build_calendar_graph(
    cal_name: str, events: List[Dict[str, Any]], limit: Optional[int] = None, most_recent: bool = True
) -> Dict[str, Any]:
    """Builds Property Graph nodes and edges conforming to Calendar schema."""
    if most_recent:
        events.sort(key=lambda e: str(e.get("start_time") or ""), reverse=True)

    if limit is not None and limit > 0 and len(events) > limit:
        events = events[:limit]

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
            edges.append({"source_id": src, "target_id": tgt, "relation": rel, "properties": edge_props})

    # Calendar nodes
    default_cal_id = f"calendar_{slugify(cal_name)}"
    add_node(
        {"id": default_cal_id, "type": "Calendar", "name": cal_name, "properties": {"name": cal_name, "is_primary": True}}
    )

    for idx, ev in enumerate(events, start=1):
        cur_cal_name = ev.get("_cal_name") or cal_name
        cur_cal_id = f"calendar_{slugify(cur_cal_name)}"
        if cur_cal_id != default_cal_id:
            add_node(
                {"id": cur_cal_id, "type": "Calendar", "name": cur_cal_name, "properties": {"name": cur_cal_name, "is_primary": False}}
            )

    for idx, ev in enumerate(events, start=1):
        cur_cal_name = ev.get("_cal_name") or cal_name
        calendar_id = f"calendar_{slugify(cur_cal_name)}"
        raw_uid = ev["uid"] or f"cal_event_{idx}"
        uid_hash = hashlib.sha256(raw_uid.encode("utf-8")).hexdigest()[:12]
        event_id = f"cal_event_{uid_hash}"
        title = ev["summary"] or "Event"

        event_props = {
            "title": title,
            "description": ev["description"],
            "status": ev["status"],
            "is_all_day": ev["is_all_day"],
        }
        if ev.get("start_time"):
            event_props["time_range"] = {
                "start": ev["start_time"],
                "end": ev.get("end_dt") or ev["start_time"],
            }
            event_props["start_time"] = ev["start_time"]
            if ev.get("end_dt"):
                event_props["end_time"] = ev.get("end_dt")
            if ev.get("duration_seconds"):
                event_props["duration_seconds"] = ev.get("duration_seconds")

        add_node(
            {
                "id": event_id,
                "type": "CalendarEvent",
                "name": title,
                "properties": event_props,
            }
        )
        add_edge(event_id, calendar_id, "part_of")

        # 1. Recurrence Rule
        if ev.get("rrule"):
            rr = ev["rrule"]
            rrule_id = f"rrule_{uid_hash}"
            count_val = rr.get("count")
            until_val = rr.get("until")
            freq_raw = str(rr.get("frequency") or "WEEKLY").upper()
            interval_val = int(rr.get("interval") or 1)
            by_day_raw = rr.get("by_day")

            rrule_props: Dict[str, Any] = {}
            if count_val is not None:
                rrule_props["count"] = count_val
            if until_val is not None:
                rrule_props["until"] = until_val

            cadence_target = None
            cadence_desc = ""

            if by_day_raw:
                day_codes = [c.strip().upper() for c in str(by_day_raw).split(",") if c.strip().upper() in DAY_CODE_MAP]
                day_codes.sort(key=lambda c: DAY_CODE_MAP[c][2])
                if day_codes:
                    day_names = [DAY_CODE_MAP[c][0] for c in day_codes]
                    slug_days = "_".join(c.lower() for c in day_codes)
                    pattern_id = f"weekday_recurrence_{slug_days}"
                    pattern_name = ", ".join(day_names)
                    add_node(
                        {
                            "id": pattern_id,
                            "type": "WeekdayRecurrence",
                            "name": pattern_name,
                            "properties": {"name": pattern_name},
                        }
                    )
                    for c in day_codes:
                        d_name, d_id, d_num = DAY_CODE_MAP[c]
                        add_node(
                            {
                                "id": d_id,
                                "type": "DayOfWeek",
                                "name": d_name,
                                "properties": {"name": d_name, "iso_code": c, "day_number": d_num},
                            }
                        )
                        add_edge(d_id, pattern_id, "part_of")
                    cadence_target = pattern_id
                    cadence_desc = pattern_name

            if not cadence_target:
                unit_name, unit_id = FREQ_UNIT_MAP.get(freq_raw, ("day", "unit_day"))
                add_node(
                    {
                        "id": unit_id,
                        "type": "TimeUnit",
                        "name": unit_name,
                        "properties": {"name": unit_name},
                    }
                )
                int_id = f"interval_{interval_val}_{unit_name}" if interval_val == 1 else f"interval_{interval_val}_{unit_name}s"
                int_name = f"{interval_val} {unit_name}" if interval_val == 1 else f"{interval_val} {unit_name}s"
                add_node(
                    {
                        "id": int_id,
                        "type": "TimeInterval",
                        "name": int_name,
                        "properties": {"amount": interval_val, "unit": unit_name},
                    }
                )
                add_edge(int_id, unit_id, "has_unit")
                cadence_target = int_id
                cadence_desc = int_name

            suffix = ""
            if count_val is not None:
                suffix = f" (x{count_val})"
            elif until_val is not None:
                suffix = f" (until {str(until_val)[:10]})"
            rrule_name = f"Repeats every {cadence_desc}{suffix}"

            add_node(
                {
                    "id": rrule_id,
                    "type": "RecurrenceRule",
                    "name": rrule_name,
                    "properties": rrule_props,
                }
            )
            add_edge(event_id, rrule_id, "repeats_with")
            if cadence_target:
                add_edge(rrule_id, cadence_target, "every")

        # 2. Reminders / Alarms (canonical enum singletons)
        for rem in ev.get("reminders", []):
            mins_before = rem.get("minutes_before", 15)
            action = rem.get("method") or "display"
            rem_id = f"reminder_{mins_before}m"
            add_node(
                {
                    "id": rem_id,
                    "type": "EventReminder",
                    "name": f"{mins_before} minutes before",
                    "properties": {"minutes_before": mins_before, "method": action},
                }
            )
            add_edge(event_id, rem_id, "has_reminder")

        # 3. Location / Place / PostalAddress decomposition
        if ev.get("location"):
            loc_str = ev["location"]
            loc_url, loc_nodes, loc_edges = build_location_graph(loc_str, event_id, stream_id=STREAM_ID)
            if loc_url and "url" not in ev:
                ev["url"] = loc_url
            for ln in loc_nodes:
                add_node(ln)
            for le in loc_edges:
                add_edge(le["source_id"], le["target_id"], le["relation"], le.get("properties"))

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
                if person_id in CANONICAL_PERSON_NAMES:
                    full_name, first, last = CANONICAL_PERSON_NAMES[person_id]
                else:
                    full_name = name
                    parts = name.split(None, 1)
                    first = parts[0] if parts else name
                    last = parts[1] if len(parts) > 1 else ""
                add_node(
                    {
                        "id": person_id,
                        "type": "Person",
                        "name": full_name,
                        "properties": {"name": full_name, "first_name": first, "last_name": last},
                    }
                )
                add_edge(event_id, person_id, edge_rel)

            if email and "@" in email:
                email_id = f"email_{slugify(email)}"
                local_part, domain_part = email.split("@", 1)
                add_node(
                    {
                        "id": email_id,
                        "type": "EmailAddress",
                        "name": email,
                        "properties": {"address": email, "local_part": local_part, "display_name": name},
                    }
                )
                add_edge(event_id, email_id, edge_rel)

                domain_id = f"domain_{slugify(domain_part)}"
                add_node(
                    {
                        "id": domain_id,
                        "type": "DomainName",
                        "name": domain_part,
                        "properties": {"name": domain_part, "is_subdomain": domain_part.count(".") > 1},
                    }
                )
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
        "dependencies": ["stream_schema_calendar_v1", "stream_schema_contacts_v1"],
        "nodes": nodes,
        "edges": edges,
    }
    return dataset


def main():
    parser = argparse.ArgumentParser(description="iCalendar / vCal Exporter & Property Graph Importer")
    parser.add_argument("--file", "-f", help="Path to .ics file")
    parser.add_argument("--dir", "-D", help="Path to directory containing .ics files")
    parser.add_argument("--output", "-o", default=DEFAULT_OUTPUT, help="Output JSON dataset filepath")
    parser.add_argument("--db", "-d", default=DEFAULT_DB, help="Path to SQLite Property Graph database")
    parser.add_argument(
        "--import-db", action="store_true", help="Directly import into SQLite database after validation"
    )
    parser.add_argument("--check-only", action="store_true", help="Only validate against schema without writing files")
    parser.add_argument("--limit", "-l", type=int, default=None, help="Maximum number of calendar events to import")
    parser.add_argument("--recent", action="store_true", default=True, help="Sort events by newest first")

    args = parser.parse_args()

    all_events = []
    default_cal_name = "Primary Calendar"

    if args.file:
        if not os.path.exists(args.file):
            print(f"Error: File not found: {args.file}", file=sys.stderr)
            sys.exit(1)
        print(f"📖 Reading calendar events from: {args.file}...")
        cal_name, events = parse_calendar_file(args.file)
        default_cal_name = cal_name
        for ev in events:
            ev["_cal_name"] = cal_name
            all_events.append(ev)
    else:
        target_dir = args.dir or os.path.expanduser("~/dav_migration_backup")
        if not os.path.exists(target_dir):
            print(f"Error: Directory not found: {target_dir}", file=sys.stderr)
            sys.exit(1)
        print(f"📖 Scanning for .ics files in: {target_dir}...")
        ics_files = []
        for root, _, files in os.walk(target_dir):
            for f in sorted(files):
                if f.endswith(".ics") and "tasks" not in f.lower():
                    ics_files.append(os.path.join(root, f))
        print(f"✓ Found {len(ics_files)} calendar files.")
        for ics_path in ics_files:
            owner = os.path.basename(os.path.dirname(ics_path))
            owner_cal_name = f"{owner} Calendar" if owner else "Calendar"
            try:
                _, events = parse_calendar_file(ics_path)
                for ev in events:
                    ev["_cal_name"] = owner_cal_name
                    all_events.append(ev)
            except Exception as e:
                print(f"⚠️  Skipping {ics_path}: {e}")
        default_cal_name = "Family Calendars"

    print(f"✓ Total parsed events: {len(all_events)}.")
    print("🔨 Transforming into Property Graph nodes and edges...")
    dataset = build_calendar_graph(default_cal_name, all_events, limit=args.limit, most_recent=args.recent)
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
