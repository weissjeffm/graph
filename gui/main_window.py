"""
Main Application Window for Graph Node Explorer & Editor.
Coordinates toolbar controls, stream filtering, canvas viewports, and dock mixins.
"""

import collections
import json
import math
import os
import sys
from typing import Dict, List, Optional, Set

from PySide6.QtCore import QEvent, QFileSystemWatcher, QPointF, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGraphicsScene,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStyleFactory,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from graph_engine import GraphEngine

from .constants import DEFAULT_DB
from .cypher_studio import CypherStudioMixin
from .dialogs import DialogsMixin
from .inspector import InspectorMixin
from .items import EdgeItem, NodeItem
from .spreading import SpreadingActivationMixin
from .topology import TopologyMixin
from .view import GraphView


class GraphExplorerApp(
    QMainWindow, InspectorMixin, CypherStudioMixin, SpreadingActivationMixin, DialogsMixin, TopologyMixin
):
    """Main Application Window with Interactive Graph Editing."""

    MAX_CANVAS_NODES = 2500

    def __init__(self, db_path: Optional[str] = None, default_stream: Optional[str] = None):
        super().__init__()
        self.db_path = db_path or DEFAULT_DB
        self.engine = GraphEngine(self.db_path)
        self.default_stream = default_stream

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
        self._init_db_change_watcher()
        self.load_graph_data(mode="data")

    def _populate_stream_combo(self, default_stream: Optional[str] = None):
        """Populates the stream dropdown dynamically by reading SchemaStream nodes from the graph."""
        combo = getattr(self, "stream_combo", None) or getattr(self, "domain_combo", None)
        if not combo:
            return

        combo.blockSignals(True)
        combo.clear()

        # Option 0: All Streams (Global Overview)
        combo.addItem("🌐 All Streams (Overview)", None)

        streams = self.engine.get_schema_streams()
        target_stream = default_stream if default_stream is not None else getattr(self, "default_stream", None)
        selected_idx = 0

        filtered_streams = [s for s in streams if s["id"].startswith("stream_schema_")]
        for idx, s in enumerate(filtered_streams, start=1):
            stream_id = s["id"]
            icon = s.get("icon") or "📦"
            name = s.get("name") or stream_id

            # Shorten very long schema stream names for clean toolbar display
            display_name = name.removesuffix(" Schema").removesuffix(" Ontology Schema")
            label = f"{icon} {display_name}"
            combo.addItem(label, stream_id)

            if target_stream:
                if (
                    target_stream == stream_id
                    or target_stream.lower() in name.lower()
                    or target_stream.lower() in stream_id.lower()
                ):
                    selected_idx = idx
                elif target_stream == "first" and selected_idx == 0:
                    selected_idx = idx

        combo.setCurrentIndex(selected_idx)
        combo.blockSignals(False)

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

        self.lbl_stream = QLabel("Stream:")
        self.lbl_domain = self.lbl_stream
        row1.addWidget(self.lbl_stream)
        self.stream_combo = QComboBox()
        self.domain_combo = self.stream_combo
        self.stream_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.stream_combo.setMinimumContentsLength(14)
        self._populate_stream_combo()
        self.stream_combo.currentIndexChanged.connect(self._on_stream_changed)
        row1.addWidget(self.stream_combo)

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

        refresh_btn = QPushButton("🔄 Refresh")
        refresh_btn.setObjectName("secondaryBtn")
        refresh_btn.setToolTip("Reload graph, schemas, and queries from database (F5 / Ctrl+R)")
        refresh_btn.clicked.connect(lambda: self.refresh_from_db(force_reload=True))
        row1.addWidget(refresh_btn)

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
        self.chk_show_primitives.setToolTip(
            "In Schema View, toggle visibility of primitive types (String, Integer, Float, DateTime)"
        )
        self.chk_show_primitives.toggled.connect(self._on_toggle_show_primitives)
        self.chk_show_primitives.setVisible(False)
        row2.addWidget(self.chk_show_primitives)

        row2.addSpacing(6)

        self.chk_auto_collapse = QCheckBox("Auto-Collapse")
        self.chk_auto_collapse.setStyleSheet("color: #D1D5DB; font-size: 11px;")
        self.chk_auto_collapse.setChecked(True)
        self.chk_auto_collapse.setToolTip(
            "Automatically collapse dense hub nodes (> N neighbors) into a single cluster node"
        )
        self.chk_auto_collapse.toggled.connect(lambda: self.load_graph_data(mode=self._current_mode()))
        row2.addWidget(self.chk_auto_collapse)

        lbl_thresh = QLabel(">")
        lbl_thresh.setStyleSheet("color: #9CA3AF; font-size: 11px; font-weight: bold;")
        row2.addWidget(lbl_thresh)

        self.spin_collapse_thresh = QSpinBox()
        self.spin_collapse_thresh.setRange(2, 500)
        self.spin_collapse_thresh.setValue(10)
        self.spin_collapse_thresh.setToolTip(
            "Hub neighbor threshold: nodes with more than N neighbors will be collapsed"
        )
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

        row2.addSpacing(8)

        lbl_max_nodes = QLabel("Max Nodes:")
        lbl_max_nodes.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        row2.addWidget(lbl_max_nodes)

        self.spin_max_nodes = QSpinBox()
        self.spin_max_nodes.setRange(100, 10000)
        self.spin_max_nodes.setValue(2500)
        self.spin_max_nodes.setSingleStep(500)
        self.spin_max_nodes.setToolTip("Maximum nodes to load into memory for canvas layout")
        self.spin_max_nodes.setFixedWidth(65)
        self.spin_max_nodes.valueChanged.connect(lambda: self.load_graph_data(mode=self._current_mode()))
        row2.addWidget(self.spin_max_nodes)

        row2.addSpacing(8)

        lbl_boundary = QLabel("Boundary:")
        lbl_boundary.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        row2.addWidget(lbl_boundary)

        self.combo_boundary = QComboBox()
        self.combo_boundary.setStyleSheet("font-size: 11px;")
        self.combo_boundary.addItem("📦 Collapsed", "collapsed")
        self.combo_boundary.addItem("👁️ Visible", "visible")
        self.combo_boundary.addItem("🚫 Hidden", "hidden")
        self.combo_boundary.setToolTip(
            "Boundary nodes connected across schema streams or filters:\n"
            "• Collapsed: badge external nodes (+N external) into the hub node for 1-click on-demand expansion\n"
            "• Visible: show connected external boundary nodes directly with dashed sky-blue outlines\n"
            "• Hidden: hide external boundary nodes completely"
        )
        self.combo_boundary.currentIndexChanged.connect(lambda: self.load_graph_data(mode=self._current_mode()))
        row2.addWidget(self.combo_boundary)

        row2.addSpacing(6)
        btn_audit = QPushButton("🛡️ Audit Schema")
        btn_audit.setObjectName("secondaryBtn")
        btn_audit.setToolTip("Audit graph for schema conformance (unrecognized types, undeclared properties, disallowed edges)")
        btn_audit.clicked.connect(self._run_schema_conformance_audit)
        row2.addWidget(btn_audit)

        row2.addStretch()
        toolbar_container.addLayout(row2)

        main_layout.addLayout(toolbar_container)

        # 2. Central Splitter
        splitter = QSplitter(Qt.Horizontal)

        self.scene = QGraphicsScene(self)
        self.scene.setItemIndexMethod(QGraphicsScene.ItemIndexMethod.NoIndex)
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
        self.right_panel.setMinimumWidth(380)

        splitter.addWidget(self.right_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([850, 450])

        main_layout.addWidget(splitter)
        self.setCentralWidget(main_widget)

        # 3. Dedicated Bottom Status Bar
        status_bar = self.statusBar()
        status_bar.setStyleSheet(
            "QStatusBar { background-color: #0F172A; color: #94A3B8; border-top: 1px solid #1F2937; font-size: 11px; }"
        )
        self.lbl_canvas_status = QLabel("Ready")
        self.lbl_canvas_status.setStyleSheet("color: #9CA3AF; font-size: 11px; padding: 2px 8px;")
        self.lbl_canvas_status.setMinimumWidth(50)
        self.lbl_canvas_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        status_bar.addWidget(self.lbl_canvas_status, 1)

        # 4. Global Shortcuts for Refreshing Database State
        self._shortcut_f5 = QShortcut(QKeySequence("F5"), self)
        self._shortcut_f5.activated.connect(lambda: self.refresh_from_db(force_reload=True))
        self._shortcut_ctrl_r = QShortcut(QKeySequence("Ctrl+R"), self)
        self._shortcut_ctrl_r.activated.connect(lambda: self.refresh_from_db(force_reload=True))

    def _init_db_change_watcher(self):
        """Initializes automatic SQLite database change detection and filesystem monitoring."""
        # 1. Initialize data_version baseline
        self._last_data_version: Optional[int] = None
        try:
            row = self.engine.conn.execute("PRAGMA data_version;").fetchone()
            if row:
                self._last_data_version = row[0]
        except Exception:
            pass

        # 2. Debounce timer for refreshing (consolidates rapid updates)
        self._debounce_refresh_timer = QTimer(self)
        self._debounce_refresh_timer.setSingleShot(True)
        self._debounce_refresh_timer.timeout.connect(lambda: self.refresh_from_db(force_reload=False))

        # 3. Periodic polling timer for PRAGMA data_version (every 1000ms)
        self._db_poll_timer = QTimer(self)
        self._db_poll_timer.setInterval(1000)
        self._db_poll_timer.timeout.connect(self._check_db_data_version)
        self._db_poll_timer.start()

        # 4. QFileSystemWatcher on database file & WAL file
        self._fs_watcher = QFileSystemWatcher(self)
        if self.db_path and os.path.exists(self.db_path):
            abs_db = os.path.abspath(self.db_path)
            self._fs_watcher.addPath(abs_db)
            abs_wal = abs_db + "-wal"
            if os.path.exists(abs_wal):
                self._fs_watcher.addPath(abs_wal)
            self._fs_watcher.fileChanged.connect(self._on_db_file_changed)

    def _check_db_data_version(self):
        """Polls SQLite's internal PRAGMA data_version to detect commits from other processes."""
        try:
            row = self.engine.conn.execute("PRAGMA data_version;").fetchone()
            if not row:
                return
            current_version = row[0]
            if self._last_data_version is None:
                self._last_data_version = current_version
            elif current_version != self._last_data_version:
                self._last_data_version = current_version
                self._debounce_refresh_timer.start(250)
        except Exception:
            pass

    def _on_db_file_changed(self, path: str):
        """Handles filesystem notification when the database file is touched or modified."""
        if os.path.exists(path) and path not in self._fs_watcher.files():
            self._fs_watcher.addPath(path)
        self._check_db_data_version()

    def changeEvent(self, event):
        """Checks for database updates when application window gains focus."""
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self._check_db_data_version()
        super().changeEvent(event)

    def closeEvent(self, event):
        """Cleans up background timers, watchers, and database connections on window close."""
        if hasattr(self, "_db_poll_timer") and self._db_poll_timer.isActive():
            self._db_poll_timer.stop()
        if hasattr(self, "_debounce_refresh_timer") and self._debounce_refresh_timer.isActive():
            self._debounce_refresh_timer.stop()
        if hasattr(self, "view") and hasattr(self.view, "physics_timer") and self.view.physics_timer.isActive():
            self.view.physics_timer.stop()
        if hasattr(self, "engine") and hasattr(self.engine, "conn") and self.engine.conn:
            self.engine.close()
        super().closeEvent(event)

    def _refresh_inspector_types(self):
        """Refreshes the node type selector in the Inspector dock."""
        if hasattr(self, "edit_node_type") and self.edit_node_type:
            curr = self.edit_node_type.currentText()
            self.edit_node_type.blockSignals(True)
            self.edit_node_type.clear()
            self.edit_node_type.addItems(self.engine.get_schema_vocabulary()["node_types"])
            idx = self.edit_node_type.findText(curr)
            if idx >= 0:
                self.edit_node_type.setCurrentIndex(idx)
            self.edit_node_type.blockSignals(False)

    def refresh_from_db(self, force_reload: bool = False):
        """Refreshes schema vocabulary, macros, stream dropdown, and canvas data from SQLite."""
        try:
            row = self.engine.conn.execute("PRAGMA data_version;").fetchone()
            if row:
                self._last_data_version = row[0]
        except Exception:
            pass

        # Invalidate and reload engine relation, macro, and format caches
        self.engine.refresh_relation_cache()
        self.engine.refresh_macro_cache()
        self.engine.refresh_format_cache()

        # Repopulate schema streams dropdown (preserving current selection)
        current_stream = None
        combo = getattr(self, "stream_combo", None) or getattr(self, "domain_combo", None)
        if combo:
            current_stream = combo.currentData()
        self._populate_stream_combo(default_stream=current_stream)

        # Reload graph canvas data
        self.load_graph_data(mode=self._current_mode())

        # Refresh Cypher Studio if active/initialized
        if hasattr(self, "combo_query_stream") and self.combo_query_stream:
            self._populate_schema_queries()

        # Refresh Inspector node types
        self._refresh_inspector_types()

        # Temporary visual feedback in status bar
        if hasattr(self, "lbl_canvas_status") and self.lbl_canvas_status:
            cur_txt = self.lbl_canvas_status.text()
            if "• 🔄" not in cur_txt:
                self.lbl_canvas_status.setText(f"{cur_txt}  •  🔄 Refreshed from DB")

    def _on_relayout_clicked(self):
        for item in self.scene.items():
            if isinstance(item, NodeItem):
                item.is_pinned = False
                item._update_tooltip()
                # Radial impulse to break symmetry and collinear deadlocks
                angle = (hash(item.node_id) % 360) * (math.pi / 180.0)
                item.velocity = QPointF(math.cos(angle) * 14.0, math.sin(angle) * 14.0)
        self.view.start_physics(420)

    def _on_toggle_show_ids(self, checked: bool):
        NodeItem.show_node_ids = checked
        self.scene.update()

    def _on_toggle_show_primitives(self, checked: bool):
        if self._current_mode() == "schema":
            self.load_graph_data(mode="schema")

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
        stream_lbl = ""
        combo = getattr(self, "stream_combo", None) or getattr(self, "domain_combo", None)
        if combo and self.current_view_mode in ("data", "schema", "all"):
            cur_stream = combo.currentText()
            if "All" not in cur_stream:
                stream_lbl = f" [{cur_stream}]"

        max_limit = self.spin_max_nodes.value() if hasattr(self, "spin_max_nodes") else self.MAX_CANVAS_NODES
        if self.current_view_mode == "subgraph":
            self.lbl_canvas_status.setText(f"🌐 Subgraph: {len(self.node_items_map)} nodes")
            self.lbl_canvas_status.setStyleSheet("color: #34D399; font-size: 11px; font-weight: bold;")
        elif self.collapsed_clusters:
            total_in_mem = len(self.all_node_rows)
            num_collapsed = len(self.collapsed_clusters)
            total_hidden = sum(len(cids) for cids in self.collapsed_clusters.values())
            self.lbl_canvas_status.setText(
                f"Showing {len(self.node_items_map)} nodes{stream_lbl} ({total_in_mem} in memory, {total_hidden} hidden in {num_collapsed} hub cluster(s)). Double-click to expand 10."
            )
            self.lbl_canvas_status.setStyleSheet("color: #FBBF24; font-size: 11px; font-weight: bold;")
        elif getattr(self, "_display_capped", False):
            self.lbl_canvas_status.setText(
                f"⚠️ Display capped at {max_limit} nodes{stream_lbl} to prevent UI lag. Use Cypher Studio for targeted subgraphs."
            )
            self.lbl_canvas_status.setStyleSheet("color: #F59E0B; font-size: 11px; font-weight: bold;")
        else:
            self.lbl_canvas_status.setText(f"Showing {len(self.node_items_map)} nodes{stream_lbl}")
            self.lbl_canvas_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")

    def load_graph_data(self, mode="data", node_ids=None, edge_ids=None):
        if hasattr(self, "view") and hasattr(self.view, "physics_timer"):
            self.view.physics_timer.stop()
        self.selected_node_item = None
        self.selected_edge_item = None
        if hasattr(self, "_on_node_selected"):
            self._on_node_selected(None)
        self.scene.clearSelection()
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

        stream_id = None
        combo = getattr(self, "stream_combo", None) or getattr(self, "domain_combo", None)
        if combo:
            stream_id = combo.currentData()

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
            if stream_id:
                sql_nodes = """
                    SELECT id, type, name, properties FROM nodes
                    WHERE id = ?
                       OR (
                           (
                               id IN (
                                   SELECT target_id FROM edges
                                   WHERE source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_function', 'depends_on')
                               )
                               OR id IN (
                                   SELECT target_id FROM edges
                                   WHERE source_id IN (
                                       SELECT target_id FROM edges WHERE source_id = ? AND relation = 'defines_type'
                                   ) AND relation = 'has_field'
                               )
                           )
                           AND (? OR (json_extract(properties, '$.primitive') IS NULL OR json_extract(properties, '$.primitive') = 0))
                       );
                """
                node_rows = self.engine.conn.execute(
                    sql_nodes, (stream_id, stream_id, stream_id, 1 if show_prim else 0)
                ).fetchall()
            else:
                if show_prim:
                    sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type IN ('NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'Type', 'SchemaStream', 'DataStream', 'NamedQuery', 'PathSummary', 'QueryFunction');"
                else:
                    sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type IN ('NodeType', 'RelationType', 'DerivedRelation', 'Type', 'SchemaStream', 'DataStream', 'NamedQuery', 'PathSummary', 'QueryFunction') OR (type = 'ValueType' AND (json_extract(properties, '$.primitive') IS NULL OR json_extract(properties, '$.primitive') = 0));"
                node_rows = self.engine.conn.execute(sql_nodes).fetchall()
        elif mode == "data":
            show_msgs = getattr(self, "chk_show_messages", None) is not None and self.chk_show_messages.isChecked()
            if stream_id:
                core_types = self.engine.get_stream_node_types(stream_id)
                if core_types:
                    placeholders = ",".join("?" for _ in core_types)
                    sql_nodes = f"""
                        SELECT id, type, name, properties FROM nodes
                        WHERE type IN ({placeholders})
                          AND type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'SchemaStream', 'DataStream', 'NamedQuery', 'PathSummary', 'QueryFunction')
                          AND (? OR type != 'Message');
                    """
                    node_rows = self.engine.conn.execute(sql_nodes, core_types + [1 if show_msgs else 0]).fetchall()
                else:
                    node_rows = []
            else:
                # "🌐 All Streams (Overview)"
                if show_msgs:
                    sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'SchemaStream', 'DataStream', 'NamedQuery', 'PathSummary', 'QueryFunction');"
                else:
                    sql_nodes = "SELECT id, type, name, properties FROM nodes WHERE type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'SchemaStream', 'DataStream', 'Message', 'NamedQuery', 'PathSummary', 'QueryFunction');"
                node_rows = self.engine.conn.execute(sql_nodes).fetchall()
        else:  # "all"
            if stream_id:
                core_types = self.engine.get_stream_node_types(stream_id)
                if core_types:
                    placeholders = ",".join("?" for _ in core_types)
                    sql_nodes = f"""
                        SELECT id, type, name, properties FROM nodes
                        WHERE type IN ({placeholders}) OR id = ?;
                    """
                    node_rows = self.engine.conn.execute(sql_nodes, core_types + [stream_id]).fetchall()
                else:
                    node_rows = self.engine.conn.execute(
                        "SELECT id, type, name, properties FROM nodes WHERE id = ?;", (stream_id,)
                    ).fetchall()
            else:
                node_rows = self.engine.conn.execute("SELECT id, type, name, properties FROM nodes;").fetchall()

        # Boundary Nodes & Cross-Stream Edge Handling
        self.boundary_node_ids = set()
        self.boundary_clusters = collections.defaultdict(set)
        boundary_mode = self.combo_boundary.currentData() if hasattr(self, "combo_boundary") else "collapsed"

        b_nodes_dict = {}
        if stream_id and boundary_mode != "hidden" and node_rows:
            if mode == "schema":
                sql_b = """
                    WITH stream_types AS (
                        SELECT target_id AS id FROM edges WHERE source_id = ? AND relation IN ('defines_type', 'defines_relation', 'defines_function')
                    ),
                    core AS (
                        SELECT id FROM stream_types
                        UNION
                        SELECT ? AS id
                        UNION
                        SELECT target_id AS id FROM edges WHERE source_id IN (SELECT id FROM stream_types) AND relation = 'has_field'
                    )
                    SELECT DISTINCT
                        e.id as edge_id, e.source_id, e.target_id, e.relation, e.properties as edge_props,
                        n.id as node_id, n.type as node_type, n.name as node_name, n.properties as node_props
                    FROM edges e
                    JOIN nodes n ON (n.id = CASE WHEN e.source_id IN (SELECT id FROM stream_types) THEN e.target_id ELSE e.source_id END)
                    WHERE (e.source_id IN (SELECT id FROM stream_types) OR e.target_id IN (SELECT id FROM stream_types))
                      AND n.id NOT IN (SELECT id FROM core)
                      AND n.type IN ('NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'Type', 'QueryFunction')
                      AND (? OR (json_extract(n.properties, '$.primitive') IS NULL OR json_extract(n.properties, '$.primitive') = 0));
                """
                b_rows = self.engine.conn.execute(sql_b, (stream_id, stream_id, 1 if show_prim else 0)).fetchall()
                for br in b_rows:
                    bid = br["node_id"]
                    self.boundary_node_ids.add(bid)
                    b_nodes_dict[bid] = {
                        "id": bid,
                        "type": br["node_type"],
                        "name": br["node_name"],
                        "properties": br["node_props"],
                    }
                    hub_id = br["source_id"] if br["target_id"] == bid else br["target_id"]
                    self.boundary_clusters[hub_id].add(bid)

            elif mode == "data" and core_types:
                core_ph = ",".join("?" for _ in core_types)
                sql_b = f"""
                    WITH core AS (
                        SELECT id FROM nodes WHERE type IN ({core_ph})
                    )
                    SELECT DISTINCT
                        e.id as edge_id, e.source_id, e.target_id, e.relation, e.properties as edge_props,
                        n.id as node_id, n.type as node_type, n.name as node_name, n.properties as node_props
                    FROM edges e
                    JOIN nodes n ON (n.id = CASE WHEN e.source_id IN (SELECT id FROM core) THEN e.target_id ELSE e.source_id END)
                    WHERE (e.source_id IN (SELECT id FROM core) OR e.target_id IN (SELECT id FROM core))
                      AND n.id NOT IN (SELECT id FROM core)
                      AND n.type NOT IN ('Type', 'NodeType', 'RelationType', 'DerivedRelation', 'ValueType', 'SchemaStream', 'NamedQuery', 'PathSummary', 'QueryFunction')
                      AND (? OR n.type != 'Message');
                """
                b_rows = self.engine.conn.execute(sql_b, core_types + [1 if show_msgs else 0]).fetchall()
                for br in b_rows:
                    bid = br["node_id"]
                    self.boundary_node_ids.add(bid)
                    b_nodes_dict[bid] = {
                        "id": bid,
                        "type": br["node_type"],
                        "name": br["node_name"],
                        "properties": br["node_props"],
                    }
                    hub_id = br["source_id"] if br["target_id"] == bid else br["target_id"]
                    self.boundary_clusters[hub_id].add(bid)

            elif mode == "all":
                sql_b = """
                    WITH core AS (
                        SELECT value AS id FROM json_each(?)
                    )
                    SELECT DISTINCT
                        e.id as edge_id, e.source_id, e.target_id, e.relation, e.properties as edge_props,
                        n.id as node_id, n.type as node_type, n.name as node_name, n.properties as node_props
                    FROM edges e
                    JOIN nodes n ON (n.id = CASE WHEN e.source_id IN (SELECT id FROM core) THEN e.target_id ELSE e.source_id END)
                    WHERE (e.source_id IN (SELECT id FROM core) OR e.target_id IN (SELECT id FROM core))
                      AND n.id NOT IN (SELECT id FROM core);
                """
                core_ids = [r["id"] for r in node_rows]
                b_rows = self.engine.conn.execute(sql_b, (json.dumps(core_ids),)).fetchall()
                for br in b_rows:
                    bid = br["node_id"]
                    self.boundary_node_ids.add(bid)
                    b_nodes_dict[bid] = {
                        "id": bid,
                        "type": br["node_type"],
                        "name": br["node_name"],
                        "properties": br["node_props"],
                    }
                    hub_id = br["source_id"] if br["target_id"] == bid else br["target_id"]
                    self.boundary_clusters[hub_id].add(bid)

        if boundary_mode == "visible":
            node_rows = list(node_rows) + list(b_nodes_dict.values())

        max_limit = self.spin_max_nodes.value() if hasattr(self, "spin_max_nodes") else self.MAX_CANVAS_NODES
        total_matching = len(node_rows)
        capped = False
        if total_matching > max_limit and mode != "subgraph":
            by_type = collections.defaultdict(list)
            for r in node_rows:
                by_type[r["type"]].append(r)
            sampled = []
            slots_per_type = max(10, max_limit // max(1, len(by_type)))
            for ntype, rows in by_type.items():
                sampled.extend(rows[:slots_per_type])
            if len(sampled) < max_limit:
                rem_needed = max_limit - len(sampled)
                sampled_ids = set(r["id"] for r in sampled)
                rem = [r for r in node_rows if r["id"] not in sampled_ids]
                sampled.extend(rem[:rem_needed])
            node_rows = sampled[:max_limit]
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
                sql_edges = (
                    f"SELECT id, source_id, target_id, relation, properties FROM edges WHERE id IN ({placeholders});"
                )
                edge_rows = self.engine.conn.execute(sql_edges, list(edge_ids)).fetchall()
            else:
                edge_rows = []
        else:
            edge_rows = self.engine.conn.execute(
                "SELECT id, source_id, target_id, relation, properties FROM edges;"
            ).fetchall()

        # Cache complete graph in memory (deduplicating any identical edge records)
        self.all_node_rows = {r["id"]: dict(r) for r in node_rows}
        for bid, b_data in b_nodes_dict.items():
            self.all_node_rows[bid] = b_data

        seen_edges = set()
        deduped_edge_rows = []
        for r in edge_rows:
            edge_key = (r["source_id"], r["target_id"], r["relation"], str(r["properties"]))
            if edge_key not in seen_edges:
                seen_edges.add(edge_key)
                deduped_edge_rows.append(dict(r))
        self.all_edge_rows = deduped_edge_rows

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

        # 4. Hub Auto-Collapse & Boundary Clustering
        hidden_node_ids = set()
        if boundary_mode == "collapsed":
            for hub_id, c_ids in self.boundary_clusters.items():
                if hub_id not in self.collapsed_clusters:
                    self.collapsed_clusters[hub_id] = set()
                self.collapsed_clusters[hub_id].update(c_ids)
                hidden_node_ids.update(c_ids)

        auto_col = (
            getattr(self, "chk_auto_collapse", None) is not None
            and self.chk_auto_collapse.isChecked()
            and mode != "schema"
        )
        thresh = self.spin_collapse_thresh.value() if hasattr(self, "spin_collapse_thresh") else 10

        if auto_col:
            hub_candidates = sorted(
                [nid for nid in node_id_set if degree[nid] > thresh], key=lambda nid: degree[nid], reverse=True
            )
            for hub_id in hub_candidates:
                if hub_id in hidden_node_ids:
                    continue
                active_nbrs = [nid for nid in adj[hub_id] if nid not in hidden_node_ids]
                if len(active_nbrs) <= thresh:
                    continue

                # Group active neighbors by type to separate spokes from core entities (e.g. Person, Place, Organization)
                type_groups = collections.defaultdict(list)
                for nid in active_nbrs:
                    ntype = self.all_node_rows[nid].get("type", "")
                    type_groups[ntype].append(nid)

                to_hide = set()
                for ntype, nlist in type_groups.items():
                    if ntype in ("Person", "Organization", "Place"):
                        continue
                    nlist.sort()
                    initial_shown = 10
                    if len(nlist) > initial_shown:
                        to_hide.update(nlist[initial_shown:])

                if to_hide:
                    if hub_id not in self.collapsed_clusters:
                        self.collapsed_clusters[hub_id] = set()
                    self.collapsed_clusters[hub_id].update(to_hide)
                    hidden_node_ids.update(to_hide)

        # 5. Determine visible nodes
        visible_node_ids = [nid for nid in self.all_node_rows.keys() if nid not in hidden_node_ids]
        vis_set = set(visible_node_ids)

        # 6. Group visible nodes into connected components (via BFS from high-degree seeds)
        visited_comp = set()
        components = []
        vis_seeds = sorted(visible_node_ids, key=lambda nid: (degree[nid], nid), reverse=True)
        for seed in vis_seeds:
            if seed not in visited_comp:
                comp = []
                queue = collections.deque([seed])
                visited_comp.add(seed)
                while queue:
                    curr = queue.popleft()
                    comp.append(curr)
                    neighbors = sorted(
                        [nbr for nbr in adj[curr] if nbr in vis_set], key=lambda nid: (degree[nid], nid), reverse=True
                    )
                    for nbr in neighbors:
                        if nbr not in visited_comp:
                            visited_comp.add(nbr)
                            queue.append(nbr)
                components.append(comp)

        for nid in visible_node_ids:
            if nid not in visited_comp:
                components.append([nid])
                visited_comp.add(nid)

        # Sort components by size descending (largest connected hubs in center, singletons in surrounding sparse field)
        components.sort(key=lambda c: len(c), reverse=True)

        # 7. Compute 2D Clustered Phyllotaxis positions
        node_positions = {}
        c_spacing = 110.0  # Base spacing constant for uniform 2D density
        cum_area = 0.0
        golden_angle = 2.399963229728653  # pi * (3 - sqrt(5))

        for k, comp in enumerate(components):
            sz = len(comp)
            r_centroid = c_spacing * math.sqrt(cum_area + 0.5 * sz)
            theta = k * golden_angle
            cx = math.cos(theta) * r_centroid
            cy = math.sin(theta) * r_centroid
            cum_area += max(1.0, float(sz))

            if sz == 1:
                nid = comp[0]
                j_angle = (hash(nid) % 360) * (math.pi / 180.0)
                j_dist = (hash(nid) % 16) - 8.0
                node_positions[nid] = (
                    cx + math.cos(j_angle) * j_dist,
                    cy + math.sin(j_angle) * j_dist,
                )
            else:
                hub_id = comp[0]
                node_positions[hub_id] = (cx, cy)
                spoke_nodes = comp[1:]
                num_spokes = len(spoke_nodes)

                if num_spokes <= 12:
                    local_r = max(80.0, min(180.0, 45.0 + 12.0 * num_spokes))
                    for j, spk_id in enumerate(spoke_nodes):
                        spk_angle = (2.0 * math.pi * j) / max(1, num_spokes)
                        node_positions[spk_id] = (
                            cx + math.cos(spk_angle) * local_r,
                            cy + math.sin(spk_angle) * local_r,
                        )
                else:
                    for j, spk_id in enumerate(spoke_nodes, start=1):
                        loc_r = 50.0 * math.sqrt(j)
                        loc_theta = j * golden_angle
                        node_positions[spk_id] = (
                            cx + math.cos(loc_theta) * loc_r,
                            cy + math.sin(loc_theta) * loc_r,
                        )

        for comp in components:
            for nid in comp:
                r = self.all_node_rows[nid]
                x, y = node_positions[nid]

                props = json.loads(r["properties"] or "{}")
                computed_name = self.engine.format_node_label(r["type"], props, fallback_name=r["name"], node_id=r["id"])
                node_item = NodeItem(node_id=r["id"], node_type=r["type"], name=computed_name, properties=props)
                node_item.setPos(x, y)

                if r["id"] in self.collapsed_clusters:
                    node_item.is_collapsed = True
                    node_item.collapsed_node_ids = set(self.collapsed_clusters[r["id"]])
                    node_item.total_cluster_count = len(node_item.collapsed_node_ids)
                    if r["id"] in getattr(self, "boundary_clusters", {}):
                        node_item.is_external_cluster = True
                    node_item._update_tooltip()

                if r["id"] in getattr(self, "boundary_node_ids", set()):
                    node_item.is_external_boundary = True

                self.scene.addItem(node_item)
                self.node_items_map[r["id"]] = node_item

                if node_item.is_collapsed:
                    ext_str = " external" if getattr(node_item, "is_external_cluster", False) else ""
                    disp_badge = f" [📦 +{len(node_item.collapsed_node_ids)}{ext_str}]"
                else:
                    disp_badge = ""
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
                    edge_id=r.get("id"),
                )
                self.scene.addItem(edge_item)

        # Re-adjust all edges so parallel curves calculate final offsets with complete graph in memory
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.adjust()
        self._display_capped = capped
        self._update_status_banner()

        # Update sceneRect dynamically based on all items with margin so mouse-anchor zooming/panning is unrestricted
        items_rect = self.scene.itemsBoundingRect()
        if not items_rect.isEmpty():
            pad = max(800.0, items_rect.width() * 0.20)
            self.scene.setSceneRect(items_rect.adjusted(-pad, -pad, pad, pad))

        visible_total = len(self.node_items_map)
        physics_steps = 420 if visible_total < 80 else (260 if visible_total < 200 else (100 if visible_total <= 400 else 0))
        self.view.start_physics(physics_steps)
        QTimer.singleShot(250, self._fit_in_view)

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
            combo = getattr(self, "stream_combo", None) or getattr(self, "domain_combo", None)
            lbl = getattr(self, "lbl_stream", None) or getattr(self, "lbl_domain", None)
            if lbl and combo:
                lbl.setVisible(True)
                combo.setVisible(True)
            self.load_graph_data(mode=current_m)

    def _on_stream_changed(self, index):
        if self.current_view_mode in ("data", "schema", "all"):
            self.load_graph_data(mode=self._current_mode())

    def _on_scene_selection_changed(self):
        """Updates all edge items to show/hide labels based on currently selected nodes/edges."""
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.update()

    def _select_and_center_node(self, node: NodeItem) -> bool:
        """Selects, inspects, and centers viewport on the given node."""
        self.scene.clearSelection()
        node.setSelected(True)
        self._on_node_selected(node)
        self.view.centerOn(node)
        return True

    def _on_search(self):
        query = self.search_input.text().strip()
        if not query:
            return
        results = self.engine.search_fts(query, limit=10)
        if results:
            for r in results:
                target_id = r["id"]
                node = self.node_items_map.get(target_id)
                if node:
                    return self._select_and_center_node(node)
                # If target is collapsed inside a hub cluster, expand it!
                for hub_id, cids in list(self.collapsed_clusters.items()):
                    if target_id in cids:
                        self.expand_node(hub_id)
                        node = self.node_items_map.get(target_id)
                        if node:
                            return self._select_and_center_node(node)
                # If target exists in DB but not in current stream, switch to All Streams
                if self.stream_combo.currentIndex() != 0:
                    self.stream_combo.setCurrentIndex(0)
                    node = self.node_items_map.get(target_id)
                    if node:
                        return self._select_and_center_node(node)
                    for hub_id, cids in list(self.collapsed_clusters.items()):
                        if target_id in cids:
                            self.expand_node(hub_id)
                            node = self.node_items_map.get(target_id)
                            if node:
                                return self._select_and_center_node(node)
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            QMessageBox.information(self, "Search", f"No matching node found for: '{query}'")

    def _fit_in_view(self):
        items_rect = self.scene.itemsBoundingRect()
        if not items_rect.isEmpty():
            pad = max(800.0, items_rect.width() * 0.20)
            self.scene.setSceneRect(items_rect.adjusted(-pad, -pad, pad, pad))
            self.view.fit_in_view_clamped(items_rect.adjusted(-60, -60, 60, 60), min_zoom=0.06, max_zoom=1.2)

    def _run_schema_conformance_audit(self):
        """Audits database nodes and edges against declared schema specifications."""
        audit = self.engine.audit_schema_conformance()
        unrecognized = audit.get("unrecognized_types", [])
        unexpected = audit.get("unexpected_properties", [])
        disallowed = audit.get("disallowed_edges", [])
        total_violations = len(unrecognized) + len(unexpected) + len(disallowed)

        if total_violations == 0:
            if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
                QMessageBox.information(
                    self,
                    "Schema Conformance Audit",
                    "✅ All nodes and edges conform to registered schemas!\n\n"
                    "• Unrecognized node types: 0\n"
                    "• Unexpected top-level properties: 0\n"
                    "• Disallowed edges: 0",
                )
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(f"Schema Conformance Audit ({total_violations} issues)")
        dialog.resize(750, 480)
        dlg_layout = QVBoxLayout(dialog)

        summary_lbl = QLabel(
            f"<b>Found {total_violations} schema conformance issues:</b><br>"
            f"• <b>{len(unrecognized)}</b> unrecognized node types<br>"
            f"• <b>{len(unexpected)}</b> unexpected top-level properties<br>"
            f"• <b>{len(disallowed)}</b> disallowed edge relationships"
        )
        summary_lbl.setStyleSheet("font-size: 12px; color: #F87171; margin-bottom: 6px;")
        dlg_layout.addWidget(summary_lbl)

        table = QTableWidget()
        table.setColumnCount(4)
        table.setHorizontalHeaderLabels(["Category", "Entity / ID", "Type / Rel", "Violation Detail"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        table.setRowCount(total_violations)
        table.setAlternatingRowColors(True)

        row = 0
        for item in unrecognized:
            table.setItem(row, 0, QTableWidgetItem("Unknown Type"))
            table.setItem(row, 1, QTableWidgetItem(str(item.get("node_id", ""))))
            table.setItem(row, 2, QTableWidgetItem(str(item.get("type", ""))))
            table.setItem(row, 3, QTableWidgetItem(str(item.get("reason", ""))))
            row += 1

        for item in unexpected:
            table.setItem(row, 0, QTableWidgetItem("Extra Prop"))
            table.setItem(row, 1, QTableWidgetItem(str(item.get("node_id", ""))))
            table.setItem(row, 2, QTableWidgetItem(str(item.get("type", ""))))
            detail = f"Property '{item.get('property')}' not declared in {item.get('type')} fields"
            table.setItem(row, 3, QTableWidgetItem(detail))
            row += 1

        for item in disallowed:
            table.setItem(row, 0, QTableWidgetItem("Invalid Edge"))
            table.setItem(row, 1, QTableWidgetItem(f"{item.get('source_id')} -> {item.get('target_id')}"))
            table.setItem(row, 2, QTableWidgetItem(str(item.get("relation", ""))))
            table.setItem(row, 3, QTableWidgetItem(str(item.get("reason", ""))))
            row += 1

        def _on_cell_double_clicked(r, c):
            ent_item = table.item(r, 1)
            if ent_item:
                target_nid = ent_item.text().split(" -> ")[0].strip()
                dialog.accept()
                self._focus_node_by_id(target_nid)

        table.cellDoubleClicked.connect(_on_cell_double_clicked)
        dlg_layout.addWidget(table)

        btn_box = QDialogButtonBox(QDialogButtonBox.Close)
        btn_box.rejected.connect(dialog.reject)
        dlg_layout.addWidget(btn_box)

        dialog.exec()


def main():
    db_file = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_DB
    app = QApplication(sys.argv)
    app.setStyle(QStyleFactory.create("Fusion"))

    # In interactive exploration mode, default to the bounded Calendar stream to avoid rendering the whole graph at once
    window = GraphExplorerApp(db_file, default_stream="calendar")
    window.show()
    sys.exit(app.exec())
