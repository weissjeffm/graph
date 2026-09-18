"""
Topological Subordinate Pruning, Hub Clustering, and Collapse/Expand Mixin.
"""

import collections
import json
import math
import random
from typing import Dict, Optional

from PySide6.QtWidgets import QMessageBox

from .items import EdgeItem, NodeItem


class TopologyMixin:
    """Mixin providing graph topological hub collapsing, expand-by-type, and clustering."""

    def get_cluster_type_breakdown(self, hub_id: str) -> Dict[str, int]:
        """Returns a breakdown of collapsed child node counts grouped by type."""
        cids = self.collapsed_clusters.get(hub_id, set())
        breakdown = collections.defaultdict(int)
        for cid in cids:
            row = self.all_node_rows.get(cid)
            if row:
                breakdown[row.get("type", "Unknown")] += 1
        return dict(breakdown)

    def has_collapsible_neighbors(self, node_id: str) -> bool:
        """Checks if the given node has active visible neighbors that could be collapsed."""
        node = self.node_items_map.get(node_id)
        if not node:
            return False
        return len(node.edges) > 1

    def _on_toggle_collapse(self, node_id: str):
        """Toggles collapse/expand for the specified node.
        Double-clicking a collapsed hub progressively expands the next batch (10 nodes).
        Double-clicking an expanded node collapses all its spokes.
        """
        if node_id in self.collapsed_clusters:
            self.expand_node(node_id, count=10)
        else:
            self.collapse_node(node_id)

    def _on_inspector_toggle_collapse(self):
        if not self.selected_node_item:
            return
        self._on_toggle_collapse(self.selected_node_item.node_id)

    def collapse_node(self, node_id: str):
        """Collapses neighbors (spokes) of node_id into a single cluster node.
        Hides all connected spokes and cleanly detaches their incident edges (including secondary edges).
        """
        hub_item = self.node_items_map.get(node_id)
        if not hub_item:
            return

        connected_edge_items = list(hub_item.edges)
        if not connected_edge_items:
            return

        nbr_items = []
        for e in connected_edge_items:
            nbr = e.target_node if e.source_node == hub_item else e.source_node
            if nbr != hub_item and nbr not in nbr_items:
                nbr_items.append(nbr)

        if not nbr_items:
            return

        to_collapse_ids = {n.node_id for n in nbr_items}

        # Pause physics simulation while modifying scene topology
        if hasattr(self, "view") and hasattr(self.view, "physics_timer"):
            self.view.physics_timer.stop()

        # Clear active selection and selection pointers to items being collapsed
        self.scene.clearSelection()
        if self.selected_node_item and self.selected_node_item.node_id in to_collapse_ids:
            self.selected_node_item = None
        if self.selected_edge_item:
            s_node = self.selected_edge_item.source_node
            t_node = self.selected_edge_item.target_node
            if (s_node and s_node.node_id in to_collapse_ids) or (t_node and t_node.node_id in to_collapse_ids):
                self.selected_edge_item = None

        # 1. Collect all unique edges connected to spokes first
        edges_to_remove = set()
        for nitem in nbr_items:
            edges_to_remove.update(nitem.edges)

        # 2. Detach and cleanly remove each unique edge from scene
        for edge in edges_to_remove:
            edge.detach()
            if edge.scene() == self.scene:
                self.scene.removeItem(edge)

        # 3. Cleanly remove each spoke node from scene and tracking map
        for nitem in nbr_items:
            cid = nitem.node_id
            if nitem.scene() == self.scene:
                self.scene.removeItem(nitem)
            if cid in self.node_items_map:
                del self.node_items_map[cid]

        if node_id not in self.collapsed_clusters:
            self.collapsed_clusters[node_id] = set()
        self.collapsed_clusters[node_id].update(to_collapse_ids)

        hub_item.is_collapsed = True
        hub_item.collapsed_node_ids = set(self.collapsed_clusters[node_id])
        hub_item.total_cluster_count = len(hub_item.collapsed_node_ids)
        hub_item.prepareGeometryChange()
        hub_item._update_tooltip()
        hub_item.update()

        self._on_node_selected(hub_item)
        if hasattr(self, "_update_status_banner"):
            self._update_status_banner()
        elif hasattr(self, "lbl_canvas_status"):
            num_collapsed = len(self.collapsed_clusters)
            self.lbl_canvas_status.setText(
                f"Showing {len(self.node_items_map)} nodes ({len(self.all_node_rows)} in memory, {num_collapsed} hub cluster(s) collapsed)"
            )
        self.view.start_physics(steps=40)

    def expand_node(self, node_id: str, count: Optional[int] = None, filter_type: Optional[str] = None):
        """Expands collapsed child nodes back onto the canvas.
        If count is specified (e.g. 10), progressively expands the next batch of count nodes.
        If count is None, expands all matching nodes in this cluster.
        """
        if hasattr(self, "view") and hasattr(self.view, "physics_timer"):
            self.view.physics_timer.stop()

        hub_item = self.node_items_map.get(node_id)
        if not hub_item or node_id not in self.collapsed_clusters:
            return

        all_collapsed = set(self.collapsed_clusters[node_id])
        if filter_type:
            candidate_ids = [cid for cid in all_collapsed if self.all_node_rows.get(cid, {}).get("type") == filter_type]
        else:
            candidate_ids = list(all_collapsed)

        if not candidate_ids:
            return

        # Sort candidate IDs deterministically (by timestamp if present, then name or id)
        def sort_key(cid):
            r = self.all_node_rows.get(cid, {})
            props = json.loads(r.get("properties") or "{}")
            return (props.get("timestamp") or "", r.get("name") or cid)

        candidate_ids.sort(key=sort_key)

        if count is not None and count > 0 and count < len(candidate_ids):
            to_expand = set(candidate_ids[:count])
        else:
            to_expand = set(candidate_ids)

        hx, hy = hub_item.x(), hub_item.y()
        sorted_expand = sorted(list(to_expand), key=sort_key)
        n_expand = len(sorted_expand)

        stream_id = None
        combo = getattr(self, "stream_combo", None) or getattr(self, "domain_combo", None)
        if combo:
            stream_id = combo.currentData()

        new_nodes_to_place = [cid for cid in sorted_expand if cid not in self.node_items_map]
        n_expand = len(new_nodes_to_place)

        for i, cid in enumerate(new_nodes_to_place):
            r = self.all_node_rows.get(cid)
            if not r:
                r_row = self.engine.conn.execute(
                    "SELECT id, type, name, properties FROM nodes WHERE id = ?;", (cid,)
                ).fetchone()
                if r_row:
                    r = dict(r_row)
                    self.all_node_rows[cid] = r
                else:
                    continue
            props = json.loads(r["properties"] or "{}")
            computed_name = self.engine.format_node_label(r["type"], props, fallback_name=r["name"], node_id=r["id"])
            node_item = NodeItem(node_id=r["id"], node_type=r["type"], name=computed_name, properties=props)
            if (stream_id and props.get("stream_id") != stream_id) or cid in getattr(self, "boundary_node_ids", set()):
                node_item.is_external_boundary = True
            angle = (2 * math.pi * i) / max(1, n_expand) + (random.uniform(-0.15, 0.15))
            dist = random.uniform(85, 175)
            node_item.setPos(hx + math.cos(angle) * dist, hy + math.sin(angle) * dist)
            self.scene.addItem(node_item)
            self.node_items_map[r["id"]] = node_item

        # Fetch missing incident edges between expanded nodes and all visible nodes
        expanded_ids = list(to_expand)
        if expanded_ids:
            vis_ids = list(self.node_items_map.keys())
            e_ph1 = ",".join("?" for _ in expanded_ids)
            e_ph2 = ",".join("?" for _ in vis_ids)
            sql_extra = f"""
                SELECT id, source_id, target_id, relation, properties FROM edges
                WHERE (source_id IN ({e_ph1}) AND target_id IN ({e_ph2}))
                   OR (target_id IN ({e_ph1}) AND source_id IN ({e_ph2}));
            """
            extra_edges = self.engine.conn.execute(sql_extra, expanded_ids + vis_ids + expanded_ids + vis_ids).fetchall()
            existing_eids = {r.get("id") for r in self.all_edge_rows if r.get("id")}
            for er in extra_edges:
                if er["id"] not in existing_eids:
                    self.all_edge_rows.append(dict(er))
                    existing_eids.add(er["id"])

        # Re-attach edges between all visible nodes (including any secondary edges to external nodes)
        for r in self.all_edge_rows:
            sid, tid = r["source_id"], r["target_id"]
            if sid in self.node_items_map and tid in self.node_items_map:
                src_item = self.node_items_map[sid]
                tgt_item = self.node_items_map[tid]
                edge_id = r.get("id")
                already_exists = any(
                    (getattr(e, "edge_id", None) == edge_id)
                    if edge_id is not None
                    else (
                        e.source_node == src_item
                        and e.target_node == tgt_item
                        and e.relation == r["relation"]
                        and e.properties == json.loads(r["properties"] or "{}")
                    )
                    for e in src_item.edges
                )
                if not already_exists:
                    rel = r["relation"]
                    is_reg = self.engine.is_registered_relation(rel)
                    is_sym = self.engine.is_symmetric_relation(rel)
                    edge_item = EdgeItem(
                        source_node=src_item,
                        target_node=tgt_item,
                        relation=rel,
                        properties=json.loads(r["properties"] or "{}"),
                        is_registered=is_reg,
                        is_symmetric=is_sym,
                        edge_id=edge_id,
                    )
                    self.scene.addItem(edge_item)

        # Re-adjust all edges so parallel curves calculate final offsets
        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.adjust()

        # Remove newly expanded visible nodes from ALL other collapsed clusters
        for other_hub_id, cluster_set in list(self.collapsed_clusters.items()):
            if other_hub_id == node_id:
                continue
            overlap = cluster_set.intersection(to_expand)
            if overlap:
                cluster_set.difference_update(overlap)
                other_hub = self.node_items_map.get(other_hub_id)
                if other_hub:
                    if cluster_set:
                        other_hub.collapsed_node_ids = set(cluster_set)
                        other_hub.total_cluster_count = len(cluster_set)
                    else:
                        del self.collapsed_clusters[other_hub_id]
                        other_hub.is_collapsed = False
                        other_hub.is_external_cluster = False
                        other_hub.collapsed_node_ids = set()
                        other_hub.total_cluster_count = 0
                    other_hub.prepareGeometryChange()
                    other_hub._update_tooltip()
                    other_hub.update()

        remaining = all_collapsed - to_expand
        if remaining:
            self.collapsed_clusters[node_id] = remaining
            hub_item.is_collapsed = True
            hub_item.collapsed_node_ids = remaining
            hub_item.total_cluster_count = len(remaining)
        else:
            del self.collapsed_clusters[node_id]
            hub_item.is_collapsed = False
            hub_item.is_external_cluster = False
            hub_item.collapsed_node_ids = set()
            hub_item.total_cluster_count = 0

        hub_item.prepareGeometryChange()
        hub_item._update_tooltip()
        hub_item.update()

        self._on_node_selected(hub_item)
        if hasattr(self, "_update_status_banner"):
            self._update_status_banner()
        elif hasattr(self, "lbl_canvas_status"):
            num_collapsed = len(self.collapsed_clusters)
            self.lbl_canvas_status.setText(
                f"Showing {len(self.node_items_map)} nodes ({len(self.all_node_rows)} in memory, {num_collapsed} hub cluster(s) collapsed)"
            )
        self.view.start_physics(steps=80)

    def expand_all_cluster(self, node_id: str, confirm: bool = True):
        """Expands all remaining collapsed nodes for this cluster, prompting confirmation if > 100 nodes."""
        remaining_count = len(self.collapsed_clusters.get(node_id, []))
        if remaining_count == 0:
            return

        if confirm and remaining_count > 100:
            hub_item = self.node_items_map.get(node_id)
            hub_name = hub_item.name if hub_item else node_id
            reply = QMessageBox.question(
                self,
                "Expand Large Cluster?",
                f"Expanding all {remaining_count} nodes for '{hub_name}' onto the canvas may cause visual clutter and physics slowdown.\n\n"
                "Do you want to proceed?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        self.expand_node(node_id, count=None)

    def collapse_all_hubs(self):
        """Collapses all high-degree hubs on the canvas according to threshold."""
        thresh = self.spin_collapse_thresh.value() if hasattr(self, "spin_collapse_thresh") else 10
        candidates = [
            n
            for n in list(self.node_items_map.values())
            if len(n.edges) >= thresh
            and not n.is_collapsed
            and not (n.node_type == "ValueType" and n.properties.get("primitive"))
        ]
        candidates.sort(key=lambda n: len(n.edges), reverse=True)
        for n in candidates:
            if n.node_id in self.node_items_map:
                self.collapse_node(n.node_id)

    def handle_collapse_button(self):
        """Toolbar collapse button: collapses selected node if any; otherwise collapses all candidate hubs on canvas."""
        if self.selected_node_item:
            if not self.selected_node_item.is_collapsed:
                self.collapse_node(self.selected_node_item.node_id)
            else:
                self.expand_node(self.selected_node_item.node_id, count=10)
            return
        self.collapse_all_hubs()

    def expand_all_nodes(self):
        """Expands all currently collapsed clusters on the canvas completely."""
        for hub_id in list(self.collapsed_clusters.keys()):
            self.expand_node(hub_id, count=None)

    def get_external_neighbors(self, node_id: str) -> list[dict]:
        """Finds all incident neighbors in SQLite that are not currently visible on canvas.
        Returns a list of dicts describing the neighbor, edge relation, direction, etc.
        """
        if not hasattr(self, "engine") or not self.engine or not self.engine.conn:
            return []

        sql = """
            SELECT e.id as edge_id, e.source_id, e.target_id, e.relation, e.properties as edge_props,
                   n.id as node_id, n.type as node_type, n.name as node_name, n.properties as node_props
            FROM edges e
            JOIN nodes n ON (n.id = CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END)
            WHERE e.source_id = ? OR e.target_id = ?
            ORDER BY e.relation, n.name;
        """
        rows = self.engine.conn.execute(sql, (node_id, node_id, node_id)).fetchall()
        visible_ids = set(self.node_items_map.keys())
        results = []
        seen = set()
        for r in rows:
            nid = r["node_id"]
            if nid in visible_ids:
                continue
            key = (r["edge_id"], nid)
            if key in seen:
                continue
            seen.add(key)
            direction = "outgoing" if r["source_id"] == node_id else "incoming"
            edge_props = json.loads(r["edge_props"] or "{}")
            node_props = json.loads(r["node_props"] or "{}")
            computed_name = self.engine.format_node_label(
                r["node_type"], node_props, fallback_name=r["node_name"], node_id=nid
            )
            results.append({
                "edge_id": r["edge_id"],
                "node_id": nid,
                "node_type": r["node_type"],
                "node_name": computed_name,
                "node_properties": node_props,
                "relation": r["relation"],
                "direction": direction,
                "edge_properties": edge_props,
            })
        return results

    def expand_external_neighbors(self, node_id: str, candidate_ids: Optional[list[str]] = None) -> list[str]:
        """Loads external/unrendered neighbors of node_id from SQLite directly onto the canvas.
        Marks them with is_external_boundary = True and creates incident edges.
        """
        hub_item = self.node_items_map.get(node_id)
        if not hub_item:
            return []

        if candidate_ids is None:
            ext_nbrs = self.get_external_neighbors(node_id)
            target_ids = [n["node_id"] for n in ext_nbrs]
        else:
            target_ids = [cid for cid in candidate_ids if cid not in self.node_items_map]

        if not target_ids:
            return []

        # Deduplicate while preserving order
        seen = set()
        dedup_targets = []
        for tid in target_ids:
            if tid not in seen and tid not in self.node_items_map:
                seen.add(tid)
                dedup_targets.append(tid)

        if not dedup_targets:
            return []

        hx, hy = hub_item.x(), hub_item.y()
        n_expand = len(dedup_targets)
        added_node_ids = []

        stream_id = None
        combo = getattr(self, "stream_combo", None) or getattr(self, "domain_combo", None)
        if combo:
            stream_id = combo.currentData()

        for i, cid in enumerate(dedup_targets):
            r = self.all_node_rows.get(cid)
            if not r:
                r_row = self.engine.conn.execute(
                    "SELECT id, type, name, properties FROM nodes WHERE id = ?;", (cid,)
                ).fetchone()
                if r_row:
                    r = dict(r_row)
                    self.all_node_rows[cid] = r
                else:
                    continue
            props = json.loads(r["properties"] or "{}")
            computed_name = self.engine.format_node_label(r["type"], props, fallback_name=r["name"], node_id=r["id"])
            node_item = NodeItem(node_id=r["id"], node_type=r["type"], name=computed_name, properties=props)
            node_item.is_external_boundary = True

            angle = (2 * math.pi * i) / max(1, n_expand) + (random.uniform(-0.15, 0.15))
            dist = random.uniform(90, 180)
            node_item.setPos(hx + math.cos(angle) * dist, hy + math.sin(angle) * dist)
            self.scene.addItem(node_item)
            self.node_items_map[r["id"]] = node_item
            added_node_ids.append(r["id"])

        # Fetch missing incident edges between added nodes and all visible nodes
        if added_node_ids:
            vis_ids = list(self.node_items_map.keys())
            e_ph1 = ",".join("?" for _ in added_node_ids)
            e_ph2 = ",".join("?" for _ in vis_ids)
            sql_extra = f"""
                SELECT id, source_id, target_id, relation, properties FROM edges
                WHERE (source_id IN ({e_ph1}) AND target_id IN ({e_ph2}))
                   OR (target_id IN ({e_ph1}) AND source_id IN ({e_ph2}));
            """
            extra_edges = self.engine.conn.execute(
                sql_extra, added_node_ids + vis_ids + added_node_ids + vis_ids
            ).fetchall()
            existing_eids = {r.get("id") for r in self.all_edge_rows if r.get("id")}
            for er in extra_edges:
                if er["id"] not in existing_eids:
                    self.all_edge_rows.append(dict(er))
                    existing_eids.add(er["id"])

        # Attach edges to canvas
        for r in self.all_edge_rows:
            sid, tid = r["source_id"], r["target_id"]
            if sid in self.node_items_map and tid in self.node_items_map:
                src_item = self.node_items_map[sid]
                tgt_item = self.node_items_map[tid]
                edge_id = r.get("id")
                already_exists = any(
                    (getattr(e, "edge_id", None) == edge_id)
                    if edge_id is not None
                    else (
                        e.source_node == src_item
                        and e.target_node == tgt_item
                        and e.relation == r["relation"]
                        and e.properties == json.loads(r["properties"] or "{}")
                    )
                    for e in src_item.edges
                )
                if not already_exists:
                    rel = r["relation"]
                    is_reg = self.engine.is_registered_relation(rel)
                    is_sym = self.engine.is_symmetric_relation(rel)
                    edge_item = EdgeItem(
                        source_node=src_item,
                        target_node=tgt_item,
                        relation=rel,
                        properties=json.loads(r["properties"] or "{}"),
                        is_registered=is_reg,
                        is_symmetric=is_sym,
                        edge_id=edge_id,
                    )
                    self.scene.addItem(edge_item)

        for item in self.scene.items():
            if isinstance(item, EdgeItem):
                item.adjust()

        # Remove newly visible nodes from ALL collapsed clusters
        for c_hub_id, cluster_set in list(self.collapsed_clusters.items()):
            overlap = cluster_set.intersection(added_node_ids)
            if overlap:
                cluster_set.difference_update(overlap)
                c_hub = self.node_items_map.get(c_hub_id)
                if c_hub:
                    if cluster_set:
                        c_hub.collapsed_node_ids = set(cluster_set)
                        c_hub.total_cluster_count = len(cluster_set)
                    else:
                        del self.collapsed_clusters[c_hub_id]
                        c_hub.is_collapsed = False
                        c_hub.is_external_cluster = False
                        c_hub.collapsed_node_ids = set()
                        c_hub.total_cluster_count = 0
                    c_hub.prepareGeometryChange()
                    c_hub._update_tooltip()
                    c_hub.update()
            hub_item.prepareGeometryChange()
            hub_item._update_tooltip()
            hub_item.update()

        self._on_node_selected(hub_item)
        if hasattr(self, "_update_status_banner"):
            self._update_status_banner()
        self.view.start_physics(steps=80)
        return added_node_ids
