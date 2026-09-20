"""
Interactive Graphical Items for Nodes and Directed/Bidirectional Edges.
"""

import math
from typing import List, Optional, Set

from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPainterPathStroker, QPen, QPolygonF
from PySide6.QtWidgets import QGraphicsItem, QGraphicsLineItem

from .constants import get_node_type_color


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
        self.is_external_boundary = bool(properties.get("is_external_boundary", False))
        self.is_external_cluster = False

        self.velocity = QPointF(0, 0)
        self.is_pinned: bool = False
        self.edges: List["EdgeItem"] = []

        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setAcceptHoverEvents(True)
        self.setZValue(10)
        self._update_tooltip()

    def hoverEnterEvent(self, event):
        self.setZValue(15)
        if event is not None:
            super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self.setZValue(15 if self.isSelected() else 10)
        if event is not None:
            super().hoverLeaveEvent(event)

    def _update_tooltip(self):
        prefix = "[External Boundary] " if getattr(self, "is_external_boundary", False) else ""
        if self.node_type == "QueryFunction":
            try:
                from cypher_engine import derive_output_type, get_output_type_icon
                ot = derive_output_type(self.properties)
                icon = get_output_type_icon(ot)
                tt = f"{prefix}[QueryFunction - {icon} {ot.capitalize()}] {self.name}\nID: {self.node_id}"
            except Exception:
                tt = f"{prefix}[{self.node_type}] {self.name}\nID: {self.node_id}"
        else:
            tt = f"{prefix}[{self.node_type}] {self.name}\nID: {self.node_id}"
        if self.is_collapsed:
            hidden_count = len(self.collapsed_node_ids)
            if getattr(self, "is_external_cluster", False):
                tt += f"\n📦 Collapsed Boundary: {hidden_count} external node(s) outside current view"
                tt += "\n(Double-click: expand | Right-click: options)"
            else:
                tt += f"\n📦 Collapsed Cluster: {hidden_count} hidden"
                tt += "\n(Double-click: expand 10 | Right-click: options)"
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
        """Restricts click and drag hit-testing to the circular disk of the node (+ label & cluster badge)."""
        path = QPainterPath()
        path.setFillRule(Qt.WindingFill)
        r = self.radius + 6.0 if self.is_collapsed else self.radius
        path.addEllipse(QPointF(0, 0), r, r)
        # Include label text area so clicking the node label hits the node
        text_rect = QRectF(-self.radius - 20, -self.radius, 2 * self.radius + 40, 2 * self.radius)
        path.addRoundedRect(text_rect, 6, 6)
        if self.is_collapsed:
            path.addRoundedRect(QRectF(-self.radius - 14, self.radius + 3, 2 * self.radius + 28, 18), 4, 4)
        elif self.energy > 0:
            path.addRect(QRectF(-self.radius, self.radius + 2, 2 * self.radius, 16))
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
            ring_color = QColor("#38BDF8") if getattr(self, "is_external_cluster", False) else QColor("#F59E0B")
            outer_pen = QPen(ring_color, 2.2, Qt.DashLine)
            painter.setPen(outer_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(0, 0), self.radius + 6.0, self.radius + 6.0)

        # 2. Main Node Body
        base_color = get_node_type_color(self.node_type, self.properties)
        is_dash_border = False
        border_color = QColor("#1F2937")

        if getattr(self, "is_external_boundary", False):
            is_dash_border = True
            border_color = QColor("#38BDF8")
        elif self.node_type == "ValueType":
            if self.properties.get("is_generic") is True:
                base_color = QColor("#7C3AED")  # Deep Violet for generic constructors (List, Set, Map)
                is_dash_border = True
                border_color = QColor("#DDD6FE")
            elif "<" in self.name and ">" in self.name:
                base_color = QColor(
                    "#8B5CF6"
                )  # Purple for parameterized generic instances (List<Message>, List<String>)
                is_dash_border = True
                border_color = QColor("#C4B5FD")
            elif bool(self.properties.get("primitive")):
                base_color = QColor("#4B5563")  # Slate for primitives
            else:
                base_color = QColor("#D97706")  # Rich Amber for composite Value Objects
                is_dash_border = True
                border_color = QColor("#FDE68A")

        if self.isSelected() or self.is_highlighted:
            pen = QPen(QColor("#FFFFFF"), 3.5, Qt.SolidLine)
        elif self.is_collapsed:
            pen = QPen(QColor("#38BDF8") if getattr(self, "is_external_cluster", False) else QColor("#FBBF24"), 2.2, Qt.SolidLine)
        elif getattr(self, "is_external_boundary", False):
            pen = QPen(QColor("#38BDF8"), 2.2, Qt.DashLine)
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
        elif self.node_type == "QueryFunction":
            try:
                from cypher_engine import derive_output_type, get_output_type_icon
                ot = derive_output_type(self.properties)
                icon = get_output_type_icon(ot)
                base = self.name if len(self.name) <= 13 else self.name[:11] + ".."
                display_text = f"{icon} {base}"
            except Exception:
                display_text = self.name if len(self.name) <= 16 else self.name[:14] + ".."
        else:
            display_text = self.name if len(self.name) <= 16 else self.name[:14] + ".."
        text_rect = QRectF(-self.radius - 20, -self.radius, 2 * self.radius + 40, 2 * self.radius)
        painter.drawText(text_rect, Qt.AlignCenter | Qt.TextWordWrap, display_text)

        # 4. Energy Score Badge or Collapsed Cluster Badge
        if self.is_collapsed:
            badge_rect = QRectF(-self.radius - 14, self.radius + 4, 2 * self.radius + 28, 18)
            border_c = QColor("#0284C7") if getattr(self, "is_external_cluster", False) else QColor("#F59E0B")
            text_c = QColor("#38BDF8") if getattr(self, "is_external_cluster", False) else QColor("#FBBF24")
            painter.setPen(QPen(border_c, 1.2))
            painter.setBrush(QBrush(QColor(15, 23, 42, 235)))
            painter.drawRoundedRect(badge_rect, 4, 4)

            painter.setPen(text_c)
            badge_font = QFont("Sans-Serif", 7, QFont.Bold)
            painter.setFont(badge_font)
            if getattr(self, "is_external_cluster", False):
                badge_str = f"📦 +{len(self.collapsed_node_ids)} external"
            else:
                badge_str = f"📦 +{len(self.collapsed_node_ids)} hidden"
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
        elif change == QGraphicsItem.ItemSelectedHasChanged:
            self.setZValue(15 if value else 10)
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

    def __init__(
        self,
        source_node: NodeItem,
        target_node: NodeItem,
        relation: str,
        properties: dict,
        is_registered: bool = True,
        is_symmetric: bool = False,
        edge_id: Optional[int] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.edge_id = edge_id
        self.source_node = source_node
        self.target_node = target_node
        self.relation = relation
        self.properties = properties
        self.is_registered = is_registered
        self.is_symmetric = is_symmetric

        self.source_node.edges.append(self)
        if self.target_node != self.source_node:
            self.target_node.edges.append(self)

        self.setZValue(1)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setAcceptHoverEvents(True)
        self.is_hovered = False
        self.curve_offset = 0.0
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
            if (
                e.source_node
                and e.target_node
                and tuple(sorted([e.source_node.node_id, e.target_node.node_id])) == canon
            ):
                e.adjust()

    def detach(self):
        """Safely detaches this edge from connected nodes' edge lists."""
        s = self.source_node
        t = self.target_node
        if s and self in s.edges:
            s.edges.remove(self)
        if t and t != s and self in t.edges:
            t.edges.remove(self)
        if s and t:
            canon = tuple(sorted([s.node_id, t.node_id]))
            for e in list(s.edges):
                if (
                    e.source_node
                    and e.target_node
                    and tuple(sorted([e.source_node.node_id, e.target_node.node_id])) == canon
                ):
                    if e.scene() is not None:
                        e.adjust()

    def hoverEnterEvent(self, event):
        self.is_hovered = True
        self.setZValue(4)
        self.update()
        if event is not None:
            super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event):
        self.is_hovered = False
        self.setZValue(3 if self.isSelected() else 1)
        self.update()
        if event is not None:
            super().hoverLeaveEvent(event)

    def itemChange(self, change, value):
        if change == QGraphicsItem.ItemSelectedHasChanged:
            self.setZValue(3 if value else 1)
        return super().itemChange(change, value)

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
            active_node = getattr(app, "selected_node_item", None)
            if active_node and (active_node == self.source_node or active_node == self.target_node):
                return True
            active_edge = getattr(app, "selected_edge_item", None)
            if active_edge == self:
                return True
        return False

    def shape(self) -> QPainterPath:
        """Provides a generous 16px wide hitbox for effortless, non-pixel-perfect edge selection."""
        if not hasattr(self, "path") or self.path.isEmpty():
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
        if self.source_node == self.target_node:
            r = self.source_node.radius
            pos = self.source_node.pos()
            p1 = QPointF(pos.x() - r * 0.35, pos.y() - r * 0.93)
            p2 = QPointF(pos.x() + r * 0.35, pos.y() - r * 0.93)
            c1 = QPointF(pos.x() - r * 1.6, pos.y() - r * 2.8)
            c2 = QPointF(pos.x() + r * 1.6, pos.y() - r * 2.8)
            path = QPainterPath()
            path.moveTo(p1)
            path.cubicTo(c1, c2, p2)
            self.path = path
            self.p1 = p1
            self.p2 = p2
            self.ctrl_point = c2
            self.setLine(QLineF(p1, p2))
            self.is_self_loop = True
            self.update()
            return

        self.is_self_loop = False
        line = QLineF(self.source_node.pos(), self.target_node.pos())
        length = line.length()
        if length == 0.0:
            return

        src_offset = (
            line.unitVector().dx() * self.source_node.radius,
            line.unitVector().dy() * self.source_node.radius,
        )
        tgt_offset = (
            line.unitVector().dx() * self.target_node.radius,
            line.unitVector().dy() * self.target_node.radius,
        )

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
            e
            for e in getattr(self.source_node, "edges", [])
            if e.source_node
            and e.target_node
            and tuple(sorted([e.source_node.node_id, e.target_node.node_id])) == canon_pair
        ]
        shared.sort(
            key=lambda e: (
                e.relation,
                e.properties.get("name", "") if isinstance(e.properties, dict) else "",
                getattr(e, "edge_id", 0) or 0,
                e.source_node.node_id,
                id(e),
            )
        )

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
        if hasattr(self, "path") and not self.path.isEmpty():
            return self.path.boundingRect().adjusted(-extra, -extra, extra, extra)
        return QRectF(self.line().p1(), self.line().p2()).normalized().adjusted(-extra, -extra, extra, extra)

    def paint(self, painter: QPainter, option, widget=None):
        if not self.source_node or not self.target_node:
            return
        line = self.line()
        if line.length() == 0.0 and not getattr(self, "is_self_loop", False):
            return

        painter.setRenderHint(QPainter.Antialiasing)

        is_field = self.relation == "has_field"
        is_type_param = self.relation == "type_param"
        is_generic_inst = self.relation == "instance_of_generic"

        # 1. Color, Width & Pen Style based on selection & registration
        if self.isSelected():
            line_color = QColor("#60A5FA")  # Selected Cyan
            pen_style = (
                Qt.DashLine
                if (is_field or is_type_param or is_generic_inst)
                else (Qt.DashLine if not self.is_registered else Qt.SolidLine)
            )
            pen = QPen(line_color, 3.2, pen_style, Qt.RoundCap, Qt.RoundJoin)
        elif self.is_hovered:
            line_color = QColor("#93C5FD")  # Hovered Light Cyan
            pen = QPen(line_color, 2.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        elif is_type_param:
            line_color = QColor("#A78BFA")  # Soft purple for type_param
            pen = QPen(line_color, 2.0, Qt.DashLine, Qt.RoundCap, Qt.RoundJoin)
        elif is_generic_inst:
            line_color = QColor("#7C3AED")  # Violet for instance_of_generic
            pen = QPen(line_color, 1.8, Qt.DotLine, Qt.RoundCap, Qt.RoundJoin)
        elif is_field:
            line_color = QColor("#64748B")  # Muted Slate Blue for has_field composition
            pen = QPen(line_color, 1.8, Qt.DashLine, Qt.RoundCap, Qt.RoundJoin)
        elif not self.is_registered:
            line_color = QColor("#F87171")  # Soft red for unregistered relations
            pen = QPen(line_color, 2.0, Qt.DashLine, Qt.RoundCap, Qt.RoundJoin)
        else:
            line_color = QColor("#9CA3AF")  # Neutral grey for registered relations
            pen = QPen(line_color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

        painter.setPen(pen)
        if hasattr(self, "path") and not self.path.isEmpty():
            painter.drawPath(self.path)
        else:
            painter.drawLine(line)

        # 2. Draw Arrow Head at Target (and at Source if symmetric)
        arrow_size = 10.0 if (is_field or is_type_param or is_generic_inst) else 11.0
        dest_p = getattr(self, "p2", line.p2())
        ctrl = getattr(self, "ctrl_point", (getattr(self, "p1", line.p1()) + dest_p) / 2.0)
        angle = math.atan2(-(dest_p.y() - ctrl.y()), dest_p.x() - ctrl.x())

        arrow_p1 = dest_p - QPointF(
            math.sin(angle + math.pi / 3) * arrow_size, math.cos(angle + math.pi / 3) * arrow_size
        )
        arrow_p2 = dest_p - QPointF(
            math.sin(angle + math.pi - math.pi / 3) * arrow_size, math.cos(angle + math.pi - math.pi / 3) * arrow_size
        )

        arrow_head = QPolygonF([dest_p, arrow_p1, arrow_p2])
        painter.setBrush(QBrush(line_color))
        painter.setPen(Qt.NoPen)
        painter.drawPolygon(arrow_head)

        if self.is_symmetric and not (is_field or is_type_param or is_generic_inst):
            # Draw reverse arrow head at source for symmetric relationships
            src_p = getattr(self, "p1", line.p1())
            src_angle = math.atan2(-(src_p.y() - ctrl.y()), src_p.x() - ctrl.x())
            src_arrow_p1 = src_p + QPointF(
                math.sin(src_angle + math.pi / 3) * arrow_size, math.cos(src_angle + math.pi / 3) * arrow_size
            )
            src_arrow_p2 = src_p + QPointF(
                math.sin(src_angle + math.pi - math.pi / 3) * arrow_size,
                math.cos(src_angle + math.pi - math.pi / 3) * arrow_size,
            )
            src_arrow_head = QPolygonF([src_p, src_arrow_p1, src_arrow_p2])
            painter.drawPolygon(src_arrow_head)

        # 3. Draw Relation Label with Background Box (Only if selected, hovered, or touching selected node)
        if not self._should_show_label():
            return

        if hasattr(self, "path") and not self.path.isEmpty():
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
            bg_color = QColor(127, 29, 29, 240)  # Soft red pill background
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
