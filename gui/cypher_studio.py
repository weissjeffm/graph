"""
Cypher Studio Mixin with Query Editor, Macro Expansion, and Canvas Highlighting.
"""

from typing import Set

from PySide6.QtGui import QBrush, QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .items import EdgeItem


class CypherStudioMixin:
    """Mixin providing Cypher query execution, AST macro expansion, and graph highlight projection."""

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
        self.combo_cypher_templates.addItem(
            "1. Athletes in Organizations",
            "MATCH (p:Person)-[:member_of]->(o:Organization)\nRETURN p.first_name, p.last_name, o.name",
        )
        self.combo_cypher_templates.addItem(
            "2. Family Daughters (Macro)",
            "MATCH (s)-[:daughter_of]->(p)\nWHERE p.name CONTAINS 'Jeff'\nRETURN s.name, p.name",
        )
        self.combo_cypher_templates.addItem(
            "3. Spouses (Undirected)", "MATCH (p:Person)-[:spouse_of]-(s:Person)\nRETURN p.first_name, s.first_name"
        )
        self.combo_cypher_templates.addItem(
            "4. Events & Facilities",
            "MATCH (o:Organization)-[:occurs_at]->(e:Event)-[:located_at]->(l:Place)\nRETURN o.name, e.name, l.name",
        )
        self.combo_cypher_templates.addItem(
            "5. Return Full Entities", "MATCH (p:Person)-[:member_of]->(o:Organization)\nRETURN p, o"
        )
        self.combo_cypher_templates.addItem(
            "6. Messages in Chat (Ordered)",
            "MATCH (c:ChatSession)<-[:part_of]-(m:Message)<-[:sent]-(p:Person)\nRETURN c.name, m.timestamp, p.name, m.text\nORDER BY m.timestamp ASC",
        )
        self.combo_cypher_templates.addItem(
            "7. Inverse: Chat has_part Message",
            "MATCH (c:ChatSession)-[:has_part]->(m:Message)<-[:sent]-(p:Person)-[:spouse_of]-(w:Person)\nWHERE m.text CONTAINS 'steak'\nRETURN p.name AS speaker, w.name AS wife, m.text AS message, m.timestamp AS sent_at",
        )
        self.combo_cypher_templates.addItem(
            "8. Threaded Message Replies & Reactions",
            "MATCH (m1:Message)<-[:replies_to]-(m2:Message)<-[:sent]-(p:Person)\nRETURN p.name AS replier, m2.text AS reply, m1.text AS parent_message",
        )
        self.combo_cypher_templates.addItem(
            "9. Telecom: Person Reachable by Area Code",
            "MATCH (p:Person)-[:reachable_by]->(pn:PhoneNumber)-[:part_of]->(a:AreaCode {code: '212'})\nRETURN p.name AS person, a.code AS area_code, pn.name AS phone",
        )
        self.combo_cypher_templates.addItem(
            "10. Service Hosting: Chats on WhatsApp",
            "MATCH (c:ChatSession)-[:hosted_by]->(s:Service)\nRETURN c.name AS chat, s.name AS platform",
        )
        self.combo_cypher_templates.addItem(
            "11. Family Tree (Immediate Kinship)",
            "MATCH (p:Person)-[r:child_of|spouse_of]-(rel:Person)\nWHERE p.first_name = 'Jeff'\nRETURN p.first_name AS me, r.relation AS relation, rel.first_name AS relative",
        )
        self.combo_cypher_templates.addItem(
            "12. Siblings (Shared Parents)",
            "MATCH (p:Person)-[:child_of]->(parent:Person)<-[:child_of]-(sib:Person)\nWHERE p.first_name = 'Serena' AND sib.id <> p.id\nRETURN DISTINCT p.first_name AS person, sib.first_name AS sibling, parent.first_name AS parent",
        )
        self.combo_cypher_templates.addItem(
            "13. All Reachable Kin (Variable Hops & Paths)",
            "MATCH p = (me:Person)-[r:child_of|spouse_of*1..4]-(rel:Person)\nWHERE me.first_name = 'Jeff'\nRETURN DISTINCT rel.name AS relative, r.depth AS hops, r.steps AS steps, r.path AS path",
        )
        self.combo_cypher_templates.addItem(
            "14. Cross-Domain: Event Attendees & Email Addresses",
            "MATCH (ev:CalendarEvent)-[:has_attendee]->(p:Person)-[:reachable_by]->(e:EmailAddress)\nRETURN ev.title AS event, p.name AS attendee, e.address AS email",
        )
        self.combo_cypher_templates.addItem(
            "15. Cross-Domain: Person-to-Person Email Conversations",
            "MATCH (p1:Person)-[:reachable_by]->(e1:EmailAddress)<-[:from_sender]-(m:EmailMessage)-[:to_recipient]->(e2:EmailAddress)<-[:reachable_by]-(p2:Person)\nRETURN p1.name AS sender, p2.name AS recipient, m.subject AS subject, m.sent_at AS sent_at",
        )
        self.combo_cypher_templates.addItem(
            "16. Internet: Emails & Sender Hosting Domains",
            "MATCH (m:EmailMessage)-[:from_sender]->(e:EmailAddress)-[:part_of]->(d:DomainName)\nRETURN m.subject AS subject, e.address AS sender, d.name AS domain, m.sent_at AS sent_at\nORDER BY m.sent_at DESC",
        )
        self.combo_cypher_templates.addItem(
            "17. Geography: Contacts & Decomposed Addresses",
            "MATCH (p:Person)-[:has_address]->(a:PostalAddress)-[:composed_of]->(c:City)\nRETURN p.name AS person, a.street_line1 AS street, c.name AS city",
        )
        self.combo_cypher_templates.addItem(
            "18. Calendar: Recurring Events & Scheduling Time",
            "MATCH (ev:CalendarEvent)-[:repeats_with]->(r:RecurrenceRule), (ev)-[:occurs_during]->(t:TimeRange)\nRETURN ev.title AS event, r.frequency AS frequency, t.start_time AS start_time",
        )
        self.combo_cypher_templates.addItem(
            "19. Professional Network: Employers & Work Emails",
            "MATCH (p:Person)-[:employed_by]->(o:Organization), (p)-[:reachable_by]->(e:EmailAddress)\nRETURN p.name AS person, o.name AS employer, e.address AS email",
        )
        self.combo_cypher_templates.addItem(
            "20. Schema Streams: Architecture & Dependencies",
            "MATCH (s:SchemaStream)-[:depends_on]->(dep:SchemaStream)\nRETURN s.name AS Stream, dep.name AS Prerequisite",
        )
        self.combo_cypher_templates.currentIndexChanged.connect(self._on_template_selected)
        f_top.addWidget(self.combo_cypher_templates)
        layout.addLayout(f_top)

        # 2. Query Editor
        layout.addWidget(QLabel("Cypher Query:"))
        self.txt_cypher_input = QTextEdit()
        self.txt_cypher_input.setMaximumHeight(90)
        self.txt_cypher_input.setStyleSheet(
            "font-family: monospace; font-size: 11px; background-color: #111827; color: #E5E7EB;"
        )
        self.txt_cypher_input.setText(
            "MATCH (c:ChatSession)-[:has_part]->(m:Message)<-[:sent]-(p:Person)-[:spouse_of]-(w:Person)\nWHERE m.text CONTAINS 'steak'\nRETURN p.name AS speaker, w.name AS wife, m.text AS message, m.timestamp AS sent_at"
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
        return widget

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
