"""
Dynamic Schema-Driven Form and Property Editor for Graph Nodes and Types.
"""

import json
import re
from typing import Any, Dict, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLabel, QLineEdit, QPushButton, QTextEdit, QWidget

from graph_engine import GraphEngine


class SchemaPropertyForm(QWidget):
    """
    Dynamic schema-driven form editor that renders labeled input controls for primitive
    and declared schema fields based on the type's metamodel definition, with an optional
    section for raw JSON / extra undeclared properties.
    """

    changed = Signal()

    def __init__(self, engine: GraphEngine, parent=None, show_extra_json=True):
        super().__init__(parent)
        self.engine = engine
        self.show_extra_json = show_extra_json
        self.layout = QFormLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(6)
        self.layout.setLabelAlignment(Qt.AlignLeft)
        self.layout.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        self._fields = []
        self._widgets = {}
        self._extra_props = {}
        self._stream_id = None
        self.txt_extra_json = None
        self._updating = False

    def set_type_and_values(
        self,
        node_type: str,
        properties: Optional[Dict[str, Any]] = None,
        use_defaults: bool = False,
        node_name: Optional[str] = None,
    ):
        self._updating = True
        # Clear existing layout items
        while self.layout.count() > 0:
            item = self.layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()
        self._widgets.clear()
        self._extra_props.clear()

        if properties is None:
            properties = {}
        else:
            properties = dict(properties)

        if use_defaults and not properties:
            properties = self.engine.get_type_template_properties(node_type)

        fields = self.engine.get_type_fields(node_type)
        if not fields:
            fmt = self.engine.get_type_format_string(node_type)
            if fmt:
                vars_found = re.findall(r"\$([a-zA-Z0-9_]+)", fmt)
                if vars_found:
                    fields = [{"name": v, "type": "String", "required": False} for v in vars_found]
            if not fields:
                fields = [{"name": "name", "type": "String", "required": True}]

        self._fields = fields
        declared_names = set()

        for f in fields:
            fname = f["name"]
            ftype = f.get("type", "String")
            req = f.get("required", False)
            declared_names.add(fname)
            val = properties.get(fname, None)
            if val is None and fname == "birth_date" and "birthday" in properties:
                val = properties.get("birthday")
            elif val is None and fname == "birthday" and "birth_date" in properties:
                val = properties.get("birth_date")
            elif val is None and fname == "time_range" and ("start_time" in properties or "start" in properties):
                s = properties.get("start_time") or properties.get("start")
                e = properties.get("end_time") or properties.get("end") or s
                val = {"start": s, "end": e}
            if fname == "name" and (val is None or str(val).strip() == "") and node_name:
                val = node_name
                properties["name"] = val

            lbl_text = fname.replace("_", " ").title()
            if req:
                lbl_text += " *"
            lbl = QLabel(lbl_text + ":")
            lbl.setStyleSheet("color: #E5E7EB; font-size: 11px; font-weight: 500;")

            if ftype == "Boolean":
                chk = QCheckBox()
                chk.setChecked(bool(val) if val is not None else False)
                chk.stateChanged.connect(self._on_field_changed)
                self._widgets[fname] = ("bool", chk)
                self.layout.addRow(lbl, chk)
                lbl.show()
                chk.show()
            elif fname in ("cypher", "pattern"):
                edit = QTextEdit()
                edit.setMaximumHeight(80)
                edit.setStyleSheet("font-family: monospace; font-size: 11px; padding: 4px; background-color: #111827; color: #E5E7EB;")
                if val is not None:
                    edit.setText(str(val))
                edit.textChanged.connect(self._on_field_changed)
                self._widgets[fname] = ("text", edit)
                self.layout.addRow(lbl, edit)
                lbl.show()
                edit.show()
            elif (
                ftype not in ("String", "Integer", "Float", "Boolean", "DateTime", "JSON", "GeoPoint", "Money", "TimeRange")
                and self.engine.conn.execute("SELECT 1 FROM nodes WHERE type = ? LIMIT 1;", (ftype,)).fetchone()
            ):
                enum_rows = self.engine.conn.execute(
                    "SELECT name FROM nodes WHERE type = ? ORDER BY id;", (ftype,)
                ).fetchall()
                combo = QComboBox()
                combo.setStyleSheet("font-size: 11px; padding: 3px; background-color: #1F2937; color: #E5E7EB;")
                if not req:
                    combo.addItem("(None)", None)
                for er in enum_rows:
                    opt_name = er["name"]
                    combo.addItem(opt_name, opt_name)
                cur_str = str(val) if val is not None else ""
                idx = combo.findText(cur_str)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                elif cur_str:
                    combo.addItem(cur_str, cur_str)
                    combo.setCurrentIndex(combo.count() - 1)
                combo.currentIndexChanged.connect(self._on_field_changed)
                self._widgets[fname] = ("enum", combo)
                self.layout.addRow(lbl, combo)
                lbl.show()
                combo.show()
            else:
                edit = QLineEdit()
                edit.setStyleSheet("font-size: 11px; padding: 4px;")
                if val is not None:
                    if isinstance(val, (dict, list)):
                        edit.setText(json.dumps(val))
                    else:
                        edit.setText(str(val))
                if ftype == "DateTime":
                    edit.setPlaceholderText("YYYY-MM-DD or ISO 8601")
                elif ftype == "Integer":
                    edit.setPlaceholderText("Integer number (e.g. 42)")
                elif ftype == "GeoPoint":
                    edit.setPlaceholderText('{"lat": 0.0, "lng": 0.0}')
                elif ftype == "Money":
                    edit.setPlaceholderText('{"amount": 0.0, "currency": "USD"}')
                elif ftype == "TimeRange":
                    edit.setPlaceholderText('{"start": "YYYY-MM-DD...", "end": "YYYY-MM-DD..."}')
                elif fname == "fields" or ftype == "JSON":
                    edit.setPlaceholderText('e.g. {"make": "string", "model": "string"} or make: string, model: string')
                elif fname == "format_string":
                    edit.setPlaceholderText("e.g. $make $model ($year)")
                elif fname == "aliases":
                    edit.setPlaceholderText("Comma-separated, e.g. Automobile, Vehicle")
                elif fname == "description":
                    edit.setPlaceholderText("Schema description of entity")
                elif fname == "name" and node_type in ("NodeType", "RelationType", "ValueType"):
                    edit.setPlaceholderText("Type name in PascalCase (e.g. Car)")
                edit.textChanged.connect(self._on_field_changed)
                self._widgets[fname] = (ftype, edit)
                self.layout.addRow(lbl, edit)
                lbl.show()
                edit.show()

        # Undeclared extra properties
        self._stream_id = properties.get("stream_id")
        extra = {}
        if isinstance(properties.get("extra_properties"), dict):
            extra.update(properties["extra_properties"])
        for k, v in properties.items():
            if k not in declared_names and k not in ("stream_id", "extra_properties"):
                extra[k] = v
        if "birth_date" in declared_names and "birthday" in extra:
            del extra["birthday"]
        elif "birthday" in declared_names and "birth_date" in extra:
            del extra["birth_date"]
        if node_type == "Person" and "name" in extra:
            del extra["name"]
        if self.show_extra_json:
            self.txt_extra_json = QTextEdit()
            self.txt_extra_json.setMinimumHeight(120)
            self.txt_extra_json.setStyleSheet("""
                QTextEdit {
                    font-family: 'Consolas', 'Fira Code', 'Monaco', 'Courier New', monospace;
                    font-size: 11px;
                    background-color: #111827;
                    color: #FFFFFF;
                    border: 1px solid #4B5563;
                    border-radius: 4px;
                    padding: 6px;
                }
            """)
            if extra:
                self.txt_extra_json.setText(json.dumps(extra, indent=2))
            else:
                self.txt_extra_json.setText("{}")
            self.txt_extra_json.textChanged.connect(self._on_field_changed)
            self.lbl_extra = QLabel("Extra JSON:")
            self.lbl_extra.setStyleSheet("color: #E5E7EB; font-size: 11px; font-weight: 500;")

            self.btn_toggle_extra = QPushButton("+ Add Custom Properties (JSON)")
            self.btn_toggle_extra.setStyleSheet("""
                QPushButton {
                    background-color: #1F2937;
                    color: #9CA3AF;
                    border: 1px dashed #4B5563;
                    border-radius: 4px;
                    padding: 4px 8px;
                    font-size: 11px;
                    text-align: left;
                }
                QPushButton:hover {
                    color: #F3F4F6;
                    border-color: #6B7280;
                    background-color: #374151;
                }
            """)

            def _reveal_extra():
                self.btn_toggle_extra.setVisible(False)
                self.lbl_extra.setVisible(True)
                self.txt_extra_json.setVisible(True)
                self.txt_extra_json.setFocus()

            self.btn_toggle_extra.clicked.connect(_reveal_extra)

            self.layout.addRow(self.btn_toggle_extra)
            self.layout.addRow(self.lbl_extra, self.txt_extra_json)

            if extra:
                self.btn_toggle_extra.setVisible(False)
                self.lbl_extra.setVisible(True)
                self.txt_extra_json.setVisible(True)
            else:
                self.btn_toggle_extra.setVisible(True)
                self.lbl_extra.setVisible(False)
                self.txt_extra_json.setVisible(False)
        else:
            self._extra_props = extra

        self._updating = False

    def _on_field_changed(self, *args):
        if not self._updating:
            self.changed.emit()

    def get_properties(self) -> Dict[str, Any]:
        props = {}
        for fname, (wtype, widget) in self._widgets.items():
            if wtype == "bool":
                props[fname] = widget.isChecked()
            elif wtype == "text":
                props[fname] = widget.toPlainText().strip()
            elif wtype == "enum":
                val = widget.currentData()
                if val is not None and str(val).strip() != "":
                    props[fname] = val
            else:
                text = widget.text().strip()
                if text:
                    if wtype == "Integer":
                        try:
                            props[fname] = int(text)
                            continue
                        except ValueError:
                            pass
                    elif wtype == "Float":
                        try:
                            props[fname] = float(text)
                            continue
                        except ValueError:
                            pass
                    if (text.startswith("{") and text.endswith("}")) or (text.startswith("[") and text.endswith("]")):
                        try:
                            parsed_val = json.loads(text)
                            if wtype == "GeoPoint" and isinstance(parsed_val, dict):
                                if "lon" in parsed_val and "lng" not in parsed_val:
                                    parsed_val["lng"] = parsed_val.pop("lon")
                            elif wtype == "TimeRange" and isinstance(parsed_val, dict):
                                if "start_time" in parsed_val and "start" not in parsed_val:
                                    parsed_val["start"] = parsed_val.pop("start_time")
                                if "end_time" in parsed_val and "end" not in parsed_val:
                                    parsed_val["end"] = parsed_val.pop("end_time")
                            props[fname] = parsed_val
                            continue
                        except Exception:
                            pass
                    elif wtype == "TimeRange" and ("→" in text or "->" in text or " to " in text):
                        try:
                            sep = "→" if "→" in text else ("->" if "->" in text else " to ")
                            parts = [p.strip() for p in text.split(sep, 1)]
                            if len(parts) == 2 and parts[0] and parts[1]:
                                props[fname] = {"start": parts[0], "end": parts[1]}
                                continue
                        except Exception:
                            pass
                    elif wtype == "GeoPoint" and "," in text:
                        try:
                            if ":" in text:
                                parts = [p.strip() for p in text.split(",") if ":" in p]
                                gdict = {}
                                for p in parts:
                                    k, v = p.split(":", 1)
                                    gdict[k.strip().lower()] = float(v.strip())
                                if "lon" in gdict and "lng" not in gdict:
                                    gdict["lng"] = gdict.pop("lon")
                                if "lat" in gdict and "lng" in gdict:
                                    props[fname] = gdict
                                    continue
                            else:
                                nums = [float(x.strip()) for x in text.split(",")]
                                if len(nums) == 2:
                                    props[fname] = {"lat": nums[0], "lng": nums[1]}
                                    continue
                        except Exception:
                            pass
                    if fname == "fields" and ":" in text:
                        try:
                            pairs = [part.strip() for part in text.split(",") if ":" in part]
                            fdict = {}
                            for p in pairs:
                                k, v = p.split(":", 1)
                                fdict[k.strip()] = v.strip()
                            if fdict:
                                props[fname] = fdict
                                continue
                        except Exception:
                            pass
                    if fname == "aliases" and "," in text:
                        props[fname] = [a.strip() for a in text.split(",") if a.strip()]
                        continue
                    props[fname] = text
        if self.show_extra_json and self.txt_extra_json:
            try:
                extra = json.loads(self.txt_extra_json.toPlainText().strip() or "{}")
                if isinstance(extra, dict) and extra:
                    props["extra_properties"] = extra
            except Exception:
                pass
        elif self._extra_props:
            props["extra_properties"] = self._extra_props

        if getattr(self, "_stream_id", None):
            props["stream_id"] = self._stream_id

        return props
