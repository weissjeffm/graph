#!/usr/bin/env python3
"""
Thunderbird Fastmail Calendar Importer
Extracts up-to-date calendar events, recurring cadences, places, reminders,
and attendees from Thunderbird's local cache.sqlite and prefs.js for Fastmail
accounts (weissjeffm@fastmail.com), builds a schema-compliant Property Graph dataset,
validates against the database schema, and imports into the SQLite graph database.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
import zoneinfo
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from icalendar import Calendar, Event, vRecur

from graph_engine import GraphEngine
from location_parser import build_location_graph

def _find_thunderbird_defaults() -> Tuple[str, str]:
    default_cache = os.path.expanduser("~/.thunderbird/rglwsdyf.default/calendar-data/cache.sqlite")
    default_prefs = os.path.expanduser("~/.thunderbird/rglwsdyf.default/prefs.js")
    if os.path.exists(default_cache) and os.path.exists(default_prefs):
        return default_cache, default_prefs
    backup_base = "/storage/cache/laptop-backup"
    if os.path.exists(backup_base):
        for b in sorted([d for d in os.listdir(backup_base) if d.startswith("home.")], reverse=True):
            cand_c = os.path.join(backup_base, b, "jweiss", ".thunderbird", "rglwsdyf.default", "calendar-data", "cache.sqlite")
            cand_p = os.path.join(backup_base, b, "jweiss", ".thunderbird", "rglwsdyf.default", "prefs.js")
            if os.path.exists(cand_c) and os.path.exists(cand_p):
                return cand_c, cand_p
    return default_cache, default_prefs


DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
DEFAULT_CACHE, DEFAULT_PREFS = _find_thunderbird_defaults()
DEFAULT_OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datasets", "imports", "calendar_sample.json")
STREAM_ID = "stream_data_calendar_v1"
DEFAULT_USER = "weissjeffm@fastmail.com"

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
}

def slugify(s: str) -> str:
    s = s.lower().strip()
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("utf-8")
    s = re.sub(r"[^\w\s-]", "", s)
    return re.sub(r"[\s_-]+", "_", s).strip("_")

def parse_thunderbird_prefs(prefs_path: str, target_user: str) -> Dict[str, Dict[str, Any]]:
    """Discovers calendars configured for target_user in prefs.js."""
    calendars: Dict[str, Dict[str, Any]] = {}
    if not os.path.exists(prefs_path):
        return calendars

    pattern = re.compile(r'user_pref\("calendar\.registry\.([a-f0-9-]+)\.([^"]+)",\s*(.+)\);')
    with open(prefs_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = pattern.search(line)
            if m:
                uuid, key, raw_val = m.groups()
                val = raw_val.strip('"')
                if raw_val.lower() == "true":
                    val = True
                elif raw_val.lower() == "false":
                    val = False

                if uuid not in calendars:
                    calendars[uuid] = {}
                calendars[uuid][key] = val

    matched: Dict[str, Dict[str, Any]] = {}
    for uuid, cfg in calendars.items():
        user = cfg.get("username", "")
        uri = cfg.get("uri", "")
        name = cfg.get("name", "")
        disabled = cfg.get("disabled", False)

        # Filter for target user and exclude task calendars or disabled calendars
        if (user == target_user or target_user in str(uri)) and not disabled:
            if name and "task" not in name.lower():
                matched[uuid] = {
                    "uuid": uuid,
                    "name": name,
                    "color": cfg.get("color", "#007AFF"),
                    "is_primary": cfg.get("calendar-main-default", False) or (name.lower() == "jeff"),
                    "uri": uri,
                }
    return matched

def extract_calendar_data(
    cache_path: str,
    calendar_configs: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    """Reads events, properties, recurrences, alarms, and attendees from Thunderbird cache.sqlite."""
    abs_cache = os.path.abspath(cache_path)
    uri = f"file:{abs_cache}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    c = conn.cursor()

    cal_ids = list(calendar_configs.keys())
    if not cal_ids:
        conn.close()
        return {"name": "Fastmail Calendars", "stream_id": STREAM_ID, "nodes": [], "edges": []}

    placeholders = ",".join("?" for _ in cal_ids)

    # 1. Events
    c.execute(f"""
        SELECT cal_id, id, title, event_start, event_end, event_start_tz, event_end_tz, flags, recurrence_id
        FROM cal_events
        WHERE cal_id IN ({placeholders})
        ORDER BY event_start ASC
    """, cal_ids)
    events_raw = c.fetchall()

    # 2. Properties
    c.execute(f"""
        SELECT cal_id, item_id, recurrence_id, key, value
        FROM cal_properties
        WHERE cal_id IN ({placeholders})
    """, cal_ids)
    props_raw = c.fetchall()
    props_by_item: Dict[Tuple[str, str, Optional[int]], Dict[str, Any]] = {}
    for cid, iid, rec_id, k, v in props_raw:
        props_by_item.setdefault((cid, iid, rec_id), {})[k] = v

    # 3. Recurrences
    c.execute(f"""
        SELECT cal_id, item_id, icalString
        FROM cal_recurrence
        WHERE cal_id IN ({placeholders})
    """, cal_ids)
    rec_raw = c.fetchall()
    rec_by_item: Dict[Tuple[str, str], List[str]] = {}
    for cid, iid, ical_str in rec_raw:
        rec_by_item.setdefault((cid, iid), []).append(ical_str)

    # 4. Alarms
    c.execute(f"""
        SELECT cal_id, item_id, recurrence_id, icalString
        FROM cal_alarms
        WHERE cal_id IN ({placeholders})
    """, cal_ids)
    alarms_raw = c.fetchall()
    alarms_by_item: Dict[Tuple[str, str, Optional[int]], List[str]] = {}
    for cid, iid, rec_id, ical_str in alarms_raw:
        alarms_by_item.setdefault((cid, iid, rec_id), []).append(ical_str)

    # 5. Attendees
    c.execute(f"""
        SELECT cal_id, item_id, recurrence_id, icalString
        FROM cal_attendees
        WHERE cal_id IN ({placeholders})
    """, cal_ids)
    attendees_raw = c.fetchall()
    attendees_by_item: Dict[Tuple[str, str, Optional[int]], List[str]] = {}
    for cid, iid, rec_id, ical_str in attendees_raw:
        attendees_by_item.setdefault((cid, iid, rec_id), []).append(ical_str)

    conn.close()

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    seen_nodes: Set[str] = set()
    seen_edges: Set[Tuple[str, str, str]] = set()

    def add_node(n: Dict[str, Any], is_external_stream: bool = False):
        nid = n["id"]
        if nid not in seen_nodes:
            seen_nodes.add(nid)
            n.setdefault("properties", {})
            if not is_external_stream and "stream_id" not in n["properties"]:
                n["properties"]["stream_id"] = STREAM_ID
            nodes.append(n)

    def add_edge(src: str, tgt: str, rel: str, props: Optional[Dict[str, Any]] = None):
        key = (src, tgt, rel)
        if key not in seen_edges:
            seen_edges.add(key)
            edge_props = props.copy() if props else {}
            edge_props["stream_id"] = STREAM_ID
            edges.append({"source_id": src, "target_id": tgt, "relation": rel, "properties": edge_props})

    # Add Calendar nodes
    for cid, cfg in calendar_configs.items():
        cal_slug = slugify(cfg["name"])
        cal_node_id = f"calendar_{cal_slug}"
        cal_display_name = f"{cfg['name']} Calendar"
        add_node({
            "id": cal_node_id,
            "type": "Calendar",
            "name": cal_display_name,
            "properties": {
                "name": cal_display_name,
                "color": cfg["color"],
                "is_primary": cfg["is_primary"],
            }
        })

    # Process events
    for ev in events_raw:
        cid, uid, title, event_start, event_end, tz_start, tz_end, flags, rec_id = ev
        cal_cfg = calendar_configs[cid]
        cal_slug = slugify(cal_cfg["name"])
        cal_node_id = f"calendar_{cal_slug}"

        raw_uid = f"{uid}_{rec_id}" if rec_id is not None else uid
        uid_hash = hashlib.sha256(raw_uid.encode("utf-8")).hexdigest()[:12]
        event_id = f"cal_event_{uid_hash}"

        t_st = event_start / 1e6 if event_start else None
        t_en = event_end / 1e6 if event_end else None

        is_all_day = (tz_start == "floating") or ((flags & 8) != 0)

        start_iso = None
        end_iso = None
        duration_sec = None

        if t_st:
            try:
                zi = zoneinfo.ZoneInfo(tz_start) if tz_start and tz_start != "floating" else timezone.utc
                dt_st = datetime.fromtimestamp(t_st, tz=zi)
                start_iso = dt_st.strftime("%Y-%m-%d") if is_all_day else dt_st.isoformat()
            except Exception:
                dt_st = datetime.fromtimestamp(t_st, tz=timezone.utc)
                start_iso = dt_st.strftime("%Y-%m-%d") if is_all_day else dt_st.isoformat()

        if t_en:
            try:
                zi = zoneinfo.ZoneInfo(tz_end) if tz_end and tz_end != "floating" else timezone.utc
                dt_en = datetime.fromtimestamp(t_en, tz=zi)
                end_iso = dt_en.strftime("%Y-%m-%d") if is_all_day else dt_en.isoformat()
            except Exception:
                dt_en = datetime.fromtimestamp(t_en, tz=timezone.utc)
                end_iso = dt_en.strftime("%Y-%m-%d") if is_all_day else dt_en.isoformat()

        if t_st and t_en:
            duration_sec = int(t_en - t_st)

        item_props = props_by_item.get((cid, uid, rec_id), {})
        if not item_props and rec_id is not None:
            item_props = props_by_item.get((cid, uid, None), {})

        desc = item_props.get("DESCRIPTION")
        location = item_props.get("LOCATION")
        url_prop = item_props.get("URL")
        status = item_props.get("STATUS") or "CONFIRMED"

        event_props: Dict[str, Any] = {
            "title": title or "Event",
            "status": status,
            "is_all_day": bool(is_all_day),
        }
        if desc:
            event_props["description"] = desc
        if url_prop:
            event_props["url"] = url_prop
        if start_iso:
            event_props["start_time"] = start_iso
            event_props["time_range"] = {
                "start": start_iso,
                "end": end_iso or start_iso,
            }
        if end_iso:
            event_props["end_time"] = end_iso
        if duration_sec:
            event_props["duration_seconds"] = duration_sec

        add_node({
            "id": event_id,
            "type": "CalendarEvent",
            "name": title or "Event",
            "properties": event_props,
        })
        add_edge(event_id, cal_node_id, "part_of")

        # Recurrence
        rrule_lines = rec_by_item.get((cid, uid), [])
        for r_line in rrule_lines:
            for line in r_line.splitlines():
                line = line.strip()
                if line.startswith("RRULE:"):
                    rule_str = line.replace("RRULE:", "").strip()
                    try:
                        rec = vRecur.from_ical(rule_str)
                        freq_raw = rec.get("FREQ")
                        freq = str(freq_raw[0] if isinstance(freq_raw, list) else freq_raw).upper() if freq_raw else "WEEKLY"

                        interval_raw = rec.get("INTERVAL")
                        interval = int(interval_raw[0] if isinstance(interval_raw, list) else interval_raw) if interval_raw else 1

                        count_raw = rec.get("COUNT")
                        count = int(count_raw[0] if isinstance(count_raw, list) else count_raw) if count_raw else None

                        until_raw = rec.get("UNTIL")
                        until = None
                        if until_raw:
                            u_val = until_raw[0] if isinstance(until_raw, list) else until_raw
                            if hasattr(u_val, "isoformat"):
                                until = u_val.isoformat()
                            else:
                                until = str(u_val)

                        by_day_raw = rec.get("BYDAY")
                        by_day = None
                        if by_day_raw:
                            if isinstance(by_day_raw, list):
                                by_day = ",".join(str(d) for d in by_day_raw)
                            else:
                                by_day = str(by_day_raw)

                        rrule_id = f"rrule_{uid_hash}"
                        rrule_props: Dict[str, Any] = {}
                        if count is not None:
                            rrule_props["count"] = count
                        if until is not None:
                            rrule_props["until"] = until

                        cadence_target = None
                        cadence_desc = ""

                        if by_day:
                            day_codes = [c.strip().upper() for c in by_day.split(",") if c.strip().upper() in DAY_CODE_MAP]
                            day_codes.sort(key=lambda c: DAY_CODE_MAP[c][2])
                            if day_codes:
                                day_names = [DAY_CODE_MAP[c][0] for c in day_codes]
                                slug_days = "_".join(c.lower() for c in day_codes)
                                pattern_id = f"weekday_recurrence_{slug_days}"
                                pattern_name = ", ".join(day_names)
                                add_node({
                                    "id": pattern_id,
                                    "type": "WeekdayRecurrence",
                                    "name": pattern_name,
                                    "properties": {"name": pattern_name},
                                })
                                for c in day_codes:
                                    d_name, d_id, d_num = DAY_CODE_MAP[c]
                                    add_node({
                                        "id": d_id,
                                        "type": "DayOfWeek",
                                        "name": d_name,
                                        "properties": {"name": d_name, "iso_code": c, "day_number": d_num},
                                    })
                                    add_edge(d_id, pattern_id, "part_of")
                                cadence_target = pattern_id
                                cadence_desc = pattern_name

                        if not cadence_target:
                            unit_name, unit_id = FREQ_UNIT_MAP.get(freq, ("day", "unit_day"))
                            add_node({
                                "id": unit_id,
                                "type": "TimeUnit",
                                "name": unit_name,
                                "properties": {"name": unit_name},
                            })
                            int_id = f"interval_{interval}_{unit_name}" if interval == 1 else f"interval_{interval}_{unit_name}s"
                            int_name = f"{interval} {unit_name}" if interval == 1 else f"{interval} {unit_name}s"
                            add_node({
                                "id": int_id,
                                "type": "TimeInterval",
                                "name": int_name,
                                "properties": {"amount": interval, "unit": unit_name},
                            })
                            add_edge(int_id, unit_id, "has_unit")
                            cadence_target = int_id
                            cadence_desc = int_name

                        rule_label = f"Repeats {cadence_desc}"
                        add_node({
                            "id": rrule_id,
                            "type": "RecurrenceRule",
                            "name": rule_label,
                            "properties": rrule_props,
                        })
                        add_edge(event_id, rrule_id, "repeats_with")
                        if cadence_target:
                            add_edge(rrule_id, cadence_target, "every")
                    except Exception as e:
                        print(f"⚠️  Error parsing recurrence rule for {uid}: {e}", file=sys.stderr)

        # Location & Place & PostalAddress decomposition
        if location:
            loc_url, loc_nodes, loc_edges = build_location_graph(location, event_id, stream_id=STREAM_ID)
            if loc_url and "url" not in event_props:
                event_props["url"] = loc_url
            for ln in loc_nodes:
                add_node(ln)
            for le in loc_edges:
                add_edge(le["source_id"], le["target_id"], le["relation"], le.get("properties"))

        # Alarms
        alarm_lines = alarms_by_item.get((cid, uid, rec_id), []) or alarms_by_item.get((cid, uid, None), [])
        for a_str in alarm_lines:
            try:
                valarm = Calendar.from_ical("BEGIN:VCALENDAR\n" + a_str + "\nEND:VCALENDAR")
                for sub in valarm.subcomponents:
                    if sub.name == "VALARM":
                        trigger = sub.get("trigger")
                        action = str(sub.get("action") or "DISPLAY").lower()
                        mins_before = 15
                        if trigger and hasattr(trigger, "dt") and hasattr(trigger.dt, "total_seconds"):
                            total_sec = abs(int(trigger.dt.total_seconds()))
                            mins_before = total_sec // 60
                        rem_id = f"reminder_{mins_before}m"
                        add_node({
                            "id": rem_id,
                            "type": "EventReminder",
                            "name": f"{mins_before} minutes before",
                            "properties": {"minutes_before": mins_before, "method": action},
                        })
                        add_edge(event_id, rem_id, "has_reminder")
            except Exception:
                pass

        # Attendees
        att_lines = attendees_by_item.get((cid, uid, rec_id), []) or attendees_by_item.get((cid, uid, None), [])
        for att_str in att_lines:
            try:
                dummy_vevent = Event.from_ical("BEGIN:VEVENT\n" + att_str + "\nEND:VEVENT")
                att_prop = dummy_vevent.get("attendee") or dummy_vevent.get("organizer")
                if att_prop:
                    email = str(att_prop).replace("mailto:", "").strip()
                    cn = str(att_prop.params.get("CN") or "")
                    name = cn or (email.split("@")[0] if email else "Guest")
                    is_organizer = "ORGANIZER" in att_str
                    edge_rel = "organized_by" if is_organizer else "has_attendee"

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

                        # Preserve contact stream for known contacts
                        is_core = person_id in CANONICAL_PERSON_NAMES
                        person_props = {"name": full_name, "first_name": first, "last_name": last}
                        if is_core:
                            person_props["stream_id"] = "stream_data_contacts_v1"

                        add_node({
                            "id": person_id,
                            "type": "Person",
                            "name": full_name,
                            "properties": person_props,
                        }, is_external_stream=is_core)
                        add_edge(event_id, person_id, edge_rel)

                    if email and "@" in email:
                        email_id = f"email_{slugify(email)}"
                        local_part, domain_part = email.split("@", 1)
                        add_node({
                            "id": email_id,
                            "type": "EmailAddress",
                            "name": email,
                            "properties": {"address": email, "local_part": local_part, "display_name": name},
                        })
                        add_edge(event_id, email_id, edge_rel)

                        domain_id = f"domain_{slugify(domain_part)}"
                        add_node({
                            "id": domain_id,
                            "type": "DomainName",
                            "name": domain_part,
                            "properties": {"name": domain_part, "is_subdomain": domain_part.count(".") > 1},
                        })
                        add_edge(email_id, domain_id, "part_of")

                        if person_id:
                            add_edge(person_id, email_id, "reachable_by")
            except Exception:
                pass

    return {
        "name": "Fastmail Family Calendars (Thunderbird Cache)",
        "description": "Up-to-date calendar events extracted from Thunderbird cache for Fastmail accounts",
        "stream_id": STREAM_ID,
        "dependencies": ["stream_schema_calendar_v1", "stream_schema_contacts_v1"],
        "nodes": nodes,
        "edges": edges,
    }

def main():
    parser = argparse.ArgumentParser(description="Import Fastmail calendars from Thunderbird cache into SQLite property graph.")
    parser.add_argument("--cache-db", default=DEFAULT_CACHE, help="Path to Thunderbird calendar cache.sqlite")
    parser.add_argument("--prefs", default=DEFAULT_PREFS, help="Path to Thunderbird prefs.js")
    parser.add_argument("--user", default=DEFAULT_USER, help="Target username to filter calendars by")
    parser.add_argument("--db", default=DEFAULT_DB, help="Target SQLite graph database")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="Output JSON dataset path")
    parser.add_argument("--check-only", action="store_true", help="Validate dataset without saving or importing")
    parser.add_argument("--no-import", action="store_true", help="Write JSON without importing into database")

    args = parser.parse_args()

    if not os.path.exists(args.cache_db):
        print(f"Error: Cache database not found at {args.cache_db}", file=sys.stderr)
        sys.exit(1)

    print(f"📖 Discovering Fastmail calendars for '{args.user}' in: {args.prefs}...")
    cal_configs = parse_thunderbird_prefs(args.prefs, args.user)
    if not cal_configs:
        print(f"⚠️  No active calendars found for user '{args.user}'.", file=sys.stderr)
        sys.exit(1)

    print(f"✓ Found {len(cal_configs)} Fastmail calendars:")
    for uuid, cfg in cal_configs.items():
        print(f"   - {cfg['name']} ({uuid}) [Color: {cfg['color']}, Primary: {cfg['is_primary']}]")

    print(f"\n📥 Extracting events from cache: {args.cache_db}...")
    dataset = extract_calendar_data(args.cache_db, cal_configs)
    print(f"✓ Generated {len(dataset['nodes'])} nodes and {len(dataset['edges'])} edges.")

    print(f"\n🔍 Validating dataset against database schema at {args.db}...")
    engine = GraphEngine(args.db)
    is_valid, errors, warnings = engine.validate_dataset(dataset)

    if warnings:
        print(f"⚠️  {len(warnings)} Schema Warnings:")
        for w in warnings[:10]:
            print(f"   - {w}")

    if not is_valid:
        print(f"❌ Schema Validation FAILED with {len(errors)} errors:", file=sys.stderr)
        for e in errors[:15]:
            print(f"   - {e}", file=sys.stderr)
        sys.exit(1)
    else:
        print("✓ Schema Validation PASSED: 100% compliant with registered NodeTypes and RelationTypes.")

    if args.check_only:
        print("Done (check-only mode).")
        engine.close()
        return

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    print(f"\n💾 Writing JSON dataset to: {args.output}...")
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(dataset, f, indent=2, ensure_ascii=False)
    print(f"✓ Saved {args.output} ({os.path.getsize(args.output):,} bytes).")

    if not args.no_import:
        print(f"\n📥 Ingesting dataset into SQLite graph database at {args.db}...")
        res = engine.load_json(dataset)
        print(f"✓ Successfully imported {res['nodes']} nodes and {res['edges']} edges into {args.db}!")

    engine.close()
    print("\n✨ Thunderbird Fastmail calendar import complete.")

if __name__ == "__main__":
    main()
