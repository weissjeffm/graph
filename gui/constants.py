"""
Constants, default paths, and color palettes for the Graph Explorer GUI.
"""

import hashlib
import os
from typing import Any, Dict, Optional

from PySide6.QtGui import QColor

DEFAULT_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "graph.db")

# Color Palette for Core Node Types
TYPE_COLORS = {
    "Person": QColor("#10B981"),  # Emerald Green
    "Organization": QColor("#3B82F6"),  # Bright Blue
    "Place": QColor("#EF4444"),  # Coral Red
    "Event": QColor("#F59E0B"),  # Amber Gold
    "Document": QColor("#6366F1"),  # Indigo
    "Concept": QColor("#8B5CF6"),  # Purple
    "ChatSession": QColor("#06B6D4"),  # Cyan
    "Message": QColor("#F472B6"),  # Pink / Rose
    "Service": QColor("#059669"),  # Deep Emerald
    "PhoneNumber": QColor("#14B8A6"),  # Teal
    "AreaCode": QColor("#818CF8"),  # Indigo Light
    "CountryCode": QColor("#0EA5E9"),  # Sky Blue
    "MediaAttachment": QColor("#FB923C"),  # Orange
    "Dataset": QColor("#14B8A6"),  # Teal
    "Type": QColor("#EC4899"),  # Pink
    "NodeType": QColor("#D946EF"),  # Fuchsia
    "RelationType": QColor("#F43F5E"),  # Rose
    "DerivedRelation": QColor("#A855F7"),  # Purple-Pink
    "ValueType": QColor("#F59E0B"),  # Amber
    "QueryFunction": QColor("#0284C7"),  # Sky Blue / Function
}
DEFAULT_NODE_COLOR = QColor("#6B7280")  # Neutral Grey


def get_node_type_color(node_type: str, properties: Optional[Dict[str, Any]] = None) -> QColor:
    """
    Returns the display color for a node based on:
    1. Explicit 'color' property on the node instance.
    2. Curated color palette (TYPE_COLORS) for known core types.
    3. Deterministic SHA-256 color hash of the type name/id into HSV color space.
    """
    if properties and properties.get("color"):
        try:
            custom_color = QColor(str(properties["color"]))
            if custom_color.isValid():
                return custom_color
        except Exception:
            pass

    if node_type in TYPE_COLORS:
        return TYPE_COLORS[node_type]

    if not node_type:
        return DEFAULT_NODE_COLOR

    # Deterministic color hash based on the type name
    h = int(hashlib.sha256(node_type.encode("utf-8")).hexdigest()[:8], 16)
    hue = h % 360
    # Vibrant saturation (175-220/255) and high value (205-245/255) calibrated for dark background (#0F172A)
    sat = 175 + ((h >> 8) % 45)
    val = 205 + ((h >> 16) % 40)
    return QColor.fromHsv(hue, sat, val)
