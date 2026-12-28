"""Modular unit tests for hybrid Lucene + LLM query expansion + cosine reranking SearchService."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from gosmart_graphite.model import (
    SEARCH_TEXT_FULLTEXT_INDEX_NAME,
    EncounterNode,
    FHIRPatientNode,
    ImagingStudyNode,
    PatientNode,
    SearchIncludeLabel,
    SearchResult,
    StudyNode,
)
from gosmart_graphite.model.llm_config import LLM_Config
from gosmart_graphite.service.embedding_service import DEFAULT_EMBEDDING_TAG
from gosmart_graphite.service.query_expansion_service import DEFAULT_QUERY_EXPANSION_TAG
from gosmart_graphite.service.search_service import (
    DEFAULT_SEARCH_LIMIT,
    EmbeddingLRUCache,
    SearchService,
    _build_fulltext_candidate_cypher,
    _build_lucene_query,
    _compute_candidate_k,
    _compute_lucene_limit,
    _escape_lucene_phrase,
)


def _make_async_client(responses: list[list[dict[str, Any]]]) -> tuple[MagicMock, list[tuple[str, dict[str, Any]]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    idx = {"i": 0}

    async def _exec(query: str, parameters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        calls.append((query, dict(parameters or {})))
        rows = responses[idx["i"]] if idx["i"] < len(responses) else []
        idx["i"] += 1
        return rows

    mock_client = MagicMock()
    mock_client.execute_query = AsyncMock(side_effect=_exec)
    return mock_client, calls


def _sample_candidate(
    *,
    node_id: str = "dr-1",
    node_label: str = "DiagnosticReport",
    document_id: str = "doc-1",
    text: str = "Lungs are clear without consolidation.",
    target_field_tag: str = "FINDINGS",
    lucene_score: float = 2.5,
    is_deleted: bool = False,
) -> dict[str, Any]:
    return {
        "node_id": node_id,
        "node_label": node_label,
        "document_id": document_id,
        "text": text,
        "target_field_tag": target_field_tag,
        "lucene_score": lucene_score,
        "is_deleted": is_deleted,
    }


def _make_stub_embedder(
    vectors: dict[str, list[float]],
    *,
    llm_config: LLM_Config | None = None,
) -> MagicMock:
    svc = MagicMock()
    svc.resolve_config_async = AsyncMock(return_value=llm_config)

    async def _embed(text: str, *, is_query: bool = False, **_kwargs: Any) -> list[float]:
        return list(vectors[text])

    svc.embed_text_async = AsyncMock(side_effect=_embed)
    return svc


def test_lucene_escaping_and_query_building() -> None:
    assert _escape_lucene_phrase("") == ""
    assert _escape_lucene_phrase("   ") == ""
    assert _escape_lucene_phrase("acute (PE) + CHF / COPD?") == r"acute \(PE\) \+ CHF \/ COPD\?"
    assert _escape_lucene_phrase("heart AND lung OR brain NOT liver") == r"heart \AND lung \OR brain \NOT liver"

    query = _build_lucene_query(["pulmonary embolism", "PE", "pe", "  ", "lung clot"])
    assert query == "(pulmonary embolism) OR (PE) OR (lung clot)"
    assert _build_lucene_query(["   ", ""]) == ""


def test_candidate_k_and_filtered_lucene_limit_caps() -> None:
    assert _compute_candidate_k(1) == 50
    assert _compute_candidate_k(10) == 50
    assert _compute_candidate_k(20) == 100
    assert _compute_candidate_k(50) == 200
    assert _compute_candidate_k(500) == 200

    assert _compute_lucene_limit(50, has_filters=False) == 50
    assert _compute_lucene_limit(50, has_filters=True) == 200
    assert _compute_lucene_limit(200, has_filters=True) == 800
    assert _compute_lucene_limit(250, has_filters=True) == 1000


def test_embedding_lru_cache_eviction_and_tenant_isolation() -> None:
    cache = EmbeddingLRUCache(max_size=2)
    cfg_a = LLM_Config(tag="embedding-v1", provider="googleai", model="gemini-embedding-2", dimensions=4)
    cfg_b = LLM_Config(tag="embedding-v1", provider="ollama", model="nomic-embed-text", url="http://host:11434")

    k1 = EmbeddingLRUCache.build_key("same text", model_tag="embedding-v1", llm_config=cfg_a)
    k2 = EmbeddingLRUCache.build_key("same text", model_tag="embedding-v1", llm_config=cfg_b)
    k3 = EmbeddingLRUCache.build_key("third text", model_tag="embedding-v1", llm_config=cfg_a)
    assert k1 != k2  # Same tag, different provider/model must never collide

    cache.put(k1, [1.0, 0.0])
    cache.put(k2, [0.0, 1.0])
    assert cache.get(k1) == [1.0, 0.0]  # k1 becomes MRU
    cache.put(k3, [0.5, 0.5])  # evicts k2 (LRU)
    assert cache.get(k2) is None
    assert cache.get(k1) == [1.0, 0.0]
    assert cache.get(k3) == [0.5, 0.5]
    stats = cache.stats()
    assert stats["hits"] == 3
    assert stats["misses"] == 1
    assert stats["size"] == 2


def test_build_fulltext_candidate_cypher_filters() -> None:
    unscoped = _build_fulltext_candidate_cypher(has_group_filter=False, has_test_id=False, max_group_depth=4)
    assert "CALL db.index.fulltext.queryNodes($index_name, $lucene_query, {limit: $lucene_limit})" in unscoped
    assert "MATCH (target)-[r:HAS_TEXT]->(d)" in unscoped
    assert "d.test_id IS NULL" in unscoped
    assert "allowed_group_ids" not in unscoped
    assert "LIMIT $candidate_k" in unscoped

    scoped = _build_fulltext_candidate_cypher(has_group_filter=True, has_test_id=True, max_group_depth=3)
    assert "d.test_id = $test_id" in scoped
    assert "allowed_group_ids" in scoped
    assert "WITH target, d, r, lucene_score, allowed_group_ids, owning_group_id" in scoped


@pytest.mark.anyio
async def test_search_async_pipeline_expansion_max_cosine_dedup_and_hydration() -> None:
    # dr-1 has 2 sections (FINDINGS & CONCLUSION); dr-2 matches alternate query "PE" strongly!
    candidates = [
        _sample_candidate(
            node_id="dr-1",
            document_id="doc-1f",
            text="Acute lobar consolidation.",
            target_field_tag="FINDINGS",
            lucene_score=5.0,
        ),
        _sample_candidate(
            node_id="dr-1",
            document_id="doc-1c",
            text="Consistent with pneumonia.",
            target_field_tag="CONCLUSION",
            lucene_score=3.0,
        ),
        _sample_candidate(
            node_id="dr-2",
            document_id="doc-2c",
            text="Segmental pulmonary thromboembolism.",
            target_field_tag="CONCLUSION",
            lucene_score=1.5,
        ),
    ]
    hydration_rows = [
        {
            "node_id": "dr-2",
            "encounter_props": {"id": "enc-n2", "resource_id": "enc-2", "resource": "{}"},
            "fhir_patient_props": {"id": "fp-n2", "resource_id": "fp-2", "resource": "{}"},
            "imaging_studies_props": [{"id": "is-n2", "resource_id": "is-2", "resource": "{}"}],
            "patient_props": {"id": "p-n2", "patient_id": "MRN-2"},
            "studies_props": [{"id": "s-n2", "study_instance_uid": "1.2.3.4"}],
        },
        {
            "node_id": "dr-1",
            "encounter_props": {"id": "enc-n1", "resource_id": "enc-1", "resource": "{}"},
            "fhir_patient_props": None,
            "imaging_studies_props": [],
            "patient_props": None,
            "studies_props": [],
        },
    ]
    mock_client, calls = _make_async_client([candidates, hydration_rows])
    mock_qe = MagicMock()
    mock_qe.expand_query_async = AsyncMock(return_value=["PE"])

    vectors = {
        "lung clot": [1.0, 0.0],
        "PE": [0.0, 1.0],
        "Acute lobar consolidation.": [0.8, 0.0],  # cos = 1.0 with [1,0] -> score 1.0? Wait use angled vector!
        "Consistent with pneumonia.": [0.6, 0.8],
        "Segmental pulmonary thromboembolism.": [0.0, 1.0],  # perfect match to "PE" -> score 1.0
    }
    # Make dr-1 FINDINGS score lower than dr-2 so reranking flips Lucene ordering!
    vectors["Acute lobar consolidation."] = [0.6, 0.8]  # max vs [1,0]=0.8, vs [0,1]=0.9
    vectors["Consistent with pneumonia."] = [0.5, 0.5]

    mock_emb = _make_stub_embedder(vectors)
    svc = SearchService(
        embedding_service=mock_emb,
        query_expansion_service=mock_qe,
        client=mock_client,
        index_name=SEARCH_TEXT_FULLTEXT_INDEX_NAME,
    )

    results = await svc.search_async(
        "lung clot",
        group_id="grp-1",
        limit=2,
        include=[
            SearchIncludeLabel.ENCOUNTER,
            SearchIncludeLabel.FHIR_PATIENT,
            SearchIncludeLabel.IMAGING_STUDY,
            SearchIncludeLabel.PATIENT,
            SearchIncludeLabel.STUDY,
        ],
        test_id="t_srch_1",
    )

    assert len(calls) == 2
    assert calls[0][1]["index_name"] == SEARCH_TEXT_FULLTEXT_INDEX_NAME
    assert calls[0][1]["lucene_query"] == "(lung clot) OR (PE)"
    assert calls[0][1]["candidate_k"] == 50
    assert calls[0][1]["lucene_limit"] == 200  # 4x over-fetch for filtered query
    assert calls[1][1]["target_ids"] == ["dr-2", "dr-1"]  # post-limit hydration ONLY for winning IDs

    mock_qe.expand_query_async.assert_awaited_once_with(
        "lung clot",
        group_id="grp-1",
        tag=DEFAULT_QUERY_EXPANSION_TAG,
        max_alternates=3,
        test_id="t_srch_1",
    )

    assert [r.node_id for r in results] == ["dr-2", "dr-1"]
    assert isinstance(results[0], SearchResult)
    assert results[0].score == pytest.approx(1.0)
    assert results[0].matched_query == "PE"
    assert results[0].lucene_score == pytest.approx(1.5)
    assert results[0].document_id == "doc-2c"
    assert results[0].model_tag == DEFAULT_EMBEDDING_TAG
    assert isinstance(results[0].encounter, EncounterNode)
    assert isinstance(results[0].fhir_patient, FHIRPatientNode)
    assert results[0].imaging_studies and isinstance(results[0].imaging_studies[0], ImagingStudyNode)
    assert isinstance(results[0].patient, PatientNode)
    assert results[0].studies and isinstance(results[0].studies[0], StudyNode)

    # Deduplicated dr-1 picks FINDINGS (score 0.9 with "PE")
    assert results[1].document_id == "doc-1f"
    assert results[1].matched_query == "PE"
    assert results[1].score == pytest.approx(0.9, abs=1e-5)


@pytest.mark.anyio
async def test_search_async_reuses_cached_candidate_vectors_across_queries() -> None:
    candidates = [_sample_candidate(node_id="dr-1", text="Shared report text.")]
    mock_client, _ = _make_async_client([candidates, candidates])
    mock_qe = MagicMock()
    mock_qe.expand_query_async = AsyncMock(return_value=[])
    cfg = LLM_Config(tag=DEFAULT_EMBEDDING_TAG, provider="googleai", model="gemini-embedding-2", dimensions=2)
    mock_emb = _make_stub_embedder({"my query": [1.0, 0.0], "Shared report text.": [1.0, 0.0]}, llm_config=cfg)

    svc = SearchService(embedding_service=mock_emb, query_expansion_service=mock_qe, client=mock_client)
    res1 = await svc.search_async("my query")
    res2 = await svc.search_async("my query")

    assert len(res1) == 1 and len(res2) == 1
    # First call: 1 query + 1 candidate = 2; second call: 1 query + 0 candidate (cache hit!) = 1 -> total 3
    assert mock_emb.embed_text_async.await_count == 3
    assert svc.embedding_cache.stats()["hits"] == 1
    assert svc.embedding_cache.stats()["misses"] == 1


@pytest.mark.anyio
async def test_search_async_respects_concurrency_limit_and_min_score() -> None:
    candidates = [
        _sample_candidate(node_id=f"dr-{i}", document_id=f"doc-{i}", text=f"text {i}", lucene_score=float(10 - i))
        for i in range(6)
    ]
    mock_client, _ = _make_async_client([candidates])
    mock_qe = MagicMock()
    mock_qe.expand_query_async = AsyncMock(return_value=[])

    active = 0
    max_active = 0

    async def _slow_embed(text: str, *, is_query: bool = False, **_kwargs: Any) -> list[float]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        if text in ("q", "text 0"):
            return [1.0, 0.0]
        return [-1.0, 0.0]  # cosine score 0.0

    mock_emb = MagicMock()
    mock_emb.resolve_config_async = AsyncMock(return_value=None)
    mock_emb.embed_text_async = AsyncMock(side_effect=_slow_embed)

    svc = SearchService(
        embedding_service=mock_emb,
        query_expansion_service=mock_qe,
        client=mock_client,
        embed_concurrency=2,
    )
    results = await svc.search_async("q", min_score=0.5, limit=DEFAULT_SEARCH_LIMIT)
    assert max_active <= 2
    assert [r.node_id for r in results] == ["dr-0"]


def test_search_sync_wrapper_and_validation() -> None:
    candidates = [_sample_candidate(node_id="dr-sync", text="Sync report.")]
    mock_client, _ = _make_async_client([candidates])
    mock_qe = MagicMock()
    mock_qe.expand_query_async = AsyncMock(return_value=[])
    mock_emb = _make_stub_embedder({"sync query": [1.0, 0.0], "Sync report.": [1.0, 0.0]})

    svc = SearchService(embedding_service=mock_emb, query_expansion_service=mock_qe, client=mock_client)
    assert svc.search("   ") == []

    res = svc.search("sync query")
    assert [r.node_id for r in res] == ["dr-sync"]
    assert res[0].matched_query == "sync query"

    with pytest.raises(ValueError):
        svc.search("sync query", limit=0)
    with pytest.raises(ValueError):
        svc.search("sync query", min_score=1.5)
    with pytest.raises(ValueError):
        svc.search("sync query", max_alternates=-1)
    with pytest.raises(ValueError):
        SearchService(embed_concurrency=0)


@pytest.mark.anyio
async def test_search_async_accessible_group_ids_rebac_semantics() -> None:
    # 1. Explicit empty list fails closed without touching Neo4j, LLM expansion, or embedder
    mock_client_empty, calls_empty = _make_async_client([])
    mock_qe = MagicMock()
    mock_qe.expand_query_async = AsyncMock(return_value=[])
    mock_emb = _make_stub_embedder({"pneumonia": [1.0, 0.0]})
    svc_empty = SearchService(embedding_service=mock_emb, query_expansion_service=mock_qe, client=mock_client_empty)
    assert await svc_empty.search_async("pneumonia", accessible_group_ids=[]) == []
    assert await svc_empty.search_async("pneumonia", accessible_group_ids=["   "]) == []
    assert calls_empty == []
    mock_qe.expand_query_async.assert_not_awaited()
    mock_emb.embed_text_async.assert_not_awaited()

    # 2. Multi-group accessible_group_ids without group_id uses permitted group Cypher preamble
    cypher_multi = _build_fulltext_candidate_cypher(
        has_group_filter=True,
        has_group_id=False,
        has_accessible_groups=True,
        has_test_id=False,
        max_group_depth=4,
    )
    assert "acc_grp.id IN $accessible_group_ids" in cypher_multi
    assert "$group_id" not in cypher_multi

    # 3. Intersection when both group_id and accessible_group_ids are supplied
    cypher_both = _build_fulltext_candidate_cypher(
        has_group_filter=True,
        has_group_id=True,
        has_accessible_groups=True,
        has_test_id=True,
        max_group_depth=4,
    )
    assert "requested_group_ids" in cypher_both
    assert "permitted_group_ids" in cypher_both
    assert "WHERE gid IN permitted_group_ids" in cypher_both

    # 4. Runtime call forwards deduplicated accessible_group_ids and upward_rel_types
    candidates = [_sample_candidate(node_id="dr-rebac", text="Clear lungs.")]
    mock_client, calls = _make_async_client([candidates])
    mock_emb_ok = _make_stub_embedder({"clear": [1.0, 0.0], "Clear lungs.": [1.0, 0.0]})
    svc = SearchService(embedding_service=mock_emb_ok, query_expansion_service=mock_qe, client=mock_client)
    res = await svc.search_async(
        "clear",
        group_id="grp-a",
        accessible_group_ids=["grp-a", " grp-b ", "grp-a"],
    )
    assert [r.node_id for r in res] == ["dr-rebac"]
    assert calls[0][1]["group_id"] == "grp-a"
    assert calls[0][1]["accessible_group_ids"] == ["grp-a", "grp-b"]
    assert calls[0][1]["upward_rel_types"]
