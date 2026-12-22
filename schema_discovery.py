#!/usr/bin/env python3
"""
schema_discovery.py: Dynamic, Multi-Round Schema Discovery and Evaluation for Text2Cypher.

Searches candidate schema types (NodeType, RelationType, QueryFunction) from graph.db
using deterministic keyword & alias matching, evaluates sufficiency using an LLM
evaluator ("Is This It?"), and resolves connecting template edges and property
definitions from the database.
"""

from dataclasses import dataclass, field
import json
import os
import re
import sqlite3
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# ANSI styling
BOLD = "\033[1m"
CYAN = "\033[96m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
MAGENTA = "\033[95m"
DIM = "\033[2m"
RED = "\033[91m"
RESET = "\033[0m"

STOPWORDS = {
    'how', 'many', 'what', 'who', 'whom', 'whose', 'where', 'when', 'why', 'which',
    'is', 'are', 'was', 'were', 'be', 'been', 'being', 'do', 'does', 'did', 'done',
    'can', 'could', 'would', 'should', 'will', 'shall', 'may', 'might', 'must',
    'tell', 'me', 'us', 'please', 'in', 'on', 'at', 'to', 'for', 'of', 'with', 'about',
    'my', 'our', 'your', 'his', 'her', 'their', 'its', 'the', 'a', 'an', 'and', 'or',
    'that', 'this', 'these', 'those', 'show', 'find', 'list', 'get', 'give', 'everyone',
    'someone', 'anyone', 'all', 'any', 'some', 'not', 'no', 'none', 'contain', 'contains',
    'have', 'has', 'had', 'having', 'there', 'here', 'from', 'by', 'into', 'out',
    'doesn', 'didn', 'don', 'won', 'wasn', 'weren', 'hasn', 'haven', 'hadn',
    'shouldn', 'wouldn', 'couldn', 'isn', 'aren'
}


@dataclass
class SchemaCandidate:
    id: str
    meta_type: str  # 'NodeType', 'RelationType', 'QueryFunction'
    name: str
    description: str
    stream_id: str
    aliases: List[str] = field(default_factory=list)
    fields: Dict[str, str] = field(default_factory=dict)
    inverse: Optional[str] = None
    params: Dict[str, Any] = field(default_factory=dict)
    score: int = 0


@dataclass
class EvaluationResult:
    status: str  # 'SUFFICIENT', 'INSUFFICIENT', 'NO_HELP'
    reason: str
    useful_types: List[str] = field(default_factory=list)
    missing_concepts: List[str] = field(default_factory=list)
    suggested_keywords: List[str] = field(default_factory=list)


@dataclass
class DiscoveredSchema:
    query: str
    status: str
    node_types: Dict[str, Dict[str, Any]]
    template_edges: List[Dict[str, str]]
    query_functions: Dict[str, Dict[str, Any]]
    approved_relations: Set[str]
    rounds_executed: int
    evaluations: List[Dict[str, Any]]
    schema_guide: str = ""


def get_stems(word: str) -> List[str]:
    """Return common English inflectional stems for word."""
    stems = [word]
    if word.endswith('ies') and len(word) > 4:
        stems.append(word[:-3] + 'y')
    elif word.endswith('es') and len(word) > 4:
        stems.append(word[:-1])  # messages -> message
        stems.append(word[:-2])  # boxes -> box
    elif word.endswith('s') and not word.endswith('ss') and len(word) > 3:
        stems.append(word[:-1])  # contacts -> contact
    elif word.endswith('ing') and len(word) > 5:
        stems.append(word[:-3])
        stems.append(word[:-3] + 'e')
    return list(dict.fromkeys(stems))


def extract_keywords(query: str) -> List[str]:
    """Extract search terms and stems from user query, excluding stopwords."""
    raw_tokens = re.findall(r"\b[a-zA-Z0-9_-]+\b", query)
    keywords: List[str] = []
    for token in raw_tokens:
        tl = token.lower()
        if tl not in STOPWORDS and len(tl) >= 2:
            for s in get_stems(tl):
                if s not in keywords:
                    keywords.append(s)

    # Preserve explicit quoted phrases
    for m in re.finditer(r'"([^"]+)"', query):
        phrase = m.group(1).strip().lower()
        if phrase and phrase not in keywords:
            keywords.append(phrase)

    return keywords


class SchemaDiscoverer:
    def __init__(self, conn: sqlite3.Connection, llm_caller: Callable[..., str]):
        self.conn = conn
        self.llm_caller = llm_caller
        views = {
            r[0] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view'"
            ).fetchall()
        }
        self._nodes_tbl = "current_nodes" if "current_nodes" in views else "nodes"
        self._edges_tbl = "current_edges" if "current_edges" in views else "edges"

    def search_candidate_types(self, keywords: List[str], limit_per_keyword: int = 6) -> List[SchemaCandidate]:
        """Deterministic search on NodeType, RelationType, and QueryFunction."""
        found: Dict[str, SchemaCandidate] = {}

        for kw in keywords:
            if not kw or len(kw) < 2 or kw in STOPWORDS:
                continue

            # Fetch all matching schema rows (schema catalog is small) and rank in Python
            # before slicing so RelationTypes/QueryFunctions are never silently truncated
            # behind NodeTypes by an unordered SQL LIMIT.
            sql = f"""
            SELECT id, type, name, properties
            FROM {self._nodes_tbl}
            WHERE type IN ('NodeType', 'RelationType', 'QueryFunction')
              AND (
                lower(name) = ?
                OR json_extract(properties, '$.aliases') LIKE ?
                OR lower(name) LIKE ?
                OR json_extract(properties, '$.description') LIKE ?
              );
            """
            kw_matches: List[SchemaCandidate] = []
            for row in self.conn.execute(sql, (kw, f'%"%{kw}%"%', f'%{kw}%', f'%{kw}%')).fetchall():
                node_id, meta_type, name, props_raw = row
                props = json.loads(props_raw or '{}')
                aliases = [str(a).lower() for a in props.get('aliases', [])]
                name_lower = name.lower()

                # Calculate ranking score
                score = 30
                if name_lower == kw:
                    score = 100
                elif any(kw == a for a in aliases):
                    score = 85
                elif kw in name_lower:
                    score = 70
                elif any(kw in a for a in aliases):
                    score = 55
                elif kw in props.get('description', '').lower():
                    score = 40

                kw_matches.append(SchemaCandidate(
                    id=node_id,
                    meta_type=meta_type,
                    name=name,
                    description=props.get('description', '').strip(),
                    stream_id=props.get('stream_id', ''),
                    aliases=props.get('aliases', []),
                    fields=props.get('fields', {}) if isinstance(props.get('fields'), dict) else {},
                    inverse=props.get('inverse'),
                    params=props.get('params', {}) if isinstance(props.get('params'), dict) else {},
                    score=score
                ))

            kw_matches.sort(key=lambda c: c.score, reverse=True)
            selected = kw_matches[:limit_per_keyword]
            # Ensure top matching RelationTypes aren't crowded out by NodeTypes on generic keywords
            selected_names = {c.name for c in selected}
            rel_added = 0
            for c in kw_matches[limit_per_keyword:]:
                if c.meta_type == 'RelationType' and c.name not in selected_names:
                    selected.append(c)
                    selected_names.add(c.name)
                    rel_added += 1
                    if rel_added >= 2:
                        break

            for cand in selected:
                if cand.name not in found or cand.score > found[cand.name].score:
                    found[cand.name] = cand

        # Sort by score descending
        return sorted(found.values(), key=lambda c: c.score, reverse=True)

    def evaluate_candidate_schema(
        self,
        query: str,
        retained: Dict[str, SchemaCandidate],
        new_candidates: List[SchemaCandidate],
        missing_concepts: List[str]
    ) -> EvaluationResult:
        """Evaluate candidate schema types with LLM ("Is This It?")."""
        eval_system_prompt = """You are a database schema evaluator for an openCypher property graph database.
Your job is to evaluate whether a set of candidate schema types (NodeTypes, RelationTypes, and QueryFunctions) is sufficient to answer a user's question.

Respond ONLY with a valid JSON object in this format:
{
  "status": "SUFFICIENT" | "INSUFFICIENT" | "NO_HELP",
  "reason": "brief 1-2 sentence explanation",
  "useful_types": ["exact names of candidate types, relations, or functions that are relevant and MUST be kept"],
  "missing_concepts": ["brief list of concepts or relationships still needed to answer the question if not SUFFICIENT"],
  "suggested_keywords": ["1-3 search keywords to find the missing schema types in the database in the next round"]
}

Status Definitions:
- SUFFICIENT: Every entity, property, or relationship required to fully answer the user's question is present.
  * If the question only concerns a single entity type (e.g. 'count all messages', 'list all people with first name John', 'find cities in Brazil'), a single NodeType with no relationships is completely SUFFICIENT.
  * If the question asks to connect multiple concepts (e.g. 'messages and who sent them', 'people and their phone numbers'), all participating node types and their connecting relationship (or procedure) must be present.
- INSUFFICIENT: Some candidate types are useful and should be kept, but one or more concepts needed to answer the question are missing.
- NO_HELP: None of the new candidates in this round are relevant to the user question. Discard all new candidates.
"""

        retained_str = ""
        if retained:
            lines = [f"- [{c.meta_type}] {c.name}: {c.description}" for c in retained.values()]
            retained_str = "Approved Types Retained From Prior Rounds:\n" + "\n".join(lines) + "\n\n"

        if new_candidates:
            lines = [f"- [{c.meta_type}] {c.name}: {c.description}" for c in new_candidates]
            candidates_str = "New Candidates Discovered in This Round:\n" + "\n".join(lines)
        else:
            candidates_str = "No database schema types directly matched the search tokens.\nPlease suggest 2-3 formal conceptual keywords or domain synonyms to search for."

        missing_str = ""
        if missing_concepts:
            missing_str = "Still Missing From Previous Round: " + ", ".join(missing_concepts) + "\n\n"

        user_prompt = f"""User Question: {query}

{retained_str}{missing_str}{candidates_str}
"""

        raw_resp = self.llm_caller([
            {"role": "system", "content": eval_system_prompt},
            {"role": "user", "content": user_prompt}
        ], temperature=0.0, max_tokens=1024)

        # Parse JSON from response
        cleaned = raw_resp.strip()
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
        if m:
            cleaned = m.group(1).strip()
        else:
            m2 = re.search(r"(\{.*\})", cleaned, re.DOTALL)
            if m2:
                cleaned = m2.group(1).strip()

        try:
            data = json.loads(cleaned)
        except Exception:
            return EvaluationResult(
                status="INSUFFICIENT",
                reason=f"Failed to parse LLM JSON: {raw_resp[:80]}",
                useful_types=[],
                missing_concepts=["parsing error"],
                suggested_keywords=["person", "relation"]
            )

        status = str(data.get("status", "INSUFFICIENT")).upper().strip()
        if status not in ("SUFFICIENT", "INSUFFICIENT", "NO_HELP"):
            status = "INSUFFICIENT"

        return EvaluationResult(
            status=status,
            reason=str(data.get("reason", "")),
            useful_types=data.get("useful_types", []) or [],
            missing_concepts=data.get("missing_concepts", []) or [],
            suggested_keywords=data.get("suggested_keywords", []) or []
        )

    def resolve_grounded_schema(
        self,
        query: str,
        approved_candidates: Dict[str, SchemaCandidate],
        evaluations: List[Dict[str, Any]],
        rounds: int,
        extra_stream_ids: Optional[Set[str]] = None,
    ) -> DiscoveredSchema:
        """Pull connecting template edges and property fields from graph.db for approved types."""
        approved_node_names = [c.name for c in approved_candidates.values() if c.meta_type == 'NodeType']
        approved_relations = {c.name for c in approved_candidates.values() if c.meta_type == 'RelationType'}
        query_functions = {c.id: {"name": c.name, "description": c.description, "params": c.params}
                           for c in approved_candidates.values() if c.meta_type == 'QueryFunction'}

        # 1. Expand node types if approved_relations has template edges connecting to known nodes
        if approved_relations and approved_node_names:
            r_placeholders = ','.join('?' for _ in approved_relations)
            n_placeholders = ','.join('?' for _ in approved_node_names)
            sql_rel = f"""
            SELECT n1.name, e.relation, n2.name, json_extract(e.properties, '$.description')
            FROM {self._edges_tbl} e
            JOIN {self._nodes_tbl} n1 ON e.source_id = n1.id
            JOIN {self._nodes_tbl} n2 ON e.target_id = n2.id
            WHERE n1.type = 'NodeType' AND n2.type = 'NodeType'
              AND e.relation IN ({r_placeholders})
              AND (n1.name IN ({n_placeholders}) OR n2.name IN ({n_placeholders}))
            """
            for row in self.conn.execute(sql_rel, list(approved_relations) + approved_node_names + approved_node_names).fetchall():
                for endpoint in (row[0], row[2]):
                    if endpoint not in approved_node_names:
                        approved_node_names.append(endpoint)

        # 1a. If only 1-2 focused non-hub NodeTypes are approved (e.g. just ['Message']),
        # pull in their direct 1-hop template neighbor NodeTypes so incoming edges like
        # (:EmailAddress)-[:sent]->(:Message) are never omitted.
        non_hub_approved = [n for n in approved_node_names if n not in ('Person', 'Organization')]
        if 1 <= len(approved_node_names) <= 2 and non_hub_approved:
            nh_placeholders = ','.join('?' for _ in non_hub_approved)
            sql_1hop = f"""
            SELECT n1.name, n2.name
            FROM {self._edges_tbl} e
            JOIN {self._nodes_tbl} n1 ON e.source_id = n1.id
            JOIN {self._nodes_tbl} n2 ON e.target_id = n2.id
            WHERE n1.type = 'NodeType' AND n2.type = 'NodeType'
              AND (n1.name IN ({nh_placeholders}) OR n2.name IN ({nh_placeholders}))
            """
            for src_name, tgt_name in self.conn.execute(sql_1hop, non_hub_approved + non_hub_approved).fetchall():
                for endpoint in (src_name, tgt_name):
                    if endpoint not in approved_node_names:
                        approved_node_names.append(endpoint)

        # 1b. O(log N) 2-hop schema bridging between approved NodeTypes via indexed B-tree neighbor seeks
        if 2 <= len(approved_node_names) <= 12:
            nt_subset = approved_node_names[:8]
            nt_placeholders = ','.join('?' for _ in nt_subset)
            nt_id_rows = self.conn.execute(
                f"SELECT id, name FROM {self._nodes_tbl} WHERE type = 'NodeType' AND name IN ({nt_placeholders})",
                nt_subset,
            ).fetchall()
            neighbor_sets: Dict[str, Set[str]] = {}
            for nt_id, _nt_name in nt_id_rows:
                nbrs: Set[str] = set()
                for (tgt,) in self.conn.execute(
                    f"SELECT target_id FROM {self._edges_tbl} WHERE source_id = ? LIMIT 32", (nt_id,)
                ).fetchall():
                    nbrs.add(tgt)
                for (src,) in self.conn.execute(
                    f"SELECT source_id FROM {self._edges_tbl} WHERE target_id = ? LIMIT 32", (nt_id,)
                ).fetchall():
                    nbrs.add(src)
                neighbor_sets[nt_id] = nbrs

            bridge_ids: Set[str] = set()
            id_list = list(neighbor_sets.keys())
            for i in range(len(id_list)):
                for j in range(i + 1, len(id_list)):
                    bridge_ids.update(neighbor_sets[id_list[i]] & neighbor_sets[id_list[j]])

            if bridge_ids:
                b_placeholders = ','.join('?' for _ in bridge_ids)
                for (b_name,) in self.conn.execute(
                    f"SELECT name FROM {self._nodes_tbl} WHERE id IN ({b_placeholders}) AND type = 'NodeType'",
                    list(bridge_ids),
                ).fetchall():
                    if b_name not in approved_node_names:
                        approved_node_names.append(b_name)

        # 2. Fetch template edges connecting the approved node types, plus polymorphic sibling
        # source types for any matched (relation, target) edge (e.g. if (:Person)-[:sent]->(:Message)
        # is included, also include (:EmailAddress|WhatsAppAddress|MatrixAddress)-[:sent]->(:Message)).
        template_edges: List[Dict[str, str]] = []
        seen_template_keys: Set[Tuple[str, str, str]] = set()
        if approved_node_names:
            placeholders = ','.join('?' for _ in approved_node_names)
            sql = f"""
            SELECT n1.name, e.relation, n2.name, json_extract(e.properties, '$.description')
            FROM {self._edges_tbl} e
            JOIN {self._nodes_tbl} n1 ON e.source_id = n1.id
            JOIN {self._nodes_tbl} n2 ON e.target_id = n2.id
            WHERE n1.type = 'NodeType' AND n2.type = 'NodeType'
              AND n1.name IN ({placeholders})
              AND n2.name IN ({placeholders})
            """
            for row in self.conn.execute(sql, approved_node_names + approved_node_names).fetchall():
                key = (row[0], row[1], row[2])
                if key not in seen_template_keys:
                    seen_template_keys.add(key)
                    template_edges.append({
                        'source': row[0],
                        'relation': row[1],
                        'target': row[2],
                        'description': row[3] or ''
                    })
                    approved_relations.add(row[1])

            # Complete polymorphic sibling sources for matched (relation, target) pairs
            rel_targets = {(te['relation'], te['target']) for te in template_edges if te['target'] not in ('Person', 'Organization')}
            for rel_name, tgt_name in rel_targets:
                sql_sib = f"""
                SELECT n1.name, e.relation, n2.name, json_extract(e.properties, '$.description')
                FROM {self._edges_tbl} e
                JOIN {self._nodes_tbl} n1 ON e.source_id = n1.id
                JOIN {self._nodes_tbl} n2 ON e.target_id = n2.id
                WHERE n1.type = 'NodeType' AND n2.type = 'NodeType'
                  AND e.relation = ? AND n2.name = ?
                """
                for row in self.conn.execute(sql_sib, (rel_name, tgt_name)).fetchall():
                    key = (row[0], row[1], row[2])
                    if key not in seen_template_keys:
                        seen_template_keys.add(key)
                        template_edges.append({
                            'source': row[0],
                            'relation': row[1],
                            'target': row[2],
                            'description': row[3] or ''
                        })
                        if row[0] not in approved_node_names:
                            approved_node_names.append(row[0])

        # 3. Fetch exact node properties & descriptions
        node_types: Dict[str, Dict[str, Any]] = {}
        if approved_node_names:
            placeholders = ','.join('?' for _ in approved_node_names)
            sql = f"""
            SELECT name, properties
            FROM {self._nodes_tbl}
            WHERE type = 'NodeType' AND name IN ({placeholders})
            """
            for row in self.conn.execute(sql, approved_node_names).fetchall():
                props = json.loads(row[1] or '{}')
                fields_dict = props.get('fields', {})
                field_names = list(fields_dict.keys()) if isinstance(fields_dict, dict) else []
                # Ensure essential fields like name and id are represented
                if 'name' not in field_names:
                    field_names.append('name')
                if 'id' not in field_names:
                    field_names.insert(0, 'id')

                node_types[row[0]] = {
                    'description': props.get('description', ''),
                    'fields': field_names,
                    'stream_id': props.get('stream_id', '')
                }

        # 4. Fetch DerivedRelation virtual macros and PathSummary patterns for relevant streams/types
        relevant_streams = {nt_info['stream_id'] for nt_info in node_types.values() if nt_info.get('stream_id')}
        if extra_stream_ids:
            relevant_streams.update(s for s in extra_stream_ids if s)
        derived_macros: List[Dict[str, str]] = []
        for row in self.conn.execute(f"SELECT name, properties FROM {self._nodes_tbl} WHERE type = 'DerivedRelation'").fetchall():
            props = json.loads(row[1] or '{}')
            stream_id = props.get('stream_id', '')
            expansion = props.get('macro_expansion', '')
            if (stream_id and stream_id in relevant_streams) or any(
                f":{nt}" in expansion for nt in approved_node_names
            ):
                derived_macros.append({
                    'name': row[0],
                    'description': props.get('description', ''),
                    'expansion': expansion,
                })

        q_tokens = set(extract_keywords(query))
        path_summary_map: Dict[str, Dict[str, Any]] = {}
        for row in self.conn.execute(f"SELECT name, properties FROM {self._nodes_tbl} WHERE type = 'PathSummary'").fetchall():
            props = json.loads(row[1] or '{}')
            stream_id = props.get('stream_id', '')
            pattern = props.get('pattern', '')
            if (stream_id and stream_id in relevant_streams) or any(
                f":{nt}" in pattern for nt in approved_node_names
            ):
                summ_name = props.get('summary', row[0])
                desc = props.get('description', '')
                ps_text = f"{summ_name} {desc}".lower()
                score = sum(
                    2 if tok == summ_name.lower() else 1
                    for tok in q_tokens
                    if tok in ps_text or summ_name.lower() in tok
                )
                existing = path_summary_map.get(summ_name)
                if not existing or score > existing['score']:
                    path_summary_map[summ_name] = {
                        'summary': summ_name,
                        'pattern': pattern,
                        'description': desc,
                        'score': score,
                    }
        path_summaries = sorted(path_summary_map.values(), key=lambda p: p['score'], reverse=True)

        # Fetch example queries stored on relevant SchemaStream nodes
        stream_examples: List[Dict[str, str]] = []
        if relevant_streams:
            s_placeholders = ','.join('?' for _ in relevant_streams)
            q_tokens = set(extract_keywords(query))
            for row in self.conn.execute(
                f"SELECT properties FROM {self._nodes_tbl} WHERE type = 'SchemaStream' AND id IN ({s_placeholders})",
                list(relevant_streams),
            ).fetchall():
                props = json.loads(row[0] or '{}')
                for ex in props.get('queries', []) or []:
                    cypher_ex = (ex.get('cypher') or '').strip()
                    if not cypher_ex:
                        continue
                    ex_text = f"{ex.get('name', '')} {ex.get('description', '')} {cypher_ex}".lower()
                    score = sum(1 for tok in q_tokens if tok in ex_text)
                    stream_examples.append({
                        'name': ex.get('name', ex.get('id', 'Example')),
                        'description': ex.get('description', ''),
                        'cypher': cypher_ex,
                        'score': score,
                    })
            stream_examples.sort(key=lambda e: e['score'], reverse=True)

        # 5. Build formatted schema guide for Cypher generation prompt
        guide_lines = ["Database Schema Reference (Resolved for Query):"]
        if node_types:
            guide_lines.append("- Node Types & Properties:")
            for nt_name, nt_info in node_types.items():
                fields_str = ", ".join(nt_info['fields'])
                guide_lines.append(f"  - (:{nt_name} {{{fields_str}}}) — {nt_info['description']}")

        if template_edges:
            guide_lines.append("\n- Allowed Template Relationships:")
            for te in template_edges:
                guide_lines.append(f"  - (:{te['source']})-[:{te['relation']}]->(:{te['target']})")

        if derived_macros:
            guide_lines.append("\n- Virtual Relation Macros (usable directly in MATCH patterns):")
            for dm in derived_macros[:15]:
                guide_lines.append(f"  - (a)-[:{dm['name']}]->(b) — {dm['description']} [expands: {dm['expansion']}]")

        if path_summaries:
            derived_names = {dm['name'] for dm in derived_macros}
            guide_lines.append("\n- Virtual Family/Path Macros (use (rel)-[:<name>_of]->(person) where `rel` IS the named relative of `person`):")
            for ps in path_summaries[:15]:
                sname = ps['summary']
                of_name = sname if sname.endswith("_of") else f"{sname}_of"
                if of_name in derived_names:
                    continue
                guide_lines.append(f"  - (rel)-[:{of_name}]->(person) — `rel` is `person`'s {sname} ({ps['description']})")

        if query_functions:
            guide_lines.append("\n- Callable Procedures:")
            for fn_id, fn_info in query_functions.items():
                params_sig = ", ".join(f"{k}='...'" for k in fn_info['params'].keys())
                guide_lines.append(f"  - CALL {fn_id}({params_sig}) YIELD * — {fn_info['description']}")

        if stream_examples:
            guide_lines.append("\n- Example Queries (for syntax & schema conventions):")
            for ex in stream_examples[:3]:
                guide_lines.append(f"  - {ex['name']}: {ex['description']}")
                guide_lines.append(f"    {ex['cypher'].replace(chr(10), ' ')}")

        # Cypher construction rules
        guide_lines.append("""
Rules:
1. Output ONLY the openCypher query or procedure call inside a ```cypher ... ``` code block.
2. Rely strictly on the allowed Node Types, Properties, and Template Relationships listed above.
3. If counting results from a procedure or query, invoke procedures directly and aggregate at the end (e.g. CALL query_family_cousins(first_name='Jeff') YIELD * RETURN count(*) AS first_cousin_count). Do NOT use CALL { ... } subqueries.
4. If the user's question implies a single entity (e.g. Joanne), ALWAYS include the subject entity's identifier/name (e.g. p.id, p.name) in the RETURN clause.
5. Use OPTIONAL MATCH for downstream hops so candidate entities lacking relationships are not silently filtered out.
6. Use collect(DISTINCT ...) for multi-valued aggregations like parents or siblings.
7. Kinship paths: to find how two people are related, query variable-length kinship paths:
   MATCH p = (a:Person {name: '...'})-[:child_of|parent_of|spouse_of*1..3]-(b:Person {name: '...'})
   RETURN p.summary, p.path
   (p.summary returns genealogical relationship titles like 'sister', 'brother', 'aunt', '1st_cousin').
""")

        schema_guide = "\n".join(guide_lines)

        return DiscoveredSchema(
            query=query,
            status="SUFFICIENT",
            node_types=node_types,
            template_edges=template_edges,
            query_functions=query_functions,
            approved_relations=approved_relations,
            rounds_executed=rounds,
            evaluations=evaluations,
            schema_guide=schema_guide
        )

    def seed_from_anchors(
        self,
        anchors: List[Dict[str, Any]],
    ) -> Tuple[Dict[str, SchemaCandidate], Set[str]]:
        """Build initial SchemaCandidates and SchemaStream IDs from Step 1 SA anchors."""
        retained: Dict[str, SchemaCandidate] = {}
        extra_streams: Set[str] = set()
        inferred_node_types: Set[str] = set()
        inferred_rel_types: Set[str] = set()
        schema_meta_types = {
            "Type", "NodeType", "RelationType", "DerivedRelation",
            "ValueType", "SchemaStream", "NamedQuery", "PathSummary", "QueryFunction",
        }

        for a in anchors:
            atype = a.get("type", "")
            props = a.get("properties")
            if isinstance(props, str):
                props = json.loads(props or "{}")
            props = props or {}

            if atype in ("NodeType", "RelationType", "QueryFunction"):
                retained[a["name"]] = SchemaCandidate(
                    id=a["id"],
                    meta_type=atype,
                    name=a["name"],
                    description=props.get("description", ""),
                    stream_id=props.get("stream_id", ""),
                    aliases=props.get("aliases", []) if isinstance(props.get("aliases"), list) else [],
                    fields=props.get("fields", {}) if isinstance(props.get("fields"), dict) else {},
                    inverse=props.get("inverse"),
                    params=props.get("params", {}) if isinstance(props.get("params"), dict) else {},
                )
            elif atype == "SchemaStream":
                extra_streams.add(a["id"])
            elif atype and atype not in schema_meta_types:
                inferred_node_types.add(atype)

            path_str = a.get("path", "") or ""
            for rel_m in re.findall(r"\[:([A-Za-z0-9_]+)\]", path_str):
                inferred_rel_types.add(rel_m)

        for nt in sorted(inferred_node_types):
            if nt in retained:
                continue
            row = self.conn.execute(
                f"SELECT id, properties FROM {self._nodes_tbl} WHERE type = 'NodeType' AND name = ?",
                (nt,),
            ).fetchone()
            if row:
                props = json.loads(row[1] or "{}")
                retained[nt] = SchemaCandidate(
                    id=row[0],
                    meta_type="NodeType",
                    name=nt,
                    description=props.get("description", ""),
                    stream_id=props.get("stream_id", ""),
                    fields=props.get("fields", {}) if isinstance(props.get("fields"), dict) else {},
                )

        for rt in sorted(inferred_rel_types):
            if rt in retained:
                continue
            row = self.conn.execute(
                f"SELECT id, properties FROM {self._nodes_tbl} WHERE type = 'RelationType' AND name = ?",
                (rt,),
            ).fetchone()
            if row:
                props = json.loads(row[1] or "{}")
                retained[rt] = SchemaCandidate(
                    id=row[0],
                    meta_type="RelationType",
                    name=rt,
                    description=props.get("description", ""),
                    stream_id=props.get("stream_id", ""),
                    inverse=props.get("inverse"),
                )

        return retained, extra_streams

    def discover_schema(
        self,
        query: str,
        max_rounds: int = 3,
        verbose: bool = True,
        seed_anchors: Optional[List[Dict[str, Any]]] = None,
        fast_seeded: bool = True,
    ) -> DiscoveredSchema:
        """Run the multi-round discovery and 'Is This It?' evaluation loop."""
        if verbose:
            print(f"\n{BOLD}{MAGENTA}[Schema Discovery Loop]{RESET}")

        retained, extra_streams = self.seed_from_anchors(seed_anchors or [])
        if verbose and retained:
            print(f"  Seeded {len(retained)} schema candidate(s) from SA anchors: {', '.join(retained.keys())}")

        has_seeded_schema = any(c.meta_type in ("NodeType", "QueryFunction") for c in retained.values())
        if fast_seeded and has_seeded_schema:
            grounded = self.resolve_grounded_schema(
                query,
                retained,
                [],
                0,
                extra_stream_ids=extra_streams,
            )
            if grounded.node_types or grounded.query_functions:
                if verbose:
                    print(f"  ⚡ Fast-seeded schema resolved in 0 LLM rounds ({len(grounded.node_types)} NodeTypes, {len(grounded.template_edges)} edges)")
                return grounded

        attempted_keywords: Set[str] = set()
        evaluation_history: List[Dict[str, Any]] = []
        missing_concepts: List[str] = []

        current_keywords = extract_keywords(query)

        final_status = "INSUFFICIENT"
        for round_idx in range(1, max_rounds + 1):
            t_round_start = time.time()
            if verbose:
                print(f"  {BOLD}Round {round_idx}/{max_rounds}{RESET} (Keywords: {current_keywords})")

            # Mark keywords as attempted
            for kw in current_keywords:
                attempted_keywords.add(kw.lower())

            # 1. Deterministic search for candidates
            raw_candidates = self.search_candidate_types(current_keywords)
            # Filter out candidates already retained
            new_candidates = [c for c in raw_candidates if c.name not in retained][:8]

            if verbose:
                if new_candidates:
                    print(f"    Found {len(new_candidates)} candidate(s): {', '.join(f'[{c.meta_type}] {c.name}' for c in new_candidates)}")
                else:
                    print(f"    {YELLOW}No direct candidate matches found for keywords.{RESET}")

            # 2. Evaluate sufficiency ("Is This It?")
            eval_res = self.evaluate_candidate_schema(query, retained, new_candidates, missing_concepts)
            t_eval = time.time() - t_round_start
            final_status = eval_res.status

            eval_record = {
                "round": round_idx,
                "keywords": list(current_keywords),
                "status": eval_res.status,
                "reason": eval_res.reason,
                "useful_types": eval_res.useful_types,
                "missing_concepts": eval_res.missing_concepts,
                "suggested_keywords": eval_res.suggested_keywords,
                "latency_sec": round(t_eval, 2)
            }
            evaluation_history.append(eval_record)

            if verbose:
                status_color = GREEN if eval_res.status == "SUFFICIENT" else (YELLOW if eval_res.status == "INSUFFICIENT" else RED)
                print(f"    • Evaluation: {status_color}{eval_res.status}{RESET} ({t_eval:.2f}s)")
                print(f"    • Reason: {eval_res.reason}")

            # 3. State transition
            if eval_res.status == "SUFFICIENT":
                # Add any useful types from this round into retained
                new_map = {c.name: c for c in new_candidates}
                for name in eval_res.useful_types:
                    if name in new_map:
                        retained[name] = new_map[name]
                if verbose:
                    print(f"    ✅ Schema approved after {round_idx} round(s)!")
                break

            elif eval_res.status == "INSUFFICIENT":
                # Accumulate useful types
                new_map = {c.name: c for c in new_candidates}
                for name in eval_res.useful_types:
                    if name in new_map:
                        retained[name] = new_map[name]
                        if verbose:
                            print(f"    • Retained useful type: [{new_map[name].meta_type}] {name}")
                missing_concepts = eval_res.missing_concepts

                # Next round keywords: suggested keywords from LLM
                next_kws: List[str] = []
                for sk in eval_res.suggested_keywords:
                    for token in re.findall(r"\b[a-zA-Z0-9_-]+\b", sk):
                        tl = token.lower()
                        if tl not in STOPWORDS and tl not in attempted_keywords and tl not in next_kws:
                            next_kws.append(tl)
                current_keywords = next_kws or ["person", "relation"]

            elif eval_res.status == "NO_HELP":
                # Discard all new candidates from this round (do not pollute retained)
                if verbose:
                    print(f"    • Discarded {len(new_candidates)} candidate(s) from round {round_idx} (NO_HELP)")

                missing_concepts = eval_res.missing_concepts
                # Next round keywords: suggested keywords from LLM
                next_kws = []
                for sk in eval_res.suggested_keywords:
                    for token in re.findall(r"\b[a-zA-Z0-9_-]+\b", sk):
                        tl = token.lower()
                        if tl not in STOPWORDS and tl not in attempted_keywords and tl not in next_kws:
                            next_kws.append(tl)
                current_keywords = next_kws or ["person", "relation"]

        # Check if we succeeded
        if final_status != "SUFFICIENT" and not retained:
            raise RuntimeError(
                f"Schema discovery failed after {max_rounds} rounds. "
                f"Missing concepts: {', '.join(missing_concepts) or 'unknown'}. "
                f"Last reason: {evaluation_history[-1]['reason'] if evaluation_history else 'none'}"
            )

        return self.resolve_grounded_schema(
            query,
            retained,
            evaluation_history,
            len(evaluation_history),
            extra_stream_ids=extra_streams,
        )
