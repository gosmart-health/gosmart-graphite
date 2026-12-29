"""REST API endpoints for HL7 v2 MLLP listener lifecycle, configuration, and simulation."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response

from gosmart_graphite.core.auth_dependency import get_current_group_context, get_current_user
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.model.hl7_config import (
    HL7ConfigurationCreateRequest,
    HL7ConfigurationResponse,
    HL7ConfigurationUpdateRequest,
)
from gosmart_graphite.service.hl7_config_service import hl7_config_service
from gosmart_graphite.service.hl7_mllp_service import hl7_mllp_manager

router = APIRouter(
    prefix="/hl7",
    tags=["HL7 v2 MLLP"],
    dependencies=[Depends(get_current_user), Depends(get_current_group_context)],
)


@router.get("/status")
def get_hl7_status() -> Dict[str, Any]:
    """Get status and counters for all active HL7 v2 MLLP listeners."""
    return hl7_mllp_manager.get_status()


@router.post("/start")
async def start_hl7_listeners(
    config_id: Optional[str] = Query(
        default=None,
        description="Optional HL7Configuration ID to start; omits to sync all enabled Neo4j configs (or .env fallback)",
    ),
) -> Dict[str, Any]:
    """Start or synchronize HL7 v2 MLLP TCP listeners."""
    try:
        if config_id:
            cfg = await hl7_config_service.get_hl7_config(config_id)
            if not cfg:
                raise HTTPException(status_code=404, detail=f"HL7Configuration '{config_id}' not found")
            await hl7_mllp_manager.start_for_config(cfg)
            return hl7_mllp_manager.get_status()

        configs = await hl7_config_service.list_hl7_configs(enabled_only=True)
        if not configs:
            settings = get_settings()
            configs = [
                {
                    "id": f"default_hl7_{settings.HL7_PORT}",
                    "host": settings.HL7_HOST,
                    "port": settings.HL7_PORT,
                    "app_name": settings.HL7_APP_NAME,
                    "facility": settings.HL7_FACILITY,
                    "enabled": True,
                    "allowed_message_types": ["ORU^R01"],
                }
            ]
        await hl7_mllp_manager.sync_from_configurations(configs)
        return hl7_mllp_manager.get_status()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to start HL7 listener(s): {exc!s}") from exc


@router.post("/stop")
async def stop_hl7_listeners(
    config_id: Optional[str] = Query(
        default=None,
        description="Optional HL7Configuration ID to stop; omits to stop all active listeners",
    ),
) -> Dict[str, Any]:
    """Stop one or all active HL7 v2 MLLP listeners."""
    try:
        if config_id:
            stopped = await hl7_mllp_manager.stop_for_config(config_id)
            if stopped is None:
                raise HTTPException(status_code=404, detail=f"No running HL7 listener for '{config_id}'")
        else:
            await hl7_mllp_manager.stop_all()
        return hl7_mllp_manager.get_status()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to stop HL7 listener(s): {exc!s}") from exc


@router.post("/simulate")
def simulate_hl7_message(
    payload: str = Body(..., media_type="text/plain"),
    group_id: Optional[str] = Query(
        default=None,
        description="Optional Group ID to associate with the simulated HL7 trigger",
    ),
    config_id: Optional[str] = Query(
        default=None,
        description="Optional HL7 listener config ID to route the simulation through",
    ),
    group_context: Optional[Dict[str, Any]] = Depends(get_current_group_context),
) -> Response:
    """Simulate receiving a raw HL7 v2 message over HTTP POST and return the HL7 ACK."""
    if not payload or not payload.strip():
        raise HTTPException(status_code=400, detail="Empty HL7 payload")

    effective_group_id = group_id or (group_context.get("id") if isinstance(group_context, dict) else None)
    summary, ack_str = hl7_mllp_manager.process_raw_message(
        raw_text=payload,
        group_id=effective_group_id,
        config_id=config_id,
    )
    status_code = 200 if summary.get("status") == "accepted" else 422
    return Response(
        content=ack_str,
        status_code=status_code,
        media_type="text/plain",
        headers={
            "X-HL7-Status": str(summary.get("status", "unknown")),
            "X-HL7-ACK-Code": str(summary.get("ack_code", "AE")),
            "X-HL7-Message-ID": str(summary.get("fields", {}).get("message_control_id", "UNKNOWN")),
        },
    )


@router.get("/configs", response_model=List[HL7ConfigurationResponse])
async def list_hl7_configs(
    group_id: Optional[str] = Query(default=None, description="Optional Group ID filter"),
    enabled_only: bool = Query(default=False, description="Return only enabled HL7 configurations"),
    test_id: Optional[str] = Query(default=None, description="Optional test session identifier"),
    include_tests: bool = Query(default=False, description="Include test-tagged configurations"),
) -> List[Dict[str, Any]]:
    """List HL7Configuration nodes stored in Neo4j."""
    return await hl7_config_service.list_hl7_configs(
        group_id=group_id,
        enabled_only=enabled_only,
        test_id=test_id,
        include_tests=include_tests,
    )


@router.post("/configs", response_model=HL7ConfigurationResponse, status_code=201)
async def create_hl7_config(
    req: HL7ConfigurationCreateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    """Create a per-group HL7Configuration node and sync its MLLP listener if enabled."""
    acted_by = current_user.get("username") or current_user.get("id") or "system"
    try:
        created = await hl7_config_service.create_hl7_config(config_data=req, acted_by=acted_by)
        if created.get("enabled") and get_settings().HL7_ENABLED:
            await hl7_mllp_manager.start_for_config(created)
        return created
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/configs/{config_id}", response_model=HL7ConfigurationResponse)
async def update_hl7_config(
    config_id: str,
    req: HL7ConfigurationUpdateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    """Update an existing HL7Configuration node and resync its MLLP listener."""
    acted_by = current_user.get("username") or current_user.get("id") or "system"
    try:
        updated = await hl7_config_service.update_hl7_config(
            config_id=config_id,
            update_data=req,
            acted_by=acted_by,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if not updated:
        raise HTTPException(status_code=404, detail=f"HL7Configuration '{config_id}' not found")

    if updated.get("enabled") and get_settings().HL7_ENABLED:
        await hl7_mllp_manager.start_for_config(updated)
    else:
        await hl7_mllp_manager.stop_for_config(config_id)
    return updated


@router.delete("/configs/{config_id}")
async def delete_hl7_config(
    config_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    """Soft-delete an HL7Configuration node and stop its MLLP listener."""
    acted_by = current_user.get("username") or current_user.get("id") or "system"
    deleted = await hl7_config_service.delete_hl7_config(config_id=config_id, acted_by=acted_by)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"HL7Configuration '{config_id}' not found")
    await hl7_mllp_manager.stop_for_config(config_id)
    return {"deleted": True, "id": config_id}
