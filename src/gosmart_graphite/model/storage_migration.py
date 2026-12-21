"""Domain models and API schemas for bidirectional (local <-> cloud) storage migration."""

from datetime import datetime
from enum import Enum
from typing import Any, ClassVar, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from gosmart_graphite.model.auditable import AuditableNode


class MigrationStatus(str, Enum):
    """Lifecycle status of a storage migration job."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    PAUSING = "PAUSING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_ERRORS = "COMPLETED_WITH_ERRORS"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class MigrationDirection(str, Enum):
    """Supported migration directions (cloud-to-cloud is intentionally excluded)."""

    LOCAL_TO_CLOUD = "LOCAL_TO_CLOUD"
    CLOUD_TO_LOCAL = "CLOUD_TO_LOCAL"


class VerifyMode(str, Enum):
    """Post-copy verification modes."""

    ZERO_EGRESS = "zero_egress"
    SHA256_READBACK = "sha256_readback"


class StorageMigrationJobNode(AuditableNode):
    """Auditable graph node tracking a single storage migration job and its aggregate progress.

    Per-object success nodes are intentionally omitted to avoid graph bloat;
    only failed objects produce dedicated StorageMigrationFailure records.
    """

    __label__: ClassVar[str] = "StorageMigrationJob"

    job_key: str = Field(..., description="Unique key identifying this migration job for deterministic ID derivation")
    source_root_uri: str = Field(..., description="Canonicalized source storage root URI")
    dest_root_uri: str = Field(..., description="Canonicalized destination storage root URI")
    direction: MigrationDirection = Field(..., description="LOCAL_TO_CLOUD or CLOUD_TO_LOCAL")
    status: MigrationStatus = Field(default=MigrationStatus.PENDING, description="Current job lifecycle status")
    verify_mode: VerifyMode = Field(
        default=VerifyMode.ZERO_EGRESS,
        description="Verification mode: zero_egress (default) or sha256_readback",
    )
    delete_source: bool = Field(
        default=False,
        description="Whether to delete source objects after verified copy and graph commit",
    )
    invalidate_representations: bool = Field(
        default=True,
        description="Soft-delete cached :HAS_REPRESENTATION edges so they regenerate lazily",
    )
    dry_run: bool = Field(default=False, description="True if job represents a planning/dry-run snapshot")
    group_id: Optional[str] = Field(default=None, description="Optional Group ID scope filter")
    study_instance_uid: Optional[str] = Field(default=None, description="Optional Study Instance UID scope filter")
    last_cursor_instance_id: Optional[str] = Field(
        default=None,
        description="Last processed :Instance node ID for resumable pagination",
    )
    total_count: int = Field(default=0, ge=0, description="Total candidate instances identified")
    completed_count: int = Field(default=0, ge=0, description="Instances copied, verified, and updated in graph")
    skipped_count: int = Field(
        default=0,
        ge=0,
        description="Instances skipped (already migrated or concurrently updated)",
    )
    failed_count: int = Field(default=0, ge=0, description="Instances that failed migration")
    source_deleted_count: int = Field(default=0, ge=0, description="Source objects deleted after verified commit")
    representations_invalidated_count: int = Field(
        default=0,
        ge=0,
        description="Cached :HAS_REPRESENTATION edges soft-deleted",
    )
    bytes_transferred: int = Field(default=0, ge=0, description="Total bytes copied to destination")
    error_summary: Optional[str] = Field(default=None, description="Top-level error summary if job failed")

    def get_identity_subset(self) -> Dict[str, Any]:
        subset: Dict[str, Any] = {
            "entity": self.__label__,
            "job_key": self.job_key,
        }
        if self.test_id:
            subset["test_id"] = self.test_id
        return subset


class StorageMigrationFailureNode(AuditableNode):
    """Auditable graph node recording detailed context only for failed migration items."""

    __label__: ClassVar[str] = "StorageMigrationFailure"

    job_id: str = Field(..., description="Owning StorageMigrationJob deterministic ID")
    instance_id: str = Field(..., description="Target :Instance node deterministic ID")
    sop_instance_uid: Optional[str] = Field(default=None, description="SOP Instance UID if present")
    source_uri: str = Field(..., description="Canonicalized source storage URI")
    dest_uri: str = Field(..., description="Intended destination storage URI")
    attempts: int = Field(default=1, ge=1, description="Number of copy attempts executed")
    error_type: str = Field(default="Exception", description="Exception class name")
    error_message: str = Field(..., description="Human-readable error details")
    resolved: bool = Field(default=False, description="True once successfully retried or resolved")

    def get_identity_subset(self) -> Dict[str, Any]:
        subset: Dict[str, Any] = {
            "entity": self.__label__,
            "job_id": self.job_id,
            "instance_id": self.instance_id,
        }
        if self.test_id:
            subset["test_id"] = self.test_id
        return subset


# -----------------------------------------------------------------------------
# API / MCP / CLI Request & Response Schemas
# -----------------------------------------------------------------------------


class MigrationPlanRequest(BaseModel):
    """Request to plan (dry-run) a storage migration."""

    source_root_uri: str = Field(..., description="Source storage root URI")
    dest_root_uri: str = Field(..., description="Destination storage root URI")
    group_id: Optional[str] = Field(default=None, description="Optional Group ID filter")
    study_instance_uid: Optional[str] = Field(default=None, description="Optional Study Instance UID filter")
    test_id: Optional[str] = Field(default=None, description="Optional test session identifier filter")
    include_tests: bool = Field(default=False, description="Whether to include ephemeral test instances")

    @field_validator("test_id", mode="before")
    @classmethod
    def normalize_test_id(cls, v: Any) -> Optional[str]:
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        return v


class MigrationPlanResponse(BaseModel):
    """Summary returned by a storage migration dry-run plan."""

    source_root_uri: str
    dest_root_uri: str
    direction: MigrationDirection
    total_count: int = 0
    total_bytes: int = 0
    missing_source_count: int = 0
    collision_count: int = 0
    sample_mappings: List[Dict[str, Any]] = Field(default_factory=list)
    missing_sources_sample: List[str] = Field(default_factory=list)
    collisions_sample: List[str] = Field(default_factory=list)


class MigrationCreateRequest(BaseModel):
    """Request to start a new storage migration job."""

    source_root_uri: str = Field(..., description="Source storage root URI")
    dest_root_uri: str = Field(..., description="Destination storage root URI")
    verify_mode: VerifyMode = Field(
        default=VerifyMode.ZERO_EGRESS,
        description="Verification mode: zero_egress (default) or sha256_readback",
    )
    delete_source: bool = Field(default=False, description="Delete source files after verified copy & graph commit")
    invalidate_representations: bool = Field(
        default=True,
        description="Soft-delete cached :HAS_REPRESENTATION edges for migrated instances",
    )
    max_workers: Optional[int] = Field(default=None, ge=1, description="Optional override for worker pool size")
    group_id: Optional[str] = Field(default=None, description="Optional Group ID filter")
    study_instance_uid: Optional[str] = Field(default=None, description="Optional Study Instance UID filter")
    test_id: Optional[str] = Field(default=None, description="Optional test session identifier")
    include_tests: bool = Field(default=False, description="Whether to include ephemeral test instances")

    @field_validator("test_id", mode="before")
    @classmethod
    def normalize_test_id(cls, v: Any) -> Optional[str]:
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        return v


class MigrationJobResponse(BaseModel):
    """API/MCP response representation of a StorageMigrationJob."""

    id: str
    job_key: str
    source_root_uri: str
    dest_root_uri: str
    direction: str
    status: str
    verify_mode: str
    delete_source: bool
    invalidate_representations: bool
    dry_run: bool = False
    group_id: Optional[str] = None
    study_instance_uid: Optional[str] = None
    last_cursor_instance_id: Optional[str] = None
    total_count: int = 0
    completed_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    source_deleted_count: int = 0
    representations_invalidated_count: int = 0
    bytes_transferred: int = 0
    error_summary: Optional[str] = None
    test_id: Optional[str] = None
    acted_by: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class MigrationFailureResponse(BaseModel):
    """API/MCP response representation of a StorageMigrationFailure."""

    id: str
    job_id: str
    instance_id: str
    sop_instance_uid: Optional[str] = None
    source_uri: str
    dest_uri: str
    attempts: int = 1
    error_type: str = "Exception"
    error_message: str
    resolved: bool = False
    test_id: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class MigrationReconcileRequest(BaseModel):
    """Request to reconcile Neo4j :Instance records against source and destination storage."""

    source_root_uri: str
    dest_root_uri: str
    include_tests: bool = False
    test_id: Optional[str] = None


class MigrationReconcileResponse(BaseModel):
    """Reconciliation report between Neo4j graph records and storage backends."""

    source_root_uri: str
    dest_root_uri: str
    remaining_source_instances: int = 0
    migrated_dest_instances: int = 0
    db_only_orphans: List[str] = Field(default_factory=list)
    storage_only_orphans: List[str] = Field(default_factory=list)
    size_mismatches: List[Dict[str, Any]] = Field(default_factory=list)


class MigrationControlRequest(BaseModel):
    """Optional confirmation payload for destructive migration actions."""

    confirm: bool = Field(default=False, description="Explicit confirmation required for purge/rollback")


__all__ = [
    "MigrationStatus",
    "MigrationDirection",
    "VerifyMode",
    "StorageMigrationJobNode",
    "StorageMigrationFailureNode",
    "MigrationPlanRequest",
    "MigrationPlanResponse",
    "MigrationCreateRequest",
    "MigrationJobResponse",
    "MigrationFailureResponse",
    "MigrationReconcileRequest",
    "MigrationReconcileResponse",
    "MigrationControlRequest",
]
