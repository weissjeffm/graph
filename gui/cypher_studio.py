"""
Cypher Studio Mixin with Query Editor, Macro Expansion, and Canvas Highlighting.
"""

from typing import Any, Dict, List, Optional, Set

from PySide6.QtGui import QBrush, QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from cypher_engine import substitute_cypher_params
from .items import EdgeItem


class CypherStudioMixin:
    """Mixin providing Cypher query execution, AST macro expansion, and graph highlight projection."""

    def _build_cypher_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        # 1. Schema-Packaged Queries Section
        f_top = QVBoxLayout()
        f_top.setSpacing(4)

        # Stream filter row
        row_stream = QHBoxLayout()
        lbl_stream = QLabel("Schema Stream:")
        lbl_stream.setFixedWidth(95)
        self.combo_query_stream = QComboBox()
        self.combo_query_stream.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo_query_stream.currentIndexChanged.connect(self._on_query_stream_changed)
        row_stream.addWidget(lbl_stream)
        row_stream.addWidget(self.combo_query_stream)

        btn_refresh_queries = QPushButton("🔄")
        btn_refresh_queries.setObjectName("secondaryBtn")
        btn_refresh_queries.setToolTip("Reload queries and schema streams from database")
        btn_refresh_queries.setFixedWidth(32)
        btn_refresh_queries.clicked.connect(lambda: self._populate_schema_queries())
        row_stream.addWidget(btn_refresh_queries)

        f_top.addLayout(row_stream)

        # Query selector row
        row_query = QHBoxLayout()
        lbl_query = QLabel("Packaged Query:")
        lbl_query.setFixedWidth(95)
        self.combo_cypher_templates = QComboBox()
        self.combo_cypher_templates.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo_cypher_templates.currentIndexChanged.connect(self._on_template_selected)
        row_query.addWidget(lbl_query)
        row_query.addWidget(self.combo_cypher_templates)
        f_top.addLayout(row_query)

        # Query description label
        self.lbl_query_desc = QLabel("")
        self.lbl_query_desc.setWordWrap(True)
        self.lbl_query_desc.setStyleSheet("color: #9CA3AF; font-size: 11px; font-style: italic; padding: 2px 0;")
        f_top.addWidget(self.lbl_query_desc)

        # Dynamic Parameters Form Panel
        self.box_params = QGroupBox("Query Parameters")
        self.box_params.setStyleSheet(
            "QGroupBox { font-size: 11px; font-weight: bold; color: #60A5FA; border: 1px solid #374151; border-radius: 4px; margin-top: 6px; padding-top: 10px; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 3px; }"
        )
        self.layout_params = QFormLayout(self.box_params)
        self.layout_params.setContentsMargins(8, 6, 8, 6)
        self.layout_params.setSpacing(4)
        self.param_inputs: Dict[str, QLineEdit] = {}
        self.box_params.setVisible(False)
        f_top.addWidget(self.box_params)

        layout.addLayout(f_top)

        # 2. Query Editor
        layout.addWidget(QLabel("Cypher Query:"))
        self.txt_cypher_input = QTextEdit()
        self.txt_cypher_input.setMaximumHeight(85)
        self.txt_cypher_input.setStyleSheet(
            "font-family: monospace; font-size: 11px; background-color: #111827; color: #E5E7EB;"
        )
        layout.addWidget(self.txt_cypher_input)

        # 3. Action Buttons (Two compact rows)
        btn_bar = QVBoxLayout()
        btn_bar.setSpacing(4)

        row_run = QHBoxLayout()
        row_run.setSpacing(6)
        self.btn_run_cypher = QPushButton("▶ Run Query")
        self.btn_run_cypher.setStyleSheet(
            "background-color: #059669; color: white; font-weight: bold; padding: 5px 12px;"
        )
        self.btn_run_cypher.clicked.connect(self._on_run_cypher)
        row_run.addWidget(self.btn_run_cypher)

        self.btn_render_subgraph = QPushButton("🌐 Render Subgraph")
        self.btn_render_subgraph.setObjectName("secondaryBtn")
        self.btn_render_subgraph.setToolTip(
            "Render only the matched nodes and edges on the canvas (fast, isolated, and responsive)"
        )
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
        self.txt_cypher_sql.setStyleSheet(
            "font-family: monospace; font-size: 11px; background-color: #111827; color: #93C5FD;"
        )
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
        self._current_selected_query = None
        self._populate_schema_queries()
        return widget

    def _populate_schema_queries(self, default_stream: Optional[str] = None):
        """Populates the schema streams and query templates dropdowns dynamically from the GraphEngine."""
        target_stream = default_stream
        if target_stream is None and hasattr(self, "combo_query_stream") and self.combo_query_stream:
            target_stream = self.combo_query_stream.currentData()

        self.combo_query_stream.blockSignals(True)
        self.combo_cypher_templates.blockSignals(True)

        self.combo_query_stream.clear()
        self.combo_cypher_templates.clear()

        try:
            self._all_schema_queries = self.engine.get_schema_queries()
        except Exception:
            self._all_schema_queries = []

        # Collect unique streams
        streams_map = {}
        for q in self._all_schema_queries:
            sid = q.get("stream_id") or "global"
            if sid not in streams_map:
                streams_map[sid] = {
                    "name": q.get("stream_name", "Global"),
                    "icon": q.get("stream_icon", "⚡"),
                    "count": 0,
                }
            streams_map[sid]["count"] += 1

        self.combo_query_stream.addItem(f"🌐 All Streams ({len(self._all_schema_queries)})", "all")
        selected_idx = 0
        for idx, (sid, sinfo) in enumerate(sorted(streams_map.items(), key=lambda x: x[1]["name"]), start=1):
            self.combo_query_stream.addItem(
                f"{sinfo['icon']} {sinfo['name']} ({sinfo['count']})",
                sid,
            )
            if target_stream and target_stream == sid:
                selected_idx = idx

        if selected_idx > 0:
            self.combo_query_stream.setCurrentIndex(selected_idx)
        else:
            self.combo_query_stream.setCurrentIndex(0)

        self.combo_query_stream.blockSignals(False)
        self.combo_cypher_templates.blockSignals(False)

        self._filter_queries_by_stream()

    def _filter_queries_by_stream(self):
        """Refreshes the query dropdown based on the currently selected stream filter."""
        self.combo_cypher_templates.blockSignals(True)
        self.combo_cypher_templates.clear()

        selected_stream = self.combo_query_stream.currentData()
        filtered = [
            q for q in getattr(self, "_all_schema_queries", [])
            if selected_stream == "all" or q.get("stream_id") == selected_stream
        ]

        self.combo_cypher_templates.addItem("--- Select a Packaged Query ---", None)
        for q in filtered:
            param_count = len(q.get("params", {}))
            param_badge = f" [${param_count} param{'s' if param_count != 1 else ''}]" if param_count > 0 else ""
            display_name = f"{q.get('stream_icon', '⚡')} {q['name']}{param_badge}"
            self.combo_cypher_templates.addItem(display_name, q)

        self.combo_cypher_templates.blockSignals(False)
        if filtered:
            self.combo_cypher_templates.setCurrentIndex(1)
            self._on_template_selected(1)
        else:
            self._on_template_selected(0)

    def _on_query_stream_changed(self, index):
        self._filter_queries_by_stream()

    def _on_template_selected(self, index):
        query_def = self.combo_cypher_templates.itemData(index)
        self._current_selected_query = query_def

        # Clear existing parameter widgets from layout
        while self.layout_params.rowCount() > 0:
            self.layout_params.removeRow(0)
        self.param_inputs.clear()

        if not query_def:
            self.lbl_query_desc.setText("")
            self.box_params.setVisible(False)
            return

        desc = query_def.get("description", "")
        self.lbl_query_desc.setText(desc)

        params = query_def.get("params", {})
        if params:
            self.box_params.setVisible(True)
            for p_name, p_spec in params.items():
                if isinstance(p_spec, dict):
                    default_val = str(p_spec.get("default", ""))
                    desc_hint = p_spec.get("description", "")
                    ptype = p_spec.get("type", "string")
                else:
                    default_val = str(p_spec)
                    desc_hint = ""
                    ptype = "string"

                line_edit = QLineEdit(default_val)
                line_edit.setPlaceholderText(f"{desc_hint} ({ptype})" if desc_hint else f"({ptype})")
                line_edit.setToolTip(f"{desc_hint}\nType: {ptype}\nDefault: {default_val}".strip())
                line_edit.textChanged.connect(self._on_param_changed)
                self.param_inputs[p_name] = line_edit

                lbl = QLabel(f"${p_name}:")
                lbl.setStyleSheet("color: #D1D5DB; font-family: monospace; font-size: 11px;")
                self.layout_params.addRow(lbl, line_edit)
        else:
            self.box_params.setVisible(False)

        self._update_cypher_from_params()

    def _on_param_changed(self):
        self._update_cypher_from_params()

    def _get_current_params(self) -> Dict[str, Any]:
        params = {}
        if not hasattr(self, "_current_selected_query") or not self._current_selected_query:
            return params
        param_defs = self._current_selected_query.get("params", {})
        for p_name, line_edit in self.param_inputs.items():
            raw_text = line_edit.text().strip()
            p_spec = param_defs.get(p_name, {})
            ptype = p_spec.get("type", "string") if isinstance(p_spec, dict) else "string"

            if ptype in ("integer", "int"):
                try:
                    params[p_name] = int(raw_text)
                except ValueError:
                    params[p_name] = raw_text
            elif ptype in ("float", "number"):
                try:
                    params[p_name] = float(raw_text)
                except ValueError:
                    params[p_name] = raw_text
            elif ptype == "boolean":
                if raw_text.lower() in ("true", "1", "yes"):
                    params[p_name] = True
                elif raw_text.lower() in ("false", "0", "no"):
                    params[p_name] = False
                else:
                    params[p_name] = raw_text
            else:
                params[p_name] = raw_text
        return params

    def _update_cypher_from_params(self):
        if not hasattr(self, "_current_selected_query") or not self._current_selected_query:
            return
        raw_cypher = self._current_selected_query.get("cypher", "")
        params = self._get_current_params()
        if params:
            substituted = substitute_cypher_params(raw_cypher, params)
            self.txt_cypher_input.setText(substituted)
        else:
            self.txt_cypher_input.setText(raw_cypher)

    def _on_run_cypher(self):
        query = self.txt_cypher_input.toPlainText().strip()
        if not query:
            return

        try:
            params = self._get_current_params()
            res = self.engine.execute_cypher(query, params=params)
            self._last_cypher_result = res

            # Update Compiled SQL tab
            self.txt_cypher_sql.setText(
                f"-- Expanded Cypher:\n// {res.expanded_cypher}\n\n-- Compiled SQLite SQL:\n{res.compiled_sql}"
            )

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
            self.tabs_cypher_out.setCurrentIndex(0)  # switch to Results table

            # Highlight on canvas
            if self.chk_cypher_highlight.isChecked() and (res.matched_node_ids or res.matched_edge_ids):
                self._apply_cypher_highlight(res.matched_node_ids, res.matched_edge_ids)
            else:
                self._reset_canvas_opacity()

        except Exception as e:
            self.lbl_cypher_status.setText(f"✕ Query Error: {e}")
            self.lbl_cypher_status.setStyleSheet("color: #EF4444; font-weight: bold; font-size: 11px;")
            self.txt_cypher_sql.setText(f"Query Execution Error:\n{e}")
            self.tabs_cypher_out.setCurrentIndex(1)  # switch to SQL tab to show error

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
        self.lbl_cypher_status.setText(
            f"✓ Rendered subgraph: {len(res.matched_node_ids)} nodes, {len(res.matched_edge_ids)} edges"
        )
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
        params = self._get_current_params()
        expanded = self.engine.expand_cypher_macros(query)
        try:
            sql = self.engine.compile_cypher_to_sql(query, params=params)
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
