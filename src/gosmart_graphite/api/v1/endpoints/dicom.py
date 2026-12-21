import io
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel

from gosmart_graphite.actor.dicom_ingestion_actor import get_dicom_actor
from gosmart_graphite.core.auth_dependency import (
    get_current_group_context,
    get_current_user,
    resolve_accessible_group_ids,
)
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.model.actor_message import DicomIngestionMessage, DicomMockIngestionMessage
from gosmart_graphite.model.dicom import DicomIngestResponse
from gosmart_graphite.model.media import StorageScheme
from gosmart_graphite.service.dicom_dump_service import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_VALUE_LENGTH,
    get_instance_dicom_dump_markdown,
)
from gosmart_graphite.service.dicom_service import dicom_service
from gosmart_graphite.service.graph_service import graph_service
from gosmart_graphite.service.media_service import media_service
from gosmart_graphite.service.pynetdicom_service import pynetdicom_service

router = APIRouter(
    prefix="/dicom",
    tags=["DICOM"],
    dependencies=[Depends(get_current_user), Depends(get_current_group_context)],
)


class EchoRequest(BaseModel):
    host: str = "127.0.0.1"
    port: int = 11112
    calling_aet: Optional[str] = None
    called_aet: Optional[str] = None


class MockDicomRequest(BaseModel):
    patient_id: str = "MOCK-001"
    patient_name: str = "DOE^JANE"
    modality: str = "CT"
    study_description: str = "Chest CT High-Resolution"
    async_actor: bool = False
    test_id: Optional[str] = None


@router.post("/upload", response_model=DicomIngestResponse)
async def upload_dicom_file(
    file: UploadFile = File(...),
    async_actor: bool = Form(default=False),
    test_id: Optional[str] = Form(default=None),
) -> DicomIngestResponse:
    """Upload and process a DICOM (.dcm) file directly."""
    try:
        content = await file.read()
        buffer = io.BytesIO(content)
        hierarchy = dicom_service.parse_file(buffer)
        hierarchy.test_id = test_id
        hierarchy.acted_by = "api"

        # Save to storage root
        storage_uri = dicom_service.save_raw_dicom(content, hierarchy.instance.sop_instance_uid)
        hierarchy.instance.storage_uri = storage_uri

        if async_actor:
            actor = get_dicom_actor()
            parsed_uri = media_service.parse_uri(storage_uri)
            if parsed_uri.scheme == StorageScheme.FILE:
                actor_file_path = parsed_uri.fsspec_path
                actor_storage_root = None
            else:
                # Stage locally so DicomIngestionActor can parse Part-10 headers from disk,
                # while keeping the configured cloud storage_uri as the final destination.
                import tempfile

                staging_dir = Path(get_settings().DICOM_STAGING_DIR)
                staging_dir.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    dir=staging_dir, suffix=".dcm", prefix=f"{hierarchy.instance.sop_instance_uid}_", delete=False
                ) as tmp_f:
                    tmp_f.write(content)
                    actor_file_path = tmp_f.name
                actor_storage_root = get_settings().STORAGE_ROOT_URI

            actor.tell(
                DicomIngestionMessage(
                    file_path=actor_file_path,
                    storage_root_uri=actor_storage_root,
                    cleanup_source=parsed_uri.scheme != StorageScheme.FILE,
                    test_id=test_id,
                    acted_by="api_actor",
                )
            )
            return DicomIngestResponse(
                success=True,
                message="Dispatched DICOM file to Pykka background actor for ingestion",
                patient_id=hierarchy.patient.patient_id,
                study_instance_uid=hierarchy.study.study_instance_uid,
                series_instance_uid=hierarchy.series.series_instance_uid,
                sop_instance_uid=hierarchy.instance.sop_instance_uid,
                storage_uri=storage_uri,
                dispatched_to_actor=True,
                test_id=test_id,
            )

        # Synchronous processing
        await graph_service.save_hierarchy(hierarchy)
        return DicomIngestResponse(
            success=True,
            message="DICOM file processed and ingested into Neo4j graph",
            patient_id=hierarchy.patient.patient_id,
            study_instance_uid=hierarchy.study.study_instance_uid,
            series_instance_uid=hierarchy.series.series_instance_uid,
            sop_instance_uid=hierarchy.instance.sop_instance_uid,
            storage_uri=storage_uri,
            dispatched_to_actor=False,
            test_id=test_id,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to process DICOM file: {str(e)}")


@router.post("/mock", response_model=DicomIngestResponse)
async def generate_and_ingest_mock(req: MockDicomRequest) -> DicomIngestResponse:
    """Generate a realistic mock DICOM instance and ingest it into the Neo4j graph."""
    if req.async_actor:
        actor = get_dicom_actor()
        res = actor.ask(
            DicomMockIngestionMessage(
                patient_id=req.patient_id,
                modality=req.modality,
                test_id=req.test_id,
                acted_by="api_actor",
            )
        )
        return DicomIngestResponse(
            success=res.get("success", False),
            message="Mock DICOM generated and processed by Pykka actor",
            patient_id=res.get("patient_id"),
            study_instance_uid=res.get("study_instance_uid"),
            sop_instance_uid=res.get("sop_instance_uid"),
            storage_uri=res.get("storage_uri"),
            dispatched_to_actor=True,
            test_id=req.test_id,
        )

    # Synchronous processing
    ds = dicom_service.create_mock_dicom(
        patient_id=req.patient_id,
        patient_name=req.patient_name,
        modality=req.modality,
        study_description=req.study_description,
    )
    hierarchy = dicom_service.parse_dataset(ds)
    hierarchy.test_id = req.test_id
    hierarchy.acted_by = "api"
    storage_uri = dicom_service.save_raw_dicom(ds, hierarchy.instance.sop_instance_uid)
    hierarchy.instance.storage_uri = storage_uri

    await graph_service.save_hierarchy(hierarchy)
    return DicomIngestResponse(
        success=True,
        message="Mock DICOM generated and ingested into Neo4j graph",
        patient_id=hierarchy.patient.patient_id,
        study_instance_uid=hierarchy.study.study_instance_uid,
        series_instance_uid=hierarchy.series.series_instance_uid,
        sop_instance_uid=hierarchy.instance.sop_instance_uid,
        storage_uri=storage_uri,
        dispatched_to_actor=False,
        test_id=req.test_id,
    )


@router.post("/echo")
async def dicom_c_echo(req: EchoRequest):
    """Test DICOM network connectivity via C-ECHO (pynetdicom)."""
    result = pynetdicom_service.echo_scu(
        host=req.host,
        port=req.port,
        calling_aet=req.calling_aet,
        called_aet=req.called_aet,
    )
    return result


@router.get(
    "/instances/{sop_instance_uid}/dump",
    response_class=Response,
    responses={
        200: {"content": {"text/markdown": {}}, "description": "Markdown table DICOM dump"},
        404: {"description": "DICOM instance not found or not accessible"},
    },
)
async def dump_dicom_instance(
    request: Request,
    sop_instance_uid: str,
    max_value_length: int = Query(
        default=DEFAULT_MAX_VALUE_LENGTH,
        ge=1,
        le=1024,
        description="Max characters for non-binary values",
    ),
    include_private: bool = Query(default=True, description="Include private DICOM tags"),
    include_file_meta: bool = Query(default=True, description="Include File Meta Information (0002,xxxx) tags"),
    max_depth: Optional[int] = Query(
        default=DEFAULT_MAX_DEPTH,
        ge=1,
        le=64,
        description="Maximum sequence nesting depth",
    ),
    current_user: Dict[str, Any] = Depends(get_current_user),
    group_context: Optional[Dict[str, Any]] = Depends(get_current_group_context),
) -> Response:
    """Return a Markdown table dump of a single DICOM SOP Instance."""
    accessible_group_ids = await resolve_accessible_group_ids(current_user, group_context)
    user_id = current_user.get("id") or "anonymous"
    client_host = request.client.host if request.client else "unknown"
    test_id = request.headers.get("X-Test-ID")

    markdown = await get_instance_dicom_dump_markdown(
        sop_instance_uid=sop_instance_uid,
        accessible_group_ids=accessible_group_ids,
        include_file_meta=include_file_meta,
        include_private=include_private,
        max_value_length=max_value_length,
        max_depth=max_depth,
        actor_id=f"user:{user_id}",
        actor=f"{user_id}@{client_host}",
        test_id=test_id,
    )
    if markdown is None:
        raise HTTPException(
            status_code=404,
            detail=f"DICOM instance '{sop_instance_uid}' not found",
        )
    return Response(content=markdown, media_type="text/markdown; charset=utf-8", status_code=200)
