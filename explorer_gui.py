#!/usr/bin/env python3
"""
Native Desktop Graph Explorer & Editor for SQLite Property Graph.
Backward-compatible top-level entry point delegating to the modular gui package.
"""

from gui import (
    DEFAULT_DB,
    DEFAULT_NODE_COLOR,
    TYPE_COLORS,
    EdgeItem,
    GraphExplorerApp,
    GraphView,
    NodeItem,
    SchemaPropertyForm,
    get_node_type_color,
    main,
)

__all__ = [
    "DEFAULT_DB",
    "DEFAULT_NODE_COLOR",
    "TYPE_COLORS",
    "EdgeItem",
    "GraphExplorerApp",
    "GraphView",
    "NodeItem",
    "SchemaPropertyForm",
    "get_node_type_color",
    "main",
]

if __name__ == "__main__":
    main()
