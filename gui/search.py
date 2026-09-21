"""
Search and Universal Canvas Selection Mixin for Graph Explorer.
Provides reusable entity results table helpers, a dedicated Search tab,
and dynamic canvas reveal/pull-in for unrendered nodes and edges.
"""

import json
import math
import random
from typing import Any, Optional

from PySide6.QtGui import QBrush, QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .items import EdgeItem, NodeItem


class SearchMixin:
    """Mixin providing reusable results table formatting, Search tab, and universal canvas reveal."""

    def _create_entity_table(self) -> QTableWidget:
        """Creates a standardized, dark-themed results table widget for entities."""
        table = QTableWidget()
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        palette = table.palette()
        palette.setColor(QPalette.Base, QColor("#0F172A"))
        palette.setColor(QPalette.AlternateBase, QColor("#1E293B"))
        palette.setColor(QPalette.Text, QColor("#F8FAFC"))
        palette.setColor(QPalette.Highlight, QColor("#2563EB"))
        palette.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        table.setPalette(palette)
        table.setStyleSheet(
            "QTableWidget { gridline-color: #334155; border: 1px solid #1E293B; font-size: 11px; }"
            "QHeaderView::section { background-color: #1E293B; color: #94A3B8; font-weight: bold; font-size: 11px; padding: 4px; border: 1px solid #0F172A; }"
        )
        return table

    def _populate_results_table(self, table: QTableWidget, res: Any):
        """Standardized populator for CypherResult objects into an entity table."""
        cols = getattr(res, "columns", [])
        rows = getattr(res, "rows", [])
        table.clear()
        table.setColumnCount(len(cols))
        table.setHorizontalHeaderLabels(cols)
        table.setRowCount(len(rows))

        for row_idx, row in enumerate(rows):
            for col_idx, col_name in enumerate(cols):
                val = row.get(col_name)
                if isinstance(val, dict):
                    if "source_id" in val and "target_id" in val:
                        rel = val.get("relation", "")
                        display_str = f"[:{rel}] ({val.get('source_id')} ──► {val.get('target_id')})"
                    else:
                        display_str = f"[{val.get('type', '')}] {val.get('name', val.get('id', ''))}"
                elif val is None:
                    display_str = "null"
                else:
                    display_str = str(val)
                item = QTableWidgetItem(display_str)
                item.setForeground(QBrush(QColor("#F8FAFC")))
                table.setItem(row_idx, col_idx, item)

        table.resizeColumnsToContents()

    def _handle_entity_row_selection(
        self,
        table: QTableWidget,
        res: Any,
        switch_tab: bool = False,
        item: Optional[QTableWidgetItem] = None,
    ):
        """Extracts entities from the selected row and reveals them on canvas, optionally opening Inspector."""
        if not res or not hasattr(res, "rows"):
            return
        if item is not None:
            row_idx = item.row()
        else:
            selected_rows = table.selectionModel().selectedRows()
            if not selected_rows:
                return
            row_idx = selected_rows[0].row()

        if row_idx < 0 or row_idx >= len(res.rows):
            return
        row_data = res.rows[row_idx]

        # 1. Look for explicit edge dicts
        for col_val in row_data.values():
            if isinstance(col_val, dict) and "source_id" in col_val and "target_id" in col_val:
                self.reveal_edge_on_canvas(
                    edge_id=col_val.get("id"),
                    source_id=col_val.get("source_id"),
                    target_id=col_val.get("target_id"),
                    relation=col_val.get("relation"),
                    select=True,
                    switch_tab=switch_tab,
                )
                return

        # 2. Look for explicit node dicts
        for col_val in row_data.values():
            if isinstance(col_val, dict) and "id" in col_val:
                self.reveal_node_on_canvas(col_val["id"], select=True, switch_tab=switch_tab)
                return

        # 3. Look for node ID strings matching nodes in canvas or database
        for col_val in row_data.values():
            if isinstance(col_val, str) and col_val.strip():
                val = col_val.strip()
                if val in self.node_items_map:
                    self.reveal_node_on_canvas(val, select=True, switch_tab=switch_tab)
                    return
                exists = self.engine.conn.execute("SELECT 1 FROM nodes WHERE id = ? LIMIT 1;", (val,)).fetchone()
                if exists:
                    self.reveal_node_on_canvas(val, select=True, switch_tab=switch_tab)
                    return

        # 4. Fallback to matched_node_ids
        if getattr(res, "matched_node_ids", None) and row_idx < len(res.matched_node_ids):
            nid = res.matched_node_ids[row_idx]
            self.reveal_node_on_canvas(nid, select=True, switch_tab=switch_tab)

    def _on_entity_row_selected(self, table: QTableWidget, res: Any):
        """Single-click selection handler: reveals on canvas without switching tabs."""
        self._handle_entity_row_selection(table, res, switch_tab=False)

    def _on_entity_row_double_clicked(
        self, table: QTableWidget, res: Any, item: Optional[QTableWidgetItem] = None
    ):
        """Double-click selection handler: reveals on canvas and switches to Inspector tab."""
        self._handle_entity_row_selection(table, res, switch_tab=True, item=item)

    def reveal_node_on_canvas(
        self, node_id: str, select: bool = True, switch_tab: bool = False
    ) -> Optional[NodeItem]:
        """Reveals, pulls onto canvas (if external/collapsed), and focuses the given node."""
        if not node_id:
            return None

        node_item = self.node_items_map.get(node_id)
        if not node_item:
            # Check if collapsed inside a cluster
            for hub_id, cids in list(self.collapsed_clusters.items()):
                if node_id in cids:
                    self.expand_node(hub_id)
                    node_item = self.node_items_map.get(node_id)
                    break

        if not node_item:
            # Pull unrendered node from SQLite database
            row = self.engine.conn.execute(
                "SELECT id, type, name, properties FROM nodes WHERE id = ?;", (node_id,)
            ).fetchone()
            if not row:
                return None
            r_dict = dict(row)
            self.all_node_rows[node_id] = r_dict
            props = json.loads(r_dict["properties"] or "{}")
            computed_name = self.engine.format_node_label(
                r_dict["type"], props, fallback_name=r_dict["name"], node_id=node_id
            )
            node_item = NodeItem(node_id=node_id, node_type=r_dict["type"], name=computed_name, properties=props)
            node_item.is_external_boundary = True

            # Position node: near visible connected neighbor if possible, or near viewport center
            placed = False
            vis_ids = list(self.node_items_map.keys())
            if vis_ids:
                sql_nbr = """
                WITH vis(id) AS (SELECT value FROM json_each(?))
                SELECT source_id, target_id FROM edges
                WHERE (source_id = ? AND target_id IN vis)
                   OR (target_id = ? AND source_id IN vis)
                LIMIT 1;
                """
                nbr_row = self.engine.conn.execute(sql_nbr, (json.dumps(vis_ids), node_id, node_id)).fetchone()
                if nbr_row:
                    nbr_id = nbr_row["target_id"] if nbr_row["source_id"] == node_id else nbr_row["source_id"]
                    nbr_item = self.node_items_map.get(nbr_id)
                    if nbr_item:
                        ang = random.uniform(0, 2 * math.pi)
                        dist = random.uniform(120, 160)
                        node_item.setPos(nbr_item.x() + math.cos(ang) * dist, nbr_item.y() + math.sin(ang) * dist)
                        placed = True

            if not placed:
                if hasattr(self, "view") and self.view.viewport():
                    center = self.view.mapToScene(self.view.viewport().rect().center())
                    node_item.setPos(center.x() + random.uniform(-40, 40), center.y() + random.uniform(-40, 40))
                else:
                    node_item.setPos(0, 0)

            self.scene.addItem(node_item)
            self.node_items_map[node_id] = node_item

            # Attach incident edges connecting this node to all currently visible nodes
            vis_ids = list(self.node_items_map.keys())
            sql_edges = """
            WITH vis(id) AS (SELECT value FROM json_each(?))
            SELECT id, source_id, target_id, relation, properties FROM edges
            WHERE (source_id = ? AND target_id IN vis)
               OR (target_id = ? AND source_id IN vis);
            """
            incident_edges = self.engine.conn.execute(sql_edges, (json.dumps(vis_ids), node_id, node_id)).fetchall()
            existing_eids = {r.get("id") for r in self.all_edge_rows if r.get("id")}

            for er in incident_edges:
                ed = dict(er)
                if ed["id"] not in existing_eids:
                    self.all_edge_rows.append(ed)
                    existing_eids.add(ed["id"])
                sid, tid = ed["source_id"], ed["target_id"]
                if sid in self.node_items_map and tid in self.node_items_map:
                    s_item = self.node_items_map[sid]
                    t_item = self.node_items_map[tid]
                    eid = ed.get("id")
                    already_rendered = any(
                        (getattr(e, "edge_id", None) == eid)
                        if eid is not None
                        else (e.source_node == s_item and e.target_node == t_item and e.relation == ed["relation"])
                        for e in s_item.edges
                    )
                    if not already_rendered:
                        rel = ed["relation"]
                        is_reg = self.engine.is_registered_relation(rel)
                        is_sym = self.engine.is_symmetric_relation(rel)
                        eprops = json.loads(ed["properties"] or "{}")
                        edge_item = EdgeItem(
                            source_node=s_item,
                            target_node=t_item,
                            relation=rel,
                            properties=eprops,
                            is_registered=is_reg,
                            is_symmetric=is_sym,
                            edge_id=eid,
                        )
                        self.scene.addItem(edge_item)

        if select and node_item:
            self.scene.clearSelection()
            node_item.setSelected(True)
            self._on_node_selected(node_item, switch_tab=switch_tab)
            if hasattr(self, "view"):
                self.view.centerOn(node_item)

        return node_item

    def reveal_edge_on_canvas(
        self,
        edge_id: Optional[int] = None,
        source_id: Optional[str] = None,
        target_id: Optional[str] = None,
        relation: Optional[str] = None,
        select: bool = True,
        switch_tab: bool = False,
    ) -> Optional[EdgeItem]:
        """Reveals, pulls endpoints onto canvas, and selects/centers the edge."""
        if edge_id is not None and (not source_id or not target_id):
            row = self.engine.conn.execute(
                "SELECT id, source_id, target_id, relation FROM edges WHERE id = ?;", (edge_id,)
            ).fetchone()
            if row:
                source_id = row["source_id"]
                target_id = row["target_id"]
                relation = row["relation"]

        if not source_id or not target_id:
            return None

        s_item = self.reveal_node_on_canvas(source_id, select=False, switch_tab=False)
        t_item = self.reveal_node_on_canvas(target_id, select=False, switch_tab=False)

        target_edge = None
        if s_item:
            for e in s_item.edges:
                if edge_id is not None and getattr(e, "edge_id", None) == edge_id:
                    target_edge = e
                    break
                if (e.source_node == s_item and e.target_node == t_item) or (
                    e.is_symmetric and e.source_node == t_item and e.target_node == s_item
                ):
                    if relation is None or e.relation == relation:
                        target_edge = e
                        break

        if target_edge and select:
            self.scene.clearSelection()
            target_edge.setSelected(True)
            self._on_edge_selected(target_edge, switch_tab=switch_tab)
            if hasattr(self, "view"):
                self.view.centerOn(target_edge)

        return target_edge

    def _build_search_tab(self) -> QWidget:
        """Constructs the dedicated Search tab."""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 1. Search Bar & Execute Button
        row_search = QHBoxLayout()
        row_search.setSpacing(6)
        self.search_tab_input = QLineEdit()
        self.search_tab_input.setPlaceholderText("Search graph (e.g. Serena, Practice, Coach, p_1)...")
        self.search_tab_input.setClearButtonEnabled(True)
        self.search_tab_input.returnPressed.connect(self._run_search)
        row_search.addWidget(self.search_tab_input, 1)

        self.btn_search_exec = QPushButton("Search")
        self.btn_search_exec.setStyleSheet(
            "background-color: #2563EB; color: white; font-weight: bold; padding: 4px 12px;"
        )
        self.btn_search_exec.clicked.connect(self._run_search)
        row_search.addWidget(self.btn_search_exec)
        layout.addLayout(row_search)

        # 2. Status Banner
        self.lbl_search_status = QLabel("Enter a keyword to search all nodes.")
        self.lbl_search_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        layout.addWidget(self.lbl_search_status)

        # 3. Results Table (reusing shared table creator)
        self.table_search_results = self._create_entity_table()
        self.table_search_results.itemSelectionChanged.connect(
            lambda: self._on_entity_row_selected(self.table_search_results, self._last_search_result)
        )
        self.table_search_results.itemDoubleClicked.connect(
            lambda item: self._on_entity_row_double_clicked(
                self.table_search_results, self._last_search_result, item=item
            )
        )
        layout.addWidget(self.table_search_results, 1)

        self._last_search_result = None
        return widget

    def _run_search(self, target: Optional[str] = None):
        """Executes the keyword search query with exact matches prioritized first."""
        if target is None:
            target = self.search_tab_input.text().strip()
        else:
            self.search_tab_input.setText(target)

        if not target:
            self.lbl_search_status.setText("Please enter a search keyword.")
            self.lbl_search_status.setStyleSheet("color: #9CA3AF; font-size: 11px;")
            return

        query = """
        MATCH (n)
        WHERE n.name CONTAINS $target OR n.description CONTAINS $target OR n.id CONTAINS $target
        RETURN n
        ORDER BY CASE
            WHEN n.id = $target OR LOWER(n.name) = LOWER($target) THEN 1
            ELSE 2
        END, n.name
        """
        try:
            res = self.engine.execute_cypher(query, params={"target": target})
            self._last_search_result = res
            self._populate_results_table(self.table_search_results, res)
            count = len(res.rows)
            if count > 0:
                self.lbl_search_status.setText(
                    f"✓ Found {count} match(es) for '{target}' (in {res.execution_time_ms:.1f}ms)."
                )
                self.lbl_search_status.setStyleSheet("color: #34D399; font-weight: bold; font-size: 11px;")
                # Auto-select the first row to immediately find it on canvas
                self.table_search_results.selectRow(0)
            else:
                self.lbl_search_status.setText(f"No matching nodes found for '{target}'.")
                self.lbl_search_status.setStyleSheet("color: #F59E0B; font-size: 11px;")
        except Exception as e:
            self.lbl_search_status.setText(f"✕ Search error: {e}")
            self.lbl_search_status.setStyleSheet("color: #EF4444; font-size: 11px;")
