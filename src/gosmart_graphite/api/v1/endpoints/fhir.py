"""REST API endpoints for deterministic FHIR Encounter clinical context and ServiceRequest locating."""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from gosmart_graphite.core.auth_dependency import (
    get_current_group_context,
    get_current_user,
    resolve_accessible_group_ids,
)
from gosmart_graphite.model.fhir import EncounterClinicalContext, ServiceRequestLocatorResult
from gosmart_graphite.service.fhir_service import ServiceRequestNotFoundError, fhir_service

router = APIRouter(
    prefix="/fhir",
    tags=["FHIR Clinical Context"],
    dependencies=[Depends(get_current_user), Depends(get_current_group_context)],
)


@router.get("/service-requests/locate", response_model=ServiceRequestLocatorResult)
async def locate_service_requests(
    request: Request,
    study_instance_uid: Optional[str] = Query(default=None, description="DICOM Study Instance UID (0020,000D)"),
    accession_number: Optional[str] = Query(default=None, description="DICOM Accession Number (0008,0050)"),
    series_instance_uid: Optional[str] = Query(default=None, description="DICOM Series Instance UID (0020,000E)"),
    sop_instance_uid: Optional[str] = Query(default=None, description="DICOM SOP Instance UID (0008,0018)"),
    patient_id: Optional[str] = Query(default=None, description="DICOM or FHIR Patient ID / MRN"),
    include_context: bool = Query(
        default=False,
        description="When true, hydrate EncounterClinicalContext inside each matched Encounter group",
    ),
    resource_types: Optional[List[str]] = Query(
        default=None,
        description="Optional filter of FHIR resource types when include_context is true",
    ),
    include_tests: bool = Query(default=False, description="Include test-tagged graph data"),
    test_id: Optional[str] = Query(default=None, description="Filter strictly by test_id"),
    bypass_cache: bool = Query(default=False, description="Bypass the 5-minute Encounter context cache"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    group_context: Optional[Dict[str, Any]] = Depends(get_current_group_context),
) -> ServiceRequestLocatorResult:
    """Locate ServiceRequest (ImagingOrder) and ImagingStudy nodes encapsulated under Encounter(s)."""
    accessible_group_ids = await resolve_accessible_group_ids(current_user, group_context)
    user_id = current_user.get("id") or "anonymous"
    client_host = request.client.host if request.client else "unknown"
    try:
        return await fhir_service.locate_service_requests(
            study_instance_uid=study_instance_uid,
            accession_number=accession_number,
            series_instance_uid=series_instance_uid,
            sop_instance_uid=sop_instance_uid,
            patient_id=patient_id,
            include_context=include_context,
            resource_types=resource_types,
            accessible_group_ids=accessible_group_ids,
            include_tests=include_tests,
            test_id=test_id,
            bypass_cache=bypass_cache,
            actor_id=f"user:{user_id}",
            actor=f"{user_id}@{client_host}",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ServiceRequestNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"FHIR ServiceRequest lookup error: {str(e)}")


@router.get("/encounters/{encounter_id}/context", response_model=EncounterClinicalContext)
async def get_encounter_clinical_context(
    request: Request,
    encounter_id: str,
    resource_types: Optional[List[str]] = Query(
        default=None,
        description=(
            "Optional subset of resource types to return (Patient, Condition, Observation, Procedure, "
            "ImagingStudy, ServiceRequest, DiagnosticReport, Location, Organization, Practitioner)"
        ),
    ),
    include_tests: bool = Query(default=False, description="Include test-tagged graph data"),
    test_id: Optional[str] = Query(default=None, description="Filter strictly by test_id"),
    bypass_cache: bool = Query(default=False, description="Bypass the 5-minute Encounter context cache"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    group_context: Optional[Dict[str, Any]] = Depends(get_current_group_context),
) -> EncounterClinicalContext:
    """Return cached, human-readable FHIR clinical context aggregated around a Neo4j Encounter id."""
    accessible_group_ids = await resolve_accessible_group_ids(current_user, group_context)
    user_id = current_user.get("id") or "anonymous"
    client_host = request.client.host if request.client else "unknown"
    try:
        context = await fhir_service.get_encounter_clinical_context(
            encounter_id=encounter_id,
            resource_types=resource_types,
            accessible_group_ids=accessible_group_ids,
            include_tests=include_tests,
            test_id=test_id,
            bypass_cache=bypass_cache,
            actor_id=f"user:{user_id}",
            actor=f"{user_id}@{client_host}",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"FHIR Encounter context error: {str(e)}")

    if context is None:
        raise HTTPException(status_code=404, detail=f"Encounter '{encounter_id}' not found or not accessible")
    return context
