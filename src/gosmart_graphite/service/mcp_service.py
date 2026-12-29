import json
from contextvars import ContextVar
from typing import Any, Dict, List, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers, QueryParams
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.core.auth_dependency import (
    reset_active_group_id,
    resolve_accessible_group_ids,
    set_active_group_id,
)
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.core.security import decode_token
from gosmart_graphite.db.neo4j import neo4j_client
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.dicom_config import (
    DICOMConfigurationCreateRequest,
    DICOMConfigurationUpdateRequest,
)
from gosmart_graphite.model.llm_config import LLMConfigCreateRequest
from gosmart_graphite.model.system import SystemUpdateRequest
from gosmart_graphite.service.dicom_dump_service import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_VALUE_LENGTH,
    get_instance_dicom_dump_markdown,
)
from gosmart_graphite.service.dicom_service import dicom_service
from gosmart_graphite.service.embedding_service import DEFAULT_EMBEDDING_TAG
from gosmart_graphite.service.fhir_service import ServiceRequestNotFoundError, fhir_service
from gosmart_graphite.service.graph_service import graph_service
from gosmart_graphite.service.llm_config_service import llm_config_service
from gosmart_graphite.service.pynetdicom_service import pynetdicom_service
from gosmart_graphite.service.query_expansion_service import DEFAULT_MAX_ALTERNATES, DEFAULT_QUERY_EXPANSION_TAG
from gosmart_graphite.service.search_service import DEFAULT_SEARCH_LIMIT, search_service
from gosmart_graphite.service.system_service import system_service
from gosmart_graphite.service.user_service import user_service

logger = get_logger("gosmart_gs.mcp")

mcp = MCPServer("gosmart-graphite")

# Context variables to hold authenticated user and active group across MCP tool invocations
_current_mcp_user: ContextVar[Optional[Dict[str, Any]]] = ContextVar("_current_mcp_user", default=None)
_current_mcp_group: ContextVar[Optional[str]] = ContextVar("_current_mcp_group", default=None)


def get_current_mcp_user() -> Optional[Dict[str, Any]]:
    """Retrieve the currently authenticated MCP user from context."""
    return _current_mcp_user.get()


def get_current_mcp_group() -> Optional[str]:
    """Retrieve the active Group ID bound to the current MCP request context, if any."""
    return _current_mcp_group.get()


def get_current_mcp_acted_by(fallback: str = "mcp_agent") -> str:
    """Resolve acted_by audit string based on the active MCP user."""
    user = _current_mcp_user.get()
    if user:
        email = user.get("primary_email") or user.get("id")
        return f"user:{email}"
    return fallback


def check_mcp_admin_role() -> None:
    """Check if the currently authenticated MCP user has Admin privileges."""
    user = _current_mcp_user.get()
    if user:
        roles = user.get("system_roles", [])
        if not any(r in roles for r in ["PLATFORM_ADMIN", "Admin", "admin"]):
            raise PermissionError("Permission denied: Operation requires PLATFORM_ADMIN or Admin role")


@mcp.tool()
async def health_check() -> Dict[str, Any]:
    """Check system health status (Neo4j, Pykka Actor, Storage URI)."""
    from gosmart_graphite.actor.dicom_ingestion_actor import get_dicom_actor

    settings = get_settings()
    neo4j_healthy = await neo4j_client.verify_connectivity()

    actor_ref = get_dicom_actor()
    actor_healthy = actor_ref.is_alive()
    actor_info = {}
    if actor_healthy:
        try:
            actor_info = actor_ref.ask({"type": "PING"}, timeout=2.0)
        except Exception as e:
            actor_info = {"error": str(e)}

    status_data = {
        "overall_status": "HEALTHY" if neo4j_healthy and actor_healthy else "DEGRADED",
        "neo4j": {
            "healthy": neo4j_healthy,
            "uri": settings.DB_CONNECTION_URI,
        },
        "pykka_actor": {
            "healthy": actor_healthy,
            "details": actor_info,
        },
        "storage_root_uri": settings.STORAGE_ROOT_URI,
    }
    logger.info("mcp_health_check_executed", health=status_data)
    return status_data


@mcp.tool()
async def generate_mock_dicom(
    patient_id: str = "MOCK-001",
    patient_name: str = "DOE^JANE",
    modality: str = "CT",
    study_description: str = "Head CT Scan",
) -> Dict[str, Any]:
    """Generate a realistic mock DICOM file, store it locally, and index it into Neo4j."""
    ds = dicom_service.create_mock_dicom(
        patient_id=patient_id,
        patient_name=patient_name,
        modality=modality,
        study_description=study_description,
    )
    hierarchy = dicom_service.parse_dataset(ds)
    storage_uri = dicom_service.save_raw_dicom(ds, hierarchy.instance.sop_instance_uid)
    hierarchy.instance.storage_uri = storage_uri

    graph_res = None
    try:
        graph_res = await graph_service.save_hierarchy(hierarchy)
    except Exception as e:
        logger.warning("mcp_neo4j_save_skipped", error=str(e))

    res = {
        "success": True,
        "patient_id": hierarchy.patient.patient_id,
        "study_instance_uid": hierarchy.study.study_instance_uid,
        "series_instance_uid": hierarchy.series.series_instance_uid,
        "sop_instance_uid": hierarchy.instance.sop_instance_uid,
        "storage_uri": storage_uri,
        "graph_record": graph_res,
    }
    logger.info("mcp_mock_generated", patient_id=patient_id, modality=modality, storage_uri=storage_uri)
    return res


@mcp.tool()
async def ingest_dicom_file(file_path: str, use_actor: bool = True) -> Dict[str, Any]:
    """Parse and ingest a local DICOM file into the knowledge graph and storage root."""
    if use_actor:
        from gosmart_graphite.actor.dicom_ingestion_actor import get_dicom_actor
        from gosmart_graphite.model.actor_message import DicomIngestionMessage

        actor = get_dicom_actor()
        res = actor.ask(DicomIngestionMessage(file_path=file_path), block=True)
        logger.info("mcp_file_ingested_via_actor", file_path=file_path, result=res)
        return res

    hierarchy = dicom_service.parse_file(file_path)
    res = None
    try:
        res = await graph_service.save_hierarchy(hierarchy)
    except Exception as e:
        logger.warning("mcp_neo4j_save_skipped", error=str(e))

    result = {
        "success": True,
        "patient_id": hierarchy.patient.patient_id,
        "study_instance_uid": hierarchy.study.study_instance_uid,
        "series_instance_uid": hierarchy.series.series_instance_uid,
        "sop_instance_uid": hierarchy.instance.sop_instance_uid,
        "graph_result": res,
    }
    logger.info("mcp_file_ingested", file_path=file_path, patient_id=hierarchy.patient.patient_id)
    return result


@mcp.tool()
async def dump_dicom_instance(
    sop_instance_uid: str,
    max_value_length: int = DEFAULT_MAX_VALUE_LENGTH,
    include_private: bool = True,
    include_file_meta: bool = True,
    max_depth: Optional[int] = DEFAULT_MAX_DEPTH,
) -> str:
    """Dump a DICOM SOP Instance as a Markdown table of Tag, VR, Length, Data, and dictionary Description.

    Nested sequences use '>' and '>>' prefixes in front of tags following the DICOM standard convention.
    Binary VRs (e.g. Pixel Data) are summarized by byte length without raw bytes.
    Use when the user asks "Give me a dump of SOP instance <uid>", "Show me a dump of instance <uid>",
    or wants to inspect the DICOM tags/header of a specific SOP Instance UID.
    """
    user = get_current_mcp_user()
    group_id = get_current_mcp_group()
    accessible_group_ids: Optional[List[str]] = None
    if user is not None:
        group_context = {"id": group_id} if group_id else None
        accessible_group_ids = await resolve_accessible_group_ids(user, group_context)

    acted_by = get_current_mcp_acted_by(fallback="mcp_agent")
    markdown = await get_instance_dicom_dump_markdown(
        sop_instance_uid=sop_instance_uid,
        accessible_group_ids=accessible_group_ids,
        include_file_meta=include_file_meta,
        include_private=include_private,
        max_value_length=max_value_length,
        max_depth=max_depth,
        actor_id=acted_by,
        actor=acted_by,
    )
    if markdown is None:
        raise ToolError(f"DICOM instance '{sop_instance_uid}' not found or not accessible")

    logger.info("mcp_dump_dicom_instance_executed", sop_instance_uid=sop_instance_uid)
    return markdown


async def _resolve_mcp_accessible_group_ids() -> Optional[List[str]]:
    """Resolve accessible group IDs for the current authenticated MCP user, if any."""
    user = get_current_mcp_user()
    if user is None:
        return None
    group_id = get_current_mcp_group()
    group_context = {"id": group_id} if group_id else None
    return await resolve_accessible_group_ids(user, group_context)


def _to_json_safe(value: Any) -> Any:
    """Recursively convert Neo4j temporal types (e.g. DateTime) into JSON-serializable primitives."""
    if isinstance(value, dict):
        return {k: _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_json_safe(item) for item in value]
    if hasattr(value, "iso_format") and callable(value.iso_format):
        return value.iso_format()
    if type(value).__module__.startswith("neo4j.time"):
        return str(value)
    return value


@mcp.tool()
async def list_patients(
    limit: int = 50,
    include_tests: bool = False,
    test_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List patients with demographics, group affiliations, audit metadata, and study counts from Neo4j.

    Prefer this tool over execute_cypher for patient listing requests.
    """
    accessible_group_ids = await _resolve_mcp_accessible_group_ids()
    patients = await graph_service.list_patients(
        limit=limit,
        include_tests=include_tests,
        test_id=test_id,
        accessible_group_ids=accessible_group_ids,
    )
    logger.info("mcp_patients_queried", count=len(patients), limit=limit, include_tests=include_tests)
    return _to_json_safe(patients)


@mcp.tool()
async def list_studies(
    patient_id: Optional[str] = None,
    patient_name: Optional[str] = None,
    study_uid: Optional[str] = None,
    study_date: Optional[str] = None,
    accession_number: Optional[str] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """List DICOM studies with patient demographics, modalities, series counts, and instance counts.

    Prefer this tool over execute_cypher for study listing requests (e.g. 'Give me the latest 10 studies').
    Results are ordered by study_date DESC, study_time DESC.
    """
    accessible_group_ids = await _resolve_mcp_accessible_group_ids()
    studies = await graph_service.search_studies_qido(
        patient_id=patient_id,
        patient_name=patient_name,
        study_uid=study_uid,
        study_date=study_date,
        accession_number=accession_number,
        include_tests=include_tests,
        test_id=test_id,
        accessible_group_ids=accessible_group_ids,
        limit=limit,
    )
    logger.info("mcp_studies_queried", count=len(studies), limit=limit, include_tests=include_tests)
    return {"studies": studies, "count": len(studies)}


@mcp.tool()
async def list_series(
    study_uid: Optional[str] = None,
    series_uid: Optional[str] = None,
    modality: Optional[str] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """List DICOM series with modality, description, body part examined, and instance counts.

    Prefer this tool over execute_cypher for series listing requests.
    """
    accessible_group_ids = await _resolve_mcp_accessible_group_ids()
    series = await graph_service.search_series_qido(
        study_uid=study_uid,
        series_uid=series_uid,
        modality=modality,
        include_tests=include_tests,
        test_id=test_id,
        accessible_group_ids=accessible_group_ids,
        limit=limit,
    )
    logger.info("mcp_series_queried", count=len(series), limit=limit, include_tests=include_tests)
    return {"series": series, "count": len(series)}


@mcp.tool()
async def list_instances(
    study_uid: Optional[str] = None,
    series_uid: Optional[str] = None,
    sop_uid: Optional[str] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """List DICOM instances with SOP UIDs, class UID, instance number, and storage URI.

    Prefer this tool over execute_cypher for instance listing requests.
    """
    accessible_group_ids = await _resolve_mcp_accessible_group_ids()
    instances = await graph_service.search_instances_qido(
        study_uid=study_uid,
        series_uid=series_uid,
        sop_uid=sop_uid,
        include_tests=include_tests,
        test_id=test_id,
        accessible_group_ids=accessible_group_ids,
        limit=limit,
    )
    logger.info("mcp_instances_queried", count=len(instances), limit=limit, include_tests=include_tests)
    return {"instances": instances, "count": len(instances)}


@mcp.tool()
async def get_patient_graph(
    patient_id: str,
    include_tests: bool = False,
) -> Dict[str, Any]:
    """Retrieve full DICOM graph hierarchy (Patient -> Studies -> Series -> Instances) for a patient."""
    graph_data = await graph_service.get_patient_graph(patient_id=patient_id, include_tests=include_tests)
    logger.info("mcp_patient_graph_queried", patient_id=patient_id, found=bool(graph_data), include_tests=include_tests)
    return _to_json_safe(graph_data)


@mcp.tool()
async def soft_delete_relationship(
    start_node_id: str,
    end_node_id: str,
    rel_type: str,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Atomically soft-delete a relationship in Neo4j, cloning properties to NOT_<rel_type> under a transaction."""
    res = await graph_service.soft_delete_relationship(
        start_node_id=start_node_id,
        end_node_id=end_node_id,
        rel_type=rel_type,
        acted_by=acted_by,
    )
    return {"success": bool(res), "relationship": res}


@mcp.tool()
async def restore_relationship(
    start_node_id: str,
    end_node_id: str,
    rel_type: str,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Atomically restore a soft-deleted relationship in Neo4j back to <rel_type> under a write transaction."""
    res = await graph_service.restore_relationship(
        start_node_id=start_node_id,
        end_node_id=end_node_id,
        rel_type=rel_type,
        acted_by=acted_by,
    )
    return {"success": bool(res), "relationship": res}


@mcp.tool()
async def locate_imaging_order(
    study_instance_uid: Optional[str] = None,
    accession_number: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    sop_instance_uid: Optional[str] = None,
    patient_id: Optional[str] = None,
    include_context: bool = False,
    resource_types: Optional[List[str]] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
    bypass_cache: bool = False,
) -> Dict[str, Any]:
    """Locate FHIR ServiceRequest (ImagingOrder) and ImagingStudy nodes encapsulated under Encounter(s).

    Accepts any DICOM identifier (study_instance_uid, accession_number, series_instance_uid,
    sop_instance_uid) or patient_id. Every returned resource carries its Neo4j id and FHIR
    URI fragment (fhir_ref, e.g. 'ServiceRequest/sr-1', 'Encounter/enc-1').
    Set include_context=True to return the full cached Encounter clinical context in one call
    (short '(SYSTEM:CODE)' annotations, ISO 8601 dates, HTML reports returned, binary PDFs indicated only).
    Raises a hard error when no ServiceRequest or ImagingStudy is found, prompting FHIR ingestion.
    ALWAYS use this tool instead of execute_cypher for imaging-order and patient-order lookups.
    """
    accessible_group_ids = await _resolve_mcp_accessible_group_ids()
    acted_by = get_current_mcp_acted_by(fallback="mcp_agent")
    try:
        result = await fhir_service.locate_service_requests(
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
            actor_id=acted_by,
            actor=acted_by,
        )
    except (ValueError, ServiceRequestNotFoundError) as exc:
        raise ToolError(str(exc)) from exc
    return result.model_dump(mode="json")


@mcp.tool()
async def get_encounter_clinical_context(
    encounter_id: str,
    resource_types: Optional[List[str]] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
    bypass_cache: bool = False,
) -> Dict[str, Any]:
    """Retrieve aggregated, human-readable FHIR clinical context around a Neo4j Encounter id.

    Returns Encounter, Patient, direct-Encounter Condition, Observation, Procedure,
    ImagingStudy, ServiceRequest, and DiagnosticReport nodes plus referenced Location,
    Organization, and Practitioner nodes. Uses short '(SYSTEM:CODE)' annotations (no long URLs)
    and ISO 8601 dates; decodes plain-text DiagnosticReport findings/conclusions, returns
    text/html attachments as server-sanitized html_content (clients must still treat it as
    untrusted HTML, e.g. sandboxed iframe or DOMPurify), and indicates PDF/binary/other
    attachments without decoding them. Backed by a 5-minute TTL cache so follow-up calls
    (e.g. 'Give me the conditions', 'Show me the report', 'Give me lab results') with
    resource_types filtering reuse the cached Encounter subgraph without re-querying Neo4j.
    ALWAYS use this tool instead of execute_cypher for clinical FHIR encounter lookups.
    """
    accessible_group_ids = await _resolve_mcp_accessible_group_ids()
    acted_by = get_current_mcp_acted_by(fallback="mcp_agent")
    try:
        context = await fhir_service.get_encounter_clinical_context(
            encounter_id=encounter_id,
            resource_types=resource_types,
            accessible_group_ids=accessible_group_ids,
            include_tests=include_tests,
            test_id=test_id,
            bypass_cache=bypass_cache,
            actor_id=acted_by,
            actor=acted_by,
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if context is None:
        raise ToolError(f"Encounter '{encounter_id}' not found or not accessible")
    return context.model_dump(mode="json")


@mcp.tool()
async def search_reports(
    query: str,
    group_id: Optional[str] = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
    min_score: Optional[float] = None,
    include: Optional[List[str]] = None,
    target_labels: Optional[List[str]] = None,
    target_field_tags: Optional[List[str]] = None,
    include_deleted: bool = False,
    test_id: Optional[str] = None,
    max_alternates: int = DEFAULT_MAX_ALTERNATES,
    tag: Optional[str] = None,
    expansion_tag: Optional[str] = None,
) -> Dict[str, Any]:
    """Search indexed diagnostic report text via Lucene full-text, LLM expansion, and cosine reranking.

    Expands the natural-language query into up to `max_alternates` clinical synonyms via the
    group-scoped `query-expansion` LLM_Config, retrieves filtered :SearchDocument candidates from
    Neo4j's Lucene FULLTEXT index (`report_text_fulltext_idx`), and reranks them by max cosine
    similarity across original + expanded queries using the `embedding-v1` LLM_Config.

    Optional `include` values hydrate related graph nodes on the top `limit` hits only:
    'Encounter', 'FHIR_Patient', 'ImagingStudy', 'Patient', 'Study'.
    Setting `include_deleted=True` requires PLATFORM_ADMIN or Admin privileges.

    ALWAYS use this tool instead of execute_cypher for free-text diagnostic report search.
    """
    acted_by = get_current_mcp_acted_by(fallback="mcp_agent")
    if include_deleted:
        try:
            check_mcp_admin_role()
        except PermissionError as exc:
            record_audit(
                action=AuditAction.REPORTS_SEARCHED,
                actor_id=acted_by,
                actor=acted_by,
                target_id="search:reports",
                target="SearchDocument Lucene hybrid search",
                status_code=403,
                status_message="Forbidden",
                severity="WARNING",
                result="Denied include_deleted=True for non-admin MCP caller",
                details={"query": query, "include_deleted": True, "authorized": False},
                test_id=test_id,
            )
            raise ToolError(str(exc)) from exc

    accessible_group_ids = await _resolve_mcp_accessible_group_ids()
    effective_group_id = group_id if group_id is not None else get_current_mcp_group()
    effective_tag = tag.strip() if isinstance(tag, str) and tag.strip() else DEFAULT_EMBEDDING_TAG
    effective_expansion_tag = (
        expansion_tag.strip()
        if isinstance(expansion_tag, str) and expansion_tag.strip()
        else DEFAULT_QUERY_EXPANSION_TAG
    )

    try:
        results = await search_service.search_async(
            query,
            group_id=effective_group_id,
            accessible_group_ids=accessible_group_ids,
            limit=limit,
            min_score=min_score,
            tag=effective_tag,
            expansion_tag=effective_expansion_tag,
            max_alternates=max_alternates,
            include=include,
            target_labels=target_labels,
            target_field_tags=target_field_tags,
            include_deleted=include_deleted,
            test_id=test_id,
        )
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc

    serialized = _to_json_safe([r.model_dump(mode="json", exclude_none=True) for r in results])
    logger.info(
        "mcp_reports_searched",
        query=query,
        group_id=effective_group_id,
        count=len(serialized),
        limit=limit,
        include_deleted=include_deleted,
        test_id=test_id,
    )
    record_audit(
        action=AuditAction.REPORTS_SEARCHED,
        actor_id=acted_by,
        actor=acted_by,
        target_id="search:reports",
        target="SearchDocument Lucene hybrid search",
        status_code=200,
        status_message="OK",
        severity="INFO",
        result=f"Returned {len(serialized)} search result(s)",
        details={
            "query": query,
            "group_id": effective_group_id,
            "result_count": len(serialized),
            "limit": limit,
            "include_deleted": include_deleted,
            "include": list(include) if include else None,
        },
        test_id=test_id,
    )
    return {"query": query, "count": len(serialized), "results": serialized}


@mcp.tool()
async def execute_cypher(query: str, parameters_json: Optional[str] = None) -> List[Dict[str, Any]]:
    """Execute a custom Cypher query against the Neo4j graph database (PLATFORM_ADMIN / Admin only).

    Do NOT use this tool for clinical FHIR encounter context, conditions, observations,
    procedures, diagnostic reports, imaging-order lookups, or free-text report search; use
    search_reports, locate_imaging_order, and get_encounter_clinical_context instead.
    """
    try:
        check_mcp_admin_role()
    except PermissionError as exc:
        raise ToolError(str(exc)) from exc
    params = json.loads(parameters_json) if parameters_json else {}
    records = await graph_service.execute_custom_query(query, params)
    logger.info("mcp_cypher_executed", query=query, record_count=len(records))
    return _to_json_safe(records)


@mcp.tool()
def echo_scu(
    host: str = "127.0.0.1",
    port: int = 11112,
    calling_aet: Optional[str] = None,
    called_aet: Optional[str] = None,
) -> Dict[str, Any]:
    """Test network connectivity to a DICOM SCP using C-ECHO (pynetdicom)."""
    res = pynetdicom_service.echo_scu(
        host=host,
        port=port,
        calling_aet=calling_aet,
        called_aet=called_aet,
    )
    logger.info("mcp_echo_scu_executed", host=host, port=port, result=res)
    return res


# -----------------------------------------------------------------------------
# System & Configuration MCP Tools
# -----------------------------------------------------------------------------


@mcp.tool()
async def get_system_info(
    include_configs: bool = True,
    test_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve root System node properties, ownership info, and linked DICOM configurations."""
    sys_info = await system_service.get_system(include_configs=include_configs, test_id=test_id)
    logger.info("mcp_get_system_info_executed", found=bool(sys_info))
    return sys_info


@mcp.tool()
async def update_system_info(
    name: Optional[str] = None,
    owner: Optional[str] = None,
    address: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    serial_number: Optional[str] = None,
    acted_by: str = "mcp_agent",
    test_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Update mutable properties of the root System node (installer configuration)."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    req = SystemUpdateRequest(
        name=name,
        owner=owner,
        address=address,
        email=email,
        phone=phone,
        serial_number=serial_number,
    )
    updated = await system_service.update_system(data=req, acted_by=effective_acted_by, test_id=test_id)
    logger.info("mcp_update_system_info_executed", updated=bool(updated), acted_by=effective_acted_by)
    return updated


@mcp.tool()
async def bootstrap_system_defaults(acted_by: str = "mcp_agent") -> Dict[str, Any]:
    """Ensure the root System node and default promiscuous DICOM configuration are initialized."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    res = await system_service.bootstrap_system(acted_by=effective_acted_by)
    logger.info("mcp_bootstrap_system_executed", success=res.get("success", False))
    return res


@mcp.tool()
async def list_dicom_configurations(
    role: Optional[str] = None,
    is_promiscuous: Optional[bool] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List active DICOM configurations linked to the System (supports role and promiscuous filtering)."""
    configs = await system_service.list_configurations(
        role=role,
        is_promiscuous=is_promiscuous,
        include_tests=include_tests,
        test_id=test_id,
    )
    logger.info("mcp_list_dicom_configurations_executed", count=len(configs))
    return configs


@mcp.tool()
async def get_dicom_configuration(config_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve single DICOM Configuration by its deterministic ID."""
    cfg = await system_service.get_configuration(config_id=config_id)
    logger.info("mcp_get_dicom_configuration_executed", config_id=config_id, found=bool(cfg))
    return cfg


@mcp.tool()
async def create_dicom_configuration(
    ae_title: str = "*",
    roles_json: Optional[str] = None,
    host: str = "0.0.0.0",
    port: int = 11112,
    is_local: bool = False,
    tls_enabled: bool = False,
    dicom_services_json: Optional[str] = None,
    transfer_syntaxes_json: Optional[str] = None,
    storage_root_uri: Optional[str] = None,
    group_id: Optional[str] = None,
    description: Optional[str] = None,
    test_id: Optional[str] = None,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Create a new DICOM Configuration attached to a sponsoring Group (or default 'GoSmart Health')."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    roles = json.loads(roles_json) if roles_json else ["SCP"]
    dicom_services = json.loads(dicom_services_json) if dicom_services_json else ["*"]
    transfer_syntaxes = json.loads(transfer_syntaxes_json) if transfer_syntaxes_json else ["*"]

    req = DICOMConfigurationCreateRequest(
        ae_title=ae_title,
        roles=roles,
        host=host,
        port=port,
        is_local=is_local,
        tls_enabled=tls_enabled,
        dicom_services=dicom_services,
        transfer_syntaxes=transfer_syntaxes,
        storage_root_uri=storage_root_uri,
        group_id=group_id,
        description=description,
        test_id=test_id,
    )
    cfg = await system_service.create_configuration(config_data=req, acted_by=effective_acted_by, assign_group=group_id)
    logger.info(
        "mcp_create_dicom_configuration_executed",
        config_id=cfg.get("id"),
        ae_title=ae_title,
        group_id=group_id,
    )
    return cfg


@mcp.tool()
async def update_dicom_configuration(
    config_id: str,
    ae_title: Optional[str] = None,
    roles_json: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    is_local: Optional[bool] = None,
    tls_enabled: Optional[bool] = None,
    storage_root_uri: Optional[str] = None,
    description: Optional[str] = None,
    acted_by: str = "mcp_agent",
) -> Optional[Dict[str, Any]]:
    """Update mutable properties of an existing DICOM Configuration."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    roles = json.loads(roles_json) if roles_json else None
    req = DICOMConfigurationUpdateRequest(
        ae_title=ae_title,
        roles=roles,
        host=host,
        port=port,
        is_local=is_local,
        tls_enabled=tls_enabled,
        storage_root_uri=storage_root_uri,
        description=description,
    )
    updated = await system_service.update_configuration(
        config_id=config_id, update_data=req, acted_by=effective_acted_by
    )
    logger.info("mcp_update_dicom_configuration_executed", config_id=config_id, updated=bool(updated))
    return updated


@mcp.tool()
async def delete_dicom_configuration(
    config_id: str,
    hard: bool = False,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Soft-delete (or hard-delete if specified) a DICOM Configuration."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    deleted = await system_service.delete_configuration(
        config_id=config_id, acted_by=effective_acted_by, hard_delete=hard
    )
    logger.info("mcp_delete_dicom_configuration_executed", config_id=config_id, success=deleted)
    return {
        "success": deleted,
        "config_id": config_id,
        "hard_deleted": hard,
    }


@mcp.tool()
async def restore_dicom_configuration(
    config_id: str,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Restore a previously soft-deleted DICOM Configuration."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    restored = await system_service.restore_configuration(config_id=config_id, acted_by=effective_acted_by)
    logger.info("mcp_restore_dicom_configuration_executed", config_id=config_id, restored=bool(restored))
    return {
        "success": bool(restored),
        "configuration": restored,
    }


# -----------------------------------------------------------------------------
# Dynamic LLM Configuration MCP Tools
# -----------------------------------------------------------------------------


@mcp.tool()
async def list_llm_configurations(
    tag: Optional[str] = None,
    provider: Optional[str] = None,
    group_id: Optional[str] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List active group-scoped LLM_Config nodes (with api_key redacted)."""
    configs = await llm_config_service.list_llm_configs(
        tag=tag,
        provider=provider,
        group_id=group_id,
        include_tests=include_tests,
        test_id=test_id,
    )
    logger.info("mcp_list_llm_configurations_executed", count=len(configs))
    return configs


@mcp.tool()
async def get_llm_configuration(
    config_id: Optional[str] = None,
    tag: Optional[str] = None,
    group_id: Optional[str] = None,
    test_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Retrieve a single active LLM_Config by ID or (tag[, group_id]) (api_key redacted)."""
    cfg = await llm_config_service.get_llm_config(
        config_id=config_id,
        tag=tag,
        group_id=group_id,
        test_id=test_id,
    )
    logger.info("mcp_get_llm_configuration_executed", config_id=config_id, tag=tag, group_id=group_id, found=bool(cfg))
    return cfg


@mcp.tool()
async def upsert_llm_configuration(
    tag: str,
    provider: str,
    model: str,
    url: str = "",
    dimensions: Optional[int] = None,
    dimensions_truncated: Optional[int] = None,
    api_key: str = "",
    location: str = "us-central1",
    project_id: Optional[str] = None,
    extra_config_json: Optional[str] = None,
    description: Optional[str] = None,
    assign_group: Optional[str] = None,
    test_id: Optional[str] = None,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Create or overwrite a purpose-tagged LLM_Config node and assign it to a sponsoring Group."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    extra_config = json.loads(extra_config_json) if extra_config_json else None
    req = LLMConfigCreateRequest(
        tag=tag,
        provider=provider,
        model=model,
        url=url,
        dimensions=dimensions,
        dimensions_truncated=dimensions_truncated,
        api_key=api_key,
        location=location,
        project_id=project_id,
        extra_config=extra_config,
        description=description,
        assign_group=assign_group,
        test_id=test_id,
    )
    saved = await llm_config_service.upsert_llm_config(
        config_data=req,
        assign_group=assign_group,
        acted_by=effective_acted_by,
        test_id=test_id,
    )
    logger.info("mcp_upsert_llm_configuration_executed", config_id=saved.get("id"), tag=tag)
    return saved


@mcp.tool()
async def assign_llm_configuration_to_group(
    config_id: str,
    group: str,
    test_id: Optional[str] = None,
    acted_by: str = "mcp_agent",
) -> Optional[Dict[str, Any]]:
    """Assign an existing active LLM_Config to a target sponsoring Group via HAS_LLM_CONFIG."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    res = await llm_config_service.assign_to_group(
        config_id=config_id,
        group_identifier=group,
        acted_by=effective_acted_by,
        test_id=test_id,
    )
    logger.info("mcp_assign_llm_configuration_executed", config_id=config_id, group=group, assigned=bool(res))
    return res


@mcp.tool()
async def dissociate_llm_configuration_from_group(
    config_id: str,
    group_id: str,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Soft-dissociate a Group from an LLM_Config (swapping HAS_LLM_CONFIG to NOT_HAS_LLM_CONFIG)."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    success = await llm_config_service.dissociate_from_group(
        config_id=config_id,
        group_id=group_id,
        acted_by=effective_acted_by,
    )
    logger.info(
        "mcp_dissociate_llm_configuration_executed",
        config_id=config_id,
        group_id=group_id,
        success=success,
    )
    return {
        "success": success,
        "config_id": config_id,
        "group_id": group_id,
    }


@mcp.tool()
async def delete_llm_configuration(
    config_id: str,
    hard: bool = False,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Soft-delete (or hard-delete if specified) an LLM_Config node."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    deleted = await llm_config_service.delete_llm_config(
        config_id=config_id,
        acted_by=effective_acted_by,
        hard_delete=hard,
    )
    logger.info("mcp_delete_llm_configuration_executed", config_id=config_id, success=deleted)
    return {
        "success": deleted,
        "config_id": config_id,
        "hard_deleted": hard,
    }


@mcp.tool()
async def restore_llm_configuration(
    config_id: str,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Restore a previously soft-deleted LLM_Config node."""
    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    restored = await llm_config_service.restore_llm_config(config_id=config_id, acted_by=effective_acted_by)
    logger.info("mcp_restore_llm_configuration_executed", config_id=config_id, restored=bool(restored))
    return {
        "success": bool(restored),
        "configuration": restored,
    }


@mcp.tool()
async def store_scu(
    destination_aet: str,
    instances_json: Optional[str] = None,
    study_instance_uid: Optional[str] = None,
    series_instance_uid: Optional[str] = None,
    sop_instance_uid: Optional[str] = None,
    patient_id: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    calling_aet: Optional[str] = None,
    acted_by: str = "mcp_agent",
    timeout: float = 60.0,
) -> Dict[str, Any]:
    """Send DICOM instance(s) or query-matched instances to a remote AE Title using Store SCU Actor."""
    from gosmart_graphite.actor.store_scu_actor import get_store_scu_actor

    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    instances: List[str] = json.loads(instances_json) if instances_json else []

    if not instances and (study_instance_uid or series_instance_uid or sop_instance_uid or patient_id):
        matched = graph_service.find_instances_for_retrieve_sync(
            patient_id=patient_id,
            study_uid=study_instance_uid,
            series_uid=series_instance_uid,
            sop_uid=sop_instance_uid,
            include_tests=True,
        )
        instances = [inst["storage_uri"] for inst in matched if inst.get("storage_uri")]

    actor = get_store_scu_actor()
    res = actor.ask(
        {
            "type": "STORE",
            "destination_aet": destination_aet,
            "host": host,
            "port": port,
            "calling_aet": calling_aet,
            "instances": instances,
            "acted_by": effective_acted_by,
        },
        block=True,
        timeout=timeout,
    )
    logger.info("mcp_store_scu_executed", destination_aet=destination_aet, result=res)
    return res


@mcp.tool()
async def plan_storage_migration(
    source_root_uri: str,
    dest_root_uri: str,
    group_id: Optional[str] = None,
    study_instance_uid: Optional[str] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Dry-run plan for migrating media assets between local and cloud storage (Admin only)."""
    from gosmart_graphite.service.storage_migration_service import storage_migration_service

    check_mcp_admin_role()
    resp = storage_migration_service.plan_migration_sync(
        source_root_uri,
        dest_root_uri,
        group_id=group_id,
        study_instance_uid=study_instance_uid,
        include_tests=include_tests,
        test_id=test_id,
    )
    return resp.model_dump(mode="json")


@mcp.tool()
async def start_storage_migration(
    source_root_uri: str,
    dest_root_uri: str,
    verify_mode: str = "zero_egress",
    delete_source: bool = False,
    invalidate_representations: bool = True,
    max_workers: Optional[int] = None,
    group_id: Optional[str] = None,
    study_instance_uid: Optional[str] = None,
    include_tests: bool = False,
    test_id: Optional[str] = None,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Start an asynchronous local <-> cloud storage migration job (Admin only). Returns job_id."""
    from gosmart_graphite.actor.storage_migration_actor import get_storage_migration_actor
    from gosmart_graphite.model.storage_migration import VerifyMode
    from gosmart_graphite.service.storage_migration_service import storage_migration_service

    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    mode = VerifyMode(verify_mode.strip().lower())
    canon_src, canon_dst, _ = storage_migration_service.validate_migration_pair(source_root_uri, dest_root_uri)
    storage_migration_service.preflight_check_destination_sync(canon_dst)
    job = storage_migration_service.create_job_sync(
        canon_src,
        canon_dst,
        verify_mode=mode,
        delete_source=delete_source,
        invalidate_representations=invalidate_representations,
        group_id=group_id,
        study_instance_uid=study_instance_uid,
        acted_by=effective_acted_by,
        test_id=test_id,
    )
    actor = get_storage_migration_actor()
    res = actor.ask(
        {
            "type": "START_JOB",
            "job_id": job.id,
            "max_workers": max_workers,
            "acted_by": effective_acted_by,
            "include_tests": include_tests,
            "test_id": test_id,
            "blocking": False,
        },
        timeout=10.0,
    )
    return {"success": True, "job_id": job.id, "job": res.get("job")}


@mcp.tool()
async def get_storage_migration_status(
    job_id: str,
    include_failures: bool = False,
) -> Dict[str, Any]:
    """Get status, counters, and optional failure details for a storage migration job (Admin only)."""
    from gosmart_graphite.service.storage_migration_service import storage_migration_service

    check_mcp_admin_role()
    job = storage_migration_service.get_job_sync(job_id)
    if not job:
        raise ToolError(f"Migration job not found: {job_id}")
    result: Dict[str, Any] = {"success": True, "job": job}
    if include_failures:
        result["failures"] = storage_migration_service.list_failures_sync(job_id)
    return result


@mcp.tool()
async def control_storage_migration(
    job_id: str,
    action: str,
    acted_by: str = "mcp_agent",
) -> Dict[str, Any]:
    """Control a storage migration job: pause, resume, cancel, or retry_failed (Admin only)."""
    from gosmart_graphite.actor.storage_migration_actor import get_storage_migration_actor

    check_mcp_admin_role()
    effective_acted_by = acted_by if acted_by != "mcp_agent" else get_current_mcp_acted_by(fallback="mcp_agent")
    action_map = {
        "pause": "PAUSE_JOB",
        "resume": "RESUME_JOB",
        "cancel": "CANCEL_JOB",
        "retry_failed": "RETRY_FAILED",
    }
    msg_type = action_map.get(action.strip().lower())
    if not msg_type:
        raise ToolError(f"Invalid action '{action}'. Must be one of: pause, resume, cancel, retry_failed")
    actor = get_storage_migration_actor()
    res = actor.ask(
        {"type": msg_type, "job_id": job_id, "acted_by": effective_acted_by, "blocking": False},
        timeout=10.0,
    )
    if not res.get("success"):
        raise ToolError(res.get("error", f"Failed to execute {action} on job {job_id}"))
    return res


@mcp.tool()
async def reconcile_storage_migration(
    source_root_uri: str,
    dest_root_uri: str,
    include_tests: bool = False,
    test_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Reconcile Neo4j :Instance records against source and destination storage (Admin only)."""
    from gosmart_graphite.service.storage_migration_service import storage_migration_service

    check_mcp_admin_role()
    resp = storage_migration_service.reconcile_sync(
        source_root_uri,
        dest_root_uri,
        include_tests=include_tests,
        test_id=test_id,
    )
    return resp.model_dump(mode="json")


# -----------------------------------------------------------------------------
# MCP SSE Security Middleware & Application Factory
# -----------------------------------------------------------------------------


# In-memory registry of active authenticated MCP session IDs -> user dict
_active_mcp_sessions: Dict[str, Dict[str, Any]] = {}


class MCPAuthMiddleware:
    """ASGI Middleware enforcing Bearer JWT or API Key authentication on MCP SSE & Messages endpoints."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        query_params = QueryParams(scope.get("query_string", b""))

        token = None
        auth_header = headers.get("authorization")
        if auth_header and auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        elif "token" in query_params:
            token = query_params["token"]

        api_key = headers.get("x-api-key") or query_params.get("api_key")

        user: Optional[Dict[str, Any]] = None

        if token:
            try:
                payload = decode_token(token)
                user_id = payload.get("sub")
                if user_id:
                    u = await user_service.get_user_by_id(user_id)
                    if u and u.get("is_active", True):
                        user = u
                    elif not u:
                        user = {
                            "id": user_id,
                            "primary_email": payload.get("email"),
                            "display_name": payload.get("display_name"),
                            "system_roles": payload.get("roles", []),
                            "is_active": True,
                        }
            except Exception as e:
                logger.warning("mcp_auth_token_failed", error=str(e))
        elif api_key:
            try:
                u = await user_service.authenticate_api_key(api_key)
                if u and u.get("is_active", True):
                    user = u
            except Exception as e:
                logger.warning("mcp_auth_api_key_failed", error=str(e))

        # Check if this is an SSE or StreamableHTTP request carrying a known session_id from an authenticated connection
        session_id = query_params.get("session_id") or headers.get("mcp-session-id")
        if not user and session_id and session_id in _active_mcp_sessions:
            user = _active_mcp_sessions[session_id]

        if not user:
            response = JSONResponse(
                {"detail": "Unauthorized: Authentication credentials required for MCP service"},
                status_code=401,
            )
            await response(scope, receive, send)
            return

        raw_group_id = headers.get("x-group-id") or query_params.get("group_id")
        clean_group_id = raw_group_id.strip() if isinstance(raw_group_id, str) and raw_group_id.strip() else None

        token_ctx = _current_mcp_user.set(user)
        group_ctx = _current_mcp_group.set(clean_group_id)
        active_group_ctx = set_active_group_id(clean_group_id)

        async def send_wrapper(message: Dict[str, Any]) -> None:
            # 1. Capture mcp-session-id from response headers for Streamable HTTP
            if message["type"] == "http.response.start":
                raw_headers = message.get("headers", [])
                for k, v in raw_headers:
                    if k.lower() == b"mcp-session-id":
                        try:
                            sid = v.decode("utf-8").strip()
                            if user:
                                _active_mcp_sessions[sid] = user
                        except Exception as why:
                            logger.warning(f"Failed to capture mcp-session-id: {why}")

            # 2. Capture session_id from SSE body declaration
            elif message["type"] == "http.response.body":
                body_bytes = message.get("body", b"")
                if b"session_id=" in body_bytes:
                    try:
                        body_text = body_bytes.decode("utf-8", errors="ignore")
                        for line in body_text.splitlines():
                            if "session_id=" in line:
                                extracted_sid = line.split("session_id=")[1].strip().split("&")[0].split()[0]
                                if user:
                                    _active_mcp_sessions[extracted_sid] = user
                    except Exception as why:
                        logger.warning(f"Failed to capture mcp-session-id: {why}")
                        pass
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            reset_active_group_id(active_group_ctx)
            _current_mcp_group.reset(group_ctx)
            _current_mcp_user.reset(token_ctx)


def get_mcp_transport_security() -> TransportSecuritySettings:
    """Build MCP TransportSecuritySettings from application settings."""
    settings = get_settings()
    allowed_hosts = [h.strip() for h in settings.MCP_ALLOWED_HOSTS.split(",") if h.strip()]
    allowed_origins = [o.strip() for o in settings.MCP_ALLOWED_ORIGINS.split(",") if o.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=settings.MCP_ENABLE_DNS_REBINDING_PROTECTION,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


class DynamicMCPStreamableApp:
    """Dynamic ASGI wrapper around the MCP StreamableHTTP Starlette sub-app.

    Ensures that incoming requests are dispatched to the currently active session manager,
    which is refreshed on each application lifespan startup.
    """

    def __init__(self, mcp_server: MCPServer) -> None:
        self.mcp_server = mcp_server
        self._current_app: Optional[Any] = None

    def refresh(
        self,
        streamable_http_path: str = "/",
        transport_security: Optional[TransportSecuritySettings] = None,
    ) -> Any:
        effective_security = transport_security if transport_security is not None else get_mcp_transport_security()
        self._current_app = self.mcp_server.streamable_http_app(
            streamable_http_path=streamable_http_path,
            transport_security=effective_security,
        )
        return self._current_app

    @property
    def current_app(self) -> Any:
        if self._current_app is None:
            self.refresh()
        return self._current_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.current_app(scope, receive, send)


dynamic_mcp_streamable_app = DynamicMCPStreamableApp(mcp)


def get_mcp_sse_app(*args: Any, **kwargs: Any) -> Any:
    """Build and wrap the MCP SSE Starlette app with MCPAuthMiddleware."""
    kwargs.setdefault("transport_security", get_mcp_transport_security())
    base_app = mcp.sse_app(*args, **kwargs)
    return MCPAuthMiddleware(base_app)


def get_mcp_streamable_http_app(*args: Any, **kwargs: Any) -> Any:
    """Build and wrap the MCP StreamableHTTP Starlette app with MCPAuthMiddleware."""
    if args or (kwargs and set(kwargs.keys()) - {"streamable_http_path", "transport_security"}):
        kwargs.setdefault("transport_security", get_mcp_transport_security())
        base_app = mcp.streamable_http_app(*args, **kwargs)
        return MCPAuthMiddleware(base_app)
    dynamic_mcp_streamable_app.refresh(
        streamable_http_path=kwargs.get("streamable_http_path", "/"),
        transport_security=kwargs.get("transport_security"),
    )
    return MCPAuthMiddleware(dynamic_mcp_streamable_app)
