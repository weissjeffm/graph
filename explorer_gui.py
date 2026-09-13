#!/usr/bin/env python3
"""
Native Desktop Graph Explorer & Editor for SQLite Property Graph.
Built with PySide6 (Qt 6) for Fedora / Linux.
Features:
- Physics Force-Directed Interactive Canvas
- Select & Edit Nodes and Edges (Name, Type, Relation, JSON Properties)
- Delete Nodes & Edges (UI Button, Context Menu, or Delete Key)
- Right-Click Canvas to Create New Nodes at Click Position
- Drag-to-Connect Nodes (Hold Shift and Drag from Node A to Node B)
- Connect via Searchable Target Dropdown in Inspector
- Touchpad Pinch-to-Zoom & 2-Finger Pan with Zoom Boundaries
- Spreading Activation Simulator with Visual Energy Heatmap Glow
- Cypher Macro Expansion Playground
- Full-Text Search (FTS5) & Mode Filtering (Data vs Schema)
"""

import collections
import json
import math
import os
import random
import sys
from typing import Dict, List, Optional, Set, Tuple

from PySide6.QtCore import (
    QEvent, QLineF, QPointF, QRectF, QSize, Qt, QTimer, Signal
)
from PySide6.QtGui import (
    QAction, QBrush, QColor, QFont, QIcon, QKeySequence, QPainter,
    QPainterPath, QPainterPathStroker, QPalette, QPen, QPolygonF
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFormLayout, QFrame, QGestureEvent, QGraphicsItem, QGraphicsLineItem,
    QGraphicsScene, QGraphicsView, QGroupBox, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPinchGesture, QPushButton,
    QSizePolicy, QSlider, QSpinBox, QSplitter, QStatusBar, QStyleFactory, QTableWidget,
    QTableWidgetItem, QTabWidget, QTextEdit, QVBoxLayout, QWidget, QScrollArea
)

from graph_engine import GraphEngine

# Color Palette for Node Types
TYPE_COLORS = {
    "Person": QColor("#10B981"),        # Emerald Green
    "Organization": QColor("#3B82F6"),  # Bright Blue
    "Place": QColor("#EF4444"),         # Coral Red
    "Event": QColor("#F59E0B"),         # Amber Gold
    "Document": QColor("#6366F1"),      # Indigo
    "Concept": QColor("#8B5CF6"),       # Purple
    "ChatSession": QColor("#06B6D4"),   # Cyan
    "Message": QColor("#F472B6"),       # Pink / Rose
    "Service": QColor("#059669"),       # Deep Emerald
    "PhoneNumber": QColor("#14B8A6"),   # Teal
    "AreaCode": QColor("#818CF8"),      # Indigo Light
    "CountryCode": QColor("#0EA5E9"),   # Sky Blue
    "MediaAttachment": QColor("#FB923C"),# Orange
    "Dataset": QColor("#14B8A6"),       # Teal
    "Type": QColor("#EC4899"),          # Pink
    "NodeType": QColor("#D946EF"),      # Fuchsia
    "RelationType": QColor("#F43F5E"),  # Rose
    "DerivedRelation": QColor("#A855F7"),# Purple-Pink
    "ValueType": QColor("#F59E0B")      # Amber
}
DEFAULT_NODE_COLOR = QColor("#6B7280")  # Neutral Grey


class NodeItem(QGraphicsItem):
    """Interactive Graphical Node with Physics, Energy Glow, Drag-to-Connect, and Cluster Collapsing."""
    show_node_ids = False
    
    def __init__(self, node_id: str, node_type: str, name: str, properties: dict, parent=None):
        super().__init__(parent)
        self.node_id = node_id
        self.node_type = node_type
        self.name = name
        self.properties = properties
        
        self.base_radius = 28.0
        self.radius = self.base_radius
        self.energy = 0.0
        self.is_highlighted = False
        
        # Collapsed cluster attributes
        self.is_collapsed = False
        self.collapsed_node_ids: Set[str] = set()
        self.total_cluster_count = 1
        
        self.velocity = QPointF(0, 0)
        self.is_pinned: bool = False
        self.edges: List["EdgeItem"] = []
        
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setZValue(2)
        self._update_tooltip()

    def _update_tooltip(self):
        tt = f"[{self.node_type}] {self.name}\nID: {self.node_id}"
        if self.is_collapsed:
            tt += f"\n📦 Collapsed Cluster: {self.total_cluster_count} nodes"
            tt += "\n(Double-click or Right-click to Expand)"
        else:
            if "timestamp" in self.properties:
                tt += f"\nTime: {self.properties['timestamp']}"
            tt += "\n(Hold Shift & Drag to connect | Double-click to toggle)"
        if getattr(self, "is_pinned", False):
            tt += "\n📌 Position Pinned (Drag to reposition | Re-Layout to unpin)"
        self.setToolTip(tt)

    def boundingRect(self) -> QRectF:
        glow_margin = 15.0 if self.energy > 0 else 8.0
        extra_x = self.radius + (35.0 if self.is_collapsed else 25.0)
        extra_y = self.radius + glow_margin + (35.0 if self.is_collapsed else 20.0)
        return QRectF(-extra_x, -extra_y, 2 * extra_x, 2 * extra_y)

    def shape(self) -> QPainterPath:
        """Restricts click and drag hit-testing strictly to the circular disk of the node (+ cluster badge)."""
        path = QPainterPath()
        r = self.radius + 6.0 if self.is_collapsed else self.radius
        path.addEllipse(QPointF(0, 0), r, r)
        if self.is_collapsed:
            path.addRoundedRect(QRectF(-self.radius - 14, self.radius + 3, 2 * self.radius + 28, 18), 4, 4)
        return path

    def mouseDoubleClickEvent(self, event):
        scene = self.scene()
        if scene and scene.views():
            view = scene.views()[0]
            if hasattr(view, "toggle_collapse_requested"):
                view.toggle_collapse_requested.emit(self.node_id)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def paint(self, painter: QPainter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing)
        
        # 1. Activation Energy Glow Effect
        if self.energy > 0:
            glow_radius = self.radius + min(12.0, self.energy * 6.0)
            glow_alpha = min(200, int(self.energy * 80))
            glow_color = QColor(255, 200, 0, glow_alpha)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(glow_color))
            painter.drawEllipse(QPointF(0, 0), glow_radius, glow_radius)

        # Concentric Outer Ring for Collapsed Cluster
        if self.is_collapsed:
            outer_pen = QPen(QColor("#F59E0B"), 2.2, Qt.DashLine)
            painter.setPen(outer_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(0, 0), self.radius + 6.0, self.radius + 6.0)

        # 2. Main Node Body
        base_color = TYPE_COLORS.get(self.node_type, DEFAULT_NODE_COLOR)
        is_dash_border = False
        border_color = QColor("#1F2937")

        if self.node_type == "ValueType":
            if self.properties.get("is_generic") is True:
                base_color = QColor("#7C3AED") # Deep Violet for generic constructors (List, Set, Map)
                is_dash_border = True
                border_color = QColor("#DDD6FE")
            elif "<" in self.name and ">" in self.name:
                base_color = QColor("#8B5CF6") # Purple for parameterized generic instances (List<Message>, List<String>)
                is_dash_border = True
                border_color = QColor("#C4B5FD")
            elif bool(self.properties.get("primitive")):
                base_color = QColor("#4B5563") # Slate for primitives
            else:
                base_color = QColor("#D97706") # Rich Amber for composite Value Objects
                is_dash_border = True
                border_color = QColor("#FDE68A")

        if self.isSelected() or self.is_highlighted:
            pen = QPen(QColor("#FFFFFF"), 3.5, Qt.SolidLine)
        elif self.is_collapsed:
            pen = QPen(QColor("#FBBF24"), 2.2, Qt.SolidLine)
        elif is_dash_border:
            pen = QPen(border_color, 2.2, Qt.DashLine)
        else:
            pen = QPen(QColor("#1F2937"), 1.8, Qt.SolidLine)

        painter.setPen(pen)
        painter.setBrush(QBrush(base_color))
        painter.drawEllipse(QPointF(0, 0), self.radius, self.radius)

        # 3. Label Text
        painter.setPen(QColor("#FFFFFF"))
        font_size = 7 if NodeItem.show_node_ids else 9
        font = QFont("Sans-Serif", font_size, QFont.Bold)
        painter.setFont(font)
        
        if NodeItem.show_node_ids:
            display_text = f"{self.name}\n[{self.node_id}]"
        else:
            display_text = self.name if len(self.name) <= 16 else self.name[:14] + ".."
        text_rect = QRectF(-self.radius - 20, -self.radius, 2 * self.radius + 40, 2 * self.radius)
        painter.drawText(text_rect, Qt.AlignCenter | Qt.TextWordWrap, display_text)

        # 4. Energy Score Badge or Collapsed Cluster Badge
        if self.is_collapsed:
            badge_rect = QRectF(-self.radius - 14, self.radius + 4, 2 * self.radius + 28, 18)
            painter.setPen(QPen(QColor("#F59E0B"), 1.2))
            painter.setBrush(QBrush(QColor(15, 23, 42, 235)))
            painter.drawRoundedRect(badge_rect, 4, 4)
            
            painter.setPen(QColor("#FBBF24"))
            badge_font = QFont("Sans-Serif", 7, QFont.Bold)
            painter.setFont(badge_font)
            badge_str = f"📦 {self.total_cluster_count} nodes"
            painter.drawText(badge_rect, Qt.AlignCenter, badge_str)
        elif self.energy > 0:
            painter.setPen(QColor("#FBBF24"))
            badge_font = QFont("Sans-Serif", 8, QFont.Bold)
            painter.setFont(badge_font)
            score_text = f"★ {self.energy:.2f}"
            painter.drawText(QRectF(-self.radius, self.radius + 2, 2 * self.radius, 16), Qt.AlignCenter, score_text)

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemPositionHasChanged:
            for edge in self.edges:
                edge.adjust()
        return super().itemChange(change, value)

    def set_energy(self, energy: float):
        self.prepareGeometryChange()
        self.energy = energy
        if energy > 0:
            self.radius = self.base_radius + min(12.0, energy * 4.0)
        else:
            self.radius = self.base_radius
        self.update()


class EdgeItem(QGraphicsLineItem):
    """Directed or Bidirectional Arrow Edge between two NodeItems with Selection & Status Styling."""
    
    PARALLEL_EDGE_SPACING = 36.0

    def __init__(self, source_node: NodeItem, target_node: NodeItem, relation: str, properties: dict, is_registered: bool = True, is_symmetric: bool = False, edge_id: Optional[int] = None, parent=None):
        super().__init__(parent)
        self.edge_id = edge_id
        self.source_node = source_node
        self.target_node = target_node
        self.relation = relation
        self.properties = properties
        self.is_registered = is_registered
        self.is_symmetric = is_symmetric
        
        self.source_node.edges.append(self)
        self.target_node.edges.append(self)
        
        self.setZValue(1)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)
        self.is_hovered = False
        if self.relation == "has_field":
            field_name = self.properties.get("name", "field")
            symbol = f"──[.{field_name}]──►"
            self.setToolTip(f"{self.source_node.name} {symbol} {self.target_node.name}")
        elif self.relation == "type_param":
            param = self.properties.get("param", "Item")
            symbol = f"──[<{param}>]──►"
            self.setToolTip(f"{self.source_node.name} {symbol} {self.target_node.name}")
        elif self.relation == "instance_of_generic":
            symbol = "──[:instance_of_generic]──►"
            self.setToolTip(f"{self.source_node.name} {symbol} {self.target_node.name}")
        else:
            symbol = f"◄──[:{self.relation}]──►" if self.is_symmetric else f"──[:{self.relation}]──►"
            status_suffix = "" if self.is_registered else " [⚠️ Ad-hoc Unregistered]"
            self.setToolTip(f"{self.source_node.name} {symbol} {self.target_node.name}{status_suffix}")
        
        canon = tuple(sorted([self.source_node.node_id, self.target_node.node_id]))
        for e in list(self.source_node.edges):
            if e.source_node and e.target_node and tuple(sorted([e.source_node.node_id, e.target_node.node_id])) == canon:
                e.adjust()

    def detach(self):
        """Safely detaches this edge from connected nodes' edge lists."""
        s = self.source_node
        t = self.target_node
        if s and self in s.edges:
            s.edges.remove(self)
        if t and self in t.edges:
            t.edges.remove(self)
        if s and t:
            canon = tuple(sorted([s.node_id, t.node_id]))
            for e in list(s.edges):
                if e.source_node and e.target_node and tuple(sorted([e.source_node.node_id, e.target_node.node_id])) == canon:
                    e.adjust()

    def hoverEnterEvent(self, event):
        self.is_hovered = True
        self.setZValue(5)
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self.is_hovered = False
        self.setZValue(3 if self.isSelected() else 1)
        self.update()
        super().hoverLeaveEvent(event)

    def _should_show_label(self) -> bool:
        """Determines if the relation label badge should be rendered."""
        if self.is_hovered or self.isSelected():
            return True
        if self.source_node and self.source_node.isSelected():
            return True
        if self.target_node and self.target_node.isSelected():
            return True
        scene = self.scene()
        if scene and scene.views():
            app = scene.views()[0].window()
            active_node = getattr(app, 'selected_node_item', None)
            if active_node and (active_node == self.source_node or active_node == self.target_node):
                return True
            active_edge = getattr(app, 'selected_edge_item', None)
            if active_edge == self:
                return True
        return False

    def shape(self) -> QPainterPath:
        """Provides a generous 16px wide hitbox for effortless, non-pixel-perfect edge selection."""
        if not hasattr(self, 'path') or self.path.isEmpty():
            line = self.line()
            if line.length() == 0.0:
                return QPainterPath()
            path = QPainterPath()
            path.moveTo(line.p1())
            path.lineTo(line.p2())
        else:
            path = self.path

        stroker = QPainterPathStroker()
        stroker.setWidth(16.0)
        stroker.setCapStyle(Qt.RoundCap)
        stroker.setJoinStyle(Qt.RoundJoin)
        hit_path = stroker.createStroke(path)
        if self._should_show_label():
            mid_point = path.pointAtPercent(0.5)
            hit_path.addRect(QRectF(mid_point.x() - 45, mid_point.y() - 10, 90, 20))
        return hit_path

    def adjust(self):
        if not self.source_node or not self.target_node:
            return
        self.prepareGeometryChange()
        line = QLineF(self.source_node.pos(), self.target_node.pos())
        length = line.length()
        if length == 0.0:
            return
        
        src_offset = (line.unitVector().dx() * self.source_node.radius, line.unitVector().dy() * self.source_node.radius)
        tgt_offset = (line.unitVector().dx() * self.target_node.radius, line.unitVector().dy() * self.target_node.radius)
        
        r_sum = self.source_node.radius + self.target_node.radius
        if length > r_sum + 6.0:
            p1 = QPointF(self.source_node.pos().x() + src_offset[0], self.source_node.pos().y() + src_offset[1])
            p2 = QPointF(self.target_node.pos().x() - tgt_offset[0], self.target_node.pos().y() - tgt_offset[1])
        else:
            p1 = self.source_node.pos()
            p2 = self.target_node.pos()

        self.setLine(QLineF(p1, p2))
        self.p1 = p1
        self.p2 = p2

        # Multi-edge / Parallel edge offset calculation
        s_id = self.source_node.node_id
        t_id = self.target_node.node_id
        canon_pair = tuple(sorted([s_id, t_id]))
        shared = [
            e for e in getattr(self.source_node, 'edges', [])
            if e.source_node and e.target_node and tuple(sorted([e.source_node.node_id, e.target_node.node_id])) == canon_pair
        ]
        shared.sort(key=lambda e: (
            e.relation,
            e.properties.get("name", "") if isinstance(e.properties, dict) else "",
            getattr(e, 'edge_id', 0) or 0,
            e.source_node.node_id,
            id(e)
        ))

        num_shared = len(shared)
        if num_shared > 1:
            try:
                k = shared.index(self)
            except ValueError:
                k = 0
            idx = k - (num_shared - 1) / 2.0
            curve_offset = idx * self.PARALLEL_EDGE_SPACING
        else:
            curve_offset = 0.0

        self.curve_offset = curve_offset

        # Normal vector based on canonical direction (min_id -> max_id)
        if s_id < t_id:
            canon_dx = line.dx()
            canon_dy = line.dy()
        else:
            canon_dx = -line.dx()
            canon_dy = -line.dy()

        canon_len = math.hypot(canon_dx, canon_dy)
        if canon_len > 0:
            canon_normal = QPointF(-canon_dy / canon_len, canon_dx / canon_len)
        else:
            canon_normal = QPointF(0, 1)

        mid = (p1 + p2) / 2.0
        ctrl = mid + canon_normal * curve_offset
        self.ctrl_point = ctrl

        path = QPainterPath()
        path.moveTo(p1)
        if abs(curve_offset) < 0.1:
            path.lineTo(p2)
        else:
            path.quadTo(ctrl, p2)
        self.path = path
        self.update()

    def boundingRect(self) -> QRectF:
        extra = 55.0
        if hasattr(self, 'path') and not self.path.isEmpty():
            return self.path.boundingRect().adjusted(-extra, -extra, extra, extra)
        return QRectF(self.line().p1(), self.line().p2()).normalized().adjusted(-extra, -extra, extra, extra)

    def paint(self, painter: QPainter, option, widget=None):
        if not self.source_node or not self.target_node:
            return
        line = self.line()
        if line.length() == 0.0:
            return
        
        painter.setRenderHint(QPainter.Antialiasing)
        
        is_field = (self.relation == "has_field")
        is_type_param = (self.relation == "type_param")
        is_generic_inst = (self.relation == "instance_of_generic")
        
        # 1. Color, Width & Pen Style based on selection & registration
        if self.isSelected():
            line_color = QColor("#60A5FA") # Selected Cyan
            pen_style = Qt.DashLine if (is_field or is_type_param or is_generic_inst) else (Qt.DashLine if not self.is_registered else Qt.SolidLine)
            pen = QPen(line_color, 3.2, pen_style, Qt.RoundCap, Qt.RoundJoin)
        elif self.is_hovered:
            line_color = QColor("#93C5FD") # Hovered Light Cyan
            pen = QPen(line_color, 2.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        elif is_type_param:
            line_color = QColor("#A78BFA") # Soft purple for type_param
            pen = QPen(line_color, 2.0, Qt.DashLine, Qt.RoundCap, Qt.RoundJoin)
        elif is_generic_inst:
            line_color = QColor("#7C3AED") # Violet for instance_of_generic
            pen = QPen(line_color, 1.8, Qt.DotLine, Qt.RoundCap, Qt.RoundJoin)
        elif is_field:
            line_color = QColor("#64748B") # Muted Slate Blue for has_field composition
            pen = QPen(line_color, 1.8, Qt.DashLine, Qt.RoundCap, Qt.RoundJoin)
        elif not self.is_registered:
            line_color = QColor("#F87171") # Soft red for unregistered relations
            pen = QPen(line_color, 2.0, Qt.DashLine, Qt.RoundCap, Qt.RoundJoin)
        else:
            line_color = QColor("#9CA3AF") # Neutral grey for registered relations
            pen = QPen(line_color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

        painter.setPen(pen)
        if hasattr(self, 'path') and not self.path.isEmpty():
            painter.drawPath(self.path)
        else:
            painter.drawLine(line)

        # 2. Draw Arrow Head at Target (and at Source if symmetric)
        arrow_size = 10.0 if (is_field or is_type_param or is_generic_inst) else 11.0
        dest_p = getattr(self, 'p2', line.p2())
        ctrl = getattr(self, 'ctrl_point', (getattr(self, 'p1', line.p1()) + dest_p) / 2.0)
        angle = math.atan2(-(dest_p.y() - ctrl.y()), dest_p.x() - ctrl.x())
        
        arrow_p1 = dest_p - QPointF(math.sin(angle + math.pi / 3) * arrow_size, math.cos(angle + math.pi / 3) * arrow_size)
        arrow_p2 = dest_p - QPointF(math.sin(angle + math.pi - math.pi / 3) * arrow_size, math.cos(angle + math.pi - math.pi / 3) * arrow_size)
        
        arrow_head = QPolygonF([dest_p, arrow_p1, arrow_p2])
        painter.setBrush(QBrush(line_color))
        painter.setPen(Qt.NoPen)
        painter.drawPolygon(arrow_head)

        if self.is_symmetric and not (is_field or is_type_param or is_generic_inst):
            # Draw reverse arrow head at source for symmetric relationships
            src_p = getattr(self, 'p1', line.p1())
            src_angle = math.atan2(-(src_p.y() - ctrl.y()), src_p.x() - ctrl.x())
            src_arrow_p1 = src_p + QPointF(math.sin(src_angle + math.pi / 3) * arrow_size, math.cos(src_angle + math.pi / 3) * arrow_size)
            src_arrow_p2 = src_p + QPointF(math.sin(src_angle + math.pi - math.pi / 3) * arrow_size, math.cos(src_angle + math.pi - math.pi / 3) * arrow_size)
            src_arrow_head = QPolygonF([src_p, src_arrow_p1, src_arrow_p2])
            painter.drawPolygon(src_arrow_head)

        # 3. Draw Relation Label with Background Box (Only if selected, hovered, or touching selected node)
        if not self._should_show_label():
            return

        if hasattr(self, 'path') and not self.path.isEmpty():
            mid_point = self.path.pointAtPercent(0.5)
        else:
            mid_point = (line.p1() + line.p2()) / 2
        font = QFont("Sans-Serif", 7, QFont.Bold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        
        if is_field:
            field_name = self.properties.get("name", "field")
            badge_text = f".{field_name}"
            req = self.properties.get("required")
            if req:
                badge_text += " *"
            bg_color = QColor(15, 23, 42, 235)
            border_color = QColor("#475569")
            text_color = QColor("#93C5FD")
        elif is_type_param:
            param_name = self.properties.get("param", "Item")
            badge_text = f"<{param_name}>"
            bg_color = QColor(46, 16, 101, 240)
            border_color = QColor("#8B5CF6")
            text_color = QColor("#E9D5FF")
        elif is_generic_inst:
            badge_text = ":generic_of"
            bg_color = QColor(30, 27, 75, 240)
            border_color = QColor("#6D28D9")
            text_color = QColor("#C4B5FD")
        elif not self.is_registered:
            badge_text = f"⚠️ :{self.relation}"
            bg_color = QColor(127, 29, 29, 240) # Soft red pill background
            border_color = QColor("#EF4444")
            text_color = QColor("#FECACA")
        elif self.isSelected():
            badge_text = f":{self.relation}"
            bg_color = QColor(30, 58, 138, 240)
            border_color = QColor("#60A5FA")
            text_color = QColor("#FFFFFF")
        elif self.is_hovered:
            badge_text = f":{self.relation}"
            bg_color = QColor(30, 58, 138, 240)
            border_color = QColor("#93C5FD")
            text_color = QColor("#FFFFFF")
        else:
            badge_text = f":{self.relation}"
            bg_color = QColor(17, 24, 39, 220)
            border_color = QColor("#4B5563")
            text_color = QColor("#E5E7EB")
            
        text_w = fm.horizontalAdvance(badge_text) + 12
        text_h = 16
        label_rect = QRectF(mid_point.x() - text_w / 2, mid_point.y() - text_h / 2, text_w, text_h)
            
        painter.setPen(QPen(border_color, 1.0))
        painter.setBrush(QBrush(bg_color))
        painter.drawRoundedRect(label_rect, 3, 3)
        
        painter.setPen(text_color)
        painter.drawText(label_rect, Qt.AlignCenter, badge_text)


class GraphView(QGraphicsView):
    """Zoomable, Pannable Interactive Graph Canvas with Drag-to-Connect and Touchpad Gestures."""
    
    node_selected = Signal(object)
    edge_selected = Signal(object)
    create_edge_requested = Signal(str, str) # (source_id, target_id)
    create_node_requested = Signal(float, float) # (canvas_x, canvas_y)
    delete_selected_requested = Signal()
    toggle_collapse_requested = Signal(str) # (node_id)
    expand_type_requested = Signal(str, str) # (node_id, target_type)
    
    MIN_ZOOM = 0.01
    MAX_ZOOM = 4.00
    
    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setBackgroundBrush(QBrush(QColor("#111827"))) # Dark Slate
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        
        # Touchpad Pinch Gesture
        self.viewport().grabGesture(Qt.PinchGesture)
        
        # Drag-to-Connect state
        self.connecting_source: Optional[NodeItem] = None
        self.temp_connection_line: Optional[QGraphicsLineItem] = None
        
        # Interactive Node Drag state
        self.dragged_node: Optional[NodeItem] = None
        self.drag_start_pos = QPointF(0, 0)
        self.is_node_dragging: bool = False

        # Physics simulation timer
        self.physics_timer = QTimer(self)
        self.physics_timer.timeout.connect(self._step_physics)
        self.physics_steps = 0
        self.initial_physics_steps = 0

    def apply_zoom(self, factor: float):
        current_zoom = self.transform().m11()
        new_zoom = current_zoom * factor
        if new_zoom < self.MIN_ZOOM:
            factor = self.MIN_ZOOM / current_zoom
        elif new_zoom > self.MAX_ZOOM:
            factor = self.MAX_ZOOM / current_zoom
        if abs(factor - 1.0) > 0.001:
            self.scale(factor, factor)

    def fit_in_view_clamped(self, rect: QRectF, min_zoom: float = 0.01, max_zoom: float = 1.3):
        """Fits rectangle into viewport while respecting MIN_ZOOM and MAX_ZOOM boundaries."""
        self.fitInView(rect, Qt.KeepAspectRatio)
        current_zoom = self.transform().m11()
        effective_min = max(self.MIN_ZOOM, min_zoom)
        effective_max = min(self.MAX_ZOOM, max_zoom)
        if current_zoom < effective_min:
            factor = effective_min / current_zoom
            self.scale(factor, factor)
        elif current_zoom > effective_max:
            factor = effective_max / current_zoom
            self.scale(factor, factor)

    def viewportEvent(self, event: QEvent) -> bool:
        if event.type() == QEvent.NativeGesture:
            if event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                factor = 1.0 + event.value()
                self.apply_zoom(factor)
                return True
        elif event.type() == QEvent.Gesture:
            gesture_event = event
            pinch = gesture_event.gesture(Qt.PinchGesture)
            if pinch:
                self.apply_zoom(pinch.scaleFactor())
                return True
        return super().viewportEvent(event)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            if delta != 0:
                factor = 1.12 if delta > 0 else 1.0 / 1.12
                self.apply_zoom(factor)
            event.accept()
        else:
            pixel_delta = event.pixelDelta()
            angle_delta = event.angleDelta()
            dx = pixel_delta.x() if not pixel_delta.isNull() else (angle_delta.x() / 2.0)
            dy = pixel_delta.y() if not pixel_delta.isNull() else (angle_delta.y() / 2.0)
            if dx != 0 or dy != 0:
                h_bar = self.horizontalScrollBar()
                v_bar = self.verticalScrollBar()
                h_bar.setValue(int(h_bar.value() - dx))
                v_bar.setValue(int(v_bar.value() - dy))
            event.accept()

    def _find_node_at_pos(self, view_pos) -> Optional[NodeItem]:
        """Finds a NodeItem under or near the given viewport position."""
        item = self.itemAt(view_pos)
        if isinstance(item, NodeItem):
            return item
        scene_pos = self.mapToScene(view_pos)
        rect = QRectF(scene_pos.x() - 20, scene_pos.y() - 20, 40, 40)
        for it in self.scene().items(rect):
            if isinstance(it, NodeItem):
                return it
        return None

    def mousePressEvent(self, event):
        item = self.itemAt(event.pos())
        
        # Shift+Click or Shift+Drag connection
        if event.button() == Qt.LeftButton and (event.modifiers() & Qt.ShiftModifier):
            node_target = self._find_node_at_pos(event.pos())
            if node_target:
                app = self.window()
                active_selected = getattr(app, 'selected_node_item', None)
                # Two-step Shift+Click: if Node A is already selected and user Shift+Clicks Node B -> Connect!
                if active_selected and active_selected != node_target:
                    self.create_edge_requested.emit(active_selected.node_id, node_target.node_id)
                    event.accept()
                    return
                else:
                    # One-step Shift+Drag: start drawing rubberband connection line from this node
                    self.connecting_source = node_target
                    scene_pos = self.mapToScene(event.pos())
                    self.temp_connection_line = QGraphicsLineItem(QLineF(node_target.pos(), scene_pos))
                    self.temp_connection_line.setPen(QPen(QColor("#60A5FA"), 2.5, Qt.DashLine))
                    self.temp_connection_line.setZValue(10)
                    self.scene().addItem(self.temp_connection_line)
                    event.accept()
                    return
            
        if event.button() == Qt.LeftButton:
            if not (event.modifiers() & Qt.ShiftModifier) and isinstance(item, NodeItem):
                self.dragged_node = item
                self.drag_start_pos = event.pos()
                self.is_node_dragging = False
                if self.physics_timer.isActive():
                    self.physics_timer.stop()
                    self.physics_steps = 0

            if isinstance(item, NodeItem):
                self.node_selected.emit(item)
            elif isinstance(item, EdgeItem):
                self.edge_selected.emit(item)
            else:
                self.node_selected.emit(None)
                
        elif event.button() == Qt.MiddleButton or (event.button() == Qt.RightButton and not item):
            self.setDragMode(QGraphicsView.ScrollHandDrag)
            
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.connecting_source and self.temp_connection_line:
            scene_pos = self.mapToScene(event.pos())
            self.temp_connection_line.setLine(QLineF(self.connecting_source.pos(), scene_pos))
            event.accept()
            return

        if self.dragged_node and not self.is_node_dragging:
            if (event.pos() - self.drag_start_pos).manhattanLength() > 4:
                self.is_node_dragging = True
                self.dragged_node.is_pinned = True
                self.dragged_node._update_tooltip()

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.connecting_source and self.temp_connection_line:
            self.scene().removeItem(self.temp_connection_line)
            self.temp_connection_line = None
            
            target_item = self._find_node_at_pos(event.pos())
            if isinstance(target_item, NodeItem) and target_item != self.connecting_source:
                self.create_edge_requested.emit(self.connecting_source.node_id, target_item.node_id)
                
            self.connecting_source = None
            event.accept()
            return

        was_dragging = self.is_node_dragging
        self.is_node_dragging = False
        self.dragged_node = None

        self.setDragMode(QGraphicsView.RubberBandDrag)
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        item = self.itemAt(event.pos())
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background-color: #1F2937; color: #F9FAFB; border: 1px solid #374151; padding: 4px; }
            QMenu::item { padding: 6px 20px; }
            QMenu::item:selected { background-color: #3B82F6; }
        """)
        
        scene_pt = self.mapToScene(event.pos())
        
        if isinstance(item, NodeItem):
            self.scene().clearSelection()
            item.setSelected(True)
            self.node_selected.emit(item)
            
            app = self.window()
            if item.is_collapsed:
                act_expand = menu.addAction(f"▶️ Expand '{item.name}' ({item.total_cluster_count} nodes)")
                act_expand.triggered.connect(lambda: self.toggle_collapse_requested.emit(item.node_id))
                
                # Check if multiple types are collapsed in this cluster
                if hasattr(app, "get_cluster_type_breakdown"):
                    types_breakdown = app.get_cluster_type_breakdown(item.node_id)
                    if len(types_breakdown) > 1:
                        sub_menu = menu.addMenu("▶️ Expand by Type...")
                        sub_menu.setStyleSheet(menu.styleSheet())
                        for t_name, count in sorted(types_breakdown.items(), key=lambda x: -x[1]):
                            sub_act = sub_menu.addAction(f"Expand {count} {t_name}(s)")
                            sub_act.triggered.connect(lambda checked=False, t=t_name, nid=item.node_id: self.expand_type_requested.emit(nid, t))
            else:
                if len(item.edges) > 1 or (hasattr(app, "has_collapsible_neighbors") and app.has_collapsible_neighbors(item.node_id)):
                    act_collapse = menu.addAction(f"◀️ Collapse '{item.name}' into 1 Node")
                    act_collapse.triggered.connect(lambda: self.toggle_collapse_requested.emit(item.node_id))

            act_edit = menu.addAction(f"✏️ Inspect & Edit '{item.name}'")
            act_edit.triggered.connect(lambda: self.node_selected.emit(item))
            
            if getattr(item, "is_pinned", False):
                act_pin = menu.addAction(f"📌 Unpin '{item.name}'")
                act_pin.triggered.connect(lambda checked=False, n=item: self._set_node_pinned(n, False))
            else:
                act_pin = menu.addAction(f"📌 Pin '{item.name}'")
                act_pin.triggered.connect(lambda checked=False, n=item: self._set_node_pinned(n, True))

            act_del = menu.addAction(f"🗑️ Delete Node '{item.name}'")
            act_del.triggered.connect(self.delete_selected_requested.emit)
            
        elif isinstance(item, EdgeItem):
            self.scene().clearSelection()
            item.setSelected(True)
            self.edge_selected.emit(item)
            
            rel_label = f":{item.relation}"
            if item.relation == "has_field" and isinstance(item.properties, dict) and "name" in item.properties:
                rel_label = f":has_field .{item.properties['name']}"
            elif item.relation == "type_param" and isinstance(item.properties, dict) and "param" in item.properties:
                rel_label = f":type_param <{item.properties['param']}>"
            act_del = menu.addAction(f"🗑️ Delete Edge '{rel_label}'")
            act_del.triggered.connect(self.delete_selected_requested.emit)
            
        else:
            act_add = menu.addAction("➕ Create Node Here...")
            act_add.triggered.connect(lambda: self.create_node_requested.emit(scene_pt.x(), scene_pt.y()))
            
            act_fit = menu.addAction("🔍 Fit All in View")
            act_fit.triggered.connect(lambda: self.window()._fit_in_view() if hasattr(self.window(), '_fit_in_view') else None)
            
        menu.exec(event.globalPos())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_selected_requested.emit()
            event.accept()
        else:
            super().keyPressEvent(event)

    def start_physics(self, steps=140):
        nodes_count = len([i for i in self.scene().items() if isinstance(i, NodeItem)])
        if nodes_count > 600:
            self.physics_steps = 0
            self.initial_physics_steps = 0
            return
        elif nodes_count > 250:
            self.physics_steps = min(steps, 45)
        elif nodes_count > 100:
            self.physics_steps = min(steps, 80)
        else:
            self.physics_steps = steps
        self.initial_physics_steps = self.physics_steps

        if self.physics_steps > 0 and not self.physics_timer.isActive():
            self.physics_timer.start(16)

    def _set_node_pinned(self, node: NodeItem, pinned: bool):
        node.is_pinned = pinned
        node._update_tooltip()
        node.update()

    def _step_physics(self):
        nodes = [i for i in self.scene().items() if isinstance(i, NodeItem)]
        if not nodes:
            self.physics_timer.stop()
            self.viewport().update()
            return

        if self.physics_steps <= 0:
            self.physics_timer.stop()
            self.viewport().update()
            return

        self.physics_steps -= 1
        total_steps = max(1, getattr(self, "initial_physics_steps", 140))
        progress = 1.0 - (self.physics_steps / total_steps)
        # Simulated annealing: temperature caps max displacement per step
        temp = max(0.8, 26.0 * (1.0 - progress))
        damping = 0.82 + 0.10 * progress

        repulsion = 26000.0
        spring_k = 0.008
        spring_len = 190.0
        center_gravity = 0.0004

        # 1. Repulsion & Hard Collision Avoidance
        for i, n1 in enumerate(nodes):
            for n2 in nodes[i + 1:]:
                dx = n1.x() - n2.x()
                dy = n1.y() - n2.y()
                dist = math.sqrt(dx * dx + dy * dy)
                if dist < 0.001:
                    dx = (hash(n1.node_id) % 17 - 8.0) or 1.0
                    dy = (hash(n2.node_id) % 19 - 9.0) or 1.0
                    dist = math.sqrt(dx * dx + dy * dy)

                # Hard anti-overlap push when nodes are closer than combined radii + safety margin
                min_dist = n1.radius + n2.radius + 35.0
                if dist < min_dist:
                    overlap = min_dist - dist
                    push = (overlap / dist) * 1.8
                    if not getattr(n1, "is_pinned", False) and n1 != self.dragged_node:
                        n1.velocity += QPointF(dx * push, dy * push)
                    if not getattr(n2, "is_pinned", False) and n2 != self.dragged_node:
                        n2.velocity -= QPointF(dx * push, dy * push)

                if dist < 800:
                    force = repulsion / (dist * dist)
                    fx = (dx / dist) * force
                    fy = (dy / dist) * force
                    if not getattr(n1, "is_pinned", False) and n1 != self.dragged_node:
                        n1.velocity += QPointF(fx, fy)
                    if not getattr(n2, "is_pinned", False) and n2 != self.dragged_node:
                        n2.velocity -= QPointF(fx, fy)

        # 2. Springs (calculated once per unique node pair so multi-edges don't multiply spring stiffness)
        seen_pairs = set()
        edges = [i for i in self.scene().items() if isinstance(i, EdgeItem)]
        for e in edges:
            n1 = e.source_node
            n2 = e.target_node
            if not n1 or not n2 or n1 == n2:
                continue
            pair_key = (min(id(n1), id(n2)), max(id(n1), id(n2)))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)

            dx = n2.x() - n1.x()
            dy = n2.y() - n1.y()
            dist = math.sqrt(dx * dx + dy * dy) or 1.0
            force = (dist - spring_len) * spring_k
            fx = (dx / dist) * force
            fy = (dy / dist) * force
            if not getattr(n1, "is_pinned", False) and n1 != self.dragged_node:
                n1.velocity += QPointF(fx, fy)
            if not getattr(n2, "is_pinned", False) and n2 != self.dragged_node:
                n2.velocity -= QPointF(fx, fy)

        # 3. Center Gravity & Movement
        for n in nodes:
            if getattr(n, "is_pinned", False) or n == self.dragged_node:
                n.velocity = QPointF(0, 0)
                continue

            n.velocity += QPointF(-n.x() * center_gravity, -n.y() * center_gravity)
            n.velocity *= damping
            v_mag = math.sqrt(n.velocity.x() ** 2 + n.velocity.y() ** 2)
            if v_mag > temp:
                scale = temp / v_mag
                n.velocity = QPointF(n.velocity.x() * scale, n.velocity.y() * scale)
            n.setPos(n.pos() + n.velocity)

        self.viewport().update()


DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "graph.db")


class SchemaPropertyForm(QWidget):
    """
    Dynamic schema-driven form editor that renders labeled input controls for primitive
    and declared schema fields based on the type's metamodel definition, with an optional
    section for raw JSON / extra undeclared properties.
    """
    changed = Signal()

    def __init__(self, engine: GraphEngine, parent=None, show_extra_json=True):
        super().__init__(parent)
        self.engine = engine
        self.show_extra_json = show_extra_json
        self.layout = QFormLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(6)
        self._fields = []
        self._widgets = {}
        self._extra_props = {}
        self.txt_extra_json = None
        self._updating = False

    def set_type_and_values(
        self,
        node_type: str,
        properties: Optional[Dict[str, Any]] = None,
        use_defaults: bool = False,
        node_name: Optional[str] = None
    ):
        self._updating = True
        # Clear existing layout items
        while self.layout.count() > 0:
            item = self.layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self._widgets.clear()
        self._extra_props.clear()

        if properties is None:
            properties = {}
        else:
            properties = dict(properties)

        if use_defaults and not properties:
            properties = self.engine.get_type_template_properties(node_type)

        fields = self.engine.get_type_fields(node_type)
        if not fields:
            fmt = self.engine.get_type_format_string(node_type)
            if fmt:
                import re
                vars_found = re.findall(r'\$([a-zA-Z0-9_]+)', fmt)
                if vars_found:
                    fields = [{'name': v, 'type': 'String', 'required': False} for v in vars_found]
            if not fields:
                fields = [{'name': 'name', 'type': 'String', 'required': True}]

        self._fields = fields
        declared_names = set()

        for f in fields:
            fname = f['name']
            ftype = f.get('type', 'String')
            req = f.get('required', False)
            declared_names.add(fname)
            val = properties.get(fname, None)
            if val is None and fname == 'birth_date' and 'birthday' in properties:
                val = properties.get('birthday')
            elif val is None and fname == 'birthday' and 'birth_date' in properties:
                val = properties.get('birth_date')
            if fname == 'name' and (val is None or str(val).strip() == '') and node_name:
                val = node_name
                properties['name'] = val

            lbl_text = fname.replace('_', ' ').title()
            if req:
                lbl_text += ' *'
            lbl = QLabel(lbl_text + ':')
            lbl.setStyleSheet('color: #E5E7EB; font-size: 11px; font-weight: 500;')

            if ftype == 'Boolean':
                chk = QCheckBox()
                chk.setChecked(bool(val) if val is not None else False)
                chk.stateChanged.connect(self._on_field_changed)
                self._widgets[fname] = ('bool', chk)
                self.layout.addRow(lbl, chk)
            else:
                edit = QLineEdit()
                edit.setStyleSheet('font-size: 11px; padding: 4px;')
                if val is not None:
                    if isinstance(val, (dict, list)):
                        edit.setText(json.dumps(val))
                    else:
                        edit.setText(str(val))
                if ftype == 'DateTime':
                    edit.setPlaceholderText('YYYY-MM-DD or ISO 8601')
                elif ftype == 'Integer':
                    edit.setPlaceholderText('Integer number (e.g. 42)')
                elif ftype == 'Float':
                    edit.setPlaceholderText('Decimal number (e.g. 3.14)')
                elif ftype in ('GeoPoint', 'Money', 'TimeRange'):
                    edit.setPlaceholderText(f'{ftype} object or JSON')
                edit.textChanged.connect(self._on_field_changed)
                self._widgets[fname] = (ftype, edit)
                self.layout.addRow(lbl, edit)

        # Undeclared extra properties
        extra = {k: v for k, v in properties.items() if k not in declared_names}
        if 'birth_date' in declared_names and 'birthday' in extra:
            del extra['birthday']
        elif 'birthday' in declared_names and 'birth_date' in extra:
            del extra['birth_date']
        if node_type == 'Person' and 'name' in extra:
            del extra['name']
        if self.show_extra_json:
            self.txt_extra_json = QTextEdit()
            self.txt_extra_json.setMinimumHeight(120)
            self.txt_extra_json.setStyleSheet("""
                QTextEdit {
                    font-family: 'Consolas', 'Fira Code', 'Monaco', 'Courier New', monospace;
                    font-size: 11px;
                    background-color: #111827;
                    color: #FFFFFF;
                    border: 1px solid #4B5563;
                    border-radius: 4px;
                    padding: 6px;
                }
            """)
            if extra:
                self.txt_extra_json.setText(json.dumps(extra, indent=2))
            else:
                self.txt_extra_json.setText('{}')
            self.txt_extra_json.textChanged.connect(self._on_field_changed)
            self.lbl_extra = QLabel('Extra JSON:')
            self.lbl_extra.setStyleSheet('color: #E5E7EB; font-size: 11px; font-weight: 500;')

            self.btn_toggle_extra = QPushButton('+ Add Custom Properties (JSON)')
            self.btn_toggle_extra.setStyleSheet("""
                QPushButton {
                    background-color: #1F2937;
                    color: #9CA3AF;
                    border: 1px dashed #4B5563;
                    border-radius: 4px;
                    padding: 4px 8px;
                    font-size: 11px;
                    text-align: left;
                }
                QPushButton:hover {
                    color: #F3F4F6;
                    border-color: #6B7280;
                    background-color: #374151;
                }
            """)

            def _reveal_extra():
                self.btn_toggle_extra.setVisible(False)
                self.lbl_extra.setVisible(True)
                self.txt_extra_json.setVisible(True)
                self.txt_extra_json.setFocus()

            self.btn_toggle_extra.clicked.connect(_reveal_extra)

            self.layout.addRow(self.btn_toggle_extra)
            self.layout.addRow(self.lbl_extra, self.txt_extra_json)

            if extra:
                self.btn_toggle_extra.setVisible(False)
                self.lbl_extra.setVisible(True)
                self.txt_extra_json.setVisible(True)
            else:
                self.btn_toggle_extra.setVisible(True)
                self.lbl_extra.setVisible(False)
                self.txt_extra_json.setVisible(False)
        else:
            self._extra_props = extra

        self._updating = False

    def _on_field_changed(self, *args):
        if not self._updating:
            self.changed.emit()

    def get_properties(self) -> Dict[str, Any]:
        props = {}
        for fname, (wtype, widget) in self._widgets.items():
            if wtype == 'bool':
                props[fname] = widget.isChecked()
            else:
                text = widget.text().strip()
                if text:
                    if wtype == 'Integer':
                        try:
                            props[fname] = int(text)
                            continue
                        except ValueError:
                            pass
                    elif wtype == 'Float':
                        try:
                            props[fname] = float(text)
                            continue
                        except ValueError:
                            pass
                    if (text.startswith('{') and text.endswith('}')) or (text.startswith('[') and text.endswith(']')):
                        try:
                            props[fname] = json.loads(text)
                            continue
                        except Exception:
                            pass
                    props[fname] = text
        if self.show_extra_json and self.txt_extra_json:
            try:
                extra = json.loads(self.txt_extra_json.toPlainText().strip() or '{}')
                if isinstance(extra, dict):
                    props.update(extra)
            except Exception:
                pass
        elif self._extra_props:
            props.update(self._extra_props)
        return props


class GraphExplorerApp(QMainWindow):
    """Main Application Window with Interactive Graph Editing."""
    
    def __init__(self, db_path: Optional[str] = None):
        super().__init__()
        self.db_path = db_path or DEFAULT_DB
        self.engine = GraphEngine(self.db_path)
        
        self.setWindowTitle("Graph Node Explorer & Editor - SQLite Property Graph")
        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            target_w = min(1200, int(avail.width() * 0.85))
            target_h = min(800, int(avail.height() * 0.85))
            self.resize(max(800, target_w), max(550, target_h))
        else:
            self.resize(1150, 750)
        self.setMinimumSize(640, 480)
        self.setStyleSheet("""
            QMainWindow { background-color: #111827; color: #F9FAFB; }
            QWidget { background-color: #111827; color: #F9FAFB; font-family: 'Segoe UI', 'Ubuntu', sans-serif; }
            QTabWidget::pane { border: 1px solid #374151; background: #1F2937; border-radius: 6px; }
            QTabBar::tab { background: #1F2937; color: #9CA3AF; padding: 8px 16px; margin-right: 2px; border-top-left-radius: 4px; border-top-right-radius: 4px; }
            QTabBar::tab:selected { background: #374151; color: #F9FAFB; font-weight: bold; }
            QLineEdit, QTextEdit, QComboBox, QSpinBox, QDoubleSpinBox { background-color: #1F2937; border: 1px solid #4B5563; border-radius: 4px; padding: 6px; color: #F9FAFB; }
            QPushButton { background-color: #3B82F6; color: white; border: none; border-radius: 4px; padding: 7px 14px; font-weight: bold; }
            QPushButton:hover { background-color: #2563EB; }
            QPushButton:pressed { background-color: #1D4ED8; }
            QPushButton#secondaryBtn { background-color: #374151; color: #E5E7EB; }
            QPushButton#secondaryBtn:hover { background-color: #4B5563; }
            QPushButton#dangerBtn { background-color: #DC2626; color: white; }
            QPushButton#dangerBtn:hover { background-color: #B91C1C; }
            QTableWidget { 
                background-color: #0F172A; 
                alternate-background-color: #1E293B; 
                gridline-color: #334155; 
                border: 1px solid #334155; 
                color: #F8FAFC; 
                selection-background-color: #2563EB; 
                selection-color: #FFFFFF; 
            }
            QTableWidget::item { 
                color: #F8FAFC; 
                padding: 4px 6px; 
            }
            QTableWidget::item:alternate { 
                background-color: #1E293B; 
                color: #F8FAFC; 
            }
            QTableWidget::item:selected { 
                background-color: #2563EB; 
                color: #FFFFFF; 
            }
            QHeaderView::section { 
                background-color: #1E293B; 
                color: #94A3B8; 
                padding: 6px; 
                border: 1px solid #334155; 
                font-weight: bold; 
            }
            QTableCornerButton::section {
                background-color: #1E293B;
                border: 1px solid #334155;
            }
            QGroupBox { border: 1px solid #374151; border-radius: 6px; margin-top: 12px; padding-top: 10px; font-weight: bold; }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #60A5FA; }
        """)
        
        self.node_items_map: Dict[str, NodeItem] = {}
        self.selected_node_item: Optional[NodeItem] = None
        self.selected_edge_item: Optional[EdgeItem] = None
        
        # In-memory graph data & collapsed cluster state
        self.all_node_rows: Dict[str, dict] = {}
        self.all_edge_rows: List[dict] = []
        self.collapsed_clusters: Dict[str, Set[str]] = {}
        
        # Track active view mode and query result subgraph filters
        self.current_view_mode: str = "data"
        self.current_subgraph_node_ids: Optional[Set[str]] = None
        self.current_subgraph_edge_ids: Optional[Set[int]] = None
        
        self._init_ui()
        self.load_graph_data(mode="data")

    def _init_ui(self):
        main_widget = QWidget()
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(10, 10, 10, 10)
        
        # 1. Top Control Bar (Two compact, responsive rows)
        toolbar_container = QVBoxLayout()
        toolbar_container.setSpacing(4)
        toolbar_container.setContentsMargins(0, 0, 0, 0)
        
        # Row 1: View Mode, Search, and Canvas Navigation
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        
        row1.addWidget(QLabel("View:"))
        self.mode_combo = QComboBox()
        self.mode_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mode_combo.setMinimumContentsLength(12)
        self.mode_combo.addItems(["Data Entities Only", "Schema / Metamodel Only", "All Nodes (Data + Schema)"])
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        row1.addWidget(self.mode_combo)
        
        row1.addSpacing(6)
        
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search graph (FTS5: Serena, Practice, Coach)...")
        self.search_input.setMinimumWidth(80)
        self.search_input.returnPressed.connect(self._on_search)
        row1.addWidget(self.search_input)
        
        search_btn = QPushButton("Search")
        search_btn.clicked.connect(self._on_search)
        row1.addWidget(search_btn)
        
        row1.addStretch()
        
        zoom_in_btn = QPushButton("🔍 +")
        zoom_in_btn.setObjectName("secondaryBtn")
        zoom_in_btn.setToolTip("Zoom In")
        zoom_in_btn.clicked.connect(lambda: self.view.apply_zoom(1.2))
        row1.addWidget(zoom_in_btn)
        
        zoom_out_btn = QPushButton("🔍 -")
        zoom_out_btn.setObjectName("secondaryBtn")
        zoom_out_btn.setToolTip("Zoom Out")
        zoom_out_btn.clicked.connect(lambda: self.view.apply_zoom(1.0 / 1.2))
        row1.addWidget(zoom_out_btn)
        
        fit_btn = QPushButton("Fit In View")
        fit_btn.setObjectName("secondaryBtn")
        fit_btn.setToolTip("Fit all visible nodes in canvas view")
        fit_btn.clicked.connect(self._fit_in_view)
        row1.addWidget(fit_btn)
        
        relayout_btn = QPushButton("Re-Layout")
        relayout_btn.setObjectName("secondaryBtn")
        relayout_btn.setToolTip("Unpin nodes and re-run force-directed physics layout")
        relayout_btn.clicked.connect(self._on_relayout_clicked)
        row1.addWidget(relayout_btn)
        
        toolbar_container.addLayout(row1)
        
        # Row 2: Visibility Filters and Hub Clustering
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        
        self.chk_show_ids = QCheckBox("Show Node IDs")
        self.chk_show_ids.setStyleSheet("color: #D1D5DB; font-size: 11px;")
        self.chk_show_ids.toggled.connect(self._on_toggle_show_ids)
        row2.addWidget(self.chk_show_ids)
        
        self.chk_show_messages = QCheckBox("Show Messages")
        self.chk_show_messages.setStyleSheet("color: #D1D5DB; font-size: 11px;")
        self.chk_show_messages.setChecked(True)
        self.chk_show_messages.setToolTip("In Data View, toggle display of individual Message nodes on the canvas")
        self.chk_show_messages.toggled.connect(lambda: self.load_graph_data(mode=self._current_mode()))
        row2.addWidget(self.chk_show_messages)
        
        self.chk_show_primitives = QCheckBox("Show Primitives")
        self.chk_show_primitives.setStyleSheet("color: #D1D5DB; font-size: 11px;")
        self.chk_show_primitives.setChecked(True)
        self.chk_show_primitives.setToolTip("In Schema View, toggle visibility of primitive types (String, Integer, Float, DateTime)")
        self.chk_show_primitives.toggled.connect(self._on_toggle_show_primitives)
        self.chk_show_primitives.setVisible(False)
        row2.addWidget(self.chk_show_primitives)
        
        row2.addSpacing(10)
        
        self.chk_auto_collapse = QCheckBox("Auto-Collapse")
        self.chk_auto_collapse.setStyleSheet("color: #D1D5DB; font-size: 11px;")
        self.chk_auto_collapse.setChecked(True)
        self.chk_auto_collapse.setToolTip("Automatically collapse dense hub nodes (> N neighbors) into a single cluster node")
        self.chk_auto_collapse.toggled.connect(lambda: self.load_graph_data(mode=self._current_mode()))
        row2.addWidget(self.chk_auto_collapse)

        lbl_thresh = QLabel(">")
        lbl_thresh.setStyleSheet("color: #9CA3AF; font-size: 11px; font-weight: bold;")
        row2.addWidget(lbl_thresh)

        self.spin_collapse_thresh = QSpinBox()
        self.spin_collapse_thresh.setRange(2, 500)
        self.spin_collapse_thresh.setValue(10)
        self.spin_collapse_thresh.setToolTip("Hub neighbor threshold: nodes with more than N neighbors will be collapsed")
        self.spin_collapse_thresh.setFixedWidth(50)
        self.spin_collapse_thresh.valueChanged.connect(lambda: self.load_graph_data(mode=self._current_mode()))
        row2.addWidget(self.spin_collapse_thresh)

        row2.addSpacing(4)

        btn_collapse_all = QPushButton("📦 Collapse")
        btn_collapse_all.setObjectName("secondaryBtn")
        btn_collapse_all.setToolTip("Collapse selected node, or collapse all hubs with >= threshold neighbors")
        btn_collapse_all.clicked.connect(self.handle_collapse_button)
        row2.addWidget(btn_collapse_all)

        btn_expand_all = QPushButton("🌐 Expand All")
        btn_expand_all.setObjectName("secondaryBtn")
        btn_expand_all.setToolTip("Expand all collapsed clusters on the canvas")
        btn_expand_all.clicked.connect(self.expand_all_nodes)
        row2.addWidget(btn_expand_all)
        
        row2.addStretch()
        toolbar_container.addLayout(row2)
        
        main_layout.addLayout(toolbar_container)
        
        # 2. Central Splitter
        splitter = QSplitter(Qt.Horizontal)
        
        self.scene = QGraphicsScene(self)
        self.scene.setSceneRect(-2000, -2000, 4000, 4000)
        self.scene.selectionChanged.connect(self._on_scene_selection_changed)
        self.view = GraphView(self.scene)
        self.view.node_selected.connect(self._on_node_selected)
        self.view.edge_selected.connect(self._on_edge_selected)
        self.view.create_edge_requested.connect(self._prompt_create_edge)
        self.view.create_node_requested.connect(self._prompt_create_node_at_pos)
        self.view.delete_selected_requested.connect(self._delete_current_selection)
        self.view.toggle_collapse_requested.connect(self._on_toggle_collapse)
        self.view.expand_type_requested.connect(self.expand_node)
        splitter.addWidget(self.view)
        
        # Right Panel Tabs
        self.right_panel = QTabWidget()
        self.right_panel.setMinimumWidth(320)
        
        # Tab 1: Inspector
        self.tab_inspector = self._build_inspector_tab()
        self.right_panel.addTab(self.tab_inspector, "Inspector")
        
        # Tab 2: Spreading Activation
        self.tab_activation = self._build_activation_tab()
        self.right_panel.addTab(self.tab_activation, "Spreading Activation")
        
        # Tab 3: Cypher Studio
        self.tab_cypher = self._build_cypher_tab()
        self.right_panel.addTab(self.tab_cypher, "Cypher Studio")
        
        # Tab 4: Add Entity
        self.tab_add = self._build_add_data_tab()
        self.right_panel.addTab(self.tab_add, "Add New Entity")
        
        splitter.addWidget(self.right_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        
        main_layout.addWidget(splitter)
        self.setCentralWidget(main_widget)
        
        # 3. Dedicated Bottom Status Bar
        status_bar = self.statusBar()
        status_bar.setStyleSheet("QStatusBar { background-color: #0F172A; color: #94A3B8; border-top: 1px solid #1F2937; font-size: 11px; }")
        self.lbl_canvas_status = QLabel("Ready")
        self.lbl_canvas_status.setStyleSheet("color: #9CA3AF; font-size: 11px; padding: 2px 8px;")
        self.lbl_canvas_status.setMinimumWidth(50)
        self.lbl_canvas_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        status_bar.addWidget(self.lbl_canvas_status, 1)

    def _on_relayout_clicked(self):
        for item in self.scene.items():
            if isinstance(item, NodeItem):
                item.is_pinned = False
                item._update_tooltip()
        self.view.start_physics(140)

    def _on_toggle_show_ids(self, checked: bool):
        NodeItem.show_node_ids = checked
        self.scene.update()

    def _on_toggle_show_primitives(self, checked: bool):
        if self._current_mode() == "schema":
            self.load_graph_data(mode="schema")

    def _build_inspector_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)
        
        # Empty state / helper when nothing is selected
        self.lbl_no_selection = QLabel("💡 Select a node or edge on the canvas to inspect its properties and connections.")
        self.lbl_no_selection.setAlignment(Qt.AlignCenter)
        self.lbl_no_selection.setWordWrap(True)
        self.lbl_no_selection.setStyleSheet("color: #9CA3AF; font-size: 12px; padding: 40px 16px;")
        layout.addWidget(self.lbl_no_selection)

        # --- Node Inspector Sub-Tabs (Properties vs Connected Neighbors) ---
        self.inspector_node_tabs = QTabWidget()
        self.inspector_node_tabs.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #374151; background: #1F2937; border-radius: 4px; }
            QTabBar::tab { background: #1F2937; color: #9CA3AF; padding: 6px 14px; margin-right: 2px; font-weight: bold; font-size: 11px; }
            QTabBar::tab:selected { background: #374151; color: #F9FAFB; }
        """)

        # Sub-tab 1: Node Properties
        tab_props = QWidget()
        layout_props = QVBoxLayout(tab_props)
        layout_props.setContentsMargins(6, 6, 6, 6)
        layout_props.setSpacing(6)

        scroll_props = QScrollArea()
        scroll_props.setWidgetResizable(True)
        scroll_props.setFrameShape(QFrame.NoFrame)
        scroll_content = QWidget()
        f_node = QFormLayout(scroll_content)
        f_node.setContentsMargins(2, 2, 2, 2)
        f_node.setSpacing(6)

        self.lbl_node_display_title = QLabel("Node Details")
        self.lbl_node_display_title.setStyleSheet("color: #60A5FA; font-size: 14px; font-weight: bold;")
        f_node.addRow("Display Title:", self.lbl_node_display_title)

        id_layout = QHBoxLayout()
        self.edit_node_id = QLineEdit()
        self.edit_node_id.setReadOnly(True)
        self.edit_node_id.setStyleSheet("color: #9CA3AF; background-color: #111827; font-family: monospace;")
        id_layout.addWidget(self.edit_node_id)

        btn_copy_id = QPushButton("📋")
        btn_copy_id.setObjectName("secondaryBtn")
        btn_copy_id.setToolTip("Copy Node ID")
        btn_copy_id.clicked.connect(lambda: QApplication.clipboard().setText(self.edit_node_id.text()))
        id_layout.addWidget(btn_copy_id)
        f_node.addRow("Node ID:", id_layout)

        self.edit_node_type = QComboBox()
        self.edit_node_type.addItems(self.engine.get_schema_vocabulary()["node_types"])
        self.edit_node_type.currentTextChanged.connect(self._on_inspector_type_changed)
        f_node.addRow("Type:", self.edit_node_type)

        self.lbl_node_format_rule = QLabel("")
        self.lbl_node_format_rule.setStyleSheet("color: #A78BFA; font-size: 11px;")
        f_node.addRow("Format Rule:", self.lbl_node_format_rule)

        self.form_node_props = SchemaPropertyForm(self.engine, show_extra_json=True)
        self.form_node_props.changed.connect(self._update_node_preview)
        f_node.addRow(self.form_node_props)

        scroll_props.setWidget(scroll_content)
        layout_props.addWidget(scroll_props)

        self.btn_save_node = QPushButton("💾 Save Node Changes")
        self.btn_save_node.clicked.connect(self._save_node_changes)
        layout_props.addWidget(self.btn_save_node)

        self.inspector_node_tabs.addTab(tab_props, "📝 Properties")

        # Sub-tab 2: Connected Neighbors
        tab_neighbors = QWidget()
        layout_neighbors = QVBoxLayout(tab_neighbors)
        layout_neighbors.setContentsMargins(6, 6, 6, 6)
        layout_neighbors.setSpacing(6)

        self.lbl_cluster_status = QLabel("")
        self.lbl_cluster_status.setStyleSheet("color: #FBBF24; font-size: 11px; font-weight: bold;")
        self.lbl_cluster_status.setWordWrap(True)
        layout_neighbors.addWidget(self.lbl_cluster_status)

        lbl_neighbors_hint = QLabel("Double-click any neighbor to jump to it on canvas or expand its cluster.")
        lbl_neighbors_hint.setWordWrap(True)
        lbl_neighbors_hint.setStyleSheet("color: #9CA3AF; font-size: 10px;")
        layout_neighbors.addWidget(lbl_neighbors_hint)

        self.list_neighbors = QListWidget()
        self.list_neighbors.setStyleSheet("""
            QListWidget {
                background-color: #111827;
                border: 1px solid #374151;
                border-radius: 4px;
                padding: 4px;
                font-family: 'Segoe UI', sans-serif;
                font-size: 11px;
                color: #F9FAFB;
            }
            QListWidget::item {
                padding: 5px 6px;
                border-radius: 3px;
            }
            QListWidget::item:hover {
                background-color: #1F2937;
            }
            QListWidget::item:selected {
                background-color: #2563EB;
                color: #FFFFFF;
            }
        """)
        self.list_neighbors.itemDoubleClicked.connect(self._on_neighbor_double_clicked)
        layout_neighbors.addWidget(self.list_neighbors)

        self.inspector_node_tabs.addTab(tab_neighbors, "🔗 Neighbors (0)")

        layout.addWidget(self.inspector_node_tabs)

        # --- Edge Editor Group ---
        self.group_edge_editor = QGroupBox("Edge Properties")
        f_edge = QFormLayout(self.group_edge_editor)
        
        self.lbl_edge_endpoints = QLabel("Source ──► Target")
        self.lbl_edge_endpoints.setStyleSheet("color: #60A5FA; font-weight: bold;")
        f_edge.addRow("Connection:", self.lbl_edge_endpoints)
        
        self.lbl_edge_status = QLabel("")
        f_edge.addRow("Schema Status:", self.lbl_edge_status)
        
        self.btn_promote_edge = QPushButton("✨ Promote to Official RelationType")
        self.btn_promote_edge.setObjectName("secondaryBtn")
        self.btn_promote_edge.clicked.connect(self._promote_selected_edge)
        f_edge.addRow(self.btn_promote_edge)
        
        self.edit_edge_rel = QLineEdit()
        f_edge.addRow("Relation:", self.edit_edge_rel)
        
        self.edit_edge_props = QTextEdit()
        self.edit_edge_props.setMinimumHeight(100)
        self.edit_edge_props.setStyleSheet("""
            QTextEdit {
                font-family: monospace;
                font-size: 11px;
                background-color: #111827;
                color: #FFFFFF;
                border: 1px solid #4B5563;
                border-radius: 4px;
                padding: 6px;
            }
        """)
        f_edge.addRow("JSON Props:", self.edit_edge_props)
        
        btn_box_edge = QHBoxLayout()
        self.btn_save_edge = QPushButton("💾 Save Edge Changes")
        self.btn_save_edge.clicked.connect(self._save_edge_changes)
        btn_box_edge.addWidget(self.btn_save_edge)
        
        self.btn_del_edge = QPushButton("🗑️ Delete Edge")
        self.btn_del_edge.setObjectName("dangerBtn")
        self.btn_del_edge.clicked.connect(self._delete_selected_edge)
        btn_box_edge.addWidget(self.btn_del_edge)
        f_edge.addRow(btn_box_edge)
        
        layout.addWidget(self.group_edge_editor)

        # Default state
        self.inspector_node_tabs.setVisible(False)
        self.group_edge_editor.setVisible(False)
        self.lbl_no_selection.setVisible(True)
        
        return widget

    def _on_inspector_type_changed(self, new_type: str):
        if not self.selected_node_item or self.edit_node_type.signalsBlocked():
            return
        new_type = new_type.strip()
        if not new_type:
            return
        fmt = self.engine.get_type_format_string(new_type)
        self.lbl_node_format_rule.setText(f"Format: {fmt}" if fmt else "Format: default ($name)")
        current_props = self.form_node_props.get_properties()
        self.form_node_props.set_type_and_values(new_type, current_props, use_defaults=False, node_name=self.selected_node_item.name)
        self._update_node_preview()

    def _update_node_preview(self):
        if not self.selected_node_item:
            return
        node_type = self.edit_node_type.currentText().strip()
        fmt = self.engine.get_type_format_string(node_type)
        self.lbl_node_format_rule.setText(f"Format: {fmt}" if fmt else "Format: default ($name)")
        try:
            props = self.form_node_props.get_properties()
            fallback = props.get("name") or self.selected_node_item.name
            computed = self.engine.format_node_label(node_type, props, fallback_name=fallback, node_id=self.edit_node_id.text())
            self.lbl_node_display_title.setText(computed)
        except Exception:
            pass

    def _build_activation_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        
        info = QLabel("Pick anchor nodes to simulate energy propagation. Hotspots will glow on the canvas.")
        info.setWordWrap(True)
        info.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        layout.addWidget(info)
        
        layout.addWidget(QLabel("Select Starting Anchor Nodes:"))
        self.list_anchor_select = QListWidget()
        self.list_anchor_select.setSelectionMode(QListWidget.MultiSelection)
        self.list_anchor_select.setMaximumHeight(150)
        layout.addWidget(self.list_anchor_select)
        
        form = QFormLayout()
        self.spin_decay = QDoubleSpinBox()
        self.spin_decay.setRange(0.1, 0.9)
        self.spin_decay.setSingleStep(0.05)
        self.spin_decay.setValue(0.5)
        form.addRow("Decay Factor (α):", self.spin_decay)
        
        self.spin_depth = QSpinBox()
        self.spin_depth.setRange(1, 5)
        self.spin_depth.setValue(3)
        form.addRow("Max Hops:", self.spin_depth)
        layout.addLayout(form)
        
        btn_run = QPushButton("⚡ Run Spreading Activation")
        btn_run.clicked.connect(self._run_spreading_activation)
        layout.addWidget(btn_run)
        
        btn_reset = QPushButton("Clear Activation Glow")
        btn_reset.setObjectName("secondaryBtn")
        btn_reset.clicked.connect(self._clear_activation_glow)
        layout.addWidget(btn_reset)
        
        self.table_activation = QTableWidget(0, 3)
        self.table_activation.setAlternatingRowColors(True)
        self.table_activation.setHorizontalHeaderLabels(["Node", "Type", "Score"])
        self.table_activation.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        palette_act = self.table_activation.palette()
        palette_act.setColor(QPalette.Base, QColor("#0F172A"))
        palette_act.setColor(QPalette.AlternateBase, QColor("#1E293B"))
        palette_act.setColor(QPalette.Text, QColor("#F8FAFC"))
        palette_act.setColor(QPalette.Highlight, QColor("#2563EB"))
        palette_act.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        self.table_activation.setPalette(palette_act)
        layout.addWidget(self.table_activation)
        
        return widget

    def _build_cypher_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(6, 6, 6, 6)
        
        # 1. Preset Template Selector
        f_top = QHBoxLayout()
        f_top.addWidget(QLabel("Templates:"))
        self.combo_cypher_templates = QComboBox()
        self.combo_cypher_templates.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo_cypher_templates.setMinimumContentsLength(18)
        self.combo_cypher_templates.addItem("--- Select a Query Template ---", "")
        self.combo_cypher_templates.addItem("1. Athletes in Organizations", "MATCH (p:Person)-[:member_of]->(o:Organization)\nRETURN p.first_name, p.last_name, o.name")
        self.combo_cypher_templates.addItem("2. Family Daughters (Macro)", "MATCH (s)-[:daughter_of]->(p)\nWHERE p.name CONTAINS 'Jeff'\nRETURN s.name, p.name")
        self.combo_cypher_templates.addItem("3. Spouses (Undirected)", "MATCH (p:Person)-[:spouse_of]-(s:Person)\nRETURN p.first_name, s.first_name")
        self.combo_cypher_templates.addItem("4. Events & Facilities", "MATCH (o:Organization)-[:occurs_at]->(e:Event)-[:located_at]->(l:Place)\nRETURN o.name, e.name, l.name")
        self.combo_cypher_templates.addItem("5. Return Full Entities", "MATCH (p:Person)-[:member_of]->(o:Organization)\nRETURN p, o")
        self.combo_cypher_templates.addItem("6. Messages in Chat (Ordered)", "MATCH (c:ChatSession)<-[:part_of]-(m:Message)<-[:sent]-(p:Person)\nRETURN c.name, m.timestamp, p.name, m.text\nORDER BY m.timestamp ASC")
        self.combo_cypher_templates.addItem("7. Inverse: Chat has_part Message", "MATCH (c:ChatSession)-[:has_part]->(m:Message)<-[:sent]-(p:Person)-[:spouse_of]-(w:Person)\nWHERE m.text CONTAINS 'steak'\nRETURN p.name AS speaker, w.name AS wife, m.text AS message, m.timestamp AS sent_at")
        self.combo_cypher_templates.addItem("8. Threaded Message Replies & Reactions", "MATCH (m1:Message)<-[:replies_to]-(m2:Message)<-[:sent]-(p:Person)\nRETURN p.name AS replier, m2.text AS reply, m1.text AS parent_message")
        self.combo_cypher_templates.addItem("9. Telecom: Person Reachable by Area Code", "MATCH (p:Person)-[:reachable_by]->(pn:PhoneNumber)-[:part_of]->(a:AreaCode {code: '212'})\nRETURN p.name AS person, a.code AS area_code, pn.name AS phone")
        self.combo_cypher_templates.addItem("10. Service Hosting: Chats on WhatsApp", "MATCH (c:ChatSession)-[:hosted_by]->(s:Service)\nRETURN c.name AS chat, s.name AS platform")
        self.combo_cypher_templates.addItem("11. Family Tree (Immediate Kinship)", "MATCH (p:Person)-[r:child_of|spouse_of]-(rel:Person)\nWHERE p.first_name = 'Jeff'\nRETURN p.first_name AS me, r.relation AS relation, rel.first_name AS relative")
        self.combo_cypher_templates.addItem("12. Siblings (Shared Parents)", "MATCH (p:Person)-[:child_of]->(parent:Person)<-[:child_of]-(sib:Person)\nWHERE p.first_name = 'Serena' AND sib.id <> p.id\nRETURN DISTINCT p.first_name AS person, sib.first_name AS sibling, parent.first_name AS parent")
        self.combo_cypher_templates.addItem("13. All Reachable Kin (Variable Hops & Paths)", "MATCH p = (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person)\nWHERE me.first_name = 'Jeff'\nRETURN DISTINCT rel.name AS relative, r.depth AS hops, r.steps AS steps, r.path AS path")
        self.combo_cypher_templates.currentIndexChanged.connect(self._on_template_selected)
        f_top.addWidget(self.combo_cypher_templates)
        layout.addLayout(f_top)
        
        # 2. Query Editor
        layout.addWidget(QLabel("Cypher Query:"))
        self.txt_cypher_input = QTextEdit()
        self.txt_cypher_input.setMaximumHeight(90)
        self.txt_cypher_input.setStyleSheet("font-family: monospace; font-size: 11px; background-color: #111827; color: #E5E7EB;")
        self.txt_cypher_input.setText("MATCH (c:ChatSession)-[:has_part]->(m:Message)<-[:sent]-(p:Person)-[:spouse_of]-(w:Person)\nWHERE m.text CONTAINS 'steak'\nRETURN p.name AS speaker, w.name AS wife, m.text AS message, m.timestamp AS sent_at")
        layout.addWidget(self.txt_cypher_input)
        
        # 3. Action Buttons (Two compact rows)
        btn_bar = QVBoxLayout()
        btn_bar.setSpacing(4)
        
        row_run = QHBoxLayout()
        row_run.setSpacing(6)
        self.btn_run_cypher = QPushButton("▶ Run Query")
        self.btn_run_cypher.setStyleSheet("background-color: #059669; color: white; font-weight: bold; padding: 5px 12px;")
        self.btn_run_cypher.clicked.connect(self._on_run_cypher)
        row_run.addWidget(self.btn_run_cypher)
        
        self.btn_render_subgraph = QPushButton("🌐 Render Subgraph")
        self.btn_render_subgraph.setObjectName("secondaryBtn")
        self.btn_render_subgraph.setToolTip("Render only the matched nodes and edges on the canvas (fast, isolated, and responsive)")
        self.btn_render_subgraph.clicked.connect(self._on_render_cypher_subgraph)
        row_run.addWidget(self.btn_render_subgraph)
        btn_bar.addLayout(row_run)
        
        row_tools = QHBoxLayout()
        row_tools.setSpacing(6)
        self.btn_expand_cypher = QPushButton("Expand Macros")
        self.btn_expand_cypher.setObjectName("secondaryBtn")
        self.btn_expand_cypher.clicked.connect(self._on_expand_cypher)
        row_tools.addWidget(self.btn_expand_cypher)
        
        self.chk_cypher_highlight = QCheckBox("Highlight")
        self.chk_cypher_highlight.setChecked(True)
        self.chk_cypher_highlight.setToolTip("Highlight matched nodes and edges on the graph canvas")
        self.chk_cypher_highlight.setStyleSheet("color: #D1D5DB; font-size: 11px;")
        row_tools.addWidget(self.chk_cypher_highlight)
        
        btn_clear = QPushButton("Reset Graph")
        btn_clear.setObjectName("secondaryBtn")
        btn_clear.clicked.connect(self._clear_cypher_highlight)
        row_tools.addWidget(btn_clear)
        btn_bar.addLayout(row_tools)
        layout.addLayout(btn_bar)
        
        # 4. Status Bar
        self.lbl_cypher_status = QLabel("Ready to execute query.")
        self.lbl_cypher_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        layout.addWidget(self.lbl_cypher_status)
        
        # 5. Output Tabs: Results / Compiled SQL / Macros
        self.tabs_cypher_out = QTabWidget()
        
        # Tab A: Results Table
        self.table_cypher_results = QTableWidget()
        self.table_cypher_results.setAlternatingRowColors(True)
        self.table_cypher_results.setSelectionBehavior(QAbstractItemView.SelectRows)
        palette_cypher = self.table_cypher_results.palette()
        palette_cypher.setColor(QPalette.Base, QColor("#0F172A"))
        palette_cypher.setColor(QPalette.AlternateBase, QColor("#1E293B"))
        palette_cypher.setColor(QPalette.Text, QColor("#F8FAFC"))
        palette_cypher.setColor(QPalette.Highlight, QColor("#2563EB"))
        palette_cypher.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        self.table_cypher_results.setPalette(palette_cypher)
        self.table_cypher_results.itemSelectionChanged.connect(self._on_cypher_row_selected)
        self.tabs_cypher_out.addTab(self.table_cypher_results, "Results")
        
        # Tab B: Compiled SQL & Expanded Cypher
        self.txt_cypher_sql = QTextEdit()
        self.txt_cypher_sql.setReadOnly(True)
        self.txt_cypher_sql.setStyleSheet("font-family: monospace; font-size: 11px; background-color: #111827; color: #93C5FD;")
        self.tabs_cypher_out.addTab(self.txt_cypher_sql, "Compiled SQL")
        
        # Tab C: Active Macros
        widget_macros = QWidget()
        box_m = QVBoxLayout(widget_macros)
        box_m.setContentsMargins(4, 4, 4, 4)
        self.list_macros = QListWidget()
        box_m.addWidget(self.list_macros)
        self.tabs_cypher_out.addTab(widget_macros, "Active Macros")
        
        layout.addWidget(self.tabs_cypher_out)
        
        self._refresh_macros_list()
        self._last_cypher_result = None
        return widget

    def _build_add_data_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        
        group_node = QGroupBox("Create New Entity Node (Auto-Generated ID)")
        f1 = QFormLayout(group_node)
        
        self.in_node_type = QComboBox()
        self.in_node_type.addItems(self.engine.get_schema_vocabulary()["node_types"])
        self.in_node_type.currentTextChanged.connect(self._update_add_tab_preview)
        f1.addRow("Type:", self.in_node_type)
        
        self.lbl_add_format_rule = QLabel("")
        self.lbl_add_format_rule.setStyleSheet("color: #A78BFA; font-size: 11px;")
        f1.addRow("Format Rule:", self.lbl_add_format_rule)
        
        self.form_add_props = SchemaPropertyForm(self.engine, show_extra_json=True)
        self.form_add_props.changed.connect(self._update_add_tab_preview)
        f1.addRow(self.form_add_props)
        
        self.lbl_add_preview = QLabel("Preview: ")
        self.lbl_add_preview.setStyleSheet("color: #60A5FA; font-weight: bold;")
        f1.addRow("Live Label:", self.lbl_add_preview)
        
        btn_add_node = QPushButton("➕ Insert Node into Graph (Auto ID)")
        btn_add_node.clicked.connect(self._on_insert_node)
        f1.addRow(btn_add_node)
        layout.addWidget(group_node)
        
        self._update_add_tab_preview()
        layout.addStretch()
        return widget

    def _update_add_tab_preview(self):
        ntype = self.in_node_type.currentText().strip()
        fmt = self.engine.get_type_format_string(ntype)
        self.lbl_add_format_rule.setText(f"Format: {fmt}" if fmt else "Format: default ($name)")
        
        if not hasattr(self, "_last_add_type") or self._last_add_type != ntype:
            self._last_add_type = ntype
            self.form_add_props.set_type_and_values(ntype, use_defaults=True)
            
        try:
            props = self.form_add_props.get_properties()
            computed = self.engine.format_node_label(ntype, props)
            self.lbl_add_preview.setText(f"Preview: {computed}")
        except Exception:
            self.lbl_add_preview.setText("Preview: (Invalid values)")

    def _current_mode(self) -> str:
        if getattr(self, "current_view_mode", None) == "subgraph":
            return "subgraph"
        modes = ["data", "schema", "all"]
        idx = self.mode_combo.currentIndex()
        if 0 <= idx < len(modes):
            return modes[idx]
        return "data"

    def _update_status_banner(self):
        if not hasattr(self, "lbl_canvas_status"):
            return
        if self.current_view_mode == "subgraph":
            self.lbl_canvas_status.setText(f"🌐 Subgraph: {len(self.node_items_map)} nodes")
            self.lbl_canvas_status.setStyleSheet("color: #34D399; font-size: 11px; font-weight: bold;")
        elif self.collapsed_clusters:
            total_in_mem = len(self.all_node_rows)
            num_collapsed = len(self.collapsed_clusters)
            self.lbl_canvas_status.setText(f"Showing {len(self.node_items_map)} nodes ({total_in_mem} in memory, {num_collapsed} hub cluster(s) collapsed). Right-click to Expand.")
            self.lbl_canvas_status.setStyleSheet("color: #FBBF24; font-size: 11px; font-weight: bold;")
        elif getattr(self, "_display_capped", False):
            self.lbl_canvas_status.setText(f"⚠️ Display capped at {self.MAX_CANVAS_NODES} of {len(self.all_node_rows)} nodes to prevent UI lag. Use Cypher Studio for targeted subgraphs.")
            self.lbl_canvas_status.setStyleSheet("color: #F59E0B; font-size: 11px; font-weight: bold;")
        else:
            self.lbl_canvas_status.setText(f"Showing {len(self.node_items_map)} nodes")
            self.lbl_canvas_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")

    def _add_node_in_place(self, nid: str, ntype: str, computed_name: str, props: dict, pos_x: float, pos_y: float) -> NodeItem:
        """Adds a newly created node to the scene in-place without wiping or re-laying out the graph."""
        self.all_node_rows[nid] = {
            "id": nid,
            "type": ntype,
            "name": computed_name,
            "properties": json.dumps(props)
        }
        node_item = NodeItem(
            node_id=nid,
            node_type=ntype,
            name=computed_name,
            properties=props
        )
        node_item.setPos(pos_x, pos_y)
        node_item.is_pinned = True
        node_item._update_tooltip()
        
        self.scene.addItem(node_item)
        self.node_items_map[nid] = node_item
        
        if self.current_view_mode == "subgraph" and self.current_subgraph_node_ids is not None:
            self.current_subgraph_node_ids.add(nid)
            
        item_widget = QListWidgetItem(f"[{ntype}] {computed_name} ({nid})")
        item_widget.setData(Qt.UserRole, nid)
        self.list_anchor_select.addItem(item_widget)
        
        self._update_status_banner()
        return node_item

    MAX_CANVAS_NODES = 500

    def load_graph_data(self, mode="data", node_ids=None, edge_ids=None):
        self.scene.clear()
        self.node_items_map.clear()
        self.list_anchor_select.clear()
        self.collapsed_clusters.clear()
        
        self.current_view_mode = mode
        if mode == "subgraph":
            if node_ids is not None:
                self.current_subgraph_node_ids = set(node_ids)
            else:
                node_ids = self.current_subgraph_node_ids or set()
            if edge_ids is not None:
                self.current_subgraph_edge_ids = set(edge_ids)
            else:
                edge_ids = self.current_subgraph_edge_ids or set()
        else:
            self.current_subgraph_node_ids = None
            self.current_subgraph_edge_ids = None

        # 1. Fetch raw node rows
        if mode == "subgraph":
            if not node_ids:
                self._update_status_banner()
                return
            placeholders = ",".join(["?"] * len(node_ids))
            sql_nodes = f"SELECT id, type, name, properties FROM nodes WHERE id IN ({placeholders});"
            node_rows = self.engine.conn.execute(sql_nodes, list(node_ids)).fetchall()
        elif mode == "schema":
            show_prim = getattr(self, "chk_show_primitives", None) is None or self.chk_show_primitives.isChecked()
            if show_prim:
                sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type IN ('NodeType', 'ValueType');"
            else:
                sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type = 'NodeType' OR (type = 'ValueType' AND (json_extract(properties, '$.primitive') IS NULL OR json_extract(properties, '$.primitive') = 0));"
            node_rows = self.engine.conn.execute(sql_nodes).fetchall()
        elif mode == "data":
            show_msgs = getattr(self, "chk_show_messages", None) is not None and self.chk_show_messages.isChecked()
            if show_msgs:
                sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation', 'ValueType');"
            else:
                sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'Message');"
            node_rows = self.engine.conn.execute(sql_nodes).fetchall()
        else: # "all"
            node_rows = self.engine.conn.execute("SELECT id, type, name, properties FROM nodes;").fetchall()
            
        total_matching = len(node_rows)
        capped = False
        if total_matching > self.MAX_CANVAS_NODES and mode != "subgraph":
            node_rows = node_rows[:self.MAX_CANVAS_NODES]
            capped = True

        total = len(node_rows)
        if total == 0:
            if hasattr(self, "lbl_canvas_status"):
                self.lbl_canvas_status.setText("Showing 0 nodes")
            return

        # 2. Fetch edges
        if mode == "subgraph":
            if edge_ids:
                placeholders = ",".join(["?"] * len(edge_ids))
                sql_edges = f"SELECT id, source_id, target_id, relation, properties FROM edges WHERE id IN ({placeholders});"
                edge_rows = self.engine.conn.execute(sql_edges, list(edge_ids)).fetchall()
            else:
                edge_rows = []
        else:
            edge_rows = self.engine.conn.execute("SELECT id, source_id, target_id, relation, properties FROM edges;").fetchall()

        # Cache complete graph in memory
        self.all_node_rows = {r["id"]: dict(r) for r in node_rows}
        self.all_edge_rows = [dict(r) for r in edge_rows]

        # 3. Adjacency & Degree mapping for active nodes
        node_id_set = set(self.all_node_rows.keys())
        adj = collections.defaultdict(set)
        degree = collections.defaultdict(int)
        for r in self.all_edge_rows:
            s, t = r["source_id"], r["target_id"]
            if s in node_id_set and t in node_id_set:
                adj[s].add(t)
                adj[t].add(s)
                degree[s] += 1
                degree[t] += 1

        # 4. Smart Auto-Collapse (Option 2b: by node type and high-density hubs)
        auto_col = getattr(self, "chk_auto_collapse", None) is not None and self.chk_auto_collapse.isChecked() and mode != "schema"
        thresh = self.spin_collapse_thresh.value() if hasattr(self, "spin_collapse_thresh") else 10
        hidden_node_ids = set()

        if auto_col:
            hub_candidates = sorted([nid for nid in node_id_set if degree[nid] > thresh], key=lambda nid: degree[nid], reverse=True)
            for hub_id in hub_candidates:
                if hub_id in hidden_node_ids:
                    continue
                active_nbrs = [nid for nid in adj[hub_id] if nid not in hidden_node_ids]
                if len(active_nbrs) <= thresh:
                    continue
                
                type_groups = collections.defaultdict(list)
                for nid in active_nbrs:
                    ntype = self.all_node_rows[nid].get("type", "")
                    type_groups[ntype].append(nid)
                
                collapsed_for_this_hub = set()
                # High volume types or subordinate leaf types (Message, MediaAttachment)
                for ntype, nlist in type_groups.items():
                    if ntype in ("Message", "MediaAttachment") or len(nlist) >= 5:
                        collapsed_for_this_hub.update(nlist)
                
                # If hub still has > thresh neighbors, collapse subordinate leaf neighbors
                remaining = [nid for nid in active_nbrs if nid not in collapsed_for_this_hub]
                if len(remaining) > thresh:
                    for nid in remaining:
                        nbr_external_deg = len([x for x in adj[nid] if x != hub_id and x not in active_nbrs])
                        if nbr_external_deg == 0:
                            collapsed_for_this_hub.add(nid)

                if collapsed_for_this_hub:
                    self.collapsed_clusters[hub_id] = collapsed_for_this_hub
                    hidden_node_ids.update(collapsed_for_this_hub)

        # 5. Determine visible nodes
        visible_node_ids = [nid for nid in self.all_node_rows.keys() if nid not in hidden_node_ids]
        vis_set = set(visible_node_ids)

        # 6. Breadth-first search ordering on visible nodes
        visited = set()
        ordered_node_rows = []
        vis_seeds = sorted(visible_node_ids, key=lambda nid: (degree[nid], nid), reverse=True)
        for seed in vis_seeds:
            if seed not in visited:
                queue = collections.deque([seed])
                visited.add(seed)
                while queue:
                    curr = queue.popleft()
                    ordered_node_rows.append(self.all_node_rows[curr])
                    neighbors = sorted([nbr for nbr in adj[curr] if nbr in vis_set], key=lambda nid: (degree[nid], nid), reverse=True)
                    for nbr in neighbors:
                        if nbr not in visited:
                            visited.add(nbr)
                            queue.append(nbr)
        for nid in visible_node_ids:
            if nid not in visited:
                ordered_node_rows.append(self.all_node_rows[nid])
                visited.add(nid)

        visible_total = len(ordered_node_rows)
        radius_circle = max(220.0, math.sqrt(max(1, visible_total)) * 95.0)
        for i, r in enumerate(ordered_node_rows):
            angle = (2 * math.pi * i) / max(1, visible_total)
            x = math.cos(angle) * radius_circle
            y = math.sin(angle) * radius_circle
            
            props = json.loads(r["properties"] or "{}")
            computed_name = self.engine.format_node_label(r["type"], props, fallback_name=r["name"], node_id=r["id"])
            node_item = NodeItem(
                node_id=r["id"],
                node_type=r["type"],
                name=computed_name,
                properties=props
            )
            node_item.setPos(x, y)
            
            if r["id"] in self.collapsed_clusters:
                node_item.is_collapsed = True
                node_item.collapsed_node_ids = set(self.collapsed_clusters[r["id"]])
                node_item.total_cluster_count = 1 + len(node_item.collapsed_node_ids)
                node_item._update_tooltip()
                
            self.scene.addItem(node_item)
            self.node_items_map[r["id"]] = node_item
            
            disp_badge = f" [📦 {node_item.total_cluster_count}]" if node_item.is_collapsed else ""
            item_widget = QListWidgetItem(f"[{r['type']}] {computed_name}{disp_badge} ({r['id']})")
            item_widget.setData(Qt.UserRole, r["id"])
            self.list_anchor_select.addItem(item_widget)

        for r in self.all_edge_rows:
            src = self.node_items_map.get(r["source_id"])
            tgt = self.node_items_map.get(r["target_id"])
            if src and tgt:
                rel = r["relation"]
                is_reg = self.engine.is_registered_relation(rel)
                is_sym = self.engine.is_symmetric_relation(rel)
                edge_item = EdgeItem(
                    source_node=src,
                    target_node=tgt,
                    relation=rel,
                    properties=json.loads(r["properties"] or "{}"),
                    is_registered=is_reg,
                    is_symmetric=is_sym,
                    edge_id=r.get("id")
                )
                self.scene.addItem(edge_item)

        # Re-adjust all edges so parallel curves calculate final offsets with complete graph in memory
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.adjust()
        self._display_capped = capped
        self._update_status_banner()

        physics_steps = 140 if visible_total < 80 else (80 if visible_total < 200 else 45)
        self.view.start_physics(physics_steps)
        QTimer.singleShot(250, self._fit_in_view)

    def get_cluster_type_breakdown(self, hub_id: str) -> Dict[str, int]:
        """Returns a breakdown of collapsed child node counts grouped by type."""
        cids = self.collapsed_clusters.get(hub_id, set())
        breakdown = collections.defaultdict(int)
        for cid in cids:
            row = self.all_node_rows.get(cid)
            if row:
                breakdown[row.get("type", "Unknown")] += 1
        return dict(breakdown)

    def has_collapsible_neighbors(self, node_id: str) -> bool:
        """Checks if the given node has active visible neighbors that could be collapsed."""
        node = self.node_items_map.get(node_id)
        if not node:
            return False
        return len(node.edges) > 1

    def _on_toggle_collapse(self, node_id: str):
        """Toggles collapse/expand for the specified node."""
        if node_id in self.collapsed_clusters:
            self.expand_node(node_id)
        else:
            self.collapse_node(node_id)

    def _on_inspector_toggle_collapse(self):
        if not self.selected_node_item:
            return
        self._on_toggle_collapse(self.selected_node_item.node_id)

    def collapse_node(self, node_id: str):
        """Collapses neighbors of node_id into a single cluster node."""
        hub_item = self.node_items_map.get(node_id)
        if not hub_item:
            return
            
        connected_edge_items = list(hub_item.edges)
        if not connected_edge_items:
            return
            
        nbr_items = []
        for e in connected_edge_items:
            nbr = e.target_node if e.source_node == hub_item else e.source_node
            if nbr != hub_item and nbr not in nbr_items:
                nbr_items.append(nbr)
                
        if not nbr_items:
            return

        type_groups = collections.defaultdict(list)
        for nbr in nbr_items:
            type_groups[nbr.node_type].append(nbr)
            
        to_collapse_nodes = []
        has_high_volume = any(ntype in ("Message", "MediaAttachment") or len(grp) >= 5 for ntype, grp in type_groups.items())
        if has_high_volume:
            for ntype, grp in type_groups.items():
                if ntype in ("Message", "MediaAttachment") or len(grp) >= 5:
                    to_collapse_nodes.extend(grp)
        else:
            to_collapse_nodes = nbr_items

        to_collapse_ids = {n.node_id for n in to_collapse_nodes}
        if not to_collapse_ids:
            to_collapse_ids = {n.node_id for n in nbr_items}
            to_collapse_nodes = nbr_items

        for nitem in to_collapse_nodes:
            cid = nitem.node_id
            for edge in list(nitem.edges):
                edge.detach()
                self.scene.removeItem(edge)
            self.scene.removeItem(nitem)
            if cid in self.node_items_map:
                del self.node_items_map[cid]

        if node_id not in self.collapsed_clusters:
            self.collapsed_clusters[node_id] = set()
        self.collapsed_clusters[node_id].update(to_collapse_ids)

        hub_item.is_collapsed = True
        hub_item.collapsed_node_ids = set(self.collapsed_clusters[node_id])
        hub_item.total_cluster_count = 1 + len(hub_item.collapsed_node_ids)
        hub_item.prepareGeometryChange()
        hub_item._update_tooltip()
        hub_item.update()

        self._on_node_selected(hub_item)
        if hasattr(self, "lbl_canvas_status"):
            num_collapsed = len(self.collapsed_clusters)
            self.lbl_canvas_status.setText(f"Showing {len(self.node_items_map)} nodes ({len(self.all_node_rows)} in memory, {num_collapsed} hub cluster(s) collapsed)")
        self.view.start_physics(steps=40)

    def expand_node(self, node_id: str, filter_type: Optional[str] = None):
        """Expands collapsed child nodes back onto the canvas."""
        hub_item = self.node_items_map.get(node_id)
        if not hub_item or node_id not in self.collapsed_clusters:
            return

        all_collapsed = set(self.collapsed_clusters[node_id])
        if filter_type:
            to_expand = {cid for cid in all_collapsed if self.all_node_rows.get(cid, {}).get("type") == filter_type}
        else:
            to_expand = set(all_collapsed)

        if not to_expand:
            return

        hx, hy = hub_item.x(), hub_item.y()
        sorted_expand = sorted(list(to_expand))
        n_expand = len(sorted_expand)
        
        for i, cid in enumerate(sorted_expand):
            r = self.all_node_rows.get(cid)
            if not r:
                continue
            props = json.loads(r["properties"] or "{}")
            computed_name = self.engine.format_node_label(r["type"], props, fallback_name=r["name"], node_id=r["id"])
            node_item = NodeItem(
                node_id=r["id"],
                node_type=r["type"],
                name=computed_name,
                properties=props
            )
            angle = (2 * math.pi * i) / max(1, n_expand) + (random.uniform(-0.15, 0.15))
            dist = random.uniform(85, 175)
            node_item.setPos(hx + math.cos(angle) * dist, hy + math.sin(angle) * dist)
            self.scene.addItem(node_item)
            self.node_items_map[r["id"]] = node_item

        # Re-attach edges between all visible nodes
        for r in self.all_edge_rows:
            sid, tid = r["source_id"], r["target_id"]
            if sid in self.node_items_map and tid in self.node_items_map:
                src_item = self.node_items_map[sid]
                tgt_item = self.node_items_map[tid]
                edge_id = r.get("id")
                already_exists = any(
                    (getattr(e, 'edge_id', None) == edge_id) if edge_id is not None else
                    (e.source_node == src_item and e.target_node == tgt_item and e.relation == r["relation"] and e.properties == json.loads(r["properties"] or "{}"))
                    for e in src_item.edges
                )
                if not already_exists:
                    rel = r["relation"]
                    is_reg = self.engine.is_registered_relation(rel)
                    is_sym = self.engine.is_symmetric_relation(rel)
                    edge_item = EdgeItem(
                        source_node=src_item,
                        target_node=tgt_item,
                        relation=rel,
                        properties=json.loads(r["properties"] or "{}"),
                        is_registered=is_reg,
                        is_symmetric=is_sym,
                        edge_id=edge_id
                    )
                    self.scene.addItem(edge_item)

        # Re-adjust all edges so parallel curves calculate final offsets
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.adjust()

        remaining = all_collapsed - to_expand
        if remaining:
            self.collapsed_clusters[node_id] = remaining
            hub_item.is_collapsed = True
            hub_item.collapsed_node_ids = remaining
            hub_item.total_cluster_count = 1 + len(remaining)
        else:
            del self.collapsed_clusters[node_id]
            hub_item.is_collapsed = False
            hub_item.collapsed_node_ids = set()
            hub_item.total_cluster_count = 1

        hub_item.prepareGeometryChange()
        hub_item._update_tooltip()
        hub_item.update()

        self._on_node_selected(hub_item)
        if hasattr(self, "lbl_canvas_status"):
            num_collapsed = len(self.collapsed_clusters)
            self.lbl_canvas_status.setText(f"Showing {len(self.node_items_map)} nodes ({len(self.all_node_rows)} in memory, {num_collapsed} hub cluster(s) collapsed)")
        self.view.start_physics(steps=80)

    def collapse_all_hubs(self):
        """Collapses all high-degree hubs on the canvas according to threshold."""
        thresh = self.spin_collapse_thresh.value() if hasattr(self, "spin_collapse_thresh") else 10
        candidates = [n for n in list(self.node_items_map.values()) if len(n.edges) >= thresh and not n.is_collapsed]
        candidates.sort(key=lambda n: len(n.edges), reverse=True)
        for n in candidates:
            if n.node_id in self.node_items_map:
                self.collapse_node(n.node_id)

    def handle_collapse_button(self):
        """Toolbar collapse button: collapses selected node if any; otherwise collapses all candidate hubs on canvas."""
        if self.selected_node_item:
            if not self.selected_node_item.is_collapsed:
                self.collapse_node(self.selected_node_item.node_id)
            else:
                self.expand_node(self.selected_node_item.node_id)
            return
        self.collapse_all_hubs()

    def expand_all_nodes(self):
        """Expands all currently collapsed clusters on the canvas."""
        for hub_id in list(self.collapsed_clusters.keys()):
            self.expand_node(hub_id)

    def _on_mode_changed(self, index):
        modes = ["data", "schema", "all"]
        if 0 <= index < len(modes):
            current_m = modes[index]
            self.current_view_mode = current_m
            self.current_subgraph_node_ids = None
            self.current_subgraph_edge_ids = None
            if hasattr(self, "chk_show_primitives"):
                self.chk_show_primitives.setVisible(current_m == "schema")
            if hasattr(self, "chk_show_messages"):
                self.chk_show_messages.setVisible(current_m in ("data", "all"))
            self.load_graph_data(mode=current_m)

    def _on_scene_selection_changed(self):
        """Updates all edge items to show/hide labels based on currently selected nodes/edges."""
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.update()

    def _on_node_selected(self, node_item: Optional[NodeItem]):
        self.selected_node_item = node_item
        self.selected_edge_item = None
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.update()
        
        if not node_item:
            self.inspector_node_tabs.setVisible(False)
            self.group_edge_editor.setVisible(False)
            self.lbl_no_selection.setVisible(True)
            return

        self.lbl_no_selection.setVisible(False)
        self.inspector_node_tabs.setVisible(True)
        self.group_edge_editor.setVisible(False)
        self.right_panel.setCurrentIndex(0)
        
        self.lbl_node_display_title.setText(node_item.name)
        self.edit_node_id.setText(node_item.node_id)
        
        self.edit_node_type.blockSignals(True)
        idx = self.edit_node_type.findText(node_item.node_type)
        if idx >= 0:
            self.edit_node_type.setCurrentIndex(idx)
        else:
            self.edit_node_type.setEditText(node_item.node_type)
        self.edit_node_type.blockSignals(False)
            
        fmt = self.engine.get_type_format_string(node_item.node_type)
        self.lbl_node_format_rule.setText(f"Format: {fmt}" if fmt else "Format: default ($name)")
        
        # Populate dynamic schema-driven form for node properties with node_name
        self.form_node_props.set_type_and_values(node_item.node_type, node_item.properties, node_name=node_item.name)
        
        # Populate ALL Neighbors (visible on canvas as well as collapsed in memory/clusters)
        self.list_neighbors.clear()
        nid = node_item.node_id
        db_edges = self.engine.conn.execute("""
            SELECT e.id, e.source_id, e.target_id, e.relation, e.properties as edge_props,
                   src.name as src_name, src.type as src_type, src.properties as src_props,
                   tgt.name as tgt_name, tgt.type as tgt_type, tgt.properties as tgt_props
            FROM edges e
            JOIN nodes src ON src.id = e.source_id
            JOIN nodes tgt ON tgt.id = e.target_id
            WHERE e.source_id = ? OR e.target_id = ?
            ORDER BY e.relation, tgt.name, src.name
        """, (nid, nid)).fetchall()
        
        for e in db_edges:
            rel = e["relation"]
            is_sym = self.engine.is_symmetric_relation(rel)
            if e["source_id"] == nid:
                other_id = e["target_id"]
                other_type = e["tgt_type"]
                other_props = json.loads(e["tgt_props"] or "{}")
                other_name = self.engine.format_node_label(other_type, other_props, fallback_name=e["tgt_name"], node_id=other_id)
                arrow = "◄──►" if is_sym else "──►"
            else:
                other_id = e["source_id"]
                other_type = e["src_type"]
                other_props = json.loads(e["src_props"] or "{}")
                other_name = self.engine.format_node_label(other_type, other_props, fallback_name=e["src_name"], node_id=other_id)
                arrow = "◄──►" if is_sym else "◄──"
                
            eprops = json.loads(e["edge_props"] or "{}")
            prop_desc = ""
            if eprops:
                if rel == "has_field" and "name" in eprops:
                    req_star = " *" if eprops.get("required") else ""
                    prop_desc = f" .{eprops['name']}{req_star}"
                elif rel == "type_param" and "param" in eprops:
                    prop_desc = f" <{eprops['param']}>"
                elif "role" in eprops:
                    prop_desc = f" ({eprops['role']})"
                elif "relationship" in eprops:
                    prop_desc = f" ({eprops['relationship']})"
                elif "name" in eprops:
                    prop_desc = f" ({eprops['name']})"

            is_on_canvas = other_id in self.node_items_map
            status_tag = "" if is_on_canvas else "  [📦 collapsed]"
            text = f"{arrow} [:{rel}{prop_desc}] [{other_type}] {other_name}{status_tag}"
            
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, other_id)
            if not is_on_canvas:
                item.setForeground(QColor("#9CA3AF"))
            self.list_neighbors.addItem(item)

        # Update tab 2 title with count and cluster status
        self.inspector_node_tabs.setTabText(1, f"🔗 Neighbors ({len(db_edges)})")
        if hasattr(self, "lbl_cluster_status"):
            if node_item.is_collapsed:
                types_dict = self.get_cluster_type_breakdown(node_item.node_id)
                type_summary = ", ".join(f"{c} {t}(s)" for t, c in sorted(types_dict.items(), key=lambda x: -x[1]))
                self.lbl_cluster_status.setText(f"📦 Collapsed cluster: {node_item.total_cluster_count} nodes ({type_summary})")
            elif len(node_item.edges) > 1 or self.has_collapsible_neighbors(node_item.node_id):
                self.lbl_cluster_status.setText(f"Active Hub ({len(node_item.edges)} canvas edges, {len(db_edges)} total)")
            else:
                self.lbl_cluster_status.setText(f"Connected: {len(db_edges)} relation(s)")

    def _on_edge_selected(self, edge_item: Optional[EdgeItem]):
        self.selected_edge_item = edge_item
        self.selected_node_item = None
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.update()
        
        if not edge_item:
            self.inspector_node_tabs.setVisible(False)
            self.group_edge_editor.setVisible(False)
            self.lbl_no_selection.setVisible(True)
            return
            
        self.lbl_no_selection.setVisible(False)
        self.group_edge_editor.setVisible(True)
        self.inspector_node_tabs.setVisible(False)
        self.right_panel.setCurrentIndex(0)
        
        arrow = "◄──►" if edge_item.is_symmetric else "──►"
        self.lbl_edge_endpoints.setText(f"[{edge_item.source_node.name}] {arrow} [{edge_item.target_node.name}]")
        self.edit_edge_rel.setText(edge_item.relation)
        self.edit_edge_props.setText(json.dumps(edge_item.properties, indent=2))
        
        is_reg = self.engine.is_registered_relation(edge_item.relation)
        is_sym = self.engine.is_symmetric_relation(edge_item.relation)
        
        if is_reg:
            sym_text = " (⇄ Symmetric)" if is_sym else ""
            self.lbl_edge_status.setText(f"✓ Official RelationType{sym_text}")
            self.lbl_edge_status.setStyleSheet("color: #34D399; font-size: 11px; font-weight: bold;")
            self.btn_promote_edge.setVisible(False)
        else:
            self.lbl_edge_status.setText("⚠️ Ad-hoc / Unregistered Relation")
            self.lbl_edge_status.setStyleSheet("color: #F87171; font-size: 11px; font-weight: bold;")
            self.btn_promote_edge.setVisible(True)

    def _promote_selected_edge(self):
        if not self.selected_edge_item:
            return
        rel = self.selected_edge_item.relation.strip()
        if not rel:
            return
        self.engine.register_relation_type(rel, {"description": f"Registered RelationType :{rel}"})
        self.selected_edge_item.is_registered = True
        self.selected_edge_item.update()
        self._on_edge_selected(self.selected_edge_item)
        QMessageBox.information(self, "Promoted", f"Relation ':{rel}' is now registered as an official RelationType in the schema!")

    def _save_node_changes(self):
        if not self.selected_node_item:
            return
        node_id = self.edit_node_id.text().strip()
        node_type = self.edit_node_type.currentText().strip()
        props = self.form_node_props.get_properties()
            
        fallback = props.get("name") or self.selected_node_item.name
        computed_name = self.engine.format_node_label(node_type, props, fallback_name=fallback, node_id=node_id)
        self.engine.upsert_node(node_id=node_id, node_type=node_type, name=computed_name, properties=props)
        self.engine.conn.commit()
        
        # Update node in memory and canvas
        self.selected_node_item.name = computed_name
        self.selected_node_item.node_type = node_type
        self.selected_node_item.properties = props
        self.selected_node_item._update_tooltip()
        self.selected_node_item.update()
        self.lbl_node_display_title.setText(computed_name)
        
        if node_id in self.all_node_rows:
            self.all_node_rows[node_id]["type"] = node_type
            self.all_node_rows[node_id]["name"] = computed_name
            self.all_node_rows[node_id]["properties"] = json.dumps(props)
            
        for i in range(self.list_anchor_select.count()):
            item = self.list_anchor_select.item(i)
            if item and item.data(Qt.UserRole) == node_id:
                disp_badge = f" [📦 {self.selected_node_item.total_cluster_count}]" if self.selected_node_item.is_collapsed else ""
                item.setText(f"[{node_type}] {computed_name}{disp_badge} ({node_id})")
                break
                
        QMessageBox.information(self, "Saved", f"Node '{computed_name}' updated successfully.")

    def _save_edge_changes(self):
        if not self.selected_edge_item:
            return
        edge = self.selected_edge_item
        old_rel = edge.relation
        new_rel = self.edit_edge_rel.text().strip()
        props_str = self.edit_edge_props.toPlainText().strip() or "{}"
        
        try:
            props = json.loads(props_str)
        except Exception as e:
            QMessageBox.warning(self, "JSON Error", f"Invalid JSON properties:\n{e}")
            return
            
        # Delete old edge key if relation name changed
        if old_rel != new_rel:
            self.engine.delete_edge(
                source_id=edge.source_node.node_id,
                target_id=edge.target_node.node_id,
                relation=old_rel,
                properties=edge.properties,
                edge_id=getattr(edge, "edge_id", None)
            )
            self.engine.upsert_edge(edge.source_node.node_id, edge.target_node.node_id, new_rel, props)
        else:
            if getattr(edge, "edge_id", None):
                self.engine.conn.execute(
                    "UPDATE edges SET relation = ?, properties = ? WHERE id = ?;",
                    (new_rel, json.dumps(props), edge.edge_id)
                )
            else:
                self.engine.upsert_edge(edge.source_node.node_id, edge.target_node.node_id, new_rel, props)
        self.engine.conn.commit()
        
        edge.relation = new_rel
        edge.properties = props
        edge.is_registered = self.engine.is_registered_relation(new_rel)
        edge.is_symmetric = self.engine.is_symmetric_relation(new_rel)
        edge.update()
        self._on_edge_selected(edge)
        QMessageBox.information(self, "Saved", f"Edge ':{new_rel}' updated successfully.")

    def _delete_selected_node(self):
        if not self.selected_node_item:
            return
        node = self.selected_node_item
        reply = QMessageBox.question(
            self, "Confirm Delete",
            f"Are you sure you want to delete node '{node.name}' (ID: {node.node_id}) and all attached edges?",
            QMessageBox.Yes | QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            nid = node.node_id
            self.engine.delete_node(nid)
            self._on_node_selected(None)
            
            # Remove all edges connected to this node
            edges_to_remove = list(node.edges)
            for edge in edges_to_remove:
                edge.detach()
                if edge.scene() == self.scene:
                    self.scene.removeItem(edge)
                if self.current_subgraph_edge_ids is not None and getattr(edge, "edge_id", None) in self.current_subgraph_edge_ids:
                    self.current_subgraph_edge_ids.discard(edge.edge_id)
                    
            self.all_edge_rows = [r for r in self.all_edge_rows if r["source_id"] != nid and r["target_id"] != nid]
            
            # Remove node from scene, map, and rows
            if node.scene() == self.scene:
                self.scene.removeItem(node)
            self.node_items_map.pop(nid, None)
            self.all_node_rows.pop(nid, None)
            self.collapsed_clusters.pop(nid, None)
            for c_hub, c_set in list(self.collapsed_clusters.items()):
                c_set.discard(nid)
            
            if self.current_subgraph_node_ids is not None:
                self.current_subgraph_node_ids.discard(nid)
                
            for i in range(self.list_anchor_select.count()):
                item = self.list_anchor_select.item(i)
                if item and item.data(Qt.UserRole) == nid:
                    self.list_anchor_select.takeItem(i)
                    break
                    
            self._update_status_banner()
            self.scene.update()

    def _delete_selected_edge(self):
        if not self.selected_edge_item:
            return
        edge = self.selected_edge_item
        rel_disp = f":{edge.relation}"
        if edge.relation == "has_field" and isinstance(edge.properties, dict) and "name" in edge.properties:
            rel_disp = f":has_field .{edge.properties['name']}"
        elif edge.relation == "type_param" and isinstance(edge.properties, dict) and "param" in edge.properties:
            rel_disp = f":type_param <{edge.properties['param']}>"

        reply = QMessageBox.question(
            self, "Confirm Delete",
            f"Delete edge '{edge.source_node.name} ──[{rel_disp}]──► {edge.target_node.name}'?",
            QMessageBox.Yes | QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            eid = getattr(edge, "edge_id", None)
            src_node = edge.source_node
            tgt_node = edge.target_node
            self.engine.delete_edge(
                source_id=src_node.node_id,
                target_id=tgt_node.node_id,
                relation=edge.relation,
                properties=edge.properties,
                edge_id=eid
            )
            self._on_edge_selected(None)
            
            edge.detach()
            if edge.scene() == self.scene:
                self.scene.removeItem(edge)
                
            if eid is not None:
                self.all_edge_rows = [r for r in self.all_edge_rows if r.get("id") != eid]
                if self.current_subgraph_edge_ids is not None:
                    self.current_subgraph_edge_ids.discard(eid)
            else:
                self.all_edge_rows = [r for r in self.all_edge_rows if not (r["source_id"] == src_node.node_id and r["target_id"] == tgt_node.node_id and r["relation"] == edge.relation)]
                
            for item in self.scene.items():
                if isinstance(item, EdgeItem):
                    if (item.source_node == src_node and item.target_node == tgt_node) or \
                       (item.source_node == tgt_node and item.target_node == src_node):
                        item.adjust()
                        
            self._update_status_banner()
            self.scene.update()

    def _delete_current_selection(self):
        if self.selected_node_item:
            self._delete_selected_node()
        elif self.selected_edge_item:
            self._delete_selected_edge()

    def _prompt_create_edge(self, source_id: str, target_id: str):
        src_node = self.node_items_map.get(source_id)
        tgt_node = self.node_items_map.get(target_id)
        src_name = src_node.name if src_node else source_id
        tgt_name = tgt_node.name if tgt_node else target_id
        
        dialog = QDialog(self)
        dialog.setWindowTitle("Connect Nodes")
        dialog.setMinimumWidth(360)
        form = QFormLayout(dialog)
        
        lbl = QLabel(f"Create edge: <b>{src_name}</b> ──► <b>{tgt_name}</b>")
        lbl.setStyleSheet("color: #60A5FA; font-size: 13px;")
        lbl.setWordWrap(True)
        form.addRow(lbl)
        
        combo_rel = QComboBox()
        combo_rel.setEditable(True)
        registered = self.engine.get_registered_relations()
        combo_rel.addItems(registered)
        
        # Intelligent relation suggestion based on node types
        suggested = "member_of"
        if src_node and tgt_node:
            s_type = src_node.node_type
            t_type = tgt_node.node_type
            if s_type == "Person" and t_type == "Organization":
                suggested = "member_of"
            elif s_type == "Person" and t_type == "Place":
                suggested = "lives_at"
            elif s_type == "Person" and t_type == "Person":
                suggested = "spouse_of"
            elif s_type == "Event" and t_type == "Place":
                suggested = "located_at"
            elif s_type == "Event" and t_type == "Person":
                suggested = "participant"
            elif s_type == "Document":
                suggested = "references"
            elif s_type == "ChatSession" and t_type == "Person":
                suggested = "participant"
                
        idx = combo_rel.findText(suggested)
        if idx >= 0:
            combo_rel.setCurrentIndex(idx)
        else:
            combo_rel.setEditText(suggested)
            
        form.addRow("Relation:", combo_rel)
        
        lbl_help = QLabel("Select from registered relations or type custom relation.")
        lbl_help.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        form.addRow(lbl_help)
        
        btn_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btn_box.accepted.connect(dialog.accept)
        btn_box.rejected.connect(dialog.reject)
        form.addRow(btn_box)
        
        combo_rel.setFocus()
        
        if dialog.exec() == QDialog.Accepted:
            relation = combo_rel.currentText().strip()
            if relation:
                self.engine.upsert_edge(source_id, target_id, relation)
                self.engine.conn.commit()
                
                # Fetch created edge ID and properties from database
                row = self.engine.conn.execute(
                    "SELECT id, properties FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? ORDER BY id DESC LIMIT 1;",
                    (source_id, target_id, relation)
                ).fetchone()
                edge_id = row["id"] if row else None
                props = json.loads(row["properties"] or "{}") if row else {}
                
                src_node = self.node_items_map.get(source_id)
                tgt_node = self.node_items_map.get(target_id)
                if src_node and tgt_node:
                    is_reg = self.engine.is_registered_relation(relation)
                    is_sym = self.engine.is_symmetric_relation(relation)
                    edge_item = EdgeItem(
                        source_node=src_node,
                        target_node=tgt_node,
                        relation=relation,
                        properties=props,
                        is_registered=is_reg,
                        is_symmetric=is_sym,
                        edge_id=edge_id
                    )
                    self.scene.addItem(edge_item)
                    edge_item.adjust()
                    
                    self.all_edge_rows.append({
                        "id": edge_id,
                        "source_id": source_id,
                        "target_id": target_id,
                        "relation": relation,
                        "properties": json.dumps(props)
                    })
                    
                    if self.current_view_mode == "subgraph" and self.current_subgraph_edge_ids is not None and edge_id is not None:
                        self.current_subgraph_edge_ids.add(edge_id)
                        
                    self.scene.clearSelection()
                    edge_item.setSelected(True)
                    self._on_edge_selected(edge_item)
                    self.scene.update()

    def _prompt_create_node_at_pos(self, canvas_x: float, canvas_y: float):
        dialog = QDialog(self)
        dialog.setWindowTitle("Create New Node")
        dialog.setMinimumWidth(380)
        form = QFormLayout(dialog)
        
        in_type = QComboBox()
        in_type.addItems(self.engine.get_schema_vocabulary()["node_types"])
        form.addRow("Type:", in_type)
        
        lbl_rule = QLabel("")
        lbl_rule.setStyleSheet("color: #A78BFA; font-size: 11px;")
        form.addRow("Format Rule:", lbl_rule)
        
        form_props = SchemaPropertyForm(self.engine, parent=dialog, show_extra_json=True)
        form.addRow(form_props)
        
        lbl_preview = QLabel("Preview: ")
        lbl_preview.setStyleSheet("color: #60A5FA; font-weight: bold;")
        form.addRow("Live Label:", lbl_preview)
        
        def _update_dialog_fields():
            ntype = in_type.currentText().strip()
            fmt = self.engine.get_type_format_string(ntype)
            lbl_rule.setText(f"Format: {fmt}" if fmt else "Format: default ($name)")
            form_props.set_type_and_values(ntype, use_defaults=True)
            _update_dialog_preview()
            
        def _update_dialog_preview():
            ntype = in_type.currentText().strip()
            props = form_props.get_properties()
            computed = self.engine.format_node_label(ntype, props)
            lbl_preview.setText(f"Preview: {computed}")
            
        in_type.currentTextChanged.connect(_update_dialog_fields)
        form_props.changed.connect(_update_dialog_preview)
        
        _update_dialog_fields()
        
        btn_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btn_box.accepted.connect(dialog.accept)
        btn_box.rejected.connect(dialog.reject)
        form.addRow(btn_box)
        
        if dialog.exec() == QDialog.Accepted:
            ntype = in_type.currentText().strip()
            props = form_props.get_properties()
            fallback = props.get("name") or ntype
            computed_name = self.engine.format_node_label(ntype, props, fallback_name=fallback)
            nid = self.engine.upsert_node(node_id=None, node_type=ntype, name=computed_name, properties=props)
            self.engine.conn.commit()
            
            node_item = self._add_node_in_place(nid, ntype, computed_name, props, canvas_x, canvas_y)
            self.scene.clearSelection()
            node_item.setSelected(True)
            self._on_node_selected(node_item)

    def _on_neighbor_double_clicked(self, item: QListWidgetItem):
        target_id = item.data(Qt.UserRole)
        node = self.node_items_map.get(target_id)
        if node:
            self.scene.clearSelection()
            node.setSelected(True)
            self._on_node_selected(node)
            self.view.centerOn(node)
        else:
            # If the neighbor is currently collapsed inside a cluster, expand that cluster and select the node
            for hub_id, cluster_ids in list(self.collapsed_clusters.items()):
                if target_id in cluster_ids:
                    self.expand_node(hub_id)
                    expanded_node = self.node_items_map.get(target_id)
                    if expanded_node:
                        self.scene.clearSelection()
                        expanded_node.setSelected(True)
                        self._on_node_selected(expanded_node)
                        self.view.centerOn(expanded_node)
                    break

    def _on_search(self):
        query = self.search_input.text().strip()
        if not query:
            return
        results = self.engine.search_fts(query, limit=5)
        if results:
            first_id = results[0]["id"]
            node = self.node_items_map.get(first_id)
            if node:
                self.scene.clearSelection()
                node.setSelected(True)
                self._on_node_selected(node)
                self.view.centerOn(node)
                return
        QMessageBox.information(self, "Search", f"No matching node found for: '{query}'")

    def _run_spreading_activation(self):
        selected_items = self.list_anchor_select.selectedItems()
        anchor_ids = [item.data(Qt.UserRole) for item in selected_items]
        if not anchor_ids:
            QMessageBox.warning(self, "Activation", "Please select at least 1 anchor node from the list above.")
            return

        decay = self.spin_decay.value()
        depth = self.spin_depth.value()
        
        hotspots = self.engine.spreading_activation(
            anchor_ids=anchor_ids,
            max_depth=depth,
            decay=decay,
            energy_cutoff=0.1
        )
        
        for node in self.node_items_map.values():
            node.set_energy(0.0)
            
        self.table_activation.setRowCount(len(hotspots))
        for row_idx, h in enumerate(hotspots):
            item0 = QTableWidgetItem(h["name"])
            item0.setForeground(QBrush(QColor("#F8FAFC")))
            item1 = QTableWidgetItem(h["type"])
            item1.setForeground(QBrush(QColor("#F8FAFC")))
            item2 = QTableWidgetItem(str(h["relevance_score"]))
            item2.setForeground(QBrush(QColor("#F8FAFC")))
            self.table_activation.setItem(row_idx, 0, item0)
            self.table_activation.setItem(row_idx, 1, item1)
            self.table_activation.setItem(row_idx, 2, item2)
            
            node_item = self.node_items_map.get(h["id"])
            if node_item:
                node_item.set_energy(h["relevance_score"])

    def _clear_activation_glow(self):
        for node in self.node_items_map.values():
            node.set_energy(0.0)
        self.table_activation.setRowCount(0)

    def _on_template_selected(self, index):
        query = self.combo_cypher_templates.itemData(index)
        if query:
            self.txt_cypher_input.setText(query)

    def _on_run_cypher(self):
        query = self.txt_cypher_input.toPlainText().strip()
        if not query:
            return
            
        try:
            res = self.engine.execute_cypher(query)
            self._last_cypher_result = res
            
            # Update Compiled SQL tab
            self.txt_cypher_sql.setText(f"-- Expanded Cypher:\n// {res.expanded_cypher}\n\n-- Compiled SQLite SQL:\n{res.compiled_sql}")
            
            # Populate Results Table
            cols = res.columns
            self.table_cypher_results.clear()
            self.table_cypher_results.setColumnCount(len(cols))
            self.table_cypher_results.setHorizontalHeaderLabels(cols)
            self.table_cypher_results.setRowCount(len(res.rows))
            
            for row_idx, row in enumerate(res.rows):
                for col_idx, col_name in enumerate(cols):
                    val = row.get(col_name)
                    if isinstance(val, dict):
                        display_str = f"[{val.get('type', '')}] {val.get('name', val.get('id', ''))}"
                    elif val is None:
                        display_str = "null"
                    else:
                        display_str = str(val)
                    item = QTableWidgetItem(display_str)
                    item.setForeground(QBrush(QColor("#F8FAFC")))
                    self.table_cypher_results.setItem(row_idx, col_idx, item)
            
            self.table_cypher_results.resizeColumnsToContents()
            self.lbl_cypher_status.setText(f"✓ {len(res.rows)} rows returned in {res.execution_time_ms:.2f}ms")
            self.lbl_cypher_status.setStyleSheet("color: #34D399; font-weight: bold; font-size: 11px;")
            self.tabs_cypher_out.setCurrentIndex(0) # switch to Results table
            
            # Highlight on canvas
            if self.chk_cypher_highlight.isChecked() and (res.matched_node_ids or res.matched_edge_ids):
                self._apply_cypher_highlight(res.matched_node_ids, res.matched_edge_ids)
            else:
                self._reset_canvas_opacity()
                
        except Exception as e:
            self.lbl_cypher_status.setText(f"✕ Query Error: {e}")
            self.lbl_cypher_status.setStyleSheet("color: #EF4444; font-weight: bold; font-size: 11px;")
            self.txt_cypher_sql.setText(f"Query Execution Error:\n{e}")
            self.tabs_cypher_out.setCurrentIndex(1) # switch to SQL tab to show error

    def _apply_cypher_highlight(self, matched_node_ids: Set[str], matched_edge_ids: Set[int]):
        for nid, node_item in self.node_items_map.items():
            if nid in matched_node_ids:
                node_item.set_energy(1.0)
                node_item.setOpacity(1.0)
            else:
                node_item.set_energy(0.0)
                node_item.setOpacity(0.2)
                
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                src_id = item.source_node.node_id
                tgt_id = item.target_node.node_id
                edge_id = item.properties.get("id")
                if edge_id in matched_edge_ids or (src_id in matched_node_ids and tgt_id in matched_node_ids):
                    item.setOpacity(1.0)
                else:
                    item.setOpacity(0.12)
        self.scene.update()

    def _reset_canvas_opacity(self):
        for node_item in self.node_items_map.values():
            node_item.set_energy(0.0)
            node_item.setOpacity(1.0)
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.setOpacity(1.0)
        self.scene.update()

    def _clear_cypher_highlight(self):
        modes = ["data", "schema", "all"]
        idx = self.mode_combo.currentIndex()
        reset_mode = modes[idx] if 0 <= idx < len(modes) else "data"
        self.current_view_mode = reset_mode
        self.current_subgraph_node_ids = None
        self.current_subgraph_edge_ids = None
        self.load_graph_data(mode=reset_mode)
        self._reset_canvas_opacity()
        self.lbl_cypher_status.setText("View reset. All nodes and edges visible.")
        self.lbl_cypher_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")

    def _on_render_cypher_subgraph(self):
        if not hasattr(self, "_last_cypher_result") or not self._last_cypher_result:
            self.lbl_cypher_status.setText("Run a query first before rendering subgraph.")
            self.lbl_cypher_status.setStyleSheet("color: #F59E0B; font-size: 11px;")
            return
        res = self._last_cypher_result
        if not res.matched_node_ids:
            self.lbl_cypher_status.setText("No nodes returned by the last query to render.")
            self.lbl_cypher_status.setStyleSheet("color: #F59E0B; font-size: 11px;")
            return
        self.load_graph_data(mode="subgraph", node_ids=res.matched_node_ids, edge_ids=res.matched_edge_ids)
        self.lbl_cypher_status.setText(f"✓ Rendered subgraph: {len(res.matched_node_ids)} nodes, {len(res.matched_edge_ids)} edges")
        self.lbl_cypher_status.setStyleSheet("color: #34D399; font-weight: bold; font-size: 11px;")

    def _on_cypher_row_selected(self):
        selected_rows = self.table_cypher_results.selectionModel().selectedRows()
        if not selected_rows or not self._last_cypher_result:
            return
        row_idx = selected_rows[0].row()
        if row_idx < len(self._last_cypher_result.rows):
            row_data = self._last_cypher_result.rows[row_idx]
            focus_item = None
            for col_val in row_data.values():
                if isinstance(col_val, dict) and "id" in col_val:
                    nitem = self.node_items_map.get(col_val["id"])
                    if nitem:
                        focus_item = nitem
                        break
            if not focus_item:
                for col_val in row_data.values():
                    if isinstance(col_val, str) and col_val in self.node_items_map:
                        focus_item = self.node_items_map[col_val]
                        break
            if focus_item:
                self.view.centerOn(focus_item)
                focus_item.setSelected(True)

    def _on_expand_cypher(self):
        query = self.txt_cypher_input.toPlainText().strip()
        expanded = self.engine.expand_cypher_macros(query)
        try:
            sql = self.engine.compile_cypher_to_sql(query)
            self.txt_cypher_sql.setText(f"-- Expanded Cypher:\n{expanded}\n\n-- Compiled SQLite SQL:\n{sql}")
        except Exception as e:
            self.txt_cypher_sql.setText(f"-- Expanded Cypher:\n{expanded}\n\n-- SQL Compilation Error:\n{e}")
        self.tabs_cypher_out.setCurrentIndex(1)
        self.lbl_cypher_status.setText("✓ Cypher macros expanded & compiled.")
        self.lbl_cypher_status.setStyleSheet("color: #60A5FA; font-size: 11px;")

    def _refresh_macros_list(self):
        self.list_macros.clear()
        self.engine.refresh_macro_cache()
        for name, m in self.engine._macro_cache.items():
            self.list_macros.addItem(f":{name}  -->  {m['expansion']}")

    def _on_insert_node(self):
        ntype = self.in_node_type.currentText().strip()
        props = self.form_add_props.get_properties()
        fallback = props.get("name") or ntype
        computed_name = self.engine.format_node_label(ntype, props, fallback_name=fallback)
        nid = self.engine.upsert_node(node_id=None, node_type=ntype, name=computed_name, properties=props)
        self.engine.conn.commit()
        
        # Position near center of viewport
        center_pt = self.view.mapToScene(self.view.viewport().rect().center())
        node_item = self._add_node_in_place(nid, ntype, computed_name, props, center_pt.x(), center_pt.y())
        self.scene.clearSelection()
        node_item.setSelected(True)
        self._on_node_selected(node_item)
        self.view.centerOn(node_item)
        
        QMessageBox.information(self, "Success", f"Node '{computed_name}' inserted (ID: {nid}).")

    def _fit_in_view(self):
        items_rect = self.scene.itemsBoundingRect()
        if not items_rect.isEmpty():
            self.view.fit_in_view_clamped(items_rect.adjusted(-60, -60, 60, 60), min_zoom=0.01, max_zoom=1.2)


def main():
    db_file = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DB
    app = QApplication(sys.argv)
    app.setStyle(QStyleFactory.create("Fusion"))
    
    window = GraphExplorerApp(db_file)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
