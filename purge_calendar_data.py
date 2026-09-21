#!/usr/bin/env python3
"""
Purges stale calendar events, calendar containers, recurrence rules, and reminders
from the SQLite graph database while safeguarding personal contacts and family entities.
"""

import os
import shutil
import sqlite3
import sys

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")

def purge_calendar_data(db_path: str = DEFAULT_DB):
    if not os.path.exists(db_path):
        print(f"Error: Database not found at {db_path}", file=sys.stderr)
        sys.exit(1)

    # 1. Create a backup first
    bak_path = f"{db_path}.bak"
    print(f"📦 Creating backup at {bak_path}...")
    shutil.copy2(db_path, bak_path)
    print("✓ Backup complete.")

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    cursor = conn.cursor()

    # 2. Safeguard core persons whose stream_id was overwritten by old calendar import
    core_persons = ("person_me", "person_danielle_duma", "person_leo", "person_serena")
    cursor.execute("""
        UPDATE nodes 
        SET properties = json_set(properties, '$.stream_id', 'stream_data_contacts_v1')
        WHERE id IN (?, ?, ?, ?)
    """, core_persons)
    print(f"✓ Safeguarded stream_id for core person nodes: {core_persons}")

    # Also restore stream_id for any other persons who were originally contacts
    cursor.execute("""
        UPDATE nodes 
        SET properties = json_set(properties, '$.stream_id', 'stream_data_contacts_v1')
        WHERE type = 'Person' 
          AND json_extract(properties, '$.stream_id') = 'stream_data_calendar_v1'
          AND (
            id IN (SELECT source_id FROM edges WHERE relation IN ('has_email', 'has_phone', 'has_address', 'member_of', 'kinship', 'parent_of', 'child_of', 'spouse_of'))
            OR id IN (SELECT target_id FROM edges WHERE relation IN ('has_email', 'has_phone', 'has_address', 'member_of', 'kinship', 'parent_of', 'child_of', 'spouse_of'))
          )
    """)
    print("✓ Safeguarded all contact-associated Person nodes.")

    # 3. Identify and count nodes to be deleted
    target_types = ('CalendarEvent', 'Calendar', 'RecurrenceRule', 'EventReminder')
    placeholders = ",".join("?" for _ in target_types)

    cursor.execute(f"SELECT type, count(*) FROM nodes WHERE type IN ({placeholders}) GROUP BY type", target_types)
    node_counts = dict(cursor.fetchall())
    print("\nNodes targeted for deletion:")
    for t in target_types:
        print(f"  - {t}: {node_counts.get(t, 0)}")

    cursor.execute(f"""
        SELECT relation, count(*) 
        FROM edges 
        WHERE source_id IN (SELECT id FROM nodes WHERE type IN ({placeholders}))
           OR target_id IN (SELECT id FROM nodes WHERE type IN ({placeholders}))
        GROUP BY relation
    """, target_types * 2)
    edge_counts = dict(cursor.fetchall())
    print("\nIncident edges targeted for deletion:")
    total_edges = 0
    for rel, cnt in edge_counts.items():
        print(f"  - :{rel}: {cnt}")
        total_edges += cnt
    print(f"  Total edges: {total_edges}")

    # 4. Perform edge deletion
    cursor.execute(f"""
        DELETE FROM edges 
        WHERE source_id IN (SELECT id FROM nodes WHERE type IN ({placeholders}))
           OR target_id IN (SELECT id FROM nodes WHERE type IN ({placeholders}))
    """, target_types * 2)

    # 5. Perform node deletion (Triggers automatically update nodes_fts)
    cursor.execute(f"DELETE FROM nodes WHERE type IN ({placeholders})", target_types)

    conn.commit()

    # 6. Verify final counts
    cursor.execute(f"SELECT count(*) FROM nodes WHERE type IN ({placeholders})", target_types)
    remaining_nodes = cursor.fetchone()[0]
    cursor.execute(f"""
        SELECT count(*) FROM edges 
        WHERE source_id IN (SELECT id FROM nodes WHERE type IN ({placeholders}))
           OR target_id IN (SELECT id FROM nodes WHERE type IN ({placeholders}))
    """, target_types * 2)
    remaining_edges = cursor.fetchone()[0]

    print(f"\n✓ Deletion verified: {remaining_nodes} calendar nodes remaining, {remaining_edges} incident edges remaining.")
    conn.close()
    print("✨ Calendar purge complete.")

if __name__ == "__main__":
    purge_calendar_data(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DB)
