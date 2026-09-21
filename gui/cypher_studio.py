"""
Cypher Studio Mixin with Query Editor, Macro Expansion, and Canvas Highlighting.
"""

import json
import re
from typing import Any, Dict, List, Optional, Set

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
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
        row_query.setSpacing(4)
        lbl_query = QLabel("Packaged Query:")
        lbl_query.setFixedWidth(95)
        self.combo_cypher_templates = QComboBox()
        self.combo_cypher_templates.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo_cypher_templates.currentIndexChanged.connect(self._on_template_selected)
        row_query.addWidget(lbl_query)
        row_query.addWidget(self.combo_cypher_templates, 1)

        self.btn_save_query = QPushButton("💾 Save")
        self.btn_save_query.setObjectName("secondaryBtn")
        self.btn_save_query.setToolTip("Save query modifications directly to this NamedQuery node in SQLite")
        self.btn_save_query.clicked.connect(self._on_save_current_query)
        row_query.addWidget(self.btn_save_query)

        self.btn_new_query = QPushButton("➕ New")
        self.btn_new_query.setObjectName("secondaryBtn")
        self.btn_new_query.setToolTip("Save editor Cypher as a new NamedQuery node attached to a stream")
        self.btn_new_query.clicked.connect(self._on_new_query)
        row_query.addWidget(self.btn_new_query)

        self.btn_edit_query = QPushButton("✏️")
        self.btn_edit_query.setObjectName("secondaryBtn")
        self.btn_edit_query.setFixedWidth(28)
        self.btn_edit_query.setToolTip("Edit query name, description, and schema stream")
        self.btn_edit_query.clicked.connect(self._on_edit_query_details)
        row_query.addWidget(self.btn_edit_query)

        self.btn_delete_query = QPushButton("🗑️")
        self.btn_delete_query.setObjectName("secondaryBtn")
        self.btn_delete_query.setFixedWidth(28)
        self.btn_delete_query.setToolTip("Delete this NamedQuery node from SQLite")
        self.btn_delete_query.clicked.connect(self._on_delete_query)
        row_query.addWidget(self.btn_delete_query)

        f_top.addLayout(row_query)

        # Query description label
        self.lbl_query_desc = QLabel("")
        self.lbl_query_desc.setWordWrap(True)
        self.lbl_query_desc.setStyleSheet("color: #9CA3AF; font-size: 11px; font-style: italic; padding: 2px 0;")
        f_top.addWidget(self.lbl_query_desc)

        layout.addLayout(f_top)

        # 2. Query Editor
        row_query_header = QHBoxLayout()
        row_query_header.setSpacing(4)
        lbl_editor_title = QLabel("Cypher Query:")
        lbl_editor_title.setStyleSheet("font-weight: bold; font-size: 11px;")
        row_query_header.addWidget(lbl_editor_title)
        row_query_header.addStretch(1)

        self.btn_insert_param = QPushButton("➕ $Param")
        self.btn_insert_param.setObjectName("secondaryBtn")
        self.btn_insert_param.setToolTip("Insert a $param at cursor and create its input field")
        self.btn_insert_param.clicked.connect(self._on_insert_param_clicked)
        row_query_header.addWidget(self.btn_insert_param)
        layout.addLayout(row_query_header)

        self.txt_cypher_input = QTextEdit()
        self.txt_cypher_input.setMaximumHeight(85)
        self.txt_cypher_input.setStyleSheet(
            "font-family: monospace; font-size: 11px; background-color: #111827; color: #E5E7EB;"
        )
        self.txt_cypher_input.textChanged.connect(self._on_query_text_changed)
        layout.addWidget(self.txt_cypher_input)

        # Dynamic Parameters Form Panel (placed directly under query editor)
        self.box_params = QGroupBox("Query Parameters")
        self.box_params.setStyleSheet(
            "QGroupBox { font-size: 11px; font-weight: bold; color: #60A5FA; border: 1px solid #374151; border-radius: 4px; margin-top: 4px; padding-top: 10px; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 3px; }"
        )
        self.layout_params = QFormLayout(self.box_params)
        self.layout_params.setContentsMargins(8, 6, 8, 6)
        self.layout_params.setSpacing(4)
        self.param_inputs: Dict[str, QLineEdit] = {}
        self.box_params.setVisible(False)
        layout.addWidget(self.box_params)

        # Function Implementation Details (visible when a QueryFunction is selected)
        self.box_func_def = QGroupBox("🧩 Function Definition")
        self.box_func_def.setStyleSheet(
            "QGroupBox { font-size: 11px; font-weight: bold; color: #38BDF8; border: 1px solid #0369A1; border-radius: 4px; margin-top: 4px; padding-top: 10px; background-color: #081C34; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 3px; }"
        )
        layout_fdef = QVBoxLayout(self.box_func_def)
        layout_fdef.setContentsMargins(8, 6, 8, 6)
        layout_fdef.setSpacing(4)

        row_f_meta = QHBoxLayout()
        self.lbl_func_type = QLabel("Type: Cypher")
        self.lbl_func_type.setStyleSheet("color: #7DD3FC; font-size: 10px; font-weight: bold;")
        row_f_meta.addWidget(self.lbl_func_type)

        self.lbl_func_operates = QLabel("")
        self.lbl_func_operates.setStyleSheet("color: #94A3B8; font-size: 10px;")
        row_f_meta.addWidget(self.lbl_func_operates)

        row_f_meta.addStretch(1)

        self.btn_edit_func_def = QPushButton("✏️ Edit Definition")
        self.btn_edit_func_def.setObjectName("secondaryBtn")
        self.btn_edit_func_def.setStyleSheet("padding: 2px 8px; font-size: 10px;")
        self.btn_edit_func_def.setToolTip("Edit function implementation snippet, parameters, and return types")
        self.btn_edit_func_def.clicked.connect(self._on_edit_query_details)
        row_f_meta.addWidget(self.btn_edit_func_def)
        layout_fdef.addLayout(row_f_meta)

        self.txt_func_body = QTextEdit()
        self.txt_func_body.setReadOnly(True)
        self.txt_func_body.setMaximumHeight(70)
        self.txt_func_body.setStyleSheet(
            "font-family: monospace; font-size: 10px; background-color: #030712; color: #BAE6FD; border: 1px solid #1E293B;"
        )
        layout_fdef.addWidget(self.txt_func_body)
        self.box_func_def.setVisible(False)
        layout.addWidget(self.box_func_def)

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

        # Tab C: Macros & Summaries Manager (Bidirectional)
        widget_macros = QWidget()
        box_m = QVBoxLayout(widget_macros)
        box_m.setContentsMargins(4, 4, 4, 4)
        box_m.setSpacing(4)

        row_m_filter = QHBoxLayout()
        row_m_filter.setSpacing(4)
        lbl_m_filter = QLabel("Search:")
        lbl_m_filter.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        self.in_filter_macros = QLineEdit()
        self.in_filter_macros.setPlaceholderText("Filter by relation name, summary, pattern...")
        self.in_filter_macros.setStyleSheet("font-size: 11px; padding: 3px;")
        self.in_filter_macros.textChanged.connect(self._filter_macro_items)
        row_m_filter.addWidget(lbl_m_filter)
        row_m_filter.addWidget(self.in_filter_macros)
        box_m.addLayout(row_m_filter)

        splitter_macros = QSplitter(Qt.Horizontal)

        # Left list
        self.list_macros = QListWidget()
        self.list_macros.setStyleSheet("font-size: 11px; background-color: #0F172A; color: #F8FAFC;")
        self.list_macros.currentItemChanged.connect(self._on_macro_selected)
        splitter_macros.addWidget(self.list_macros)

        # Right editor form
        grp_macro_editor = QGroupBox("Rule Definition (Bidirectional)")
        grp_macro_editor.setStyleSheet(
            "QGroupBox { font-size: 11px; font-weight: bold; color: #A78BFA; border: 1px solid #374151; border-radius: 4px; margin-top: 6px; padding-top: 8px; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 3px; }"
        )
        f_rule = QFormLayout(grp_macro_editor)
        f_rule.setContentsMargins(6, 6, 6, 6)
        f_rule.setSpacing(4)

        self.in_rule_name = QLineEdit()
        self.in_rule_name.setPlaceholderText("e.g. daughter_of, sibling_of, uncle")
        f_rule.addRow("Rel Name:", self.in_rule_name)

        self.in_rule_summary = QLineEdit()
        self.in_rule_summary.setPlaceholderText("e.g. daughter, sibling, uncle")
        f_rule.addRow("Summary:", self.in_rule_summary)

        self.in_rule_pattern = QTextEdit()
        self.in_rule_pattern.setMaximumHeight(50)
        self.in_rule_pattern.setStyleSheet("font-family: monospace; font-size: 11px; background-color: #111827; color: #E5E7EB;")
        self.in_rule_pattern.setPlaceholderText("e.g. (a:Person)-[:child_of]->(p:Person)<-[:child_of]-(b:Person)")
        f_rule.addRow("Pattern:", self.in_rule_pattern)

        self.in_rule_desc = QLineEdit()
        self.in_rule_desc.setPlaceholderText("Description of semantic relation rule")
        f_rule.addRow("Description:", self.in_rule_desc)

        self.combo_rule_stream = QComboBox()
        f_rule.addRow("Stream:", self.combo_rule_stream)

        self.chk_rule_symmetric = QCheckBox("Symmetric (bidirectional edge matching)")
        self.chk_rule_symmetric.setStyleSheet("color: #D1D5DB; font-size: 11px;")
        f_rule.addRow("", self.chk_rule_symmetric)

        row_rule_btns = QHBoxLayout()
        row_rule_btns.setSpacing(6)
        self.btn_save_rule = QPushButton("💾 Save Rule")
        self.btn_save_rule.setStyleSheet("background-color: #7C3AED; color: white; font-weight: bold; padding: 4px 8px;")
        self.btn_save_rule.clicked.connect(self._on_save_macro_rule)
        row_rule_btns.addWidget(self.btn_save_rule)

        self.btn_new_rule = QPushButton("➕ New Rule")
        self.btn_new_rule.setObjectName("secondaryBtn")
        self.btn_new_rule.clicked.connect(self._on_new_macro_rule)
        row_rule_btns.addWidget(self.btn_new_rule)

        self.btn_delete_rule = QPushButton("🗑 Delete")
        self.btn_delete_rule.setObjectName("secondaryBtn")
        self.btn_delete_rule.clicked.connect(self._on_delete_macro_rule)
        row_rule_btns.addWidget(self.btn_delete_rule)

        f_rule.addRow(row_rule_btns)

        splitter_macros.addWidget(grp_macro_editor)
        splitter_macros.setStretchFactor(0, 1)
        splitter_macros.setStretchFactor(1, 1)

        box_m.addWidget(splitter_macros)
        self.tabs_cypher_out.addTab(widget_macros, "Macros & Summaries")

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
            self._all_query_functions = self.engine.get_query_functions()
        except Exception:
            self._all_query_functions = []
        self._all_schema_queries = self._all_query_functions

        # Collect unique streams
        streams_map = {}
        for f in self._all_query_functions:
            sid = f.get("stream_id") or "global"
            if sid not in streams_map:
                streams_map[sid] = {
                    "name": f.get("stream_name", "Global"),
                    "icon": f.get("stream_icon", "⚡"),
                    "count": 0,
                }
            streams_map[sid]["count"] += 1

        total_items = len(self._all_query_functions)
        self.combo_query_stream.addItem(f"🌐 All Streams ({total_items})", "all")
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
        filtered_f = [
            f for f in getattr(self, "_all_query_functions", [])
            if selected_stream == "all" or f.get("stream_id") == selected_stream
        ]

        self.combo_cypher_templates.addItem("--- Select a Query or Function ---", None)

        if filtered_f:
            for f in filtered_f:
                output_type = f.get("output_type") or "table"
                icon = f.get("output_icon") or "📊"
                param_count = len(f.get("params", {}))
                param_badge = f" [${param_count} param{'s' if param_count != 1 else ''}]" if param_count > 0 else ""

                is_call_proc = f.get("implementation_type") == "python" or bool(f.get("returns"))
                saved_cypher = f.get("cypher", "")
                if is_call_proc:
                    param_names = [f"${p}" for p in f.get("params", {}).keys()]
                    yield_names = list(f.get("returns", {}).keys())
                    call_preview = f"CALL {f['name']}({', '.join(param_names)}) YIELD {', '.join(yield_names) or '*'}"
                    call_badge = " (CALL)"

                    if f.get("implementation_type") == "python":
                        runnable_cypher = saved_cypher if saved_cypher else call_preview
                        def_cypher = saved_cypher or call_preview
                    else:
                        custom_q = f.get("custom_query") or (saved_cypher if saved_cypher.upper().startswith("CALL ") else None)
                        runnable_cypher = custom_q if custom_q else call_preview
                        def_cypher = saved_cypher
                else:
                    runnable_cypher = saved_cypher
                    def_cypher = saved_cypher
                    call_badge = ""

                f_item = {
                    "id": f["id"],
                    "name": f["name"],
                    "description": f.get("description", ""),
                    "params": f.get("params", {}),
                    "cypher": runnable_cypher,
                    "definition_cypher": def_cypher,
                    "implementation_type": f.get("implementation_type", "cypher"),
                    "python_handler": f.get("python_handler", ""),
                    "returns": f.get("returns", {}),
                    "operates_on": f.get("operates_on", []),
                    "returns_type": f.get("returns_type", []),
                    "stream_id": f.get("stream_id", ""),
                    "stream_name": f.get("stream_name", "Global"),
                    "stream_icon": f.get("stream_icon", "⚡"),
                    "output_type": output_type,
                    "output_icon": icon,
                    "is_function": True,
                }
                display_name = f"{icon} {f['name']}{param_badge}{call_badge}"
                self.combo_cypher_templates.addItem(display_name, f_item)

        self.combo_cypher_templates.blockSignals(False)
        if filtered_f:
            self.combo_cypher_templates.setCurrentIndex(1)
            self._on_template_selected(1)
        else:
            self._on_template_selected(0)

    def _on_query_stream_changed(self, index):
        self._filter_queries_by_stream()

    def _extract_params_from_text(self, text: str) -> List[str]:
        pattern = r"(?:\$([a-zA-Z_][a-zA-Z0-9_]*)|(?:\$\{([a-zA-Z_][a-zA-Z0-9_]*)\}))"
        matches = re.findall(pattern, text)
        params = []
        seen = set()
        for m in matches:
            p_name = m[0] or m[1]
            if p_name and p_name not in seen:
                seen.add(p_name)
                params.append(p_name)
        return params

    def _on_insert_param_clicked(self):
        from PySide6.QtWidgets import QInputDialog
        param_name, ok = QInputDialog.getText(self, "Insert Parameter", "Enter parameter name (e.g. start_date):")
        if ok and param_name.strip():
            clean_name = re.sub(r"[^a-zA-Z0-9_]", "", param_name.strip().lstrip("$"))
            if clean_name:
                cursor = self.txt_cypher_input.textCursor()
                cursor.insertText(f"${clean_name}")
                self.txt_cypher_input.setTextCursor(cursor)
                self.txt_cypher_input.setFocus()
                if clean_name in self.param_inputs:
                    self.param_inputs[clean_name].setFocus()

    def _on_query_text_changed(self):
        if getattr(self, "_is_updating_query_text", False):
            return

        text = self.txt_cypher_input.toPlainText()
        detected_params = self._extract_params_from_text(text)

        template_params = {}
        if getattr(self, "_current_selected_query", None):
            template_params = self._current_selected_query.get("params") or {}

        all_param_names = list(detected_params)
        for tp in template_params:
            if tp not in all_param_names:
                all_param_names.append(tp)

        if not all_param_names:
            self.box_params.setVisible(False)
            while self.layout_params.rowCount() > 0:
                self.layout_params.removeRow(0)
            self.param_inputs.clear()
            return

        self.box_params.setVisible(True)

        # Remove params that are no longer in all_param_names
        for p_name in list(self.param_inputs.keys()):
            if p_name not in all_param_names:
                for row_idx in range(self.layout_params.rowCount()):
                    item = self.layout_params.itemAt(row_idx, QFormLayout.FieldRole)
                    if item and item.widget() == self.param_inputs[p_name]:
                        self.layout_params.removeRow(row_idx)
                        break
                del self.param_inputs[p_name]

        # Add newly detected params
        for p_name in all_param_names:
            if p_name not in self.param_inputs:
                p_spec = template_params.get(p_name, {})
                if isinstance(p_spec, dict):
                    default_val = str(p_spec.get("default", ""))
                    desc_hint = p_spec.get("description", "")
                    ptype = p_spec.get("type", "string")
                else:
                    default_val = str(p_spec) if p_spec else ""
                    desc_hint = ""
                    ptype = "string"

                line_edit = QLineEdit(default_val)
                line_edit.setStyleSheet("font-size: 11px; padding: 2px 4px; background-color: #1F2937; color: #F3F4F6;")
                line_edit.setPlaceholderText(f"{desc_hint} ({ptype})" if desc_hint else f"({ptype})")
                line_edit.setToolTip(f"${p_name}\nType: {ptype}\nDefault: {default_val}".strip())
                line_edit.textChanged.connect(self._on_param_changed)
                self.param_inputs[p_name] = line_edit

                lbl = QLabel(f"${p_name}:")
                lbl.setStyleSheet("color: #93C5FD; font-family: monospace; font-size: 11px; font-weight: bold;")
                self.layout_params.addRow(lbl, line_edit)

    def _update_func_def_display(self, query_def: Optional[Dict[str, Any]]):
        if not hasattr(self, "box_func_def"):
            return
        if query_def:
            self.box_func_def.setVisible(True)
            output_type = query_def.get("output_type", "table")
            output_icon = query_def.get("output_icon", "📊")
            output_label = f"Output: {output_icon} {output_type.capitalize()}"

            impl = str(query_def.get("implementation_type") or "cypher").lower()
            if impl == "cypher":
                self.lbl_func_type.setText(f"{output_label} | Pure Cypher Snippet")
                self.txt_func_body.setText(query_def.get("definition_cypher") or query_def.get("cypher", ""))
            else:
                py_handler = query_def.get("python_handler", "")
                self.lbl_func_type.setText(f"{output_label} | Python Handler ({py_handler})")
                returns_str = ", ".join(
                    f"{k}: {v.get('type') if isinstance(v, dict) else v}"
                    for k, v in query_def.get("returns", {}).items()
                )
                self.txt_func_body.setText(f"Handler: {py_handler}()\nYields: {returns_str}")
            operates = ", ".join(query_def.get("operates_on", []))
            self.lbl_func_operates.setText(f"Operates on: {operates}" if operates else "")
        else:
            self.box_func_def.setVisible(False)

    def _on_template_selected(self, index):
        if getattr(self, "_is_saving", False):
            return
        query_def = self.combo_cypher_templates.itemData(index)
        self._current_selected_query = query_def

        # Clear existing parameter widgets from layout
        while self.layout_params.rowCount() > 0:
            self.layout_params.removeRow(0)
        self.param_inputs.clear()

        if not query_def:
            self.lbl_query_desc.setText("")
            self.box_params.setVisible(False)
            self._update_func_def_display(None)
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
                line_edit.setStyleSheet("font-size: 11px; padding: 2px 4px; background-color: #1F2937; color: #F3F4F6;")
                line_edit.setPlaceholderText(f"{desc_hint} ({ptype})" if desc_hint else f"({ptype})")
                line_edit.setToolTip(f"{desc_hint}\nType: {ptype}\nDefault: {default_val}".strip())
                line_edit.textChanged.connect(self._on_param_changed)
                self.param_inputs[p_name] = line_edit

                lbl = QLabel(f"${p_name}:")
                lbl.setStyleSheet("color: #93C5FD; font-family: monospace; font-size: 11px; font-weight: bold;")
                self.layout_params.addRow(lbl, line_edit)
        else:
            self.box_params.setVisible(False)

        self._update_func_def_display(query_def)
        self._update_cypher_from_params()

    def _on_param_changed(self):
        if getattr(self, "_current_selected_query", None) and not getattr(self, "_is_saving", False):
            self._update_cypher_from_params()

    def _get_current_params(self) -> Dict[str, Any]:
        params = {}
        param_defs = self._current_selected_query.get("params", {}) if getattr(self, "_current_selected_query", None) else {}
        for p_name, line_edit in self.param_inputs.items():
            raw_text = line_edit.text().strip()
            if not raw_text:
                continue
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
                # Auto-parse JSON array or dict if user entered [ ... ] or { ... }
                if (raw_text.startswith("[") and raw_text.endswith("]")) or (raw_text.startswith("{") and raw_text.endswith("}")):
                    try:
                        params[p_name] = json.loads(raw_text)
                        continue
                    except Exception:
                        pass
                # Auto-cast numbers/booleans if no strict schema type was specified
                if not isinstance(p_spec, dict) or not p_spec.get("type"):
                    if re.match(r"^-?\d+$", raw_text):
                        params[p_name] = int(raw_text)
                        continue
                    elif re.match(r"^-?\d+\.\d+$", raw_text):
                        params[p_name] = float(raw_text)
                        continue
                    elif raw_text.lower() in ("true", "false"):
                        params[p_name] = (raw_text.lower() == "true")
                        continue
                # Strip wrapping quotes if user typed 'foo' or "foo"
                if (raw_text.startswith("'") and raw_text.endswith("'")) or (raw_text.startswith('"') and raw_text.endswith('"')):
                    raw_text = raw_text[1:-1]
                params[p_name] = raw_text
        return params

    def _update_cypher_from_params(self):
        if not hasattr(self, "_current_selected_query") or not self._current_selected_query:
            return
        if getattr(self, "_is_saving", False):
            return
        raw_cypher = self._current_selected_query.get("cypher", "")
        params = self._get_current_params()
        self._is_updating_query_text = True
        try:
            if params:
                substituted = substitute_cypher_params(raw_cypher, params)
                self.txt_cypher_input.setText(substituted)
            else:
                self.txt_cypher_input.setText(raw_cypher)
        finally:
            self._is_updating_query_text = False

    def _on_run_cypher(self):
        query = self.txt_cypher_input.toPlainText().strip()
        if not query:
            return

        try:
            params = self._get_current_params()
            detected_params = self._extract_params_from_text(query)
            missing = [p for p in detected_params if p not in params]
            if missing:
                self.lbl_cypher_status.setText(f"✕ Missing parameter value(s): {', '.join('$' + p for p in missing)}")
                self.lbl_cypher_status.setStyleSheet("color: #EF4444; font-weight: bold; font-size: 11px;")
                return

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
            if self.chk_cypher_highlight.isChecked():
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

    def _on_save_current_query(self):
        if not getattr(self, "_current_selected_query", None):
            self._on_new_query()
            return
        q = self._current_selected_query
        qid = q.get("id")
        name = q.get("name", "Query")
        desc = q.get("description", "")
        stream_id = q.get("stream_id") or (self.combo_query_stream.currentData() if hasattr(self, "combo_query_stream") else "stream_schema_core")
        cypher_text = self.txt_cypher_input.toPlainText().strip()

        # Update parameter defaults from inputs
        params = dict(q.get("params") or {})
        for p_name, input_widget in self.param_inputs.items():
            val = input_widget.text().strip()
            if p_name in params and isinstance(params[p_name], dict):
                params[p_name]["default"] = val
            else:
                params[p_name] = {"default": val, "type": "string"}

        raw_cypher = q.get("definition_cypher") or q.get("cypher", "")
        current_params = self._get_current_params()
        expected_text = substitute_cypher_params(raw_cypher, current_params) if current_params else raw_cypher

        if cypher_text and cypher_text != expected_text:
            # User manually edited the Cypher query text in the editor
            save_cypher = cypher_text
        else:
            # User only modified parameter defaults or left query unchanged
            save_cypher = raw_cypher or cypher_text

        try:
            self.engine.save_query_function(
                func_id=qid,
                name=name,
                description=desc,
                implementation_type=q.get("implementation_type", "cypher"),
                cypher=save_cypher,
                python_handler=q.get("python_handler", ""),
                params=params,
                returns=q.get("returns", {}),
                operates_on=q.get("operates_on"),
                returns_type=q.get("returns_type"),
                stream_id=stream_id,
            )

            # Preserve editor text and cursor exactly
            saved_text = self.txt_cypher_input.toPlainText()
            saved_cursor_pos = self.txt_cypher_input.textCursor().position()
            self._is_saving = True
            try:
                active_filter = self.combo_query_stream.currentData() if hasattr(self, "combo_query_stream") else None
                populate_stream = "all" if active_filter == "all" else stream_id
                self._populate_schema_queries(default_stream=populate_stream)

                target_idx = None
                for i in range(self.combo_cypher_templates.count()):
                    qdata = self.combo_cypher_templates.itemData(i)
                    if qdata and qdata.get("id") == qid:
                        target_idx = i
                        break
                if target_idx is not None:
                    self.combo_cypher_templates.blockSignals(True)
                    self.combo_cypher_templates.setCurrentIndex(target_idx)
                    self.combo_cypher_templates.blockSignals(False)
                    self._current_selected_query = self.combo_cypher_templates.itemData(target_idx)
                    self._update_func_def_display(self._current_selected_query)
            finally:
                self._is_saving = False
                self.txt_cypher_input.setPlainText(saved_text)
                cursor = self.txt_cypher_input.textCursor()
                cursor.setPosition(min(saved_cursor_pos, len(saved_text)))
                self.txt_cypher_input.setTextCursor(cursor)

            self.lbl_cypher_status.setText(f"✓ Saved query '{name}' to stream {stream_id}.")
            self.lbl_cypher_status.setStyleSheet("color: #10B981; font-size: 11px;")
            if hasattr(self, "load_graph_data") and getattr(self, "current_view_mode", None) == "schema":
                self.load_graph_data(mode="schema")
        except Exception as e:
            QMessageBox.warning(self, "Save Error", f"Failed to save query: {e}")

    def _on_new_query(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Create New Schema Query Node")
        f = QFormLayout(dlg)

        in_name = QLineEdit()
        in_name.setPlaceholderText("e.g. My Custom Kinship Query")
        f.addRow("Query Name:", in_name)

        in_desc = QLineEdit()
        in_desc.setPlaceholderText("Brief description of what this query does")
        f.addRow("Description:", in_desc)

        combo_streams = QComboBox()
        streams = self.engine.get_schema_streams()
        active_sid = self.combo_query_stream.currentData() if hasattr(self, "combo_query_stream") else None
        selected_idx = 0
        for idx, s in enumerate(streams):
            combo_streams.addItem(f"{s.get('icon', '⚡')} {s['name']}", s["id"])
            if active_sid and s["id"] == active_sid:
                selected_idx = idx
        combo_streams.setCurrentIndex(selected_idx)
        f.addRow("Schema Stream:", combo_streams)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        f.addRow(btns)

        if dlg.exec() == QDialog.Accepted:
            name = in_name.text().strip()
            if not name:
                QMessageBox.warning(self, "Validation", "Query name cannot be empty.")
                return
            desc = in_desc.text().strip()
            target_stream = combo_streams.currentData()
            cypher_text = self.txt_cypher_input.toPlainText().strip()
            params = {}
            for p_name, input_widget in self.param_inputs.items():
                val = input_widget.text().strip()
                params[p_name] = {"default": val, "type": "string"}

            saved_text = self.txt_cypher_input.toPlainText()
            saved_cursor_pos = self.txt_cypher_input.textCursor().position()
            self._is_saving = True
            try:
                qid = self.engine.save_named_query(
                    query_id=None,
                    name=name,
                    description=desc,
                    cypher=cypher_text,
                    params=params,
                    stream_id=target_stream,
                )
                self._populate_schema_queries(default_stream=target_stream)
                target_idx = None
                for i in range(self.combo_cypher_templates.count()):
                    qdata = self.combo_cypher_templates.itemData(i)
                    if qdata and qdata.get("id") == qid:
                        target_idx = i
                        break
                if target_idx is not None:
                    self.combo_cypher_templates.blockSignals(True)
                    self.combo_cypher_templates.setCurrentIndex(target_idx)
                    self.combo_cypher_templates.blockSignals(False)
                    self._current_selected_query = self.combo_cypher_templates.itemData(target_idx)
                    self._update_func_def_display(self._current_selected_query)
                self.lbl_cypher_status.setText(f"✓ Created NamedQuery node '{name}' in {target_stream}.")
                self.lbl_cypher_status.setStyleSheet("color: #10B981; font-size: 11px;")
            except Exception as e:
                QMessageBox.warning(self, "Error", f"Failed to create query: {e}")
            finally:
                self._is_saving = False
                self.txt_cypher_input.setPlainText(saved_text)
                cursor = self.txt_cypher_input.textCursor()
                cursor.setPosition(min(saved_cursor_pos, len(saved_text)))
                self.txt_cypher_input.setTextCursor(cursor)

    def _on_edit_query_details(self):
        q = getattr(self, "_current_selected_query", None)
        if not q:
            QMessageBox.information(self, "Notice", "Please select a query or function from the dropdown to edit its details.")
            return

        if q.get("is_function"):
            self._edit_function_details(q)
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Edit Query: {q.get('name')}")
        f = QFormLayout(dlg)

        in_name = QLineEdit(q.get("name", ""))
        f.addRow("Query Name:", in_name)

        in_desc = QLineEdit(q.get("description", ""))
        f.addRow("Description:", in_desc)

        combo_streams = QComboBox()
        streams = self.engine.get_schema_streams()
        curr_sid = q.get("stream_id")
        selected_idx = 0
        for idx, s in enumerate(streams):
            combo_streams.addItem(f"{s.get('icon', '⚡')} {s['name']}", s["id"])
            if curr_sid and s["id"] == curr_sid:
                selected_idx = idx
        combo_streams.setCurrentIndex(selected_idx)
        f.addRow("Schema Stream:", combo_streams)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        f.addRow(btns)

        if dlg.exec() == QDialog.Accepted:
            name = in_name.text().strip()
            if not name:
                return
            desc = in_desc.text().strip()
            target_stream = combo_streams.currentData()
            try:
                self.engine.save_named_query(
                    query_id=q["id"],
                    name=name,
                    description=desc,
                    cypher=self.txt_cypher_input.toPlainText().strip(),
                    params=q.get("params", {}),
                    stream_id=target_stream,
                )
                self._populate_schema_queries(default_stream=target_stream)
                for i in range(self.combo_cypher_templates.count()):
                    qdata = self.combo_cypher_templates.itemData(i)
                    if qdata and qdata.get("id") == q["id"]:
                        self.combo_cypher_templates.setCurrentIndex(i)
                        break
                self.lbl_cypher_status.setText(f"✓ Updated query node '{name}'.")
                self.lbl_cypher_status.setStyleSheet("color: #10B981; font-size: 11px;")
            except Exception as e:
                QMessageBox.warning(self, "Error", f"Failed to update query: {e}")

    def _edit_function_details(self, q: Dict[str, Any]):
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Edit Function: {q.get('name')}")
        dlg.resize(540, 520)
        f = QFormLayout(dlg)

        in_name = QLineEdit(q.get("name", ""))
        f.addRow("Function Name:", in_name)

        combo_streams = QComboBox()
        streams = self.engine.get_schema_streams()
        curr_sid = q.get("stream_id")
        selected_idx = 0
        for idx, s in enumerate(streams):
            combo_streams.addItem(f"{s.get('icon', '⚡')} {s['name']}", s["id"])
            if curr_sid and s["id"] == curr_sid:
                selected_idx = idx
        combo_streams.setCurrentIndex(selected_idx)
        f.addRow("Schema Stream:", combo_streams)

        in_desc = QLineEdit(q.get("description", ""))
        f.addRow("Description:", in_desc)

        derived_ot = q.get("output_type", "table")
        derived_icon = q.get("output_icon", "📊")
        lbl_ot = QLabel(f"{derived_icon} {derived_ot.capitalize()} (derived from RETURN clause / schema)")
        lbl_ot.setStyleSheet("color: #93C5FD; font-weight: bold;")
        f.addRow("Derived Output:", lbl_ot)

        combo_impl = QComboBox()
        combo_impl.addItem("Cypher Snippet", "cypher")
        combo_impl.addItem("Python Handler", "python")
        curr_impl = str(q.get("implementation_type") or "cypher").lower()
        combo_impl.setCurrentIndex(0 if curr_impl == "cypher" else 1)
        f.addRow("Implementation Type:", combo_impl)

        current_editor_text = self.txt_cypher_input.toPlainText().strip()
        initial_cypher = current_editor_text or q.get("cypher") or q.get("definition_cypher", "")

        txt_cypher = QTextEdit(initial_cypher)
        txt_cypher.setStyleSheet("font-family: monospace; font-size: 11px; background-color: #111827; color: #E5E7EB;")
        txt_cypher.setMaximumHeight(100)
        f.addRow("Cypher Definition:", txt_cypher)

        in_py_handler = QLineEdit(q.get("python_handler", ""))
        f.addRow("Python Handler:", in_py_handler)

        def update_impl_visibility():
            is_cypher = combo_impl.currentData() == "cypher"
            txt_cypher.setEnabled(is_cypher)
            in_py_handler.setEnabled(not is_cypher)
        combo_impl.currentIndexChanged.connect(lambda: update_impl_visibility())
        update_impl_visibility()

        txt_params = QTextEdit(json.dumps(q.get("params", {}), indent=2))
        txt_params.setMaximumHeight(80)
        txt_params.setStyleSheet("font-family: monospace; font-size: 10px; background-color: #111827; color: #E5E7EB;")
        f.addRow("Parameters Schema (JSON):", txt_params)

        txt_returns = QTextEdit(json.dumps(q.get("returns", {}), indent=2))
        txt_returns.setMaximumHeight(80)
        txt_returns.setStyleSheet("font-family: monospace; font-size: 10px; background-color: #111827; color: #E5E7EB;")
        f.addRow("Returns Schema (JSON):", txt_returns)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        f.addRow(btns)

        if dlg.exec() == QDialog.Accepted:
            name = in_name.text().strip()
            if not name:
                QMessageBox.warning(self, "Validation", "Function name cannot be empty.")
                return
            desc = in_desc.text().strip()
            target_stream = combo_streams.currentData()
            impl_type = combo_impl.currentData()
            cypher_body = txt_cypher.toPlainText().strip()
            py_handler = in_py_handler.text().strip()
            try:
                params_obj = json.loads(txt_params.toPlainText().strip() or "{}")
            except Exception as pe:
                QMessageBox.warning(self, "JSON Error", f"Invalid parameters JSON: {pe}")
                return
            try:
                returns_obj = json.loads(txt_returns.toPlainText().strip() or "{}")
            except Exception as re_err:
                QMessageBox.warning(self, "JSON Error", f"Invalid returns JSON: {re_err}")
                return

            saved_text = self.txt_cypher_input.toPlainText()
            saved_cursor_pos = self.txt_cypher_input.textCursor().position()
            self._is_saving = True
            try:
                self.engine.save_query_function(
                    func_id=q["id"],
                    name=name,
                    description=desc,
                    implementation_type=impl_type,
                    cypher=cypher_body,
                    python_handler=py_handler,
                    params=params_obj,
                    returns=returns_obj,
                    operates_on=q.get("operates_on"),
                    returns_type=q.get("returns_type"),
                    stream_id=target_stream,
                )
                self._populate_schema_queries(default_stream=target_stream)
                target_idx = None
                for i in range(self.combo_cypher_templates.count()):
                    qdata = self.combo_cypher_templates.itemData(i)
                    if qdata and qdata.get("id") == q["id"]:
                        target_idx = i
                        break
                if target_idx is not None:
                    self.combo_cypher_templates.blockSignals(True)
                    self.combo_cypher_templates.setCurrentIndex(target_idx)
                    self.combo_cypher_templates.blockSignals(False)
                    self._current_selected_query = self.combo_cypher_templates.itemData(target_idx)
                    self._update_func_def_display(self._current_selected_query)
                self.lbl_cypher_status.setText(f"✓ Updated QueryFunction '{name}'.")
                self.lbl_cypher_status.setStyleSheet("color: #10B981; font-size: 11px;")
                if hasattr(self, "load_graph_data") and getattr(self, "current_view_mode", None) == "schema":
                    self.load_graph_data(mode="schema")
            except Exception as e:
                QMessageBox.warning(self, "Error", f"Failed to update function: {e}")
            finally:
                self._is_saving = False
                self.txt_cypher_input.setPlainText(saved_text)
                cursor = self.txt_cypher_input.textCursor()
                cursor.setPosition(min(saved_cursor_pos, len(saved_text)))
                self.txt_cypher_input.setTextCursor(cursor)

    def _on_delete_query(self):
        q = getattr(self, "_current_selected_query", None)
        if not q:
            return

        if q.get("is_function"):
            resp = QMessageBox.question(
                self,
                "Delete Function",
                f"Are you sure you want to delete QueryFunction node '{q.get('name')}' ({q.get('id')}) from SQLite?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if resp == QMessageBox.Yes:
                self.engine.delete_query_function(q["id"])
                self._current_selected_query = None
                self.txt_cypher_input.clear()
                self._populate_schema_queries()
                self.lbl_cypher_status.setText(f"✓ Deleted QueryFunction node '{q.get('name')}'.")
                self.lbl_cypher_status.setStyleSheet("color: #EF4444; font-size: 11px;")
                if hasattr(self, "load_graph_data") and getattr(self, "current_view_mode", None) == "schema":
                    self.load_graph_data(mode="schema")
            return

        resp = QMessageBox.question(
            self,
            "Delete Query",
            f"Are you sure you want to delete query '{q.get('name')}' ({q.get('id')}) from SQLite?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if resp == QMessageBox.Yes:
            self.engine.delete_named_query(q["id"])
            self._current_selected_query = None
            self.txt_cypher_input.clear()
            self._populate_schema_queries()
            self.lbl_cypher_status.setText(f"✓ Deleted query node '{q.get('name')}'.")
            self.lbl_cypher_status.setStyleSheet("color: #EF4444; font-size: 11px;")

    def _refresh_macros_list(self):
        self.list_macros.clear()
        self.engine.refresh_macro_cache()
        if hasattr(self, "combo_rule_stream"):
            self.combo_rule_stream.blockSignals(True)
            self.combo_rule_stream.clear()
            for s in self.engine.get_schema_streams():
                self.combo_rule_stream.addItem(f"{s.get('icon', '⚡')} {s['name']}", s["id"])
            self.combo_rule_stream.blockSignals(False)

        # Collect unique rules by ID or relation name
        all_rules = self.engine.get_path_summaries()
        seen_ids = set()
        for r in all_rules:
            seen_ids.add(r["id"])
            pat_snippet = r["pattern"]
            if len(pat_snippet) > 42:
                pat_snippet = pat_snippet[:40] + "..."
            item = QListWidgetItem(f"⚡ :{r['name']} ({r.get('summary', r['name'])})  -->  {pat_snippet}")
            item.setData(Qt.UserRole, r)
            self.list_macros.addItem(item)

        # Also add any legacy DerivedRelations not in PathSummary
        for name, m in self.engine._macro_cache.items():
            rid = m.get("id")
            if rid and rid in seen_ids:
                continue
            seen_ids.add(rid or name)
            exp_snippet = m.get("pattern") or m.get("expansion", "")
            if len(exp_snippet) > 42:
                exp_snippet = exp_snippet[:40] + "..."
            item = QListWidgetItem(f"⚡ :{name}  -->  {exp_snippet}")
            item.setData(Qt.UserRole, {
                "id": rid or f"macro_{name}",
                "name": name,
                "summary": m.get("summary", name),
                "pattern": m.get("pattern") or m.get("expansion", ""),
                "description": m.get("description", ""),
                "symmetric": m.get("symmetric", False),
                "stream_id": m.get("stream_id", ""),
            })
            self.list_macros.addItem(item)

    def _filter_macro_items(self, text: str):
        query = text.strip().lower()
        for i in range(self.list_macros.count()):
            item = self.list_macros.item(i)
            r = item.data(Qt.UserRole) or {}
            match = (
                not query
                or query in item.text().lower()
                or query in str(r.get("name", "")).lower()
                or query in str(r.get("summary", "")).lower()
                or query in str(r.get("pattern", "")).lower()
                or query in str(r.get("description", "")).lower()
            )
            item.setHidden(not match)

    def _on_macro_selected(self, current: Optional[QListWidgetItem], previous: Optional[QListWidgetItem]):
        if not current:
            return
        r = current.data(Qt.UserRole) or {}
        self._current_rule_id = r.get("id")
        self.in_rule_name.setText(r.get("name", ""))
        self.in_rule_summary.setText(r.get("summary", r.get("name", "")))
        self.in_rule_pattern.setPlainText(r.get("pattern", ""))
        self.in_rule_desc.setText(r.get("description", ""))
        self.chk_rule_symmetric.setChecked(bool(r.get("symmetric", False)))
        sid = r.get("stream_id")
        if sid and hasattr(self, "combo_rule_stream"):
            idx = self.combo_rule_stream.findData(sid)
            if idx >= 0:
                self.combo_rule_stream.setCurrentIndex(idx)

    def _on_save_macro_rule(self):
        name = self.in_rule_name.text().strip()
        summary = self.in_rule_summary.text().strip() or name
        pattern = self.in_rule_pattern.toPlainText().strip()
        desc = self.in_rule_desc.text().strip()
        stream_id = self.combo_rule_stream.currentData() if hasattr(self, "combo_rule_stream") else "stream_schema_people_and_family_v1"
        sym = self.chk_rule_symmetric.isChecked()
        rid = getattr(self, "_current_rule_id", None)

        if not name or not pattern:
            QMessageBox.warning(self, "Validation", "Relation name and pattern are required.")
            return

        try:
            saved_id = self.engine.save_path_summary(
                summary_id=rid,
                name=name,
                summary=summary,
                pattern=pattern,
                description=desc,
                stream_id=stream_id,
                symmetric=sym,
            )
            self._current_rule_id = saved_id
            self._refresh_macros_list()
            for i in range(self.list_macros.count()):
                item = self.list_macros.item(i)
                data = item.data(Qt.UserRole)
                if data and (data.get("id") == saved_id or data.get("name") == name):
                    self.list_macros.setCurrentItem(item)
                    break

            # Automatically load test query and compile/expand
            test_q = f"MATCH (a)-[:{name}]->(b) RETURN a, b"
            self.txt_cypher_input.setText(test_q)
            self._on_expand_cypher()

            self.lbl_cypher_status.setText(f"✓ Saved rule node '{name}' in stream {stream_id}. Loaded test query in editor.")
            self.lbl_cypher_status.setStyleSheet("color: #10B981; font-size: 11px;")
        except Exception as e:
            QMessageBox.warning(self, "Save Error", f"Failed to save rule: {e}")

    def _on_new_macro_rule(self):
        self._current_rule_id = None
        self.in_rule_name.clear()
        self.in_rule_summary.clear()
        self.in_rule_pattern.clear()
        self.in_rule_desc.clear()
        self.chk_rule_symmetric.setChecked(False)
        self.in_rule_name.setFocus()
        self.lbl_cypher_status.setText("Define a new bidirectional rule and click 'Save Rule'.")
        self.lbl_cypher_status.setStyleSheet("color: #A78BFA; font-size: 11px;")

    def _on_delete_macro_rule(self):
        rid = getattr(self, "_current_rule_id", None)
        name = self.in_rule_name.text().strip()
        if not rid:
            return
        resp = QMessageBox.question(
            self,
            "Delete Rule",
            f"Are you sure you want to delete rule '{name}' ({rid}) from SQLite?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if resp == QMessageBox.Yes:
            self.engine.delete_path_summary(rid)
            self._current_rule_id = None
            self._on_new_macro_rule()
            self._refresh_macros_list()
            self.lbl_cypher_status.setText(f"✓ Deleted rule node '{name}'.")
            self.lbl_cypher_status.setStyleSheet("color: #EF4444; font-size: 11px;")
