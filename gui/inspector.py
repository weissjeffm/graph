"""
Node & Edge Inspector Mixin with Properties Editor, Dynamic Schema Validation, and Neighbors List.
"""

import json
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .forms import SchemaPropertyForm
from .items import EdgeItem, NodeItem


class InspectorMixin:
    """Mixin providing node & edge inspection, dynamic property editing, neighbor list, and schema promotion."""

    def _build_inspector_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # Empty state / helper when nothing is selected
        self.lbl_no_selection = QLabel(
            "💡 Select a node or edge on the canvas to inspect its properties and connections."
        )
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

        # Connection Action Toolbar: Connect Node & Delete Edge
        btn_neighbors_bar = QHBoxLayout()
        btn_neighbors_bar.setSpacing(6)

        self.btn_add_neighbor = QPushButton("➕ Connect Node...")
        self.btn_add_neighbor.setToolTip("Add an outgoing edge from this node to another node or to itself (self-loop)")
        self.btn_add_neighbor.setStyleSheet("""
            QPushButton {
                background-color: #2563EB;
                color: white;
                font-weight: bold;
                border: 1px solid #1D4ED8;
                border-radius: 4px;
                padding: 5px 10px;
                font-size: 11px;
            }
            QPushButton:hover { background-color: #3B82F6; }
            QPushButton:pressed { background-color: #1D4ED8; }
        """)
        self.btn_add_neighbor.clicked.connect(self._on_add_connection_clicked)
        btn_neighbors_bar.addWidget(self.btn_add_neighbor)

        self.btn_del_neighbor = QPushButton("🗑️ Delete Edge")
        self.btn_del_neighbor.setToolTip("Delete the selected edge from database and canvas")
        self.btn_del_neighbor.setEnabled(False)
        self.btn_del_neighbor.setStyleSheet("""
            QPushButton {
                background-color: #1F2937;
                color: #6B7280;
                border: 1px solid #374151;
                border-radius: 4px;
                padding: 5px 10px;
                font-size: 11px;
            }
            QPushButton:enabled {
                background-color: #7F1D1D;
                color: #FEE2E2;
                border: 1px solid #991B1B;
                font-weight: bold;
            }
            QPushButton:enabled:hover { background-color: #991B1B; }
        """)
        self.btn_del_neighbor.clicked.connect(self._on_delete_neighbor_clicked)
        btn_neighbors_bar.addWidget(self.btn_del_neighbor)

        layout_neighbors.addLayout(btn_neighbors_bar)

        lbl_neighbors_hint = QLabel("Select an edge above to delete or double-click to jump to node.")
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
        self.list_neighbors.itemSelectionChanged.connect(self._on_neighbor_selection_changed)
        self.list_neighbors.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_neighbors.customContextMenuRequested.connect(self._on_neighbors_context_menu)
        layout_neighbors.addWidget(self.list_neighbors)

        self.btn_load_ext_neighbors = QPushButton("🔍 Load External Neighbors from DB")
        self.btn_load_ext_neighbors.setToolTip("Query database for connected nodes outside current view and load them onto canvas")
        self.btn_load_ext_neighbors.setStyleSheet("""
            QPushButton {
                background-color: #0284C7;
                color: white;
                font-weight: bold;
                border: 1px solid #0369A1;
                border-radius: 4px;
                padding: 6px 10px;
                font-size: 11px;
            }
            QPushButton:hover { background-color: #0EA5E9; }
            QPushButton:pressed { background-color: #0369A1; }
        """)
        self.btn_load_ext_neighbors.clicked.connect(self._on_load_external_neighbors_clicked)
        self.btn_load_ext_neighbors.setVisible(False)
        layout_neighbors.addWidget(self.btn_load_ext_neighbors)

        self.inspector_node_tabs.addTab(tab_neighbors, "🔗 Neighbors (0)")

        layout.addWidget(self.inspector_node_tabs)

        # --- Edge Editor Group ---
        self.group_edge_editor = QGroupBox("Edge Inspector")
        f_edge = QFormLayout(self.group_edge_editor)
        f_edge.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        row_src = QHBoxLayout()
        self.lbl_edge_src = QLabel("")
        self.lbl_edge_src.setStyleSheet("color: #38BDF8; font-weight: bold; font-size: 11px;")
        self.lbl_edge_src.setWordWrap(True)
        self.btn_jump_src = QPushButton("Inspect")
        self.btn_jump_src.setObjectName("secondaryBtn")
        self.btn_jump_src.setStyleSheet("padding: 2px 8px; font-size: 10px;")
        self.btn_jump_src.clicked.connect(self._on_jump_to_edge_source)
        row_src.addWidget(self.lbl_edge_src, 1)
        row_src.addWidget(self.btn_jump_src)
        f_edge.addRow("Source Node:", row_src)

        row_tgt = QHBoxLayout()
        self.lbl_edge_tgt = QLabel("")
        self.lbl_edge_tgt.setStyleSheet("color: #38BDF8; font-weight: bold; font-size: 11px;")
        self.lbl_edge_tgt.setWordWrap(True)
        self.btn_jump_tgt = QPushButton("Inspect")
        self.btn_jump_tgt.setObjectName("secondaryBtn")
        self.btn_jump_tgt.setStyleSheet("padding: 2px 8px; font-size: 10px;")
        self.btn_jump_tgt.clicked.connect(self._on_jump_to_edge_target)
        row_tgt.addWidget(self.lbl_edge_tgt, 1)
        row_tgt.addWidget(self.btn_jump_tgt)
        f_edge.addRow("Target Node:", row_tgt)

        self.lbl_edge_endpoints = QLabel("Source ──► Target")
        self.lbl_edge_endpoints.setStyleSheet("color: #94A3B8; font-size: 11px;")
        self.lbl_edge_endpoints.setWordWrap(True)
        f_edge.addRow("Traversal:", self.lbl_edge_endpoints)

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
        self.form_node_props.set_type_and_values(
            new_type, current_props, use_defaults=False, node_name=self.selected_node_item.name
        )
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
            computed = self.engine.format_node_label(
                node_type, props, fallback_name=fallback, node_id=self.edit_node_id.text()
            )
            self.lbl_node_display_title.setText(computed)
        except Exception:
            pass

    def _on_node_selected(self, node_item: Optional[NodeItem], switch_tab: bool = True):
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
        if switch_tab and hasattr(self, "right_panel"):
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
        if hasattr(self, "btn_del_neighbor"):
            self.btn_del_neighbor.setEnabled(False)
        nid = node_item.node_id
        db_edges = self.engine.conn.execute(
            """
            SELECT e.id, e.source_id, e.target_id, e.relation, e.properties as edge_props,
                   src.name as src_name, src.type as src_type, src.properties as src_props,
                   tgt.name as tgt_name, tgt.type as tgt_type, tgt.properties as tgt_props
            FROM edges e
            JOIN nodes src ON src.id = e.source_id
            JOIN nodes tgt ON tgt.id = e.target_id
            WHERE e.source_id = ? OR e.target_id = ?
            ORDER BY e.relation, tgt.name, src.name
        """,
            (nid, nid),
        ).fetchall()

        for e in db_edges:
            rel = e["relation"]
            is_sym = self.engine.is_symmetric_relation(rel)
            is_self = e["source_id"] == nid and e["target_id"] == nid

            if is_self:
                other_id = nid
                other_type = node_item.node_type
                other_name = node_item.name
                arrow = "➰"
            elif e["source_id"] == nid:
                other_id = e["target_id"]
                other_type = e["tgt_type"]
                other_props = json.loads(e["tgt_props"] or "{}")
                other_name = self.engine.format_node_label(
                    other_type, other_props, fallback_name=e["tgt_name"], node_id=other_id
                )
                arrow = "◄──►" if is_sym else "──►"
            else:
                other_id = e["source_id"]
                other_type = e["src_type"]
                other_props = json.loads(e["src_props"] or "{}")
                other_name = self.engine.format_node_label(
                    other_type, other_props, fallback_name=e["src_name"], node_id=other_id
                )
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
            if is_self:
                text = f"{arrow} [:{rel}{prop_desc}] (Self Loop) [{other_type}] {other_name}"
            else:
                text = f"{arrow} [:{rel}{prop_desc}] [{other_type}] {other_name}{status_tag}"

            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, other_id)
            item.setData(Qt.UserRole + 1, e["id"])
            item.setData(Qt.UserRole + 2, rel)
            item.setData(Qt.UserRole + 3, e["source_id"])
            item.setData(Qt.UserRole + 4, e["target_id"])
            if not is_on_canvas:
                item.setForeground(QColor("#9CA3AF"))
            self.list_neighbors.addItem(item)

        # Update tab 2 title with count and cluster status
        self.inspector_node_tabs.setTabText(1, f"🔗 Neighbors ({len(db_edges)})")
        if hasattr(self, "lbl_cluster_status"):
            if node_item.is_collapsed:
                types_dict = self.get_cluster_type_breakdown(node_item.node_id)
                type_summary = ", ".join(f"{c} {t}(s)" for t, c in sorted(types_dict.items(), key=lambda x: -x[1]))
                self.lbl_cluster_status.setText(
                    f"📦 Collapsed cluster: {node_item.total_cluster_count} nodes ({type_summary})"
                )
            elif len(node_item.edges) > 1 or self.has_collapsible_neighbors(node_item.node_id):
                self.lbl_cluster_status.setText(
                    f"Active Hub ({len(node_item.edges)} canvas edges, {len(db_edges)} total)"
                )
            else:
                self.lbl_cluster_status.setText(f"Connected: {len(db_edges)} relation(s)")

        if hasattr(self, "btn_load_ext_neighbors"):
            ext_nbrs = self.get_external_neighbors(nid) if hasattr(self, "get_external_neighbors") else []
            if ext_nbrs:
                self.btn_load_ext_neighbors.setText(f"🔍 Load External Neighbors from DB (+{len(ext_nbrs)})")
                self.btn_load_ext_neighbors.setVisible(True)
            else:
                self.btn_load_ext_neighbors.setVisible(False)

    def _on_load_external_neighbors_clicked(self):
        if not self.selected_node_item:
            return
        if hasattr(self, "expand_external_neighbors"):
            added = self.expand_external_neighbors(self.selected_node_item.node_id)
            if added:
                self._on_node_selected(self.selected_node_item)

    def _on_edge_selected(self, edge_item: Optional[EdgeItem], switch_tab: bool = True):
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
        if switch_tab and hasattr(self, "right_panel"):
            self.right_panel.setCurrentIndex(0)

        src = edge_item.source_node
        tgt = edge_item.target_node
        self.lbl_edge_src.setText(f"[{src.node_type}] {src.name}\n(ID: {src.node_id})")
        self.lbl_edge_tgt.setText(f"[{tgt.node_type}] {tgt.name}\n(ID: {tgt.node_id})")

        if src == tgt:
            self.lbl_edge_endpoints.setText(f"[{src.name}] ➰ (Self Loop)")
        else:
            arrow = "◄──► (Symmetric)" if edge_item.is_symmetric else "──► (Directed)"
            self.lbl_edge_endpoints.setText(f"[{src.name}] {arrow} [{tgt.name}]")
        self.edit_edge_rel.setText(edge_item.relation)
        self.edit_edge_props.setText(json.dumps(edge_item.properties, indent=2))

        is_reg = self.engine.is_registered_relation(edge_item.relation)
        is_sym = self.engine.is_symmetric_relation(edge_item.relation)
        if edge_item.is_registered != is_reg or edge_item.is_symmetric != is_sym:
            edge_item.is_registered = is_reg
            edge_item.is_symmetric = is_sym
            edge_item.update()

        if is_reg:
            sym_text = " (⇄ Symmetric)" if is_sym else ""
            self.lbl_edge_status.setText(f"✓ Official RelationType{sym_text}")
            self.lbl_edge_status.setStyleSheet("color: #34D399; font-size: 11px; font-weight: bold;")
            self.btn_promote_edge.setVisible(False)
        else:
            self.lbl_edge_status.setText("⚠️ Ad-hoc / Unregistered Relation")
            self.lbl_edge_status.setStyleSheet("color: #F87171; font-size: 11px; font-weight: bold;")
            self.btn_promote_edge.setVisible(True)

    def _on_jump_to_edge_source(self):
        if self.selected_edge_item and self.selected_edge_item.source_node:
            node = self.selected_edge_item.source_node
            self.scene.clearSelection()
            node.setSelected(True)
            self._on_node_selected(node, switch_tab=True)
            if hasattr(self, "view"):
                self.view.centerOn(node)

    def _on_jump_to_edge_target(self):
        if self.selected_edge_item and self.selected_edge_item.target_node:
            node = self.selected_edge_item.target_node
            self.scene.clearSelection()
            node.setSelected(True)
            self._on_node_selected(node, switch_tab=True)
            if hasattr(self, "view"):
                self.view.centerOn(node)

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
        QMessageBox.information(
            self, "Promoted", f"Relation ':{rel}' is now registered as an official RelationType in the schema!"
        )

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
                disp_badge = (
                    f" [📦 {self.selected_node_item.total_cluster_count}]"
                    if self.selected_node_item.is_collapsed
                    else ""
                )
                item.setText(f"[{node_type}] {computed_name}{disp_badge} ({node_id})")
                break

        if node_type in ("RelationType", "DerivedRelation"):
            self.engine.refresh_relation_cache()
            for item in self.scene.items():
                if isinstance(item, EdgeItem):
                    item.is_registered = self.engine.is_registered_relation(item.relation)
                    item.is_symmetric = self.engine.is_symmetric_relation(item.relation)
                    item.update()

        if node_type in ("PathSummary", "DerivedRelation"):
            self.engine.refresh_macro_cache()
            if hasattr(self, "_refresh_macros_list"):
                self._refresh_macros_list()

        if node_type in ("NamedQuery", "QueryFunction"):
            if hasattr(self, "_populate_schema_queries"):
                self._populate_schema_queries()

        # Ensure stream edge is updated if stream_id is set
        sid = props.get("stream_id")
        if sid:
            if node_type in ("NamedQuery", "QueryFunction"):
                self.engine.conn.execute("DELETE FROM edges WHERE target_id = ? AND relation IN ('defines_function', 'defines_query');", (node_id,))
                self.engine.upsert_edge(sid, node_id, "defines_function", {"stream_id": sid})
                self.engine.upsert_edge(sid, node_id, "defines_query", {"stream_id": sid})
            elif node_type == "PathSummary":
                self.engine.conn.execute("DELETE FROM edges WHERE target_id = ? AND relation = 'defines_summary';", (node_id,))
                self.engine.upsert_edge(sid, node_id, "defines_summary", {"stream_id": sid})
            self.engine.conn.commit()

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
                edge_id=getattr(edge, "edge_id", None),
            )
            self.engine.upsert_edge(edge.source_node.node_id, edge.target_node.node_id, new_rel, props)
        else:
            if getattr(edge, "edge_id", None):
                self.engine.conn.execute(
                    "UPDATE edges SET relation = ?, properties = ? WHERE id = ?;",
                    (new_rel, json.dumps(props), edge.edge_id),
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
            self,
            "Confirm Delete",
            f"Are you sure you want to delete node '{node.name}' (ID: {node.node_id}) and all attached edges?",
            QMessageBox.Yes | QMessageBox.No,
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
                if (
                    self.current_subgraph_edge_ids is not None
                    and getattr(edge, "edge_id", None) in self.current_subgraph_edge_ids
                ):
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
            self,
            "Confirm Delete",
            f"Delete edge '{edge.source_node.name} ──[{rel_disp}]──► {edge.target_node.name}'?",
            QMessageBox.Yes | QMessageBox.No,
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
                edge_id=eid,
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
                self.all_edge_rows = [
                    r
                    for r in self.all_edge_rows
                    if not (
                        r["source_id"] == src_node.node_id
                        and r["target_id"] == tgt_node.node_id
                        and r["relation"] == edge.relation
                    )
                ]

            for item in self.scene.items():
                if isinstance(item, EdgeItem):
                    if (item.source_node == src_node and item.target_node == tgt_node) or (
                        item.source_node == tgt_node and item.target_node == src_node
                    ):
                        item.adjust()

            self._update_status_banner()
            self.scene.update()

    def _delete_current_selection(self):
        if self.selected_node_item:
            self._delete_selected_node()
        elif self.selected_edge_item:
            self._delete_selected_edge()

    def _on_neighbor_double_clicked(self, item: QListWidgetItem):
        target_id = item.data(Qt.UserRole)
        if hasattr(self, "reveal_node_on_canvas"):
            self.reveal_node_on_canvas(target_id, select=True, switch_tab=True)
        else:
            node = self.node_items_map.get(target_id)
            if node:
                self.scene.clearSelection()
                node.setSelected(True)
                self._on_node_selected(node)
                self.view.centerOn(node)

    def _on_add_connection_clicked(self):
        if not self.selected_node_item:
            return
        self._prompt_create_edge(self.selected_node_item.node_id)

    def _on_neighbor_selection_changed(self):
        items = self.list_neighbors.selectedItems()
        self.btn_del_neighbor.setEnabled(len(items) > 0)
        if not items:
            return
        item = items[0]
        other_id = item.data(Qt.UserRole)
        edge_id = item.data(Qt.UserRole + 1)
        rel = item.data(Qt.UserRole + 2)
        src_id = item.data(Qt.UserRole + 3)
        tgt_id = item.data(Qt.UserRole + 4)

        if hasattr(self, "reveal_edge_on_canvas"):
            edge = self.reveal_edge_on_canvas(
                edge_id=edge_id, source_id=src_id, target_id=tgt_id, relation=rel, select=True, switch_tab=False
            )
            if not edge and hasattr(self, "reveal_node_on_canvas"):
                self.reveal_node_on_canvas(other_id, select=True, switch_tab=False)

    def _on_delete_neighbor_clicked(self):
        items = self.list_neighbors.selectedItems()
        if not items:
            return
        item = items[0]
        edge_id = item.data(Qt.UserRole + 1)
        rel = item.data(Qt.UserRole + 2)
        src_id = item.data(Qt.UserRole + 3)
        tgt_id = item.data(Qt.UserRole + 4)

        src_name = self.node_items_map[src_id].name if src_id in self.node_items_map else src_id
        tgt_name = self.node_items_map[tgt_id].name if tgt_id in self.node_items_map else tgt_id

        rel_disp = f":{rel}"
        if src_id == tgt_id:
            edge_desc = f"'{src_name} ──[{rel_disp}]──► {tgt_name} (Self Loop)'"
        else:
            edge_desc = f"'{src_name} ──[{rel_disp}]──► {tgt_name}'"

        reply = QMessageBox.question(
            self, "Confirm Delete Connection", f"Delete edge {edge_desc}?", QMessageBox.Yes | QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return

        self.engine.delete_edge(source_id=src_id, target_id=tgt_id, relation=rel, edge_id=edge_id)
        self.engine.conn.commit()

        # Remove edge item from scene if present
        for it in list(self.scene.items()):
            if isinstance(it, EdgeItem):
                if (edge_id is not None and getattr(it, "edge_id", None) == edge_id) or (
                    it.source_node
                    and it.target_node
                    and it.source_node.node_id == src_id
                    and it.target_node.node_id == tgt_id
                    and it.relation == rel
                ):
                    it.detach()
                    if it.scene() == self.scene:
                        self.scene.removeItem(it)
                    break

        if edge_id is not None:
            self.all_edge_rows = [r for r in self.all_edge_rows if r.get("id") != edge_id]
            if self.current_subgraph_edge_ids is not None:
                self.current_subgraph_edge_ids.discard(edge_id)
        else:
            self.all_edge_rows = [
                r
                for r in self.all_edge_rows
                if not (r["source_id"] == src_id and r["target_id"] == tgt_id and r["relation"] == rel)
            ]

        # Re-adjust remaining parallel edges between these nodes
        src_node = self.node_items_map.get(src_id)
        tgt_node = self.node_items_map.get(tgt_id)
        for it in self.scene.items():
            if isinstance(it, EdgeItem):
                if (it.source_node == src_node and it.target_node == tgt_node) or (
                    it.source_node == tgt_node and it.target_node == src_node
                ):
                    it.adjust()

        # Refresh current node neighbors
        if self.selected_node_item:
            self._on_node_selected(self.selected_node_item)

        self._update_status_banner()
        self.scene.update()

    def _on_neighbors_context_menu(self, pos):
        item = self.list_neighbors.itemAt(pos)
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background-color: #1F2937; color: #F9FAFB; border: 1px solid #374151; padding: 4px; }
            QMenu::item { padding: 6px 20px; }
            QMenu::item:selected { background-color: #3B82F6; }
        """)
        if item:
            edge_id = item.data(Qt.UserRole + 1)
            rel = item.data(Qt.UserRole + 2)
            src_id = item.data(Qt.UserRole + 3)
            tgt_id = item.data(Qt.UserRole + 4)

            act_jump = menu.addAction("🔍 Jump to Node on Canvas")
            act_jump.triggered.connect(lambda: self._on_neighbor_double_clicked(item))

            act_inspect = menu.addAction(f"✏️ Inspect Edge ':{rel}'")

            def _inspect_edge():
                found_edge = None
                for it in self.scene.items():
                    if isinstance(it, EdgeItem):
                        if (edge_id is not None and getattr(it, "edge_id", None) == edge_id) or (
                            it.source_node
                            and it.target_node
                            and it.source_node.node_id == src_id
                            and it.target_node.node_id == tgt_id
                            and it.relation == rel
                        ):
                            found_edge = it
                            break
                if found_edge:
                    self.scene.clearSelection()
                    found_edge.setSelected(True)
                    self._on_edge_selected(found_edge)

            act_inspect.triggered.connect(_inspect_edge)

            act_del = menu.addAction("🗑️ Delete Edge")
            act_del.triggered.connect(self._on_delete_neighbor_clicked)
        else:
            act_add = menu.addAction("➕ Connect Node...")
            act_add.triggered.connect(self._on_add_connection_clicked)

        menu.exec(self.list_neighbors.mapToGlobal(pos))
