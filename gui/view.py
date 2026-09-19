"""
Zoomable, Pannable Interactive Graph Canvas with Force-Directed Physics.
"""

import collections
import math
from typing import Optional

from PySide6.QtCore import QEvent, QLineF, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPen
from PySide6.QtWidgets import QGraphicsLineItem, QGraphicsView, QMenu

from .items import EdgeItem, NodeItem


class GraphView(QGraphicsView):
    """Zoomable, Pannable Interactive Graph Canvas with Drag-to-Connect and Touchpad Gestures."""

    node_selected = Signal(object)
    edge_selected = Signal(object)
    create_edge_requested = Signal(str, str)  # (source_id, target_id)
    create_node_requested = Signal(float, float)  # (canvas_x, canvas_y)
    delete_selected_requested = Signal()
    toggle_collapse_requested = Signal(str)  # (node_id)
    expand_type_requested = Signal(str, str)  # (node_id, target_type)

    MIN_ZOOM = 0.005
    MAX_ZOOM = 12.00

    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setBackgroundBrush(QBrush(QColor("#111827")))  # Dark Slate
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
                factor = 1.15 if delta > 0 else 1.0 / 1.15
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
        for it in self.items(view_pos):
            if isinstance(it, NodeItem):
                return it
        scene_pos = self.mapToScene(view_pos)
        rect = QRectF(scene_pos.x() - 20, scene_pos.y() - 20, 40, 40)
        for it in self.scene().items(rect):
            if isinstance(it, NodeItem):
                return it
        return None

    def mousePressEvent(self, event):
        items_under = self.items(event.pos())
        clicked_node = next((it for it in items_under if isinstance(it, NodeItem)), None)
        clicked_edge = next((it for it in items_under if isinstance(it, EdgeItem)), None)
        item = clicked_node if clicked_node else clicked_edge

        # Shift+Click or Shift+Drag connection
        if event.button() == Qt.LeftButton and (event.modifiers() & Qt.ShiftModifier):
            node_target = self._find_node_at_pos(event.pos())
            if node_target:
                app = self.window()
                active_selected = getattr(app, "selected_node_item", None)
                # Two-step Shift+Click: if Node A is already selected and user Shift+Clicks Node B -> Connect!
                if active_selected and active_selected != node_target:
                    self.create_edge_requested.emit(active_selected.node_id, node_target.node_id)
                    event.accept()
                    return
                else:
                    # One-step Shift+Drag: start drawing rubberband connection line from this node
                    self.connecting_source = node_target
                    self.connecting_press_pos = event.pos()
                    self.connecting_drag_max_distance = 0.0
                    scene_pos = self.mapToScene(event.pos())
                    self.temp_connection_line = QGraphicsLineItem(QLineF(node_target.pos(), scene_pos))
                    self.temp_connection_line.setPen(QPen(QColor("#60A5FA"), 2.5, Qt.DashLine))
                    self.temp_connection_line.setZValue(30)
                    self.scene().addItem(self.temp_connection_line)
                    event.accept()
                    return

        if event.button() == Qt.LeftButton:
            if not (event.modifiers() & Qt.ShiftModifier) and clicked_node:
                self.dragged_node = clicked_node
                self.drag_start_pos = event.pos()
                self.is_node_dragging = False

            if clicked_node:
                self.scene().clearSelection()
                clicked_node.setSelected(True)
                self.node_selected.emit(clicked_node)
            elif clicked_edge:
                self.dragged_node = None
                self.scene().clearSelection()
                clicked_edge.setSelected(True)
                self.edge_selected.emit(clicked_edge)
            else:
                self.dragged_node = None
                self.scene().clearSelection()
                self.node_selected.emit(None)

        elif event.button() == Qt.MiddleButton or (event.button() == Qt.RightButton and not item):
            self.setDragMode(QGraphicsView.ScrollHandDrag)

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.connecting_source and self.temp_connection_line:
            scene_pos = self.mapToScene(event.pos())
            self.temp_connection_line.setLine(QLineF(self.connecting_source.pos(), scene_pos))
            dist = (event.pos() - getattr(self, "connecting_press_pos", event.pos())).manhattanLength()
            if dist > getattr(self, "connecting_drag_max_distance", 0.0):
                self.connecting_drag_max_distance = dist
            event.accept()
            return

        if self.dragged_node:
            if not self.is_node_dragging:
                if (event.pos() - self.drag_start_pos).manhattanLength() > 3:
                    self.is_node_dragging = True
                    self.dragged_node.is_pinned = True
                    self.dragged_node._update_tooltip()

            if self.is_node_dragging:
                # Live interactive physics while dragging
                self.physics_steps = max(self.physics_steps, 80)
                self.initial_physics_steps = 80
                if not self.physics_timer.isActive():
                    self.physics_timer.start(16)

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.connecting_source and self.temp_connection_line:
            self.scene().removeItem(self.temp_connection_line)
            self.temp_connection_line = None

            target_item = self._find_node_at_pos(event.pos())
            max_dist = getattr(self, "connecting_drag_max_distance", 0.0)
            app = self.window()
            active_selected = getattr(app, "selected_node_item", None)

            if isinstance(target_item, NodeItem):
                if target_item != self.connecting_source:
                    self.create_edge_requested.emit(self.connecting_source.node_id, target_item.node_id)
                elif max_dist > 15.0 or (active_selected and active_selected == self.connecting_source):
                    # Loop-back Shift-drag or Shift-click on already selected node -> Connect to self!
                    self.create_edge_requested.emit(self.connecting_source.node_id, target_item.node_id)
                else:
                    self.node_selected.emit(target_item)

            self.connecting_source = None
            self.connecting_drag_max_distance = 0.0
            event.accept()
            return

        if self.is_node_dragging:
            # Settle smoothly after drag release
            self.physics_steps = max(self.physics_steps, 90)
            self.initial_physics_steps = 90
            if not self.physics_timer.isActive():
                self.physics_timer.start(16)

        self.is_node_dragging = False
        self.dragged_node = None

        self.setDragMode(QGraphicsView.RubberBandDrag)
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        items_under = self.items(event.pos())
        item = next((it for it in items_under if isinstance(it, NodeItem)), None)
        if not item:
            item = next((it for it in items_under if isinstance(it, EdgeItem)), None)
        if not item and items_under:
            item = items_under[0]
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
                hidden_count = len(item.collapsed_node_ids)
                next_batch = min(10, hidden_count)
                act_expand_some = menu.addAction(f"➕ Expand Next {next_batch} Nodes (+{hidden_count} hidden)")
                act_expand_some.triggered.connect(
                    lambda checked=False, nid=item.node_id: (
                        app.expand_node(nid, count=10) if hasattr(app, "expand_node") else None
                    )
                )

                act_expand_all = menu.addAction(f"🌐 Expand All ({hidden_count} nodes)...")
                act_expand_all.triggered.connect(
                    lambda checked=False, nid=item.node_id: (
                        app.expand_all_cluster(nid, confirm=True)
                        if hasattr(app, "expand_all_cluster")
                        else (app.expand_node(nid, count=None) if hasattr(app, "expand_node") else None)
                    )
                )

                # Check if multiple types are collapsed in this cluster
                if hasattr(app, "get_cluster_type_breakdown"):
                    types_breakdown = app.get_cluster_type_breakdown(item.node_id)
                    if len(types_breakdown) > 1:
                        sub_menu = menu.addMenu("▶️ Expand by Type...")
                        sub_menu.setStyleSheet(menu.styleSheet())
                        for t_name, count in sorted(types_breakdown.items(), key=lambda x: -x[1]):
                            sub_act = sub_menu.addAction(f"Expand {count} {t_name}(s)")
                            sub_act.triggered.connect(
                                lambda checked=False, t=t_name, nid=item.node_id: self.expand_type_requested.emit(
                                    nid, t
                                )
                            )

                menu.addSeparator()
                act_recollapse = menu.addAction("📦 Collapse All Spokes")
                act_recollapse.triggered.connect(
                    lambda checked=False, nid=item.node_id: (
                        app.collapse_node(nid) if hasattr(app, "collapse_node") else None
                    )
                )
            else:
                if len(item.edges) > 1 or (
                    hasattr(app, "has_collapsible_neighbors") and app.has_collapsible_neighbors(item.node_id)
                ):
                    act_collapse = menu.addAction(f"📦 Collapse '{item.name}' ({len(item.edges)} spokes)")
                    act_collapse.triggered.connect(
                        lambda checked=False, nid=item.node_id: (
                            app.collapse_node(nid) if hasattr(app, "collapse_node") else None
                        )
                    )

            act_edit = menu.addAction(f"✏️ Inspect & Edit '{item.name}'")
            act_edit.triggered.connect(lambda: self.node_selected.emit(item))

            if hasattr(app, "get_external_neighbors"):
                ext_nbrs = app.get_external_neighbors(item.node_id)
                if ext_nbrs:
                    menu.addSeparator()
                    num_ext = len(ext_nbrs)
                    act_load_all = menu.addAction(f"🔍 Load External Neighbors (+{num_ext} in DB)")
                    act_load_all.triggered.connect(
                        lambda checked=False, nid=item.node_id: (
                            app.expand_external_neighbors(nid)
                            if hasattr(app, "expand_external_neighbors")
                            else None
                        )
                    )
                    by_rel = collections.defaultdict(list)
                    for nbr in ext_nbrs:
                        arrow = "→" if nbr["direction"] == "outgoing" else "←"
                        key = f"{arrow} :{nbr['relation']} ({nbr['node_type']})"
                        by_rel[key].append(nbr["node_id"])
                    if len(by_rel) > 1:
                        sub_ext = menu.addMenu("▶️ Load Specific External...")
                        sub_ext.setStyleSheet(menu.styleSheet())
                        for group_label, nids in sorted(by_rel.items(), key=lambda x: -len(x[1])):
                            sub_act = sub_ext.addAction(f"{group_label} [{len(nids)}]")
                            sub_act.triggered.connect(
                                lambda checked=False, nid=item.node_id, targets=nids: (
                                    app.expand_external_neighbors(nid, candidate_ids=targets)
                                    if hasattr(app, "expand_external_neighbors")
                                    else None
                                )
                            )

            menu.addSeparator()
            act_connect_self = menu.addAction("➰ Connect to Self (Loop)...")
            act_connect_self.triggered.connect(
                lambda checked=False, nid=item.node_id: self.create_edge_requested.emit(nid, nid)
            )
            act_connect = menu.addAction(f"🔗 Connect '{item.name}' to...")
            act_connect.triggered.connect(
                lambda checked=False, nid=item.node_id: self.create_edge_requested.emit(nid, "")
            )
            menu.addSeparator()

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
            act_fit.triggered.connect(
                lambda: self.window()._fit_in_view() if hasattr(self.window(), "_fit_in_view") else None
            )

        menu.exec(event.globalPos())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_selected_requested.emit()
            event.accept()
        elif event.key() in (Qt.Key_Plus, Qt.Key_Equal):
            self.apply_zoom(1.20)
            event.accept()
        elif event.key() in (Qt.Key_Minus, Qt.Key_Underscore):
            self.apply_zoom(1.0 / 1.20)
            event.accept()
        else:
            super().keyPressEvent(event)

    def start_physics(self, steps=420):
        nodes_count = len([i for i in self.scene().items() if isinstance(i, NodeItem)])
        if nodes_count > 600:
            self.physics_steps = 0
            self.initial_physics_steps = 0
            return
        elif nodes_count > 250:
            self.physics_steps = min(steps, 150)
        elif nodes_count > 100:
            self.physics_steps = min(steps, 260)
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
        total_steps = max(1, getattr(self, "initial_physics_steps", 420))
        progress = 1.0 - (self.physics_steps / total_steps)
        # Simulated annealing: temperature caps max displacement per step
        if getattr(self, "is_node_dragging", False) and getattr(self, "dragged_node", None):
            temp = 20.0
            damping = 0.85
        else:
            temp = max(0.8, 28.0 * (1.0 - progress))
            damping = 0.82 + 0.10 * progress

        repulsion = 28000.0
        spring_k = 0.008
        spring_len = 190.0
        center_gravity = 0.0004

        # 1. Repulsion & Hard Collision Avoidance
        for i, n1 in enumerate(nodes):
            for n2 in nodes[i + 1 :]:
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
