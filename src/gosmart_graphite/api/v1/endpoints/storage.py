"""Admin-only REST API endpoints for bidirectional (local <-> cloud) storage migration."""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Query

from gosmart_graphite.actor.storage_migration_actor import get_storage_migration_actor
from gosmart_graphite.core.auth_dependency import get_current_user
from gosmart_graphite.model.storage_migration import (
    MigrationControlRequest,
    MigrationCreateRequest,
    MigrationFailureResponse,
    MigrationJobResponse,
    MigrationPlanRequest,
    MigrationPlanResponse,
    MigrationReconcileRequest,
    MigrationReconcileResponse,
)
from gosmart_graphite.service.storage_migration_service import storage_migration_service


def require_admin_user(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Enforce PLATFORM_ADMIN or Admin role on storage migration endpoints."""
    roles = current_user.get("system_roles") or []
    if not any(r in roles for r in ("PLATFORM_ADMIN", "Admin", "admin")):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Storage migration requires PLATFORM_ADMIN or Admin role",
        )
    return current_user


router = APIRouter(
    prefix="/storage",
    tags=["Storage Migration"],
    dependencies=[Depends(require_admin_user)],
)


def _acted_by(user: Dict[str, Any]) -> str:
    return str(user.get("primary_email") or user.get("id") or "api_admin")


@router.post("/migrations/plan", response_model=MigrationPlanResponse)
def plan_migration(req: MigrationPlanRequest) -> MigrationPlanResponse:
    """Dry-run storage migration plan showing counts, bytes, missing sources, and collisions."""
    try:
        return storage_migration_service.plan_migration_sync(
            req.source_root_uri,
            req.dest_root_uri,
            group_id=req.group_id,
            study_instance_uid=req.study_instance_uid,
            test_id=req.test_id,
            include_tests=req.include_tests,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to plan storage migration: {exc}")


@router.post("/migrations", response_model=MigrationJobResponse, status_code=202)
def start_migration(
    req: MigrationCreateRequest,
    current_user: Dict[str, Any] = Depends(require_admin_user),
) -> MigrationJobResponse:
    """Create and start an asynchronous storage migration job."""
    try:
        canon_src, canon_dst, _ = storage_migration_service.validate_migration_pair(
            req.source_root_uri, req.dest_root_uri
        )
        storage_migration_service.preflight_check_destination_sync(canon_dst)
        job = storage_migration_service.create_job_sync(
            canon_src,
            canon_dst,
            verify_mode=req.verify_mode,
            delete_source=req.delete_source,
            invalidate_representations=req.invalidate_representations,
            group_id=req.group_id,
            study_instance_uid=req.study_instance_uid,
            acted_by=_acted_by(current_user),
            test_id=req.test_id,
        )
        actor = get_storage_migration_actor()
        res = actor.ask(
            {
                "type": "START_JOB",
                "job_id": job.id,
                "max_workers": req.max_workers,
                "acted_by": _acted_by(current_user),
                "include_tests": req.include_tests,
                "test_id": req.test_id,
                "blocking": False,
            },
            timeout=10.0,
        )
        job_data = res.get("job") or storage_migration_service.get_job_sync(job.id)
        return MigrationJobResponse(**job_data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to start storage migration: {exc}")


@router.get("/migrations", response_model=List[MigrationJobResponse])
def list_migrations(
    limit: int = Query(default=50, ge=1, le=500),
    include_tests: bool = Query(default=False),
    test_id: str | None = Query(default=None),
) -> List[MigrationJobResponse]:
    """List storage migration jobs."""
    jobs = storage_migration_service.list_jobs_sync(limit=limit, include_tests=include_tests, test_id=test_id)
    return [MigrationJobResponse(**j) for j in jobs]


@router.get("/migrations/{job_id}", response_model=MigrationJobResponse)
def get_migration(job_id: str) -> MigrationJobResponse:
    """Get status and counters for a single storage migration job."""
    job = storage_migration_service.get_job_sync(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Migration job not found: {job_id}")
    return MigrationJobResponse(**job)


@router.get("/migrations/{job_id}/failures", response_model=List[MigrationFailureResponse])
def get_migration_failures(
    job_id: str,
    include_resolved: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=1000),
) -> List[MigrationFailureResponse]:
    """List failed items recorded for a migration job."""
    job = storage_migration_service.get_job_sync(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Migration job not found: {job_id}")
    rows = storage_migration_service.list_failures_sync(job_id, include_resolved=include_resolved, limit=limit)
    return [MigrationFailureResponse(**r) for r in rows]


@router.post("/migrations/{job_id}/pause", response_model=MigrationJobResponse)
def pause_migration(
    job_id: str,
    current_user: Dict[str, Any] = Depends(require_admin_user),
) -> MigrationJobResponse:
    actor = get_storage_migration_actor()
    res = actor.ask({"type": "PAUSE_JOB", "job_id": job_id, "acted_by": _acted_by(current_user)}, timeout=10.0)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("error", "Job not found"))
    return MigrationJobResponse(**res["job"])


@router.post("/migrations/{job_id}/resume", response_model=MigrationJobResponse)
def resume_migration(
    job_id: str,
    current_user: Dict[str, Any] = Depends(require_admin_user),
) -> MigrationJobResponse:
    actor = get_storage_migration_actor()
    res = actor.ask(
        {"type": "RESUME_JOB", "job_id": job_id, "acted_by": _acted_by(current_user), "blocking": False},
        timeout=10.0,
    )
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("error", "Job not found"))
    return MigrationJobResponse(**res["job"])


@router.post("/migrations/{job_id}/cancel", response_model=MigrationJobResponse)
def cancel_migration(
    job_id: str,
    current_user: Dict[str, Any] = Depends(require_admin_user),
) -> MigrationJobResponse:
    actor = get_storage_migration_actor()
    res = actor.ask({"type": "CANCEL_JOB", "job_id": job_id, "acted_by": _acted_by(current_user)}, timeout=10.0)
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("error", "Job not found"))
    return MigrationJobResponse(**res["job"])


@router.post("/migrations/{job_id}/retry-failed", response_model=MigrationJobResponse)
def retry_failed_migration(
    job_id: str,
    current_user: Dict[str, Any] = Depends(require_admin_user),
) -> MigrationJobResponse:
    actor = get_storage_migration_actor()
    res = actor.ask(
        {"type": "RETRY_FAILED", "job_id": job_id, "acted_by": _acted_by(current_user), "blocking": False},
        timeout=10.0,
    )
    if not res.get("success"):
        raise HTTPException(status_code=404, detail=res.get("error", "Job not found"))
    return MigrationJobResponse(**res["job"])


@router.post("/migrations/{job_id}/purge-source")
def purge_migration_source(
    job_id: str,
    req: MigrationControlRequest,
    current_user: Dict[str, Any] = Depends(require_admin_user),
) -> Dict[str, Any]:
    if not req.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation (confirm=true) required to purge source.")
    try:
        return storage_migration_service.purge_source_for_job_sync(job_id, acted_by=_acted_by(current_user))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/migrations/{job_id}/rollback")
def rollback_migration(
    job_id: str,
    req: MigrationControlRequest,
    current_user: Dict[str, Any] = Depends(require_admin_user),
) -> Dict[str, Any]:
    if not req.confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation (confirm=true) required to rollback.")
    try:
        return storage_migration_service.rollback_job_sync(job_id, acted_by=_acted_by(current_user))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/reconcile", response_model=MigrationReconcileResponse)
def reconcile_storage(req: MigrationReconcileRequest) -> MigrationReconcileResponse:
    """Reconcile Neo4j :Instance records against source and destination storage."""
    try:
        return storage_migration_service.reconcile_sync(
            req.source_root_uri,
            req.dest_root_uri,
            include_tests=req.include_tests,
            test_id=req.test_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to reconcile storage: {exc}")
