"""
Spreading Activation Simulator UI and Energy Propagation Mixin.
"""

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class SpreadingActivationMixin:
    """Mixin providing spreading activation controls, energy decay simulation, and canvas hotspot glowing."""

    def _build_activation_tab(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)

        info = QLabel("Enter keywords (like the query engine) or pick anchor nodes below to run spreading activation.")
        info.setWordWrap(True)
        info.setStyleSheet("color: #9CA3AF; font-size: 11px;")
        layout.addWidget(info)

        layout.addWidget(QLabel("Keywords / Query (populates anchors below via FTS5):"))
        self.input_sa_keywords = QLineEdit()
        self.input_sa_keywords.setPlaceholderText("e.g. Pickett Road, Susan Weiss, Santa Felicidade...")
        self.input_sa_keywords.returnPressed.connect(self._on_keywords_submitted)
        self.input_sa_keywords.textChanged.connect(self._populate_anchors_from_keywords)
        layout.addWidget(self.input_sa_keywords)

        anchor_hdr = QHBoxLayout()
        anchor_hdr.addWidget(QLabel("Matched Anchor Nodes (sorted by match density):"))
        btn_deselect = QPushButton("Deselect All (Ctrl+D)")
        btn_deselect.setObjectName("secondaryBtn")
        btn_deselect.clicked.connect(self._deselect_all_anchors)
        anchor_hdr.addWidget(btn_deselect)
        layout.addLayout(anchor_hdr)

        self.list_anchor_select = QListWidget()
        self.list_anchor_select.setSelectionMode(QListWidget.MultiSelection)
        self.list_anchor_select.setMaximumHeight(140)
        QShortcut(QKeySequence("Ctrl+D"), self.list_anchor_select).activated.connect(self._deselect_all_anchors)
        layout.addWidget(self.list_anchor_select)

        form = QFormLayout()
        self.spin_decay = QDoubleSpinBox()
        self.spin_decay.setRange(0.1, 0.9)
        self.spin_decay.setSingleStep(0.05)
        self.spin_decay.setValue(0.75)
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

        self.table_activation = QTableWidget(0, 4)
        self.table_activation.setAlternatingRowColors(True)
        self.table_activation.setHorizontalHeaderLabels(["Node", "Type", "Score", "Path"])
        header = self.table_activation.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(False)
        self.table_activation.setColumnWidth(0, 150)
        self.table_activation.setColumnWidth(1, 100)
        self.table_activation.setColumnWidth(2, 65)
        self.table_activation.setColumnWidth(3, 420)
        self.table_activation.setTextElideMode(Qt.ElideNone)
        self.table_activation.setHorizontalScrollMode(QTableWidget.ScrollPerPixel)
        palette_act = self.table_activation.palette()
        palette_act.setColor(QPalette.Base, QColor("#0F172A"))
        palette_act.setColor(QPalette.AlternateBase, QColor("#1E293B"))
        palette_act.setColor(QPalette.Text, QColor("#F8FAFC"))
        palette_act.setColor(QPalette.Highlight, QColor("#2563EB"))
        palette_act.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        self.table_activation.setPalette(palette_act)
        layout.addWidget(self.table_activation)

        return widget

    def _resolve_anchors_from_keywords(self, query: str) -> list:
        stopwords = {
            "how", "what", "who", "where", "when", "why", "is", "are", "was", "were",
            "do", "does", "did", "can", "could", "would", "should", "tell", "please",
            "in", "on", "at", "to", "for", "of", "with", "by", "from", "the", "a", "an",
            "and", "or",
        }
        tokens = [w for w in re.findall(r"\w+", query) if w.lower() not in stopwords]
        if not tokens:
            return []
        hits = self.engine.search_fts(" ".join(tokens), limit=50)
        return [h for h in hits if h.get("type") != "ValueType"]

    def _deselect_all_anchors(self):
        self.list_anchor_select.clearSelection()

    def _populate_anchors_from_keywords(self, text: str):
        query = (text or "").strip()
        if not query:
            return
        hits = self._resolve_anchors_from_keywords(query)
        self.list_anchor_select.clear()
        for h in hits:
            item = QListWidgetItem(f"[{h['type']}] {h['name']}")
            item.setData(Qt.UserRole, h["id"])
            self.list_anchor_select.addItem(item)

    def _on_keywords_submitted(self):
        self._populate_anchors_from_keywords(self.input_sa_keywords.text())
        if not self.list_anchor_select.selectedItems() and self.list_anchor_select.count() > 0:
            self.list_anchor_select.item(0).setSelected(True)
        self._run_spreading_activation()

    def _run_spreading_activation(self):
        selected_items = self.list_anchor_select.selectedItems()
        anchor_ids = [item.data(Qt.UserRole) for item in selected_items]

        if not anchor_ids:
            QMessageBox.warning(self, "Activation", "Enter keywords or select at least 1 anchor node.")
            return

        decay = self.spin_decay.value()
        depth = self.spin_depth.value()

        hotspots = self.engine.spreading_activation(
            anchor_ids=anchor_ids[:8],
            max_depth=depth,
            decay=decay,
            energy_cutoff=0.01,
            limit=20,
            include_schema=True,
        )

        for node in self.node_items_map.values():
            node.set_energy(0.0)

        schema_types = {"Type", "NodeType", "RelationType", "DerivedRelation", "ValueType", "SchemaStream", "NamedQuery", "PathSummary", "QueryFunction"}
        self.table_activation.setRowCount(len(hotspots))
        for row_idx, h in enumerate(hotspots):
            is_schema = h["type"] in schema_types
            fg = QBrush(QColor("#93C5FD" if is_schema else "#F8FAFC"))
            path_str = h.get("path", "")

            item0 = QTableWidgetItem(h["name"])
            item0.setForeground(fg)
            item0.setToolTip(h["name"])
            item1 = QTableWidgetItem(f"[Schema] {h['type']}" if is_schema else h["type"])
            item1.setForeground(fg)
            item2 = QTableWidgetItem(str(h["relevance_score"]))
            item2.setForeground(fg)
            item3 = QTableWidgetItem(path_str)
            item3.setForeground(QBrush(QColor("#CBD5E1")))
            item3.setToolTip(path_str)

            self.table_activation.setItem(row_idx, 0, item0)
            self.table_activation.setItem(row_idx, 1, item1)
            self.table_activation.setItem(row_idx, 2, item2)
            self.table_activation.setItem(row_idx, 3, item3)

            node_item = self.node_items_map.get(h["id"])
            if node_item:
                node_item.set_energy(h["relevance_score"])

    def _clear_activation_glow(self):
        for node in self.node_items_map.values():
            node.set_energy(0.0)
        self.table_activation.setRowCount(0)
        self.input_sa_keywords.clear()
