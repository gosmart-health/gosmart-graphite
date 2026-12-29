"""Decoupled full-text search document node and :HAS_TEXT relationship models."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, ClassVar, Dict, Optional

from pydantic import Field, field_validator

from gosmart_graphite.model.auditable import AuditableNode, AuditableRelation, generate_deterministic_id

SEARCH_TEXT_FULLTEXT_INDEX_NAME: str = "report_text_fulltext_idx"


class DiagnosticReportFieldTag(StrEnum):
    """Canonical targetFieldTag / aspect values for indexed DiagnosticReport sections."""

    FINDINGS = "FINDINGS"
    CONCLUSION = "CONCLUSION"


class SearchDocument(AuditableNode):
    """Auditable model-agnostic graph node storing indexed searchable text (:SearchDocument)."""

    __label__: ClassVar[str] = "SearchDocument"

    text: str = Field(
        ...,
        description="Extracted plain-text content indexed by the Lucene FULLTEXT index",
    )
    targetFieldTag: str = Field(
        ...,
        description=(
            "Tag identifying the field on the target node that the text represents (e.g. 'FINDINGS', 'CONCLUSION')"
        ),
    )
    target_node_id: Optional[str] = Field(
        default=None,
        exclude=True,
        description="Deterministic ID of the target node used for target-scoped deterministic ID derivation",
    )

    @field_validator("targetFieldTag", "text", mode="before")
    @classmethod
    def validate_required_str(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Field must be a non-empty string.")
        return v.strip()

    @field_validator("target_node_id", mode="before")
    @classmethod
    def normalize_target_node_id(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        raise ValueError("target_node_id must be a string or None.")

    def get_identity_subset(self) -> Dict[str, Any]:
        subset: Dict[str, Any] = {
            "entity": self.__label__,
            "targetFieldTag": self.targetFieldTag,
        }
        if self.target_node_id:
            subset["target_node_id"] = self.target_node_id
        if self.test_id:
            subset["test_id"] = self.test_id
        return subset

    @classmethod
    def compute_target_scoped_id(
        cls,
        target_node_id: str,
        target_field_tag: str,
        test_id: Optional[str] = None,
    ) -> str:
        """Compute a deterministic UUIDv5 scoped to (target_node_id, targetFieldTag[, test_id])."""
        clean_target = target_node_id.strip() if isinstance(target_node_id, str) else ""
        clean_field_tag = target_field_tag.strip() if isinstance(target_field_tag, str) else ""
        if not clean_target or not clean_field_tag:
            raise ValueError(
                "target_node_id and target_field_tag must both be non-empty "
                "to compute a target-scoped SearchDocument ID."
            )
        subset: Dict[str, Any] = {
            "entity": cls.__label__,
            "target_node_id": clean_target,
            "targetFieldTag": clean_field_tag,
        }
        if test_id and str(test_id).strip():
            subset["test_id"] = str(test_id).strip()
        return generate_deterministic_id(subset)

    def to_neo4j_properties(self) -> Dict[str, Any]:
        """Serialize model fields for Neo4j property storage."""
        data = self.model_dump()
        for k, val in list(data.items()):
            if isinstance(val, datetime):
                data[k] = val.isoformat()
        return data


SearchDocumentNode = SearchDocument


class HasTextRelation(AuditableRelation):
    """Relationship (:HAS_TEXT) connecting (target domain node)-[:HAS_TEXT]->(:SearchDocument)."""

    __type__: ClassVar[str] = "HAS_TEXT"

    aspect: Optional[str] = Field(
        default=None,
        description=(
            "Tag identifying the aspect of the target node associated with the text (e.g. 'FINDINGS', 'CONCLUSION')"
        ),
    )

    @field_validator("aspect", mode="before")
    @classmethod
    def normalize_aspect(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        raise ValueError("aspect must be a string or None.")


__all__ = [
    "SEARCH_TEXT_FULLTEXT_INDEX_NAME",
    "DiagnosticReportFieldTag",
    "SearchDocument",
    "SearchDocumentNode",
    "HasTextRelation",
]
