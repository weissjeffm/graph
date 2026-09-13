"""
Populates graph.db with modular schema and sample datasets from schemas/ and datasets/.
"""

import os
from graph_engine import GraphEngine

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")


def populate_sample_data(db_path: str = DEFAULT_DB, reset: bool = True):
    if reset:
        for suffix in ["", "-wal", "-shm"]:
            f = db_path + suffix
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass
    engine = GraphEngine(db_path, auto_init=False)
    engine.init_schema()
    
    # 1. Load modular schemas
    engine.load_bootstrap_ontology()
    
    # 2. Load modular sample datasets
    res = engine.load_sample_data()
    
    engine.close()
    print(f"✓ Schema and sample datasets ({res['nodes']} data nodes, {res['edges']} edges) loaded into {db_path}")


if __name__ == "__main__":
    populate_sample_data()

