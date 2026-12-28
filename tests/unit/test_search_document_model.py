"""Modular unit tests for decoupled search document models (SearchDocument & HasTextRelation)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from gosmart_graphite.model import (
    SEARCH_TEXT_FULLTEXT_INDEX_NAME,
    AuditableNode,
    AuditableRelation,
    DiagnosticReportFieldTag,
    HasTextRelation,
    SearchDocument,
    SearchDocumentNode,
)


def test_search_document_inheritance_and_constants() -> None:
    assert SEARCH_TEXT_FULLTEXT_INDEX_NAME == "report_text_fulltext_idx"
    assert SearchDocumentNode is SearchDocument
    assert issubclass(SearchDocument, AuditableNode)
    assert issubclass(HasTextRelation, AuditableRelation)
    assert SearchDocument.__label__ == "SearchDocument"
    assert HasTextRelation.__type__ == "HAS_TEXT"
    assert DiagnosticReportFieldTag.FINDINGS == "FINDINGS"
    assert DiagnosticReportFieldTag.CONCLUSION == "CONCLUSION"


def test_search_document_model_agnostic_fields_and_serialization() -> None:
    doc = SearchDocument(
        target_node_id="dr-node-1",
        text="Lungs are clear without consolidation.",
        targetFieldTag=DiagnosticReportFieldTag.FINDINGS,
        test_id="t_sd_1",
        ActedBy="pytest",
    )
    props = doc.to_neo4j_properties()
    assert props["id"] == doc.id
    assert props["text"] == "Lungs are clear without consolidation."
    assert props["targetFieldTag"] == "FINDINGS"
    assert props["test_id"] == "t_sd_1"
    assert "target_node_id" not in props
    assert "vector" not in props
    assert "size" not in props
    assert "modelTag" not in props


def test_search_document_deterministic_id_scoping() -> None:
    doc1 = SearchDocument(
        target_node_id="dr-1",
        text="Findings text A",
        targetFieldTag="FINDINGS",
        test_id="t_scope",
    )
    doc2 = SearchDocument(
        target_node_id="dr-1",
        text="Findings text B (updated)",
        targetFieldTag="FINDINGS",
        test_id="t_scope",
    )
    assert doc1.id == doc2.id
    assert doc1.id == SearchDocument.compute_target_scoped_id("dr-1", "FINDINGS", test_id="t_scope")

    doc_other_target = SearchDocument(
        target_node_id="dr-2",
        text="Findings text A",
        targetFieldTag="FINDINGS",
        test_id="t_scope",
    )
    assert doc_other_target.id != doc1.id

    doc_conclusion = SearchDocument(
        target_node_id="dr-1",
        text="Conclusion text",
        targetFieldTag="CONCLUSION",
        test_id="t_scope",
    )
    assert doc_conclusion.id != doc1.id

    doc_prod = SearchDocument(
        target_node_id="dr-1",
        text="Findings text A",
        targetFieldTag="FINDINGS",
    )
    assert doc_prod.id != doc1.id


@pytest.mark.parametrize(
    "kwargs",
    [
        {"text": "", "targetFieldTag": "FINDINGS"},
        {"text": "   ", "targetFieldTag": "FINDINGS"},
        {"text": "valid", "targetFieldTag": ""},
        {"text": "valid", "targetFieldTag": "   "},
        {"text": 123, "targetFieldTag": "FINDINGS"},
    ],
)
def test_search_document_validation_errors(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SearchDocument(**kwargs)  # type: ignore[arg-type]


def test_compute_target_scoped_id_rejects_empty() -> None:
    with pytest.raises(ValueError):
        SearchDocument.compute_target_scoped_id("", "FINDINGS")
    with pytest.raises(ValueError):
        SearchDocument.compute_target_scoped_id("dr-1", "   ")


def test_has_text_relation_deterministic_and_negation() -> None:
    rel1 = HasTextRelation(
        start_node_id="dr-1",
        end_node_id="doc-1",
        aspect="FINDINGS",
        test_id="t_rel",
    )
    rel2 = HasTextRelation(
        start_node_id="dr-1",
        end_node_id="doc-1",
        aspect="FINDINGS",
        test_id="t_rel",
    )
    assert rel1.id == rel2.id
    assert rel1.aspect == "FINDINGS"
    assert rel1.to_negated_type() == "NOT_HAS_TEXT"
    assert rel1.to_positive_type() == "HAS_TEXT"
