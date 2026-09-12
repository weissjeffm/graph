#!/usr/bin/env python3
"""
Native Desktop Graph Explorer for SQLite Property Graph.
Built with PySide6 (Qt 6) for Fedora / Linux.
Features:
- Physics Force-Directed Interactive Canvas
- 2-Finger Touchpad Pan/Scroll & Pinch-to-Zoom with Scale Limits
- Live Node Inspection & Click-to-Traverse
- Spreading Activation Simulator with Energy Heatmap Glow
- Cypher Macro Expansion Playground
- Full-Text Search (FTS5) & Mode Filtering (Data vs Schema)
- Interactive Node/Edge Insertion
"""

import json
import math
import os
import sys
from typing import Dict, List, Optional, Set, Tuple

from PySide6.QtCore import (
    QEvent, QLineF, QPointF, QRectF, QSize, Qt, QTimer, Signal
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPolygonF
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QFormLayout, QFrame,
    QGestureEvent, QGraphicsItem, QGraphicsLineItem, QGraphicsScene,
    QGraphicsView, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QPinchGesture, QPushButton, QSlider, QSpinBox, QSplitter,
    QStyleFactory, QTableWidget, QTableWidgetItem, QTabWidget,
    QTextEdit, QVBoxLayout, QWidget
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
    "Dataset": QColor("#14B8A6"),       # Teal
    "Type": QColor("#EC4899"),          # Pink
    "NodeType": QColor("#D946EF"),      # Fuchsia
    "RelationType": QColor("#F43F5E"),  # Rose
    "DerivedRelation": QColor("#A855F7")# Purple-Pink
}
DEFAULT_NODE_COLOR = QColor("#6B7280")  # Neutral Grey


class NodeItem(QGraphicsItem):
    """Interactive Graphical Node with Physics and Energy Glow."""
    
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
        
        self.velocity = QPointF(0, 0)
        self.edges: List["EdgeItem"] = []
        
        self.setFlag(QGraphicsItem.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.ItemSendsGeometryChanges, True)
        self.setZValue(2)
        self.setToolTip(f"[{self.node_type}] {self.name} (ID: {self.node_id})")

    def boundingRect(self) -> QRectF:
        glow_margin = 15.0 if self.energy > 0 else 6.0
        r = self.radius + glow_margin
        return QRectF(-r, -r, 2 * r, 2 * r)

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

        # 2. Main Node Body
        base_color = TYPE_COLORS.get(self.node_type, DEFAULT_NODE_COLOR)
        if self.isSelected() or self.is_highlighted:
            pen = QPen(QColor("#FFFFFF"), 3.5, Qt.SolidLine)
        else:
            pen = QPen(QColor("#1F2937"), 1.8, Qt.SolidLine)

        painter.setPen(pen)
        painter.setBrush(QBrush(base_color))
        painter.drawEllipse(QPointF(0, 0), self.radius, self.radius)

        # 3. Label Text
        painter.setPen(QColor("#FFFFFF"))
        font = QFont("Sans-Serif", 9, QFont.Bold)
        painter.setFont(font)
        
        display_text = self.name if len(self.name) <= 16 else self.name[:14] + ".."
        text_rect = QRectF(-self.radius - 20, -self.radius, 2 * self.radius + 40, 2 * self.radius)
        painter.drawText(text_rect, Qt.AlignCenter | Qt.TextWordWrap, display_text)

        # If energy > 0, show score badge below
        if self.energy > 0:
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
    """Directed Arrow Edge between two NodeItems."""
    
    def __init__(self, source_node: NodeItem, target_node: NodeItem, relation: str, properties: dict, parent=None):
        super().__init__(parent)
        self.source_node = source_node
        self.target_node = target_node
        self.relation = relation
        self.properties = properties
        
        self.source_node.edges.append(self)
        self.target_node.edges.append(self)
        
        self.setZValue(1)
        self.setPen(QPen(QColor("#9CA3AF"), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        self.adjust()

    def adjust(self):
        if not self.source_node or not self.target_node:
            return
        line = QLineF(self.source_node.pos(), self.target_node.pos())
        length = line.length()
        if length == 0.0:
            return
        
        src_offset = (line.unitVector().dx() * self.source_node.radius, line.unitVector().dy() * self.source_node.radius)
        tgt_offset = (line.unitVector().dx() * self.target_node.radius, line.unitVector().dy() * self.target_node.radius)
        
        p1 = QPointF(self.source_node.pos().x() + src_offset[0], self.source_node.pos().y() + src_offset[1])
        p2 = QPointF(self.target_node.pos().x() - tgt_offset[0], self.target_node.pos().y() - tgt_offset[1])
        self.setLine(QLineF(p1, p2))

    def paint(self, painter: QPainter, option, widget=None):
        if not self.source_node or not self.target_node:
            return
        line = self.line()
        if line.length() == 0.0:
            return
        
        painter.setRenderHint(QPainter.Antialiasing)
        
        # 1. Draw Line
        pen = self.pen()
        painter.setPen(pen)
        painter.drawLine(line)

        # 2. Draw Arrow Head at Target
        arrow_size = 11.0
        angle = math.atan2(-line.dy(), line.dx())
        dest_p = line.p2()
        
        arrow_p1 = dest_p - QPointF(math.sin(angle + math.pi / 3) * arrow_size, math.cos(angle + math.pi / 3) * arrow_size)
        arrow_p2 = dest_p - QPointF(math.sin(angle + math.pi - math.pi / 3) * arrow_size, math.cos(angle + math.pi - math.pi / 3) * arrow_size)
        
        arrow_head = QPolygonF([dest_p, arrow_p1, arrow_p2])
        painter.setBrush(QBrush(pen.color()))
        painter.drawPolygon(arrow_head)

        # 3. Draw Relation Label at Center
        mid_point = (line.p1() + line.p2()) / 2
        painter.setPen(QColor("#D1D5DB"))
        font = QFont("Sans-Serif", 8)
        painter.setFont(font)
        
        label_rect = QRectF(mid_point.x() - 40, mid_point.y() - 10, 80, 20)
        painter.drawText(label_rect, Qt.AlignCenter, self.relation)


class GraphView(QGraphicsView):
    """Zoomable, Pannable Interactive Graph Canvas with Clamped Zoom Limits & 2-Finger Scrolling."""
    
    node_selected = Signal(object)
    
    MIN_ZOOM = 0.25  # Minimum zoom scale (prevents collapsing to a single pixel)
    MAX_ZOOM = 3.50  # Maximum zoom scale
    
    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setBackgroundBrush(QBrush(QColor("#111827"))) # Dark Slate
        
        # Enable Touchpad Pinch Gesture on Viewport
        self.viewport().grabGesture(Qt.PinchGesture)
        
        # Physics simulation timer
        self.physics_timer = QTimer(self)
        self.physics_timer.timeout.connect(self._step_physics)
        self.physics_steps = 0

    def apply_zoom(self, factor: float):
        """Applies zoom factor while strictly clamping within [MIN_ZOOM, MAX_ZOOM]."""
        current_zoom = self.transform().m11()
        new_zoom = current_zoom * factor
        
        if new_zoom < self.MIN_ZOOM:
            factor = self.MIN_ZOOM / current_zoom
        elif new_zoom > self.MAX_ZOOM:
            factor = self.MAX_ZOOM / current_zoom
            
        if abs(factor - 1.0) > 0.001:
            self.scale(factor, factor)

    def viewportEvent(self, event: QEvent) -> bool:
        # 1. Native Trackpad Pinch Gestures (Wayland / libinput)
        if event.type() == QEvent.NativeGesture:
            if event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                factor = 1.0 + event.value()
                self.apply_zoom(factor)
                return True
        # 2. Qt Gesture Event (Pinch Gesture)
        elif event.type() == QEvent.Gesture:
            gesture_event = event
            pinch = gesture_event.gesture(Qt.PinchGesture)
            if pinch:
                self.apply_zoom(pinch.scaleFactor())
                return True
        return super().viewportEvent(event)

    def wheelEvent(self, event):
        # If Ctrl is held -> Zoom
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            if delta != 0:
                factor = 1.12 if delta > 0 else 1.0 / 1.12
                self.apply_zoom(factor)
            event.accept()
        else:
            # 2-Finger Touchpad Scroll or Mouse Wheel -> Smooth Pan/Scroll in X and Y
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

    def mousePressEvent(self, event):
        item = self.itemAt(event.pos())
        if isinstance(item, NodeItem):
            self.node_selected.emit(item)
        elif event.button() == Qt.RightButton or event.button() == Qt.MiddleButton:
            self.setDragMode(QGraphicsView.ScrollHandDrag)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self.setDragMode(QGraphicsView.RubberBandDrag)
        super().mouseReleaseEvent(event)

    def start_physics(self, steps=100):
        self.physics_steps = steps
        if not self.physics_timer.isActive():
            self.physics_timer.start(16)

    def _step_physics(self):
        nodes = [i for i in self.scene().items() if isinstance(i, NodeItem)]
        if not nodes or self.physics_steps <= 0:
            self.physics_timer.stop()
            return

        self.physics_steps -= 1
        damping = 0.85
        repulsion = 4500.0
        spring_k = 0.005
        spring_len = 160.0
        center_gravity = 0.002

        # 1. Repulsion
        for i, n1 in enumerate(nodes):
            for n2 in nodes[i + 1:]:
                dx = n1.x() - n2.x()
                dy = n1.y() - n2.y()
                dist = math.sqrt(dx * dx + dy * dy) or 1.0
                if dist < 600:
                    force = repulsion / (dist * dist)
                    fx = (dx / dist) * force
                    fy = (dy / dist) * force
                    n1.velocity += QPointF(fx, fy)
                    n2.velocity -= QPointF(fx, fy)

        # 2. Springs
        edges = [i for i in self.scene().items() if isinstance(i, EdgeItem)]
        for e in edges:
            n1 = e.source_node
            n2 = e.target_node
            dx = n2.x() - n1.x()
            dy = n2.y() - n1.y()
            dist = math.sqrt(dx * dx + dy * dy) or 1.0
            force = (dist - spring_len) * spring_k
            fx = (dx / dist) * force
            fy = (dy / dist) * force
            n1.velocity += QPointF(fx, fy)
            n2.velocity -= QPointF(fx, fy)

        # 3. Center Gravity & Position Update
        for n in nodes:
            n.velocity += QPointF(-n.x() * center_gravity, -n.y() * center_gravity)
            n.velocity *= damping
            if not n.isSelected():
                n.setPos(n.pos() + n.velocity)


class GraphExplorerApp(QMainWindow):
    """Main Application Window."""
    
    def __init__(self, db_path: str = "graph.db"):
        super().__init__()
        self.db_path = db_path
        self.engine = GraphEngine(db_path)
        
        self.setWindowTitle("Graph Node Explorer - SQLite Property Graph")
        self.resize(1300, 850)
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
            QTableWidget { background-color: #1F2937; gridline-color: #374151; border: 1px solid #374151; }
            QHeaderView::section { background-color: #111827; color: #9CA3AF; padding: 4px; border: 1px solid #374151; }
            QGroupBox { border: 1px solid #374151; border-radius: 6px; margin-top: 12px; padding-top: 10px; font-weight: bold; }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #60A5FA; }
        """)
        
        self.node_items_map: Dict[str, NodeItem] = {}
        self._init_ui()
        self.load_graph_data(mode="all")

    def _init_ui(self):
        main_widget = QWidget()
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(10, 10, 10, 10)
        
        # 1. Top Control Bar
        toolbar = QHBoxLayout()
        
        # Mode Selector
        toolbar.addWidget(QLabel("View Mode:"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["All Nodes", "Data Entities Only", "Schema / Metamodel Only"])
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        toolbar.addWidget(self.mode_combo)
        
        toolbar.addSpacing(15)
        
        # FTS Search Box
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search graph (FTS5 keyword: e.g. Serena, Practice, Coach)...")
        self.search_input.returnPressed.connect(self._on_search)
        toolbar.addWidget(self.search_input)
        
        search_btn = QPushButton("Search")
        search_btn.clicked.connect(self._on_search)
        toolbar.addWidget(search_btn)
        
        toolbar.addSpacing(15)
        
        # Zoom +/- and Layout Controls
        zoom_in_btn = QPushButton("🔍 +")
        zoom_in_btn.setObjectName("secondaryBtn")
        zoom_in_btn.setToolTip("Zoom In (or pinch / Ctrl+scroll)")
        zoom_in_btn.clicked.connect(lambda: self.view.apply_zoom(1.2))
        toolbar.addWidget(zoom_in_btn)
        
        zoom_out_btn = QPushButton("🔍 -")
        zoom_out_btn.setObjectName("secondaryBtn")
        zoom_out_btn.setToolTip("Zoom Out (or pinch / Ctrl+scroll)")
        zoom_out_btn.clicked.connect(lambda: self.view.apply_zoom(1.0 / 1.2))
        toolbar.addWidget(zoom_out_btn)
        
        reset_view_btn = QPushButton("Fit In View")
        reset_view_btn.setObjectName("secondaryBtn")
        reset_view_btn.clicked.connect(self._fit_in_view)
        toolbar.addWidget(reset_view_btn)
        
        relayout_btn = QPushButton("Re-Layout Physics")
        relayout_btn.setObjectName("secondaryBtn")
        relayout_btn.clicked.connect(lambda: self.view.start_physics(120))
        toolbar.addWidget(relayout_btn)
        
        main_layout.addLayout(toolbar)
        
        # 2. Central Splitter
        splitter = QSplitter(Qt.Horizontal)
        
        self.scene = QGraphicsScene(self)
        self.scene.setSceneRect(-2000, -2000, 4000, 4000)
        self.view = GraphView(self.scene)
        self.view.node_selected.connect(self._on_node_selected)
        splitter.addWidget(self.view)
        
        # Right Panel Tabs
        right_panel = QTabWidget()
        right_panel.setMinimumWidth(380)
        
        self.tab_inspector = self._build_inspector_tab()
        right_panel.addTab(self.tab_inspector, "Inspector")
        
        self.tab_activation = self._build_activation_tab()
        right_panel.addTab(self.tab_activation, "Spreading Activation")
        
        self.tab_cypher = self._build_cypher_tab()
        right_panel.addTab(self.tab_cypher, "Cypher Macros")
        
        self.tab_add = self._build_add_data_tab()
        right_panel.addTab(self.tab_add, "Add Entity / Edge")
        
        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        
        main_layout.addWidget(splitter)
        self.setCentralWidget(main_widget)

    def _build_inspector_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        
        self.lbl_node_title = QLabel("Select a node to inspect")
        self.lbl_node_title.setFont(QFont("Sans-Serif", 13, QFont.Bold))
        self.lbl_node_title.setStyleSheet("color: #60A5FA;")
        layout.addWidget(self.lbl_node_title)
        
        self.lbl_node_meta = QLabel("ID: - | Type: -")
        self.lbl_node_meta.setStyleSheet("color: #9CA3AF;")
        layout.addWidget(self.lbl_node_meta)
        
        group_props = QGroupBox("Node Properties")
        box_props = QVBoxLayout(group_props)
        self.txt_properties = QTextEdit()
        self.txt_properties.setReadOnly(True)
        box_props.addWidget(self.txt_properties)
        layout.addWidget(group_props)
        
        group_edges = QGroupBox("Connected Neighbors")
        box_edges = QVBoxLayout(group_edges)
        self.list_neighbors = QListWidget()
        self.list_neighbors.itemDoubleClicked.connect(self._on_neighbor_double_clicked)
        box_edges.addWidget(self.list_neighbors)
        layout.addWidget(group_edges)
        
        return widget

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
        self.table_activation.setHorizontalHeaderLabels(["Node", "Type", "Score"])
        self.table_activation.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        layout.addWidget(self.table_activation)
        
        return widget

    def _build_cypher_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        
        layout.addWidget(QLabel("Type a Cypher query using virtual edges (e.g. :daughter_of, :coach_of):"))
        self.txt_cypher_input = QTextEdit()
        self.txt_cypher_input.setMaximumHeight(90)
        self.txt_cypher_input.setText("MATCH (s)-[:daughter_of]->(p)\nWHERE p.name = 'Jeff'\nRETURN s.name")
        layout.addWidget(self.txt_cypher_input)
        
        btn_expand = QPushButton("Expand Cypher Macros")
        btn_expand.clicked.connect(self._on_expand_cypher)
        layout.addWidget(btn_expand)
        
        layout.addWidget(QLabel("Expanded Concrete Base Cypher:"))
        self.txt_cypher_output = QTextEdit()
        self.txt_cypher_output.setReadOnly(True)
        self.txt_cypher_output.setMaximumHeight(110)
        layout.addWidget(self.txt_cypher_output)
        
        group_macros = QGroupBox("Active DerivedRelation Macros")
        box_m = QVBoxLayout(group_macros)
        self.list_macros = QListWidget()
        box_m.addWidget(self.list_macros)
        layout.addWidget(group_macros)
        
        self._refresh_macros_list()
        return widget

    def _build_add_data_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        
        group_node = QGroupBox("Create Node")
        f1 = QFormLayout(group_node)
        self.in_node_id = QLineEdit()
        self.in_node_id.setPlaceholderText("e.g. person_alex")
        f1.addRow("ID:", self.in_node_id)
        
        self.in_node_type = QComboBox()
        self.in_node_type.addItems(["Person", "Organization", "Place", "Event", "Document", "Concept", "ChatSession", "NodeType", "RelationType"])
        f1.addRow("Type:", self.in_node_type)
        
        self.in_node_name = QLineEdit()
        self.in_node_name.setPlaceholderText("e.g. Alex Smith")
        f1.addRow("Name:", self.in_node_name)
        
        self.in_node_props = QLineEdit()
        self.in_node_props.setPlaceholderText('{"birthday": "2014-06-10"}')
        f1.addRow("Properties (JSON):", self.in_node_props)
        
        btn_add_node = QPushButton("Insert Node")
        btn_add_node.clicked.connect(self._on_insert_node)
        f1.addRow(btn_add_node)
        layout.addWidget(group_node)
        
        group_edge = QGroupBox("Create Edge")
        f2 = QFormLayout(group_edge)
        self.in_edge_src = QLineEdit()
        self.in_edge_src.setPlaceholderText("Source Node ID")
        f2.addRow("Source ID:", self.in_edge_src)
        
        self.in_edge_rel = QComboBox()
        self.in_edge_rel.addItems(["member_of", "child_of", "located_at", "occurs_at", "manages", "references", "contains", "instance_of", "allowed_relation"])
        f2.addRow("Relation:", self.in_edge_rel)
        
        self.in_edge_tgt = QLineEdit()
        self.in_edge_tgt.setPlaceholderText("Target Node ID")
        f2.addRow("Target ID:", self.in_edge_tgt)
        
        btn_add_edge = QPushButton("Insert Edge")
        btn_add_edge.clicked.connect(self._on_insert_edge)
        f2.addRow(btn_add_edge)
        layout.addWidget(group_edge)
        
        layout.addStretch()
        return widget

    def load_graph_data(self, mode="all"):
        self.scene.clear()
        self.node_items_map.clear()
        self.list_anchor_select.clear()
        
        if mode == "schema":
            sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation');"
        elif mode == "data":
            sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation');"
        else:
            sql_nodes = "SELECT id, type, name, properties FROM nodes;"
            
        node_rows = self.engine.conn.execute(sql_nodes).fetchall()
        total = len(node_rows)
        if total == 0:
            return
            
        radius_circle = max(250, total * 25)
        for i, r in enumerate(node_rows):
            angle = (2 * math.pi * i) / total
            x = math.cos(angle) * radius_circle
            y = math.sin(angle) * radius_circle
            
            node_item = NodeItem(
                node_id=r["id"],
                node_type=r["type"],
                name=r["name"],
                properties=json.loads(r["properties"] or "{}")
            )
            node_item.setPos(x, y)
            self.scene.addItem(node_item)
            self.node_items_map[r["id"]] = node_item
            
            item_widget = QListWidgetItem(f"[{r['type']}] {r['name']} ({r['id']})")
            item_widget.setData(Qt.UserRole, r["id"])
            self.list_anchor_select.addItem(item_widget)

        # Load Edges
        edge_rows = self.engine.conn.execute("SELECT source_id, target_id, relation, properties FROM edges;").fetchall()
        for r in edge_rows:
            src = self.node_items_map.get(r["source_id"])
            tgt = self.node_items_map.get(r["target_id"])
            if src and tgt:
                edge_item = EdgeItem(
                    source_node=src,
                    target_node=tgt,
                    relation=r["relation"],
                    properties=json.loads(r["properties"] or "{}")
                )
                self.scene.addItem(edge_item)

        self.view.start_physics(150)
        QTimer.singleShot(250, self._fit_in_view)

    def _on_mode_changed(self, index):
        modes = ["all", "data", "schema"]
        self.load_graph_data(mode=modes[index])

    def _on_node_selected(self, node_item: NodeItem):
        self.lbl_node_title.setText(node_item.name)
        self.lbl_node_meta.setText(f"ID: {node_item.node_id} | Type: {node_item.node_type}")
        
        formatted_json = json.dumps(node_item.properties, indent=2)
        self.txt_properties.setText(formatted_json)
        
        self.list_neighbors.clear()
        for edge in node_item.edges:
            if edge.source_node == node_item:
                text = f"──[:{edge.relation}]──► [{edge.target_node.node_type}] {edge.target_node.name}"
                target_id = edge.target_node.node_id
            else:
                text = f"◄──[:{edge.relation}]── [{edge.source_node.node_type}] {edge.source_node.name}"
                target_id = edge.source_node.node_id
                
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, target_id)
            self.list_neighbors.addItem(item)

    def _on_neighbor_double_clicked(self, item: QListWidgetItem):
        target_id = item.data(Qt.UserRole)
        node = self.node_items_map.get(target_id)
        if node:
            self.scene.clearSelection()
            node.setSelected(True)
            self._on_node_selected(node)
            self.view.centerOn(node)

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
            self.table_activation.setItem(row_idx, 0, QTableWidgetItem(h["name"]))
            self.table_activation.setItem(row_idx, 1, QTableWidgetItem(h["type"]))
            self.table_activation.setItem(row_idx, 2, QTableWidgetItem(str(h["relevance_score"])))
            
            node_item = self.node_items_map.get(h["id"])
            if node_item:
                node_item.set_energy(h["relevance_score"])

    def _clear_activation_glow(self):
        for node in self.node_items_map.values():
            node.set_energy(0.0)
        self.table_activation.setRowCount(0)

    def _on_expand_cypher(self):
        query = self.txt_cypher_input.toPlainText().strip()
        expanded = self.engine.expand_cypher_macros(query)
        self.txt_cypher_output.setText(expanded)

    def _refresh_macros_list(self):
        self.list_macros.clear()
        self.engine.refresh_macro_cache()
        for name, m in self.engine._macro_cache.items():
            self.list_macros.addItem(f":{name}  -->  {m['expansion']}")

    def _on_insert_node(self):
        nid = self.in_node_id.text().strip()
        ntype = self.in_node_type.currentText()
        name = self.in_node_name.text().strip()
        props_str = self.in_node_props.text().strip() or "{}"
        
        if not nid or not name:
            QMessageBox.warning(self, "Input Error", "Node ID and Name are required.")
            return
        try:
            props = json.loads(props_str)
        except Exception:
            QMessageBox.warning(self, "JSON Error", "Properties must be valid JSON.")
            return
            
        self.engine.upsert_node(nid, ntype, name, props)
        self.engine.conn.commit()
        self.load_graph_data(mode="all")
        QMessageBox.information(self, "Success", f"Node '{name}' inserted.")

    def _on_insert_edge(self):
        src = self.in_edge_src.text().strip()
        rel = self.in_edge_rel.currentText()
        tgt = self.in_edge_tgt.text().strip()
        
        if not src or not tgt:
            QMessageBox.warning(self, "Input Error", "Source ID and Target ID are required.")
            return
            
        self.engine.upsert_edge(src, tgt, rel)
        self.engine.conn.commit()
        self.load_graph_data(mode="all")
        QMessageBox.information(self, "Success", f"Edge {src} -[{rel}]-> {tgt} inserted.")

    def _fit_in_view(self):
        items_rect = self.scene.itemsBoundingRect()
        if not items_rect.isEmpty():
            self.view.fitInView(items_rect.adjusted(-50, -50, 50, 50), Qt.KeepAspectRatio)


def main():
    db_file = sys.argv[1] if len(sys.argv) > 1 else "graph.db"
    app = QApplication(sys.argv)
    app.setStyle(QStyleFactory.create("Fusion"))
    
    window = GraphExplorerApp(db_file)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
