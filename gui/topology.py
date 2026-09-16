"""
Topological Subordinate Pruning, Hub Clustering, and Collapse/Expand Mixin.
"""

import collections
import json
import math
import random
from typing import Dict, Optional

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
        """Toggles collapse/expand for the specified node."""
        if node_id in self.collapsed_clusters:
            self.expand_node(node_id)
        else:
            self.collapse_node(node_id)

    def _on_inspector_toggle_collapse(self):
        if not self.selected_node_item:
            return
        self._on_toggle_collapse(self.selected_node_item.node_id)

    def collapse_node(self, node_id: str):
        """Collapses neighbors of node_id into a single cluster node."""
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

        type_groups = collections.defaultdict(list)
        for nbr in nbr_items:
            type_groups[nbr.node_type].append(nbr)

        has_high_volume = any(
            ntype in ("Message", "MediaAttachment") or len(grp) >= 5 for ntype, grp in type_groups.items()
        )
        if has_high_volume:
            to_collapse_nodes = []
            for ntype, grp in type_groups.items():
                if ntype in ("Message", "MediaAttachment") or len(grp) >= 5:
                    to_collapse_nodes.extend(grp)
        else:
            to_collapse_nodes = nbr_items

        to_collapse_ids = {n.node_id for n in to_collapse_nodes}
        if not to_collapse_ids:
            to_collapse_ids = {n.node_id for n in nbr_items}
            to_collapse_nodes = nbr_items

        for nitem in to_collapse_nodes:
            cid = nitem.node_id
            for edge in list(nitem.edges):
                edge.detach()
                self.scene.removeItem(edge)
            self.scene.removeItem(nitem)
            if cid in self.node_items_map:
                del self.node_items_map[cid]

        if node_id not in self.collapsed_clusters:
            self.collapsed_clusters[node_id] = set()
        self.collapsed_clusters[node_id].update(to_collapse_ids)

        hub_item.is_collapsed = True
        hub_item.collapsed_node_ids = set(self.collapsed_clusters[node_id])
        hub_item.total_cluster_count = 1 + len(hub_item.collapsed_node_ids)
        hub_item.prepareGeometryChange()
        hub_item._update_tooltip()
        hub_item.update()

        self._on_node_selected(hub_item)
        if hasattr(self, "lbl_canvas_status"):
            num_collapsed = len(self.collapsed_clusters)
            self.lbl_canvas_status.setText(
                f"Showing {len(self.node_items_map)} nodes ({len(self.all_node_rows)} in memory, {num_collapsed} hub cluster(s) collapsed)"
            )
        self.view.start_physics(steps=40)

    def expand_node(self, node_id: str, filter_type: Optional[str] = None):
        """Expands collapsed child nodes back onto the canvas."""
        hub_item = self.node_items_map.get(node_id)
        if not hub_item or node_id not in self.collapsed_clusters:
            return

        all_collapsed = set(self.collapsed_clusters[node_id])
        if filter_type:
            to_expand = {cid for cid in all_collapsed if self.all_node_rows.get(cid, {}).get("type") == filter_type}
        else:
            to_expand = set(all_collapsed)

        if not to_expand:
            return

        hx, hy = hub_item.x(), hub_item.y()
        sorted_expand = sorted(list(to_expand))
        n_expand = len(sorted_expand)

        for i, cid in enumerate(sorted_expand):
            r = self.all_node_rows.get(cid)
            if not r:
                continue
            props = json.loads(r["properties"] or "{}")
            computed_name = self.engine.format_node_label(r["type"], props, fallback_name=r["name"], node_id=r["id"])
            node_item = NodeItem(node_id=r["id"], node_type=r["type"], name=computed_name, properties=props)
            angle = (2 * math.pi * i) / max(1, n_expand) + (random.uniform(-0.15, 0.15))
            dist = random.uniform(85, 175)
            node_item.setPos(hx + math.cos(angle) * dist, hy + math.sin(angle) * dist)
            self.scene.addItem(node_item)
            self.node_items_map[r["id"]] = node_item

        # Re-attach edges between all visible nodes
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

        remaining = all_collapsed - to_expand
        if remaining:
            self.collapsed_clusters[node_id] = remaining
            hub_item.is_collapsed = True
            hub_item.collapsed_node_ids = remaining
            hub_item.total_cluster_count = 1 + len(remaining)
        else:
            del self.collapsed_clusters[node_id]
            hub_item.is_collapsed = False
            hub_item.collapsed_node_ids = set()
            hub_item.total_cluster_count = 1

        hub_item.prepareGeometryChange()
        hub_item._update_tooltip()
        hub_item.update()

        self._on_node_selected(hub_item)
        if hasattr(self, "lbl_canvas_status"):
            num_collapsed = len(self.collapsed_clusters)
            self.lbl_canvas_status.setText(
                f"Showing {len(self.node_items_map)} nodes ({len(self.all_node_rows)} in memory, {num_collapsed} hub cluster(s) collapsed)"
            )
        self.view.start_physics(steps=80)

    def collapse_all_hubs(self):
        """Collapses all high-degree hubs on the canvas according to threshold."""
        thresh = self.spin_collapse_thresh.value() if hasattr(self, "spin_collapse_thresh") else 10
        candidates = [n for n in list(self.node_items_map.values()) if len(n.edges) >= thresh and not n.is_collapsed]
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
                self.expand_node(self.selected_node_item.node_id)
            return
        self.collapse_all_hubs()

    def expand_all_nodes(self):
        """Expands all currently collapsed clusters on the canvas."""
        for hub_id in list(self.collapsed_clusters.keys()):
            self.expand_node(hub_id)
