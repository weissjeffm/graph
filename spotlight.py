#!/usr/bin/env python3
"""
Spotlight-style floating desktop search & query bar for graph.db (GNOME / PySide6).

Modes:
  1. Ask AI      — Hybrid FTS + Qwen Text2Cypher & Synthesis (with live seed pinning & restart)
  2. Cascade SA  — Cascading Spreading Activation Explorer (Miller Columns with union multi-select)
  3. Connect     — Fast shortest-path finder between any two entities
  4. Cypher      — Direct openCypher query console

Press the GNOME shortcut (e.g. Super+Space) to toggle open/close.
"""

from __future__ import annotations

import fcntl
import html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QBrush, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from graph_engine import GraphEngine
from gui.constants import DEFAULT_DB, get_node_type_color
from nl_query import (
    NLQueryResult,
    clean_props,
    find_shortest_paths,
    get_node_details,
    run_nl_query,
    search_fts_ranked,
)

SOCKET_PATH = f"/tmp/graph_node_spotlight_{os.getuid()}.sock"
LOCK_PATH = f"/tmp/graph_node_spotlight_{os.getuid()}.lock"


# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------

STYLESHEET = """
QWidget#RootContainer {
    background-color: #0B1120;
    border: 1px solid #334155;
    border-radius: 14px;
    color: #F8FAFC;
    font-family: "Inter", "Cantarell", "Noto Sans", sans-serif;
}
QLabel {
    color: #E2E8F0;
}
QLabel#MutedLabel {
    color: #94A3B8;
    font-size: 11px;
}
QLabel#SectionTitle {
    color: #94A3B8;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.6px;
}
QLineEdit#SearchInput {
    background-color: #111827;
    color: #F8FAFC;
    border: 1px solid #334155;
    border-radius: 10px;
    padding: 10px 14px;
    font-size: 16px;
    selection-background-color: #2563EB;
}
QLineEdit#SearchInput:focus {
    border: 1px solid #38BDF8;
}
QLineEdit, QPlainTextEdit, QSpinBox, QComboBox {
    background-color: #111827;
    color: #F8FAFC;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 5px 8px;
    font-size: 12px;
}
QComboBox::drop-down {
    border: none;
    width: 20px;
}
QComboBox QAbstractItemView {
    background-color: #111827;
    color: #F8FAFC;
    selection-background-color: #2563EB;
    border: 1px solid #334155;
}
QPushButton {
    background-color: #1E293B;
    color: #E2E8F0;
    border: 1px solid #334155;
    border-radius: 7px;
    padding: 6px 12px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #334155;
    border-color: #475569;
}
QPushButton:pressed {
    background-color: #0F172A;
}
QPushButton#PrimaryBtn {
    background-color: #2563EB;
    color: #FFFFFF;
    border: 1px solid #3B82F6;
}
QPushButton#PrimaryBtn:hover {
    background-color: #1D4ED8;
}
QPushButton#DangerBtn {
    background-color: #7F1D1D;
    color: #FECACA;
    border: 1px solid #991B1B;
}
QPushButton#DangerBtn:hover {
    background-color: #991B1B;
}
QPushButton#ModeBtn {
    background-color: transparent;
    color: #94A3B8;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton#ModeBtn:hover {
    color: #F8FAFC;
    background-color: #1E293B;
}
QPushButton#ModeBtn[active="true"] {
    background-color: #1D4ED8;
    color: #FFFFFF;
    border: 1px solid #3B82F6;
}
QPushButton#ChipBtn {
    background-color: #172554;
    color: #93C5FD;
    border: 1px solid #1E3A8A;
    border-radius: 10px;
    padding: 3px 9px;
    font-size: 11px;
}
QPushButton#ChipBtn:hover {
    background-color: #1E3A8A;
    color: #FFFFFF;
}
QListWidget {
    background-color: #0F172A;
    color: #F8FAFC;
    border: 1px solid #1E293B;
    border-radius: 8px;
    outline: none;
    padding: 4px;
    font-size: 12px;
}
QListWidget::item {
    padding: 6px 6px;
    border-radius: 6px;
    margin: 1px 0px;
}
QListWidget::item:selected {
    background-color: #1E3A8A;
    color: #FFFFFF;
}
QListWidget::item:hover:!selected {
    background-color: #1E293B;
}
QTextBrowser {
    background-color: #0F172A;
    color: #F8FAFC;
    border: 1px solid #1E293B;
    border-radius: 8px;
    padding: 10px;
    font-size: 13px;
    selection-background-color: #2563EB;
}
QTableWidget {
    background-color: #0F172A;
    alternate-background-color: #162033;
    color: #F8FAFC;
    gridline-color: #1E293B;
    border: 1px solid #1E293B;
    border-radius: 8px;
    font-size: 12px;
}
QHeaderView::section {
    background-color: #1E293B;
    color: #94A3B8;
    font-weight: 700;
    font-size: 11px;
    padding: 5px 6px;
    border: none;
    border-right: 1px solid #0F172A;
    border-bottom: 1px solid #334155;
}
QTabWidget::pane {
    border: 1px solid #1E293B;
    border-radius: 8px;
    background-color: #0F172A;
}
QTabBar::tab {
    background-color: #111827;
    color: #94A3B8;
    padding: 5px 11px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    font-size: 11px;
    font-weight: 600;
}
QTabBar::tab:selected {
    background-color: #1E293B;
    color: #F8FAFC;
}
QScrollArea {
    border: none;
    background-color: transparent;
}
QFrame#ColumnCard {
    background-color: #0F172A;
    border: 1px solid #1E293B;
    border-radius: 9px;
}
QFrame#StatusStrip {
    background-color: #111827;
    border: 1px solid #1E293B;
    border-radius: 8px;
}
QCheckBox {
    color: #CBD5E1;
    font-size: 12px;
    spacing: 6px;
}
QSplitter::handle {
    background-color: #1E293B;
    width: 3px;
    border-radius: 1px;
}
"""


def _md_to_html(text: str) -> str:
    """Lightweight Markdown-to-HTML converter for clean answer display."""
    escaped = html.escape(text or "")
    # Bold **...**
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    # Inline code `...`
    escaped = re.sub(
        r"`([^`]+)`",
        r"<code style='background:#1E293B;color:#38BDF8;padding:1px 4px;border-radius:3px;'>\1</code>",
        escaped,
    )
    lines = escaped.splitlines()
    out: List[str] = []
    in_list = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("- ", "• ", "* ")):
            if not in_list:
                out.append("<ul style='margin:4px 0 6px 18px;padding:0;'>")
                in_list = True
            out.append(f"<li style='margin:2px 0;'>{stripped[2:]}</li>")
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            if stripped:
                out.append(f"<p style='margin:4px 0 8px 0;line-height:1.45;'>{line}</p>")
    if in_list:
        out.append("</ul>")
    return "".join(out)


def _format_node_inspector_html(details: Dict[str, Any]) -> str:
    ntype = details.get("type", "Node")
    name = details.get("name") or details.get("id", "")
    nid = details.get("id", "")
    color_hex = get_node_type_color(ntype, details.get("properties")).name()

    parts = [
        f"<div style='margin-bottom:8px;'>"
        f"<span style='background:{color_hex};color:#0B1120;font-weight:700;font-size:11px;"
        f"padding:2px 7px;border-radius:4px;'>{html.escape(ntype)}</span> "
        f"<span style='font-size:15px;font-weight:700;color:#F8FAFC;'>{html.escape(str(name))}</span>"
        f"<div style='color:#64748B;font-size:11px;margin-top:2px;'>id: {html.escape(str(nid))}</div>"
        f"</div>"
    ]

    props = clean_props(details.get("properties"))
    # Include body_text / text snippet if present
    raw_props = details.get("properties") or {}
    if isinstance(raw_props, dict):
        for body_key in ("body_text", "text", "description", "summary"):
            if raw_props.get(body_key) and body_key not in props:
                val = str(raw_props[body_key])
                props[body_key] = val[:400] + ("…" if len(val) > 400 else "")

    if props:
        parts.append("<div style='color:#94A3B8;font-size:11px;font-weight:700;margin:8px 0 4px 0;'>PROPERTIES</div>")
        parts.append("<table style='width:100%;border-collapse:collapse;font-size:12px;'>")
        for k, v in list(props.items())[:18]:
            v_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            if len(v_str) > 220:
                v_str = v_str[:220] + "…"
            parts.append(
                f"<tr>"
                f"<td style='color:#94A3B8;padding:2px 8px 2px 0;vertical-align:top;white-space:nowrap;'>{html.escape(str(k))}</td>"
                f"<td style='color:#E2E8F0;padding:2px 0;'>{html.escape(v_str)}</td>"
                f"</tr>"
            )
        parts.append("</table>")

    outgoing = details.get("outgoing") or []
    incoming = details.get("incoming") or []
    if outgoing or incoming:
        parts.append(
            f"<div style='color:#94A3B8;font-size:11px;font-weight:700;margin:10px 0 4px 0;'>"
            f"CONNECTIONS ({len(outgoing)} out, {len(incoming)} in)</div>"
        )
        for e in outgoing[:20]:
            nc = get_node_type_color(e["target_type"]).name()
            parts.append(
                f"<div style='margin:2px 0;font-size:12px;'>"
                f"<span style='color:#38BDF8;'>──[:{html.escape(e['relation'])}]──►</span> "
                f"<a href='node:{html.escape(e['target_id'])}' style='color:{nc};text-decoration:none;font-weight:600;'>"
                f"[{html.escape(e['target_type'])}] {html.escape(e['target_name'])}</a>"
                f"</div>"
            )
        for e in incoming[:20]:
            nc = get_node_type_color(e["source_type"]).name()
            parts.append(
                f"<div style='margin:2px 0;font-size:12px;'>"
                f"<span style='color:#A78BFA;'>◄──[:{html.escape(e['relation'])}]──</span> "
                f"<a href='node:{html.escape(e['source_id'])}' style='color:{nc};text-decoration:none;font-weight:600;'>"
                f"[{html.escape(e['source_type'])}] {html.escape(e['source_name'])}</a>"
                f"</div>"
            )

    return "".join(parts)


# ---------------------------------------------------------------------------
# Background Worker for NL Q&A
# ---------------------------------------------------------------------------

class NLQueryWorker(QThread):
    status_updated = Signal(int, str, str)  # run_id, stage, detail
    finished_result = Signal(int, object)   # run_id, NLQueryResult

    def __init__(
        self,
        run_id: int,
        db_path: str,
        query: str,
        pinned_seed_ids: Optional[List[str]] = None,
        allow_short_circuit: bool = True,
    ):
        super().__init__()
        self.run_id = run_id
        self.db_path = db_path
        self.query = query
        self.pinned_seed_ids = pinned_seed_ids
        self.allow_short_circuit = allow_short_circuit
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        res = run_nl_query(
            self.db_path,
            self.query,
            pinned_seed_ids=self.pinned_seed_ids,
            allow_short_circuit=self.allow_short_circuit,
            on_status=lambda stage, detail: self.status_updated.emit(self.run_id, stage, detail),
            cancel_event=self.cancel_event,
        )
        self.finished_result.emit(self.run_id, res)


# ---------------------------------------------------------------------------
# Single-Instance IPC Listener
# ---------------------------------------------------------------------------

class ToggleSocketListener(QObject):
    close_requested = Signal()

    def __init__(self, sock_path: str):
        super().__init__()
        self.sock_path = sock_path
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.sock_path)
        self._sock.listen(5)
        self._sock.settimeout(0.5)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
                with conn:
                    data = conn.recv(64).decode("utf-8", errors="ignore").strip()
                    if data in ("close", "toggle"):
                        conn.sendall(b"ok")
                        self.close_requested.emit()
                        return
            except socket.timeout:
                continue
            except OSError:
                break

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass


def try_toggle_existing() -> bool:
    """If another Spotlight window is already open, tell it to close and return True."""
    if not os.path.exists(SOCKET_PATH):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.connect(SOCKET_PATH)
            s.sendall(b"toggle")
            resp = s.recv(16)
            return resp == b"ok"
    except OSError:
        try:
            os.unlink(SOCKET_PATH)
        except OSError:
            pass
        return False


# ---------------------------------------------------------------------------
# Cascading Spreading Activation Column Widget
# ---------------------------------------------------------------------------

class CascadeColumnWidget(QFrame):
    selection_changed = Signal(int)       # column index
    node_focused = Signal(str)            # node_id

    def __init__(self, col_index: int, title: str, subtitle: str = ""):
        super().__init__()
        self.col_index = col_index
        self.setObjectName("ColumnCard")
        self.setFixedWidth(285)
        self._updating = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr = QHBoxLayout()
        self.lbl_title = QLabel(title)
        self.lbl_title.setObjectName("SectionTitle")
        hdr.addWidget(self.lbl_title)
        hdr.addStretch()
        self.lbl_count = QLabel(subtitle)
        self.lbl_count.setObjectName("MutedLabel")
        hdr.addWidget(self.lbl_count)
        layout.addLayout(hdr)

        self.list_widget = QListWidget()
        self.list_widget.itemChanged.connect(self._on_item_changed)
        self.list_widget.currentItemChanged.connect(self._on_current_changed)
        layout.addWidget(self.list_widget)

    def populate(self, nodes: List[Dict[str, Any]], prechecked_ids: Optional[set] = None) -> None:
        self._updating = True
        prechecked = prechecked_ids or set()
        self.list_widget.clear()
        for n in nodes:
            nid = n["id"]
            ntype = n.get("type", "Node")
            name = n.get("name") or nid
            meta_bits = []
            if "degree" in n:
                meta_bits.append(f"d={n['degree']}")
            if "depth" in n:
                meta_bits.append(f"hop {n['depth']}")
            if "score" in n:
                meta_bits.append(f"{n['score']:.2f}")
            meta_str = f"  ({', '.join(meta_bits)})" if meta_bits else ""
            label = f"[{ntype}] {name}{meta_str}"

            item = QListWidgetItem(label)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable | Qt.ItemIsEnabled)
            item.setCheckState(Qt.Checked if nid in prechecked else Qt.Unchecked)
            item.setData(Qt.UserRole, n)
            color = get_node_type_color(ntype)
            item.setForeground(QBrush(color.lighter(135)))
            path_tip = n.get("path") or ""
            if path_tip:
                item.setToolTip(f"{name}\nPath: {path_tip}")
            self.list_widget.addItem(item)

        self.lbl_count.setText(f"{len(nodes)} node{'s' if len(nodes) != 1 else ''}")
        self._updating = False

    def checked_ids(self) -> List[str]:
        ids: List[str] = []
        for i in range(self.list_widget.count()):
            it = self.list_widget.item(i)
            if it.checkState() == Qt.Checked:
                data = it.data(Qt.UserRole)
                if data and data.get("id"):
                    ids.append(data["id"])
        return ids

    def _on_item_changed(self, _item: QListWidgetItem) -> None:
        if not self._updating:
            self.selection_changed.emit(self.col_index)

    def _on_current_changed(self, current: Optional[QListWidgetItem], _prev: Optional[QListWidgetItem]) -> None:
        if current:
            data = current.data(Qt.UserRole)
            if data and data.get("id"):
                self.node_focused.emit(data["id"])


# ---------------------------------------------------------------------------
# Main Spotlight Window
# ---------------------------------------------------------------------------

class GraphSpotlightWindow(QWidget):
    MODE_ASK = 0
    MODE_CASCADE = 1
    MODE_CONNECT = 2
    MODE_CYPHER = 3

    def __init__(self, db_path: str = DEFAULT_DB):
        super().__init__()
        self.db_path = db_path
        self.engine = GraphEngine(db_path, read_only=True)

        # State
        self._current_mode = self.MODE_ASK
        self._fts_hits: List[Dict[str, Any]] = []
        self._pinned_seed_ids: List[str] = []
        self._updating_ask_list = False
        self._active_worker: Optional[NLQueryWorker] = None
        self._run_counter = 0
        self._last_ai_query: Optional[str] = None
        self._last_ai_result: Optional[NLQueryResult] = None
        self._run_started_at: float = 0.0
        self._drag_pos = None

        # Cascade state
        self._cascade_columns: List[CascadeColumnWidget] = []

        # Connect state
        self._connect_from_id: Optional[str] = None
        self._connect_to_id: Optional[str] = None

        # Timers
        self._fts_timer = QTimer(self)
        self._fts_timer.setSingleShot(True)
        self._fts_timer.setInterval(85)
        self._fts_timer.timeout.connect(self._run_live_fts)

        self._seed_rerun_timer = QTimer(self)
        self._seed_rerun_timer.setSingleShot(True)
        self._seed_rerun_timer.setInterval(350)
        self._seed_rerun_timer.timeout.connect(self._rerun_ai_with_pinned_seeds)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(200)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)

        # Window flags — frameless floating Spotlight overlay
        self.setWindowTitle("Graph Spotlight")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(1060, 640)

        self._build_ui()
        self._setup_shortcuts()
        self._center_on_screen()

        # Single-instance socket listener
        self._ipc = ToggleSocketListener(SOCKET_PATH)
        self._ipc.close_requested.connect(self.close)
        self._ipc.start()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.root_container = QWidget()
        self.root_container.setObjectName("RootContainer")
        self.root_container.setStyleSheet(STYLESHEET)
        outer.addWidget(self.root_container)

        main_layout = QVBoxLayout(self.root_container)
        main_layout.setContentsMargins(14, 14, 14, 10)
        main_layout.setSpacing(10)

        # --- Top Search Bar + Mode Selector ---
        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("SearchInput")
        self.search_input.setPlaceholderText("Ask your graph anything, or type keywords for instant FTS...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self._on_submit)
        self.search_input.installEventFilter(self)
        top_bar.addWidget(self.search_input, stretch=1)

        # Mode selector buttons
        mode_frame = QFrame()
        mode_frame.setStyleSheet("background:#111827; border:1px solid #1E293B; border-radius:9px; padding:2px;")
        mode_layout = QHBoxLayout(mode_frame)
        mode_layout.setContentsMargins(3, 3, 3, 3)
        mode_layout.setSpacing(2)

        self.mode_buttons: List[QPushButton] = []
        mode_specs = [
            ("Ask AI", "Ctrl+1 — Natural language Q&A (Qwen + FTS seed pinning)"),
            ("Cascade SA", "Ctrl+2 — Cascading Spreading Activation (Miller Columns)"),
            ("Connect", "Ctrl+3 — Shortest paths between two entities"),
            ("Cypher", "Ctrl+4 — Direct openCypher query"),
        ]
        for idx, (label, tip) in enumerate(mode_specs):
            btn = QPushButton(label)
            btn.setObjectName("ModeBtn")
            btn.setToolTip(tip)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _=False, i=idx: self._set_mode(i))
            mode_layout.addWidget(btn)
            self.mode_buttons.append(btn)
        top_bar.addWidget(mode_frame)

        self.btn_run = QPushButton("Run ↵")
        self.btn_run.setObjectName("PrimaryBtn")
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.clicked.connect(self._on_submit)
        top_bar.addWidget(self.btn_run)

        main_layout.addLayout(top_bar)

        # --- Main Stacked Content ---
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_ask_page())
        self.stack.addWidget(self._build_cascade_page())
        self.stack.addWidget(self._build_connect_page())
        self.stack.addWidget(self._build_cypher_page())
        main_layout.addWidget(self.stack, stretch=1)

        # --- Footer Bar ---
        footer = QHBoxLayout()
        footer.setSpacing(10)
        lbl_hints = QLabel(
            "Enter: Run   •   ☑ Check nodes to pin seeds & restart AI   •   Ctrl+1..4: Switch mode   •   Esc: Close"
        )
        lbl_hints.setObjectName("MutedLabel")
        footer.addWidget(lbl_hints)
        footer.addStretch()

        btn_explorer = QPushButton("Open Graph Explorer")
        btn_explorer.setCursor(Qt.PointingHandCursor)
        btn_explorer.clicked.connect(self._launch_explorer)
        footer.addWidget(btn_explorer)

        btn_close = QPushButton("Close")
        btn_close.setCursor(Qt.PointingHandCursor)
        btn_close.clicked.connect(self.close)
        footer.addWidget(btn_close)

        main_layout.addLayout(footer)
        self._set_mode(self.MODE_ASK)

    # --- Page 1: Ask AI (Split Left FTS / Right Answer & Inspector) ---

    def _build_ask_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)

        splitter = QSplitter(Qt.Horizontal)

        # Left Panel: FTS Matches + Seed Pinning
        left = QWidget()
        l_lay = QVBoxLayout(left)
        l_lay.setContentsMargins(0, 0, 6, 0)
        l_lay.setSpacing(6)

        l_hdr = QHBoxLayout()
        self.lbl_fts_title = QLabel("FTS MATCHES")
        self.lbl_fts_title.setObjectName("SectionTitle")
        l_hdr.addWidget(self.lbl_fts_title)
        l_hdr.addStretch()

        self.combo_ask_sort = QComboBox()
        self.combo_ask_sort.addItems(["Sort: Specificity", "Sort: Fewest Edges"])
        self.combo_ask_sort.currentIndexChanged.connect(self._render_ask_fts_list)
        l_hdr.addWidget(self.combo_ask_sort)
        l_lay.addLayout(l_hdr)

        # Pinned seeds bar
        pin_bar = QHBoxLayout()
        self.lbl_pinned = QLabel("Check nodes to pin as SA context seeds")
        self.lbl_pinned.setObjectName("MutedLabel")
        pin_bar.addWidget(self.lbl_pinned)
        pin_bar.addStretch()

        self.btn_clear_pins = QPushButton("Clear")
        self.btn_clear_pins.setVisible(False)
        self.btn_clear_pins.setStyleSheet("padding:2px 8px;font-size:11px;")
        self.btn_clear_pins.clicked.connect(self._clear_pinned_seeds)
        pin_bar.addWidget(self.btn_clear_pins)
        l_lay.addLayout(pin_bar)

        self.list_ask_fts = QListWidget()
        self.list_ask_fts.itemChanged.connect(self._on_ask_fts_item_checked)
        self.list_ask_fts.currentItemChanged.connect(self._on_ask_fts_current_changed)
        l_lay.addWidget(self.list_ask_fts, stretch=1)

        splitter.addWidget(left)

        # Right Panel: Live AI Answer + Details + Node Preview
        right = QWidget()
        r_lay = QVBoxLayout(right)
        r_lay.setContentsMargins(6, 0, 0, 0)
        r_lay.setSpacing(8)

        # Status strip
        status_strip = QFrame()
        status_strip.setObjectName("StatusStrip")
        st_lay = QHBoxLayout(status_strip)
        st_lay.setContentsMargins(10, 6, 10, 6)
        st_lay.setSpacing(8)

        self.lbl_stage = QLabel("READY")
        self.lbl_stage.setStyleSheet(
            "background:#1E293B;color:#38BDF8;font-weight:700;font-size:11px;padding:2px 8px;border-radius:4px;"
        )
        st_lay.addWidget(self.lbl_stage)

        self.lbl_status_detail = QLabel("Type to search FTS immediately, or press Enter to ask Qwen AI.")
        self.lbl_status_detail.setObjectName("MutedLabel")
        st_lay.addWidget(self.lbl_status_detail, stretch=1)

        self.lbl_elapsed = QLabel("")
        self.lbl_elapsed.setObjectName("MutedLabel")
        st_lay.addWidget(self.lbl_elapsed)

        self.btn_cancel_ai = QPushButton("Cancel")
        self.btn_cancel_ai.setObjectName("DangerBtn")
        self.btn_cancel_ai.setVisible(False)
        self.btn_cancel_ai.clicked.connect(self._cancel_active_ai)
        st_lay.addWidget(self.btn_cancel_ai)

        self.btn_copy_answer = QPushButton("Copy")
        self.btn_copy_answer.setVisible(False)
        self.btn_copy_answer.clicked.connect(self._copy_ai_answer)
        st_lay.addWidget(self.btn_copy_answer)

        r_lay.addWidget(status_strip)

        # Main answer / node inspector browser
        self.answer_browser = QTextBrowser()
        self.answer_browser.setOpenExternalLinks(False)
        self.answer_browser.setOpenLinks(False)
        self.answer_browser.anchorClicked.connect(self._on_inspector_link_clicked)
        self.answer_browser.setHtml(
            "<div style='color:#64748B;padding:24px;text-align:center;'>"
            "<div style='font-size:15px;color:#94A3B8;font-weight:600;margin-bottom:6px;'>Graph Spotlight</div>"
            "Start typing to see instant FTS matches on the left.<br>"
            "Click any match to inspect it, check matches to pin them as spreading activation seeds, "
            "or press <b>Enter</b> to run the full AI Text2Cypher query."
            "</div>"
        )
        r_lay.addWidget(self.answer_browser, stretch=3)

        # Collapsible details drawer
        details_hdr = QHBoxLayout()
        self.btn_toggle_details = QPushButton("▸ Show Query Details (Cypher, Rows & SA Context)")
        self.btn_toggle_details.setStyleSheet("text-align:left;padding:4px 8px;font-size:11px;color:#94A3B8;")
        self.btn_toggle_details.clicked.connect(self._toggle_details_drawer)
        details_hdr.addWidget(self.btn_toggle_details)
        r_lay.addLayout(details_hdr)

        self.details_tabs = QTabWidget()
        self.details_tabs.setVisible(False)
        self.details_tabs.setMaximumHeight(210)

        self.txt_generated_cypher = QPlainTextEdit()
        self.txt_generated_cypher.setReadOnly(True)
        self.txt_generated_cypher.setStyleSheet("font-family: monospace; font-size: 11px;")
        self.details_tabs.addTab(self.txt_generated_cypher, "Cypher")

        self.table_ai_rows = QTableWidget()
        self.table_ai_rows.setAlternatingRowColors(True)
        self.details_tabs.addTab(self.table_ai_rows, "Rows")

        self.table_ai_context = QTableWidget(0, 4)
        self.table_ai_context.setAlternatingRowColors(True)
        self.table_ai_context.setHorizontalHeaderLabels(["Type", "Name", "Depth", "Path"])
        self.details_tabs.addTab(self.table_ai_context, "SA Context")

        r_lay.addWidget(self.details_tabs, stretch=2)

        splitter.addWidget(right)
        splitter.setSizes([380, 640])
        layout.addWidget(splitter)
        return page

    # --- Page 2: Cascading Spreading Activation (Miller Columns) ---

    def _build_cascade_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # Controls bar
        ctrl = QHBoxLayout()
        ctrl.setSpacing(10)

        self.chk_cascade_union = QCheckBox("Union with previous columns' selections")
        self.chk_cascade_union.setChecked(True)
        self.chk_cascade_union.stateChanged.connect(lambda _: self._rebuild_cascade_from(0))
        ctrl.addWidget(self.chk_cascade_union)

        ctrl.addWidget(QLabel("Hops:"))
        self.spin_cascade_hops = QSpinBox()
        self.spin_cascade_hops.setRange(1, 4)
        self.spin_cascade_hops.setValue(2)
        self.spin_cascade_hops.valueChanged.connect(lambda _: self._rebuild_cascade_from(0))
        ctrl.addWidget(self.spin_cascade_hops)

        self.combo_cascade_sort = QComboBox()
        self.combo_cascade_sort.addItems(["Col 1: Specificity", "Col 1: Fewest Edges"])
        self.combo_cascade_sort.currentIndexChanged.connect(self._populate_cascade_col0)
        ctrl.addWidget(self.combo_cascade_sort)

        ctrl.addStretch()

        self.btn_cascade_to_ai = QPushButton("Ask AI with selected (0) →")
        self.btn_cascade_to_ai.setObjectName("PrimaryBtn")
        self.btn_cascade_to_ai.setEnabled(False)
        self.btn_cascade_to_ai.clicked.connect(self._send_cascade_to_ai)
        ctrl.addWidget(self.btn_cascade_to_ai)

        btn_reset = QPushButton("Reset")
        btn_reset.clicked.connect(self._reset_cascade)
        ctrl.addWidget(btn_reset)

        layout.addLayout(ctrl)

        # Horizontal Miller Columns scroll area
        self.cascade_scroll = QScrollArea()
        self.cascade_scroll.setWidgetResizable(True)
        self.cascade_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.cascade_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.cascade_container = QWidget()
        self.cascade_columns_layout = QHBoxLayout(self.cascade_container)
        self.cascade_columns_layout.setContentsMargins(0, 0, 0, 4)
        self.cascade_columns_layout.setSpacing(10)
        self.cascade_columns_layout.addStretch()

        self.cascade_scroll.setWidget(self.cascade_container)
        layout.addWidget(self.cascade_scroll, stretch=3)

        # Bottom preview strip for focused node
        self.cascade_preview = QTextBrowser()
        self.cascade_preview.setMaximumHeight(165)
        self.cascade_preview.setOpenLinks(False)
        self.cascade_preview.anchorClicked.connect(self._on_cascade_preview_link)
        self.cascade_preview.setHtml(
            "<div style='color:#64748B;padding:10px;'>"
            "Type keywords above to populate Column 1 (FTS). Check one or more nodes to cascade Spreading Activation "
            "into Column 2, then keep multi-selecting to drill deeper!"
            "</div>"
        )
        layout.addWidget(self.cascade_preview, stretch=1)

        # Initialize Column 0
        self._ensure_cascade_column(0, "1. FTS SEEDS")
        return page

    # --- Page 3: Connect (Shortest Paths) ---

    def _build_connect_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        pickers = QHBoxLayout()
        pickers.setSpacing(10)

        # From picker
        from_box = QVBoxLayout()
        from_box.addWidget(QLabel("FROM ENTITY"))
        self.input_from = QLineEdit()
        self.input_from.setPlaceholderText("Search starting person / entity...")
        self.input_from.textChanged.connect(lambda t: self._search_connect_list(t, self.list_from))
        from_box.addWidget(self.input_from)
        self.list_from = QListWidget()
        self.list_from.setMaximumHeight(150)
        self.list_from.currentItemChanged.connect(self._on_from_selected)
        from_box.addWidget(self.list_from)
        pickers.addLayout(from_box)

        # To picker
        to_box = QVBoxLayout()
        to_box.addWidget(QLabel("TO ENTITY"))
        self.input_to = QLineEdit()
        self.input_to.setPlaceholderText("Search target person / entity...")
        self.input_to.textChanged.connect(lambda t: self._search_connect_list(t, self.list_to))
        to_box.addWidget(self.input_to)
        self.list_to = QListWidget()
        self.list_to.setMaximumHeight(150)
        self.list_to.currentItemChanged.connect(self._on_to_selected)
        to_box.addWidget(self.list_to)
        pickers.addLayout(to_box)

        layout.addLayout(pickers)

        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("Max Hops:"))
        self.spin_path_hops = QSpinBox()
        self.spin_path_hops.setRange(1, 5)
        self.spin_path_hops.setValue(4)
        ctrl.addWidget(self.spin_path_hops)
        ctrl.addStretch()
        btn_find = QPushButton("Find Shortest Paths")
        btn_find.setObjectName("PrimaryBtn")
        btn_find.clicked.connect(self._run_connect_paths)
        ctrl.addWidget(btn_find)
        layout.addLayout(ctrl)

        self.connect_results = QTextBrowser()
        self.connect_results.setOpenLinks(False)
        self.connect_results.anchorClicked.connect(self._on_connect_link_clicked)
        self.connect_results.setHtml(
            "<div style='color:#64748B;padding:18px;text-align:center;'>"
            "Pick two entities above (or type <code>Alice -&gt; Bob</code> in the top bar and press Enter) "
            "to find the shortest connection paths between them."
            "</div>"
        )
        layout.addWidget(self.connect_results, stretch=1)
        return page

    # --- Page 4: Direct Cypher ---

    def _build_cypher_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        chips = QHBoxLayout()
        chips.setSpacing(6)
        lbl_q = QLabel("Quick:")
        lbl_q.setObjectName("MutedLabel")
        chips.addWidget(lbl_q)

        templates = [
            ("People", "MATCH (p:Person) RETURN p.name, p.id LIMIT 25"),
            ("Calendar", "MATCH (e:CalendarEvent) RETURN e.name, e.properties LIMIT 25"),
            ("Recent Emails", "MATCH (m:EmailMessage) RETURN m.name, m.properties LIMIT 25"),
            ("QueryFunctions", "MATCH (f:QueryFunction) RETURN f.id, f.name LIMIT 40"),
        ]
        for label, q_str in templates:
            b = QPushButton(label)
            b.setObjectName("ChipBtn")
            b.clicked.connect(lambda _=False, q=q_str: self._insert_cypher_template(q))
            chips.addWidget(b)
        chips.addStretch()

        self.lbl_cypher_status = QLabel("Ctrl+Enter or Run to execute")
        self.lbl_cypher_status.setObjectName("MutedLabel")
        chips.addWidget(self.lbl_cypher_status)

        btn_copy_json = QPushButton("Copy JSON")
        btn_copy_json.clicked.connect(self._copy_cypher_json)
        chips.addWidget(btn_copy_json)
        layout.addLayout(chips)

        self.cypher_editor = QPlainTextEdit()
        self.cypher_editor.setMaximumHeight(95)
        self.cypher_editor.setPlaceholderText("MATCH (p:Person)-[r]->(x) RETURN p.name, type(r), x.name LIMIT 25")
        self.cypher_editor.setStyleSheet("font-family: monospace; font-size: 13px;")
        layout.addWidget(self.cypher_editor)

        self.table_cypher = QTableWidget()
        self.table_cypher.setAlternatingRowColors(True)
        self.table_cypher.setSelectionBehavior(QAbstractItemView.SelectRows)
        layout.addWidget(self.table_cypher, stretch=1)
        self._last_cypher_rows: List[Dict[str, Any]] = []
        return page

    # ------------------------------------------------------------------
    # Shortcuts & Window Geometry
    # ------------------------------------------------------------------

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Escape"), self).activated.connect(self.close)
        QShortcut(QKeySequence("Ctrl+1"), self).activated.connect(lambda: self._set_mode(self.MODE_ASK))
        QShortcut(QKeySequence("Ctrl+2"), self).activated.connect(lambda: self._set_mode(self.MODE_CASCADE))
        QShortcut(QKeySequence("Ctrl+3"), self).activated.connect(lambda: self._set_mode(self.MODE_CONNECT))
        QShortcut(QKeySequence("Ctrl+4"), self).activated.connect(lambda: self._set_mode(self.MODE_CYPHER))
        QShortcut(QKeySequence("Ctrl+L"), self).activated.connect(self._focus_search)
        QShortcut(QKeySequence("Ctrl+Return"), self).activated.connect(self._on_submit)

    def _center_on_screen(self) -> None:
        screen = QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + int(geo.height() * 0.12)
        self.move(x, y)

    def _focus_search(self) -> None:
        self.search_input.setFocus()
        self.search_input.selectAll()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.raise_()
        self.activateWindow()
        self.search_input.setFocus()

    def closeEvent(self, event) -> None:
        self._cancel_active_ai()
        self._ipc.stop()
        try:
            self.engine.close()
        except Exception:
            pass
        super().closeEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and event.position().y() < 64:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_pos = None
        super().mouseReleaseEvent(event)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.search_input and event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Down and self._current_mode == self.MODE_ASK and self.list_ask_fts.count() > 0:
                self.list_ask_fts.setFocus()
                if self.list_ask_fts.currentRow() < 0:
                    self.list_ask_fts.setCurrentRow(0)
                return True
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------------
    # Mode Switching & Search Dispatch
    # ------------------------------------------------------------------

    def _set_mode(self, mode: int) -> None:
        self._current_mode = mode
        self.stack.setCurrentIndex(mode)
        for idx, btn in enumerate(self.mode_buttons):
            btn.setProperty("active", idx == mode)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        placeholders = {
            self.MODE_ASK: "Ask your graph anything, or type keywords for instant FTS...",
            self.MODE_CASCADE: "Type keywords for Column 1 FTS seeds, then multi-select to cascade SA...",
            self.MODE_CONNECT: "Type 'Entity A -> Entity B' or use the From / To search boxes below...",
            self.MODE_CYPHER: "Enter an openCypher query (or use the multi-line editor below)...",
        }
        self.search_input.setPlaceholderText(placeholders.get(mode, ""))

        if mode == self.MODE_CASCADE and self.search_input.text().strip():
            self._populate_cascade_col0()
        elif mode == self.MODE_ASK and self.search_input.text().strip():
            self._render_ask_fts_list()

    def _on_search_text_changed(self, text: str) -> None:
        if self._current_mode in (self.MODE_ASK, self.MODE_CASCADE):
            self._fts_timer.start()
        elif self._current_mode == self.MODE_CYPHER:
            if text.strip() and not self.cypher_editor.hasFocus():
                self.cypher_editor.setPlainText(text)

    def _on_submit(self) -> None:
        q = self.search_input.text().strip()
        if self._current_mode == self.MODE_ASK:
            if not q:
                return
            self._start_ai_query(q, pinned_seeds=list(self._pinned_seed_ids) or None)
        elif self._current_mode == self.MODE_CASCADE:
            self._run_live_fts()
        elif self._current_mode == self.MODE_CONNECT:
            if "->" in q or "," in q:
                parts = re.split(r"->|,", q, maxsplit=1)
                if len(parts) == 2:
                    self.input_from.setText(parts[0].strip())
                    self.input_to.setText(parts[1].strip())
                    if self.list_from.count() > 0:
                        self.list_from.setCurrentRow(0)
                    if self.list_to.count() > 0:
                        self.list_to.setCurrentRow(0)
            self._run_connect_paths()
        elif self._current_mode == self.MODE_CYPHER:
            cypher = self.cypher_editor.toPlainText().strip() or q
            if cypher:
                self._run_direct_cypher(cypher)

    # ------------------------------------------------------------------
    # Live FTS (Shared by Ask AI & Cascade SA)
    # ------------------------------------------------------------------

    def _run_live_fts(self) -> None:
        q = self.search_input.text().strip()
        if not q:
            self._fts_hits = []
            self._render_ask_fts_list()
            if self._cascade_columns:
                self._cascade_columns[0].populate([])
                self._prune_cascade_after(0)
            return

        self._fts_hits = search_fts_ranked(self.engine, q, limit=35, include_schema=False)
        if self._current_mode == self.MODE_ASK:
            self._render_ask_fts_list()
        elif self._current_mode == self.MODE_CASCADE:
            self._populate_cascade_col0()

    def _sorted_fts_hits(self, sort_idx: int) -> List[Dict[str, Any]]:
        if sort_idx == 1:  # Fewest edges first (non-zero first, then 0)
            return sorted(
                self._fts_hits,
                key=lambda h: (1 if h.get("degree", 0) == 0 else 0, h.get("degree", 999999), -h.get("score", 0.0)),
            )
        return list(self._fts_hits)

    # ------------------------------------------------------------------
    # Mode 1: Ask AI Logic
    # ------------------------------------------------------------------

    def _render_ask_fts_list(self) -> None:
        self._updating_ask_list = True
        pinned_set = set(self._pinned_seed_ids)
        self.list_ask_fts.clear()
        hits = self._sorted_fts_hits(self.combo_ask_sort.currentIndex())

        for h in hits:
            nid = h["id"]
            ntype = h.get("type", "Node")
            name = h.get("name") or nid
            deg = h.get("degree", 0)
            label = f"[{ntype}] {name}  (d={deg})"

            item = QListWidgetItem(label)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable | Qt.ItemIsEnabled)
            item.setCheckState(Qt.Checked if nid in pinned_set else Qt.Unchecked)
            item.setData(Qt.UserRole, h)
            color = get_node_type_color(ntype)
            item.setForeground(QBrush(color.lighter(135)))
            self.list_ask_fts.addItem(item)

        self.lbl_fts_title.setText(f"FTS MATCHES ({len(hits)})")
        self._updating_ask_list = False

    def _on_ask_fts_item_checked(self, _item: QListWidgetItem) -> None:
        if self._updating_ask_list:
            return
        checked: List[str] = []
        for i in range(self.list_ask_fts.count()):
            it = self.list_ask_fts.item(i)
            if it.checkState() == Qt.Checked:
                h = it.data(Qt.UserRole)
                if h and h.get("id"):
                    checked.append(h["id"])
        self._pinned_seed_ids = checked
        self._update_pinned_banner()

        # If an AI query is running or has already run for the current input, restart it with the new seeds!
        q = self.search_input.text().strip()
        if q and (self._active_worker is not None or self._last_ai_query == q):
            self._seed_rerun_timer.start()

    def _update_pinned_banner(self) -> None:
        n = len(self._pinned_seed_ids)
        if n > 0:
            self.lbl_pinned.setText(f"📌 {n} seed node{'s' if n != 1 else ''} pinned for SA context")
            self.lbl_pinned.setStyleSheet("color:#38BDF8;font-size:11px;font-weight:600;")
            self.btn_clear_pins.setVisible(True)
        else:
            self.lbl_pinned.setText("Check nodes to pin as SA context seeds")
            self.lbl_pinned.setStyleSheet("color:#94A3B8;font-size:11px;")
            self.btn_clear_pins.setVisible(False)

    def _clear_pinned_seeds(self) -> None:
        self._pinned_seed_ids = []
        self._update_pinned_banner()
        self._render_ask_fts_list()
        q = self.search_input.text().strip()
        if q and (self._active_worker is not None or self._last_ai_query == q):
            self._seed_rerun_timer.start()

    def _rerun_ai_with_pinned_seeds(self) -> None:
        q = self.search_input.text().strip()
        if q:
            self._start_ai_query(q, pinned_seeds=list(self._pinned_seed_ids) or None)

    def _on_ask_fts_current_changed(self, current: Optional[QListWidgetItem], _prev: Optional[QListWidgetItem]) -> None:
        if not current or self._active_worker is not None:
            return
        # Show instant node inspector in right panel when no AI answer is currently active for this text
        if self._last_ai_query == self.search_input.text().strip() and self._last_ai_result is not None:
            return
        h = current.data(Qt.UserRole)
        if h and h.get("id"):
            self._show_node_in_browser(h["id"], self.answer_browser)

    def _show_node_in_browser(self, node_id: str, browser: QTextBrowser) -> None:
        details = get_node_details(self.engine, node_id)
        if details:
            browser.setHtml(_format_node_inspector_html(details))

    def _on_inspector_link_clicked(self, url) -> None:
        s = url.toString()
        if s.startswith("node:"):
            self._show_node_in_browser(s[5:], self.answer_browser)

    def _start_ai_query(self, query: str, pinned_seeds: Optional[List[str]] = None) -> None:
        self._cancel_active_ai()
        self._run_counter += 1
        run_id = self._run_counter
        self._last_ai_query = query
        self._last_ai_result = None
        self._run_started_at = time.time()

        self.lbl_stage.setText("RUNNING")
        self.lbl_stage.setStyleSheet(
            "background:#1E3A8A;color:#93C5FD;font-weight:700;font-size:11px;padding:2px 8px;border-radius:4px;"
        )
        seed_note = f" with {len(pinned_seeds)} pinned seed(s)" if pinned_seeds else ""
        self.lbl_status_detail.setText(f"Starting AI pipeline{seed_note}...")
        self.btn_cancel_ai.setVisible(True)
        self.btn_copy_answer.setVisible(False)
        self._elapsed_timer.start()

        self.answer_browser.setHtml(
            f"<div style='color:#94A3B8;padding:18px;'>"
            f"<div style='color:#38BDF8;font-weight:700;margin-bottom:6px;'>Querying knowledge graph{html.escape(seed_note)}…</div>"
            f"<div style='color:#64748B;'>Tip: Check or uncheck entities on the left at any time to restart with those exact spreading-activation seeds.</div>"
            f"</div>"
        )

        worker = NLQueryWorker(
            run_id=run_id,
            db_path=self.db_path,
            query=query,
            pinned_seed_ids=pinned_seeds,
            allow_short_circuit=True,
        )
        worker.status_updated.connect(self._on_ai_status)
        worker.finished_result.connect(self._on_ai_finished)
        self._active_worker = worker
        worker.start()

    def _cancel_active_ai(self) -> None:
        if self._active_worker is not None:
            self._active_worker.cancel()
            self._active_worker = None
        self._elapsed_timer.stop()
        self.btn_cancel_ai.setVisible(False)

    def _tick_elapsed(self) -> None:
        if self._active_worker is not None:
            self.lbl_elapsed.setText(f"{time.time() - self._run_started_at:.1f}s")

    def _on_ai_status(self, run_id: int, stage: str, detail: str) -> None:
        if run_id != self._run_counter:
            return
        self.lbl_stage.setText(stage.upper())
        self.lbl_status_detail.setText(detail)

    def _on_ai_finished(self, run_id: int, res: NLQueryResult) -> None:
        if run_id != self._run_counter:
            return
        self._active_worker = None
        self._elapsed_timer.stop()
        self.btn_cancel_ai.setVisible(False)

        if res.cancelled:
            self.lbl_stage.setText("CANCELLED")
            self.lbl_status_detail.setText("Query cancelled.")
            return

        self._last_ai_result = res
        self.lbl_elapsed.setText(f"{res.elapsed_s:.1f}s")

        if res.error and not res.answer:
            self.lbl_stage.setText("ERROR")
            self.lbl_stage.setStyleSheet(
                "background:#7F1D1D;color:#FECACA;font-weight:700;font-size:11px;padding:2px 8px;border-radius:4px;"
            )
            self.lbl_status_detail.setText(res.error)
            self.answer_browser.setHtml(
                f"<div style='color:#FCA5A5;padding:12px;'><b>Error:</b> {html.escape(res.error)}</div>"
            )
            return

        badge_text = "FAST ANSWER" if res.short_circuited else "ANSWERED"
        self.lbl_stage.setText(badge_text)
        self.lbl_stage.setStyleSheet(
            "background:#064E3B;color:#6EE7B7;font-weight:700;font-size:11px;padding:2px 8px;border-radius:4px;"
        )
        seed_info = f" • {len(res.used_seed_ids)} seed(s)" if res.used_seed_ids else ""
        self.lbl_status_detail.setText(f"{len(res.rows)} row(s){seed_info}")
        self.btn_copy_answer.setVisible(True)

        self.answer_browser.setHtml(_md_to_html(res.answer))
        self._populate_details_drawer(res)

    def _populate_details_drawer(self, res: NLQueryResult) -> None:
        self.txt_generated_cypher.setPlainText(
            res.cypher or "(Fast short-circuit from spreading activation — no Cypher needed)"
        )
        self._fill_table(self.table_ai_rows, res.columns, res.rows)
        self.details_tabs.setTabText(1, f"Rows ({len(res.rows)})")

        anchors = res.data_anchors
        self.table_ai_context.setRowCount(len(anchors))
        for i, a in enumerate(anchors):
            self.table_ai_context.setItem(i, 0, QTableWidgetItem(str(a.get("type", ""))))
            self.table_ai_context.setItem(i, 1, QTableWidgetItem(str(a.get("name", ""))))
            self.table_ai_context.setItem(i, 2, QTableWidgetItem(str(a.get("depth", ""))))
            self.table_ai_context.setItem(i, 3, QTableWidgetItem(str(a.get("path", ""))))
        self.table_ai_context.resizeColumnsToContents()
        self.details_tabs.setTabText(2, f"SA Context ({len(anchors)})")

    def _toggle_details_drawer(self) -> None:
        vis = not self.details_tabs.isVisible()
        self.details_tabs.setVisible(vis)
        arrow = "▾" if vis else "▸"
        self.btn_toggle_details.setText(f"{arrow} {'Hide' if vis else 'Show'} Query Details (Cypher, Rows & SA Context)")

    def _copy_ai_answer(self) -> None:
        if self._last_ai_result and self._last_ai_result.answer:
            QApplication.clipboard().setText(self._last_ai_result.answer)
            self.lbl_status_detail.setText("Copied answer to clipboard!")

    # ------------------------------------------------------------------
    # Mode 2: Cascading Spreading Activation (Miller Columns)
    # ------------------------------------------------------------------

    def _ensure_cascade_column(self, col_idx: int, title: str) -> CascadeColumnWidget:
        while len(self._cascade_columns) <= col_idx:
            c = CascadeColumnWidget(len(self._cascade_columns), title)
            c.selection_changed.connect(self._on_cascade_selection_changed)
            c.node_focused.connect(self._on_cascade_node_focused)
            # Insert before the trailing stretch
            self.cascade_columns_layout.insertWidget(self.cascade_columns_layout.count() - 1, c)
            self._cascade_columns.append(c)
        self._cascade_columns[col_idx].lbl_title.setText(title)
        return self._cascade_columns[col_idx]

    def _prune_cascade_after(self, col_idx: int) -> None:
        while len(self._cascade_columns) > col_idx + 1:
            col = self._cascade_columns.pop()
            self.cascade_columns_layout.removeWidget(col)
            col.deleteLater()

    def _populate_cascade_col0(self) -> None:
        col0 = self._ensure_cascade_column(0, "1. FTS SEEDS")
        prev_checked = set(col0.checked_ids())
        hits = self._sorted_fts_hits(self.combo_cascade_sort.currentIndex())
        col0.populate(hits, prechecked_ids=prev_checked)
        self._update_cascade_ai_btn()

    def _on_cascade_selection_changed(self, col_idx: int) -> None:
        self._rebuild_cascade_from(col_idx)

    def _rebuild_cascade_from(self, col_idx: int) -> None:
        if col_idx >= len(self._cascade_columns):
            return
        # Collect seeds for next column
        if self.chk_cascade_union.isChecked():
            seeds: List[str] = []
            for i in range(col_idx + 1):
                seeds.extend(self._cascade_columns[i].checked_ids())
            seeds = list(dict.fromkeys(seeds))
        else:
            seeds = self._cascade_columns[col_idx].checked_ids()

        # If current column has nothing checked, prune everything after it
        if not self._cascade_columns[col_idx].checked_ids():
            self._prune_cascade_after(col_idx)
            self._update_cascade_ai_btn()
            return

        # Run spreading activation into col_idx + 1
        hops = self.spin_cascade_hops.value()
        activated = self.engine.spreading_activation(
            seeds[:15],
            max_depth=hops,
            limit=30,
            include_schema=False,
        )
        # Filter out nodes already in `seeds` so the next column focuses on newly discovered neighbors
        seed_set = set(seeds)
        discovered = [a for a in activated if a.get("id") not in seed_set]

        next_idx = col_idx + 1
        title = f"{next_idx + 1}. SA ({'UNION ' if self.chk_cascade_union.isChecked() else ''}{len(seeds)} SEEDS)"
        prev_checked = set(self._cascade_columns[next_idx].checked_ids()) if next_idx < len(self._cascade_columns) else set()
        next_col = self._ensure_cascade_column(next_idx, title)
        next_col.populate(discovered, prechecked_ids=prev_checked)

        # If next_col still has checked items, cascade further; otherwise prune after next_col
        if next_col.checked_ids():
            self._rebuild_cascade_from(next_idx)
        else:
            self._prune_cascade_after(next_idx)

        self._update_cascade_ai_btn()
        # Smoothly scroll right to show the new column
        QTimer.singleShot(30, lambda: self.cascade_scroll.horizontalScrollBar().setValue(
            self.cascade_scroll.horizontalScrollBar().maximum()
        ))

    def _all_cascade_selected_ids(self) -> List[str]:
        all_ids: List[str] = []
        for col in self._cascade_columns:
            all_ids.extend(col.checked_ids())
        return list(dict.fromkeys(all_ids))

    def _update_cascade_ai_btn(self) -> None:
        ids = self._all_cascade_selected_ids()
        self.btn_cascade_to_ai.setText(f"Ask AI with selected ({len(ids)}) →")
        self.btn_cascade_to_ai.setEnabled(len(ids) > 0)

    def _on_cascade_node_focused(self, node_id: str) -> None:
        self._show_node_in_browser(node_id, self.cascade_preview)

    def _on_cascade_preview_link(self, url) -> None:
        s = url.toString()
        if s.startswith("node:"):
            self._show_node_in_browser(s[5:], self.cascade_preview)

    def _reset_cascade(self) -> None:
        self._prune_cascade_after(0)
        if self._cascade_columns:
            self._cascade_columns[0].populate(self._sorted_fts_hits(self.combo_cascade_sort.currentIndex()))
        self._update_cascade_ai_btn()

    def _send_cascade_to_ai(self) -> None:
        ids = self._all_cascade_selected_ids()
        if not ids:
            return
        self._pinned_seed_ids = ids
        self._update_pinned_banner()
        self._set_mode(self.MODE_ASK)
        self._render_ask_fts_list()
        self.search_input.setFocus()

    # ------------------------------------------------------------------
    # Mode 3: Connect (Shortest Paths)
    # ------------------------------------------------------------------

    def _search_connect_list(self, text: str, list_widget: QListWidget) -> None:
        list_widget.clear()
        if not text.strip():
            return
        hits = search_fts_ranked(self.engine, text.strip(), limit=12, include_schema=False)
        for h in hits:
            ntype = h.get("type", "Node")
            item = QListWidgetItem(f"[{ntype}] {h.get('name') or h['id']}")
            item.setData(Qt.UserRole, h)
            item.setForeground(QBrush(get_node_type_color(ntype).lighter(135)))
            list_widget.addItem(item)

    def _on_from_selected(self, current: Optional[QListWidgetItem], _prev) -> None:
        if current:
            self._connect_from_id = current.data(Qt.UserRole)["id"]

    def _on_to_selected(self, current: Optional[QListWidgetItem], _prev) -> None:
        if current:
            self._connect_to_id = current.data(Qt.UserRole)["id"]

    def _run_connect_paths(self) -> None:
        if not self._connect_from_id or not self._connect_to_id:
            self.connect_results.setHtml(
                "<div style='color:#FBBF24;padding:14px;'>Select both a <b>From</b> entity and a <b>To</b> entity first.</div>"
            )
            return
        t0 = time.time()
        paths = find_shortest_paths(
            self.engine,
            self._connect_from_id,
            self._connect_to_id,
            max_depth=self.spin_path_hops.value(),
            max_paths=10,
        )
        ms = (time.time() - t0) * 1000.0
        if not paths:
            self.connect_results.setHtml(
                f"<div style='color:#94A3B8;padding:14px;'>No path found within {self.spin_path_hops.value()} hops ({ms:.1f}ms).</div>"
            )
            return

        html_parts = [
            f"<div style='color:#94A3B8;font-size:11px;margin-bottom:10px;'>"
            f"Found <b>{len(paths)}</b> shortest path(s) in {ms:.1f}ms:</div>"
        ]
        for idx, path in enumerate(paths, 1):
            chain = []
            for step in path:
                if step["via_relation"]:
                    arrow = (
                        f"<span style='color:#38BDF8;'> ──[:{html.escape(step['via_relation'])}]──► </span>"
                        if step["direction"] == "out"
                        else f"<span style='color:#A78BFA;'> ◄──[:{html.escape(step['via_relation'])}]── </span>"
                    )
                    chain.append(arrow)
                c = get_node_type_color(step["node_type"]).name()
                chain.append(
                    f"<a href='node:{html.escape(step['node_id'])}' style='color:{c};text-decoration:none;font-weight:600;'>"
                    f"[{html.escape(step['node_type'])}] {html.escape(step['node_name'])}</a>"
                )
            html_parts.append(
                f"<div style='background:#111827;border:1px solid #1E293B;border-radius:7px;padding:8px 10px;margin-bottom:6px;'>"
                f"<span style='color:#64748B;font-size:11px;margin-right:6px;'>#{idx}</span>{''.join(chain)}</div>"
            )
        self.connect_results.setHtml("".join(html_parts))

    def _on_connect_link_clicked(self, url) -> None:
        s = url.toString()
        if s.startswith("node:"):
            self._show_node_in_browser(s[5:], self.connect_results)

    # ------------------------------------------------------------------
    # Mode 4: Direct Cypher
    # ------------------------------------------------------------------

    def _insert_cypher_template(self, query: str) -> None:
        self.cypher_editor.setPlainText(query)
        self._run_direct_cypher(query)

    def _run_direct_cypher(self, query: str) -> None:
        t0 = time.time()
        try:
            res = self.engine.execute_cypher(query)
            ms = (time.time() - t0) * 1000.0
            self._last_cypher_rows = res.rows
            self._fill_table(self.table_cypher, res.columns or [], res.rows)
            self.lbl_cypher_status.setText(f"✅ {len(res.rows)} row(s) in {ms:.1f}ms")
        except Exception as e:
            self.lbl_cypher_status.setText(f"❌ {e}")

    def _copy_cypher_json(self) -> None:
        if self._last_cypher_rows:
            QApplication.clipboard().setText(json.dumps(self._last_cypher_rows, indent=2, default=str))
            self.lbl_cypher_status.setText("Copied JSON to clipboard!")

    # ------------------------------------------------------------------
    # Shared Helpers
    # ------------------------------------------------------------------

    def _fill_table(self, table: QTableWidget, columns: List[str], rows: List[Dict[str, Any]]) -> None:
        table.clear()
        table.setColumnCount(len(columns))
        table.setHorizontalHeaderLabels([str(c) for c in columns])
        table.setRowCount(len(rows))
        for r_idx, row in enumerate(rows):
            for c_idx, col in enumerate(columns):
                val = row.get(col)
                if isinstance(val, (dict, list)):
                    text = json.dumps(val, ensure_ascii=False)
                elif val is None:
                    text = ""
                else:
                    text = str(val)
                if len(text) > 160:
                    text = text[:160] + "…"
                table.setItem(r_idx, c_idx, QTableWidgetItem(text))
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        table.resizeColumnsToContents()

    def _launch_explorer(self) -> None:
        explorer = os.path.join(os.path.dirname(os.path.abspath(__file__)), "explorer_gui.py")
        subprocess.Popen([sys.executable, explorer], start_new_session=True)
        self.close()


def main() -> None:
    # Strict single-instance lock: prevents multiple windows even if shortcut is pressed repeatedly
    lock_file = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # Another instance is already running or starting; tell it to close (toggle) if ready, then exit
        try_toggle_existing()
        lock_file.close()
        return

    try:
        lock_file.write(str(os.getpid()))
        lock_file.flush()
        app = QApplication(sys.argv)
        app.setApplicationName("Graph Spotlight")
        db_path = os.environ.get("GRAPH_DB_PATH", DEFAULT_DB)
        win = GraphSpotlightWindow(db_path=db_path)
        win.show()
        sys.exit(app.exec())
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()
        except OSError:
            pass


if __name__ == "__main__":
    main()
