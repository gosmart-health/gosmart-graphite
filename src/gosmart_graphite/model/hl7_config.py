"""Domain models and schemas for group-scoped HL7 v2 MLLP configurations."""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from gosmart_graphite.model.auditable import AuditableNode, AuditableRelation


class HL7ConfigurationNode(AuditableNode):
    """Graph node representing a per-group HL7 v2 plain MLLP listener configuration."""

    __label__: ClassVar[str] = "HL7Configuration"

    host: str = Field(
        default="0.0.0.0",
        description="Bind host address for the HL7 MLLP TCP listener",
    )
    port: int = Field(
        ...,
        ge=1,
        le=65535,
        description="Dedicated TCP port number for this group's HL7 MLLP listener",
    )
    app_name: str = Field(
        default="GOSMART_GRAPHITE",
        description="Receiving Application name used in MSH-5 / ACK MSH-3",
    )
    facility: str = Field(
        default="GOSMART_HEALTH",
        description="Receiving Facility name used in MSH-6 / ACK MSH-4",
    )
    enabled: bool = Field(
        default=True,
        description="Whether this HL7 MLLP listener is enabled",
    )
    allowed_message_types: List[str] = Field(
        default_factory=lambda: ["ORU^R01"],
        description="Allowed HL7 MSH-9 message types (e.g. ['ORU^R01'])",
    )

    @field_validator("host", "app_name", "facility", mode="before")
    @classmethod
    def normalize_non_empty_str(cls, v: Any) -> str:
        if v is None:
            return ""
        return str(v).strip()

    @field_validator("allowed_message_types", mode="before")
    @classmethod
    def normalize_message_types(cls, v: Any) -> List[str]:
        if v is None:
            return ["ORU^R01"]
        if isinstance(v, str):
            items = [item.strip().upper() for item in v.split(",") if item.strip()]
            return items or ["ORU^R01"]
        if isinstance(v, (list, tuple, set)):
            items = [str(item).strip().upper() for item in v if str(item).strip()]
            return items or ["ORU^R01"]
        return ["ORU^R01"]

    def get_identity_subset(self) -> Dict[str, Any]:
        subset: Dict[str, Any] = {
            "entity": self.__label__,
            "host": self.host,
            "port": self.port,
        }
        if self.test_id:
            subset["test_id"] = self.test_id
        return subset


class HasHl7ConfigRelation(AuditableRelation):
    """Relationship connecting sponsoring Group -> HL7Configuration."""

    __type__: ClassVar[str] = "HAS_HL7_CONFIG"


class HL7ConfigurationCreateRequest(BaseModel):
    """API / CLI request model to register an HL7Configuration node."""

    host: str = Field(default="0.0.0.0", description="Bind host address for the MLLP listener")
    port: int = Field(..., ge=1, le=65535, description="Dedicated TCP port number for this group")
    app_name: str = Field(default="GOSMART_GRAPHITE", description="Receiving Application name (ACK MSH-3)")
    facility: str = Field(default="GOSMART_HEALTH", description="Receiving Facility name (ACK MSH-4)")
    enabled: bool = Field(default=True, description="Whether the listener is enabled")
    allowed_message_types: List[str] = Field(
        default_factory=lambda: ["ORU^R01"],
        description="Allowed HL7 MSH-9 message types",
    )
    group_id: Optional[str] = Field(
        default=None,
        description="Target Group ID/name/code to associate via HAS_HL7_CONFIG (defaults to 'GoSmart Health')",
    )
    test_id: Optional[str] = Field(default=None, description="Test identifier if ephemeral")

    @field_validator("host", "app_name", "facility", mode="before")
    @classmethod
    def strip_str(cls, v: Any) -> str:
        if v is None:
            return ""
        return str(v).strip()

    @field_validator("group_id", "test_id", mode="before")
    @classmethod
    def normalize_nullable_str(cls, v: Any) -> Optional[str]:
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        return v

    @field_validator("allowed_message_types", mode="before")
    @classmethod
    def normalize_message_types(cls, v: Any) -> List[str]:
        if v is None:
            return ["ORU^R01"]
        if isinstance(v, str):
            items = [item.strip().upper() for item in v.split(",") if item.strip()]
            return items or ["ORU^R01"]
        return [str(item).strip().upper() for item in v if str(item).strip()] or ["ORU^R01"]


class HL7ConfigurationUpdateRequest(BaseModel):
    """API request model to update mutable properties of an HL7Configuration node."""

    host: Optional[str] = Field(default=None, description="Bind host address")
    port: Optional[int] = Field(default=None, ge=1, le=65535, description="Dedicated TCP port number")
    app_name: Optional[str] = Field(default=None, description="Receiving Application name")
    facility: Optional[str] = Field(default=None, description="Receiving Facility name")
    enabled: Optional[bool] = Field(default=None, description="Whether the listener is enabled")
    allowed_message_types: Optional[List[str]] = Field(
        default=None,
        description="Allowed HL7 MSH-9 message types",
    )

    @field_validator("allowed_message_types", mode="before")
    @classmethod
    def normalize_optional_message_types(cls, v: Any) -> Optional[List[str]]:
        if v is None:
            return None
        if isinstance(v, str):
            return [item.strip().upper() for item in v.split(",") if item.strip()]
        return [str(item).strip().upper() for item in v if str(item).strip()]


class HL7ConfigurationGroupSummary(BaseModel):
    """Lightweight Group summary attached to an HL7ConfigurationResponse."""

    id: str
    name: str
    code: str
    group_type: Optional[str] = None


class HL7ConfigurationResponse(BaseModel):
    """Response model for an HL7Configuration node."""

    id: str = Field(..., description="Deterministic configuration ID")
    host: str = Field(default="0.0.0.0", description="Bind host address")
    port: int = Field(..., description="Dedicated TCP port number")
    app_name: str = Field(default="GOSMART_GRAPHITE", description="Receiving Application name")
    facility: str = Field(default="GOSMART_HEALTH", description="Receiving Facility name")
    enabled: bool = Field(default=True, description="Whether the listener is enabled")
    allowed_message_types: List[str] = Field(default_factory=list, description="Allowed HL7 MSH-9 message types")
    group_id: Optional[str] = Field(default=None, description="Primary associated Group ID")
    group_ids: List[str] = Field(default_factory=list, description="Associated Group IDs via HAS_HL7_CONFIG")
    groups: List[HL7ConfigurationGroupSummary] = Field(default_factory=list, description="Associated Group summaries")
    test_id: Optional[str] = Field(default=None, description="Test identifier if ephemeral")
    action: Optional[str] = Field(default="CREATE", description="Auditable action state")
    created_at: Optional[datetime] = Field(default=None, description="Created timestamp (UTC)")
    updated_at: Optional[datetime] = Field(default=None, description="Updated timestamp (UTC)")

    model_config = {"populate_by_name": True}
