#!/usr/bin/env python3
"""
CLI Cypher Query Runner & Interactive REPL for graph.db.
"""

import argparse
import json
import os
import sys
from graph_engine import GraphEngine


def format_table(columns, rows, max_col_width=60):
    if not rows:
        return f"0 records found. (Columns: {', '.join(columns)})"
    
    headers = [str(c) for c in columns]
    str_rows = []
    col_widths = [len(h) for h in headers]

    for r in rows:
        row_vals = []
        for i, c in enumerate(columns):
            val = r.get(c, "")
            if isinstance(val, (dict, list)):
                s = json.dumps(val, ensure_ascii=False)
            else:
                s = str(val) if val is not None else ""
            if len(s) > max_col_width:
                s = s[:max_col_width - 3] + "..."
            row_vals.append(s)
            col_widths[i] = max(col_widths[i], len(s))
        str_rows.append(row_vals)

    lines = []
    hdr_line = " | ".join(h.ljust(col_widths[i]) for i, h in enumerate(headers))
    sep_line = "-+-".join("-" * col_widths[i] for i in range(len(headers)))
    lines.append(hdr_line)
    lines.append(sep_line)
    for r in str_rows:
        lines.append(" | ".join(v.ljust(col_widths[i]) for i, v in enumerate(r)))
    lines.append(f"\n({len(rows)} record{'s' if len(rows) != 1 else ''})")
    return "\n".join(lines)


def main():
    default_db = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")
    parser = argparse.ArgumentParser(description="Execute Cypher queries against graph.db")
    parser.add_argument("query", nargs="?", help="Cypher query string to execute")
    parser.add_argument("--db", "-d", default=default_db, help="Path to graph.db SQLite file")
    parser.add_argument("--json", "-j", action="store_true", help="Print raw JSON rows")
    args = parser.parse_args()

    if not os.path.exists(args.db):
        print(f"Error: Database file not found: {args.db}", file=sys.stderr)
        sys.exit(1)

    engine = GraphEngine(args.db)

    def run_one(q: str):
        try:
            res = engine.execute_cypher(q)
            if args.json:
                print(json.dumps([dict(r) for r in res.rows], indent=2, default=str))
            else:
                print(format_table(res.columns or [], res.rows))
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)

    if args.query:
        run_one(args.query)
        engine.close()
        return

    print(f"Interactive Cypher Shell (database: {args.db})")
    print("Type a Cypher query and press Enter. Type 'exit' or Ctrl+D to quit.\n")
    while True:
        try:
            line = input("cypher> ").strip()
            if not line:
                continue
            if line.lower() in ("exit", "quit", "q"):
                break
            run_one(line)
            print()
        except (EOFError, KeyboardInterrupt):
            print()
            break

    engine.close()


if __name__ == "__main__":
    main()
