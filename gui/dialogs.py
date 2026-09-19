"""
Node & Edge Creation Dialogs, In-Place Scene Insertion, and Add Node Tab Mixin.
"""

import json
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .forms import SchemaPropertyForm
from .items import EdgeItem, NodeItem


class DialogsMixin:
    """Mixin providing node insertion tab, interactive edge dialogs, and right-click node creation."""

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

    def _refresh_node_types_in_ui(self, select_type: Optional[str] = None):
        """Refreshes the Type dropdown in the Add Node tab from the engine schema vocabulary."""
        meta_types = {
            "NodeType", "Type", "RelationType", "DerivedRelation", "ValueType",
            "SchemaStream", "DataStream", "NamedQuery", "PathSummary",
        }
        all_types = self.engine.get_schema_vocabulary()["node_types"]
        entity_types = [t for t in all_types if t not in meta_types]
        vocab = entity_types + [t for t in all_types if t in meta_types]
        current = select_type or self.in_node_type.currentText()
        self.in_node_type.blockSignals(True)
        self.in_node_type.clear()
        self.in_node_type.addItems(vocab)
        idx = self.in_node_type.findText(current)
        if idx >= 0:
            self.in_node_type.setCurrentIndex(idx)
        self.in_node_type.blockSignals(False)
        self._last_add_type = None
        self._update_add_tab_preview()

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

    def _add_node_in_place(
        self, nid: str, ntype: str, computed_name: str, props: dict, pos_x: float, pos_y: float
    ) -> NodeItem:
        """Adds a newly created node to the scene in-place without wiping or re-laying out the graph."""
        self.all_node_rows[nid] = {"id": nid, "type": ntype, "name": computed_name, "properties": json.dumps(props)}
        node_item = NodeItem(node_id=nid, node_type=ntype, name=computed_name, properties=props)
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

    def _prompt_create_edge(self, source_id: str, target_id: Optional[str] = None):
        if not source_id:
            return
        if target_id == "":
            target_id = None
        src_node = self.node_items_map.get(source_id)
        src_name = src_node.name if src_node else source_id

        dialog = QDialog(self)
        dialog.setWindowTitle("Connect Nodes")
        dialog.setMinimumWidth(380)
        form = QFormLayout(dialog)

        lbl_src = QLabel(f"Source: <b>{src_name}</b> <span style='color: #9CA3AF;'>({source_id})</span>")
        lbl_src.setStyleSheet("color: #60A5FA; font-size: 13px;")
        lbl_src.setWordWrap(True)
        form.addRow(lbl_src)

        combo_target = QComboBox()
        combo_target.addItem(f"➰ (Self) {src_name}", source_id)

        other_nodes = []
        for nid, nitem in self.node_items_map.items():
            if nid != source_id:
                other_nodes.append((nitem.name, nitem.node_type, nid))
        other_nodes.sort(key=lambda x: (x[0].lower(), x[2]))
        for n_name, n_type, nid in other_nodes:
            combo_target.addItem(f"[{n_type}] {n_name} ({nid})", nid)

        if target_id is not None:
            idx = combo_target.findData(target_id)
            if idx >= 0:
                combo_target.setCurrentIndex(idx)
        else:
            combo_target.setCurrentIndex(0)

        form.addRow("Target:", combo_target)

        combo_rel = QComboBox()
        combo_rel.setEditable(True)
        registered = self.engine.get_registered_relations()
        combo_rel.addItems(registered)

        def update_suggested():
            resolved_tgt = combo_target.currentData()
            tgt_node = self.node_items_map.get(resolved_tgt)
            suggested = "composed_of" if resolved_tgt == source_id else "member_of"
            if resolved_tgt == source_id:
                if self.engine.is_registered_relation("composed_of"):
                    suggested = "composed_of"
                elif self.engine.is_registered_relation("part_of"):
                    suggested = "part_of"
            elif src_node and tgt_node:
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
                elif s_type == "NodeType" and t_type == "NodeType":
                    suggested = "composed_of"
            idx = combo_rel.findText(suggested)
            if idx >= 0:
                combo_rel.setCurrentIndex(idx)
            else:
                combo_rel.setEditText(suggested)

        combo_target.currentIndexChanged.connect(lambda: update_suggested())
        update_suggested()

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
            chosen_tgt_id = combo_target.currentData()
            relation = combo_rel.currentText().strip()
            if chosen_tgt_id and relation:
                self.engine.upsert_edge(source_id, chosen_tgt_id, relation)
                self.engine.conn.commit()

                # Fetch created edge ID and properties from database
                row = self.engine.conn.execute(
                    "SELECT id, properties FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? ORDER BY id DESC LIMIT 1;",
                    (source_id, chosen_tgt_id, relation),
                ).fetchone()
                edge_id = row["id"] if row else None
                props = json.loads(row["properties"] or "{}") if row else {}

                src_node = self.node_items_map.get(source_id)
                tgt_node = self.node_items_map.get(chosen_tgt_id)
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
                        edge_id=edge_id,
                    )
                    self.scene.addItem(edge_item)
                    edge_item.adjust()

                    self.all_edge_rows.append(
                        {
                            "id": edge_id,
                            "source_id": source_id,
                            "target_id": chosen_tgt_id,
                            "relation": relation,
                            "properties": json.dumps(props),
                        }
                    )

                    if (
                        self.current_view_mode == "subgraph"
                        and self.current_subgraph_edge_ids is not None
                        and edge_id is not None
                    ):
                        self.current_subgraph_edge_ids.add(edge_id)

                    self.scene.clearSelection()
                    edge_item.setSelected(True)
                    self._on_edge_selected(edge_item)
                    self.scene.update()

                if self.selected_node_item and self.selected_node_item.node_id in (source_id, chosen_tgt_id):
                    self._on_node_selected(self.selected_node_item)

    def _prompt_create_node_at_pos(self, canvas_x: float, canvas_y: float):
        dialog = QDialog(self)
        dialog.setWindowTitle("Create New Node")
        dialog.setMinimumWidth(380)
        form = QFormLayout(dialog)

        in_type = QComboBox()
        in_type.setEditable(True)
        meta_types = {
            "NodeType", "Type", "RelationType", "DerivedRelation", "ValueType",
            "SchemaStream", "DataStream", "NamedQuery", "PathSummary",
        }
        all_types = self.engine.get_schema_vocabulary()["node_types"]
        entity_types = [t for t in all_types if t not in meta_types]
        in_type.addItems(entity_types + [t for t in all_types if t in meta_types])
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
            if ntype in ("NodeType", "Type"):
                self._refresh_node_types_in_ui(select_type=computed_name)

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
        if ntype in ("NodeType", "Type"):
            self._refresh_node_types_in_ui(select_type=computed_name)
        elif ntype in ("RelationType", "DerivedRelation"):
            self.engine.refresh_relation_cache()
            for item in self.scene.items():
                if isinstance(item, EdgeItem):
                    item.is_registered = self.engine.is_registered_relation(item.relation)
                    item.is_symmetric = self.engine.is_symmetric_relation(item.relation)
                    item.update()

        QMessageBox.information(self, "Success", f"Node '{computed_name}' inserted (ID: {nid}).")
