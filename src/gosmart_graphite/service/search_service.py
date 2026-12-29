"""Hybrid Lucene full-text retrieval, LLM query expansion, cosine reranking, and NLU parsing service."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, LiteralString, Optional, Sequence, Tuple, Type, TypeVar, Union, cast

from gosmart_clinical_nlu import IntentModels, ParsedUtterance, load_intent_models
from gosmart_clinical_nlu import parse_utterance as _nlu_parse_utterance
from pydantic import BaseModel

from gosmart_graphite.core.config import PROJECT_ROOT, get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.db.neo4j import Neo4jClient, neo4j_client
from gosmart_graphite.model.fhir import EncounterNode, FHIRPatientNode, ImagingStudyNode
from gosmart_graphite.model.graph import PatientNode, StudyNode
from gosmart_graphite.model.llm_config import LLM_Config
from gosmart_graphite.model.search import SearchIncludeLabel, SearchResult
from gosmart_graphite.model.search_document import SEARCH_TEXT_FULLTEXT_INDEX_NAME
from gosmart_graphite.nlu import register_graphite_intents
from gosmart_graphite.service.embedding_service import (
    DEFAULT_EMBEDDING_TAG,
    EmbeddingService,
    compute_cosine_scores,
)
from gosmart_graphite.service.group_service import (
    DEFAULT_MY_GROUP_MAX_DEPTH,
    UPWARD_GROUP_RELATION_TYPES,
    _clean_neo4j_value,
    _validate_max_depth,
)
from gosmart_graphite.service.query_expansion_service import (
    DEFAULT_MAX_ALTERNATES,
    DEFAULT_QUERY_EXPANSION_TAG,
    QueryExpansionService,
)

logger = get_logger("gosmart_gs.search_service")

DEFAULT_SEARCH_LIMIT: int = 20
DEFAULT_NLU_MODEL_PATH: str = "./nlu_models/intent_models.zip"
_CANDIDATE_OVERSAMPLE_FACTOR: int = 5
_CANDIDATE_MIN: int = 50
_CANDIDATE_MAX: int = 200
_FILTERED_LUCENE_MULTIPLIER: int = 4
_FILTERED_LUCENE_MAX: int = 1000
_DEFAULT_EMBED_CONCURRENCY: int = 8
_DEFAULT_EMBEDDING_CACHE_SIZE: int = 1024

# Escape backslash first so subsequently inserted backslashes are not double-escaped.
_LUCENE_SPECIAL_CHARS_RE = re.compile(r'([\\+\-&|!(){}\[\]^"~*?:/])')

_TModel = TypeVar("_TModel", bound=BaseModel)

_NLU_MODEL_CACHE_LOCK = threading.Lock()
_NLU_MODEL_CACHE: Dict[tuple[str, int, int], IntentModels] = {}

EmbeddingCacheKey = Tuple[Tuple[Any, ...], str, Optional[int], str]


class EmbeddingLRUCache:
    """Thread-safe in-memory LRU cache for candidate document embedding vectors."""

    def __init__(self, max_size: int = _DEFAULT_EMBEDDING_CACHE_SIZE) -> None:
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 0:
            raise ValueError(f"max_size must be a non-negative integer, got {max_size!r}")
        self._max_size = max_size
        self._entries: OrderedDict[EmbeddingCacheKey, list[float]] = OrderedDict()
        self._lock = threading.Lock()
        self._hits: int = 0
        self._misses: int = 0

    @staticmethod
    def build_key(
        text: str,
        *,
        model_tag: str,
        llm_config: Optional[LLM_Config] = None,
    ) -> EmbeddingCacheKey:
        """Build a tenant- and model-safe cache key using SHA-256 of normalized text."""
        normalized = text.strip()
        text_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        if llm_config is not None:
            fingerprint = llm_config.client_fingerprint(resolved_api_key="")
            model_name = (llm_config.model or "").strip().lower()
            dims = llm_config.dimensions_truncated or llm_config.dimensions
            return (fingerprint, model_name, dims, text_hash)
        return (("tag", model_tag), model_tag.strip().lower(), None, text_hash)

    def get(self, key: EmbeddingCacheKey) -> Optional[list[float]]:
        if self._max_size == 0:
            with self._lock:
                self._misses += 1
            return None
        with self._lock:
            vec = self._entries.get(key)
            if vec is None:
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return list(vec)

    def put(self, key: EmbeddingCacheKey, vector: Sequence[float]) -> None:
        if self._max_size == 0:
            return
        copied = list(vector)
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
            self._entries[key] = copied
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "size": len(self._entries),
                "max_size": self._max_size,
            }


def _resolve_nlu_model_path(model_path: Union[str, Path]) -> Path:
    """Resolve an NLU model bundle path against CWD first, then project root for relative paths."""
    raw = Path(model_path).expanduser()
    if raw.is_absolute():
        return raw
    cwd_candidate = raw.resolve()
    if cwd_candidate.is_file():
        return cwd_candidate
    project_candidate = (PROJECT_ROOT / raw).resolve()
    if project_candidate.is_file():
        return project_candidate
    return cwd_candidate


def _load_cached_intent_models(resolved_path: Path) -> IntentModels:
    """Load an immutable IntentModels bundle with mtime/size-keyed thread-safe caching."""
    stat = resolved_path.stat()
    cache_key = (str(resolved_path), stat.st_mtime_ns, stat.st_size)
    with _NLU_MODEL_CACHE_LOCK:
        cached = _NLU_MODEL_CACHE.get(cache_key)
        if cached is not None:
            return cached
        register_graphite_intents()
        models = load_intent_models(resolved_path)
        _NLU_MODEL_CACHE[cache_key] = models
        return models


def _escape_cypher_identifier(identifier: str) -> str:
    """Validate and backtick-escape a Cypher identifier (such as a full-text index name)."""
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError(f"index_name must be a non-empty string, got {identifier!r}")
    clean = identifier.strip()
    if any(ch in clean for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"index_name contains invalid control characters: {identifier!r}")
    escaped = clean.replace("`", "``")
    return f"`{escaped}`"


def _escape_lucene_phrase(phrase: str) -> str:
    """Escape Lucene special syntax characters and normalize whitespace for a search phrase."""
    if not isinstance(phrase, str):
        return ""
    collapsed = " ".join(phrase.split())
    if not collapsed:
        return ""
    escaped = _LUCENE_SPECIAL_CHARS_RE.sub(r"\\\1", collapsed)
    # Guard against reserved boolean keywords parsed as operators inside Lucene expressions.
    tokens = [f"\\{tok}" if tok.upper() in ("AND", "OR", "NOT") else tok for tok in escaped.split()]
    return " ".join(tokens)


def _build_lucene_query(phrases: Sequence[str]) -> str:
    """Combine original and alternate phrases into an escaped Lucene OR query string."""
    escaped_parts: list[str] = []
    seen: set[str] = set()
    for phrase in phrases:
        escaped = _escape_lucene_phrase(phrase)
        if not escaped:
            continue
        key = escaped.lower()
        if key in seen:
            continue
        seen.add(key)
        escaped_parts.append(f"({escaped})")
    return " OR ".join(escaped_parts)


def _validate_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError(f"limit must be a positive integer, got {limit!r}")
    return limit


def _validate_min_score(min_score: Optional[float]) -> Optional[float]:
    if min_score is None:
        return None
    if isinstance(min_score, bool) or not isinstance(min_score, (int, float)):
        raise ValueError(f"min_score must be a float in [0.0, 1.0], got {min_score!r}")
    score = float(min_score)
    if not math.isfinite(score) or score < 0.0 or score > 1.0:
        raise ValueError(f"min_score must be finite and within [0.0, 1.0], got {min_score!r}")
    return score


def _normalize_include_labels(
    include: Optional[Sequence[Union[SearchIncludeLabel, str]]],
) -> FrozenSet[SearchIncludeLabel]:
    if not include:
        return frozenset()
    normalized: set[SearchIncludeLabel] = set()
    for item in include:
        if isinstance(item, SearchIncludeLabel):
            normalized.add(item)
        elif isinstance(item, str):
            try:
                normalized.add(SearchIncludeLabel(item.strip()))
            except ValueError as exc:
                valid = ", ".join(lbl.value for lbl in SearchIncludeLabel)
                raise ValueError(f"Unsupported include label {item!r}. Expected one of: {valid}") from exc
        else:
            raise ValueError(f"include entries must be SearchIncludeLabel or str, got {item!r}")
    return frozenset(normalized)


def _normalize_string_filter(values: Optional[Sequence[str]]) -> Optional[List[str]]:
    if not values:
        return None
    cleaned = [v.strip() for v in values if isinstance(v, str) and v.strip()]
    return list(dict.fromkeys(cleaned)) if cleaned else None


def _compute_candidate_k(limit: int) -> int:
    return min(max(limit * _CANDIDATE_OVERSAMPLE_FACTOR, _CANDIDATE_MIN), _CANDIDATE_MAX)


def _compute_lucene_limit(candidate_k: int, *, has_filters: bool) -> int:
    if has_filters:
        return min(candidate_k * _FILTERED_LUCENE_MULTIPLIER, _FILTERED_LUCENE_MAX)
    return candidate_k


def _build_group_scope_preamble(
    *,
    has_group_id: bool,
    has_accessible_groups: bool,
) -> str:
    if has_group_id and has_accessible_groups:
        return """
    OPTIONAL MATCH (root_grp:Group {id: $group_id})
    WHERE $include_deleted
       OR ((root_grp.Action IS NULL OR root_grp.Action <> 'DELETE')
           AND coalesce(root_grp.is_active, true) = true)
    OPTIONAL MATCH sub_path = (sub_grp:Group)-[:BELONGS_TO*1..]->(root_grp)
    WHERE root_grp IS NOT NULL
      AND ALL(
        n IN nodes(sub_path)
        WHERE 'Group' IN labels(n)
          AND ($include_deleted
               OR ((n.Action IS NULL OR n.Action <> 'DELETE')
                   AND coalesce(n.is_active, true) = true))
      )
      AND ALL(
        gr IN relationships(sub_path)
        WHERE NOT type(gr) STARTS WITH 'NOT_'
          AND ($include_deleted OR gr.Action IS NULL OR gr.Action <> 'DELETE')
      )
    WITH root_grp, collect(DISTINCT sub_grp.id) AS sub_ids
    WITH CASE
      WHEN root_grp IS NULL THEN []
      ELSE [root_grp.id] + sub_ids
    END AS requested_group_ids
    OPTIONAL MATCH (acc_grp:Group)
    WHERE acc_grp.id IN $accessible_group_ids
      AND ($include_deleted
           OR ((acc_grp.Action IS NULL OR acc_grp.Action <> 'DELETE')
               AND coalesce(acc_grp.is_active, true) = true))
    OPTIONAL MATCH acc_sub_path = (acc_sub:Group)-[:BELONGS_TO*1..]->(acc_grp)
    WHERE acc_grp IS NOT NULL
      AND ALL(
        n IN nodes(acc_sub_path)
        WHERE 'Group' IN labels(n)
          AND ($include_deleted
               OR ((n.Action IS NULL OR n.Action <> 'DELETE')
                   AND coalesce(n.is_active, true) = true))
      )
      AND ALL(
        gr IN relationships(acc_sub_path)
        WHERE NOT type(gr) STARTS WITH 'NOT_'
          AND ($include_deleted OR gr.Action IS NULL OR gr.Action <> 'DELETE')
      )
    WITH requested_group_ids,
         collect(DISTINCT acc_grp.id) + collect(DISTINCT acc_sub.id) AS permitted_group_ids
    WITH [gid IN requested_group_ids WHERE gid IN permitted_group_ids] AS allowed_group_ids
    WHERE size(allowed_group_ids) > 0
    """
    if has_accessible_groups:
        return """
    OPTIONAL MATCH (acc_grp:Group)
    WHERE acc_grp.id IN $accessible_group_ids
      AND ($include_deleted
           OR ((acc_grp.Action IS NULL OR acc_grp.Action <> 'DELETE')
               AND coalesce(acc_grp.is_active, true) = true))
    OPTIONAL MATCH acc_sub_path = (acc_sub:Group)-[:BELONGS_TO*1..]->(acc_grp)
    WHERE acc_grp IS NOT NULL
      AND ALL(
        n IN nodes(acc_sub_path)
        WHERE 'Group' IN labels(n)
          AND ($include_deleted
               OR ((n.Action IS NULL OR n.Action <> 'DELETE')
                   AND coalesce(n.is_active, true) = true))
      )
      AND ALL(
        gr IN relationships(acc_sub_path)
        WHERE NOT type(gr) STARTS WITH 'NOT_'
          AND ($include_deleted OR gr.Action IS NULL OR gr.Action <> 'DELETE')
      )
    WITH [gid IN collect(DISTINCT acc_grp.id) + collect(DISTINCT acc_sub.id) WHERE gid IS NOT NULL] AS allowed_group_ids
    WHERE size(allowed_group_ids) > 0
    """
    return """
    OPTIONAL MATCH (root_grp:Group {id: $group_id})
    WHERE $include_deleted
       OR ((root_grp.Action IS NULL OR root_grp.Action <> 'DELETE')
           AND coalesce(root_grp.is_active, true) = true)
    OPTIONAL MATCH sub_path = (sub_grp:Group)-[:BELONGS_TO*1..]->(root_grp)
    WHERE root_grp IS NOT NULL
      AND ALL(
        n IN nodes(sub_path)
        WHERE 'Group' IN labels(n)
          AND ($include_deleted
               OR ((n.Action IS NULL OR n.Action <> 'DELETE')
                   AND coalesce(n.is_active, true) = true))
      )
      AND ALL(
        gr IN relationships(sub_path)
        WHERE NOT type(gr) STARTS WITH 'NOT_'
          AND ($include_deleted OR gr.Action IS NULL OR gr.Action <> 'DELETE')
      )
    WITH root_grp, collect(DISTINCT sub_grp.id) AS sub_ids
    WITH CASE
      WHEN root_grp IS NULL THEN []
      ELSE [root_grp.id] + sub_ids
    END AS allowed_group_ids
    WHERE size(allowed_group_ids) > 0
    """


def _build_nearest_group_filter_clause(max_group_depth: int) -> str:
    """Build a deduplicated level-by-level BFS Cypher clause to find each target's nearest owning :Group."""
    depth = _validate_max_depth(max_group_depth)
    hop_clauses = [
        """
        CALL (found, frontier, visited) {
            UNWIND CASE WHEN size(found) = 0 AND size(frontier) > 0 THEN frontier ELSE [] END AS a
            MATCH (a)-[rel]-(b)
            WHERE type(rel) IN $upward_rel_types
              AND NOT b IN visited
              AND NOT 'System' IN labels(b)
              AND NOT type(rel) STARTS WITH 'NOT_'
              AND ($include_deleted OR b.Action IS NULL OR b.Action <> 'DELETE')
              AND ($include_deleted OR rel.Action IS NULL OR rel.Action <> 'DELETE')
              AND (type(rel) <> 'MEMBER_OF' OR coalesce(rel.status, 'ACTIVE') = 'ACTIVE')
            WITH b,
                 min(
                   CASE
                     WHEN type(rel) = 'MEMBER_OF' AND coalesce(rel.is_primary, false) = true
                     THEN 0
                     ELSE 1
                   END
                 ) AS pri
            WITH collect(
                   CASE
                     WHEN 'Group' IN labels(b)
                          AND ($include_deleted OR coalesce(b.is_active, true) = true)
                     THEN {g: b, pri: pri}
                   END
                 ) AS raw_hits,
                 collect(CASE WHEN NOT 'Group' IN labels(b) THEN b END) AS raw_next
            RETURN [x IN raw_hits WHERE x IS NOT NULL] AS step_found,
                   [x IN raw_next WHERE x IS NOT NULL] AS step_next
        }
        WITH CASE WHEN size(found) > 0 THEN found ELSE step_found END AS found,
             CASE WHEN size(found) > 0 THEN [] ELSE step_next END AS frontier,
             CASE WHEN size(found) > 0 THEN visited ELSE visited + step_next END AS visited
        """
        for _ in range(depth)
    ]
    hops_cypher = "\n".join(hop_clauses)
    return f"""
    CALL (target) {{
        WITH target,
             CASE
               WHEN 'Group' IN labels(target)
                    AND ($include_deleted
                         OR ((target.Action IS NULL OR target.Action <> 'DELETE')
                             AND coalesce(target.is_active, true) = true))
               THEN [{{g: target, pri: 1}}]
               ELSE []
             END AS found,
             CASE
               WHEN 'Group' IN labels(target) OR 'System' IN labels(target)
               THEN []
               ELSE [target]
             END AS frontier,
             [target] AS visited
        {hops_cypher}
        UNWIND found AS hit
        WITH hit.g AS g, hit.pri AS pri
        RETURN g.id AS owning_group_id
        ORDER BY pri ASC, g.code ASC, g.id ASC
        LIMIT 1
    }}
    WITH target, d, r, lucene_score, allowed_group_ids, owning_group_id
    WHERE owning_group_id IN allowed_group_ids
    """


def _build_fulltext_candidate_cypher(
    *,
    has_group_filter: bool,
    has_accessible_groups: bool = False,
    has_group_id: Optional[bool] = None,
    has_test_id: bool,
    max_group_depth: int,
) -> LiteralString:
    """Build Cypher query retrieving filtered :SearchDocument candidates from Neo4j Lucene FULLTEXT index."""
    effective_has_group_id = has_group_filter if has_group_id is None else has_group_id
    any_group_filter = effective_has_group_id or has_accessible_groups
    group_preamble = (
        _build_group_scope_preamble(
            has_group_id=effective_has_group_id,
            has_accessible_groups=has_accessible_groups,
        )
        if any_group_filter
        else ""
    )
    group_filter_clause = _build_nearest_group_filter_clause(max_group_depth) if any_group_filter else ""
    test_id_clause = "d.test_id = $test_id" if has_test_id else "d.test_id IS NULL"

    query = f"""
    {group_preamble}
    CALL db.index.fulltext.queryNodes($index_name, $lucene_query, {{limit: $lucene_limit}})
    YIELD node AS d, score AS lucene_score
    MATCH (target)-[r:HAS_TEXT]->(d)
    WHERE {test_id_clause}
      AND ($target_field_tags IS NULL OR d.targetFieldTag IN $target_field_tags)
      AND ($target_labels IS NULL OR any(lbl IN labels(target) WHERE lbl IN $target_labels))
      AND ($include_deleted
           OR ((d.Action IS NULL OR d.Action <> 'DELETE')
               AND (r.Action IS NULL OR r.Action <> 'DELETE')
               AND (target.Action IS NULL OR target.Action <> 'DELETE')))
    {group_filter_clause}
    WITH target, d, r, lucene_score,
         (coalesce(d.Action, '') = 'DELETE'
          OR coalesce(r.Action, '') = 'DELETE'
          OR coalesce(target.Action, '') = 'DELETE') AS is_deleted
    ORDER BY lucene_score DESC, d.targetFieldTag ASC, d.id ASC
    LIMIT $candidate_k
    RETURN head(labels(target)) AS node_label,
           target.id AS node_id,
           d.id AS document_id,
           coalesce(d.text, '') AS text,
           d.targetFieldTag AS target_field_tag,
           lucene_score AS lucene_score,
           is_deleted AS is_deleted
    """
    return cast(LiteralString, query)


def _build_context_hydration_clauses(
    include_set: FrozenSet[SearchIncludeLabel],
) -> tuple[str, list[str]]:
    clauses: list[str] = []
    return_fields: list[str] = []

    if SearchIncludeLabel.ENCOUNTER in include_set:
        clauses.append(
            """
            CALL (target) {
                OPTIONAL MATCH (target)-[rel_enc:PERFORMED_IN|HAS_ENCOUNTER]->(enc_rel:Encounter)
                WHERE ($include_deleted OR rel_enc.Action IS NULL OR rel_enc.Action <> 'DELETE')
                  AND ($include_deleted OR enc_rel.Action IS NULL OR enc_rel.Action <> 'DELETE')
                WITH CASE WHEN 'Encounter' IN labels(target) THEN target ELSE enc_rel END AS enc
                ORDER BY enc.id ASC
                RETURN properties(enc) AS encounter_props
                LIMIT 1
            }
            """
        )
        return_fields.append("encounter_props AS encounter_props")

    if SearchIncludeLabel.FHIR_PATIENT in include_set:
        clauses.append(
            """
            CALL (target) {
                OPTIONAL MATCH (target)-[rel_fp1:SUBJECT]->(fp1:FHIR_Patient)
                WHERE ($include_deleted OR rel_fp1.Action IS NULL OR rel_fp1.Action <> 'DELETE')
                  AND ($include_deleted OR fp1.Action IS NULL OR fp1.Action <> 'DELETE')
                OPTIONAL MATCH (target)-[rel_enc_fp:PERFORMED_IN|HAS_ENCOUNTER]->(enc_fp:Encounter)
                               -[rel_fp2:SUBJECT]->(fp2:FHIR_Patient)
                WHERE ($include_deleted OR rel_enc_fp.Action IS NULL OR rel_enc_fp.Action <> 'DELETE')
                  AND ($include_deleted OR enc_fp.Action IS NULL OR enc_fp.Action <> 'DELETE')
                  AND ($include_deleted OR rel_fp2.Action IS NULL OR rel_fp2.Action <> 'DELETE')
                  AND ($include_deleted OR fp2.Action IS NULL OR fp2.Action <> 'DELETE')
                WITH coalesce(CASE WHEN 'FHIR_Patient' IN labels(target) THEN target ELSE null END, fp1, fp2) AS fp
                ORDER BY fp.id ASC
                RETURN properties(fp) AS fhir_patient_props
                LIMIT 1
            }
            """
        )
        return_fields.append("fhir_patient_props AS fhir_patient_props")

    if SearchIncludeLabel.IMAGING_STUDY in include_set:
        clauses.append(
            """
            CALL (target) {
                OPTIONAL MATCH (target)-[rel_is1:BASED_ON_STUDY]->(is1:ImagingStudy)
                WHERE ($include_deleted OR rel_is1.Action IS NULL OR rel_is1.Action <> 'DELETE')
                  AND ($include_deleted OR is1.Action IS NULL OR is1.Action <> 'DELETE')
                OPTIONAL MATCH (target)-[rel_enc_is:PERFORMED_IN|HAS_ENCOUNTER]->(enc_is:Encounter)
                               <-[rel_is2:PERFORMED_IN]-(is2:ImagingStudy)
                WHERE ($include_deleted OR rel_enc_is.Action IS NULL OR rel_enc_is.Action <> 'DELETE')
                  AND ($include_deleted OR enc_is.Action IS NULL OR enc_is.Action <> 'DELETE')
                  AND ($include_deleted OR rel_is2.Action IS NULL OR rel_is2.Action <> 'DELETE')
                  AND ($include_deleted OR is2.Action IS NULL OR is2.Action <> 'DELETE')
                WITH target, collect(DISTINCT is1) AS is1_list, collect(DISTINCT is2) AS is2_list
                WITH [
                    x IN (CASE WHEN 'ImagingStudy' IN labels(target) THEN [target] ELSE [] END)
                         + is1_list + is2_list
                    WHERE x IS NOT NULL
                ] AS imgs
                UNWIND CASE WHEN size(imgs) = 0 THEN [null] ELSE imgs END AS img
                WITH DISTINCT img
                ORDER BY img.id ASC
                RETURN [x IN collect(properties(img)) WHERE x IS NOT NULL] AS imaging_studies_props
            }
            """
        )
        return_fields.append("imaging_studies_props AS imaging_studies_props")

    if SearchIncludeLabel.PATIENT in include_set:
        clauses.append(
            """
            CALL (target) {
                OPTIONAL MATCH (target)-[rel_p1:SUBJECT]->(fp_p1:FHIR_Patient)<-[rel_sa1:SAME_AS]-(p1:Patient)
                WHERE ($include_deleted OR rel_p1.Action IS NULL OR rel_p1.Action <> 'DELETE')
                  AND ($include_deleted OR fp_p1.Action IS NULL OR fp_p1.Action <> 'DELETE')
                  AND ($include_deleted OR rel_sa1.Action IS NULL OR rel_sa1.Action <> 'DELETE')
                  AND ($include_deleted OR p1.Action IS NULL OR p1.Action <> 'DELETE')
                OPTIONAL MATCH (target)-[rel_pe:PERFORMED_IN|HAS_ENCOUNTER]->(enc_p:Encounter)
                               -[rel_p2:SUBJECT]->(fp_p2:FHIR_Patient)<-[rel_sa2:SAME_AS]-(p2:Patient)
                WHERE ($include_deleted OR rel_pe.Action IS NULL OR rel_pe.Action <> 'DELETE')
                  AND ($include_deleted OR enc_p.Action IS NULL OR enc_p.Action <> 'DELETE')
                  AND ($include_deleted OR rel_p2.Action IS NULL OR rel_p2.Action <> 'DELETE')
                  AND ($include_deleted OR fp_p2.Action IS NULL OR fp_p2.Action <> 'DELETE')
                  AND ($include_deleted OR rel_sa2.Action IS NULL OR rel_sa2.Action <> 'DELETE')
                  AND ($include_deleted OR p2.Action IS NULL OR p2.Action <> 'DELETE')
                OPTIONAL MATCH (p3:Patient)-[rel_hs3:HAS_STUDY]->(target)
                WHERE 'Study' IN labels(target)
                  AND ($include_deleted OR rel_hs3.Action IS NULL OR rel_hs3.Action <> 'DELETE')
                  AND ($include_deleted OR p3.Action IS NULL OR p3.Action <> 'DELETE')
                OPTIONAL MATCH (target)-[rel_bs_p:BASED_ON_STUDY]->(is_p:ImagingStudy)
                               -[rel_rs_p:REFERENCES_STUDY]->(st_p:Study)<-[rel_hs4:HAS_STUDY]-(p4:Patient)
                WHERE ($include_deleted OR rel_bs_p.Action IS NULL OR rel_bs_p.Action <> 'DELETE')
                  AND ($include_deleted OR is_p.Action IS NULL OR is_p.Action <> 'DELETE')
                  AND ($include_deleted OR rel_rs_p.Action IS NULL OR rel_rs_p.Action <> 'DELETE')
                  AND ($include_deleted OR st_p.Action IS NULL OR st_p.Action <> 'DELETE')
                  AND ($include_deleted OR rel_hs4.Action IS NULL OR rel_hs4.Action <> 'DELETE')
                  AND ($include_deleted OR p4.Action IS NULL OR p4.Action <> 'DELETE')
                WITH coalesce(
                  CASE WHEN 'Patient' IN labels(target) THEN target ELSE null END,
                  p1, p2, p3, p4
                ) AS pat
                ORDER BY pat.id ASC
                RETURN properties(pat) AS patient_props
                LIMIT 1
            }
            """
        )
        return_fields.append("patient_props AS patient_props")

    if SearchIncludeLabel.STUDY in include_set:
        clauses.append(
            """
            CALL (target) {
                OPTIONAL MATCH (target)-[rel_bs1:BASED_ON_STUDY]->(is_s1:ImagingStudy)
                               -[rel_rs1:REFERENCES_STUDY]->(st1:Study)
                WHERE ($include_deleted OR rel_bs1.Action IS NULL OR rel_bs1.Action <> 'DELETE')
                  AND ($include_deleted OR is_s1.Action IS NULL OR is_s1.Action <> 'DELETE')
                  AND ($include_deleted OR rel_rs1.Action IS NULL OR rel_rs1.Action <> 'DELETE')
                  AND ($include_deleted OR st1.Action IS NULL OR st1.Action <> 'DELETE')
                OPTIONAL MATCH (target)-[rel_enc_s:PERFORMED_IN|HAS_ENCOUNTER]->(enc_s:Encounter)
                               <-[rel_pi_s:PERFORMED_IN]-(is_s2:ImagingStudy)
                               -[rel_rs2:REFERENCES_STUDY]->(st2:Study)
                WHERE ($include_deleted OR rel_enc_s.Action IS NULL OR rel_enc_s.Action <> 'DELETE')
                  AND ($include_deleted OR enc_s.Action IS NULL OR enc_s.Action <> 'DELETE')
                  AND ($include_deleted OR rel_pi_s.Action IS NULL OR rel_pi_s.Action <> 'DELETE')
                  AND ($include_deleted OR is_s2.Action IS NULL OR is_s2.Action <> 'DELETE')
                  AND ($include_deleted OR rel_rs2.Action IS NULL OR rel_rs2.Action <> 'DELETE')
                  AND ($include_deleted OR st2.Action IS NULL OR st2.Action <> 'DELETE')
                OPTIONAL MATCH (target)-[rel_bo_s:BASED_ON]->(sr_s:ServiceRequest)-[rel_fb_s:FULFILLED_BY]->(st3:Study)
                WHERE ($include_deleted OR rel_bo_s.Action IS NULL OR rel_bo_s.Action <> 'DELETE')
                  AND ($include_deleted OR sr_s.Action IS NULL OR sr_s.Action <> 'DELETE')
                  AND ($include_deleted OR rel_fb_s.Action IS NULL OR rel_fb_s.Action <> 'DELETE')
                  AND ($include_deleted OR st3.Action IS NULL OR st3.Action <> 'DELETE')
                WITH target,
                     collect(DISTINCT st1) AS st1_list,
                     collect(DISTINCT st2) AS st2_list,
                     collect(DISTINCT st3) AS st3_list
                WITH [
                    x IN (CASE WHEN 'Study' IN labels(target) THEN [target] ELSE [] END)
                         + st1_list + st2_list + st3_list
                    WHERE x IS NOT NULL
                ] AS sts
                UNWIND CASE WHEN size(sts) = 0 THEN [null] ELSE sts END AS st
                WITH DISTINCT st
                ORDER BY st.id ASC
                RETURN [x IN collect(properties(st)) WHERE x IS NOT NULL] AS studies_props
            }
            """
        )
        return_fields.append("studies_props AS studies_props")

    return "\n".join(clauses), return_fields


def _build_context_hydration_cypher(include_set: FrozenSet[SearchIncludeLabel]) -> LiteralString:
    """Build post-LIMIT hydration Cypher query executed strictly for winning target node IDs."""
    context_clauses, return_fields = _build_context_hydration_clauses(include_set)
    fields_cypher = ",\n           ".join(return_fields)
    query = f"""
    UNWIND $target_ids AS tid
    MATCH (target {{id: tid}})
    {context_clauses}
    RETURN target.id AS node_id,
           {fields_cypher}
    """
    return cast(LiteralString, query)


def _hydrate_node(model_cls: Type[_TModel], raw: Any) -> Optional[_TModel]:
    if not raw or not isinstance(raw, dict):
        return None
    cleaned = _clean_neo4j_value(raw)
    if not isinstance(cleaned, dict):
        return None
    return model_cls.model_validate(cleaned)


def _hydrate_node_list(model_cls: Type[_TModel], raw_list: Any) -> List[_TModel]:
    if not raw_list or not isinstance(raw_list, list):
        return []
    hydrated: List[_TModel] = []
    for item in raw_list:
        node = _hydrate_node(model_cls, item)
        if node is not None:
            hydrated.append(node)
    return hydrated


def _apply_context_hydration(
    results: List[SearchResult],
    hydration_rows: Sequence[Any],
    include_set: FrozenSet[SearchIncludeLabel],
) -> List[SearchResult]:
    by_node_id: dict[str, dict[str, Any]] = {}
    for row in hydration_rows:
        if not isinstance(row, dict):
            continue
        cleaned = _clean_neo4j_value(row)
        nid = str(cleaned.get("node_id") or "")
        if nid:
            by_node_id[nid] = cleaned

    for res in results:
        extra = by_node_id.get(res.node_id)
        if not extra:
            continue
        if SearchIncludeLabel.ENCOUNTER in include_set:
            res.encounter = _hydrate_node(EncounterNode, extra.get("encounter_props"))
        if SearchIncludeLabel.FHIR_PATIENT in include_set:
            res.fhir_patient = _hydrate_node(FHIRPatientNode, extra.get("fhir_patient_props"))
        if SearchIncludeLabel.IMAGING_STUDY in include_set:
            res.imaging_studies = _hydrate_node_list(ImagingStudyNode, extra.get("imaging_studies_props"))
        if SearchIncludeLabel.PATIENT in include_set:
            res.patient = _hydrate_node(PatientNode, extra.get("patient_props"))
        if SearchIncludeLabel.STUDY in include_set:
            res.studies = _hydrate_node_list(StudyNode, extra.get("studies_props"))
    return results


def _rank_and_deduplicate_candidates(
    candidates: Sequence[Dict[str, Any]],
    *,
    queries: Sequence[str],
    query_vectors: Sequence[Sequence[float]],
    candidate_vector_map: Dict[str, list[float]],
    model_tag: str,
    min_score: Optional[float],
    limit: int,
) -> List[SearchResult]:
    """Score candidates by max cosine similarity across expanded queries and deduplicate per target node."""
    # Pre-filter candidates that have non-empty text and a computed vector.
    scorable: list[tuple[Dict[str, Any], list[float]]] = []
    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        cleaned = _clean_neo4j_value(raw)
        text = str(cleaned.get("text") or "").strip()
        vec = candidate_vector_map.get(text)
        if not vec:
            continue
        scorable.append((cleaned, vec))

    if not scorable or not query_vectors:
        return []

    target_vectors = [vec for _, vec in scorable]
    # score_matrix[q_idx][c_idx] -> cosine similarity in [0.0, 1.0]
    score_matrix = [compute_cosine_scores(q_vec, target_vectors) for q_vec in query_vectors]

    # Track best winning document per target node_id.
    best_by_node: dict[str, tuple[tuple[float, float, str, str], SearchResult]] = {}

    for c_idx, (cand, _) in enumerate(scorable):
        best_score = -1.0
        best_query = queries[0]
        for q_idx, q_scores in enumerate(score_matrix):
            q_score = q_scores[c_idx]
            if q_score > best_score:
                best_score = q_score
                best_query = queries[q_idx]

        node_id = str(cand.get("node_id") or "")
        if not node_id:
            continue
        lucene_score_raw = cand.get("lucene_score")
        lucene_score = float(lucene_score_raw) if lucene_score_raw is not None else 0.0
        field_tag = cand.get("target_field_tag")
        doc_id = cand.get("document_id")

        sort_key = (
            best_score,
            lucene_score,
            # Invert ascending tie-breakers by keeping a separate comparison for dedup.
            "" if field_tag is None else str(field_tag),
            "" if doc_id is None else str(doc_id),
        )
        candidate_result = SearchResult(
            score=best_score,
            lucene_score=lucene_score,
            matched_query=best_query,
            node_label=str(cand.get("node_label") or ""),
            node_id=node_id,
            text=str(cand.get("text") or ""),
            target_field_tag=field_tag,
            model_tag=model_tag,
            document_id=doc_id,
            is_deleted=bool(cand.get("is_deleted", False)),
        )

        existing = best_by_node.get(node_id)
        if existing is None:
            best_by_node[node_id] = (sort_key, candidate_result)
        else:
            prev_key = existing[0]
            if (sort_key[0], sort_key[1]) > (prev_key[0], prev_key[1]) or (
                (sort_key[0], sort_key[1]) == (prev_key[0], prev_key[1])
                and (sort_key[2], sort_key[3]) < (prev_key[2], prev_key[3])
            ):
                best_by_node[node_id] = (sort_key, candidate_result)

    winning = [entry[1] for entry in best_by_node.values()]
    if min_score is not None:
        winning = [r for r in winning if r.score >= min_score]

    winning.sort(key=lambda r: (-r.score, -(r.lucene_score or 0.0), r.node_id))
    return winning[:limit]


class SearchService:
    """Hybrid Lucene full-text retrieval, LLM query expansion, cosine reranking, and NLU parsing service."""

    def __init__(
        self,
        embedding_service: Optional[EmbeddingService] = None,
        client: Optional[Neo4jClient] = None,
        index_name: str = SEARCH_TEXT_FULLTEXT_INDEX_NAME,
        *,
        query_expansion_service: Optional[QueryExpansionService] = None,
        embedding_cache: Optional[EmbeddingLRUCache] = None,
        embed_concurrency: int = _DEFAULT_EMBED_CONCURRENCY,
        nlu_model_path: Optional[Union[str, Path]] = None,
        intent_models: Optional[IntentModels] = None,
        require_nlu_model: bool = False,
    ) -> None:
        _escape_cypher_identifier(index_name)
        if isinstance(embed_concurrency, bool) or not isinstance(embed_concurrency, int) or embed_concurrency <= 0:
            raise ValueError(f"embed_concurrency must be a positive integer, got {embed_concurrency!r}")
        self.client = client or neo4j_client
        self.embedding_service = embedding_service or EmbeddingService()
        self.query_expansion_service = query_expansion_service or QueryExpansionService()
        self.embedding_cache = embedding_cache if embedding_cache is not None else EmbeddingLRUCache()
        self.embed_concurrency = embed_concurrency
        self.index_name = index_name.strip()
        self.nlu_model_path: Optional[Path] = None
        self.intent_models: Optional[IntentModels] = self._init_nlu_models(
            nlu_model_path=nlu_model_path,
            intent_models=intent_models,
            require_nlu_model=require_nlu_model,
        )

    def _init_nlu_models(
        self,
        *,
        nlu_model_path: Optional[Union[str, Path]],
        intent_models: Optional[IntentModels],
        require_nlu_model: bool,
    ) -> Optional[IntentModels]:
        if intent_models is not None:
            return intent_models

        explicit_path = nlu_model_path is not None
        configured_path: Union[str, Path] = (
            nlu_model_path if nlu_model_path is not None else get_settings().NLU_MODEL_PATH
        )
        resolved = _resolve_nlu_model_path(configured_path)
        self.nlu_model_path = resolved

        if not resolved.is_file():
            if explicit_path or require_nlu_model:
                raise FileNotFoundError(
                    f"Clinical NLU model bundle not found at '{resolved}'. "
                    "Train the bundle with: uv run gosmart-clinical-nlu train "
                    "--training-dir training --out nlu_models/intent_models.zip"
                )
            logger.warning(
                "nlu_model_bundle_missing",
                nlu_model_path=str(resolved),
                hint="Run 'uv run gosmart-clinical-nlu train --training-dir training "
                "--out nlu_models/intent_models.zip'",
            )
            return None

        models = _load_cached_intent_models(resolved)
        logger.info(
            "nlu_models_loaded",
            nlu_model_path=str(resolved),
            intents=list(models.names),
            spacy_version=models.spacy_version,
        )
        return models

    @property
    def nlu_ready(self) -> bool:
        """Return True when the clinical NLU intent models are loaded and ready to parse utterances."""
        return self.intent_models is not None

    def parse_utterance(
        self,
        utterance: str,
        *,
        ref_date: Optional[datetime] = None,
    ) -> ParsedUtterance:
        """Parse a clinical query utterance into its matched intent, confidence scores, and slots."""
        if not isinstance(utterance, str):
            raise ValueError(f"utterance must be a string, got {type(utterance).__name__}")
        if self.intent_models is None:
            raise RuntimeError(
                f"Clinical NLU intent models are not loaded (expected bundle at '{self.nlu_model_path}'). "
                "Train the bundle with: uv run gosmart-clinical-nlu train "
                "--training-dir training --out nlu_models/intent_models.zip"
            )
        return _nlu_parse_utterance(utterance.strip(), self.intent_models, ref_date=ref_date)

    @staticmethod
    def _prepare_search_context(
        query: str,
        group_id: Optional[str],
        *,
        accessible_group_ids: Optional[Sequence[str]] = None,
        limit: int,
        min_score: Optional[float],
        tag: str,
        expansion_tag: str,
        max_alternates: int,
        include: Optional[Sequence[Union[SearchIncludeLabel, str]]],
        target_labels: Optional[Sequence[str]],
        target_field_tags: Optional[Sequence[str]],
        include_deleted: bool,
        test_id: Optional[str],
        max_group_depth: int,
    ) -> Optional[Dict[str, Any]]:
        valid_limit = _validate_limit(limit)
        valid_min_score = _validate_min_score(min_score)
        valid_depth = _validate_max_depth(max_group_depth)
        include_set = _normalize_include_labels(include)
        if isinstance(max_alternates, bool) or not isinstance(max_alternates, int) or max_alternates < 0:
            raise ValueError(f"max_alternates must be a non-negative integer, got {max_alternates!r}")

        clean_query = query.strip() if isinstance(query, str) else ""
        if not clean_query:
            return None

        # Multi-group ReBAC fail-closed semantics: explicit empty list means zero permitted groups.
        norm_accessible_groups: Optional[List[str]] = None
        if accessible_group_ids is not None:
            norm_accessible_groups = _normalize_string_filter(accessible_group_ids) or []
            if not norm_accessible_groups:
                return None

        clean_group_id = group_id.strip() if isinstance(group_id, str) and group_id.strip() else None
        clean_test_id = test_id.strip() if isinstance(test_id, str) and test_id.strip() else None
        clean_tag = tag.strip() if isinstance(tag, str) and tag.strip() else DEFAULT_EMBEDDING_TAG
        clean_exp_tag = (
            expansion_tag.strip()
            if isinstance(expansion_tag, str) and expansion_tag.strip()
            else DEFAULT_QUERY_EXPANSION_TAG
        )
        norm_target_labels = _normalize_string_filter(target_labels)
        norm_field_tags = _normalize_string_filter(target_field_tags)
        candidate_k = _compute_candidate_k(valid_limit)
        has_filters = bool(
            clean_group_id
            or norm_accessible_groups is not None
            or clean_test_id
            or norm_target_labels
            or norm_field_tags
            or not include_deleted
        )

        return {
            "query": clean_query,
            "group_id": clean_group_id,
            "accessible_group_ids": norm_accessible_groups,
            "limit": valid_limit,
            "candidate_k": candidate_k,
            "lucene_limit": _compute_lucene_limit(candidate_k, has_filters=has_filters),
            "min_score": valid_min_score,
            "tag": clean_tag,
            "expansion_tag": clean_exp_tag,
            "max_alternates": max_alternates,
            "include_set": include_set,
            "target_labels": norm_target_labels,
            "target_field_tags": norm_field_tags,
            "include_deleted": bool(include_deleted),
            "test_id": clean_test_id,
            "max_group_depth": valid_depth,
            "has_filters": has_filters,
        }

    def _build_fulltext_params(self, ctx: Dict[str, Any], lucene_query: str) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "index_name": self.index_name,
            "lucene_query": lucene_query,
            "lucene_limit": ctx["lucene_limit"],
            "candidate_k": ctx["candidate_k"],
            "target_labels": ctx["target_labels"],
            "target_field_tags": ctx["target_field_tags"],
            "include_deleted": ctx["include_deleted"],
        }
        has_any_group = ctx["group_id"] is not None or ctx["accessible_group_ids"] is not None
        if ctx["group_id"] is not None:
            params["group_id"] = ctx["group_id"]
        if ctx["accessible_group_ids"] is not None:
            params["accessible_group_ids"] = ctx["accessible_group_ids"]
        if has_any_group:
            params["upward_rel_types"] = list(UPWARD_GROUP_RELATION_TYPES)
        if ctx["test_id"] is not None:
            params["test_id"] = ctx["test_id"]
        return params

    async def _resolve_embedding_config_if_supported(self, ctx: Dict[str, Any]) -> Optional[LLM_Config]:
        resolver = getattr(self.embedding_service, "resolve_config_async", None)
        if callable(resolver):
            return await resolver(
                tag=ctx["tag"],
                group_id=ctx["group_id"],
                test_id=ctx["test_id"],
            )
        return None

    async def _embed_queries_and_candidates_async(
        self,
        *,
        queries: Sequence[str],
        candidates: Sequence[Dict[str, Any]],
        ctx: Dict[str, Any],
        llm_config: Optional[LLM_Config],
    ) -> tuple[list[list[float]], dict[str, list[float]]]:
        semaphore = asyncio.Semaphore(self.embed_concurrency)

        # Deduplicate unique non-empty candidate texts while preserving order.
        unique_texts: list[str] = []
        seen_texts: set[str] = set()
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            text = str(cand.get("text") or "").strip()
            if text and text not in seen_texts:
                seen_texts.add(text)
                unique_texts.append(text)

        candidate_vector_map: dict[str, list[float]] = {}
        missing_texts: list[tuple[str, EmbeddingCacheKey]] = []
        for text in unique_texts:
            cache_key = EmbeddingLRUCache.build_key(
                text,
                model_tag=ctx["tag"],
                llm_config=llm_config,
            )
            cached = self.embedding_cache.get(cache_key)
            if cached is not None:
                candidate_vector_map[text] = cached
            else:
                missing_texts.append((text, cache_key))

        async def _embed_one(text: str, *, is_query: bool) -> list[float]:
            async with semaphore:
                return await self.embedding_service.embed_text_async(
                    text,
                    is_query=is_query,
                    group_id=ctx["group_id"],
                    tag=ctx["tag"],
                    test_id=ctx["test_id"],
                    llm_config=llm_config,
                )

        query_tasks = [_embed_one(q, is_query=True) for q in queries]
        cand_tasks = [_embed_one(text, is_query=False) for text, _ in missing_texts]

        all_vectors = await asyncio.gather(*query_tasks, *cand_tasks)
        query_count = len(query_tasks)
        query_vectors = all_vectors[:query_count]
        new_cand_vectors = all_vectors[query_count:]

        for (text, cache_key), vec in zip(missing_texts, new_cand_vectors):
            self.embedding_cache.put(cache_key, vec)
            candidate_vector_map[text] = vec

        return query_vectors, candidate_vector_map

    async def search_async(
        self,
        query: str,
        group_id: Optional[str] = None,
        *,
        accessible_group_ids: Optional[Sequence[str]] = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        min_score: Optional[float] = None,
        tag: str = DEFAULT_EMBEDDING_TAG,
        expansion_tag: str = DEFAULT_QUERY_EXPANSION_TAG,
        max_alternates: int = DEFAULT_MAX_ALTERNATES,
        include: Optional[Sequence[Union[SearchIncludeLabel, str]]] = None,
        target_labels: Optional[Sequence[str]] = None,
        target_field_tags: Optional[Sequence[str]] = None,
        include_deleted: bool = False,
        test_id: Optional[str] = None,
        max_group_depth: int = DEFAULT_MY_GROUP_MAX_DEPTH,
    ) -> List[SearchResult]:
        """Asynchronously execute LLM-expanded Lucene full-text retrieval + cosine reranking."""
        ctx = self._prepare_search_context(
            query,
            group_id,
            accessible_group_ids=accessible_group_ids,
            limit=limit,
            min_score=min_score,
            tag=tag,
            expansion_tag=expansion_tag,
            max_alternates=max_alternates,
            include=include,
            target_labels=target_labels,
            target_field_tags=target_field_tags,
            include_deleted=include_deleted,
            test_id=test_id,
            max_group_depth=max_group_depth,
        )
        if ctx is None:
            return []

        # 1. Expand query via LLM (gracefully falls back to [] with WARNING on error/unconfigured).
        alternates: list[str] = []
        if ctx["max_alternates"] > 0:
            alternates = await self.query_expansion_service.expand_query_async(
                ctx["query"],
                group_id=ctx["group_id"],
                tag=ctx["expansion_tag"],
                max_alternates=ctx["max_alternates"],
                test_id=ctx["test_id"],
            )
        all_queries = [ctx["query"], *alternates]

        # 2. Retrieve filtered candidates from Neo4j Lucene FULLTEXT index.
        lucene_query = _build_lucene_query(all_queries)
        if not lucene_query:
            return []

        has_group_id = ctx["group_id"] is not None
        has_accessible = ctx["accessible_group_ids"] is not None
        candidate_cypher = _build_fulltext_candidate_cypher(
            has_group_filter=has_group_id or has_accessible,
            has_group_id=has_group_id,
            has_accessible_groups=has_accessible,
            has_test_id=ctx["test_id"] is not None,
            max_group_depth=ctx["max_group_depth"],
        )
        params = self._build_fulltext_params(ctx, lucene_query)
        candidate_rows = await self.client.execute_query(candidate_cypher, params)
        if not candidate_rows:
            return []

        # 3. Resolve embedding LLM_Config once and vectorize queries + uncached candidates concurrently.
        llm_config = await self._resolve_embedding_config_if_supported(ctx)
        query_vectors, candidate_vector_map = await self._embed_queries_and_candidates_async(
            queries=all_queries,
            candidates=candidate_rows,
            ctx=ctx,
            llm_config=llm_config,
        )

        # 4. Score by max cosine similarity across expanded queries, deduplicate per target node, slice to limit.
        results = _rank_and_deduplicate_candidates(
            candidate_rows,
            queries=all_queries,
            query_vectors=query_vectors,
            candidate_vector_map=candidate_vector_map,
            model_tag=ctx["tag"],
            min_score=ctx["min_score"],
            limit=ctx["limit"],
        )

        logger.info(
            "search_hybrid_completed",
            group_id=ctx["group_id"],
            tag=ctx["tag"],
            expansion_tag=ctx["expansion_tag"],
            alternates=alternates,
            candidate_count=len(candidate_rows),
            result_count=len(results),
            cache_stats=self.embedding_cache.stats(),
        )

        # 5. Hydrate optional related graph context strictly for winning <= limit target nodes.
        if results and ctx["include_set"]:
            hydration_cypher = _build_context_hydration_cypher(ctx["include_set"])
            hydration_rows = await self.client.execute_query(
                hydration_cypher,
                {
                    "target_ids": [r.node_id for r in results],
                    "include_deleted": ctx["include_deleted"],
                },
            )
            results = _apply_context_hydration(results, hydration_rows, ctx["include_set"])

        return results

    def search(
        self,
        query: str,
        group_id: Optional[str] = None,
        *,
        accessible_group_ids: Optional[Sequence[str]] = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        min_score: Optional[float] = None,
        tag: str = DEFAULT_EMBEDDING_TAG,
        expansion_tag: str = DEFAULT_QUERY_EXPANSION_TAG,
        max_alternates: int = DEFAULT_MAX_ALTERNATES,
        include: Optional[Sequence[Union[SearchIncludeLabel, str]]] = None,
        target_labels: Optional[Sequence[str]] = None,
        target_field_tags: Optional[Sequence[str]] = None,
        include_deleted: bool = False,
        test_id: Optional[str] = None,
        max_group_depth: int = DEFAULT_MY_GROUP_MAX_DEPTH,
    ) -> List[SearchResult]:
        """Synchronously execute LLM-expanded Lucene retrieval + cosine reranking.

        Safe to call from both synchronous scripts and environments with an active asyncio event loop.
        """
        coro = self.search_async(
            query,
            group_id,
            accessible_group_ids=accessible_group_ids,
            limit=limit,
            min_score=min_score,
            tag=tag,
            expansion_tag=expansion_tag,
            max_alternates=max_alternates,
            include=include,
            target_labels=target_labels,
            target_field_tags=target_field_tags,
            include_deleted=include_deleted,
            test_id=test_id,
            max_group_depth=max_group_depth,
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(asyncio.run, coro)
                return future.result()

        return asyncio.run(coro)


search_service = SearchService()

__all__ = [
    "DEFAULT_NLU_MODEL_PATH",
    "DEFAULT_SEARCH_LIMIT",
    "EmbeddingLRUCache",
    "IntentModels",
    "ParsedUtterance",
    "SearchService",
    "_build_fulltext_candidate_cypher",
    "_build_lucene_query",
    "_compute_candidate_k",
    "_compute_lucene_limit",
    "_escape_lucene_phrase",
    "search_service",
]
