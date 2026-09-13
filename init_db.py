#!/usr/bin/env python3
"""
Initialize the local SQLite Property Graph with bootstrap ontology and sample data.
Usage: python3 init_db.py [db_file]
"""

import os
import sys
from graph_engine import GraphEngine

DB_FILE = sys.argv[1] if len(sys.argv) > 1 else "graph.db"

def main():
    print(f"Initializing Property Graph database: {DB_FILE}...")
    for suffix in ["", "-wal", "-shm"]:
        f = DB_FILE + suffix
        if os.path.exists(f):
            os.remove(f)
    engine = GraphEngine(DB_FILE)
    engine.init_schema()
    print("✓ Schema initialized (tables: nodes, edges, nodes_fts).")
    
    print("Loading bootstrap ontology & seed types from schemas/...")
    engine.load_bootstrap_ontology()
    print("✓ Bootstrap ontology loaded.")

    print("Loading sample datasets from datasets/...")
    res = engine.load_sample_data()
    print(f"✓ Sample datasets loaded ({res['nodes']} data nodes, {res['edges']} edges).")

    vocab = engine.get_schema_vocabulary()
    print("\n=== Registered Schema Summary ===")
    print(f"Node Types ({len(vocab['node_types'])}): {', '.join(vocab['node_types'])}")
    print(f"Value Types ({len(vocab['value_types'])}): {', '.join(vocab['value_types'])}")
    print(f"Edge Relations ({len(vocab['edge_relations'])}): {', '.join(vocab['edge_relations'])}")
    print(f"\nDatabase ready at: {DB_FILE}")
    engine.close()

if __name__ == "__main__":
    main()
