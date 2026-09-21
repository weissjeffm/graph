"""
GUI package for the Native Desktop SQLite Property Graph Explorer & Editor.
"""

from .constants import DEFAULT_DB, DEFAULT_NODE_COLOR, TYPE_COLORS, get_node_type_color
from .forms import SchemaPropertyForm
from .items import EdgeItem, NodeItem
from .main_window import GraphExplorerApp, main
from .search import SearchMixin
from .view import GraphView

__all__ = [
    "DEFAULT_DB",
    "DEFAULT_NODE_COLOR",
    "TYPE_COLORS",
    "EdgeItem",
    "GraphExplorerApp",
    "GraphView",
    "NodeItem",
    "SchemaPropertyForm",
    "SearchMixin",
    "get_node_type_color",
    "main",
]
