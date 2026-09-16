"""
Spreading Activation Simulator UI and Energy Propagation Mixin.
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QPalette
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFormLayout,
    QHeaderView,
    QLabel,
    QListWidget,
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
        self.table_activation.setAlternatingRowColors(True)
        self.table_activation.setHorizontalHeaderLabels(["Node", "Type", "Score"])
        self.table_activation.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        palette_act = self.table_activation.palette()
        palette_act.setColor(QPalette.Base, QColor("#0F172A"))
        palette_act.setColor(QPalette.AlternateBase, QColor("#1E293B"))
        palette_act.setColor(QPalette.Text, QColor("#F8FAFC"))
        palette_act.setColor(QPalette.Highlight, QColor("#2563EB"))
        palette_act.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        self.table_activation.setPalette(palette_act)
        layout.addWidget(self.table_activation)

        return widget

    def _run_spreading_activation(self):
        selected_items = self.list_anchor_select.selectedItems()
        anchor_ids = [item.data(Qt.UserRole) for item in selected_items]
        if not anchor_ids:
            QMessageBox.warning(self, "Activation", "Please select at least 1 anchor node from the list above.")
            return

        decay = self.spin_decay.value()
        depth = self.spin_depth.value()

        hotspots = self.engine.spreading_activation(
            anchor_ids=anchor_ids, max_depth=depth, decay=decay, energy_cutoff=0.1
        )

        for node in self.node_items_map.values():
            node.set_energy(0.0)

        self.table_activation.setRowCount(len(hotspots))
        for row_idx, h in enumerate(hotspots):
            item0 = QTableWidgetItem(h["name"])
            item0.setForeground(QBrush(QColor("#F8FAFC")))
            item1 = QTableWidgetItem(h["type"])
            item1.setForeground(QBrush(QColor("#F8FAFC")))
            item2 = QTableWidgetItem(str(h["relevance_score"]))
            item2.setForeground(QBrush(QColor("#F8FAFC")))
            self.table_activation.setItem(row_idx, 0, item0)
            self.table_activation.setItem(row_idx, 1, item1)
            self.table_activation.setItem(row_idx, 2, item2)

            node_item = self.node_items_map.get(h["id"])
            if node_item:
                node_item.set_energy(h["relevance_score"])

    def _clear_activation_glow(self):
        for node in self.node_items_map.values():
            node.set_energy(0.0)
        self.table_activation.setRowCount(0)
